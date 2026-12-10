import subprocess

from cyclecontrol.comments import conflict_prompt
from cyclecontrol.sessions import SessionManager
from tests.test_comments import c, pr, thread
from tests.test_feedback_dedupe import make_rig
from tests.test_sessions import add_session, issue

BASE_KEY = "o/abc#8"
KEY = "o/abc#7"


def with_base_owner(tmp_path, watcher, branch_known=True):
    manager = watcher._sessions
    base = add_session(manager, tmp_path, issue("ABC-13", team="ABC"))
    base.pty.last_output = 0.0
    if branch_known:
        watcher._store.numbers["ABC-13"] = 8
    return base


def test_the_base_prs_review_items_never_reach_a_stacked_siblings_session(tmp_path, monkeypatch):
    watcher, sibling, _fake, _clock = make_rig(tmp_path, monkeypatch)
    base = with_base_owner(tmp_path, watcher)
    watcher._store.stacked["ABC-12"] = [8]
    watcher._store.set_state(BASE_KEY, {"open": True, "branch": base.issue.branch})
    assert watcher.owner_elsewhere(sibling, BASE_KEY) == "ABC-13"
    assert watcher.owner_elsewhere(base, BASE_KEY) == ""
    watcher._store.record(BASE_KEY, [_item()])
    assert watcher.tick() == []
    assert sibling.pty.sent == []


def _item():
    from cyclecontrol.comments import parse_pr

    return parse_pr(pr(threads=[thread("T1", [c(1, "sam", "Why?")])]))[1][0]


def test_the_owner_is_found_by_branch_even_before_its_pr_number_is_known(tmp_path, monkeypatch):
    watcher, sibling, _fake, _clock = make_rig(tmp_path, monkeypatch)
    base = with_base_owner(tmp_path, watcher, branch_known=False)
    watcher._store.set_state(BASE_KEY, {"open": True, "branch": base.issue.branch})
    assert watcher.owner_elsewhere(sibling, BASE_KEY) == "ABC-13"


def test_a_sibling_whose_own_branch_is_the_prs_branch_is_not_its_own_owner_elsewhere(
    tmp_path, monkeypatch
):
    watcher, sibling, _fake, _clock = make_rig(tmp_path, monkeypatch)
    watcher._store.set_state(KEY, {"open": True, "branch": sibling.issue.branch})
    assert watcher.owner_elsewhere(sibling, KEY) == ""


def behind_rig(tmp_path, monkeypatch, contained):
    watcher, session, _fake, clock = make_rig(tmp_path, monkeypatch)
    calls = []

    def runner(argv, **kw):
        calls.append(argv)
        code = (0 if contained else 1) if "--is-ancestor" in argv else 0
        return subprocess.CompletedProcess(argv, code, "", "")

    watcher._run = runner
    watcher._store.set_state(
        KEY,
        {
            "open": True,
            "approved": True,
            "base": "feature ABC-9",
            "failing": ["branch-up-to-date"],
            "labels": [],
        },
    )
    session.pty.last_output = 0.0
    session.pty.pid = 0
    sent, told = [], []
    monkeypatch.setattr(
        SessionManager, "wake", lambda self, i, prompt="": sent.append(prompt) or "running"
    )
    watcher._notify = lambda title, message: told.append((title, message))
    return watcher, session, clock, calls, sent, told


def run_unstick(watcher, clock):
    watcher._unstick()
    clock["now"] += 700
    watcher._unstick()


def test_a_behind_nudge_on_a_stacked_pr_checks_the_real_cause_first(tmp_path, monkeypatch):
    watcher, session, clock, calls, sent, told = behind_rig(tmp_path, monkeypatch, contained=True)
    monkeypatch.setattr(type(session), "health", lambda self, after: "waiting")
    run_unstick(watcher, clock)
    assert sent == [] and session.pty.sent == []
    assert any("--is-ancestor" in argv for argv in calls)
    assert len(told) == 1 and "behind develop, not behind its base" in told[0][0]
    run_unstick(watcher, clock)
    assert len(told) == 1


def test_a_stacked_branch_really_behind_its_base_is_still_told_to_rebase(tmp_path, monkeypatch):
    watcher, session, clock, _calls, sent, told = behind_rig(tmp_path, monkeypatch, contained=False)
    monkeypatch.setattr(type(session), "health", lambda self, after: "waiting")
    run_unstick(watcher, clock)
    assert len(sent) == 1 and "origin/feature ABC-9" in sent[0] and told == []


def conflicting_stack(tmp_path, monkeypatch):
    watcher, session, _fake, clock = make_rig(tmp_path, monkeypatch)
    base = with_base_owner(tmp_path, watcher)
    base.issue = issue("ABC-13", team="ABC")
    sent = []
    monkeypatch.setattr(
        SessionManager, "wake", lambda self, i, prompt="": sent.append(prompt) or "running"
    )
    state = {
        "open": True,
        "conflicting": True,
        "head": "h1",
        "base": base.issue.branch,
        "draft": False,
    }
    watcher._store.set_state(KEY, state)
    watcher._store.set_state(BASE_KEY, {"open": True, "head": "b1"})
    return watcher, session, clock, sent, state


def dispatch(watcher, session, state):
    from cyclecontrol.comments import conflict_item

    item = conflict_item(state, "https://github.com/o/abc", 7)
    return watcher._dispatch_conflict(session, KEY, 7, state, item)


def test_no_conflict_nudge_while_the_stacked_base_is_still_moving(tmp_path, monkeypatch):
    watcher, session, clock, sent, state = conflicting_stack(tmp_path, monkeypatch)
    watcher._store.set_notified(f"base-head:{KEY}", ["b0", clock["now"]])
    assert dispatch(watcher, session, state) is False and sent == []
    clock["now"] += 601
    assert dispatch(watcher, session, state) is True and len(sent) == 1


def test_a_settled_base_does_not_hold_the_conflict_back(tmp_path, monkeypatch):
    watcher, session, _clock, sent, state = conflicting_stack(tmp_path, monkeypatch)
    assert dispatch(watcher, session, state) is True and len(sent) == 1


def test_identical_conflict_prompts_are_not_sent_within_ten_minutes(tmp_path, monkeypatch):
    watcher, session, clock, sent, _state = conflicting_stack(tmp_path, monkeypatch)
    prompt = conflict_prompt(7, "develop")
    assert watcher._wake_conflict(session, KEY, prompt) is True
    clock["now"] += 599
    assert watcher._wake_conflict(session, KEY, prompt) is False
    assert watcher._wake_conflict(session, KEY, prompt + " again") is True
    clock["now"] += 601
    assert watcher._wake_conflict(session, KEY, prompt + " again") is True
    assert len(sent) == 3
