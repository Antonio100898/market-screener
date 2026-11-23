"""Populate and refresh the local store.

    python -m screener.sync bootstrap [--limit N]   from the cache already on disk
    python -m screener.sync bulk                    download SEC's 1.4GB companyfacts.zip
    python -m screener.sync daily                   catch up via the daily index
    python -m screener.sync derive                  recompute dashboard-eligible snapshots
    python -m screener.sync derive --all-snapshots  recompute every cached snapshot
    python -m screener.sync cover                   what each filing's cover says the ticker is
    python -m screener.sync export                  write dashboard.json
    python -m screener.sync quotes                  refresh every dashboard quote
    python -m screener.sync dera --from 2021q1      dimensioned + extension facts
    python -m screener.sync status

Raw facts are never re-derived from the network when the engine changes — only
when the company actually files something new. A new filing can restate years we
already hold, so the trigger is "has it filed since we fetched", never "do we
have the latest period".
"""
from __future__ import annotations

import argparse
import getpass
import io
import json
import math
import os
import sys
import tempfile
import zipfile
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import median

import httpx

from . import evidence, pricestats, profiles, sectors, store
from . import normalize
from .balance import (STALE_FOR_PRICING_DAYS, oldest_end, settled_debt,
                      tangible_book_inputs, tangible_book_refusal)
from .normalize import PendingFilingFactsError, UnsupportedFilerError, build_snapshot
from .sources import cover, dera, indexes, ifrs_workbook, jpx
from .sources import insiders as insider_data
from .sources import edinet
from .sources.edinet import EdinetClient, EdinetError, directors as edinet_directors
from .sources.edinet_mapper import ADAPTER_KIND as EDINET_ADAPTER, build_edinet_companyfacts
from .sources.edgar import EdgarClient, EdgarError, NoXbrlDataError
from .sources.prices import YahooPriceProvider

BULK_FACTS_URL = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"
BULK_SUBMISSIONS_URL = "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip"
DAILY_INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{year}/QTR{qtr}/form.{ymd}.idx"
DASHBOARD_JSON = Path(__file__).parent / "static" / "dashboard.json"
PRICEABLE_LISTINGS = frozenset({"y", "external"})


def _statement_source_namespace(snap) -> str:
    """Source taxonomy for history, independent of one withheld current total."""
    statement_anchor = next(
        (fact for fact in (
            snap.total_assets, snap.total_liabilities,
            snap.current_assets, snap.current_liabilities,
        ) if fact is not None),
        None,
    )
    return (statement_anchor.provenance.tag.partition(":")[0]
            if statement_anchor is not None else "us-gaap")


@contextmanager
def _cancellable(pool: Executor):
    """An executor that drops queued work when its job stops early.

    A cancelled job raises out of its loop; without this the pool's exit would
    still run every queued filer before the cancellation took effect."""
    try:
        yield pool
    finally:
        pool.shutdown(wait=True, cancel_futures=True)


def _print_progress(message: str, done: int = 0, total: int = 0) -> None:
    print(f"  {message}" if not total else f"  {message} ({done}/{total})", flush=True)


def _facts_path(edgar: EdgarClient, cik: str) -> Path:
    return edgar.cache_dir / f"companyfacts_{cik}.json"


def _derive_cached_worker(task: tuple):
    """Read and derive one cached filer in a process with no database handle."""
    cik, ticker, receipt, cache_dir, *options = task
    assume_absent_zero = bool(options[0]) if options else False
    cache = Path(cache_dir)
    fp = cache / f"companyfacts_{cik}.json"
    if not fp.exists():
        return cik, None
    bundle = evidence.EvidenceBundle(
        cik=cik,
        ticker=ticker,
        facts=json.loads(fp.read_text()),
        dimensioned=dera.load_sidecar(cache, cik),
        receipt=receipt,
    )
    return cik, _derive_evidence(
        bundle, assume_absent_zero=assume_absent_zero)


def _source(fact) -> dict | None:
    """Compact provenance for the payload: enough to open the exact filing.

    A summed or derived figure carries each component, because its own filing
    metadata belongs to whichever component was newest and describes none of the
    others."""
    if fact is None:
        return None

    def one(p) -> dict:
        src = {"tag": p.tag, "form": p.form, "accn": p.accession,
               "end": p.period_end.isoformat() if p.period_end else None,
               "filed": p.filed.isoformat() if p.filed else None}
        if p.unit:
            src["unit"] = p.unit
        if p.document:
            src["document"] = p.document
        if p.canonical_tag and p.document:
            src["canonical_tag"] = p.canonical_tag
        # A fact read on a share-class axis is not the one that tag holds without a
        # dimension: BCSS files 1,500,000 weighted shares dimension-free and
        # 10,000,000 for the class its ticker names. Provenance that omits the axis
        # points at a filing where the figure is a different number.
        if p.segments:
            src["segments"] = p.segments
        # The concept carries the caveat the tag cannot: "Dividends (aggregate —
        # may include preferred and noncontrolling)" was built for 203 rows and
        # then dropped here, so none of them ever showed it.
        if "(" in p.concept:
            src["concept"] = p.concept
        return src

    def leaves(p) -> list:
        # a component can itself be a sum; the reader wants the filings, not the
        # intermediate constructions
        if not p.components:
            return []
        out = []
        for child in p.components:
            out.extend(leaves(child) or [child])
        return out

    p = fact.provenance
    src = one(p)
    if (parts := leaves(p)):
        src["components"] = [one(c) for c in parts]
    return src


def _duration_source(fact, unit: str | None = None) -> dict | None:
    """A duration fact whose start is required to identify the exact context."""
    src = _source(fact)
    if src is not None and fact.provenance.period_start is not None:
        src["start"] = fact.provenance.period_start.isoformat()
    if src is not None and unit is not None:
        src.setdefault("unit", unit)
    return src


def _without_filing(companyfacts: dict, filing: tuple[str, str]) -> dict:
    """A Company Facts view before an incomplete accession appeared.

    SEC normally retains every older fact when a new filing arrives. Removing only
    the pending accession therefore reconstructs the last complete evidence set and
    lets the current engine recompute it, instead of retaining stale arithmetic or
    dropping the company while SEC finishes ingesting the new filing.
    """
    filed, accn = filing
    facts = {}
    for namespace, taxonomy in (companyfacts.get("facts") or {}).items():
        kept_taxonomy = {}
        for tag, tagdata in taxonomy.items():
            units = {}
            for unit, entries in (tagdata.get("units") or {}).items():
                kept = [e for e in entries
                        if (e.get("filed"), e.get("accn", "")) != (filed, accn)]
                if kept:
                    units[unit] = kept
            if units:
                kept_taxonomy[tag] = {**tagdata, "units": units}
        if kept_taxonomy:
            facts[namespace] = kept_taxonomy
    return {**companyfacts, "facts": facts}


def _derive(cik: str, ticker: str, facts: dict,
            dimensioned: dict | None = None,
            receipt: dict | None = None, *,
            assume_absent_zero: bool = False) -> tuple[str, dict | None]:
    """Snapshot flattened for the dashboard."""
    pending: dict | None = None
    try:
        snap = build_snapshot(ticker, cik, facts, assume_absent_zero=assume_absent_zero,
                              dimensioned=dimensioned, receipt=receipt)
    except PendingFilingFactsError as exc:
        filed, accession = exc.filing
        pending = {
            "kind": "SEC_FACTS_PENDING",
            "filed": filed,
            "accession": accession,
            "note": ("A newer annual filing is indexed, but SEC structured statements "
                     "are not complete yet; calculations use the last complete filing."),
        }
        try:
            snap = build_snapshot(
                ticker, cik, _without_filing(facts, exc.filing),
                assume_absent_zero=assume_absent_zero,
                dimensioned=dimensioned, receipt=receipt,
                foreign_identity_filing=exc.filing)
        except UnsupportedFilerError:
            return "pending_facts", {"data_pending": pending}
        except Exception as fallback_exc:
            return "error", {"error": repr(fallback_exc)[:200], "data_pending": pending}
    except UnsupportedFilerError:
        return "foreign", None
    except Exception as exc:  # a malformed filing must not stop a 4,000-company run
        return "error", {"error": repr(exc)[:200]}
    # A current cross-period balance mismatch can deliberately withhold total
    # assets from the UI. Statement history is independent evidence, so infer its
    # namespace from any surviving core balance fact instead of silently falling
    # back to US-GAAP (which erased BCS's valid IFRS annual ratios).
    source_namespace = _statement_source_namespace(snap)
    if (facts.get("_adapter") or {}).get("statement_basis") == "canonical":
        statement_taxonomy = normalize._with_fiscal_calendar(
            facts.get("facts", {}).get("canonical", {}))
        statement_taxonomy.canonical_adapter = True
    else:
        statement_taxonomy = (
            normalize._ifrs_as_us_gaap(facts.get("facts", {}).get("ifrs-full", {}))
            if source_namespace == "ifrs-full"
            else facts.get("facts", {}).get("us-gaap", {})
        )
        statement_taxonomy = normalize._with_fiscal_calendar(statement_taxonomy)
    statement_taxonomy.reporting_currency = snap.reporting_currency
    statement_taxonomy.currency_adapter = snap.reporting_currency != "USD" or bool(
        getattr(statement_taxonomy, "canonical_adapter", False))
    historical_ratios = normalize.annual_ratios(
        statement_taxonomy, snap.annual_net_income,
        snap.annual_revenue, snap.annual_operating_income,
        annual_eps=snap.annual_eps,
        annual_share_counts=snap.annual_share_counts,
        annual_gross_profit=snap.annual_gross_profit)
    operating_return_history = _operating_return_history(snap)
    conservative_return_history = _operating_return_history(
        snap, snap.conservative_operating_returns)
    for year, values in operating_return_history.items():
        historical_ratios.setdefault(year, {}).update(values)
    latest_operating_return = (
        {key: value for key, value in
         operating_return_history[max(operating_return_history)].items()
         if key != "operating_return_evidence"}
        if operating_return_history else None)
    latest_conservative_return = (
        {key: value for key, value in
         conservative_return_history[max(conservative_return_history)].items()
         if key != "operating_return_evidence"}
        if conservative_return_history else None)
    # An estimate is useful only when it replaces at least one strict blank. A
    # separately named payload field prevents the UI (or a downstream consumer)
    # from confusing this lower bound with a filing-exact operating return.
    estimated_metrics = ("nopat_roic", "ronta")
    fills_strict_gap = bool(
        latest_conservative_return
        and latest_conservative_return.get("nopat", 0) > 0
        and latest_conservative_return.get("operating_return_assumptions")
        and all(latest_conservative_return.get(metric, 0) > 0
                for metric in estimated_metrics)
        and any(
            latest_conservative_return.get(metric, 0) > 0
            and (latest_operating_return or {}).get(metric) is None
            for metric in estimated_metrics
        ))
    if fills_strict_gap:
        latest_conservative_return["status"] = "CONSERVATIVE_LOWER_BOUND"
        latest_conservative_return["note"] = (
            "Lower-bound estimate: absent optional deductions are counted as zero. "
            "Exact reported returns are shown separately."
        )
    else:
        latest_conservative_return = None
    if receipt and receipt.get("ratio"):
        _restate_historical_ratios(historical_ratios, Decimal(str(receipt["ratio"])))
    dividend_years = _dividend_years(snap)
    # already on the receipt basis: the ratio restatement above must not touch it
    for year in dividend_years:
        if year in snap.annual_dividends_per_share:
            historical_ratios.setdefault(year, {})["dividends_per_share"] = float(
                snap.annual_dividends_per_share[year].value)
    settled_debt_value = settled_debt(snap)[0]
    lease_adjusted_debt = (
        settled_debt_value + snap.operating_lease_liability.value
        if settled_debt_value is not None and snap.operating_lease_liability is not None
        else None)
    asset_quality, asset_sources = _asset_quality(snap, statement_taxonomy)
    row = {
        "cik": cik,
        "ticker": ticker,
        "ttm_eps": float(snap.ttm_eps) if snap.ttm_eps is not None else None,
        # What the trailing figure actually is. The composite is FY + YTD - prior
        # YTD, but where a quarter is missing or contradicts, the engine falls back
        # to the audited year and said nothing: the panel labelled a figure eight
        # months old "latest 12 months", and a P/E built on it looked current.
        "ttm_basis": _ttm_basis(snap),
        "ttm_eps_vintage": {d: float(v) for d, v in snap.ttm_eps_vintage.items()},
        "balance_sheet_date": snap.balance_sheet_date.isoformat() if snap.balance_sheet_date else None,
        "annual_eps": {str(y): float(f.value) for y, f in sorted(snap.annual_eps.items())},
        "annual_net_income": {str(y): float(f.value)
                              for y, f in sorted(snap.annual_net_income.items())},
        # The weighted denominator reported in the filing. The panel formerly
        # inferred this from total net income / EPS, which is not valid when the
        # EPS numerator has a narrower scope (ZWS continuing operations, LP units).
        "annual_weighted_shares": {str(y): float(f.value)
                                   for y, f in sorted(snap.annual_share_counts.items())},
        # dividends as reported for each of the ten fiscal-year slots; a year with
        # no reported figure is absent, never zero
        "annual_dividends_per_share": _dividend_series(
            snap.annual_dividends_per_share, dividend_years),
        "annual_dividends_paid": _dividend_series(snap.annual_dividends_paid, dividend_years),
        "dividend_sources": {
            "per_share": {str(y): _duration_source(
                snap.annual_dividends_per_share[y], f"{snap.reporting_currency}/shares")
                for y in dividend_years if y in snap.annual_dividends_per_share},
            "paid": {str(y): _duration_source(
                snap.annual_dividends_paid[y], snap.reporting_currency)
                for y in dividend_years if y in snap.annual_dividends_paid},
        },
        # the yield is struck on the company's newest fiscal year, and only when
        # that year reported dividends per share
        "dividend_yield_year": (dividend_years[-1] if dividend_years
                                and dividend_years[-1] in snap.annual_dividends_per_share
                                else None),
        # Retained as engine evidence: EPS nets preferred dividends while the
        # income tag generally does not.
        "annual_preferred_dividends": {str(y): float(v) for y, v in
                                       sorted(snap.annual_preferred_dividends.items())} or None,
        "ttm_net_income": float(snap.ttm_net_income) if snap.ttm_net_income is not None else None,
        "assumptions": sorted(snap.assumed_zero),
        # prose_gaps reads the share-conversion note at export
        "context_notes": list(snap.context_notes),
        # the earnings and the share count describe different securities: export
        # withholds P/E and P/TBV rather than pricing either
        "basis_conflict": snap.basis_conflict,
        # kept so P/E, P/TBV and market cap can be priced at export without
        # refetching anything
        "tbvps": _tbvps(snap),
        "bvps": _bvps(snap),
        "ncavps": _ncavps(snap),
        "asset_quality": asset_quality,
        # chapter-13 comparison material; dollar figures repeated here so the UI
        # can show working capital and capitalization without a second request
        "annual_revenue": {str(y): float(f.value)
                           for y, f in sorted(snap.annual_revenue.items())},
        "annual_gross_profit": {str(y): float(f.value)
                                for y, f in sorted(snap.annual_gross_profit.items())},
        "ttm_revenue": float(snap.ttm_revenue) if snap.ttm_revenue is not None else None,
        "annual_operating_income": {str(y): float(f.value)
                                    for y, f in sorted(snap.annual_operating_income.items())},
        "profitability": _profitability(snap, historical_ratios),
        "debt_to_equity": _debt_to_equity(snap),
        # the same ratios at each of the last fiscal year ends, each struck on its
        # own year's report. The price multiples are completed at export, where the
        # price history lives; the vintage EPS series is their denominator.
        "annual_ratios": historical_ratios,
        "operating_returns": latest_operating_return,
        "operating_returns_estimate": latest_conservative_return,
        "current_assets": float(snap.current_assets.value) if snap.current_assets else None,
        "current_liabilities": (float(snap.current_liabilities.value)
                                if snap.current_liabilities else None),
        "long_term_debt": (float(snap.long_term_debt.value) if snap.long_term_debt
                           else 0.0 if "debt" in snap.assumed_zero else None),
        "total_debt": (float(snap.total_debt.value) if snap.total_debt
                       else 0.0 if "debt" in snap.assumed_zero else None),
        "operating_lease_liability": (
            float(snap.operating_lease_liability.value)
            if snap.operating_lease_liability else None),
        "lease_adjusted_debt": (
            float(lease_adjusted_debt) if lease_adjusted_debt is not None else None),
        "lease_cost": float(snap.lease_cost.value) if snap.lease_cost else None,
        # Employee options as a share of the count they will dilute. Absent for the
        # filers that grant restricted stock instead, and absent is not zero.
        "options": (float(snap.options_outstanding.value)
                    if snap.options_outstanding else None),
        "rsus": float(snap.rsus_outstanding.value) if snap.rsus_outstanding else None,
        **_equity_awards(snap),
        # Borrowings with rollup and parts already reconciled. The panel adds it to the market value of the common to price the whole
        # enterprise, and None here means unknown rather than debt-free.
        "debt": float(settled_debt_value) if settled_debt_value is not None else None,
        "total_assets": float(snap.total_assets.value) if snap.total_assets else None,
        "total_liabilities": (float(snap.total_liabilities.value)
                              if snap.total_liabilities else None),
        "preferred_stock": float(snap.preferred_stock.value) if snap.preferred_stock else None,
        # P/TBV meets the price on tangible book's oldest input, pieces of sums included
        "tangible_book_asof": _iso(oldest_end(tangible_book_inputs(snap))),
        # tangible book refused for a reason a price cannot fix: no P/TBV at any price
        "tangible_book_withheld": tangible_book_refusal(snap),
        "earnings_asof": max((f.provenance.period_end for f in snap.ttm_eps_inputs
                              if f.provenance.period_end), default=None) and
                         max(f.provenance.period_end for f in snap.ttm_eps_inputs
                             if f.provenance.period_end).isoformat(),
        "shares": float(snap.shares_outstanding.value) if snap.shares_outstanding else None,
        # what the cover of a named filing says this ticker is, when it was read
        "receipt": receipt,
        # the cover page's own count, kept only so a depositary ratio can be seen:
        # a receipt count on the cover beside an ordinary count in the statements
        "cover_shares": float(snap.cover_shares.value) if snap.cover_shares else None,
        "owner_earnings": _owner_earnings_row(snap),
        "short_term_debt": (float(snap.short_term_debt.value) if snap.short_term_debt
                            else 0.0 if {"debt", "short_term_debt"}
                            & snap.assumed_zero else None),
        "goodwill": float(snap.goodwill.value) if snap.goodwill else None,
        "intangibles": float(snap.intangibles.value) if snap.intangibles else None,
        "noncontrolling_interest": (float(snap.noncontrolling_interest.value)
                                    if snap.noncontrolling_interest else None),
        "temporary_equity": (float(snap.temporary_equity.value)
                             if snap.temporary_equity else None),
        # per-figure provenance: which tag, in which filing, dated when — the
        # reader can open the exact document behind every number
        "sources": {name: src for name, src in (
            # the two headline flows, which had no provenance at all: a reader
            # comparing the panel against a filing needs to know WHICH concept the
            # profit is — Occidental and Rhinebeck tag only income available to the
            # common, which their statements never print beside the consolidated line
            ("net_income", _source(_newest(snap.annual_net_income))),
            ("revenue", _source(_newest(snap.annual_revenue))),
            ("gross_profit", _source(_newest(snap.annual_gross_profit))),
            ("operating_income", _source(_newest(snap.annual_operating_income))),
            ("total_assets", _source(snap.total_assets)),
            ("total_liabilities", _source(snap.total_liabilities)),
            ("current_assets", _source(snap.current_assets)),
            ("current_liabilities", _source(snap.current_liabilities)),
            ("long_term_debt", _source(snap.long_term_debt)),
            ("short_term_debt", _source(snap.short_term_debt)),
            ("total_debt", _source(snap.total_debt)),
            ("operating_lease_liability", _source(snap.operating_lease_liability)),
            ("lease_cost", _duration_source(snap.lease_cost, snap.reporting_currency)),
            *((name, _source(fact)) for name, fact in asset_sources.items()),
            ("options", _source(snap.options_outstanding)),
            ("rsus", _source(snap.rsus_outstanding)),
            ("goodwill", _source(snap.goodwill)),
            ("intangibles", _source(snap.intangibles)),
            ("preferred_stock", _source(snap.preferred_stock)),
            ("temporary_equity", _source(snap.temporary_equity)),
            ("noncontrolling_interest", _source(snap.noncontrolling_interest)),
            ("shares", _source(snap.shares_outstanding)),
            ("weighted_shares", _source(_newest(snap.annual_share_counts))),
            # the newest annual earnings figure: which element stated it, and in
            # which filing — a restatement changes both
            ("eps", _source(snap.annual_eps[max(snap.annual_eps)]) if snap.annual_eps else None),
        ) if src is not None},
    }
    adapter = facts.get("_adapter") or {}
    if snap.reporting_currency != "USD":
        row.update(
            currency=snap.reporting_currency,
            reporting_currency=snap.reporting_currency,
            quote_currency=(adapter.get("quote_currency", snap.reporting_currency)
                            if adapter.get("statement_basis") == "canonical"
                            else "USD"),
        )
    if adapter.get("statement_basis") == "canonical":
        row.update(
            currency=snap.reporting_currency,
            reporting_currency=snap.reporting_currency,
            quote_currency=adapter.get("quote_currency", snap.reporting_currency),
            data_source=adapter.get("kind"),
            security_basis=adapter.get("security_basis"),
            source_reports=adapter.get("reports"),
        )
    if pending is not None:
        row["data_pending"] = pending
    return ("pending_facts" if pending is not None else "ok"), row


def _derive_evidence(bundle: evidence.EvidenceBundle, *,
                     assume_absent_zero: bool = False) -> tuple[str, dict | None]:
    """The sole production entry point from assembled evidence to a snapshot.

    Stored dashboard rows remain filing-strict.  They also carry a compact,
    separately labelled all-missing-as-zero calculation for the Return Quality
    discovery column, matching the detail panel's default assumption mode
    without letting those assumptions into the strict figures.
    """
    result = _derive(
        bundle.cik, bundle.ticker, bundle.facts,
        dimensioned=bundle.dimensioned, receipt=bundle.receipt,
        assume_absent_zero=assume_absent_zero,
    )
    status, row = result
    if assume_absent_zero or row is None or status not in {"ok", "pending_facts"}:
        return result

    assumed_status, assumed_row = _derive(
        bundle.cik, bundle.ticker, bundle.facts,
        dimensioned=bundle.dimensioned, receipt=bundle.receipt,
        assume_absent_zero=True,
    )
    if assumed_row is not None and assumed_status in {"ok", "pending_facts"}:
        row["return_quality_assumption"] = _return_quality_assumption(assumed_row)
    else:
        row["return_quality_assumption"] = {
            "status": "UNAVAILABLE",
            "applied": [],
            "note": "The zero-assumption Return Quality calculation was unavailable.",
        }
    return status, row


def _return_quality_assumption(row: dict) -> dict:
    """Compact assumption-mode inputs for client-side Return Quality ranking."""
    returns = row.get("operating_returns") or {}
    profitability = row.get("profitability") or {}
    invalid_inputs = {}

    def ranked_return(name, value, capital):
        if value is None:
            return None
        if capital is None or not math.isfinite(capital) or capital <= 0:
            invalid_inputs[name] = (
                "Return withheld: average capital is missing or not positive."
            )
            return None
        return value

    operating_assumptions = sorted(set(
        returns.get("operating_return_assumptions") or ()))
    capital_assumptions = sorted(
        {"debt", "short_term_debt"} & set(row.get("assumptions") or ()))
    applied = sorted(set(operating_assumptions) | set(capital_assumptions))
    return {
        "status": "APPLIED",
        "roe": ranked_return("roe", profitability.get("on_equity"),
                             profitability.get("average_common_equity")),
        "nopat_roic": ranked_return("nopat_roic", returns.get("nopat_roic"),
                                    returns.get("invested_capital")),
        "ronta": ranked_return("ronta", returns.get("ronta"),
                               returns.get("average_net_tangible_operating_assets")),
        "invalid_inputs": invalid_inputs,
        "debt_to_equity": row.get("debt_to_equity"),
        "applied": applied,
        "input_assumptions": {
            "roe": [],
            "nopat_roic": operating_assumptions,
            "ronta": operating_assumptions,
            "debt_to_equity": capital_assumptions,
        },
        "note": (
            "The company detail's zero-assumption values are discovery estimates, "
            "not lower bounds. Return estimates require positive capital for "
            "ranking and retain their assumption labels."
        ),
    }


def _restate_historical_ratios(ratios: dict, receipt_ratio: Decimal) -> None:
    """Put historical per-share book figures onto the same receipt as its prices.

    Percentages and entity-level totals do not move. The conversion is valid for
    any positive ratio: some receipts represent a fraction of one ordinary share.
    """
    if receipt_ratio <= 0 or receipt_ratio == 1:
        return
    for values in ratios.values():
        for key in ("bvps", "tbvps", "ncavps", "sps"):
            if values.get(key) is not None:
                values[key] *= float(receipt_ratio)


# A margin needs a base worth taking a percentage of, and both figures must belong
# to one fiscal year — the trailing composites for income and revenue can close on
# different dates, and a ratio across two windows is not a margin.
_MARGIN_FLOOR = Decimal("1000000")     # revenue below this makes the percentage noise
_RETURN_ON_BOOK_LAG = 800              # a year's earnings over a balance sheet this much newer is not a return


def _profitability(snap, historical_ratios: dict | None = None) -> dict | None:
    """Profit against sales, book, and Finkle's net tangible assets.

    Chapter 13 compares four companies on the first two — the margin says how much
    of each dollar of sales the business keeps, and the return on book value says
    what the shareholders' own capital earns. A company earning two cents on the
    dollar is a different business from one earning twenty.

    Return on book is deliberately absent where a fiscal year's earnings would have
    to be divided by a balance sheet from a different era — the defect the audit
    found in ROIC, where Johnson & Johnson's 2014 flows were being divided by a 2026
    balance sheet and shown as a current return.
    """
    revenue, income = snap.annual_revenue, snap.annual_net_income
    operating = snap.annual_operating_income
    years = sorted(y for y in set(revenue) & set(income)
                   if revenue[y].value >= _MARGIN_FLOOR)
    if not years:
        return None
    latest = years[-1]
    def pct(numerator, year):
        return (float(numerator[year].value / revenue[year].value * 100)
                if year in numerator else None)
    series = {y: round(float(income[y].value / revenue[y].value * 100), 2) for y in years[-10:]}

    equity = _common_equity(snap)
    tangible = _net_tangible_assets(snap)
    year_end = income[latest].provenance.period_end
    stale = (snap.balance_sheet_date is None or year_end is None
             or (snap.balance_sheet_date - year_end).days > _RETURN_ON_BOOK_LAG)
    on_book = (round(float(income[latest].value / equity * 100), 2)
               if equity and equity > 0 and not stale else None)
    on_net_tangible_assets = (
        round(float(income[latest].value / tangible * 100), 2)
        if tangible and tangible > 0 and not stale else None)
    historical = (historical_ratios or {}).get(latest, {})
    gross_margin = historical.get("gross_margin")
    on_equity = historical.get("return_on_equity")
    average_equity = historical.get("average_common_equity")
    return {
        "fiscal_year": latest,
        "net": round(pct(income, latest), 2),
        "gross": round(gross_margin, 2) if gross_margin is not None else None,
        "operating": round(pct(operating, latest), 2) if latest in operating else None,
        "on_book": on_book,
        "on_equity": round(on_equity, 2) if on_equity is not None else None,
        "on_net_tangible_assets": on_net_tangible_assets,
        "revenue": float(revenue[latest].value),
        "net_income": float(income[latest].value),
        "book_value": float(equity) if equity else None,
        "average_common_equity": average_equity,
        "net_tangible_assets": float(tangible) if tangible is not None else None,
        # the direction matters more than the level: Graham's warning is a margin
        # that erodes while the earnings still look adequate
        "by_year": series,
    }


def _common_equity(snap):
    """What the common shareholders own — the same deductions every per-share figure
    on this page makes: preferred, the minority's share, and mezzanine."""
    if snap.total_assets is None or snap.total_liabilities is None:
        return None
    other = sum(f.value for f in (snap.preferred_stock, snap.noncontrolling_interest,
                                  snap.temporary_equity) if f)
    return snap.total_assets.value - snap.total_liabilities.value - other


def _net_tangible_assets(snap):
    """Common equity left after goodwill and other intangibles are removed.

    This is the denominator in Todd Finkle's return-on-net-tangible-assets
    measure and the numerator behind this screener's tangible book per share.
    Missing intangible evidence stays missing rather than being assumed zero.
    """
    equity = _common_equity(snap)
    if equity is None or snap.goodwill is None or snap.intangibles is None:
        return None
    return equity - snap.goodwill.value - snap.intangibles.value


def _debt_to_equity(snap) -> float | None:
    """Reconciled current plus noncurrent debt / common shareholders' equity."""
    equity = _common_equity(snap)
    debt = settled_debt(snap)[0]
    if (debt is None or equity is None or equity <= 0
            or debt < 0
            or (snap.total_assets is not None
                and debt > snap.total_assets.value)):
        return None
    return round(float(debt / equity), 4)


def _ttm_basis(snap) -> str:
    """The period behind the trailing EPS, named. One annual fact standing alone is
    the audited year, not a trailing twelve months."""
    inputs = snap.ttm_eps_inputs
    if len(inputs) == 1:
        p = inputs[0].provenance
        if p.period_start and p.period_end and (p.period_end - p.period_start).days > 300:
            return f"fiscal year to {p.period_end.isoformat()}"
    return "latest 12 months"


def _asset_quality(snap, gaap: dict) -> tuple[dict, dict]:
    """Current asset-protection diagnostics with exact balance-sheet evidence.

    Haircut-adjusted NCAV is deliberately absent: a liquidation haircut is an
    investor assumption, not a filed fact. These ratios keep the reported book
    and NCAV lenses factual and expose the composition that can weaken them.
    """
    end = snap.balance_sheet_date
    inventory = normalize._at_period_end(
        gaap, "Inventory", normalize.INVENTORY_TAGS, end)
    receivables = normalize._at_period_end(
        gaap, "Receivables", normalize.RECEIVABLE_TAGS, end)
    cash = normalize._at_period_end(
        gaap, "Cash", normalize.CASH_TAGS, end)
    investments = normalize._at_period_end(
        gaap, "ShortTermInvestments", normalize.SHORT_TERM_INVESTMENT_TAGS, end)
    common_equity = _common_equity(snap)
    ncav = (
        Decimal(str(_ncavps(snap))) * snap.shares_outstanding.value
        if _ncavps(snap) is not None and snap.shares_outstanding is not None
        else None)

    def pct(value: Decimal | None, base: Decimal | None) -> float | None:
        return (float(value / base * 100)
                if value is not None and base is not None and base > 0 else None)

    settled = settled_debt(snap)[0]
    # The combined cash/restricted-cash tag does not prove deployable cash by
    # itself. Net cash is withheld unless the plain cash tag and investments are
    # both filed at the exact balance-sheet date.
    plain_cash = cash if cash is not None and normalize._tag_of(
        cash) == "CashAndCashEquivalentsAtCarryingValue" else None
    net_cash = (
        plain_cash.value + investments.value - settled
        if plain_cash is not None and investments is not None and settled is not None
        else None)
    goodwill = snap.goodwill.value if snap.goodwill is not None else None
    intangibles = snap.intangibles.value if snap.intangibles is not None else None
    values = {
        "common_equity": float(common_equity) if common_equity is not None else None,
        "goodwill_to_common_equity": pct(goodwill, common_equity),
        "intangibles_to_common_equity": pct(intangibles, common_equity),
        "goodwill_and_intangibles_to_common_equity": (
            pct(goodwill + intangibles, common_equity)
            if goodwill is not None and intangibles is not None else None),
        "inventory": float(inventory.value) if inventory is not None else None,
        "inventory_to_ncav": pct(inventory.value if inventory else None, ncav),
        "receivables": float(receivables.value) if receivables is not None else None,
        "receivables_to_ncav": pct(receivables.value if receivables else None, ncav),
        "cash": float(plain_cash.value) if plain_cash is not None else None,
        "short_term_investments": (
            float(investments.value) if investments is not None else None),
        "net_cash": float(net_cash) if net_cash is not None else None,
        "market_cap_to_net_cash": None,
    }
    sources = {
        name: fact for name, fact in (
            ("inventory", inventory),
            ("receivables", receivables),
            ("cash", plain_cash),
            ("short_term_investments", investments),
        ) if fact is not None
    }
    return {key: value for key, value in values.items() if value is not None}, sources


def _fcf_reconciliation(snap, oe) -> dict:
    """Finkle's three FCF equations, independently assembled where evidence permits.

    Methods two and three are algebraic rearrangements. Method one comes from the
    cash-flow statement, so agreement with it is the useful cross-statement check.
    A mismatch is disclosed; no value is adjusted to make the equations agree.
    """
    year = oe.fiscal_year
    target = oe.all_capex_floor.provenance

    def aligned(fact):
        return (fact if fact is not None
                and fact.provenance.period_start == target.period_start
                and fact.provenance.period_end == target.period_end else None)

    cash_flow = aligned(oe.free_cash_flow)
    revenue = aligned(snap.annual_revenue.get(year))
    operating_income = aligned(snap.annual_operating_income.get(year))
    cash_taxes = aligned(oe.cash_taxes_paid)
    beginning, ending = oe.invested_capital_beginning, oe.invested_capital_ending
    net_investment = (ending.value - beginning.value
                      if beginning is not None and ending is not None else None)

    methods = {
        "cash_flow_statement": {
            "label": "CFO − capital expenditure",
            "formula": "Cash flow from operating activities − capital expenditures",
            "value": float(cash_flow.value) if cash_flow is not None else None,
            "components": ([[label, float(value)]
                            for label, value in oe.free_cash_flow_components]
                           if cash_flow is not None else []),
        },
        "nopat_less_investment": {
            "label": "Operating profit after cash taxes − net operating-capital investment",
            "formula": "Operating income − cash taxes paid − net investment in operating capital",
            "value": None,
            "components": [],
        },
        "revenue_less_costs_and_investment": {
            "label": "Revenue − operating costs/taxes − operating-capital investment",
            "formula": "Revenue − operating costs − cash taxes paid − net investment in operating capital",
            "value": None,
            "components": [],
        },
    }
    if operating_income is not None and cash_taxes is not None and net_investment is not None:
        value = operating_income.value - cash_taxes.value - net_investment
        methods["nopat_less_investment"].update(
            value=float(value),
            components=[
                ["operating income", float(operating_income.value)],
                ["- cash taxes paid", float(-cash_taxes.value)],
                ["- net investment in operating capital", float(-net_investment)],
            ],
        )
    if (revenue is not None and operating_income is not None
            and cash_taxes is not None and net_investment is not None):
        operating_costs = revenue.value - operating_income.value
        value = revenue.value - operating_costs - cash_taxes.value - net_investment
        methods["revenue_less_costs_and_investment"].update(
            value=float(value),
            components=[
                ["revenue", float(revenue.value)],
                ["- operating costs", float(-operating_costs)],
                ["- cash taxes paid", float(-cash_taxes.value)],
                ["- net investment in operating capital", float(-net_investment)],
            ],
        )

    values = [method["value"] for method in methods.values() if method["value"] is not None]
    complete = len(values) == 3
    spread = max(values) - min(values) if complete else None
    scale = max((abs(value) for value in values), default=0.0)
    tolerance = max(scale * 0.01, 1.0) if complete else None
    status = ("MATCH" if complete and spread <= tolerance
              else "MISMATCH" if complete else "INCOMPLETE")
    missing = []
    if cash_flow is None:
        missing.append("same-period operating cash flow and cash capital expenditure")
    if revenue is None:
        missing.append("same-period revenue")
    if operating_income is None:
        missing.append("same-period operating income")
    if cash_taxes is None:
        missing.append("same-period cash taxes paid")
    if net_investment is None:
        missing.append("exact beginning and ending operating capital")
    return {
        "fiscal_year": year,
        "status": status,
        "methods": methods,
        "spread": spread,
        "tolerance": tolerance,
        "net_investment_in_operating_capital": (
            float(net_investment) if net_investment is not None else None),
        "missing": missing,
    }


def _operating_return_history(snap, returns=None) -> dict[int, dict]:
    """Serialize the independent ten-year NOPAT/ROIC/RONTA record.

    Dollar inputs and endpoint denominators remain beside the percentages so
    audits can recompute every result. Compact source objects retain the filing,
    accession, period, and any leaf components behind a reconciled subtotal.
    """
    pass_through = bool((snap.tax_record or {}).get("pass_through"))

    def number(value, *, percent: bool = False):
        if value is None:
            return None
        result = float(value * 100 if percent else value)
        return round(result, 4) if percent else result

    def source_point(provenance) -> list:
        # [tag, form, accession, period start, period end]. Arrays keep ten years
        # of repeated provenance practical in the one-shot dashboard payload.
        return [
            provenance.tag,
            provenance.form,
            provenance.accession,
            (provenance.period_start.isoformat()
             if provenance.period_start else None),
            provenance.period_end.isoformat() if provenance.period_end else None,
        ]

    def source_leaves(provenance) -> list:
        if not provenance.components:
            return [source_point(provenance)]
        out = []
        for child in provenance.components:
            out.extend(source_leaves(child))
        return out

    def fact_source(fact) -> list | None:
        if fact is None:
            return None
        return source_leaves(fact.provenance)

    def capital_point(fact) -> dict | None:
        if fact is None:
            return None
        return {
            "value": float(fact.value),
            "end": (fact.provenance.period_end.isoformat()
                    if fact.provenance.period_end else None),
            "formula": fact.provenance.tag,
            "sources": source_leaves(fact.provenance),
        }

    out: dict[int, dict] = {}
    returns = snap.annual_operating_returns if returns is None else returns
    for year, item in sorted(returns.items()):
        caveats = list(item.caveats)
        if pass_through:
            caveats.append(
                "the filing record indicates pass-through or persistently untaxed "
                "profits; the strict screen withholds corporate NOPAT, while the "
                "explicit detail assumption mode displays the zero-tax calculation"
                if item.assumption_mode else
                "the filing record indicates pass-through or persistently untaxed "
                "profits, so a corporate NOPAT tax normalization is not applicable")
        numeric_allowed = not pass_through or item.assumption_mode
        nopat_value = item.nopat.value if item.nopat is not None else None

        def undefined_return(value, denominator, label):
            if not item.assumption_mode or value is not None or nopat_value is None:
                return None
            if denominator is not None and denominator <= 0:
                return (f"{label} is not mathematically measurable: NOPAT is "
                        f"{nopat_value} but the assumed/reported denominator is "
                        f"{denominator}, not greater than 0")
            if denominator is None:
                return (f"{label} is not mathematically measurable after all absent "
                        "inputs were replaced by 0 because the resulting denominator "
                        "is still invalid; see the calculation warnings")
            return None

        sources = {key: value for key, value in {
            "operating_income": fact_source(item.operating_income),
            "tax_expense": [fact_source(fact)
                            for fact in item.tax_expense_inputs],
            "pretax_income": [fact_source(fact)
                               for fact in item.pretax_income_inputs],
            "invested_capital_beginning": capital_point(
                item.invested_capital_beginning),
            "invested_capital_ending": capital_point(
                item.invested_capital_ending),
            "capital_including_cash_beginning": capital_point(
                item.capital_including_cash_beginning),
            "capital_including_cash_ending": capital_point(
                item.capital_including_cash_ending),
            "net_tangible_operating_assets_beginning": capital_point(
                item.net_tangible_operating_assets_beginning),
            "net_tangible_operating_assets_ending": capital_point(
                item.net_tangible_operating_assets_ending),
            "lease_neutral_net_tangible_operating_assets_beginning": capital_point(
                item.lease_neutral_net_tangible_operating_assets_beginning),
            "lease_neutral_net_tangible_operating_assets_ending": capital_point(
                item.lease_neutral_net_tangible_operating_assets_ending),
            "nopat_formula": (item.nopat.provenance.tag
                              if item.nopat is not None else None),
        }.items() if value not in (None, [], ())}
        cell = {
            "operating_income_for_nopat": (
                float(item.operating_income.value)
                if item.operating_income is not None else None),
            "normalized_tax_rate": (
                number(item.normalized_tax_rate, percent=True)
                if numeric_allowed else None),
            "nopat": (number(item.nopat.value)
                      if numeric_allowed and item.nopat is not None else None),
            "invested_capital": number(item.invested_capital),
            "capital_including_cash": number(item.capital_including_cash),
            "average_net_tangible_operating_assets": number(
                item.average_net_tangible_operating_assets),
            "average_lease_neutral_net_tangible_operating_assets": number(
                item.average_lease_neutral_net_tangible_operating_assets),
            "nopat_roic": (number(item.nopat_roic)
                           if numeric_allowed else None),
            "nopat_return_including_cash": (
                number(item.nopat_return_including_cash)
                if numeric_allowed else None),
            "ronta": (number(item.ronta) if numeric_allowed else None),
            "lease_neutral_ronta": (
                number(item.lease_neutral_ronta) if numeric_allowed else None),
            "nopat_roic_undefined": undefined_return(
                item.nopat_roic, item.invested_capital, "NOPAT ROIC"),
            "nopat_return_including_cash_undefined": undefined_return(
                item.nopat_return_including_cash, item.capital_including_cash,
                "NOPAT return including cash"),
            "ronta_undefined": undefined_return(
                item.ronta, item.average_net_tangible_operating_assets, "RONTA"),
            "lease_neutral_ronta_undefined": undefined_return(
                item.lease_neutral_ronta,
                item.average_lease_neutral_net_tangible_operating_assets,
                "Lease-neutral RONTA"),
            "operating_return_assumptions": list(item.assumed_zero),
            "operating_return_caveats": list(dict.fromkeys(caveats)),
            "operating_return_evidence": sources,
        }
        if item.conservative_estimate:
            cell["conservative_estimate"] = True
        out[year] = {
            key: value for key, value in cell.items()
            if value not in (None, [], ())
        }
    return out


def _strip_detail_only_evidence(row: dict) -> None:
    """Keep the one-shot universe payload small; detail rebuilds retain evidence.

    The browser automatically requests the per-company evidence row when a panel
    opens. Repeating six endpoint provenance trees across every company and year
    in ``dashboard.json`` roughly doubles an already large universe download.
    Values, assumptions, and exact missing reasons remain in the static payload.
    """
    for cell in (row.get("annual_ratios") or {}).values():
        if isinstance(cell, dict):
            cell.pop("operating_return_evidence", None)
    estimate = row.get("operating_returns_estimate")
    if isinstance(estimate, dict):
        estimate.pop("operating_return_evidence", None)


# What dashboard.json carries: the fields the browser reads...
_DISPLAYED_FIELDS = frozenset({
    "cik", "ticker", "name", "sector", "industry", "exchange", "incorporation",
    "graham_profile", "index_memberships", "listed",
    "price", "price_asof", "price_session", "market_state", "market_state_asof",
    "market_timezone", "price_source", "quote_refresh_warning",
    "price_history_warning", "data_pending",
    "currency", "quote_currency", "reporting_currency", "price_reporting_currency", "fx",
    "shares", "ttm_eps", "ttm_basis", "ttm_revenue", "bvps", "ncavps", "tbvps",
    "pe", "ptbv", "annual_eps", "annual_revenue", "annual_weighted_shares",
    "current_assets", "current_liabilities", "long_term_debt", "short_term_debt",
    "debt", "operating_lease_liability", "lease_adjusted_debt", "debt_to_equity",
    "equity_awards", "awards_basis", "balance_sheet_date",
    "dividend_yield", "dividend_yield_year", "annual_dividends_per_share",
    "annual_dividends_paid", "price_stats", "prose_gaps",
    "profitability", "operating_returns", "operating_returns_estimate",
    "return_quality_assumption", "owner_earnings", "annual_ratios",
    "management_holdings",
})
# ...and the evidence `make audit` and `make verify-coverage` check those
# displayed figures against, read from the same shipped payload.
_VERIFIED_EVIDENCE_FIELDS = frozenset({
    "sources", "total_assets", "total_liabilities", "goodwill", "intangibles",
    "preferred_stock", "noncontrolling_interest", "temporary_equity", "total_debt",
    "options", "rsus", "lease_cost", "asset_quality", "receipt", "cover_shares",
    "annual_net_income", "annual_gross_profit", "annual_operating_income",
    "dividend_sources",
})
# The company route re-prices the ratio history on the shipped split basis.
SHIPPED_FIELDS = _DISPLAYED_FIELDS | _VERIFIED_EVIDENCE_FIELDS | {"price_history_basis"}
_SHIPPED_PRICE_STATS = frozenset({
    "high_52w", "average_3y", "pct_below_52w_high", "pct_above_52w_low",
    "pct_below_3y_high", "pct_vs_3y_average", "price_to_3y_median",
})


def ship_row(row: dict) -> dict:
    """Reduce one priced, enriched row to what dashboard.json ships, in place.

    Export and the regression harness both call this, so they compare the same
    shape. Engine-only inputs (filing events, staleness dates, share-basis
    conflicts) have been read by then and stay in the stored snapshot."""
    _strip_detail_only_evidence(row)
    for key in [key for key in row if key not in SHIPPED_FIELDS]:
        del row[key]
    if isinstance(row.get("price_stats"), dict):
        row["price_stats"] = {key: value for key, value in row["price_stats"].items()
                              if key in _SHIPPED_PRICE_STATS}
    holdings = row.get("management_holdings")
    if isinstance(holdings, dict):
        holdings.pop("percent_withheld", None)
        holdings.pop("source", None)
        for person in (*(holdings.get("people") or ()),
                       *(holdings.get("possibly_former") or ())):
            if isinstance(person, dict):
                person.pop("last_filed", None)
    return row


def _owner_earnings_row(snap) -> dict | None:
    """Serialize owner-earnings evidence without inventing maintenance capex.

    The legacy definitive fields stay present as null so an old client cannot silently
    relabel the all-capex proxy as Buffett owner earnings. The named estimates and FCF
    are the only numeric fields consumers may use.
    """
    oe = snap.owner_earnings
    if oe is None:
        return None

    def source_row(provenance) -> dict:
        source = {
            "tag": provenance.tag,
            "form": provenance.form,
            "accn": provenance.accession,
            "end": (provenance.period_end.isoformat()
                    if provenance.period_end else None),
            "filed": provenance.filed.isoformat() if provenance.filed else None,
        }
        if provenance.unit:
            source["unit"] = provenance.unit
        if provenance.document:
            source["document"] = provenance.document
        return source

    def fact_value(fact) -> float | None:
        return float(fact.value) if fact is not None else None

    def capital_point(fact) -> dict | None:
        if fact is None:
            return None
        return {
            "value": float(fact.value),
            "end": (fact.provenance.period_end.isoformat()
                    if fact.provenance.period_end else None),
            "formula": fact.provenance.tag,
            "sources": [source_row(source)
                        for source in fact.provenance.components],
        }
    # Keep the latest eleven fiscal-year slots in the payload. The panel displays
    # ten; the oldest is calculation support for the three-year averaged start
    # of its ten-slot CAGR. Sparse evidence stays sparse instead of reaching
    # farther into the past to fill the quota.
    years = [year for year in sorted(oe.annual)
             if oe.fiscal_year - 10 <= year <= oe.fiscal_year]
    floor_sources = oe.all_capex_floor.provenance.components
    owner_sources = {}
    for name, provenance in zip(
        ("reported_earnings", "depreciation_and_amortisation", "total_capex"),
        floor_sources,
    ):
        owner_sources[name] = source_row(provenance)
    if oe.free_cash_flow is not None and oe.free_cash_flow.provenance.components:
        provenance = oe.free_cash_flow.provenance.components[0]
        owner_sources["operating_cash_flow"] = source_row(provenance)
    for name, fact in (
        ("stock_compensation", oe.stock_compensation),
        ("cash_acquisitions", oe.cash_acquisitions),
        ("capitalized_intangible_investment", oe.capitalized_intangible_investment),
        ("working_capital_cash_effect", oe.working_capital_cash_effect),
        ("cash_taxes_paid", oe.cash_taxes_paid),
        ("revenue", snap.annual_revenue.get(oe.fiscal_year)),
        ("operating_income", snap.annual_operating_income.get(oe.fiscal_year)),
    ):
        if fact is not None:
            # A reported fact has one filing location. The NIKE operating-income
            # fallback is a reconciled subtotal, so retain every filed component
            # instead of reducing its provenance to the newest component alone.
            owner_sources[name] = (_source(fact) if name == "operating_income"
                                   else source_row(fact.provenance))

    def annual_cell(year: int) -> dict:
        item = oe.annual[year]
        shares = (item.diluted_shares.value
                  if item.diluted_shares is not None else None)

        def per_share(fact) -> float | None:
            return (float(fact.value / shares)
                    if fact is not None and shares is not None and shares > 0 else None)

        def bridge_point(fact, *, absolute: bool = False) -> list | None:
            if fact is None:
                return None
            value = abs(fact.value) if absolute else fact.value
            source = source_row(fact.provenance)
            # This structure occurs hundreds of thousands of times in the UI
            # payload. Keep the required provenance without repeating JSON keys:
            # [value, tag, form, accession, period end].
            point = [float(value), source.get("tag"), source.get("form"),
                     source.get("accn"), source.get("end")]
            if source.get("unit") or source.get("document"):
                point.extend([source.get("unit"), source.get("document")])
            return point

        cell = {
            # Compatibility names are retained while the clearer display names
            # keep consumers from treating either proxy as definitive owner earnings.
            "all_capex_floor": fact_value(item.all_capex_floor),
            "maintenance_estimate": float(item.maintenance_estimate.value),
            "earnings_after_total_capex": fact_value(item.all_capex_floor),
            "reported_earnings_assumption": float(item.maintenance_estimate.value),
            "free_cash_flow": fact_value(item.free_cash_flow),
            "free_cash_flow_after_stock_compensation": fact_value(
                item.free_cash_flow_after_stock_compensation),
            "free_cash_flow_after_acquisitions": fact_value(
                item.free_cash_flow_after_acquisitions),
            "expanded_free_cash_flow": fact_value(item.expanded_free_cash_flow),
            "all_capex_floor_per_share": fact_value(item.all_capex_floor_per_share),
            "maintenance_estimate_per_share": fact_value(
                item.maintenance_estimate_per_share),
            "earnings_after_total_capex_per_share": fact_value(
                item.all_capex_floor_per_share),
            "reported_earnings_assumption_per_share": fact_value(
                item.maintenance_estimate_per_share),
            "free_cash_flow_per_share": fact_value(item.free_cash_flow_per_share),
            "free_cash_flow_after_stock_compensation_per_share": fact_value(
                item.free_cash_flow_after_stock_compensation_per_share),
            "free_cash_flow_after_acquisitions_per_share": fact_value(
                item.free_cash_flow_after_acquisitions_per_share),
            "expanded_free_cash_flow_per_share": fact_value(
                item.expanded_free_cash_flow_per_share),
            "stock_compensation_per_share": per_share(item.stock_compensation),
            "cash_acquisitions_per_share": per_share(item.cash_acquisitions),
            "capitalized_intangible_investment_per_share": per_share(
                item.capitalized_intangible_investment),
            "working_capital_cash_effect_per_share": per_share(
                item.working_capital_cash_effect),
            "operating_cash_flow_before_working_capital_per_share": per_share(
                item.operating_cash_flow_before_working_capital),
            # Direct filing facts and audited derivations for the transposed
            # ten-year cash bridge. Each direct figure owns compact provenance;
            # the two derived values reconcile from the direct rows beside them.
            "cash_flow_bridge": {key: value for key, value in {
                "net_income": bridge_point(item.reported_earnings),
                "depreciation_and_amortisation": bridge_point(
                    item.depreciation_and_amortisation),
                "stock_compensation": bridge_point(
                    item.stock_compensation, absolute=True),
                "working_capital_cash_effect": bridge_point(
                    item.working_capital_cash_effect),
                "operating_cash_flow": bridge_point(item.operating_cash_flow),
                "total_capital_expenditure": bridge_point(
                    item.total_capital_expenditure, absolute=True),
                # Both are derived from direct rows already carrying provenance.
                "other_operating_cash_flow_adjustments": fact_value(
                    item.other_operating_cash_flow_adjustments),
                "free_cash_flow": fact_value(item.free_cash_flow),
                # A financing use shown after FCF; it does not change FCF.
                "share_repurchases": bridge_point(
                    item.share_repurchases, absolute=True),
            }.items() if value is not None},
            "diluted_shares": float(shares) if shares is not None else None,
            "end": (item.maintenance_estimate.provenance.period_end.isoformat()
                    if item.maintenance_estimate.provenance.period_end
                    else None),
        }
        # Preserve the original three per-share keys even when FCF is unavailable;
        # new supplemental fields are omitted when missing so sparse evidence does
        # not inflate every company-year with a page of nulls.
        always = {
            "all_capex_floor", "maintenance_estimate",
            "earnings_after_total_capex", "reported_earnings_assumption",
            "all_capex_floor_per_share", "maintenance_estimate_per_share",
            "earnings_after_total_capex_per_share",
            "reported_earnings_assumption_per_share", "free_cash_flow_per_share",
            "diluted_shares", "end",
        }
        return {key: value for key, value in cell.items()
                if value is not None or key in always}

    return {
        "fiscal_year": oe.fiscal_year,
        "status": "ESTIMATE_ONLY",
        "owner_earnings": None,
        "maintenance_capex": None,
        "maintenance_basis": "UNAVAILABLE_PRIMARY_XBRL",
        "all_capex_label": "Earnings after total capital expenditure",
        "maintenance_estimate_label": (
            "Reported earnings — maintenance capex assumed equal to D&A"),
        "all_capex_floor": float(oe.all_capex_floor.value),
        "maintenance_estimate": float(oe.maintenance_estimate.value),
        "free_cash_flow": fact_value(oe.free_cash_flow),
        "fcf_reconciliation": _fcf_reconciliation(snap, oe),
        "free_cash_flow_after_stock_compensation": fact_value(
            oe.free_cash_flow_after_stock_compensation),
        "free_cash_flow_after_acquisitions": fact_value(
            oe.free_cash_flow_after_acquisitions),
        "expanded_free_cash_flow": fact_value(oe.expanded_free_cash_flow),
        "stock_compensation": fact_value(oe.stock_compensation),
        "cash_acquisitions": fact_value(oe.cash_acquisitions),
        "capitalized_intangible_investment": fact_value(
            oe.capitalized_intangible_investment),
        "working_capital_cash_effect": fact_value(oe.working_capital_cash_effect),
        "operating_cash_flow_before_working_capital": fact_value(
            oe.operating_cash_flow_before_working_capital),
        "average_working_capital_cash_effect_3y": (
            float(oe.average_working_capital_cash_effect_3y)
            if oe.average_working_capital_cash_effect_3y is not None else None),
        "stock_compensation_to_revenue": (
            float(oe.stock_compensation_to_revenue)
            if oe.stock_compensation_to_revenue is not None else None),
        "stock_compensation_to_free_cash_flow": (
            float(oe.stock_compensation_to_free_cash_flow)
            if oe.stock_compensation_to_free_cash_flow is not None else None),
        "acquisitions_to_free_cash_flow": (
            float(oe.acquisitions_to_free_cash_flow)
            if oe.acquisitions_to_free_cash_flow is not None else None),
        "acquisition_years_10": oe.acquisition_years_10,
        "acquisitions_to_capex_10": (
            float(oe.acquisitions_to_capex_10)
            if oe.acquisitions_to_capex_10 is not None else None),
        "invested_capital": float(oe.invested_capital) if oe.invested_capital is not None else None,
        "invested_capital_basis": "AVERAGE_BEGINNING_END_EXCLUDING_CASH_AND_SHORT_TERM_INVESTMENTS",
        "invested_capital_evidence": {
            "beginning": capital_point(oe.invested_capital_beginning),
            "ending": capital_point(oe.invested_capital_ending),
        },
        "capital_including_cash": (
            float(oe.capital_including_cash)
            if oe.capital_including_cash is not None else None),
        "capital_including_cash_evidence": {
            "beginning": capital_point(oe.capital_including_cash_beginning),
            "ending": capital_point(oe.capital_including_cash_ending),
        },
        "roic": None,
        "all_capex_return": (float(oe.all_capex_return)
                             if oe.all_capex_return is not None else None),
        "maintenance_estimate_return": (
            float(oe.maintenance_estimate_return)
            if oe.maintenance_estimate_return is not None else None),
        "all_capex_return_including_cash": (
            float(oe.all_capex_return_including_cash)
            if oe.all_capex_return_including_cash is not None else None),
        "maintenance_estimate_return_including_cash": (
            float(oe.maintenance_estimate_return_including_cash)
            if oe.maintenance_estimate_return_including_cash is not None else None),
        "normalized_tax_rate": (
            float(oe.normalized_tax_rate * 100)
            if oe.normalized_tax_rate is not None
            and not (snap.tax_record or {}).get("pass_through") else None),
        "nopat": (float(oe.nopat) if oe.nopat is not None
                  and not (snap.tax_record or {}).get("pass_through") else None),
        "nopat_roic": (float(oe.nopat_roic) if oe.nopat_roic is not None
                       and not (snap.tax_record or {}).get("pass_through") else None),
        "nopat_return_including_cash": (
            float(oe.nopat_return_including_cash)
            if oe.nopat_return_including_cash is not None
            and not (snap.tax_record or {}).get("pass_through") else None),
        "average_net_tangible_operating_assets": (
            float(oe.average_net_tangible_operating_assets)
            if oe.average_net_tangible_operating_assets is not None else None),
        "net_tangible_operating_assets_basis": (
            "AVERAGE_BEGINNING_END_ASSETS_LESS_GOODWILL_INTANGIBLES_CASH_"
            "SHORT_AND_NONCURRENT_INVESTMENTS_AND_NIB_CURRENT_LIABILITIES_"
            "WITH_REPORTED_CURRENT_OPERATING_LEASE_LIABILITY_AS_FINANCING"),
        "net_tangible_operating_assets_evidence": {
            "beginning": capital_point(oe.net_tangible_operating_assets_beginning),
            "ending": capital_point(oe.net_tangible_operating_assets_ending),
        },
        "ronta": (float(oe.ronta) if oe.ronta is not None
                  and not (snap.tax_record or {}).get("pass_through") else None),
        "average_lease_neutral_net_tangible_operating_assets": (
            float(oe.average_lease_neutral_net_tangible_operating_assets)
            if oe.average_lease_neutral_net_tangible_operating_assets is not None
            else None),
        "lease_neutral_net_tangible_operating_assets_basis": (
            "RONTA_NTOA_LESS_REPORTED_OPERATING_LEASE_ROU_ASSETS;_"
            "PRE_RECOGNITION_YEARS_UNCHANGED;_OFF_BALANCE_LEASES_NOT_REBUILT"),
        "lease_neutral_net_tangible_operating_assets_evidence": {
            "beginning": capital_point(
                oe.lease_neutral_net_tangible_operating_assets_beginning),
            "ending": capital_point(
                oe.lease_neutral_net_tangible_operating_assets_ending),
        },
        "lease_neutral_ronta": (
            float(oe.lease_neutral_ronta)
            if oe.lease_neutral_ronta is not None
            and not (snap.tax_record or {}).get("pass_through") else None),
        "components": [[label, float(v)] for label, v in oe.components],
        "free_cash_flow_components": [
            [label, float(value)] for label, value in oe.free_cash_flow_components],
        # One compact source per filed input. The three derived measures share
        # these inputs; repeating their full provenance trees inflated the UI
        # payload by tens of megabytes without adding evidence.
        "sources": owner_sources,
        "caveats": list(oe.caveats),
        # Ten displayed fiscal years plus one older CAGR-support year, all on
        # today's split and traded-security basis. A missing year is omitted
        # rather than imputed; the UI withholds an incomplete averaged basis.
        "annual_per_share": {str(year): annual_cell(year) for year in years},
    }


def _ncavps(snap) -> float | None:
    """Net current asset value per share — Graham's most conservative yardstick:
    current assets less every liability, ignoring fixed assets entirely, divided by
    shares. Distinct from working capital, which subtracts only current
    liabilities."""
    need = (snap.current_assets, snap.total_liabilities, snap.shares_outstanding)
    if any(f is None for f in need) or snap.shares_outstanding.value <= 0:
        return None
    # mezzanine equity is senior to the common the same way preferred is, and
    # tangible book already deducts it; leaving it in here would credit the
    # common with assets it stands behind
    optional = sum(f.value for f in (snap.preferred_stock, snap.noncontrolling_interest,
                                     snap.temporary_equity) if f)
    return float((snap.current_assets.value - snap.total_liabilities.value - optional)
                 / snap.shares_outstanding.value)


def _bvps(snap) -> float | None:
    """Plain book value per share — intangibles included, unlike the tangible
    variant behind P/TBV, because chapter 13's P/B and earnings-on-book use the full
    equity. Preferred and minority interest are deducted the same way _tbvps does."""
    need = (snap.total_assets, snap.total_liabilities, snap.shares_outstanding)
    if any(f is None for f in need) or snap.shares_outstanding.value <= 0:
        return None
    optional = sum(f.value for f in (snap.preferred_stock, snap.noncontrolling_interest,
                                     snap.temporary_equity) if f)
    book = snap.total_assets.value - snap.total_liabilities.value - optional
    return float(book / snap.shares_outstanding.value)


def _tbvps(snap) -> float | None:
    tangible = _net_tangible_assets(snap)
    if (tangible is None or snap.shares_outstanding is None
            or snap.shares_outstanding.value <= 0):
        return None
    return float(tangible / snap.shares_outstanding.value)


def _index_tickers(conn, edgar: EdgarClient) -> dict[str, tuple[str, str]]:
    """CIK -> (ticker, name) from SEC's mapping; refreshed with the ticker file."""
    store.migrate(conn)
    mapping = edgar._cached("company_tickers", "https://www.sec.gov/files/company_tickers.json")
    candidates: dict[str, list[tuple[str, str]]] = {}
    for row in mapping.values():
        cik = f"{int(row['cik_str']):010d}"
        candidates.setdefault(cik, []).append((row["ticker"], row["title"]))
    covers = store.covers_by_cik(conn)
    existing = {
        row["cik"]: row["ticker"]
        for row in conn.execute("SELECT cik, ticker FROM company WHERE ticker IS NOT NULL")
    }
    out = {}
    for cik, choices in candidates.items():
        # SEC lists every live symbol for a CIK and commonly puts a SPAC unit
        # before its common share. The screener prices common equity, so an exact
        # current cover match outranks JSON order. LPAAU is a unit containing a
        # warrant; LPAA is the Class A ordinary share whose earnings/book we own.
        cover_by_symbol = {
            security["symbol"]: security for security in covers.get(cik, ())
        }
        supported = {
            symbol
            for symbol, security in cover_by_symbol.items()
            if cover.is_common_equity_security(security.get("title") or "")
            and not cover.is_untraded_underlying(security.get("title") or "")
        }
        current = existing.get(cik)
        # Preserve an established live SEC symbol. A partial or historically
        # malformed cover must not move UNM to a listed debt symbol, or a saved
        # common row to a warrant/preferred ticker. Cover rank resolves only a
        # newly encountered multi-symbol CIK; explicit security cleanup remains a
        # separate audited operation.
        keep_current = current in {choice[0] for choice in choices}
        out[cik] = (
            next(choice for choice in choices if choice[0] == current)
            if keep_current else
            next((choice for choice in choices if choice[0] in supported), choices[0])
        )
    for cik, (ticker, name) in out.items():
        store.upsert_company(conn, cik, ticker, name)
    # ...and take the symbol back from whoever used to hold it
    store.resolve_ticker_conflicts(conn, out)
    conn.commit()
    return out


def bootstrap(conn, limit: int | None = None, progress=_print_progress) -> None:
    """Derive from whatever raw facts are already cached locally — no network."""
    edgar = EdgarClient()
    tickers = _index_tickers(conn, edgar)
    loader = evidence.EvidenceLoader(conn, edgar)
    cached = sorted(edgar.cache_dir.glob("companyfacts_*.json"))
    if limit:
        cached = cached[:limit]
    progress(f"deriving from {len(cached)} cached companies", 0, len(cached))
    for i, fp in enumerate(cached, 1):
        cik = fp.stem.replace("companyfacts_", "")
        ticker, name = tickers.get(cik, (None, None))
        try:
            facts = json.loads(fp.read_text())
        except ValueError:
            continue
        status, data = _derive_evidence(loader.load(cik, ticker, facts))
        store.upsert_company(conn, cik, ticker, name, facts_synced=True)
        store.put_snapshot(conn, cik, status, data)
        if i % 100 == 0:
            conn.commit()
            progress("deriving cached companies", i, len(cached))
    conn.commit()
    progress("done")


def bulk(conn, limit: int | None = None, progress=_print_progress) -> None:
    """One 1.4GB download instead of thousands of rate-limited requests."""
    edgar = EdgarClient()
    tickers = _index_tickers(conn, edgar)
    loader = evidence.EvidenceLoader(conn, edgar)
    progress("downloading companyfacts.zip from SEC (1.4 GB)")
    with httpx.stream("GET", BULK_FACTS_URL, headers={"User-Agent": edgar.user_agent},
                      timeout=None, follow_redirects=True) as resp:
        resp.raise_for_status()
        buf = io.BytesIO()
        for chunk in resp.iter_bytes(1 << 20):
            buf.write(chunk)
            if buf.tell() % (100 << 20) < (1 << 20):
                progress(f"downloading — {buf.tell() / 1e9:.2f} GB of ~1.4 GB")
    progress("extracting archive")
    with zipfile.ZipFile(buf) as z:
        names = [n for n in z.namelist() if n.startswith("CIK") and n.endswith(".json")]
        if limit:
            names = names[:limit]
        for i, n in enumerate(names, 1):
            cik = n[3:-5]
            ticker, name = tickers.get(cik, (None, None))
            try:
                facts = json.loads(z.read(n))
            except ValueError:
                continue
            (edgar.cache_dir / f"companyfacts_{cik}.json").write_bytes(z.read(n))
            status, data = _derive_evidence(loader.load(cik, ticker, facts))
            store.upsert_company(conn, cik, ticker, name, facts_synced=True)
            store.put_snapshot(conn, cik, status, data)
            if i % 500 == 0:
                conn.commit()
                progress("deriving companies", i, len(names))
    conn.commit()
    progress("done")


def metadata(conn, progress=_print_progress) -> None:
    """Sector, exchange and filer size from SEC's submissions archive.

    Yahoo has this too, but rate-limits after roughly one lookup; SEC serves the
    whole market in a single archive and it is the authoritative record anyway.
    """
    edgar = EdgarClient()
    store.migrate(conn)
    progress("downloading submissions.zip from SEC (1.6 GB)")
    with httpx.stream("GET", BULK_SUBMISSIONS_URL, headers={"User-Agent": edgar.user_agent},
                      timeout=None, follow_redirects=True) as resp:
        resp.raise_for_status()
        buf = io.BytesIO()
        for chunk in resp.iter_bytes(1 << 20):
            buf.write(chunk)
            if buf.tell() % (100 << 20) < (1 << 20):
                progress(f"downloading — {buf.tell() / 1e9:.2f} GB of ~1.6 GB")
    progress("reading company metadata")
    with zipfile.ZipFile(buf) as z:
        # skip the -submissions-001 shards: the base file carries the header fields
        names = [n for n in z.namelist()
                 if n.startswith("CIK") and n.endswith(".json") and "submissions" not in n]
        for i, n in enumerate(names, 1):
            try:
                d = json.loads(z.read(n))
            except ValueError:
                continue
            cik = n[3:-5]
            tickers, exchanges = d.get("tickers") or [], d.get("exchanges") or []
            store.set_metadata(
                conn, cik,
                sic=d.get("sic") or None,
                industry=d.get("sicDescription") or None,
                exchange=exchanges[0] if exchanges else None,
                filer_size=d.get("category") or None,
                ticker=tickers[0] if tickers else None,
                name=d.get("name") or None,
            )
            store.set_incorporation(conn, cik, d.get("stateOfIncorporation"),
                                    d.get("stateOfIncorporationDescription"))
            filings = d.get("filings") or {}
            first = [f["filingFrom"] for f in (filings.get("files") or []) if f.get("filingFrom")]
            recent_dates = (filings.get("recent") or {}).get("filingDate") or []
            if recent_dates:
                first.append(min(recent_dates))
            if first:
                store.set_first_filed(conn, cik, min(first))
            if i % 2000 == 0:
                conn.commit()
                progress("reading company metadata", i, len(names))
    conn.commit()
    progress("done", len(names), len(names))


def _dera_tags() -> tuple[frozenset[str], frozenset[str]]:
    """The concepts worth carrying over from the quarterly datasets, and which of
    them are per-share. Both come from the chains themselves, so the two sources
    can never drift apart."""
    per_share = frozenset(
        normalize.EPS_TAGS + normalize.EPS_BASIC_TAGS + (normalize.EPS_CONTINUING_TAG,)
        + normalize.DIVIDEND_PER_SHARE_TAGS
        + tuple(normalize.IFRS_PER_SHARE_TAGS)
    )
    wanted = frozenset(
        tuple(per_share)
        + tuple(normalize._WEIGHTED_SHARE_TAGS)
        + normalize.NET_INCOME_TAGS + normalize.REVENUE_TAGS
        + normalize.OPERATING_INCOME_TAGS + normalize.PRETAX_TAGS
        + normalize.DA_EXTENSION_TAGS
        + normalize.DIVIDEND_PER_SHARE_TAGS + normalize.DIVIDENDS_PAID_TAGS
        + tuple(normalize.IFRS_SOURCE_TAGS)
        + ("Assets", "Liabilities", "AssetsCurrent", "LiabilitiesCurrent",
           "CommonStockSharesOutstanding", "EntityCommonStockSharesOutstanding",
           "Goodwill", "IntangibleAssetsNetExcludingGoodwill")
        # Preferred counts live on a share-class axis, so Company Facts returns
        # nothing for them and a convertible preferred cannot be told from one
        # that has already converted. Here the axis survives.
        + normalize.PREFERRED_COUNT_TAGS
    )
    return wanted, per_share


def dera_sync(conn, start: str | None = None, progress=_print_progress) -> None:
    """Carry the dimension-qualified and issuer-extension facts that Company
    Facts cannot express into a sidecar cache beside the raw filings.

    Changed sidecars invalidate their companies' snapshots. The next derive or
    export reads them through the same evidence bundle as every other path."""
    edgar = EdgarClient()
    cache = edgar.cache_dir
    ciks = {r["cik"] for r in conn.execute(
        "SELECT cik FROM company WHERE ticker IS NOT NULL").fetchall()}
    wanted, per_share = _dera_tags()
    first = dera.parse_quarter(start) if start else dera.Quarter(date.today().year - 2, 1)
    quarters = dera.quarters_through(first, dera.latest_published(date.today()))
    progress(f"{len(quarters)} quarters to read for {len(ciks)} companies")
    for i, quarter in enumerate(quarters, 1):
        path = dera.download(quarter, cache, edgar.user_agent)
        if path is None:
            progress(f"{quarter} is not published yet", i, len(quarters))
            continue
        harvested = dera.harvest(path, ciks, wanted, per_share)
        changed = dera.merge_into_sidecars(harvested, cache, quarter)
        for cik in changed:
            store.mark_snapshot_dirty(conn, cik, f"DERA evidence updated through {quarter}")
        conn.commit()
        progress(f"{quarter}: {len(changed)} companies changed", i, len(quarters))
    progress("done", len(quarters), len(quarters))


def listing_age(conn, progress=_print_progress) -> None:
    """First-ever SEC filing date, for companies whose EPS record starts after
    2011. The windowed defensive tests need this corroboration: a record that
    begins late can mean a young company (LEVI, 2019) or an old company whose
    tag is young (ARCC's BDC per-share element starts 2020, the company 2004) —
    XBRL alone cannot tell the two apart."""
    edgar = EdgarClient()
    store.migrate(conn)
    todo = []
    for row in store.dashboard_rows(conn):
        if row.get("first_filed"):
            continue
        years = [int(y) for y in (row.get("annual_eps") or {})]
        if years and min(years) > 2011:
            todo.append(row["cik"])
    progress(f"{len(todo)} companies need a listing age")
    for i, cik in enumerate(todo, 1):
        try:
            d = edgar.submissions(cik)
        except (EdgarError, NoXbrlDataError):
            continue
        filings = d.get("filings") or {}
        dates = [f["filingFrom"] for f in (filings.get("files") or []) if f.get("filingFrom")]
        recent = (filings.get("recent") or {}).get("filingDate") or []
        if recent:
            dates.append(min(recent))
        if dates:
            store.set_first_filed(conn, cik, min(dates))
        if i % 100 == 0:
            conn.commit()
            progress("listing ages", i, len(todo))
    conn.commit()
    progress("done", len(todo), len(todo))


def insiders(conn, progress=_print_progress) -> None:
    """Current management holdings for every company (P-18).

    US: each director's and officer's latest Form 3/4/5 in SEC's quarterly
    insider datasets. Japan: the director list in the annual report the import
    already accepted, so a correction stands in place of the report it corrects.
    """
    edgar = EdgarClient()
    issuers = {r["cik"] for r in conn.execute(
        "SELECT cik FROM company WHERE ticker IS NOT NULL AND cik GLOB '[0-9]*'")}
    urls = insider_data.quarter_urls(edgar.user_agent)
    latest: dict = {}
    for i, (quarter, url) in enumerate(sorted(urls.items()), 1):
        insider_data.fold(insider_data.download(quarter, url, edgar.cache_dir, edgar.user_agent),
                          issuers, latest)
        progress(f"insider filings through {quarter}", i, len(urls))
    # the registered title of the class each company's ticker prices picks the
    # share class its insiders' holdings are counted in
    class_titles = {r["cik"]: r["title"] for r in conn.execute(
        """SELECT c.cik, s.title FROM company c
           JOIN security_cover s ON s.cik = c.cik AND s.symbol = c.ticker""")}
    us = insider_data.management(latest, class_titles)

    japan = []
    for (cik,) in conn.execute("SELECT cik FROM company WHERE cik GLOB 'E[0-9]*'").fetchall():
        path = edgar.cache_dir / f"companyfacts_{cik}.json"
        reports = (json.loads(path.read_text()).get("_adapter") or {}).get("reports") \
            if path.exists() else None
        if not reports:
            continue
        report = max(reports, key=lambda r: (r["period_end"], r["published"]))
        archive = edgar.cache_dir / "edinet" / f"{report['document']}.zip"
        if not archive.exists():
            continue
        form = "Annual report correction" if report.get("corrects") else "Annual report"
        japan.extend({"cik": cik, "source": "EDINET", "person": p["name"], "name": p["name"],
                      "title": p["title"], "shares": p["shares"], "indirect_shares": None,
                      "filed": report["published"], "accn": report["document"],
                      "form": form, "last_filed": report["published"]}
                     for p in edinet_directors(archive.read_bytes(), report["document"]))
    store.set_insider_holdings(conn, "SEC", us)
    store.set_insider_holdings(conn, "EDINET", japan)
    conn.commit()
    progress(f"{len(us)} US and {len(japan)} Japanese management holdings", 1, 1)


def _current_supported_annual(facts: dict) -> tuple[str, str] | None:
    """Newest foreign annual accession whose cover should settle its security.

    Cover identity is useful even while numeric Company Facts lag the filing, so
    the newest represented 20-F/40-F is returned before its statement basis is
    complete. Normalization independently refuses an incoherent statement.
    """
    namespaces = (facts.get("facts") or {})
    newest, _ = normalize._current_supported_foreign_annual(namespaces)
    if newest is None or not newest[1]:
        return None
    return newest[1], newest[0]


def _cover_accession(row: dict) -> str | None:
    """Newest annual cover the security-identity cache must represent.

    A usable fallback snapshot can carry an older statement while SEC Company
    Facts is still ingesting a new 20-F. Its pending accession nevertheless owns
    today's listed class and ADS ratio, so source provenance from the old
    statement must not make the cover scanner stop one filing early (TM 2026).
    """
    pending = row.get("data_pending") or {}
    if pending.get("accession"):
        return pending["accession"]
    filings = [
        (source.get("filed"), source.get("accn"))
        for source in (row.get("sources") or {}).values()
        if source.get("accn")
    ]
    return max(filings)[1] if filings else None


def _submissions_identity(d: dict) -> tuple[str | None, str | None, str | None, str | None]:
    """Incorporation plus the visible filing-history span from one SEC header."""
    filings = d.get("filings") or {}
    recent = (filings.get("recent") or {}).get("filingDate") or []
    first = [f["filingFrom"] for f in (filings.get("files") or []) if f.get("filingFrom")]
    if recent:
        first.append(min(recent))
    return (d.get("stateOfIncorporation"), d.get("stateOfIncorporationDescription"),
            min(first) if first else None, max(recent) if recent else None)


def cover_pages(conn, progress=_print_progress, *, foreign_only: bool = False,
                ciks: set[str] | None = None) -> None:
    """Read the cover of each company's newest annual filing.

    Two facts there decide what every per-share figure on this dashboard means,
    and no XBRL feed carries either: which share class the ticker prices, and —
    for a depositary receipt — how many ordinary shares one receipt stands for.
    Onconova's cover says "each representing 13 Ordinary Shares" and its market
    capitalisation was thirteen times too large without it.

    Only companies whose figures the answer would change are fetched: a domestic
    filer with one class of common has nothing here that the statements do not
    already say.
    """
    edgar = EdgarClient()
    store.migrate(conn)
    # Every company, not only the ones whose data betrays a question. Onconova is
    # the reason: both its share counts are ordinary, its incorporation field is
    # empty, and nothing anywhere in its XBRL hints that the price belongs to a
    # receipt worth thirteen of them. Targeting the detectable cases would have
    # skipped precisely the case this exists for.
    # the NEWEST filing, not the one that happened to supply the earnings: a filer
    # whose per-share element is dimension-only has an EPS accession years old, and
    # Hershey's was a 2015 cover that predates cover-page tagging entirely
    todo = [] if foreign_only else [
        (r["cik"], r["ticker"], _cover_accession(r), False)
        for r in store.dashboard_rows(conn)
        if ciks is None or r["cik"] in ciks
    ]

    # Foreign-form rows are not on the dashboard yet, so they cannot be reached
    # through dashboard_rows(). Read the cached facts just far enough to select
    # current coherent US-GAAP/IFRS 20-F/40-F filers.
    foreign_rows = conn.execute(
        """SELECT c.cik, c.ticker, c.name
           FROM snapshot s JOIN company c USING (cik)
             LEFT JOIN pending_filing p USING (cik)
           WHERE (s.status IN ('foreign', 'pending_facts') OR p.cik IS NOT NULL)
             AND c.listed = 'y' AND c.ticker IS NOT NULL
             AND NOT (c.ticker GLOB '*-P' OR c.ticker GLOB '*-P[A-Z]')
           ORDER BY c.cik"""
    ).fetchall()
    for row in foreign_rows:
        if ciks is not None and row["cik"] not in ciks:
            continue
        path = _facts_path(edgar, row["cik"])
        if not path.exists():
            continue
        try:
            current = _current_supported_annual(json.loads(path.read_text()))
        except (OSError, ValueError):
            continue
        if current:
            accn, filed = current
            store.upsert_company(conn, row["cik"], row["ticker"], row["name"],
                                 last_filing=filed)
            todo.append((row["cik"], row["ticker"], accn, True))

    # An unchanged cover is immutable. Do not make another SEC request merely
    # because the derivation engine changed; parser improvements are applied to
    # the preserved title by EvidenceLoader.
    covered = {
        (cik, security["symbol"], security["accn"])
        for cik, securities in store.covers_by_cik(conn).items()
        for security in securities
    }
    todo = list({
        (cik, ticker, accn): (cik, ticker, accn, foreign)
        for cik, ticker, accn, foreign in todo if accn
    }.values())
    todo = [(cik, ticker, accn, foreign) for cik, ticker, accn, foreign in todo
            if (cik, ticker, accn) not in covered]
    progress(f"reading cover pages for {len(todo)} companies", 0, len(todo))

    def read(item):
        cik, ticker, accn, foreign = item
        identity = (None, None, None, None)
        primary_document = None
        if foreign:
            try:
                submissions = edgar.submissions(cik)
                identity = _submissions_identity(submissions)
                recent = (submissions.get("filings") or {}).get("recent") or {}
                accessions = recent.get("accessionNumber") or []
                if accn in accessions:
                    primary = recent.get("primaryDocument") or []
                    position = accessions.index(accn)
                    primary_document = primary[position] if position < len(primary) else None
            except Exception:
                pass
        for n in cover.COVER_REPORTS:
            try:
                url = cover.R_URL.format(cik=int(cik), accn=accn.replace("-", ""), n=n)
                found = cover.securities(edgar._get_text(url))
            except Exception:
                continue
            if found:
                for security in found:
                    security["ratio"] = cover.depositary_ratio(security["title"])
                unresolved = [security for security in found
                              if cover.is_depositary_security(security["title"])
                              and not security.get("ratio")]
                if foreign and primary_document and len(unresolved) == 1:
                    # Toyota puts the 10:1 ratio in a starred cover footnote, not
                    # inside dei:Security12bTitle. It is still filing-cover
                    # evidence; read the primary cover only when the rendered
                    # title proves exactly which one depositary class needs it.
                    try:
                        primary_url = (
                            "https://www.sec.gov/Archives/edgar/data/"
                            f"{int(cik)}/{accn.replace('-', '')}/{primary_document}"
                        )
                        filing_ratio = cover.depositary_ratio(
                            cover.text_of(edgar._get_text(primary_url)))
                    except Exception:
                        filing_ratio = None
                    if filing_ratio is not None:
                        unresolved[0]["ratio"] = filing_ratio
                return cik, accn, found, identity
        return cik, accn, [], identity

    done = ratios = 0
    with _cancellable(ThreadPoolExecutor(max_workers=8)) as pool:
        for cik, accn, found, identity in pool.map(read, todo):
            done += 1
            inc, inc_name, first_filed, last_filing = identity
            if inc:
                store.set_incorporation(conn, cik, inc, inc_name)
            if first_filed:
                store.set_first_filed(conn, cik, first_filed)
            if last_filing:
                store.upsert_company(conn, cik, None, None, last_filing=last_filing)
            if found:
                store.set_cover(conn, cik, found, accn)
                ratios += sum(1 for s in found if s["ratio"])
            if done % 100 == 0:
                conn.commit()
                progress(f"reading cover pages — {ratios} depositary ratios", done, len(todo))
    conn.commit()
    progress("done", len(todo), len(todo))


def daily(conn, days: int = 7, progress=_print_progress) -> None:
    """One ~1MB file per day names every company that filed. Refetch only those.

    The scan resumes the day after the last index read; ``days`` sets only the
    first scan's reach. A day is recorded as read only after its filers are
    stored. A missing index (404) is a weekend, a holiday or a day not yet
    published; any other failure stops the scan so the next run retries it."""
    edgar = EdgarClient()
    tickers = _index_tickers(conn, edgar)
    loader = evidence.EvidenceLoader(conn, edgar)
    end = store.today()
    last = store.get_state(conn, "last_daily_index")
    day = (date.fromisoformat(last) + timedelta(days=1) if last
           else end - timedelta(days=days))
    filed: dict[str, str] = {}
    while day <= end:
        url = DAILY_INDEX_URL.format(year=day.year, qtr=(day.month - 1) // 3 + 1,
                                     ymd=day.strftime("%Y%m%d"))
        try:
            text = edgar._get_text(url)
        except NoXbrlDataError:
            day += timedelta(days=1)
            continue
        except EdgarError as exc:
            progress(f"daily index for {day} could not be read ({exc}); "
                     "the scan stops here and resumes from this day next run")
            break
        found: dict[str, str] = {}
        for line in text.splitlines():
            if not line.startswith(normalize.FINANCIAL_FORMS):
                continue
            parts = [p for p in line.split("  ") if p.strip()]
            if len(parts) < 3:
                continue
            cik_field = next((p.strip() for p in parts if p.strip().isdigit()), None)
            if cik_field:
                found[f"{int(cik_field):010d}"] = day.isoformat()
        for cik, when in found.items():
            store.upsert_company(conn, cik, *tickers.get(cik, (None, None)), last_filing=when)
        store.set_state(conn, "last_daily_index", day.isoformat())
        conn.commit()
        filed.update(found)
        progress(f"scanned {day} — {len(filed)} filers found")
        day += timedelta(days=1)

    pending = store.needs_refetch(conn)
    progress(f"{len(pending)} companies filed since last sync", 0, len(pending))
    for i, cik in enumerate(pending, 1):
        ticker, name = tickers.get(cik, (None, None))
        try:
            facts = edgar.company_facts(cik)
        except NoXbrlDataError:
            store.put_snapshot(conn, cik, "no_xbrl", None)
            store.upsert_company(conn, cik, ticker, name, facts_synced=True)
            continue
        except EdgarError as exc:
            print(f"  {ticker}: {exc}")
            continue
        status, data = _derive_evidence(loader.load(cik, ticker, facts))
        store.upsert_company(conn, cik, ticker, name, facts_synced=True)
        store.put_snapshot(conn, cik, status, data)
        progress("refetching filers", i, len(pending))
        if i % 50 == 0:
            conn.commit()
    conn.commit()
    progress("done")

    # A newly filed 20-F/40-F can change the registered class or its receipt
    # ratio. The stale cover deliberately made the first derivation unsupported;
    # refresh just those new foreign annual filers, then retry from cached facts.
    if filed:
        cover_pages(conn, progress, foreign_only=True, ciks=set(filed))
        derive(conn, progress)


def import_ifrs_workbooks(
    conn, directory: str | Path, *, ticker: str = ifrs_workbook.DEFAULT_TICKER,
    entity_id: str = ifrs_workbook.DEFAULT_ENTITY_ID, progress=_print_progress,
) -> tuple[str, dict | None]:
    """Import and derive the explicitly configured adidas primary listing."""
    edgar = EdgarClient()
    destination = _facts_path(edgar, entity_id)
    progress(f"mapping adidas IFRS workbooks from {Path(directory).resolve()}")
    facts = ifrs_workbook.write_adidas_companyfacts(
        directory, destination, entity_id=entity_id, ticker=ticker)
    facts["_adapter"]["security_basis"] = "PRIMARY_ORDINARY_SHARE"
    # Persist the security declaration added above, atomically, beside the
    # canonical facts. It is configuration provenance, not a workbook-derived
    # financial figure.
    temporary = destination.with_suffix(destination.suffix + ".tmp")
    temporary.write_text(json.dumps(facts, separators=(",", ":")), encoding="utf-8")
    temporary.replace(destination)
    latest = max(report["published"] for report in facts["_adapter"]["reports"])
    store.upsert_company(
        conn, entity_id, ticker, facts.get("entityName"),
        last_filing=latest, facts_synced=True)
    store.set_metadata(
        conn, entity_id, sic=None, industry="Footwear and sporting goods",
        exchange="XETRA", filer_size=None, ticker=ticker,
        name=facts.get("entityName"))
    conn.execute(
        "UPDATE company SET listed = 'external', incorporation = ? WHERE cik = ?",
        ("DE|Germany", entity_id),
    )
    result = _derive_evidence(evidence.EvidenceBundle(
        cik=entity_id, ticker=ticker, facts=facts,
        dimensioned=None, receipt=None))
    store.put_snapshot(conn, entity_id, *result)
    conn.commit()
    progress(
        f"imported {len(facts['_adapter']['reports'])} reports and derived {ticker} "
        f"as {result[0]}"
    )
    return result


def _edinet_original(report: dict) -> str:
    return report.get("corrects") or report["document"]


def _merge_edinet_facts(previous: dict | None, incoming: dict) -> dict:
    """Keep earlier filings while later annual reports can restate their years.

    A correction replaces every fact of the report it corrects, and of any
    earlier correction of that report; the latest filed version stands.
    History keeps only reports on the latest fiscal year's statement scope, so
    parent-only years never mix into group history (or the reverse).
    """
    if not previous or (previous.get("_adapter") or {}).get("kind") != EDINET_ADAPTER:
        return incoming
    if previous.get("cik") != incoming.get("cik"):
        raise ValueError("EDINET company identity changed during import")
    out = previous
    prior_reports = (out.get("_adapter") or {}).get("reports") or []
    new_report = incoming["_adapter"]["reports"][0]
    original = _edinet_original(new_report)
    versions = [report for report in prior_reports
                if _edinet_original(report) == original
                and report["document"] != new_report["document"]]
    if any(report["published"] > new_report["published"]
           or (report.get("corrects") and not new_report.get("corrects"))
           for report in versions):
        return out
    replaced = {new_report["document"], *(report["document"] for report in versions)}
    prior_reports = [report for report in prior_reports
                     if report["document"] not in replaced]
    for tagdata in out.get("facts", {}).get("canonical", {}).values():
        for unit, entries in tagdata.get("units", {}).items():
            tagdata["units"][unit] = [entry for entry in entries
                                      if entry.get("accn") not in replaced]
    for tag, tagdata in incoming["facts"]["canonical"].items():
        target = out.setdefault("facts", {}).setdefault("canonical", {}) \
            .setdefault(tag, {"units": {}})["units"]
        for unit, entries in tagdata["units"].items():
            target.setdefault(unit, []).extend(entries)
    reports = [*prior_reports, new_report]
    scope = max(reports, key=lambda report: (report.get("period_end") or "", report["published"])
                ).get("scope")
    other_scope = {report["document"] for report in reports
                   if report.get("scope") not in (None, scope)}
    for tagdata in out["facts"]["canonical"].values():
        for unit, entries in tagdata["units"].items():
            tagdata["units"][unit] = [entry for entry in entries
                                      if entry.get("accn") not in other_scope]
    out["_adapter"]["reports"] = sorted(
        [report for report in reports if report["document"] not in other_scope],
        key=lambda report: report["published"])
    if scope:
        out["_adapter"]["statement_scope"] = scope
    if new_report["published"] >= out["_adapter"]["reports"][-1]["published"]:
        out["_adapter"]["reporting_currency"] = incoming["_adapter"]["reporting_currency"]
        out["_adapter"]["quote_currency"] = incoming["_adapter"]["quote_currency"]
        out["_adapter"]["ticker"] = incoming["_adapter"]["ticker"]
        out["entityName"] = incoming["entityName"]
    return out


def _resolve_tse_listings(conn, listings: dict, progress) -> None:
    """Japanese companies the current TSE list no longer names cannot be bought."""
    gone = store.resolve_external_listings(
        conn, "TSE", {f"{code}.T" for code in listings})
    conn.commit()
    if gone:
        progress(f"{gone} Japanese companies are no longer on the TSE list")


def _edinet_filings(client, start: date, end: date, listings: dict,
                    only_code: str | None, progress=_print_progress):
    """Annual EDINET reports of currently TSE-listed companies, in filing order,
    and every document EDINET lists as withdrawn."""
    records, withdrawn, checked = edinet.annual_index(client, start, end)
    progress(f"EDINET lists read through {checked}; {len(withdrawn)} withdrawn documents")
    filings = []
    for record in records:
        code = record.get("secCode") or ""
        if len(code) != 5 or not code.endswith("0"):
            continue
        local_code = code[:-1]
        if only_code is not None and local_code != only_code:
            continue
        listed = listings.get(local_code)
        if listed is not None:
            filings.append((record, f"{local_code}.T", listed))
    return filings, withdrawn


def _purge_withdrawn_edinet(conn, cache: Path, withdrawn: set[str], progress) -> int:
    """Remove withdrawn reports, and corrections of them, from stored bundles.

    The company is marked for re-derive. A withdrawn correction leaves its year
    empty: the original it replaced is restored only by `edinet-rebuild`."""
    if not withdrawn:
        return 0
    purged = 0
    for path in sorted(cache.glob("companyfacts_E*.json")):
        bundle = json.loads(path.read_text())
        adapter = bundle.get("_adapter") or {}
        if adapter.get("kind") != EDINET_ADAPTER:
            continue
        dropped = [report for report in adapter.get("reports") or ()
                   if report["document"] in withdrawn or report.get("corrects") in withdrawn]
        if not dropped:
            continue
        gone = {report["document"] for report in dropped}
        adapter["reports"] = [report for report in adapter["reports"]
                              if report["document"] not in gone]
        for tagdata in (bundle.get("facts") or {}).get("canonical", {}).values():
            for unit, entries in tagdata.get("units", {}).items():
                tagdata["units"][unit] = [entry for entry in entries
                                          if entry.get("accn") not in gone]
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(bundle, separators=(",", ":")), encoding="utf-8")
        temporary.replace(path)
        store.mark_snapshot_dirty(conn, bundle["cik"], "EDINET report withdrawn")
        purged += 1
        progress(f"EDINET {bundle['cik']}: withdrawn {', '.join(sorted(gone))} removed"
                 + ("; run edinet-rebuild to restore the report a withdrawn correction "
                    "replaced" if any(report.get("corrects") and report["document"] in withdrawn
                                      for report in dropped) else ""))
    conn.commit()
    return purged


def _store_edinet(conn, cache: Path, ticker: str, listed: dict, bundle: dict,
                  status: str, data: dict, last_filing: str) -> None:
    entity_id = bundle["cik"]
    destination = cache / f"companyfacts_{entity_id}.json"
    temporary = destination.with_suffix(".json.tmp")
    temporary.write_text(json.dumps(bundle, separators=(",", ":")), encoding="utf-8")
    temporary.replace(destination)
    store.upsert_company(conn, entity_id, ticker, listed["name"],
                         last_filing=last_filing, facts_synced=True)
    store.set_metadata(conn, entity_id, sic=None,
                       industry=listed["industry"], exchange="TSE",
                       filer_size=None, ticker=ticker, name=listed["name"],
                       sector=sectors.JPX_SECTORS.get(listed["industry"]))
    conn.execute(
        "UPDATE company SET listed = 'external', incorporation = ? WHERE cik = ?",
        ("M0|Japan", entity_id),
    )
    store.put_snapshot(conn, entity_id, status, data)
    conn.commit()


def import_edinet(conn, start: date, end: date, *, client: EdinetClient | None = None,
                  listings: dict | None = None, progress=_print_progress,
                  limit: int | None = None, only_code: str | None = None,
                  cache_dir: Path | None = None) -> int:
    """Import TSE-listed annual EDINET reports into the shared dashboard store."""
    client = client or EdinetClient()
    listings = listings if listings is not None else jpx.fetch_listed_companies()
    cache = Path(cache_dir) if cache_dir is not None else EdgarClient().cache_dir
    _resolve_tse_listings(conn, listings, progress)
    filings, withdrawn = _edinet_filings(client, start, end, listings, only_code, progress)
    _purge_withdrawn_edinet(conn, cache, withdrawn, progress)
    imported = 0
    skipped = 0
    for record, ticker, listed in filings:
        document_id = record["docID"]
        archive_path = cache / "edinet" / f"{document_id}.zip"
        try:
            archive = (archive_path.read_bytes() if archive_path.exists()
                       else client.xbrl_archive(document_id))
            source = build_edinet_companyfacts(record, archive, ticker=ticker)
        except (ValueError, EdinetError) as exc:
            skipped += 1
            progress(f"EDINET {document_id} skipped: {exc}")
            continue
        entity_id = source["cik"]
        destination = cache / f"companyfacts_{entity_id}.json"
        previous = (json.loads(destination.read_text()) if destination.exists()
                    else None)
        bundle = _merge_edinet_facts(previous, source)
        status, data = _derive_evidence(evidence.EvidenceBundle(
            cik=entity_id, ticker=ticker, facts=bundle,
            dimensioned=None, receipt=None))
        if status != "ok":
            skipped += 1
            progress(f"EDINET {document_id} skipped: derivation status {status}")
            continue
        archive_path.parent.mkdir(parents=True, exist_ok=True)
        if not archive_path.exists():
            archive_path.write_bytes(archive)
        _store_edinet(conn, cache, ticker, listed, bundle, status, data,
                      record["submitDateTime"][:10])
        imported += 1
        progress(f"EDINET {ticker}: {document_id} ({status})")
        if limit is not None and imported >= limit:
            return imported
    progress(f"imported {imported} EDINET annual reports; skipped {skipped}")
    return imported


def _rebuild_edinet_company(task: tuple):
    """Merge one company's retained annual reports in filing order, derive once."""
    filings, cache_dir = task
    cache = Path(cache_dir)
    bundle, messages = None, []
    for record, ticker, _ in filings:
        archive_path = cache / "edinet" / f"{record['docID']}.zip"
        if not archive_path.exists():
            messages.append(f"EDINET {record['docID']} skipped: archive not retained")
            continue
        try:
            source = build_edinet_companyfacts(record, archive_path.read_bytes(), ticker=ticker)
        except (ValueError, EdinetError) as exc:
            messages.append(f"EDINET {record['docID']} skipped: {exc}")
            continue
        bundle = _merge_edinet_facts(bundle, source)
    if bundle is None:
        return filings, None, None, None, messages
    status, data = _derive_evidence(evidence.EvidenceBundle(
        cik=bundle["cik"], ticker=filings[-1][1], facts=bundle,
        dimensioned=None, receipt=None))
    return filings, bundle, status, data, messages


def rebuild_edinet(conn, start: date, end: date, *, client: EdinetClient | None = None,
                   listings: dict | None = None, progress=_print_progress,
                   only_code: str | None = None, cache_dir: Path | None = None,
                   workers: int = 4) -> int:
    """Rebuild Japanese companies from retained EDINET lists and archives.

    After a mapping change every company's facts must be rebuilt from its
    filings. Each company's reports are merged once, in filing order, under
    the import's correction rules, and derived once. Nothing is downloaded.
    """
    client = client or EdinetClient()
    listings = listings if listings is not None else jpx.fetch_listed_companies()
    cache = Path(cache_dir) if cache_dir is not None else EdgarClient().cache_dir
    _resolve_tse_listings(conn, listings, progress)
    companies: dict[str, list] = {}
    filings, _ = _edinet_filings(client, start, end, listings, only_code, progress)
    for filing in filings:
        companies.setdefault(filing[0]["edinetCode"], []).append(filing)
    tasks = [(filings, str(cache)) for filings in companies.values()]
    if workers > 1:
        pool = ProcessPoolExecutor(max_workers=workers)
        results = as_completed([pool.submit(_rebuild_edinet_company, t) for t in tasks])
        results = (future.result() for future in results)
    else:
        pool, results = None, map(_rebuild_edinet_company, tasks)
    rebuilt = 0
    try:
        for i, (filings, bundle, status, data, messages) in enumerate(results, 1):
            for message in messages:
                progress(message)
            record, ticker, listed = filings[-1]
            if bundle is None:
                progress(f"EDINET {ticker} skipped: no mappable annual report")
            elif status != "ok":
                progress(f"EDINET {ticker} skipped: derivation status {status}")
            else:
                last = max(report["published"] for report in bundle["_adapter"]["reports"])
                _store_edinet(conn, cache, ticker, listed, bundle, status, data, last)
                rebuilt += 1
            if i % 200 == 0:
                progress("rebuilding EDINET companies", i, len(tasks))
    finally:
        if pool is not None:
            pool.shutdown(cancel_futures=True)
    progress(f"rebuilt {rebuilt} of {len(tasks)} EDINET companies")
    return rebuilt

def derive(conn, progress=_print_progress, *, all_snapshots: bool = False,
           workers: int = 4) -> None:
    """Recompute snapshots after an engine change from cached raw facts.

    Filing reads and normalization are independent per CIK and CPU-bound, so
    separate processes do that expensive work concurrently. SQLite writes stay on
    this calling process: one writer preserves the existing WAL/commit behavior.
    """
    edgar = EdgarClient()
    tickers = _index_tickers(conn, edgar)
    loader = evidence.EvidenceLoader(conn, edgar)
    stale = store.needs_recompute(conn, eligible_only=not all_snapshots)
    scope = "cached" if all_snapshots else "dashboard-eligible"
    progress(f"{len(stale)} {scope} snapshots predate engine v{store.ENGINE_VERSION}",
             0, len(stale))

    tasks = []
    for cik in stale:
        ticker, name = tickers.get(cik, (None, None))
        ticker, receipt = loader.identity(cik, ticker)
        tasks.append((cik, ticker, receipt, str(edgar.cache_dir)))

    with _cancellable(ProcessPoolExecutor(max_workers=max(1, workers))) as pool:
        futures = [pool.submit(_derive_cached_worker, task) for task in tasks]
        for i, future in enumerate(as_completed(futures), 1):
            cik, result = future.result()
            if result is not None:
                status, data = result
                store.put_snapshot(conn, cik, status, data)
            if i % 200 == 0:
                conn.commit()
                progress("recomputing snapshots", i, len(stale))
    conn.commit()
    progress("done")

def _too_stale(asof: str | None, price_asof: str | None) -> int | None:
    """Days between the fundamentals and the price, when that gap is too wide to value."""
    if not asof or not price_asof:
        return None
    gap = (date.fromisoformat(price_asof[:10]) - date.fromisoformat(asof)).days
    return gap if gap > STALE_FOR_PRICING_DAYS else None


_CENT = Decimal("0.01")


def _multiple(price: Decimal, per_share) -> float | None:
    """Price over a positive per-share figure, rounded half-even to cents for display."""
    if per_share is None or per_share <= 0:
        return None
    return float((price / Decimal(str(per_share))).quantize(_CENT))


def apply_price(row: dict, price: float | None) -> dict:
    """Price the stored, price-free snapshot: P/E and P/TBV are settled here,
    once, at export. Pure arithmetic over ttm_eps and tbvps, no I/O."""
    # A symbol absent from SEC's current company/ticker mapping has no verified
    # security identity.  Yahoo may still return a stale quote, or may later reuse
    # the symbol for another issuer; neither may be joined to this CIK's filings.
    # Rows without a `listed` key are direct/unit-test callers.  Exported rows
    # always carry the key.
    if "listed" in row and row.get("listed") not in PRICEABLE_LISTINGS:
        price = None
        for field in ("price", "price_asof", "price_session", "market_state",
                      "market_timezone", "market_state_asof", "price_source"):
            row.pop(field, None)
    valuation_price = _valuation_price(row, price)
    if (_quote_currency(row) != _reporting_currency(row)
            and valuation_price is not None):
        row["price_reporting_currency"] = float(valuation_price)
    else:
        row.pop("price_reporting_currency", None)
    row["pe"] = row["ptbv"] = row["dividend_yield"] = None
    # the earnings and the share count describe different securities: neither
    # per-share figure can be priced
    if valuation_price is None or row.get("basis_conflict"):
        return row
    price_asof = row.get("price_asof")
    # a dormant filer keeps its ticker; valuing today's price against its last
    # figures from years ago produces a confident, meaningless number
    if not _too_stale(row.get("earnings_asof"), price_asof):
        row["pe"] = _multiple(valuation_price, row.get("ttm_eps"))
    book_asof = row.get("tangible_book_asof") or row.get("balance_sheet_date")
    if not row.get("tangible_book_withheld") and not _too_stale(book_asof, price_asof):
        row["ptbv"] = _multiple(valuation_price, row.get("tbvps"))
    dividend_source = ((row.get("dividend_sources") or {}).get("per_share") or {}).get(
        str(row.get("dividend_yield_year")))
    if not _too_stale((dividend_source or {}).get("end"), price_asof):
        row["dividend_yield"] = _dividend_yield(row, valuation_price)
    return row


def _dividend_years(snap) -> list[int]:
    """The ten fiscal-year slots the yearly tables use, oldest first, ending at the
    company's newest fiscal year."""
    years = (set(snap.annual_net_income) | set(snap.annual_eps) | set(snap.annual_revenue)
             | set(snap.annual_dividends_per_share) | set(snap.annual_dividends_paid))
    if not years:
        return []
    newest = max(years)
    return list(range(newest - 9, newest + 1))


def _dividend_series(series: dict, years: list[int]) -> dict[str, float] | None:
    return {str(y): float(series[y].value) for y in years if y in series} or None


def _dividend_yield(row: dict, price: Decimal) -> float | None:
    """Newest fiscal year's dividends per share over the price on the statement
    basis, in per cent."""
    year = row.get("dividend_yield_year")
    dps = (row.get("annual_dividends_per_share") or {}).get(str(year)) if year else None
    if dps is None or dps < 0 or not price:
        return None
    return round(float(Decimal(str(dps)) / price * 100), 4)


def _iso(day) -> str | None:
    return day.isoformat() if day else None


def _newest(series: dict) -> object | None:
    """The latest year's fact in an annual series, for its provenance."""
    return series[max(series)] if series else None


_HISTORY_POINT_SLACK = 8
_HISTORY_REVISION_TOLERANCE = Decimal("0.05")
# Used only to read a series stored before its split basis was recorded: an
# adjusted series stored this close to a split came from a refresh that had not
# yet compared it with the filings.
_LEGACY_SPLIT_LOOKBACK = 7


def _close_to(actual: Decimal, expected: Decimal) -> bool:
    return abs(actual / expected - 1) <= _HISTORY_REVISION_TOLERANCE


def _positive_closes(closes) -> tuple:
    return tuple((d, Decimal(str(value))) for d, value in closes
                 if Decimal(str(value)).is_finite() and Decimal(str(value)) > 0)


def _split_key(day, factor) -> tuple[str, str]:
    day = day.isoformat() if hasattr(day, "isoformat") else str(day)
    return day, format(Decimal(str(factor)).normalize(), "f")


def _split_step(overlap, splits, i) -> Decimal | None:
    """How far the stored and refreshed closes diverge across split ``i``.

    The ratio of the two series just before the split, over the ratio just after
    it, is that split's own contribution, whatever the other splits did."""
    day = splits[i][0]
    start = splits[i - 1][0] if i else date.min
    end = splits[i + 1][0] if i + 1 < len(splits) else date.max
    before = [new / old for d, old, new in overlap if start <= d < day]
    after = [new / old for d, old, new in overlap if day <= d < end]
    if not before:
        return None
    return median(before) / (median(after) if after else Decimal(1))


def _validated_price_history(
    old_closes,
    old_basis: dict | None,
    new_closes,
    split_events=(),
    old_fetched: datetime | None = None,
):
    """Accept a provider history only when every revision has an evidenced cause.

    Returns ``(closes, applied, unreflected, warning)``. The returned closes are
    always on the provider's split-adjusted basis, the basis of today's quote,
    and ``applied`` names the splits that basis includes. ``unreflected`` are the
    splits this refresh newly applied to stored closes: the filing-derived
    per-share history may not reflect them yet. ``old_basis`` is the stored
    series' record; ``None`` means it predates the record, and its basis is read
    from the overlap instead. A rejected refresh returns ``closes=None``.
    """
    new = _positive_closes(new_closes)
    if not new:
        return None, None, (), "the provider returned no positive historical closes"
    if any(new[i][0] <= new[i - 1][0] for i in range(1, len(new))):
        return None, None, (), "the provider returned duplicate or unordered history dates"
    splits = sorted((d, Decimal(str(f))) for d, f in split_events
                    if Decimal(str(f)).is_finite() and Decimal(str(f)) > 0)

    old = _positive_closes(old_closes)
    if not old:
        return new, tuple(splits), (), None
    if new[-1][0] < old[-1][0] - timedelta(days=14):
        return None, None, (), "the refreshed history ends before the stored history"
    # The provider window rolls forward; older stored weeks are kept, not lost.
    # Only weeks inside the refreshed span must still be present.
    if len(new) + _HISTORY_POINT_SLACK < sum(1 for d, _ in old if d >= new[0][0]):
        return None, None, (), "the refreshed history unexpectedly lost weekly observations"
    old_by_date = dict(old)
    overlap = [(d, old_by_date[d], value) for d, value in new if d in old_by_date]
    if len(old) >= 20 and len(overlap) < 8:
        return None, None, (), "too few dates overlap the stored history to validate it"

    stored_applied = ({tuple(key) for key in old_basis.get("applied", ())}
                      if old_basis is not None else None)
    legacy_floor = ((old_fetched.date() - timedelta(days=_LEGACY_SPLIT_LOOKBACK))
                    if old_fetched is not None else date.max)
    applied, moved, unreflected = [], [], []
    for i, (day, factor) in enumerate(splits):
        if stored_applied is not None and _split_key(day, factor) in stored_applied:
            applied.append((day, factor))
            continue
        if not any(d < day for d, _ in old):
            applied.append((day, factor))   # touches no stored close
            continue
        step = _split_step(overlap, splits, i)
        if step is not None and _close_to(step, factor):
            applied.append((day, factor))
            moved.append((day, factor))
        elif step is not None and _close_to(step, Decimal(1)):
            if stored_applied is None:
                # both series carry it; a legacy series stored adjusted right
                # after the split was never compared with the filings
                applied.append((day, factor))
                if day >= legacy_floor:
                    unreflected.append((day, factor))
            # with a recorded basis: the provider has not applied it yet
        elif stored_applied is None:
            applied.append((day, factor))   # legacy, no evidence: stored reflects it
        else:
            applied.append((day, factor))   # recorded basis predates the split
            moved.append((day, factor))

    def expected(day: date) -> Decimal:
        factor = Decimal(1)
        for split_day, split_factor in moved:
            if day < split_day:
                factor *= split_factor
        return factor

    bad = sum(1 for d, old_value, new_value in overlap
              if not _close_to(new_value / old_value, expected(d)))
    if bad > max(2, len(overlap) // 20):
        return None, None, (), "historical closes were rescaled without matching split evidence"
    # Older stored weeks are restated onto the refreshed basis, never dropped:
    # a tolerated bad candle says nothing about the weeks before the window.
    older = tuple((d, value * expected(d)) for d, value in old if d < new[0][0])
    return older + new, tuple(applied), tuple(moved) + tuple(unreflected), None


def _per_share_reference(row: dict | None) -> dict:
    """The filing-derived per-share figures a split must later be seen to restate."""
    row = row or {}
    return {
        "annual_eps": dict(row.get("annual_eps") or {}),
        "annual_ratios": {
            year: {field: values.get(field) for field in ("bvps", "tbvps", "ncavps")}
            for year, values in (row.get("annual_ratios") or {}).items()
        },
    }


def _settle_split_basis(old_basis: dict | None, applied, unreflected,
                        previous: dict | None, row: dict) -> dict:
    """The price-basis record: applied splits, and those filings do not yet show.

    A split leaves the pending list once the filing-derived per-share history is
    seen to restate by its factor, against the figures recorded when the split
    was first applied or between the previous export and this one."""
    applied_keys = {_split_key(d, f) for d, f in applied}
    recent = _per_share_restatement_factors(previous, row)

    def proved(factor: str, extra=()) -> bool:
        return any(_close_to(seen, Decimal(factor)) for seen in (*recent, *extra))

    pending = []
    for entry in (old_basis or {}).get("pending", ()):
        if (entry["day"], entry["factor"]) not in applied_keys:
            continue
        if proved(entry["factor"],
                  _per_share_restatement_factors(entry.get("reference"), row)):
            continue
        pending.append(entry)
    known = {(entry["day"], entry["factor"]) for entry in pending}
    for day, factor in unreflected:
        key = _split_key(day, factor)
        if key in known or proved(key[1]):
            continue
        pending.append({"day": key[0], "factor": key[1],
                        "reference": _per_share_reference(previous or row)})
    return {"applied": sorted(list(key) for key in applied_keys), "pending": pending}


def _pending_splits(basis: dict | None) -> list:
    """Payload form of the splits historical multiples must undo."""
    return [[entry["day"], float(entry["factor"])]
            for entry in (basis or {}).get("pending", ())]


def _per_share_restatement_factors(previous: dict | None, row: dict) -> tuple[Decimal, ...]:
    """Factors independently proved by a change in filing-derived per-share history."""
    if not previous:
        return ()
    factors: list[Decimal] = []

    def observe(old_value, new_value) -> None:
        try:
            old = Decimal(str(old_value))
            new = Decimal(str(new_value))
        except (ValueError, TypeError, InvalidOperation):
            return
        if old == 0 or not old.is_finite() or not new.is_finite():
            return
        factor = abs(new / old)
        if abs(factor - 1) > _HISTORY_REVISION_TOLERANCE:
            factors.append(factor)

    old_eps = previous.get("annual_eps") or {}
    new_eps = row.get("annual_eps") or {}
    for year in set(old_eps) & set(new_eps):
        observe(old_eps[year], new_eps[year])
    old_ratios = previous.get("annual_ratios") or {}
    new_ratios = row.get("annual_ratios") or {}
    for year in set(old_ratios) & set(new_ratios):
        for field in ("bvps", "tbvps", "ncavps"):
            observe(old_ratios[year].get(field), new_ratios[year].get(field))
    return tuple(factors)


def _equity_awards(snap) -> dict:
    """Options and restricted stock together, and which of the two are in the figure.

    They dilute the same shareholders and belong in one number, but a company that
    tags only options has said nothing about its restricted stock — so the total
    carries the basis it was struck on, the way a trailing P/E carries `ttm_basis`.
    "options only" is a statement about the evidence, not about the company.
    """
    parts = {"options": snap.options_outstanding, "RSUs": snap.rsus_outstanding}
    present = [k for k, f in parts.items() if f is not None]
    if not present:
        return {"equity_awards": None, "awards_basis": None}
    total = sum((parts[k].value for k in present), Decimal(0))
    basis = " + ".join(present) if len(present) > 1 else f"{present[0]} only"
    return {"equity_awards": float(total), "awards_basis": basis}


def _price_the_ratio_history(row: dict, closes, fx_closes=()) -> None:
    """Turn each past year's book figures into the multiples the panel shows.

    The price of that year comes from the stored weekly closes, and the earnings
    denominator from `ttm_eps_vintage` — trailing EPS as it was knowable at that
    year end, computed only from facts filed by then. Both sides are therefore
    contemporaries: no ratio prices a 2022 balance sheet against today's quote,
    and none of them knows what the company would report in February.

    "That year end" is the company's own, not the calendar's. Microsoft's fiscal
    2025 closed on 2025-06-30, and pricing it at the following December divided a
    June balance sheet into a December market — its price/book read 10.28 where
    the contemporaneous figure is 10.84. A June filer's newest year fared worse
    still: the cutoff fell in a December that has not arrived, so no vintage EPS
    existed for it and the P/E column was simply blank for 206 companies.
    """
    ratios = row.get("annual_ratios") or {}
    if not ratios or not closes:
        return
    vintage = row.get("ttm_eps_vintage") or {}
    # Closes are stored split-adjusted. A split the filings do not yet show is
    # undone, so price and per-share figures stay on one basis.
    pending = (row.get("price_history_basis") or {}).get("pending_splits") or ()

    def contemporaneous(day: str, close) -> float:
        for split_day, factor in pending:
            if day < split_day:
                close = float(close) / float(factor)
        return close

    by_date = sorted(
        (iso, contemporaneous(iso, c))
        for iso, c in ((d.isoformat() if hasattr(d, "isoformat") else str(d), c)
                       for d, c in closes))
    cross_currency = _quote_currency(row) != _reporting_currency(row)
    fx_by_date = sorted(
        (day.isoformat() if hasattr(day, "isoformat") else str(day), rate)
        for day, rate in fx_closes
    )
    for year, values in ratios.items():
        # the fiscal year end this row's figures were struck at; only a December
        # filer's is the December the label suggests
        cutoff = values.get("end") or f"{year}-12-31"
        prior = [c for d, c in by_date if d <= cutoff]
        if not prior:
            continue
        quote_price = float(prior[-1])
        price = quote_price
        if cross_currency:
            prior_fx = [rate for day, rate in fx_by_date if day <= cutoff]
            if not prior_fx:
                continue
            rate = float(prior_fx[-1])
            if not rate > 0:
                continue
            price = quote_price * rate
            values["quote_price"] = round(quote_price, 4)
            values["fx_rate"] = round(rate, 8)
        values["price"] = round(price, 4)
        eps = vintage.get(cutoff)
        if eps and eps > 0:
            values["pe"] = round(price / float(eps), 2)
        for key, book in (("pb", "bvps"), ("ptbv", "tbvps"), ("pncav", "ncavps"), ("ps", "sps")):
            if values.get(book, 0) > 0:
                values[key] = round(price / values[book], 2)


def _price_stats_row(row: dict, closes) -> dict | None:
    """Where the price sits in its own five-year history. Never a criterion.

    The stored closes are on today's split-adjusted basis unless their basis is
    unknown: a series stored before the basis was recorded and since flagged."""
    basis = row.get("price_history_basis") or {}
    if basis.get("known") is False or not closes or not row.get("price"):
        return None
    series = tuple((d, Decimal(str(c))) for d, c in closes)
    stats = pricestats.compute(series, Decimal(str(row["price"])))
    if stats is None:
        return None
    return {k: float(v) if isinstance(v, Decimal) else v for k, v in stats.items()}


def _mark_memberships(rows: list[dict], progress) -> None:
    """Tag each row with the indexes it currently belongs to. A list that cannot
    be read is skipped WHOLE — a half-parsed index would read as reconstitution —
    and the skip is said out loud rather than silently shipping blanks."""
    sp = indexes.sp500()
    dj = indexes.djia_ciks(sp) if sp else None
    n100 = indexes.nasdaq100()
    if not (sp and dj and n100):
        progress("index lists unavailable: "
                 + ", ".join(n for n, v in (("S&P 500", sp), ("DJIA", dj),
                                            ("Nasdaq 100", n100)) if not v))
    for r in rows:
        m = []
        if dj and r["cik"] in dj:
            m.append("DJIA")
        if sp and r["cik"] in sp:
            m.append("S&P 500")
        if n100 and r.get("ticker") in n100:
            m.append("Nasdaq 100")
        if r.get("exchange") == "Nasdaq":
            m.append("Nasdaq Comp")
        if m:
            r["index_memberships"] = m


_QUOTE_FIELDS = (
    "price", "price_asof", "price_session", "market_state",
    "market_timezone", "market_state_asof", "price_source",
)


def _previous_dashboard_rows() -> dict[str, dict]:
    """Read the snapshot that readers are using before replacing it.

    An hourly provider miss must not turn a real, dated quote into missing data.
    The previous quote is safe to retain because its timestamp remains attached.
    """
    try:
        payload = json.loads(DASHBOARD_JSON.read_text(encoding="utf-8"))
        return {row["cik"]: row for row in payload.get("rows", []) if row.get("cik")}
    except (OSError, TypeError, ValueError):
        return {}


def _set_quote(row: dict, quote) -> None:
    row.update({
        "price": float(quote.price),
        "price_asof": quote.asof.isoformat(),
        "price_session": quote.session,
        "market_state": quote.market_state,
        "market_timezone": quote.market_timezone,
        "market_state_asof": (
            quote.market_state_asof.isoformat() if quote.market_state_asof else None
        ),
        "price_source": quote.source,
    })


def _reporting_currency(row: dict) -> str:
    return (row.get("reporting_currency") or row.get("currency") or "USD").upper()


def _quote_currency(row: dict) -> str:
    return (row.get("quote_currency") or row.get("currency") or "USD").upper()


def _set_fx(row: dict, record: dict | None) -> None:
    """Attach an explicit USD-to-reporting-currency rate to one payload row."""
    reporting = _reporting_currency(row)
    if reporting == "USD" or record is None:
        return
    row["fx"] = {
        "base": record["base"],
        "counter": record["counter"],
        "rate": float(record["rate"]),
        "asof": record["asof"],
        "source": record["source"],
    }


_FX_CACHE_MAX_AGE_DAYS = 7   # an older stored rate is not a current rate


def _usable_cached_fx(record: dict | None, today: date | None = None) -> dict | None:
    """A stored rate, when the provider fails, only while it is still current."""
    if record is None:
        return None
    age = ((today or store.today()) - date.fromisoformat(record["asof"][:10])).days
    return {**record, "cached": True} if age <= _FX_CACHE_MAX_AGE_DAYS else None


def _attach_fx(row: dict, record: dict | None) -> None:
    """Set the row's rate and the one warning that describes it."""
    reporting = _reporting_currency(row)
    row.pop("fx_warning", None)
    if record is None:
        # a retained quote may carry an older rate; without a current one the
        # valuation is withheld, as the warning says
        row.pop("fx", None)
        row["fx_warning"] = {
            "kind": "FX_UNAVAILABLE",
            "note": (f"No USD to {reporting} exchange rate was available; "
                     "accounting ratios remain usable, but price-based "
                     "valuation is withheld"),
        }
        return
    _set_fx(row, record)
    if record.get("cached"):
        row["fx_warning"] = {
            "kind": "FX_CACHED",
            "note": (f"The provider did not return a USD to {reporting} rate; the "
                     f"stored rate as of {record['asof'][:10]} is used"),
        }


def _valuation_price(row: dict, price) -> Decimal | None:
    """Raw traded price restated into the monetary statement unit."""
    try:
        value = Decimal(str(price))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if not value.is_finite() or value <= 0:
        return None
    quote_currency = _quote_currency(row)
    reporting_currency = _reporting_currency(row)
    if quote_currency == reporting_currency:
        return value
    fx = row.get("fx") or {}
    try:
        rate = Decimal(str(fx.get("rate")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    if (fx.get("base") != quote_currency or fx.get("counter") != reporting_currency
            or not rate.is_finite() or rate <= 0):
        return None
    return value * rate


def _retain_previous_quote(row: dict, previous: dict | None) -> bool:
    if previous is None or previous.get("price") is None:
        return False
    for field in _QUOTE_FIELDS:
        if field in previous:
            row[field] = previous[field]
    for field in ("fx", "price_reporting_currency", "fx_warning"):
        if field in previous:
            row[field] = previous[field]
    return True


def _refresh_price_history(conn, row: dict, history, previous: dict | None):
    """Validate one refreshed weekly history and store it with its split basis."""
    cik = row["cik"]
    old_fetched, old_closes = store.price_history_record(conn, cik)
    old_basis = store.price_basis(conn, cik)
    closes, applied, unreflected, warning = _validated_price_history(
        old_closes, old_basis, history.closes, history.splits, old_fetched)
    basis = None
    if closes:
        basis = _settle_split_basis(old_basis, applied, unreflected, previous, row)
        store.set_price_history(conn, cik, closes)
    elif old_basis is not None:
        # the stored series stands, but filings may since have shown its splits
        basis = _settle_split_basis(
            old_basis, old_basis.get("applied", ()), (), previous, row)
    if basis is not None:
        store.set_price_basis(conn, cik, basis)
    if warning is not None:
        row["price_history_warning"] = {
            "kind": "HISTORY_REJECTED",
            "note": warning + "; the previously validated history remains in use",
        }
    elif basis and basis["pending"]:
        row["price_history_warning"] = {
            "kind": "SPLIT_NOT_IN_FILINGS",
            "note": ("the provider declared a split that the filing-derived per-share "
                     "history does not yet reflect; historical multiples use "
                     "contemporaneous closes"),
        }
    return closes


def _attach_price_basis(conn, row: dict, closes, previous: dict | None) -> None:
    """State the split basis of the closes the payload is built from.

    A series stored before its basis was recorded is on today's adjusted basis
    unless the export that last stored it raised a history warning; that one
    stays unknown, with its statistics withheld, until a full refresh reads its
    basis from the overlap."""
    if not closes:
        row.pop("price_history_basis", None)
        return
    basis = store.price_basis(conn, row["cik"])
    if basis is not None:
        row["price_history_basis"] = {"known": True, "pending_splits": _pending_splits(basis)}
    elif (previous or {}).get("price_history_warning"):
        row["price_history_basis"] = {"known": False, "pending_splits": []}
    else:
        row["price_history_basis"] = {"known": True, "pending_splits": []}


def export(conn, with_prices: bool = True, progress=_print_progress,
           *, quote_only: bool = False) -> None:
    """Write the whole universe as one JSON file — the UI fetches it once.
    Snapshots below the current engine are recomputed first, so a refresh never
    ships stale arithmetic — recomputation is automatic, not a separate button.

    ``quote_only`` is the hourly path: one small intraday request per ticker and
    the already-validated local weekly histories. A full export still refreshes
    those histories and current index membership lists.
    """
    stale = store.needs_recompute(conn, eligible_only=True)
    if stale:
        derive(conn, progress=progress)
    rows = store.dashboard_rows(conn)
    previous_rows = _previous_dashboard_rows()
    quote_updated = 0
    quote_failed = 0
    if with_prices:
        prices = YahooPriceProvider()
        priceable = [r for r in rows
                     if r.get("ticker") and r.get("listed") in PRICEABLE_LISTINGS]
        label = "quotes" if quote_only else "prices and history"
        progress(f"fetching {label} for {len(priceable)} verified tickers", 0,
                 len(priceable))
        done = 0
        # Calls are independent. Hourly refreshes ask only for the one-day chart;
        # full exports also replace the five-year weekly history.
        try:
            with _cancellable(ThreadPoolExecutor(max_workers=12)) as pool:
                fetch = prices.quote if quote_only else prices.history

                def fetch_row(row):
                    currency = _quote_currency(row)
                    # Preserve compatibility with simple one-argument providers
                    # used in tests and local substitutions for ordinary USD rows.
                    return (fetch(row["ticker"]) if currency == "USD"
                            else fetch(row["ticker"], expected_currency=currency))

                futures = {pool.submit(fetch_row, r): r for r in priceable}
                for fut in as_completed(futures):
                    row = futures[fut]
                    try:
                        result = fut.result()
                    except Exception:
                        result = None
                    quote = result if quote_only else (result.quote if result else None)
                    if quote is not None:
                        _set_quote(row, quote)
                        quote_updated += 1
                        if not quote_only:
                            row["_history"] = result
                    else:
                        quote_failed += 1
                        retained = quote_only and _retain_previous_quote(
                            row, previous_rows.get(row["cik"])
                        )
                        if quote_only:
                            row["quote_refresh_warning"] = {
                                "kind": "QUOTE_REFRESH_FAILED",
                                "note": (
                                    "the hourly provider request failed; the previous dated quote "
                                    "remains in use" if retained else
                                    "the hourly provider request failed and no previous quote is available"
                                ),
                            }
                    done += 1
                    if done % 25 == 0 or done == len(futures):
                        progress(f"fetching {label}", done, len(futures))

                reporting_currencies = sorted({
                    _reporting_currency(row) for row in priceable
                    if _reporting_currency(row) != "USD"
                })
                fx_futures = {
                    pool.submit(prices.exchange_rate_history, "USD", currency): currency
                    for currency in reporting_currencies
                }
                fx_records = {}
                for future in as_completed(fx_futures):
                    currency = fx_futures[future]
                    try:
                        history = future.result()
                    except Exception:
                        history = None
                    if history is not None:
                        store.set_fx_history(conn, "USD", currency, history)
                        fx_records[currency] = {
                            "base": "USD", "counter": currency,
                            "rate": float(history.quote.price),
                            "asof": history.quote.asof.isoformat(),
                            "source": history.quote.source,
                            "closes": list(history.closes),
                        }
                    else:
                        cached = _usable_cached_fx(store.fx_history(conn, "USD", currency))
                        if cached is not None:
                            fx_records[currency] = cached
                for row in rows:
                    if _reporting_currency(row) != "USD":
                        _attach_fx(row, fx_records.get(_reporting_currency(row)))
        finally:
            prices.close()
        # the series is written once per company, so a later `derive` can rebuild
        # the statistics without asking the provider for five more years of data
        closes_by_cik = {}
        for row in rows:
            history = row.pop("_history", None)
            closes = None
            if history is not None:
                closes = _refresh_price_history(
                    conn, row, history, previous_rows.get(row["cik"]))
            elif quote_only:
                prior = previous_rows.get(row["cik"], {})
                if prior.get("price_history_warning"):
                    row["price_history_warning"] = prior["price_history_warning"]
            apply_price(row, row.get("price"))
            closes_by_cik[row["cik"]] = [] if row.get("listed") not in PRICEABLE_LISTINGS else (
                closes or store.price_history(conn, row["cik"])
            )
            _attach_price_basis(conn, row, closes_by_cik[row["cik"]],
                                previous_rows.get(row["cik"]))
            row["price_stats"] = _price_stats_row(row, closes_by_cik[row["cik"]])
        conn.commit()
    else:
        closes_by_cik = {
            r["cik"]: (store.price_history(conn, r["cik"])
                       if r.get("listed") in PRICEABLE_LISTINGS else [])
            for r in rows
        }
        for row in rows:
            _attach_price_basis(conn, row, closes_by_cik[row["cik"]],
                                previous_rows.get(row["cik"]))
            row["price_stats"] = _price_stats_row(row, closes_by_cik[row["cik"]])
    DASHBOARD_JSON.parent.mkdir(parents=True, exist_ok=True)
    if with_prices and not quote_only:  # full refresh owns the changing index lists
        _mark_memberships(rows, progress)
    elif quote_only:  # hourly prices must not erase memberships during a list outage
        for row in rows:
            prior = previous_rows.get(row["cik"], {})
            if prior.get("index_memberships"):
                row["index_memberships"] = prior["index_memberships"]
    for row in rows:
        row.update(profiles.enrich(row))
    for row in rows:
        reporting = _reporting_currency(row)
        fx_record = (store.fx_history(conn, "USD", reporting)
                     if reporting != "USD" else None)
        _price_the_ratio_history(
            row, closes_by_cik.get(row["cik"]) or [],
            (fx_record or {}).get("closes") or [])
    for row in rows:
        ship_row(row)
    refreshed_at = store._now()
    payload = {"generated": refreshed_at, "engine_version": store.ENGINE_VERSION, "rows": rows}
    # Readers see either the complete old payload or the complete new one, never
    # a partially-written 35 MB JSON document during an hourly replacement.
    # A unique name, so a concurrent export cannot write into this one's file.
    handle, temporary = tempfile.mkstemp(
        dir=DASHBOARD_JSON.parent, prefix=f"{DASHBOARD_JSON.stem}.", suffix=".json.tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as out:
            out.write(json.dumps(payload, separators=(",", ":")))
        os.replace(temporary, DASHBOARD_JSON)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    store.set_state(conn, "last_export", refreshed_at)
    if with_prices:
        store.set_state(conn, "last_quote_refresh", refreshed_at)
        store.set_state(conn, "last_quote_refresh_updated", str(quote_updated))
        store.set_state(conn, "last_quote_refresh_failed", str(quote_failed))
    conn.commit()
    suffix = (f"; {quote_updated} quotes updated, {quote_failed} retained/missing"
              if quote_only else "")
    progress(f"wrote dashboard.json — {DASHBOARD_JSON.stat().st_size / 1e6:.2f} MB, "
             f"{len(rows)} companies{suffix}", len(rows), len(rows))


def quotes(conn, progress=_print_progress) -> None:
    """Refresh all eligible universe quotes using stored price histories."""
    export(conn, with_prices=True, progress=progress, quote_only=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["bootstrap", "bulk", "metadata", "daily",
                                        "derive", "export", "quotes", "listing-age", "insiders",
                                        "cover", "dera", "ifrs-import", "edinet-import", "edinet-rebuild",
                                        "status"])
    ap.add_argument("--limit", type=int)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--no-prices", action="store_true")
    ap.add_argument("--all-snapshots", action="store_true",
                    help="with derive, include cached filers that cannot enter the dashboard")
    ap.add_argument("--from", dest="start", help="first quarter for dera, e.g. 2021q1")
    ap.add_argument("--path", help="directory containing IFRS statement workbooks")
    ap.add_argument("--to", dest="end", help="last EDINET filing date (YYYY-MM-DD)")
    ap.add_argument("--edinet-code", help="one Japanese four-character security code")
    ap.add_argument("--workers", type=int, default=4,
                    help="with edinet-rebuild, processes deriving companies at once")
    ap.add_argument("--ticker", default=ifrs_workbook.DEFAULT_TICKER)
    ap.add_argument("--entity-id", default=ifrs_workbook.DEFAULT_ENTITY_ID)
    args = ap.parse_args(argv)
    conn = store.connect()
    if args.command == "bootstrap":
        bootstrap(conn, args.limit)
    elif args.command == "bulk":
        bulk(conn, args.limit)
    elif args.command == "metadata":
        metadata(conn)
    elif args.command == "daily":
        daily(conn, args.days)
    elif args.command == "derive":
        derive(conn, all_snapshots=args.all_snapshots)
    elif args.command == "listing-age":
        listing_age(conn)
    elif args.command == "insiders":
        insiders(conn)
    elif args.command == "cover":
        cover_pages(conn)
    elif args.command == "dera":
        dera_sync(conn, args.start)
    elif args.command == "ifrs-import":
        if not args.path:
            ap.error("ifrs-import requires --path")
        import_ifrs_workbooks(
            conn, args.path, ticker=args.ticker, entity_id=args.entity_id)
    elif args.command == "edinet-import":
        if not args.start:
            ap.error("edinet-import requires --from YYYY-MM-DD")
        client = EdinetClient(os.environ.get("EDINET_API_KEY")
                              or getpass.getpass("EDINET API key: "))
        import_edinet(conn, date.fromisoformat(args.start),
                      date.fromisoformat(args.end or args.start), limit=args.limit,
                      only_code=args.edinet_code, client=client)
    elif args.command == "edinet-rebuild":
        if not (args.start and args.end):
            ap.error("edinet-rebuild requires --from and --to YYYY-MM-DD")
        rebuild_edinet(conn, date.fromisoformat(args.start), date.fromisoformat(args.end),
                       client=EdinetClient(), only_code=args.edinet_code,
                       workers=args.workers)
    elif args.command == "export":
        export(conn, not args.no_prices)
    elif args.command == "quotes":
        quotes(conn)
    else:
        print(json.dumps(store.stats(conn), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
