"""Notice when a PR description has not been touched since new code was pushed, without relying on the builder.

A body is stale when the head moved with a different diff size, a grace period passed, the body was not edited
since, and the worktree has no record that the builder re-checked it for the current head.
"""

from __future__ import annotations

import json
import logging
import subprocess
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from cyclecontrol.config import TeamConfig
from cyclecontrol.journal import note
from cyclecontrol.selfassess import find_worktree, git_dir, parse_created
from cyclecontrol.sessions import Session

logger = logging.getLogger(__name__)

RECORD_FILE = "spp-body-head"
ENABLED_FLAG = "bodycheck-enabled-at"
GRACE_SECONDS = 600
CHECK_EVERY_SECONDS = 300
SEVERITY = {"stale": 2, "pending": 1, "fresh": 0}

WAKE_PROMPT = (
    "The PR description for #{number} ({url}) has not been updated since you pushed {short}. Re-read it, "
    "fix every claim that no longer matches the code and apply it with gh pr edit, or run "
    '~/.claude/spp/body-checked.sh "<why it is still true>".'
)


def iso(moment: float) -> str:
    return datetime.fromtimestamp(moment, UTC).isoformat()


def stats_of(raw: dict[str, Any]) -> list[int]:
    return [int(raw.get(k) or 0) for k in ("additions", "deletions", "changedFiles")]


class BodyChecker:
    def __init__(
        self,
        teams: Callable[[], dict[str, TeamConfig]],
        sessions: Any,
        store: Any,
        clock: Callable[[], float] = time.time,
        runner: Callable[..., Any] | None = None,
    ) -> None:
        self._teams = teams
        self._sessions = sessions
        self._store = store
        self._clock = clock
        self._run = runner or subprocess.run
        self._status: dict[str, tuple[str, str, float]] = {}
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def view(self, session: Session) -> dict[str, Any]:
        mine = [v for k, v in self._status.items() if k.startswith(f"{session.issue.id}|")]
        if not mine:
            return {"status": "fresh"}
        status, head, since = max(mine, key=lambda v: SEVERITY[v[0]])
        if status != "stale":
            return {"status": status}
        return {"status": status, "head": head, "since": iso(since)}

    def _set(
        self, session: Session, key: str, status: str, head: str = "", since: float = 0
    ) -> None:
        self._status[f"{session.issue.id}|{key}"] = (status, head, since)

    def observe(
        self,
        session: Session,
        team: TeamConfig,
        number: int,
        key: str,
        raw: dict[str, Any],
        state: dict[str, Any],
    ) -> None:
        """Called with each fresh read of an open PR. Never raises."""
        try:
            self._observe(session, team, number, key, raw, state)
        except Exception:
            logger.exception("Description check failed for %s", key)

    def _enabled_at(self, now: float) -> float:
        stored = self._store.flags.get(ENABLED_FLAG)
        if isinstance(stored, (int, float)):
            return float(stored)
        self._store.flags[ENABLED_FLAG] = now
        self._store.save()
        return now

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
        head = str(raw.get("headRefOid") or "")
        if created is None or not head:
            return
        enabled = self._enabled_at(now)
        if created < enabled:
            self._set(session, key, "fresh")
            return
        record = self._record(key, head, stats_of(raw), now)
        dirty = record.get("dirty")
        if dirty is None:
            self._set(session, key, "fresh")
            return
        edited = parse_created(raw.get("lastEditedAt")) or created
        if edited >= dirty:
            record["dirty"] = None
            record["commits"] = 0
            self._store.flags[f"bodycheck:{key}"] = record
            self._store.save()
            self._set(session, key, "fresh")
            return
        if now - dirty < GRACE_SECONDS:
            self._set(session, key, "pending")
            return
        with self._lock:
            if now < self._last.get(key, 0) + CHECK_EVERY_SECONDS:
                return
            self._last[key] = now
        if self._recorded_for(session, team, state, raw, head):
            self._set(session, key, "fresh")
            return
        self._set(session, key, "stale", head, dirty)
        self._flag(session, key, number, team, head, record)

    def _record(self, key: str, head: str, stats: list[int], now: float) -> dict[str, Any]:
        flag = f"bodycheck:{key}"
        record = self._store.flags.get(flag)
        if not isinstance(record, dict):
            record = {"head": head, "stats": stats, "dirty": None, "commits": 0}
        elif record.get("head") != head:
            if record.get("stats") != stats:
                if record.get("dirty") is None:
                    record["dirty"] = now
                record["commits"] = int(record.get("commits") or 0) + 1
            record["head"] = head
            record["stats"] = stats
        else:
            return record
        self._store.flags[flag] = record
        self._store.save()
        return record

    def _recorded_for(
        self,
        session: Session,
        team: TeamConfig,
        state: dict[str, Any],
        raw: dict[str, Any],
        head: str,
    ) -> bool:
        branch = state.get("branch") or raw.get("headRefName") or ""
        worktree = find_worktree(self._run, self._teams, session, team, branch) if branch else None
        gitdir = git_dir(self._run, worktree) if worktree else None
        if gitdir is None:
            return False
        try:
            data = json.loads((gitdir / RECORD_FILE).read_text())
        except (OSError, ValueError):
            return False
        return isinstance(data, dict) and data.get("head") == head

    def _flag(
        self,
        session: Session,
        key: str,
        number: int,
        team: TeamConfig,
        head: str,
        record: dict[str, Any],
    ) -> None:
        noted = f"bodycheck-noted:{key}:{head}"
        if not self._store.notified(noted):
            self._store.set_notified(noted, True)
            commits = max(int(record.get("commits") or 0), 1)
            note(
                f"{session.issue.id}: PR #{number} description may be out of date: "
                f"{commits} commit(s) pushed since it was last edited",
                f"https://github.com/{team.github_repo}/pull/{number}",
            )
        woke = f"bodycheck-wake:{key}:{head}"
        if self._store.notified(woke):
            self._store.save()
            return
        self._store.set_notified(woke, True)
        self._store.save()
        if session.finished:
            return
        url = f"https://github.com/{team.github_repo}/pull/{number}"
        try:
            self._sessions.wake(
                session.issue.id, WAKE_PROMPT.format(number=number, url=url, short=head[:7])
            )
        except Exception:
            logger.exception("Could not wake %s about the PR description", session.issue.id)
