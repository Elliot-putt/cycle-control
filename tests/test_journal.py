import json
import os

from cyclecontrol import journal
from cyclecontrol.journal import KEEP, Journal
from cyclecontrol.sessions import notify


def test_a_record_is_kept_on_disk_with_its_issue_and_read_back_newest_first(tmp_path):
    clock = {"now": 100.0}
    book = Journal(tmp_path / "j.jsonl", lambda: clock["now"])
    book.record("ABC-12 is picking up 2 review comments", "From @sam")
    clock["now"] = 200.0
    book.record("Back after 40 min asleep", "Checking every PR now")
    assert [e["issue"] for e in book.recent()] == ["", "ABC-12"]
    assert [e["at"] for e in book.recent()] == [200.0, 100.0]
    lines = (tmp_path / "j.jsonl").read_text().splitlines()
    assert json.loads(lines[0])["title"] == "ABC-12 is picking up 2 review comments"
    assert Journal(tmp_path / "j.jsonl").recent(1)[0]["message"] == "Checking every PR now"


def test_the_journal_never_grows_past_its_keep(tmp_path):
    book = Journal(tmp_path / "j.jsonl")
    for n in range(KEEP + 25):
        book.record(f"XY-{n} note")
    assert len(book.recent(10_000)) == KEEP
    assert Journal(tmp_path / "j.jsonl").recent(1)[0]["title"] == f"XY-{KEEP + 24} note"


def test_every_desktop_notification_also_lands_in_the_installed_journal(tmp_path, monkeypatch):
    monkeypatch.setitem(os.environ, "CYCLE_NO_NOTIFY", "1")
    book = Journal(tmp_path / "j.jsonl")
    journal.install(book)
    try:
        notify("ABC-12 is ready to merge", "PR #7")
        journal.note("ABC-12 has a merge conflict on PR #7", "Handed to the builder")
    finally:
        journal.install(None)
    assert [e["title"] for e in book.recent()] == [
        "ABC-12 has a merge conflict on PR #7",
        "ABC-12 is ready to merge",
    ]
    notify("Nothing installed", "goes nowhere")
    assert len(book.recent()) == 2


def test_a_big_journal_file_is_cut_to_its_newest_lines_and_a_big_log_keeps_its_tail(tmp_path):
    import json

    from cyclecontrol.journal import Journal, trim_log

    path = tmp_path / "journal.jsonl"
    path.write_text("".join(json.dumps({"title": f"line {n}"}) + "\n" for n in range(500)))
    journal = Journal(path)
    assert journal.compact(max_bytes=10, keep_lines=3) is True
    assert [json.loads(line)["title"] for line in path.read_text().splitlines()] == [
        "line 497",
        "line 498",
        "line 499",
    ]
    assert journal.compact(max_bytes=10_000_000) is False
    log = tmp_path / "launchd.log"
    log.write_bytes(b"old " * 100 + b"newest")
    assert trim_log(log, max_bytes=100, keep_bytes=6) is True
    assert log.read_bytes() == b"" and (tmp_path / "launchd.log.1").read_bytes() == b"newest"
    assert trim_log(log, max_bytes=100) is False
