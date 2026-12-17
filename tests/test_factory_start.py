import asyncio

from aiohttp.test_utils import TestClient, TestServer

from cyclecontrol.config import Settings
from cyclecontrol.server import App


def run(tmp_path, issue_id):
    async def go():
        app = App(
            Settings(
                demo=True,
                state_file=str(tmp_path / "s.json"),
                comments_file=str(tmp_path / "c.json"),
            )
        )
        async with TestClient(TestServer(app.build())) as client:
            blank = await client.post("/api/factory/start", json={})
            response = await client.post("/api/factory/start", json={"issueId": issue_id})
            return blank.status, response.status, app

    return asyncio.run(go())


def test_starting_an_unknown_ticket_is_a_404_and_a_blank_request_a_400(tmp_path):
    blank, status, _ = run(tmp_path, "SLM-0")
    assert (blank, status) == (400, 404)


def test_the_chief_can_start_a_builder_on_a_ticket_on_the_board(tmp_path):
    from cyclecontrol.board import DEMO_ISSUES

    mine = next(i for i in DEMO_ISSUES if i.is_mine)
    _, status, app = run(tmp_path, mine.id)
    assert status == 200
    assert app.sessions.get(mine.id) is not None
