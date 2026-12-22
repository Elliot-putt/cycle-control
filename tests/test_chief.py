import json
from types import SimpleNamespace

from cyclecontrol import chief as chief_module
from cyclecontrol.chief import ChiefOfStaff, append_line, one_line, read_lines
from cyclecontrol.config import Settings


class FakePty:
    def __init__(self, argv=None, cwd="", env=None):
        self.argv = argv
        self.alive = False
        self.written = []

    def start(self):
        self.alive = True

    def is_alive(self):
        return self.alive

    def write(self, data):
        self.written.append(data.decode())

    def terminate(self):
        self.alive = False


class Session:
    def __init__(self, issue, worktree, alive=True):
        self.issue = SimpleNamespace(id=issue)
        self.worktree = worktree
        self.pty = SimpleNamespace(is_alive=lambda: alive)
        self.sent = []

    def send(self, text="", key=""):
        self.sent.append(text)


class Sessions:
    def __init__(self, *sessions):
        self._s = {s.issue.id: s for s in sessions}
        self.woken = []

    def get(self, issue_id):
        return self._s.get(issue_id)

    def all(self):
        return list(self._s.values())

    def wake(self, issue_id, prompt="", ignore_cap=False):
        self.woken.append((issue_id, prompt))
        return "started"


def make(tmp_path, *sessions, notified=None):
    settings = Settings(
        linear_api_key="x", factory=True, factory_dir=str(tmp_path / "factory"), claude_model=""
    )
    notified = notified if notified is not None else []
    bot = ChiefOfStaff(
        settings,
        Sessions(*sessions),
        pty_factory=FakePty,
        notifier=lambda t, m: notified.append((t, m)),
        clock=lambda: 1000.0,
    )
    return bot, notified


def lines(bot):
    return [json.loads(w) if w.startswith("{") else w for w in bot.pty.written if w != "\r"]


def test_starting_the_chief_of_staff_uses_its_agent_and_knowledge_files(tmp_path):
    bot, _ = make(tmp_path)
    assert bot.ensure_running() is True
    assert bot.ensure_running() is False
    assert bot.pty.argv[:3] == ["claude", "--agent", "spp-chief-of-staff"]
    assert "decisions.md" in bot.pty.argv[-1]


def test_an_ask_reaches_the_chief_of_staff_as_a_pointer_to_a_file(tmp_path):
    session = Session("SLM-1", "/w/spp-1")
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    append_line(
        bot.inbox,
        {
            "id": "q-1",
            "kind": "ask",
            "worktree": "/w/spp-1",
            "role": "builder",
            "text": "Use X?\nor Y?",
        },
    )
    assert bot.tick() == ["q-1 from SLM-1 given to the chief of staff"]
    said = lines(bot)[0]
    assert "SLM-1" in said and "q-1" in said and "\n" not in said
    body = (bot.items / "q-1.md").read_text()
    assert "Use X?\nor Y?" in body and "answer.sh q-1" in body and "elliot.sh q-1" in body
    assert bot.tick() == []


def test_an_answer_goes_back_to_the_session_that_asked(tmp_path):
    session = Session("SLM-1", "/w/spp-1")
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    append_line(bot.inbox, {"id": "q-1", "kind": "ask", "worktree": "/w/spp-1", "text": "Use X?"})
    bot.tick()
    append_line(bot.outbox, {"id": "q-1", "text": "Use X.\nIt is in rules.md."})
    assert bot.tick() == ["answer q-1 sent to SLM-1"]
    assert session.sent == [
        "The chief of staff answers your question (q-1): Use X. It is in rules.md."
    ]


def test_an_answer_wakes_a_sleeping_session(tmp_path):
    session = Session("SLM-1", "/w/spp-1", alive=False)
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    append_line(bot.inbox, {"id": "q-1", "kind": "ask", "worktree": "/w/spp-1", "text": "?"})
    bot.tick()
    append_line(bot.outbox, {"id": "q-1", "text": "yes"})
    bot.tick()
    assert bot.tick() == []
    assert bot._sessions.woken[0][0] == "SLM-1"


def test_the_chief_has_an_open_item_on_a_ticket_until_it_answers_or_the_question_closes(tmp_path):
    session = Session("SLM-9", "/w/spp-9")
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    assert bot.has_open_item("SLM-9") is False
    append_line(
        bot.inbox,
        {
            "id": "q-1",
            "kind": "ask",
            "issue": "",
            "worktree": "/w/slm-9",
            "text": "SLM-9 is blocked on a size gate",
        },
    )
    assert bot.has_open_item("SLM-9") is True
    assert bot.has_open_item("SLM-10") is False
    append_line(bot.outbox, {"id": "q-1", "text": "done"})
    assert bot.has_open_item("SLM-9") is False
    append_line(
        bot.questions, {"type": "question", "id": "q-2", "issue": "SLM-9", "text": "Merge?"}
    )
    assert bot.has_open_item("SLM-9") is True


def test_a_question_to_elliot_about_a_pr_that_has_merged_is_closed_and_the_chief_told(tmp_path):
    session = Session("SLM-1", "/w/spp-1")
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    open_pr = "https://github.com/o/r/pull/7"
    merged = "https://github.com/o/r/pull/8"
    append_line(
        bot.questions,
        {"type": "question", "id": "q-a", "issue": "SLM-1", "text": f"Please merge {merged}."},
    )
    append_line(
        bot.questions,
        {
            "type": "question",
            "id": "q-b",
            "issue": "SLM-1",
            "text": f"Merge {merged} then {open_pr}.",
        },
    )
    append_line(
        bot.questions,
        {
            "type": "question",
            "id": "q-c",
            "issue": "SLM-1",
            "text": f"Should we revert {merged}? It broke checkout.",
        },
    )
    append_line(
        bot.questions,
        {"type": "question", "id": "q-d", "issue": "SLM-1", "text": "Approve the size exception?"},
    )
    states = {merged: "MERGED", open_pr: "OPEN"}
    seen: dict = {}
    assert bot.sweep_resolved_questions(states.get, seen) == ["q-a"]
    assert seen == {merged: "MERGED", open_pr: "OPEN"}
    assert sorted(q["id"] for q in bot.open_questions()) == ["q-b", "q-c", "q-d"]
    assert "Cycle closed your question q-a" in lines(bot)[-1]
    assert bot.sweep_resolved_questions(states.get) == []


def test_a_question_nobody_answers_is_raised_again_every_half_hour(tmp_path):
    session = Session("SLM-1", "/w/spp-1")
    bot, notified = make(tmp_path, session)
    clock = [1000.0]
    bot._clock = lambda: clock[0]
    bot.ensure_running()
    append_line(
        bot.questions,
        {"type": "question", "id": "q-1", "issue": "SLM-1", "text": "Merge #30 first?"},
    )
    bot.tick()
    assert len(notified) == 1
    clock[0] += 1700
    bot.tick()
    assert len(notified) == 1
    clock[0] += 200
    assert bot.tick() == ["reminded Elliot about q-1"]
    assert notified[-1][0] == "Still waiting on you: SLM-1"
    clock[0] += 100
    bot.tick()
    assert len(notified) == 2
    bot.answer_question("q-1", "yes")
    clock[0] += 5000
    bot.tick()
    assert len(notified) == 2


def test_a_question_for_elliot_notifies_and_stays_open_until_answered(tmp_path):
    session = Session("SLM-1", "/w/spp-1")
    bot, notified = make(tmp_path, session)
    bot.ensure_running()
    append_line(
        bot.questions,
        {
            "type": "question",
            "id": "q-1",
            "text": "Token may be logged. Accept?",
            "recommendation": "No",
        },
    )
    assert bot.tick() == ["question q-1 for Elliot"]
    assert "needs you" in notified[0][0] and "Token" in notified[0][1]
    assert [q["id"] for q in bot.open_questions()] == ["q-1"]
    assert bot.answer_question("q-1", "No, fix it") is True
    assert bot.open_questions() == []
    assert "Elliot answered q-1: No, fix it" in lines(bot)[-1]
    assert bot.answer_question("q-1", "again") is False
    assert bot.tick() == []


def test_a_factory_escalation_is_submitted_as_an_item(tmp_path):
    session = Session("SLM-1", "/w/spp-1")
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    bot.submit("SLM-1", "factory", "escalate", "5 rounds and still finding things", "/w/spp-1")
    assert bot.tick()[0].endswith("given to the chief of staff")
    assert "escalate" in lines(bot)[0]


def test_nothing_is_delivered_while_the_chief_of_staff_is_down(tmp_path):
    bot, _ = make(tmp_path, Session("SLM-1", "/w"))
    append_line(bot.inbox, {"id": "q-1", "worktree": "/w", "text": "?"})
    assert bot.tick() == []


def test_a_partial_last_line_is_not_read_until_it_is_finished(tmp_path):
    path = tmp_path / "x.jsonl"
    path.write_text('{"a": 1}\n{"b": ')
    items, offset = read_lines(path, 0)
    assert items == [{"a": 1}] and offset == len('{"a": 1}\n')
    path.write_text('{"a": 1}\n{"b": 2}\n')
    assert read_lines(path, offset)[0] == [{"b": 2}]


def test_one_line_flattens_newlines():
    assert one_line("a\n  b\n\nc") == "a b c"
    assert chief_module.AGENT == "spp-chief-of-staff"


def test_answering_a_question_logs_an_override(tmp_path):
    bot, _ = make(tmp_path)
    bot.ensure_running()
    append_line(
        bot.questions,
        {
            "type": "question",
            "id": "q-1",
            "issue": "SLM-1",
            "text": "Accept?",
            "recommendation": "No",
        },
    )
    assert bot.answer_question("q-1", "Yes, accept it") is True
    assert bot.answer_question("q-1", "again") is False
    path = bot.dir / "overrides.jsonl"
    [entry] = [json.loads(line) for line in path.read_text().splitlines()]
    assert (entry["kind"], entry["ticket"], entry["decided"], entry["at"]) == (
        "chief_question",
        "SLM-1",
        "Yes, accept it",
        1000.0,
    )
    assert "Accept?" in entry["stage_said"]


def test_an_answer_to_a_factory_escalation_tells_the_factory_to_resume_but_a_plain_answer_does_not(
    tmp_path,
):
    session = Session("SLM-1", "/w/spp-1")
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    resumed = []
    bot.on_escalation_answered = lambda issue, text: resumed.append((issue, text))
    append_line(
        bot.inbox,
        {
            "id": "q-1",
            "kind": "escalate",
            "role": "factory",
            "issue": "SLM-1",
            "worktree": "/w/spp-1",
            "text": "stopped",
        },
    )
    append_line(bot.inbox, {"id": "q-2", "kind": "ask", "worktree": "/w/spp-1", "text": "Use X?"})
    bot.tick()
    append_line(bot.outbox, {"id": "q-2", "text": "Use X."})
    bot.tick()
    assert resumed == []
    append_line(bot.outbox, {"id": "q-1", "text": "Backfill ran. Clear to go."})
    bot.tick()
    assert resumed == [("SLM-1", "Backfill ran. Clear to go.")]


def test_a_locked_worktree_holds_the_answer_instead_of_breaking_the_tick(tmp_path):
    from cyclecontrol.locks import BuilderLockedError

    session = Session("SLM-1", "/w/spp-1", alive=False)
    bot, _ = make(tmp_path, session)
    bot.ensure_running()
    append_line(bot.inbox, {"id": "q-1", "kind": "ask", "worktree": "/w/spp-1", "text": "?"})
    bot.tick()
    sessions = bot._sessions
    locked = {"on": True}
    real = sessions.wake

    def wake(issue_id, prompt="", ignore_cap=False):
        if locked["on"]:
            raise BuilderLockedError("A builder is already running in /w/spp-1 (pid 1).")
        return real(issue_id, prompt, ignore_cap)

    sessions.wake = wake
    append_line(bot.outbox, {"id": "q-1", "text": "yes"})
    assert any("held for SLM-1" in line for line in bot.tick())
    assert sessions.woken == []
    locked["on"] = False
    assert bot.tick() == ["held answer sent to SLM-1"]
    assert sessions.woken[0][0] == "SLM-1"
