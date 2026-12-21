"""Find the checkout a builder really works in, which is not always the team's ~/code/slm-<number> path."""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

PR_REPO = re.compile(r"github\.com/([^/]+/[^/]+)/pull/\d+")
REMOTE_REPO = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")


def _git(run: Callable[..., Any], *args: str) -> str:
    try:
        result = run(["git", *args], capture_output=True, text=True, check=False, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout if result.returncode == 0 else ""


def repo_of_pr(url: str) -> str:
    """The owner/name a PR URL belongs to, or empty."""
    match = PR_REPO.search(url or "")
    return match.group(1).lower() if match else ""


def checkout_roots(run: Callable[..., Any], parents: list[Path], repo: str) -> list[Path]:
    """Main checkouts, directly under any of the parent folders, whose origin is the given GitHub repo."""
    roots: list[Path] = []
    for parent in dict.fromkeys(parents):
        try:
            children = sorted(parent.iterdir())
        except OSError:
            continue
        for child in children:
            if not (child / ".git").is_dir():
                continue
            match = REMOTE_REPO.search(
                _git(run, "-C", str(child), "remote", "get-url", "origin").strip()
            )
            if match and match.group(1).lower() == repo:
                roots.append(child)
    return roots


def worktrees_of(run: Callable[..., Any], root: Path) -> list[tuple[Path, str, str]]:
    """(path, head sha, branch) for every worktree of the repository at root."""
    found: list[tuple[Path, str, str]] = []
    path, sha, branch = None, "", ""
    for line in [*_git(run, "-C", str(root), "worktree", "list", "--porcelain").splitlines(), ""]:
        if line.startswith("worktree "):
            path, sha, branch = Path(line[len("worktree ") :]), "", ""
        elif line.startswith("HEAD "):
            sha = line[len("HEAD ") :]
        elif line.startswith("branch refs/heads/"):
            branch = line[len("branch refs/heads/") :]
        elif not line and path is not None:
            found.append((path, sha, branch))
            path = None
    return found


def locate(
    run: Callable[..., Any],
    parents: list[Path],
    pr_url: str,
    head: str,
    branch: str,
) -> Path | None:
    """The worktree of the PR's own repository sitting on the PR head, matched by branch, then by commit."""
    repo = repo_of_pr(pr_url)
    if not repo:
        return None
    roots = checkout_roots(run, parents, repo)
    trees = [t for root in roots for t in worktrees_of(run, root) if t[0] not in roots]
    if branch:
        for path, _, name in trees:
            if name == branch:
                return path
    if head:
        for path, sha, _ in trees:
            if sha and (sha.startswith(head) or head.startswith(sha)):
                return path
    return None


def locate_by_ticket(
    run: Callable[..., Any], parents: list[Path], issue_id: str, own: Path
) -> Path | None:
    """The worktree on a branch named for the ticket, for a builder that has no PR yet to find its checkout by. Every
    main checkout under the parent folders is searched, since the repo is not known before a PR exists."""
    needle = issue_id.lower()
    if not needle:
        return None
    for parent in dict.fromkeys(parents):
        try:
            children = sorted(parent.iterdir())
        except OSError:
            continue
        for child in children:
            if not (child / ".git").is_dir():
                continue
            for path, _, branch in worktrees_of(run, child):
                if path != child and path != own and needle in branch.lower().split("/")[-1]:
                    return path
    return None
