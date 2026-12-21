"""The post-merge regression check of a merged Street Partner Platform PR, read from GitHub and kept on the session.

After a merge to develop, CircleCI deploys and then a job named `fire-regression-e2e` starts a cloud agent that
labels the PR with its verdict. Cycle only watches: it never fires, retries or fixes anything.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime
from typing import Any, Protocol

from cyclecontrol import github

REPO = "AgentSoftware/street-partner-platform"
BASE = "develop"
JOB = "ci/circleci: fire-regression-e2e"
CIRCLE_PREFIX = "ci/circleci: "
DEPLOY_PREFIXES = ("deploy_staging", "migrate_staging")
CODE_PATHS = ("app/", "resources/", "routes/", "database/", "config/")
LABEL_PREFIX = "regression:"
VERDICT_LABELS = {
    "regression: passed": "passed",
    "regression: failed": "failed",
    "regression: skipped": "skipped",
    "regression: could not test": "could_not_test",
}
POLL_SECONDS = 60
WAIT_SECONDS = 20 * 60
DEPLOY_LIMIT_SECONDS = 90 * 60
LABELS_LIVE_FROM = datetime.fromisoformat("2026-12-21T16:13:00+00:00").timestamp()
VERSION = 2
SETTLED = (
    "untracked",
    "pipeline_failed",
    "skipped_no_code",
    "passed",
    "failed",
    "skipped",
    "could_not_test",
    "no_verdict",
)
PROBLEMS = ("pipeline_failed", "failed", "could_not_test", "no_verdict")
WAITING = ("deploying", "awaiting")
QUIET = ("skipped_no_code", "skipped")
PRIORITY = (*PROBLEMS, *WAITING, "passed", *QUIET)
COMMENT_AREA = "#issue-comment-box"


class Reader(Protocol):
    def merge_sha(self, repo: str, number: int) -> str: ...
    def statuses(self, repo: str, sha: str) -> list[dict] | None: ...
    def labels(self, repo: str, number: int) -> list[str] | None: ...
    def changed_files(self, repo: str, number: int) -> list[str] | None: ...


class GithubReader:
    """The real reads, through the gh CLI."""

    def merge_sha(self, repo: str, number: int) -> str:
        return github.pr_merge_sha(repo, number)

    def statuses(self, repo: str, sha: str) -> list[dict] | None:
        return github.commit_statuses(repo, sha)

    def labels(self, repo: str, number: int) -> list[str] | None:
        return github.pr_label_names(repo, number)

    def changed_files(self, repo: str, number: int) -> list[str] | None:
        return github.pr_files_by_url(f"https://github.com/{repo}/pull/{number}")


def is_tracked(repo: str, base: str) -> bool:
    """Only PRs merged into develop of the Partner Platform have a regression run; Street and consumer-v3 never do."""
    return repo.lower() == REPO.lower() and base == BASE


def has_code(files: list[str]) -> bool:
    return any(path.startswith(CODE_PATHS) for path in files)


def _epoch(stamp: str, fallback: float) -> float:
    try:
        return datetime.fromisoformat(stamp).timestamp()
    except ValueError:
        return fallback


def new_record(repo: str, number: int, now: float = 0.0) -> dict[str, Any]:
    return {
        "v": VERSION,
        "startedAt": now,
        "repo": repo,
        "number": number,
        "url": f"https://github.com/{repo}/pull/{number}",
        "state": "deploying",
        "sha": "",
        "jobUrl": "",
        "readyAt": 0.0,
        "checkedAt": 0.0,
        "code": None,
        "reason": "",
        "notified": False,
    }


def due(record: dict[str, Any], now: float) -> bool:
    return record["state"] not in SETTLED and now - float(record["checkedAt"]) >= POLL_SECONDS


def advance(record: dict[str, Any], reader: Reader, now: float) -> None:
    """Move one record on by what GitHub says now. An unreadable answer changes nothing and is tried again."""
    repo, number = record["repo"], int(record["number"])
    record["checkedAt"] = now
    if not record["sha"]:
        record["sha"] = reader.merge_sha(repo, number)
        if not record["sha"]:
            return
    statuses = reader.statuses(repo, record["sha"])
    if statuses is None:
        return
    pipeline = [s for s in statuses if str(s.get("context", "")).startswith(CIRCLE_PREFIX)]
    job = next((s for s in pipeline if s["context"] == JOB), None)
    if job is None or job.get("state") != "success":
        record["jobUrl"] = str((job or {}).get("target_url") or record["jobUrl"])
        broken = [
            s
            for s in pipeline
            if s.get("state") in ("failure", "error")
            and str(s["context"])[len(CIRCLE_PREFIX) :].startswith(
                (*DEPLOY_PREFIXES, JOB[len(CIRCLE_PREFIX) :])
            )
        ]
        if broken:
            record["state"] = "pipeline_failed"
            record["jobUrl"] = str(broken[0].get("target_url") or record["jobUrl"])
            name = str(broken[0]["context"])[len(CIRCLE_PREFIX) :]
            record["reason"] = (
                f"The staging deploy failed at {name}, so no regression check will run."
            )
        elif now - float(record["startedAt"]) > DEPLOY_LIMIT_SECONDS:
            record["state"] = "pipeline_failed"
            record["reason"] = (
                "The staging deploy did not finish within 90 minutes, so no regression check ran."
            )
        else:
            record["state"] = "deploying"
        return
    record["jobUrl"] = str(job.get("target_url") or record["jobUrl"])
    if not record["readyAt"]:
        record["readyAt"] = _epoch(str(job.get("updated_at") or ""), now)
    if float(record["readyAt"]) < LABELS_LIVE_FROM:
        record["state"] = "untracked"
        return
    if record["code"] is None:
        files = reader.changed_files(repo, number)
        if files is None:
            return
        record["code"] = has_code(files)
    if not record["code"]:
        record["state"] = "skipped_no_code"
        record["reason"] = "The merge changed no code, so no regression check ran."
        return
    labels = reader.labels(repo, number)
    if labels is None:
        return
    verdict = next((VERDICT_LABELS[x] for x in labels if x in VERDICT_LABELS), None)
    if verdict:
        record["state"] = verdict
        record["reason"] = {
            "failed": "The regression check failed after the merge. It commented on the PR and raised a Linear issue.",
            "could_not_test": "The regression check could not test this change.",
        }.get(verdict, "")
    elif now - float(record["readyAt"]) > WAIT_SECONDS:
        record["state"] = "no_verdict"
        record["reason"] = (
            "No regression verdict was labelled on the PR 20 minutes after the deploy finished."
        )
    else:
        record["state"] = "awaiting"


def sweep(
    records_of: Callable[[str], dict[str, dict[str, Any]]],
    wanted: list[tuple[str, str, int, str]],
    reader: Reader,
    announce: Callable[[str, str], None],
    now: float | None = None,
) -> list[str]:
    """Advance every due record of the merged PRs in `wanted` (ticket, repo, number, base). Returns the tickets changed."""
    now = time.time() if now is None else now
    changed: list[str] = []
    for ticket, repo, number, base in wanted:
        if not is_tracked(repo, base):
            continue
        records = records_of(ticket)
        url = f"https://github.com/{repo}/pull/{number}"
        record = records.get(url)
        if record is None or record.get("v") != VERSION:
            record = records[url] = new_record(repo, number, now)
            changed.append(ticket)
        if not due(record, now):
            continue
        advance(record, reader, now)
        changed.append(ticket)
        if record["state"] in PROBLEMS and not record["notified"]:
            record["notified"] = True
            announce(f"{ticket} needs you: {headline(record)}", f"PR #{number}: {record['reason']}")
    return list(dict.fromkeys(changed))


def headline(record: dict[str, Any]) -> str:
    return {
        "pipeline_failed": "Merge pipeline failed",
        "failed": "Regression check failed",
        "could_not_test": "Regression check could not test",
        "no_verdict": "No regression verdict",
    }.get(record["state"], "")


def summarise(records: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """What the board shows for a ticket: its worst PR. kind is problem, awaiting, passed or quiet."""
    shown = [r for r in records.values() if r["state"] in PRIORITY]
    if not shown:
        return None
    worst = min(shown, key=lambda r: PRIORITY.index(r["state"]))
    state = worst["state"]
    kind = (
        "problem"
        if state in PROBLEMS
        else "awaiting"
        if state in WAITING
        else "passed"
        if state == "passed"
        else "quiet"
    )
    links = []
    if kind == "problem":
        if worst["jobUrl"]:
            links.append({"label": "CircleCI job", "url": worst["jobUrl"]})
        links.append({"label": "PR", "url": worst["url"]})
        if state == "failed":
            links.append({"label": "PR comments", "url": worst["url"] + COMMENT_AREA})
    return {
        "state": state,
        "kind": kind,
        "headline": headline(worst),
        "reason": worst["reason"],
        "number": worst["number"],
        "links": links,
    }
