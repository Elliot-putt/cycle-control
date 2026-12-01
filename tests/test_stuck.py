"""An approved PR that is not merging gets a named reason, and the fix goes to whoever can do it."""

from cyclecontrol.stuck import BUILDER, WAIT, YOU, diagnose, rebase_prompt


def pr(**over):
    return {
        "open": True,
        "draft": False,
        "merged": False,
        "approved": True,
        "conflicting": False,
        "base": "develop",
        "failing": [],
        "labels": ["Merge Queue: Good to Go"],
        **over,
    }


def test_a_pr_that_is_moving_has_no_reason():
    assert diagnose(pr()) is None
    assert diagnose(pr(open=False)) is None
    assert diagnose(pr(draft=True)) is None
    assert diagnose(pr(approved=False, labels=[])) is None


def test_a_conflict_is_left_to_the_conflict_path():
    assert diagnose(pr(conflicting=True, failing=["branch-up-to-date"])) is None


def test_branch_up_to_date_red_means_the_builder_rebases_onto_its_base():
    found = diagnose(pr(base="feature/slm-1903", failing=["branch-up-to-date"]))
    assert (found.who, found.action) == (BUILDER, "rebase")
    assert "feature/slm-1903" in found.reason


def test_a_base_that_is_itself_behind_is_rebased_first_by_its_own_builder():
    base = pr(base="develop", failing=["branch-up-to-date"])
    found = diagnose(pr(base="feature/a", failing=["branch-up-to-date"]), None, base, True)
    assert (found.who, found.action) == (BUILDER, "rebase-base")
    nobody = diagnose(pr(base="feature/a", failing=["branch-up-to-date"]), None, base, False)
    assert nobody.who == YOU and nobody.action == ""


def test_a_failing_check_only_a_person_can_clear_is_yours():
    found = diagnose(pr(failing=["check-security-signoff"]))
    assert found.who == YOU and "check-security-signoff" in found.reason


def test_ordinary_ci_failures_are_the_ci_path_s_not_this_one():
    assert diagnose(pr(failing=["ci/circleci: test-php"])) is None


def test_a_stacked_pr_waits_for_its_open_base():
    found = diagnose(pr(base="feature/a"), None, pr(approved=False), True)
    assert found.who == WAIT


def test_a_blocked_pr_whose_requeue_was_refused_says_why():
    found = diagnose(
        pr(labels=["blocked"]), {"status": "refused", "reasons": ["2 thread(s) have no reply"]}
    )
    assert found.who == BUILDER and "2 thread(s) have no reply" in found.reason


def test_the_rebase_prompt_tells_the_builder_it_may_and_what_never_to_touch():
    text = rebase_prompt(7, "feature/a", "x")
    assert "origin/feature/a" in text and "do not need to ask" in text and "requeue.sh" in text


def test_the_migration_check_is_cycle_s_when_you_approved_and_yours_when_you_have_not():
    red = pr(failing=["check-migrations-approved"], labels=["DB Migration", "mergequeue"])
    auto = diagnose(red, auto_migrations=True)
    assert (auto.who, auto.action) == ("cycle", "approve-migrations")
    waiting = diagnose(red)
    assert waiting.who == YOU and "Approved Migrations" in waiting.reason
