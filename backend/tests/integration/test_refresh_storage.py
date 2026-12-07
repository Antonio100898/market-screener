"""The daily refresh publishes only after a clean gate; otherwise the current release stays served."""
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func, select

from screener.scheduler import refresh
from screener.engine import store
from screener.publish.company_queries import CompanyQueryRepository
from screener.scheduler.durable_jobs import DurableJobRepository
from screener.scheduler.job_runtime import JobContext
from screener.db.postgres import data_release

from test_publication_storage import storage, pytestmark  # noqa: F401  (fixture and skip marker)

NOW = datetime(2026, 12, 2, 6, tzinfo=timezone.utc)


class FakeSteps:
    """Ingest writes one company's new filing; the gate and publish answer as told."""

    def __init__(self, cache, *, gate_code=0, why=None, unexplained=None, fail=None):
        self.cache, self.gate_code, self.why, self.unexplained, self.fail = cache, gate_code, why, unexplained, fail
        self.calls, self.accepted, self.since = [], None, None

    def ingest(self, since, today, report_dir):
        self.calls.append("ingest")
        self.since = since
        if self.fail == "ingest":
            raise refresh.StepFailed("sec daily exited 1")
        (self.cache / "companyfacts_0000001800.json").write_text('{"facts": "amended"}')
        return ["EDINET_API_KEY is not set: Japanese filings were not refreshed."]

    def gate(self, accept, report_dir):
        self.calls.append("gate")
        self.accepted = json.loads(accept.read_text())
        if self.gate_code:
            (report_dir / "result.json").write_text(json.dumps({"passed": False, "why": self.why}))
            if self.unexplained:
                (report_dir / "unexplained.json").write_text(json.dumps(self.unexplained))
        return self.gate_code

    def publish(self, report_dir):
        self.calls.append("publish")
        if self.fail == "publish":
            raise refresh.StepFailed("publish exited 1")
        return 42


@pytest.fixture
def world(tmp_path):
    cache = tmp_path / "cache"
    cache.mkdir()
    for cik in ("0000001800", "0000320193"):
        (cache / f"companyfacts_{cik}.json").write_text('{"facts": "filed"}')
    database = tmp_path / "screener.db"
    conn = store.connect(database)
    conn.executemany("INSERT INTO company (cik, ticker) VALUES (?, ?)", [("0000001800", "ABT"), ("0000320193", "AAPL")])
    for cik in ("0000001800", "0000320193"):
        store.put_snapshot(conn, cik, "ok", {"cik": cik})
    conn.commit()
    conn.close()
    return cache, database, tmp_path / "reports"


def run(engine, steps, world, now=NOW):
    cache, database, reports = world
    jobs = DurableJobRepository(engine)
    jobs.enqueue_scheduled(**vars(refresh.immediate(now)))
    claimed = jobs.claim_next(owner="refresh", lease_duration=timedelta(minutes=5), now=now, allowed_kinds={refresh.KIND})
    handler = refresh.DailyRefresh(engine, steps, sqlite_path=database, cache_dir=cache, report_root=reports, clock=lambda: now)
    outcome = handler(JobContext(claimed.job, threading.Event(), jobs, claimed.lease, lambda: now))
    jobs.complete(claimed.lease, final_checkpoint=outcome, now=now)
    return CompanyQueryRepository(engine, cursor_secret=b"refresh-test-cursor-secret-0123456789").status()["last_refresh"]


def releases(engine):
    with engine.connect() as connection:
        return connection.scalar(select(func.count()).select_from(data_release))


def test_clean_run_publishes_and_accepts_only_companies_with_new_filings(storage, world, monkeypatch):
    monkeypatch.delenv("EDINET_API_KEY", raising=False)
    engine, _ = storage
    steps = FakeSteps(world[0])
    status = run(engine, steps, world)
    assert steps.calls == ["ingest", "gate", "publish"]
    assert steps.accepted == [{"field": "", "tickers": ["ABT"],
                               "reason": "new or corrected filings retained since the last published refresh"}]
    assert status["status"] == "published" and status["release_id"] == 42 and status["changed_companies"] == 1
    assert status["filings_checked_through"] == {"SEC": None, "EDINET": None}
    with engine.connect() as connection:
        assert refresh.filings_checked(connection)["release_id"] == 42
    assert status["failed_step"] is None and status["unexplained_changes"] == 0
    assert status["warnings"] == ["EDINET_API_KEY is not set: Japanese filings were not refreshed."]
    assert status["since"] == (NOW.astimezone().date() - timedelta(days=refresh.DEFAULT_LOOKBACK_DAYS)).isoformat()
    later = NOW + timedelta(days=1)
    run(engine, FakeSteps(world[0]), world, later)
    # the next run reads new filings from the start of the last published one
    second = FakeSteps(world[0])
    run(engine, second, world, later + timedelta(days=1))
    assert second.since == later.astimezone().date()


def test_unexplained_change_stops_the_run_and_publishes_nothing(storage, world):
    engine, _ = storage
    before = releases(engine)
    unexplained = {"ttm_eps": [["MSFT", 1.0, 2.0], ["AMD", 3.0, 4.0]], "row_removed": [["XOM", "shipped", None]]}
    steps = FakeSteps(world[0], gate_code=1, why="3 unexplained changes in 2 fields (unexplained.json)", unexplained=unexplained)
    status = run(engine, steps, world)
    assert steps.calls == ["ingest", "gate"] and releases(engine) == before
    assert (status["status"], status["failed_step"], status["unexplained_changes"]) == ("blocked", "gate", 3)
    assert status["reason"].startswith("3 unexplained changes") and status["report_path"]


@pytest.mark.parametrize("fail, step", [("gate", "gate"), ("ingest", "ingest"), ("publish", "publish")])
def test_failed_step_keeps_the_current_release_and_names_the_step(storage, world, fail, step):
    engine, _ = storage
    before = releases(engine)
    steps = FakeSteps(world[0], gate_code=1 if fail == "gate" else 0, why="audit found wrong or stale figures (full-run.log)",
                      fail=fail)
    status = run(engine, steps, world)
    assert (status["status"], status["failed_step"]) == ("failed", step)
    assert "publish" not in steps.calls or fail == "publish"
    assert releases(engine) == before and status["finished_at"]
    assert status["unexplained_changes"] in (None, 0)


def dirty(database):
    conn = store.connect(database)
    try:
        return sorted(row[0] for row in conn.execute("SELECT cik FROM snapshot_dirty"))
    finally:
        conn.close()


def test_blocked_companies_are_checked_and_accepted_again_until_a_release_carries_them(storage, world):
    engine, _ = storage
    cache, database, _ = world
    steps = FakeSteps(cache, gate_code=1, why="1 unexplained changes in 1 fields (unexplained.json)",
                      unexplained={"ttm_eps": [["MSFT", 1.0, 2.0]]})
    run(engine, steps, world)
    # the daily gate recomputes exactly the dirty snapshots
    assert dirty(database) == ["0000001800"]

    quiet = FakeSteps(cache)
    quiet.ingest = lambda since, today, report_dir: []   # no new filing this time
    status = run(engine, quiet, world, NOW + timedelta(days=1))
    assert quiet.accepted[0]["tickers"] == ["ABT"] and status["status"] == "published"

    after = FakeSteps(cache)
    after.ingest = lambda since, today, report_dir: []
    run(engine, after, world, NOW + timedelta(days=2))
    assert after.accepted == []


def test_a_snapshot_rederived_by_ingest_counts_as_changed(storage, world):
    engine, _ = storage
    cache, database, _ = world
    steps = FakeSteps(cache)

    def ingest(since, today, report_dir):   # a new filing indexed: same facts, new pending note
        conn = store.connect(database)
        store.put_snapshot(conn, "0000320193", "ok", {"cik": "0000320193", "data_pending": {"accession": "new"}})
        conn.commit()
        conn.close()
        return []

    steps.ingest = ingest
    run(engine, steps, world)
    assert steps.accepted[0]["tickers"] == ["AAPL"]


def test_a_run_stopped_during_ingest_leaves_its_baseline_for_the_next_run(storage, world):
    engine, _ = storage
    cache, _, reports = world
    steps = FakeSteps(cache, fail="ingest")

    def stopped(since, today, report_dir):   # the filing lands, then the run dies
        (cache / "companyfacts_0000001800.json").write_text('{"facts": "amended"}')
        raise refresh.StepFailed("sec daily exited 1")

    steps.ingest = stopped
    run(engine, steps, world)
    assert (reports / "refresh-ingest-baseline.json").exists()

    quiet = FakeSteps(cache)
    quiet.ingest = lambda since, today, report_dir: []
    run(engine, quiet, world, NOW + timedelta(days=1))
    assert quiet.accepted[0]["tickers"] == ["ABT"]
    assert not (reports / "refresh-ingest-baseline.json").exists()
