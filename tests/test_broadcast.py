import asyncio
import threading
import time
from types import SimpleNamespace

from cyclecontrol.broadcast import PendingMessages, broadcast, with_pending


class Pty:
    def __init__(self, alive):
        self.alive = alive

    def is_alive(self):
        return self.alive


def fake(issue_id, alive=True, factory=True, finished=False, delay=0.0, stage_live=False):
    sent = []

    def send(text="", key=""):
        time.sleep(delay)
        sent.append(text)

    return SimpleNamespace(
        issue=SimpleNamespace(id=issue_id),
        pty=Pty(alive),
        factory=factory,
        finished=finished,
        stage_live=stage_live,
        send=send,
        sent=sent,
    )


class Manager:
    def __init__(self, sessions, outcome="started"):
        self._sessions = sessions
        self.outcome = outcome
        self.woken = []

    def all(self):
        return list(self._sessions)

    def wake(self, issue_id, prompt="", ignore_cap=False):
        self.woken.append((issue_id, prompt, ignore_cap))
        if isinstance(self.outcome, Exception):
            raise self.outcome
        return self.outcome


def run(manager, tmp_path, **kwargs):
    pending = PendingMessages(tmp_path / "pending.json")
    results = asyncio.run(broadcast(manager, pending, "hello", **kwargs))
    return {r["ticket"]: r for r in results}, pending


def test_live_builders_get_it_and_sleepers_are_kept_pending(tmp_path):
    live, asleep = fake("A-1"), fake("A-2", alive=False)
    manager = Manager([live, asleep, fake("A-3", factory=False), fake("A-4", finished=True)])
    results, pending = run(manager, tmp_path)
    assert set(results) == {"A-1", "A-2"}
    assert results["A-1"]["status"] == "sent" and live.sent == ["hello"]
    assert results["A-2"]["status"] == "pending"
    assert manager.woken == []
    assert pending.count("A-2") == 1


def test_live_only_skips_sleepers_and_stores_nothing(tmp_path):
    manager = Manager([fake("A-1", alive=False)])
    results, pending = run(manager, tmp_path, live_only=True)
    assert results["A-1"]["status"] == "skipped"
    assert pending.count("A-1") == 0


def test_wake_uses_the_cap_and_reports_queued(tmp_path):
    manager = Manager([fake("A-1", alive=False)], outcome="queued")
    results, _ = run(manager, tmp_path, wake=True)
    assert results["A-1"]["status"] == "queued"
    assert manager.woken == [("A-1", "hello", False)]


def test_wake_started_and_failures_are_reported(tmp_path):
    manager = Manager([fake("A-1", alive=False)])
    assert run(manager, tmp_path, wake=True)[0]["A-1"]["status"] == "woken"
    manager = Manager([fake("A-1", alive=False)], outcome=OSError("no worktree"))
    result = run(manager, tmp_path, wake=True)[0]["A-1"]
    assert result["status"] == "failed" and "no worktree" in result["reason"]


def test_ticket_filter_and_unknown_ticket(tmp_path):
    first, second = fake("A-1"), fake("A-2")
    results, _ = run(Manager([first, second]), tmp_path, tickets=["a-1", "Z-9"])
    assert results["A-1"]["status"] == "sent" and second.sent == []
    assert results["Z-9"]["status"] == "failed"


def test_sends_run_concurrently_within_the_bound(tmp_path):
    sessions = [fake(f"A-{i}", delay=0.2) for i in range(8)]
    started = time.monotonic()
    run(Manager(sessions), tmp_path)
    assert time.monotonic() - started < 1.0
    active, peak, lock = 0, 0, threading.Lock()

    def slow(text="", key=""):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1

    many = [fake(f"B-{i}") for i in range(20)]
    for s in many:
        s.send = slow
    pending = PendingMessages(tmp_path / "p2.json")
    asyncio.run(broadcast(Manager(many), pending, "x", concurrency=4))
    assert peak <= 4


def test_pending_is_delivered_once_with_the_next_prompt(tmp_path):
    pending = PendingMessages(tmp_path / "pending.json")
    pending.add("A-1", "one")
    pending.add("A-1", "two")
    prompt = with_pending(pending, "A-1", "resume now")
    assert "- one" in prompt and "- two" in prompt and prompt.endswith("resume now")
    assert with_pending(pending, "A-1", "again") == "again"
    assert PendingMessages(tmp_path / "pending.json").count("A-1") == 0


def test_a_ticket_whose_live_process_is_a_reviewer_keeps_the_message_for_the_builder(tmp_path):
    reviewing = fake("SLM-1", stage_live=True)
    results, pending = run(Manager([reviewing]), tmp_path)
    assert reviewing.sent == []
    assert results["SLM-1"]["status"] == "pending"
    assert pending.count("SLM-1") == 1
