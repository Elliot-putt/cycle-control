"""A ticket's own statement of where it stands, sent by the builder or the chief of staff as data.

The board used to guess this from the wording of a note. A report names the kind of wait, what it waits on and who
has the ball, so the board never has to read a sentence.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from typing import Any

WAITING_ON_PR = "waiting_on_pr"
WAITING_ON_TICKET = "waiting_on_ticket"
NEEDS_DECISION = "needs_decision"
REWORKING = "reworking"
KINDS = (WAITING_ON_PR, WAITING_ON_TICKET, NEEDS_DECISION, REWORKING)
OWNERS = ("elliot", "chief", "nobody")
REASON_CHARS = 300
CHECK_SECONDS = 120

PR_NUMBER = re.compile(r"^(?:PR\s*)?#?(\d+)$", re.IGNORECASE)
PR_URL = re.compile(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)$")
TICKET = re.compile(r"^([A-Za-z]+-\d+)$")


class ReportError(ValueError):
    pass


def _pr_ref(raw: str) -> str:
    found = PR_URL.match(raw)
    if found:
        return raw
    found = PR_NUMBER.match(raw)
    if found:
        return f"#{found.group(1)}"
    raise ReportError(f"'{raw}' is not a PR: use #1234 or the full pull request URL")


def _ticket_ref(raw: str) -> str:
    found = TICKET.match(raw)
    if not found:
        raise ReportError(f"'{raw}' is not a ticket id such as SLM-2000")
    return found.group(1).upper()


def normalise(body: dict[str, Any], now: float | None = None) -> dict[str, Any]:
    """The stored report for a request body, or {} for a clear. Raises ReportError for anything unusable."""
    kind = str(body.get("kind", "")).strip().lower().replace("-", "_")
    if kind == "clear":
        return {}
    if kind not in KINDS:
        raise ReportError(f"kind must be one of {', '.join(KINDS)} or clear")
    reason = " ".join(str(body.get("reason", "")).split())[:REASON_CHARS]
    if not reason:
        raise ReportError("a reason is needed")
    raw = body.get("waitingOn") or []
    refs = [str(r).strip() for r in ([raw] if isinstance(raw, str) else raw) if str(r).strip()]
    if kind == WAITING_ON_PR:
        waiting = [_pr_ref(r) for r in refs]
    elif kind == WAITING_ON_TICKET:
        waiting = [_ticket_ref(r) for r in refs]
    else:
        waiting = []
    if kind in (WAITING_ON_PR, WAITING_ON_TICKET) and not waiting:
        raise ReportError("waitingOn needs at least one reference")
    owner = str(body.get("owner", "")).strip().lower() or (
        "elliot" if kind == NEEDS_DECISION else "nobody"
    )
    if owner not in OWNERS:
        raise ReportError(f"owner must be one of {', '.join(OWNERS)}")
    return {
        "kind": kind,
        "waitingOn": list(dict.fromkeys(waiting)),
        "owner": owner,
        "reason": reason,
        "by": str(body.get("by", "")).strip()[:40] or "builder",
        "at": now if now is not None else time.time(),
        "checkedAt": 0.0,
    }


def pr_urls(report: dict[str, Any], repo: str) -> list[str]:
    """The pull request links a waiting_on_pr report names, with bare numbers resolved against `repo`."""
    urls = []
    for ref in report.get("waitingOn") or []:
        if ref.startswith("https://"):
            urls.append(ref)
        elif ref.startswith("#") and repo:
            urls.append(f"https://github.com/{repo}/pull/{ref[1:]}")
    return urls


def settled(
    report: dict[str, Any], repo: str, pr_state_of: Callable[[str], str], now: float
) -> bool | None:
    """True when every PR a waiting_on_pr report waits on has merged or closed, False while one is open, None when
    nothing was checked (another kind, a PR that cannot be resolved, or checked too recently)."""
    if report.get("kind") != WAITING_ON_PR:
        return None
    if now - float(report.get("checkedAt") or 0) < CHECK_SECONDS:
        return None
    urls = pr_urls(report, repo)
    if not urls or len(urls) != len(report.get("waitingOn") or []):
        return None
    report["checkedAt"] = now
    return all(pr_state_of(url) in ("MERGED", "CLOSED") for url in urls)
