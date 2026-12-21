"""Stop the factory starting new work: by hand, or when Claude says the plan's usage limit has been reached.

Pausing never touches what is already running or saved. It only stops Cycle starting reviewers, picking up tickets,
delivering review feedback and waking sleeping builders, so a long unattended run cannot burn the plan or nudge a
rate-limited builder in a loop.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

LIMIT_PHRASE = re.compile(
    r"(you(?:'|\u2019)ve hit your [^\n]{0,40}limit"
    r"|(?:usage|session|weekly|opus|sonnet|\d+[- ]hour)\s+limit\s+(?:reached|hit|exceeded)"
    r"|claude (?:ai )?usage limit reached"
    r"|out of (?:extra )?usage)",
    re.IGNORECASE,
)
RESET_AT = re.compile(
    r"resets?\s+(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)?(?:\s*\(([A-Za-z_]+/[A-Za-z_]+)\))?",
    re.IGNORECASE,
)
RESET_EPOCH = re.compile(
    r"(?:limit reached\s*\|\s*|rate_limit:\s*rejected\s*\(\w+\)\s*resets_at=)(\d{10})",
    re.IGNORECASE,
)
NEARBY = 240
TAIL_CHARS = 1500
DEFAULT_PAUSE_SECONDS = 30 * 60
RESUME_GRACE_SECONDS = 90


def find_limit(screen: str, now: float | None = None) -> tuple[bool, float]:
    """(hit, reset epoch) for a terminal that shows Claude's usage limit near the end of its screen. A limit phrase on
    its own is not enough, since code and chat mention limits all the time: the screen must also say when it resets or
    be the bare `limit reached|<epoch>` form. The epoch is 0 when no reset time can be read."""
    now = time.time() if now is None else now
    tail = screen[-TAIL_CHARS:]
    epoch = RESET_EPOCH.search(tail)
    if epoch:
        return True, float(epoch.group(1))
    for phrase in LIMIT_PHRASE.finditer(tail):
        window = tail[phrase.start() : phrase.end() + NEARBY]
        if "reset" not in window.lower():
            continue
        return True, _reset_time(window, now)
    return False, 0.0


def _reset_time(window: str, now: float) -> float:
    found = RESET_AT.search(window)
    if not found:
        return 0.0
    hour = int(found.group(1))
    minute = int(found.group(2) or 0)
    meridiem = (found.group(3) or "").lower()
    if meridiem == "pm" and hour < 12:
        hour += 12
    if meridiem == "am" and hour == 12:
        hour = 0
    if hour > 23 or minute > 59:
        return 0.0
    zone = None
    if found.group(4):
        try:
            zone = ZoneInfo(found.group(4))
        except ZoneInfoNotFoundError:
            zone = None
    moment = datetime.fromtimestamp(now, zone)
    target = moment.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target.timestamp() <= now:
        target += timedelta(days=1)
    return target.timestamp()


class PauseGate:
    """Whether Cycle may start new work. `manual` is the button; `until` is a usage limit that resets at that time."""

    def __init__(
        self,
        load: Callable[[], dict[str, Any]],
        save: Callable[[dict[str, Any]], None],
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._load = load
        self._save = save
        self._clock = clock
        stored = load().get("pause")
        stored = stored if isinstance(stored, dict) else {}
        self.manual = bool(stored.get("manual"))
        self.until = float(stored.get("until") or 0)
        self.reason = str(stored.get("reason") or "")
        self.tripped_at = float(stored.get("trippedAt") or 0)

    def paused(self) -> bool:
        return self.manual or self._clock() < self.until

    def limited(self) -> bool:
        return self._clock() < self.until

    def set_manual(self, paused: bool) -> None:
        self.manual = paused
        self._persist()

    def trip_limit(self, reset_epoch: float) -> bool:
        """Pause until the limit resets. False when it was already paused for the same reset."""
        now = self._clock()
        until = (
            reset_epoch if reset_epoch > now else now + DEFAULT_PAUSE_SECONDS
        ) + RESUME_GRACE_SECONDS
        if self.limited() and abs(self.until - until) < 3600:
            return False
        self.until = until
        self.tripped_at = now
        self.reason = "Claude's usage limit was reached"
        self._persist()
        return True

    def clear_limit(self) -> None:
        self.until = 0.0
        self._persist()

    def _persist(self) -> None:
        stored = self._load()
        stored["pause"] = {
            "manual": self.manual,
            "until": self.until,
            "reason": self.reason,
            "trippedAt": self.tripped_at,
        }
        self._save(stored)

    def view(self) -> dict[str, Any]:
        return {
            "paused": self.paused(),
            "manual": self.manual,
            "limitUntil": self.until if self.limited() else 0,
            "reason": self.reason if self.limited() else "",
        }
