"""Cycle spots an approved PR held by another reviewer's request for changes and tells the builder to dismiss it."""

from types import SimpleNamespace

from cyclecontrol.commentwatch import CommentWatcher


def test_the_builder_is_told_once_to_dismiss_a_stale_request_for_changes():
    sent, flags = [], set()
    state = {
        "open": True,
        "approved": False,
        "approvers": ["rio"],
        "blocking": ["emc"],
        "unresolved": 0,
        "ci": "SUCCESS",
        "head": "a1",
    }
    session = SimpleNamespace(
        issue=SimpleNamespace(id="SLM-1", team="T"),
        stopped=False,
        pty=SimpleNamespace(is_alive=lambda: True),
        health=lambda _after: "waiting",
        send=lambda text="", key="": sent.append(text),
    )
    store = SimpleNamespace(
        numbers={"SLM-1": 7},
        state_of=lambda key: state,
        notified=lambda flag: flag in flags,
        set_notified=lambda flag, value: flags.add(flag),
        save=lambda: None,
    )
    watcher = CommentWatcher.__new__(CommentWatcher)
    watcher._sessions = SimpleNamespace(all=lambda: [session])
    watcher._store = store
    watcher._settings = SimpleNamespace(waiting_after_seconds=60)
    watcher._team_of = lambda s: SimpleNamespace(github_repo="o/r")

    watcher._nudge_dismiss()
    watcher._nudge_dismiss()

    assert len(sent) == 1 and "dismiss.sh" in sent[0] and "@emc" in sent[0]
