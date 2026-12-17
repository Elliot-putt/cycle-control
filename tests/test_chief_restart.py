"""A fresh chief session is re-sent everything still outstanding, once, and is restarted when it dies."""

from typing import ClassVar

from cyclecontrol.chief import ChiefOfStaff, append_line
from cyclecontrol.config import Settings


class Pty:
    made: ClassVar[list] = []

    def __init__(self, argv=None, cwd="", env=None):
        self.written = []
        self.alive = True
        Pty.made.append(self)

    def start(self):
        pass

    def is_alive(self):
        return self.alive

    def write(self, data):
        self.written.append(data.decode())

    def terminate(self):
        self.alive = False


class Sessions:
    def get(self, issue_id):
        return None

    def all(self):
        return []


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now


def build(tmp_path, clock):
    Pty.made = []
    settings = Settings(
        linear_api_key="x", factory=True, factory_dir=str(tmp_path / "factory"), claude_model=""
    )
    return ChiefOfStaff(settings, Sessions(), pty_factory=Pty, clock=clock)


def sent(chief):
    return [w for w in chief.pty.written if w.startswith("[factory]")]


def test_new_session_resends_open_items_once_and_skips_settled(tmp_path):
    clock = Clock()
    chief = build(tmp_path, clock)
    chief.ensure_running()
    chief.submit("SLM-1", "builder", "ask", "plain", item_id="q-open")
    chief.submit("SLM-1", "builder", "ask", "answered", item_id="q-done")
    chief.route_comment("SLM-1", "o/r#1", "t:1", "open comment")
    closed = chief.route_comment("SLM-1", "o/r#1", "t:2", "closed comment")
    chief.close_comment(closed, "settled")
    append_line(chief.outbox, {"id": "q-done", "text": "ok"})
    open_route = next(iter(chief.open_comment_routes()))
    chief.pty.terminate()

    again = build(tmp_path, clock)
    assert again.ensure_running()
    again.tick()
    again.tick()
    text = " ".join(sent(again))
    assert "q-open" in text
    assert open_route in text
    assert "q-done" not in text
    assert closed not in text
    assert len(sent(again)) == 2


def test_same_session_never_resends_an_item(tmp_path):
    clock = Clock()
    chief = build(tmp_path, clock)
    chief.ensure_running()
    chief.submit("SLM-1", "builder", "ask", "one", item_id="q-1")
    chief.tick()
    chief.tick()
    assert len(sent(chief)) == 1


def test_dead_chief_is_restarted_and_gets_items_it_missed(tmp_path):
    clock = Clock()
    chief = build(tmp_path, clock)
    chief.ensure_running()
    chief.pty.terminate()
    chief.submit("SLM-1", "builder", "ask", "missed", item_id="q-missed")
    assert chief.tick() == []
    assert chief.ensure_running()
    chief.tick()
    assert "q-missed" in " ".join(sent(chief))
    assert len(Pty.made) == 2


def test_server_ensures_chief_on_every_watch_step():
    import inspect

    from cyclecontrol import server

    assert "self.chief.ensure_running" in inspect.getsource(server)


def test_a_fresh_chief_is_told_which_questions_are_already_with_elliot(tmp_path):
    chief = build(tmp_path, Clock())
    append_line(
        chief.questions,
        {"type": "question", "id": "q-9", "issue": "SLM-1", "text": "Merge order?"},
    )
    chief.ensure_running()
    chief.tick()
    assert any("q-9" in line and "already with Elliot" in line for line in sent(chief))
