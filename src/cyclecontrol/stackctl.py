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
import threading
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


MAIN_STREET = "street"
SHARED_STREET_SERVICES = ("mysql", "redis")
MAIN_STACKS = (MAIN_STREET, "street-partner-platform")
_shared_lock = threading.Lock()


def is_street_worktree_stack(stack: ComposeStack) -> bool:
    """A Street worktree's compose project: `street-<name>` built from a `compose.worktree.yml`, never a main stack."""
    return (
        stack.name.startswith("street-")
        and stack.name not in MAIN_STACKS
        and any(Path(f).name == "compose.worktree.yml" for f in stack.config_files)
    )


def is_street_stack(project: str) -> bool:
    return project.startswith("street-") and project not in MAIN_STACKS


def shared_street_ids(running_only: bool) -> list[str]:
    ids: list[str] = []
    for service in SHARED_STREET_SERVICES:
        result = _docker(
            "ps",
            "-q" if running_only else "-aq",
            "--filter",
            f"label=com.docker.compose.project={MAIN_STREET}",
            "--filter",
            f"label=com.docker.compose.service={service}",
        )
        if result and result.returncode == 0:
            ids.extend(result.stdout.split())
    return ids


def park_shared_street(stacks: list[ComposeStack] | None = None) -> int:
    """Stop the main Street stack's mysql and redis once no Street worktree stack has a running container.

    Street worktrees keep their data in the main stack's mysql and redis, so those two stay up while any
    worktree is up. `docker stop` only. Returns how many containers were stopped.
    """
    with _shared_lock:
        for stack in all_stacks() if stacks is None else stacks:
            if is_street_worktree_stack(stack) and stack.running:
                return 0
        ids = shared_street_ids(running_only=True)
        for container in ids:
            _docker("stop", container)
        if ids:
            logger.info("Stopped the shared Street mysql and redis (%d containers)", len(ids))
        return len(ids)


def revive_shared_street() -> int:
    """Start the main Street stack's mysql and redis again before a Street worktree stack starts."""
    with _shared_lock:
        stopped = set(shared_street_ids(running_only=False)) - set(
            shared_street_ids(running_only=True)
        )
        for container in stopped:
            _docker("start", container)
        if stopped:
            logger.info("Started the shared Street mysql and redis (%d containers)", len(stopped))
        return len(stopped)
