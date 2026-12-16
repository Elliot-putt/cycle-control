"""Make sure every open builder PR carries the self-assessment comment, without relying on the builder.

When the comment is missing and a review round was recorded, Cycle Control runs the kit script itself. When no
review was recorded, it posts nothing, raises a flag and tells the builder once per PR head.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cyclecontrol.config import TeamConfig
from cyclecontrol.journal import note
from cyclecontrol.sessions import Session

logger = logging.getLogger(__name__)

SELF_ASSESSMENT_MARKER = "<!-- builder-self-assessment -->"
RECORD_FILE = "spp-selfreview.jsonl"
SCRIPT = Path("~/.claude/spp/self-assessment.mjs")
MIN_AGE_SECONDS = 120
ENABLED_FLAG = "selfassess-enabled-at"
CHECK_EVERY_SECONDS = 300
MAX_ATTEMPTS = 3
BACKOFF_SECONDS = 300
SCRIPT_TIMEOUT_SECONDS = 180
SEVERITY = {"missing": 3, "pending": 2, "posted-by-cycle": 1, "posted": 0}

MISSING_PROMPT = (
    "Cycle Control found no self-review recorded for PR #{number} ({url}). Before handing over, run the "
    "spp-reviewer and qa-swarm step on this branch so a review round is recorded, then say when it is done."
)


def parse_created(value: Any) -> float | None:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def has_marker(raw: dict[str, Any]) -> bool:
    nodes = (raw.get("comments") or {}).get("nodes") or []
    return any(SELF_ASSESSMENT_MARKER in (node.get("body") or "") for node in nodes)


def branch_worktree(run: Callable[..., Any], repo: Path, branch: str) -> Path | None:
    """The worktree of `repo` that has `branch` checked out, from git worktree list."""
    try:
        result = run(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    path = ""
    for line in result.stdout.splitlines():
        if line.startswith("worktree "):
            path = line[len("worktree ") :]
        elif line.strip() == f"branch refs/heads/{branch}" and path:
            return Path(path)
    return None


def find_worktree(
    run: Callable[..., Any],
    teams: Callable[[], dict[str, TeamConfig]],
    session: Session,
    team: TeamConfig,
    branch: str,
) -> Path | None:
    repos = [session.worktree, team.repo_path]
    repos += [t.repo_path for t in teams().values()]
    seen: set[Path] = set()
    for repo in repos:
        if repo in seen:
            continue
        seen.add(repo)
        found = branch_worktree(run, repo, branch)
        if found is not None:
            return found
    return None


def git_dir(run: Callable[..., Any], worktree: Path) -> Path | None:
    try:
        result = run(
            ["git", "-C", str(worktree), "rev-parse", "--absolute-git-dir"],
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(result.stdout.strip()) if result.returncode == 0 else None


class SelfAssessor:
    def __init__(
        self,
        teams: Callable[[], dict[str, TeamConfig]],
        sessions: Any,
        store: Any,
        clock: Callable[[], float] = time.time,
        runner: Callable[..., Any] = subprocess.run,
        spawn: Callable[[Callable[[], None]], None] | None = None,
        script: Path = SCRIPT,
    ) -> None:
        self._teams = teams
        self._sessions = sessions
        self._store = store
        self._clock = clock
        self._run = runner
        self._spawn = spawn or self._thread
        self._script = script.expanduser()
        self._status: dict[str, tuple[str, float]] = {}
        self._last: dict[str, float] = {}
        self._attempts: dict[str, int] = {}
        self._retry_at: dict[str, float] = {}
        self._running: set[str] = set()
        self._warned: set[str] = set()
        self._lock = threading.Lock()

    @staticmethod
    def _thread(work: Callable[[], None]) -> None:
        threading.Thread(target=work, daemon=True, name="self-assessment").start()

    def _set(self, session: Session, key: str, status: str) -> None:
        self._status[f"{session.issue.id}|{key}"] = (status, self._clock())

    def view(self, session: Session) -> dict[str, Any]:
        mine = [v for k, v in self._status.items() if k.startswith(f"{session.issue.id}|")]
        if not mine:
            return {"status": "pending", "checkedAt": ""}
        status, at = max(mine, key=lambda v: SEVERITY[v[0]])
        return {
            "status": status,
            "checkedAt": datetime.fromtimestamp(at, UTC).isoformat(),
        }

    def _warn_once(self, message: str) -> None:
        if message not in self._warned:
            self._warned.add(message)
            logger.warning(message)

    def _dirs(self, session: Session, team: TeamConfig, branch: str) -> Path | None:
        return find_worktree(self._run, self._teams, session, team, branch)

    def _git_dir(self, worktree: Path) -> Path | None:
        return git_dir(self._run, worktree)

    def observe(
        self,
        session: Session,
        team: TeamConfig,
        number: int,
        key: str,
        raw: dict[str, Any],
        state: dict[str, Any],
    ) -> None:
        """Called with each fresh read of an open PR. Never raises and never blocks on the script."""
        try:
            self._observe(session, team, number, key, raw, state)
        except Exception:
            logger.exception("Self-assessment check failed for %s", key)

    def _observe(
        self,
        session: Session,
        team: TeamConfig,
        number: int,
        key: str,
        raw: dict[str, Any],
        state: dict[str, Any],
    ) -> None:
        now = self._clock()
        created = parse_created(raw.get("createdAt"))
        if created is None or now - created < MIN_AGE_SECONDS:
            return
        if has_marker(raw):
            posted = self._status.get(f"{session.issue.id}|{key}", ("", 0))[0]
            self._set(session, key, "posted-by-cycle" if posted == "posted-by-cycle" else "posted")
            return
        with self._lock:
            if key in self._running:
                return
            if now < max(self._last.get(key, 0) + CHECK_EVERY_SECONDS, self._retry_at.get(key, 0)):
                return
            self._last[key] = now
        branch = state.get("branch") or raw.get("headRefName") or ""
        worktree = self._dirs(session, team, branch) if branch else None
        gitdir = self._git_dir(worktree) if worktree else None
        if gitdir is None:
            self._set(session, key, "pending")
            return
        record = gitdir / RECORD_FILE
        recorded = record.is_file() and record.stat().st_size > 0
        url = f"https://github.com/{team.github_repo}/pull/{number}"
        if recorded:
            self._post(session, key, number, url, worktree)
        elif created >= self._enabled_at(now):
            self._flag_missing(session, key, number, url, state)
        else:
            self._set(session, key, "pending")

    def _enabled_at(self, now: float) -> float:
        """When this check first ran: a PR opened before then predates the process and is never flagged or woken."""
        stored = self._store.flags.get(ENABLED_FLAG)
        if isinstance(stored, (int, float)):
            return float(stored)
        self._store.flags[ENABLED_FLAG] = now
        self._store.save()
        return now

    def _flag_missing(
        self, session: Session, key: str, number: int, url: str, state: dict[str, Any]
    ) -> None:
        if getattr(session, "factory", False):
            self._set(session, key, "pending")
            return
        self._set(session, key, "missing")
        noted = f"selfassess-noted:{key}"
        if not self._store.notified(noted):
            self._store.set_notified(noted, True)
            note(
                f"{session.issue.id}: No self-review was recorded for PR #{number}",
                f"{url} has no self-assessment comment and the branch has no review record.",
            )
        woke = f"selfassess-wake:{key}:{state.get('head', '')}"
        if self._store.notified(woke):
            self._store.save()
            return
        self._store.set_notified(woke, True)
        self._store.save()
        if session.finished:
            return
        try:
            self._sessions.wake(session.issue.id, MISSING_PROMPT.format(number=number, url=url))
        except Exception:
            logger.exception("Could not wake %s about the missing self-review", session.issue.id)

    def _post(self, session: Session, key: str, number: int, url: str, worktree: Path) -> None:
        if not self._script.is_file():
            self._warn_once(f"Self-assessment script not installed at {self._script}")
            self._set(session, key, "pending")
            return
        if self._attempts.get(key, 0) >= MAX_ATTEMPTS:
            self._set(session, key, "pending")
            return
        self._set(session, key, "pending")
        with self._lock:
            self._running.add(key)
        self._spawn(lambda: self._work(session, key, number, url, worktree))

    def _work(self, session: Session, key: str, number: int, url: str, worktree: Path) -> None:
        try:
            result = self._run(
                ["node", str(self._script), "--pr", url],
                cwd=str(worktree),
                capture_output=True,
                text=True,
                check=False,
                timeout=SCRIPT_TIMEOUT_SECONDS,
            )
            failure = (
                "" if result.returncode == 0 else (result.stderr or result.stdout or "").strip()
            )
        except (OSError, subprocess.SubprocessError) as error:
            failure = str(error)
        with self._lock:
            self._running.discard(key)
            if failure:
                attempts = self._attempts.get(key, 0) + 1
                self._attempts[key] = attempts
                self._retry_at[key] = self._clock() + BACKOFF_SECONDS * 2 ** (attempts - 1)
        if failure:
            self._warn_once(f"Self-assessment for {key} failed: {failure[:300]}")
            return
        self._set(session, key, "posted-by-cycle")
        note(
            f"{session.issue.id}: Posted the self-assessment on PR #{number} (the builder had not)",
            url,
        )
