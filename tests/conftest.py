import os

os.environ["CYCLE_NO_NOTIFY"] = "1"


import pytest


@pytest.fixture(autouse=True)
def no_real_slack(monkeypatch):
    """A test must never reach the Slack API, whatever SLACK_TOKEN the real .env holds."""
    from cyclecontrol import server, slack

    monkeypatch.setattr(server, "use_token", lambda token: None)
    monkeypatch.setattr(slack, "_token", "")

    def refuse(method, payload):
        raise AssertionError(f"A test called the Slack API: {method}")

    monkeypatch.setattr(slack, "_call", refuse)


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


@pytest.fixture(autouse=True)
def no_real_overrides_log(monkeypatch, tmp_path_factory):
    """A test must never append to the real overrides log the chief of staff reads."""
    from pathlib import Path

    from cyclecontrol import overrides

    real = Path("~/.cycle-control/factory").expanduser()
    sandbox = tmp_path_factory.mktemp("overrides")

    def path_for(settings):
        folder = Path(settings.factory_dir).expanduser()
        return (sandbox if folder == real else folder) / overrides.FILE_NAME

    monkeypatch.setattr(overrides, "overrides_path", path_for)


@pytest.fixture(autouse=True)
def no_real_checkout_search(monkeypatch):
    """The factory looks for a PR's checkout with git and gh; a test must not scan the real disk for it."""
    from types import SimpleNamespace

    from cyclecontrol import factory

    monkeypatch.setattr(factory, "workpath", SimpleNamespace(locate=lambda *args, **kwargs: None))
