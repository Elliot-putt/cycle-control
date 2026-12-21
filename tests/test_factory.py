import json
from types import SimpleNamespace

from cyclecontrol.config import Settings
from cyclecontrol.factory import (
    EDIT_TOOLS,
    Factory,
    FactoryState,
    handover_comment,
    read_result,
    read_state,
    write_state,
)
from cyclecontrol.sessions import flags_of, stage_argv


class FakePty:
    def __init__(self, alive=False, last_output=0.0):
        self.alive = alive
        self.last_output = last_output

    def is_alive(self):
        return self.alive


class FakeSessions:
    def __init__(self, sessions):
        self._sessions = sessions
        self.calls = []
        self.resume_notes = []

    def all(self):
        return list(self._sessions)

    def start_stage(self, issue_id, role, agent, prompt, disallowed=(), round=0, resume_note=""):
        self.calls.append(("start_stage", role, agent, disallowed, prompt))
        self.resume_notes.append(resume_note)
        self._sessions[0].pty = FakePty(alive=True, last_output=0)
        self._sessions[0].stage = role

    def end_stage(self, issue_id):
        self.calls.append(("end_stage",))
        self._sessions[0].pty = FakePty()

    def persist_stage(self, issue_id, stage):
        self.calls.append(("persist", stage))

    def wake(self, issue_id, prompt="", ignore_cap=False):
        self.calls.append(("wake", prompt))
        return "started"

    def flag_attention(self, issue_id, message):
        self.calls.append(("attention", message))


def make(tmp_path, phase="human", alive=False):
    git_dir = tmp_path / "git"
    git_dir.mkdir()
    session = SimpleNamespace(
        issue=SimpleNamespace(id="SLM-1", title="Thing", url="https://l/SLM-1", branch="b"),
        worktree=tmp_path,
        git_dir=git_dir,
        base="develop",
        factory=True,
        stage="build",
        finished=False,
        stopped=False,
        pty=FakePty(alive=alive, last_output=0),
        progress=lambda: SimpleNamespace(phase=phase, pr_url="https://github.com/o/r/pull/9"),
    )
    return session


def pr(ci="SUCCESS", head="abc1234567", **extra):
    status = {"open": True, "ci": ci, "head": head, "conflicting": False, "draft": False, **extra}
    return {
        "hasPr": True,
        "status": status,
        "prs": [{"url": "https://github.com/o/r/pull/9"}],
    }


def settings(**kw):
    return Settings(factory=True, linear_api_key="x", **kw)


def build(tmp_path, view, clock=lambda: 1000.0, **kw):
    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(settings(**kw), sessions, lambda s: view["v"], clock)
    return session, sessions, factory


def write_result(session, verdict, at, findings="", summary="s", role="review"):
    (session.git_dir / "spp-stage.json").write_text(
        json.dumps(
            {
                "role": role,
                "verdict": verdict,
                "summary": summary,
                "findings": findings,
                "head": "h",
                "at": at,
            }
        )
    )


def test_review_starts_when_ci_green_and_builder_idle(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view)
    acted = factory.tick()
    assert acted == ["SLM-1: review round 1 started"]
    call = sessions.calls[0]
    assert call[:4] == ("start_stage", "review", "spp-reviewer", EDIT_TOOLS)
    assert "round 1" in call[4] and "pull/9" in call[4]
    state = read_state(session.git_dir)
    assert (state.stage, state.round, state.review_head) == ("review", 1, "abc1234567")


def test_review_waits_for_green_ci_and_an_idle_builder(tmp_path):
    view = {"v": pr(ci="PENDING")}
    session, sessions, factory = build(tmp_path, view)
    assert factory.tick() == []
    view["v"] = pr()
    session.pty = FakePty(alive=True, last_output=990.0)
    assert factory.tick() == []
    session.progress = lambda: SimpleNamespace(phase="execute", pr_url="")
    session.pty = FakePty()
    assert factory.tick() == []
    assert sessions.calls == []


def test_findings_go_back_to_builder_then_review_waits_for_a_new_head(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view)
    factory.tick()
    findings = tmp_path / "f.md"
    findings.write_text("blocking: a.php:1 bad")
    write_result(session, "changes", 2000.0, str(findings), "one blocker")
    assert factory.tick() == ["SLM-1: findings sent to builder from review, round 1"]
    assert ("end_stage",) in sessions.calls
    wake = next(c for c in sessions.calls if c[0] == "wake")
    assert str(findings) in wake[1]
    state = read_state(session.git_dir)
    assert state.awaiting_fix and state.clean == 0 and session.stage == "build"
    sessions.calls.clear()
    assert factory.tick() == []
    view["v"] = pr(head="def7654321")
    assert factory.tick() == ["SLM-1: review round 2 started"]
    assert "blocking: a.php:1 bad" in sessions.calls[0][4]


def test_disputed_findings_get_reviewed_again_without_a_push(tmp_path):
    now = {"t": 1000.0}
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view, clock=lambda: now["t"])
    factory.tick()
    write_result(session, "changes", 1500.0, "", "x")
    now["t"] = 2000.0
    factory.tick()
    sessions.calls.clear()
    now["t"] = 2100.0
    assert factory.tick() == []
    now["t"] = 2400.0
    assert factory.tick() == ["SLM-1: review round 2 started"]


def clean_review(session, factory, view):
    factory.tick()
    write_result(session, "pass", 2000.0)
    factory.tick()
    factory.tick()
    write_result(session, "pass", 3000.0)
    return factory.tick()


def test_two_clean_rounds_hand_to_intent(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view)
    assert clean_review(session, factory, view) == ["SLM-1: intent started"]
    assert session.stage == "intent"
    call = [c for c in sessions.calls if c[0] == "start_stage"][-1]
    assert call[1:4] == ("intent", "spp-intent-reviewer", EDIT_TOOLS)
    assert "Ticket description" in call[4] and "done intent pass" in call[4]


def test_the_whole_pipeline_ends_with_a_hand_over_to_the_human(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view)
    clean_review(session, factory, view)
    write_result(session, "pass", 4000.0, role="intent")
    assert factory.tick() == ["SLM-1: blast started"]
    assert session.stage == "blast"
    assert [c for c in sessions.calls if c[0] == "start_stage"][-1][2] == "spp-tripwire"
    write_result(session, "pass", 5000.0, role="blast")
    assert factory.tick() == ["SLM-1: security started"]
    assert [c for c in sessions.calls if c[0] == "start_stage"][-1][2] == "spp-security-reviewer"
    write_result(session, "pass", 6000.0, role="security")
    assert factory.tick() == ["SLM-1: every check passed, ready for human"]
    assert session.stage == "human"
    assert read_state(session.git_dir).stage == "human"
    assert factory.tick() == []


def test_findings_from_a_later_stage_go_to_the_builder_and_restart_at_review(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view)
    clean_review(session, factory, view)
    findings = tmp_path / "i.md"
    findings.write_text("blocking: ticket asks for X, missing")
    write_result(session, "changes", 4000.0, str(findings), "X missing", role="intent")
    assert factory.tick() == ["SLM-1: findings sent to builder from intent, round 2"]
    wake = [c for c in sessions.calls if c[0] == "wake"][-1]
    assert str(findings) in wake[1] and "intent reviewer" in wake[1]
    state = read_state(session.git_dir)
    assert state.awaiting_fix and state.clean == 0 and session.stage == "build"
    view["v"] = pr(head="fixed00001")
    assert factory.tick() == ["SLM-1: review round 3 started"]


def test_a_push_during_a_later_stage_starts_again_from_review(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    clean_review(session, factory, view)
    view["v"] = pr(head="otherhead1")
    assert factory.tick() == ["SLM-1: branch moved during intent, starting again from review"]
    assert session.stage == "build" and read_state(session.git_dir).clean == 0
    assert factory.tick() == ["SLM-1: review round 3 started"]


def test_red_ci_during_security_drops_it_without_losing_review_rounds(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    clean_review(session, factory, view)
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    write_result(session, "pass", 5000.0, role="blast")
    factory.tick()
    view["v"] = pr(ci="FAILURE")
    assert factory.tick() == ["SLM-1: CI red, security dropped"]
    assert read_state(session.git_dir).round == 2


def test_a_security_escalation_stops_the_factory(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    clean_review(session, factory, view)
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    write_result(session, "pass", 5000.0, role="blast")
    factory.tick()
    write_result(session, "escalate", 6000.0, summary="token may be logged", role="security")
    out = factory.tick()
    assert out[0].startswith("SLM-1: escalated") and "token may be logged" in out[0]
    assert session.stage == "escalated"


def test_a_finding_resets_the_clean_streak(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    write_result(session, "pass", 2000.0)
    factory.tick()
    factory.tick()
    write_result(session, "changes", 3000.0, "", "late find")
    factory.tick()
    assert read_state(session.git_dir).clean == 0


def test_escalates_after_the_round_cap(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view, factory_max_rounds=1)
    factory.tick()
    write_result(session, "changes", 2000.0, "", "still wrong")
    out = factory.tick()
    assert out[0].startswith("SLM-1: escalated")
    assert session.stage == "escalated"
    assert any(c[0] == "attention" for c in sessions.calls)


def test_reviewer_escalate_verdict_stops_the_factory(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    write_result(session, "escalate", 2000.0, "", "needs a person")
    assert factory.tick()[0].startswith("SLM-1: escalated")


def test_red_ci_during_review_drops_the_round(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    view["v"] = pr(ci="FAILURE")
    assert factory.tick() == ["SLM-1: CI red, review dropped"]
    state = read_state(session.git_dir)
    assert state.round == 0 and state.stage == "build" and session.stage == "build"
    view["v"] = pr(head="newhead0001")
    assert factory.tick() == ["SLM-1: review round 1 started"]


def test_a_reviewer_that_dies_is_restarted_twice_then_escalated(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    session.pty = FakePty(alive=False)
    assert factory.tick() == ["SLM-1: review restarted"]
    session.pty = FakePty(alive=False)
    assert factory.tick() == ["SLM-1: review restarted"]
    session.pty = FakePty(alive=False)
    assert factory.tick()[0].startswith("SLM-1: escalated")


def test_a_live_reviewer_with_no_verdict_is_left_alone(tmp_path):
    view = {"v": pr()}
    _session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    assert factory.tick() == []


def test_non_factory_sessions_are_ignored(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    session.factory = False
    assert factory.tick() == []
    assert factory.view(session) == {"enabled": False}


def test_stale_or_foreign_results_are_ignored(tmp_path):
    git_dir = tmp_path
    (git_dir / "spp-stage.json").write_text(
        json.dumps({"role": "review", "verdict": "pass", "at": 100.0})
    )
    assert read_result(git_dir, "review", 200.0) is None
    assert read_result(git_dir, "intent", 0.0) is None
    (git_dir / "spp-stage.json").write_text("not json")
    assert read_result(git_dir, "review", 0.0) is None


def test_state_round_trips(tmp_path):
    state = FactoryState(stage="review", round=3, clean=1)
    state.log("x")
    write_state(tmp_path, state)
    again = read_state(tmp_path)
    assert (again.stage, again.round, again.clean, again.history[0]["event"]) == (
        "review",
        3,
        1,
        "x",
    )


def test_stage_argv_turns_edit_tools_off():
    argv = stage_argv(Settings(linear_api_key="x"), "spp-reviewer", "go", EDIT_TOOLS)
    assert argv[:3] == ["claude", "--agent", "spp-reviewer"]
    assert argv[-2:] == ["--disallowedTools", "Edit,Write,MultiEdit,NotebookEdit"]
    assert argv[argv.index("go") + 1] == "--disallowedTools"


def test_factory_flags_persist():
    session = SimpleNamespace(
        label_done=False,
        slack_link="",
        labelled=[],
        slack_links={},
        approved=False,
        finished=False,
        finished_at=0,
        stack="",
        origin="",
        memory_kill_handled="",
        memory_nudges=0,
        memory_nudge_phase="",
        memory_escalated=False,
        factory=True,
        stage="review",
        builder_session_id="abc",
        work_path="",
        report={},
        regression={},
    )
    flags = flags_of(session)
    assert (flags["factory"], flags["stage"], flags["builderSessionId"]) == (True, "review", "abc")


def test_an_escalation_is_passed_to_the_chief_of_staff_and_retry_restarts_at_review(tmp_path):
    view = {"v": pr()}
    session = make(tmp_path)
    sessions = FakeSessions([session])
    heard = []
    factory = Factory(
        settings(),
        sessions,
        lambda s: view["v"],
        lambda: 1000.0,
        on_escalate=lambda s, reason: heard.append((s.issue.id, reason)),
    )
    factory.tick()
    write_result(session, "escalate", 2000.0, summary="token may be logged")
    factory.tick()
    assert heard == [("SLM-1", "token may be logged")]
    assert session.stage == "escalated"
    assert factory.retry(session, "flaky") == "retrying from review"
    state = read_state(session.git_dir)
    assert (state.stage, state.round, state.clean, state.extra_rounds) == ("build", 1, 0, 5)
    assert session.stage == "build"
    assert factory.tick() == ["SLM-1: review round 2 started"]


def test_a_declined_finding_that_comes_back_on_an_unchanged_head_goes_to_the_chief_of_staff(
    tmp_path,
):
    now = {"t": 1000.0}
    view = {"v": pr()}
    session = make(tmp_path)
    sessions = FakeSessions([session])
    heard = []
    factory = Factory(
        settings(),
        sessions,
        lambda s: view["v"],
        lambda: now["t"],
        on_escalate=lambda s, reason: heard.append(reason),
    )
    factory.tick()
    write_result(session, "changes", 1500.0, "", "thin Action")
    factory.tick()
    handoff = session.git_dir / "spp-handoff"
    handoff.mkdir()
    (handoff / "notes-builder.md").write_text("Declined: the ticket says reuse the Action.\n")
    now["t"] = 2000.0
    assert factory.tick() == ["SLM-1: review round 2 started"]
    assert "Declined: the ticket says reuse the Action." in sessions.calls[-1][4]
    write_result(session, "changes", 2500.0, "", "thin Action again")
    out = factory.tick()
    assert out[0].startswith("SLM-1: escalated")
    assert "declined a finding and pushed nothing" in heard[0]
    assert "Declined: the ticket says reuse the Action." in heard[0]


def test_a_retry_keeps_the_rounds_raises_the_cap_and_passes_the_ruling_to_the_reviewer(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view, factory_max_rounds=2)
    factory.tick()
    write_result(session, "changes", 2000.0, "", "x")
    factory.tick()
    assert factory.retry(session, "stuck", "Keep the Action; the ticket asks for it.") == (
        "retrying from review"
    )
    state = read_state(session.git_dir)
    assert (state.round, state.extra_rounds, state.same_head) == (1, 2, 0)
    assert factory.view(session)["maxRounds"] == 4
    assert factory.tick() == ["SLM-1: review round 2 started"]
    assert "Keep the Action; the ticket asks for it." in sessions.calls[-1][4]
    assert "do not raise these again" in sessions.calls[-1][4]


def commenting(tmp_path, view, fail=0):
    posted = []
    left = {"fail": fail}

    def post(session, pr_url, body):
        if left["fail"] > 0:
            left["fail"] -= 1
            raise RuntimeError("gh down")
        posted.append((pr_url, body))

    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(settings(), sessions, lambda s: view["v"], lambda: 1000.0, post_comment=post)
    return session, factory, posted


def fix_round(session, factory, view, tmp_path):
    factory.tick()
    findings = tmp_path / "f.md"
    findings.write_text(
        "blocking: a.php:1 missing auth check\nminor: b.php:2 rename x\n- minor: c.php:3 typo\n"
    )
    write_result(session, "changes", 2000.0, str(findings), "three")
    factory.tick()
    (session.git_dir / "spp-handoff").mkdir()
    (session.git_dir / "spp-handoff" / "notes-builder.md").write_text("rename x is fine as it is\n")
    view["v"] = pr(head="def7654321")
    factory.tick()


def test_a_fix_landing_posts_one_short_comment_once(tmp_path):
    view = {"v": pr()}
    session, factory, posted = commenting(tmp_path, view)
    fix_round(session, factory, view, tmp_path)
    assert len(posted) == 1
    url, body = posted[0]
    assert url.endswith("pull/9")
    assert "Review round 1 (Reviewer): changes requested" in body
    assert "3 findings (1 blocking, 2 minor)" in body
    assert "missing auth check" in body and "Disputed: rename x is fine" in body
    assert len(body.splitlines()) <= 8
    factory.tick()
    factory.tick()
    assert len(posted) == 1
    state = read_state(session.git_dir)
    assert state.pending_comments == [] and len(state.posted_comments) == 1


def test_a_failed_post_is_retried_next_tick_and_never_breaks_the_tick(tmp_path):
    view = {"v": pr()}
    session, factory, posted = commenting(tmp_path, view, fail=1)
    fix_round(session, factory, view, tmp_path)
    assert posted == []
    assert len(read_state(session.git_dir).pending_comments) == 1
    factory.tick()
    assert len(posted) == 1
    factory.tick()
    assert len(posted) == 1


def test_a_post_that_keeps_failing_is_dropped_after_a_few_tries(tmp_path):
    view = {"v": pr()}
    session, factory, posted = commenting(tmp_path, view, fail=99)
    fix_round(session, factory, view, tmp_path)
    for _ in range(5):
        factory.tick()
    state = read_state(session.git_dir)
    assert posted == [] and state.pending_comments == []
    assert len(state.posted_comments) == 1


def test_a_restart_does_not_post_the_same_round_twice(tmp_path):
    view = {"v": pr()}
    session, factory, posted = commenting(tmp_path, view)
    fix_round(session, factory, view, tmp_path)
    again = Factory(
        settings(),
        FakeSessions([session]),
        lambda s: view["v"],
        lambda: 1000.0,
        post_comment=lambda s, u, b: posted.append((u, b)),
    )
    state = read_state(session.git_dir)
    again._fix_comment(session, state)
    again._flush_comments(session)
    assert len(posted) == 1


def test_the_hand_over_posts_a_final_comment(tmp_path):
    view = {"v": pr()}
    session, factory, posted = commenting(tmp_path, view)
    clean_review(session, factory, view)
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    write_result(session, "pass", 5000.0, role="blast")
    factory.tick()
    write_result(session, "pass", 6000.0, role="security")
    factory.tick()
    factory.tick()
    assert len(posted) == 1
    assert posted[0][1] == (
        "**Factory checks passed:** Review 2 clean rounds, Intent ✓, Blast radius ✓, Security ✓. "
        "Ready for human review."
    )


def overrides_in(tmp_path):
    path = tmp_path / "factory" / "overrides.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def test_a_ruling_on_a_dispute_is_logged_as_an_override(tmp_path):
    view = {"v": pr()}
    session, _, factory = build(tmp_path, view, factory_dir=str(tmp_path / "factory"))
    factory.tick()
    write_result(session, "changes", 2000.0, "", "x")
    factory.tick()
    factory.retry(session, "flaky")
    assert overrides_in(tmp_path) == []
    factory.retry(session, "stuck", "Keep the Action.")
    [entry] = overrides_in(tmp_path)
    assert (entry["kind"], entry["ticket"], entry["decided"]) == (
        "dispute_ruling",
        "SLM-1",
        "Keep the Action.",
    )
    assert entry["stage_said"] == "stuck"


def test_approving_while_a_stage_is_open_is_logged_and_approving_after_hand_off_is_not(tmp_path):
    view = {"v": pr()}
    session, _, factory = build(tmp_path, view, factory_dir=str(tmp_path / "factory"))
    factory.tick()
    assert factory.note_early_approval(session) is True
    [entry] = overrides_in(tmp_path)
    assert entry["kind"] == "early_approval"
    assert entry["who"] == "elliot"
    assert entry["stage_said"].startswith("review:")
    state = read_state(session.git_dir)
    state.stage = "human"
    write_state(session.git_dir, state)
    assert factory.note_early_approval(session) is False
    assert len(overrides_in(tmp_path)) == 1


def test_a_pr_with_no_checks_at_all_starts_review_once_the_builder_has_handed_over(tmp_path):
    view = {"v": pr(ci="")}
    session, sessions, factory = build(tmp_path, view)
    session.progress = lambda: SimpleNamespace(phase="execute", pr_url="")
    assert factory.tick() == [] and sessions.calls == []
    session.progress = lambda: SimpleNamespace(phase="human", pr_url="")
    assert factory.tick() == ["SLM-1: review round 1 started"]


def escalate(tmp_path, view):
    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(settings(), sessions, lambda s: view["v"], lambda: 1000.0)
    factory.tick()
    write_result(session, "escalate", 2000.0, summary="needs a decision")
    factory.tick()
    assert session.stage == "escalated"
    return session, sessions, factory


def test_a_stopped_ticket_resumes_itself_once_the_builder_pushes_a_new_commit(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = escalate(tmp_path, view)
    assert factory.tick() == []
    view["v"] = pr(head="def7654321", ci="FAILURE")
    assert factory.tick() == []
    view["v"] = pr(head="def7654321")
    assert factory.tick() == ["SLM-1: resumed after a new commit"]
    state = read_state(session.git_dir)
    assert state.stage == "build" and state.auto_resumes == 1
    assert factory.tick() == ["SLM-1: review round 2 started"]


def test_a_stopped_ticket_does_not_resume_by_itself_more_than_twice(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = escalate(tmp_path, view)
    state = read_state(session.git_dir)
    state.auto_resumes = 2
    write_state(session.git_dir, state)
    view["v"] = pr(head="def7654321")
    assert factory.tick() == []
    assert session.stage == "escalated"


def test_the_chiefs_answer_puts_a_stopped_ticket_back_at_review_and_only_then(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = escalate(tmp_path, view)
    assert factory.resume_after_answer(session, "Backfill ran on every environment.") is True
    assert read_state(session.git_dir).stage == "build"
    assert factory.resume_after_answer(session, "again") is False


def test_waking_the_mac_nudges_a_live_stage_with_no_verdict_and_a_builder_fixing_findings(
    tmp_path,
):
    view = {"v": pr()}
    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(settings(), sessions, lambda s: view["v"], lambda: 1000.0)
    sent = []
    session.send = lambda text="", key="": sent.append(text)
    factory.tick()
    session.pty = FakePty(alive=True, last_output=0)
    session.stage_live = True
    assert factory.wake_stages() == ["SLM-1 (review)"]
    assert "stage.sh done review" in sent[0]
    assert factory.wake_stages({"SLM-1"}) == []
    write_result(session, "pass", 5000.0)
    assert factory.wake_stages() == []
    state = read_state(session.git_dir)
    state.stage, state.awaiting_fix = "build", True
    write_state(session.git_dir, state)
    session.stage, session.stage_live = "build", False
    assert factory.wake_stages() == ["SLM-1 (build)"]
    assert "findings" in sent[-1]
    session.pty = FakePty(alive=False)
    assert factory.wake_stages() == []


def test_a_stage_that_cycle_put_to_sleep_is_restarted_without_counting_against_the_reviewer(
    tmp_path,
):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    for _ in range(4):
        session.pty = FakePty(alive=False)
        session.asleep = True
        assert factory.tick() == ["SLM-1: review restarted"]
    state = read_state(session.git_dir)
    assert state.cycle_restarts == 4 and state.reviewer_restarts == 0


def start_later_stage(tmp_path, view, files=None, **kw):
    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(settings(**kw), sessions, lambda s: view["v"], lambda: 1000.0, files_of=files)
    clean_review(session, factory, view)
    return session, sessions, factory


def test_non_runtime_and_sensitive_paths_are_told_apart():
    from cyclecontrol.factory import non_runtime_only, touches_sensitive

    assert non_runtime_only(
        ["tests/Unit/FooTest.php", "docs/a.md", ".circleci/config.yml", "justfile"]
    )
    assert not non_runtime_only(["tests/Unit/FooTest.php", "app/Services/Foo.php"])
    assert not non_runtime_only(None) and not non_runtime_only([])
    assert touches_sensitive(["app/Http/Middleware/Authenticate.php"])
    assert touches_sensitive(["composer.lock"]) and touches_sensitive(["routes/api.php"])
    assert not touches_sensitive(["app/Services/InvoiceFormatter.php".replace("Invoice", "Label")])


def test_minor_only_findings_from_a_later_stage_are_a_pass_with_a_note_not_a_builder_round(
    tmp_path,
):
    view = {"v": pr()}
    session, sessions, factory = start_later_stage(tmp_path, view)
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    notes = tmp_path / "b.md"
    notes.write_text("minor: base image needs ext-gd\nminor: open PR overlaps")
    write_result(session, "changes", 5000.0, str(notes), "two minor notes", role="blast")
    assert factory.tick() == ["SLM-1: security started"]
    assert not [c for c in sessions.calls if c[0] == "wake"]
    state = read_state(session.git_dir)
    assert state.advisories == ["Tripwire: two minor notes"] and not state.awaiting_fix
    write_result(session, "pass", 6000.0, role="security")
    factory.tick()
    assert "Not blocking, for you to read:\n- Tripwire: two minor notes" in handover_comment(
        read_state(session.git_dir)
    )


def test_blocking_findings_still_go_to_the_builder_but_a_second_blocking_run_goes_to_the_chief(
    tmp_path,
):
    view = {"v": pr()}
    session, _sessions, factory = start_later_stage(tmp_path, view)
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    notes = tmp_path / "b.md"
    notes.write_text("blocking: breaks the other API consumer")
    write_result(session, "changes", 5000.0, str(notes), "breaks consumer", role="blast")
    assert factory.tick()[0].startswith("SLM-1: findings sent to builder from blast")
    state = read_state(session.git_dir)
    assert state.stage_runs == {"intent": 1, "blast": 1}
    state.stage, state.stage_runs["blast"] = "blast", 2
    write_state(session.git_dir, state)
    session.stage = "blast"
    session.pty = FakePty(alive=True, last_output=0)
    write_result(session, "changes", 6000.0, str(notes), "still breaks it", role="blast")
    out = factory.tick()
    assert out[0].startswith("SLM-1: escalated") and "2 runs" in out[0]


def test_a_check_that_already_ran_twice_is_skipped_not_run_again(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = start_later_stage(tmp_path, view)
    state = read_state(session.git_dir)
    state.stage_runs = {"intent": 2}
    write_state(session.git_dir, state)
    write_result(session, "pass", 4000.0, role="intent")
    assert factory.tick() == ["SLM-1: blast started"]


def test_blast_and_security_are_skipped_for_a_tests_docs_and_ci_only_pr(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = start_later_stage(
        tmp_path, view, files=lambda url: ["tests/FooTest.php", ".circleci/config.yml", "docs/a.md"]
    )
    write_result(session, "pass", 4000.0, role="intent")
    assert factory.tick() == ["SLM-1: every check passed, ready for human"]
    state = read_state(session.git_dir)
    skipped = {e["role"]: e["reason"] for e in state.history if e["event"] == "skipped"}
    assert set(skipped) == {"blast", "security"}
    assert "Blast radius skipped (tests, docs and CI only" in handover_comment(state)
    assert [c[1] for c in sessions.calls if c[0] == "start_stage"].count("blast") == 0


def test_security_only_runs_when_a_sensitive_file_changed(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = start_later_stage(
        tmp_path, view, files=lambda url: ["app/Services/LabelFormatter.php"]
    )
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    write_result(session, "pass", 5000.0, role="blast")
    assert factory.tick() == ["SLM-1: every check passed, ready for human"]
    (tmp_path / "b").mkdir()
    view = {"v": pr()}
    session, _sessions, factory = start_later_stage(
        tmp_path / "b", view, files=lambda url: ["app/Http/Controllers/UploadController.php"]
    )
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    write_result(session, "pass", 5000.0, role="blast")
    assert factory.tick() == ["SLM-1: security started"]


def test_intent_and_blast_are_skipped_for_a_size_xs_pr(tmp_path):
    view = {"v": pr(labels=["size/XS"])}
    session, _sessions, factory = build(tmp_path, view)
    assert clean_review(session, factory, view) == ["SLM-1: security started"]


def test_review_rounds_that_only_find_minor_things_go_to_the_chief_after_three(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    nit = tmp_path / "n.md"
    nit.write_text("minor: rename this variable")
    outcomes = []
    for n in range(4):
        write_result(session, "changes", 2000.0 + n * 1000, str(nit), "nit", role="review")
        outcomes.append(factory.tick()[0])
        view["v"] = pr(head=f"fixed{n:05d}")
        factory.tick()
    assert outcomes[0].startswith("SLM-1: findings sent to builder from review")
    assert outcomes[2].startswith("SLM-1: findings sent to builder from review")
    assert outcomes[3].startswith("SLM-1: escalated") and "only minor" in outcomes[3]


def waiting_rig(tmp_path, states):
    view = {"v": pr()}
    session = make(tmp_path)
    sessions = FakeSessions([session])
    heard = []
    now = {"t": 1000.0}
    factory = Factory(
        settings(),
        sessions,
        lambda s: view["v"],
        lambda: now["t"],
        pr_state_of=lambda url: states.get(url.rsplit("/", 1)[1], "OPEN"),
        on_wait=lambda s, text: heard.append(text),
    )
    clean_review(session, factory, view)
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    return view, session, sessions, factory, heard, now


def test_a_finding_that_waits_on_another_pr_puts_the_ticket_in_a_waiting_state_and_tells_the_chief(
    tmp_path,
):
    states = {}
    _view, session, sessions, factory, heard, now = waiting_rig(tmp_path, states)
    notes = tmp_path / "w.md"
    notes.write_text(
        "waits-on: #2843 renames the ratcheted test files, so CI trips once this merges"
    )
    write_result(session, "changes", 5000.0, str(notes), "collides with #2843", role="blast")
    assert factory.tick() == ["SLM-1: waiting on #2843"]
    state = read_state(session.git_dir)
    assert (state.stage, state.waiting_on, state.waiting_role) == ("waiting", ["2843"], "blast")
    assert session.stage == "waiting" and not [c for c in sessions.calls if c[0] == "wake"]
    assert len(heard) == 1 and "#2843" in heard[0] and "no answer needed" in heard[0]
    view = factory.view(session)
    assert (
        view["stage"] == "waiting"
        and view["waitingOn"] == ["2843"]
        and view["waitingRole"] == "blast"
    )
    assert factory.tick() == []
    now["t"] += 130
    assert factory.tick() == []
    states["2843"] = "MERGED"
    now["t"] += 130
    assert factory.tick() == ["SLM-1: resumed: #2843 merged or closed"]
    assert read_state(session.git_dir).stage == "build"
    assert factory.tick() == ["SLM-1: review round 3 started"]


def test_a_blocking_finding_beats_a_waits_on_line(tmp_path):
    _view, session, _sessions, factory, heard, _now = waiting_rig(tmp_path, {})
    notes = tmp_path / "w.md"
    notes.write_text("blocking: breaks the consumer\nwaits-on: #2843 also collides")
    write_result(session, "changes", 5000.0, str(notes), "both", role="blast")
    assert factory.tick()[0].startswith("SLM-1: findings sent to builder from blast")
    assert heard == []


def test_the_caps_start_again_when_the_ticket_moves_to_its_next_pr(tmp_path):
    view = {"v": pr()}
    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(settings(), sessions, lambda s: view["v"], lambda: 1000.0)
    clean_review(session, factory, view)
    state = read_state(session.git_dir)
    state.stage_runs, state.minor_loops, state.advisories = {"intent": 2}, 2, ["x"]
    write_state(session.git_dir, state)
    session.progress = lambda: SimpleNamespace(
        phase="human", pr_url="https://github.com/o/r/pull/10"
    )
    view["v"] = {**pr(), "prs": [{"url": "https://github.com/o/r/pull/10"}]}
    factory.tick()
    state = read_state(session.git_dir)
    assert state.stage_runs == {} and state.minor_loops == 0 and state.advisories == []
    assert state.lead_pr.endswith("/pull/10")


def test_the_stage_a_ticket_stopped_on_is_remembered(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    clean_review(session, factory, view)
    write_result(session, "pass", 4000.0, role="intent")
    factory.tick()
    write_result(session, "escalate", 5000.0, summary="needs a person", role="blast")
    factory.tick()
    assert factory.view(session)["stoppedOn"] == "blast"


def test_the_pr_under_review_is_the_first_one_still_open_not_a_merged_one(tmp_path):
    view = {
        "v": {
            **pr(),
            "prs": [
                {"url": "https://github.com/o/r/pull/7", "merged": True, "open": False},
                {"url": "https://github.com/o/r/pull/8", "merged": False, "open": True},
            ],
        }
    }
    session, _sessions, factory = build(tmp_path, view)
    assert factory._pr_url(session).endswith("/pull/8")
    view["v"]["prs"][1]["owner"] = "SLM-9"
    assert factory._pr_url(session).endswith("/pull/7")


def test_the_review_round_cap_counts_rounds_of_the_pr_under_review_not_the_whole_ticket(tmp_path):
    view = {"v": pr()}
    session, _sessions, factory = build(tmp_path, view)
    factory.tick()
    state = read_state(session.git_dir)
    state.round, state.pr_round = 9, 1
    write_state(session.git_dir, state)
    findings = tmp_path / "f.md"
    findings.write_text("blocking: a real bug")
    write_result(session, "changes", 2000.0, str(findings), "bug", role="review")
    assert factory.tick()[0].startswith("SLM-1: findings sent to builder from review")
    state = read_state(session.git_dir)
    state.pr_round = 5
    state.stage, session.stage = "review", "review"
    write_state(session.git_dir, state)
    session.pty = FakePty(alive=True, last_output=0)
    write_result(session, "changes", 3000.0, str(findings), "bug again", role="review")
    assert factory.tick()[0].startswith("SLM-1: escalated")


STACK = "https://github.com/o/r/pull/"


def stack_view(*cis, draft=(), merged=()):
    prs = [
        {
            "url": f"{STACK}{n}",
            "open": n not in merged,
            "merged": n in merged,
            "ci": ci,
            "head": f"head{n}00000000",
            "labels": ["size/XS"],
            "draft": n in draft,
            "conflicting": False,
        }
        for n, ci in enumerate(cis, 1)
    ]
    live = [p for p in prs if p["open"]]
    lead = live[0] if live else prs[0]
    status = {
        "open": lead["open"],
        "ci": lead["ci"],
        "head": lead["head"],
        "conflicting": False,
        "draft": lead["draft"],
        "labels": lead["labels"],
    }
    return {"hasPr": True, "status": status, "prs": prs}


def stacked(tmp_path, view):
    posted = []
    now = {"t": 1000.0}
    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(
        settings(),
        sessions,
        lambda s: view["v"],
        lambda: now["t"],
        post_comment=lambda s, url, body: posted.append((url, body)),
    )
    return session, sessions, factory, posted, now


def check_one_pr(session, factory, now, first_round):
    now["t"] += 100
    write_result(session, "pass", now["t"] + 50)
    assert factory.tick() == ["SLM-1: clean round 1, going again"]
    assert factory.tick() == [f"SLM-1: review round {first_round + 1} started"]
    now["t"] += 100
    write_result(session, "pass", now["t"] + 50)
    assert factory.tick() == ["SLM-1: security started"]
    now["t"] += 100
    write_result(session, "pass", now["t"] + 50, role="security")


def test_every_pr_of_a_stack_goes_through_the_checks_one_after_another(tmp_path):
    view = {"v": stack_view("SUCCESS", "SUCCESS", "SUCCESS")}
    session, sessions, factory, posted, now = stacked(tmp_path, view)
    assert factory.tick() == ["SLM-1: review round 1 started"]
    first = sessions.calls[-1][4]
    assert f"PR: {STACK}1" in first and f"gh pr diff {STACK}1" in first and "stack" in first
    check_one_pr(session, factory, now, 1)
    assert factory.tick() == [f"SLM-1: checks passed on {STACK}1, moving to {STACK}2"]
    assert session.stage == "build" and factory.view(session)["queued"] is True
    assert factory.view(session)["prs"] == {"done": 1, "total": 3}
    assert factory.tick() == ["SLM-1: review round 3 started"]
    assert f"PR: {STACK}2" in sessions.calls[-1][4] and "head200000" in sessions.calls[-1][4]
    state = read_state(session.git_dir)
    assert (state.lead_pr, state.pr_round, state.stage_runs, state.clean) == (
        f"{STACK}2",
        1,
        {},
        0,
    )
    check_one_pr(session, factory, now, 3)
    assert factory.tick() == [f"SLM-1: checks passed on {STACK}2, moving to {STACK}3"]
    assert factory.tick() == ["SLM-1: review round 5 started"]
    check_one_pr(session, factory, now, 5)
    assert factory.tick() == ["SLM-1: every check passed, ready for human"]
    assert session.stage == "human" and factory.view(session)["queued"] is False
    assert [u for u, _ in posted] == [f"{STACK}1", f"{STACK}2", f"{STACK}3"]
    assert all("Factory checks passed" in b and "Intent skipped" in b for _, b in posted)
    assert read_state(session.git_dir).prs_done == [f"{STACK}1", f"{STACK}2", f"{STACK}3"]
    assert factory.tick() == []


def test_the_next_pr_waits_for_its_own_ci_and_not_the_first_prs(tmp_path):
    view = {"v": stack_view("SUCCESS", "PENDING")}
    session, _sessions, factory, _posted, now = stacked(tmp_path, view)
    factory.tick()
    check_one_pr(session, factory, now, 1)
    factory.tick()
    assert factory.tick() == []
    view["v"] = stack_view("SUCCESS", "SUCCESS")
    assert factory.tick() == ["SLM-1: review round 3 started"]


def test_a_draft_pr_in_the_stack_is_left_until_it_is_ready(tmp_path):
    view = {"v": stack_view("SUCCESS", "SUCCESS", draft=(2,))}
    session, _sessions, factory, _posted, now = stacked(tmp_path, view)
    factory.tick()
    check_one_pr(session, factory, now, 1)
    assert factory.tick() == ["SLM-1: every check passed, ready for human"]
    view["v"] = stack_view("SUCCESS", "SUCCESS")
    assert factory.tick() == ["SLM-1: new PR " + STACK + "2 joined the stack, checking it"]
    assert session.stage == "build" and read_state(session.git_dir).prs_done == [f"{STACK}1"]
    assert factory.tick() == ["SLM-1: review round 3 started"]


def test_a_merged_first_pr_is_not_checked_again(tmp_path):
    view = {"v": stack_view("SUCCESS", "SUCCESS", merged=(1,))}
    _session, sessions, factory, _posted, _now = stacked(tmp_path, view)
    assert factory.tick() == ["SLM-1: review round 1 started"]
    assert f"PR: {STACK}2" in sessions.calls[-1][4]


def test_a_ticket_that_finished_before_prs_were_tracked_does_not_start_again(tmp_path):
    view = {"v": stack_view("SUCCESS", "SUCCESS")}
    session, _sessions, factory, _posted, _now = stacked(tmp_path, view)
    write_state(session.git_dir, FactoryState(stage="human", lead_pr=f"{STACK}1"))
    session.stage = "human"
    assert factory.tick() == []
    assert read_state(session.git_dir).prs_done == [f"{STACK}1", f"{STACK}2"]
    assert factory.tick() == [] and session.stage == "human"


def test_waiting_on_another_pr_of_the_same_stack_is_not_a_wait(tmp_path):
    view = {"v": stack_view("SUCCESS", "SUCCESS")}
    session, _sessions, factory, _posted, _now = stacked(tmp_path, view)
    factory.tick()
    notes = tmp_path / "w.md"
    notes.write_text("waits-on: #2 is the next part of this stack")
    state = read_state(session.git_dir)
    result = SimpleNamespace(findings_path=str(notes))
    assert (
        factory._wait_numbers(
            session,
            result,
            f"{STACK}1",
        )
        == []
    )
    notes.write_text("waits-on: #77 other work")
    assert factory._wait_numbers(session, result, f"{STACK}1") == ["77"]
    assert state.stage == "review"


class TrustPty(FakePty):
    def __init__(self, text):
        super().__init__(alive=True, last_output=0)
        self.text = text

    def tail(self, limit=6000):
        return self.text.encode()


def test_a_stage_stuck_at_the_trust_prompt_is_flagged_once_instead_of_restarted(tmp_path):
    view = {"v": pr()}
    session, sessions, factory = build(tmp_path, view)
    factory.tick()
    sessions.calls.clear()
    flagged = []
    sessions.flag_attention = lambda issue, message: (
        flagged.append(message),
        setattr(session, "attention", message),
    )
    session.attention = ""
    session.work_path = "/code/dg-slm-1"
    session.pty = TrustPty("\x1b[1CYes,\x1b[1CI\x1b[1Ctrust this\r\nfolder")
    assert "waiting for you to trust /code/dg-slm-1" in factory.tick()[0]
    assert len(flagged) == 1 and "trust the folder /code/dg-slm-1" in flagged[0]
    assert factory.tick() == []
    assert len(flagged) == 1 and not [c for c in sessions.calls if c[0] == "start_stage"]
    session.pty = TrustPty("working on the review")
    factory.tick()
    assert flagged[-1] == "" and session.attention == ""


def test_a_stage_with_no_verdict_after_45_minutes_is_flagged_once(tmp_path):
    view = {"v": pr()}
    now = {"t": 1000.0}
    session = make(tmp_path)
    sessions = FakeSessions([session])
    factory = Factory(settings(), sessions, lambda s: view["v"], lambda: now["t"])
    flagged = []
    sessions.flag_attention = lambda issue, message: (
        flagged.append(message),
        setattr(session, "attention", message),
    )
    session.attention = ""
    factory.tick()
    session.pty = FakePty(alive=True, last_output=0)
    now["t"] += 40 * 60
    assert factory.tick() == []
    now["t"] += 10 * 60
    assert factory.tick() == ["SLM-1: review has run 50 minutes with no verdict"]
    assert len(flagged) == 1 and flagged[0].startswith("No verdict yet from the Reviewer after 50")
    assert factory.tick() == []
    assert len(flagged) == 1
    write_result(session, "pass", now["t"] + 1)
    factory.tick()
    assert session.attention == ""
