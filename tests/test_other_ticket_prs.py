from types import SimpleNamespace

from cyclecontrol.commentwatch import CommentWatcher


def session(issue_id="SLM-2230"):
    return SimpleNamespace(issue=SimpleNamespace(id=issue_id), pr_urls=list)


def test_a_branch_naming_another_ticket_is_not_this_builders_pr():
    names = CommentWatcher._names_other_ticket
    assert names(session(), "docs/slm-2179-recording-notes")
    assert not names(session(), "feature/slm-2230")
    assert not names(session(), "feature/slm-2230-follow-up")
    assert not names(session(), "")
    assert not names(session(), "main")


def test_a_stored_stack_entry_from_another_ticket_is_dropped_from_the_stack():
    watcher = CommentWatcher.__new__(CommentWatcher)
    team = SimpleNamespace(github_repo="o/r")
    store = SimpleNamespace(
        numbers={"SLM-2230": 39074},
        stacked={"SLM-2230": [38358, 39075]},
        notified=lambda key: None,
        state_of=lambda key: {"branch": "docs/slm-2179-notes"} if key.endswith("#38358") else {},
    )
    watcher._store = store
    watcher.pr_key = lambda team, n: f"{team.github_repo}#{n}"
    assert watcher._stacked(session(), team) == [39075]
    assert store.stacked["SLM-2230"] == [39075]
