"""Linear GraphQL client: the current cycle plus everything assigned to you."""

from __future__ import annotations

import logging
import math
import re
from collections.abc import Callable
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import httpx

from cyclecontrol.models import DISCARDED, UMBRELLA_STATUS, Blocker, Cycle, Issue

logger = logging.getLogger(__name__)

TIMEOUT = 60
API_URL = "https://api.linear.app/graphql"

ISSUE_FIELDS = """
fragment IssueFields on Issue {
  identifier title url branchName priority createdAt description updatedAt
  team { key }
  parent { identifier }
  children(first: 1) { nodes { identifier } }
  state { name type }
  assignee { id name }
  inverseRelations(first: 4) { nodes { type issue { identifier state { type } } } }
}
"""

FAMILY_FIELDS = """
fragment FamilyFields on Issue {
  identifier title url branchName priority createdAt description updatedAt
  team { key }
  parent { identifier }
  state { name type }
  assignee { id name }
  inverseRelations(first: 25) { nodes { type issue { identifier state { type } } } }
}
"""
FAMILY_BATCH = 4

DASHBOARD_QUERY = (
    """
query Dashboard($team: String!) {
  viewer {
    id
    assignedIssues(first: 100, filter: {state: {type: {nin: ["completed", "canceled", "duplicate"]}}}) {
      nodes { ...IssueFields }
    }
  }
  cycles(first: 1, filter: {team: {key: {eq: $team}}, isActive: {eq: true}}) {
    nodes { number endsAt issues(first: 200) { nodes { ...IssueFields } } }
  }
}
"""
    + ISSUE_FIELDS
)

CANDIDATE_FIELDS = """
fragment CandidateFields on Issue {
  identifier title url branchName priority createdAt description updatedAt estimate dueDate
  team { key }
  parent { identifier title state { type } assignee { id name } }
  children(first: 1) { nodes { identifier } }
  state { name type }
  assignee { id name }
  labels(first: 10) { nodes { name } }
  cycle { number }
  inverseRelations(first: 10) { nodes { type issue { identifier state { type } } } }
}
"""

CANDIDATES_QUERY = (
    """
query Candidates($team: String!, $label: String!, $umbrella: String!) {
  viewer { id }
  active: cycles(first: 1, filter: {team: {key: {eq: $team}}, isActive: {eq: true}}) {
    nodes { number endsAt }
  }
  cycle: issues(first: 100, filter: {
    team: {key: {eq: $team}},
    cycle: {isActive: {eq: true}},
    state: {or: [{type: {in: ["unstarted", "backlog"]}}, {name: {eqIgnoreCase: $umbrella}}]},
    or: [{assignee: {null: true}}, {assignee: {isMe: {eq: true}}}]
  }) { nodes { ...CandidateFields } }
  debt: issues(first: 60, filter: {
    team: {key: {eq: $team}},
    labels: {name: {eqIgnoreCase: $label}},
    cycle: {null: true},
    state: {type: {in: ["unstarted", "backlog"]}},
    or: [{assignee: {null: true}}, {assignee: {isMe: {eq: true}}}]
  }) { nodes { ...CandidateFields } }
}
"""
    + CANDIDATE_FIELDS
)

ASSIGNEE_QUERY = """
query Assignee($id: String!) {
  viewer { id name }
  issue(id: $id) { assignee { id name } }
}
"""

ASSIGN_MUTATION = """
mutation Assign($id: String!, $user: String!) {
  issueUpdate(id: $id, input: {assigneeId: $user}) { success }
}
"""

STARTED_STATES_QUERY = """
query Started($team: String!) {
  workflowStates(filter: {team: {key: {eq: $team}}, type: {eq: "started"}}) {
    nodes { id name position }
  }
}
"""

UPDATE_MUTATION = """
mutation Move($id: String!, $state: String!) {
  issueUpdate(id: $id, input: {stateId: $state}) { success }
}
"""


UNASSIGN_MUTATION = """
mutation Unassign($id: String!) {
  issueUpdate(id: $id, input: {assigneeId: null}) { success }
}
"""

FRESHNESS_QUERY = """
query Freshness($id: String!) {
  issue(id: $id) { updatedAt comments(first: 5) { nodes { createdAt updatedAt } } }
}
"""

STATE_QUERY = """
query State($id: String!) {
  issue(id: $id) { state { type } }
}
"""

DEPENDENCY_TEXT = re.compile(
    r"\b(?:once|after|wait(?:ing)?\s+for|depends?\s+on|blocked\s+by)\s+([A-Z][A-Z0-9]*-\d+)",
    re.IGNORECASE,
)

IDENTIFIER = re.compile(r"^[A-Za-z0-9]+-\d+$")


def family_query(parent_ids: list[str]) -> str:
    """One query that returns each parent and all its sub-issues, with their blockers."""
    safe = [pid for pid in parent_ids if IDENTIFIER.match(pid)]
    aliases = "\n".join(
        f'  p{i}: issue(id: "{pid}") {{ ...FamilyFields children(first: 30) {{ nodes {{ ...FamilyFields }} }} }}'
        for i, pid in enumerate(safe)
    )
    return "query Family {\n" + aliases + "\n}\n" + FAMILY_FIELDS


def merge_family(issues: list[Issue], family: dict[str, Any], mine_ids: set[str]) -> list[Issue]:
    """Add parents and sub-issues the first query missed, and give every family member its blockers."""
    by_id = {i.id: i for i in issues}
    order = [i.id for i in issues]
    for node in family.values():
        if not node:
            continue
        for raw in [node, *node.get("children", {}).get("nodes", [])]:
            fresh = _issue(raw, False, mine_ids)
            if fresh.is_cancelled:
                continue
            current = by_id.get(fresh.id)
            if current is None:
                if raw is not node and fresh.assignee and not fresh.is_mine:
                    continue
                by_id[fresh.id] = replace(fresh, has_children=raw is node)
                order.append(fresh.id)
            else:
                by_id[fresh.id] = replace(
                    current, blocked_by=fresh.blocked_by, parent_id=fresh.parent_id
                )
    return [by_id[i] for i in order]


class LinearError(RuntimeError):
    pass


def text_dependencies(issue: Issue) -> list[str]:
    """Issues the title or description says this one waits for ("once SLM-12", "depends on SLM-12")."""
    found = DEPENDENCY_TEXT.findall(f"{issue.title}\n{issue.description}")
    seen: dict[str, None] = {}
    for key in found:
        if key.upper() != issue.id.upper():
            seen[key.upper()] = None
    return list(seen)


def dispatch_hold(
    issue: Issue,
    status_of: Callable[[str], str | None] | None = None,
    stacked_on: frozenset[str] = frozenset(),
) -> str:
    """Why this issue should not be given to a builder yet, or an empty string when it can start.

    status_of maps an issue id to its Linear status type, or None when unknown; unknown never holds.
    stacked_on names blockers whose branch this ticket builds on: they are in review, not in the way."""
    if issue.status_type == "completed":
        return f"{issue.id} is already completed in Linear"
    if issue.is_cancelled:
        return f"{issue.id} is cancelled in Linear"
    open_blockers = [
        b.id
        for b in issue.blocked_by
        if b.status_type not in ("completed", *DISCARDED) and b.id not in stacked_on
    ]
    if open_blockers:
        return f"Blocked by {', '.join(open_blockers)} in Linear"
    waiting: list[str] = []
    for key in text_dependencies(issue):
        known = {b.id.upper() for b in issue.blocked_by}
        status = status_of(key) if status_of else None
        if (
            key not in known
            and key not in stacked_on
            and status is not None
            and status not in ("completed", *DISCARDED)
        ):
            waiting.append(key)
    if waiting:
        return f"The ticket says it waits for {', '.join(waiting)}, which is not completed"
    return ""


def newest_activity(node: dict[str, Any]) -> str:
    """The latest of the issue's updatedAt and its newest comments' timestamps, as an ISO string."""
    stamps = [node.get("updatedAt") or ""]
    for comment in (node.get("comments") or {}).get("nodes", []):
        stamps += [comment.get("createdAt") or "", comment.get("updatedAt") or ""]
    parsed = [_parse(s) for s in stamps if s]
    parsed = [p for p in parsed if p is not None]
    return max(parsed).isoformat() if parsed else ""


def _parse(stamp: str) -> datetime | None:
    try:
        return datetime.fromisoformat(stamp)
    except ValueError:
        return None


def changed_since(newest: str, since: float) -> bool:
    """True when a Linear timestamp is later than the epoch time the builder was last given the ticket."""
    moment = _parse(newest)
    return moment is not None and moment.timestamp() > since


def ticket_changed_since(client: LinearClient, issue_id: str, since: float) -> bool:
    """True when the ticket or one of its comments changed after `since`; a failed lookup says False."""
    try:
        return changed_since(client.ticket_activity(issue_id), since)
    except (LinearError, httpx.HTTPError):
        logger.warning("Could not check %s for changes", issue_id)
        return False


def ticket_is_closed(client: LinearClient, issue_id: str) -> bool:
    """True when Linear shows the ticket Done or Canceled; a failed lookup says False."""
    try:
        return client.status_type(issue_id) in ("completed", *DISCARDED)
    except (LinearError, httpx.HTTPError):
        logger.warning("Could not read the status of %s", issue_id)
        return False


def _issue(node: dict[str, Any], in_cycle: bool, mine_ids: set[str]) -> Issue:
    state = node.get("state") or {}
    assignee = node.get("assignee") or {}
    blocked_by = tuple(
        Blocker(rel["issue"]["identifier"], (rel["issue"].get("state") or {}).get("type", ""))
        for rel in (node.get("inverseRelations") or {}).get("nodes", [])
        if rel.get("type") == "blocks" and rel.get("issue")
    )
    return Issue(
        id=node["identifier"],
        title=node.get("title", ""),
        url=node.get("url", ""),
        branch=node.get("branchName") or f"feature/{node['identifier'].lower()}",
        status=state.get("name", ""),
        status_type=state.get("type", ""),
        assignee=assignee.get("name", ""),
        in_cycle=in_cycle,
        is_mine=node["identifier"] in mine_ids,
        priority=int(node.get("priority") or 0),
        team_key=(node.get("team") or {}).get("key", ""),
        parent_id=(node.get("parent") or {}).get("identifier", ""),
        has_children=bool((node.get("children") or {}).get("nodes")),
        blocked_by=blocked_by,
        created_at=node.get("createdAt", ""),
        description=node.get("description") or "",
        updated_at=node.get("updatedAt") or "",
        labels=tuple(
            label["name"]
            for label in (node.get("labels") or {}).get("nodes", [])
            if label.get("name")
        ),
        estimate=float(node.get("estimate") or 0),
        due_date=node.get("dueDate") or "",
        cycle_number=int((node.get("cycle") or {}).get("number") or 0),
        parent_title=(node.get("parent") or {}).get("title") or "",
        parent_started=((node.get("parent") or {}).get("state") or {}).get("type") == "started",
        parent_assignee=(((node.get("parent") or {}).get("assignee")) or {}).get("name", ""),
    )


def parse_dashboard(
    data: dict[str, Any], now: datetime | None = None
) -> tuple[Cycle | None, list[Issue]]:
    """Turn the dashboard query result into the cycle header and one flat issue list."""
    now = now or datetime.now(UTC)
    mine_nodes = data["viewer"]["assignedIssues"]["nodes"]
    mine_ids = {node["identifier"] for node in mine_nodes}
    cycle_nodes = data["cycles"]["nodes"]
    cycle_issues: list[Issue] = []
    cycle: Cycle | None = None
    if cycle_nodes:
        raw = cycle_nodes[0]
        cycle_issues = [
            i
            for i in (_issue(n, True, mine_ids) for n in raw["issues"]["nodes"])
            if not i.is_cancelled
        ]
        ends = datetime.fromisoformat(raw["endsAt"])
        cycle = Cycle(
            number=raw["number"],
            days_left=max(0, math.ceil((ends - now).total_seconds() / 86400)),
            done=sum(1 for i in cycle_issues if not i.is_open),
            total=len(cycle_issues),
        )
    in_cycle_ids = {i.id for i in cycle_issues}
    off_cycle = [
        _issue(n, False, mine_ids) for n in mine_nodes if n["identifier"] not in in_cycle_ids
    ]
    return cycle, cycle_issues + off_cycle


class LinearClient:
    def __init__(self, api_key: str, team_key: str) -> None:
        self._team = team_key
        self._http = httpx.Client(
            base_url=API_URL,
            headers={"Authorization": api_key, "Content-Type": "application/json"},
            timeout=TIMEOUT,
        )

    def _post(self, query: str, variables: dict[str, Any]) -> dict[str, Any]:
        """Linear answers in well under a second most of the time and then stalls for half a minute in bursts,
        so one timeout gets a second try before the board is left stale."""
        payload = {"query": query, "variables": variables}
        try:
            response = self._http.post("", json=payload)
        except httpx.TimeoutException:
            logger.warning("Linear did not answer within %s s, trying once more", TIMEOUT)
            response = self._http.post("", json=payload)
        if response.status_code == 401:
            raise LinearError("Linear rejected the API key.")
        response.raise_for_status()
        body = response.json()
        if body.get("errors"):
            raise LinearError(body["errors"][0].get("message", "Linear query failed"))
        return body["data"]

    def fetch_dashboard(self) -> tuple[Cycle | None, list[Issue]]:
        data = self._post(DASHBOARD_QUERY, {"team": self._team})
        cycle, issues = parse_dashboard(data)
        parent_ids = sorted(
            {i.parent_id for i in issues if i.parent_id} | {i.id for i in issues if i.has_children}
        )
        if parent_ids:
            mine_ids = {node["identifier"] for node in data["viewer"]["assignedIssues"]["nodes"]}
            for start in range(0, len(parent_ids), FAMILY_BATCH):
                family = self._post(family_query(parent_ids[start : start + FAMILY_BATCH]), {})
                issues = merge_family(issues, family, mine_ids)
        return cycle, issues

    def fetch_candidates(self, team: str, label: str) -> tuple[list[Issue], Cycle | None]:
        """One team's active-cycle and tech-debt tickets that are unstarted and either unassigned or yours,
        with its active cycle. A cycle ticket sitting in the Umbrella In Progress column counts as unstarted."""
        data = self._post(
            CANDIDATES_QUERY, {"team": team, "label": label, "umbrella": UMBRELLA_STATUS}
        )
        me = data["viewer"]["id"]
        found: dict[str, Issue] = {}
        for key, in_cycle in (("cycle", True), ("debt", False)):
            for raw in data[key]["nodes"]:
                issue = _issue(raw, in_cycle, set())
                parent_owner = ((raw.get("parent") or {}).get("assignee")) or {}
                issue = replace(
                    issue,
                    is_mine=bool(raw.get("assignee") and raw["assignee"]["id"] == me),
                    parent_mine=parent_owner.get("id") == me,
                )
                if not issue.is_cancelled:
                    found.setdefault(issue.id, issue)
        cycle = None
        if data["active"]["nodes"]:
            raw = data["active"]["nodes"][0]
            ends = datetime.fromisoformat(raw["endsAt"])
            left = max(0, math.ceil((ends - datetime.now(UTC)).total_seconds() / 86400))
            cycle = Cycle(number=raw["number"], days_left=left, done=0, total=0)
        return list(found.values()), cycle

    def assign_to_me(self, issue_id: str) -> str:
        """Assign the issue to the API key's owner and return their name. Refuses when someone else holds it."""
        data = self._post(ASSIGNEE_QUERY, {"id": issue_id})
        viewer = data["viewer"]
        holder = ((data.get("issue") or {}).get("assignee")) or {}
        if holder and holder.get("id") != viewer["id"]:
            raise LinearError(
                f"{issue_id} is already assigned to {holder.get('name', 'someone else')}."
            )
        if not holder:
            result = self._post(ASSIGN_MUTATION, {"id": issue_id, "user": viewer["id"]})
            if not (result.get("issueUpdate") or {}).get("success"):
                raise LinearError(f"Linear did not assign {issue_id}.")
        return viewer["name"]

    def ticket_activity(self, issue_id: str) -> str:
        """ISO time of the ticket's last edit or newest comment."""
        node = self._post(FRESHNESS_QUERY, {"id": issue_id}).get("issue") or {}
        return newest_activity(node)

    def status_type(self, issue_id: str) -> str:
        """The workflow state type of the ticket right now, such as started, completed or canceled."""
        node = self._post(STATE_QUERY, {"id": issue_id}).get("issue") or {}
        return str((node.get("state") or {}).get("type") or "")

    def mark_in_progress(self, issue_id: str) -> None:
        states = self._post(STARTED_STATES_QUERY, {"team": self._team})["workflowStates"]["nodes"]
        if not states:
            return
        first = min(states, key=lambda s: s["position"])
        self._post(UPDATE_MUTATION, {"id": issue_id, "state": first["id"]})

    def unassign(self, issue_id: str) -> None:
        """Take the assignee off the issue. Its status is left alone."""
        data = self._post(UNASSIGN_MUTATION, {"id": issue_id})
        if not (data.get("issueUpdate") or {}).get("success"):
            raise LinearError(f"Linear did not unassign {issue_id}.")
