"""Send one message to many factory builders at once.

A builder with a live claude process gets the text written to its terminal straight away (no API call by Cycle
Control). A sleeping builder is listed and the text is kept in a pending file, which its next wake delivers, unless
the caller asks to wake it: then it is woken through the ordinary slot rules, so the builder cap is never exceeded.
"""

import asyncio
import json
import threading
from pathlib import Path
from typing import Any

from cyclecontrol.locks import BuilderLockedError
from cyclecontrol.worktrees import WorktreeError

BROADCAST_CONCURRENCY = 8


class PendingMessages:
    """Messages kept for sleeping builders, delivered by their next wake. Survives a restart."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._lock = threading.Lock()

    def _read(self) -> dict[str, list[str]]:
        try:
            data = json.loads(self._path.read_text())
        except (OSError, ValueError):
            return {}
        return data if isinstance(data, dict) else {}

    def add(self, issue_id: str, text: str) -> int:
        with self._lock:
            data = self._read()
            data.setdefault(issue_id, []).append(text)
            self._path.parent.mkdir(parents=True, exist_ok=True)
            self._path.write_text(json.dumps(data))
            return len(data[issue_id])

    def take(self, issue_id: str) -> list[str]:
        with self._lock:
            data = self._read()
            texts = data.pop(issue_id, [])
            if texts:
                self._path.write_text(json.dumps(data))
            return [str(t) for t in texts]

    def count(self, issue_id: str) -> int:
        with self._lock:
            return len(self._read().get(issue_id, []))


def with_pending(pending: PendingMessages | None, issue_id: str, prompt: str) -> str:
    """The prompt with any messages kept for this builder put in front of it."""
    if pending is None:
        return prompt
    texts = pending.take(issue_id)
    if not texts:
        return prompt
    held = "Messages from the chief of staff while you slept:\n" + "\n".join(
        f"- {t}" for t in texts
    )
    return f"{held}\n\n{prompt}" if prompt else held


def _deliver(
    sessions: Any,
    pending: PendingMessages,
    session: Any,
    text: str,
    wake: bool,
    live_only: bool,
    wake_lock: threading.Lock,
) -> dict:
    issue_id = session.issue.id
    try:
        if session.stage_live:
            count = pending.add(issue_id, text)
            return {
                "ticket": issue_id,
                "status": "pending",
                "reason": f"a reviewer stage is running; the builder gets it on its next wake ({count} waiting)",
            }
        if session.pty.is_alive():
            session.send(text=text)
            return {"ticket": issue_id, "status": "sent"}
        if live_only:
            return {
                "ticket": issue_id,
                "status": "skipped",
                "reason": "sleeping and live-only was asked",
            }
        if not wake:
            count = pending.add(issue_id, text)
            return {
                "ticket": issue_id,
                "status": "pending",
                "reason": f"asleep; delivered on its next wake ({count} waiting)",
            }
        with wake_lock:
            outcome = sessions.wake(issue_id, text, False)
        if outcome == "started":
            return {"ticket": issue_id, "status": "woken"}
        if outcome == "running":
            return {"ticket": issue_id, "status": "sent"}
        if outcome == "kept":
            return {
                "ticket": issue_id,
                "status": "pending",
                "reason": "a reviewer stage is running",
            }
        if outcome in ("queued", "held"):
            return {
                "ticket": issue_id,
                "status": "queued",
                "reason": f"{outcome}: no free builder slot; it starts with the message when one frees",
            }
        return {"ticket": issue_id, "status": "failed", "reason": f"wake returned {outcome}"}
    except (BuilderLockedError, WorktreeError, RuntimeError, OSError) as failure:
        return {
            "ticket": issue_id,
            "status": "failed",
            "reason": str(failure) or type(failure).__name__,
        }


async def broadcast(
    sessions: Any,
    pending: PendingMessages,
    text: str,
    tickets: list[str] | None = None,
    wake: bool = False,
    live_only: bool = False,
    concurrency: int = BROADCAST_CONCURRENCY,
) -> list[dict]:
    """One result per matching factory builder: sent, woken, queued, pending, skipped or failed."""
    wanted = {t.strip().upper() for t in tickets or [] if t.strip()}
    chosen = [
        s
        for s in sessions.all()
        if s.factory and not s.finished and (not wanted or s.issue.id.upper() in wanted)
    ]
    known = {s.issue.id.upper() for s in chosen}
    gate = asyncio.Semaphore(max(1, concurrency))
    wake_lock = threading.Lock()

    async def one(session: Any) -> dict:
        async with gate:
            return await asyncio.to_thread(
                _deliver, sessions, pending, session, text, wake, live_only, wake_lock
            )

    results = list(await asyncio.gather(*(one(s) for s in chosen)))
    results.extend(
        {"ticket": t, "status": "failed", "reason": "no factory builder with that id"}
        for t in sorted(wanted - known)
    )
    return results
