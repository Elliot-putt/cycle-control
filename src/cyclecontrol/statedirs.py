"""The git dirs a builder's scripts write their state into.

phase.sh, comment.sh and stage.sh write into the git dir of whatever checkout the builder or reviewer is standing in.
For a Street ticket that is the Street checkout, not the team's worktree path the session was opened in, and a builder
that moved between the two leaves files in both. Everything that reads those files has to look at both.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from cyclecontrol.worktrees import WorktreeError, git_dir

logger = logging.getLogger(__name__)

SIZE_EXCEPTION_FILE = "spp-size-exception.json"
_RESOLVED: dict[str, Path | None] = {}


def _checkout_git_dir(path: str) -> Path | None:
    if path in _RESOLVED and (_RESOLVED[path] is not None or not Path(path).is_dir()):
        return _RESOLVED[path]
    try:
        found: Path | None = git_dir(Path(path))
    except (WorktreeError, OSError):
        found = None
    _RESOLVED[path] = found
    return found


def state_dirs(session: Any) -> list[Path]:
    """The session's own git dir first, then the git dir of its real checkout when that is a different one."""
    dirs: list[Path] = [session.git_dir]
    work_path = str(getattr(session, "work_path", "") or "")
    if work_path and Path(work_path) != Path(session.worktree):
        extra = _checkout_git_dir(work_path)
        if extra is not None and extra not in dirs:
            dirs.append(extra)
    return dirs


def write_everywhere(session: Any, name: str, text: str) -> None:
    """Write a file the builder's scripts read from their own git dir into every one of the session's git dirs."""
    for directory in state_dirs(session):
        try:
            (directory / name).write_text(text)
        except OSError:
            logger.warning("Could not write %s into %s", name, directory)


def remove_everywhere(session: Any, name: str) -> None:
    """Remove a file from every one of the session's git dirs."""
    for directory in state_dirs(session):
        try:
            (directory / name).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove %s from %s", name, directory)
