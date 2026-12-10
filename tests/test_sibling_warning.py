import subprocess

from cyclecontrol import sessions
from cyclecontrol.sessions import SessionManager, changed_files, sibling_warning
from tests.test_sessions import add_session, issue, settings_for


def test_warning_names_siblings_sharing_files_the_ticket_mentions_or_the_builder_changed():
    item = issue(description="Extend the RecorderClass in app/Recorder/RecorderClass.php")
    siblings = {"PP-1": {"app/Recorder/RecorderClass.php", "a.txt"}, "PP-2": {"other.py"}}
    warning = sibling_warning(item, set(), siblings)
    assert "PP-1" in warning and "PP-2" not in warning
    assert "PP-2" in sibling_warning(issue(), {"other.py"}, siblings)
    assert sibling_warning(issue(), set(), siblings) == ""


def test_starting_a_builder_attaches_the_warning_and_does_not_block(tmp_path, monkeypatch):
    manager = SessionManager(settings_for(tmp_path))
    add_session(manager, tmp_path, issue("PP-1"))
    monkeypatch.setattr(sessions, "changed_files", lambda worktree, base: {"src/Recorder.php"})
    mine = add_session(manager, tmp_path, issue("PP-2", description="fix src/Recorder.php"))
    manager._warn_siblings(mine)
    assert "PP-1" in mine.sibling_warning
    assert mine.summary(60)["siblingWarning"] == mine.sibling_warning


def test_a_lone_builder_gets_no_warning(tmp_path, monkeypatch):
    manager = SessionManager(settings_for(tmp_path))
    only = add_session(manager, tmp_path, issue("PP-1"))
    manager._warn_siblings(only)
    assert only.sibling_warning == ""


def test_changed_files_lists_committed_and_uncommitted_changes_against_the_base(tmp_path):
    def git(*args):
        subprocess.run(["git", "-C", str(tmp_path), *args], check=True, capture_output=True)

    git("init", "-q", "-b", "main")
    git("config", "user.email", "t@t")
    git("config", "user.name", "t")
    (tmp_path / "a.txt").write_text("a")
    git("add", "a.txt")
    git("commit", "-qm", "a")
    git("update-ref", "refs/remotes/origin/main", "HEAD")
    (tmp_path / "b.txt").write_text("b")
    git("add", "b.txt")
    git("commit", "-qm", "b")
    (tmp_path / "a.txt").write_text("changed")
    assert changed_files(tmp_path, "main") == {"a.txt", "b.txt"}
