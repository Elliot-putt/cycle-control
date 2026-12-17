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


REAL_PARK = stackctl.park_shared_street
REAL_REVIVE = stackctl.revive_shared_street
WORKTREE_FILE = "/code/street-slm-1/compose.worktree.yml"


def street_stacks(worktree_status):
    return [
        ComposeStack("street", "running(7)", ("/code/street/compose.yml",)),
        ComposeStack("street-partner-platform", "running(3)", ("/code/spp/compose.yml",)),
        ComposeStack("street-street-slm-1", worktree_status, (WORKTREE_FILE,)),
        ComposeStack("partner-slm-9", "running(1)", ("/code/partner-slm-9/compose.yml",)),
    ]


def fake_docker(monkeypatch, running, existing):
    calls = []

    def run(*args):
        calls.append(args)
        if args[0] == "ps":
            service = next(a.split("=")[-1] for a in args if "compose.service" in a)
            pool = running if "-q" in args else existing
            ids = pool.get(service, [])
            return type("R", (), {"returncode": 0, "stdout": " ".join(ids)})()
        return type("R", (), {"returncode": 0, "stdout": ""})()

    monkeypatch.setattr(stackctl, "_docker", run)
    return calls


def test_street_worktree_stacks_are_told_apart_from_main_and_partner_stacks():
    stacks = {s.name: s for s in street_stacks("running(3)")}
    assert stackctl.is_street_worktree_stack(stacks["street-street-slm-1"])
    assert not stackctl.is_street_worktree_stack(stacks["street"])
    assert not stackctl.is_street_worktree_stack(stacks["street-partner-platform"])
    assert not stackctl.is_street_worktree_stack(stacks["partner-slm-9"])
    assert stackctl.is_street_stack("street-feature-slm-2")
    assert not stackctl.is_street_stack("partner-slm-9")


def test_shared_street_mysql_and_redis_stop_when_no_worktree_stack_runs(monkeypatch):
    calls = fake_docker(monkeypatch, {"mysql": ["m1"], "redis": ["r1"]}, {})
    assert REAL_PARK(street_stacks("exited(4)")) == 2
    assert [c for c in calls if c[0] == "stop"] == [("stop", "m1"), ("stop", "r1")]


def test_shared_street_mysql_and_redis_stay_up_while_a_worktree_stack_runs(monkeypatch):
    calls = fake_docker(monkeypatch, {"mysql": ["m1"], "redis": ["r1"]}, {})
    assert REAL_PARK(street_stacks("exited(1), running(3)")) == 0
    assert not [c for c in calls if c[0] == "stop"]


def test_waking_a_street_stack_starts_the_stopped_shared_containers_first(monkeypatch):
    calls = fake_docker(monkeypatch, {}, {"mysql": ["m1"], "redis": ["r1"]})
    assert REAL_REVIVE() == 2
    assert sorted(c for c in calls if c[0] == "start") == [("start", "m1"), ("start", "r1")]


def test_waking_leaves_running_shared_containers_alone(monkeypatch):
    calls = fake_docker(
        monkeypatch, {"mysql": ["m1"], "redis": ["r1"]}, {"mysql": ["m1"], "redis": ["r1"]}
    )
    assert REAL_REVIVE() == 0
    assert not [c for c in calls if c[0] == "start"]


def test_sleeping_the_last_street_builder_parks_the_shared_containers(tmp_path, monkeypatch):
    parked, revived = [], []
    monkeypatch.setattr(stackctl, "park_shared_street", lambda stacks=None: parked.append(1) or 0)
    monkeypatch.setattr(stackctl, "revive_shared_street", lambda: revived.append(1) or 0)
    manager = SessionManager(settings_for(tmp_path))
    session = add_session(manager, tmp_path, issue("SLM-1"), phase="human")
    session.stack = "street-street-slm-1"
    manager._sleep(session)
    manager._revive_stack(session)
    join_threads()
    assert parked == [1] and revived == [1]


def test_sleeping_a_partner_builder_leaves_the_shared_street_containers_alone(
    tmp_path, monkeypatch
):
    parked = []
    monkeypatch.setattr(stackctl, "park_shared_street", lambda stacks=None: parked.append(1) or 0)
    manager = SessionManager(settings_for(tmp_path))
    session = add_session(manager, tmp_path, issue("PP-1"), phase="human")
    session.stack = "partner-slm-9"
    manager._sleep(session)
    join_threads()
    assert parked == []
