import json
import subprocess
from types import SimpleNamespace

from cyclecontrol.bodycheck import BodyChecker
from cyclecontrol.config import TeamConfig

T0 = 1797242400.0
CREATED = "2026-12-14T10:00:00Z"


def iso(ts):
    from datetime import UTC, datetime

    return datetime.fromtimestamp(ts, UTC).isoformat()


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


class Env:
    def __init__(self, tmp_path, monkeypatch, worktree=True):
        self.now = T0 + 60
        self.sessions = Sessions()
        self.store = Store()
        self.store.flags["bodycheck-enabled-at"] = T0 - 100
        self.home = tmp_path / "home"
        self.home.mkdir()
        self.gitdir = tmp_path / "gitdir"
        self.gitdir.mkdir()
        self.worktree = worktree
        self.lines = []
        import cyclecontrol.bodycheck as module

        monkeypatch.setattr(module, "note", lambda title, message="": self.lines.append(title))
        self.team = TeamConfig("PP", self.home, "o/street", "spp-builder")
        self.session = SimpleNamespace(
            issue=SimpleNamespace(id="SLM-1"), worktree=self.home, finished=False
        )
        self.checker = BodyChecker(
            dict, self.sessions, self.store, clock=lambda: self.now, runner=self.run
        )

    def run(self, argv, **kwargs):
        if "worktree" in argv:
            out = f"worktree {self.home}\nbranch refs/heads/feature/x\n" if self.worktree else ""
            return subprocess.CompletedProcess(argv, 0, out, "")
        return subprocess.CompletedProcess(argv, 0, f"{self.gitdir}\n", "")

    def observe(self, head="a1", stats=(10, 2, 3), edited=None, created=CREATED):
        raw = {
            "createdAt": created,
            "lastEditedAt": edited,
            "headRefOid": head * 20,
            "headRefName": "feature/x",
            "additions": stats[0],
            "deletions": stats[1],
            "changedFiles": stats[2],
        }
        self.checker.observe(self.session, self.team, 5, "o/street#5", raw, {"branch": "feature/x"})

    def status(self):
        return self.checker.view(self.session)

    def push(self, head, stats=(20, 2, 4), wait=700):
        self.observe(head, stats)
        self.now += wait
        self.observe(head, stats)


def test_head_unchanged_is_fresh(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.observe()
    env.now += 5000
    env.observe()
    assert env.status() == {"status": "fresh"} and env.sessions.woken == []


def test_rebase_with_same_stats_never_flags(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.observe("a1")
    env.now += 10
    env.push("b2", stats=(10, 2, 3), wait=5000)
    assert env.status()["status"] == "fresh" and env.lines == []


def test_body_edited_after_the_push_is_fresh(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.observe("a1")
    env.now += 10
    env.observe("b2", (20, 2, 4))
    env.now += 700
    env.observe("b2", (20, 2, 4), edited=iso(env.now - 100))
    assert env.status()["status"] == "fresh" and env.sessions.woken == []


def test_stale_journals_and_wakes_once(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.observe("a1")
    env.now += 10
    env.push("b2")
    assert env.status()["status"] == "stale" and env.status()["head"] == "b2" * 20
    assert env.lines == [
        "SLM-1: PR #5 description may be out of date: 1 commit(s) pushed since it was last edited"
    ]
    assert len(env.sessions.woken) == 1
    assert "b2b2b2b" in env.sessions.woken[0][1] and "body-checked.sh" in env.sessions.woken[0][1]
    for _ in range(3):
        env.now += 400
        env.observe("b2", (20, 2, 4))
    assert len(env.lines) == 1 and len(env.sessions.woken) == 1


def test_grace_period_is_respected(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.observe("a1")
    env.now += 10
    env.push("b2", wait=500)
    assert env.status()["status"] == "pending" and env.sessions.woken == []


def test_record_naming_current_head_clears_it(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    (env.gitdir / "spp-body-head").write_text(
        json.dumps({"head": "b2" * 20, "at": "x", "kind": "checked", "reason": "ok"})
    )
    env.observe("a1")
    env.now += 10
    env.push("b2")
    assert env.status()["status"] == "fresh" and env.sessions.woken == [] and env.lines == []


def test_record_for_an_old_head_does_not_clear_it(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    (env.gitdir / "spp-body-head").write_text(json.dumps({"head": "a1" * 20}))
    env.observe("a1")
    env.now += 10
    env.push("b2")
    assert env.status()["status"] == "stale"


def test_no_worktree_treats_the_record_as_absent(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch, worktree=False)
    env.observe("a1")
    env.now += 10
    env.push("b2")
    assert env.status()["status"] == "stale" and len(env.sessions.woken) == 1


def test_pr_older_than_the_cutoff_is_never_flagged(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.observe("a1", created="2026-12-14T09:00:00Z")
    env.now += 10
    env.observe("b2", (20, 2, 4), created="2026-12-14T09:00:00Z")
    env.now += 5000
    env.observe("b2", (20, 2, 4), created="2026-12-14T09:00:00Z")
    assert env.status()["status"] == "fresh" and env.sessions.woken == [] and env.lines == []


def test_finished_session_is_journalled_but_not_woken(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    env.session.finished = True
    env.observe("a1")
    env.now += 10
    env.push("b2")
    assert len(env.lines) == 1 and env.sessions.woken == []


def test_check_is_throttled(tmp_path, monkeypatch):
    env = Env(tmp_path, monkeypatch)
    calls = []
    inner = env.run
    env.checker._run = lambda argv, **kw: (calls.append(argv), inner(argv, **kw))[1]
    env.observe("a1")
    env.now += 10
    env.push("b2")
    first = len(calls)
    env.now += 60
    env.observe("b2", (20, 2, 4))
    assert len(calls) == first
