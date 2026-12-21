import json
import subprocess
from types import SimpleNamespace

from cyclecontrol.comments import (
    CommentStore,
    PrFacts,
    ReviewItem,
    feedback_text,
    parse_pr,
)
from cyclecontrol.commentwatch import CommentWatcher
from cyclecontrol.server import ThrottledJournal
from cyclecontrol.sessions import SessionManager
from tests.test_comments import Fake, c, pr, review, thread
from tests.test_sessions import add_session, issue, settings_for

KEY = "o/abc#7"


def make_rig(tmp_path, monkeypatch):
    manager = SessionManager(settings_for(tmp_path))
    session = add_session(manager, tmp_path, issue("ABC-12", team="ABC"))
    session.started_at = 0.0
    session.pty.sent = []
    session.pty.write = session.pty.sent.append
    session.pty.last_output = 0.0
    monkeypatch.setattr(
        "cyclecontrol.sessions.threading.Timer",
        lambda *a, **k: type("T", (), {"start": lambda self: None})(),
    )
    fake = Fake()
    clock = {"now": 1000.0}
    watcher = CommentWatcher(
        manager._settings,
        manager,
        CommentStore(tmp_path / "c.json"),
        fake.fetch,
        fake.find,
        lambda: clock["now"],
        resolver=lambda _thread_id: None,
    )
    watcher._store.numbers["ABC-12"] = 7
    return watcher, session, fake, clock


def record_actions(session, **actions):
    rows = [json.dumps({"id": k, "action": v, "reply": "done"}) for k, v in actions.items()]
    (session.git_dir / "spp-comments.jsonl").write_text("\n".join(rows) + "\n")


def test_empty_and_praise_only_review_bodies_never_become_items():
    _, items = parse_pr(
        pr(
            reviews=[
                review(1, "sam", "COMMENTED", "Approving"),
                review(2, "sam", "APPROVED", "Approving."),
                review(3, "sam", "COMMENTED", "LGTM"),
                review(4, "sam", "COMMENTED", "  "),
                review(5, "sam", "COMMENTED", "Please handle the empty state"),
            ]
        )
    )
    assert [i.key for i in items] == ["r:5"]


def test_an_item_the_builder_already_recorded_is_never_delivered_again(tmp_path, monkeypatch):
    watcher, session, fake, _clock = make_rig(tmp_path, monkeypatch)
    watcher.poll()
    fake.raw = pr(
        threads=[
            thread("T1", [c(1, "sam", "Rename this")]),
            thread("T2", [c(2, "sam", "Add a test")]),
        ]
    )
    watcher.poll()
    record_actions(session, **{"t:1": "fixed", "t:2": "skipped"})
    assert watcher.tick() == []
    assert session.pty.sent == []
    assert watcher._store.pending_items(KEY) == []
    assert not (session.git_dir / "spp-feedback").exists()


def test_only_the_unrecorded_items_of_a_batch_are_sent(tmp_path, monkeypatch):
    watcher, session, fake, _clock = make_rig(tmp_path, monkeypatch)
    watcher.poll()
    fake.raw = pr(
        threads=[
            thread("T1", [c(1, "sam", "Rename this")]),
            thread("T2", [c(2, "sam", "Add a test")]),
        ]
    )
    watcher.poll()
    record_actions(session, **{"t:1": "replied"})
    assert watcher.tick() == ["ABC-12"]
    text = next((session.git_dir / "spp-feedback").glob("*.md")).read_text()
    assert "Add a test" in text and "Rename this" not in text


def test_a_review_body_that_repeats_a_recorded_one_does_not_wake_the_builder(tmp_path, monkeypatch):
    watcher, session, fake, _clock = make_rig(tmp_path, monkeypatch)
    watcher.poll()
    body = "Please also cover the empty state"
    fake.raw = pr(reviews=[review(10, "sam", "COMMENTED", body)])
    watcher.poll()
    record_actions(session, **{"r:10": "fixed"})
    watcher.tick()
    fake.raw = pr(
        reviews=[
            review(10, "sam", "COMMENTED", body),
            review(11, "sam", "COMMENTED", body),
        ]
    )
    watcher.poll()
    assert watcher.tick() == []
    assert session.pty.sent == []


def test_a_pending_item_whose_thread_was_resolved_meanwhile_is_not_sent(tmp_path, monkeypatch):
    watcher, session, fake, _clock = make_rig(tmp_path, monkeypatch)
    watcher.poll()
    fake.raw = pr(threads=[thread("T1", [c(1, "coderabbitai[bot]", "Nit")])])
    watcher.poll()
    fake.raw = pr(threads=[thread("T1", [c(1, "coderabbitai[bot]", "Nit")], resolved=True)])
    watcher._store.pr(KEY)["resolved_threads"] = ["T1"]
    assert watcher.tick() == []
    assert session.pty.sent == []


def test_a_coderabbit_follow_up_that_only_says_addressed_is_not_feedback():
    _, items = parse_pr(
        pr(
            threads=[
                thread(
                    "T1",
                    [
                        c(1, "coderabbitai[bot]", "Use a constant"),
                        c(2, "owner", "Done <!-- spp-builder -->"),
                        c(3, "coderabbitai[bot]", "✅ Addressed in commit abc123"),
                    ],
                )
            ]
        )
    )
    assert items == []


def test_body_only_coderabbit_findings_become_items_and_plain_bodies_do_not():
    _, items = parse_pr(
        pr(
            reviews=[
                review(
                    1,
                    "coderabbitai[bot]",
                    "COMMENTED",
                    "**Actionable comments posted: 0**\n<details><summary>🧹 Nitpick comments (1)</summary>"
                    "browser check missing</details>",
                ),
                review(2, "coderabbitai[bot]", "COMMENTED", "Looks fine overall"),
            ]
        )
    )
    assert [i.key for i in items] == ["r:1"]
    assert items[0].is_coderabbit and "browser check missing" in items[0].body


def item(body, key="r:1", url="https://x/r"):
    return ReviewItem(key, "review", "sam", False, False, body, url=url)


def test_a_long_review_body_is_cut_loudly_with_a_pointer_to_the_full_text(tmp_path):
    body = "\n".join(f"file {n}: change this" for n in range(1, 701))
    text = feedback_text(
        "o/abc", PrFacts(7, "OPEN", "", "b", ""), [item(body)], spill_dir=tmp_path / "full"
    )
    assert "[CUT: 400 of 700 lines shown" in text
    assert "file 400: change this" in text and "file 401" not in text
    full = (tmp_path / "full" / "r_1.md").read_text()
    assert "file 700: change this" in full
    assert str(tmp_path / "full" / "r_1.md") in text


def test_a_review_body_within_the_limit_is_never_cut():
    body = "\n".join(f"file {n}" for n in range(1, 150))
    text = feedback_text("o/abc", PrFacts(7, "OPEN", "", "b", ""), [item(body)])
    assert "CUT" not in text and "file 149" in text


def test_a_thread_with_more_comments_than_were_fetched_says_so():
    node = thread("T1", [c(1, "sam", "first"), c(2, "sam", "second")])
    node["comments"]["totalCount"] = 5
    _, items = parse_pr(pr(threads=[node]))
    assert "3 later comment(s) of this thread are not shown" in items[0].body


def test_repeat_journal_notices_are_kept_once_an_hour_per_ticket_and_kind(tmp_path):
    clock = {"now": 0.0}
    journal = ThrottledJournal(tmp_path / "j.jsonl", lambda: clock["now"])
    for _ in range(5):
        journal.record("SLM-1933 is picking up 2 review comments", "From @sam")
        journal.record("SLM-1933 was not re-queued", "blocked")
        clock["now"] += 60
    journal.record("SLM-2049 is picking up 1 review comment", "From @sam")
    journal.record("SLM-1933 needs you: something else", "")
    journal.record("SLM-1933 needs you: something else", "")
    assert len(journal.recent()) == 5
    clock["now"] += 3600
    journal.record("SLM-1933 is picking up 1 review comment", "From @sam")
    assert len(journal.recent()) == 6


def dismiss_rig(tmp_path, monkeypatch, code):
    watcher, session, _fake, _clock = make_rig(tmp_path, monkeypatch)
    calls = []
    watcher._run = lambda argv, **kw: (
        calls.append((argv, kw.get("cwd"))) or subprocess.CompletedProcess(argv, code, "", "no")
    )
    watcher._store.set_state(
        KEY,
        {
            "open": True,
            "approved": False,
            "approvers": ["rio"],
            "blocking": ["emc"],
            "unresolved": 0,
            "ci": "SUCCESS",
            "head": "a1",
        },
    )
    return watcher, session, calls


def test_a_stale_request_for_changes_is_dismissed_by_cycle_once_per_head(tmp_path, monkeypatch):
    watcher, session, calls = dismiss_rig(tmp_path, monkeypatch, 0)
    watcher._auto_dismiss()
    watcher._auto_dismiss()
    assert len(calls) == 1 and calls[0][0][1].endswith("dismiss.sh") and calls[0][0][2] == "7"
    assert watcher._store.notified(f"dismiss-nudge:{KEY}:a1")
    assert session.pty.sent == []


def test_a_refused_dismissal_leaves_the_builder_nudge_in_place(tmp_path, monkeypatch):
    watcher, _session, calls = dismiss_rig(tmp_path, monkeypatch, 1)
    watcher._auto_dismiss()
    assert len(calls) == 1 and not watcher._store.notified(f"dismiss-nudge:{KEY}:a1")


def test_an_approved_pr_with_a_blocking_review_is_polled_every_minute(tmp_path, monkeypatch):
    watcher, _session, _calls = dismiss_rig(tmp_path, monkeypatch, 0)
    watcher._store.pr(KEY)["checked_at"] = 1000.0 - 61
    assert watcher._due(KEY)
    watcher._store.pr(KEY)["checked_at"] = 1000.0 - 30
    assert not watcher._due(KEY)


def test_a_changed_ticket_is_flagged_in_the_feedback_file(tmp_path, monkeypatch):
    watcher, session, fake, _clock = make_rig(tmp_path, monkeypatch)
    asked = []
    watcher.ticket_changed = lambda issue_id, since: asked.append((issue_id, since)) or True
    watcher.poll()
    fake.raw = pr(threads=[thread("T1", [c(1, "sam", "Rename this")])])
    watcher.poll()
    assert watcher.tick() == ["ABC-12"]
    text = next((session.git_dir / "spp-feedback").glob("*.md")).read_text()
    assert "## The ticket changed" in text and asked[0][0] == "ABC-12"
    assert watcher._store.notified("ticket-seen:ABC-12") == 1000.0


def test_an_unchanged_ticket_adds_nothing_to_the_feedback_file(tmp_path, monkeypatch):
    watcher, session, fake, _clock = make_rig(tmp_path, monkeypatch)
    watcher.ticket_changed = lambda issue_id, since: False
    watcher.poll()
    fake.raw = pr(threads=[thread("T1", [c(1, "sam", "Rename this")])])
    watcher.poll()
    watcher.tick()
    text = next((session.git_dir / "spp-feedback").glob("*.md")).read_text()
    assert "The ticket changed" not in text


def test_without_a_ticket_check_nothing_is_asked(tmp_path, monkeypatch):
    watcher, session, _fake, _clock = make_rig(tmp_path, monkeypatch)
    assert watcher.ticket_edited(SimpleNamespace(issue=session.issue, started_at=0)) is False
