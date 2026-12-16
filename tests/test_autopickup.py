import json

from cyclecontrol.autopickup import AutoPickup
from cyclecontrol.config import Settings
from cyclecontrol.models import Issue
from cyclecontrol.nextup import NextUp

from .test_nextup import pool_of


def issue(ident: str, **fields) -> Issue:
    base = {
        "id": ident,
        "title": f"Title {ident}",
        "url": f"https://linear.app/x/issue/{ident}",
        "branch": f"feature/{ident.lower()}",
        "status": "Todo",
        "status_type": "unstarted",
        "assignee": "Elliot",
        "in_cycle": True,
        "is_mine": True,
        "team_key": "SLM",
    }
    base.update(fields)
    return Issue(**base)


class Harness:
    def __init__(self, picks, enabled=True, used=0, taken=(), memory_low=False, max_builders=3):
        self.enabled = enabled
        self.used = used
        self.taken = set(taken)
        self.memory_low = memory_low
        self.max_builders = max_builders
        self.picks = picks
        self.started: list[str] = []
        self.notes: list[tuple[str, str]] = []
        self.fail = False
        self.auto = AutoPickup(
            enabled=lambda: self.enabled,
            max_builders=lambda: self.max_builders,
            reserve=lambda: 2,
            used=lambda: self.used,
            slot_free=lambda: self.used < self.max_builders,
            ranked=lambda: [(i, f"why {i.id}", n) for n, i in enumerate(self.picks, 1)],
            taken=lambda: set(self.taken),
            memory_low=lambda: self.memory_low,
            startable=lambda i: True,
            start=self.start,
            notify=lambda title, detail: self.notes.append((title, detail)),
        )

    def start(self, found, why):
        if self.fail:
            return False
        self.started.append(found.id)
        self.taken.add(found.id)
        self.used += 1
        return True


def test_defaults_keep_two_slots_free():
    settings = Settings(_env_file=None)
    assert (settings.auto_pickup, settings.auto_pickup_reserve) == (True, 2)


def test_it_starts_the_top_pick_and_logs_why():
    h = Harness([issue("SLM-1"), issue("SLM-2")])
    assert h.auto.step() == "SLM-1"
    assert h.started == ["SLM-1"]
    assert "Next up pick 1: why SLM-1" in h.notes[0][1]
    assert "2 kept free" in h.notes[0][1]


def test_it_respects_the_reserve():
    h = Harness([issue("SLM-1"), issue("SLM-2")])
    assert h.auto.slots_free() == 1
    assert h.auto.step() == "SLM-1"
    assert h.auto.slots_free() == 0
    assert h.auto.step() is None
    assert h.started == ["SLM-1"]


def test_a_busy_slot_leaves_nothing_for_it():
    h = Harness([issue("SLM-1")], used=1)
    assert h.auto.step() is None and h.started == []


def test_a_bigger_builder_limit_leaves_more_automatic_slots():
    h = Harness([issue("SLM-1"), issue("SLM-2"), issue("SLM-3")], max_builders=5)
    assert [h.auto.step(), h.auto.step(), h.auto.step(), h.auto.step()] == [
        "SLM-1",
        "SLM-2",
        "SLM-3",
        None,
    ]


def test_the_off_switch_stops_it():
    h = Harness([issue("SLM-1")], enabled=False)
    assert h.auto.step() is None and h.started == []
    assert h.auto.view() == {"enabled": False, "reserve": 2, "slotsFree": 1}


def test_it_never_starts_the_same_ticket_twice():
    h = Harness([issue("SLM-1")], max_builders=9)
    assert h.auto.step() == "SLM-1"
    h.taken.clear()
    assert h.auto.step() is None
    assert h.started == ["SLM-1"]


def test_it_skips_tickets_that_are_running_queued_or_parked():
    h = Harness([issue("SLM-1"), issue("SLM-2"), issue("SLM-3")], taken={"SLM-1", "SLM-2"})
    assert h.auto.step() == "SLM-3"


def test_it_skips_tickets_held_by_someone_else_or_not_ready():
    blocked = issue("SLM-1", status="Blocked")
    theirs = issue("SLM-2", is_mine=False, assignee="Someone Else")
    h = Harness([blocked, theirs, issue("SLM-3")])
    assert h.auto.step() == "SLM-3"


def test_it_takes_an_unassigned_ticket_so_it_can_be_assigned_first():
    h = Harness([issue("SLM-1", is_mine=False, assignee="")])
    assert h.auto.step() == "SLM-1"


def test_memory_pressure_holds_it_off():
    h = Harness([issue("SLM-1")], memory_low=True)
    assert h.auto.step() is None and h.started == []


def test_a_failed_start_is_not_retried_every_tick():
    h = Harness([issue("SLM-1"), issue("SLM-2")])
    h.fail = True
    assert h.auto.step() is None
    h.fail = False
    assert h.auto.step() == "SLM-2"


def test_nextup_only_offers_a_fresh_settled_ranking():
    now = [1000.0]
    pool = pool_of([issue("SLM-1")])
    reply = json.dumps({"summary": "s", "picks": [{"id": "SLM-1", "reason": "r"}]})
    nextup = NextUp(1800, lambda: pool, lambda p: reply, set, lambda i: {}, clock=lambda: now[0])
    assert nextup.ranked() == []
    nextup.run_once()
    assert [(i.id, r, n) for i, r, n in nextup.ranked()] == [("SLM-1", "r", 1)]
    now[0] += 1801
    assert nextup.ranked() == []
