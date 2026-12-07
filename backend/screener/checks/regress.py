"""What an engine change did to every number, before it is shipped.

The unit tests pin about 320 synthetic fixtures. The product is 5,892 real
companies times some forty figures each, and the gap between those two is where
every defect in this engine has lived: a share count that moved for 62 filers, a
criterion resurrected after the engine withheld it, an option pool of 1.3 billion
per cent. Each was found by hand-writing a one-off comparison script, and three of
those scripts were themselves wrong — they forgot the dimensioned sidecar, or the
cover ratio, and reported companies as broken that were fine.

So the comparison lives here instead, built once, calling exactly what `derive`
calls. It recomputes a sample against the shipped dashboard and reports what moved,
bucketed by field. It answers the only question that matters after a change: did
this fix the eleven companies it was meant to fix, and what else did it touch?

    python -m screener.checks.regress                 # 600 companies, every field
    python -m screener.checks.regress --all           # every company
    python -m screener.checks.regress --field ttm_eps --sample 2000
    python -m screener.checks.regress --ticker EML,MKL,GYRE
"""
from __future__ import annotations

import argparse
import json
import random
from collections import defaultdict
from concurrent.futures import FIRST_COMPLETED, ProcessPoolExecutor, wait
from pathlib import Path

from ..engine import evidence, store
from ..engine.payload import PayloadRows
from ..sources.edgar import EdgarClient
from ..engine import profiles
from ..engine.sync import (
    DASHBOARD_JSON, PRICEABLE_LISTINGS, _QUOTE_FIELDS, _derive_cached_worker, _index_tickers,
    _price_the_ratio_history, _valuation_fx_history, apply_price, ship_row,
)
from ..engine.workers import worker_count

# Fields whose value is a live quote or a clock reading rather than a product of
# the engine. They differ on every run and would bury the fields that matter.
VOLATILE = frozenset({
    "price", "price_asof", "quote_time", "generated", "price_stats",
    "price_session", "market_state", "market_state_asof",
    "engine_version", "as_of",
})
# Fields the shipped row holds that derive does not produce: company metadata
# merged by the store, and quote, FX, history and index state set by export.
# Every other field comes from the fresh derive, so a field the engine stops
# emitting shows as removed.
EXPORT_OWNED = frozenset({
    "ticker", "name", "industry", "sector", "exchange",
    "incorporation", "listed", "management_holdings", *_QUOTE_FIELDS,
    "fx", "quote_refresh_warning", "price_history_warning",
    "price_history_basis", "price_stats", "index_memberships",
})
# How far a number may drift before it counts as moved: enough to ignore the last
# decimal place of a rounded figure, not enough to hide a real change.
TOLERANCE = 0.005


def _flat(row: dict, prefix: str = "") -> dict:
    """One row as {field: value}, nested dicts flattened onto dotted keys, so a
    change inside `annual_eps` or `profitability` is attributed to its own field
    rather than to the whole object."""
    out = {}
    for key, value in (row or {}).items():
        name = f"{prefix}{key}"
        # Current quote/clock fields really are volatile. Nested historical price
        # fields are not: they are rebuilt from the stored closes and must be
        # compared like every other UI value.
        if not prefix and key in VOLATILE:
            continue
        if isinstance(value, dict):
            out.update(_flat(value, f"{name}."))
        elif isinstance(value, list):
            out[name] = json.dumps(value, sort_keys=True)
        else:
            out[name] = value
    return out


def _moved(before, after) -> bool:
    if before == after:
        return False
    if isinstance(before, (int, float)) and isinstance(after, (int, float)):
        scale = max(abs(before), abs(after), 1e-9)
        return abs(before - after) / scale > TOLERANCE
    return True


def _price_history_for_row(conn, cik: str, row: dict) -> list:
    """Mirror export's identity gate for market history.

    A cached price series can outlive or predate a listing-identity decision.  The
    UI export deliberately withholds that series unless the company is currently
    resolved as listed, so the regression rebuild must do the same.
    """
    if row.get("listed") not in PRICEABLE_LISTINGS:
        return []
    return store.price_history(conn, cik)


def _fx_history_for_row(conn, row: dict) -> dict | None:
    """Mirror export's exact quote-to-reporting historical evidence."""
    return _valuation_fx_history(conn, row)


def _merged_row(shipped: dict, fresh: dict) -> dict:
    """A fresh derive plus only the shipped fields that export, not derive, owns."""
    return {**fresh, **{key: shipped[key] for key in EXPORT_OWNED if key in shipped}}


def _as_stored(conn, cik: str, status: str | None, fresh: dict) -> dict:
    """The row derive stores: while SEC facts are pending and nothing can be
    recomputed, `store.put_snapshot` keeps the stored figures under the pending note."""
    if status != "pending_facts" or fresh.get("cik"):
        return fresh
    stored = conn.execute("SELECT status, data FROM snapshot WHERE cik = ?", (cik,)).fetchone()
    if stored and stored["status"] == "ok" and stored["data"]:
        return json.loads(stored["data"])
    return fresh


def compare(sample: int | None, tickers: set[str] | None, field: str | None,
            progress=print, baseline: Path | None = None,
            workers: int | None = None) -> tuple[dict, int]:
    """Recompute and diff. Returns ({field: [(ticker, before, after), ...]}, companies)."""
    shipped = PayloadRows(baseline or DASHBOARD_JSON)
    rows = {t: i for i, t in enumerate(shipped.tickers) if t}
    if tickers:
        chosen = [rows[t] for t in tickers if t in rows]
    elif sample is None:
        chosen = list(rows.values())
    else:
        random.seed(0)  # the same companies every run, so two runs are comparable
        chosen = random.sample(list(rows.values()), min(sample, len(rows)))

    conn = store.connect()
    edgar = EdgarClient()
    index = _index_tickers(conn, edgar)
    loader = evidence.EvidenceLoader(conn, edgar)

    failed = []
    prepared = []
    for order, position in enumerate(chosen):
        cik, shipped_ticker = shipped.ciks[position], shipped.tickers[position]
        if (edgar.files.latest("sec_company_facts", cik) is None
                and edgar.files.latest("edinet_archive", cik) is None):
            continue
        ticker = index.get(cik, (shipped_ticker, None))[0] or shipped_ticker
        ticker, receipt = loader.identity(cik, ticker)
        task = (cik, ticker, receipt, str(edgar.cache_dir))
        prepared.append((order, position, task))

    # Each result is compared as soon as it arrives and only its differences are
    # kept, so neither payload is ever held whole. Differences carry their order
    # in `chosen` and are sorted back, keeping two reports directly diffable.
    found: dict[str, list] = defaultdict(list)
    jobs = {}
    max_workers = worker_count(requested=workers)
    max_in_flight = max_workers * 4
    total_jobs = len(prepared)
    progress(f"  {total_jobs} companies queued for recomputation on {max_workers} processes")
    prepared_iter = iter(prepared)

    with ProcessPoolExecutor(max_workers=max_workers) as pool:
        def submit_available() -> None:
            while len(jobs) < max_in_flight:
                try:
                    order, position, task = next(prepared_iter)
                except StopIteration:
                    return
                jobs[pool.submit(_derive_cached_worker, task)] = (order, position)

        submit_available()
        recomputed = 0
        while jobs:
            done, _ = wait(jobs, return_when=FIRST_COMPLETED)
            for future in done:
                order, position = jobs.pop(future)
                cik, ticker = shipped.ciks[position], shipped.tickers[position]
                recomputed += 1
                try:
                    _, result = future.result()
                    status, fresh = result if result is not None else (None, None)
                except Exception as exc:             # one bad filing must not stop the sweep
                    failed.append((ticker, repr(exc)[:80]))
                    continue
                if not fresh:
                    continue
                fresh = _as_stored(conn, cik, status, fresh)
                row = shipped.row(position)
                # `derive` is only half the pipeline. Export merges stored metadata into
                # the row and enriches it; retain fields that derive does not own.
                merged = {**_merged_row(row, fresh),
                          "last_filing": conn.execute(
                              "SELECT last_filing FROM company WHERE cik = ?", (cik,)
                          ).fetchone()["last_filing"]}
                # Settle with the exact quote already shown by the UI, so only engine
                # changes—not a live-price move—reach the comparison.
                apply_price(merged, row.get("price"))
                _price_the_ratio_history(
                    merged, _price_history_for_row(conn, cik, merged),
                    _fx_history_for_row(conn, merged))
                merged.update(profiles.enrich(merged))
                ship_row(merged)
                for key, before, after in row_changes(row, merged, field):
                    found[key].append((order, ticker, before, after))
            if recomputed % 250 < len(done):
                progress(f"  {recomputed}/{total_jobs} recomputed")
            submit_available()

    changes = {key: [hit[1:] for hit in sorted(hits, key=lambda hit: hit[0])]
               for key, hits in sorted(found.items())}
    if failed:
        progress(f"  {len(failed)} companies could not be recomputed: {failed[:3]}")
        changes["recompute_failed"] = [(ticker, why, None) for ticker, why in failed]
    return changes, len(chosen)


def row_changes(before: dict, after: dict, field: str | None = None):
    """(field, before, after) for every flattened field that moved."""
    old, new = _flat(before), _flat(after)
    for key in sorted(set(old) | set(new)):
        if field and not key.startswith(field):
            continue
        a, b = old.get(key), new.get(key)
        if _moved(a, b):
            yield key, a, b


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, fromfile_prefix_chars="@")
    ap.add_argument("--sample", type=int, default=600)
    ap.add_argument("--all", action="store_true", help="every company, not a sample")
    ap.add_argument("--field", help="only fields starting with this prefix")
    ap.add_argument("--ticker", help="comma-separated tickers instead of a sample")
    ap.add_argument("--show", type=int, default=6, help="examples per field")
    ap.add_argument("--baseline", type=Path,
                    help="dashboard payload to compare instead of the currently shipped one")
    ap.add_argument("--workers", type=int,
                    help="processes recomputing at once (default: what free memory carries)")
    ap.add_argument("--json", type=Path, help="also write every change to this file")
    args = ap.parse_args(argv)

    tickers = {t.strip().upper() for t in args.ticker.split(",")} if args.ticker else None
    changes, n = compare(None if args.all else args.sample, tickers, args.field,
                         baseline=args.baseline, workers=args.workers)
    if args.json:
        args.json.write_text(json.dumps({"companies": n, "changes": changes}, default=str),
                             encoding="utf-8")

    if not changes:
        print(f"\nno field moved across {n} companies")
        return 0
    print(f"\n{sum(len(v) for v in changes.values())} changes across {n} companies:\n")
    for key in sorted(changes, key=lambda k: -len(changes[k])):
        hits = changes[key]
        print(f"  {key}  —  {len(hits)} companies ({len(hits) / n * 100:.1f}%)")
        for ticker, before, after in hits[:args.show]:
            print(f"      {ticker:8s} {before!r} -> {after!r}")
        if len(hits) > args.show:
            print(f"      ... and {len(hits) - args.show} more")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
