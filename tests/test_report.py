import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from cyclecontrol import report
from cyclecontrol.board import DEMO_ISSUES
from cyclecontrol.config import Settings
from cyclecontrol.server import App

PR = "https://github.com/o/r/pull/1856"


def test_a_wait_on_a_pr_keeps_the_number_or_the_link():
    stored = report.normalise(
        {
            "kind": "waiting_on_pr",
            "waitingOn": ["1856", "PR #7", PR],
            "reason": "needs the hook",
            "by": "chief",
        },
        now=5.0,
    )
    assert stored["waitingOn"] == ["#1856", "#7", PR]
    assert (stored["owner"], stored["by"], stored["at"]) == ("nobody", "chief", 5.0)


def test_a_decision_defaults_to_elliot_and_may_belong_to_the_chief():
    assert (
        report.normalise({"kind": "needs-decision", "reason": "which table?"})["owner"] == "elliot"
    )
    owned = report.normalise({"kind": "needs_decision", "reason": "x", "owner": "chief"})
    assert owned["owner"] == "chief" and owned["waitingOn"] == []


def test_clear_gives_an_empty_report():
    assert report.normalise({"kind": "clear"}) == {}


@pytest.mark.parametrize(
    "body",
    [
        {"kind": "blocked", "reason": "x"},
        {"kind": "waiting_on_pr", "waitingOn": ["#1"]},
        {"kind": "waiting_on_pr", "waitingOn": [], "reason": "x"},
        {"kind": "waiting_on_pr", "waitingOn": ["SLM-1"], "reason": "x"},
        {"kind": "waiting_on_ticket", "waitingOn": ["#1"], "reason": "x"},
        {"kind": "needs_decision", "reason": "x", "owner": "bob"},
    ],
)
def test_an_unusable_report_is_refused_with_a_reason(body):
    with pytest.raises(report.ReportError):
        report.normalise(body)


def test_bare_pr_numbers_resolve_against_the_tickets_repo():
    stored = report.normalise({"kind": "waiting_on_pr", "waitingOn": ["#9", PR], "reason": "x"})
    assert report.pr_urls(stored, "o/r") == ["https://github.com/o/r/pull/9", PR]
    assert report.pr_urls(stored, "") == [PR]


def test_a_wait_is_settled_only_when_every_pr_has_merged_and_is_checked_at_most_every_two_minutes():
    stored = report.normalise({"kind": "waiting_on_pr", "waitingOn": ["#1", "#2"], "reason": "x"})
    states = {"https://github.com/o/r/pull/1": "MERGED", "https://github.com/o/r/pull/2": "OPEN"}
    assert report.settled(stored, "o/r", states.get, 1000.0) is False
    assert report.settled(stored, "o/r", states.get, 1010.0) is None
    states["https://github.com/o/r/pull/2"] = "CLOSED"
    assert report.settled(stored, "o/r", states.get, 1200.0) is True


def test_a_wait_on_a_ticket_or_a_decision_is_never_settled_by_a_pr_check():
    ticket = report.normalise({"kind": "waiting_on_ticket", "waitingOn": ["slm-2"], "reason": "x"})
    assert ticket["waitingOn"] == ["SLM-2"]
    assert report.settled(ticket, "o/r", lambda url: "MERGED", 9999.0) is None


def started(tmp_path):
    app = App(
        Settings(
            demo=True,
            state_file=str(tmp_path / "s.json"),
            comments_file=str(tmp_path / "c.json"),
        )
    )
    mine = next(i for i in DEMO_ISSUES if i.is_mine)
    return app, mine


def test_a_report_is_stored_shown_in_the_state_and_cleared():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        app, mine = started(Path(folder))

        async def go():
            async with TestClient(TestServer(app.build())) as client:
                await client.post("/api/factory/start", json={"issueId": mine.id})
                bad = await client.post(f"/api/sessions/{mine.id}/report", json={"kind": "nope"})
                missing = await client.post(
                    "/api/sessions/SLM-0/report",
                    json={"kind": "needs_decision", "reason": "x"},
                )
                good = await client.post(
                    f"/api/sessions/{mine.id}/report",
                    json={
                        "kind": "waiting_on_pr",
                        "waitingOn": ["#1856"],
                        "reason": "needs the hook",
                        "by": "chief",
                    },
                )
                shown = await (await client.get("/api/state")).json()
                got = await (await client.get(f"/api/sessions/{mine.id}/report")).json()
                cleared = await client.post(
                    f"/api/sessions/{mine.id}/report", json={"kind": "clear"}
                )
                after = await (await client.get(f"/api/sessions/{mine.id}/report")).json()
                return bad.status, missing.status, good.status, shown, got, cleared.status, after

        bad, missing, good, shown, got, cleared, after = asyncio.run(go())
    assert (bad, missing, good, cleared) == (400, 404, 200, 200)
    mine_view = next(s for s in shown["sessions"] if s["id"] == mine.id)
    assert mine_view["report"]["waitingOn"] == ["#1856"] and got["report"]["by"] == "chief"
    assert after == {"report": {}}


def test_a_report_survives_a_restart_and_goes_when_the_builder_wakes():
    import tempfile
    from pathlib import Path

    from cyclecontrol.sessions import flags_of

    with tempfile.TemporaryDirectory() as folder:
        app, mine = started(Path(folder))

        async def go():
            async with TestClient(TestServer(app.build())) as client:
                await client.post("/api/factory/start", json={"issueId": mine.id})
                await client.post(
                    f"/api/sessions/{mine.id}/report",
                    json={"kind": "needs_decision", "reason": "which table?"},
                )

        asyncio.run(go())
        session = app.sessions.get(mine.id)
        flags = flags_of(session)
        assert flags["report"]["reason"] == "which table?"
        session.report = {}
        app.sessions._apply_flags(session, flags)
        assert session.report["kind"] == "needs_decision"
        app.sessions.wake(mine.id, "carry on")
        assert session.report == {}


def test_sweep_clears_a_report_once_its_prs_have_merged():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        app, mine = started(Path(folder))

        async def go():
            async with TestClient(TestServer(app.build())) as client:
                await client.post("/api/factory/start", json={"issueId": mine.id})
                await client.post(
                    f"/api/sessions/{mine.id}/report",
                    json={"kind": "waiting_on_pr", "waitingOn": [PR], "reason": "x"},
                )

        asyncio.run(go())
        assert app.sessions.sweep_reports(lambda url: "OPEN", 1000.0) == []
        assert app.sessions.get(mine.id).report
        assert app.sessions.sweep_reports(lambda url: "MERGED", 2000.0) == [mine.id]
        assert app.sessions.get(mine.id).report == {}


def test_the_open_route_hands_web_links_to_the_browser_and_refuses_anything_else(
    tmp_path, monkeypatch
):
    from cyclecontrol import server

    opened = []
    monkeypatch.setattr(server, "open_in_browser", opened.append)
    app, _mine = started(tmp_path)

    async def go():
        async with TestClient(TestServer(app.build())) as client:
            good = await client.post("/api/open", json={"url": "https://github.com/o/r/pull/1"})
            file = await client.post("/api/open", json={"url": "file:///etc/passwd"})
            junk = await client.post("/api/open", json={"url": "https://x y"})
            none = await client.post("/api/open", data="nope")
            return good.status, file.status, junk.status, none.status

    assert asyncio.run(go()) == (200, 400, 400, 400)
    assert opened == ["https://github.com/o/r/pull/1"]


def test_a_reworking_report_needs_no_reference_and_defaults_to_nobody():
    stored = report.normalise({"kind": "reworking", "reason": "Elliot asked for a policy"})
    assert (stored["kind"], stored["waitingOn"], stored["owner"]) == ("reworking", [], "nobody")
    with pytest.raises(report.ReportError):
        report.normalise({"kind": "reworking"})


def test_a_reworking_report_clears_when_the_builder_hands_over_again(tmp_path):
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as folder:
        app, mine = started(Path(folder))

        async def go():
            async with TestClient(TestServer(app.build())) as client:
                await client.post("/api/factory/start", json={"issueId": mine.id})
                await client.post(
                    f"/api/sessions/{mine.id}/report",
                    json={"kind": "reworking", "reason": "policy rework"},
                )

        asyncio.run(go())
        session = app.sessions.get(mine.id)
        stamp = session.report["at"]
        session.progress = lambda: type("P", (), {"phase": "human", "phase_at": stamp - 5})()
        assert app.sessions.sweep_reports(lambda url: "OPEN", stamp + 1) == []
        session.progress = lambda: type("P", (), {"phase": "execute", "phase_at": stamp + 5})()
        assert app.sessions.sweep_reports(lambda url: "OPEN", stamp + 1) == []
        session.progress = lambda: type("P", (), {"phase": "human", "phase_at": stamp + 5})()
        assert app.sessions.sweep_reports(lambda url: "OPEN", stamp + 1) == [mine.id]
        assert session.report == {}


def test_a_web_page_cannot_drive_the_app(tmp_path, monkeypatch):
    from cyclecontrol import server

    monkeypatch.setattr(server, "open_in_browser", lambda url: None)
    app, _mine = started(tmp_path)

    async def go():
        async with TestClient(TestServer(app.build())) as client:
            ours = client.make_url("/").origin()
            body = '{"url": "https://github.com/o/r"}'
            same = await client.post("/api/open", data=body, headers={"Origin": str(ours)})
            plain = await client.post("/api/open", data=body)
            foreign = await client.post(
                "/api/open", data=body, headers={"Origin": "https://evil.example"}
            )
            rebound = await client.post(
                "/api/open", data=body, headers={"Host": "evil.example:8770"}
            )
            site = await client.post(
                "/api/open", data=body, headers={"Sec-Fetch-Site": "cross-site"}
            )
            read = await client.get("/api/state", headers={"Host": "evil.example"})
            return (
                same.status,
                plain.status,
                foreign.status,
                rebound.status,
                site.status,
                read.status,
            )

    assert asyncio.run(go()) == (200, 200, 403, 403, 403, 403)
