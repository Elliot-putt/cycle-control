import asyncio
import hashlib
import hmac
import json
import subprocess

import pytest

from cyclecontrol import server, webhooks
from cyclecontrol.webhooks import (
    Debouncer,
    WebhookSupervisor,
    forwarder_command,
    parse_repos,
    pr_of_event,
    remove_stale_hooks,
    signature_valid,
)
from tests import test_comments
from tests.test_comments import c, pr, thread
from tests.test_sessions import settings_for

rig = test_comments.rig

SECRET = "s3cret"
REPO = "AgentSoftware/street-partner-platform"


class FakeProc:
    def __init__(self, argv):
        self.argv = argv
        self.exited = False
        self.terminated = False
        self.killed = False
        self.ignore_term = False

    def poll(self):
        return 0 if self.exited else None

    def terminate(self):
        self.terminated = True
        if not self.ignore_term:
            self.exited = True

    def wait(self, timeout=None):
        if not self.exited:
            raise subprocess.TimeoutExpired("gh", timeout)

    def kill(self):
        self.killed = True
        self.exited = True


class Spawner:
    def __init__(self):
        self.procs = []

    def __call__(self, argv):
        proc = FakeProc(argv)
        self.procs.append(proc)
        return proc


class Runner:
    def __init__(self, hooks):
        self.hooks = hooks
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append(argv)
        out = json.dumps(self.hooks) if argv[-1].endswith("/hooks") else ""
        return subprocess.CompletedProcess(argv, 0, out, "")


@pytest.fixture(autouse=True)
def no_real_processes(monkeypatch):
    monkeypatch.setattr(webhooks, "process_table", lambda: "")
    monkeypatch.setattr(server, "install_shutdown_cleanup", lambda supervisor: None)


def supervisor(repos=(REPO,), hooks=()):
    spawner, clock, runner = Spawner(), {"now": 1000.0}, Runner(list(hooks))
    sup = WebhookSupervisor(
        list(repos), 8770, SECRET, spawn=spawner, clock=lambda: clock["now"], runner=runner
    )
    return sup, spawner, clock, runner


def sign(body, secret=SECRET):
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def test_signature_accepts_only_the_hmac_of_the_raw_body():
    body = b'{"a": 1}'
    assert signature_valid(SECRET, body, sign(body))
    assert not signature_valid(SECRET, body, sign(body, "other"))
    assert not signature_valid(SECRET, body, sign(b"changed"))
    assert not signature_valid(SECRET, body, None)
    assert not signature_valid("", body, sign(body, ""))


@pytest.mark.parametrize(
    "event,payload",
    [
        ("pull_request_review", {"pull_request": {"number": 7}}),
        ("pull_request_review_comment", {"pull_request": {"number": 7}}),
        ("pull_request_review_thread", {"pull_request": {"number": 7}}),
        ("pull_request", {"pull_request": {"number": 7}}),
        ("issue_comment", {"issue": {"number": 7, "pull_request": {"url": "x"}}}),
    ],
)
def test_each_of_the_five_events_routes_to_its_repo_and_pr(event, payload):
    payload["repository"] = {"full_name": REPO}
    assert pr_of_event(event, payload) == (REPO, 7)


def test_a_comment_on_a_plain_issue_or_an_unknown_event_is_ignored():
    repo = {"full_name": REPO}
    assert pr_of_event("issue_comment", {"repository": repo, "issue": {"number": 7}}) is None
    assert pr_of_event("push", {"repository": repo, "pull_request": {"number": 7}}) is None
    assert pr_of_event("pull_request", {"pull_request": {"number": 7}}) is None


def test_the_forwarder_command_line_is_exact():
    assert forwarder_command(REPO, 8770, SECRET) == [
        "gh",
        "webhook",
        "forward",
        f"--repo={REPO}",
        (
            "--events=pull_request_review,pull_request_review_comment,issue_comment,"
            "pull_request_review_thread,pull_request"
        ),
        "--url=http://127.0.0.1:8770/api/webhooks/github",
        f"--secret={SECRET}",
    ]
    sup, spawner, _, _ = supervisor()
    sup.start()
    assert spawner.procs[0].argv == forwarder_command(REPO, 8770, SECRET)


def test_a_forwarder_is_healthy_only_after_twenty_seconds_alive():
    sup, spawner, clock, _ = supervisor()
    assert not sup.healthy(REPO)
    sup.start()
    clock["now"] += 19
    assert not sup.healthy(REPO)
    clock["now"] += 1
    assert sup.healthy(REPO)
    assert not sup.healthy("other/repo")
    spawner.procs[0].exited = True
    assert not sup.healthy(REPO)


def test_an_exited_forwarder_restarts_with_doubling_backoff_up_to_two_minutes():
    sup, spawner, clock, _ = supervisor()
    sup.start()
    waits = []
    for _ in range(7):
        spawner.procs[-1].exited = True
        sup.check()
        started = len(spawner.procs)
        before = clock["now"]
        while len(spawner.procs) == started:
            clock["now"] += 1
            sup.check()
        waits.append(clock["now"] - before)
    assert waits == [5, 10, 20, 40, 80, 120, 120]


def test_a_long_lived_forwarder_resets_the_backoff_to_five_seconds():
    sup, spawner, clock, _ = supervisor()
    sup.start()
    for _ in range(3):
        spawner.procs[-1].exited = True
        sup.check()
        clock["now"] += 200
        sup.check()
    count = len(spawner.procs)
    clock["now"] += 60
    spawner.procs[-1].exited = True
    sup.check()
    clock["now"] += 4
    sup.check()
    assert len(spawner.procs) == count
    clock["now"] += 1
    sup.check()
    assert len(spawner.procs) == count + 1


def test_stop_sends_sigterm_and_kills_only_when_it_will_not_stop():
    sup, spawner, _, _ = supervisor(repos=("a/b", "c/d"))
    sup.start()
    spawner.procs[1].ignore_term = True
    sup.stop()
    assert all(p.terminated for p in spawner.procs)
    assert not spawner.procs[0].killed and spawner.procs[1].killed
    sup.check()
    assert len(spawner.procs) == 2


def test_restart_all_replaces_every_forwarder():
    sup, spawner, _, _ = supervisor(repos=("a/b", "c/d"))
    sup.start()
    sup.restart_all()
    assert len(spawner.procs) == 4
    assert spawner.procs[0].terminated and spawner.procs[1].terminated
    assert spawner.procs[2].argv[3] == "--repo=a/b" and spawner.procs[3].argv[3] == "--repo=c/d"


def test_start_up_deletes_only_stale_forwarder_hooks():
    hooks = [
        {"id": 1, "name": "cli", "config": {"url": "https://webhook-forwarder.github.com/hook"}},
        {"id": 2, "name": "web", "config": {"url": "https://circleci.com/hooks/github"}},
        {"id": 3, "name": "cli", "config": {"url": "https://example.com/hook"}},
        {"id": 4, "name": "web", "config": {"url": "https://webhook-forwarder.github.com/x"}},
        {
            "id": 5,
            "name": "cli",
            "config": {"url": "https://evil.com/webhook-forwarder.github.com"},
        },
    ]
    sup, spawner, _, runner = supervisor(hooks=hooks)
    sup.start()
    deletes = [call for call in runner.calls if "DELETE" in call]
    assert deletes == [["gh", "api", "-X", "DELETE", f"repos/{REPO}/hooks/1"]]
    assert len(spawner.procs) == 1


def test_a_failing_hook_cleanup_is_logged_and_start_up_goes_on():
    def broken(argv, **kwargs):
        raise OSError("no gh")

    assert remove_stale_hooks(REPO, broken) == 0
    sup, spawner, _, _ = supervisor()
    sup._runner = broken
    sup.start()
    assert len(spawner.procs) == 1


def test_a_burst_of_triggers_makes_one_trailing_call():
    fired, timers = [], []

    class Timer:
        def __init__(self, delay, fn, args=()):
            self.delay, self.fn, self.args, self.cancelled = delay, fn, args, False
            timers.append(self)

        def start(self):
            pass

        def cancel(self):
            self.cancelled = True

    debounce = Debouncer(fired.append, 3, Timer)
    for _ in range(4):
        debounce.trigger((REPO, 7))
    debounce.trigger((REPO, 8))
    live = [t for t in timers if not t.cancelled]
    assert len(live) == 2 and live[0].delay == 3
    for timer in live:
        timer.fn(*timer.args)
    assert sorted(fired) == [(REPO, 7), (REPO, 8)]


def test_parse_repos_and_the_settings_default_to_off():
    assert parse_repos(" a/b, c/d ,,") == ["a/b", "c/d"]
    assert parse_repos("") == []
    from cyclecontrol.config import Settings

    fields = Settings.model_fields
    assert fields["webhook_repos"].default == ""
    assert fields["webhook_secret"].default == ""
    assert fields["webhook_poll_seconds"].default == 900


def test_a_poke_reads_exactly_that_pr_now_and_wakes_its_builder(rig):
    watcher, _, _session, fake, clock, _ = rig
    watcher.poll()
    fetches = fake.fetches
    clock["now"] += 5
    fake.raw = pr(threads=[thread("T1", [c(1, "sam", "Rename this")])])
    assert watcher.poll(only_due=True) == [] and fake.fetches == fetches
    assert watcher.owns_pr("o/abc", 7) and not watcher.owns_pr("o/abc", 8)
    assert not watcher.owns_pr("o/other", 7)
    assert watcher.poke("o/abc", 7) == ["ABC-12"]
    assert fake.fetches == fetches + 1
    assert watcher.poke("o/abc", 99) == [] and fake.fetches == fetches + 1


def test_polling_gaps_follow_the_forwarder_health_for_its_repo_only(rig):
    watcher, _, _, _, clock, settings = rig
    settings.comment_poll_seconds, settings.webhook_poll_seconds = 300, 900
    watcher.poll()
    healthy = {"o/abc": False}
    watcher.webhook_healthy = lambda repo: healthy.get(repo, False)
    clock["now"] += 400
    assert watcher._due("o/abc#7")
    healthy["o/abc"] = True
    assert not watcher._due("o/abc#7")
    clock["now"] += 500
    assert watcher._due("o/abc#7")
    healthy["o/abc"] = False
    healthy["o/different"] = True
    assert watcher._due("o/abc#7")
    watcher._store.pr("o/abc#7")["checked_at"] = clock["now"] - 400
    healthy["o/abc"] = True
    assert not watcher._due("o/abc#7")
    watcher.webhook_healthy = lambda repo: repo == "o/different"
    assert watcher._due("o/abc#7")


class FakeRequest:
    def __init__(self, body, headers):
        self._body, self.headers = body, headers

    async def read(self):
        return self._body


def make_app(tmp_path, monkeypatch, **extra):
    saved = []
    monkeypatch.setattr(server, "save_env_value", lambda key, value: saved.append((key, value)))
    settings = settings_for(
        tmp_path,
        comments_file=str(tmp_path / "c.json"),
        journal_file=str(tmp_path / "j.jsonl"),
        **{"webhook_repos": "", "webhook_secret": "", **extra},
    )
    app = server.App(settings)
    return app, saved


def deliver(app, event, payload, secret=SECRET, signature=None):
    body = json.dumps(payload).encode()
    headers = {"X-GitHub-Event": event, "X-Hub-Signature-256": signature or sign(body, secret)}
    return asyncio.run(app.post_webhook(FakeRequest(body, headers)))


def enabled_app(tmp_path, monkeypatch):
    app, saved = make_app(
        tmp_path, monkeypatch, webhook_repos=REPO, webhook_secret=SECRET, github_login="me"
    )
    triggered = []
    app._webhook_debounce.trigger = triggered.append
    return app, triggered, saved


def test_a_signed_event_for_a_covered_pr_is_acknowledged_and_debounced(tmp_path, monkeypatch):
    app, triggered, _ = enabled_app(tmp_path, monkeypatch)
    payload = {"repository": {"full_name": REPO}, "pull_request": {"number": 7}}
    assert deliver(app, "pull_request_review", payload).status == 200
    assert triggered == [(REPO, 7)]
    assert app.webhooks.view()[REPO]["events"] == 1
    assert app.state()["webhooks"][REPO]["lastEventAt"] is not None


def test_a_wrong_or_missing_signature_gets_401_and_does_nothing(tmp_path, monkeypatch):
    app, triggered, _ = enabled_app(tmp_path, monkeypatch)
    payload = {"repository": {"full_name": REPO}, "pull_request": {"number": 7}}
    assert deliver(app, "pull_request", payload, secret="wrong").status == 401
    body = json.dumps(payload).encode()
    missing = asyncio.run(app.post_webhook(FakeRequest(body, {"X-GitHub-Event": "pull_request"})))
    assert missing.status == 401
    assert triggered == [] and app.webhooks.view()[REPO]["events"] == 0


def test_ping_other_repos_and_plain_issue_comments_are_answered_and_ignored(tmp_path, monkeypatch):
    app, triggered, _ = enabled_app(tmp_path, monkeypatch)
    assert deliver(app, "ping", {"zen": "hi"}).status == 200
    other = {"repository": {"full_name": "AgentSoftware/street"}, "pull_request": {"number": 7}}
    assert deliver(app, "pull_request", other).status == 200
    issue_only = {"repository": {"full_name": REPO}, "issue": {"number": 7}}
    assert deliver(app, "issue_comment", issue_only).status == 200
    assert triggered == []


def test_a_poke_polls_once_then_runs_the_delivery_step(tmp_path, monkeypatch):
    app, _, _ = enabled_app(tmp_path, monkeypatch)
    calls = []
    app.comments.owns_pr = lambda repo, number: True
    app.comments.poke = lambda repo, number: calls.append(("poke", repo, number)) or ["X-1"]
    app.comments.tick = lambda: calls.append("tick") or []
    app._poke_pr((REPO, 7))
    assert calls == [("poke", REPO, 7), "tick"]
    calls.clear()
    app.comments.owns_pr = lambda repo, number: False
    app._poke_pr((REPO, 8))
    assert calls == []


def test_the_feature_is_off_by_default(tmp_path, monkeypatch):
    app, saved = make_app(tmp_path, monkeypatch)
    assert app.webhooks is None and saved == []
    assert "webhooks" not in app.state()
    assert app.comments.webhook_healthy is None
    payload = {"repository": {"full_name": REPO}, "pull_request": {"number": 7}}
    assert deliver(app, "pull_request", payload).status == 404
    app.stop_webhooks()


def test_a_missing_secret_is_generated_and_saved_and_demo_stays_off(tmp_path, monkeypatch):
    app, saved = make_app(tmp_path, monkeypatch, webhook_repos=REPO)
    assert app.webhooks is not None and len(app.settings.webhook_secret) == 64
    assert saved == [("WEBHOOK_SECRET", app.settings.webhook_secret)]
    demo, saved = make_app(tmp_path, monkeypatch, webhook_repos=REPO, demo=True)
    assert demo.webhooks is None and saved == []


def test_waking_restarts_the_forwarders_and_still_starts_the_full_catch_up(tmp_path, monkeypatch):
    app, _, _ = enabled_app(tmp_path, monkeypatch)
    spawner = Spawner()
    app.webhooks._spawn = spawner
    app.webhooks._runner = Runner([])
    app.webhooks.start()
    started = []
    asyncio.run(app.on_wake(600, lambda: started.append(True)))
    assert spawner.procs[0].terminated and len(spawner.procs) == 2
    assert started == [True]


def test_stopping_the_app_side_stops_the_forwarders(tmp_path, monkeypatch):
    app, _, _ = enabled_app(tmp_path, monkeypatch)
    spawner = Spawner()
    app.webhooks._spawn = spawner
    app.webhooks._runner = Runner([])
    app.webhooks.start()
    app.stop_webhooks()
    assert spawner.procs[0].terminated
    assert webhooks.ENDPOINT_PATH == "/api/webhooks/github"


TABLE = """
  100 /opt/homebrew/bin/gh webhook forward --repo=AgentSoftware/street-partner-platform --events=issue_comment --secret=x
  200 /Users/e/.local/share/gh/extensions/gh-webhook/gh-webhook forward --repo=AgentSoftware/street-partner-platform
  300 gh webhook forward --repo=AgentSoftware/street-partner-platform-2 --events=a
  400 gh webhook forward --repo=Other/repo
  500 vim gh webhook forward --repo=AgentSoftware/street-partner-platform
  600 claude --repo=AgentSoftware/street-partner-platform
  700 gh pr view --repo=AgentSoftware/street-partner-platform
  800 gh webhook forward --repo=AgentSoftware/street-partner-platform
"""


def test_stray_selection_matches_only_forwarders_of_exactly_that_repo():
    assert webhooks.stray_forwarder_pids(TABLE, REPO, {800}) == [100, 200]
    assert webhooks.stray_forwarder_pids(TABLE, REPO, set()) == [100, 200, 800]
    assert webhooks.stray_forwarder_pids("garbage\n\n", REPO, set()) == []


def test_strays_get_sigterm_then_sigkill_only_if_still_alive():
    sent, slept = [], []
    done = webhooks.terminate_strays(
        REPO,
        {800},
        lister=lambda: TABLE,
        killer=lambda pid, sig: sent.append((pid, sig)),
        alive=lambda pid: pid == 200,
        sleeper=slept.append,
    )
    term, kill = webhooks.signal.SIGTERM, webhooks.signal.SIGKILL
    assert done == [100, 200]
    assert sent == [(100, term), (200, term), (200, kill)]
    assert slept == [webhooks.STRAY_WAIT_SECONDS]


def test_start_up_stops_strays_but_never_its_own_children():
    calls = []
    sup, spawner, _, _ = supervisor()
    sup._strays = lambda repo, own: calls.append((repo, set(own)))
    sup.start()
    assert calls == [(REPO, set())]
    assert len(spawner.procs) == 1


def test_a_failing_stray_cleanup_does_not_block_start_up():
    sup, spawner, _, _ = supervisor()

    def boom(repo, own):
        raise OSError("ps broke")

    sup._strays = boom
    sup.start()
    assert len(spawner.procs) == 1


def test_the_exit_warning_carries_the_code_and_last_stderr_line(caplog):
    sup, spawner, clock, _ = supervisor()
    sup.start()
    proc = spawner.procs[0]
    proc.stderr_tail = ["connecting", "Error: only one forwarder allowed"]
    proc.exited = True
    clock["now"] += 30
    with caplog.at_level("WARNING"):
        sup.check()
    text = caplog.text
    assert "exited with code 0 after 30s" in text
    assert "Error: only one forwarder allowed" in text


def test_the_exit_warning_without_stderr_says_so(caplog):
    sup, spawner, _, _ = supervisor()
    sup.start()
    spawner.procs[0].exited = True
    with caplog.at_level("WARNING"):
        sup.check()
    assert "no stderr" in caplog.text


def test_the_drain_keeps_a_bounded_tail_of_stderr():
    from collections import deque

    tail = deque(maxlen=3)
    webhooks._drain([b"a\n", b"\n", b"b\n", b"c\n", b"d\n"], tail)
    assert list(tail) == ["b", "c", "d"]


def test_shutdown_cleanup_stops_at_exit_and_on_sigterm(monkeypatch):
    registered, handlers = [], {}
    monkeypatch.setattr(webhooks.atexit, "register", registered.append)
    monkeypatch.setattr(webhooks.signal, "getsignal", lambda n: webhooks.signal.SIG_DFL)
    monkeypatch.setattr(webhooks.signal, "signal", lambda n, h: handlers.__setitem__(n, h))
    killed = []
    monkeypatch.setattr(webhooks.os, "kill", lambda pid, sig: killed.append(sig))
    sup, spawner, _, _ = supervisor()
    sup.start()
    webhooks.install_shutdown_cleanup(sup)
    assert registered == [sup.stop]
    handlers[webhooks.signal.SIGTERM](webhooks.signal.SIGTERM, None)
    assert spawner.procs[0].terminated
    assert killed == [webhooks.signal.SIGTERM]
    assert handlers[webhooks.signal.SIGTERM] == webhooks.signal.SIG_DFL
