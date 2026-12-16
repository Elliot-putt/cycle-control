"""Start the top Next up pick by itself while working slots are free, keeping a few free for Elliot."""

import logging
from collections.abc import Callable

from cyclecontrol.models import Issue
from cyclecontrol.nextup import not_ready

logger = logging.getLogger(__name__)


class AutoPickup:
    """One pick per call. Never touches a ticket that already has a builder, is queued, or was tried before."""

    def __init__(
        self,
        enabled: Callable[[], bool],
        max_builders: Callable[[], int],
        reserve: Callable[[], int],
        used: Callable[[], int],
        slot_free: Callable[[], bool],
        ranked: Callable[[], list[tuple[Issue, str, int]]],
        taken: Callable[[], set[str]],
        memory_low: Callable[[], bool],
        startable: Callable[[Issue], bool],
        start: Callable[[Issue, str], bool],
        notify: Callable[[str, str], None],
    ) -> None:
        self._enabled = enabled
        self._max_builders = max_builders
        self._reserve = reserve
        self._used = used
        self._slot_free = slot_free
        self._ranked = ranked
        self._taken = taken
        self._memory_low = memory_low
        self._startable = startable
        self._start = start
        self._notify = notify
        self._tried: set[str] = set()

    def slots_free(self) -> int:
        """Working slots auto-pickup may still use: the builder limit, less what is kept for you, less what is busy."""
        return max(0, self._max_builders() - self._reserve() - self._used())

    def view(self) -> dict:
        return {
            "enabled": self._enabled(),
            "reserve": self._reserve(),
            "slotsFree": self.slots_free(),
        }

    def step(self) -> str | None:
        """Start at most one ticket. Returns its id when a builder was started."""
        if not self._enabled() or self.slots_free() < 1 or not self._slot_free():
            return None
        picks = self._ranked()
        if not picks:
            return None
        if self._memory_low():
            return None
        taken = self._taken()
        for issue, reason, rank in picks:
            if issue.id in taken or issue.id in self._tried:
                continue
            held_by_other = not issue.is_mine and bool(issue.assignee)
            if held_by_other or not self._startable(issue) or not_ready(issue):
                continue
            self._tried.add(issue.id)
            why = f"Next up pick {rank}: {reason}"
            if not self._start(issue, why):
                return None
            self._notify(
                f"{issue.id} picked up automatically",
                f"{why}. {self._used()} of {self._max_builders()} slots busy, "
                f"{self._reserve()} kept free for you.",
            )
            return issue.id
        return None
