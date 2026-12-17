import os

os.environ["CYCLE_NO_NOTIFY"] = "1"


import pytest


@pytest.fixture(autouse=True)
def no_real_docker(monkeypatch):
    """Sleeping or waking a builder must never reach the real Docker engine from a test."""
    from cyclecontrol import stackctl

    monkeypatch.setattr(stackctl, "all_stacks", list)
    monkeypatch.setattr(stackctl, "stop_stack", lambda project: 0)
    monkeypatch.setattr(stackctl, "start_stack", lambda project: 0)
    monkeypatch.setattr(stackctl, "park_shared_street", lambda stacks=None: 0)
    monkeypatch.setattr(stackctl, "revive_shared_street", lambda: 0)


@pytest.fixture(autouse=True)
def isolated_nextup_log(monkeypatch, tmp_path):
    """A test that builds the app must never write to the real Next up decision log."""
    monkeypatch.setenv("NEXTUP_LOG_FILE", str(tmp_path / "nextup.jsonl"))
