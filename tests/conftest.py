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
