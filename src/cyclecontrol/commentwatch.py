"""Every few minutes, find new review feedback on builder PRs and hand it to the right builder.

Nothing here spends model tokens unless something is new. Feedback waits while a builder is busy,
and an ended builder is resumed, or restarted with the PR number if it cannot be resumed.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import subprocess
import time
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import Any

from cyclecontrol import stuck
from cyclecontrol.activity import TranscriptReader, builder_transcript
from cyclecontrol.bodycheck import BodyChecker
from cyclecontrol.busy import WATCHER
from cyclecontrol.circleci import CircleCI
from cyclecontrol.comments import (
    BUILDER_KINDS,
    MARKER,
    CommentStore,
    PrFacts,
    ReviewItem,
    ci_item,
    clean_draft,
    comments_view,
    conflict_item,
    conflict_prompt,
    conflict_retry_prompt,
    feedback_text,
    is_bot_login,
    is_ready_to_merge,
    is_requeue_candidate,
    merge_label_for,
    mergeability_pending,
    merged_store_pr,
    parse_pr,
    plan_context,
    pr_state,
    queued,
    read_actions,
    read_requeue,
    resolved_thread_ids,
    stack_retarget_prompt,
    threads_after_merge,
)
from cyclecontrol.config import Settings, TeamConfig
from cyclecontrol.github import (
    GithubError,
    add_label,
    comment_on_pr,
    fetch_pr_feedback,
    find_pr_any_state,
    find_pr_by_issue,
    reply_to_review_comment,
    resolve_thread,
)
from cyclecontrol.journal import note
from cyclecontrol.locks import BuilderLockedError
from cyclecontrol.selfassess import SelfAssessor
from cyclecontrol.sessions import PR_OPEN_PHASES, Session, SessionManager, alert, notify
from cyclecontrol.statedirs import state_dirs, write_everywhere

logger = logging.getLogger(__name__)


def closed_before(state: dict[str, Any] | None, started_at: float) -> bool:
    """A PR closed unmerged before this builder started: the attempt you scrapped, not this one's end."""
    if not state or state.get("open", True) or state.get("merged") or not state.get("closedAt"):
        return False
    try:
        closed = datetime.fromisoformat(str(state["closedAt"])).timestamp()
    except ValueError:
        return False
    return closed < started_at


MAX_REVIEW_ROUNDS = 3
# A builder that was only just started is still loading: text typed into it is lost, so wait for it to settle.
READY_AFTER_SECONDS = 45
QUIET_SECONDS = 5
MAX_REDELIVERIES = 3
SILENT_SECONDS = 90
CONFLICT_RECHECK_SECONDS = 600
MAX_CONFLICT_TRIES = 3
STUCK_ACT_AFTER_SECONDS = 600
STUCK_RETRY_SECONDS = 900
MAX_STUCK_TRIES = 3
REQUEUE_RETRY_SECONDS = 300
QUEUE_POLL_SECONDS = 60
REQUEUE_SCRIPT = Path.home() / ".claude" / "spp" / "requeue.sh"
RESUME_GRACE_SECONDS = 45
RESUME_GIVE_UP_SECONDS = 600
REVIVE_RETRY_SECONDS = 60
IDLE_ROUTE_SECONDS = 900
IDLE_CHECK_SECONDS = 60
CLOSED_CHECK_SECONDS = 300
MAX_CI_NUDGES = 3
CI_NUDGE_SECONDS = 1200
STACKS_ON = re.compile(r"Stacks on `?([\w./-]+?)`?[\s.(]")
CONFLICT_COOLDOWN_SECONDS = 120
SAME_PROMPT_SECONDS = 600
BASE_SETTLE_SECONDS = 600
DISMISS_SCRIPT = Path.home() / ".claude" / "spp" / "dismiss.sh"
DISMISS_POLL_SECONDS = 60


def find_latest_pr(repo: str, branch: str) -> Any:
    found = find_pr_any_state(repo, branch)
    if found is None:
        raise GithubError(f"No PR for {branch}")
    return found


def _trim(text: Any, limit: int) -> str:
    flat = " ".join(str(text or "").split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


RECENT_MERGE_SECONDS = 24 * 3600


def _merged_epoch(stamp: str) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return 0.0


def pr_node(record: dict[str, Any] | None) -> dict[str, Any]:
    """What the overview canvas draws for one PR: its CI, approval, conflicts and open threads."""
    state = (record or {}).get("state") or {}
    return {
        "ci": state.get("ci") or "",
        "head": state.get("head") or "",
        "failing": list(state.get("failing") or []),
        "approved": bool(state.get("approved")),
        "conflicting": bool(state.get("conflicting")),
        "draft": bool(state.get("draft")),
        "unresolved": int(state.get("unresolved") or 0),
        "labels": list(state.get("labels") or []),
    }


class CommentWatcher:
    def __init__(
        self,
        settings: Settings,
        sessions: SessionManager,
        store: CommentStore,
        fetch: Callable[[str, int], dict[str, Any]] = fetch_pr_feedback,
        find_pr: Callable[[str, str], Any] = find_latest_pr,
        clock: Callable[[], float] = time.time,
        notifier: Callable[[str, str], None] = notify,
        alerter: Callable[[str, str], None] | None = None,
        labeler: Callable[[str, int, str], None] = add_label,
        runner: Callable[..., Any] = subprocess.run,
        resolver: Callable[[str], None] = resolve_thread,
        find_by_issue: Callable[[str, str], tuple[str, int] | None] = find_pr_by_issue,
        circleci: CircleCI | None = None,
        ticket_changed: Callable[[str, float], bool] | None = None,
        ticket_closed: Callable[[str], bool] | None = None,
    ) -> None:
        self.ticket_changed = ticket_changed
        self.ticket_closed = ticket_closed
        self._closed_cache: dict[str, tuple[float, bool]] = {}
        self._unblock_checked: dict[str, float] = {}
        self._circleci = circleci or CircleCI()
        self._settings = settings
        self._resolver = resolver
        self._sessions = sessions
        self._store = store
        self._fetch = fetch
        self._find_pr = find_pr
        self._find_by_issue = find_by_issue
        self.find_all_by_issue: Callable[[str, str], list[tuple[str, int]]] | None = None
        self._discovered: dict[str, float] = {}
        self._clock = clock
        self._notify = notifier
        self._add_label = labeler
        # Popups are only for what needs Elliot. A custom notifier (tests) receives them too.
        self._alert = alerter or (notifier if notifier is not notify else alert)
        self._run = runner
        self._warned: set[str] = set()
        self.last_poll: float | None = None
        self._resumed_at: dict[str, tuple[float, Session]] = {}
        self._idle_cache: dict[str, tuple[float, str, float]] = {}
        self._revive_tried_at: dict[str, float] = {}
        self.webhook_healthy: Callable[[str], bool] | None = None
        self.chief: Any = None
        self.selfassess = SelfAssessor(
            lambda: settings.teams, sessions, store, clock=clock, runner=runner
        )
        self.bodycheck = BodyChecker(
            lambda: settings.teams, sessions, store, clock=clock, runner=runner
        )

    @staticmethod
    def pr_key(team: TeamConfig, number: int) -> str:
        return f"{team.github_repo}#{number}"

    def _team_of(self, session: Session) -> TeamConfig | None:
        """The team, pointed at the repo the builder's PR is really in when that is a sibling repo."""
        team = self._settings.team_for(session.issue.team)
        repo = self._store.repos.get(session.issue.id)
        return replace(team, github_repo=repo) if team and repo else team

    @staticmethod
    def _rebuilding(session: Session) -> bool:
        """A live builder that has not handed a PR over yet. A session that has only just started has no phase
        at all, and a closed PR from the attempt you scrapped must not end it."""
        return session.pty.is_alive() and session.progress().phase not in PR_OPEN_PHASES

    def _locate(self, session: Session) -> tuple[TeamConfig, int] | None:
        team = self._team_of(session)
        if team is None:
            return None
        number = self._store.numbers.get(session.issue.id)
        rebuilding = self._rebuilding(session)
        if number is not None and (rebuilding or not session.finished):
            old = self._store.state_of(self.pr_key(team, number)) or {}
            if old.get("open") is False and not old.get("merged"):
                # The ticket was scrapped and rebuilt: its remembered PR was closed, so look for the new one.
                for table in (self._store.numbers, self._store.stacked, self._store.others):
                    table.pop(session.issue.id, None)
                self._store.repos.pop(session.issue.id, None)
                session.finished = False
                team = self._settings.team_for(session.issue.team) or team
                number = None
        if number is None:
            try:
                number = self._find_pr(team.github_repo, session.issue.branch).number
            except GithubError:
                found = self._find_elsewhere(team, session) or self._find_by_recorded_url(
                    team, session
                )
                if found is None:
                    return None
                team, number = found
            self._store.numbers[session.issue.id] = number
        return team, number

    def _find_by_recorded_url(
        self, team: TeamConfig, session: Session
    ) -> tuple[TeamConfig, int] | None:
        """A builder whose PR branches are not the ticket's own branch (a stack named slm-2593-with-1) is found by
        the PR links it recorded when it handed over."""
        if session.progress().phase not in PR_OPEN_PHASES:
            return None
        for url in session.progress().pr_url.split():
            found = re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)\b", url)
            if found is None:
                continue
            number = int(found.group(2))
            if found.group(1) != team.github_repo:
                self._store.repos[session.issue.id] = found.group(1)
                team = replace(team, github_repo=found.group(1))
            return team, number
        return None

    @staticmethod
    def _names_other_ticket(session: Session, branch: str) -> bool:
        """The branch carries another ticket's id (docs/slm-2179-notes on SLM-2230), so it is not this builder's."""
        mine = session.issue.id.lower()
        return any(t.lower() != mine for t in re.findall(r"slm-\d+", branch, re.IGNORECASE))

    def _stacked(self, session: Session, team: TeamConfig) -> list[int]:
        """The other PRs of a stack: every same-repo PR the builder printed besides the one it is tracked by."""
        primary = self._store.numbers.get(session.issue.id)
        known = list(self._store.stacked.get(session.issue.id, []))
        # Numbers stored from a wrapped link (36 for 36269) are prefixes of a real PR: drop them.
        every = [primary, *known]
        known = [
            n
            for n in known
            if not any(o is not None and o != n and str(o).startswith(str(n)) for o in every)
        ]
        known = [
            n
            for n in known
            if not self._names_other_ticket(
                session, (self._store.state_of(self.pr_key(team, n)) or {}).get("branch", "")
            )
        ]
        for url in session.pr_urls():
            found = re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", url)
            if found is None or found.group(1) != team.github_repo:
                continue
            number = int(found.group(2))
            if self._store.notified(f"foreign-pr:{team.github_repo}#{number}"):
                continue
            if number != primary and number not in known:
                known.append(number)
        if known:
            self._store.stacked[session.issue.id] = known
        else:
            self._store.stacked.pop(session.issue.id, None)
        return known

    def forget_prs(self, issue_id: str, issue: Any = None) -> None:
        """A fresh start (the ticket was scrapped and rewritten): the PRs of the old attempt are not this builder's."""
        session = self._sessions.get(issue_id)
        if session is not None and session.pty.is_alive():
            return
        team = self._settings.team_for(issue.team) if issue is not None else None
        if team is None and session is not None:
            team = self._team_of(session)
        keys = list(self._store.others.get(issue_id, []))
        if team is not None:
            repo = self._store.repos.get(issue_id) or team.github_repo
            numbers = [self._store.numbers.get(issue_id), *self._store.stacked.get(issue_id, [])]
            keys += [f"{repo}#{n}" for n in numbers if n is not None]
        for key in keys:
            self._store.drop(key)
        for table in (
            self._store.numbers,
            self._store.stacked,
            self._store.others,
            self._store.repos,
        ):
            table.pop(issue_id, None)
        self._discovered.pop(issue_id, None)
        self._store.save()

    def _discover_others(self, session: Session, team: TeamConfig) -> None:
        """PRs of the same ticket in sibling repos (street + consumer-v3 + infra), found by title, every few minutes."""
        if self.find_all_by_issue is None:
            return
        now = self._clock()
        if now - self._discovered.get(session.issue.id, 0) < 900 or session.finished:
            return
        # GitHub's search API allows about 30 calls a minute: spread the first lookups over several polls.
        if sum(1 for t in self._discovered.values() if now - t < 60) >= 4:
            return
        self._discovered[session.issue.id] = now
        try:
            found = self.find_all_by_issue(team.github_repo.split("/")[0], session.issue.id)
        except GithubError:
            return
        number = self._store.numbers.get(session.issue.id)
        own = {
            self.pr_key(team, n) for n in [number, *self._store.stacked.get(session.issue.id, [])]
        }
        others = [f"{r}#{n}" for r, n in found if f"{r}#{n}" not in own and r != team.github_repo]
        if others:
            self._store.others[session.issue.id] = sorted(set(others))
        else:
            self._store.others.pop(session.issue.id, None)

    def _other_prs(self, session: Session, team: TeamConfig) -> list[tuple[TeamConfig, int, str]]:
        out = []
        for key in self._store.others.get(session.issue.id, []):
            repo, _, n = key.rpartition("#")
            out.append((replace(team, github_repo=repo), int(n), key))
        return out

    def _known_prs(self, session: Session) -> list[tuple[TeamConfig, int, str]]:
        """Primary first, then the stacked PRs, without touching the network."""
        team = self._team_of(session)
        number = self._store.numbers.get(session.issue.id)
        if team is None or number is None:
            return []
        numbers = [number, *self._store.stacked.get(session.issue.id, [])]
        return [(team, n, self.pr_key(team, n)) for n in numbers] + self._other_prs(session, team)

    def merged_prs(self, session: Session) -> list[tuple[str, int, str]]:
        """(repo, number, base branch) of each PR of the ticket merged in the last day, as the last poll saw it.
        Older merges are left alone: their regression run is long over and a label would not be there to find."""
        found = []
        for team, number, key in self._known_prs(session):
            state = (self._store.peek(key) or {}).get("state") or {}
            merged_at = _merged_epoch(str(state.get("mergedAt") or ""))
            if state.get("merged") and time.time() - merged_at < RECENT_MERGE_SECONDS:
                found.append((team.github_repo, number, str(state.get("base") or "")))
        return found

    def own_pr_among(self, session: Session, refs: list[str]) -> str:
        """The first of `refs` (#1234 or a pull request URL) that is one of this ticket's own PRs, or "". A ticket
        does not wait on its own PR: that PR goes through the factory's checks and then to Elliot."""
        known = self._known_prs(session)
        team = self._team_of(session)
        keys = {key for _team, _number, key in known}
        for ref in refs:
            found = re.match(r"^https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)$", ref)
            if found:
                key = f"{found.group(1)}#{found.group(2)}"
            elif ref.startswith("#") and team is not None:
                key = f"{team.github_repo}{ref}"
            else:
                continue
            if key in keys:
                return ref
        return ""

    def owner_elsewhere(self, session: Session, key: str) -> str:
        """The other live builder whose own PR this is, or "". A stack's base PR belongs to the builder that opened
        it: it answers that PR's review, and the builder stacked on top must neither be sent it nor ask you about it."""
        branch = (self._store.state_of(key) or {}).get("branch", "")
        for other in self._sessions.all():
            if other.issue.id == session.issue.id or other.stopped or other.finished:
                continue
            number = self._store.numbers.get(other.issue.id)
            team = self._team_of(other)
            if team is not None and number is not None and self.pr_key(team, number) == key:
                return other.issue.id
            if branch and other.issue.branch == branch and branch != session.issue.branch:
                return other.issue.id
        return ""

    def known_pr_url(self, session: Session) -> str:
        """The PR link from what Cycle recorded, not from the terminal, which can drop letters."""
        known = self._known_prs(session)
        if not known:
            return ""
        team, number, _ = known[0]
        return f"https://github.com/{team.github_repo}/pull/{number}"

    def _find_elsewhere(self, team: TeamConfig, session: Session) -> tuple[TeamConfig, int] | None:
        try:
            found = self._find_by_issue(team.github_repo.split("/")[0], session.issue.id)
        except GithubError:
            return None
        if found is None:
            return None
        repo, number = found
        self._store.repos[session.issue.id] = repo
        return replace(team, github_repo=repo), number

    def _base_seconds(self, key: str) -> int:
        """The usual gap between reads of a PR: longer while a webhook forwarder is healthy for its repo."""
        repo = key.rpartition("#")[0]
        if self.webhook_healthy is not None and self.webhook_healthy(repo):
            return self._settings.webhook_poll_seconds
        return self._settings.comment_poll_seconds

    def poke(self, repo: str, number: int) -> list[str]:
        """Read one PR now, whatever its due time: a webhook said something changed. Returns the builders woken."""
        key = f"{repo}#{number}"
        woken: list[str] = []
        for session in list(self._sessions.all()):
            if session.stopped:
                continue
            for team, n, known_key in self._known_prs(session):
                if known_key == key and self._poll_pr(session, team, n, False):
                    woken.append(session.issue.id)
        self._store.save()
        return woken

    def owns_pr(self, repo: str, number: int) -> bool:
        key = f"{repo}#{number}"
        return any(
            known_key == key
            for session in self._sessions.all()
            if not session.stopped
            for _t, _n, known_key in self._known_prs(session)
        )

    def _due(self, key: str) -> bool:
        state = self._store.state_of(key) or {}
        seconds = (
            QUEUE_POLL_SECONDS
            if queued(state.get("labels", []))
            or "blocked" in state.get("labels", [])
            or mergeability_pending(state)
            else (
                DISMISS_POLL_SECONDS
                if state.get("approvers") and state.get("blocking")
                else self._base_seconds(key)
            )
        )
        checked = (self._store.peek(key) or {}).get("checked_at")
        return checked is None or self._clock() - checked >= seconds

    def poll(self, only_due: bool = False) -> list[str]:
        """The network step: look at every open builder PR. Returns the builders with something new."""
        woken: list[str] = []
        for session in list(self._sessions.all()):
            if session.stopped:
                continue
            located = self._locate(session)
            if located is None:
                continue
            team, number = located
            numbers = [number] + [
                n
                for n in self._stacked(session, team)
                if not self.owner_elsewhere(session, self.pr_key(team, n))
            ]
            self._discover_others(session, team)
            polled = [self._poll_pr(session, team, n, only_due) for n in numbers]
            polled += [
                self._poll_pr(session, t, n, only_due) for t, n, _ in self._other_prs(session, team)
            ]
            if any(polled):
                woken.append(session.issue.id)
        self.last_poll = self._clock()
        self._store.save()
        return woken

    def _poll_pr(self, session: Session, team: TeamConfig, number: int, only_due: bool) -> bool:
        """Read one PR and record what is new on it. True when something fresh arrived."""
        key = self.pr_key(team, number)
        stored = self._store.state_of(key) or {}
        # A closed PR is not read again, except one saved before its close time was recorded: read it once more.
        unknown_close = stored.get("merged") is False and not stored.get("closedAt")
        if (stored.get("open") is False and not unknown_close) or (only_due and not self._due(key)):
            return False
        try:
            raw = self._fetch(team.github_repo, number)
        except GithubError as error:
            if "could not resolve" in str(error).lower():
                self._drop_missing_pr(session, team, number, key)
            logger.warning("Could not read PR %s#%s", team.github_repo, number)
            return False
        facts, items = parse_pr(raw)
        owner = self._settings.github_login.lower()
        foreign = bool(owner and facts.author and facts.author.lower() != owner)
        other_ticket = self._names_other_ticket(session, facts.branch)
        if (foreign or other_ticket) and number != self._store.numbers.get(session.issue.id):
            # A link the builder printed to a teammate's PR (the base it stacks on): not part of this stack.
            self._store.set_notified(f"foreign-pr:{key}", True)
            others = self._store.stacked.get(session.issue.id, [])
            if number in others:
                others.remove(number)
                self._store.save()
            return False
        if foreign and facts.state != "OPEN":
            # Someone else's PR that is merged or closed is still a fact about the ticket: record it so the
            # ticket can finish, but say nothing to the builder about it.
            self._store.set_state(key, pr_state(raw))
            self._store.pr(key).update({"checked_at": self._clock(), "last_new": 0})
            return False
        if foreign:
            self._warn_once(
                f"foreign:{key}",
                f"{session.issue.id}: PR {key} was opened by {facts.author}, not {owner}; leaving it alone",
            )
            return False
        if facts.state != "OPEN":
            self._store.set_state(key, pr_state(raw))
            self._store.pr(key).update({"checked_at": self._clock(), "last_new": 0})
            self._store.forget_flags(key)
            self._tell_about_late_threads(session, key, raw)
            return False
        state = pr_state(raw)
        self._resolve_answered_threads(key, raw, state)
        state = pr_state(raw)
        self._store.set_state(key, state)
        self._store.pr(key)["resolved_threads"] = resolved_thread_ids(raw)
        self.selfassess.observe(session, team, number, key, raw, state)
        self.bodycheck.observe(session, team, number, key, raw, state)
        handed_over = session.progress().phase in PR_OPEN_PHASES
        repo_url = f"https://github.com/{team.github_repo}"
        conflict = conflict_item(state, repo_url, number)
        ci = None
        if handed_over and not conflict and state.get("failing"):
            reruns, rerun_note = self._rerun_infra(session, key, number, state)
            state = {**state, "ciReruns": reruns}
            self._store.set_state(key, state)
            ci = None if rerun_note is None else ci_item(state, repo_url, number, rerun_note)
        elif state.get("failing") is not None:
            previous = (
                int(stored.get("ciReruns") or 0) if stored.get("head") == state.get("head") else 0
            )
            state = {**state, "ciReruns": previous}
            self._store.set_state(key, state)
        self._store.discard_stale_ci(key, state.get("head", ""))
        items.extend([ci] if ci else [])
        fresh = self._store.record(key, items, self._clock())
        if conflict:
            self._dispatch_conflict(session, key, number, state, conflict)
        else:
            self._retarget_stack(session, key, number, state, str(raw.get("body") or ""))
        self._store.pr(key).update({"checked_at": self._clock(), "last_new": len(fresh)})
        return bool(fresh)

    def _drop_missing_pr(self, session: Session, team: TeamConfig, number: int, key: str) -> None:
        """A PR number that does not exist (a link wrapped onto the next digit) is not part of the ticket."""
        if number == self._store.numbers.get(session.issue.id):
            return
        self._store.set_notified(f"foreign-pr:{key}", True)
        others = self._store.stacked.get(session.issue.id, [])
        if number in others:
            others.remove(number)
        self._store.save()

    def _rerun_infra(
        self, session: Session, key: str, number: int, state: dict[str, Any]
    ) -> tuple[int, str | None]:
        """A red check that died getting the code or the environment is re-run, up to ci_reruns times per head,
        before any builder sees it. Returns (re-runs so far, note for the builder or None while a re-run is pending)."""
        head = state.get("head", "")
        flag = f"ci-rerun:{key}:{head}"
        done = int(self._store.notified(flag) or 0)
        if not self._settings.auto_ci_rerun or not self._circleci.enabled:
            return done, ""
        read = f"ci-read:{key}:{head}:{done}"
        if self._store.notified(read) == "code":
            return done, ""
        links = state.get("failingLinks") or {}
        failures = [self._circleci.failure(key.split("#")[0], url) for url in links.values()]
        if not failures or any(f is None or not f.infra for f in failures):
            self._store.set_notified(read, "code")
            return done, ""
        worst = failures[0]
        if done >= self._settings.ci_reruns:
            return done, (
                f"CI already re-ran {done} time{'s' if done != 1 else ''} on this head and still fails in "
                f"'{worst.step}' with: {worst.line}\nTreat it as infrastructure: re-run it once more yourself "
                "(circleci rerun_workflow from the check link, from failed). If it fails again, record it "
                "needs_you with that line and the step name."
            )
        workflows = {f.workflow_id for f in failures if f}
        if not all(self._circleci.rerun_from_failed(wf) for wf in workflows):
            return done, ""
        self._store.set_notified(flag, done + 1)
        note(
            f"{session.issue.id} CI re-run {done + 1} of {self._settings.ci_reruns} on PR #{number}",
            f"{worst.job} failed in '{worst.step}': {worst.line}",
        )
        return done + 1, None

    def _tell_about_late_threads(self, session: Session, key: str, raw: dict[str, Any]) -> None:
        """Review threads opened after the merge reach nobody: say so once, with the links."""
        late = threads_after_merge(raw)
        flag = f"late-threads:{key}"
        if not late or self._store.notified(flag):
            return
        self._store.set_notified(flag, True)
        self._notify(
            f"{session.issue.id} got {len(late)} review thread{'s' if len(late) != 1 else ''} after merging",
            late[0],
        )

    def _dispatch_conflict(
        self, session: Session, key: str, number: int, state: dict[str, Any], item: ReviewItem
    ) -> bool:
        """A conflict goes straight to the builder, once per head sha. Nothing waits for you."""
        self._store.record(key, [item], self._clock())
        self._store.mark_seen(key, [item.key])
        if session.stopped:
            return False
        flag = f"conflict-sent:{key}:{state.get('head', '')}"
        if self._store.notified(flag):
            return False
        last = self._store.notified(f"conflict-last:{key}")
        if last and self._clock() - float(last) < CONFLICT_COOLDOWN_SECONDS:
            return False
        if self._base_moving(session, key, state):
            return False
        try:
            if not self._wake_conflict(
                session, key, conflict_prompt(number, state.get("base") or "")
            ):
                return False
        except Exception:
            logger.exception("Could not hand the conflict on %s to the builder", key)
            return False
        self._store.set_notified(flag, self._clock())
        self._store.set_notified(f"conflict-last:{key}", self._clock())
        if session.attention:
            self._sessions.clear_attention(session.issue.id)
        logger.info("Conflict on %s handed to %s", key, session.issue.id)
        note(
            f"{session.issue.id} has a merge conflict on PR #{number}",
            "Handed to the builder to resolve.",
        )
        return True

    def _retarget_stack(
        self, session: Session, key: str, number: int, state: dict[str, Any], body: str = ""
    ) -> None:
        """A stacked PR whose base branch merged is retargeted by GitHub to the main base. Its branch still holds the
        old slice's commits, so the builder is told once, per PR, to rebase them away."""
        base = state.get("base", "")
        first_flag = f"first-base:{key}"
        first = self._store.notified(first_flag)
        stacked_on = STACKS_ON.search(body)
        if stacked_on and (not first or first in stuck.DEFAULT_BASES):
            first = stacked_on.group(1)
            self._store.set_notified(first_flag, first)
            self._store.save()
        elif not first:
            if base:
                self._store.set_notified(first_flag, base)
                self._store.save()
            return
        if first in stuck.DEFAULT_BASES or base not in stuck.DEFAULT_BASES or first == base:
            return
        flag = f"stack-retarget-sent:{key}"
        if self._store.notified(flag) or session.stopped:
            return
        try:
            self._sessions.wake(session.issue.id, stack_retarget_prompt(number, str(first), base))
        except BuilderLockedError as failure:
            logger.warning("%s: retarget note not sent yet: %s", session.issue.id, failure)
            return
        self._store.set_notified(flag, self._clock())
        self._store.save()
        note(
            f"{session.issue.id}: PR #{number} was retargeted to {base}",
            "Handed to the builder to rebase off the merged slice.",
        )

    def _wake_conflict(self, session: Session, key: str, prompt: str) -> bool:
        """Send a conflict prompt unless this exact text went to this PR's builder in the last ten minutes."""
        flag = f"conflict-prompt:{key}"
        digest = hashlib.sha1(prompt.encode()).hexdigest()
        previous = self._store.notified(flag)
        if (
            previous
            and previous[0] == digest
            and self._clock() - float(previous[1]) < SAME_PROMPT_SECONDS
        ):
            return False
        self._sessions.wake(session.issue.id, prompt)
        self._store.set_notified(flag, [digest, self._clock()])
        return True

    def _base_moving(self, session: Session, key: str, state: dict[str, Any]) -> bool:
        """A stacked PR's base got a new head in the last BASE_SETTLE_SECONDS: a conflict now may vanish once the
        base settles, so the builder is not sent after it yet."""
        team = self._team_of(session)
        if team is None:
            return False
        _owner, _number, base_key = self._base_of(team, state)
        if not base_key:
            return False
        head = (self._store.state_of(base_key) or {}).get("head", "")
        flag = f"base-head:{key}"
        seen = self._store.notified(flag)
        if not seen or seen[0] != head:
            self._store.set_notified(flag, [head, self._clock()])
            return bool(seen)
        return self._clock() - float(seen[1]) < BASE_SETTLE_SECONDS

    def _answer_old_conflicts(self) -> None:
        """A conflict the builder raised as needs-you under the old rules is dispatched to it instead."""
        for session in list(self._sessions.all()):
            team = self._team_of(session)
            number = self._store.numbers.get(session.issue.id)
            if session.stopped or team is None or number is None:
                continue
            key = self.pr_key(team, number)
            store_pr = self._store.peek(key)
            if not store_pr:
                continue
            state = self._store.state_of(key) or {}
            head = state.get("head", "")
            flag = f"conflict-sent:{key}:{head}"
            actions = read_actions(state_dirs(session))
            for item_key, item in list(store_pr["items"].items()):
                if item.get("kind") != "conflict" or store_pr["resolutions"].get(item_key):
                    continue
                if actions.get(item_key, {}).get("action") != "needs_you":
                    continue
                if self._store.notified(flag):
                    continue
                if state.get("conflicting") and item_key == f"conflict:{head[:8]}":
                    self._dispatch_conflict(
                        session,
                        key,
                        number,
                        state,
                        ReviewItem(
                            **{
                                k: v
                                for k, v in item.items()
                                if k in ReviewItem.__dataclass_fields__
                            }
                        ),
                    )
                    note = "handed to the builder to resolve itself"
                else:
                    note = "no longer conflicting"
                self._store.resolve(key, item_key, "answered", note)
                self._store.save()

    def _resolve_answered_threads(
        self, key: str, raw: dict[str, Any], state: dict[str, Any]
    ) -> None:
        """Safety net: a thread whose last word is the builder's reply is finished, so resolve it.

        An open thread blocks the merge queue. Skipped: a thread opened by someone who has requested
        changes (they should see the reply first) and one Elliot chose to answer without resolving.
        """
        if not self._settings.auto_resolve or not state.get("open"):
            return
        blocking = set(state.get("blocking", []))
        kept_open = {
            item.get("thread_id")
            for item_key, item in (self._store.peek(key) or {}).get("items", {}).items()
            if ((self._store.peek(key) or {}).get("resolutions", {}).get(item_key) or {}).get(
                "state"
            )
            == "posted"
            and not ((self._store.peek(key) or {}).get("resolutions", {}).get(item_key) or {}).get(
                "resolved"
            )
        }
        for thread in raw["reviewThreads"]["nodes"]:
            comments = thread["comments"]["nodes"]
            if thread["isResolved"] or not comments or MARKER not in comments[-1]["body"]:
                continue
            if (comments[0].get("author") or {}).get("login", "") in blocking or thread[
                "id"
            ] in kept_open:
                continue
            try:
                self._resolver(thread["id"])
            except GithubError:
                logger.warning("Could not resolve thread %s on %s", thread["id"], key)
                continue
            thread["isResolved"] = True

    def tick(self) -> list[str]:
        """The local step, cheap enough to run every couple of seconds: finish, resume, deliver, fall back."""
        self._after_resume()
        self._answer_old_conflicts()
        delivered: list[str] = []
        for session in list(self._sessions.all()):
            if session.stopped:
                continue
            known = self._known_prs(session)
            if not known:
                continue
            states = [
                s
                for s in (self._store.state_of(k) for _, _, k in known)
                if not closed_before(s, session.started_at)
            ]
            rebuilding = self._rebuilding(session)
            rebuilding = rebuilding and not any(s and s.get("merged") for s in states)
            if states and not rebuilding and all(s and not s.get("open", True) for s in states):
                if not session.finished:
                    note(
                        f"{session.issue.id} is done",
                        "Every PR is merged or closed; the builder is ended.",
                    )
                self._sessions.finish(session.issue.id)
                continue
            if session.finished:
                continue
            actions = read_actions(state_dirs(session))
            for _t, _n, known_key in known:
                if self._store.drop_settled(known_key, actions):
                    self._store.save()
            waiting = [
                (t, n, k)
                for t, n, k in known
                if self._store.pending_items(k) and not self.owner_elsewhere(session, k)
            ]
            if not waiting:
                continue
            team, number, key = waiting[0]
            if not session.pty.is_alive():
                self._revive(session, team, number)
            elif (
                (
                    session.health(self._settings.waiting_after_seconds) == "waiting"
                    or self._silent_too_long(session)
                )
                and not session.attention
                and self._ready_for_input(session)
            ):
                if self._rounds_exhausted(session, key, number):
                    continue
                self._deliver(session, team, number, key)
                delivered.append(session.issue.id)
        self._retry_unacted()
        self._retry_conflicts()
        self._unstick()
        self._try_requeue()
        self._auto_dismiss()
        self._nudge_dismiss()
        self._announce()
        self._route_to_chief()
        self._route_blocked()
        self._nudge_red_ci()
        self._finish_closed_idlers()
        self._wake_unblocked()
        self._route_idle()
        return delivered

    def _routing(self, session: Session, known: list[tuple[Any, int, str]]) -> dict[str, str]:
        """Where each needs_you comment is: with the chief, or awaiting you."""
        if self.chief is None:
            return {}
        out: dict[str, str] = {}
        for _t, _n, k in known:
            record = self._store.peek(k) or {}
            for item_key in record.get("items", {}):
                qid = self.chief.comment_question_id(session.issue.id, k, item_key)
                if self.chief.comment_route(qid) is not None:
                    out[item_key] = self.chief.comment_status(qid)
        return out

    def _blocked_note(self, session: Session) -> str:
        """The "needs you" note of a builder that handed over with no PR of its own: it is blocked on a decision,
        not waiting for review. A link it printed to someone else's PR does not make that PR its own."""
        progress = session.progress()
        note = " ".join(progress.note.split())
        if progress.phase != "human" or not note.lower().startswith("needs you"):
            return ""
        return "" if self._known_prs(session) else note

    def _idle_say(self, session: Session) -> tuple[str, float]:
        """The builder's last message and when its conversation last moved, for a builder that has gone quiet
        with no PR of its own. Empty when it is not in that state."""
        if (
            self.chief is None
            or not self._settings.factory
            or session.stopped
            or session.finished
            or session.stage_live
            or self._known_prs(session)
            or session.progress().phase == "human"
            or session.issue.id in self._sessions.queued_ids()
        ):
            return "", 0.0
        if session.pty.is_alive() and (
            session.health(self._settings.waiting_after_seconds) != "waiting"
        ):
            return "", 0.0
        return self._last_say(session)

    def _stall_say(self, session: Session) -> tuple[str, bool]:
        """What a stalled builder said last and whether it has a PR: one that went quiet with no PR of its own, or
        one with a PR that stopped before handing over. Empty when it is neither."""
        say = self._idle_say(session)[0]
        if say:
            return say, False
        return self._quiet_say(session), True

    def _quiet_say(self, session: Session) -> str:
        """What a builder with a PR said last when it has stopped mid-task: asleep or waiting, not handed over and not
        waiting on CI. The card shows it, so a stopped builder is never just "waiting for the builder"."""
        if (
            session.stopped
            or session.finished
            or session.stage_live
            or not self._known_prs(session)
            or session.progress().phase in ("human", "ci")
        ):
            return ""
        if session.pty.is_alive() and (
            session.health(self._settings.waiting_after_seconds) != "waiting"
        ):
            return ""
        return self._last_say(session)[0]

    def _last_say(self, session: Session) -> tuple[str, float]:
        now = self._clock()
        cached = self._idle_cache.get(session.issue.id)
        if cached and now - cached[0] < IDLE_CHECK_SECONDS:
            return cached[1], cached[2]
        path = builder_transcript(session.worktree, session.transcript_home)
        if path is None:
            self._idle_cache[session.issue.id] = (now, "", 0.0)
            return "", 0.0
        moved = path.stat().st_mtime
        last = ""
        if now - moved >= IDLE_ROUTE_SECONDS:
            reader = TranscriptReader(path)
            reader.refresh()
            for entry in reader.entries:
                if entry.get("kind") == "say":
                    last = str(entry.get("text") or last)
        self._idle_cache[session.issue.id] = (now, last, moved)
        return last, moved

    def _idle_key(self, say: str) -> str:
        return f"idle:{hashlib.sha1(say.encode()).hexdigest()[:8]}"

    def _blocked_route(self, session: Session) -> str:
        """Where a blocked builder's question stands: "chief" while the chief of staff is on it, "settled" once the
        chief answered it, "you" when it was escalated to Elliot, "" when it is not routed."""
        if self.chief is None:
            return ""
        note = self._blocked_note(session)
        if note:
            item_key = f"blocked:{hashlib.sha1(note.encode()).hexdigest()[:8]}"
            pr = "blocked"
        else:
            say, _ = self._stall_say(session)
            if not say:
                return ""
            item_key = self._idle_key(say)
            pr = "idle"
        qid = self.chief.comment_question_id(session.issue.id, pr, item_key)
        route = self.chief.comment_route(qid)
        if route is None:
            return ""
        if route.get("closed"):
            return "settled"
        return self.chief.comment_status(qid)

    def _route_blocked(self) -> None:
        """A builder blocked on a decision with no PR becomes one question for the chief of staff, which tries
        first; the question closes when the builder moves on or a PR of its own is tracked."""
        if self.chief is None or not self._settings.factory:
            return
        open_routes = self.chief.open_comment_routes()
        for session in list(self._sessions.all()):
            if session.stopped or session.finished:
                continue
            note = self._blocked_note(session)
            item_key = f"blocked:{hashlib.sha1(note.encode()).hexdigest()[:8]}" if note else ""
            for qid, route in open_routes.items():
                item = str(route.get("item", ""))
                if (
                    route.get("issue") == session.issue.id
                    and route.get("pr") == "blocked"
                    and item.startswith("blocked:")
                    and item != item_key
                ):
                    self.chief.close_comment(qid, "the builder is no longer blocked")
            if not note:
                continue
            text = (
                f"[blocked {item_key}] {session.issue.id} has no PR of its own and is blocked on a decision: {note}\n"
                f"Settle it from decisions.md and rules.md with answer.sh (the answer wakes the builder), or take "
                f"it to Elliot with elliot.sh, with your recommendation."
            )
            self.chief.route_comment(
                session.issue.id,
                "blocked",
                item_key,
                text,
                str(session.checkout),
                {"item": item_key, "pr": "blocked"},
            )

    def _nudge_red_ci(self) -> None:
        """CI is still red on a head whose failure was recorded as "needs you" by someone other than the builder
        (a reviewer stage cannot push), so normal delivery treats it as handled. It goes back to the builder."""
        for session in list(self._sessions.all()):
            if session.stopped or session.finished or session.stage_live:
                continue
            for _team, number, key in self._known_prs(session):
                if self.owner_elsewhere(session, key):
                    continue
                state = self._store.state_of(key) or {}
                head = str(state.get("head") or "")[:8]
                if not state.get("open") or state.get("ci") != "FAILURE" or not head:
                    continue
                action = read_actions(state_dirs(session)).get(f"ci:{head}", {}).get("action")
                if action != "needs_you":
                    continue
                tries_flag, last_flag = f"ci-nudge:{key}:{head}", f"ci-nudge-last:{key}:{head}"
                tries = int(self._store.notified(tries_flag) or 0)
                now = self._clock()
                if tries >= MAX_CI_NUDGES or now - float(self._store.notified(last_flag) or 0) < (
                    CI_NUDGE_SECONDS
                ):
                    continue
                if session.pty.is_alive() and not (
                    session.health(self._settings.waiting_after_seconds) == "waiting"
                    and self._ready_for_input(session)
                ):
                    continue
                failing = ", ".join(state.get("failing") or []) or "a check"
                prompt = (
                    f"CI is still red on your PR #{number} ({failing}, head {head}). It was handed to a stage "
                    f"that cannot push, so it is yours. Read the failing job's log (gh pr checks, or the "
                    f"circleci MCP), fix it on your branch, run the fast gates, push with --force-with-lease, "
                    f'then record it with ~/.claude/spp/comment.sh ci:{head} fixed "<what broke and the fix>". '
                    f"Once CI is green remove the blocked label, and if the PR is approved run "
                    f"~/.claude/spp/requeue.sh. Never write code comments."
                )
                try:
                    outcome = self._sessions.wake(session.issue.id, prompt)
                except BuilderLockedError as failure:
                    logger.warning("%s: CI nudge not sent yet: %s", session.issue.id, failure)
                    continue
                self._store.set_notified(tries_flag, tries + 1)
                self._store.set_notified(last_flag, now)
                self._store.save()
                logger.warning(
                    "%s: red CI on %s was parked as needs_you; nudged the builder (%d of %d): %s",
                    session.issue.id,
                    key,
                    tries + 1,
                    MAX_CI_NUDGES,
                    outcome,
                )
                if tries + 1 >= MAX_CI_NUDGES:
                    self._notify(
                        f"{session.issue.id} needs you: red CI the builder is not fixing",
                        f"PR #{number} is still failing {failing} after {MAX_CI_NUDGES} nudges.",
                    )

    def _closed_in_linear(self, issue_id: str) -> bool:
        """Whether Linear shows the ticket Done or Canceled, asked at most once every few minutes."""
        check = getattr(self, "ticket_closed", None)
        if check is None:
            return False
        cache = self.__dict__.setdefault("_closed_cache", {})
        now = self._clock()
        cached = cache.get(issue_id)
        if cached and now - cached[0] < CLOSED_CHECK_SECONDS:
            return cached[1]
        closed = bool(check(issue_id))
        cache[issue_id] = (now, closed)
        return closed

    def _nothing_to_lose(self, session: Session) -> bool:
        """The checkout has no uncommitted changes and no commits that exist on no remote branch."""
        cwd = str(session.checkout)
        try:
            dirty = self._run(
                ["git", "-C", cwd, "status", "--porcelain"],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
            local = self._run(
                ["git", "-C", cwd, "rev-list", "--count", "HEAD", "--not", "--remotes"],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return (
            dirty.returncode == 0
            and not dirty.stdout.strip()
            and local.returncode == 0
            and local.stdout.strip() == "0"
        )

    def _finish_closed_idlers(self) -> None:
        """A builder with no PR of its own that has gone quiet on a ticket Linear shows Done or Canceled, with
        nothing uncommitted or unpushed, has nothing left to do: finish it rather than route its goodbye to the
        chief of staff, whose acknowledgement would only make it answer again."""
        if self.chief is None or not self._settings.factory:
            return
        for session in list(self._sessions.all()):
            if session.stopped or session.finished:
                continue
            say, _moved = self._idle_say(session)
            if not say or not self._closed_in_linear(session.issue.id):
                continue
            if not self._nothing_to_lose(session):
                self._warn_once(
                    f"closed-dirty:{session.issue.id}",
                    f"{session.issue.id} is closed in Linear but its checkout has unpushed work; leaving it",
                )
                continue
            for qid, route in self.chief.open_comment_routes().items():
                if route.get("issue") == session.issue.id and route.get("pr") == "idle":
                    self.chief.close_comment(qid, "the ticket is closed in Linear")
            note(
                f"{session.issue.id} is done",
                "The ticket is closed in Linear and the builder has nothing left to do; the builder is ended.",
            )
            self._sessions.finish(session.issue.id)

    def _wake_unblocked(self) -> None:
        """A builder that stopped because a PR had not merged is woken once that PR has merged."""
        for session in list(self._sessions.all()):
            if session.stopped or session.finished or session.pty.is_alive():
                continue
            if self._known_prs(session):
                continue
            note_text = " ".join(session.progress().note.split())
            if "blocked" not in note_text.lower():
                continue
            team = self._team_of(session)
            if team is None:
                continue
            checked = self.__dict__.setdefault("_unblock_checked", {})
            for number in dict.fromkeys(
                int(n) for n in re.findall(r"(?:PR\s*#?|pull/|#)(\d{2,6})\b", note_text)
            ):
                flag = f"unblocked:{session.issue.id}:{number}"
                if self._store.notified(flag) or self._clock() - checked.get(flag, 0) < 300:
                    continue
                checked[flag] = self._clock()
                if self._pr_state_name(team.github_repo, number) != "MERGED":
                    continue
                try:
                    self._sessions.wake(
                        session.issue.id,
                        f"PR #{number} has merged, so what you were waiting on is on develop. Carry on with "
                        f"{session.issue.id}: fetch origin, rebase onto origin/develop and continue.",
                    )
                except BuilderLockedError as failure:
                    logger.warning("%s: unblock wake not sent yet: %s", session.issue.id, failure)
                    checked.pop(flag, None)
                    continue
                self._store.set_notified(flag, True)
                self._store.save()
                note(
                    f"{session.issue.id} woken",
                    f"PR #{number} it was blocked on has merged.",
                )

    def _pr_state_name(self, repo: str, number: int) -> str:
        try:
            result = self._run(
                ["gh", "pr", "view", str(number), "-R", repo, "--json", "state", "--jq", ".state"],
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return ""
        return result.stdout.strip() if result.returncode == 0 else ""

    def _route_idle(self) -> None:
        """A builder that has gone quiet mid-task and not marked blocked, with no PR of its own or with a PR it has
        not handed over, usually stopped to ask a question in plain chat or just stopped. The chief of staff gets its
        last message: it answers from the rules, takes it to Elliot, or tells the builder to carry on."""
        if self.chief is None or not self._settings.factory:
            return
        open_routes = self.chief.open_comment_routes()
        for session in list(self._sessions.all()):
            if session.stopped or session.finished:
                continue
            say, has_pr = self._stall_say(session)
            item_key = self._idle_key(say) if say else ""
            for qid, route in open_routes.items():
                if (
                    route.get("issue") == session.issue.id
                    and route.get("pr") == "idle"
                    and route.get("item") != item_key
                ):
                    self.chief.close_comment(qid, "the builder moved on")
            if not say:
                continue
            phase = session.progress().phase
            where = (
                "with a PR open that it has not handed over"
                if has_pr
                else "with no PR of its own, and has not marked itself blocked"
            )
            text = (
                f"[idle {item_key}] {session.issue.id} has gone quiet in phase {phase or 'unknown'} {where}. "
                f"Its last message:\n\n{_trim(say, 1500)}\n\n"
                f"If it is waiting on a decision, settle it from decisions.md and rules.md with answer.sh (the "
                f"answer wakes the builder), or take it to Elliot with elliot.sh and your recommendation. If it "
                f'only stopped, answer.sh "carry on" to wake it.'
            )
            self.chief.route_comment(
                session.issue.id,
                "idle",
                item_key,
                text,
                str(session.checkout),
                {"item": item_key, "pr": "idle"},
            )

    def _route_to_chief(self) -> None:
        """Every needs_you review comment becomes one question for the chief of staff, which tries first. A
        comment settled any other way (posted, dismissed, resolved on GitHub) closes its question."""
        if self.chief is None or not self._settings.factory:
            return
        open_routes = self.chief.open_comment_routes()
        for session in list(self._sessions.all()):
            if session.stopped or session.finished:
                continue
            actions = read_actions(state_dirs(session))
            for _t, number, k in self._known_prs(session):
                if self.owner_elsewhere(session, k):
                    continue
                record = self._store.peek(k)
                view = comments_view(record, actions, None)
                needing = {
                    r["key"]: r
                    for r in view["items"]
                    if r["state"] == "needs_you"
                    and r["kind"] not in BUILDER_KINDS
                    and not r["githubResolved"]
                }
                for item_key, row in needing.items():
                    where = f" ({row['path']}:{row['line']})" if row.get("path") else ""
                    text = (
                        f"[review-comment {item_key}] {session.issue.id} PR #{number}: "
                        f"{row.get('url') or k}\n"
                        f"Reviewer @{row['author']}{where} wrote: {_trim(row['body'], 600)}\n"
                        f"The builder's drafted reply: {_trim(row['reply'], 800) or 'none'}\n"
                        f"Settle it from decisions.md and rules.md with answer.sh (the answer goes to the builder "
                        f"to post or act on), or take it to Elliot with elliot.sh and your recommendation."
                    )
                    self.chief.route_comment(
                        session.issue.id,
                        k,
                        item_key,
                        text,
                        str(session.checkout),
                        {"item": item_key, "pr": number},
                    )
                for qid, route in open_routes.items():
                    if (
                        route.get("issue") == session.issue.id
                        and route.get("pr") == k
                        and route.get("item") not in needing
                    ):
                        self.chief.close_comment(qid, "settled in the Comments tab")

    def chief_answered(self, route: dict[str, Any], text: str) -> None:
        """The chief or Elliot answered a routed comment: it leaves the human queue."""
        key = str(route.get("pr", ""))
        item_key = str(route.get("item", ""))
        if not (self._store.peek(key) or {}).get("items", {}).get(item_key):
            return
        self._store.mark_seen(key, [item_key])
        self._store.resolve(key, item_key, "answered", text)
        self._store.save()

    def _silent_too_long(self, session: Session) -> bool:
        """The terminal has printed nothing for a while and nothing heavy runs under it: it is idle, whatever the phase
        file says (a builder compacting or one whose phase was never set reads as busy for hours)."""
        return (
            session.pty.is_alive()
            and self._clock() - session.pty.last_output >= SILENT_SECONDS
            and not WATCHER.running(getattr(session.pty, "pid", 0))
        )

    def _ready_for_input(self, session: Session) -> bool:
        """A builder that has settled and is quiet: started a while ago and not printing right now."""
        now = self._clock()
        return (
            now - session.started_at >= READY_AFTER_SECONDS
            and now - session.pty.last_output >= QUIET_SECONDS
        )

    def _retry_unacted(self) -> None:
        """Feedback the builder was sent but never acted on goes back out, a few times, then it is yours to look at.
        A sleeping builder gets the feedback put back as pending, which wakes it."""
        self._reset_gave_up_once()
        for session in list(self._sessions.all()):
            if session.stopped or session.finished or session.attention:
                continue
            for _team, number, key in self._known_prs(session):
                if self.owner_elsewhere(session, key):
                    continue
                if (self._store.state_of(key) or {}).get("open") is False:
                    continue
                actions = read_actions(state_dirs(session))
                stale = self._store.unacted(key, actions, self._clock())
                outstanding = self._store.unacted(key, actions, self._clock(), older_than=-1)
                count_flag, told_flag = f"redeliveries:{key}", f"unacted-told:{key}"
                if not stale:
                    if not outstanding and self._store.notified(count_flag):
                        self._store.flags.pop(count_flag, None)
                        self._store.flags.pop(told_flag, None)
                    continue
                count = int(self._store.notified(count_flag) or 0)
                if count >= MAX_REDELIVERIES:
                    if not self._store.notified(told_flag):
                        self._store.set_notified(told_flag, True)
                        self._store.save()
                        self._notify(
                            f"{session.issue.id} needs you: it is not acting on review comments",
                            f"PR #{number}: {len(stale)} comment{'s' if len(stale) != 1 else ''} sent "
                            f"{count + 1} times with no reply. Open the terminal and tell it yourself.",
                        )
                    continue
                if session.pty.is_alive() and not (
                    session.health(self._settings.waiting_after_seconds) == "waiting"
                    and self._ready_for_input(session)
                ):
                    continue
                self._store.requeue(key, stale)
                self._store.set_notified(count_flag, count + 1)
                self._store.save()
                logger.warning(
                    "%s did not act on %d review comment(s) on %s; sending them again (%d of %d)",
                    session.issue.id,
                    len(stale),
                    key,
                    count + 1,
                    MAX_REDELIVERIES,
                )

    def _reset_gave_up_once(self) -> None:
        """Builders that were marked as ignoring feedback while their replies sat in a checkout Cycle was not reading
        get a fresh set of attempts, once."""
        if self._store.notified("gave-up-reset-state-dirs"):
            return
        for flag in [
            f for f in self._store.flags if f.startswith(("redeliveries:", "unacted-told:"))
        ]:
            self._store.flags.pop(flag, None)
        self._store.set_notified("gave-up-reset-state-dirs", True)
        self._store.save()

    def _retry_conflicts(self) -> None:
        """A conflict the builder called fixed but GitHub still reports goes back to it, with the checks to run."""
        for session in list(self._sessions.all()):
            if session.stopped or session.finished:
                continue
            for _team, number, key in self._known_prs(session):
                if self.owner_elsewhere(session, key):
                    continue
                state = self._store.state_of(key) or {}
                tries_flag, gave_up_flag = f"conflict-tries:{key}", f"conflict-gaveup:{key}"
                if not state.get("open") or not state.get("conflicting"):
                    self._store.flags.pop(tries_flag, None)
                    self._store.flags.pop(gave_up_flag, None)
                    continue
                head = state.get("head", "")
                last = float(self._store.notified(f"conflict-last:{key}") or 0)
                if not last or self._clock() - last < CONFLICT_RECHECK_SECONDS:
                    continue
                if not self._store.notified(f"conflict-sent:{key}:{head}"):
                    continue  # a new head: the first dispatch handles it
                tries = int(self._store.notified(tries_flag) or 0)
                if tries >= MAX_CONFLICT_TRIES:
                    if not self._store.notified(gave_up_flag):
                        self._store.set_notified(gave_up_flag, True)
                        self._store.save()
                        self._notify(
                            f"{session.issue.id} needs you: its merge conflict is not getting fixed",
                            f"PR #{number} is still conflicting with {state.get('base', 'its base')} after "
                            f"{tries + 1} attempts. Open the terminal and tell it yourself.",
                        )
                    continue
                if session.pty.is_alive() and not (
                    session.health(self._settings.waiting_after_seconds) == "waiting"
                    and self._ready_for_input(session)
                ):
                    continue
                if self._base_moving(session, key, state):
                    continue
                try:
                    if not self._wake_conflict(
                        session,
                        key,
                        conflict_retry_prompt(
                            number,
                            state.get("base") or "the base branch",
                            head,
                            tries + 2,
                            MAX_CONFLICT_TRIES + 1,
                        ),
                    ):
                        continue
                except Exception:
                    logger.exception("Could not re-send the conflict on %s", key)
                    continue
                self._store.set_notified(tries_flag, tries + 1)
                self._store.set_notified(f"conflict-last:{key}", self._clock())
                self._store.save()
                logger.warning(
                    "%s still conflicts on %s after the builder's fix; sent it again (%d of %d)",
                    session.issue.id,
                    key,
                    tries + 2,
                    MAX_CONFLICT_TRIES + 1,
                )

    def _base_of(
        self, team: TeamConfig, state: dict[str, Any]
    ) -> tuple[Session | None, int | None, str]:
        """The builder that owns the PR this one is stacked on, its PR number and key, from the base branch name."""
        base = state.get("base", "")
        if not base or base in stuck.DEFAULT_BASES:
            return None, None, ""
        for other in self._sessions.all():
            if other.issue.branch == base and not other.stopped:
                number = self._store.numbers.get(other.issue.id)
                if number is not None:
                    return other, number, self.pr_key(team, number)
        return None, None, ""

    def diagnosis(self, session: Session, team: TeamConfig, key: str) -> stuck.Stuck | None:
        state = self._store.state_of(key)
        _owner, _n, base_key = self._base_of(team, state or {})
        base_state = self._store.state_of(base_key) if base_key else None
        if base_state is None and state and state.get("base") not in stuck.DEFAULT_BASES:
            base_state = None
        number = key.rpartition("#")[2]
        return stuck.diagnose(
            state,
            read_requeue(state_dirs(session)),
            base_state,
            base_has_builder=bool(_owner),
            auto_migrations=self._migrations_approvable(session, team, int(number), state or {}),
        )

    @staticmethod
    def _you_approved(session: Session, team: TeamConfig, number: int) -> bool:
        """You approved it in Cycle, or posted it in the channel: either way you have looked at the PR."""
        url = f"https://github.com/{team.github_repo}/pull/{number}"
        return bool(
            session.approved
            or session.slack_link
            or url in session.slack_links
            or url in session.labelled
        )

    def _migrations_approvable(
        self, session: Session, team: TeamConfig, number: int, state: dict[str, Any]
    ) -> bool:
        """Street only, and only a PR that really has migrations: your approval covers the migration check too."""
        labels = state.get("labels", [])
        return bool(
            team.github_repo.endswith("/street")
            and stuck.MIGRATION_LABEL in labels
            and stuck.MIGRATIONS_LABEL not in labels
            and self._you_approved(session, team, number)
        )

    def _route_stuck(
        self, session: Session, number: int, key: str, reason: str, found: stuck.Stuck | None
    ) -> None:
        """A PR only Elliot can move goes to the chief of staff as one question, once per reason, and a route whose
        reason no longer holds is closed, so the Waiting for you list and the Chief count stay true."""
        if self.chief is None or not self._settings.factory:
            return
        item_key = ""
        if found is not None and found.who == stuck.YOU:
            digest = hashlib.sha1(found.reason.encode()).hexdigest()[:8]
            item_key = f"stuck:{digest}"
        for qid, route in self.chief.open_comment_routes().items():
            item = str(route.get("item", ""))
            if (
                route.get("issue") == session.issue.id
                and route.get("pr") == key
                and item.startswith("stuck:")
                and item != item_key
            ):
                self.chief.close_comment(qid, "no longer stuck on Elliot")
        if not item_key:
            return
        text = (
            f"[stuck {item_key}] {session.issue.id} PR #{number} ({key}) is approved but not merging, and only "
            f"Elliot can move it: {reason}\n"
            f"Settle it from decisions.md and rules.md if one already covers it; otherwise take it to Elliot "
            f"with elliot.sh, naming the exact action he has to take and your recommendation."
        )
        self.chief.route_comment(
            session.issue.id,
            key,
            item_key,
            text,
            str(session.checkout),
            {"item": item_key, "pr": number},
        )

    def _unstick(self) -> None:
        """An approved PR that is not merging: name why, and send the fix to whoever can do it."""
        for session in list(self._sessions.all()):
            if session.stopped or session.finished:
                continue
            for team, number, key in self._known_prs(session):
                if self.owner_elsewhere(session, key):
                    continue
                found = self.diagnosis(session, team, key)
                if found is not None and found.action == "approve-migrations":
                    self._approve_migrations(session, team, number, key)
                    continue
                if found is None or found.who != stuck.YOU:
                    self._route_stuck(session, number, key, "", None)
                since_flag = f"stuck-since:{key}"
                if found is None:
                    for flag in (
                        since_flag,
                        f"stuck-tries:{key}",
                        f"stuck-last:{key}",
                        f"stuck-told:{key}",
                    ):
                        self._store.flags.pop(flag, None)
                    continue
                now = self._clock()
                since = float(self._store.notified(since_flag) or 0)
                if not since:
                    self._store.set_notified(since_flag, now)
                    self._store.save()
                    continue
                if found.who == stuck.WAIT or now - since < STUCK_ACT_AFTER_SECONDS:
                    continue
                if found.who == stuck.YOU or not found.action:
                    if found.who == stuck.YOU:
                        self._route_stuck(session, number, key, found.reason, found)
                    if found.who == stuck.YOU and not self._store.notified(f"stuck-told:{key}"):
                        self._store.set_notified(f"stuck-told:{key}", True)
                        self._store.save()
                        self._notify(
                            f"{session.issue.id} needs you: approved but not merging",
                            f"PR #{number}: {found.reason}",
                        )
                    continue
                tries = int(self._store.notified(f"stuck-tries:{key}") or 0)
                if (
                    now - float(self._store.notified(f"stuck-last:{key}") or 0)
                    < STUCK_RETRY_SECONDS
                ):
                    continue
                if tries >= MAX_STUCK_TRIES:
                    if not self._store.notified(f"stuck-told:{key}"):
                        self._store.set_notified(f"stuck-told:{key}", True)
                        self._store.save()
                        self._notify(
                            f"{session.issue.id} needs you: approved but still not merging",
                            f"PR #{number}: {found.reason}. Tried {tries} times.",
                        )
                    continue
                state = self._store.state_of(key) or {}
                if found.action == "rebase-base":
                    target, base_number, _ = self._base_of(team, state)
                    if target is None or base_number is None:
                        continue
                    prompt = stuck.rebase_base_prompt(base_number, number, session.issue.id)
                else:
                    if self._base_already_in(session, state):
                        if not self._store.notified(f"stuck-told:{key}"):
                            self._store.set_notified(f"stuck-told:{key}", True)
                            self._store.save()
                            self._notify(
                                f"{session.issue.id} needs you: behind develop, not behind its base",
                                f"PR #{number}: {found.reason}. The check compares with develop and "
                                f"{state.get('base')} is already in this branch, so rebasing onto it changes "
                                "nothing. Rebase the base onto develop first, then this PR.",
                            )
                        continue
                    target = session
                    prompt = stuck.rebase_prompt(
                        number, state.get("base") or "develop", found.reason
                    )
                if target.pty.is_alive() and not (
                    target.health(self._settings.waiting_after_seconds) == "waiting"
                    and self._ready_for_input(target)
                ):
                    continue
                try:
                    self._sessions.wake(target.issue.id, prompt)
                except Exception:
                    logger.exception("Could not send %s the fix for %s", target.issue.id, key)
                    continue
                self._store.set_notified(f"stuck-tries:{key}", tries + 1)
                self._store.set_notified(f"stuck-last:{key}", now)
                self._store.save()
                logger.warning(
                    "%s: approved but not merging (%s); told %s to fix it (%d of %d)",
                    key,
                    found.reason,
                    target.issue.id,
                    tries + 1,
                    MAX_STUCK_TRIES,
                )

    def _base_already_in(self, session: Session, state: dict[str, Any]) -> bool:
        """A stacked PR whose base branch is already part of its HEAD: it is not behind its base, whatever a
        check that compares with develop says. False when that cannot be told."""
        base = state.get("base", "")
        if not base or base in stuck.DEFAULT_BASES:
            return False
        cwd = str(session.checkout)
        try:
            self._run(
                ["git", "fetch", "origin", base],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
                timeout=120,
            )
            result = self._run(
                ["git", "merge-base", "--is-ancestor", f"origin/{base}", "HEAD"],
                cwd=cwd,
                capture_output=True,
                text=True,
                check=False,
                timeout=60,
            )
        except (OSError, subprocess.SubprocessError):
            return False
        return result.returncode == 0

    def _try_requeue(self) -> None:
        """Run requeue.sh when the PR is blocked but otherwise ready. The script checks every condition itself."""
        if not self._settings.auto_requeue:
            return
        for session in self._sessions.all():
            team = self._team_of(session)
            number = self._store.numbers.get(session.issue.id)
            if session.stopped or team is None or number is None:
                continue
            key = self.pr_key(team, number)
            state = self._store.state_of(key)
            needs = comments_view(self._store.peek(key), read_actions(state_dirs(session)), None)[
                "needsYou"
            ]
            if not is_requeue_candidate(state, needs):
                continue
            if (
                session.pty.is_alive()
                and session.health(self._settings.waiting_after_seconds) != "waiting"
            ):
                continue
            attempt = int(time.time() // REQUEUE_RETRY_SECONDS)
            flag = f"requeue-try:{key}:{state.get('head', '')}:{attempt}"
            if self._store.notified(flag):
                continue
            self._store.set_notified(flag, True)
            self._store.save()
            result = self._run(
                ["bash", str(REQUEUE_SCRIPT), str(number)],
                cwd=str(session.checkout),
                capture_output=True,
                text=True,
                check=False,
                timeout=180,
            )
            note = read_requeue(state_dirs(session))
            if result.returncode == 0 and note and note.get("status") == "requeued":
                label = merge_label_for(key.split("#")[0])
                labels = [name for name in state.get("labels", []) if name != "blocked"]
                labels += [label] if label else []
                self._store.set_state(key, {**state, "labels": labels})
                self._store.save()
                self._notify(f"{session.issue.id} was re-queued", session.issue.title)
            elif result.returncode != 0 and not note:
                logger.warning(
                    "requeue.sh failed for %s: %s", session.issue.id, str(result.stderr)[:200]
                )

    def _auto_dismiss(self) -> None:
        """Another reviewer approved but a stale request for changes still blocks: run dismiss.sh from the worktree
        once per head, without waiting for the builder. The script checks every condition itself."""
        for session in self._sessions.all():
            team = self._team_of(session)
            number = self._store.numbers.get(session.issue.id)
            if session.stopped or session.finished or team is None or number is None:
                continue
            key = self.pr_key(team, number)
            state = self._store.state_of(key) or {}
            if not (
                state.get("open")
                and state.get("approvers")
                and state.get("blocking")
                and state.get("unresolved", 1) == 0
                and state.get("ci") == "SUCCESS"
            ):
                continue
            flag = f"dismiss-auto:{key}:{state.get('head', '')}"
            if self._store.notified(flag):
                continue
            self._store.set_notified(flag, True)
            self._store.save()
            try:
                result = self._run(
                    ["bash", str(DISMISS_SCRIPT), str(number)],
                    cwd=str(session.checkout),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=120,
                )
            except (OSError, subprocess.SubprocessError):
                logger.warning("dismiss.sh could not run for %s", key)
                continue
            if result.returncode == 0:
                self._store.set_notified(f"dismiss-nudge:{key}:{state.get('head', '')}", True)
                self._store.save()
                note(
                    f"{session.issue.id} dismissed a stale request for changes on PR #{number}",
                    ", ".join("@" + b for b in state["blocking"]) + " dismissed after an approval.",
                )

    def _nudge_dismiss(self) -> None:
        """One approval merges a PR. When someone approved but another reviewer's request for changes still
        stands (the feedback is answered, CI is green), the app spots it and the builder, which owns the
        script, dismisses it. Told once per head commit."""
        for session in self._sessions.all():
            team = self._team_of(session)
            number = self._store.numbers.get(session.issue.id)
            if session.stopped or team is None or number is None or not session.pty.is_alive():
                continue
            if session.health(self._settings.waiting_after_seconds) != "waiting":
                continue
            key = self.pr_key(team, number)
            state = self._store.state_of(key) or {}
            if not (
                state.get("open")
                and state.get("approvers")
                and state.get("blocking")
                and state.get("unresolved", 1) == 0
                and state.get("ci") == "SUCCESS"
            ):
                continue
            flag = f"dismiss-nudge:{key}:{state.get('head', '')}"
            if self._store.notified(flag):
                continue
            self._store.set_notified(flag, True)
            self._store.save()
            who = ", ".join("@" + b for b in state["blocking"])
            session.send(
                text=(
                    f"PR #{number} is approved, but {who} still has a request for changes open. Every thread is "
                    "answered and CI is green, and one approval is enough to merge. Run ~/.claude/spp/dismiss.sh "
                    "on it, then ~/.claude/spp/requeue.sh if it lost its merge label, and tell me what you did."
                )
            )
            logger.info("Told %s to dismiss %s's review on %s", session.issue.id, who, key)

    def _announce(self) -> None:
        """Tell you once when a PR becomes ready to merge, and when a re-queue was refused."""
        announced: set[str] = set()
        for session in self._sessions.all():
            for _team, number, key in self._known_prs(session):
                if self.owner_elsewhere(session, key):
                    continue
                if key in announced:
                    # Two builders can share a PR (a stack's base); judging it twice with different
                    # answers flips its flag every tick and notifies every time.
                    continue
                announced.add(key)
                self._announce_pr(session, key, number)
            requeue = read_requeue(state_dirs(session))
            flag = f"requeue:{session.issue.id}"
            if (
                requeue
                and requeue.get("status") == "refused"
                and self._store.notified(flag) != requeue.get("at")
            ):
                reasons = "; ".join(requeue.get("reasons", []))
                self._notify(f"{session.issue.id} was not re-queued", reasons or "see the lane")
                self._store.set_notified(flag, requeue.get("at"))
                self._store.save()

    def _announce_pr(self, session: Session, key: str, number: int) -> None:
        view = comments_view(
            self._store.peek(key),
            read_actions(state_dirs(session)),
            None,
            self._routing(session, [(None, number, key)]),
        )
        ready = is_ready_to_merge(self._store.state_of(key), view["needsYou"])
        flag = f"ready:{key}"
        # The flag holds the head the PR was judged ready at, so a new commit is judged afresh and a verdict
        # on an outdated head never stands.
        head = (self._store.state_of(key) or {}).get("head") or True
        stamped = head if ready else False
        if ready and self._store.notified(flag) != stamped:
            self._notify(
                f"{session.issue.id} is ready to merge", f"PR #{number}: {session.issue.title}"
            )
        state = self._store.state_of(key) or {}
        review_flag = f"review-ready:{key}"
        for_you = bool(
            state.get("open")
            and not state.get("draft")
            and not state.get("conflicting")
            and str(state.get("ci", "")).upper() == "SUCCESS"
            and view["needsYou"] == 0
            and view["waiting"] == 0
            and not session.approved
            and not session.slack_link
            and not queued(state.get("labels", []))
            and session.progress().phase == "human"
        )
        if for_you and self._store.notified(review_flag) != (state.get("head") or True):
            self._alert(
                f"{session.issue.id}: PR ready for your review",
                f"PR #{number}: {session.issue.title}",
            )
            self._store.set_notified(review_flag, state.get("head") or True)
            self._store.save()
        if ready:
            self._store.flags.pop(f"rounds:{key}", None)
            self._store.flags.pop(f"rounds-told:{key}", None)
        if self._store.notified(flag) != stamped:
            self._store.set_notified(flag, stamped)
            self._store.save()
        for row in view["items"]:
            flag = f"needs:{key}:{row['key']}"
            if (
                row["state"] == "needs_you"
                and row["routing"] != "chief"
                and not self._store.notified(flag)
            ):
                first = str(row["body"]).strip().splitlines()[0][:120] if row["body"] else ""
                self._alert(
                    f"{session.issue.id}: a review comment needs you",
                    f"@{row['author']}: {first}",
                )
                self._store.set_notified(flag, True)
                self._store.save()

    def _bots_only(self, key: str) -> bool:
        items = self._store.pending_items(key)
        return bool(items) and all(is_bot_login(i.author) for i in items)

    def _has_new_bot(self, key: str) -> bool:
        """A bot with pending feedback that has never been handed to the builder on this PR. The round cap stops a
        bot that keeps coming back, not one whose first findings nobody has read."""
        state = self._store.pr(key)
        heard = {
            str(item.get("author")) for item in state["items"].values() if item.get("delivered_at")
        }
        return any(i.author not in heard for i in self._store.pending_items(key))

    def _rounds_exhausted(self, session: Session, key: str, number: int) -> bool:
        """After MAX_REVIEW_ROUNDS hand-offs on one PR with only bot feedback still coming, stop and bring in a human.
        A person's comment is never held back by the cap: it is why the builder is there."""
        if int(self._store.notified(f"rounds:{key}") or 0) < MAX_REVIEW_ROUNDS:
            return False
        if not self._bots_only(key):
            return False
        if self._has_new_bot(key):
            return False
        flag = f"rounds-told:{key}"
        if not self._store.notified(flag):
            self._notify(
                f"{session.issue.id} needs you: {MAX_REVIEW_ROUNDS} review rounds and still not clean",
                f"PR #{number} keeps coming back with feedback. Look at it, then answer or dismiss it.",
            )
            self._store.set_notified(flag, True)
            self._store.save()
        return True

    def _deliver(self, session: Session, team: TeamConfig, number: int, key: str) -> None:
        if not self._store.notified(f"redeliveries:{key}"):
            # A re-send of feedback the builder ignored is not a new review round.
            self._store.set_notified(
                f"rounds:{key}", int(self._store.notified(f"rounds:{key}") or 0) + 1
            )
        items = self._store.pending_items(key)
        facts = PrFacts(number, "OPEN", "", session.issue.branch, "")
        path = session.git_dir / "spp-feedback" / f"{int(self._clock())}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_pr_pointer(session, team, number)
        context = plan_context(state_dirs(session), session.issue.url)
        context = "\n".join(filter(None, [context, self._ticket_note(session)]))
        path.write_text(
            feedback_text(
                team.github_repo,
                facts,
                items,
                self._store.state_of(key),
                context,
                path.with_suffix(".full"),
            )
        )
        session.send(
            text=(
                f"New review feedback on PR #{number}: read {path} and handle it under the Review comments "
                "rules in ~/.claude/agents/spp-builder.md. Record each item with ~/.claude/spp/comment.sh."
            )
        )
        self._store.mark_delivered(key, self._clock())
        self._store.save()
        who = ", ".join(dict.fromkeys("@" + i.author for i in items))
        self._notify(
            f"{session.issue.id} is picking up {len(items)} review comment{'s' if len(items) != 1 else ''}",
            f"From {who}",
        )

    def ticket_edited(self, session: Session) -> bool:
        """The Linear ticket or a comment on it changed since the builder was last given it. False when this
        cannot be told (no check wired up, or Linear did not answer)."""
        if self.ticket_changed is None:
            return False
        since = float(self._store.notified(f"ticket-seen:{session.issue.id}") or session.started_at)
        return bool(self.ticket_changed(session.issue.id, since))

    def _ticket_note(self, session: Session) -> str:
        """A line for the feedback file when the ticket changed: the builder rereads it before acting."""
        if not self.ticket_edited(session):
            return ""
        self._store.set_notified(f"ticket-seen:{session.issue.id}", self._clock())
        return (
            f"## The ticket changed\n{session.issue.url} was edited or commented on since you last read it. "
            "Re-read its description, Decisions and newest comments before you act on the items below."
        )

    @staticmethod
    def _write_pr_pointer(session: Session, team: TeamConfig, number: int) -> None:
        """Which PR the builder's replies belong to, so comment.sh never guesses from the checked-out branch."""
        write_everywhere(
            session, "spp-pr.json", json.dumps({"repo": team.github_repo, "number": number})
        )

    def _revive(self, session: Session, team: TeamConfig, number: int) -> None:
        issue_id = session.issue.id
        if issue_id in self._resumed_at:
            return
        if self._clock() - self._revive_tried_at.get(issue_id, -REVIVE_RETRY_SECONDS) < (
            REVIVE_RETRY_SECONDS
        ):
            return
        self._revive_tried_at[issue_id] = self._clock()
        free, why = self._sessions.worktree_free(session)
        if not free:
            self._warn_once(issue_id, f"{issue_id}: not resuming yet, {why}")
            return
        self._resumed_at[issue_id] = (self._clock(), session)
        try:
            self._sessions.revive_for_comments(
                session.issue, session.mode, session.base, session.issue.branch
            )
        except BuilderLockedError as failure:
            del self._resumed_at[issue_id]
            self._warn_once(issue_id, f"{issue_id}: {failure}")
        except Exception:
            logger.exception("Could not resume %s for review feedback", issue_id)
            self._fresh(session, team, number)

    def _warn_once(self, issue_id: str, message: str) -> None:
        if message not in self._warned:
            self._warned.add(message)
            logger.warning(message)

    def _after_resume(self) -> None:
        for issue_id, (started, old) in list(self._resumed_at.items()):
            current = self._sessions.get(issue_id)
            age = self._clock() - started
            if current is None or current is old:
                if age > RESUME_GIVE_UP_SECONDS:
                    del self._resumed_at[issue_id]
            elif current.pty.is_alive():
                if age > RESUME_GRACE_SECONDS:
                    del self._resumed_at[issue_id]
            else:
                free, why = self._sessions.worktree_free(current)
                if not free:
                    self._warn_once(issue_id, f"{issue_id}: not starting a new builder, {why}")
                    if age > RESUME_GIVE_UP_SECONDS:
                        del self._resumed_at[issue_id]
                    continue
                del self._resumed_at[issue_id]
                self._fresh(
                    current,
                    self._team_of(current),
                    self._store.numbers.get(issue_id, 0),
                )

    def _fresh(self, session: Session, team: TeamConfig | None, number: int) -> None:
        """The old conversation could not be resumed: a new spp-builder in the same worktree, told the PR."""
        if team is None or not number:
            return
        free, why = self._sessions.worktree_free(session)
        if not free:
            self._warn_once(
                session.issue.id, f"{session.issue.id}: not starting a new builder, {why}"
            )
            return
        key = self.pr_key(team, number)
        items = self._store.pending_items(key)
        path = session.git_dir / "spp-feedback" / f"{int(self._clock())}.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_pr_pointer(session, team, number)
        path.write_text(
            feedback_text(
                team.github_repo,
                PrFacts(number, "OPEN", "", session.issue.branch, ""),
                items,
                self._store.state_of(key),
                "\n".join(
                    filter(
                        None,
                        [
                            plan_context(state_dirs(session), session.issue.url),
                            self._ticket_note(session),
                        ],
                    )
                ),
                path.with_suffix(".full"),
            )
        )
        prompt = (
            f"You are the builder for PR #{number} of {session.issue.id} on branch {session.issue.branch}. "
            f"Review feedback is waiting: read {path} and handle it under the Review comments rules in "
            "~/.claude/agents/spp-builder.md. Record each item with ~/.claude/spp/comment.sh."
        )
        try:
            self._sessions.start_fresh_for_pr(session.issue, session.mode, session.base, prompt)
        except Exception:
            logger.exception("Could not start a new builder for %s", session.issue.id)
            return
        self._store.mark_delivered(key, self._clock())
        self._store.save()

    def open_stack_urls(self, session: Session) -> list[str]:
        """The still-open PRs of the builder's own stack, from what is already tracked (no network)."""
        try:
            known = self._known_prs(session)
        except Exception:
            logger.exception("Could not list the stack of %s", session.issue.id)
            return []
        if len(known) < 2:
            return []
        urls = []
        for team, number, key in known:
            state = self._store.state_of(key) or {}
            if (
                state.get("merged")
                or state.get("open") is False
                or self.owner_elsewhere(session, key)
            ):
                continue
            urls.append(f"https://github.com/{team.github_repo}/pull/{number}")
        return urls

    def view(self, session: Session) -> dict[str, Any]:
        team = self._team_of(session)
        number = self._store.numbers.get(session.issue.id)
        known = self._known_prs(session)
        raw_records = [self._store.peek(k) for _, _, k in known]
        owners = [self.owner_elsewhere(session, k) for _, _, k in known]
        # A base PR another builder owns is shown in the stack, but its comments are that builder's, not this one's.
        records = [None if owner else r for r, owner in zip(raw_records, owners)]
        # The status shown is the first PR still open, so one merged PR of a stack never reads as the ticket merged.
        lead = next(
            (i for i, r in enumerate(records) if r and (r.get("state") or {}).get("open", True)), 0
        )
        store_pr = merged_store_pr(
            records[lead] if records else None,
            [r for i, r in enumerate(records) if i != lead],
        )
        stack = [
            {
                "number": n,
                "url": f"https://github.com/{t.github_repo}/pull/{n}",
                "merged": bool(r and (r.get("state") or {}).get("merged")),
                "open": bool(r is None or (r.get("state") or {}).get("open", True)),
                "owner": owner,
                **pr_node(r),
            }
            for (t, n, _), r, owner in zip(known, raw_records, owners)
        ]
        view = comments_view(
            store_pr,
            read_actions(state_dirs(session)),
            read_requeue(state_dirs(session)),
            self._routing(session, known),
        )
        delivered = [i.get("delivered_at", 0) for i in (store_pr or {}).get("items", {}).values()]
        rounds_paused = any(
            int(self._store.notified(f"rounds:{k}") or 0) >= MAX_REVIEW_ROUNDS
            and self._bots_only(k)
            and not self._has_new_bot(k)
            for _, _, k in known
        )
        gave_up = any(bool(self._store.notified(f"unacted-told:{k}")) for _, _, k in known)
        stage = view.get("stage")
        if gave_up and stage and view.get("waiting") and stage.get("tone") == "work":
            waiting = view["waiting"]
            view["stage"] = {
                **stage,
                "tone": "need",
                "headline": f"Builder is not acting on {waiting} review comment{'s' if waiting != 1 else ''}",
                "next": "It was sent the feedback several times and recorded nothing. Open Comments to dismiss them, or wake the builder.",
            }
        view.update(
            {
                "stack": stack if len(stack) > 1 else [],
                "prs": stack,
                "hasPr": number is not None,
                "blockedRoute": self._blocked_route(session),
                "idleReason": " ".join(self._idle_say(session)[0].split())[:160],
                "quietSay": " ".join(self._quiet_say(session).split())[:400],
                # Some repos (consumer-v3) have no merge queue: Approve there only posts to Slack.
                "noQueue": bool(
                    known
                    and not merge_label_for(known[0][0].github_repo, self._settings.merge_label)
                ),
                "prNumber": number or 0,
                "checkedAt": (store_pr or {}).get("checked_at", 0),
                "lastNew": (store_pr or {}).get("last_new", 0),
                "deliveredAt": max(delivered, default=0),
                "gaveUp": gave_up,
                "stuck": self._stuck_view(session, known),
                "roundsPaused": rounds_paused,
                "conflictStuck": any(
                    bool(self._store.notified(f"conflict-gaveup:{k}")) for _, _, k in known
                ),
                "intervalSeconds": self._settings.comment_poll_seconds,
                "enabled": self._settings.auto_comments,
                "repoUrl": f"https://github.com/{team.github_repo}" if team else "",
            }
        )
        return view

    def _approve_migrations(
        self, session: Session, team: TeamConfig, number: int, key: str
    ) -> None:
        flag = f"migrations-labelled:{key}"
        if self._clock() - float(self._store.notified(flag) or 0) < 600:
            return  # just added: GitHub has not re-run the check, and the stored state is a poll behind
        try:
            self._add_label(team.github_repo, number, stuck.MIGRATIONS_LABEL)
        except GithubError:
            logger.warning("Could not add %s to %s", stuck.MIGRATIONS_LABEL, key)
            return
        self._store.set_notified(flag, self._clock())
        self._store.save()
        logger.info("Added %s to %s: you approved it", stuck.MIGRATIONS_LABEL, key)
        note(
            f"{session.issue.id}: added {stuck.MIGRATIONS_LABEL} to PR #{number}",
            "You approved it, so the migration check no longer blocks the merge queue.",
        )

    def _stuck_view(
        self, session: Session, known: list[tuple[TeamConfig, int, str]]
    ) -> dict[str, Any] | None:
        for team, _number, key in known:
            if self.owner_elsewhere(session, key):
                continue
            found = self.diagnosis(session, team, key)
            if found is not None:
                since = float(self._store.notified(f"stuck-since:{key}") or 0)
                tries = int(self._store.notified(f"stuck-tries:{key}") or 0)
                return {"reason": found.reason, "who": found.who, "since": since, "tries": tries}
        return None

    def post_reply(self, session: Session, item_key: str, body: str, resolve: bool = False) -> None:
        """You approved or edited a drafted reply: post it, marked as the builder's so it is not re-delivered."""
        team = self._team_of(session)
        number = self._store.numbers.get(session.issue.id)
        if team is None or number is None:
            raise GithubError("No PR is known for this builder.")
        key = self.pr_key(team, number)
        item = (self._store.peek(key) or {}).get("items", {}).get(item_key)
        if item is None:
            raise GithubError("Unknown comment.")
        body = clean_draft(body)
        if not body:
            raise GithubError("The reply is empty.")
        original = clean_draft(read_actions(state_dirs(session)).get(item_key, {}).get("reply", ""))
        unchanged = bool(original) and body == original
        text = f"{body}\n\n{MARKER}"
        repo_url = f"https://github.com/{team.github_repo}"
        if item["kind"] == "thread" and item.get("reply_to"):
            posted = reply_to_review_comment(team.github_repo, number, int(item["reply_to"]), text)
            posted_key, posted_url = f"t:{posted}", f"{repo_url}/pull/{number}#discussion_r{posted}"
        else:
            posted = comment_on_pr(team.github_repo, number, f"> @{item['author']}\n\n{text}")
            posted_key, posted_url = (
                f"c:{posted}",
                f"{repo_url}/pull/{number}#issuecomment-{posted}",
            )
        self._store.mark_seen(key, [item_key, posted_key] if posted else [item_key])
        self._store.resolve(
            key,
            item_key,
            "posted",
            body,
            posted_url=posted_url if posted else "",
            resolved=False,
            unchanged=unchanged,
        )
        self._store.save()
        if resolve and item.get("thread_id"):
            try:
                resolve_thread(item["thread_id"])
            except GithubError as failure:
                raise GithubError(
                    f"The reply is posted, but the thread could not be resolved: {failure}"
                ) from failure
            self._store.resolve(
                key,
                item_key,
                "posted",
                body,
                posted_url=posted_url if posted else "",
                resolved=True,
                unchanged=unchanged,
            )
            self._store.save()

    def answer_builder(self, session: Session, item_key: str, text: str) -> str:
        """A CI failure or conflict needs your call: the answer goes to the builder, never to GitHub.

        Wakes a sleeping or finished builder with the answer as its prompt. The item is marked
        answered and seen, so the same failing commit is not raised again.
        """
        team = self._team_of(session)
        number = self._store.numbers.get(session.issue.id)
        if team is None or number is None:
            raise GithubError("No PR is known for this builder.")
        key = self.pr_key(team, number)
        item = (self._store.peek(key) or {}).get("items", {}).get(item_key)
        if item is None:
            raise GithubError("Unknown item.")
        if item.get("kind") not in BUILDER_KINDS:
            raise GithubError("Only a CI or conflict item is answered to the builder.")
        text = text.strip()
        if not text:
            raise GithubError("The answer is empty.")
        outcome = self._sessions.wake(session.issue.id, text)
        self._store.mark_seen(key, [item_key])
        self._store.resolve(key, item_key, "answered", text)
        self._store.save()
        return outcome

    def dismiss(self, session: Session, item_key: str) -> None:
        team = self._team_of(session)
        number = self._store.numbers.get(session.issue.id)
        if team is None or number is None:
            return
        key = self.pr_key(team, number)
        self._store.flags.pop(f"rounds:{key}", None)
        self._store.flags.pop(f"rounds-told:{key}", None)
        self._store.mark_seen(key, [item_key])
        self._store.resolve(key, item_key, "dismissed")
        self._store.save()

    def seed_demo(self, session: Session) -> None:
        """Demo mode only: a few made-up items so the lane and the Comments tab have something to show."""
        team = self._team_of(session)
        if team is None:
            return
        key = self.pr_key(team, 1)
        self._store.numbers[session.issue.id] = 1
        items = [
            ReviewItem(
                "t:1",
                "thread",
                "sam",
                False,
                False,
                "@sam: This name is unclear, call it reminderSchedule.",
                "app/Reminder.php",
                12,
                "https://example.com/1",
                "T1",
                1,
            ),
            ReviewItem(
                "t:2",
                "thread",
                "coderabbitai[bot]",
                False,
                True,
                "@coderabbitai[bot]: Nit: add a blank line.",
                "app/Reminder.php",
                40,
                "https://example.com/2",
                "T2",
                2,
            ),
            ReviewItem(
                "c:3",
                "comment",
                "sam",
                False,
                False,
                "Is the 5 minute window in the spec?",
                url="https://example.com/3",
            ),
            ReviewItem(
                "t:4",
                "thread",
                "sam",
                False,
                False,
                "@sam: Please drop the retry. It is not needed.",
                "app/Send.php",
                8,
                "https://example.com/4",
                "T4",
                4,
            ),
            ReviewItem(
                "t:5",
                "thread",
                "lee",
                False,
                False,
                "@lee: Add a test for the empty case.",
                "app/Send.php",
                20,
                "https://example.com/5",
                "T5",
                5,
            ),
        ]
        self._store.record(key, items, self._clock())
        self._store.mark_delivered(key, self._clock())
        self._store.pr(key).update({"checked_at": self._clock(), "last_new": len(items)})
        rows = [
            ("t:1", "fixed", "Renamed to reminderSchedule (fdce28a5)."),
            ("t:2", "skipped", ""),
            ("c:3", "replied", "Yes, it is in section 2 of the spec."),
            (
                "t:4",
                "needs_you",
                "Draft reply (not posted): The retry covers a flaky provider, so I would keep it. Happy to drop it if you prefer. <!-- spp-builder -->",
            ),
        ]
        import json

        lines = [
            json.dumps({"id": i, "action": a, "reply": r, "at": "2026-10-19T12:00:00Z"})
            for i, a, r in rows
        ]
        Path(session.git_dir / "spp-comments.jsonl").write_text("\n".join(lines) + "\n")
