"""A builder's Docker stack sleeps and wakes with it."""

import threading

from cyclecontrol import stackctl
from cyclecontrol.memwatch import ComposeStack
from cyclecontrol.sessions import RESUME_NOTE, SessionManager, flags_of, with_stack_note
from tests.test_sessions import add_session, issue, settings_for


def join_threads():
    for t in threading.enumerate():
        if t.name.startswith(("park-", "revive-")):
            t.join(5)


def test_find_stack_matches_the_compose_files_inside_the_worktree(tmp_path):
    wt = tmp_path / "spp-1"
    stacks = [
        ComposeStack("other", "running(2)", (str(tmp_path / "spp-2" / "compose.yml"),)),
        ComposeStack("spp-1", "exited(3)", (str(wt / "compose.yml"),)),
    ]
    assert stackctl.find_stack(wt, stacks) == "spp-1"
    assert stackctl.find_stack(tmp_path / "spp-9", stacks) == ""


def test_sleeping_a_builder_stops_its_stack_and_remembers_the_name(tmp_path, monkeypatch):
    stopped = []
    monkeypatch.setattr(
        stackctl,
        "all_stacks",
        lambda: [ComposeStack("spp-proj-1", "running(2)", (str(tmp_path / "wt" / "compose.yml"),))],
    )
    monkeypatch.setattr(stackctl, "stop_stack", lambda p: stopped.append(p) or 2)
    manager = SessionManager(settings_for(tmp_path))
    session = add_session(manager, tmp_path, issue("PP-1"), phase="human")
    session.worktree = tmp_path / "wt"
    manager._sleep(session)
    join_threads()
    assert stopped == ["spp-proj-1"] and session.stack == "spp-proj-1"
    assert flags_of(session)["stack"] == "spp-proj-1"


def test_a_builder_without_a_stack_sleeps_normally(tmp_path, monkeypatch):
    stopped = []
    monkeypatch.setattr(stackctl, "stop_stack", lambda p: stopped.append(p) or 0)
    manager = SessionManager(settings_for(tmp_path))
    session = add_session(manager, tmp_path, issue("PP-1"), phase="human")
    manager._sleep(session)
    join_threads()
    assert stopped == [] and session.asleep


def test_the_switch_off_leaves_the_stack_running(tmp_path, monkeypatch):
    stopped = []
    monkeypatch.setattr(stackctl, "stop_stack", lambda p: stopped.append(p) or 0)
    manager = SessionManager(settings_for(tmp_path, sleep_stacks=False))
    session = add_session(manager, tmp_path, issue("PP-1"), phase="human")
    session.stack = "spp-proj-1"
    manager._sleep(session)
    join_threads()
    assert stopped == []


def test_waking_starts_the_stack(tmp_path, monkeypatch):
    started = []
    monkeypatch.setattr(stackctl, "start_stack", lambda p: started.append(p) or 2)
    manager = SessionManager(settings_for(tmp_path))
    session = add_session(manager, tmp_path, issue("PP-1"), phase="human")
    session.stack = "spp-proj-1"
    manager._revive_stack(session)
    join_threads()
    assert started == ["spp-proj-1"]
    session.stack = ""
    manager._revive_stack(session)
    join_threads()
    assert started == ["spp-proj-1"]


def test_the_waking_builder_is_told_how_to_start_its_stack():
    assert with_stack_note("carry on", "") == "carry on"
    told = with_stack_note("carry on", "spp-proj-1")
    assert told.startswith("carry on") and "docker compose -p spp-proj-1 start" in told
    assert with_stack_note("", "spp-proj-1").startswith(RESUME_NOTE)
