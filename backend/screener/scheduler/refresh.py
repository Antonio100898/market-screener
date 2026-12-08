"""Daily refresh: new SEC and EDINET filings in, the full checked run, then a new release out.

    python -m screener.scheduler.refresh          # backend worker; runs each day at SCREENER_REFRESH_TIME
    python -m screener.scheduler.refresh --now    # the same worker, with one run due immediately

The worker also keeps prices current every minute while markets are open (screener.publish.live_prices).

One durable job a day (PostgreSQL leases survive restarts). Its steps:
1. ingest: SEC daily index refetch (with filing share counts), missing Inline-XBRL
   statements of foreign filers, and EDINET reports, all since the last published run; and the
   past exchange rates of the currencies the stored companies use: Federal Reserve H.10,
   Yahoo for the currencies H.10 does not cover (a failed download is a warning, not a stop);
2. gate --daily: derive, regress and audit only the companies whose retained filings or
   snapshots changed in step 1 (marked dirty) or that predate the engine, and export a
   candidate (screener.checks.gate). Changes are accepted only for the step-1 companies; a full
   run (python -m screener.checks.gate) remains the check after an engine change;
3. publish: ship the export and publish a release with assumed-zero views.

Any failure or unexplained change stops the run: nothing is published, the current release
stays served, and the job records the step, the reason and the report directory, which
/api/v1/data-status shows as `last_refresh`.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import signal
import sqlite3
import subprocess
import sys
import threading
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Callable, Mapping

from sqlalchemy import select

from ..storage import source_files
from ..sources import fx_rates
from ..engine import store
from .durable_jobs import DurableJobRepository
from .job_runtime import DurableJobRuntime, JobContext, ScheduledOccurrence
from ..db.postgres import durable_job

KIND = "daily-refresh"
DAILY_TIME_STATE = "refresh_daily_time"
UNPUBLISHED_STATE = "refresh_unpublished_issuers"
DEFAULT_LOOKBACK_DAYS = 7
MAX_LOOKBACK_DAYS = 30
_API = Path(__file__).resolve().parents[2]
REPORT_ROOT = _API.parent / "local"
# Retained inputs a company derives from; a changed file is a new or corrected filing.


class StepFailed(RuntimeError):
    pass


@dataclass(frozen=True)
class RefreshSettings:
    daily_time: time | None   # local time of day; None: the time the worker first started
    workers: int | None

    @classmethod
    def from_env(cls) -> "RefreshSettings":
        raw = os.getenv("SCREENER_REFRESH_TIME", "").strip()
        workers = os.getenv("SCREENER_REFRESH_WORKERS", "").strip()
        try:
            daily = time.fromisoformat(raw) if raw else None
        except ValueError as error:
            raise ValueError("SCREENER_REFRESH_TIME must be HH:MM local time") from error
        if workers and (not workers.isdigit() or int(workers) < 1):
            raise ValueError("SCREENER_REFRESH_WORKERS must be a positive integer")
        return cls(daily, int(workers) if workers else None)


def daily_time(settings: RefreshSettings, conn, now: datetime) -> time:
    """The configured time, else the one recorded when the worker first started."""
    if settings.daily_time is not None:
        return settings.daily_time
    recorded = store.get_state(conn, DAILY_TIME_STATE)
    if recorded is None:
        recorded = now.astimezone().strftime("%H:%M")
        store.set_state(conn, DAILY_TIME_STATE, recorded)
        conn.commit()
    return time.fromisoformat(recorded)


def occurrences(at: time, now: datetime) -> list[ScheduledOccurrence]:
    """Today's run once its local time has come; enqueueing it again is a no-op."""
    local = now.astimezone()
    due = datetime.combine(local.date(), at, tzinfo=local.tzinfo)
    if local < due:
        return []
    due = due.astimezone(timezone.utc)
    return [ScheduledOccurrence(schedule_key=f"{KIND}:v1:{local.date().isoformat()}", scheduled_for=due,
                                kind=KIND, parameters={"day": local.date().isoformat()}, due_at=due, max_attempts=1)]


def immediate(now: datetime) -> ScheduledOccurrence:
    now = now.astimezone(timezone.utc).replace(microsecond=0)
    return ScheduledOccurrence(schedule_key=f"{KIND}:v1:now:{now.isoformat()}", scheduled_for=now, kind=KIND,
                               parameters={"day": now.astimezone().date().isoformat()}, due_at=now, max_attempts=1)


def evidence_fingerprints(files) -> dict[str, tuple]:
    """Each issuer's stored input files, by the checksum of their newest version."""
    from ..engine.evidence import EVIDENCE_KINDS
    return files.fingerprints(EVIDENCE_KINDS)


def snapshot_fingerprints(sqlite_path: Path) -> dict[str, str]:
    """Each stored snapshot, by content: ingest re-derives filers it refetches, and a
    new filing can change a snapshot (a pending note) without changing a retained file."""
    conn = sqlite3.connect(f"file:{sqlite_path.resolve()}?mode=ro", uri=True)
    try:
        return {cik: hashlib.sha256(f"{status}\0{data}".encode()).hexdigest()
                for cik, status, data in conn.execute("SELECT cik, status, data FROM snapshot")}
    finally:
        conn.close()


def changed_issuers(before: Mapping[str, tuple], after: Mapping[str, tuple]) -> set[str]:
    return {issuer for issuer in set(before) | set(after) if before.get(issuer) != after.get(issuer)}


def accept_rules(tickers: set[str]) -> list[dict]:
    """The gate's explained changes: every field of each company with new or corrected filings."""
    if not tickers:
        return []
    return [{"field": "", "tickers": sorted(tickers),
             "reason": "new or corrected filings retained since the last published refresh"}]


def last_refresh(connection) -> dict | None:
    """The newest refresh job as /api/v1/data-status reports it."""
    row = connection.execute(select(durable_job).where(durable_job.c.kind == KIND).order_by(
        durable_job.c.job_id.desc()).limit(1)).mappings().one_or_none()
    if row is None:
        return None
    checkpoint = dict(row["checkpoint"] or {})
    result = {key: checkpoint.get(key) for key in (
        "status", "started_at", "finished_at", "failed_step", "reason", "unexplained_changes",
        "report_path", "release_id", "changed_companies", "since", "filings_checked_through")}
    result["warnings"] = checkpoint.get("warnings") or []
    result["job_id"] = row["job_id"]
    if row["status"] in ("pending", "retry_wait"):
        result["status"] = "pending"
    elif row["status"] == "failed":  # the job itself stopped before recording an outcome
        result.update(status="failed", failed_step=result["failed_step"] or checkpoint.get("step"),
                      reason=row["error_summary"],
                      finished_at=row["finished_at"].isoformat() if row["finished_at"] else None)
    elif row["status"] == "running":
        result.update(status="running", failed_step=None)
    return result


def filings_checked(connection) -> dict | None:
    """What the published data has checked: per source, the date through which new filings
    were looked for, from the newest refresh that published a release."""
    checkpoint = connection.scalar(select(durable_job.c.checkpoint).where(
        durable_job.c.kind == KIND, durable_job.c.status == "succeeded",
        durable_job.c.checkpoint["status"].astext == "published").order_by(durable_job.c.job_id.desc()).limit(1))
    if not checkpoint:
        return None
    return {"through": checkpoint.get("filings_checked_through") or {}, "release_id": checkpoint.get("release_id"),
            "checked_at": checkpoint.get("finished_at")}


def _last_published_start(engine) -> date | None:
    with engine.connect() as connection:
        checkpoint = connection.scalar(select(durable_job.c.checkpoint).where(
            durable_job.c.kind == KIND, durable_job.c.status == "succeeded",
            durable_job.c.checkpoint["status"].astext == "published").order_by(durable_job.c.job_id.desc()).limit(1))
    return datetime.fromisoformat(checkpoint["started_at"]).astimezone().date() if checkpoint else None


class Steps:
    """The real steps: each heavy stage runs in its own process, as the gate's stages do."""

    def __init__(self, *, sqlite_path: Path, cache_dir: Path, workers: int | None):
        self.sqlite_path, self.cache_dir, self.workers = sqlite_path, cache_dir, workers

    def _run(self, name: str, args: list[str], log: Path) -> None:
        with log.open("a", encoding="utf-8") as out:
            out.write(f"\n== {name}: python -m {' '.join(args)}\n")
            out.flush()
            code = subprocess.run([sys.executable, "-m", *args], cwd=_API, stdout=out, stderr=subprocess.STDOUT,
                                  stdin=subprocess.DEVNULL).returncode
        if code:
            raise StepFailed(f"{name} exited {code} ({log})")

    def ingest(self, since: date, today: date, report_dir: Path) -> list[str]:
        log, warnings = report_dir / "ingest.log", []
        days = min(MAX_LOOKBACK_DAYS, max(1, (today - since).days + 1))
        self._run("sec daily", ["screener.engine.sync", "daily", "--days", str(days)], log)
        missing = self._foreign_without_inline()
        if missing:  # statements lost from the retained cache are fetched again
            self._run("sec inline", ["screener.engine.sync", "inline", *[arg for cik in missing for arg in ("--cik", cik)]], log)
        if os.getenv("EDINET_API_KEY"):
            self._run("edinet", ["screener.engine.sync", "edinet-import", "--from", since.isoformat(), "--to", today.isoformat()], log)
        else:
            warnings.append("EDINET_API_KEY is not set: Japanese filings were not refreshed.")
        # past exchange rates of the currencies our companies use; a failed source is a warning
        conn = sqlite3.connect(f"file:{self.sqlite_path.resolve()}?mode=ro", uri=True)
        try:
            currencies = store.market_currencies(conn)
        finally:
            conn.close()
        with log.open("a", encoding="utf-8") as out:
            try:
                warnings += fx_rates.download(source_files.open_local(), currencies,
                                              log=lambda line: out.write(f"\n== fx: {line}\n"))
            except Exception as error:  # the stored rates stay; the refresh goes on
                warnings.append(f"Exchange rates were not refreshed: {error}")
                out.write(f"\n== fx: {warnings[-1]}\n")
        return warnings

    def _foreign_without_inline(self) -> list[str]:
        from ..sources import inline_xbrl
        conn = sqlite3.connect(f"file:{self.sqlite_path.resolve()}?mode=ro", uri=True)
        try:
            ciks = [cik for (cik,) in conn.execute("SELECT s.cik FROM snapshot s JOIN company c USING (cik) "
                                                   "WHERE s.status = 'foreign' AND c.ticker IS NOT NULL")]
        finally:
            conn.close()
        return sorted(cik for cik in ciks if cik.isdigit()
                      and inline_xbrl.read_current_manifest(source_files.open_local(), cik) is None)

    def gate(self, accept: Path, report_dir: Path) -> int:
        from ..checks import gate
        return gate.run(prices=True, accept=accept, report_dir=report_dir, workers=self.workers, daily=True)

    def publish(self, report_dir: Path) -> int:
        from ..engine.sync import DASHBOARD_JSON
        report = report_dir / "publish.json"
        self._run("publish", ["screener.publish.retained_release", "--dashboard", str(DASHBOARD_JSON), "--report", str(report),
                              "--sqlite", str(self.sqlite_path),
                              *(["--workers", str(self.workers)] if self.workers else [])], report_dir / "publish.log")
        return json.loads(report.read_text(encoding="utf-8"))["release_id"]


class DailyRefresh:
    """The refresh job handler: it always returns an outcome; only a lost lease escapes."""

    def __init__(self, engine, steps, *, sqlite_path: Path, cache_dir: Path, report_root: Path = REPORT_ROOT,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc)):
        self.engine, self.steps, self.sqlite_path, self.cache_dir = engine, steps, sqlite_path, cache_dir
        self.report_root, self.clock = report_root, clock

    def _tickers(self, issuers: set[str]) -> set[str]:
        conn = sqlite3.connect(f"file:{self.sqlite_path.resolve()}?mode=ro", uri=True)
        try:
            return {ticker for cik, ticker in conn.execute("SELECT cik, ticker FROM company") if cik in issuers and ticker}
        finally:
            conn.close()

    def _checked_through(self, today: date) -> dict:
        """Per source, the last day whose new filings ingest looked for: SEC's daily index as
        read, EDINET's document list up to today when it was read at all."""
        conn = sqlite3.connect(f"file:{self.sqlite_path.resolve()}?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM sync_state WHERE key = 'last_daily_index'").fetchone()
        finally:
            conn.close()
        return {"SEC": row[0] if row else None, "EDINET": today.isoformat() if os.getenv("EDINET_API_KEY") else None}

    def _unpublished(self, issuers: set[str] | None) -> set[str]:
        """Issuers changed since the last published refresh, this run's included.

        A blocked or failed run publishes nothing, so its issuers stay recorded and
        are checked again until a release carries them. Each is marked dirty: the
        daily gate recomputes, compares and audits exactly the dirty snapshots.
        ``None`` clears the record after a publish.
        """
        conn = store.connect(self.sqlite_path)
        try:
            if issuers is None:
                conn.execute("DELETE FROM sync_state WHERE key = ?", (UNPUBLISHED_STATE,))
                conn.commit()
                return set()
            issuers = issuers | set(json.loads(store.get_state(conn, UNPUBLISHED_STATE) or "[]"))
            store.set_state(conn, UNPUBLISHED_STATE, json.dumps(sorted(issuers)))
            for cik in sorted(issuers):
                store.mark_snapshot_dirty(conn, cik, "new or corrected filings retained by the daily refresh")
            conn.commit()
            return issuers
        finally:
            conn.close()

    def __call__(self, context: JobContext) -> dict:
        started = self.clock()
        today = started.astimezone().date()
        since = _last_published_start(self.engine) or today - timedelta(days=DEFAULT_LOOKBACK_DAYS)
        report_dir = self.report_root / f"refresh-{started.astimezone():%Y-%m-%d-%H%M%S}"
        report_dir.mkdir(parents=True, exist_ok=True)
        outcome = dict(status="running", started_at=started.isoformat(), finished_at=None, failed_step=None, reason=None,
                       unexplained_changes=None, report_path=str(report_dir), release_id=None, changed_companies=None,
                       since=since.isoformat(), warnings=[])

        def step(name):
            context.save_checkpoint({**outcome, "step": name})

        def finish(status, failed_step=None, reason=None, **values):
            outcome.update(status=status, failed_step=failed_step, reason=reason, finished_at=self.clock().isoformat(), **values)
            (report_dir / "refresh.json").write_text(json.dumps(outcome, indent=1), encoding="utf-8")
            return outcome

        step("ingest")
        # A run stopped during ingest leaves its baseline behind; what it changed is unrecorded
        # until a later run compares against that baseline rather than its own start.
        baseline = self.report_root / "refresh-ingest-baseline.json"
        if baseline.exists():
            saved = json.loads(baseline.read_text(encoding="utf-8"))
            before = {issuer: tuple(map(tuple, files)) for issuer, files in saved["evidence"].items()}
            snapshots = saved["snapshots"]
        else:
            before, snapshots = evidence_fingerprints(source_files.open_local()), snapshot_fingerprints(self.sqlite_path)
            baseline.write_text(json.dumps({"evidence": before, "snapshots": snapshots}), encoding="utf-8")
        try:
            outcome["warnings"] = self.steps.ingest(since, today, report_dir)
        except Exception as error:
            return finish("failed", "ingest", str(error))
        issuers = (changed_issuers(before, evidence_fingerprints(source_files.open_local()))
                   | changed_issuers(snapshots, snapshot_fingerprints(self.sqlite_path)))
        tickers = self._tickers(self._unpublished(issuers))
        baseline.unlink()
        outcome["filings_checked_through"] = self._checked_through(today)
        outcome["changed_companies"] = len(tickers)
        accept = report_dir / "accept.json"
        accept.write_text(json.dumps(accept_rules(tickers), indent=1), encoding="utf-8")

        step("gate")
        try:
            code = self.steps.gate(accept, report_dir)
        except Exception as error:
            return finish("failed", "gate", str(error))
        if code:
            result = _json(report_dir / "result.json") or {}
            left = _json(report_dir / "unexplained.json") or {}
            count = sum(len(hits) for hits in left.values())
            return finish("blocked" if count else "failed", "gate", result.get("why") or f"gate exited {code}",
                          unexplained_changes=count)
        outcome["unexplained_changes"] = 0

        step("publish")
        try:
            release = self.steps.publish(report_dir)
        except Exception as error:
            return finish("failed", "publish", str(error))
        self._unpublished(None)
        return finish("published", release_id=release)


def _json(path: Path):
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def _lower_priority() -> None:
    """Below normal, inherited by every stage, so the machine stays responsive during a run."""
    if os.name == "nt":
        import ctypes
        kernel32 = ctypes.windll.kernel32
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel32.SetPriorityClass(kernel32.GetCurrentProcess(), 0x00004000)  # BELOW_NORMAL_PRIORITY_CLASS
    else:
        os.nice(10)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Run the daily refresh worker.")
    parser.add_argument("--now", action="store_true", help="also make one run due immediately")
    args = parser.parse_args(argv)
    from ..db.postgres import create_postgres_engine
    settings = RefreshSettings.from_env()
    _lower_priority()
    conn = store.connect()
    try:
        at = daily_time(settings, conn, datetime.now(timezone.utc))
    finally:
        conn.close()
    engine = create_postgres_engine()
    jobs = DurableJobRepository(engine)
    handler = DailyRefresh(engine, Steps(sqlite_path=store.DEFAULT_DB, cache_dir=store.DEFAULT_DB.parent,
                                         workers=settings.workers),
                           sqlite_path=store.DEFAULT_DB, cache_dir=store.DEFAULT_DB.parent)
    if args.now:
        jobs.enqueue_scheduled(**vars(immediate(datetime.now(timezone.utc))))
    runtime = DurableJobRuntime(jobs, lambda now: occurrences(at, now), {KIND: handler}, worker_count=1,
                                poll_interval=timedelta(seconds=30), lease_duration=timedelta(minutes=10),
                                heartbeat_interval=timedelta(minutes=1))
    stop = threading.Event()
    for name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        if hasattr(signal, name):
            signal.signal(getattr(signal, name), lambda *_: stop.set())
    print(f"refresh worker: daily at {at:%H:%M} local; live prices every minute while markets are open", flush=True)
    runtime.start()
    from ..publish import live_prices
    live_prices.start(engine, store.DEFAULT_DB, stop)
    try:
        while not stop.wait(5):
            pass
    finally:
        runtime.stop(timeout=600)
    return 0


if __name__ == "__main__":
    sys.exit(main())
