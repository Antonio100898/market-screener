"""Seconds-long check of an engine change on a fixed set of hard companies.

    python -m screener.checks.quick                       # recompute, diff, audit
    python -m screener.checks.quick --show 5              # more examples per moved field
    python -m screener.checks.quick --select --flagged LOG [--flagged LOG ...]
                                                   # rebuild the set from the rule below

Each company in `data/quick_check.json` is recomputed from the local cache in
worker processes, exactly as `derive` does, and compared with its last stored
snapshot. Nothing is written to the database or the shipped payload. Dashboard
rows are then built as export builds them (without live prices) and given the
audit's offline checks: values against the filing they name, arithmetic, and
stale inputs. The exit code is 1 on any audit failure or recompute error.
Moved fields are reported, not failed: after an engine change they are expected
and must be explained, then confirmed by the full gated run.

Selection rule (`--select`). Among dashboard-eligible snapshots, CIKs are
ordered by SHA-1 of the CIK (a fixed spread across the universe) and the first
PER_CATEGORY of each category are taken:

    edinet-consolidated / edinet-standalone   scope of the newest EDINET report
    foreign-annual           balance sheet from a 20-F or 40-F
    depositary-receipt       a receipt with a cover ratio other than 1
    bank / insurer           SEC SIC or TSE industry names a bank or an insurer
    lease-debt               lease-adjusted debt and an operating lease liability
    borrowings-debt          total debt summed from borrowings components
    split-dividends          a per-share dividend restated by a later split
    stale-facts              balance sheet more than 450 days before the selection day
    tickerless-deferred      cached snapshot without a dashboard ticker (derive only)

plus, from each `--flagged` regress log, the FLAGGED_PER_LOG tickers with the
most moved fields.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import time
from collections import Counter, defaultdict
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import date, timedelta
from pathlib import Path

from . import audit
from ..engine import evidence, profiles, store
from .regress import row_changes
from ..sources.edgar import EdgarClient
from ..engine.sync import (
    PRICEABLE_LISTINGS, _derive_cached_worker, _price_the_ratio_history,
    _valuation_fx_history, ship_row,
)
from ..engine.workers import worker_count

SET_FILE = Path(__file__).parents[1] / "data" / "quick_check.json"
PER_CATEGORY = 10
FLAGGED_PER_LOG = 50
_BANK = re.compile(r"\bbanks?\b|savings institution", re.I)
_REGRESS_EXAMPLE = re.compile(r"^ {6}(\S+) +.* -> ")


def _categories(cik: str, eligible: bool, industry: str | None, data: dict,
                today: date) -> list[str]:
    sources = data.get("sources") or {}
    reports = data.get("source_reports") or []
    form = (sources.get("total_assets") or {}).get("form") or ""
    receipt = data.get("receipt") or {}
    debt_concept = str((sources.get("total_debt") or {}).get("concept") or "").lower()
    per_share = (data.get("dividend_sources") or {}).get("per_share") or {}
    found = []
    if not eligible:
        return ["tickerless-deferred"]
    if cik.startswith("E") and reports:
        found.append(f"edinet-{reports[-1].get('scope')}")
    if form.startswith(("20-F", "40-F")):
        found.append("foreign-annual")
    if receipt.get("ratio") not in (None, 1, "1", 1.0):
        found.append("depositary-receipt")
    if industry and _BANK.search(industry):
        found.append("bank")
    if industry and "insurance" in industry.lower() and "agents" not in industry.lower():
        found.append("insurer")
    if data.get("lease_adjusted_debt") is not None and data.get("operating_lease_liability"):
        found.append("lease-debt")
    if "borrow" in debt_concept and "sum of component" in debt_concept:
        found.append("borrowings-debt")
    if any((source or {}).get("split_divisor") not in (None, 1, 1.0) for source in per_share.values()):
        found.append("split-dividends")
    balance = data.get("balance_sheet_date")
    if balance and date.fromisoformat(balance[:10]) < today - timedelta(days=450):
        found.append("stale-facts")
    return found


def _flagged(log: Path) -> list[str]:
    counts = Counter(match.group(1) for line in log.read_text(errors="replace").splitlines()
                     if (match := _REGRESS_EXAMPLE.match(line)))
    return [ticker for ticker, _ in counts.most_common(FLAGGED_PER_LOG)]


def select(conn, flagged_logs: list[Path], today: date | None = None) -> list[dict]:
    """The quick-check set under the rule in this module's docstring."""
    today = today or date.today()
    candidates: dict[str, list[str]] = defaultdict(list)
    tickers = {}
    for row in conn.execute(
            "SELECT s.cik, c.ticker, c.industry, s.data, c.ticker IS NOT NULL AND NOT "
            + store._PREFERRED_TICKER + " AS eligible FROM snapshot s JOIN company c USING (cik) "
            "WHERE s.status = 'ok' AND s.data IS NOT NULL"):
        for category in _categories(row["cik"], bool(row["eligible"]), row["industry"],
                                    json.loads(row["data"]), today):
            candidates[category].append(row["cik"])
        tickers[row["cik"]] = row["ticker"]
    reasons: dict[str, list[str]] = defaultdict(list)
    for category in sorted(candidates):
        spread = sorted(candidates[category], key=lambda cik: hashlib.sha1(cik.encode()).hexdigest())
        for cik in spread[:PER_CATEGORY]:
            reasons[cik].append(category)
    by_ticker = {ticker: cik for cik, ticker in tickers.items() if ticker}
    for log in flagged_logs:
        for ticker in _flagged(log):
            if ticker in by_ticker:
                reasons[by_ticker[ticker]].append(f"regress-flagged:{log.name}")
    return [{"cik": cik, "ticker": tickers.get(cik), "reasons": reasons[cik]}
            for cik in sorted(reasons)]


def _export_rows(conn, fresh: dict[str, dict], holdings: dict | None = None) -> list[dict]:
    """Fresh snapshots as export ships them, without a live quote (as regress does)."""
    rows = store.dashboard_rows(conn, ciks=list(fresh), data=fresh, holdings=holdings)
    for row in rows:
        closes = (store.price_history(conn, row["cik"])
                  if row.get("listed") in PRICEABLE_LISTINGS else [])
        row.update(profiles.enrich(row))
        _price_the_ratio_history(row, closes, _valuation_fx_history(conn, row))
        ship_row(row)
    return rows


def run(companies: list[dict], *, workers: int | None = None, show: int = 3,
        conn=None, cache_dir: Path | None = None, out=print) -> int:
    started = time.perf_counter()
    conn = conn or store.connect()
    edgar = EdgarClient() if cache_dir is None else None
    cache = Path(cache_dir) if cache_dir is not None else Path(edgar.cache_dir)
    ciks = [company["cik"] for company in companies]
    stored = {row["cik"]: (row["engine_version"], json.loads(row["data"]) if row["data"] else None)
              for row in conn.execute(
                  f"SELECT cik, engine_version, data FROM snapshot WHERE cik IN "
                  f"({','.join('?' * len(ciks))})", ciks)}
    # The tickers the last derive stored from SEC's map, read without rewriting them.
    known = dict(conn.execute("SELECT cik, ticker FROM company"))
    if edgar is not None:
        loader = evidence.EvidenceLoader(conn, edgar)
        identities = [loader.identity(cik, known.get(cik)) for cik in ciks]
    else:                                         # a bare local cache in tests
        identities = [(known.get(cik), None) for cik in ciks]
    tasks = [(cik, ticker, receipt, str(cache))
             for cik, (ticker, receipt) in zip(ciks, identities)]

    workers = worker_count(requested=workers)
    fresh: dict[str, dict] = {}
    errors: list[tuple[str, str]] = []
    audits: dict[str, list] = {}
    holdings = store.insider_holdings_by_cik(conn)
    # One pool: a row is audited as soon as it is derived, so audits fill the
    # time other workers spend on the slowest filers.
    with ProcessPoolExecutor(max_workers=workers) as pool:
        derives = {pool.submit(_derive_cached_worker, task): task[0] for task in tasks}
        checks = {}
        for future in as_completed(derives):
            cik = derives[future]
            try:
                _, result = future.result()
            except Exception as exc:              # report every failure, then fail the run
                errors.append((cik, repr(exc)[:160]))
                continue
            status, data = result if result is not None else (None, None)
            if status == "error" or data is None and status not in {"foreign", "no_xbrl"}:
                errors.append((cik, f"{status}: {(data or {}).get('error', '')}"[:160]))
            elif data is not None and (status == "ok" or data.get("cik")):
                # as `store.put_snapshot` keeps it; stored snapshots went through JSON
                stored_form = json.dumps(data)
                fresh[cik] = json.loads(stored_form)
                # export reshapes its row in place; it gets a copy of its own
                rows = _export_rows(conn, {cik: json.loads(stored_form)}, holdings)
                if rows:
                    checks[pool.submit(audit._audit_rows, rows, cache)] = cik
        derived_at = time.perf_counter()
        for future in as_completed(checks):
            audits[checks[future]] = future.result()

    moved: dict[str, list] = defaultdict(list)
    changed, older = set(), 0
    for cik in ciks:
        engine, before = stored.get(cik, (None, None))
        if cik not in fresh:
            continue
        if engine is not None and engine < store.ENGINE_VERSION:
            older += 1                            # an older engine's snapshot: no baseline
            continue
        for key, a, b in row_changes(before or {}, fresh[cik]):
            moved[key].append((cik, a, b))
            changed.add(cik)

    result = audit.summarize((item for cik in ciks for item in audits.get(cik, ())), quiet=True)
    totals = result["totals"]

    out(f"\nquick check: {len(ciks)} companies, {len(fresh)} recomputed on {workers} processes "
        f"in {derived_at - started:.1f}s, {len(audits)} dashboard rows audited, "
        f"{time.perf_counter() - started:.1f}s total")
    if older:
        out(f"  {older} stored snapshots predate engine v{store.ENGINE_VERSION}; not diffed")
    if moved:
        out(f"  {len(changed)} companies moved, {sum(map(len, moved.values()))} field changes:")
        for key in sorted(moved, key=lambda k: (-len(moved[k]), k)):
            hits = moved[key]
            examples = ", ".join(f"{cik} {a!r} -> {b!r}"[:90] for cik, a, b in hits[:show])
            out(f"    {key}  {len(hits)}: {examples}")
    else:
        out("  no field moved against the stored snapshots")
    out(f"  audit: values {totals['sourced_ok']} ok / {totals['sourced_bad']} wrong; "
        f"arithmetic {totals['derived_ok']} ok / {totals['derived_bad']} wrong; "
        f"stale {totals['mixed_dates']}")
    if result["problems"]:
        out("  audit failures: " + ", ".join(ticker for ticker, _ in result["problems"]))
    for cik, why in errors:
        out(f"  recompute error {cik}: {why}")
    return 1 if result["problems"] or errors else 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--select", action="store_true",
                    help="rewrite the company set from the selection rule")
    ap.add_argument("--flagged", type=Path, action="append", default=[],
                    help="with --select, a regress log whose flagged companies join the set")
    ap.add_argument("--workers", type=int,
                    help="processes at once (default: what free memory carries)")
    ap.add_argument("--show", type=int, default=3, help="examples per moved field")
    args = ap.parse_args(argv)
    if args.select:
        companies = select(store.connect(), args.flagged)
        SET_FILE.write_text(json.dumps({
            "rule": "screener/checks/quick.py module docstring",
            "selected": date.today().isoformat(),
            "flagged_logs": [log.name for log in args.flagged],
            "companies": companies,
        }, indent=1) + "\n", encoding="utf-8")
        print(f"wrote {len(companies)} companies to {SET_FILE}")
        return 0
    companies = json.loads(SET_FILE.read_text(encoding="utf-8"))["companies"]
    return run(companies, workers=args.workers, show=args.show)


if __name__ == "__main__":
    sys.exit(main())
