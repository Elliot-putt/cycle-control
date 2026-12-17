"""Tag every factory session so its conversation can be found again and mined to improve the agent prompts."""

import json
import logging
import time
import uuid
from pathlib import Path

from cyclecontrol.activity import project_dir
from cyclecontrol.config import Settings

logger = logging.getLogger(__name__)


def new_session_id() -> str:
    return str(uuid.uuid4())


def tag_name(ticket: str, role: str, round: int = 0) -> str:
    """The display name shown in `claude --resume`, e.g. factory:SLM-2584:review:r2."""
    return f"factory:{ticket}:{role}" + (f":r{round}" if round else "")


def log_path(settings: Settings) -> Path:
    return Path(settings.factory_dir).expanduser() / "sessions.jsonl"


def transcript_path(worktree: Path, session_id: str, home: Path | None = None) -> Path:
    return project_dir(worktree, home) / f"{session_id}.jsonl"


def record_session(
    settings: Settings,
    *,
    session_id: str,
    name: str,
    role: str,
    ticket: str,
    worktree: Path,
    agent: str,
    round: int = 0,
    kind: str = "start",
    home: Path | None = None,
) -> None:
    """Append one line saying which conversation this was. Never raises."""
    try:
        path = log_path(settings)
        path.parent.mkdir(parents=True, exist_ok=True)
        entry = {
            "at": time.time(),
            "sessionId": session_id,
            "name": name,
            "role": role,
            "agent": agent,
            "ticket": ticket,
            "round": round,
            "kind": kind,
            "worktree": str(worktree),
            "transcript": str(transcript_path(worktree, session_id, home)),
        }
        with path.open("a") as handle:
            handle.write(json.dumps(entry) + "\n")
    except OSError:
        logger.warning("Could not record session %s", session_id)


def read_sessions(settings: Settings, ticket: str = "", role: str = "") -> list[dict]:
    path = log_path(settings)
    if not path.exists():
        return []
    entries = []
    for line in path.read_text().splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if (not ticket or entry.get("ticket") == ticket) and (
            not role or entry.get("role") == role
        ):
            entries.append(entry)
    return entries


def stage_session_ids(settings: Settings, ticket: str) -> set[str]:
    """Conversation ids of the ticket's reviewer, intent, tripwire and security sessions: never the builder's."""
    return {
        str(e["sessionId"])
        for e in read_sessions(settings, ticket)
        if e.get("role") != "builder" and e.get("sessionId")
    }


def builder_conversation_id(settings: Settings, ticket: str) -> str:
    """The builder's own conversation id: the first builder session the log recorded for the ticket."""
    stages = stage_session_ids(settings, ticket)
    for entry in read_sessions(settings, ticket, "builder"):
        found = str(entry.get("sessionId") or "")
        if entry.get("kind") == "start" and found and found not in stages:
            return found
    return ""
