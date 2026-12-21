import asyncio
import tempfile
from pathlib import Path

import pytest
from aiohttp.test_utils import TestClient, TestServer

from cyclecontrol import regression
from cyclecontrol.board import DEMO_ISSUES
from cyclecontrol.config import Settings
from cyclecontrol.server import App
from cyclecontrol.sessions import flags_of

REPO = regression.REPO
URL = f"https://github.com/{REPO}/pull/7"
READY = "2026-12-22T10:00:00Z"
READY_AT = 1797933600.0


class FakeReader:
    def __init__(self, statuses=None, files=("app/Thing.php",), labels=(), sha="abc"):
        self.status_list = statuses if statuses is not None else []
        self.files = list(files)
        self.label_list = list(labels)
        self.sha = sha
        self.calls = []

    def merge_sha(self, repo, number):
        self.calls.append("sha")
        return self.sha

    def statuses(self, repo, sha):
        self.calls.append("statuses")
        return self.status_list

    def labels(self, repo, number):
        self.calls.append("labels")
        return self.label_list

    def changed_files(self, repo, number):
        self.calls.append("files")
        return self.files


def job(state="success", name="fire-regression-e2e", at=READY):
    return {
        "context": f"ci/circleci: {name}",
        "state": state,
        "target_url": f"https://circleci.com/job/{name}",
        "updated_at": at,
    }


def run(reader, now, record=None):
    record = record or regression.new_record(REPO, 7)
    regression.advance(record, reader, now)
    return record


def test_deploying_until_the_regression_job_succeeds():
    record = run(FakeReader([job("pending")]), 100.0)
    assert record["state"] == "deploying"
    assert record["jobUrl"].endswith("fire-regression-e2e")
    assert run(FakeReader([]), 100.0)["state"] == "deploying"
    assert "labels" not in FakeReader([job("pending")]).calls


def test_a_failed_pipeline_job_stops_it_and_names_the_job():
    reader = FakeReader([job("pending"), job("failure", "deploy_staging_app")])
    record = run(reader, 100.0)
    assert record["state"] == "pipeline_failed"
    assert record["jobUrl"].endswith("deploy_staging_app")
    assert "deploy_staging_app" in record["reason"]


def test_bookkeeping_jobs_and_other_statuses_are_ignored_when_looking_for_a_failure():
    statuses = [
        job("error", "build/serial-start-1"),
        job("failure", "build/serial-end-1"),
        {"context": "aviator/checks", "state": "failure"},
        job("pending"),
    ]
    assert run(FakeReader(statuses), 100.0)["state"] == "deploying"


def test_no_changed_code_is_skipped_and_never_reads_labels():
    reader = FakeReader([job()], files=["docs/readme.md", "tests/a.php", "composer.json"])
    record = run(reader, READY_AT + 5)
    assert record["state"] == "skipped_no_code"
    assert "labels" not in reader.calls


@pytest.mark.parametrize(
    "path", ["app/A.php", "resources/js/a.ts", "routes/web.php", "database/m.php", "config/a.php"]
)
def test_code_under_any_of_the_five_folders_is_code(path):
    assert run(FakeReader([job()], files=["README.md", path]), READY_AT + 5)["state"] == "awaiting"


def test_awaiting_until_a_label_appears_then_the_label_decides():
    record = run(FakeReader([job()]), READY_AT + 60)
    assert record["state"] == "awaiting"
    assert record["readyAt"] == READY_AT
    for label, state in regression.VERDICT_LABELS.items():
        assert run(FakeReader([job()], labels=["other", label]), READY_AT + 90)["state"] == state


def test_twenty_minutes_after_the_job_with_no_label_gives_up_once_and_then_stops_polling():
    record = run(FakeReader([job()]), READY_AT + 1200)
    assert record["state"] == "awaiting"
    record = run(FakeReader([job()]), READY_AT + 1201, record)
    assert record["state"] == "no_verdict"
    assert not regression.due(record, READY_AT + 9999)


def test_a_settled_record_is_never_read_again_and_an_unsettled_one_waits_a_minute():
    record = run(FakeReader([job()], labels=["regression: passed"]), READY_AT + 5)
    assert not regression.due(record, READY_AT + 5000)
    waiting = run(FakeReader([job("pending")]), 1000.0)
    assert not regression.due(waiting, 1059.0) and regression.due(waiting, 1060.0)


def test_one_status_call_per_poll_while_deploying():
    reader = FakeReader([job("pending")])
    run(reader, 100.0)
    assert reader.calls == ["sha", "statuses"]


def test_street_and_other_bases_are_never_tracked_or_read():
    reader = FakeReader([job()])
    records = {}
    wanted = [
        ("SLM-1", "AgentSoftware/street", 3, "develop"),
        ("SLM-1", "AgentSoftware/consumer-v3", 4, "develop"),
        ("SLM-1", REPO, 5, "feature/stack-base"),
    ]
    assert regression.sweep(lambda _t: records, wanted, reader, lambda *a: None, 100.0) == []
    assert records == {} and reader.calls == []


def test_a_problem_is_announced_once():
    heard = []
    records = {}
    reader = FakeReader([job()], labels=["regression: failed"])
    wanted = [("SLM-1", REPO, 7, "develop")]
    for now in (READY_AT + 5, READY_AT + 100, READY_AT + 200):
        regression.sweep(lambda _t: records, wanted, reader, lambda t, m: heard.append(t), now)
    assert heard == ["SLM-1 needs you: Regression check failed"]


def test_passed_and_skipped_are_never_announced():
    heard = []
    for label in ("regression: passed", "regression: skipped"):
        records = {}
        regression.sweep(
            lambda _t, kept=records: kept,
            [("SLM-1", REPO, 7, "develop")],
            FakeReader([job()], labels=[label]),
            lambda t, m: heard.append(t),
            READY_AT + 5,
        )
    assert heard == []


def test_the_summary_shows_the_worst_pr_with_its_links():
    failed = run(FakeReader([job()], labels=["regression: failed"]), READY_AT + 5)
    passed = regression.new_record(REPO, 8)
    passed["state"] = "passed"
    summary = regression.summarise({failed["url"]: failed, passed["url"]: passed})
    assert (summary["kind"], summary["state"]) == ("problem", "failed")
    assert [link["label"] for link in summary["links"]] == ["CircleCI job", "PR", "PR comments"]
    assert summary["links"][2]["url"].startswith(URL)
    assert regression.summarise({}) is None
    assert regression.summarise({passed["url"]: passed})["links"] == []


def merged_prs(session):
    return [(REPO, 7, "develop")]


def started(folder):
    app = App(
        Settings(
            demo=True,
            state_file=str(Path(folder) / "s.json"),
            comments_file=str(Path(folder) / "c.json"),
        )
    )
    return app, next(i for i in DEMO_ISSUES if i.is_mine)


def test_the_session_keeps_the_records_across_a_restart_and_skips_unfinished_tickets():
    with tempfile.TemporaryDirectory() as folder:
        app, mine = started(folder)

        async def go():
            async with TestClient(TestServer(app.build())) as client:
                await client.post("/api/factory/start", json={"issueId": mine.id})

        asyncio.run(go())
        heard = []
        reader = FakeReader([job()], labels=["regression: could not test"])
        merged = lambda s: [(REPO, 7, "develop")]
        assert (
            app.sessions.sweep_regression(
                merged, reader, lambda t, m: heard.append(t), READY_AT + 5
            )
            == []
        )
        app.sessions.finish(mine.id)
        changed = app.sessions.sweep_regression(
            merged, reader, lambda t, m: heard.append(t), READY_AT + 5
        )
        assert changed == [mine.id]
        session = app.sessions.get(mine.id)
        assert session.summary(20)["regression"]["state"] == "could_not_test"
        assert heard == [f"{mine.id} needs you: Regression check could not test"]
        flags = flags_of(session)
        session.regression = {}
        app.sessions._apply_flags(session, flags)
        assert session.regression[URL]["state"] == "could_not_test"


def test_a_lint_failure_after_the_regression_job_fired_does_not_stop_it():
    reader = FakeReader(
        [job("success"), job("error", "lint-npm-audit"), job("error", "test-php-browser")]
    )
    record = run(reader, READY_AT + 60)
    assert record["state"] == "awaiting"


def test_a_failure_that_is_not_a_staging_deploy_is_ignored_while_deploying():
    record = run(FakeReader([job("pending"), job("error", "lint-npm-audit")]), 100.0)
    assert record["state"] == "deploying"


def test_a_failed_migrate_stops_it():
    record = run(FakeReader([job("pending"), job("failure", "migrate_staging")]), 100.0)
    assert record["state"] == "pipeline_failed"
    assert "migrate_staging" in record["reason"]


def test_a_deploy_that_never_finishes_gives_up_after_ninety_minutes():
    record = regression.new_record(REPO, 7, 1000.0)
    regression.advance(record, FakeReader([job("pending")]), 1000.0 + 89 * 60)
    assert record["state"] == "deploying"
    regression.advance(record, FakeReader([job("pending")]), 1000.0 + 91 * 60)
    assert record["state"] == "pipeline_failed"
    assert "90 minutes" in record["reason"]


def test_a_pr_whose_job_finished_before_labels_went_live_is_not_judged_and_not_shown():
    before = "2026-12-21T11:02:01Z"
    record = run(FakeReader([job("success", at=before)]), READY_AT)
    assert record["state"] == "untracked"
    assert record["state"] in regression.SETTLED
    assert regression.summarise({"u": record}) is None
    assert "labels" not in FakeReader([job("success", at=before)]).calls


def test_a_record_from_an_older_version_is_judged_again():
    stale = {**regression.new_record(REPO, 7), "v": 1, "state": "no_verdict", "notified": True}
    records = {URL: stale}
    reader = FakeReader([job("pending")])
    announced = []
    regression.sweep(
        lambda ticket: records,
        [("SLM-1", REPO, 7, "develop")],
        reader,
        lambda *a: announced.append(a),
        5000.0,
    )
    assert records[URL]["v"] == regression.VERSION
    assert records[URL]["state"] == "deploying"
    assert announced == []
