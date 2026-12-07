"""Full run before release: derive, regress, export a candidate, audit it, then ship.

    python -m screener.checks.gate                       # live prices
    python -m screener.checks.gate --no-prices           # offline: check only, never ship
    python -m screener.checks.gate --accept changes.json # changes explained by an engine change
    python -m screener.checks.gate --daily               # new filings only: stale or dirty snapshots

Stages run one after another, each in its own process so its memory is returned:

1. derive every dashboard-eligible snapshot from the local cache;
2. regress every shipped row against a fresh recomputation;
3. export a candidate payload next to the shipped one;
4. audit every candidate row offline.

The shipped `dashboard.json` is replaced, atomically, only when regress shows
no change outside `--accept` and the audit finds no wrong value, wrong
arithmetic or stale input. Otherwise the candidate stays for inspection and
the exit code is 1. Reports go to `--report-dir`.

An accept file lists the explained changes:
    [{"field": "ttm_eps", "tickers": ["AMD", "AMAT"], "reason": "..."},
     {"field": "sources.debt", "tickers": "*", "reason": "..."}]
`field` matches a moved field by prefix (`row_added` and `row_removed` for
rows entering or leaving, `recompute_failed` for a company regress could not
recompute); `tickers` is a list or "*".
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from ..engine import store
from ..engine.jobs import FULL_RUN_STATE
from ..engine.payload import PayloadRows
from ..engine.sync import DASHBOARD_JSON

CANDIDATE_JSON = DASHBOARD_JSON.with_name("dashboard.candidate.json")
_API = Path(__file__).resolve().parents[2]


def unexplained(changes: dict, accepted: list[dict]) -> dict:
    """The regress changes no accept entry explains."""
    out = {}
    for field, hits in changes.items():
        rules = [rule for rule in accepted if field.startswith(rule["field"])]
        left = [hit for hit in hits
                if not any(rule["tickers"] == "*" or hit[0] in rule["tickers"] for rule in rules)]
        if left:
            out[field] = left
    return out


def row_changes(shipped: Path, candidate: Path) -> dict:
    """Tickers the candidate adds or drops, in regress's change shape."""
    before = {ticker for ticker in PayloadRows(shipped).tickers if ticker}
    after = {ticker for ticker in PayloadRows(candidate).tickers if ticker}
    out = {}
    if after - before:
        out["row_added"] = [(ticker, None, "added") for ticker in sorted(after - before)]
    if before - after:
        out["row_removed"] = [(ticker, "shipped", None) for ticker in sorted(before - after)]
    return out


def _stage(name: str, args: list[str], log: Path, timings: dict) -> int:
    started = time.perf_counter()
    with log.open("a", encoding="utf-8") as out:
        out.write(f"\n== {name}: python -m {' '.join(args)}\n")
        out.flush()
        code = subprocess.run([sys.executable, "-m", *args], cwd=_API,
                              stdout=out, stderr=subprocess.STDOUT).returncode
    timings[name] = round(time.perf_counter() - started, 1)
    print(f"  {name}: exit {code}, {timings[name]:.0f}s", flush=True)
    return code


def _mark_running(started: str | None) -> None:
    conn = store.connect()
    if started:
        store.set_state(conn, FULL_RUN_STATE, started)
    else:
        conn.execute("DELETE FROM sync_state WHERE key = ?", (FULL_RUN_STATE,))
    conn.commit()
    conn.close()


def run(*, prices: bool, accept: Path | None, report_dir: Path,
        workers: int | None = None, daily: bool = False) -> int:
    """The stages in order; the hourly quote refresh waits while they run."""
    _mark_running(store._now())
    try:
        return _run(prices=prices, accept=accept, report_dir=report_dir, workers=workers, daily=daily)
    finally:
        _mark_running(None)


def stale_tickers() -> list[str]:
    """Tickers whose snapshots routine derive recomputes: older engine, or marked dirty."""
    conn = store.connect()
    try:
        stale = set(store.needs_recompute(conn, eligible_only=True))
        return sorted({ticker for cik, ticker in conn.execute(
            "SELECT cik, ticker FROM company WHERE ticker IS NOT NULL") if cik in stale})
    finally:
        conn.close()


def _ticker_args(path: Path, tickers) -> str:
    """An argument file (`@path`): a busy filing day names more tickers than a command line holds."""
    path.write_text(f"--ticker\n{','.join(tickers)}\n", encoding="utf-8")
    return f"@{path}"


def _run(*, prices: bool, accept: Path | None, report_dir: Path,
         workers: int | None = None, daily: bool = False) -> int:
    report_dir.mkdir(parents=True, exist_ok=True)
    log = report_dir / "full-run.log"
    timings: dict[str, float] = {}
    accepted = json.loads(accept.read_text(encoding="utf-8")) if accept else []
    extra = ["--workers", str(workers)] if workers else []
    regress_json = report_dir / "regress.json"
    print(f"{'daily' if daily else 'full'} run, reports in {report_dir}", flush=True)
    # Daily: same engine, so only snapshots whose evidence changed (marked dirty) or
    # that predate the engine are recomputed, compared and audited; the rest are
    # what the last checked run shipped. An engine bump makes every snapshot stale.
    checked = stale_tickers() if daily else None
    if daily:
        print(f"  {len(checked)} companies to recompute", flush=True)

    def finish(passed: bool, why: str) -> int:
        summary = {"passed": passed, "why": why, "seconds": timings}
        (report_dir / "result.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
        print(("PASSED: " if passed else "BLOCKED: ") + why, flush=True)
        return 0 if passed else 1

    if daily and not checked:
        regress_json.write_text(json.dumps({"companies": 0, "changes": {}}), encoding="utf-8")
    else:
        if _stage("derive", ["screener.engine.sync", "derive", *([] if daily else ["--every"]), *extra], log, timings):
            return finish(False, "derive failed")
        scope = [_ticker_args(report_dir / "regress-tickers.txt", checked)] if daily else ["--all"]
        if _stage("regress", ["screener.checks.regress", *scope, "--json", str(regress_json), *extra],
                  log, timings):
            return finish(False, "regress failed")
    left = unexplained(json.loads(regress_json.read_text(encoding="utf-8"))["changes"], accepted)
    (report_dir / "unexplained.json").write_text(json.dumps(left, indent=1, default=str),
                                                 encoding="utf-8")
    if left:
        return finish(False, f"{sum(map(len, left.values()))} unexplained changes in "
                             f"{len(left)} fields (unexplained.json)")
    if _stage("export", ["screener.engine.sync", "export", "--out", str(CANDIDATE_JSON),
                         *([] if prices else ["--no-prices"])], log, timings):
        return finish(False, "export failed")
    rows = row_changes(DASHBOARD_JSON, CANDIDATE_JSON)
    left = unexplained(rows, accepted)
    if left:
        (report_dir / "unexplained.json").write_text(json.dumps(left, indent=1), encoding="utf-8")
        return finish(False, f"rows added or removed: {left} (unexplained.json)")
    if daily:
        shipped = set(PayloadRows(CANDIDATE_JSON).tickers)
        added = {hit[0] for hit in rows.get("row_added", ())}
        audited = sorted((set(checked) | added) & shipped)
        scope = [_ticker_args(report_dir / "audit-tickers.txt", audited)] if audited else []
    else:
        scope = ["--all"]
    if scope and _stage("audit", ["screener.checks.audit", *scope, "--quiet", "--dashboard",
                                  str(CANDIDATE_JSON), *extra], log, timings):
        return finish(False, f"audit found wrong or stale figures (full-run.log); "
                             f"candidate kept at {CANDIDATE_JSON}")
    if not prices:   # a payload without quotes would blank every price in the UI
        return finish(True, f"all checks passed; unpriced candidate kept at {CANDIDATE_JSON}")
    os.replace(CANDIDATE_JSON, DASHBOARD_JSON)
    conn = store.connect()
    store.set_state(conn, "last_export", store._now())
    conn.commit()
    conn.close()
    return finish(True, f"{DASHBOARD_JSON} replaced")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--no-prices", action="store_true", help="export without live quotes")
    ap.add_argument("--accept", type=Path, help="JSON list of explained regress changes")
    ap.add_argument("--report-dir", type=Path,
                    default=_API.parent / "local" / f"full-run-{datetime.now():%Y-%m-%d-%H%M}")
    ap.add_argument("--workers", type=int, help="processes per stage (default: from free memory)")
    ap.add_argument("--daily", action="store_true",
                    help="only snapshots that are stale or marked dirty (no engine change)")
    args = ap.parse_args(argv)
    return run(prices=not args.no_prices, accept=args.accept, report_dir=args.report_dir,
               workers=args.workers, daily=args.daily)


if __name__ == "__main__":
    sys.exit(main())
