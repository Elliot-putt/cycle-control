import asyncio

from aiohttp.test_utils import TestClient, TestServer

from cyclecontrol.board import DEMO_ISSUES
from cyclecontrol.config import Settings
from cyclecontrol.server import App


def post(tmp_path, issue_id):
    async def go():
        app = App(
            Settings(
                demo=True,
                state_file=str(tmp_path / "s.json"),
                comments_file=str(tmp_path / "c.json"),
            )
        )
        async with TestClient(TestServer(app.build())) as client:
            response = await client.post(f"/api/factory/{issue_id}/nuke")
            return response.status, app

    return asyncio.run(go())


def test_nuking_an_unknown_ticket_is_a_404(tmp_path):
    status, _ = post(tmp_path, "SLM-0")
    assert status == 404


def test_the_chief_can_nuke_a_ticket(tmp_path):
    mine = next(i for i in DEMO_ISSUES if i.is_mine)
    status, app = post(tmp_path, mine.id)
    assert status == 202
    assert app.nuker.job(mine.id) is not None
