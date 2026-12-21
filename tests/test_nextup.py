import json
import threading
from datetime import date

import pytest

from cyclecontrol.models import Blocker, Cycle, Issue
from cyclecontrol.nextup import (
    NextUp,
    NextUpError,
    Pool,
    append_log,
    build_pool,
    not_ready,
    parse_reply,
    recent_decisions,
    skill_text,
    source_label,
    with_skill,
)


def issue(ident: str, **fields) -> Issue:
    base = {
        "id": ident,
        "title": f"Title {ident}",
        "url": f"https://linear.app/x/issue/{ident}",
        "branch": f"feature/{ident.lower()}",
        "status": "Todo",
        "status_type": "unstarted",
        "assignee": "",
        "in_cycle": True,
        "is_mine": False,
        "team_key": "SLM",
    }
    base.update(fields)
    return Issue(**base)


def pool_of(
    fetched, board=(), active=frozenset(), startable=lambda i: True, status_of=lambda i: None
):
    return build_pool(
        fetched=list(fetched),
        board=list(board),
        cycle=Cycle(13, 2, 0, 0),
        active_ids=set(active),
        startable_team=startable,
        status_of=status_of,
        running=[{"id": "SLM-1", "title": "t", "phase": "ci", "outcome": "sleeping"}],
        capacity={"slotsFree": 5},
        debt_label="Tech Debt",
        today=date(2026, 12, 16),
    )


def ids(pool: Pool) -> list[str]:
    return [i.id for i in pool.candidates]


def test_pool_keeps_only_what_can_start():
    fetched = [
        issue("SLM-1"),
        issue("SLM-2", status_type="started", status="In Progress"),
        issue("SLM-3", assignee="Sam", is_mine=False),
        issue("SLM-4", has_children=True),
        issue("SLM-5"),
        issue("SLM-6", team_key="WEB"),
    ]
    pool = pool_of(fetched, active={"SLM-5"}, startable=lambda i: i.team_key != "WEB")
    assert ids(pool) == ["SLM-1"]


def test_pool_holds_blocked_and_not_ready_tickets_with_a_reason():
    fetched = [
        issue("SLM-1", blocked_by=(Blocker("SLM-9", "started"),)),
        issue("SLM-2", status="Blocked"),
        issue("SLM-3", labels=("Needs Design",)),
        issue("SLM-4", in_cycle=False),
        issue("SLM-5", in_cycle=False, blocked_by=(Blocker("SLM-9", "started"),)),
    ]
    pool = pool_of(fetched)
    assert ids(pool) == ["SLM-4"]
    held = dict(pool.held)
    assert "SLM-9" in held["SLM-1"]
    assert held["SLM-2"] == "marked Blocked in Linear"
    assert held["SLM-3"] == "waiting on design"
    assert "SLM-5" not in held


def test_pool_orders_cycle_then_mine_then_tech_debt_and_counts_unblocks():
    fetched = [
        issue("SLM-1", in_cycle=False, labels=("Tech Debt",)),
        issue("SLM-2", in_cycle=False, is_mine=True, assignee="Me"),
        issue("SLM-3"),
        issue("SLM-4"),
        issue("SLM-5", blocked_by=(Blocker("SLM-4", "unstarted"),)),
    ]
    pool = pool_of(fetched)
    assert ids(pool) == ["SLM-4", "SLM-3", "SLM-2", "SLM-1"]
    first = pool.context["candidates"][0]
    assert first["unblocks"] == ["SLM-5"]
    assert pool.context["candidates"][2]["source"] == "mine"
    assert pool.context["candidates"][3]["source"] == "tech-debt"


def test_pool_includes_a_cycle_ticket_in_the_umbrella_column_but_not_other_started_ones():
    umbrella = issue("SLM-1", status="Umbrella In Progress", status_type="started")
    in_progress = issue("SLM-2", status="In Progress", status_type="started")

    pool = pool_of([umbrella, in_progress])

    assert ids(pool) == ["SLM-1"]
    assert pool.context["candidates"][0]["status"] == "Umbrella In Progress"


def test_pool_still_leaves_out_the_umbrella_ticket_itself():
    parent = issue("SLM-1", status="Umbrella In Progress", status_type="started", has_children=True)

    assert ids(pool_of([parent])) == []


def test_pool_adds_tickets_already_assigned_to_you_from_the_board():
    mine = issue("SLM-7", in_cycle=False, is_mine=True, assignee="Me", status_type="backlog")
    started = issue("SLM-8", is_mine=True, assignee="Me", status_type="started")
    assert ids(pool_of([], board=[mine, started])) == ["SLM-7"]


def test_pool_context_carries_cycle_and_capacity_and_trims_descriptions():
    pool = pool_of([issue("SLM-1", description="word " * 500)])
    assert pool.context["cycle"] == {"number": 13, "daysLeft": 2}
    assert pool.context["capacity"] == {"slotsFree": 5}
    assert pool.context["today"] == "2026-12-16"
    assert len(pool.context["candidates"][0]["description"]) <= 300


def test_not_ready_reads_status_and_labels():
    assert not_ready(issue("SLM-1", status="Blocked"))
    assert not_ready(issue("SLM-1", labels=("Refinement Needed",))) == "needs refinement"
    assert not_ready(issue("SLM-1")) == ""


def test_source_label_names_the_cycle():
    assert source_label(issue("SLM-1", cycle_number=48), "Tech Debt") == "Cycle 48"
    assert source_label(issue("SLM-1", in_cycle=False, is_mine=True), "Tech Debt") == "Your queue"
    assert (
        source_label(issue("SLM-1", in_cycle=False, labels=("tech debt",)), "Tech Debt")
        == "Tech debt"
    )


def test_parse_reply_keeps_real_candidates_once_and_caps_picks():
    pool = pool_of([issue(f"SLM-{n}") for n in range(1, 9)])
    reply = "Here you go:\n" + json.dumps(
        {
            "summary": "s",
            "picks": [
                {"id": "SLM-2", "reason": "a"},
                {"id": "SLM-2", "reason": "again"},
                {"id": "SLM-99", "reason": "invented"},
                {"id": "slm-3", "reason": "b"},
                {"id": "SLM-4", "reason": "c"},
                {"id": "SLM-5", "reason": "d"},
                {"id": "SLM-6", "reason": "e"},
                {"id": "SLM-7", "reason": "f"},
            ],
            "passedOver": [{"id": "SLM-2", "reason": "x"}, {"id": "SLM-8", "reason": "too big"}],
        }
    )
    summary, picks, passed = parse_reply(reply, pool)
    assert summary == "s"
    assert [p for p, _ in picks] == ["SLM-2", "SLM-3", "SLM-4", "SLM-5", "SLM-6"]
    assert passed == [("SLM-8", "too big")]


@pytest.mark.parametrize("reply", ["no json here", "{bad json}", "[1, 2]"])
def test_parse_reply_rejects_what_is_not_a_ranking(reply):
    with pytest.raises(NextUpError):
        parse_reply(reply, pool_of([issue("SLM-1")]))


def test_skill_text_drops_frontmatter_and_with_skill_appends_input(tmp_path):
    path = tmp_path / "SKILL.md"
    path.write_text("---\nname: next-up\ndescription: d\n---\n\n# next-up\n\nRank them.\n")
    assert skill_text(path) == "# next-up\n\nRank them."
    prompt = with_skill('{"a": 1}', path)
    assert prompt.startswith("# next-up") and prompt.endswith('{"a": 1}')
    with pytest.raises(NextUpError):
        skill_text(tmp_path / "missing.md")


def make_nextup(pool, ask, taken=frozenset(), clock=None):
    return NextUp(
        1800,
        lambda: pool,
        ask,
        lambda: set(taken),
        lambda i: {"id": i.id, "title": i.title},
        **({"clock": clock} if clock else {}),
    )


def test_run_once_ranks_and_view_hides_picks_that_have_since_started():
    pool = pool_of([issue("SLM-1"), issue("SLM-2")], board=[])
    taken: set[str] = set()
    reply = json.dumps(
        {"summary": "s", "picks": [{"id": "SLM-1", "reason": "r"}, {"id": "SLM-2", "reason": "q"}]}
    )
    nextup = make_nextup(pool, lambda prompt: reply, taken)
    nextup.run_once()
    view = nextup.view()
    assert view["status"] == "ready" and view["count"] == 2
    assert [p["rank"] for p in view["picks"]] == [1, 2]
    taken.add("SLM-1")
    again = nextup.view()
    assert [p["id"] for p in again["picks"]] == ["SLM-2"]
    assert again["picks"][0]["rank"] == 1
    assert nextup.issue("SLM-2").id == "SLM-2"


def test_run_once_with_no_candidates_never_asks_the_agent():
    def boom(prompt):
        raise AssertionError("the agent must not be asked")

    nextup = make_nextup(pool_of([]), boom)
    nextup.run_once()
    assert nextup.view()["status"] == "ready"
    assert nextup.view()["picks"] == []


def test_a_failed_run_shows_the_error_and_keeps_the_old_picks():
    pool = pool_of([issue("SLM-1")])
    replies = iter([json.dumps({"picks": [{"id": "SLM-1", "reason": "r"}]}), "not json at all"])
    nextup = make_nextup(pool, lambda prompt: next(replies))
    nextup.run_once()
    nextup.run_once()
    view = nextup.view()
    assert view["status"] == "error" and "no JSON" in view["error"]
    assert [p["id"] for p in view["picks"]] == ["SLM-1"]


def test_refresh_is_single_flight_and_respects_freshness():
    pool = pool_of([issue("SLM-1")])
    gate = threading.Event()
    calls: list[int] = []

    def ask(prompt):
        calls.append(1)
        gate.wait(5)
        return json.dumps({"picks": [{"id": "SLM-1", "reason": "r"}]})

    now = [1000.0]
    nextup = make_nextup(pool, ask, clock=lambda: now[0])
    assert nextup.refresh() is True
    assert nextup.refresh(force=True) is False
    assert nextup.view()["status"] == "running"
    gate.set()
    for _ in range(100):
        if nextup.view()["status"] == "ready":
            break
        threading.Event().wait(0.02)
    assert len(calls) == 1
    assert nextup.refresh() is False
    now[0] += 1801
    assert nextup.refresh() is True


def run_and_wait(nextup, action):
    started = action()
    for _ in range(200):
        if not nextup._running:
            break
        threading.Event().wait(0.01)
    return started


def test_tick_ranks_on_its_own_then_waits_until_a_pick_is_started():
    pool = pool_of([issue("SLM-1"), issue("SLM-2"), issue("SLM-3")])
    taken: set[str] = set()
    calls: list[int] = []

    def ask(prompt):
        calls.append(1)
        left = [c["id"] for c in json.loads(prompt)["candidates"]]
        return json.dumps({"picks": [{"id": i, "reason": "r"} for i in left[:2]]})

    nextup = make_nextup(pool, ask, taken)
    assert run_and_wait(nextup, nextup.tick) is True
    assert len(calls) == 1 and nextup.view()["count"] == 2
    assert nextup.tick() is False
    taken.add("SLM-3")
    assert nextup.tick() is False
    taken.add("SLM-1")
    view_before = nextup.view()
    assert [p["id"] for p in view_before["picks"]] == ["SLM-2"]
    assert run_and_wait(nextup, nextup.tick) is True
    assert len(calls) == 2


def test_tick_does_not_retry_straight_after_a_failure_and_goes_stale_on_the_clock():
    pool = pool_of([issue("SLM-1")])
    now = [1000.0]
    replies = iter(["no json", json.dumps({"picks": [{"id": "SLM-1", "reason": "r"}]})])
    nextup = make_nextup(pool, lambda prompt: next(replies), clock=lambda: now[0])
    assert run_and_wait(nextup, nextup.tick) is True
    assert nextup.view()["status"] == "error"
    assert nextup.tick() is False
    now[0] += 61
    assert run_and_wait(nextup, nextup.tick) is True
    assert nextup.view()["status"] == "ready"
    assert nextup.tick() is False
    now[0] += 1801
    assert nextup._running is False
    assert nextup.tick() is True


def test_pool_tells_the_agent_which_active_umbrella_a_ticket_belongs_to():
    parent = issue("SLM-50", title="Cert Mapping", status_type="started", has_children=True)
    child = issue("SLM-51", parent_id="SLM-50")
    pool = pool_of([child], board=[parent])
    candidate = pool.context["candidates"][0]
    assert candidate["parentTitle"] == "Cert Mapping"
    assert candidate["parentInProgress"] is True


def test_with_skill_appends_learnings_only_when_there_are_some(tmp_path):
    skill = tmp_path / "SKILL.md"
    skill.write_text("---\nname: n\n---\nRules.")
    learned = tmp_path / "learnings.md"
    assert "Learnings" not in with_skill("{}", skill, learned)
    learned.write_text("- Rule: pick siblings.")
    prompt = with_skill("{}", skill, learned)
    assert "Learnings from Elliot" in prompt and "pick siblings" in prompt
    assert prompt.index("Rules.") < prompt.index("pick siblings") < prompt.index("{}")


def test_starts_are_logged_with_the_pick_rank_and_fed_back_as_recent_decisions(tmp_path):
    log = tmp_path / "nextup.jsonl"
    pool = pool_of([issue("SLM-1"), issue("SLM-2"), issue("SLM-3")])
    taken: set[str] = set()
    reply = json.dumps({"picks": [{"id": "SLM-1", "reason": "a"}, {"id": "SLM-2", "reason": "b"}]})
    nextup = NextUp(
        1800,
        lambda: pool,
        lambda prompt: reply,
        lambda: set(taken),
        lambda i: {"id": i.id},
        record=lambda event: append_log(log, event),
    )
    run_and_wait(nextup, nextup.tick)
    taken.add("SLM-2")
    run_and_wait(nextup, nextup.tick)
    taken.add("SLM-3")
    run_and_wait(nextup, nextup.tick)
    events = [json.loads(line) for line in log.read_text().splitlines()]
    assert [e["type"] for e in events].count("ranked") >= 2
    started = [e for e in events if e["type"] == "started"]
    assert [(e["id"], e["pickRank"]) for e in started] == [("SLM-2", 2), ("SLM-3", None)]
    assert started[0]["title"] == "Title SLM-2"
    decisions = recent_decisions(log)
    assert decisions[0]["started"] == "SLM-2" and decisions[0]["wasPickRank"] == 2
    assert decisions[1]["wasPickRank"] is None
    assert recent_decisions(tmp_path / "missing.jsonl") == []


def test_the_agent_is_shown_every_eligible_ticket_not_a_window_of_them():
    pool = pool_of([issue(f"SLM-{n}", in_cycle=False, labels=("Tech Debt",)) for n in range(1, 61)])
    assert len(pool.context["candidates"]) == 60


def test_a_sub_issue_under_someone_elses_umbrella_is_held_even_when_unassigned_and_in_the_cycle():
    theirs = issue("SLM-1", parent_id="SLM-9", parent_assignee="Ed Chadwick", parent_mine=False)
    mine = issue("SLM-2", parent_id="SLM-8", parent_assignee="Elliot Putt", parent_mine=True)
    nobody = issue("SLM-3", parent_id="SLM-7")
    pool = pool_of([theirs, mine, nobody])
    assert ids(pool) == ["SLM-2", "SLM-3"]
    assert dict(pool.held) == {"SLM-1": "Ed's umbrella SLM-9"}


def test_parent_context_comes_from_the_fetched_ticket_when_the_parent_is_not_on_the_board():
    child = issue("SLM-1", parent_id="SLM-9", parent_title="Trades", parent_started=True)
    candidate = pool_of([child]).context["candidates"][0]
    assert candidate["parentTitle"] == "Trades" and candidate["parentInProgress"] is True


def test_a_start_from_the_drawer_is_logged_as_chosen_and_later_as_started_via_the_drawer(tmp_path):
    log = tmp_path / "nextup.jsonl"
    pool = pool_of([issue("SLM-1"), issue("SLM-2"), issue("SLM-3")])
    taken: set[str] = set()
    reply = json.dumps({"picks": [{"id": "SLM-1", "reason": "a"}, {"id": "SLM-2", "reason": "b"}]})
    nextup = NextUp(
        1800,
        lambda: pool,
        lambda prompt: reply,
        lambda: set(taken),
        lambda i: {"id": i.id},
        record=lambda event: append_log(log, event),
    )
    run_and_wait(nextup, nextup.tick)
    assert nextup.choose("SLM-2") == 2
    taken.update({"SLM-2", "SLM-3"})
    run_and_wait(nextup, nextup.tick)
    events = [json.loads(line) for line in log.read_text().splitlines()]
    chosen = [e for e in events if e["type"] == "chosen"]
    assert [(e["id"], e["pickRank"], e["via"]) for e in chosen] == [("SLM-2", 2, "drawer")]
    started = {e["id"]: e["via"] for e in events if e["type"] == "started"}
    assert started == {"SLM-2": "drawer", "SLM-3": "elsewhere"}


def test_starting_a_ticket_in_the_umbrella_column_leaves_it_there(tmp_path):
    from cyclecontrol.board import Board
    from cyclecontrol.config import Settings

    board = Board(Settings(demo=True, state_file=str(tmp_path / "s.json")))
    board.issues = [
        issue("SLM-1", status="Umbrella In Progress", status_type="started"),
        issue("SLM-2"),
    ]

    board.mark_in_progress("SLM-1")
    board.mark_in_progress("SLM-2")

    assert board.find("SLM-1").status == "Umbrella In Progress"
    assert board.find("SLM-2").status == "In Progress"
