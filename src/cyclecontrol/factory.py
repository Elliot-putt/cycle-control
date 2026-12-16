"""The software factory: a ticket moves through separate Claude sessions, one role at a time.

Phase 1 covers Build and the Review loop. The builder opens the PR and CI goes green, a read-only reviewer
session reviews it, findings go back to the builder, and the loop ends after enough clean rounds in a row.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cyclecontrol.journal import note

logger = logging.getLogger(__name__)

STATE_FILE = "spp-factory.json"
RESULT_FILE = "spp-stage.json"
HANDOFF_DIR = "spp-handoff"
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
FAILED_CI = ("FAILURE", "ERROR")
VERDICTS = ("pass", "changes", "escalate")
HISTORY_KEPT = 40
MAX_REVIEWER_RESTARTS = 2

BUILDER_NOTE = (
    "\n\nFactory mode: a separate reviewer session reviews your PR once CI is green, so do not run your own "
    "spp-reviewer or qa-swarm pass. Open the PR, get CI green, mark the phase `human` as usual and stop. When "
    "review findings arrive, fix what is right and push. If you disagree with a finding, say why in "
    '`~/.claude/spp/stage.sh note builder "<reply>"` and do not change the code for it.'
)

REVIEWER_PROMPT = (
    "Review {issue_id}: {title}\n{url}\n"
    "PR: {pr}\nWorktree: {worktree} (branch {branch}, head {head}). This is review round {round}.\n\n"
    "You are the read-only reviewer in a software factory. Never edit, commit, push or comment on the PR; the "
    "builder makes every change. Review the diff against {base} the way Elliot's reviewer rules say, and judge "
    "the ticket's code, not style the linters already cover.\n"
    "{previous}"
    "When you are done, run exactly one of these from the worktree, putting the findings (one per line, "
    "`blocking:` or `minor:` first, with file and line) on stdin:\n"
    '  ~/.claude/spp/stage.sh done review pass "<one line summary>"            # nothing blocking or minor\n'
    "  ~/.claude/spp/stage.sh done review changes \"<one line summary>\" <<'EOF'   # findings follow\n"
    '  ~/.claude/spp/stage.sh done review escalate "<why>"                      # something only a person can judge\n'
    "Then stop."
)

FIX_PROMPT = (
    "The factory reviewer finished round {round} of your PR and asked for changes: {summary}\n"
    "The findings are in {path}. Read them, fix what is right, run the checks you normally run for the files you "
    "touched, push, and wait for CI. If you disagree with one, reply with `~/.claude/spp/stage.sh note builder "
    '"<finding and your reason>"` and leave the code alone for it. Do not start your own review pass; the '
    "reviewer will look again once CI is green. Mark the phase `human` again when CI is green."
)


@dataclass
class FactoryState:
    stage: str = "build"
    round: int = 0
    clean: int = 0
    review_head: str = ""
    review_started_at: float = 0.0
    fix_sent_at: float = 0.0
    awaiting_fix: bool = False
    reviewer_restarts: int = 0
    reason: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)

    def log(self, event: str, **detail: Any) -> None:
        self.history.append({"at": time.time(), "event": event, **detail})
        del self.history[:-HISTORY_KEPT]


@dataclass(frozen=True)
class StageResult:
    role: str
    verdict: str
    summary: str
    findings_path: str
    head: str
    at: float


def read_state(git_dir: Path) -> FactoryState:
    try:
        raw = json.loads((git_dir / STATE_FILE).read_text())
    except (OSError, ValueError):
        return FactoryState()
    if not isinstance(raw, dict):
        return FactoryState()
    known = FactoryState.__dataclass_fields__
    return FactoryState(**{k: v for k, v in raw.items() if k in known})


def write_state(git_dir: Path, state: FactoryState) -> None:
    path = git_dir / STATE_FILE
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(asdict(state), indent=1))
    temp.replace(path)


def read_result(git_dir: Path, role: str, since: float) -> StageResult | None:
    """The newest result a stage script wrote for `role` after `since`, or None."""
    try:
        raw = json.loads((git_dir / RESULT_FILE).read_text())
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("role") != role:
        return None
    at = float(raw.get("at") or 0)
    if at <= since or raw.get("verdict") not in VERDICTS:
        return None
    return StageResult(
        role=role,
        verdict=str(raw["verdict"]),
        summary=str(raw.get("summary", "")),
        findings_path=str(raw.get("findings", "")),
        head=str(raw.get("head", "")),
        at=at,
    )


def read_findings(path: str, limit: int = 6000) -> str:
    try:
        return Path(path).read_text()[:limit]
    except OSError:
        return ""


def reviewer_prompt(session: Any, pr: str, head: str, rnd: int, previous: str) -> str:
    issue = session.issue
    carried = (
        f"Last round's findings, which the builder has since answered, are below. Check each is fixed or its "
        f"dispute is fair:\n{previous}\n\n"
        if previous
        else ""
    )
    return REVIEWER_PROMPT.format(
        issue_id=issue.id,
        title=issue.title,
        url=issue.url,
        pr=pr,
        worktree=session.worktree,
        branch=issue.branch,
        head=head[:10],
        round=rnd,
        base=session.base,
        previous=carried,
    )


def fix_prompt(rnd: int, result: StageResult) -> str:
    return FIX_PROMPT.format(
        round=rnd, summary=result.summary or "see the findings", path=result.findings_path
    )


def status_of(view: dict[str, Any]) -> dict[str, Any]:
    status = view.get("status") or {}
    return status if view.get("hasPr") and status.get("open") else {}


class Factory:
    """Moves each factory ticket between its stage sessions. One tick looks at every session once."""

    def __init__(
        self,
        settings: Any,
        sessions: Any,
        pr_view: Callable[[Any], dict[str, Any]],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._settings = settings
        self._sessions = sessions
        self._pr_view = pr_view
        self._clock = clock

    def tick(self) -> list[str]:
        acted: list[str] = []
        for session in self._sessions.all():
            if not session.factory or session.finished or session.stopped:
                continue
            try:
                action = self._step(session)
            except Exception:
                logger.exception("Factory step failed for %s", session.issue.id)
                continue
            if action:
                acted.append(f"{session.issue.id}: {action}")
        return acted

    def view(self, session: Any) -> dict[str, Any]:
        if not session.factory:
            return {"enabled": False}
        state = read_state(session.git_dir)
        return {
            "enabled": True,
            "stage": session.stage or state.stage,
            "round": state.round,
            "clean": state.clean,
            "cleanNeeded": self._settings.factory_clean_rounds,
            "maxRounds": self._settings.factory_max_rounds,
            "awaitingFix": state.awaiting_fix,
            "reason": state.reason,
            "history": state.history[-8:],
        }

    def _step(self, session: Any) -> str:
        state = read_state(session.git_dir)
        stage = session.stage or state.stage
        if stage == "build":
            return self._from_build(session, state)
        if stage == "review":
            return self._in_review(session, state)
        return ""

    def _ready_head(self, session: Any, state: FactoryState, status: dict[str, Any]) -> bool:
        if not status or status.get("ci") != "SUCCESS" or status.get("conflicting"):
            return False
        if status.get("draft") or not status.get("head"):
            return False
        now = self._clock()
        alive = session.pty.is_alive()
        if alive and now - session.pty.last_output < self._settings.factory_idle_seconds:
            return False
        if not state.awaiting_fix:
            return session.progress().phase in ("ci", "human")
        if status["head"] != state.review_head:
            return True
        return now - state.fix_sent_at > self._settings.factory_dispute_wait_seconds

    def _from_build(self, session: Any, state: FactoryState) -> str:
        status = status_of(self._pr_view(session))
        if not self._ready_head(session, state, status):
            return ""
        pr = self._pr_url(session)
        rnd = state.round + 1
        previous = read_findings(self._last_findings(state))
        prompt = reviewer_prompt(session, pr, status["head"], rnd, previous)
        self._sessions.start_stage(
            session.issue.id,
            "review",
            self._settings.factory_review_agent,
            prompt,
            disallowed=EDIT_TOOLS,
        )
        state.stage = "review"
        state.round = rnd
        state.review_head = status["head"]
        state.review_started_at = self._clock()
        state.awaiting_fix = False
        state.reviewer_restarts = 0
        state.reason = ""
        state.log("handoff", frm="build", to="review", round=rnd, head=status["head"][:10])
        write_state(session.git_dir, state)
        note(
            f"{session.issue.id}: Builder handed to Reviewer",
            f"Round {rnd} on {status['head'][:10]}, CI green.",
        )
        return f"review round {rnd} started"

    def _in_review(self, session: Any, state: FactoryState) -> str:
        status = status_of(self._pr_view(session))
        if status.get("ci") in FAILED_CI:
            return self._abandon_for_ci(session, state)
        result = read_result(session.git_dir, "review", state.review_started_at)
        if result is None:
            return self._restart_dead_reviewer(session, state)
        self._sessions.end_stage(session.issue.id)
        if result.verdict == "pass":
            return self._clean_round(session, state, result)
        if result.verdict == "changes":
            return self._findings_round(session, state, result)
        return self._escalate(session, state, result.summary or "the reviewer asked for a person")

    def _clean_round(self, session: Any, state: FactoryState, result: StageResult) -> str:
        state.clean += 1
        state.log("review", round=state.round, verdict="pass", summary=result.summary)
        if state.clean >= self._settings.factory_clean_rounds:
            state.stage = "human"
            session.stage = "human"
            state.log("handoff", frm="review", to="human")
            write_state(session.git_dir, state)
            self._sessions.persist_stage(session.issue.id, "human")
            note(
                f"{session.issue.id}: review finished clean",
                f"{state.clean} clean rounds in a row. Ready for you.",
            )
            return "review clean, ready for human"
        state.stage = "build"
        session.stage = "build"
        state.awaiting_fix = False
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        return f"clean round {state.clean}, going again"

    def _findings_round(self, session: Any, state: FactoryState, result: StageResult) -> str:
        state.clean = 0
        state.log(
            "review",
            round=state.round,
            verdict="changes",
            summary=result.summary,
            findings=result.findings_path,
        )
        if state.round >= self._settings.factory_max_rounds:
            return self._escalate(
                session,
                state,
                f"{state.round} review rounds and still finding things: {result.summary}",
            )
        state.stage = "build"
        session.stage = "build"
        state.awaiting_fix = True
        state.fix_sent_at = self._clock()
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        self._sessions.wake(session.issue.id, fix_prompt(state.round, result), ignore_cap=True)
        state.log("handoff", frm="review", to="build", round=state.round)
        write_state(session.git_dir, state)
        note(
            f"{session.issue.id}: Reviewer handed findings to Builder",
            result.summary or f"Round {state.round}.",
        )
        return f"findings sent to builder, round {state.round}"

    def _abandon_for_ci(self, session: Any, state: FactoryState) -> str:
        self._sessions.end_stage(session.issue.id)
        state.stage = "build"
        session.stage = "build"
        state.round = max(0, state.round - 1)
        state.awaiting_fix = False
        state.review_head = ""
        state.reason = "CI went red during review"
        state.log("ci-red", during="review")
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        note(
            f"{session.issue.id}: CI failed during review",
            "The review round was dropped. The builder is told about the failing check.",
        )
        return "CI red, review round dropped"

    def _restart_dead_reviewer(self, session: Any, state: FactoryState) -> str:
        if session.pty.is_alive():
            return ""
        if state.reviewer_restarts >= MAX_REVIEWER_RESTARTS:
            return self._escalate(
                session, state, "the reviewer session ended twice without a verdict"
            )
        state.reviewer_restarts += 1
        status = status_of(self._pr_view(session))
        prompt = reviewer_prompt(
            session, self._pr_url(session), status.get("head") or state.review_head, state.round, ""
        )
        self._sessions.start_stage(
            session.issue.id,
            "review",
            self._settings.factory_review_agent,
            prompt,
            disallowed=EDIT_TOOLS,
        )
        state.review_started_at = self._clock()
        state.log("reviewer-restart", round=state.round)
        write_state(session.git_dir, state)
        return "reviewer restarted"

    def _escalate(self, session: Any, state: FactoryState, reason: str) -> str:
        self._sessions.end_stage(session.issue.id)
        state.stage = "escalated"
        session.stage = "escalated"
        state.reason = reason
        state.log("escalated", reason=reason)
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "escalated")
        self._sessions.flag_attention(session.issue.id, f"Factory needs you: {reason}")
        note(f"{session.issue.id} needs you: factory stopped", reason)
        return f"escalated: {reason}"

    @staticmethod
    def _last_findings(state: FactoryState) -> str:
        for entry in reversed(state.history):
            if entry.get("event") == "review" and entry.get("findings"):
                return str(entry["findings"])
        return ""

    def _pr_url(self, session: Any) -> str:
        view = self._pr_view(session)
        prs = view.get("prs") or []
        return str(prs[0]["url"]) if prs else session.progress().pr_url
