"""Populate and refresh the local store.

    python -m screener.sync bootstrap [--limit N]   from the cache already on disk
    python -m screener.sync bulk                    download SEC's 1.4GB companyfacts.zip
    python -m screener.sync daily                   catch up via the daily index
    python -m screener.sync derive                  recompute dashboard-eligible snapshots
    python -m screener.sync derive --all-snapshots  recompute every cached snapshot
    python -m screener.sync cover                   what each filing's cover says the ticker is
    python -m screener.sync inline --cik CIK        retain direct annual structured statements
    python -m screener.sync export                  write dashboard.json
    python -m screener.sync quotes                  refresh every dashboard quote
    python -m screener.sync dera --from 2021q1      dimensioned + extension facts
    python -m screener.sync filing-shares           class share counts from filings the datasets lack
    python -m screener.sync status

Raw facts are never re-derived from the network when the engine changes — only
when the company actually files something new. A new filing can restate years we
already hold, so the trigger is "has it filed since we fetched", never "do we
have the latest period".
"""
from __future__ import annotations

import argparse
import getpass
import hashlib
import io
import json
import math
import os
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from itertools import islice
from concurrent.futures import (FIRST_COMPLETED, Executor, ProcessPoolExecutor,
                                ThreadPoolExecutor, as_completed, wait)
from contextlib import contextmanager
from dataclasses import dataclass, asdict, replace
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from math import isfinite
from pathlib import Path
from statistics import median

import httpx

from . import evidence, pricestats, profiles, sectors, store
from . import normalize
from .balance import (STALE_FOR_PRICING_DAYS, oldest_end, settled_debt,
                      tangible_book_inputs, tangible_book_refusal)
from .models import FinancialSnapshot
from .normalize import PendingFilingFactsError, UnsupportedFilerError, build_snapshot
from .sources import cover, dera, filing_shares, indexes, ifrs_workbook, inline_xbrl, jpx
from .sources import insiders as insider_data
from .sources import edinet
from .sources.edinet import EdinetClient, EdinetError, directors as edinet_directors
from .sources.edinet_mapper import (
    ADAPTER_KIND as EDINET_ADAPTER, build_edinet_companyfacts,
    merge_companyfacts as _merge_edinet_facts,
    rebuild_companyfacts as rebuild_edinet_companyfacts,
)
from .sources.edgar import EdgarClient, EdgarError, NoXbrlDataError
from .payload import PayloadRows
from .sources.prices import YahooPriceProvider
from .workers import worker_count

BULK_FACTS_URL = "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip"
BULK_SUBMISSIONS_URL = "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip"
DAILY_INDEX_URL = "https://www.sec.gov/Archives/edgar/daily-index/{year}/QTR{qtr}/form.{ymd}.idx"
DAILY_LISTING_URL = "https://www.sec.gov/Archives/edgar/daily-index/{year}/QTR{qtr}/index.json"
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
    if statement_anchor is not None and statement_anchor.primary_input is not None:
        return statement_anchor.primary_input.mapping.target_origin.namespace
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
    try:
        cached_facts = rebuild_edinet_companyfacts(
            json.loads(fp.read_text()),
            lambda document: (cache / "edinet" / f"{document}.zip").read_bytes(),
            parsed_cache=cache / "edinet-parsed",
        )
    except EdinetError as exc:
        # one unreadable retained archive is that filer's problem, never the run's
        return cik, ("error", {"error": repr(exc)[:200]})
    facts, supplement_state = inline_xbrl.load_retained_supplement(
        cache, cik, cached_facts,
    )
    bundle = evidence.EvidenceBundle(
        cik=cik,
        ticker=ticker,
        facts=facts,
        dimensioned=filing_shares.with_filing_shares(dera.load_sidecar(cache, cik), cache, cik),
        receipt=receipt,
        supplement_state=supplement_state,
    )
    return cik, _derive_evidence(
        bundle, assume_absent_zero=assume_absent_zero)


def _source(fact) -> dict | None:
    return _provenance_source(fact.provenance) if fact is not None else None


def _provenance_source(p) -> dict:
    """Compact provenance for the payload: enough to open the exact filing.

    A summed or derived figure carries each component, because its own filing
    metadata belongs to whichever component was newest and describes none of the
    others."""
    def annual_identity(p):
        if not p.components:
            return ((p.annual_accession, p.annual_form, p.annual_filed)
                    if p.annual_accession else None)
        identities = [annual_identity(component) for component in p.components]
        first = identities[0] if identities else None
        return first if first is not None and all(value == first for value in identities) else None

    def one(p) -> dict:
        src = {"tag": p.tag, "form": p.form, "accn": p.accession,
               "end": p.period_end.isoformat() if p.period_end else None,
               "filed": p.filed.isoformat() if p.filed else None}
        if p.period_start:
            src["start"] = p.period_start.isoformat()
        annual = annual_identity(p)
        if annual is not None:
            annual_accession, annual_form, annual_filed = annual
            src.update({
                "annual_accn": annual_accession,
                "annual_form": annual_form,
                "annual_filed": annual_filed.isoformat() if annual_filed else None,
            })
        if p.unit:
            src["unit"] = p.unit
        if p.document:
            src["document"] = p.document
        if p.canonical_tag and p.document:
            src["canonical_tag"] = p.canonical_tag
        if p.native_xml_location is not None:
            src.update(source_file=p.source_file,
                       native_xml_location=asdict(p.native_xml_location),
                       source_entity=p.source_entity,
                       source_entity_scheme=p.source_entity_scheme,
                       source_artifact_sha256=p.source_artifact_sha256)
        if p.equity_class_evidence:
            src["equity_class_evidence"] = [asdict(item) for item in p.equity_class_evidence]
        # A fact read on a share-class axis is not the one that tag holds without a
        # dimension: BCSS files 1,500,000 weighted shares dimension-free and
        # 10,000,000 for the class its ticker names. Provenance that omits the axis
        # points at a filing where the figure is a different number.
        if p.segments:
            src["segments"] = p.segments
        if p.split_divisor is not None:
            src["split_divisor"] = float(p.split_divisor)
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
                kept = [normalize.primary_entry_without_filing(e, filing) for e in entries
                        if (e.get("filed"), e.get("accn", "")) != (filed, accn)]
                if kept:
                    units[unit] = kept
            if units:
                kept_taxonomy[tag] = {**tagdata, "units": units}
        if kept_taxonomy:
            facts[namespace] = kept_taxonomy
    return normalize.preserve_primary_input_context(companyfacts, {**companyfacts, "facts": facts})


@dataclass(frozen=True)
class DeriveResult:
    status: str
    row: dict | None
    snapshot: FinancialSnapshot | None = None
    rq_result: "DeriveResult | None" = None


def _derive(cik: str, ticker: str, facts: dict,
            dimensioned: dict | None = None, receipt: dict | None = None, *,
            assume_absent_zero: bool = False) -> tuple[str, dict | None]:
    result = _derive_result(cik, ticker, facts, dimensioned, receipt,
                            assume_absent_zero=assume_absent_zero)
    return result.status, result.row


def _derive_result(cik: str, ticker: str, facts: dict,
            dimensioned: dict | None = None,
            receipt: dict | None = None, *,
            assume_absent_zero: bool = False) -> DeriveResult:
    """Snapshot flattened for the dashboard."""
    facts = normalize.prepare_primary_inputs(facts)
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
        facts = _without_filing(facts, exc.filing)
        try:
            snap = build_snapshot(
                ticker, cik, facts,
                assume_absent_zero=assume_absent_zero,
                dimensioned=dimensioned, receipt=receipt,
                foreign_identity_filing=exc.filing)
        except UnsupportedFilerError:
            return DeriveResult("pending_facts", {"data_pending": pending})
        except Exception as fallback_exc:
            return DeriveResult("error", {"error": repr(fallback_exc)[:200], "data_pending": pending})
    except UnsupportedFilerError:
        return DeriveResult("foreign", None)
    except Exception as exc:  # a malformed filing must not stop a 4,000-company run
        return DeriveResult("error", {"error": repr(exc)[:200]})
    # A current cross-period balance mismatch can deliberately withhold total
    # assets from the UI. Statement history is independent evidence, so infer its
    # namespace from any surviving core balance fact instead of silently falling
    # back to US-GAAP (which erased BCS's valid IFRS annual ratios).
    source_namespace = _statement_source_namespace(snap)
    if (facts.get("_adapter") or {}).get("statement_basis") == "canonical":
        statement_taxonomy = normalize._with_fiscal_calendar(normalize._with_unreadable_lines(
            facts.get("facts", {}).get("canonical", {})))
        statement_taxonomy.canonical_adapter = True
        statement_taxonomy.jgaap_equity_required = (facts.get("_adapter") or {}).get("accounting_standard") == "JGAAP"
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
    common_equity_facts = {}
    computed_ratios = normalize.annual_ratios(
        statement_taxonomy, snap.annual_net_income,
        snap.annual_revenue, snap.annual_operating_income,
        annual_eps=snap.annual_eps,
        annual_share_counts=snap.annual_share_counts,
        annual_gross_profit=snap.annual_gross_profit,
        round_for_display=False, common_equity_facts=common_equity_facts)
    historical_ratios = normalize._present_annual_ratios(computed_ratios)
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
        # the newest fiscal year the EPS series reaches, a withheld year included,
        # so the table can say that year's EPS is unavailable instead of hiding it
        "latest_fy": max(normalize._series_years(snap.annual_eps), default=None),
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
            **({"per_share_withheld": {str(y): why for y, why in sorted(
                snap.withheld_dividends_per_share.items()) if y in dividend_years}}
               if set(snap.withheld_dividends_per_share) & set(dividend_years) else {}),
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
        **_trailing_fields(snap),
        "annual_operating_income": {str(y): float(f.value)
                                    for y, f in sorted(snap.annual_operating_income.items())},
        "profitability": _profitability(snap, computed_ratios),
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
            ("eps", _source(snap.annual_eps.get(
                max(normalize._series_years(snap.annual_eps), default=None)))),
            # an annualized estimate names the year-to-date fact it scales
            ("ttm_eps", _annualized_source(snap.ttm_eps_inputs)),
            ("ttm_revenue", _trailing_source(snap.ttm_revenue_inputs)),
            *((f"ttm_{name}", _trailing_source(inputs))
              for name, (_, inputs) in snap.trailing_flows.items()),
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
    if snap.common_equity_required:
        row["equity_evidence"] = {
            "current": ({"value": float(snap.common_equity.value), "source": _source(snap.common_equity)}
                        if snap.common_equity is not None else None),
            "parent": ({"value": float(snap.parent_equity.value), "source": _source(snap.parent_equity)}
                       if snap.parent_equity is not None else None),
            "annual": {str(year): {"value": float(fact.value), "source": _source(fact)}
                       for year, fact in sorted(common_equity_facts.items())},
            "unavailable": snap.common_equity_unavailable,
        }
    if annual_sources := _annual_sources_row(snap, row):
        row["annual_sources"] = annual_sources
    if getattr(snap, "prior_accounting_history", ()):
        row["prior_accounting_history"] = _prior_accounting_history_row(snap)
    return DeriveResult("pending_facts" if pending is not None else "ok", row, snap)


def _annual_sources_row(snap, row) -> dict:
    """The selected Fact behind each emitted annual value, not the latest filing."""
    result = {}
    for field, series in (
        ("annual_eps", snap.annual_eps),
        ("annual_net_income", snap.annual_net_income),
        ("annual_weighted_shares", snap.annual_share_counts),
        ("annual_revenue", snap.annual_revenue),
        ("annual_gross_profit", snap.annual_gross_profit),
        ("annual_operating_income", snap.annual_operating_income),
    ):
        sources = {}
        for year, fact in sorted(series.items()):
            if str(year) not in row.get(field, {}):
                continue
            source = _duration_source(fact)
            source.setdefault("concept", fact.provenance.concept)
            if reason := fact.exact_unassessed_reason:
                source["operation_unassessed_reason"] = reason
            sources[str(year)] = source
        if sources:
            result[field] = sources
    return result


def _prior_accounting_history_row(snap) -> list[dict]:
    """Supplementary history uses the same compact source contract as current facts."""
    return [{
        **{key: group[key] for key in ("basis", "current_basis", "currency", "share_basis")},
        **({"unavailable_reason": group["unavailable_reason"]} if group.get("unavailable_reason") else {}),
        "series": {metric: {
            str(year): {"value": float(fact.value), "source": _source(fact)}
            for year, fact in sorted(series.items())
        } for metric, series in group["series"].items()},
    } for group in snap.prior_accounting_history]


def _derive_evidence(bundle: evidence.EvidenceBundle, *,
                     assume_absent_zero: bool = False) -> tuple[str, dict | None]:
    result = _derive_evidence_result(bundle, assume_absent_zero=assume_absent_zero)
    return result.status, result.row


def _derive_evidence_result(bundle: evidence.EvidenceBundle, *,
                            assume_absent_zero: bool = False) -> DeriveResult:
    """The sole production entry point from assembled evidence to a snapshot.

    Stored dashboard rows remain filing-strict.  They also carry a compact,
    separately labelled all-missing-as-zero calculation for the Return Quality
    discovery column, matching the detail panel's default assumption mode
    without letting those assumptions into the strict figures.
    """
    facts = normalize.prepare_primary_inputs(bundle.facts, getattr(bundle, "primary_inputs", ()))
    result = _derive_result(
        bundle.cik, bundle.ticker, facts,
        dimensioned=bundle.dimensioned, receipt=bundle.receipt,
        assume_absent_zero=assume_absent_zero,
    )
    status, row = result.status, result.row
    if assume_absent_zero or row is None or status not in {"ok", "pending_facts"}:
        return result

    assumed = _derive_result(
        bundle.cik, bundle.ticker, facts,
        dimensioned=bundle.dimensioned, receipt=bundle.receipt,
        assume_absent_zero=True,
    )
    assumed_status, assumed_row = assumed.status, assumed.row
    if assumed_row is not None and assumed_status in {"ok", "pending_facts"}:
        row["return_quality_assumption"] = _return_quality_assumption(assumed_row)
    else:
        row["return_quality_assumption"] = {
            "status": "UNAVAILABLE",
            "applied": [],
            "note": "The zero-assumption Return Quality calculation was unavailable.",
        }
    return DeriveResult(status, row, result.snapshot, assumed)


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
        for key in ("bvps", "tbvps", "sps"):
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
        "book_value": float(equity) if equity is not None else None,
        "average_common_equity": average_equity,
        "net_tangible_assets": float(tangible) if tangible is not None else None,
        # the direction matters more than the level: Graham's warning is a margin
        # that erodes while the earnings still look adequate
        "by_year": series,
    }


def _common_equity(snap):
    """What the common shareholders own — the same deductions every per-share figure
    on this page makes: preferred, the minority's share, and mezzanine."""
    return FinancialSnapshot.common_equity_value(snap)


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


def _annualized_source(inputs) -> dict | None:
    if len(inputs) == 1 and normalize.annualized_basis(inputs[0]):
        return _source(inputs[0])
    return None


def _trailing_source(inputs) -> dict | None:
    """Where a trailing figure comes from: the year-to-date fact an estimate
    scales, the audited year standing alone, or that year plus the current year
    to date less the prior year's same months."""
    if len(inputs) == 1:
        return _source(inputs[0])
    if len(inputs) != 3:
        return None
    year, current, prior = (fact.provenance for fact in inputs)
    return _provenance_source(replace(
        current,
        concept="Trailing twelve months (fiscal year + year to date - prior year to date)",
        tag=f"{year.tag} + {current.tag} - {prior.tag}",
        period_start=prior.period_end + timedelta(days=1) if prior.period_end else None,
        components=(year, current, prior)))


def _trailing_window(inputs) -> tuple[str, date]:
    return _trailing_basis(inputs, dated=True), normalize._newest_period_end(inputs)


def _trailing_fields(snap) -> dict:
    """Trailing flows and margins for display, each with the period it covers.

    A margin is shown only when its numerator covers the same window as revenue;
    a cash flow figure is free cash flow only when capital expenditure covers the
    operating cash flow's window. Missing stays missing."""
    flows = snap.trailing_flows
    out: dict = {}
    if snap.ttm_revenue is not None:
        out["ttm_revenue_basis"] = _trailing_basis(snap.ttm_revenue_inputs, dated=True)
    for name in ("net_income", "operating_income"):
        if name in flows:
            value, inputs = flows[name]
            out[f"ttm_{name}"] = float(value)
            out[f"ttm_{name}_basis"] = _trailing_basis(inputs, dated=True)
    fcf = fcf_inputs = None
    if "operating_cash_flow" in flows:
        ocf, ocf_inputs = flows["operating_cash_flow"]
        out["ttm_operating_cash_flow"] = float(ocf)
        out["ttm_cash_flow_basis"] = _trailing_basis(ocf_inputs, dated=True)
        if "capital_expenditure" in flows:
            capex, capex_inputs = flows["capital_expenditure"]
            if _trailing_window(capex_inputs) == _trailing_window(ocf_inputs):
                out["ttm_capital_expenditure"] = float(capex)
                fcf, fcf_inputs = ocf - capex, ocf_inputs
                out["ttm_free_cash_flow"] = float(fcf)
    revenue = snap.ttm_revenue
    if revenue is not None and revenue >= _MARGIN_FLOOR:
        window = _trailing_window(snap.ttm_revenue_inputs)
        for key, value, inputs in (
                ("ttm_net_margin", *flows.get("net_income", (None, ()))),
                ("ttm_operating_margin", *flows.get("operating_income", (None, ()))),
                ("ttm_fcf_margin", fcf, fcf_inputs)):
            if value is not None and _trailing_window(inputs) == window:
                out[key] = round(float(value / revenue * 100), 4)
    return out


def _ttm_basis(snap) -> str:
    """The period behind the trailing EPS, named."""
    return _trailing_basis(snap.ttm_eps_inputs)


def _trailing_basis(inputs, *, dated: bool = False) -> str:
    """The period behind a trailing figure, named. One annual fact standing alone
    is the audited year, not a trailing twelve months. `dated` names the end of a
    rolled-forward window too, so figures on different windows read differently."""
    if len(inputs) == 1 and (estimate := normalize.annualized_basis(inputs[0])):
        return estimate
    if len(inputs) == 1:
        p = inputs[0].provenance
        if p.period_start and p.period_end and (p.period_end - p.period_start).days > 300:
            return f"fiscal year to {p.period_end.isoformat()}"
    end = normalize._newest_period_end(inputs)
    return f"12 months to {end.isoformat()}" if dated and inputs else "latest 12 months"


def _asset_quality(snap, gaap: dict) -> tuple[dict, dict]:
    """Current asset-protection diagnostics with exact balance-sheet evidence.

    A liquidation haircut is an investor assumption, not a filed fact, so none
    is applied; these figures keep the reported book factual and expose what
    can weaken it.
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
        "receivables": float(receivables.value) if receivables is not None else None,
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
    return {key: value for key, value in values.items()
            if value is not None or (key == "common_equity"
                and (getattr(snap, "common_equity_required", False)
                     or not FinancialSnapshot.current_senior_claims_available(snap)))}, sources


def _fcf_reconciliation(snap, oe) -> dict:
    """Finkle's three FCF equations, independently assembled where evidence permits.

    Methods two and three are algebraic rearrangements. Method one comes from the
    cash-flow statement, so agreement with it is the useful cross-statement check.
    A mismatch is disclosed; no value is adjusted to make the equations agree.
    """
    year = oe.fiscal_year
    anchor = oe.all_capex_floor or oe.free_cash_flow or oe.maintenance_estimate
    target = anchor.provenance if anchor is not None else None

    def aligned(fact):
        return (fact if fact is not None and target is not None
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


# Bridge points ship as [value, tag, form, accn, end, unit, document, context];
# context holds the rest of the exact source (filed, start, ...), not these again.
_BRIDGE_PREFIX = ("tag", "form", "accn", "end", "unit", "document")


def _compact_owner_earnings(oe: dict) -> None:
    """Drop what no reader uses and what the payload already says once."""
    oe.pop("capital_including_cash_evidence", None)
    oe.pop("caveats", None)
    for cell in (oe.get("annual_per_share") or {}).values():
        if not isinstance(cell, dict):
            continue
        # Duplicates of all_capex_floor and maintenance_estimate under other names.
        for key in ("earnings_after_total_capex", "earnings_after_total_capex_per_share",
                    "reported_earnings_assumption", "reported_earnings_assumption_per_share"):
            cell.pop(key, None)
        for point in (cell.get("cash_flow_bridge") or {}).values():
            if isinstance(point, list) and len(point) == 8 and isinstance(point[7], dict):
                context = {key: value for key, value in point[7].items()
                           if key not in _BRIDGE_PREFIX}
                # The concept is only news when it is not the tag's own name.
                if context.get("concept") == str(point[1] or "").rpartition(":")[2]:
                    del context["concept"]
                point[7] = context


def bridge_point_source(point: list) -> dict:
    """The full source of a shipped cash-bridge point."""
    source = {key: value for key, value in zip(_BRIDGE_PREFIX, point[1:7])
              if value is not None or key in ("tag", "form", "accn", "end")}
    if len(point) > 7 and isinstance(point[7], dict):
        source.update(point[7])
        source.setdefault("concept", str(point[1] or "").rpartition(":")[2])
    return source


def _drop_repeated_class_witnesses(source, *, keep: bool = True) -> None:
    """A component repeats its parent's issuer-class witness; keep the parent's.

    Only a common-equity figure needs the witness; parent equity drops it."""
    if not isinstance(source, dict):
        return
    if not keep:
        source.pop("equity_class_evidence", None)
    for part in source.get("components") or ():
        if isinstance(part, dict) and (
                not keep or part.get("equity_class_evidence") == source.get("equity_class_evidence")):
            part.pop("equity_class_evidence", None)


# What dashboard.json carries: the fields the browser reads...
_DISPLAYED_FIELDS = frozenset({
    "cik", "ticker", "name", "sector", "industry", "exchange", "incorporation",
    "graham_profile", "index_memberships", "listed",
    "price", "price_asof", "price_session", "market_state", "market_state_asof",
    "market_timezone", "price_source", "quote_refresh_warning",
    "price_history_warning", "data_pending",
    "currency", "quote_currency", "reporting_currency", "price_reporting_currency", "fx",
    "shares", "ttm_eps", "ttm_basis", "ttm_revenue", "bvps", "ncavps", "tbvps",
    "ttm_revenue_basis", "ttm_net_income", "ttm_net_income_basis",
    "ttm_operating_income", "ttm_operating_income_basis", "ttm_operating_cash_flow",
    "ttm_capital_expenditure", "ttm_free_cash_flow", "ttm_cash_flow_basis",
    "ttm_net_margin", "ttm_operating_margin", "ttm_fcf_margin",
    "pe", "ptbv", "annual_eps", "latest_fy", "annual_revenue", "annual_weighted_shares",
    "current_assets", "current_liabilities", "long_term_debt", "short_term_debt",
    "debt", "operating_lease_liability", "lease_adjusted_debt", "debt_to_equity",
    "equity_awards", "awards_basis", "balance_sheet_date",
    "dividend_yield", "dividend_yield_year", "annual_dividends_per_share",
    "annual_dividends_paid", "price_stats", "prose_gaps",
    "profitability", "operating_returns", "operating_returns_estimate",
    "return_quality_assumption", "owner_earnings", "annual_ratios",
    "management_holdings", "valuation_fx", "data_availability",
    "equity_evidence", "prior_accounting_history",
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
    if isinstance(row.get("owner_earnings"), dict):
        _compact_owner_earnings(row["owner_earnings"])
    equity = row.get("equity_evidence")
    if isinstance(equity, dict):
        for name, item in (("current", equity.get("current")), ("parent", equity.get("parent")),
                           *(("annual", item) for item in (equity.get("annual") or {}).values())):
            if isinstance(item, dict):
                _drop_repeated_class_witnesses(item.get("source"), keep=name != "parent")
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
            "sources": [_provenance_source(source)
                        for source in fact.provenance.components],
        }
    # Keep the latest eleven fiscal-year slots in the payload. The panel displays
    # ten; the oldest is calculation support for the three-year averaged start
    # of its ten-slot CAGR. Sparse evidence stays sparse instead of reaching
    # farther into the past to fill the quota.
    years = [year for year in sorted(oe.annual)
             if oe.fiscal_year - 10 <= year <= oe.fiscal_year]
    floor_sources = (oe.all_capex_floor.provenance.components
                     if oe.all_capex_floor is not None else ())
    owner_sources = {}
    for name, provenance in zip(
        ("reported_earnings", "depreciation_and_amortisation", "total_capex"),
        floor_sources,
    ):
        owner_sources[name] = _provenance_source(provenance)
    if not floor_sources and (current := oe.annual.get(oe.fiscal_year)) is not None:
        for name, fact in (("reported_earnings", current.reported_earnings),
                           ("depreciation_and_amortisation", current.depreciation_and_amortisation),
                           ("total_capex", current.total_capital_expenditure)):
            if fact is not None:
                owner_sources[name] = _provenance_source(fact.provenance)
    if oe.free_cash_flow is not None and oe.free_cash_flow.provenance.components:
        provenance = oe.free_cash_flow.provenance.components[0]
        owner_sources["operating_cash_flow"] = _provenance_source(provenance)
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
                                   else _provenance_source(fact.provenance))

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
            source = _provenance_source(fact.provenance)
            source.setdefault("concept", fact.provenance.concept)
            # Preserve the compact prefix for older consumers; the complete source
            # also identifies duration contexts and mapped cash-outflow concepts.
            point = [float(value), source.get("tag"), source.get("form"),
                     source.get("accn"), source.get("end"),
                     source.get("unit"), source.get("document"), source]
            return point

        anchor = (item.maintenance_estimate or item.free_cash_flow
                  or item.reported_earnings or item.depreciation_and_amortisation
                  or item.total_capital_expenditure)
        cell = {
            # Compatibility names are retained while the clearer display names
            # keep consumers from treating either proxy as definitive owner earnings.
            "all_capex_floor": fact_value(item.all_capex_floor),
            "maintenance_estimate": fact_value(item.maintenance_estimate),
            "earnings_after_total_capex": fact_value(item.all_capex_floor),
            "reported_earnings_assumption": fact_value(item.maintenance_estimate),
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
            "end": (anchor.provenance.period_end.isoformat()
                    if anchor is not None and anchor.provenance.period_end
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
        "all_capex_floor": fact_value(oe.all_capex_floor),
        "maintenance_estimate": fact_value(oe.maintenance_estimate),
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
    if not FinancialSnapshot.current_senior_claims_available(snap):
        return None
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
    need = (snap.shares_outstanding,)
    if any(f is None for f in need) or snap.shares_outstanding.value <= 0:
        return None
    book = _common_equity(snap)
    return float(book / snap.shares_outstanding.value) if book is not None else None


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


def _weighted_share_proxy(data: dict | None) -> bool:
    concept = (((data or {}).get("sources") or {}).get("shares") or {}).get("concept") or ""
    return "weighted-average proxy" in concept


def _retain_filing_shares(edgar: EdgarClient, cik: str) -> bool:
    """Retain the newest periodic filing's class counts when SEC's dimensioned
    dataset does not cover that filing yet. True when the evidence changed."""
    filing = filing_shares.newest_periodic_filing(edgar.submissions(cik))
    if filing is None:
        return False
    sidecar = dera.load_sidecar(edgar.cache_dir, cik) or {}
    covered = {e.get("accn") for taxo in (sidecar.get("facts") or {}).values()
               for body in taxo.values() for entries in (body.get("units") or {}).values()
               for e in entries}
    if filing["accession"] in covered:
        return False
    return filing_shares.retain(edgar, cik, filing)


def filing_shares_sync(conn, progress=_print_progress) -> None:
    """Class share counts for every snapshot still on the weighted-average proxy,
    from its newest periodic filing. Changed evidence marks the snapshot dirty."""
    edgar = EdgarClient()
    ciks = [row["cik"] for row in conn.execute(
        "SELECT s.cik, s.data FROM snapshot s JOIN company c USING (cik) "
        "WHERE c.ticker IS NOT NULL AND s.data IS NOT NULL")
            if _weighted_share_proxy(json.loads(row["data"]))]
    progress(f"{len(ciks)} companies on the weighted-average share proxy", 0, len(ciks))
    changed = 0
    for i, cik in enumerate(ciks, 1):
        try:
            if _retain_filing_shares(edgar, cik):
                changed += 1
                store.mark_snapshot_dirty(conn, cik, "filing class share counts retained")
                conn.commit()
        except (EdgarError, ET.ParseError, ValueError) as exc:
            progress(f"{cik}: {exc!r}"[:160])
        if i % 50 == 0:
            progress(f"{changed} changed", i, len(ciks))
    progress(f"done: {changed} companies with new class counts", len(ciks), len(ciks))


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


def _retain_source_bytes(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(raw)
        os.replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)


_DIRECT_ANNUAL_FORMS = frozenset({"20-F", "20-F/A", "40-F", "40-F/A"})


def _latest_direct_annual(submissions: dict) -> dict:
    recent = (submissions.get("filings") or {}).get("recent") or {}
    accessions = recent.get("accessionNumber") or []

    def at(field: str, position: int, default=None):
        values = recent.get(field) or []
        return values[position] if position < len(values) else default

    candidates = []
    for position, accession in enumerate(accessions):
        form = at("form", position, "")
        if form not in _DIRECT_ANNUAL_FORMS:
            continue
        candidates.append({
            "accession": accession,
            "form": form,
            "filed": at("filingDate", position, ""),
            "report_date": at("reportDate", position, ""),
            "document": at("primaryDocument", position, ""),
        })
    if not candidates:
        raise ValueError("no current direct 20-F/40-F filing")
    selected = max(candidates, key=lambda row: (row["filed"], row["accession"]))
    if not all(selected.values()):
        raise ValueError("current annual SEC metadata is incomplete")
    return selected


def _one_index_document(names: set[str], suffix: str, label: str) -> str:
    matches = sorted(name for name in names if name.casefold().endswith(suffix.casefold()))
    if len(matches) != 1:
        raise ValueError(f"current annual has {len(matches)} {label} files")
    return matches[0]


def _safe_archive_document(document: str) -> str:
    # The manifest reader applies the same allowlist. Reject before a path is built.
    return inline_xbrl.safe_document_name(document)


def _inline_documents(index: dict, primary_document: str) -> dict[str, str]:
    items = ((index.get("directory") or {}).get("item") or [])
    names = {
        _safe_archive_document(str(item.get("name") or ""))
        for item in items if item.get("name")
    }
    primary_document = _safe_archive_document(primary_document)
    if primary_document not in names:
        raise ValueError("SEC filing primary document is absent from its index")
    try:
        instance = _one_index_document(names, "_htm.xml", "extracted instance")
    except ValueError as exc:
        raise inline_xbrl.UnsupportedInlineXbrlRelationship(
            "incorporated_filing_relationship"
        ) from exc
    summary = "FilingSummary.xml"
    if summary not in names:
        raise ValueError("SEC filing FilingSummary.xml is absent from its index")
    schema = _one_index_document(names, ".xsd", "issuer schema")
    presentations = sorted(name for name in names if name.casefold().endswith("_pre.xml"))
    if len(presentations) > 1:
        raise ValueError("current annual has ambiguous presentation linkbases")
    return {
        "primary_document": primary_document,
        "instance": instance,
        "filing_summary": summary,
        "schema": schema,
        # Some SEC-generated filings have no separate presentation linkbase. The
        # parser accepts the verified schema as an empty-role document in that case.
        "presentation": presentations[0] if presentations else schema,
    }


def _archive_base(cik: str, accession: str) -> str:
    if not cik.isdigit() or not accession.replace("-", "").isdigit():
        raise ValueError("invalid SEC filing identity")
    return (
        "https://www.sec.gov/Archives/edgar/data/"
        f"{int(cik)}/{accession.replace('-', '')}/"
    )


def _retained_record(document: str, url: str, raw: bytes) -> dict:
    return {
        "document": document,
        "url": url,
        "sha256": hashlib.sha256(raw).hexdigest(),
        "size": len(raw),
    }


def _verified_previous_bytes(path: Path, record: dict | None) -> bytes | None:
    if not record or not path.exists():
        return None
    try:
        raw = path.read_bytes()
    except OSError:
        return None
    if (record.get("size") == len(raw)
            and record.get("sha256") == hashlib.sha256(raw).hexdigest()):
        return raw
    return None


def _filing_metadata(submissions: dict, accession: str) -> dict:
    recent = (submissions.get("filings") or {}).get("recent") or {}
    accessions = recent.get("accessionNumber") or []
    positions = [position for position, value in enumerate(accessions) if value == accession]
    if len(positions) != 1:
        raise ValueError("incorporated SEC accession is absent or ambiguous in submissions")
    position = positions[0]

    def at(field: str, default=""):
        values = recent.get(field) or []
        return values[position] if position < len(values) else default

    result = {
        "accession": accession,
        "form": at("form"),
        "filed": at("filingDate"),
        "report_date": at("reportDate"),
        "document": at("primaryDocument"),
    }
    if not all(result[field] for field in ("accession", "form", "filed", "document")):
        raise ValueError("incorporated SEC filing metadata is incomplete")
    return result


def _retained_or_fetched(
    edgar: EdgarClient,
    directory: Path,
    base: str,
    document: str,
    previous_record: dict | None,
) -> bytes:
    path = directory / document
    raw = _verified_previous_bytes(path, previous_record)
    if raw is None:
        raw = edgar._request(base + document).content
        _retain_source_bytes(path, raw)
    return raw


def _verified_inline_manifest(manifest: dict, cache_dir: Path, cik: str) -> dict:
    supplement = inline_xbrl.verify_manifest(manifest, cache_dir, cik)
    annual = manifest["annual"]
    filing, basis = normalize._current_supported_foreign_annual(
        supplement.get("facts") or {}
    )
    if filing != (annual["filed"], annual["accession"]) or basis is None:
        raise ValueError("retained Inline-XBRL statement has no coherent annual balance")
    return supplement


def _retain_inline_annual(edgar: EdgarClient, cik: str) -> tuple[str, str]:
    cik = str(int(cik)).zfill(10) if cik.isdigit() else cik
    if not (len(cik) == 10 and cik.isdigit()):
        raise ValueError("SEC issuer identifier must be a numeric CIK")
    submissions = edgar.submissions(cik)
    annual = _latest_direct_annual(submissions)
    accession = annual["accession"]
    base = _archive_base(cik, accession)
    try:
        previous = inline_xbrl.read_current_manifest(edgar.cache_dir, cik)
    except ValueError:
        previous = None
    if (previous and (previous.get("annual") or {}).get("accession") == accession):
        try:
            _verified_inline_manifest(previous, edgar.cache_dir, cik)
        except ValueError:
            pass
        else:
            return "reused", accession

    previous_files = (
        previous.get("files") or {}
        if previous and (previous.get("annual") or {}).get("accession") == accession
        else {}
    )
    annual_directory = inline_xbrl.accession_directory(edgar.cache_dir, accession)
    annual_index_role = (
        "annual_index" if previous and previous.get("relationship")
        == "incorporated_annual_exhibit" else "index"
    )
    index_raw = _retained_or_fetched(
        edgar, annual_directory, base, "index.json",
        previous_files.get(annual_index_role),
    )
    try:
        index = json.loads(index_raw)
    except ValueError as exc:
        raise ValueError("invalid SEC filing index") from exc
    annual_document = _safe_archive_document(annual["document"])
    annual_primary_raw = _retained_or_fetched(
        edgar, annual_directory, base, annual_document,
        previous_files.get("annual_primary_document")
        or previous_files.get("primary_document"),
    )
    common = {
        "schema": inline_xbrl.MANIFEST_SCHEMA,
        "parser_contract_revision": inline_xbrl.PARSER_CONTRACT_REVISION,
        "cik": cik,
        "entity_name": str(submissions.get("name") or ""),
        "annual": annual,
    }
    direct_error: ValueError | None = None
    manifest = None
    try:
        documents = _inline_documents(index, annual_document)
    except inline_xbrl.UnsupportedInlineXbrlRelationship as exc:
        if str(exc) != "incorporated_filing_relationship":
            raise
        direct_error = exc
    else:
        records = {
            "index": _retained_record("index.json", base + "index.json", index_raw),
        }
        document_payloads = {annual_document: annual_primary_raw}
        for role, document in documents.items():
            raw = document_payloads.get(document)
            if raw is None:
                raw = _retained_or_fetched(
                    edgar, annual_directory, base, document,
                    previous_files.get(role),
                )
                document_payloads[document] = raw
            records[role] = _retained_record(document, base + document, raw)
        manifest = {
            **common,
            "relationship": "direct_annual",
            "source": {
                "accession": accession,
                "form": annual["form"],
                "filed": annual["filed"],
                "document": annual_document,
            },
            "files": records,
        }
        try:
            supplement = _verified_inline_manifest(manifest, edgar.cache_dir, cik)
        except ValueError as exc:
            if str(exc) != "retained Inline-XBRL statement has no coherent annual balance":
                raise
            direct_error = exc

    relationship = None
    if direct_error is not None:
        try:
            relationship = inline_xbrl.incorporated_annual_source(
                annual_primary_raw, cik,
            )
        except inline_xbrl.UnsupportedInlineXbrlRelationship as exc:
            if str(exc) != "missing_incorporation_by_reference":
                raise
            raise direct_error from exc
    if relationship is not None:
        source = _filing_metadata(submissions, relationship["accession"])
        filing_document = _safe_archive_document(source["document"])
        if source["form"].split("/", 1)[0] != "6-K":
            raise ValueError("incorporated SEC source form does not match Form 6-K")
        if source["filed"] > annual["filed"]:
            raise ValueError("incorporated SEC source filing is later than annual wrapper")
        source_base = _archive_base(cik, source["accession"])
        source_directory = inline_xbrl.accession_directory(
            edgar.cache_dir, source["accession"]
        )
        source_index_raw = _retained_or_fetched(
            edgar, source_directory, source_base, "index.json",
            previous_files.get("source_index"),
        )
        try:
            source_index = json.loads(source_index_raw)
        except ValueError as exc:
            raise ValueError("invalid incorporated SEC filing index") from exc
        _inline_documents(source_index, filing_document)
        source_documents = _inline_documents(source_index, relationship["document"])
        source = {
            **source,
            "document": source_documents["primary_document"],
            "filing_document": filing_document,
        }
        records = {
            "annual_index": _retained_record(
                "index.json", base + "index.json", index_raw,
            ),
            "annual_primary_document": _retained_record(
                annual_document, base + annual_document, annual_primary_raw,
            ),
            "source_index": _retained_record(
                "index.json", source_base + "index.json", source_index_raw,
            ),
        }
        source_payloads: dict[str, bytes] = {}
        for role, document in source_documents.items():
            raw = source_payloads.get(document)
            if raw is None:
                raw = _retained_or_fetched(
                    edgar, source_directory, source_base, document,
                    previous_files.get(role),
                )
                source_payloads[document] = raw
            records[role] = _retained_record(document, source_base + document, raw)
        manifest = {
            **common,
            "relationship": "incorporated_annual_exhibit",
            "source": source,
            "relationship_evidence": relationship,
            "files": records,
        }
    assert manifest is not None
    # Parsing all verified retained inputs is the publication gate. A partial or
    # unsupported filing remains only an inactive accession directory.
    if relationship is not None:
        supplement = _verified_inline_manifest(manifest, edgar.cache_dir, cik)
    # A supplement that contradicts a retained Company Facts value would fail
    # every derive of this filer; it stays inactive instead.
    facts_path = edgar.cache_dir / f"companyfacts_{cik}.json"
    if facts_path.exists():
        inline_xbrl.merge_missing_facts(json.loads(facts_path.read_text()), supplement)
    encoded = inline_xbrl.manifest_bytes(manifest)
    manifest_path = inline_xbrl.current_manifest_path(edgar.cache_dir, cik)
    changed = not manifest_path.exists() or manifest_path.read_bytes() != encoded
    if changed:
        _retain_source_bytes(manifest_path, encoded)
    return ("activated" if changed else "reused"), accession


def retain_inline_statements(
    conn,
    ciks: set[str],
    progress=_print_progress,
    *,
    edgar: EdgarClient | None = None,
) -> dict[str, dict]:
    """Retain verified direct annual statements for an explicit bounded CIK set."""
    if not ciks:
        raise ValueError("inline statement acquisition requires an explicit CIK set")
    edgar = edgar or EdgarClient()
    results = {}
    for done, requested in enumerate(sorted(ciks), 1):
        cik = str(int(requested)).zfill(10) if requested.isdigit() else requested
        try:
            state, accession = _retain_inline_annual(edgar, cik)
        except inline_xbrl.UnsupportedInlineXbrlRelationship as exc:
            results[cik] = {"state": "unsupported_relationship", "relationship": str(exc)}
        except Exception as exc:
            results[cik] = {"state": "error", "error": str(exc)}
        else:
            results[cik] = {"state": state, "accession": accession}
            if state == "activated":
                store.mark_snapshot_dirty(
                    conn, cik, f"retained Inline-XBRL statement activated: {accession}"
                )
        progress(f"retaining Inline-XBRL statements: {results[cik]['state']}", done, len(ciks))
    conn.commit()
    return results


_TICKER_CONTINUITY_FORMS = frozenset({
    "6-K", "6-K/A", "8-K", "8-K/A", "8-A12B", "8-A12B/A",
    "F-3", "F-3/A", "S-3", "S-3/A",
})


def _later_ticker_continuity(
    edgar: EdgarClient,
    cik: str,
    ticker: str,
    exchange: str | None,
    annual_filed: str,
    prior_securities: list[dict],
) -> tuple[dict, str, str, Path] | None:
    """Newest retained later SEC filing that explicitly proves one ticker move."""
    prior_securities = [
        security for security in prior_securities
        if security.get("title")
        and cover.is_common_equity_security(security["title"])
        and not cover.is_untraded_underlying(security["title"])
    ]
    if not prior_securities:
        return None
    try:
        submissions = edgar.submissions(cik)
    except Exception:
        return None
    recent = (submissions.get("filings") or {}).get("recent") or {}
    rows = zip(
        recent.get("filingDate") or [],
        recent.get("form") or [],
        recent.get("accessionNumber") or [],
        recent.get("primaryDocument") or [],
    )
    for filed, form, accn, document_name in rows:
        if filed <= annual_filed or form not in _TICKER_CONTINUITY_FORMS:
            continue
        try:
            path = cover.primary_document_cache_path(
                edgar.cache_dir, accn, document_name
            )
        except ValueError:
            continue
        if path.exists():
            try:
                raw = path.read_bytes()
            except OSError:
                continue
        else:
            try:
                url = (
                    "https://www.sec.gov/Archives/edgar/data/"
                    f"{int(cik)}/{accn.replace('-', '')}/{document_name}"
                )
                _retain_source_bytes(path, edgar._request(url).content)
                raw = path.read_bytes()
            except Exception:
                continue
        security = evidence.continuity_security(
            prior_securities,
            raw.decode("utf-8", errors="replace"),
            ticker,
            exchange,
        )
        if security is not None:
            return security, accn, filed, path
    return None


def cover_pages(conn, progress=_print_progress, *, foreign_only: bool = False,
                ciks: set[str] | None = None, reparse: bool = False) -> None:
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
    if reparse and ciks is None:
        raise ValueError("cover reparse requires an explicit CIK set")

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
        """SELECT c.cik, c.ticker, c.name, c.exchange
           FROM snapshot s JOIN company c USING (cik)
             LEFT JOIN pending_filing p USING (cik)
           WHERE (s.status IN ('foreign', 'pending_facts') OR p.cik IS NOT NULL)
             AND c.listed = 'y' AND c.ticker IS NOT NULL
             AND NOT (c.ticker GLOB '*-P' OR c.ticker GLOB '*-P[A-Z]')
           ORDER BY c.cik"""
    ).fetchall()
    annual_filings: dict[str, tuple[str, str]] = {}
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
            annual_filings[row["cik"]] = (accn, filed)
            store.upsert_company(conn, row["cik"], row["ticker"], row["name"],
                                 last_filing=filed)
            todo.append((row["cik"], row["ticker"], accn, True))

    # An unchanged cover is immutable. Do not make another SEC request merely
    # because the derivation engine changed; parser improvements are applied to
    # the preserved title by EvidenceLoader.
    stored_covers = store.covers_by_cik(conn)
    # ...but a cover stored without any title was never read: it is read again (TRI).
    covered = {
        (cik, security["accn"])
        for cik, securities in stored_covers.items()
        for security in securities if (security.get("title") or "").strip()
    }
    todo = list({
        (cik, ticker, accn): (cik, ticker, accn, foreign)
        for cik, ticker, accn, foreign in todo if accn
    }.values())
    if not reparse:
        todo = [(cik, ticker, accn, foreign) for cik, ticker, accn, foreign in todo
                if (cik, accn) not in covered]
    progress(f"reading cover pages for {len(todo)} companies", 0, len(todo))

    def read(item):
        cik, ticker, accn, foreign = item
        identity = (None, None, None, None)
        primary_document = None
        identity_loaded = False

        def load_identity():
            nonlocal identity, primary_document, identity_loaded
            if not foreign or identity_loaded:
                return
            identity_loaded = True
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

        def primary_document_bytes() -> bytes | None:
            primary_dir = cover.primary_document_cache_dir(edgar.cache_dir, accn)
            cached = sorted(path for path in primary_dir.glob("*") if path.is_file())
            if len(cached) == 1:
                return cached[0].read_bytes()
            load_identity()
            if not primary_document:
                return None
            try:
                path = cover.primary_document_cache_path(
                    edgar.cache_dir, accn, primary_document
                )
            except ValueError:
                return None
            if path.exists():
                return path.read_bytes()
            try:
                url = (
                    "https://www.sec.gov/Archives/edgar/data/"
                    f"{int(cik)}/{accn.replace('-', '')}/{primary_document}"
                )
                raw = edgar._request(url).content
                _retain_source_bytes(path, raw)
                return path.read_bytes()
            except Exception:
                return None

        def parsed_result(found, report_raw):
            for security in found:
                security["ratio"] = cover.depositary_ratio(security["title"])
                if security["ratio"] is None:
                    previous = next((
                        row for row in stored_covers.get(cik, ())
                        if row["accn"] == accn
                        and row["symbol"] == security["symbol"]
                        and row.get("ratio") is not None
                    ), None)
                    if previous is not None:
                        security["ratio"] = Decimal(str(previous["ratio"]))
            unresolved = [
                security
                for security in found
                if cover.symbol_matches(
                    str(security.get("symbol") or ""),
                    str(security.get("title") or ""),
                    ticker,
                )
                and cover.is_depositary_security(security["title"])
                and not security.get("ratio")
            ]
            if foreign and len(unresolved) == 1:
                report_ratio = cover.depositary_ratio(
                    cover.text_of(report_raw.decode("utf-8", errors="replace"))
                )
                if report_ratio is not None:
                    unresolved[0]["ratio"] = report_ratio
            if foreign and len(unresolved) == 1 and not unresolved[0].get("ratio"):
                primary_raw = primary_document_bytes()
                if primary_raw is not None:
                    filing_ratio = cover.depositary_ratio(
                        cover.text_of(primary_raw.decode("utf-8", errors="replace"))
                    )
                    if filing_ratio is not None:
                        unresolved[0]["ratio"] = filing_ratio
            return cik, accn, found, identity

        paths = [
            cover.report_cache_path(edgar.cache_dir, accn, n)
            for n in cover.COVER_REPORTS
        ]
        for path in paths:
            if not path.exists():
                continue
            try:
                raw = path.read_bytes()
                found = cover.securities(raw.decode("utf-8", errors="replace"))
            except Exception:
                continue
            if found:
                return parsed_result(found, raw)

        for n, path in zip(cover.COVER_REPORTS, paths):
            if path.exists():
                continue
            try:
                load_identity()
                url = cover.R_URL.format(
                    cik=int(cik), accn=accn.replace("-", ""), n=n
                )
                raw = edgar._request(url).content
                _retain_source_bytes(path, raw)
                found = cover.securities(raw.decode("utf-8", errors="replace"))
            except Exception:
                continue
            if found:
                return parsed_result(found, raw)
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
                annual = annual_filings.get(cik)
                store.set_cover(conn, cik, found, accn, annual[1] if annual else None)
                ratios += sum(1 for s in found if s["ratio"])
            if done % 100 == 0:
                conn.commit()
                progress(f"reading cover pages — {ratios} depositary ratios", done, len(todo))
    conn.commit()

    # A later SEC filing may explicitly move the same registered class to a new
    # ticker. The evidence resolver fails closed unless class, ticker, and
    # exchange all agree; the annual and later filing bytes remain separate.
    current_covers = store.covers_by_cik(conn)
    for row in foreign_rows:
        annual = annual_filings.get(row["cik"])
        if annual is None:
            continue
        prior = current_covers.get(row["cik"], [])
        if any(cover.symbol_matches(
            security.get("symbol") or "", security.get("title") or "", row["ticker"]
        ) for security in prior):
            continue
        proved = _later_ticker_continuity(
            edgar, row["cik"], row["ticker"], row["exchange"], annual[1], prior
        )
        if proved is None:
            continue
        security, accn, filed, _ = proved
        store.set_cover_continuity(conn, row["cik"], security, accn, filed)
    conn.commit()
    progress("done", len(todo), len(todo))


def _daily_index_listed(edgar, day: date, listings: dict) -> bool:
    """Whether SEC's quarter listing names the day's form index.

    SEC answers 403, not 404, for a weekend or holiday it never published, and
    403 is also how it refuses a caller. Its quarter listing tells them apart; an
    unreadable listing counts as listed, so the scan stops rather than skip a day.
    """
    key = (day.year, (day.month - 1) // 3 + 1)
    if key not in listings:
        try:
            listing = json.loads(edgar._get_text(DAILY_LISTING_URL.format(year=key[0], qtr=key[1])))
            listings[key] = frozenset(str(item.get("name")) for item in listing["directory"]["item"])
        except (EdgarError, ValueError, KeyError, TypeError, AttributeError):
            listings[key] = None
    names = listings[key]
    return names is None or f"form.{day:%Y%m%d}.idx" in names


def daily(conn, days: int = 7, progress=_print_progress) -> None:
    """One ~1MB file per day names every company that filed. Refetch only those.

    The scan resumes the day after the last index read; ``days`` sets only the
    first scan's reach. A day is recorded as read only after its filers are
    stored. A missing index (404, or a day SEC's quarter listing omits) is a
    weekend, a holiday or a day not yet published; any other failure stops the
    scan so the next run retries it."""
    edgar = EdgarClient()
    tickers = _index_tickers(conn, edgar)
    loader = evidence.EvidenceLoader(conn, edgar)
    end = store.today()
    last = store.get_state(conn, "last_daily_index")
    day = (date.fromisoformat(last) + timedelta(days=1) if last
           else end - timedelta(days=days))
    filed: dict[str, str] = {}
    listings: dict[tuple[int, int], frozenset[str] | None] = {}
    while day <= end:
        url = DAILY_INDEX_URL.format(year=day.year, qtr=(day.month - 1) // 3 + 1,
                                     ymd=day.strftime("%Y%m%d"))
        try:
            text = edgar._get_text(url)
        except NoXbrlDataError:
            day += timedelta(days=1)
            continue
        except EdgarError as exc:
            if not _daily_index_listed(edgar, day, listings):
                day += timedelta(days=1)
                continue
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
        if _weighted_share_proxy(data):
            try:
                if _retain_filing_shares(edgar, cik):
                    status, data = _derive_evidence(loader.load(cik, ticker, facts))
            except (EdgarError, ET.ParseError, ValueError) as exc:
                print(f"  {ticker}: filing share counts not retained ({exc!r})"[:160])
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


def _drop_edinet_reports(bundle: dict, documents: set[str]) -> None:
    """Remove every fact, in every namespace, that one of these reports filed."""
    for taxonomy in (bundle.get("facts") or {}).values():
        for tagdata in taxonomy.values():
            for unit, entries in tagdata.get("units", {}).items():
                tagdata["units"][unit] = [entry for entry in entries
                                          if entry.get("accn") not in documents]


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
        _drop_edinet_reports(bundle, gone)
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
    if end < start:
        raise ValueError("EDINET end date precedes start date")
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
           every: bool = False, workers: int | None = None) -> None:
    """Recompute snapshots after an engine change from cached raw facts.

    Filing reads and normalization are independent per CIK and CPU-bound, so
    separate processes do that expensive work concurrently. SQLite writes stay on
    this calling process: one writer preserves the existing WAL/commit behavior.
    ``every`` recomputes snapshots already on the current engine too.
    """
    edgar = EdgarClient()
    tickers = _index_tickers(conn, edgar)
    loader = evidence.EvidenceLoader(conn, edgar)
    stale = store.needs_recompute(conn, eligible_only=not all_snapshots, every=every)
    scope = "cached" if all_snapshots else "dashboard-eligible"
    progress(f"{len(stale)} {scope} snapshots " + (
        "to recompute" if every else f"predate engine v{store.ENGINE_VERSION}"), 0, len(stale))

    tasks = []
    for cik in stale:
        ticker, name = tickers.get(cik, (None, None))
        ticker, receipt = loader.identity(cik, ticker)
        tasks.append((cik, ticker, receipt, str(edgar.cache_dir)))

    workers = worker_count(requested=workers)
    progress(f"{workers} worker processes")
    # A few tasks per worker in flight: a finished snapshot is written and dropped,
    # never held until the whole universe is done.
    queued, running, i = iter(tasks), set(), 0
    with _cancellable(ProcessPoolExecutor(max_workers=workers)) as pool:
        while True:
            for task in islice(queued, workers * 4 - len(running)):
                running.add(pool.submit(_derive_cached_worker, task))
            if not running:
                break
            finished, running = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                i += 1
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
    if "data_availability" in row:
        from .company_availability import validate_unavailable_row
        if validate_unavailable_row(row) is not None:
            return row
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
            year: {field: values.get(field) for field in ("bvps", "tbvps")}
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
        for field in ("bvps", "tbvps"):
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


def _price_the_ratio_history(row: dict, closes, fx_record=None) -> None:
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
    quote, reporting = _quote_currency(row), _reporting_currency(row)
    cross_currency = quote != reporting
    qualified = (isinstance(fx_record, dict) and fx_record.get("base") == quote
                 and fx_record.get("counter") == reporting)
    fx_by_date = sorted(
        (day.isoformat() if hasattr(day, "isoformat") else str(day), rate)
        for day, rate in ((fx_record.get("closes") or ()) if qualified else ())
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
            exact_rate = _fx_rate({"base": quote, "counter": reporting,
                                   "rate": prior_fx[-1]}, quote, reporting)
            if exact_rate is None:
                continue
            rate = float(exact_rate)
            price = quote_price * rate
            values["quote_price"] = round(quote_price, 4)
            values["fx_rate"] = round(rate, 8)
        values["price"] = round(price, 4)
        eps = vintage.get(cutoff)
        if eps and eps > 0:
            values["pe"] = round(price / float(eps), 2)
        for key, book in (("pb", "bvps"), ("ptbv", "tbvps"), ("ps", "sps")):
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


# What export reads from the previous payload: the quote and its FX, the price
# history warning, index memberships, and the per-share history a split must restate.
_PREVIOUS_FIELDS = ("cik", *_QUOTE_FIELDS, "fx", "valuation_fx", "price_reporting_currency",
                    "fx_warning", "price_history_warning", "index_memberships",
                    "annual_eps", "annual_ratios")


def _previous_dashboard_rows() -> dict[str, dict]:
    """Read the snapshot that readers are using before replacing it.

    An hourly provider miss must not turn a real, dated quote into missing data.
    The previous quote is safe to retain because its timestamp remains attached.
    Only the fields export reads are kept, so the old payload is never held whole.
    """
    try:
        payload = PayloadRows(DASHBOARD_JSON)
        rows = {}
        for i, cik in enumerate(payload.ciks):
            if cik:
                row = payload.row(i)
                rows[cik] = {key: row[key] for key in _PREVIOUS_FIELDS if key in row}
        return rows
    except (OSError, TypeError, ValueError, IndexError):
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


def _fx_rate(record: dict | None, base: str, counter: str) -> Decimal | None:
    if not record or record.get("base") != base or record.get("counter") != counter:
        return None
    try:
        rate = Decimal(str(record.get("rate")))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return rate if rate.is_finite() and rate > 0 and isfinite(float(rate)) and float(rate) > 0 else None


def _fx_pairs(row: dict) -> set[tuple[str, str]]:
    quote, reporting = _quote_currency(row), _reporting_currency(row)
    return ({("USD", reporting)} if reporting != "USD" else set()) | (
        {(quote, reporting)} if quote != reporting else set())


def _set_fx(row: dict, record: dict | None) -> None:
    """Keep USD size evidence distinct from a nonUSD valuation conversion."""
    quote, reporting = _quote_currency(row), _reporting_currency(row)
    if record is None or _fx_rate(record, record.get("base"), reporting) is None:
        return
    field = ("fx" if reporting != "USD" and record["base"] == "USD" else
             "valuation_fx" if quote != reporting and record["base"] == quote else None)
    if field is None:
        return
    row[field] = {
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


def _set_fx_records(row: dict, records: dict) -> None:
    """Set the row's rates and the one warning that describes them."""
    for field in ("fx", "valuation_fx", "fx_warning"):
        row.pop(field, None)
    missing, cached = [], []
    quote, reporting = _quote_currency(row), _reporting_currency(row)
    for pair in sorted(_fx_pairs(row)):
        record = records.get(pair)
        if _fx_rate(record, *pair) is None:
            # a retained quote may carry an older rate; without a current one the
            # purposes below are withheld, as the warning says
            purposes = []
            if pair == ("USD", reporting) and reporting != "USD":
                purposes.append("USD size comparison is unavailable")
            if pair == (quote, reporting) and quote != reporting:
                purposes.append("price-based valuation is withheld")
            missing.append(f"No {pair[0]} to {pair[1]} exchange rate was available; " + "; ".join(purposes))
        else:
            _set_fx(row, record)
            if record.get("cached"):
                cached.append(f"The provider did not return a {pair[0]} to {pair[1]} rate; "
                              f"the stored rate as of {record['asof'][:10]} is used")
    if missing:
        row["fx_warning"] = {"kind": "FX_UNAVAILABLE", "note": ". ".join(missing + cached)}
    elif cached:
        row["fx_warning"] = {"kind": "FX_CACHED", "note": ". ".join(cached)}


def _valuation_fx_history(conn, row: dict) -> dict | None:
    quote, reporting = _quote_currency(row), _reporting_currency(row)
    return store.fx_history(conn, quote, reporting) if quote != reporting else None


def _valuation_fx_record(row: dict) -> dict | None:
    return row.get("valuation_fx") if "valuation_fx" in row else row.get("fx")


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
    rate = _fx_rate(_valuation_fx_record(row), quote_currency, reporting_currency)
    if rate is None:
        return None
    return value * rate


def _retain_previous_quote(row: dict, previous: dict | None) -> bool:
    if previous is None or previous.get("price") is None:
        return False
    for field in _QUOTE_FIELDS:
        if field in previous:
            row[field] = previous[field]
    for field in ("fx", "valuation_fx", "price_reporting_currency", "fx_warning"):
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
           *, quote_only: bool = False, out: Path | None = None) -> None:
    """Write the whole universe as one JSON file — the UI fetches it once.
    Snapshots below the current engine are recomputed first, so a refresh never
    ships stale arithmetic — recomputation is automatic, not a separate button.

    ``quote_only`` is the hourly path: one small intraday request per ticker and
    the already-validated local weekly histories. A full export still refreshes
    those histories and current index membership lists.

    ``out`` writes a candidate payload elsewhere; the shipped one stays untouched.
    """
    target = Path(out) if out is not None else DASHBOARD_JSON
    stale = store.needs_recompute(conn, eligible_only=True)
    if stale:
        derive(conn, progress=progress)
    rows = store.dashboard_rows(conn)
    previous_rows = _previous_dashboard_rows()
    fx_records = {}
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

                pairs = sorted({pair for row in priceable for pair in _fx_pairs(row)})
                fx_futures = {
                    pool.submit(prices.exchange_rate_history, *pair): pair
                    for pair in pairs
                }
                for future in as_completed(fx_futures):
                    base, counter = pair = fx_futures[future]
                    try:
                        history = future.result()
                    except Exception:
                        history = None
                    if history is not None:
                        record = {
                            "base": base, "counter": counter,
                            "rate": float(history.quote.price),
                            "asof": history.quote.asof.isoformat(),
                            "source": history.quote.source,
                            "closes": list(history.closes),
                        }
                        if _fx_rate(record, base, counter) is not None:
                            store.set_fx_history(conn, base, counter, history)
                            fx_records[pair] = record
                        else:
                            fx_records[pair] = _usable_cached_fx(
                                store.fx_history(conn, base, counter))
                    else:
                        fx_records[pair] = _usable_cached_fx(store.fx_history(conn, base, counter))
                for row in rows:
                    _set_fx_records(row, fx_records)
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
    target.parent.mkdir(parents=True, exist_ok=True)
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
        quote, reporting = _quote_currency(row), _reporting_currency(row)
        pair = (quote, reporting)
        if quote != reporting and pair not in fx_records:
            fx_records[pair] = _valuation_fx_history(conn, row)
        _price_the_ratio_history(
            row, closes_by_cik.get(row["cik"]) or [],
            fx_records.get(pair))
    for row in rows:
        ship_row(row)
    refreshed_at = store._now()
    payload = {"generated": refreshed_at, "engine_version": store.ENGINE_VERSION, "rows": rows}
    # Readers see either the complete old payload or the complete new one, never
    # a partially-written 35 MB JSON document during an hourly replacement.
    # A unique name, so a concurrent export cannot write into this one's file.
    handle, temporary = tempfile.mkstemp(
        dir=target.parent, prefix=f"{target.stem}.", suffix=".json.tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, separators=(",", ":")))
        os.replace(temporary, target)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise
    if out is None:
        store.set_state(conn, "last_export", refreshed_at)
    if with_prices:
        store.set_state(conn, "last_quote_refresh", refreshed_at)
        store.set_state(conn, "last_quote_refresh_updated", str(quote_updated))
        store.set_state(conn, "last_quote_refresh_failed", str(quote_failed))
    conn.commit()
    suffix = (f"; {quote_updated} quotes updated, {quote_failed} retained/missing"
              if quote_only else "")
    progress(f"wrote {target.name} — {target.stat().st_size / 1e6:.2f} MB, "
             f"{len(rows)} companies{suffix}", len(rows), len(rows))


def quotes(conn, progress=_print_progress) -> None:
    """Refresh all eligible universe quotes using stored price histories."""
    export(conn, with_prices=True, progress=progress, quote_only=True)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("command", choices=["bootstrap", "bulk", "metadata", "daily",
                                        "derive", "export", "quotes", "insiders",
                                        "cover", "inline", "dera", "filing-shares",
                                        "ifrs-import", "edinet-import",
                                        "edinet-rebuild",
                                        "status"])
    ap.add_argument("--limit", type=int)
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--no-prices", action="store_true")
    ap.add_argument("--out", type=Path,
                    help="with export, write this candidate file instead of the shipped payload")
    ap.add_argument("--all-snapshots", action="store_true",
                    help="with derive, include cached filers that cannot enter the dashboard")
    ap.add_argument("--from", dest="start", help="first quarter for dera, e.g. 2021q1")
    ap.add_argument("--path", help="directory containing IFRS statement workbooks")
    ap.add_argument("--to", dest="end", help="last EDINET filing date (YYYY-MM-DD)")
    ap.add_argument("--edinet-code", help="one Japanese four-character security code")
    ap.add_argument("--workers", type=int,
                    help="with derive or edinet-rebuild, processes deriving companies at "
                         "once (default: what free memory carries)")
    ap.add_argument("--every", action="store_true",
                    help="with derive, also recompute snapshots already on this engine")
    ap.add_argument("--ticker", default=ifrs_workbook.DEFAULT_TICKER)
    ap.add_argument("--entity-id", default=ifrs_workbook.DEFAULT_ENTITY_ID)
    ap.add_argument("--cik", action="append", dest="ciks",
                    help="explicit SEC CIK; repeat for multiple issuers")
    args = ap.parse_args(argv)
    if args.command == "inline" and not args.ciks:
        ap.error("inline requires at least one --cik")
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
        derive(conn, all_snapshots=args.all_snapshots, every=args.every, workers=args.workers)
    elif args.command == "insiders":
        insiders(conn)
    elif args.command == "cover":
        cover_pages(conn)
    elif args.command == "inline":
        retain_inline_statements(conn, set(args.ciks))
    elif args.command == "dera":
        dera_sync(conn, args.start)
    elif args.command == "filing-shares":
        filing_shares_sync(conn)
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
                       workers=worker_count(requested=args.workers))
    elif args.command == "export":
        export(conn, not args.no_prices, out=args.out)
    elif args.command == "quotes":
        quotes(conn)
    else:
        print(json.dumps(store.stats(conn), indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
