import asyncio
import time

from aiohttp.test_utils import TestClient, TestServer

from cyclecontrol.board import DEMO_ISSUES
from cyclecontrol.config import Settings
from cyclecontrol.pause import PauseGate, find_limit
from cyclecontrol.server import App

NOW = 1_800_000_000.0


def test_the_usage_limit_screens_claude_code_shows_are_recognised():
    hit, reset = find_limit("work work\n5-hour limit reached \u2219 resets 3pm\n", now=NOW)
    assert hit and reset > NOW
    hit, reset = find_limit("You've hit your limit \u00b7 resets 5pm (Europe/London)", now=NOW)
    assert hit and reset > NOW
    hit, reset = find_limit("Claude AI usage limit reached|1800003600", now=NOW)
    assert (hit, reset) == (True, 1800003600.0)
    hit, reset = find_limit(
        "Claude usage limit reached. Your limit will reset at 9:30 am.", now=NOW
    )
    assert hit and reset > NOW


def test_the_rate_limit_rejected_line_carries_its_reset_time():
    line = "[2026-12-18T17:23:59Z] rate_limit: rejected (seven_day) resets_at=1797631200"
    assert find_limit(line, now=NOW) == (True, 1797631200.0)


def test_talk_about_limits_in_code_or_chat_is_not_a_usage_limit():
    assert find_limit("The PR is over the size limit; split it.", now=NOW) == (False, 0.0)
    assert find_limit("rate limit reached in the Slack client, retrying", now=NOW) == (False, 0.0)
    assert find_limit("the usage limit reached message is shown to the user", now=NOW) == (
        False,
        0.0,
    )
    assert find_limit("old limit reached resets 3pm\n" + "x" * 3000, now=NOW) == (False, 0.0)


def gate(clock):
    store: dict = {}
    return PauseGate(lambda: dict(store), store.update, clock=lambda: clock[0]), store


def test_a_limit_pauses_until_it_resets_and_a_second_sighting_does_not_repeat_it():
    clock = [NOW]
    g, store = gate(clock)
    assert not g.paused()
    assert g.trip_limit(NOW + 3600) is True
    assert g.paused() and g.limited() and g.view()["limitUntil"] > NOW + 3600
    assert g.trip_limit(NOW + 3600) is False
    clock[0] = NOW + 3600 + 91
    assert not g.paused()
    assert PauseGate(lambda: dict(store), store.update, clock=lambda: clock[0]).paused() is False


def test_an_unreadable_reset_pauses_for_half_an_hour_and_the_switch_survives_a_restart():
    clock = [NOW]
    g, store = gate(clock)
    g.trip_limit(0)
    assert NOW + 29 * 60 < g.until < NOW + 33 * 60
    g.set_manual(True)
    again = PauseGate(lambda: dict(store), store.update, clock=lambda: clock[0])
    assert again.manual and again.paused()


def test_the_pause_route_stops_new_factory_builders_and_resuming_starts_them_again(tmp_path):
    app = App(
        Settings(
            demo=True,
            state_file=str(tmp_path / "s.json"),
            comments_file=str(tmp_path / "c.json"),
            factory_dir=str(tmp_path / "factory"),
        )
    )
    mine = next(i for i in DEMO_ISSUES if i.is_mine)

    async def go():
        async with TestClient(TestServer(app.build())) as client:
            bad = await client.post("/api/pause", json={"paused": "yes"})
            on = await (await client.post("/api/pause", json={"paused": True})).json()
            blocked = await client.post("/api/factory/start", json={"issueId": mine.id})
            shown = (await (await client.get("/api/state")).json())["pause"]
            off = await (await client.post("/api/pause", json={"paused": False})).json()
            started = await client.post("/api/factory/start", json={"issueId": mine.id})
            return (
                bad.status,
                on["paused"],
                blocked.status,
                shown["paused"],
                off["paused"],
                started.status,
            )

    assert asyncio.run(go()) == (400, True, 409, True, False, 200)
    assert time.time() > 0


def test_a_finished_tickets_old_comments_are_clipped_in_the_polled_state():
    from cyclecontrol.server import CLIPPED_CHARS, _clip

    assert _clip("short") == "short"
    assert _clip(None) is None
    clipped = _clip("x" * 5000)
    assert len(clipped) == CLIPPED_CHARS + 1 and clipped.endswith("\u2026")
