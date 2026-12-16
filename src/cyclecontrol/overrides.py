"""The overrides log: each time Elliot decides against, or over, what a factory stage said.

One JSON line per event in `overrides.jsonl` beside the factory inbox. The chief of staff reads it before
answering, and the factory retro reads it to propose edits to role prompts and rules.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

FILE_NAME = "overrides.jsonl"
TEXT_LIMIT = 1500


def overrides_path(settings: Any) -> Path:
    return Path(settings.factory_dir).expanduser() / FILE_NAME


def record_override(
    settings: Any,
    kind: str,
    ticket: str,
    stage_said: str,
    decided: str,
    who: str = "elliot",
    clock: Callable[[], float] = time.time,
) -> bool:
    """Append one override. Never raises: a full disk must not stop an approval or an answer."""
    line = {
        "at": clock(),
        "kind": kind,
        "who": who,
        "ticket": ticket,
        "stage_said": stage_said.strip()[:TEXT_LIMIT],
        "decided": decided.strip()[:TEXT_LIMIT],
    }
    path = overrides_path(settings)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as handle:
            handle.write(json.dumps(line) + "\n")
    except OSError:
        logger.warning("Could not write the overrides log at %s", path)
        return False
    return True
