"""Next up: the product manager agent ranks the tickets Elliot should start next.

Code decides what is allowed to be picked (unstarted or in the Umbrella In Progress column, not blocked, not already running, not someone else's) and the
agent only ranks what is left and says why, so a pick can never be a ticket that cannot start.
"""

from __future__ import annotations

import json
import logging
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path

import httpx

from cyclecontrol.linear import LinearError, dispatch_hold
from cyclecontrol.models import Cycle, Issue

logger = logging.getLogger(__name__)

AGENT = "spp-product-manager"
AGENT_TIMEOUT_SECONDS = 240
MAX_CANDIDATES = 100
MAX_PICKS = 5
MAX_PASSED = 4
HELD_FROM_CODE = 3
DESCRIPTION_CHARS = 300
REASON_CHARS = 110
STARTABLE_TYPES = ("unstarted", "backlog")
NOT_READY_LABELS = {"needs design": "waiting on design", "refinement needed": "needs refinement"}
SOURCE_ORDER = {"cycle": 0, "mine": 1, "tech-debt": 2, "backlog": 3}
SOURCE_LABELS = {"mine": "Your queue", "tech-debt": "Tech debt", "backlog": "Backlog"}
RETRY_AFTER_ERROR_SECONDS = 60


class NextUpError(RuntimeError):
    pass


@dataclass(frozen=True)
class Pool:
    """Everything one ranking run works from: the tickets that may be picked, the ones held back and why, and
    the context the agent reads."""

    candidates: tuple[Issue, ...]
    held: tuple[tuple[str, str], ...]
    context: dict


def startable_status(issue: Issue) -> bool:
    """Unstarted or backlog, or sitting in the Umbrella In Progress column: a ticket moved there under a running
    umbrella still has to be picked up."""
    return issue.status_type in STARTABLE_TYPES or issue.in_umbrella_column


def source_of(issue: Issue, debt_label: str) -> str:
    if issue.in_cycle:
        return "cycle"
    if issue.is_mine:
        return "mine"
    if debt_label.lower() in {label.lower() for label in issue.labels}:
        return "tech-debt"
    return "backlog"


def source_label(issue: Issue, debt_label: str) -> str:
    source = source_of(issue, debt_label)
    if source == "cycle":
        return f"Cycle {issue.cycle_number}" if issue.cycle_number else "Cycle"
    return SOURCE_LABELS[source]


def not_ready(issue: Issue) -> str:
    """Why a ticket that is open and unblocked in Linear is still not ready to hand to a builder, or empty.

    A sub-issue under someone else's umbrella is theirs to build, whether or not it has an assignee of its own."""
    if issue.parent_assignee and not issue.parent_mine:
        return f"{issue.parent_assignee.split()[0]}'s umbrella {issue.parent_id}"
    if "blocked" in issue.status.lower():
        return "marked Blocked in Linear"
    for label in issue.labels:
        reason = NOT_READY_LABELS.get(label.lower())
        if reason:
            return reason
    return ""


def rank_key(issue: Issue, debt_label: str, unblocks: dict[str, list[str]]) -> tuple:
    return (
        SOURCE_ORDER[source_of(issue, debt_label)],
        issue.priority or 5,
        -len(unblocks.get(issue.id, [])),
        issue.due_date or "9999",
        issue.id,
    )


def candidate_view(
    issue: Issue, debt_label: str, unblocks: dict[str, list[str]], parents: dict[str, Issue]
) -> dict:
    parent = parents.get(issue.parent_id)
    return {
        "id": issue.id,
        "title": issue.title,
        "source": source_of(issue, debt_label),
        "status": issue.status,
        "priority": issue.priority,
        "estimate": issue.estimate,
        "labels": list(issue.labels),
        "dueDate": issue.due_date,
        "assignee": "me" if issue.is_mine else "unassigned",
        "parent": issue.parent_id,
        "parentTitle": parent.title if parent else issue.parent_title,
        "parentInProgress": bool(parent.is_started if parent else issue.parent_started),
        "unblocks": unblocks.get(issue.id, []),
        "description": " ".join(issue.description.split())[:DESCRIPTION_CHARS],
    }


def build_pool(
    *,
    fetched: list[Issue],
    board: list[Issue],
    cycle: Cycle | None,
    active_ids: set[str],
    startable_team: Callable[[Issue], bool],
    status_of: Callable[[str], str | None],
    running: list[dict],
    capacity: dict,
    debt_label: str,
    today: date,
    history: list[dict] | None = None,
) -> Pool:
    """Merge the Linear candidates with the tickets already on the board, and split them into those the agent may
    pick and those held back."""
    merged: dict[str, Issue] = {i.id: i for i in fetched}
    for issue in board:
        if issue.is_mine and issue.id not in merged:
            merged[issue.id] = issue
    open_ids = set(merged)
    unblocks: dict[str, list[str]] = {}
    for issue in merged.values():
        for blocker in issue.blocked_by:
            if blocker.id in open_ids:
                unblocks.setdefault(blocker.id, []).append(issue.id)
    eligible: list[Issue] = []
    held: list[tuple[str, str]] = []
    for issue in merged.values():
        if (
            issue.id in active_ids
            or issue.has_children
            or not startable_status(issue)
            or (issue.assignee and not issue.is_mine)
            or not startable_team(issue)
        ):
            continue
        reason = dispatch_hold(issue, status_of) or not_ready(issue)
        if reason:
            if issue.in_cycle or issue.is_mine:
                held.append((issue.id, reason))
            continue
        eligible.append(issue)
    parents = {i.id: i for i in [*board, *merged.values()]}
    eligible.sort(key=lambda i: rank_key(i, debt_label, unblocks))
    chosen = tuple(eligible[:MAX_CANDIDATES])
    context = {
        "today": today.isoformat(),
        "cycle": {"number": cycle.number, "daysLeft": cycle.days_left} if cycle else None,
        "capacity": capacity,
        "recentDecisions": history or [],
        "running": [
            {k: r.get(k, "") for k in ("id", "title", "phase", "outcome")} for r in running
        ],
        "candidates": [candidate_view(i, debt_label, unblocks, parents) for i in chosen],
    }
    return Pool(chosen, tuple(held[:HELD_FROM_CODE]), context)


SKILL_PATH = Path("~/.claude/skills/next-up/SKILL.md")


def skill_text(path: Path = SKILL_PATH) -> str:
    """The next-up skill's instructions without its frontmatter, read fresh each run so edits apply at once."""
    try:
        raw = path.expanduser().read_text()
    except OSError as failure:
        raise NextUpError(f"Could not read the next-up skill at {path}: {failure}") from failure
    if raw.startswith("---"):
        raw = raw.partition("\n---\n")[2] or raw
    return raw.strip()


LEARNINGS_PATH = Path("~/.claude/spp/next-up-learnings.md")


def learnings_text(path: Path = LEARNINGS_PATH) -> str:
    """Elliot's corrections to past picks, or an empty string when there are none yet."""
    try:
        return path.expanduser().read_text().strip()
    except OSError:
        return ""


def with_skill(
    context_json: str, path: Path = SKILL_PATH, learnings_path: Path = LEARNINGS_PATH
) -> str:
    learned = learnings_text(learnings_path)
    lessons = (
        f"\n\n# Learnings from Elliot's corrections\n\nThese override the rules above where they conflict.\n\n{learned}"
        if learned
        else ""
    )
    return f"{skill_text(path)}{lessons}\n\nHere is the input JSON. Reply with the output JSON only.\n\n{context_json}"


HISTORY_EVENTS = 12


def recent_decisions(path: Path, limit: int = HISTORY_EVENTS) -> list[dict]:
    """What Elliot most recently started: which ticket, whether it was one of the picks and at which rank, and the
    picks that were on offer. This is how the ranking learns what he takes and what he leaves."""
    try:
        lines = path.expanduser().read_text().splitlines()
    except OSError:
        return []
    found: list[dict] = []
    for line in reversed(lines):
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "started":
            found.append(
                {
                    "started": event.get("id", ""),
                    "title": event.get("title", ""),
                    "wasPickRank": event.get("pickRank"),
                    "offered": event.get("picks", []),
                }
            )
            if len(found) >= limit:
                break
    return list(reversed(found))


def append_log(path: Path, event: dict) -> None:
    """One line per decision in the log the picks are later judged against: what was ranked and what Elliot did."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps({"at": time.time(), **event}) + "\n")
    except OSError as failure:
        logger.warning("Could not write the Next up log: %s", failure)


def agent_argv(claude_bin: str, model: str) -> list[str]:
    argv = [
        claude_bin,
        "-p",
        "--agent",
        AGENT,
        "--tools",
        "",
        "--max-turns",
        "3",
        "--no-session-persistence",
    ]
    if model:
        argv += ["--model", model]
    return argv


def run_agent(claude_bin: str, model: str, prompt: str) -> str:
    """Ask the product manager agent in a headless run in an empty directory, so it reads nothing but the prompt."""
    with tempfile.TemporaryDirectory() as cwd:
        try:
            result = subprocess.run(
                agent_argv(claude_bin, model),
                input=prompt,
                capture_output=True,
                text=True,
                check=False,
                timeout=AGENT_TIMEOUT_SECONDS,
                cwd=cwd,
            )
        except (OSError, subprocess.SubprocessError) as failure:
            raise NextUpError(f"Could not run the product manager agent: {failure}") from failure
    if result.returncode != 0:
        raise NextUpError(f"The agent failed: {(result.stdout or result.stderr).strip()[:200]}")
    return result.stdout


def demo_ask(prompt: str) -> str:
    """A canned ranking for --demo, which has no Claude to ask."""
    candidates = json.loads(prompt)["candidates"]
    reasons = ["Smallest diff in the cycle.", "Cleans a pattern the builders copy.", "Quick win."]
    return json.dumps(
        {
            "summary": "Demo picks.",
            "picks": [
                {"id": c["id"], "reason": r} for c, r in zip(candidates, reasons, strict=False)
            ],
            "passedOver": [],
        }
    )


def clip(text: object, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit]


def parse_reply(reply: str, pool: Pool) -> tuple[str, list[tuple[str, str]], list[tuple[str, str]]]:
    """The summary, the picks and the passed-over tickets from the agent's reply, keeping only real candidates."""
    start, end = reply.find("{"), reply.rfind("}")
    if start < 0 or end < start:
        raise NextUpError(f"The agent gave no JSON: {reply.strip()[:200]}")
    try:
        data = json.loads(reply[start : end + 1])
    except ValueError as bad:
        raise NextUpError(f"The agent gave bad JSON: {reply.strip()[:200]}") from bad
    if not isinstance(data, dict):
        raise NextUpError("The agent's reply was not an object.")
    known = {i.id for i in pool.candidates}

    def entries(key: str, limit: int) -> list[tuple[str, str]]:
        found: list[tuple[str, str]] = []
        seen: set[str] = set()
        for item in data.get(key) or []:
            if not isinstance(item, dict):
                continue
            ident = str(item.get("id", "")).upper()
            if ident in known and ident not in seen:
                seen.add(ident)
                found.append((ident, clip(item.get("reason"), REASON_CHARS)))
        return found[:limit]

    picks = entries("picks", MAX_PICKS)
    picked = {i for i, _ in picks}
    passed = [(i, r) for i, r in entries("passedOver", MAX_PASSED) if i not in picked]
    return clip(data.get("summary"), 200), picks, passed


class NextUp:
    """The latest ranking, refreshed in the background and never more than one run at a time."""

    def __init__(
        self,
        ttl_seconds: int,
        gather: Callable[[], Pool],
        ask: Callable[[str], str],
        active_ids: Callable[[], set[str]],
        describe: Callable[[Issue], dict],
        clock: Callable[[], float] = time.time,
        record: Callable[[dict], None] = lambda event: None,
    ) -> None:
        self._ttl = ttl_seconds
        self._gather = gather
        self._ask = ask
        self._active_ids = active_ids
        self._describe = describe
        self._clock = clock
        self._record = record
        self._known_active: set[str] | None = None
        self._chosen: dict[str, str] = {}
        self._lock = threading.Lock()
        self._running = False
        self._error = ""
        self._failed_at = 0.0
        self._generated_at = 0.0
        self._summary = ""
        self._issues: dict[str, Issue] = {}
        self._picks: list[tuple[str, str]] = []
        self._passed: list[tuple[str, str]] = []

    def issue(self, issue_id: str) -> Issue | None:
        with self._lock:
            return self._issues.get(issue_id)

    def refresh(self, force: bool = False) -> bool:
        """Start a ranking run in the background unless one is running or the last one is still fresh."""
        now = self._clock()
        with self._lock:
            if self._running:
                return False
            fresh = self._generated_at and now - self._generated_at < self._ttl
            if not force and (fresh or now - self._failed_at < RETRY_AFTER_ERROR_SECONDS):
                return False
            self._running = True
        self._launch()
        return True

    def tick(self) -> bool:
        """Re-rank when a ranking is due: there is none yet, one of its picks has since been started, or it has
        gone stale. Checking costs nothing; only a due ranking runs the agent. Never more than one at a time."""
        taken = self._active_ids()
        self._note_started(taken)
        now = self._clock()
        with self._lock:
            if self._running or now - self._failed_at < RETRY_AFTER_ERROR_SECONDS:
                return False
            stale = not self._generated_at or now - self._generated_at >= self._ttl
            pick_taken = any(i in taken for i, _ in self._picks)
            if not (stale or pick_taken):
                return False
            self._running = True
        self._launch()
        return True

    def ranked(self) -> list[tuple[Issue, str, int]]:
        """The picks, best first, as (ticket, reason, rank); empty unless the ranking is fresh and settled."""
        now = self._clock()
        with self._lock:
            if self._running or self._error or not self._generated_at:
                return []
            if now - self._generated_at >= self._ttl:
                return []
            return [
                (self._issues[i], reason, rank)
                for rank, (i, reason) in enumerate(self._picks, 1)
                if i in self._issues
            ]

    def choose(self, issue_id: str, via: str = "drawer") -> int | None:
        """Record that a ticket was started from a pick, and return the rank it had."""
        with self._lock:
            order = [i for i, _ in self._picks]
            self._chosen[issue_id] = via
        rank = order.index(issue_id) + 1 if issue_id in order else None
        self._record(
            {"type": "chosen", "id": issue_id, "pickRank": rank, "picks": order, "via": via}
        )
        return rank

    def unchoose(self, issue_id: str) -> None:
        """The start that was recorded as chosen did not happen."""
        with self._lock:
            self._chosen.pop(issue_id, None)
        self._record({"type": "chose-failed", "id": issue_id})

    def _note_started(self, taken: set[str]) -> None:
        """Log each ticket that has just started and whether it was one of the picks, and at which rank."""
        with self._lock:
            known, self._known_active = self._known_active, set(taken)
            if known is None:
                return
            order = [i for i, _ in self._picks]
            picks = list(order)
            titles = {i: issue.title for i, issue in self._issues.items()}
            via = {i: self._chosen.get(i, "elsewhere") for i in taken - known}
            for ident in taken:
                self._chosen.pop(ident, None)
        for ident in sorted(taken - known):
            rank = order.index(ident) + 1 if ident in order else None
            self._record(
                {
                    "type": "started",
                    "id": ident,
                    "title": titles.get(ident, ""),
                    "pickRank": rank,
                    "picks": picks,
                    "via": via[ident],
                }
            )

    def _launch(self) -> None:
        threading.Thread(target=self.run_once, name="nextup", daemon=True).start()

    def run_once(self) -> None:
        with self._lock:
            self._running = True
        try:
            pool = self._gather()
            if not pool.candidates:
                summary, picks, passed = "Nothing is ready to start.", [], []
            else:
                reply = self._ask(json.dumps(pool.context))
                summary, picks, passed = parse_reply(reply, pool)
            with self._lock:
                self._issues = {i.id: i for i in pool.candidates}
                held = [(i, r) for i, r in pool.held if i not in {p for p, _ in picks}]
                self._picks, self._summary = picks, summary
                self._passed = (held + passed)[:MAX_PASSED]
                self._generated_at = self._clock()
                self._error = ""
            self._record(
                {
                    "type": "ranked",
                    "candidates": len(pool.candidates),
                    "capacity": pool.context["capacity"],
                    "picks": [{"id": i, "reason": r} for i, r in picks],
                    "passedOver": [{"id": i, "reason": r} for i, r in passed],
                }
            )
        except (NextUpError, LinearError, httpx.HTTPError, OSError) as failure:
            logger.warning("Next up failed: %s", failure)
            self._fail(str(failure) or failure.__class__.__name__)
        except Exception as failure:
            logger.exception("Next up crashed")
            self._fail(f"Next up crashed: {failure}")
        finally:
            with self._lock:
                self._running = False

    def _fail(self, message: str) -> None:
        with self._lock:
            self._error = message
            self._failed_at = self._clock()

    def view(self) -> dict:
        taken = self._active_ids()
        with self._lock:
            picks = [
                {**self._describe(self._issues[i]), "reason": reason, "rank": 0}
                for i, reason in self._picks
                if i in self._issues and i not in taken
            ]
            for rank, pick in enumerate(picks, 1):
                pick["rank"] = rank
            passed = [{"id": i, "reason": r} for i, r in self._passed if i not in taken]
            status = "running" if self._running else "error" if self._error else "idle"
            if status == "idle" and self._generated_at:
                status = "ready"
            return {
                "status": status,
                "error": self._error,
                "generatedAt": self._generated_at,
                "summary": self._summary,
                "picks": picks,
                "passedOver": passed,
                "count": len(picks),
            }
