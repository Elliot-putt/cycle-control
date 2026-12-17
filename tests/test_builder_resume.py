"""A factory resume always reaches the builder's own conversation, never a stage reviewer's."""

from pathlib import Path

from cyclecontrol.sessionlog import builder_conversation_id, record_session, stage_session_ids
from cyclecontrol.sessions import SessionManager
from tests.test_sessions import add_session, issue, settings_for


def log(settings, session_id, role, kind="start", ticket="SLM-1"):
    record_session(
        settings,
        session_id=session_id,
        name=f"factory:{ticket}:{role}",
        role=role,
        ticket=ticket,
        worktree=Path("/wt"),
        agent="a",
        kind=kind,
    )


def poisoned_log(settings):
    log(settings, "builder-1", "builder")
    log(settings, "review-1", "review")
    log(settings, "security-1", "security")
    log(settings, "security-1", "builder", kind="resume")


def test_the_builder_id_is_the_first_builder_start_not_a_later_resume(tmp_path):
    settings = settings_for(tmp_path)
    poisoned_log(settings)
    assert builder_conversation_id(settings, "SLM-1") == "builder-1"
    assert stage_session_ids(settings, "SLM-1") == {"review-1", "security-1"}


def test_a_saved_id_that_is_a_stage_session_is_put_back_to_the_builder(tmp_path):
    settings = settings_for(tmp_path)
    poisoned_log(settings)
    manager = SessionManager(settings)
    session = add_session(manager, tmp_path, issue("SLM-1"), phase="human")
    session.factory = True
    session.builder_session_id = "security-1"
    manager._fix_builder_id(session)
    assert session.builder_session_id == "builder-1"


def test_a_good_id_is_left_alone(tmp_path):
    settings = settings_for(tmp_path)
    poisoned_log(settings)
    manager = SessionManager(settings)
    session = add_session(manager, tmp_path, issue("SLM-1"), phase="human")
    session.factory = True
    session.builder_session_id = "builder-1"
    manager._fix_builder_id(session)
    assert session.builder_session_id == "builder-1"


def test_a_ticket_that_is_not_in_the_factory_is_untouched(tmp_path):
    settings = settings_for(tmp_path)
    poisoned_log(settings)
    manager = SessionManager(settings)
    session = add_session(manager, tmp_path, issue("SLM-1"), phase="human")
    session.factory = False
    session.builder_session_id = "security-1"
    manager._fix_builder_id(session)
    assert session.builder_session_id == "security-1"
