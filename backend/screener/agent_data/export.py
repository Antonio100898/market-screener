"""Export one published release to Parquet for the agent, with its data guide.

    python -m screener.agent_data.export [--release ID] [--out DIR]

Writes DIR/release=<id>/ with companies, annual, sources and figures (.parquet)
and guide.md. Reads only the price-free engine row (``canonical_payload``) and
the release's identity columns; prices live in the market table. The folder is
built under a hidden name and renamed, so a half-written release is never seen.
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import uuid
from datetime import date
from pathlib import Path

import pyarrow as pa
import pyarrow.parquet as pq
from sqlalchemy import and_, func, select

from ..db.company_query_schema import release_company_projection as projection
from ..db.postgres import (active_data_release, company_snapshot, create_postgres_engine, data_release,
                           issuer, priced_security, release_company)
from ..engine import sync
from ..sources import fx_rates
from .guide import render
from .raw_facts import DEFAULT_OUT, connect

FIGURES = json.loads(Path(__file__).with_name("figures.json").read_text())
ROW_GROUP = 500_000
BATCH = 200  # companies whose engine rows are held at once

# annual figure -> where the engine row keeps it
SERIES = {"revenue": "annual_revenue", "net_income": "annual_net_income", "eps": "annual_eps",
          "weighted_shares": "annual_weighted_shares", "gross_profit": "annual_gross_profit",
          "operating_income": "annual_operating_income"}
DIVIDENDS = {"dividends_per_share": ("annual_dividends_per_share", "per_share"),
             "dividends_paid": ("annual_dividends_paid", "paid")}
BRIDGE = {"operating_cash_flow": "operating_cash_flow", "capital_expenditure": "total_capital_expenditure",
          "depreciation_amortization": "depreciation_and_amortisation",
          "stock_compensation": "stock_compensation", "share_repurchases": "share_repurchases"}
OWNER = {name: name for name in ("free_cash_flow", "free_cash_flow_per_share",
                                 "free_cash_flow_after_stock_compensation", "free_cash_flow_after_acquisitions",
                                 "expanded_free_cash_flow", "earnings_after_total_capex")}
RATIOS = {"gross_margin": "gross_margin", "net_margin": "net_margin", "operating_margin": "operating_margin",
          "current_ratio": "current_ratio", "common_equity": "common_equity",
          "return_on_equity": "return_on_equity", "return_on_book": "return_on_book",
          "net_tangible_assets": "net_tangible_assets",
          "return_on_net_tangible_assets": "return_on_net_tangible_assets", "debt": "combined_debt",
          "debt_to_equity": "debt_to_equity", "sales_per_share": "sps", "bvps": "bvps", "tbvps": "tbvps"}
OPERATING = {"normalized_tax_rate": "normalized_tax_rate", "nopat": "nopat",
             "invested_capital": "invested_capital", "capital_including_cash": "capital_including_cash",
             "net_tangible_operating_assets": "average_net_tangible_operating_assets",
             "nopat_roic": "nopat_roic", "nopat_return_including_cash": "nopat_return_including_cash",
             "ronta": "ronta", "lease_neutral_ronta": "lease_neutral_ronta"}
ANNUAL = {*SERIES, *DIVIDENDS, *BRIDGE, *OWNER, *RATIOS, *OPERATING}
# Which assumed-zero inputs (engine names) each operating figure depends on; an assumed input
# makes only these figures estimated. An unknown input name marks every operating figure.
_CAPITAL = {"total_assets", "current_liabilities", "short_term_debt"}
_CASH = {"cash", "restricted_cash", "short_term_investments"}
_TANGIBLE = {"goodwill", "intangibles", "noncurrent_investments", "operating_lease_liability_current"}
_NOPAT = {"tax_rate", "operating_income"}
DEPENDS = {"normalized_tax_rate": {"tax_rate"}, "nopat": _NOPAT, "capital_including_cash": _CAPITAL,
           "invested_capital": _CAPITAL | _CASH, "net_tangible_operating_assets": _CAPITAL | _CASH | _TANGIBLE,
           "nopat_roic": _NOPAT | _CAPITAL | _CASH, "nopat_return_including_cash": _NOPAT | _CAPITAL,
           "ronta": _NOPAT | _CAPITAL | _CASH | _TANGIBLE,
           "lease_neutral_ronta": _NOPAT | _CAPITAL | _CASH | _TANGIBLE | {"operating_lease_rou_asset"}}
_KNOWN_INPUTS = set().union(*DEPENDS.values())

# companies figure -> path into the engine row (return_quality comes from the release row)
CURRENT = {name: (name,) for name in (
    "total_assets", "total_liabilities", "current_assets", "current_liabilities", "goodwill", "intangibles",
    "preferred_stock", "noncontrolling_interest", "debt", "long_term_debt", "short_term_debt",
    "operating_lease_liability", "lease_adjusted_debt", "shares", "bvps", "tbvps", "ncavps", "debt_to_equity",
    "ttm_revenue", "ttm_net_income", "ttm_operating_income", "ttm_eps", "ttm_operating_cash_flow",
    "ttm_capital_expenditure", "ttm_free_cash_flow", "ttm_net_margin", "ttm_operating_margin", "ttm_fcf_margin")}
CURRENT.update({name: ("asset_quality", name) for name in (
    "cash", "short_term_investments", "receivables", "inventory", "net_cash", "common_equity",
    "goodwill_and_intangibles_to_common_equity")})
CURRENT.update(return_on_equity=("profitability", "on_equity"),
               nopat_roic=("operating_returns", "nopat_roic"), ronta=("operating_returns", "ronta"),
               nopat_roic_estimate=("operating_returns_estimate", "nopat_roic"),
               ronta_estimate=("operating_returns_estimate", "ronta"))
COMPANY_FIGURES = [f["name"] for f in FIGURES if "companies" in f["table"]]

# (column, type, meaning); the guide renders these, so they are the documented schema
IDENTITY = [
    ("company_id", pa.int64(), "Stable company id; joins every table."),
    ("ticker", pa.string(), "Ticker (Japanese tickers end in .T)."),
    ("name", pa.string(), "Company name."),
    ("source", pa.string(), "sec or edinet."),
    ("filer_id", pa.string(), "SEC CIK (10 digits) or EDINET code."),
    ("country", pa.string(), "Country of incorporation as the regulator names it (United States for US states)."),
    ("exchange", pa.string(), "Listing exchange."),
    ("sector", pa.string(), "Sector."),
    ("industry", pa.string(), "Industry (SEC SIC description or TSE industry)."),
    ("currency", pa.string(), "Reporting currency of every money figure (ISO code)."),
    ("latest_fy", pa.int32(), "Newest fiscal year in the EPS history."),
    ("balance_sheet_date", pa.date32(), "Date of the balance sheet behind the current figures."),
    ("assumptions", pa.list_(pa.string()), "Inputs assumed 0 because the company does not report them (e.g. debt)."),
    ("ttm_eps_basis", pa.string(), "Window of ttm_eps."),
    ("ttm_revenue_basis", pa.string(), "Window of ttm_revenue."),
    ("ttm_net_income_basis", pa.string(), "Window of ttm_net_income."),
    ("ttm_operating_income_basis", pa.string(), "Window of ttm_operating_income."),
    ("ttm_cash_flow_basis", pa.string(), "Window of the ttm cash-flow figures."),
]
COLUMNS = {
    "companies": IDENTITY + [(name, pa.float64(), "Figure; see Figures.") for name in COMPANY_FIGURES],
    "annual": [
        ("company_id", pa.int64(), ""),
        ("fiscal_year", pa.int32(), "Fiscal year label; period_end is the exact end date."),
        ("period_end", pa.date32(), "Last day of the fiscal year."),
        ("figure", pa.string(), "Figure name; see Figures."),
        ("value", pa.float64(), "Value in the figure's unit."),
        ("unit", pa.string(), "Currency code (JPY), currency per share (JPY/share), %, x or shares."),
        ("currency", pa.string(), "Reporting currency; money figures only."),
        ("value_usd", pa.float64(), "Money figures in USD at the last exchange rate on or up to 7 days before "
                                    "period_end; NULL when no such rate is stored."),
        ("basis", pa.string(), "reported (as filed), derived (computed from reported figures) or estimated "
                               "(an input was assumed)."),
        ("accession", pa.string(), "Filing behind a reported value; NULL for derived values."),
        ("filed", pa.date32(), "Filing date of that filing."),
    ],
    "sources": [
        ("company_id", pa.int64(), ""),
        ("fiscal_year", pa.int32(), "NULL for current companies figures."),
        ("figure", pa.string(), ""),
        ("tag", pa.string(), "XBRL tag, or the arithmetic of tags for a trailing figure."),
        ("form", pa.string(), "Form (10-K, 10-Q, 20-F, JP-AR ...)."),
        ("accession", pa.string(), "SEC accession or EDINET document id."),
        ("period_start", pa.date32(), ""),
        ("period_end", pa.date32(), ""),
        ("filed", pa.date32(), ""),
    ],
    "figures": [
        ("name", pa.string(), ""), ("tables", pa.string(), "annual, companies or both."),
        ("unit", pa.string(), "currency, currency/share, %, x, shares or score."),
        ("meaning", pa.string(), ""), ("may_be", pa.string(), "missing and/or estimated."),
        ("notes", pa.string(), ""),
    ],
}
SORT = {"annual": "figure, company_id, fiscal_year", "sources": "company_id, figure, fiscal_year"}
MONEY = {"currency", "currency/share"}


def schema(table: str) -> pa.Schema:
    return pa.schema([(name, kind) for name, kind, _ in COLUMNS[table]])


def check_dictionary(figures=FIGURES) -> None:
    """Every exported figure has one entry naming its tables, and no entry describes nothing."""
    exported = {}
    for table, names in (("annual", ANNUAL), ("companies", {*CURRENT, "return_quality"})):
        for name in names:
            exported.setdefault(name, set()).add(table)
    entries = {f["name"]: {t.strip() for t in f["table"].split(",")} for f in figures if f["table"] != "market"}
    wrong = sorted(name for name in exported.keys() | entries.keys() if exported.get(name) != entries.get(name))
    if wrong or len({f["name"] for f in figures}) != len(figures):
        raise ValueError(f"figure dictionary does not match the export: {wrong or 'duplicate names'}")


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _day(value) -> date | None:
    try:
        return date.fromisoformat(str(value)[:10]) if value else None
    except ValueError:
        return None


def _get(row: dict, path: tuple):
    for key in path:
        row = row.get(key) if isinstance(row, dict) else None
    return row


def annual_rows(payload: dict) -> list[tuple]:
    """(fiscal_year, figure, value, basis, period_end, source) for every figure present; missing has no row."""
    out = []
    ratios = payload.get("annual_ratios") or {}

    def add(year, figure, value, basis, end, source=None):
        if (value := _number(value)) is not None and str(year).isdigit():
            out.append((int(year), figure, value, basis, _day(end or (source or {}).get("end")), source or None))

    for figure, field in SERIES.items():
        sources = (payload.get("annual_sources") or {}).get(field) or {}
        for year, value in (payload.get(field) or {}).items():
            add(year, figure, value, "reported", (ratios.get(year) or {}).get("end") if year not in sources else None,
                sources.get(year))
    for figure, (field, kind) in DIVIDENDS.items():
        sources = ((payload.get("dividend_sources") or {}).get(kind)) or {}
        for year, value in (payload.get(field) or {}).items():
            add(year, figure, value, "reported", None if year in sources else (ratios.get(year) or {}).get("end"),
                sources.get(year))
    for year, cell in ((payload.get("owner_earnings") or {}).get("annual_per_share") or {}).items():
        for figure, key in BRIDGE.items():
            point = (cell.get("cash_flow_bridge") or {}).get(key)
            if isinstance(point, list) and point:
                add(year, figure, point[0], "reported", cell.get("end"), sync.bridge_point_source(point))
        for figure, key in OWNER.items():
            add(year, figure, cell.get(key), "derived", cell.get("end"))
    for year, cell in ratios.items():
        for figure, key in RATIOS.items():
            add(year, figure, cell.get(key), "derived", cell.get("end"))
        assumed = set(cell.get("operating_return_assumptions") or ())
        for figure, key in OPERATING.items():
            estimated = assumed & DEPENDS[figure] or assumed - _KNOWN_INPUTS
            add(year, figure, cell.get(key), "estimated" if estimated else "derived", cell.get("end"))
    return out


def _source_row(company_id, year, figure, source) -> tuple:
    return (company_id, year, figure, source.get("tag"), source.get("form"), source.get("accn"),
            _day(source.get("start")), _day(source.get("end")), _day(source.get("filed")))


class UsdRates:
    """USD value of one reporting-currency unit on a date: the stored rate (``fx_rates``) of
    that date or up to ``fx_rates.MAX_AGE_DAYS`` before it; otherwise None, never a guess."""

    def __init__(self, rates: fx_rates.StoredRates | None = None):
        self._rates = rates

    def __call__(self, currency: str, day: date | None) -> float | None:
        if currency == "USD":
            return 1.0
        if day is None:
            return None
        self._rates = self._rates or fx_rates.stored_rates()
        found = self._rates.rate(currency, "USD", day)
        return float(found["rate"]) if found is not None else None


def _identities(connection, release_id: int):
    rc, cs, ps, i, p = release_company, company_snapshot, priced_security, issuer, projection
    return connection.execute(
        select(rc.c.security_id, rc.c.snapshot_id, i.c.source_system, i.c.source_identifier,
               func.coalesce(p.c.ticker, cs.c.ticker).label("ticker"), p.c.name, p.c.sector,
               func.coalesce(p.c.exchange, cs.c.exchange_code).label("exchange"), p.c.return_quality,
               p.c.enriched_payload["industry"].astext.label("industry"),
               p.c.enriched_payload["incorporation"].astext.label("incorporation"))
        .join(cs, and_(cs.c.snapshot_id == rc.c.snapshot_id, cs.c.security_id == rc.c.security_id))
        .join(ps, ps.c.security_id == rc.c.security_id)
        .join(i, i.c.issuer_id == ps.c.issuer_id)
        .outerjoin(p, and_(p.c.release_id == rc.c.release_id, p.c.security_id == rc.c.security_id))
        .where(rc.c.release_id == release_id).order_by(rc.c.security_id)).all()


def _country(incorporation: str | None) -> str | None:
    code, _, name = (incorporation or "").partition("|")
    if not code:
        return None
    # SEC: two letters are a US state; every non-US jurisdiction code carries a digit
    return name or code if any(ch.isdigit() for ch in code) else "United States"


def company_row(identity, payload: dict) -> dict:
    row = {
        "company_id": identity.security_id, "ticker": identity.ticker, "name": identity.name,
        "source": identity.source_system.lower(), "filer_id": identity.source_identifier,
        "country": _country(identity.incorporation), "exchange": identity.exchange, "sector": identity.sector,
        "industry": identity.industry, "currency": sync._reporting_currency(payload),
        "latest_fy": payload.get("latest_fy") if isinstance(payload.get("latest_fy"), int) else None,
        "balance_sheet_date": _day(payload.get("balance_sheet_date")),
        "assumptions": [str(a) for a in payload.get("assumptions") or ()],
        "ttm_eps_basis": payload.get("ttm_basis"),
        **{f"{name}_basis": payload.get(f"{name}_basis") for name in
           ("ttm_revenue", "ttm_net_income", "ttm_operating_income", "ttm_cash_flow")},
        "return_quality": _number(identity.return_quality),
    }
    row.update((name, _number(_get(payload, path))) for name, path in CURRENT.items())
    return row


def _company_tables(identity, payload: dict, usd_rate) -> tuple[list[tuple], list[tuple]]:
    """Annual rows and source rows of one company's engine row."""
    currency = sync._reporting_currency(payload)
    units = {f["name"]: f["unit"] for f in FIGURES}
    annual, sources = [], []
    company_id = identity.security_id
    for year, figure, value, basis, end, source in annual_rows(payload):
        unit = units[figure]
        money = unit in MONEY
        source = source or {}
        rate = usd_rate(currency, end) if money else None
        annual.append((company_id, year, end, figure, value, unit.replace("currency", currency),
                       currency if money else None, value * rate if rate is not None else None, basis,
                       source.get("accn"), _day(source.get("filed"))))
        if source:
            sources.append(_source_row(company_id, year, figure, source))
    for figure, source in sorted((payload.get("sources") or {}).items()):
        if figure in CURRENT and isinstance(source, dict):
            sources.append(_source_row(company_id, None, figure, source))
    return annual, sources


def _table(rows: list[tuple], columns: list) -> pa.Table:
    names = [name for name, _, _ in columns]
    return pa.Table.from_pydict({name: [row[i] for row in rows] for i, name in enumerate(names)},
                                schema=pa.schema([(name, kind) for name, kind, _ in columns]))


def _quote(path) -> str:
    return "'" + str(path).replace("'", "''") + "'"


def export(engine, out: Path, release_id: int | None = None, usd_rate=None) -> Path:
    """Write ``out/release=<id>``; an existing folder for the release is left as it is."""
    check_dictionary()
    usd_rate = usd_rate or UsdRates()
    with engine.connect() as connection:
        if release_id is None:
            release_id = connection.scalar(select(active_data_release.c.release_id))
            if release_id is None:
                raise ValueError("no active release")
        published_at = connection.scalar(select(data_release.c.published_at)
                                         .where(data_release.c.release_id == release_id))
        if published_at is None:
            raise ValueError(f"release {release_id} is not published")
        final = out / f"release={release_id}"
        if final.exists():
            return final
        identities = _identities(connection, release_id)
        tmp = out / f".release={release_id}.{uuid.uuid4().hex}"
        tmp.mkdir(parents=True)
        try:
            companies = []
            with (pq.ParquetWriter(tmp / "annual.unsorted", schema("annual")) as annual_writer,
                  pq.ParquetWriter(tmp / "sources.unsorted", schema("sources")) as sources_writer):
                for start in range(0, len(identities), BATCH):
                    batch = identities[start:start + BATCH]
                    payloads = dict(connection.execute(
                        select(company_snapshot.c.snapshot_id, company_snapshot.c.canonical_payload)
                        .where(company_snapshot.c.snapshot_id.in_([row.snapshot_id for row in batch]))).all())
                    annual, sources = [], []
                    for identity in batch:
                        payload = payloads[identity.snapshot_id]
                        companies.append(company_row(identity, payload))
                        rows, cited = _company_tables(identity, payload, usd_rate)
                        annual += rows
                        sources += cited
                    annual_writer.write_table(_table(annual, COLUMNS["annual"]))
                    sources_writer.write_table(_table(sources, COLUMNS["sources"]))
            _write(tmp, companies)
            (tmp / "guide.md").write_text(render(FIGURES, COLUMNS))
            tmp.rename(final)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return final


def _write(tmp: Path, companies: list[dict]) -> None:
    options = dict(compression="zstd", row_group_size=ROW_GROUP)
    pq.write_table(pa.Table.from_pylist(companies, schema=schema("companies")), tmp / "companies.parquet", **options)
    figures = [{**f, "tables": f["table"]} for f in sorted(FIGURES, key=lambda f: f["name"])]
    pq.write_table(pa.Table.from_pylist(figures, schema=schema("figures")), tmp / "figures.parquet", **options)
    with connect(tmp) as con:
        for table in SORT:
            query = f"SELECT * FROM read_parquet({_quote(tmp / f'{table}.unsorted')}, hive_partitioning = false)"
            con.execute(f"COPY ({query} ORDER BY {SORT[table]}) TO {_quote(tmp / f'{table}.parquet')} "
                        f"(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE {ROW_GROUP})")
    for leftover in (tmp / "annual.unsorted", tmp / "sources.unsorted", tmp / ".duckdb-tmp"):
        shutil.rmtree(leftover, ignore_errors=True) if leftover.is_dir() else leftover.unlink(missing_ok=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--release", type=int, help="release id (default: the active release)")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    args = parser.parse_args(argv)
    engine = create_postgres_engine()
    try:
        path = export(engine, args.out, args.release, UsdRates())
    except ValueError as exc:
        print(f"export failed: {exc}", file=sys.stderr)
        return 1
    finally:
        engine.dispose()
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
