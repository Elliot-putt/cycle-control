import subprocess
from pathlib import Path

from cyclecontrol import workpath


def sh(cwd: Path, *args: str) -> None:
    subprocess.run(args, cwd=cwd, check=True, capture_output=True)


def make_repo(parent: Path, name: str, remote: str) -> Path:
    root = parent / name
    root.mkdir()
    sh(root, "git", "init", "-q", "-b", "develop")
    sh(
        root,
        "git",
        "-c",
        "user.email=a@b",
        "-c",
        "user.name=a",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    sh(root, "git", "remote", "add", "origin", remote)
    return root


def head_of(path: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "HEAD"], check=False, cwd=path, capture_output=True, text=True
    ).stdout.strip()


def test_repo_of_pr_reads_owner_and_name():
    assert (
        workpath.repo_of_pr("https://github.com/AgentSoftware/street/pull/12")
        == "agentsoftware/street"
    )
    assert workpath.repo_of_pr("") == ""


def test_finds_the_street_worktree_and_not_the_partner_platform_one(tmp_path):
    street = make_repo(tmp_path, "street", "git@github.com:AgentSoftware/street.git")
    make_repo(
        tmp_path,
        "street-partner-platform",
        "https://github.com/AgentSoftware/street-partner-platform.git",
    )
    tree = tmp_path / "street-slm-1981"
    sh(street, "git", "worktree", "add", "-q", str(tree), "-b", "slm-1981-thing")
    found = workpath.locate(
        subprocess.run,
        [tmp_path],
        "https://github.com/AgentSoftware/street/pull/9",
        head_of(tree)[:10],
        "",
    )
    assert found == tree


def test_falls_back_to_the_branch_name(tmp_path):
    street = make_repo(tmp_path, "street", "git@github.com:AgentSoftware/street.git")
    tree = tmp_path / "elsewhere"
    sh(street, "git", "worktree", "add", "-q", str(tree), "-b", "slm-1864-x")
    found = workpath.locate(
        subprocess.run,
        [tmp_path],
        "https://github.com/AgentSoftware/street/pull/9",
        "deadbeef00",
        "slm-1864-x",
    )
    assert found == tree


def test_nothing_found_when_no_checkout_has_the_pr_repo(tmp_path):
    make_repo(
        tmp_path,
        "street-partner-platform",
        "https://github.com/AgentSoftware/street-partner-platform.git",
    )
    assert (
        workpath.locate(
            subprocess.run, [tmp_path], "https://github.com/AgentSoftware/street/pull/9", "abc", "b"
        )
        is None
    )


def test_finds_a_worktree_by_ticket_when_there_is_no_pr_yet(tmp_path):
    street = make_repo(tmp_path, "street", "git@github.com:AgentSoftware/street.git")
    own = tmp_path / "slm-2665"
    tree = tmp_path / "street-wt"
    sh(street, "git", "worktree", "add", "-q", str(tree), "-b", "feature/slm-2665-street")
    other = tmp_path / "street-other"
    sh(street, "git", "worktree", "add", "-q", str(other), "-b", "feature/slm-2666-else")
    found = workpath.locate_by_ticket(subprocess.run, [tmp_path], "SLM-2665", own)
    assert found is not None and found.resolve() == tree.resolve()
    assert workpath.locate_by_ticket(subprocess.run, [tmp_path], "SLM-9999", own) is None
    assert workpath.locate_by_ticket(subprocess.run, [tmp_path], "", own) is None
