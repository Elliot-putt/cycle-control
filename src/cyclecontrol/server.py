"""HTTP API, static UI and the terminal websocket, on one aiohttp app."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Awaitable, Callable
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import httpx
from aiohttp import WSMsgType, web

from cyclecontrol import report as report_module
from cyclecontrol.autopickup import AutoPickup
from cyclecontrol.board import DEMO_CANDIDATES, Board
from cyclecontrol.broadcast import broadcast
from cyclecontrol.chief import PR_LINK, ChiefOfStaff
from cyclecontrol.comments import CommentStore, merge_label_for
from cyclecontrol.commentwatch import QUEUE_POLL_SECONDS, CommentWatcher
from cyclecontrol.config import Settings, save_env_value
from cyclecontrol.factory import Factory
from cyclecontrol.family import FamilyService
from cyclecontrol.github import (
    GithubError,
    PullRequest,
    add_label,
    comment_on_pr,
    find_open_pr,
    find_prs_by_issue,
    get_pr,
    pr_files_by_url,
    pr_state_by_url,
    viewer_login,
)
from cyclecontrol.journal import ISSUE, Journal, install, note, trim_log
from cyclecontrol.keepawake import KeepAwake
from cyclecontrol.linear import LinearClient, LinearError, ticket_changed_since, ticket_is_closed
from cyclecontrol.locks import BuilderLockedError
from cyclecontrol.memwatch import CHECK_SECONDS as MEMORY_CHECK_SECONDS
from cyclecontrol.memwatch import MemoryWatchdog
from cyclecontrol.models import DISCARDED
from cyclecontrol.nextup import (
    NextUp,
    Pool,
    append_log,
    build_pool,
    demo_ask,
    recent_decisions,
    run_agent,
    source_label,
    with_skill,
)
from cyclecontrol.nuke import Nuker
from cyclecontrol.overrides import record_override
from cyclecontrol.pause import PauseGate, find_limit
from cyclecontrol.rebasewatch import RebaseWatcher
from cyclecontrol.regression import GithubReader
from cyclecontrol.sessionlog import read_sessions
from cyclecontrol.sessions import (
    CI_GREEN_NOTE,
    CUT_OFF_NOTE,
    NotYoursError,
    SessionManager,
    UnmappedTeamError,
    alert,
    notify,
    screen_text,
)
from cyclecontrol.slack import SlackError, post_pr_link, post_pr_links, posted_pr_links, use_token
from cyclecontrol.statedirs import SIZE_EXCEPTION_FILE, remove_everywhere, write_everywhere
from cyclecontrol.webhooks import (
    ENDPOINT_PATH,
    Debouncer,
    WebhookSupervisor,
    install_shutdown_cleanup,
    parse_repos,
    pr_of_event,
    signature_valid,
)
from cyclecontrol.worktrees import WorktreeError

logger = logging.getLogger(__name__)

CI_NUDGE_AFTER_SECONDS = 600
MAX_CI_NUDGES = 2

ASSETS = Path(os.environ.get("CYCLE_ASSETS_DIR") or Path(__file__).parent / "ui" / "assets")
REFRESH_SECONDS = 120
FAMILY_REFRESH_SECONDS = 60
NEXTUP_TICK_SECONDS = 15


def assets_version() -> str:
    """Changes whenever a UI file does, so an open window can reload itself after an edit or an update."""
    try:
        return str(max(int(path.stat().st_mtime) for path in ASSETS.iterdir() if path.is_file()))
    except (OSError, ValueError):
        return ""


REPEAT_NOTICE_SECONDS = 3600
REPEAT_NOTICES = (
    ("picking up", re.compile(r"is picking up \d+ review comment", re.IGNORECASE)),
    ("waiting on you", re.compile(r"waiting on you", re.IGNORECASE)),
    ("not re-queued", re.compile(r"was not re-queued", re.IGNORECASE)),
    ("posted in slack", re.compile(r"posted .* in slack yourself", re.IGNORECASE)),
)


class ThrottledJournal(Journal):
    """A journal that keeps one notice per hour per ticket for the kinds that repeat without news."""

    def __init__(self, path: Path, clock: Callable[[], float] = time.time) -> None:
        super().__init__(path, clock)
        self._last_notice: dict[tuple[str, str], float] = {}

    def record(self, title: str, message: str = "", issue_id: str = "") -> dict:
        found = ISSUE.match(title)
        who = issue_id or (found.group(1) if found else "")
        kind = next((name for name, rx in REPEAT_NOTICES if rx.search(f"{title} {message}")), "")
        if kind and who:
            now = self._clock()
            if (
                now - self._last_notice.get((who, kind), -REPEAT_NOTICE_SECONDS)
                < REPEAT_NOTICE_SECONDS
            ):
                return {}
            self._last_notice[(who, kind)] = now
        return super().record(title, message, issue_id)


LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}


def _host_only(host: str) -> str:
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


@web.middleware
async def local_requests_only(request: web.Request, handler):
    """This app types into terminals, approves and merges. A page open in the browser must not be able to reach it:
    a cross-site form can POST a JSON body as text/plain without any preflight, and a rebinding domain can point at
    127.0.0.1. So the Host must be this machine, and a request that names an Origin must come from this app's own
    origin. The GitHub webhook is the one route that arrives from outside, and it is signed."""
    if request.path == ENDPOINT_PATH:
        return await handler(request)
    if _host_only(request.host).lower() not in LOCAL_HOSTS:
        return web.json_response({"error": "This app only answers on localhost."}, status=403)
    origin = request.headers.get("Origin")
    if origin and origin != f"{request.scheme}://{request.host}":
        return web.json_response({"error": "Cross-origin requests are refused."}, status=403)
    if request.headers.get("Sec-Fetch-Site") in ("cross-site", "same-site"):
        return web.json_response({"error": "Cross-site requests are refused."}, status=403)
    return await handler(request)


@web.middleware
async def no_cache_assets(request: web.Request, handler):
    response = await handler(request)
    if request.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-cache"
    return response


CLIPPED_CHARS = 400


def _clip(text: object) -> object:
    """A long comment shortened for a finished ticket, so the polled state does not carry every old review in full."""
    if not isinstance(text, str) or len(text) <= CLIPPED_CHARS:
        return text
    return text[:CLIPPED_CHARS] + "\u2026"


LIMIT_IDLE_SECONDS = 8
CLOCK_JUMP_SECONDS = 120
STATE_TTL_SECONDS = 1.5


def thread_dump() -> list[dict[str, str]]:
    names = {thread.ident: thread.name for thread in threading.enumerate()}
    return [
        {"name": names.get(ident, str(ident)), "stack": "".join(traceback.format_stack(frame))}
        for ident, frame in sys._current_frames().items()
    ]


async def run_forever(
    name: str,
    step,
    seconds: float,
    delay_first: bool = False,
    after_jump: Callable[[float], Awaitable[None]] | None = None,
    clock: Callable[[], float] = time.time,
    monotonic: Callable[[], float] = time.monotonic,
) -> None:
    """Run a step again and again. An error is logged and the loop carries on, so one bad tick never silences the app.
    When the wall clock jumps past the pause (the Mac slept), after_jump runs first with the seconds away."""
    if delay_first:
        await asyncio.sleep(seconds)
    while True:
        # The monotonic clock stops while the Mac sleeps and the wall clock does not, so the gap
        # between them over a whole round (step and pause) is the time asleep, even when the
        # sleep struck in the middle of a slow step rather than during the pause.
        began_wall, began_mono = clock(), monotonic()
        try:
            await step()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Background step %s failed; carrying on", name)
        await asyncio.sleep(seconds)
        away = (clock() - began_wall) - (monotonic() - began_mono)
        if after_jump is not None and away > CLOCK_JUMP_SECONDS:
            try:
                await after_jump(away)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Catch-up after sleep failed; carrying on")


def stack_order(prs: list[tuple[str, PullRequest]]) -> list[tuple[str, PullRequest]]:
    """Bottom of the stack first: a PR is placed after the PR whose branch it is based on."""
    heads = {pr.head: (repo, pr) for repo, pr in prs if pr.head}
    ordered: list[tuple[str, PullRequest]] = []
    seen: set[int] = set()

    def place(item: tuple[str, PullRequest], depth: int = 0) -> None:
        pr = item[1]
        if pr.number in seen:
            return
        below = heads.get(pr.base)
        if below is not None and below[1].number != pr.number and depth < 20:
            place(below, depth + 1)
        if pr.number not in seen:
            seen.add(pr.number)
            ordered.append(item)

    for item in prs:
        place(item)
    return ordered


def open_in_browser(url: str) -> None:
    try:
        subprocess.run(["open", url], check=False, capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        logger.warning("Could not open %s", url)


class App:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._state_gen = 0
        self._state_cached: tuple[int, float, dict] | None = None
        self._state_inflight: tuple[int, asyncio.Future] | None = None
        if not settings.github_login and not settings.demo:
            settings.github_login = viewer_login()
        self.board = Board(settings)
        self.awake = KeepAwake(settings.keep_awake and not settings.demo)
        use_token(settings.slack_token)
        self.sessions = SessionManager(settings)
        self.sessions.status_of = self._status_type_of
        self.sessions.fresh_issue = lambda issue: self.board.find(issue.id) or issue
        self.family = FamilyService(settings, self.board, self.sessions)
        self.rebases = RebaseWatcher(settings, self.sessions)
        store = CommentStore(settings.comments_path)
        self.comments = CommentWatcher(settings, self.sessions, store)
        self.webhooks: WebhookSupervisor | None = None
        self._webhook_debounce = Debouncer(self._poke_pr)
        repos = parse_repos(settings.webhook_repos)
        if repos and not settings.demo:
            if not settings.webhook_secret:
                settings.webhook_secret = secrets.token_hex(32)
                save_env_value("WEBHOOK_SECRET", settings.webhook_secret)
            self.webhooks = WebhookSupervisor(repos, settings.port, settings.webhook_secret)
            install_shutdown_cleanup(self.webhooks)
            self.comments.webhook_healthy = self.webhooks.healthy
        if not settings.demo:
            self.comments.find_all_by_issue = find_prs_by_issue
            self.comments.ticket_changed = self._ticket_changed
            self.comments.ticket_closed = self._ticket_closed
        self.nextup = NextUp(
            settings.nextup_ttl_seconds,
            self._nextup_pool,
            self._ask_product_manager,
            self._active_ids,
            self._pick_view,
            record=lambda event: append_log(settings.nextup_log_path, event),
        )
        self.nuker = Nuker(settings, self.sessions, self.board, store)
        self._tidying = False
        self._tidied: set[str] = set()
        self.pause = PauseGate(self._read_prefs, self._write_prefs)
        self._question_pr_states: dict[str, str] = {}
        self.chief = ChiefOfStaff(settings, self.sessions, notifier=alert)
        self.chief.on_comment_answered = self.comments.chief_answered
        self.chief.on_escalation_answered = self._resume_after_answer
        self.comments.chief = self.chief
        self.factory = Factory(
            settings,
            self.sessions,
            self.comments.view,
            on_escalate=self._escalate_to_chief,
            post_comment=self._post_factory_comment,
            files_of=pr_files_by_url,
            pr_state_of=pr_state_by_url,
            on_wait=self._tell_chief_it_is_waiting,
        )
        self.memory = MemoryWatchdog(self.sessions, notify)
        self.auto_pickup = AutoPickup(
            enabled=self._auto_pickup_enabled,
            max_builders=lambda: settings.max_builders,
            reserve=lambda: settings.auto_pickup_reserve,
            used=lambda: len(self.sessions.counted()),
            slot_free=self.sessions.slot_free,
            ranked=self.nextup.ranked,
            taken=self._active_ids,
            memory_low=self.memory.low,
            startable=lambda issue: settings.team_for(issue.team) is not None,
            start=self._auto_start,
            notify=note,
        )
        self.journal = ThrottledJournal(settings.journal_path)
        install(self.journal)

    def _post_factory_comment(self, session, pr_url: str, body: str) -> None:
        match = re.search(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", pr_url)
        if match is None:
            raise ValueError(f"not a PR url: {pr_url}")
        comment_on_pr(match.group(1), int(match.group(2)), body)

    def _resume_after_answer(self, issue_id: str, answer: str) -> None:
        session = self.sessions.get(issue_id)
        if session is not None and session.factory:
            self.factory.resume_after_answer(session, answer)

    def _tell_chief_it_is_waiting(self, session, text: str) -> None:
        if self.chief.alive():
            self.chief.submit(
                session.issue.id, "factory", "fyi", text, worktree=str(session.checkout)
            )

    def _escalate_to_chief(self, session, reason: str) -> None:
        if self.chief.alive():
            self.chief.submit(
                session.issue.id, "factory", "escalate", reason, worktree=str(session.worktree)
            )

    def factory_view(self) -> dict:
        if not self.settings.factory:
            return {"enabled": False}
        sent = self.chief._sent()
        questions = []
        states = self._question_pr_states
        for q in self.chief.open_questions():
            route = self.chief.comment_route(str(q.get("id"))) or {}
            questions.append(
                {
                    **q,
                    "issue": q.get("issue")
                    or route.get("issue")
                    or (sent.get(str(q.get("id"))) or {}).get("issue", ""),
                    "comment": {"key": route.get("item", ""), "pr": route.get("pr", "")}
                    if route
                    else None,
                    "prStates": {
                        url: states[url]
                        for url in PR_LINK.findall(str(q.get("text", "")))
                        if url in states
                    },
                }
            )
        tickets = []
        for session in self.sessions.all():
            if not session.factory or session.finished:
                continue
            view = self.factory.view(session)
            tickets.append(
                {
                    "id": session.issue.id,
                    "title": session.issue.title,
                    "stage": view["stage"],
                    "round": view["round"],
                    "clean": view["clean"],
                    "cleanNeeded": view["cleanNeeded"],
                    "reason": view["reason"],
                    "lastHandoff": next(
                        (
                            e
                            for e in reversed(view["history"])
                            if e["event"]
                            in ("handoff", "ci-red", "escalated", "head-moved", "retry")
                        ),
                        None,
                    ),
                }
            )
        return {
            "enabled": True,
            "alive": self.chief.alive(),
            "questions": questions,
            "tickets": tickets,
        }

    def _tidy_one_merged(self) -> None:
        """Start tearing down one finished ticket's worktree in the background; one at a time, each tried once a run."""
        if self._tidying or self.settings.demo:
            return
        for session in self.sessions.all():
            issue_id = session.issue.id
            if not session.finished or issue_id in self._tidied or session.pty.is_alive():
                continue
            team = self.settings.team_for(session.issue.team)
            if team is None or not team.worktree_path(issue_id).exists():
                self._tidied.add(issue_id)
                continue
            self._tidied.add(issue_id)
            self._tidying = True
            threading.Thread(
                target=self._tidy_job, args=(session.issue,), daemon=True, name=f"tidy-{issue_id}"
            ).start()
            return

    def _tidy_job(self, issue) -> None:
        try:
            result = self.nuker.tidy_merged(issue)
            logger.info("Tidied %s: %s", issue.id, result)
            if result.startswith("containers down"):
                note(
                    f"{issue.id} cleaned up",
                    "Merged: containers down, worktree directory and branch removed.",
                )
        except Exception:
            logger.exception("Could not tidy %s", issue.id)
        finally:
            self._tidying = False

    def _auto_pickup_enabled(self) -> bool:
        if self.pause.paused():
            return False
        stored = self._read_prefs().get("autoPickup")
        return stored if isinstance(stored, bool) else self.settings.auto_pickup

    def _write_prefs(self, prefs: dict) -> None:
        self._prefs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._prefs_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(prefs))
        tmp.replace(self._prefs_path)

    def _scan_usage_limit(self) -> None:
        """A builder or reviewer whose screen says Claude's usage limit was reached pauses new work until it resets.
        Everything is left as it is: the sessions stay open, and are told to carry on once the limit has lifted."""
        for session in self.sessions.all():
            if (
                not session.pty.is_alive()
                or time.time() - session.pty.last_output < LIMIT_IDLE_SECONDS
            ):
                continue
            hit, reset = find_limit(screen_text(session.pty.tail()))
            if not hit:
                continue
            if self.pause.trip_limit(reset):
                when = datetime.fromtimestamp(self.pause.until).strftime("%a %H:%M")
                alert(
                    "Claude's usage limit was reached",
                    f"{session.issue.id} hit it. Cycle has stopped starting new work until about {when}.",
                )
                logger.warning("Usage limit seen in %s: paused until %s", session.issue.id, when)
            return

    def _carry_on_after_limit(self) -> None:
        """Once the limit has lifted, tell each session that was left at the limit screen to carry on, once."""
        if self.pause.paused() or not self.pause.tripped_at:
            return
        for session in self.sessions.all():
            if (
                not session.pty.is_alive()
                or session.stopped
                or session.limit_nudged_at >= self.pause.tripped_at
                or time.time() - session.pty.last_output < LIMIT_IDLE_SECONDS
            ):
                continue
            if find_limit(screen_text(session.pty.tail()))[0]:
                session.limit_nudged_at = time.time()
                session.send(text=CUT_OFF_NOTE)
                note(f"{session.issue.id} was left at the usage limit", "Told to carry on.")

    def _nextup_view(self) -> dict:
        return {**self.nextup.view(), "autoPickup": self.auto_pickup.view()}

    def _auto_start(self, issue, reason: str) -> bool:
        """Start a builder on a pick through the same path as the Start button, in auto mode."""
        if not issue.is_mine:
            try:
                name = self._assign_to_me(issue.id)
            except (LinearError, httpx.HTTPError) as failure:
                logger.warning("Auto-pickup could not assign %s: %s", issue.id, failure)
                return False
            issue = replace(issue, assignee=name, is_mine=True)
        self.board.adopt(issue)
        self.comments.forget_prs(issue.id, issue)
        try:
            outcome = self.sessions.request_start(
                issue, "auto", flags={"origin": "suggested", "auto": True}
            )
        except (
            NotYoursError,
            UnmappedTeamError,
            BuilderLockedError,
            WorktreeError,
            OSError,
        ) as failure:
            logger.warning("Auto-pickup could not start %s: %s", issue.id, failure)
            return False
        if outcome != "started":
            return False
        self.nextup.choose(issue.id, via="auto")
        self.board.mark_in_progress(issue.id)
        self.nextup.tick()
        return True

    def _ask_product_manager(self, prompt: str) -> str:
        if self.settings.demo:
            return demo_ask(prompt)
        return run_agent(self.settings.claude_bin, self.settings.nextup_model, with_skill(prompt))

    def _poke_pr(self, target: tuple[str, int]) -> None:
        """A webhook said this PR changed: read it now and run the same delivery step a normal poll leads to."""
        repo, number = target
        if not self.comments.owns_pr(repo, number):
            logger.debug("Webhook for %s#%s: no builder owns it", repo, number)
            return
        woken = self.comments.poke(repo, number)
        if woken:
            logger.info("Webhook: new review feedback for: %s", ", ".join(woken))
        if self.settings.auto_comments:
            self.comments.tick()

    async def on_wake(self, away: float, start_catch_up: Callable[[], None]) -> None:
        """A builder mid-response when the Mac slept is cut off; tell it to carry on before anything else, restart
        the webhook forwarders whose connection died, and poll the PRs in a task of their own so the watch tick is
        never held up by slow network calls."""
        minutes = int(away // 60)
        note(f"Back after {minutes} min asleep", "Checking every PR now and again in 30 s.")
        logger.info("Clock jumped %s s: the Mac slept. Polling every PR now.", int(away))
        cut_off = await asyncio.to_thread(self.sessions.nudge_cut_off)
        for session in cut_off:
            logger.info("Nudged %s after a cut-off response, on waking", session.issue.id)
        if self.settings.factory:
            for line in await asyncio.to_thread(
                self.factory.wake_stages, {s.issue.id for s in cut_off}
            ):
                logger.info("Nudged %s on waking", line)
        if self.webhooks is not None:
            await asyncio.to_thread(self.webhooks.restart_all)
        if not self.settings.auto_comments or self.settings.demo:
            return
        start_catch_up()

    def stop_webhooks(self) -> None:
        self._webhook_debounce.cancel_all()
        if self.webhooks is not None:
            self.webhooks.stop()

    async def post_webhook(self, request: web.Request) -> web.Response:
        if self.webhooks is None:
            return web.Response(status=404)
        body = await request.read()
        if not signature_valid(
            self.settings.webhook_secret, body, request.headers.get("X-Hub-Signature-256")
        ):
            return web.Response(status=401)
        event = request.headers.get("X-GitHub-Event", "")
        try:
            payload = json.loads(body)
        except ValueError:
            return web.Response(status=200)
        target = pr_of_event(event, payload) if isinstance(payload, dict) else None
        if target is None or not self.webhooks.covers(target[0]):
            return web.Response(status=200)
        self.webhooks.note_event(target[0])
        self._webhook_debounce.trigger(target)
        return web.Response(status=200)

    def _status_type_of(self, issue_id: str) -> str | None:
        found = self.board.find(issue_id)
        return found.status_type if found else None

    def _ticket_changed(self, issue_id: str, since: float) -> bool:
        if not self.settings.linear_api_key:
            return False
        client = LinearClient(self.settings.linear_api_key, self.settings.linear_team_key)
        return ticket_changed_since(client, issue_id, since)

    def _ticket_closed(self, issue_id: str) -> bool:
        if not self.settings.linear_api_key:
            return False
        client = LinearClient(self.settings.linear_api_key, self.settings.linear_team_key)
        return ticket_is_closed(client, issue_id)

    def state(self) -> dict:
        waiting_after = self.settings.waiting_after_seconds
        sessions = [self._session_view(s, waiting_after) for s in self.sessions.all()]
        live = {s["id"] for s in sessions}
        queued = self.sessions.queued_ids()
        issues = [
            {
                "id": issue.id,
                "title": issue.title,
                "url": issue.url,
                "status": issue.status,
                "isOpen": issue.is_open,
                "isStarted": issue.is_started,
                "inCycle": issue.in_cycle,
                "isMine": issue.is_mine,
                "assignee": issue.assignee,
                "priority": issue.priority,
                "hasSession": issue.id in live,
                "isQueued": issue.id in queued,
                "parentId": issue.parent_id,
                "hasChildren": issue.has_children,
                "teamKey": issue.team,
                "blockedBy": [
                    b.id for b in issue.blocked_by if b.status_type not in ("completed", *DISCARDED)
                ],
                **self._start_info(issue),
            }
            for issue in self.board.view()
        ]
        cycle = self.board.cycle
        return {
            "configured": self.board.is_configured,
            "demo": self.settings.demo,
            "error": self.board.error,
            "updatedAt": self.board.updated_at,
            "cycle": cycle.__dict__ if cycle else None,
            "issues": issues,
            "sessions": sessions,
            "groups": self.family.groups(),
            "queue": self.sessions.queue_view(),
            "maxBuilders": self.settings.max_builders,
            "slotsUsed": len(self.sessions.counted()),
            "liveBuilders": len(self.sessions.live()) - len(self.sessions.reviewing()),
            "reviewBuilders": len(self.sessions.reviewing()),
            "maxLiveBuilders": self.settings.max_live_builders,
            "maxReviewBuilders": self.settings.max_review_builders,
            "queueErrors": self.sessions.errors,
            "nukes": self.nuker.view(),
            "journal": self.journal.recent(),
            "nextUp": self._nextup_view(),
            "pause": self.pause.view(),
            "factory": self.factory_view(),
            "assets": assets_version(),
            **({"webhooks": self.webhooks.view()} if self.webhooks is not None else {}),
        }

    def _session_view(self, session, waiting_after: float) -> dict:
        view = session.summary(waiting_after)
        view["comments"] = self.comments.view(session)
        if session.finished:
            view["comments"]["items"] = [
                {**item, "body": _clip(item.get("body")), "reply": _clip(item.get("reply"))}
                for item in view["comments"].get("items", [])
            ]
        view["selfReview"] = self.comments.selfassess.view(session)
        view["bodyCheck"] = self.comments.bodycheck.view(session)
        view["factory"] = self.factory.view(session)
        report = view.get("report") or {}
        if report.get("owner") == "chief" and report.get("kind") == "needs_decision":
            view["report"] = {
                **report,
                "chiefOpen": self.chief.has_open_item(session.issue.id, str(session.worktree)),
            }
        if not session.progress().pr_url:
            view["prUrl"] = self.comments.known_pr_url(session) or view["prUrl"]
        if view["comments"]["needsYou"] and view["outcome"] in ("working", "waiting"):
            view["outcome"] = "waiting"
        return view

    def _start_info(self, issue) -> dict:
        team = self.settings.team_for(issue.team)
        if team is None:
            return {
                "startable": False,
                "startReason": f"No repo mapped for team {issue.team}.",
                "hasWorktree": False,
            }
        return {
            "startable": True,
            "startReason": "",
            "hasWorktree": team.worktree_path(issue.id).exists(),
        }

    def invalidate_state(self) -> None:
        self._state_gen += 1
        self._state_cached = None

    @web.middleware
    async def invalidate_state_on_writes(self, request: web.Request, handler):
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return await handler(request)
        self.invalidate_state()
        try:
            return await handler(request)
        finally:
            self.invalidate_state()

    async def cached_state(self) -> dict:
        """The state dict, rebuilt at most once per STATE_TTL_SECONDS and shared by concurrent requests, and never
        served across a write: every non-GET request bumps the generation, which voids the cache and any build that
        started before it."""
        gen = self._state_gen
        cached = self._state_cached
        if cached and cached[0] == gen and time.monotonic() - cached[1] < STATE_TTL_SECONDS:
            return cached[2]
        inflight = self._state_inflight
        if inflight and inflight[0] == gen:
            return await asyncio.shield(inflight[1])
        future = asyncio.ensure_future(asyncio.to_thread(self.state))
        self._state_inflight = (gen, future)
        try:
            result = await asyncio.shield(future)
        finally:
            if self._state_inflight and self._state_inflight[1] is future:
                self._state_inflight = None
        if gen == self._state_gen:
            self._state_cached = (gen, time.monotonic(), result)
        return result

    async def get_state(self, _: web.Request) -> web.Response:
        return web.json_response(await self.cached_state())

    async def get_screen(self, request: web.Request) -> web.Response:
        """What the builder's terminal shows now, as the nudges read it: for checking why one did or did not fire."""
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No session."}, status=404)
        text = await asyncio.to_thread(lambda: screen_text(session.pty.tail()))
        return web.json_response(
            {
                "text": text,
                "alive": session.pty.is_alive(),
                "idleSeconds": int(time.time() - session.pty.last_output),
                "nudges": session.nudges,
                "nudgedAt": session.nudged_at,
                "ciNudgedAt": session.ci_nudged_at,
            }
        )

    async def get_threads(self, _: web.Request) -> web.Response:
        """Every thread's Python stack, for finding what holds the app up when it crawls. No sudo needed."""
        return web.json_response({"threads": thread_dump()})

    @property
    def _prefs_path(self):
        return self.settings.state_path.parent / "prefs.json"

    def _read_prefs(self) -> dict:
        try:
            data = json.loads(self._prefs_path.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    async def get_prefs(self, _: web.Request) -> web.Response:
        """The dashboard's own choices (Mine/Team, Plan/Auto, Open/Done), kept here so they survive a restart."""
        return web.json_response(self._read_prefs())

    async def post_prefs(self, request: web.Request) -> web.Response:
        body = await request.json()
        allowed = {
            "filter": {"mine", "team"},
            "startAs": {"plan", "auto"},
            "agentView": {"open", "done"},
        }
        prefs = self._read_prefs()
        for key, values in allowed.items():
            if body.get(key) in values:
                prefs[key] = body[key]
        self._prefs_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._prefs_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(prefs))
        tmp.replace(self._prefs_path)
        return web.json_response(prefs)

    async def post_refresh(self, _: web.Request) -> web.Response:
        await asyncio.to_thread(self.board.refresh)
        return web.json_response(self.state())

    async def post_settings(self, request: web.Request) -> web.Response:
        body = await request.json()
        limits = {
            "maxBuilders": "max_builders",
            "maxLiveBuilders": "max_live_builders",
            "maxReviewBuilders": "max_review_builders",
        }
        for field, name in limits.items():
            if field not in body:
                continue
            try:
                value = int(body[field])
            except (TypeError, ValueError):
                return web.json_response({"error": f"{field} must be a number."}, status=400)
            if value < 1:
                return web.json_response({"error": f"{field} must be at least 1."}, status=400)
            setattr(self.settings, name, value)
            save_env_value(name.upper(), str(value))
        key = str(body.get("linearApiKey", "")).strip()
        if key:
            save_env_value("LINEAR_API_KEY", key)
            self.settings.linear_api_key = key
            await asyncio.to_thread(self.board.refresh)
        elif not any(field in body for field in limits):
            return web.json_response({"error": "Paste your Linear API key."}, status=400)
        return web.json_response(self.state())

    async def post_start(self, request: web.Request) -> web.Response:
        body = await request.json()
        issue = self.board.find(str(body.get("issueId", "")))
        if issue is None:
            return web.json_response({"error": "Unknown issue."}, status=404)
        return await self._start_issue(issue, body)

    async def _start_issue(self, issue, body: dict, flags: dict | None = None) -> web.Response:
        mode = "auto" if body.get("mode") == "auto" else "plan"
        resume = bool(body.get("resume"))
        self.sessions.allow_restart(issue.id)
        if not resume:
            self.comments.forget_prs(issue.id, issue)
        try:
            outcome = await asyncio.to_thread(
                self.sessions.request_start,
                issue,
                mode,
                str(body.get("base", "")),
                resume,
                flags=flags,
                force=bool(body.get("force")),
            )
        except NotYoursError as failure:
            return web.json_response({"error": str(failure), "notYours": True}, status=409)
        except UnmappedTeamError as failure:
            return web.json_response({"error": str(failure)}, status=400)
        except BuilderLockedError as failure:
            return web.json_response({"error": str(failure)}, status=409)
        except WorktreeError as failure:
            return web.json_response({"error": str(failure)}, status=500)
        except OSError as failure:
            return web.json_response({"error": f"Could not start claude: {failure}"}, status=500)
        if outcome == "started" and not resume:
            await asyncio.to_thread(self.board.mark_in_progress, issue.id)
        self.nextup.tick()
        return web.json_response(self.state())

    async def post_nextup_refresh(self, request: web.Request) -> web.Response:
        body = await request.json() if request.can_read_body else {}
        self.nextup.refresh(force=bool(body.get("force")))
        return web.json_response(self._nextup_view())

    async def post_pause(self, request: web.Request) -> web.Response:
        """The pause switch. While paused Cycle starts no reviewers or builders by itself, delivers no review
        feedback and wakes nothing; what is running carries on and nothing saved is touched."""
        body = await request.json()
        if not isinstance(body.get("paused"), bool):
            return web.json_response({"error": "paused must be true or false."}, status=400)
        self.pause.set_manual(body["paused"])
        if not body["paused"]:
            self.pause.clear_limit()
        note(
            "Factory paused" if body["paused"] else "Factory resumed",
            "Switched with the pause button.",
        )
        return web.json_response(self.pause.view())

    async def post_nextup_auto(self, request: web.Request) -> web.Response:
        body = await request.json()
        if not isinstance(body.get("enabled"), bool):
            return web.json_response({"error": "enabled must be true or false."}, status=400)
        prefs = self._read_prefs()
        prefs["autoPickup"] = body["enabled"]
        self._write_prefs(prefs)
        note(
            "Auto-pickup " + ("on" if body["enabled"] else "off"), "Switched in the Next up panel."
        )
        return web.json_response(self._nextup_view())

    async def post_nextup_start(self, request: web.Request) -> web.Response:
        """Start a builder on a Next up pick, assigning the ticket to you first when nobody holds it."""
        body = await request.json()
        issue_id = str(body.get("issueId", ""))
        issue = self.board.find(issue_id) or self.nextup.issue(issue_id)
        if issue is None:
            return web.json_response({"error": "Unknown issue."}, status=404)
        if not issue.is_mine:
            if issue.assignee:
                return web.json_response(
                    {"error": f"{issue.id} is assigned to {issue.assignee}."}, status=409
                )
            try:
                name = await asyncio.to_thread(self._assign_to_me, issue.id)
            except (LinearError, httpx.HTTPError) as failure:
                return web.json_response({"error": str(failure)}, status=409)
            issue = replace(issue, assignee=name, is_mine=True)
        self.board.adopt(issue)
        rank = self.nextup.choose(issue.id)
        response = await self._start_issue(issue, body, flags={"origin": "suggested"})
        if response.status == 200:
            note(
                f"{issue.id} started from a suggestion",
                f"Next up pick {rank}" if rank else "Next up",
            )
        else:
            self.nextup.unchoose(issue.id)
        return response

    def _assign_to_me(self, issue_id: str) -> str:
        if self.settings.demo:
            return "Elliot Putt"
        client = LinearClient(self.settings.linear_api_key, self.settings.linear_team_key)
        return client.assign_to_me(issue_id)

    def _nextup_pool(self) -> Pool:
        settings = self.settings
        fetched: list = []
        cycle = None
        if settings.demo:
            fetched = list(DEMO_CANDIDATES)
        else:
            client = LinearClient(settings.linear_api_key, settings.linear_team_key)
            for team in [t.strip() for t in settings.nextup_teams.split(",") if t.strip()]:
                issues, found = client.fetch_candidates(team, settings.nextup_label)
                fetched += issues
                cycle = cycle or found
        waiting_after = settings.waiting_after_seconds
        running = []
        for session in self.sessions.all():
            view = session.summary(waiting_after)
            if view["finished"]:
                continue
            running.append(
                {
                    "id": view["id"],
                    "title": view["title"],
                    "phase": view["phase"],
                    "outcome": view["outcome"],
                }
            )
        used = len(self.sessions.counted())
        capacity = {
            "maxBuilders": settings.max_builders,
            "slotsFree": max(0, settings.max_builders - used),
            "working": sum(1 for r in running if r["outcome"] == "working"),
            "waitingOnYou": sum(1 for r in running if r["outcome"] == "waiting"),
            "asleepInReview": sum(1 for r in running if r["outcome"] == "sleeping"),
        }
        return build_pool(
            fetched=fetched,
            board=self.board.view(),
            cycle=cycle or self.board.cycle,
            active_ids=self._active_ids(),
            startable_team=lambda issue: settings.team_for(issue.team) is not None,
            status_of=self._status_type_of,
            running=running,
            capacity=capacity,
            debt_label=settings.nextup_label,
            today=date.today(),
            history=recent_decisions(settings.nextup_log_path),
        )

    def _active_ids(self) -> set[str]:
        return {s.issue.id for s in self.sessions.all()} | set(self.sessions.queued_ids())

    def _pick_view(self, issue) -> dict:
        team = self.settings.team_for(issue.team)
        return {
            "id": issue.id,
            "title": issue.title,
            "url": issue.url,
            "sourceLabel": source_label(issue, self.settings.nextup_label),
            "action": "start" if issue.is_mine else "assign",
            "startable": team is not None,
        }

    async def post_start_ready(self, request: web.Request) -> web.Response:
        parent = next(
            (p for p in self.board.parents() if p.id == request.match_info["parent_id"]), None
        )
        if parent is None:
            return web.json_response({"error": "Unknown parent."}, status=404)
        body = await request.json()
        mode = "auto" if body.get("mode") == "auto" else "plan"
        await asyncio.to_thread(self.family.refresh, parent.id)
        by_id = {c.id: c for c in self.board.children_of(parent.id)}
        failures: list[str] = []
        for state in self.family.resolve(parent):
            if state.kind != "ready":
                continue
            try:
                outcome = await asyncio.to_thread(
                    self.sessions.request_start, by_id[state.issue_id], mode, state.base, False
                )
            except (NotYoursError, UnmappedTeamError, WorktreeError, OSError) as failure:
                failures.append(f"{state.issue_id}: {failure}")
                continue
            if outcome == "started":
                await asyncio.to_thread(self.board.mark_in_progress, state.issue_id)
        if failures:
            return web.json_response({"error": "; ".join(failures)}, status=500)
        return web.json_response(self.state())

    async def post_comments_poll(self, _: web.Request) -> web.Response:
        if self.settings.demo:
            for session in self.sessions.all():
                self.comments.seed_demo(session)
        else:
            await asyncio.to_thread(self.comments.poll)
            await asyncio.to_thread(self.comments.tick)
        return web.json_response(self.state())

    async def post_comment_reply(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No session."}, status=404)
        body = await request.json()
        text = str(body.get("body", "")).strip()
        if not text:
            return web.json_response({"error": "The reply is empty."}, status=400)
        try:
            if not self.settings.demo:
                await asyncio.to_thread(
                    self.comments.post_reply,
                    session,
                    request.match_info["key"],
                    text,
                    bool(body.get("resolve")),
                )
            else:
                self.comments.dismiss(session, request.match_info["key"])
        except GithubError as failure:
            return web.json_response({"error": str(failure)}, status=502)
        return web.json_response(self.state())

    async def post_comment_answer(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No session."}, status=404)
        body = await request.json()
        try:
            outcome = await asyncio.to_thread(
                self.comments.answer_builder,
                session,
                request.match_info["key"],
                str(body.get("text", "")),
            )
        except GithubError as failure:
            return web.json_response({"error": str(failure)}, status=400)
        except (BuilderLockedError, UnmappedTeamError, WorktreeError, OSError) as failure:
            return web.json_response(
                {"error": f"Could not wake the builder: {failure}"}, status=409
            )
        state = self.state()
        state["woken"] = outcome
        return web.json_response(state)

    async def post_comment_dismiss(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No session."}, status=404)
        self.comments.dismiss(session, request.match_info["key"])
        return web.json_response(self.state())

    async def post_clear_attention(self, request: web.Request) -> web.Response:
        self.sessions.clear_attention(request.match_info["issue_id"])
        return web.json_response(self.state())

    async def post_cancel_queued(self, request: web.Request) -> web.Response:
        self.sessions.cancel_queued(request.match_info["issue_id"])
        return web.json_response(self.state())

    async def post_stop(self, request: web.Request) -> web.Response:
        self.sessions.stop(request.match_info["issue_id"])
        return web.json_response(self.state())

    async def get_nuke_preview(self, request: web.Request) -> web.Response:
        issue = self.nuker.find_issue(request.match_info["issue_id"])
        if issue is None:
            return web.json_response({"error": "Unknown issue."}, status=404)
        return web.json_response(await asyncio.to_thread(self.nuker.preview, issue))

    async def post_nuke(self, request: web.Request) -> web.Response:
        issue = self.nuker.find_issue(request.match_info["issue_id"])
        if issue is None:
            return web.json_response({"error": "Unknown issue."}, status=404)
        body = await request.json() if request.can_read_body else {}
        unassign = bool(body.get("unassign", True)) if isinstance(body, dict) else True
        outcome = await asyncio.to_thread(self.nuker.start, issue, unassign)
        if outcome == "running":
            return web.json_response({"error": f"{issue.id} is already being nuked."}, status=409)
        return web.json_response(self.state(), status=202)

    async def post_nuke_dismiss(self, request: web.Request) -> web.Response:
        self.nuker.dismiss(request.match_info["issue_id"])
        return web.json_response(self.state())

    async def post_wake(self, request: web.Request) -> web.Response:
        body = await request.json() if getattr(request, "can_read_body", False) else {}
        try:
            outcome = await asyncio.to_thread(
                self.sessions.wake,
                request.match_info["issue_id"],
                "",
                bool(body.get("force")),
            )
        except BuilderLockedError as failure:
            return web.json_response({"error": str(failure)}, status=409)
        except (UnmappedTeamError, WorktreeError, OSError) as failure:
            return web.json_response(
                {"error": f"Could not wake the builder: {failure}"}, status=500
            )
        if outcome == "unknown":
            return web.json_response({"error": "No session."}, status=404)
        return web.json_response(self.state())

    async def get_activity(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No session."}, status=404)
        data = await asyncio.to_thread(session.activity, self.settings.waiting_after_seconds)
        return web.json_response(data)

    async def post_approve(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No session."}, status=404)
        settings = self.settings
        body = await request.json() if getattr(request, "can_read_body", False) else {}
        post_slack = not bool(body.get("labelOnly"))
        try:
            if settings.demo:
                session.label_done, session.slack_link = True, "https://app.slack.com/demo-message"
            else:
                team = settings.team_for(session.issue.team)
                if team is None:
                    return web.json_response(
                        {"error": f"No repo mapped for team {session.issue.team}."}, status=400
                    )
                prs = await asyncio.to_thread(self._prs_to_approve, session, team.github_repo)
                for repo, pr in prs:
                    if pr.is_draft:
                        return web.json_response(
                            {"error": f"PR #{pr.number} is still a draft."}, status=400
                        )
                await asyncio.to_thread(self._approve_prs, session, prs, post_slack)
        except (GithubError, SlackError) as failure:
            self.sessions.save()
            return web.json_response({"error": str(failure)}, status=502)
        session.approved = True
        self.sessions.save()
        if session.factory:
            await asyncio.to_thread(self.factory.note_early_approval, session)
        if self.comments.ticket_edited(session):
            note(
                f"{session.issue.id} was approved but its ticket changed since the builder last read it",
                "Check the ticket's newest comments against the PR.",
            )
        return web.json_response(self.state())

    def nudge_green_ci(self, now: float | None = None) -> list:
        """A builder that marked `ci`, saw CI go green and then stopped (a question from Elliot, a lost
        notification) sits there with no Approve card. Tell it to finish the step, once per stall, and after
        MAX_CI_NUDGES stalls tell Elliot once instead of nudging forever (SLM-1516 took four)."""
        now = time.time() if now is None else now
        nudged = []
        for session in self.sessions.all():
            if not session.pty.is_alive() or session.stopped or session.finished:
                continue
            if session.factory and session.stage not in ("", "build"):
                continue
            if session.progress().phase != "ci":
                session.ci_nudges, session.ci_escalated = 0, False
                continue
            if now - session.pty.last_output < CI_NUDGE_AFTER_SECONDS:
                continue
            if session.ci_nudged_at >= session.pty.last_output:
                continue
            view = self.comments.view(session)
            status = view.get("status") or {}
            if not (view.get("hasPr") and status.get("open") and status.get("ci") == "SUCCESS"):
                continue
            session.ci_nudged_at = now
            number = view.get("prNumber", "?")
            if session.ci_nudges >= MAX_CI_NUDGES:
                if not session.ci_escalated:
                    session.ci_escalated = True
                    notify(
                        f"{session.issue.id} needs you: CI is green but it will not hand over",
                        f"PR #{number} has been green through {session.ci_nudges} nudges. Have a look.",
                    )
                continue
            session.ci_nudges += 1
            session.send(text=CI_GREEN_NOTE.format(number=number))
            note(
                f"{session.issue.id} sat in ci with green checks",
                f"Told to hand the PR over (nudge {session.ci_nudges} of {MAX_CI_NUDGES}).",
            )
            nudged.append(session)
        return nudged

    def _prs_to_approve(self, session, fallback_repo: str) -> list[tuple[str, PullRequest]]:
        """Every PR the builder opened, oldest first, so a stack is labelled and posted as a whole.

        A link that does not resolve (a builder can mistype a repo name in its output) is skipped while another does."""
        urls = list(session.pr_urls())
        urls.extend(self.comments.open_stack_urls(session))
        linked = [
            match
            for url in dict.fromkeys(urls)
            if (match := re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", url))
        ]
        if not linked:
            try:
                prs = [(fallback_repo, find_open_pr(fallback_repo, session.issue.branch))]
            except GithubError:
                # The PR may live in another repo; the comment store remembers its number and repo.
                store = self.comments._store
                known = store.numbers.get(session.issue.id)
                if not known:
                    raise
                repo = store.repos.get(session.issue.id) or fallback_repo
                prs = [(repo, get_pr(repo, known))]
        else:
            prs, failure = [], None
            for m in linked:
                try:
                    prs.append((m.group(1), get_pr(m.group(1), int(m.group(2)))))
                except GithubError as error:
                    failure = failure or error
            if not prs and failure:
                raise failure
        return stack_order(App._with_stack_bases(stack_order(prs), session.base))

    @staticmethod
    def _with_stack_bases(
        prs: list[tuple[str, PullRequest]], base: str
    ) -> list[tuple[str, PullRequest]]:
        """A stacked PR targets another open PR's branch. Walk down to the trunk so the builder's whole stack is
        approved, even when only the top PR was recorded (SLM-1428: only #1838 was known, #1837 was its base)."""
        trunk = {base, "develop", "main", "master"} - {""}
        for _ in range(6):
            repo, lowest = prs[0]
            if not lowest.base or lowest.base in trunk:
                break
            if any(pr.url.endswith(f"/{lowest.number}") for _, pr in prs[1:]):
                break
            try:
                below = find_open_pr(repo, lowest.base)
            except GithubError:
                break
            if any(pr.number == below.number for _, pr in prs):
                break
            prs.insert(0, (repo, below))
        return prs

    def _note_label(self, repo: str, number: int, label: str) -> None:
        """Show the label at once. The card reads the cached PR state, which is only refreshed on the next
        poll, so without this the card still asks for the label you just added."""
        store = self.comments._store
        state = store.state_of(f"{repo}#{number}")
        if state is not None and label not in (state.get("labels") or []):
            state["labels"] = [*(state.get("labels") or []), label]
            store.save()

    def _approve_prs(
        self, session, prs: list[tuple[str, PullRequest]], post_slack: bool = True
    ) -> None:
        """Label every PR of the stack, then post the ones Slack has not seen as a single message."""
        settings = self.settings
        if session.label_done and not session.labelled:
            session.labelled = [session.pr_url_from_chat()]
        if session.slack_link and not session.slack_links:
            session.slack_links = {session.pr_url_from_chat(): session.slack_link}
        already_queued = {
            pr.url
            for repo, pr in prs
            if (label := merge_label_for(repo, settings.merge_label)) and label in pr.labels
        }
        for repo, pr in prs:
            merge_label = merge_label_for(repo, settings.merge_label)
            if merge_label and merge_label not in pr.labels:
                add_label(repo, pr.number, merge_label)
                self._note_label(repo, pr.number, merge_label)
            if pr.url not in session.labelled:
                session.labelled.append(pr.url)
            session.label_done = True
            self.sessions.save()
        unposted = [
            pr
            for _, pr in prs
            if pr.url not in session.slack_links
            and pr.url not in already_queued
            and not pr.approved
        ]
        if not unposted or not post_slack:
            return
        if len(unposted) == 1:
            link = post_pr_link(
                settings.claude_bin, settings.slack_channel_id, unposted[0].title, unposted[0].url
            )
        else:
            link = post_pr_links(
                settings.claude_bin,
                settings.slack_channel_id,
                [(pr.title, pr.url) for pr in unposted],
            )
        for pr in unposted:
            session.slack_links[pr.url] = link
        session.slack_link = session.slack_link or link
        self.sessions.save()

    async def post_send(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No session."}, status=404)
        body = await request.json()
        text, key = str(body.get("text", "")), str(body.get("key", ""))
        if session.pty.is_alive():
            session.send(text=text, key=key)
            return web.json_response({"ok": True})
        try:
            outcome = await asyncio.to_thread(self.sessions.wake, session.issue.id, text.strip())
        except (BuilderLockedError, UnmappedTeamError, WorktreeError, OSError) as failure:
            return web.json_response(
                {"error": f"Could not wake the builder: {failure}"}, status=409
            )
        return web.json_response({"ok": True, "woken": outcome})

    async def terminal_ws(self, request: web.Request) -> web.StreamResponse:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.Response(status=404, text="No session.")
        return await self._pump_terminal(request, lambda: session.pty)

    async def chief_terminal_ws(self, request: web.Request) -> web.StreamResponse:
        if self.chief.pty is None:
            return web.Response(status=404, text="The chief of staff is not running.")
        return await self._pump_terminal(request, lambda: self.chief.pty)

    async def _pump_terminal(self, request: web.Request, pty_of) -> web.StreamResponse:
        session = SimpleNamespace(pty=pty_of())
        ws = web.WebSocketResponse(heartbeat=20)
        await ws.prepare(request)
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes] = asyncio.Queue()

        def reader(data: bytes) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, data)

        for chunk in session.pty.attach(reader):
            await ws.send_bytes(chunk)

        async def pump() -> None:
            while True:
                await ws.send_bytes(await queue.get())

        async def follow() -> None:
            while pty_of() is session.pty:
                await asyncio.sleep(1)
            await ws.close()

        pump_task = asyncio.create_task(pump())
        follow_task = asyncio.create_task(follow())
        try:
            async for message in ws:
                if message.type != WSMsgType.TEXT:
                    continue
                payload = json.loads(message.data)
                if payload.get("type") == "input":
                    session.pty.write(str(payload.get("data", "")).encode())
                elif payload.get("type") == "resize":
                    session.pty.resize(int(payload["rows"]), int(payload["cols"]))
        finally:
            pump_task.cancel()
            follow_task.cancel()
            session.pty.detach(reader)
        return ws

    async def get_factory(self, _: web.Request) -> web.Response:
        return web.json_response(self.factory_view())

    async def post_chief_start(self, _: web.Request) -> web.Response:
        started = await asyncio.to_thread(self.chief.ensure_running)
        return web.json_response({"started": started, "alive": self.chief.alive()})

    async def post_chief_send(self, request: web.Request) -> web.Response:
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text or not self.chief.tell(text):
            return web.json_response({"error": "The chief of staff is not running."}, status=409)
        return web.json_response({"ok": True})

    async def post_question_answer(self, request: web.Request) -> web.Response:
        body = await request.json()
        answer = str(body.get("answer", "")).strip()
        if not answer:
            return web.json_response({"error": "An answer is needed."}, status=400)
        if not self.chief.answer_question(request.match_info["question_id"], answer):
            return web.json_response({"error": "That question is not open."}, status=404)
        return web.json_response(self.factory_view())

    async def get_factory_sessions(self, request: web.Request) -> web.Response:
        """Every tagged factory conversation, optionally for one ticket or role, with where its transcript lives."""
        entries = await asyncio.to_thread(
            read_sessions,
            self.settings,
            request.query.get("ticket", ""),
            request.query.get("role", ""),
        )
        return web.json_response({"sessions": entries})

    async def post_factory_retry(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None or not session.factory:
            return web.json_response({"error": "No factory ticket."}, status=404)
        body = await request.json() if request.can_read_body else {}
        outcome = await asyncio.to_thread(
            self.factory.retry,
            session,
            "asked by the chief of staff",
            str(body.get("ruling", "")).strip(),
        )
        return web.json_response({"ok": True, "outcome": outcome})

    async def post_factory_size_exception(self, request: web.Request) -> web.Response:
        """Elliot or the chief of staff lets one ticket go over the PR size limit. The kit's size gate honours the file
        written here and nothing else, and the builder is forbidden to write it, so the decision binds."""
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None or not session.factory:
            return web.json_response({"error": "No factory ticket."}, status=404)
        body = await request.json() if request.can_read_body else {}
        reason = str(body.get("reason", "")).strip()
        who = str(body.get("by", "")).strip() or "chief-of-staff"
        issue_id = session.issue.id
        if body.get("revoke"):
            await asyncio.to_thread(remove_everywhere, session, SIZE_EXCEPTION_FILE)
            return web.json_response({"ok": True, "granted": False})
        if not reason:
            return web.json_response({"error": "A reason is needed."}, status=400)
        await asyncio.to_thread(self.factory.find_checkout_before_pr, session)
        record = {"issue": issue_id, "reason": reason, "by": who, "at": time.time()}
        await asyncio.to_thread(write_everywhere, session, SIZE_EXCEPTION_FILE, json.dumps(record))
        record_override(
            self.settings,
            "size_exception",
            issue_id,
            "the PR size gate blocks the change",
            reason,
            who=who,
        )
        note(f"{issue_id}: size exception granted", f"By {who}: {reason}")
        message = (
            f"A size exception is now recorded for {issue_id} ({who}: {reason}). `gates.sh size` and the push and "
            "PR hooks accept it. Say so in the PR description and the self-assessment, with the file count."
        )
        await asyncio.to_thread(self.sessions.wake, issue_id, message)
        return web.json_response({"ok": True, "granted": True})

    async def post_open_link(self, request: web.Request) -> web.Response:
        """Open a web link in the Mac's default browser. The app's own window is a web view that drops links clicked
        inside a terminal, so the page asks the server to open them. Only http and https links are opened."""
        try:
            body = await request.json()
        except ValueError:
            body = {}
        url = str(body.get("url", "")).strip() if isinstance(body, dict) else ""
        if not re.match(r"^https?://[^\s]+$", url):
            return web.json_response({"error": "Only http and https links open."}, status=400)
        await asyncio.to_thread(open_in_browser, url)
        return web.json_response({"ok": True})

    async def get_report(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None:
            return web.json_response({"error": "No such ticket."}, status=404)
        return web.json_response({"report": session.report})

    async def post_report(self, request: web.Request) -> web.Response:
        """A builder or the chief of staff says where a ticket stands: waiting on PRs or tickets, or needing a decision
        and from whom. The board shows it as sent; nothing is read out of prose. Kind `clear` removes it."""
        issue_id = request.match_info["issue_id"]
        try:
            body = await request.json()
            if not isinstance(body, dict):
                raise report_module.ReportError("the body must be a JSON object")
            stored = report_module.normalise(body)
        except (report_module.ReportError, ValueError) as error:
            return web.json_response({"error": str(error)}, status=400)
        session = self.sessions.get(issue_id)
        if session is not None and stored.get("kind") == report_module.WAITING_ON_PR:
            own = self.comments.own_pr_among(session, stored["waitingOn"])
            if own:
                return web.json_response(
                    {
                        "error": f"{own} is one of this ticket's own PRs, so it is not something to wait on. Hand "
                        "it over (phase.sh human) so the factory checks it and it reaches Elliot as ready, and "
                        "ask the chief (ask.sh) for anything he must do."
                    },
                    status=400,
                )
        if not self.sessions.set_report(issue_id, stored):
            return web.json_response({"error": "No such ticket."}, status=404)
        note(
            f"{issue_id}: {stored['kind'] if stored else 'report cleared'}",
            f"{stored['by']}: {stored['reason']}" if stored else "",
        )
        return web.json_response({"ok": True, "report": stored})

    async def post_factory_start(self, request: web.Request) -> web.Response:
        """Start a new factory builder on a ticket for the chief of staff, refreshing the board first so a ticket
        created a moment ago is found, and assigning it to you when nobody holds it."""
        if self.pause.paused():
            return web.json_response(
                {"error": "The factory is paused, so no new builder starts. Resume it first."},
                status=409,
            )
        body = await request.json()
        issue_id = str(body.get("issueId", "")).strip()
        if not issue_id:
            return web.json_response({"error": "issueId is needed."}, status=400)
        issue = self.board.find(issue_id) or self.nextup.issue(issue_id)
        if issue is None:
            await asyncio.to_thread(self.board.refresh)
            issue = self.board.find(issue_id) or self.nextup.issue(issue_id)
        if issue is None:
            return web.json_response({"error": f"{issue_id} is not on the board."}, status=404)
        if not issue.is_mine:
            if issue.assignee:
                return web.json_response(
                    {"error": f"{issue.id} is assigned to {issue.assignee}."}, status=409
                )
            try:
                name = await asyncio.to_thread(self._assign_to_me, issue.id)
            except (LinearError, httpx.HTTPError) as failure:
                return web.json_response({"error": str(failure)}, status=409)
            issue = replace(issue, assignee=name, is_mine=True)
        self.board.adopt(issue)
        body = {**body, "mode": body.get("mode") or "auto"}
        response = await self._start_issue(issue, body, flags={"factory": True})
        if response.status == 200:
            note(f"{issue.id} started by the chief of staff", "asked by Elliot")
        return response

    async def post_factory_broadcast(self, request: web.Request) -> web.Response:
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"error": "Text is needed."}, status=400)
        tickets = body.get("tickets") or []
        if isinstance(tickets, str):
            tickets = tickets.split(",")
        results = await broadcast(
            self.sessions,
            self.sessions.pending,
            text,
            [str(t) for t in tickets],
            wake=bool(body.get("wake")),
            live_only=bool(body.get("liveOnly")),
        )
        counts: dict[str, int] = {}
        for result in results:
            counts[result["status"]] = counts.get(result["status"], 0) + 1
        return web.json_response({"results": results, "counts": counts})

    async def post_factory_nuke(self, request: web.Request) -> web.Response:
        """Let the chief of staff shut a ticket down when Elliot asks: builder ended, worktree removed, ticket
        unassigned. A ticket with an open PR is refused, because nuking would close the PR."""
        issue = self.nuker.find_issue(request.match_info["issue_id"])
        if issue is None:
            return web.json_response({"error": "Unknown issue."}, status=404)
        preview = await asyncio.to_thread(self.nuker.preview, issue)
        pr = preview.get("pr")
        if pr and pr.get("state") == "open":
            return web.json_response(
                {"error": f"{issue.id} has an open PR (#{pr['number']}); nuke it from the UI."},
                status=409,
            )
        outcome = await asyncio.to_thread(self.nuker.start, issue, True)
        if outcome == "running":
            return web.json_response({"error": f"{issue.id} is already being nuked."}, status=409)
        self.chief.close_questions_for(issue.id, "ticket nuked at Elliot's request")
        return web.json_response({"ok": True, "unpushed": preview.get("unpushed", 0)}, status=202)

    async def post_factory_message(self, request: web.Request) -> web.Response:
        session = self.sessions.get(request.match_info["issue_id"])
        if session is None or not session.factory:
            return web.json_response({"error": "No factory ticket."}, status=404)
        body = await request.json()
        text = str(body.get("text", "")).strip()
        if not text:
            return web.json_response({"error": "Text is needed."}, status=400)
        if session.stage_live:
            self.sessions.pending.add(session.issue.id, text)
            return web.json_response(
                {
                    "ok": True,
                    "kept": "a reviewer stage is running; the builder gets it on its next wake",
                }
            )
        if session.pty.is_alive():
            session.send(text=text)
            return web.json_response({"ok": True})
        outcome = await asyncio.to_thread(self.sessions.wake, session.issue.id, text, True)
        return web.json_response({"ok": True, "woken": outcome})

    async def index(self, _: web.Request) -> web.FileResponse:
        return web.FileResponse(ASSETS / "index.html", headers={"Cache-Control": "no-cache"})

    async def background(self, app: web.Application) -> None:
        async def refresh_step() -> None:
            await asyncio.to_thread(self.board.refresh)

        async def family_step() -> None:
            await asyncio.to_thread(self.family.refresh)

        async def rebase_step() -> None:
            for issue_id, action in await asyncio.to_thread(self.rebases.poll):
                logger.info("Rebase %s for %s onto %s", action.kind, issue_id, action.new_base)

        async def comments_step(everything: bool = False) -> None:
            if self.pause.paused():
                return
            woken = await asyncio.to_thread(self.comments.poll, not everything)
            if woken:
                logger.info("New review feedback for: %s", ", ".join(woken))

        async def watch_step() -> None:
            for session in await asyncio.to_thread(self.sessions.nudge_cut_off):
                logger.info("Nudged %s after a cut-off response", session.issue.id)
            if self.settings.factory:
                if not self.settings.demo:
                    try:
                        await asyncio.to_thread(self.chief.ensure_running)
                    except Exception:
                        logger.exception("Could not start the chief of staff")
                if not self.pause.paused():
                    for line in await asyncio.to_thread(self.factory.tick):
                        logger.info("Factory %s", line)
                for line in await asyncio.to_thread(self.chief.tick):
                    logger.info("Chief of staff: %s", line)
            for session in await asyncio.to_thread(self.nudge_green_ci):
                logger.info("Nudged %s: CI is green but it never handed over", session.issue.id)
            woken, stuck = await asyncio.to_thread(self.sessions.nudge_memory_kill)
            for session in woken:
                logger.info("Woke %s to retry after a low-memory kill", session.issue.id)
            for session in stuck:
                logger.info("%s was killed for memory again; told Elliot", session.issue.id)
            for issue_id in await asyncio.to_thread(self.sessions.sweep_reports, pr_state_by_url):
                logger.info("%s: everything it waited on has merged, report cleared", issue_id)
            if not self.settings.demo:
                for issue_id in await asyncio.to_thread(
                    self.sessions.sweep_regression,
                    self.comments.merged_prs,
                    GithubReader(),
                    alert,
                ):
                    logger.debug("%s: regression check read", issue_id)
            for session in await asyncio.to_thread(self.sessions.sleep_idle):
                logger.info("Put idle builder %s to sleep", session.issue.id)
            for issue_id in await asyncio.to_thread(self.sessions.forget_finished):
                logger.info("Forgot finished builder %s", issue_id)
            await asyncio.to_thread(self.sessions.drain)
            await asyncio.to_thread(self.sessions.release_dead)
            await asyncio.to_thread(self.auto_pickup.step)
            self._tidy_one_merged()
            self.awake.update(len(self.sessions.counted()))
            if self.webhooks is not None:
                await asyncio.to_thread(self.webhooks.check)
            if self.settings.auto_comments and not self.pause.paused():
                await asyncio.to_thread(self.comments.tick)
            if not self.settings.demo:
                await asyncio.to_thread(self._scan_usage_limit)
                await asyncio.to_thread(self._carry_on_after_limit)
            # Waiting is shown on the cards; it is not worth a notification (or a journal line) every time.
            self.sessions.check_waiting()

        async def catch_up_comments() -> None:
            # The network is often still down for a while after waking, so keep trying.
            for pause in (0, 30, 60, 120):
                await asyncio.sleep(pause)
                await comments_step(everything=True)

        async def back_from_sleep(away: float) -> None:
            await self.on_wake(away, lambda: tasks.append(asyncio.create_task(catch_up_comments())))

        async def housekeeping_step() -> None:
            if await asyncio.to_thread(self.journal.compact):
                logger.info("Cut the journal file down to its newest lines")
            if await asyncio.to_thread(trim_log, self.settings.state_path.parent / "launchd.log"):
                logger.info("Trimmed launchd.log")

        async def question_sweep_step() -> None:
            if not self.settings.factory:
                return
            seen: dict[str, str] = {}
            closed = await asyncio.to_thread(
                self.chief.sweep_resolved_questions, pr_state_by_url, seen
            )
            self._question_pr_states.update(seen)
            for qid in closed:
                logger.info("Chief question %s closed: its PR is no longer open", qid)

        async def memory_step() -> None:
            await asyncio.to_thread(self.memory.check)

        async def slack_step() -> None:
            """Elliot often posts a PR in the devs channel himself instead of pressing Approve."""
            if not self.sessions.unposted_pr_urls():
                return
            settings = self.settings
            try:
                found = await asyncio.to_thread(
                    posted_pr_links,
                    settings.claude_bin,
                    settings.slack_channel_id,
                    settings.slack_team_domain,
                )
            except (SlackError, OSError) as failure:
                logger.warning("Could not read the Slack channel: %s", failure)
                return
            for session, url, _link in await asyncio.to_thread(self.sessions.mark_posted, found):
                logger.info("%s: you posted %s in Slack yourself", session.issue.id, url)

        async def restore_sessions() -> None:
            try:
                resumed = await asyncio.to_thread(self.sessions.restore)
            except Exception:
                logger.exception("Restoring builders failed")
                return
            if resumed:
                logger.info("Resumed builders: %s", ", ".join(resumed))
            if self.settings.factory and not self.settings.demo:
                try:
                    await asyncio.to_thread(self.chief.ensure_running)
                except Exception:
                    logger.exception("Could not start the chief of staff")

        async def after_restore(name: str, step, seconds: float) -> None:
            await restored
            await run_forever(name, step, seconds)

        async def nextup_step() -> None:
            if self.board.updated_at:
                await asyncio.to_thread(self.nextup.tick)

        async def start_webhooks() -> None:
            await asyncio.to_thread(self.webhooks.start)

        restored = asyncio.create_task(restore_sessions())
        tasks = [
            restored,
            asyncio.create_task(run_forever("refresh", refresh_step, REFRESH_SECONDS)),
            asyncio.create_task(run_forever("family", family_step, FAMILY_REFRESH_SECONDS)),
            asyncio.create_task(run_forever("watch", watch_step, 2, after_jump=back_from_sleep)),
        ]
        if self.settings.auto_comments and not self.settings.demo:
            tasks.append(
                asyncio.create_task(after_restore("comments", comments_step, QUEUE_POLL_SECONDS))
            )
        tasks.append(asyncio.create_task(after_restore("nextup", nextup_step, NEXTUP_TICK_SECONDS)))
        if self.webhooks is not None:
            tasks.append(asyncio.create_task(start_webhooks()))
        if not self.settings.demo and sys.platform == "darwin":
            tasks.append(
                asyncio.create_task(run_forever("memory", memory_step, MEMORY_CHECK_SECONDS))
            )
        if not self.settings.demo:
            tasks.append(asyncio.create_task(run_forever("housekeeping", housekeeping_step, 3600)))
            tasks.append(
                asyncio.create_task(after_restore("chief-questions", question_sweep_step, 120))
            )
        if self.settings.slack_scan_seconds > 0 and not self.settings.demo:
            tasks.append(
                asyncio.create_task(
                    after_restore("slack", slack_step, self.settings.slack_scan_seconds)
                )
            )
        if self.settings.auto_rebase:
            tasks.append(
                asyncio.create_task(
                    run_forever(
                        "rebase", rebase_step, self.settings.rebase_poll_seconds, delay_first=True
                    )
                )
            )
        yield
        for task in tasks:
            task.cancel()
        self.awake.stop()
        await asyncio.to_thread(self.stop_webhooks)
        self.sessions.stop_all()
        self.chief.stop()

    def build(self) -> web.Application:
        app = web.Application(
            middlewares=[local_requests_only, no_cache_assets, self.invalidate_state_on_writes]
        )
        app.cleanup_ctx.append(self.background)
        app.add_routes(
            [
                web.get("/", self.index),
                web.get("/api/state", self.get_state),
                web.get("/api/prefs", self.get_prefs),
                web.post("/api/prefs", self.post_prefs),
                web.post("/api/refresh", self.post_refresh),
                web.post("/api/settings", self.post_settings),
                web.post("/api/start", self.post_start),
                web.post("/api/nextup/refresh", self.post_nextup_refresh),
                web.post("/api/nextup/start", self.post_nextup_start),
                web.post("/api/nextup/auto", self.post_nextup_auto),
                web.post("/api/sessions/{issue_id}/stop", self.post_stop),
                web.post("/api/sessions/{issue_id}/wake", self.post_wake),
                web.get("/api/sessions/{issue_id}/nuke-preview", self.get_nuke_preview),
                web.post("/api/sessions/{issue_id}/nuke", self.post_nuke),
                web.post("/api/nukes/{issue_id}/dismiss", self.post_nuke_dismiss),
                web.post("/api/queue/{issue_id}/cancel", self.post_cancel_queued),
                web.post("/api/sessions/{issue_id}/clear-attention", self.post_clear_attention),
                web.post("/api/comments/poll", self.post_comments_poll),
                web.post(ENDPOINT_PATH, self.post_webhook),
                web.post("/api/sessions/{issue_id}/comments/{key}/reply", self.post_comment_reply),
                web.post(
                    "/api/sessions/{issue_id}/comments/{key}/dismiss", self.post_comment_dismiss
                ),
                web.post(
                    "/api/sessions/{issue_id}/comments/{key}/answer", self.post_comment_answer
                ),
                web.post("/api/groups/{parent_id}/start-ready", self.post_start_ready),
                web.get("/api/sessions/{issue_id}/activity", self.get_activity),
                web.get("/api/sessions/{issue_id}/screen", self.get_screen),
                web.get("/api/debug/threads", self.get_threads),
                web.post("/api/sessions/{issue_id}/send", self.post_send),
                web.post("/api/sessions/{issue_id}/approve", self.post_approve),
                web.get("/ws/terminal/{issue_id}", self.terminal_ws),
                web.get("/ws/chief", self.chief_terminal_ws),
                web.get("/api/factory", self.get_factory),
                web.post("/api/factory/chief/start", self.post_chief_start),
                web.post("/api/factory/chief/send", self.post_chief_send),
                web.post("/api/factory/questions/{question_id}/answer", self.post_question_answer),
                web.get("/api/factory/sessions", self.get_factory_sessions),
                web.post("/api/factory/broadcast", self.post_factory_broadcast),
                web.post("/api/factory/start", self.post_factory_start),
                web.post("/api/pause", self.post_pause),
                web.post("/api/open", self.post_open_link),
                web.get("/api/sessions/{issue_id}/report", self.get_report),
                web.post("/api/sessions/{issue_id}/report", self.post_report),
                web.post("/api/factory/{issue_id}/retry", self.post_factory_retry),
                web.post(
                    "/api/factory/{issue_id}/size-exception", self.post_factory_size_exception
                ),
                web.post("/api/factory/{issue_id}/message", self.post_factory_message),
                web.post("/api/factory/{issue_id}/nuke", self.post_factory_nuke),
                web.static("/static", ASSETS, follow_symlinks=False),
            ]
        )
        return app
