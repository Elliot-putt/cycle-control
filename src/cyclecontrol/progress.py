"""Reads the files the builder's scripts write into its worktree's git dir."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from cyclecontrol.models import PlanStep, Progress

PR_LINK = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+/pull/\d+")

FILES = ("spp-phase.json", "spp-plan.json", "spp-gates.json", "spp-review.json")


def _dirs(where: Path | Sequence[Path]) -> list[Path]:
    return [where] if isinstance(where, Path) else list(where)


def progress_stamp(where: Path | Sequence[Path]) -> tuple[tuple[int, int], ...]:
    """Changes whenever one of the progress files does, so a reader can skip re-parsing them."""
    stamp: list[tuple[int, int]] = []
    for directory in _dirs(where):
        for name in FILES:
            try:
                info = (directory / name).stat()
            except OSError:
                stamp.append((0, 0))
                continue
            stamp.append((info.st_mtime_ns, info.st_size))
    return tuple(stamp)


def _newest(directories: list[Path], name: str) -> dict[str, Any] | None:
    """The copy of a progress file that was written last, when a builder left one in each of several git dirs."""
    found: list[tuple[int, dict[str, Any]]] = []
    for directory in directories:
        data = _load(directory / name)
        if data is None:
            continue
        try:
            found.append(((directory / name).stat().st_mtime_ns, data))
        except OSError:
            continue
    return max(found, key=lambda pair: pair[0])[1] if found else None


def _load(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _epoch(value: Any) -> float:
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return 0.0


def _strings(value: Any) -> list[str]:
    return [str(v) for v in value] if isinstance(value, list) else []


def read_progress(where: Path | Sequence[Path]) -> Progress:
    directories = _dirs(where)
    phase = _newest(directories, "spp-phase.json") or {}
    plan = _newest(directories, "spp-plan.json") or {}
    gates = _newest(directories, "spp-gates.json")
    review = _newest(directories, "spp-review.json")
    note = str(phase.get("note", ""))
    steps = [
        PlanStep(
            id=str(step.get("id", "")),
            label=str(step.get("label", "")),
            kind=str(step.get("kind", "")),
            files=_strings(step.get("files")),
            reuses=_strings(step.get("reuses")),
            new=_strings(step.get("new")),
        )
        for step in plan.get("steps", [])
        if isinstance(step, dict)
    ]
    return Progress(
        phase=str(phase.get("phase", "")) or "starting",
        note=note,
        summary=str(plan.get("summary", "")),
        plan=steps,
        gates="none" if gates is None else ("pass" if gates.get("ok") is True else "block"),
        review="none"
        if review is None
        else ("PASS" if review.get("verdict") == "PASS" else "CHANGES"),
        pr_url=" ".join(PR_LINK.findall(note)),
        phase_at=_epoch(phase.get("at", "")),
        gate_blocks=_strings((gates or {}).get("blocks")),
        gate_warns=_strings((gates or {}).get("warns")),
        review_findings=_strings((review or {}).get("findings")),
    )
