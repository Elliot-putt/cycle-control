import time
from dataclasses import replace

from cyclecontrol import journal
from cyclecontrol.journal import Journal
from cyclecontrol.linear import (
    changed_since,
    dispatch_hold,
    newest_activity,
    text_dependencies,
    ticket_changed_since,
)
from cyclecontrol.models import Blocker
from cyclecontrol.sessions import SessionManager
from tests.test_sessions import add_session, issue, settings_for, started_log


def test_an_open_blocker_holds_and_a_completed_one_does_not():
    assert "SLM-1" in dispatch_hold(issue(blocked_by=(Blocker("SLM-1", "started"),)))
    assert dispatch_hold(issue(blocked_by=(Blocker("SLM-1", "completed"),))) == ""


def test_text_dependencies_are_found_and_judged_by_status():
    item = issue(description="Do this once SLM-7 lands, and wait for slm-8.")
    assert text_dependencies(item) == ["SLM-7", "SLM-8"]
    statuses = {"SLM-7": "started", "SLM-8": "completed"}
    reason = dispatch_hold(item, statuses.get)
    assert "SLM-7" in reason and "SLM-8" not in reason
    assert dispatch_hold(item, lambda key: None) == ""
    assert dispatch_hold(issue(description="after PP-1035"), lambda key: "started") == ""


def test_a_completed_or_cancelled_issue_is_never_dispatched():
    assert "completed" in dispatch_hold(replace(issue(), status_type="completed"))
    assert "cancelled" in dispatch_hold(replace(issue(), status_type="canceled"))


def test_a_blocked_ticket_is_held_without_starting_and_starts_when_the_blocker_completes(
    tmp_path, monkeypatch
):
    manager = SessionManager(settings_for(tmp_path))
    log = started_log(manager, monkeypatch, tmp_path)
    states = {"type": "started"}
    manager.fresh_issue = lambda found: issue(
        found.id, blocked_by=(Blocker("PP-9", states["type"]),)
    )
    blocked = issue("PP-2", blocked_by=(Blocker("PP-9", "started"),))
    assert manager.request_start(blocked, "plan") == "held"
    assert log == []
    assert "PP-9" in manager.queue_view()[0]["hold"]
    assert manager.drain() == []
    states["type"] = "completed"
    assert manager.drain() == ["PP-2"]
    assert manager.queued_ids() == set()


def test_start_anyway_bypasses_the_hold_and_a_forced_queued_entry_skips_it(tmp_path, monkeypatch):
    manager = SessionManager(settings_for(tmp_path, max_builders=1))
    log = started_log(manager, monkeypatch, tmp_path)
    blocked = issue("PP-2", blocked_by=(Blocker("PP-9", "started"),))
    assert manager.request_start(blocked, "plan", force=True) == "started"
    assert [entry[0] for entry in log] == ["PP-2"]
    other = issue("PP-3", blocked_by=(Blocker("PP-9", "started"),))
    assert manager.request_start(other, "plan") == "held"
    assert manager.request_start(other, "plan", force=True) == "queued"
    assert manager.queue_view()[0]["hold"] == ""
    manager.stop("PP-2")
    assert manager.drain() == ["PP-3"]


def test_a_hold_is_written_to_the_journal(tmp_path, monkeypatch):
    log = Journal(tmp_path / "j.jsonl")
    journal.install(log)
    try:
        manager = SessionManager(settings_for(tmp_path))
        manager.request_start(replace(issue("PP-2"), status_type="completed"), "plan")
    finally:
        journal.install(None)
    assert "already completed" in log.recent()[0]["message"]


def test_resuming_a_builder_is_never_held(tmp_path, monkeypatch):
    manager = SessionManager(settings_for(tmp_path))
    started_log(manager, monkeypatch, tmp_path)
    done = replace(issue("PP-2"), status_type="completed")
    assert manager.request_start(done, "plan", resume=True) == "started"


def test_freshness_compares_the_newest_ticket_or_comment_time_with_when_the_builder_saw_it():
    node = {
        "updatedAt": "2026-01-01T10:00:00.000Z",
        "comments": {"nodes": [{"createdAt": "2026-01-01T12:00:00.000Z", "updatedAt": ""}]},
    }
    newest = newest_activity(node)
    assert newest.startswith("2026-01-01T12:00:00")
    seen = time.mktime((2026, 1, 1, 0, 0, 0, 0, 0, 0))
    assert changed_since(newest, 0) is True
    assert changed_since(newest, 4_000_000_000) is False
    assert changed_since("", seen) is False


def test_ticket_changed_since_uses_the_client_and_survives_a_failure():
    class Client:
        def __init__(self, value):
            self.value = value

        def ticket_activity(self, issue_id):
            if isinstance(self.value, Exception):
                raise self.value
            return self.value

    assert ticket_changed_since(Client("2026-01-01T12:00:00Z"), "PP-1", 0) is True
    assert ticket_changed_since(Client("2026-01-01T12:00:00Z"), "PP-1", 4_000_000_000) is False
    from cyclecontrol.linear import LinearError

    assert ticket_changed_since(Client(LinearError("x")), "PP-1", 0) is False


def test_a_started_builder_remembers_when_it_was_given_the_ticket(tmp_path):
    manager = SessionManager(settings_for(tmp_path))
    add_session(manager, tmp_path, issue("PP-5"))
    manager.mark_ticket_seen("PP-5", 123.0)
    assert manager.ticket_seen_at("PP-5") == 123.0
    assert manager.ticket_seen_at("PP-404") == 0.0


def test_the_app_wires_the_board_into_the_hold_check(tmp_path):
    from cyclecontrol.config import Settings
    from cyclecontrol.server import App

    app = App(
        Settings(
            demo=True,
            state_file=str(tmp_path / "s.json"),
            comments_file=str(tmp_path / "c.json"),
        )
    )
    assert app.sessions.status_of is not None
    assert app.sessions.status_of("NOPE-0") is None
    known = issue()
    app.board.find = lambda key: known if key == known.id else None
    assert app.sessions.status_of(known.id) == "unstarted"
    assert app.sessions.fresh_issue(known) is known


def test_a_blocker_the_ticket_is_stacked_on_does_not_hold_it():
    item = issue(blocked_by=(Blocker("SLM-1", "started"),))
    assert dispatch_hold(item, None, frozenset({"SLM-1"})) == ""
    assert "SLM-1" in dispatch_hold(item, None, frozenset({"SLM-9"}))


def test_a_renamed_blocker_branch_is_still_recognised_by_its_ticket_id(tmp_path, monkeypatch):
    manager = SessionManager(settings_for(tmp_path))
    add_session(manager, tmp_path, issue("SLM-1"))
    item = issue("SLM-2", blocked_by=(Blocker("SLM-1", "started"),))
    assert manager._stacked_blockers(item, "feature/slm-1-publish") == frozenset({"SLM-1"})
    assert manager._stacked_blockers(item, "develop") == frozenset()
