import asyncio
import subprocess
import threading

from cyclecontrol import server
from cyclecontrol import sessions as sessions_module
from cyclecontrol.sessions import Session
from tests.test_sessions import issue, settings_for

LINK = b"https://github.com/AgentSoftware/street/pull/36269\r\n"


class ChatPty:
    def __init__(self, text=LINK):
        self.text = text
        self.last_output = 100.0
        self.pid = 0

    def is_alive(self):
        return True

    def tail(self, limit=6000):
        return self.text


def chat_session(tmp_path, name="PP-1"):
    gitdir = tmp_path / name
    gitdir.mkdir()
    return Session(issue(name), "plan", tmp_path, gitdir, ChatPty())


def count_forks(monkeypatch):
    calls = []
    real = subprocess.run

    def counting(*args, **kwargs):
        calls.append(args[0])
        return real(*args, **kwargs)

    monkeypatch.setattr(sessions_module.subprocess, "run", counting)
    return calls


def test_origin_lookup_forks_once_per_session_however_often_links_are_read(tmp_path, monkeypatch):
    session = chat_session(tmp_path)
    session.pty.text = b"https://github.com/Other/thing/pull/5\r\n"
    calls = count_forks(monkeypatch)
    for _ in range(5):
        session.pr_urls_from_chat()
        session._garbled("https://github.com/Other/thing/pull/5")
    assert len(calls) == 1


def test_known_repo_links_never_fork(tmp_path, monkeypatch):
    session = chat_session(tmp_path)
    calls = count_forks(monkeypatch)
    assert session.pr_urls_from_chat() == ["https://github.com/AgentSoftware/street/pull/36269"]
    assert calls == []


def test_chat_links_are_cached_until_output_or_labels_change(tmp_path):
    session = chat_session(tmp_path)
    first = session.pr_urls_from_chat()
    session.pty.text = b"https://github.com/AgentSoftware/street/pull/1\r\n"
    assert session.pr_urls_from_chat() == first
    session.pty.last_output = 200.0
    assert session.pr_urls_from_chat() == ["https://github.com/AgentSoftware/street/pull/1"]
    session.pty.text = b"https://github.com/AgentSoftware/street/pull/2\r\n"
    session.labelled.append("https://github.com/Other/thing/pull/9")
    assert session.pr_urls_from_chat() == ["https://github.com/AgentSoftware/street/pull/2"]


def test_a_cached_result_cannot_be_mutated_by_callers(tmp_path):
    session = chat_session(tmp_path)
    session.pr_urls_from_chat().clear()
    assert len(session.pr_urls_from_chat()) == 1


def make_app(tmp_path):
    settings = settings_for(
        tmp_path,
        comments_file=str(tmp_path / "c.json"),
        journal_file=str(tmp_path / "j.jsonl"),
        webhook_repos="",
        webhook_secret="",
    )
    app = server.App(settings)
    builds = []

    def state():
        builds.append(1)
        return {"n": len(builds)}

    app.state = state
    return app, builds


def test_state_is_cached_within_the_ttl_and_shared_by_concurrent_requests(tmp_path):
    app, builds = make_app(tmp_path)

    async def run():
        first = await asyncio.gather(*(app.cached_state() for _ in range(5)))
        second = await app.cached_state()
        return first, second

    first, second = asyncio.run(run())
    assert len(builds) == 1
    assert all(item == {"n": 1} for item in first) and second == {"n": 1}


def test_state_is_rebuilt_after_the_ttl(tmp_path, monkeypatch):
    app, _ = make_app(tmp_path)
    clock = {"now": 1000.0}
    monkeypatch.setattr(server.time, "monotonic", lambda: clock["now"])

    async def run():
        await app.cached_state()
        clock["now"] += server.STATE_TTL_SECONDS + 0.1
        return await app.cached_state()

    assert asyncio.run(run()) == {"n": 2}


def test_a_write_voids_the_cache_and_a_build_that_started_before_it(tmp_path):
    app, builds = make_app(tmp_path)

    async def run():
        await app.cached_state()
        app.invalidate_state()
        after = await app.cached_state()
        return after

    assert asyncio.run(run()) == {"n": 2}

    async def racing():
        started = threading.Event()
        release = threading.Event()
        real = app.state

        def slow():
            started.set()
            release.wait(5)
            return real()

        app.invalidate_state()
        app.state = slow
        task = asyncio.ensure_future(app.cached_state())
        while not started.is_set():
            await asyncio.sleep(0.005)
        app.state = real
        app.invalidate_state()
        fresh = await app.cached_state()
        release.set()
        await task
        return fresh, await app.cached_state()

    before = len(builds)
    fresh, again = asyncio.run(racing())
    assert fresh["n"] == before + 1
    assert again == fresh


def test_non_get_requests_invalidate_around_the_handler(tmp_path):
    app, _ = make_app(tmp_path)
    seen = []

    class Request:
        method = "POST"

    async def handler(request):
        seen.append(app._state_gen)
        return "ok"

    start = app._state_gen
    assert asyncio.run(app.invalidate_state_on_writes(Request(), handler)) == "ok"
    assert seen == [start + 1] and app._state_gen == start + 2

    Request.method = "GET"
    asyncio.run(app.invalidate_state_on_writes(Request(), handler))
    assert app._state_gen == start + 2
