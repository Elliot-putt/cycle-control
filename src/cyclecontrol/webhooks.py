"""GitHub webhooks as a poke: `gh webhook forward` delivers events to a local endpoint, which polls one PR now.

A webhook is never the source of truth. It only makes the next poll of one PR happen sooner; polling stays the
safety net, so a dead forwarder costs speed and nothing else.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import subprocess
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

EVENTS = (
    "pull_request_review",
    "pull_request_review_comment",
    "issue_comment",
    "pull_request_review_thread",
    "pull_request",
)
ENDPOINT_PATH = "/api/webhooks/github"
HEALTHY_AFTER_SECONDS = 20
FIRST_BACKOFF_SECONDS = 5
MAX_BACKOFF_SECONDS = 120
STOP_WAIT_SECONDS = 10
DEBOUNCE_SECONDS = 3
FORWARDER_HOOK_NAME = "cli"
FORWARDER_HOST = "webhook-forwarder.github.com"


def parse_repos(value: str) -> list[str]:
    """The covered repos from the comma separated setting."""
    return [part.strip() for part in value.split(",") if part.strip()]


def signature_valid(secret: str, body: bytes, header: str | None) -> bool:
    """True when X-Hub-Signature-256 is the HMAC-SHA256 of the raw body under the secret."""
    if not secret or not header:
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header)


def pr_of_event(event: str, payload: dict[str, Any]) -> tuple[str, int] | None:
    """The (repo, PR number) an event is about, or None for anything that is not a PR event we care about."""
    if event not in EVENTS:
        return None
    repo = (payload.get("repository") or {}).get("full_name")
    if not repo:
        return None
    if event == "issue_comment":
        issue = payload.get("issue") or {}
        number = issue.get("number") if issue.get("pull_request") else None
    else:
        number = (payload.get("pull_request") or {}).get("number")
    if not isinstance(number, int):
        return None
    return repo, number


def forwarder_command(repo: str, port: int, secret: str) -> list[str]:
    return [
        "gh",
        "webhook",
        "forward",
        f"--repo={repo}",
        f"--events={','.join(EVENTS)}",
        f"--url=http://127.0.0.1:{port}{ENDPOINT_PATH}",
        f"--secret={secret}",
    ]


def stale_hook_ids(hooks: Any) -> list[int]:
    """Ids of hooks a dead forwarder left behind: named `cli` and pointing at the forwarder host. Nothing else."""
    ids: list[int] = []
    if not isinstance(hooks, list):
        return ids
    for hook in hooks:
        if not isinstance(hook, dict) or hook.get("name") != FORWARDER_HOOK_NAME:
            continue
        url = (hook.get("config") or {}).get("url") or ""
        if urlparse(url).hostname == FORWARDER_HOST and isinstance(hook.get("id"), int):
            ids.append(hook["id"])
    return ids


def remove_stale_hooks(repo: str, runner: Callable[..., Any] = subprocess.run) -> int:
    """Delete this repo's leftover forwarder hooks. Fails soft: any error is logged and start-up carries on."""
    removed = 0
    try:
        listing = runner(
            ["gh", "api", f"repos/{repo}/hooks"], capture_output=True, text=True, timeout=30
        )
        if listing.returncode != 0:
            logger.warning("Could not list hooks of %s", repo)
            return 0
        for hook_id in stale_hook_ids(json.loads(listing.stdout or "[]")):
            done = runner(
                ["gh", "api", "-X", "DELETE", f"repos/{repo}/hooks/{hook_id}"],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if done.returncode == 0:
                removed += 1
    except (OSError, ValueError, subprocess.SubprocessError):
        logger.warning("Could not clean stale forwarder hooks of %s", repo)
    return removed


def spawn_process(argv: list[str]) -> subprocess.Popen:
    return subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class _Forwarder:
    def __init__(self) -> None:
        self.proc: Any = None
        self.started_at = 0.0
        self.backoff = FIRST_BACKOFF_SECONDS
        self.next_start = 0.0
        self.last_event: float | None = None
        self.events = 0


class WebhookSupervisor:
    """Keeps one `gh webhook forward` process per covered repo alive, restarting it with backoff."""

    def __init__(
        self,
        repos: list[str],
        port: int,
        secret: str,
        spawn: Callable[[list[str]], Any] = spawn_process,
        clock: Callable[[], float] = time.time,
        runner: Callable[..., Any] = subprocess.run,
    ) -> None:
        self.repos = list(repos)
        self._port = port
        self._secret = secret
        self._spawn = spawn
        self._clock = clock
        self._runner = runner
        self._lock = threading.Lock()
        self._forwarders = {repo: _Forwarder() for repo in self.repos}
        self._running = False

    def start(self) -> None:
        """Clean up hooks a crashed run left behind, then launch a forwarder per repo."""
        for repo in self.repos:
            remove_stale_hooks(repo, self._runner)
        with self._lock:
            self._running = True
            for repo in self.repos:
                self._launch(repo)

    def _launch(self, repo: str) -> None:
        forwarder = self._forwarders[repo]
        try:
            forwarder.proc = self._spawn(forwarder_command(repo, self._port, self._secret))
        except OSError:
            logger.warning("Could not start the webhook forwarder for %s", repo)
            forwarder.proc = None
            forwarder.next_start = self._clock() + forwarder.backoff
            forwarder.backoff = min(forwarder.backoff * 2, MAX_BACKOFF_SECONDS)
            return
        forwarder.started_at = self._clock()
        logger.info("Started the webhook forwarder for %s", repo)

    def check(self) -> None:
        """Notice forwarders that exited and restart them once their backoff has passed."""
        with self._lock:
            if not self._running:
                return
            now = self._clock()
            for repo, forwarder in self._forwarders.items():
                proc = forwarder.proc
                if proc is not None and proc.poll() is not None:
                    ran = now - forwarder.started_at
                    if ran >= HEALTHY_AFTER_SECONDS:
                        forwarder.backoff = FIRST_BACKOFF_SECONDS
                    forwarder.next_start = now + forwarder.backoff
                    forwarder.backoff = min(forwarder.backoff * 2, MAX_BACKOFF_SECONDS)
                    forwarder.proc = None
                    logger.warning("The webhook forwarder for %s exited", repo)
                if forwarder.proc is None and now >= forwarder.next_start:
                    self._launch(repo)

    def healthy(self, repo: str) -> bool:
        forwarder = self._forwarders.get(repo)
        if forwarder is None or forwarder.proc is None or forwarder.proc.poll() is not None:
            return False
        return self._clock() - forwarder.started_at >= HEALTHY_AFTER_SECONDS

    def covers(self, repo: str) -> bool:
        return repo in self._forwarders

    def note_event(self, repo: str) -> None:
        forwarder = self._forwarders.get(repo)
        if forwarder is not None:
            forwarder.last_event = self._clock()
            forwarder.events += 1

    def last_event_at(self, repo: str) -> float | None:
        forwarder = self._forwarders.get(repo)
        return forwarder.last_event if forwarder else None

    def view(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for repo, forwarder in self._forwarders.items():
            at = forwarder.last_event
            out[repo] = {
                "healthy": self.healthy(repo),
                "lastEventAt": (
                    time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at)) if at else None
                ),
                "events": forwarder.events,
            }
        return out

    def _stop_one(self, repo: str, forwarder: _Forwarder) -> None:
        proc = forwarder.proc
        forwarder.proc = None
        if proc is None or proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=STOP_WAIT_SECONDS)
        except subprocess.TimeoutExpired:
            logger.warning("The webhook forwarder for %s ignored SIGTERM; killing it", repo)
            proc.kill()

    def stop(self) -> None:
        """SIGTERM each forwarder so it removes its temporary hook, killing only one that will not stop."""
        with self._lock:
            self._running = False
            for repo, forwarder in self._forwarders.items():
                self._stop_one(repo, forwarder)

    def restart_all(self) -> None:
        """The forwarder's connection dies when the Mac sleeps: stop every one and start it again."""
        with self._lock:
            if not self._running:
                return
            for repo, forwarder in self._forwarders.items():
                self._stop_one(repo, forwarder)
                forwarder.backoff = FIRST_BACKOFF_SECONDS
                forwarder.next_start = 0.0
                self._launch(repo)


class Debouncer:
    """Runs one trailing call per key after a burst of triggers has been quiet for the delay."""

    def __init__(
        self,
        fire: Callable[[Any], None],
        delay: float = DEBOUNCE_SECONDS,
        timer: Callable[..., Any] = threading.Timer,
    ) -> None:
        self._fire = fire
        self._delay = delay
        self._timer = timer
        self._lock = threading.Lock()
        self._pending: dict[Any, Any] = {}

    def trigger(self, key: Any) -> None:
        with self._lock:
            previous = self._pending.pop(key, None)
            if previous is not None:
                previous.cancel()
            timer = self._timer(self._delay, self._run, args=(key,))
            timer.daemon = True
            self._pending[key] = timer
            timer.start()

    def _run(self, key: Any) -> None:
        with self._lock:
            self._pending.pop(key, None)
        try:
            self._fire(key)
        except Exception:
            logger.exception("Webhook poll failed")

    def cancel_all(self) -> None:
        with self._lock:
            for timer in self._pending.values():
                timer.cancel()
            self._pending.clear()
