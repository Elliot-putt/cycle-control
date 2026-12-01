"""Stop and start the Docker compose stack that belongs to a builder's worktree.

A builder's `just worktree-up` leaves a compose stack running in OrbStack. When the builder sleeps, its stack is
stopped to free memory (`docker stop` only: containers, volumes and images stay), and started again when the
builder wakes. The stack is found by its compose files living inside the worktree, and its project name is kept
on the session so the same name is used for the whole life of the ticket.
"""

from __future__ import annotations

import logging
import os
import subprocess
from pathlib import Path

from cyclecontrol.memwatch import ComposeStack, _inside, parse_compose_ls

logger = logging.getLogger(__name__)

# The default Docker context is Docker Desktop, a different engine from the one the stacks run in.
ENV = {**os.environ, "DOCKER_CONTEXT": "orbstack"}
TIMEOUT_SECONDS = 180

STACK_NOTE = (
    " Cycle Control stops this ticket's Docker stack ({stack}) while you sleep, to keep the Mac's memory down, "
    "and is starting it again now; give it a minute. If you need it and it is not running, start it with "
    "`docker compose -p {stack} start`. Never run `down` or remove volumes."
)


def _docker(*args: str) -> subprocess.CompletedProcess[str] | None:
    try:
        return subprocess.run(
            ["docker", *args],
            check=False,
            capture_output=True,
            text=True,
            env=ENV,
            timeout=TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError):
        logger.warning("docker %s failed to run", " ".join(args[:2]))
        return None


def all_stacks() -> list[ComposeStack]:
    result = _docker("compose", "ls", "-a", "--format", "json")
    return parse_compose_ls(result.stdout) if result and result.returncode == 0 else []


def find_stack(worktree: Path, stacks: list[ComposeStack] | None = None) -> str:
    """The compose project whose files live in the worktree, or "" when the builder has none."""
    for stack in all_stacks() if stacks is None else stacks:
        if any(_inside(f, worktree) for f in stack.config_files):
            return stack.name
    return ""


def container_ids(project: str, running_only: bool) -> list[str]:
    flags = ["-q"] if running_only else ["-aq"]
    result = _docker("ps", *flags, "--filter", f"label=com.docker.compose.project={project}")
    return result.stdout.split() if result and result.returncode == 0 else []


def stop_stack(project: str) -> int:
    """Stop the running containers of a project. Returns how many were stopped."""
    ids = container_ids(project, running_only=True)
    if ids:
        _docker("stop", *ids)
        logger.info("Stopped docker stack %s (%d containers)", project, len(ids))
    return len(ids)


def start_stack(project: str) -> int:
    """Start the project's stopped containers again, in compose's dependency order."""
    if not container_ids(project, running_only=False):
        return 0
    result = _docker("compose", "-p", project, "start")
    if result is None or result.returncode != 0:
        logger.warning("Could not start docker stack %s", project)
        return 0
    logger.info("Started docker stack %s", project)
    return len(container_ids(project, running_only=True))
