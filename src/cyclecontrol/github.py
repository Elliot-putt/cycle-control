"""The PR of a builder's branch, and the merge label, through the gh CLI."""

from __future__ import annotations

import json
import re
import subprocess
from dataclasses import dataclass


class GithubError(RuntimeError):
    pass


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    url: str
    is_draft: bool
    labels: list[str]
    base: str = ""
    head: str = ""
    approved: bool = False


def _gh(*args: str) -> str:
    try:
        result = subprocess.run(
            ["gh", *args], check=False, capture_output=True, text=True, timeout=60
        )
    except subprocess.TimeoutExpired as slow:
        raise GithubError(f"gh {args[0]} timed out after 60 s") from slow
    if result.returncode != 0:
        raise GithubError(result.stderr.strip() or "gh failed")
    return result.stdout


def viewer_login() -> str:
    """The GitHub login gh runs as. Empty when it cannot be read, so callers treat every PR as theirs."""
    try:
        return _gh("api", "user", "-q", ".login").strip()
    except GithubError:
        return ""


def find_open_pr(repo: str, branch: str) -> PullRequest:
    out = _gh(
        "pr",
        "list",
        "--repo",
        repo,
        "--head",
        branch,
        "--state",
        "open",
        "--limit",
        "1",
        "--json",
        "number,title,url,isDraft,labels,baseRefName,headRefName,reviewDecision",
    )
    found = json.loads(out)
    if not found:
        raise GithubError(f"No open PR for {branch}.")
    pr = found[0]
    return PullRequest(
        pr["number"],
        pr["title"],
        pr["url"],
        pr["isDraft"],
        [label["name"] for label in pr["labels"]],
        pr.get("baseRefName", ""),
        pr.get("headRefName", ""),
        pr.get("reviewDecision") == "APPROVED",
    )


def find_pr_by_issue(owner: str, issue_id: str) -> tuple[str, int] | None:
    """A PR in any repo of the owner whose title names the issue, for builders that work in a sibling repo."""
    out = _gh(
        "search",
        "prs",
        issue_id,
        "--owner",
        owner,
        "--match",
        "title",
        "--json",
        "number,title,repository,updatedAt",
        "--limit",
        "10",
    )
    named = [pr for pr in json.loads(out) if f"[{issue_id}]" in pr["title"]]
    if not named:
        return None
    latest = max(named, key=lambda pr: pr["updatedAt"])
    return latest["repository"]["nameWithOwner"], latest["number"]


def find_prs_by_issue(owner: str, issue_id: str) -> list[tuple[str, int]]:
    """Every PR in any repo of the owner whose title names the issue: a ticket can span street, consumer-v3 and infra."""
    out = _gh(
        "search",
        "prs",
        issue_id,
        "--owner",
        owner,
        "--author",
        "@me",
        "--match",
        "title",
        "--json",
        "number,title,repository",
        "--limit",
        "20",
    )
    return [
        (pr["repository"]["nameWithOwner"], pr["number"])
        for pr in json.loads(out)
        if f"[{issue_id}]" in pr["title"]
    ]


def get_pr(repo: str, number: int) -> PullRequest:
    out = _gh(
        "pr",
        "view",
        str(number),
        "--repo",
        repo,
        "--json",
        "number,title,url,isDraft,labels,baseRefName,headRefName,reviewDecision",
    )
    pr = json.loads(out)
    return PullRequest(
        pr["number"],
        pr["title"],
        pr["url"],
        pr["isDraft"],
        [label["name"] for label in pr["labels"]],
        pr.get("baseRefName", ""),
        pr.get("headRefName", ""),
        pr.get("reviewDecision") == "APPROVED",
    )


def add_label(repo: str, number: int, label: str) -> None:
    _gh("pr", "edit", str(number), "--repo", repo, "--add-label", label)


def close_pr(repo: str, number: int) -> None:
    """Close a PR without deleting its branch."""
    _gh("pr", "close", str(number), "--repo", repo)


def find_pr_any_state(repo: str, branch: str) -> PrState | None:
    """The latest PR (open, merged or closed) whose head is the branch."""
    out = _gh(
        "pr",
        "list",
        "--repo",
        repo,
        "--head",
        branch,
        "--state",
        "all",
        "--limit",
        "1",
        "--json",
        "number,url,headRefName,state,baseRefName,headRefOid",
    )
    found = json.loads(out)
    if not found:
        return None
    pr = found[0]
    return PrState(
        pr["number"], pr["url"], pr["headRefName"], pr["state"], pr["baseRefName"], pr["headRefOid"]
    )


def find_pr_by_number(repo: str, number: int) -> PrState | None:
    """One PR by number, whatever its head branch is called; None when it does not exist."""
    try:
        out = _gh(
            "pr",
            "view",
            str(number),
            "--repo",
            repo,
            "--json",
            "number,url,headRefName,state,baseRefName,headRefOid",
        )
    except GithubError:
        return None
    pr = json.loads(out)
    return PrState(
        pr["number"], pr["url"], pr["headRefName"], pr["state"], pr["baseRefName"], pr["headRefOid"]
    )


@dataclass(frozen=True)
class PrState:
    number: int
    url: str
    branch: str
    state: str
    base: str
    head_sha: str


PR_FEEDBACK_QUERY = """
query($owner: String!, $repo: String!, $number: Int!) {
  repository(owner: $owner, name: $repo) {
    pullRequest(number: $number) {
      number state createdAt mergedAt closedAt mergeable mergeStateStatus baseRefName isDraft headRefName headRefOid lastEditedAt additions deletions changedFiles reviewDecision body author { login }
      labels(first: 30) { nodes { name } }
      commits(last: 1) { nodes { commit { oid statusCheckRollup { state contexts(first: 100) { nodes {
        __typename
        ... on CheckRun { name status conclusion startedAt detailsUrl }
        ... on StatusContext { context state targetUrl }
      } } } } } }
      reviewThreads(first: 100) { nodes { id isResolved isOutdated path line
        comments(first: 30) { totalCount nodes { databaseId author { login __typename } body url createdAt } } } }
      comments(last: 50) { nodes { databaseId author { login __typename } body url createdAt } }
      reviews(last: 30) { nodes { databaseId author { login __typename } state body url submittedAt } }
    }
  }
}
"""


def fetch_pr_feedback(repo: str, number: int) -> dict:
    """Review threads, top-level comments and review bodies of one PR, in a single gh api call."""
    owner, name = repo.split("/", 1)
    out = _gh(
        "api",
        "graphql",
        "-f",
        f"query={PR_FEEDBACK_QUERY}",
        "-F",
        f"owner={owner}",
        "-F",
        f"repo={name}",
        "-F",
        f"number={number}",
    )
    return json.loads(out)["data"]["repository"]["pullRequest"]


def _post_json(args: list[str], body: str) -> int:
    result = subprocess.run(
        ["gh", "api", *args, "--method", "POST", "--input", "-"],
        input=json.dumps({"body": body}),
        check=False,
        capture_output=True,
        text=True,
        timeout=60,
    )
    if result.returncode != 0:
        raise GithubError(result.stderr.strip() or "gh failed")
    try:
        return int(json.loads(result.stdout).get("id", 0))
    except (ValueError, TypeError):
        return 0


def reply_to_review_comment(repo: str, number: int, comment_id: int, body: str) -> int:
    """Reply in a review thread. Returns the id of the new comment."""
    return _post_json([f"repos/{repo}/pulls/{number}/comments/{comment_id}/replies"], body)


def comment_on_pr(repo: str, number: int, body: str) -> int:
    """A top-level PR comment. Returns the id of the new comment."""
    return _post_json([f"repos/{repo}/issues/{number}/comments"], body)


RESOLVE_THREAD = (
    "mutation($id: ID!) { resolveReviewThread(input: {threadId: $id}) { thread { isResolved } } }"
)


def resolve_thread(thread_id: str) -> None:
    """Mark a review thread resolved."""
    _gh("api", "graphql", "-f", f"query={RESOLVE_THREAD}", "-F", f"id={thread_id}")


def pr_files_by_url(url: str) -> list[str] | None:
    """The paths a PR changes, or None when they cannot be read."""
    found = re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", url or "")
    if found is None:
        return None
    try:
        out = _gh(
            "pr",
            "view",
            found.group(2),
            "-R",
            found.group(1),
            "--json",
            "files",
            "--jq",
            ".files[].path",
        )
    except GithubError:
        return None
    return [line for line in out.splitlines() if line.strip()] or None


def pr_state_by_url(url: str) -> str:
    """OPEN, MERGED or CLOSED for a PR link, or "" when it cannot be read."""
    found = re.match(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)", url or "")
    if found is None:
        return ""
    try:
        return _gh(
            "pr", "view", found.group(2), "-R", found.group(1), "--json", "state", "--jq", ".state"
        ).strip()
    except GithubError:
        return ""


def pr_merge_sha(repo: str, number: int) -> str:
    """The commit a merged PR landed as, or "" when it cannot be read."""
    try:
        out = _gh(
            "pr",
            "view",
            str(number),
            "-R",
            repo,
            "--json",
            "mergeCommit",
            "--jq",
            ".mergeCommit.oid",
        )
    except GithubError:
        return ""
    return "" if out.strip() == "null" else out.strip()


def pr_label_names(repo: str, number: int) -> list[str] | None:
    """The labels on a PR, or None when they cannot be read."""
    try:
        out = _gh(
            "pr", "view", str(number), "-R", repo, "--json", "labels", "--jq", ".labels[].name"
        )
    except GithubError:
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def commit_statuses(repo: str, sha: str) -> list[dict] | None:
    """The latest status per context on a commit (CircleCI reports each job here), or None when unreadable."""
    try:
        out = _gh("api", f"repos/{repo}/commits/{sha}/status?per_page=100")
        return list(json.loads(out).get("statuses") or [])
    except (GithubError, ValueError):
        return None
