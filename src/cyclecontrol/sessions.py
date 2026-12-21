"""Builder sessions: one claude process per issue, each in its own worktree."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from cyclecontrol import journal, locks, stackctl
from cyclecontrol import regression as regression_module
from cyclecontrol import report as report_module
from cyclecontrol.activity import (
    TranscriptReader,
    builder_transcript,
    is_builder_transcript,
    newest_transcript,
    project_dir,
    span,
    write_demo_transcript,
)
from cyclecontrol.broadcast import PendingMessages, with_pending
from cyclecontrol.busy import WATCHER
from cyclecontrol.comments import REPO_MERGE_LABELS
from cyclecontrol.config import Settings, TeamConfig
from cyclecontrol.factory import BUILDER_NOTE
from cyclecontrol.linear import dispatch_hold
from cyclecontrol.models import Health, Issue, Mode, Progress
from cyclecontrol.progress import progress_stamp, read_progress
from cyclecontrol.pty import PtySession, SleepingPty, latest_line
from cyclecontrol.sessionlog import (
    builder_conversation_id,
    new_session_id,
    read_sessions,
    record_session,
    stage_session_ids,
    tag_name,
)
from cyclecontrol.statedirs import state_dirs, write_everywhere
from cyclecontrol.worktrees import (
    WorktreeError,
    ensure_worktree,
    ensure_worktree_for_branch,
    git_dir,
    needs_provision,
    provision,
    remote_sha,
)

logger = logging.getLogger(__name__)

REMIND_AFTER_SECONDS = 300
NUDGE_AFTER_SECONDS = 20
NUDGE_WINDOW = 1500
MAX_NUDGES = 3
FORGET_FINISHED_AFTER_SECONDS = 14 * 86400
CUT_OFF = re.compile(
    r"API Error: ?[^\n]*(went to sleep mid-response|may be incomplete|timed out|connection error|"
    r"network|ECONNRESET|fetch failed|overloaded|529|5\d\d)",
    re.IGNORECASE,
)
CUT_OFF_NOTE = (
    "Your last response was cut off by an API error, most likely because the Mac slept. "
    "Nothing else has changed. Carry on from where you left off: check what you last did "
    "(git status, the PR, any half-finished edit) and finish it, unless you were waiting on Elliot's answer."
)
SPECIAL_KEYS = {"enter": b"\r", "esc": b"\x1b"}

LANES: dict[Mode, str] = {
    "plan": "Plan-first: stop after your plan, show it to Elliot and wait for his approval before the breakdown.",
    "auto": "Autopilot: carry on through every phase and stop when the PR is green.",
}


def health_of(
    is_alive: bool, phase: str, idle_seconds: float, waiting_after: float, busy: bool = False
) -> Health:
    """What the dashboard shows as the row's dot."""
    if not is_alive:
        return "done"
    if phase == "human":
        return "waiting"
    return "waiting" if idle_seconds >= waiting_after and not busy else "working"


LOST_CONVERSATION = (
    "Your earlier conversation for this issue could not be found, so you are starting fresh in a worktree that may already hold work. "
    "Before anything else read the git dir's spp-phase.json and spp-plan.json, `git log` and `git status`, and any branches or worktrees the "
    "plan lists. Carry on from where the work stands; do not redo finished work.\n\n"
)


CI_GREEN_NOTE = (
    "CI is green on PR #{number} and you are still in the ci phase. Finish the step now: run `just worktree-down`, "
    're-read the PR\'s comments and reviews once more, handle anything new, then `phase.sh human "<PR url>"` '
    "listing every PR of the stack, so Elliot can approve. Do not wait for anything else."
)

MEMORY_NUDGE_AFTER_SECONDS = 600
MAX_MEMORY_NUDGES = 3
MEMORY_KILL_NOTE = (
    "About {minutes} minutes ago {step} was killed because the Mac was critically low on memory. Memory has had "
    "time to recover, and Elliot asks you to retry now: retry the smallest failed step once, one container job "
    "at a time (no parallel docker or compose jobs, nothing else heavy running alongside). "
    "If it is killed again, stop and say so; do not retry a second time."
)
PROCESS_KILLED = "the builder process itself"

RESUME_NOTE = (
    "Cycle Control was restarted and your session was reopened. Carry on from where you left off: "
    "check the phase and what you were doing, and continue unless you were waiting on Elliot's answer."
)


def with_stack_note(note: str, stack: str) -> str:
    """Tell a waking builder its Docker stack was stopped while it slept and how to start it, if it has one."""
    if not stack:
        return note
    return (note or RESUME_NOTE) + stackctl.STACK_NOTE.format(stack=stack)


def resume_choice(worktree: Path, resume: bool, resume_id: str) -> tuple[bool, str, bool]:
    """Resume only when there is a conversation to resume. Returns (resume, resume_id, conversation_lost)."""
    if not resume or resume_id:
        return resume, resume_id, False
    if newest_transcript(worktree) is None:
        return False, "", True
    return True, "", False


PR_OPEN_PHASES = ("pr", "ci", "human")
ANSI_CODES = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]|\x1b\][^\x07]*\x07")
CURSOR_FORWARD = re.compile(r"\x1b\[(\d*)C")


def screen_text(raw: bytes) -> str:
    """The terminal bytes as plain text. Claude Code draws runs of spaces as cursor-forward codes,
    so those become spaces first, or words run together and nothing matches."""
    text = raw.decode("utf-8", errors="replace")
    text = CURSOR_FORWARD.sub(lambda m: " " * int(m.group(1) or 1), text)
    return ANSI_CODES.sub("", text)


PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")


RESTORE_LOCK_WAIT_SECONDS = 30.0
RESTORE_LOCK_RETRY_SECONDS = 1.0


def changed_files(worktree: Path, base: str) -> set[str]:
    """Files a worktree has changed against its base: committed since the merge base plus uncommitted."""
    found: set[str] = set()
    for args in (["diff", "--name-only", f"origin/{base}...HEAD"], ["diff", "--name-only", "HEAD"]):
        try:
            result = subprocess.run(
                ["git", "-C", str(worktree), *args],
                check=False,
                capture_output=True,
                text=True,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            found.update(line for line in result.stdout.splitlines() if line.strip())
    return found


def sibling_warning(issue: Issue, own_files: set[str], siblings: dict[str, set[str]]) -> str:
    """Name the live builders already editing files this ticket names or this builder has changed."""
    text = f"{issue.title}\n{issue.description}"
    parts: list[str] = []
    for sibling, files in sorted(siblings.items()):
        shared = sorted(
            f
            for f in files
            if f in own_files or f in text or (len(Path(f).stem) >= 5 and Path(f).stem in text)
        )
        if shared:
            more = f" and {len(shared) - 4} more" if len(shared) > 4 else ""
            parts.append(f"{sibling} ({', '.join(shared[:4])}{more})")
    if not parts:
        return ""
    return (
        "Another live builder is changing the same files: "
        + "; ".join(parts)
        + ". Expect conflicts; consider stacking."
    )


class UnmappedTeamError(RuntimeError):
    pass


class NotYoursError(RuntimeError):
    """The issue is assigned to someone else; a builder only starts on it when told to."""


def builder_prompt(issue: Issue, worktree: Path, mode: Mode, base: str) -> str:
    return (
        f"Build Linear issue {issue.id}: {issue.title}\n{issue.url}\n"
        f"You are in the worktree {worktree} on branch {issue.branch}. "
        f"Base branch: {base}. Branch from origin/{base}, rebase onto it and open your PR with --base {base}. "
        f"{LANES[mode]}"
    )


def stage_argv(
    settings: Settings,
    agent: str,
    prompt: str,
    disallowed: tuple[str, ...] = (),
    session_id: str = "",
    name: str = "",
    resume_id: str = "",
) -> list[str]:
    """The command for a factory stage session: a fresh conversation under `agent`, or the earlier one when
    `resume_id` is given, with `disallowed` tools off."""
    argv = [settings.claude_bin, "--agent", agent]
    if settings.skip_permissions:
        argv.append("--dangerously-skip-permissions")
    if settings.claude_model:
        argv += ["--model", settings.claude_model]
    if resume_id:
        argv += ["--resume", resume_id]
    else:
        if session_id:
            argv += ["--session-id", session_id]
        if name:
            argv += ["--name", name]
    argv.append(prompt)
    if disallowed:
        argv += ["--disallowedTools", ",".join(disallowed)]
    return argv


def builder_argv(
    settings: Settings,
    team: TeamConfig,
    prompt: str,
    resume: bool,
    resume_id: str = "",
    resume_note: str = "",
    session_id: str = "",
    name: str = "",
) -> list[str]:
    argv = [settings.claude_bin, "--agent", team.agent]
    if settings.skip_permissions:
        argv.append("--dangerously-skip-permissions")
    if settings.claude_model:
        argv += ["--model", settings.claude_model]
    if resume:
        argv += ["--resume", resume_id] if resume_id else ["--continue"]
        if resume_note:
            argv.append(resume_note)
    else:
        if session_id:
            argv += ["--session-id", session_id]
        if name:
            argv += ["--name", name]
        argv.append(prompt)
    return argv


def drop_truncated(links: list[str]) -> list[str]:
    """Drop a link that is a prefix of another (a wrapped line cut pull/36269 down to pull/36)."""
    return [u for u in links if not any(o != u and o.startswith(u) for o in links)]


def is_subsequence(short: str, full: str) -> bool:
    letters = iter(full)
    return all(ch in letters for ch in short)


def prefer_recorded(scraped: list[str], recorded: list[str]) -> list[str]:
    """Drop a scraped link that is a garbled copy of a recorded one.

    The terminal screen can lose letters (AgentSftware/street-prtner-platform), so a scraped link with the
    same PR number as a recorded one, but a different repo, is the recorded link misread."""
    numbers = {u.rsplit("/", 1)[1]: u for u in recorded}
    return [u for u in scraped if numbers.get(u.rsplit("/", 1)[1], u) == u]


STAGE_REVIEWERS = frozenset({"review", "intent", "blast", "security"})


@dataclass
class Session:
    issue: Issue
    mode: Mode
    worktree: Path
    git_dir: Path
    pty: PtySession
    started_at: float = field(default_factory=time.time)
    was_waiting: bool = False
    waiting_since: float | None = None
    label_done: bool = False
    slack_link: str = ""
    labelled: list[str] = field(default_factory=list)
    slack_links: dict[str, str] = field(default_factory=dict)
    approved: bool = False
    reminded: bool = False
    stopped: bool = False
    base: str = ""
    base_sha: str = ""
    attention: str = ""
    conflict_key: tuple = ()
    transcript_home: Path | None = None
    asleep: bool = False
    stack: str = ""
    origin: str = ""
    factory: bool = False
    stage: str = ""
    builder_session_id: str = ""
    work_path: str = ""
    limit_nudged_at: float = 0.0
    report: dict = field(default_factory=dict)
    regression: dict = field(default_factory=dict)
    finished: bool = False
    finished_at: float = 0.0
    nudged_at: float = 0.0
    nudges: int = 0
    ci_nudged_at: float = 0.0
    _origin_repo: str | None = field(default=None, init=False, repr=False, compare=False)
    _chat_links: tuple | None = field(default=None, init=False, repr=False, compare=False)
    ci_nudges: int = 0
    ci_escalated: bool = False
    memory_kill_handled: str = ""
    memory_nudges: int = 0
    memory_nudge_phase: str = ""
    memory_escalated: bool = False
    cut_off_logged_at: float | None = None
    ticket_seen_at: float = 0.0
    sibling_warning: str = ""
    _reader: TranscriptReader | None = None
    _progress: tuple[tuple, Progress] | None = None

    @property
    def checkout(self) -> Path:
        """Where the PR's code really is: the located checkout, else the team's worktree path."""
        return Path(self.work_path) if self.work_path else self.worktree

    def reader(self) -> TranscriptReader | None:
        path = newest_transcript(self.worktree, self.transcript_home)
        if path is None:
            return None
        if self._reader is None or self._reader.path != path:
            self._reader = TranscriptReader(path)
        self._reader.refresh()
        return self._reader

    def outcome(self, waiting_after: float) -> str:
        if not self.pty.is_alive():
            if self.finished:
                return "finished"
            if self.asleep:
                return "sleeping"
        if self.attention and self.pty.is_alive():
            return "waiting"
        health = self.health(waiting_after)
        if health == "done" and not self.stopped:
            return "failed" if self.pty.exit_status() not in (0, None) else "ended"
        return health

    def activity(self, waiting_after: float) -> dict:
        reader = self.reader()
        if reader is None:
            return {"feed": [], "question": None}
        waiting = self.health(waiting_after) == "waiting"
        return {"feed": reader.feed(), "question": reader.question(waiting)}

    @property
    def stage_live(self) -> bool:
        """A factory reviewer, not the builder, is the live process on this ticket."""
        return self.factory and self.stage in STAGE_REVIEWERS and self.pty.is_alive()

    def send(self, text: str = "", key: str = "") -> None:
        if key:
            self.pty.write(SPECIAL_KEYS.get(key, key[:1].encode()))
            return
        if text.strip():
            self.pty.write(text.encode())
            threading.Timer(0.2, self.pty.write, args=(b"\r",)).start()

    def pr_url_from_chat(self) -> str:
        """The PR link the builder last printed, for builders that opened one without moving to the PR phase."""
        links = self.pr_urls_from_chat()
        return links[-1] if links else ""

    def _origin_repo_name(self) -> str:
        if self._origin_repo is None:
            try:
                out = subprocess.run(
                    ["git", "--git-dir", str(self.git_dir), "config", "--get", "remote.origin.url"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                    check=False,
                ).stdout.strip()
            except (OSError, subprocess.SubprocessError):
                out = ""
            match = re.search(r"github\.com[:/]([\w.-]+/[\w.-]+?)(?:\.git)?$", out)
            self._origin_repo = match.group(1) if match else ""
        return self._origin_repo

    def _known_repos(self) -> set[str]:
        repos = set(REPO_MERGE_LABELS)
        origin = self._origin_repo_name()
        if origin:
            repos.add(origin)
        for url in self.labelled:
            match = re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/", url)
            if match:
                repos.add(match.group(1))
        return repos

    def _garbled(self, url: str) -> bool:
        """The terminal can drop letters from a link (AgentSftware/street-prtner-platform): a repo that is
        a known repo with letters missing is that repo misread, not another repo."""
        match = re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/", url)
        if not match:
            return False
        repo = match.group(1)
        if repo in REPO_MERGE_LABELS:
            return False
        known = self._known_repos()
        if repo in known:
            return False
        return any(is_subsequence(repo, other) for other in known)

    def pr_urls_from_chat(self) -> list[str]:
        """Every distinct PR link the builder printed, in the order it first printed them: a stack prints several."""
        key = (self.pty.last_output, tuple(self.labelled), self.git_dir)
        if self._chat_links is not None and self._chat_links[0] == key:
            return list(self._chat_links[1])
        text = screen_text(self.pty.tail())
        links = [u for u in dict.fromkeys(PR_LINK.findall(text)) if not self._garbled(u)]
        result = drop_truncated(links)
        self._chat_links = (key, result)
        return list(result)

    def pr_urls(self) -> list[str]:
        recorded = PR_LINK.findall(self.progress().pr_url)
        links = prefer_recorded(self.pr_urls_from_chat(), recorded)
        return drop_truncated(links + [u for u in recorded if u not in links])

    def live_activity(self) -> str:
        if not self.pty.is_alive():
            return ""
        reader = self.reader()
        tool = reader.latest_tool() if reader else ""
        if not tool:
            return ""
        age = max(0, int(time.time() - self.pty.last_output))
        return f"{tool} · {span(age)}"[:70]

    def progress(self) -> Progress:
        dirs = state_dirs(self)
        stamp = progress_stamp(dirs)
        if self._progress is None or self._progress[0] != stamp:
            self._progress = (stamp, read_progress(dirs))
        return self._progress[1]

    def health(self, waiting_after: float) -> Health:
        idle = time.time() - self.pty.last_output
        return health_of(
            self.pty.is_alive(),
            self.progress().phase,
            idle,
            waiting_after,
            idle >= waiting_after and WATCHER.running(getattr(self.pty, "pid", 0)),
        )

    def summary(self, waiting_after: float) -> dict:
        progress = self.progress()
        return {
            "id": self.issue.id,
            "title": self.issue.title,
            "url": self.issue.url,
            "mode": self.mode,
            "health": self.health(waiting_after),
            "idleSeconds": int(time.time() - self.pty.last_output),
            "outcome": self.outcome(waiting_after),
            "origin": self.origin,
            "activity": self.live_activity(),
            "phase": progress.phase,
            "note": progress.note,
            "summary": progress.summary,
            "plan": [step.__dict__ for step in progress.plan],
            "gateBlocks": progress.gate_blocks,
            "gateWarns": progress.gate_warns,
            "reviewFindings": progress.review_findings,
            "gates": progress.gates,
            "review": progress.review,
            "prUrl": progress.pr_url or self.pr_url_from_chat(),
            "approved": self.approved,
            "slackLink": self.slack_link,
            "slackLinks": self.slack_links,
            "base": self.base,
            "attention": self.attention,
            "sleeping": self.asleep and not self.pty.is_alive(),
            "finished": self.finished,
            "latest": latest_line(self.pty.tail()),
            "worktree": str(self.worktree),
            "siblingWarning": self.sibling_warning,
            "report": self.report,
            "regression": regression_module.summarise(self.regression),
        }


def read_registry(path: Path) -> dict[str, list[dict]]:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return {"sessions": [], "queue": []}
    if isinstance(data, list):
        return {"sessions": [e for e in data if isinstance(e, dict)], "queue": []}
    if not isinstance(data, dict):
        return {"sessions": [], "queue": []}
    return {
        "sessions": [e for e in data.get("sessions", []) if isinstance(e, dict)],
        "queue": [e for e in data.get("queue", []) if isinstance(e, dict)],
    }


def write_registry(path: Path, sessions: list[dict], queue: list[dict] | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"sessions": sessions, "queue": queue or []}, indent=2) + "\n")


def flags_of(session: Session) -> dict:
    return {
        "labelDone": session.label_done,
        "slackLink": session.slack_link,
        "labelled": session.labelled,
        "slackLinks": session.slack_links,
        "approved": session.approved,
        "finished": session.finished,
        "finishedAt": session.finished_at,
        "stack": session.stack,
        "origin": session.origin,
        "factory": session.factory,
        "stage": session.stage,
        "builderSessionId": session.builder_session_id,
        "workPath": session.work_path,
        "report": session.report,
        "regression": session.regression,
        "memoryKillHandled": session.memory_kill_handled,
        "memoryNudges": session.memory_nudges,
        "memoryNudgePhase": session.memory_nudge_phase,
        "memoryEscalated": session.memory_escalated,
    }


def memory_kill_of(session: Session) -> dict[str, str] | None:
    """The low-memory kill that ended the builder's last turn, as {key, step}, or None.

    The transcript is the reliable record: Claude Code writes a task notification when it reaps a background
    command for memory ("critically low on memory"), and a container job killed by the OOM killer comes back as
    "Exit code 137". A new prompt clears it, so only the turn the builder stopped on counts. A builder whose own
    process died of SIGKILL (exit 137 from a shell) was most likely killed by macOS for memory too."""
    reader = session.reader()
    kill = reader.memory_kill if reader else None
    if kill:
        return {"key": f"transcript:{kill['at']}:{kill['step']}", "step": kill["step"]}
    if session.pty.is_alive() or session.asleep:
        return None
    signal = getattr(session.pty, "exit_signal", lambda: None)()
    if signal == 9 or session.pty.exit_status() == 137:
        return {
            "key": f"process:{session.pty.pid}:{session.pty.last_output}",
            "step": PROCESS_KILLED,
        }
    return None


class SessionManager:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self.pending = PendingMessages(settings.state_path.with_name("pending-messages.json"))
        self._sessions: dict[str, Session] = {}
        self._queue: list[dict] = []
        self.errors: dict[str, str] = {}
        self._nuked: set[str] = set()
        self.status_of: Callable[[str], str | None] | None = None
        self.fresh_issue: Callable[[Issue], Issue] | None = None

    def hold_reason(self, issue: Issue, base: str = "") -> str:
        """Why the ticket must not start yet, judged on the freshest Linear data the board has."""
        current = self.fresh_issue(issue) if self.fresh_issue else issue
        current = current or issue
        return dispatch_hold(current, self.status_of, self._stacked_blockers(current, base))

    def _stacked_blockers(self, issue: Issue, base: str) -> frozenset[str]:
        """Blockers whose own builder works on the branch this ticket is stacked on."""
        if not base:
            return frozenset()
        found = set()
        for blocker in issue.blocked_by:
            owner = self._sessions.get(blocker.id)
            if owner is not None and (
                owner.issue.branch == base or blocker.id.lower() in base.lower()
            ):
                found.add(blocker.id)
        return frozenset(found)

    def mark_ticket_seen(self, issue_id: str, when: float | None = None) -> None:
        """Record that the builder was just given the ticket's current text."""
        session = self._sessions.get(issue_id)
        if session is not None:
            session.ticket_seen_at = time.time() if when is None else when

    def ticket_seen_at(self, issue_id: str) -> float:
        session = self._sessions.get(issue_id)
        return session.ticket_seen_at if session else 0.0

    def get(self, issue_id: str) -> Session | None:
        return self._sessions.get(issue_id)

    def all(self) -> list[Session]:
        return list(self._sessions.values())

    def _team(self, issue: Issue) -> TeamConfig:
        team = self._settings.team_for(issue.team)
        if team is None:
            raise UnmappedTeamError(f"No repo mapped for team {issue.team}.")
        return team

    def clear_attention(self, issue_id: str) -> None:
        """You resolved the conflict yourself: take the conflicting target as the new base."""
        session = self._sessions.get(issue_id)
        if session is None:
            return
        if session.conflict_key:
            session.base, session.base_sha = session.conflict_key
            self._write_base(session)
        session.attention, session.conflict_key = "", ()
        self._persist()

    @staticmethod
    def _write_base(session: Session) -> None:
        try:
            write_everywhere(session, "spp-base", f"origin/{session.base}\n")
        except OSError:
            logger.warning("Could not write the base file for %s", session.issue.id)

    def counted(self) -> list[Session]:
        """Builders that hold containers: alive and not waiting for review at the human phase."""
        return [s for s in self.all() if s.pty.is_alive() and s.progress().phase != "human"]

    def live(self) -> list[Session]:
        """Every builder with a claude process, whatever its phase."""
        return [s for s in self.all() if s.pty.is_alive()]

    def reviewing(self) -> list[Session]:
        """Live builders that have handed the PR over: they only answer review comments and unblock the merge
        queue, which is light work, so they do not take one of the working slots."""
        return [s for s in self.live() if s.progress().phase == "human"]

    def is_review_builder(self, issue_id: str) -> bool:
        session = self._sessions.get(issue_id)
        return bool(session and session.progress().phase == "human")

    def slot_free(self, review: bool = False) -> bool:
        """A working slot, or for a builder that is only reviewing, room under the (separate) review ceiling."""
        if review:
            return len(self.reviewing()) < self._settings.max_review_builders
        return (
            len(self.counted()) < self._settings.max_builders
            and len(self.live()) - len(self.reviewing()) < self._settings.max_live_builders
        )

    def queued_ids(self) -> set[str]:
        return {entry["issue"]["id"] for entry in self._queue}

    def queue_view(self) -> list[dict]:
        return [
            {
                "id": e["issue"]["id"],
                "title": e["issue"].get("title", ""),
                "base": e.get("base", ""),
                "position": i + 1,
                "hold": e.get("hold", ""),
            }
            for i, e in enumerate(self._queue)
        ]

    def request_start(
        self,
        issue: Issue,
        mode: Mode,
        base: str = "",
        resume: bool = False,
        flags: dict | None = None,
        resume_id: str = "",
        prompt: str = "",
        force: bool = False,
        ignore_cap: bool = False,
    ) -> str:
        """Start now if a slot is free (or ignore_cap), else queue. Returns started, queued or running."""
        if issue.id in self._nuked:
            return "nuked"
        existing = self._sessions.get(issue.id)
        if existing and existing.pty.is_alive():
            return "running"
        if issue.id in self.queued_ids():
            if not (ignore_cap or force):
                return "queued"
            self._queue = [e for e in self._queue if e["issue"]["id"] != issue.id]
        if issue.assignee and not issue.is_mine and not (force or resume or existing):
            raise NotYoursError(f"{issue.id} is assigned to {issue.assignee}.")
        team = self._team(issue)
        hold = "" if (force or resume or existing) else self.hold_reason(issue, base)
        if hold:
            self._hold(issue, mode, base or team.base_branch, flags, prompt, hold)
            return "held"
        if ignore_cap or self.slot_free(review=resume and self.is_review_builder(issue.id)):
            self.start(
                issue,
                mode,
                resume=resume,
                base=base,
                flags=flags,
                resume_id=resume_id,
                prompt=prompt,
            )
            return "started"
        self._queue.append(
            {
                "issue": asdict(issue),
                "mode": mode,
                "base": base or team.base_branch,
                "resume": resume,
                "flags": flags or {},
                "resumeId": resume_id,
                "prompt": prompt,
                "force": force,
            }
        )
        self._persist()
        return "queued"

    def _hold(
        self, issue: Issue, mode: Mode, base: str, flags: dict | None, prompt: str, reason: str
    ) -> None:
        """Keep the ticket in the queue with the reason shown; drain starts it once the reason is gone."""
        self._queue.append(
            {
                "issue": asdict(issue),
                "mode": mode,
                "base": base,
                "resume": False,
                "flags": flags or {},
                "resumeId": "",
                "prompt": prompt,
                "hold": reason,
            }
        )
        journal.note(f"{issue.id} held", reason)
        self._persist()

    def _release_holds(self) -> None:
        """Re-judge every held entry; one whose reason is gone becomes an ordinary queued entry."""
        for entry in self._queue:
            if not entry.get("hold"):
                continue
            issue = Issue.from_dict(entry["issue"])
            if self.fresh_issue:
                issue = self.fresh_issue(issue) or issue
                entry["issue"] = asdict(issue)
            entry["hold"] = self.hold_reason(issue, entry.get("base", ""))
            if not entry["hold"]:
                journal.note(f"{issue.id} released", "Its blockers are done, so it can start.")

    def revive_for_comments(self, issue: Issue, mode: Mode, base: str, branch: str) -> str:
        """Bring an ended builder back to handle review feedback: worktree, provisioning, then resume."""
        team = self._team(issue)
        worktree = ensure_worktree_for_branch(team, issue, branch)
        if needs_provision(worktree):
            provision(worktree)
        found = newest_transcript(worktree)
        return self.request_start(
            issue, mode, base=base, resume=True, resume_id=found.stem if found else ""
        )

    def start_fresh_for_pr(self, issue: Issue, mode: Mode, base: str, prompt: str) -> str:
        """A new builder in the worktree when the old conversation cannot be resumed."""
        return self.request_start(issue, mode, base=base, prompt=prompt)

    def drain(self) -> list[str]:
        """Start queued builders while slots are free."""
        started: list[str] = []
        changed = False
        self._release_holds()
        while self._queue:
            index = next(
                (
                    i
                    for i, e in enumerate(self._queue)
                    if not e.get("hold")
                    and self.slot_free(
                        review=bool(e.get("resume")) and self.is_review_builder(e["issue"]["id"])
                    )
                ),
                None,
            )
            if index is None:
                break
            entry = self._queue.pop(index)
            changed = True
            issue = Issue.from_dict(entry["issue"])
            try:
                self.start(
                    issue,
                    entry["mode"],
                    resume=entry.get("resume", False),
                    base=entry.get("base", ""),
                    flags=entry.get("flags"),
                    resume_id=entry.get("resumeId", ""),
                    prompt=entry.get("prompt", ""),
                )
                started.append(issue.id)
            except Exception as failure:
                logger.exception("Could not start queued %s", issue.id)
                self.errors[issue.id] = str(failure)
        if changed:
            self._persist()
        return started

    def cancel_queued(self, issue_id: str) -> None:
        self._queue = [e for e in self._queue if e["issue"]["id"] != issue_id]
        self._persist()

    def start(
        self,
        issue: Issue,
        mode: Mode,
        resume: bool = False,
        base: str = "",
        flags: dict | None = None,
        resume_id: str = "",
        prompt: str = "",
    ) -> Session:
        existing = self._sessions.get(issue.id)
        if existing and existing.pty.is_alive():
            return existing
        team = self._team(issue)
        base = base or team.base_branch
        if self._settings.demo:
            session = self._start_demo(issue, mode, base)
            self._apply_flags(session, flags)
            return session
        worktree = ensure_worktree(team, issue, base)
        resume, resume_id, lost = resume_choice(worktree, resume, resume_id)
        factory = bool((flags or {}).get("factory")) or bool(existing and existing.factory)
        if not existing and not (flags and "factory" in flags):
            factory = self._settings.factory
        if existing:
            self._fix_builder_id(existing)
        if (
            resume_id
            and existing
            and factory
            and resume_id in stage_session_ids(self._settings, issue.id)
        ):
            resume_id = existing.builder_session_id
        if resume and not resume_id and existing and existing.builder_session_id:
            resume_id = existing.builder_session_id
        resume_note = prompt if resume else ""
        if resume and self._settings.sleep_stacks and not self._settings.demo:
            known_stack = (existing.stack if existing else "") or (flags or {}).get("stack", "")
            resume_note = with_stack_note(resume_note, known_stack)
        prompt = prompt or builder_prompt(issue, worktree, mode, base) + (
            BUILDER_NOTE if factory else ""
        )
        if lost:
            logger.warning("No conversation to resume for %s; starting fresh", issue.id)
            prompt = LOST_CONVERSATION + prompt
        gitdir = git_dir(worktree)
        locks.acquire(gitdir, worktree, issue.id)
        conversation = "" if resume else new_session_id()
        label = tag_name(issue.id, "builder") if factory else ""
        pty = PtySession(
            builder_argv(
                self._settings,
                team,
                prompt,
                resume,
                resume_id,
                resume_note,
                conversation if factory else "",
                label,
            ),
            str(worktree),
            env={"SPP_BASE": f"origin/{base}", **({"SPP_FACTORY": "1"} if factory else {})},
        )
        try:
            pty.start()
        except BaseException:
            locks.release(gitdir)
            raise
        locks.set_pid(gitdir, pty.pid)
        if factory and (conversation or resume_id):
            record_session(
                self._settings,
                session_id=conversation or resume_id,
                name=label,
                role="builder",
                ticket=issue.id,
                worktree=worktree,
                agent=team.agent,
                kind="resume" if resume else "start",
            )
        session = Session(
            issue,
            mode,
            worktree,
            gitdir,
            pty,
            base=base,
            base_sha=remote_sha(team.repo_path, base),
        )
        self._apply_flags(session, flags)
        session.factory = factory
        if factory and conversation:
            session.builder_session_id = conversation
        if existing:
            session.stage = session.stage or existing.stage
        session.stage = session.stage or ("build" if factory else "")
        if factory and resume and resume_id:
            session.builder_session_id = resume_id
        session.ticket_seen_at = time.time()
        self._warn_siblings(session)
        if not session.stack and existing:
            session.stack = existing.stack
        if not session.origin and existing:
            session.origin = existing.origin
        self._write_base(session)
        self._sessions[issue.id] = session
        self.errors.pop(issue.id, None)
        if resume:
            self._revive_stack(session)
        self._persist()
        return session

    def _warn_siblings(self, session: Session) -> None:
        """Tell the new builder (card and journal) which live builders are editing the same files. Never blocks."""
        others = [s for s in self.live() if s.issue.id != session.issue.id]
        if not others:
            return
        siblings = {s.issue.id: changed_files(s.worktree, s.base or session.base) for s in others}
        own = changed_files(session.worktree, session.base)
        session.sibling_warning = sibling_warning(session.issue, own, siblings)
        if session.sibling_warning:
            journal.note(f"{session.issue.id} shares files", session.sibling_warning)

    @staticmethod
    def _apply_flags(session: Session, flags: dict | None) -> None:
        if not flags:
            return
        session.label_done = bool(flags.get("labelDone"))
        session.slack_link = str(flags.get("slackLink", ""))
        session.labelled = [str(url) for url in flags.get("labelled", [])]
        session.slack_links = {str(k): str(v) for k, v in flags.get("slackLinks", {}).items()}
        session.approved = bool(flags.get("approved"))
        session.finished = bool(flags.get("finished"))
        session.stack = str(flags.get("stack") or "")
        session.origin = str(flags.get("origin") or "")
        session.factory = bool(flags.get("factory"))
        session.stage = str(flags.get("stage") or "")
        session.builder_session_id = str(flags.get("builderSessionId") or "")
        session.work_path = str(flags.get("workPath") or "")
        report = flags.get("report")
        session.report = dict(report) if isinstance(report, dict) else {}
        regression = flags.get("regression")
        session.regression = dict(regression) if isinstance(regression, dict) else {}
        session.finished_at = float(flags.get("finishedAt") or 0)
        session.memory_kill_handled = str(flags.get("memoryKillHandled") or "")
        session.memory_nudges = int(flags.get("memoryNudges") or 0)
        session.memory_nudge_phase = str(flags.get("memoryNudgePhase") or "")
        session.memory_escalated = bool(flags.get("memoryEscalated"))
        if session.finished and not session.finished_at:
            session.finished_at = time.time()

    def _persist(self) -> None:
        if self._settings.demo:
            return
        sessions = [
            {
                "issue": asdict(s.issue),
                "mode": s.mode,
                "base": s.base,
                "baseSha": s.base_sha,
                "asleep": s.asleep and not s.pty.is_alive(),
                "waiting": s.was_waiting,
                **flags_of(s),
            }
            for s in self.all()
            if not s.stopped
        ]
        write_registry(self._settings.state_path, sessions, self._queue)

    def _fix_builder_id(self, session: Session) -> None:
        """Put the builder's own conversation back when the saved id is a stage reviewer's, so a resume reaches the builder."""
        if not session.factory:
            return
        own = builder_transcript(session.worktree, session.transcript_home)
        if session.builder_session_id:
            saved = project_dir(session.worktree, session.transcript_home) / (
                session.builder_session_id + ".jsonl"
            )
            if saved.exists() and not is_builder_transcript(saved):
                logger.warning(
                    "%s: builder session id %s is a reviewer conversation; using %s",
                    session.issue.id,
                    session.builder_session_id,
                    own.stem if own else "none",
                )
                session.builder_session_id = own.stem if own else ""
                return
        elif own is not None:
            session.builder_session_id = own.stem
            return
        stages = stage_session_ids(self._settings, session.issue.id)
        if session.builder_session_id and session.builder_session_id not in stages:
            return
        real = builder_conversation_id(self._settings, session.issue.id)
        if session.builder_session_id and session.builder_session_id in stages:
            logger.warning(
                "%s: builder session id %s was a stage session; using %s",
                session.issue.id,
                session.builder_session_id,
                real or "none",
            )
        if real:
            session.builder_session_id = real
        elif session.builder_session_id in stages:
            session.builder_session_id = ""

    def wake(self, issue_id: str, prompt: str = "", ignore_cap: bool = False) -> str:
        """Bring a sleeping builder back with its conversation, and give it the prompt if there is one.

        Returns started, queued or running. A running builder is given the prompt directly.
        """
        session = self._sessions.get(issue_id)
        if session is None:
            return "unknown"
        if session.stage_live:
            if prompt:
                self.pending.add(issue_id, prompt)
            return "kept"
        if session.report:
            session.report = {}
            self._persist()
        if session.pty.is_alive():
            if prompt:
                session.send(text=prompt)
            return "running"
        prompt = with_pending(self.pending, issue_id, prompt)
        session.nudges, session.nudged_at = 0, 0.0
        killed = locks.end_own(session.git_dir)
        if killed:
            logger.warning(
                "Ended leftover builder pid %s for %s before waking it", killed, issue_id
            )
        self._fix_builder_id(session)
        found = newest_transcript(session.worktree, session.transcript_home)
        stages = stage_session_ids(self._settings, issue_id) if session.factory else set()
        fallback = found.stem if found and found.stem not in stages else ""
        if session.factory and not session.builder_session_id:
            own = builder_transcript(session.worktree, session.transcript_home)
            fallback = own.stem if own else ""
        return self.request_start(
            session.issue,
            session.mode,
            base=session.base,
            resume=True,
            flags=flags_of(session),
            resume_id=session.builder_session_id or fallback,
            prompt=prompt,
            ignore_cap=ignore_cap,
        )

    def sleep_idle(self, now: float | None = None) -> list[Session]:
        """End builders that are only waiting, freeing their memory: once the PR is open (pr, ci, human) after
        PARK_AFTER_SECONDS, anywhere else after WAITING_CLOSE_SECONDS. Never one mid-work or with a conflict for you.
        At ci a background shell is only a CI wait the app does for it, so it does not block."""
        now = time.time() if now is None else now
        slept: list[Session] = []
        for session in self.all():
            if not session.pty.is_alive() or session.attention:
                continue
            phase = session.progress().phase
            pr_open = phase in PR_OPEN_PHASES
            limit = (
                self._settings.park_after_seconds
                if pr_open
                else self._settings.waiting_close_seconds
            )
            if limit <= 0 or now - session.pty.last_output < limit:
                continue
            if phase != "ci" and WATCHER.running(session.pty.pid):
                continue
            self._sleep(session)
            slept.append(session)
        if slept:
            self._persist()
        return slept

    def finish(self, issue_id: str) -> None:
        """The PR is merged or closed: end the builder for good. It keeps its row and never restarts on launch."""
        session = self._sessions.get(issue_id)
        if session is None or session.finished:
            return
        session.finished = True
        session.finished_at = time.time()
        if session.pty.is_alive():
            self._sleep(session)
        self._persist()

    def forget_finished(self, now: float | None = None) -> list[str]:
        """Drop finished builders from the panel two weeks after their PR merged or closed. The worktree stays."""
        now = time.time() if now is None else now
        old = [
            s.issue.id
            for s in self.all()
            if s.finished and s.finished_at and now - s.finished_at > FORGET_FINISHED_AFTER_SECONDS
        ]
        for issue_id in old:
            del self._sessions[issue_id]
        if old:
            self._persist()
        return old

    def start_stage(
        self,
        issue_id: str,
        role: str,
        agent: str,
        prompt: str,
        disallowed: tuple[str, ...] = (),
        round: int = 0,
        resume_note: str = "",
    ) -> None:
        """Replace the ticket's live session with a fresh `agent` session in the same worktree, or with the
        stage's earlier conversation when `resume_note` is given and that conversation was recorded and still exists.

        The builder's conversation id is kept first, so the builder can be resumed later and not the stage
        session that is newest by then.
        """
        session = self._sessions[issue_id]
        if session.stage in ("", "build") and not session.builder_session_id:
            found = newest_transcript(session.worktree, session.transcript_home)
            session.builder_session_id = found.stem if found else ""
        if session.pty.is_alive():
            self._sleep(session)
        else:
            locks.end_own(session.git_dir)
        locks.acquire(session.git_dir, session.worktree, issue_id)
        cwd = Path(session.work_path or session.worktree)
        previous = (
            self._resumable_stage(issue_id, role, round, cwd, session.transcript_home)
            if resume_note
            else ""
        )
        conversation = previous or new_session_id()
        label = tag_name(issue_id, role, round)
        pty = PtySession(
            stage_argv(
                self._settings,
                agent,
                resume_note if previous else prompt,
                disallowed,
                conversation,
                label,
                resume_id=previous,
            ),
            str(cwd),
            env={"SPP_BASE": f"origin/{session.base}"},
        )
        try:
            pty.start()
        except BaseException:
            locks.release(session.git_dir)
            raise
        locks.set_pid(session.git_dir, pty.pid)
        record_session(
            self._settings,
            session_id=conversation,
            name=label,
            role=role,
            ticket=issue_id,
            worktree=session.worktree,
            agent=agent,
            round=round,
            kind="resume" if previous else "start",
            home=session.transcript_home,
        )
        session.pty = pty
        session.asleep = False
        session._reader = None
        session.stage = role
        session.nudges, session.nudged_at = 0, 0.0
        self._persist()

    def _resumable_stage(
        self, issue_id: str, role: str, round: int, cwd: Path, home: Path | None
    ) -> str:
        """The conversation id of this stage's last session on this round, when its transcript still exists."""
        for entry in reversed(read_sessions(self._settings, issue_id, role)):
            found = str(entry.get("sessionId") or "")
            if (
                entry.get("round") == round
                and found
                and (project_dir(cwd, home) / f"{found}.jsonl").exists()
            ):
                return found
        return ""

    def end_stage(self, issue_id: str) -> None:
        """End the live stage session, keeping the row, so the next stage or the builder can start."""
        session = self._sessions.get(issue_id)
        if session is not None and session.pty.is_alive():
            self._sleep(session)
            self._persist()

    def set_report(self, issue_id: str, report: dict) -> bool:
        """Record what a ticket says about itself, or clear it with {}. False when the ticket is unknown."""
        session = self._sessions.get(issue_id)
        if session is None:
            return False
        session.report = report
        self._persist()
        return True

    def sweep_reports(
        self, pr_state_of: Callable[[str], str], now: float | None = None
    ) -> list[str]:
        """Drop the report of any ticket whose waiting_on_pr PRs have all merged or closed."""
        now = time.time() if now is None else now
        cleared: list[str] = []
        for session in self.all():
            if not session.report:
                continue
            if session.report.get("kind") == report_module.REWORKING:
                progress = session.progress()
                if progress.phase == "human" and progress.phase_at > float(
                    session.report.get("at") or 0
                ):
                    session.report = {}
                    cleared.append(session.issue.id)
                continue
            team = self._settings.team_for(session.issue.team)
            if report_module.settled(
                session.report, team.github_repo if team else "", pr_state_of, now
            ):
                session.report = {}
                cleared.append(session.issue.id)
        if cleared:
            self._persist()
        return cleared

    def sweep_regression(
        self,
        merged_prs_of: Callable[[Session], list[tuple[str, int, str]]],
        reader: regression_module.Reader,
        announce: Callable[[str, str], None],
        now: float | None = None,
    ) -> list[str]:
        """Read the post-merge regression check of each finished ticket's merged Partner Platform PRs."""
        wanted = [
            (s.issue.id, repo, number, base)
            for s in self.all()
            if s.finished
            for repo, number, base in merged_prs_of(s)
        ]
        changed = regression_module.sweep(
            lambda issue_id: self._sessions[issue_id].regression, wanted, reader, announce, now
        )
        if changed:
            self._persist()
        return changed

    def persist_stage(self, issue_id: str, stage: str) -> None:
        session = self._sessions.get(issue_id)
        if session is not None:
            session.stage = stage
            self._persist()

    def flag_attention(self, issue_id: str, message: str) -> None:
        session = self._sessions.get(issue_id)
        if session is not None:
            session.attention = message
            self._persist()

    def _sleep(self, session: Session) -> None:
        pid = session.pty.pid
        session.pty.terminate()
        if pid > 0 and locks.PROCS.claude_running(pid):
            logger.warning(
                "Builder %s (pid %s) survived terminate; killing it", session.issue.id, pid
            )
            locks.PROCS.kill(pid)
        locks.release(session.git_dir, pid)
        session.pty = SleepingPty()
        session.asleep = True
        session._reader = None
        self._park_stack(session)

    def _park_stack(self, session: Session) -> None:
        """Stop the builder's Docker stack in the background so its memory is freed while it sleeps."""
        if not self._settings.sleep_stacks or self._settings.demo:
            return

        def work() -> None:
            try:
                if not session.stack:
                    session.stack = stackctl.find_stack(session.worktree)
                    if session.stack:
                        self._persist()
                if session.stack:
                    stackctl.stop_stack(session.stack)
                    if stackctl.is_street_stack(session.stack):
                        stackctl.park_shared_street()
            except Exception:
                logger.exception("Could not stop the docker stack for %s", session.issue.id)

        threading.Thread(target=work, name=f"park-{session.issue.id}", daemon=True).start()

    def _revive_stack(self, session: Session) -> None:
        if not session.stack or not self._settings.sleep_stacks or self._settings.demo:
            return

        def work() -> None:
            try:
                if stackctl.is_street_stack(session.stack):
                    stackctl.revive_shared_street()
                stackctl.start_stack(session.stack)
            except Exception:
                logger.exception("Could not start the docker stack for %s", session.issue.id)

        threading.Thread(target=work, name=f"revive-{session.issue.id}", daemon=True).start()

    def _register_saved(self, entry: dict, issue: Issue) -> None:
        """Register a saved builder without a process, so its lane, comments and Wake still work."""
        team = self._team(issue)
        worktree = team.worktree_path(issue.id)
        session = Session(
            issue,
            entry.get("mode", "plan"),
            worktree,
            self._git_dir_or_default(worktree),
            SleepingPty(),
            base=entry.get("base", "") or team.base_branch,
            base_sha=entry.get("baseSha", ""),
            asleep=True,
            was_waiting=bool(entry.get("waiting")),
        )
        self._apply_flags(session, entry)
        self._fix_builder_id(session)
        self._sessions[issue.id] = session

    @staticmethod
    def _git_dir_or_default(worktree: Path) -> Path:
        try:
            return git_dir(worktree)
        except WorktreeError:
            return worktree / ".git"

    def _restore_kind(self, entry: dict, issue: Issue) -> str:
        """resume for a builder that was working, sleep for one that was only waiting, finished for a merged one."""
        if entry.get("finished"):
            return "finished"
        if self._settings.resume_all_on_launch:
            return "resume"
        if entry.get("asleep") or entry.get("waiting"):
            return "sleep"
        if entry.get("factory") and entry.get("stage") in ("review", "intent", "blast", "security"):
            return "sleep"
        worktree = self._team(issue).worktree_path(issue.id)
        dirs = [self._git_dir_or_default(worktree)]
        if entry.get("workPath") and Path(entry["workPath"]) != worktree:
            dirs.append(self._git_dir_or_default(Path(entry["workPath"])))
        phase = read_progress(dirs).phase
        return "sleep" if phase == "human" else "resume"

    def _resume_saved(self, entry: dict, issue: Issue) -> str:
        """Resume one saved builder. After a restart its old process can linger for a few seconds
        still holding the worktree lock, so a locked worktree is retried before giving up."""
        deadline = time.monotonic() + RESTORE_LOCK_WAIT_SECONDS
        while True:
            try:
                return self.request_start(
                    issue,
                    entry.get("mode", "plan"),
                    base=entry.get("base", ""),
                    resume=True,
                    flags=entry,
                    prompt=RESUME_NOTE,
                )
            except locks.BuilderLockedError:
                if time.monotonic() >= deadline:
                    raise
                time.sleep(RESTORE_LOCK_RETRY_SECONDS)

    def _keep_saved(self, entry: dict) -> None:
        """A builder that could not resume keeps its row, asleep, so it is not lost from the panel."""
        try:
            self._register_saved(entry, Issue.from_dict(entry["issue"]))
        except Exception:
            logger.exception("Could not keep %s", entry.get("issue", {}).get("id"))

    def restore(self) -> list[str]:
        """Resume the builders that were working when the app last closed; the rest come back asleep."""
        if self._settings.demo:
            return []
        saved = read_registry(self._settings.state_path)
        self._queue = list(saved["queue"])
        resumed: list[str] = []
        for entry in saved["sessions"]:
            try:
                issue = Issue.from_dict(entry["issue"])
                if self._restore_kind(entry, issue) != "resume":
                    self._register_saved(entry, issue)
                    continue
                outcome = self._resume_saved(entry, issue)
            except Exception:
                logger.exception("Could not resume %s", entry.get("issue", {}).get("id"))
                self._keep_saved(entry)
                continue
            session = self._sessions.get(issue.id)
            if outcome == "started" and session:
                session.was_waiting = True
                session.base_sha = entry.get("baseSha", session.base_sha)
            resumed.append(issue.id)
        return resumed

    def _start_demo(self, issue: Issue, mode: Mode, base: str) -> Session:
        worktree = Path(tempfile.mkdtemp(prefix=f"demo-{issue.id}-"))
        subprocess.run(["git", "init", "-q", str(worktree)], check=True)
        gitdir = git_dir(worktree)
        phase = (
            '{"phase":"human","note":"https://github.com/AgentSoftware/street-partner-platform/pull/1479"}'
            if mode == "auto"
            else '{"phase":"plan","note":"drafting the plan"}'
        )
        (gitdir / "spp-phase.json").write_text(phase)
        (gitdir / "spp-plan.json").write_text(
            '{"summary":"Swap dayjs for date-fns in 10 files","steps":['
            '{"id":"s1","label":"Add date-fns helpers","kind":"frontend"},'
            '{"id":"s2","label":"Port the calendar composable","kind":"frontend"},'
            '{"id":"s3","label":"Drop dayjs and its plugins","kind":"config"}]}'
        )
        script = (
            f"echo 'Demo builder for {issue.id} ({mode})'; echo 'Plan written. Approve it? (y/n)'; "
            'read answer; echo "You said: $answer"; sleep 600'
        )
        pty = PtySession(["bash", "-c", script], str(worktree))
        pty.start()
        home = Path(tempfile.mkdtemp(prefix="demo-home-"))
        write_demo_transcript(project_dir(worktree, home))
        session = Session(issue, mode, worktree, gitdir, pty, base=base, transcript_home=home)
        self._sessions[issue.id] = session
        return session

    def save(self) -> None:
        self._persist()

    def stop(self, issue_id: str) -> None:
        session = self._sessions.get(issue_id)
        if session:
            session.stopped = True
            session.pty.terminate()
            locks.release(session.git_dir, session.pty.pid)
        self._queue = [e for e in self._queue if e["issue"]["id"] != issue_id]
        self._persist()

    def nuke(self, issue_id: str) -> None:
        """Stop the builder, forget it, and refuse to ever start it again in this run."""
        self._nuked.add(issue_id)
        self.stop(issue_id)
        self._sessions.pop(issue_id, None)
        self.errors.pop(issue_id, None)
        self._persist()

    def allow_restart(self, issue_id: str) -> None:
        """You pressed Start on a ticket you nuked: that is a fresh decision, so lift the ban."""
        self._nuked.discard(issue_id)

    def stop_all(self) -> None:
        for session in self.all():
            session.pty.terminate()
            locks.release(session.git_dir, session.pty.pid)

    def worktree_free(self, session: Session) -> tuple[bool, str]:
        """Whether the worktree's old builder is really gone, checked against the lock and the process table."""
        return locks.confirm_gone(session.git_dir, session.worktree)

    def release_dead(self) -> None:
        """Drop the locks of builders that have ended."""
        for session in self.all():
            if not session.pty.is_alive() and not session.asleep:
                locks.release(session.git_dir, session.pty.pid)

    def unposted_pr_urls(self) -> dict[str, list[str]]:
        """PR links per live issue that the app has not seen in Slack: what a channel scan should look for."""
        wanted: dict[str, list[str]] = {}
        for session in self.all():
            if session.finished or session.stopped:
                continue
            urls = [u for u in session.pr_urls() if u not in session.slack_links]
            if urls:
                wanted[session.issue.id] = urls
        return wanted

    def mark_posted(self, found: dict[str, str]) -> list[tuple[Session, str, str]]:
        """Record the Slack messages Elliot posted himself, so Approve skips the post and the row says so."""
        marked: list[tuple[Session, str, str]] = []
        for issue_id, urls in self.unposted_pr_urls().items():
            session = self._sessions[issue_id]
            for url in urls:
                link = found.get(url)
                if not link:
                    continue
                session.slack_links[url] = link
                session.slack_link = session.slack_link or link
                marked.append((session, url, link))
        if marked:
            self._persist()
        return marked

    def nudge_cut_off(self, now: float | None = None) -> list[Session]:
        """Builders whose last turn died with an API error (the Mac slept mid-response) sit at the prompt
        forever. Tell each one to carry on, once per stall and at most MAX_NUDGES times."""
        now = time.time() if now is None else now
        nudged: list[Session] = []
        for session in self.all():
            if not session.pty.is_alive() or session.stopped or session.nudges >= MAX_NUDGES:
                continue
            if now - session.pty.last_output < NUDGE_AFTER_SECONDS:
                continue
            if session.nudged_at >= session.pty.last_output:
                continue
            text = screen_text(session.pty.tail())
            found = None
            for found in CUT_OFF.finditer(text):
                pass
            if found is None:
                continue
            distance = len(text) - found.end()
            if distance > NUDGE_WINDOW:
                self._log_skipped_cut_off(
                    session, f"the error is {distance} characters above the end of the screen"
                )
                continue
            session.nudged_at = now
            session.nudges += 1
            session.send(text=CUT_OFF_NOTE)
            journal.note(
                f"{session.issue.id} was cut off mid-response",
                f"Told to carry on (nudge {session.nudges} of {MAX_NUDGES}).",
            )
            nudged.append(session)
        return nudged

    def nudge_memory_kill(self, now: float | None = None) -> tuple[list[Session], list[Session]]:
        """Builders that stopped after a low-memory kill sit there, because Claude Code tells them not to retry on
        their own. After MEMORY_NUDGE_AFTER_SECONDS wake each one to retry the smallest failed step once, one
        container job at a time. A second kill in the same phase (or too many in all) is Elliot's call instead:
        one needs-you notification, no more nudges. Returns (woken, escalated)."""
        now = time.time() if now is None else now
        woken: list[Session] = []
        escalated: list[Session] = []
        for session in self.all():
            if session.stopped or session.finished or session.asleep or session.attention:
                continue
            if session.issue.id in self._nuked or session.issue.id in self.queued_ids():
                continue
            idle = now - session.pty.last_output
            if idle < MEMORY_NUDGE_AFTER_SECONDS:
                continue
            alive = session.pty.is_alive()
            if alive and WATCHER.running(session.pty.pid):
                continue
            phase = session.progress().phase
            if phase == "human":
                continue
            kill = memory_kill_of(session)
            if kill is None or kill["key"] == session.memory_kill_handled:
                continue
            session.memory_kill_handled = kill["key"]
            again = session.memory_nudges > 0 and session.memory_nudge_phase == phase
            if again or session.memory_nudges >= MAX_MEMORY_NUDGES:
                if not session.memory_escalated:
                    session.memory_escalated = True
                    notify(
                        f"{session.issue.id} needs you: killed for memory again",
                        f"{kill['step'][:120]} was killed again after one retry. Free memory, then wake it.",
                    )
                    escalated.append(session)
                self._persist()
                continue
            session.memory_nudges += 1
            session.memory_nudge_phase = phase
            step = "the builder" if kill["step"] == PROCESS_KILLED else f"`{kill['step']}`"
            note = MEMORY_KILL_NOTE.format(minutes=max(1, int(idle // 60)), step=step)
            try:
                self.wake(session.issue.id, note)
            except (locks.BuilderLockedError, UnmappedTeamError, WorktreeError, OSError) as failure:
                logger.warning(
                    "Could not wake %s after a memory kill: %s", session.issue.id, failure
                )
                self._persist()
                continue
            journal.note(
                f"{session.issue.id} stopped after a low-memory kill",
                f"Woken to retry the smallest failed step, one container job at a time ({kill['step'][:80]}).",
            )
            woken.append(session)
            self._persist()
        return woken, escalated

    def _log_skipped_cut_off(self, session: Session, reason: str) -> None:
        """Once per stall, so the log says why a builder showing an API error was left alone."""
        if session.cut_off_logged_at == session.pty.last_output:
            return
        session.cut_off_logged_at = session.pty.last_output
        logger.info("%s shows an API error but was not nudged: %s", session.issue.id, reason)

    def check_waiting(self, now: float | None = None) -> tuple[list[Session], list[Session]]:
        """Sessions that just started waiting on you, and ones due their single 5-minute reminder."""
        now = time.time() if now is None else now
        waiting = self._settings.waiting_after_seconds
        fresh: list[Session] = []
        reminders: list[Session] = []
        flipped = False
        for session in self.all():
            is_waiting = session.health(waiting) == "waiting"
            flipped = flipped or is_waiting != session.was_waiting
            if not is_waiting:
                session.waiting_since = None
                session.reminded = False
            else:
                if session.waiting_since is None:
                    session.waiting_since = now
                if not session.was_waiting:
                    fresh.append(session)
                elif not session.reminded and now - session.waiting_since >= REMIND_AFTER_SECONDS:
                    session.reminded = True
                    reminders.append(session)
            session.was_waiting = is_waiting
        if flipped:
            self._persist()
        return fresh, reminders


def notify(title: str, message: str) -> None:
    """Record it in the journal and the app. No desktop popup: only `alert` interrupts."""
    journal.note(title, message)


def alert(title: str, message: str) -> None:
    """A desktop popup, for the two things that need Elliot: a review comment to decide and a PR to approve."""
    journal.note(title, message)
    if os.environ.get("CYCLE_NO_NOTIFY"):
        return
    safe = message.replace('"', "'")[:200]
    script = f'display notification "{safe}" with title "{title}"'
    try:
        subprocess.run(["osascript", "-e", script], check=False, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        logger.warning("Could not send a notification")
