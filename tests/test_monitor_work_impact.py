import json

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.monitor.commit_stats import CommitRow, outlier_rows, summarize_commits


def _row(sha, day, lines, project="vault-music", deleted=0, files=1, generated=0):
    return CommitRow(project, sha, day, lines + generated, deleted, files, lines, deleted)


def test_commit_figures():
    rows = [
        _row("a" * 40, "2026-05-01", 10),
        _row("b" * 40, "2026-05-02", 10, files=4),
        _row("c" * 40, "2026-05-03", 21, deleted=4, generated=100),
        _row("d" * 40, "2026-06-01", 7000),
    ]

    summary = summarize_commits(rows, [])

    assert summary["totalCommits"] == 4
    assert summary["commitStats"] == {"mean": 1761, "median": 18, "mode": 10, "samples": 4}
    assert summary["commitBuckets"] == [
        {"edge": "10–25", "count": 2},
        {"edge": "25–50", "count": 1},
        {"edge": "6400+", "count": 1},
    ]
    assert summary["monthBoxes"][0] == {"month": "2026-05", "min": 10, "q1": 10, "median": 10, "q3": 18, "max": 25}
    assert summary["filesTouched"] == {"mean": 2, "median": 1, "p90": 3, "max": 4}
    assert summary["techVolume"]["clean"]["insertions"] == 7041
    assert summary["techVolume"]["excluded"] == {
        "label": "Excluded", "insertions": 100, "deletions": 0, "files": None, "churn": 100, "net": 100,
    }


def test_no_commits():
    assert summarize_commits([], []) == {"totalCommits": 0}


def test_outliers_leave_out_ledger_commits():
    rows = [
        _row("a" * 40, "2026-05-01", 50_000),
        _row("b" * 40, "2026-05-02", 60_000, project="p-potvin/agent-ledger"),
        _row("c" * 40, "2026-05-03", 39_999),
    ]
    assert [row.sha for row in outlier_rows(rows)] == ["a" * 40]

    found = [
        {"sha": "aaaaaaa", "cleanChurnLines": 50_000, "message": "New player"},
        {"sha": "eeeeeee", "cleanChurnLines": 90_000, "message": "Archive agent-ledger entries"},
        {"sha": "fffffff", "cleanChurnLines": 70_000, "message": None},
    ]
    assert [item["sha"] for item in summarize_commits(rows, found)["commitOutliers"]] == ["fffffff", "aaaaaaa"]


@pytest.fixture
def timeline(monkeypatch, tmp_path):
    monkeypatch.setenv("VW_TELEMETRY_REQUIRE_KEY", "1")
    monkeypatch.setenv("VW_TELEMETRY_API_KEY", "test-key")
    monkeypatch.setenv("VW_TIMELINE_ROOT", str(tmp_path / "timeline"))
    from app.routers.monitor.timeline import router

    app = FastAPI()
    app.include_router(router)
    return TestClient(app)


KEY = {"x-api-key": "test-key"}
TIMELINE = {"days": [{"date": "2026-12-26"}], "spoolDetailsByDate": {"2026-12-26": [{"time": "10:00", "keys": 3}]}}


def test_timeline_is_stored_and_read_in_parts(timeline):
    assert timeline.get("/monitor/timeline").status_code == 404

    stored = timeline.put("/monitor/timeline", content=json.dumps(TIMELINE), headers=KEY)

    assert stored.json() == {"status": "stored", "days": 1, "spool_days": 1}
    assert timeline.get("/monitor/timeline").json() == {"days": [{"date": "2026-12-26"}]}
    assert timeline.get("/monitor/timeline/spools/2026-12-26").json() == [{"time": "10:00", "keys": 3}]
    assert timeline.get("/monitor/timeline/spools/2026-12-25").json() == []


@pytest.mark.parametrize(
    ("body", "headers", "status"),
    [
        (json.dumps(TIMELINE), {}, 401),
        ("not json", KEY, 400),
        ("[]", KEY, 400),
        (json.dumps({"days": []}), KEY, 400),
        (json.dumps({"days": [1], "spoolDetailsByDate": {"../../etc/x": []}}), KEY, 400),
    ],
)
def test_a_bad_timeline_changes_nothing(timeline, body, headers, status):
    assert timeline.put("/monitor/timeline", content=body, headers=headers).status_code == status
    assert timeline.get("/monitor/timeline").status_code == 404


def test_spool_day_must_be_a_date(timeline):
    assert timeline.get("/monitor/timeline/spools/..%5Ctimeline").status_code in (400, 404)
    assert timeline.get("/monitor/timeline/spools/today").status_code == 400
