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


def live_stage(manager, tmp_path, stage):
    session = add_session(manager, tmp_path, issue("SLM-1"), phase="human")
    session.factory = True
    session.stage = stage
    session.pty.is_alive = lambda: True
    sent = []
    session.send = lambda text="", key="": sent.append(text)
    return session, sent


def test_a_conflict_prompt_is_kept_for_the_builder_while_a_reviewer_stage_is_live(tmp_path):
    manager = SessionManager(settings_for(tmp_path))
    session, sent = live_stage(manager, tmp_path, "security")
    assert session.stage_live
    assert manager.wake("SLM-1", "PR conflicts with develop") == "kept"
    assert sent == []
    assert manager.pending.take("SLM-1") == ["PR conflicts with develop"]


def test_a_live_builder_still_gets_the_prompt_directly(tmp_path):
    manager = SessionManager(settings_for(tmp_path))
    session, sent = live_stage(manager, tmp_path, "build")
    assert not session.stage_live
    assert manager.wake("SLM-1", "fix CI") == "running"
    assert sent == ["fix CI"]


def write_transcript(home, worktree, name, opening, mtime):
    import json
    import os

    from cyclecontrol.activity import project_dir

    folder = project_dir(worktree, home)
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / f"{name}.jsonl"
    path.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": opening}}) + "\n"
    )
    os.utime(path, (mtime, mtime))


def test_a_saved_id_that_opens_as_a_reviewer_is_replaced_by_the_builders_own_transcript(tmp_path):
    settings = settings_for(tmp_path)
    manager = SessionManager(settings)
    session = add_session(manager, tmp_path, issue("SLM-1"), phase="human")
    session.factory = True
    home = tmp_path / "home"
    session.transcript_home = home
    write_transcript(home, session.worktree, "build-1", "Build Linear issue SLM-1: x", 100)
    write_transcript(home, session.worktree, "review-9", "Review SLM-1: x", 200)
    session.builder_session_id = "review-9"
    manager._fix_builder_id(session)
    assert session.builder_session_id == "build-1"


def test_an_empty_saved_id_finds_the_builder_not_the_newest_reviewer(tmp_path):
    settings = settings_for(tmp_path)
    manager = SessionManager(settings)
    session = add_session(manager, tmp_path, issue("SLM-1"), phase="human")
    session.factory = True
    home = tmp_path / "home"
    session.transcript_home = home
    write_transcript(home, session.worktree, "build-1", "Build Linear issue SLM-1: x", 100)
    write_transcript(home, session.worktree, "review-9", "Review SLM-1: x", 200)
    session.builder_session_id = ""
    manager._fix_builder_id(session)
    assert session.builder_session_id == "build-1"
