"""A needs_you review comment goes to the chief of staff first and reaches Elliot only if the chief escalates it."""

import json
from types import SimpleNamespace

from cyclecontrol.chief import ChiefOfStaff, append_line
from cyclecontrol.comments import CommentStore, ReviewItem, comments_view, read_actions
from cyclecontrol.commentwatch import CommentWatcher
from cyclecontrol.config import Settings

KEY = "o/r#7"


class Pty:
    def __init__(self, argv=None, cwd="", env=None):
        self.written = []

    def start(self):
        pass

    def is_alive(self):
        return True

    def write(self, data):
        self.written.append(data.decode())

    def terminate(self):
        pass


class Session:
    def __init__(self, tmp_path):
        self.issue = SimpleNamespace(id="SLM-1")
        self.worktree = tmp_path / "wt"
        self.checkout = self.worktree
        self.git_dir = tmp_path / "git"
        self.git_dir.mkdir()
        self.stopped = False
        self.finished = False
        self.sent = []
        self.pty = SimpleNamespace(is_alive=lambda: True)

    def send(self, text="", key=""):
        self.sent.append(text)


class Sessions:
    def __init__(self, session):
        self.session = session

    def get(self, issue_id):
        return self.session if issue_id == "SLM-1" else None

    def all(self):
        return [self.session]

    def wake(self, issue_id, prompt="", ignore_cap=False):
        return "started"


def mark(session, item, action, reply="draft"):
    with (session.git_dir / "spp-comments.jsonl").open("a") as handle:
        handle.write(
            json.dumps({"id": item, "action": action, "reply": reply, "at": "2026-01-01"}) + "\n"
        )


def rig(tmp_path, factory=True):
    session = Session(tmp_path)
    settings = Settings(
        linear_api_key="x", factory=factory, factory_dir=str(tmp_path / "factory"), claude_model=""
    )
    chief = ChiefOfStaff(settings, Sessions(session), pty_factory=Pty, clock=lambda: 1000.0)
    chief.ensure_running()
    store = CommentStore(tmp_path / "comments.json")
    store.record(
        KEY,
        [
            ReviewItem(
                "t:1",
                "thread",
                "sam",
                False,
                False,
                "Drop the retry?",
                "app/Send.php",
                8,
                "https://x/1",
                "T1",
                1,
            )
        ],
        1.0,
    )
    store.mark_delivered(KEY, 2.0)
    watcher = CommentWatcher.__new__(CommentWatcher)
    watcher._settings = settings
    watcher._store = store
    watcher._sessions = Sessions(session)
    watcher.chief = chief
    watcher.owner_elsewhere = lambda s, k: None
    watcher._known_prs = lambda s: [(SimpleNamespace(github_repo="o/r"), 7, KEY)]
    watcher.last_poll = None
    chief.on_comment_answered = watcher.chief_answered
    return session, chief, store, watcher


def view(session, store, chief, watcher):
    routing = watcher._routing(session, watcher._known_prs(session))
    return comments_view(store.peek(KEY), read_actions(session.git_dir), None, routing)


def inbox(chief):
    return (
        [json.loads(x) for x in chief.inbox.read_text().splitlines()]
        if chief.inbox.exists()
        else []
    )


def test_a_needs_you_comment_becomes_one_question_for_the_chief_however_often_it_is_swept(tmp_path):
    session, chief, _store, watcher = rig(tmp_path)
    mark(session, "t:1", "needs_you")
    watcher._route_to_chief()
    watcher._route_to_chief()
    mark(session, "t:1", "needs_you", "re-marked")
    watcher._route_to_chief()
    sent = inbox(chief)
    assert len(sent) == 1
    assert sent[0]["kind"] == "review-comment" and sent[0]["issue"] == "SLM-1"
    for part in ("t:1", "@sam", "app/Send.php:8", "Drop the retry?", "draft", "https://x/1"):
        assert part in sent[0]["text"]
    fresh = ChiefOfStaff(chief._settings, chief._sessions, pty_factory=Pty)
    assert fresh.route_comment("SLM-1", KEY, "t:1", "again") == ""
    assert len(inbox(chief)) == 1


def test_status_is_with_the_chief_then_awaiting_you_once_escalated_and_stays_yellow(tmp_path):
    session, chief, store, watcher = rig(tmp_path)
    mark(session, "t:1", "needs_you")
    watcher._route_to_chief()
    store.set_state(KEY, {"open": True, "ci": "SUCCESS", "labels": []})
    row = view(session, store, chief, watcher)
    assert row["needsYou"] == 1 and row["withChief"] == 1
    assert row["items"][0]["routing"] == "chief"
    assert row["stage"]["tone"] == "need" and "with the chief" in row["stage"]["headline"]
    qid = chief.comment_question_id("SLM-1", KEY, "t:1")
    append_line(
        chief.questions,
        {"type": "question", "id": qid, "text": "Drop it?", "recommendation": "Keep"},
    )
    row = view(session, store, chief, watcher)
    assert row["needsYou"] == 1 and row["withChief"] == 0
    assert row["items"][0]["routing"] == "you"
    assert row["stage"]["tone"] == "need" and "needs your decision" in row["stage"]["headline"]
    assert [q["id"] for q in chief.open_questions()] == [qid]


def test_the_chief_settling_it_sends_the_decision_to_the_builder_and_clears_the_queue(tmp_path):
    session, chief, store, watcher = rig(tmp_path)
    mark(session, "t:1", "needs_you")
    watcher._route_to_chief()
    qid = chief.comment_question_id("SLM-1", KEY, "t:1")
    append_line(chief.outbox, {"id": qid, "at": 1.0, "text": "Keep the retry; rules.md says so."})
    assert "sent to SLM-1" in chief._deliver_answer(json.loads(chief.outbox.read_text()))
    assert "Keep the retry" in session.sent[0]
    row = view(session, store, chief, watcher)
    assert row["needsYou"] == 0 and row["items"][0]["state"] == "answered"
    assert chief.open_comment_routes() == {}


def test_elliot_answering_an_escalated_question_reaches_the_builder_and_closes_the_comment(
    tmp_path,
):
    session, chief, store, watcher = rig(tmp_path)
    mark(session, "t:1", "needs_you")
    watcher._route_to_chief()
    qid = chief.comment_question_id("SLM-1", KEY, "t:1")
    append_line(chief.questions, {"type": "question", "id": qid, "text": "Drop it?"})
    assert chief.answer_question(qid, "Drop the retry") is True
    assert chief.open_questions() == []
    assert "Drop the retry" in session.sent[0]
    assert view(session, store, chief, watcher)["needsYou"] == 0
    late = chief._deliver_answer({"id": qid, "text": "late"})
    assert "already settled" in late and len(session.sent) == 1


def test_answering_in_the_comments_tab_closes_the_chiefs_question(tmp_path):
    session, chief, store, watcher = rig(tmp_path)
    mark(session, "t:1", "needs_you")
    watcher._route_to_chief()
    qid = chief.comment_question_id("SLM-1", KEY, "t:1")
    append_line(chief.questions, {"type": "question", "id": qid, "text": "Drop it?"})
    store.mark_seen(KEY, ["t:1"])
    store.resolve(KEY, "t:1", "posted", "Posted reply")
    watcher._route_to_chief()
    assert chief.open_questions() == []
    assert chief.open_comment_routes() == {}
    assert "answered" in chief.questions.read_text()
    assert chief._deliver_answer({"id": qid, "text": "too late"}).endswith("already settled")
    assert session.sent == []


def test_a_resolved_or_dismissed_comment_is_never_routed(tmp_path):
    session, chief, store, watcher = rig(tmp_path)
    mark(session, "t:1", "needs_you")
    store.mark_seen(KEY, ["t:1"])
    store.resolve(KEY, "t:1", "dismissed")
    watcher._route_to_chief()
    assert inbox(chief) == []
    store.record(
        KEY,
        [ReviewItem("t:2", "thread", "lee", False, False, "Rename", "a.php", 1, "u", "T2", 2)],
        3.0,
    )
    mark(session, "t:2", "needs_you")
    store.pr(KEY)["resolved_threads"] = ["T2"]
    watcher._route_to_chief()
    assert inbox(chief) == []


def test_nothing_is_routed_outside_the_factory(tmp_path):
    session, chief, store, watcher = rig(tmp_path, factory=False)
    mark(session, "t:1", "needs_you")
    watcher._route_to_chief()
    assert inbox(chief) == []
    assert view(session, store, chief, watcher)["items"][0]["routing"] == "you"


def test_the_chief_settling_a_question_it_put_to_elliot_closes_it(tmp_path):
    _session, chief, _store, _watcher = rig(tmp_path)
    append_line(chief.questions, {"type": "question", "id": "q-1", "text": "Run the backfill?"})
    assert [q["id"] for q in chief.open_questions()] == ["q-1"]
    chief._deliver_answer({"id": "q-1", "issue": "SLM-1", "text": "Done on all four."})
    assert chief.open_questions() == []


def stuck_rig(tmp_path):
    from cyclecontrol import stuck

    session, chief, _store, watcher = rig(tmp_path)
    session.issue = SimpleNamespace(id="SLM-1")
    watcher.chief = chief
    return session, chief, watcher, stuck


def test_a_pr_stuck_on_elliot_becomes_one_chief_question_and_closes_when_it_clears(tmp_path):
    session, chief, watcher, stuck = stuck_rig(tmp_path)
    found = stuck.Stuck("migrations need your approval", stuck.YOU)
    watcher._route_stuck(session, 7, KEY, found.reason, found)
    watcher._route_stuck(session, 7, KEY, found.reason, found)
    routes = chief.open_comment_routes()
    assert len(routes) == 1
    assert next(iter(routes.values()))["item"].startswith("stuck:")
    watcher._route_stuck(session, 7, KEY, "", None)
    assert chief.open_comment_routes() == {}


def test_a_changed_reason_replaces_the_old_stuck_question(tmp_path):
    session, chief, watcher, stuck = stuck_rig(tmp_path)
    first = stuck.Stuck("migrations need your approval", stuck.YOU)
    second = stuck.Stuck("ci/lint is failing and needs a person", stuck.YOU)
    watcher._route_stuck(session, 7, KEY, first.reason, first)
    watcher._route_stuck(session, 7, KEY, second.reason, second)
    assert len(chief.open_comment_routes()) == 1


def blocked_rig(tmp_path, phase="human", note="needs you: blocked by open PR #1856", known=False):
    session, chief, _store, watcher = rig(tmp_path)
    session.progress = lambda: SimpleNamespace(phase=phase, note=note)
    session.stage_live = False
    watcher._known_prs = lambda s: [(SimpleNamespace(github_repo="o/r"), 7, KEY)] if known else []
    return session, chief, watcher


def test_a_builder_handed_over_with_no_pr_of_its_own_is_blocked_and_goes_to_the_chief(tmp_path):
    session, chief, watcher = blocked_rig(tmp_path)
    assert watcher._blocked_note(session).startswith("needs you: blocked by open PR #1856")
    watcher._route_blocked()
    watcher._route_blocked()
    routes = chief.open_comment_routes()
    assert len(routes) == 1
    assert next(iter(routes.values()))["item"].startswith("blocked:")


def test_the_blocked_question_closes_when_the_builder_moves_on(tmp_path):
    session, chief, watcher = blocked_rig(tmp_path)
    watcher._route_blocked()
    session.progress = lambda: SimpleNamespace(phase="ci", note="PR opened")
    watcher._route_blocked()
    assert chief.open_comment_routes() == {}


def test_a_builder_with_a_tracked_pr_is_not_blocked(tmp_path):
    session, _chief, watcher = blocked_rig(tmp_path, known=True)
    assert watcher._blocked_note(session) == ""


def test_a_plain_handover_note_is_not_blocked(tmp_path):
    session, _chief, watcher = blocked_rig(tmp_path, note="https://github.com/o/r/pull/7")
    assert watcher._blocked_note(session) == ""


def test_a_blocked_builder_shows_with_the_chief_then_settled_once_the_chief_closes_it(tmp_path):
    session, chief, watcher = blocked_rig(tmp_path)
    assert watcher._blocked_route(session) == ""
    watcher._route_blocked()
    assert watcher._blocked_route(session) == "chief"
    qid = next(iter(chief.open_comment_routes()))
    chief.close_comment(qid, "settled")
    assert watcher._blocked_route(session) == "settled"


def test_a_builder_gone_quiet_with_no_pr_goes_to_the_chief_with_its_last_message(tmp_path):
    session, chief, watcher = blocked_rig(tmp_path, phase="execute", note="fast lane")
    watcher._idle_say = lambda s: ("Which of the three options do you want?", 1.0)
    watcher._route_idle()
    watcher._route_idle()
    routes = chief.open_comment_routes()
    assert len(routes) == 1
    route = next(iter(routes.values()))
    assert route["pr"] == "idle" and route["item"].startswith("idle:")
    assert watcher._blocked_route(session) == "chief"


def test_a_builder_with_a_pr_that_stopped_before_handing_over_goes_to_the_chief(tmp_path):
    session, chief, watcher = blocked_rig(tmp_path, phase="execute", note="fast lane", known=True)
    session.pty = SimpleNamespace(is_alive=lambda: False)
    session.stage_live = False
    watcher._last_say = lambda s: ("Package PR 30 is current.", 1.0)
    assert watcher._stall_say(session) == ("Package PR 30 is current.", True)
    watcher._route_idle()
    watcher._route_idle()
    routes = chief.open_comment_routes()
    assert len(routes) == 1
    route = next(iter(routes.values()))
    assert route["pr"] == "idle" and route["item"].startswith("idle:")
    assert "PR open that it has not handed over" in chief.inbox.read_text()
    assert watcher._blocked_route(session) == "chief"
    watcher._last_say = lambda s: ("", 0.0)
    watcher._route_idle()
    assert chief.open_comment_routes() == {}


def test_a_ticket_cannot_wait_on_its_own_pr(tmp_path):
    session, _chief, watcher = blocked_rig(tmp_path, known=True)
    watcher._team_of = lambda s: SimpleNamespace(github_repo="o/r")
    assert watcher.own_pr_among(session, ["#7"]) == "#7"
    assert (
        watcher.own_pr_among(session, ["https://github.com/o/r/pull/7"])
        == "https://github.com/o/r/pull/7"
    )
    assert watcher.own_pr_among(session, ["#8", "https://github.com/o/other/pull/7"]) == ""


def test_the_idle_question_closes_when_the_builder_moves_on(tmp_path):
    _session, chief, watcher = blocked_rig(tmp_path, phase="execute", note="fast lane")
    watcher._idle_say = lambda s: ("Which option?", 1.0)
    watcher._route_idle()
    watcher._idle_say = lambda s: ("", 0.0)
    watcher._route_idle()
    assert chief.open_comment_routes() == {}


def test_red_ci_parked_as_needs_you_goes_back_to_the_builder_a_few_times(tmp_path, monkeypatch):
    from cyclecontrol import commentwatch

    session, _chief, watcher = blocked_rig(tmp_path, known=True)
    woken = []
    watcher._sessions.wake = lambda issue, prompt="", ignore_cap=False: (
        woken.append(prompt) or "started"
    )
    watcher._store.state_of = lambda key: {
        "open": True,
        "ci": "FAILURE",
        "head": "042e233fabc",
        "failing": ["lint"],
    }
    monkeypatch.setattr(
        commentwatch, "read_actions", lambda git_dir: {"ci:042e233f": {"action": "needs_you"}}
    )
    session.stopped = False
    session.stage_live = False
    session.health = lambda *_: "waiting"
    watcher._clock = lambda: 5000.0
    watcher._notify = lambda *a, **k: None
    watcher._ready_for_input = lambda s: True
    watcher._nudge_red_ci()
    watcher._nudge_red_ci()
    assert len(woken) == 1 and "ci:042e233f" in woken[0]


def test_a_stack_on_branches_not_named_after_the_ticket_is_found_from_the_recorded_links(tmp_path):
    session, _chief, watcher = blocked_rig(tmp_path, note="PR opened")
    team = SimpleNamespace(github_repo="o/r")
    session.progress = lambda: SimpleNamespace(
        phase="human",
        note="",
        pr_url="https://github.com/o/r/pull/2832 https://github.com/o/r/pull/2833",
    )
    found = watcher._find_by_recorded_url(team, session)
    assert found is not None and found[1] == 2832
    session.progress = lambda: SimpleNamespace(phase="execute", note="", pr_url="")
    assert watcher._find_by_recorded_url(team, session) is None


def closed_rig(tmp_path, monkeypatch, closed=True, dirty="", unpushed="0"):
    from cyclecontrol import commentwatch

    monkeypatch.setattr(commentwatch, "note", lambda *a, **k: None)
    tmp_path.mkdir(parents=True, exist_ok=True)
    session, chief, watcher = blocked_rig(tmp_path, phase="starting", note="")
    watcher._idle_say = lambda s: ("SLM-1 is Done. Nothing left to do.", 1.0)
    watcher._clock = lambda: 1000.0
    watcher._warned = set()
    watcher.ticket_closed = lambda issue_id: closed
    finished = []
    watcher._sessions.finish = finished.append

    def run(argv, **kwargs):
        out = dirty if "status" in argv else unpushed
        return SimpleNamespace(returncode=0, stdout=out + "\n")

    watcher._run = run
    return session, chief, watcher, finished


def test_a_quiet_builder_on_a_closed_ticket_with_nothing_to_lose_is_finished_not_sent_to_the_chief(
    tmp_path, monkeypatch
):
    _session, chief, watcher, finished = closed_rig(tmp_path, monkeypatch)
    watcher._route_idle()
    assert len(chief.open_comment_routes()) == 1
    watcher._finish_closed_idlers()
    assert finished == ["SLM-1"]
    assert chief.open_comment_routes() == {}


def test_a_closed_ticket_with_uncommitted_or_unpushed_work_is_left_alone(tmp_path, monkeypatch):
    _s, _c, watcher, finished = closed_rig(tmp_path / "a", monkeypatch, dirty=" M app/A.php")
    watcher._finish_closed_idlers()
    assert finished == []
    _s, _c, watcher, finished = closed_rig(tmp_path / "b", monkeypatch, unpushed="2")
    watcher._finish_closed_idlers()
    assert finished == []


def test_an_open_ticket_or_an_unknown_one_is_not_finished(tmp_path, monkeypatch):
    _s, _c, watcher, finished = closed_rig(tmp_path, monkeypatch, closed=False)
    watcher._finish_closed_idlers()
    assert finished == []
    watcher.ticket_closed = None
    watcher._finish_closed_idlers()
    assert finished == []


def test_a_builder_that_is_not_quiet_is_not_finished(tmp_path, monkeypatch):
    _s, _c, watcher, finished = closed_rig(tmp_path, monkeypatch)
    watcher._idle_say = lambda s: ("", 0.0)
    watcher._finish_closed_idlers()
    assert finished == []


def test_a_sleeping_builder_blocked_on_a_pr_is_woken_once_that_pr_has_merged(tmp_path, monkeypatch):
    from cyclecontrol import commentwatch

    monkeypatch.setattr(commentwatch, "note", lambda *a, **k: None)
    session, _chief, watcher = blocked_rig(
        tmp_path, phase="human", note="blocked: SLM-2629 PR 2849 not merged"
    )
    session.pty = SimpleNamespace(is_alive=lambda: False)
    watcher._clock = lambda: 1000.0
    watcher._team_of = lambda s: SimpleNamespace(github_repo="o/r")
    states = {"2849": "OPEN"}
    woken = []
    watcher._sessions.wake = lambda issue_id, prompt="", ignore_cap=False: woken.append(
        (issue_id, prompt)
    )
    watcher._run = lambda argv, **kw: SimpleNamespace(returncode=0, stdout=states[argv[3]] + "\n")
    watcher._wake_unblocked()
    assert woken == []
    watcher._clock = lambda: 2000.0
    states["2849"] = "MERGED"
    watcher._wake_unblocked()
    assert len(woken) == 1 and woken[0][0] == "SLM-1" and "#2849" in woken[0][1]
    watcher._clock = lambda: 3000.0
    watcher._wake_unblocked()
    assert len(woken) == 1


def test_a_builder_that_is_awake_or_not_blocked_is_not_woken(tmp_path):
    session, _chief, watcher = blocked_rig(tmp_path, phase="execute", note="fast lane")
    session.pty = SimpleNamespace(is_alive=lambda: False)
    watcher._clock = lambda: 1000.0
    watcher._team_of = lambda s: SimpleNamespace(github_repo="o/r")
    woken = []
    watcher._sessions.wake = lambda *a, **k: woken.append(a)
    watcher._run = lambda argv, **kw: SimpleNamespace(returncode=0, stdout="MERGED\n")
    watcher._wake_unblocked()
    session.progress = lambda: SimpleNamespace(phase="human", note="blocked on PR #99")
    session.pty = SimpleNamespace(is_alive=lambda: True)
    watcher._wake_unblocked()
    assert woken == []


def test_a_builder_with_a_pr_that_stopped_mid_task_shows_what_it_said_last(tmp_path):
    session, _chief, watcher = blocked_rig(tmp_path, phase="execute", note="", known=True)
    session.pty = SimpleNamespace(is_alive=lambda: False)
    session.stage_live = False
    watcher._last_say = lambda s: ("Still waiting on you to merge PR 30.", 1.0)
    assert watcher._quiet_say(session) == "Still waiting on you to merge PR 30."
    session.progress = lambda: SimpleNamespace(phase="human", note="")
    assert watcher._quiet_say(session) == ""
    session.progress = lambda: SimpleNamespace(phase="ci", note="")
    assert watcher._quiet_say(session) == ""
    session.progress = lambda: SimpleNamespace(phase="execute", note="")
    session.pty = SimpleNamespace(is_alive=lambda: True)
    session.health = lambda waiting_after: "working"
    watcher._settings.waiting_after_seconds = 20
    assert watcher._quiet_say(session) == ""
