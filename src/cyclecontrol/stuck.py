"""Why an approved PR is not merging, and who can move it on.

A PR can sit approved for hours for reasons that look the same from outside: the merge bot blocked it, a stack's base
has not merged, a required check such as `branch-up-to-date` is red, or a human step (a migration approval) is
missing. Cycle names the reason from what GitHub says, acts when the fix is a builder's, and says so when it is not.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

DEFAULT_BASES = ("develop", "main", "master")
# Failures that are the builder's to fix on their own: ordinary CI, handled by the CI path, not by this one.
BUILDER_OWN_CHECKS = ("ci/circleci",)

# Who can move it on. CYCLE means Cycle does it itself, with nobody involved.
BUILDER, YOU, WAIT, CYCLE = "builder", "you", "wait", "cycle"

# Street's workflow blocks any PR labelled `DB Migration` until someone adds `Approved Migrations`.
MIGRATIONS_CHECK = "check-migrations-approved"
MIGRATIONS_LABEL = "Approved Migrations"
MIGRATION_LABEL = "DB Migration"


@dataclass(frozen=True)
class Stuck:
    reason: str
    who: str
    action: str = ""  # "", "rebase" (this builder onto its base), "rebase-base" (the base's builder onto develop)


def queued_or_blocked(state: dict[str, Any]) -> bool:
    labels = state.get("labels", [])
    return "blocked" in labels or any(
        label.lower() in ("mergequeue", "merge queue: good to go") for label in labels
    )


def diagnose(
    state: dict[str, Any] | None,
    requeue: dict[str, Any] | None = None,
    base_state: dict[str, Any] | None = None,
    base_has_builder: bool = False,
    auto_migrations: bool = False,
) -> Stuck | None:
    """The reason an approved, open PR is not merging, or None when nothing is wrong (it is moving, or not ours yet)."""
    if not state or not state.get("open") or state.get("draft") or state.get("merged"):
        return None
    if not (state.get("approved") or queued_or_blocked(state)):
        return None
    if state.get("conflicting"):
        return None  # the conflict path owns this and re-sends it until it is fixed
    base = state.get("base", "")
    stacked = bool(base) and base not in DEFAULT_BASES
    failing = [n for n in state.get("failing", []) if not n.startswith(BUILDER_OWN_CHECKS)]
    behind = [n for n in failing if "up-to-date" in n.lower()]
    other = [n for n in failing if n not in behind and n != MIGRATIONS_CHECK]
    if MIGRATIONS_CHECK in failing:
        if auto_migrations:
            return Stuck(
                f"{MIGRATIONS_CHECK} is red: Cycle adds the {MIGRATIONS_LABEL} label, as you approved it",
                CYCLE,
                "approve-migrations",
            )
        return Stuck(
            f"migrations need your approval: approve the PR and Cycle adds the {MIGRATIONS_LABEL} label",
            YOU,
        )
    if other:
        return Stuck(f"{', '.join(other)} is failing and needs a person", YOU)
    if behind:
        if stacked and base_state and (base_state.get("open") or base_state.get("open") is None):
            base_behind = any("up-to-date" in n.lower() for n in base_state.get("failing", []))
            if base_behind and base_has_builder:
                return Stuck(
                    f"base {base} is itself behind develop: it is rebased first, then this PR",
                    BUILDER,
                    "rebase-base",
                )
            if base_behind:
                return Stuck(f"base {base} is behind develop and has no builder to rebase it", YOU)
        return Stuck(
            f"{behind[0]} is red: {base or 'its base'} moved ahead of this branch",
            BUILDER,
            "rebase",
        )
    if stacked and base_state and base_state.get("open"):
        return Stuck(f"waiting for its base {base} to merge first", WAIT)
    if "blocked" in state.get("labels", []) and requeue and requeue.get("status") == "refused":
        why = "; ".join(requeue.get("reasons") or []) or "a check failed"
        return Stuck(f"Aviator blocked it and the re-queue was refused: {why}", BUILDER)
    return None


def rebase_prompt(number: int, base: str, reason: str) -> str:
    return (
        f"PR #{number} is approved but not merging: {reason}. Rebase this branch onto `origin/{base}` yourself now "
        f"(`git fetch origin {base}`, `git rebase origin/{base}`), run the touched tests, push with --force-with-lease, "
        f"then run ~/.claude/spp/requeue.sh. This is your own branch, so you do not need to ask anyone. Never touch "
        f"`{base}` itself or any other builder's branch. Check `gh pr checks {number}` shows the check green before you "
        "say it is fixed."
    )


def rebase_base_prompt(base_number: int, dependent_number: int, dependent_issue: str) -> str:
    return (
        f"PR #{base_number} (your branch) is the base of {dependent_issue}'s PR #{dependent_number}, which is approved but "
        "cannot merge because your branch is behind develop. Rebase onto `origin/develop` now, run the touched tests, push "
        "with --force-with-lease, then run ~/.claude/spp/requeue.sh. Cycle will tell the dependent builder to rebase onto "
        "your new head afterwards."
    )
