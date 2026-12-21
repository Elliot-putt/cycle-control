"""The software factory: a ticket moves through separate Claude sessions, one role at a time.

Phase 1 covers Build and the Review loop. The builder opens the PR and CI goes green, a read-only reviewer
session reviews it, findings go back to the builder, and the loop ends after enough clean rounds in a row.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
import time
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from cyclecontrol import workpath
from cyclecontrol.journal import note
from cyclecontrol.overrides import record_override
from cyclecontrol.statedirs import state_dirs

logger = logging.getLogger(__name__)

STATE_FILE = "spp-factory.json"
RESULT_FILE = "spp-stage.json"
HANDOFF_DIR = "spp-handoff"
EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")
FAILED_CI = ("FAILURE", "ERROR")
VERDICTS = ("pass", "changes", "escalate")
HISTORY_KEPT = 40
MAX_REVIEWER_RESTARTS = 2
MAX_CYCLE_RESTARTS = 8
MAX_AUTO_RESUMES = 2
MAX_COMMENT_TRIES = 3
MAX_STAGE_RUNS = 2
WAIT_CHECK_SECONDS = 120
MAX_MINOR_LOOPS = 3
LATER_STAGES = ("intent", "blast", "security")
NON_RUNTIME_PREFIXES = (
    "tests/",
    "test/",
    "docs/",
    ".circleci/",
    ".github/",
    ".claude/",
    "rector/",
    "phpstan/",
    "oxlint/",
    "scripts/ci/",
)
NON_RUNTIME_NAMES = (
    "justfile",
    ".gitignore",
    "comment-ratchet.json",
    "api-response-ratchet.txt",
    "knip.json",
    "eslint.config.ts",
)
TEST_FILE = re.compile(r"(Test\.php|\.test\.[jt]sx?|\.spec\.[jt]sx?|\.md|\.txt)$")
SENSITIVE = re.compile(
    r"(auth|login|logout|password|passwd|token|secret|credential|permission|polic(y|ies)|gate|middleware|"
    r"upload|storage|media|attachment|encrypt|crypt|sanctum|passport|oauth|saml|session|cookie|csrf|cors|"
    r"webhook|signature|payment|invoice|gdpr|consent|exif|gps|certificate|document|contact|person|customer|"
    r"tenant|^\.env|^config/|^routes/|^composer\.(json|lock)$|^package(-lock)?\.json$|^docker|dockerfile)",
    re.IGNORECASE,
)
TRUST_FLAG = "Waiting for you to trust the folder"
SLOW_FLAG = "No verdict yet"
STAGE_SLOW_SECONDS = 45 * 60
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
COMMENT_TITLES = 3
COMMENT_TITLE_CHARS = 80
POSTED_KEPT = 60

BUILDER_NOTE = (
    "\n\nFactory mode: a separate reviewer session reviews your PR once CI is green, so do not run your own "
    "spp-reviewer or qa-swarm pass. Open the PR, get CI green, mark the phase `human` as usual and stop. When "
    "review findings arrive, fix what is right and push. If you disagree with a finding, say why in "
    '`~/.claude/spp/stage.sh note builder "<reply>"` and do not change the code for it.'
)

REVIEWER_PROMPT = (
    "Review {issue_id}: {title}\n{url}\n"
    "PR: {pr}\nWorktree: {worktree} (branch {branch}, head {head}). This is review round {round}.\n{stack}\n"
    "You are the read-only reviewer in a software factory. Never edit, commit, push or comment on the PR; the "
    "builder makes every change. Review the diff against {base} the way Elliot's reviewer rules say, and judge "
    "the ticket's code, not style the linters already cover.\n"
    "{previous}"
    "When you are done, run exactly one of these from the worktree, putting the findings (one per line, "
    "`blocking:` or `minor:` first, with file and line) on stdin:\n"
    '  ~/.claude/spp/stage.sh done review pass "<one line summary>"            # nothing blocking or minor\n'
    "  ~/.claude/spp/stage.sh done review changes \"<one line summary>\" <<'EOF'   # findings follow\n"
    '  ~/.claude/spp/stage.sh done review escalate "<why>"                      # something only a person can judge\n'
    "Then stop.\n"
    "Learnings: read ~/.claude/spp/learnings/reviewer.md first. If you learn something durable, add at most a "
    'few short lines in total with `~/.claude/spp/learn.sh reviewer "<lesson>"`.'
)

PIPELINE = ("review", "intent", "blast", "security")
HANDOFF_NAMES = {
    "build": "Builder",
    "review": "Reviewer",
    "intent": "Intent reviewer",
    "blast": "Tripwire",
    "security": "Security reviewer",
    "human": "you",
}

STAGE_MISSIONS = {
    "intent": (
        "You are the intent reviewer. Read the ticket (and its parent and linked tickets in Linear if you can), "
        "then the repository's own docs and neighbouring code until you understand the product area. Decide "
        "whether this PR does what the ticket asks: nothing the ticket asks for is missing, nothing it did not "
        "ask for is in, and the behaviour a user would see matches the intent, not only the wording. Style and "
        "code quality are not your job; the code reviewer has been through."
    ),
    "blast": (
        "You are Tripwire, the blast radius and cross-repo check. Work out what this change could break outside "
        "the files it touches: other services or repositories that call, consume or share what changed "
        "(APIs, events, queues, database tables and columns, config, shared packages, generated types), and "
        "anything that must merge or deploy first or together. Look at other repositories' open pull requests "
        "with `gh` and at Linear tickets that are not yet in a PR, read-only, for work that touches the same "
        "surface. Report only real risks, each with the thing it hits and the evidence. If a change is safe "
        "alone but needs another PR merged first, say which one: that is a finding."
    ),
    "security": (
        "You are the security reviewer. Review only what this PR adds or changes. Run the `security-reviewer` "
        "skill on the branch and add the security lens of qa-swarm if it is available. Look for leaked secrets "
        "or tokens, injection, broken authorisation or tenancy checks, unsafe deserialisation or file handling, "
        "mass assignment, new endpoints without authentication, and logging of sensitive data. A vulnerability "
        "you cannot rule out is `escalate`, not `pass`."
    ),
}

STAGE_PROMPT = (
    "{label} for {issue_id}: {title}\n{url}\n"
    "PR: {pr}\nWorktree: {worktree} (branch {branch}, head {head}).\n{stack}"
    "Ticket description:\n{description}\n\n"
    "{mission}\n\n"
    "You work read-only in a software factory. Never edit, commit, push or comment on the PR; the builder makes "
    "every change. When you are done, run exactly one of these from the worktree, putting the findings (one per "
    "line, `blocking:` or `minor:` first, with file and line where there is one) on stdin:\n"
    '  ~/.claude/spp/stage.sh done {role} pass "<one line summary>"\n'
    "  ~/.claude/spp/stage.sh done {role} changes \"<one line summary>\" <<'EOF'   # findings follow\n"
    '  ~/.claude/spp/stage.sh done {role} escalate "<why>"    # only a person can judge this\n'
    'If you need a decision you cannot make, run `~/.claude/spp/ask.sh "<question, what you checked, options>"` '
    "and carry on; the answer arrives in this session. Then stop."
)

FIX_PROMPT = (
    "The factory {who} finished {what} of your PR and asked for changes: {summary}\n"
    "The findings are in {path}. Read them, fix what is right, run the checks you normally run for the files you "
    "touched, push, and wait for CI. If you disagree with one, reply with `~/.claude/spp/stage.sh note builder "
    '"<finding and your reason>"` and leave the code alone for it. Do not start your own review pass; the '
    "factory reviews again from the top once CI is green. Mark the phase `human` again when CI is green."
)


STAGE_WAKE_NOTE = (
    "The Mac slept and has just woken, so your last response may have been cut off. Nothing else has changed. "
    "Carry on with the {name} check from where you were. If you had already decided, record your verdict now with "
    "~/.claude/spp/stage.sh done {role} <pass|changes|escalate> and stop."
)
STAGE_RESUME_NOTE = (
    "Cycle Control restarted and this session was resumed from where it stopped. Nothing else has changed. Carry "
    "on with the {name} check. If you had already decided, record your verdict now with "
    "~/.claude/spp/stage.sh done {role} <pass|changes|escalate> and stop."
)
BUILD_WAKE_NOTE = (
    "The Mac slept and has just woken, so your last response may have been cut off. Nothing else has changed. "
    "Carry on fixing the findings you were sent: check what you last did (git status, the PR, any half-finished edit) "
    "and finish it. If you had already finished, mark the phase `human` again."
)


@dataclass
class FactoryState:
    stage: str = "build"
    round: int = 0
    clean: int = 0
    review_head: str = ""
    review_started_at: float = 0.0
    stage_started_at: float = 0.0
    fix_sent_at: float = 0.0
    awaiting_fix: bool = False
    reviewer_restarts: int = 0
    cycle_restarts: int = 0
    auto_resumes: int = 0
    cycles: int = 0
    stage_runs: dict[str, int] = field(default_factory=dict)
    advisories: list[str] = field(default_factory=list)
    minor_loops: int = 0
    lead_pr: str = ""
    prs_done: list[str] = field(default_factory=list)
    pr_started_at: float = 0.0
    pr_round: int = 0
    waiting_on: list[str] = field(default_factory=list)
    waiting_role: str = ""
    waiting_checked_at: float = 0.0
    stopped_on: str = ""
    same_head: int = 0
    extra_rounds: int = 0
    rulings: list[str] = field(default_factory=list)
    reason: str = ""
    history: list[dict[str, Any]] = field(default_factory=list)
    pending_comments: list[dict[str, Any]] = field(default_factory=list)
    posted_comments: list[str] = field(default_factory=list)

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


def read_result(where: Path | Sequence[Path], role: str, since: float) -> StageResult | None:
    """The newest result a stage script wrote for `role` after `since`, from one git dir or several, or None."""
    directories = [where] if isinstance(where, Path) else list(where)
    found: list[StageResult] = []
    for directory in directories:
        try:
            raw = json.loads((directory / RESULT_FILE).read_text())
        except (OSError, ValueError):
            continue
        if not isinstance(raw, dict) or raw.get("role") != role:
            continue
        at = float(raw.get("at") or 0)
        if at <= since or raw.get("verdict") not in VERDICTS:
            continue
        found.append(
            StageResult(
                role=role,
                verdict=str(raw["verdict"]),
                summary=str(raw.get("summary", "")),
                findings_path=str(raw.get("findings", "")),
                head=str(raw.get("head", "")),
                at=at,
            )
        )
    return max(found, key=lambda result: result.at) if found else None


def read_findings(path: str, limit: int = 6000) -> str:
    try:
        return Path(path).read_text()[:limit]
    except OSError:
        return ""


def builder_replies(where: Path | Sequence[Path], limit: int = 2500) -> str:
    directories = [where] if isinstance(where, Path) else list(where)
    notes = []
    for directory in directories:
        try:
            notes.append((directory / HANDOFF_DIR / "notes-builder.md").read_text().strip())
        except OSError:
            continue
    return "\n\n".join(note for note in notes if note)[-limit:].strip()


def finding_lines(text: str) -> list[str]:
    """The `blocking:`, `minor:` and `waits-on:` lines of a findings file, bullets stripped."""
    lines = []
    for raw in text.splitlines():
        line = raw.strip().lstrip("-*0123456789.) ").strip()
        if line.lower().startswith(("blocking:", "minor:", "waits-on:")):
            lines.append(line)
    return lines


def short_title(line: str) -> str:
    body = (
        line.split(":", 1)[1].strip() if line.lower().startswith(("blocking:", "minor:")) else line
    )
    body = " ".join(body.split())
    return body if len(body) <= COMMENT_TITLE_CHARS else body[: COMMENT_TITLE_CHARS - 1] + "…"


def round_comment(rnd: int, label: str, findings: str, replies: str) -> str:
    """One short PR comment for a review round the builder has since fixed."""
    lines = finding_lines(findings)
    blocking = sum(1 for line in lines if line.lower().startswith("blocking:"))
    minor = len(lines) - blocking
    count = f"{len(lines)} finding{'s' if len(lines) != 1 else ''}"
    parts = [f"{blocking} blocking"] if blocking else []
    if minor:
        parts.append(f"{minor} minor")
    detail = f" ({', '.join(parts)})" if parts else ""
    out = [f"**Review round {rnd} ({label}): changes requested** — {count}{detail}."]
    titles = [short_title(line) for line in lines[:COMMENT_TITLES]]
    if titles:
        more = len(lines) - len(titles)
        out.append(
            f"Builder fixed: {'; '.join(titles)}" + (f"; and {more} more." if more > 0 else ".")
        )
    else:
        out.append("Builder pushed a fix.")
    disputed = [short_title(line) for line in replies.splitlines() if line.strip()]
    if disputed:
        out.append(f"Disputed: {'; '.join(disputed[:COMMENT_TITLES])}.")
    return "\n".join(out)


def non_runtime_only(files: list[str] | None) -> bool:
    """Every changed file is a test, doc, CI or lint-config file, so nothing that runs in production changed."""
    return bool(files) and all(
        f.startswith(NON_RUNTIME_PREFIXES) or f in NON_RUNTIME_NAMES or bool(TEST_FILE.search(f))
        for f in files or []
    )


def touches_sensitive(files: list[str] | None) -> bool:
    """A changed path concerns auth, uploads, personal data, permissions, config, routes or dependencies."""
    return any(SENSITIVE.search(f) for f in files or [])


def handover_comment(state: FactoryState) -> str:
    events = [e for e in state.history if float(e.get("at") or 0) >= state.pr_started_at]
    passed = {e.get("event") for e in events if e.get("verdict") == "pass"}
    skipped = {e.get("role"): e.get("reason", "") for e in events if e.get("event") == "skipped"}
    parts = [f"Review {state.clean} clean round{'s' if state.clean != 1 else ''}"]
    for role, name in (("intent", "Intent"), ("blast", "Blast radius"), ("security", "Security")):
        if role in skipped and role not in passed:
            parts.append(f"{name} skipped ({skipped[role]})")
        else:
            parts.append(f"{name} ✓" if role in passed else f"{name} -")
    text = f"**Factory checks passed:** {', '.join(parts)}. Ready for human review."
    if state.advisories:
        text += "\n\nNot blocking, for you to read:\n" + "\n".join(
            f"- {line}" for line in state.advisories[-6:]
        )
    return text


def reviewer_prompt(
    session: Any,
    pr: str,
    head: str,
    rnd: int,
    previous: str,
    rulings: list[str] | None = None,
    replies: str = "",
    stack: str = "",
) -> str:
    issue = session.issue
    carried = (
        f"Last round's findings, which the builder has since answered, are below. Check each is fixed or its "
        f"dispute is fair:\n{previous}\n\n"
        if previous
        else ""
    )
    if replies:
        carried += f"The builder's replies so far:\n{replies}\n\n"
    if rulings:
        carried += (
            "Rulings from the chief of staff on points already argued. They are binding: do not raise these "
            "again.\n" + "\n".join(f"- {r}" for r in rulings) + "\n\n"
        )
    return REVIEWER_PROMPT.format(
        issue_id=issue.id,
        title=issue.title,
        url=issue.url,
        pr=pr,
        worktree=getattr(session, "work_path", "") or session.worktree,
        branch=issue.branch,
        head=head[:10],
        round=rnd,
        base=session.base,
        previous=carried,
        stack=stack,
    )


def fix_prompt(role: str, rnd: int, result: StageResult) -> str:
    return FIX_PROMPT.format(
        who=HANDOFF_NAMES[role].lower(),
        what=f"round {rnd}" if role == "review" else "its check",
        summary=result.summary or "see the findings",
        path=result.findings_path,
    )


def stage_prompt(role: str, session: Any, pr: str, head: str, stack: str = "") -> str:
    issue = session.issue
    return STAGE_PROMPT.format(
        label=HANDOFF_NAMES[role],
        role=role,
        issue_id=issue.id,
        title=issue.title,
        url=issue.url,
        pr=pr,
        worktree=getattr(session, "work_path", "") or session.worktree,
        branch=issue.branch,
        head=head[:10],
        description=(getattr(issue, "description", "") or "(none)")[:4000],
        mission=STAGE_MISSIONS[role],
        stack=stack,
    )


def status_of(view: dict[str, Any]) -> dict[str, Any]:
    status = view.get("status") or {}
    return status if view.get("hasPr") and status.get("open") else {}


def live_prs(prs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The PRs of a ticket's stack that are still open and are this ticket's own to check."""
    return [p for p in prs if p.get("open", True) and not p.get("merged") and not p.get("owner")]


def pick_pr(prs: list[dict[str, Any]], done: list[str]) -> dict[str, Any] | None:
    """The PR the factory works on now: the first live, ready-for-review PR it has not finished, else the first
    live one, else the first listed."""
    live = live_prs(prs)
    fresh = [p for p in live if p.get("url") not in done and not p.get("draft")]
    chosen = fresh or live or prs[:1]
    return chosen[0] if chosen else None


class Factory:
    """Moves each factory ticket between its stage sessions. One tick looks at every session once."""

    def __init__(
        self,
        settings: Any,
        sessions: Any,
        pr_view: Callable[[Any], dict[str, Any]],
        clock: Callable[[], float] = time.time,
        on_escalate: Callable[[Any, str], None] | None = None,
        post_comment: Callable[[Any, str, str], None] | None = None,
        files_of: Callable[[str], list[str] | None] | None = None,
        pr_state_of: Callable[[str], str] | None = None,
        on_wait: Callable[[Any, str], None] | None = None,
    ) -> None:
        self._pr_state_of = pr_state_of
        self._on_wait = on_wait
        self._files_of = files_of
        self._files_cache: dict[tuple[str, str], list[str] | None] = {}
        self._settings = settings
        self._sessions = sessions
        self._pr_view = pr_view
        self._clock = clock
        self._on_escalate = on_escalate
        self._post_comment = post_comment
        self._tried_head: dict[str, str] = {}

    def tick(self) -> list[str]:
        acted: list[str] = []
        for session in self._sessions.all():
            if not session.factory or session.finished or session.stopped:
                continue
            try:
                self._track_work_path(session)
                action = self._step(session)
            except Exception:
                logger.exception("Factory step failed for %s", session.issue.id)
                action = ""
            self._flush_comments(session)
            if action:
                acted.append(f"{session.issue.id}: {action}")
        return acted

    def _queue_comment(self, state: FactoryState, key: str, body: str, pr: str = "") -> None:
        if self._post_comment is None:
            return
        if key in state.posted_comments or any(c["key"] == key for c in state.pending_comments):
            return
        state.pending_comments.append({"key": key, "body": body, "tries": 0, "pr": pr})

    def _flush_comments(self, session: Any) -> None:
        """Post queued PR comments. A failure is logged and retried next tick, a few times, then dropped."""
        if self._post_comment is None:
            return
        try:
            state = read_state(session.git_dir)
            if not state.pending_comments:
                return
            current = self._pr_url(session, state)
            kept = []
            for item in state.pending_comments:
                try:
                    pr = item.get("pr") or current
                    if not pr:
                        raise RuntimeError("no PR url")
                    self._post_comment(session, pr, item["body"])
                except Exception:
                    item["tries"] = int(item.get("tries", 0)) + 1
                    logger.exception(
                        "Factory PR comment %s failed for %s", item["key"], session.issue.id
                    )
                    if item["tries"] < MAX_COMMENT_TRIES:
                        kept.append(item)
                        continue
                    state.log("comment-dropped", key=item["key"])
                state.posted_comments.append(item["key"])
            state.pending_comments = kept
            del state.posted_comments[:-POSTED_KEPT]
            write_state(session.git_dir, state)
        except Exception:
            logger.exception("Factory comment flush failed for %s", session.issue.id)

    def _fix_comment(self, session: Any, state: FactoryState) -> None:
        for entry in reversed(state.history):
            if entry.get("event") in PIPELINE and entry.get("verdict") == "changes":
                role = str(entry["event"])
                rnd = int(entry.get("round") or 0)
                body = round_comment(
                    rnd,
                    HANDOFF_NAMES[role],
                    read_findings(str(entry.get("findings") or "")),
                    builder_replies(state_dirs(session), 900),
                )
                self._queue_comment(state, f"fix-{role}-{rnd}-{state.cycles}", body, state.lead_pr)
                return

    def _fresh_urls(self, session: Any, state: FactoryState) -> list[str]:
        prs = self._pr_view(session).get("prs") or []
        return [
            p["url"]
            for p in live_prs(prs)
            if p.get("url") not in state.prs_done and not p.get("draft")
        ]

    def _stack_progress(self, session: Any, state: FactoryState) -> dict[str, Any]:
        prs = [
            p
            for p in (self._pr_view(session).get("prs") or [])
            if not p.get("owner") and not p.get("draft")
        ]
        done = [p for p in prs if p.get("merged") or p.get("url") in state.prs_done]
        return {"done": len(done), "total": len(prs)}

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
            "maxRounds": self._settings.factory_max_rounds + state.extra_rounds,
            "rulings": state.rulings,
            "awaitingFix": state.awaiting_fix,
            "reason": state.reason,
            "stoppedOn": state.stopped_on,
            "prs": self._stack_progress(session, state),
            "queued": bool(
                (session.stage or state.stage) == "build"
                and not state.awaiting_fix
                and state.prs_done
                and self._fresh_urls(session, state)
            ),
            "waitingOn": state.waiting_on,
            "waitingRole": state.waiting_role,
            "history": state.history[-8:],
        }

    def retry(self, session: Any, reason: str = "", ruling: str = "") -> str:
        """Put an escalated or stuck ticket back at review. Rounds already spent stay counted; the cap is raised
        so the next run has room, and a ruling is passed to every later reviewer as binding."""
        state = read_state(session.git_dir)
        self._sessions.end_stage(session.issue.id)
        state.stage = "build"
        session.stage = "build"
        state.clean = 0
        state.awaiting_fix = False
        state.review_head = ""
        state.reviewer_restarts = 0
        state.cycle_restarts = 0
        state.same_head = 0
        state.extra_rounds += self._settings.factory_max_rounds
        state.reason = ""
        if ruling:
            state.rulings.append(ruling)
        state.log("retry", reason=reason, ruling=ruling)
        if ruling:
            record_override(
                self._settings,
                "dispute_ruling",
                session.issue.id,
                reason or self._last_findings(state),
                ruling,
                who="chief-of-staff",
                clock=self._clock,
            )
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        self._sessions.flag_attention(session.issue.id, "")
        return "retrying from review"

    def note_early_approval(self, session: Any) -> bool:
        """Log an approval given while a stage still had findings open or the factory had stopped on one."""
        state = read_state(session.git_dir)
        if state.stage not in (*PIPELINE, "escalated"):
            return False
        said = state.reason or self._last_findings(state) or f"still in {state.stage}"
        return record_override(
            self._settings,
            "early_approval",
            session.issue.id,
            f"{state.stage}: {said}",
            "approved the PR before the factory finished",
            clock=self._clock,
        )

    def _step(self, session: Any, state: FactoryState | None = None) -> str:
        state = state or read_state(session.git_dir)
        stage = session.stage or state.stage
        self._reset_for_new_pr(session, state)
        if stage == "human":
            return self._pick_up_new_pr(session, state)
        if stage == "waiting":
            return self._resume_if_unblocked(session, state)
        if stage == "build":
            return self._from_build(session, state)
        if stage in PIPELINE:
            return self._in_stage(session, state, stage)
        if stage == "escalated":
            return self._resume_if_cleared(session, state)
        return ""

    def _reset_for_new_pr(self, session: Any, state: FactoryState) -> None:
        """A ticket can be split into several PRs, each checked in turn. The caps on later checks and minor-only
        loops belong to the PR under review, so they start again when the PR under review changes."""
        pr = self._pr_url(session, state)
        if not pr or pr == state.lead_pr or pr in state.prs_done:
            return
        if state.lead_pr:
            state.stage_runs = {}
            state.minor_loops = 0
            state.advisories = []
            state.pr_round = 0
            state.clean = 0
            state.cycles = 0
            state.same_head = 0
            state.review_head = ""
            state.awaiting_fix = False
            state.reviewer_restarts = 0
            state.cycle_restarts = 0
            state.pr_started_at = time.time()
            state.log("pr-changed", frm=state.lead_pr, to=pr)
        state.lead_pr = pr
        write_state(session.git_dir, state)

    def _pick_up_new_pr(self, session: Any, state: FactoryState) -> str:
        """A PR that joins the stack after the checks finished goes through the same checks. A ticket that finished
        before PRs were tracked one by one is taken to have checked every PR it had."""
        prs = self._pr_view(session).get("prs") or []
        if not state.prs_done:
            state.prs_done = [p["url"] for p in live_prs(prs) if p.get("url")]
            write_state(session.git_dir, state)
            return ""
        fresh = [
            p for p in live_prs(prs) if p.get("url") not in state.prs_done and not p.get("draft")
        ]
        if not fresh:
            return ""
        state.stage = "build"
        session.stage = "build"
        state.log("new-pr", pr=fresh[0]["url"])
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        note(f"{session.issue.id}: a new PR joined the stack", fresh[0]["url"])
        return f"new PR {fresh[0]['url']} joined the stack, checking it"

    def _stack_note(self, session: Any, pr: str) -> str:
        urls = [p["url"] for p in live_prs(self._pr_view(session).get("prs") or []) if p.get("url")]
        if len(urls) < 2:
            return ""
        return (
            f"This PR is one of {len(urls)} in a stack for this ticket ({', '.join(urls)}). The worktree may be "
            f"checked out on another PR of the stack, so read this PR's own change with `gh pr diff {pr}` and "
            "review only what it adds; the other PRs are checked separately.\n"
        )

    def _wait_numbers(self, session: Any, result: StageResult, pr: str) -> list[str]:
        """The other PRs a later check says this one has to wait for: its `waits-on:` findings, and no
        `blocking:` finding the builder could fix instead."""
        lines = finding_lines(read_findings(result.findings_path)) if result.findings_path else []
        if any(line.lower().startswith("blocking:") for line in lines):
            return []
        own = {m for m in re.findall(r"/pull/(\d+)", pr)}
        for known in self._pr_view(session).get("prs") or []:
            own.update(re.findall(r"/pull/(\d+)", str(known.get("url") or "")))
        found: list[str] = []
        for line in lines:
            if line.lower().startswith("waits-on:"):
                found += [n for n in re.findall(r"#(\d+)", line) if n not in own]
        return list(dict.fromkeys(found))

    def _wait_for_prs(
        self, session: Any, state: FactoryState, role: str, result: StageResult, numbers: list[str]
    ) -> str:
        state.stage = "waiting"
        session.stage = "waiting"
        state.waiting_on = numbers
        state.waiting_role = role
        state.waiting_checked_at = self._clock()
        state.reason = f"{HANDOFF_NAMES[role]}: {result.summary}"
        state.log("waiting", role=role, prs=numbers, summary=result.summary)
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "waiting")
        listed = ", ".join(f"#{n}" for n in numbers)
        note(f"{session.issue.id}: waiting on {listed}", state.reason)
        if self._on_wait is not None:
            self._on_wait(
                session,
                f"FYI, no answer needed: the {HANDOFF_NAMES[role]} says this PR has to wait for {listed} to "
                f"merge ({result.summary}). Cycle holds the ticket in a waiting state and carries on once "
                "they merge or close.",
            )
        return f"waiting on {listed}"

    def _resume_if_unblocked(self, session: Any, state: FactoryState) -> str:
        """Back to review once every PR the ticket was waiting on has merged or closed."""
        if self._pr_state_of is None or not state.waiting_on:
            return ""
        now = self._clock()
        if now - state.waiting_checked_at < WAIT_CHECK_SECONDS:
            return ""
        state.waiting_checked_at = now
        pr = self._pr_url(session, state)
        repo = re.match(r"(https://github\.com/[\w.-]+/[\w.-]+)/pull/", pr)
        if repo is None:
            write_state(session.git_dir, state)
            return ""
        open_ones = [
            n
            for n in state.waiting_on
            if self._pr_state_of(f"{repo.group(1)}/pull/{n}") not in ("MERGED", "CLOSED")
        ]
        if open_ones:
            write_state(session.git_dir, state)
            return ""
        listed = ", ".join(f"#{n}" for n in state.waiting_on)
        state.waiting_on, state.waiting_role = [], ""
        self.retry(session, reason=f"{listed} merged or closed")
        return f"resumed: {listed} merged or closed"

    def _resume_if_cleared(self, session: Any, state: FactoryState) -> str:
        """A stopped ticket goes back to review by itself once the builder has pushed a new commit since the stop and
        CI is not red, so nobody has to remember to run retry. At most MAX_AUTO_RESUMES times per ticket."""
        if state.auto_resumes >= MAX_AUTO_RESUMES or not state.review_head:
            return ""
        status = self._status(session, state)
        head = status.get("head")
        if (
            not head
            or head == state.review_head
            or status.get("draft")
            or status.get("conflicting")
        ):
            return ""
        if status.get("ci") in FAILED_CI:
            return ""
        state.auto_resumes += 1
        write_state(session.git_dir, state)
        self.retry(session, reason="a new commit landed after the factory stopped")
        return "resumed after a new commit"

    def resume_after_answer(self, session: Any, answer: str) -> bool:
        """The chief of staff answered a factory escalation: put the ticket back at review. It only starts review
        again once the builder has handed over with CI settled, so resuming early costs nothing."""
        state = read_state(session.git_dir)
        if (session.stage or state.stage) != "escalated":
            return False
        self.retry(session, reason=f"the chief of staff answered: {answer[:300]}")
        return True

    def _agent(self, role: str) -> str:
        return {
            "review": self._settings.factory_review_agent,
            "intent": self._settings.factory_intent_agent,
            "blast": self._settings.factory_blast_agent,
            "security": self._settings.factory_security_agent,
        }[role]

    def _ready_head(self, session: Any, state: FactoryState, status: dict[str, Any]) -> bool:
        if not status or status.get("conflicting"):
            return False
        ci = status.get("ci")
        if ci != "SUCCESS" and not (ci == "" and session.progress().phase == "human"):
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
        status = self._status(session, state)
        if not self._ready_head(session, state, status):
            return ""
        state.round += 1
        state.pr_round += 1
        return self._begin(session, state, "review", status["head"], "build")

    def _track_work_path(self, session: Any) -> None:
        """Look for the checkout once per PR head while it is unknown, so builders get it before any stage runs."""
        if getattr(session, "work_path", "") and Path(session.work_path).is_dir():
            return
        pr = self._pr_url(session)
        head = self._status(session).get("head", "")
        if pr and head and self._tried_head.get(session.issue.id) != head:
            self._tried_head[session.issue.id] = head
            self._locate_work_path(session, pr, head)

    def _locate_work_path(self, session: Any, pr: str, head: str) -> None:
        """Remember the checkout the PR is really on, so reviewers are sent there and not to the team's path."""
        current = getattr(session, "work_path", "")
        if current and Path(current).is_dir():
            return
        teams = getattr(self._settings, "teams", None) or {}
        parents = [session.worktree.parent, *(t.repo_path.parent for t in teams.values())]
        found = workpath.locate(subprocess.run, parents, pr, head, session.issue.branch)
        session.work_path = str(found) if found and found != session.worktree else ""
        if session.work_path:
            logger.info(
                "%s works in %s, not %s", session.issue.id, session.work_path, session.worktree
            )
            self._sessions.save()

    def find_checkout_before_pr(self, session: Any) -> None:
        """A builder with no PR yet may already be working in a sibling repo's worktree on a branch named for the
        ticket. Remember it, so the files its scripts and gates read are written there too."""
        current = getattr(session, "work_path", "")
        if current and Path(current).is_dir():
            return
        teams = getattr(self._settings, "teams", None) or {}
        parents = [session.worktree.parent, *(t.repo_path.parent for t in teams.values())]
        found = workpath.locate_by_ticket(
            subprocess.run, parents, session.issue.id, session.worktree
        )
        if found:
            session.work_path = str(found)
            logger.info("%s works in %s (found by its branch)", session.issue.id, found)
            self._sessions.save()

    def _changed_files(self, pr: str, head: str) -> list[str] | None:
        if self._files_of is None or not pr:
            return None
        key = (pr, head)
        if key not in self._files_cache:
            self._files_cache[key] = self._files_of(pr)
        return self._files_cache[key]

    def _skip_reason(self, session: Any, state: FactoryState, role: str, pr: str, head: str) -> str:
        """Why a later check adds nothing for this PR, or "" when it should run."""
        runs = state.stage_runs.get(role, 0)
        if runs >= MAX_STAGE_RUNS:
            return f"it already ran {runs} times on this PR"
        labels = self._status(session, state).get("labels") or []
        if role in ("intent", "blast") and "size/XS" in labels:
            return "the PR is size/XS"
        files = self._changed_files(pr, head)
        if role == "blast" and non_runtime_only(files):
            return "tests, docs and CI only: nothing that runs in production changed"
        if role == "security" and files and not touches_sensitive(files):
            return "no auth, upload, personal-data, permission, config, route or dependency file changed"
        return ""

    def _minor_only(self, result: StageResult) -> bool:
        lines = finding_lines(read_findings(result.findings_path)) if result.findings_path else []
        return bool(lines) and not any(l.lower().startswith("blocking:") for l in lines)

    def _begin(
        self, session: Any, state: FactoryState, role: str, head: str, came_from: str
    ) -> str:
        pr = self._pr_url(session, state)
        if role in LATER_STAGES:
            reason = self._skip_reason(session, state, role, pr, head)
            if reason:
                state.log("skipped", role=role, reason=reason)
                note(f"{session.issue.id}: {HANDOFF_NAMES[role]} skipped", reason)
                return self._advance(session, state, role, {"head": head})
        self._locate_work_path(session, pr, head)
        if role == "review":
            previous = read_findings(self._last_findings(state))
            prompt = reviewer_prompt(
                session,
                pr,
                head,
                state.round,
                previous,
                state.rulings,
                builder_replies(state_dirs(session)),
                self._stack_note(session, pr),
            )
        else:
            prompt = stage_prompt(role, session, pr, head, self._stack_note(session, pr))
        self._sessions.start_stage(
            session.issue.id,
            role,
            self._agent(role),
            prompt,
            disallowed=EDIT_TOOLS,
            round=state.round,
        )
        unchanged = came_from == "build" and state.awaiting_fix and head == state.review_head
        if came_from == "build" and state.awaiting_fix and not unchanged:
            self._fix_comment(session, state)
        state.same_head = state.same_head + 1 if unchanged else 0
        if role in LATER_STAGES:
            state.stage_runs[role] = state.stage_runs.get(role, 0) + 1
        state.stage = role
        session.stage = role
        state.review_head = head
        state.review_started_at = self._clock()
        state.stage_started_at = state.review_started_at
        state.awaiting_fix = False
        state.reviewer_restarts = 0
        state.cycle_restarts = 0
        state.reason = ""
        state.log("handoff", frm=came_from, to=role, round=state.round, head=head[:10])
        write_state(session.git_dir, state)
        note(
            f"{session.issue.id}: {HANDOFF_NAMES[came_from]} handed to {HANDOFF_NAMES[role]}",
            f"Round {state.round} on {head[:10]}, CI green."
            if role == "review"
            else f"On {head[:10]}, CI green.",
        )
        if role == "review":
            return f"review round {state.round} started"
        return f"{role} started"

    def _in_stage(self, session: Any, state: FactoryState, role: str) -> str:
        status = self._status(session, state)
        if status.get("ci") in FAILED_CI:
            return self._abandon_for_ci(session, state, role)
        if role != "review" and status.get("head") and status["head"] != state.review_head:
            return self._head_moved(session, state, role)
        result = read_result(state_dirs(session), role, state.review_started_at)
        if result is None:
            if self._on_trust_prompt(session):
                return self._flag_trust_prompt(session, role)
            slow = self._flag_slow_stage(session, state, role)
            if slow:
                return slow
            return self._restart_dead(session, state, role)
        self._clear_trust_flag(session)
        self._sessions.end_stage(session.issue.id)
        if result.verdict == "changes" and role in LATER_STAGES:
            numbers = self._wait_numbers(session, result, self._pr_url(session, state))
            if numbers:
                return self._wait_for_prs(session, state, role, result, numbers)
        if result.verdict == "changes" and role in LATER_STAGES and self._minor_only(result):
            state.log(role, verdict="pass", summary=result.summary, note="minor findings only")
            state.advisories.append(f"{HANDOFF_NAMES[role]}: {result.summary}")
            return self._advance(session, state, role, status)
        if result.verdict == "changes":
            return self._findings_round(session, state, role, result)
        if result.verdict == "escalate":
            return self._escalate(
                session, state, result.summary or f"the {HANDOFF_NAMES[role]} asked for a person"
            )
        if role == "review":
            return self._clean_round(session, state, result)
        state.log(role, verdict="pass", summary=result.summary)
        return self._advance(session, state, role, status)

    @staticmethod
    def _on_trust_prompt(session: Any) -> bool:
        """The stage session is sitting at Claude Code's "trust this folder" question, which no one answers."""
        tail = getattr(session.pty, "tail", None)
        if tail is None or not session.pty.is_alive():
            return False
        text = re.sub(r"\s+", "", ANSI.sub("", tail().decode("utf-8", errors="replace"))).lower()
        return "itrustthisfolder" in text

    def _flag_trust_prompt(self, session: Any, role: str) -> str:
        if str(getattr(session, "attention", "")).startswith(TRUST_FLAG):
            return ""
        where = getattr(session, "work_path", "") or session.worktree
        self._sessions.flag_attention(
            session.issue.id,
            f"{TRUST_FLAG} {where}: the {HANDOFF_NAMES[role]} cannot start until you answer it in its "
            "terminal (arrow down to Yes, then Enter). Claude remembers the answer for that repository.",
        )
        note(f"{session.issue.id}: {HANDOFF_NAMES[role]} is waiting on a trust prompt", str(where))
        return f"{role} is waiting for you to trust {where}"

    def _flag_slow_stage(self, session: Any, state: FactoryState, role: str) -> str:
        """A stage with no verdict long after it started, whatever the reason, is put in front of Elliot once."""
        attention = str(getattr(session, "attention", ""))
        if attention.startswith(TRUST_FLAG):
            self._clear_trust_flag(session)
        started = state.stage_started_at
        if (
            not started
            or self._clock() - started < STAGE_SLOW_SECONDS
            or attention.startswith(SLOW_FLAG)
        ):
            return ""
        minutes = int((self._clock() - started) // 60)
        self._sessions.flag_attention(
            session.issue.id,
            f"{SLOW_FLAG} from the {HANDOFF_NAMES[role]} after {minutes} minutes: look at its terminal.",
        )
        state.log("slow-stage", role=role, minutes=minutes)
        write_state(session.git_dir, state)
        note(
            f"{session.issue.id}: {HANDOFF_NAMES[role]} has no verdict after {minutes} minutes", ""
        )
        return f"{role} has run {minutes} minutes with no verdict"

    def _clear_trust_flag(self, session: Any) -> None:
        if str(getattr(session, "attention", "")).startswith((TRUST_FLAG, SLOW_FLAG)):
            self._sessions.flag_attention(session.issue.id, "")

    def _advance(self, session: Any, state: FactoryState, role: str, status: dict[str, Any]) -> str:
        after = PIPELINE.index(role) + 1
        if after < len(PIPELINE):
            return self._begin(session, state, PIPELINE[after], status["head"], role)
        return self._finish_pr(session, state, role)

    def _finish_pr(self, session: Any, state: FactoryState, came_from: str) -> str:
        """Every check passed on this PR: say so on it, then move to the next PR of the stack that has not been
        checked, or hand the ticket to the human when there is none."""
        pr = state.lead_pr or self._pr_url(session, state)
        if pr and pr not in state.prs_done:
            state.prs_done.append(pr)
        number = pr.rsplit("/", 1)[-1] if pr else ""
        self._queue_comment(state, f"handover-{number}", handover_comment(state), pr)
        prs = self._pr_view(session).get("prs") or []
        following = pick_pr(prs, state.prs_done)
        if following is not None and following.get("url") not in state.prs_done:
            state.stage = "build"
            session.stage = "build"
            state.awaiting_fix = False
            state.review_head = ""
            state.log("next-pr", frm=pr, to=following["url"])
            write_state(session.git_dir, state)
            self._sessions.persist_stage(session.issue.id, "build")
            note(f"{session.issue.id}: checks passed on {pr}", f"Next: {following['url']}")
            return f"checks passed on {pr}, moving to {following['url']}"
        return self._to_human(session, state, came_from, "every check passed")

    def _to_human(self, session: Any, state: FactoryState, came_from: str, why: str) -> str:
        state.stage = "human"
        session.stage = "human"
        state.log("handoff", frm=came_from, to="human")
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "human")
        note(f"{session.issue.id}: ready for you", why)
        return f"{why}, ready for human"

    def _head_moved(self, session: Any, state: FactoryState, role: str) -> str:
        self._sessions.end_stage(session.issue.id)
        state.stage = "build"
        session.stage = "build"
        state.clean = 0
        state.awaiting_fix = False
        state.review_head = ""
        state.reason = "the branch moved during checks"
        state.log("head-moved", during=role)
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        return f"branch moved during {role}, starting again from review"

    def _clean_round(self, session: Any, state: FactoryState, result: StageResult) -> str:
        state.clean += 1
        state.minor_loops = 0
        state.log("review", round=state.round, verdict="pass", summary=result.summary)
        if state.clean >= self._settings.factory_clean_rounds:
            status = self._status(session, state)
            return self._advance(session, state, "review", status)
        state.stage = "build"
        session.stage = "build"
        state.awaiting_fix = False
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        return f"clean round {state.clean}, going again"

    def _findings_round(
        self, session: Any, state: FactoryState, role: str, result: StageResult
    ) -> str:
        state.clean = 0
        state.cycles += 1
        state.log(
            role,
            round=state.round,
            verdict="changes",
            summary=result.summary,
            findings=result.findings_path,
        )
        cap = self._settings.factory_max_rounds + state.extra_rounds
        if role in LATER_STAGES and state.stage_runs.get(role, 0) >= MAX_STAGE_RUNS:
            return self._escalate(
                session,
                state,
                f"The {HANDOFF_NAMES[role]} has raised blocking findings on {state.stage_runs[role]} runs "
                f'of this PR: {result.summary}. Rule on it with factory.sh retry <issue> "<ruling>", or tell '
                "the builder to change it.",
            )
        if role == "review" and self._minor_only(result):
            state.minor_loops += 1
            if state.minor_loops > MAX_MINOR_LOOPS:
                return self._escalate(
                    session,
                    state,
                    f"{state.minor_loops} review rounds in a row found only minor things: {result.summary}",
                )
        if state.same_head >= 1:
            replies = builder_replies(state_dirs(session), 900)
            return self._escalate(
                session,
                state,
                f"The builder declined a finding and pushed nothing, and the {HANDOFF_NAMES[role]} still "
                f"raises it: {result.summary}. Builder's reply: {replies or '(none recorded)'}. "
                f'Rule on it with factory.sh retry <issue> "<ruling>", or tell the builder to change it.',
            )
        if role == "review" and state.pr_round >= cap:
            return self._escalate(
                session,
                state,
                f"{state.round} review rounds and still finding things: {result.summary}",
            )
        if state.cycles > cap + 3:
            return self._escalate(
                session,
                state,
                f"{state.cycles} rounds of findings across the checks: {result.summary}",
            )
        state.stage = "build"
        session.stage = "build"
        state.awaiting_fix = True
        state.fix_sent_at = self._clock()
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        self._sessions.wake(
            session.issue.id, fix_prompt(role, state.round, result), ignore_cap=True
        )
        state.log("handoff", frm=role, to="build", round=state.round)
        write_state(session.git_dir, state)
        note(
            f"{session.issue.id}: {HANDOFF_NAMES[role]} handed findings to Builder",
            result.summary or f"Round {state.round}.",
        )
        return f"findings sent to builder from {role}, round {state.round}"

    def _abandon_for_ci(self, session: Any, state: FactoryState, role: str) -> str:
        self._sessions.end_stage(session.issue.id)
        state.stage = "build"
        session.stage = "build"
        if role == "review":
            state.round = max(0, state.round - 1)
            state.pr_round = max(0, state.pr_round - 1)
        state.clean = 0
        state.awaiting_fix = False
        state.review_head = ""
        state.reason = f"CI went red during {role}"
        state.log("ci-red", during=role)
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "build")
        note(
            f"{session.issue.id}: CI failed during {role}",
            "The check was dropped. The builder is told about the failing job.",
        )
        return f"CI red, {role} dropped"

    def wake_stages(self, skip: set[str] | None = None) -> list[str]:
        """The Mac woke: tell every live stage session that has not recorded a verdict, and every builder fixing
        findings, to carry on. Which stage each ticket is on is already saved in Cycle, so nothing is lost."""
        skip = skip or set()
        nudged: list[str] = []
        for session in self._sessions.all():
            issue_id = session.issue.id
            if (
                not session.factory
                or session.finished
                or session.stopped
                or issue_id in skip
                or not session.pty.is_alive()
            ):
                continue
            state = read_state(session.git_dir)
            role = session.stage or state.stage
            if role in PIPELINE:
                if (
                    read_result(state_dirs(session), role, state.review_started_at) is not None
                    or not session.stage_live
                ):
                    continue
                session.send(text=STAGE_WAKE_NOTE.format(name=HANDOFF_NAMES[role], role=role))
            elif role == "build" and state.awaiting_fix:
                session.send(text=BUILD_WAKE_NOTE)
            else:
                continue
            nudged.append(f"{issue_id} ({role})")
            note(f"{issue_id} nudged after the Mac woke", f"It was on the {role} stage.")
        return nudged

    def _restart_dead(self, session: Any, state: FactoryState, role: str) -> str:
        if session.pty.is_alive():
            return ""
        if getattr(session, "asleep", False):
            if state.cycle_restarts >= MAX_CYCLE_RESTARTS:
                return self._escalate(
                    session,
                    state,
                    f"the {HANDOFF_NAMES[role]} session was stopped by Cycle {state.cycle_restarts} times",
                )
            state.cycle_restarts += 1
        elif state.reviewer_restarts >= MAX_REVIEWER_RESTARTS:
            return self._escalate(
                session,
                state,
                f"the {HANDOFF_NAMES[role]} session ended twice without a verdict",
            )
        else:
            state.reviewer_restarts += 1
        status = self._status(session, state)
        head = status.get("head") or state.review_head
        pr = self._pr_url(session, state)
        self._locate_work_path(session, pr, head)
        if role == "review":
            prompt = reviewer_prompt(
                session,
                pr,
                head,
                state.round,
                "",
                state.rulings,
                stack=self._stack_note(session, pr),
            )
        else:
            prompt = stage_prompt(role, session, pr, head, self._stack_note(session, pr))
        self._sessions.start_stage(
            session.issue.id,
            role,
            self._agent(role),
            prompt,
            disallowed=EDIT_TOOLS,
            round=state.round,
            resume_note=STAGE_RESUME_NOTE.format(name=HANDOFF_NAMES[role], role=role)
            if getattr(session, "asleep", False)
            else "",
        )
        state.review_started_at = self._clock()
        state.log("stage-restart", role=role, round=state.round)
        write_state(session.git_dir, state)
        return f"{role} restarted"

    def _escalate(self, session: Any, state: FactoryState, reason: str) -> str:
        self._sessions.end_stage(session.issue.id)
        if state.stage in (*PIPELINE, "build"):
            state.stopped_on = state.stage
        state.stage = "escalated"
        session.stage = "escalated"
        state.reason = reason
        state.log("escalated", reason=reason)
        write_state(session.git_dir, state)
        self._sessions.persist_stage(session.issue.id, "escalated")
        self._sessions.flag_attention(session.issue.id, f"Factory needs you: {reason}")
        note(f"{session.issue.id} needs you: factory stopped", reason)
        if self._on_escalate is not None:
            self._on_escalate(session, reason)
        return f"escalated: {reason}"

    @staticmethod
    def _last_findings(state: FactoryState) -> str:
        for entry in reversed(state.history):
            if entry.get("event") in PIPELINE and entry.get("findings"):
                return str(entry["findings"])
        return ""

    def _pr_url(self, session: Any, state: FactoryState | None = None) -> str:
        prs = self._pr_view(session).get("prs") or []
        done = (state or read_state(session.git_dir)).prs_done
        pick = pick_pr(prs, done)
        return str(pick["url"]) if pick else session.progress().pr_url

    def _status(self, session: Any, state: FactoryState | None = None) -> dict[str, Any]:
        """The status of the PR being checked: the ticket's lead PR as the view reports it, or the figures the
        view keeps for each other PR of the stack."""
        view = self._pr_view(session)
        prs = view.get("prs") or []
        entry = pick_pr(prs, (state or read_state(session.git_dir)).prs_done)
        live = live_prs(prs)
        if entry is None or not live or entry is live[0]:
            return status_of(view)
        if not view.get("hasPr") or not entry.get("open", True):
            return {}
        return {
            "open": True,
            "head": entry.get("head", ""),
            "ci": entry.get("ci", ""),
            "draft": bool(entry.get("draft")),
            "conflicting": bool(entry.get("conflicting")),
            "labels": list(entry.get("labels") or []),
            "approved": bool(entry.get("approved")),
        }
