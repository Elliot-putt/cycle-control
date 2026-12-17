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


def size_exception(tmp_path, body, monkeypatch=None):
    import subprocess
    from types import SimpleNamespace

    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True)

    async def go():
        app = App(
            Settings(
                demo=True,
                state_file=str(tmp_path / "s.json"),
                comments_file=str(tmp_path / "c.json"),
                factory_dir=str(tmp_path / "factory"),
            )
        )
        woken = []
        session = SimpleNamespace(
            factory=True,
            git_dir=repo / ".git",
            worktree=repo,
            work_path="",
            issue=SimpleNamespace(id="SLM-9"),
        )
        app.sessions.get = lambda issue_id: session if issue_id == "SLM-9" else None
        app.sessions.wake = lambda issue_id, prompt="", ignore_cap=False: woken.append(prompt)
        async with TestClient(TestServer(app.build())) as client:
            granted = await client.post("/api/factory/SLM-9/size-exception", json=body)
            missing = await client.post("/api/factory/SLM-0/size-exception", json=body)
            return granted.status, missing.status, woken

    return repo / ".git" / "spp-size-exception.json", asyncio.run(go())


def test_a_size_exception_is_written_for_the_size_gate_and_the_builder_is_told(tmp_path):
    import json

    path, (status, missing, woken) = size_exception(
        tmp_path, {"reason": "mechanical rename", "by": "elliot"}
    )
    assert (status, missing) == (200, 404)
    written = json.loads(path.read_text())
    assert written["reason"] == "mechanical rename" and written["by"] == "elliot"
    assert len(woken) == 1 and "size exception" in woken[0]
    overrides = (tmp_path / "factory" / "overrides.jsonl").read_text()
    assert "size_exception" in overrides and "mechanical rename" in overrides


def test_a_size_exception_needs_a_reason(tmp_path):
    path, (status, _missing, woken) = size_exception(tmp_path, {"reason": ""})
    assert status == 400 and not path.exists() and woken == []
