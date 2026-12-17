import json
import os
import subprocess
from pathlib import Path
from types import SimpleNamespace

from cyclecontrol import statedirs
from cyclecontrol.comments import plan_context, read_actions, read_requeue
from cyclecontrol.factory import builder_replies, read_result
from cyclecontrol.progress import progress_stamp, read_progress
from cyclecontrol.statedirs import state_dirs, write_everywhere


def repo(path: Path) -> Path:
    path.mkdir(parents=True)
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    return path / ".git"


def fake(tmp_path, with_checkout=True):
    team_git = repo(tmp_path / "slm-1")
    checkout = tmp_path / "street-slm-1"
    checkout_git = repo(checkout)
    session = SimpleNamespace(
        git_dir=team_git,
        worktree=tmp_path / "slm-1",
        work_path=str(checkout) if with_checkout else "",
    )
    return session, team_git, checkout_git


def test_state_dirs_adds_the_real_checkout(tmp_path):
    statedirs._RESOLVED.clear()
    session, team_git, checkout_git = fake(tmp_path)
    assert [d.resolve() for d in state_dirs(session)] == [
        team_git.resolve(),
        checkout_git.resolve(),
    ]


def test_state_dirs_is_just_the_session_dir_without_a_separate_checkout(tmp_path):
    session, team_git, _ = fake(tmp_path, with_checkout=False)
    assert state_dirs(session) == [team_git]
    session.work_path = str(session.worktree)
    assert state_dirs(session) == [team_git]
    del session.work_path
    assert state_dirs(session) == [team_git]


def test_state_dirs_ignores_a_checkout_that_is_not_a_repo(tmp_path):
    statedirs._RESOLVED.clear()
    session, team_git, _ = fake(tmp_path)
    session.work_path = str(tmp_path / "gone")
    assert state_dirs(session) == [team_git]


def test_actions_recorded_in_the_checkout_are_seen(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    (second / "spp-comments.jsonl").write_text(
        json.dumps({"id": "r:1", "action": "replied", "at": "2026-12-17T13:15:00Z"}) + "\n"
    )
    assert read_actions(first) == {}
    assert read_actions([first, second])["r:1"]["action"] == "replied"


def test_the_latest_action_wins_across_dirs(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    (first / "spp-comments.jsonl").write_text(
        json.dumps({"id": "c:1", "action": "fixed", "at": "2026-12-17T13:20:00Z"}) + "\n"
    )
    (second / "spp-comments.jsonl").write_text(
        json.dumps({"id": "c:1", "action": "skipped", "at": "2026-12-17T13:10:00Z"}) + "\n"
    )
    assert read_actions([first, second])["c:1"]["action"] == "fixed"
    assert read_actions([second, first])["c:1"]["action"] == "fixed"


def test_the_newest_phase_wins_across_dirs(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    (first / "spp-phase.json").write_text(json.dumps({"phase": "execute"}))
    assert read_progress([first, second]).phase == "execute"
    before = progress_stamp([first, second])
    (second / "spp-phase.json").write_text(json.dumps({"phase": "human", "note": "x"}))
    later = (first / "spp-phase.json").stat().st_mtime_ns + 5_000_000_000
    os.utime(second / "spp-phase.json", ns=(later, later))
    assert read_progress([first, second]).phase == "human"
    assert progress_stamp([first, second]) != before
    assert read_progress(first).phase == "execute"


def test_progress_is_starting_when_no_dir_has_a_phase(tmp_path):
    assert read_progress([tmp_path, tmp_path / "missing"]).phase == "starting"


def test_a_stage_verdict_written_in_the_checkout_is_found(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    first.mkdir()
    second.mkdir()
    (second / "spp-stage.json").write_text(
        json.dumps({"role": "review", "verdict": "pass", "summary": "ok", "at": 300.0})
    )
    assert read_result(first, "review", 0.0) is None
    found = read_result([first, second], "review", 0.0)
    assert found is not None and found.verdict == "pass"
    assert read_result([first, second], "review", 400.0) is None


def test_builder_notes_and_requeue_and_plan_come_from_either_dir(tmp_path):
    first, second = tmp_path / "a", tmp_path / "b"
    (first / "spp-handoff").mkdir(parents=True)
    (second / "spp-handoff").mkdir(parents=True)
    (second / "spp-handoff" / "notes-builder.md").write_text("disputed finding 2")
    (second / "spp-requeue.json").write_text(json.dumps({"status": "requeued"}))
    (second / "spp-plan.json").write_text(json.dumps({"summary": "Rename the recorder"}))
    assert "disputed finding 2" in builder_replies([first, second])
    assert read_requeue([first, second])["status"] == "requeued"
    assert "Rename the recorder" in plan_context([first, second])


def test_write_everywhere_reaches_every_dir(tmp_path):
    statedirs._RESOLVED.clear()
    session, team_git, checkout_git = fake(tmp_path)
    write_everywhere(session, "spp-base", "origin/develop\n")
    assert (team_git / "spp-base").read_text() == "origin/develop\n"
    assert (checkout_git / "spp-base").read_text() == "origin/develop\n"


def test_remove_everywhere_clears_every_dir(tmp_path):
    statedirs._RESOLVED.clear()
    session, team_git, checkout_git = fake(tmp_path)
    write_everywhere(session, "spp-size-exception.json", "{}")
    statedirs.remove_everywhere(session, "spp-size-exception.json")
    assert not (team_git / "spp-size-exception.json").exists()
    assert not (checkout_git / "spp-size-exception.json").exists()
    statedirs.remove_everywhere(session, "spp-size-exception.json")
