import subprocess
from types import SimpleNamespace

from cyclecontrol import journal
from cyclecontrol.config import TeamConfig
from cyclecontrol.selfassess import SELF_ASSESSMENT_MARKER, SelfAssessor

CREATED = "2026-12-14T10:00:00Z"
CREATED_TS = 1797242400.0


class Store:
    def __init__(self):
        self.flags = {}

    def notified(self, flag):
        return self.flags.get(flag)

    def set_notified(self, flag, value):
        self.flags[flag] = value

    def save(self):
        pass


class Sessions:
    def __init__(self):
        self.woken = []

    def wake(self, issue_id, prompt=""):
        self.woken.append((issue_id, prompt))
        return "started"


class Env:
    def __init__(self, tmp_path, record=True, installed=True, fail=0, own_repo=False):
        self.now = CREATED_TS + 600
        self.calls = []
        self.fail = fail
        self.sessions = Sessions()
        self.store = Store()
        self.home = tmp_path / "builder-home"
        self.home.mkdir()
        self.street = tmp_path / "street"
        self.street.mkdir()
        self.branch_tree = self.home if own_repo else tmp_path / "street-wt"
        self.branch_tree.mkdir(exist_ok=True)
        self.gitdir = tmp_path / "gitdir"
        self.gitdir.mkdir()
        if record:
            (self.gitdir / "spp-selfreview.jsonl").write_text('{"round":1}\n')
        self.script = tmp_path / "self-assessment.mjs"
        if installed:
            self.script.write_text("")
        self.team = TeamConfig("PP", self.home, "o/street", "spp-builder")
        self.street_team = TeamConfig("ST", self.street, "o/street", "spp-builder")
        self.session = SimpleNamespace(
            issue=SimpleNamespace(id="SLM-1"), worktree=self.home, finished=False
        )
        self.assessor = SelfAssessor(
            lambda: {"ST": self.street_team},
            self.sessions,
            self.store,
            clock=lambda: self.now,
            runner=self.run,
            spawn=lambda work: work(),
            script=self.script,
        )

    def run(self, argv, **kwargs):
        self.calls.append((argv, kwargs.get("cwd")))
        if argv[0] == "git" and "worktree" in argv:
            repo = argv[2]
            if repo == str(self.street) and self.branch_tree != self.home:
                out = f"worktree {self.street}\nbranch refs/heads/main\n\nworktree {self.branch_tree}\nbranch refs/heads/feature/x\n"
            elif repo == str(self.home) and self.branch_tree == self.home:
                out = f"worktree {self.home}\nbranch refs/heads/feature/x\n"
            else:
                out = f"worktree {repo}\nbranch refs/heads/main\n"
            return subprocess.CompletedProcess(argv, 0, out, "")
        if argv[0] == "git":
            return subprocess.CompletedProcess(argv, 0, f"{self.gitdir}\n", "")
        if self.fail > 0:
            self.fail -= 1
            return subprocess.CompletedProcess(argv, 1, "", "boom")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def node_calls(self):
        return [c for c in self.calls if c[0][0] == "node"]

    def observe(self, comments=(), created=CREATED):
        raw = {
            "createdAt": created,
            "headRefName": "feature/x",
            "comments": {"nodes": [{"body": b} for b in comments]},
        }
        self.assessor.observe(
            self.session, self.team, 5, "o/street#5", raw, {"branch": "feature/x", "head": "abc"}
        )


def titles(monkeypatch):
    lines = []
    monkeypatch.setattr(journal, "note", lambda title, message="": None)
    import cyclecontrol.selfassess as module

    monkeypatch.setattr(module, "note", lambda title, message="": lines.append(title))
    return lines


def test_marker_present_posts_nothing(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path)
    env.observe([f"x {SELF_ASSESSMENT_MARKER}"])
    assert env.node_calls() == [] and lines == []
    assert env.assessor.view(env.session)["status"] == "posted"


def test_missing_marker_with_a_recorded_round_runs_the_script_once_in_the_branch_worktree(
    tmp_path, monkeypatch
):
    lines = titles(monkeypatch)
    env = Env(tmp_path, own_repo=True)
    env.observe()
    assert env.node_calls() == [
        (["node", str(env.script), "--pr", "https://github.com/o/street/pull/5"], str(env.home))
    ]
    assert lines == ["SLM-1: Posted the self-assessment on PR #5 (the builder had not)"]
    assert env.assessor.view(env.session)["status"] == "posted-by-cycle"
    env.now += 400
    env.observe([SELF_ASSESSMENT_MARKER])
    assert len(env.node_calls()) == 1
    assert env.assessor.view(env.session)["status"] == "posted-by-cycle"


def test_street_pr_runs_in_the_worktree_of_the_other_repo(tmp_path, monkeypatch):
    titles(monkeypatch)
    env = Env(tmp_path)
    env.branch_tree = tmp_path / "street-wt"
    env.observe()
    assert env.node_calls()[0][1] == str(tmp_path / "street-wt")
    assert env.node_calls()[0][1] != str(env.home)


def test_missing_marker_without_a_record_flags_wakes_once_and_posts_nothing(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path, record=False)
    env.store.flags["selfassess-enabled-at"] = CREATED_TS - 60
    env.observe()
    env.now += 400
    env.observe()
    assert env.node_calls() == []
    assert lines == ["SLM-1: No self-review was recorded for PR #5"]
    assert len(env.sessions.woken) == 1
    assert "spp-reviewer" in env.sessions.woken[0][1] and "qa-swarm" in env.sessions.woken[0][1]
    assert env.assessor.view(env.session)["status"] == "missing"
    assert env.assessor.view(env.session)["checkedAt"]


def test_a_factory_ticket_is_never_told_to_run_its_own_review(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path, record=False)
    env.session.factory = True
    env.store.flags["selfassess-enabled-at"] = CREATED_TS - 60
    env.observe()
    env.now += 400
    env.observe()
    assert lines == [] and env.sessions.woken == [] and env.node_calls() == []
    assert env.assessor.view(env.session)["status"] == "pending"


def test_a_pr_younger_than_two_minutes_is_left_alone(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path, record=False)
    env.now = CREATED_TS + 60
    env.observe()
    assert env.node_calls() == [] and env.sessions.woken == [] and lines == []
    assert env.assessor.view(env.session)["status"] == "pending"


def test_a_failed_post_backs_off_then_retries_and_stops_after_three(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path, fail=2)
    env.observe()
    env.now += 200
    env.observe()
    assert len(env.node_calls()) == 1
    env.now += 200
    env.observe()
    assert len(env.node_calls()) == 2
    env.now += 700
    env.observe()
    assert len(env.node_calls()) == 3
    assert lines == ["SLM-1: Posted the self-assessment on PR #5 (the builder had not)"]


def test_a_post_that_keeps_failing_stops_after_three_attempts(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path, fail=99)
    for _ in range(8):
        env.now += 5000
        env.observe()
    assert len(env.node_calls()) == 3 and lines == []


def test_script_not_installed_fails_soft(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path, installed=False)
    env.observe()
    assert env.node_calls() == [] and lines == []
    assert env.assessor.view(env.session)["status"] == "pending"


def test_a_pr_opened_before_the_check_was_enabled_is_never_flagged_or_woken(tmp_path, monkeypatch):
    lines = titles(monkeypatch)
    env = Env(tmp_path, record=False)
    env.observe()
    env.now += 400
    env.observe()
    assert lines == []
    assert env.sessions.woken == []
    assert env.node_calls() == []
    assert env.assessor.view(env.session)["status"] == "pending"
    assert env.store.flags["selfassess-enabled-at"] == CREATED_TS + 600


def test_a_pr_opened_before_the_check_was_enabled_still_gets_its_comment_when_a_round_exists(
    tmp_path, monkeypatch
):
    titles(monkeypatch)
    env = Env(tmp_path, record=True)
    env.observe()
    assert len(env.node_calls()) == 1
