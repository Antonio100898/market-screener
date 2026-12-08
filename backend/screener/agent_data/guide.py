"""The data guide: every table the agent reads, its columns and every figure, rendered from the figure dictionary."""
from __future__ import annotations

FIGURE = "Figure; see Figures."

TABLE_INTRO = {
    "companies": "One row per company; balance-sheet figures at balance_sheet_date, "
                 "trailing twelve months (ttm_*) and the latest fiscal year's returns. A missing figure is NULL.",
    "annual": "One row per company, fiscal year and figure (long). A missing figure has "
              "no row. Sorted by figure, company_id, fiscal_year: filter on figure first.",
    "sources": "The filing behind each reported annual value and each current "
               "companies figure.",
    "figures": "The Figures list below as a table:",
    "market": "company_market, refreshed every minute while markets are open. One row per company of the active "
              "release. pe, ptbv, pe3, dividend_yield and net_net use price converted into the reporting currency at "
              "an explicit exchange rate.",
    "raw_facts": "Every number as the company filed it, NOT "
                 "normalized: tags, units, periods and scale differ between companies. Use it only when a figure "
                 "does not answer the question.",
    "filings": "One row per filing named in raw_facts, and every stored EDINET report.",
}

# Tables other jobs write; their columns as the agent sees them.
MARKET = [
    ("company_id", ""), ("quote_currency", "Currency of price."), ("price_asof", "Time of the price."),
    ("price", FIGURE), ("price_usd", FIGURE), ("market_cap_usd", FIGURE),
    ("usd_rate", "Units of quote_currency per USD used for the USD columns; NULL for USD quotes."),
    ("usd_rate_asof", "Time of usd_rate."),
    ("pe", FIGURE), ("ptbv", FIGURE), ("pe3", FIGURE), ("dividend_yield", FIGURE), ("net_net", FIGURE),
]
RAW_FACTS = [
    ("source", "sec_companyfacts (SEC Company Facts, exact dates, no dimensions), sec_datasets (SEC quarterly data "
               "sets, with dimensions) or edinet (Japanese reports)."),
    ("year", "Year the filing was filed (from filed). Filter on source and year first to read less."),
    ("filer_id", "Joins companies.filer_id."),
    ("accession", "Filing; joins filings.accession."),
    ("form", "SEC form, or EDINET code: 120 annual report, 130 correction."),
    ("filed", "Filing date."),
    ("fy", "Fiscal year SEC assigns to the filing (SEC only)."), ("fp", "Fiscal period: FY, Q1... (SEC only)."),
    ("taxonomy", "us-gaap, ifrs-full, dei, jpcrp_cor...; ext for a company's own tags in EDINET."),
    ("taxonomy_version", ""), ("concept", "Tag name without prefix."),
    ("is_extension", "True for a company's own tag."),
    ("period_start", "NULL for a point-in-time value."), ("period_end", ""),
    ("period_rounded", "True in sec_datasets: dates are rounded to month end."),
    ("qtrs", "sec_datasets: quarters covered, 0 = point in time."),
    ("unit", "As filed: USD, JPY, shares, USD/shares, pure..."),
    ("value", "DECIMAL(38,10). sec_datasets values have at most 4 decimals."),
    ("decimals", "Precision as filed (NULL in sec_datasets)."),
    ("is_nil", "True when filed as nil (no value); NULL in sec_datasets: unknown."),
    ("dimensions", "List of {axis, member}; empty = the whole company (consolidated)."),
    ("coreg", "sec_datasets: co-registrant."), ("frame", "SEC Company Facts frame, e.g. CY2024."),
    ("source_sha256", "Stored source file."), ("source_locator", "Place of the fact in that file."),
]
RAW_DUPLICATES = ("Duplicates exist: a fact repeats in every later filing that shows it as a comparative and in both "
                  "SEC sources; EDINET reports repeat identical facts (about 680,000 rows); sec_datasets has a few "
                  "hundred key collisions. To avoid double counting, use one source per company (sec_companyfacts for "
                  "SEC, edinet for Japan), keep dimensions = [] unless you want a breakdown, and keep one row per "
                  "filer_id, concept, unit, period_start, period_end, dimensions: the latest filed.")
FIRST_REPORTED = ("First-reported value of an annual figure: take its tag and period from sources, then in raw_facts "
                  "keep rows with the company's filer_id, concept = the tag without its prefix, the same period_start "
                  "and period_end and dimensions = []; the row with the earliest filed is the first report. Later "
                  "filings may show the same figure differing only by rounding; that is not a restatement.")
FILINGS = [
    ("accession", ""), ("source", "sec or edinet."), ("filer_id", ""), ("form", ""), ("filed", ""),
    ("period_start", ""), ("period_end", ""), ("fy", ""), ("fp", ""), ("url", "Link to the filing."),
    ("amends", "EDINET: the report this correction corrects."),
    ("withdrawn", "True: withdrawn; its facts are not in raw_facts."),
]

JOINS = [
    "companies.company_id = annual.company_id = sources.company_id = company_market.company_id.",
    "annual and sources: company_id, fiscal_year and figure; a current figure's sources row has fiscal_year NULL.",
    "annual.figure, and each figure column of companies and company_market, = figures.name.",
    "sources.accession = filings.accession: the filing behind a figure.",
    "companies.filer_id = raw_facts.filer_id = filings.filer_id.",
    "raw_facts.accession = filings.accession.",
    "sources to raw_facts: the company's filer_id (from companies), concept = sources.tag without its prefix, "
    "same period_start and period_end; a tag written as arithmetic (a + b - c) is several raw facts.",
]

RULES = [
    "Any figure may be missing. Missing is never 0: it has no annual row and is NULL elsewhere. Do not fill it with 0.",
    "Percent figures (unit %) are percent numbers: 12.3 means 12.3%. Unit x is a plain multiple.",
    "Money is in full units of the company's reporting currency (companies.currency), not thousands. USD values "
    "exist only in annual.value_usd and in company_market price_usd and market_cap_usd; compare money across "
    "currencies only through them.",
    "Derived figures cover at most the latest ten or eleven fiscal years; reported income figures can reach further back.",
    "Per-share figures and share counts of depositary-receipt companies are per receipt.",
    "basis=estimated and the *_estimate figures rest on an assumed input; treat them as estimates.",
]


def _columns(columns) -> list[str]:
    return [f"- {column[0]}" + (f": {column[-1]}" if column[-1] else "") for column in columns]


def _figure(entry: dict) -> str:
    may_be = ", may be estimated" if "estimated" in entry["may_be"] else ""
    notes = f" {entry['notes']}" if entry["notes"] else ""
    return f"- {entry['name']} [{entry['unit']}{may_be}]: {entry['meaning']}{notes}"


def _section(table: str, columns, heading: str | None = None) -> list[str]:
    shown = [c for c in columns if c[-1] != FIGURE]
    lines = ["", f"## {heading or table}", "", TABLE_INTRO[table], ""] + _columns(shown)
    if len(shown) < len(columns):
        lines.append(f"- one column per {heading or table} figure below")
    return lines


def render(figures: list[dict], columns: dict) -> str:
    """Deterministic: the same dictionary and schema give the same text."""
    lines = ["# Market Screener data", "",
             "Tables (DuckDB SQL): companies, annual, sources, figures, company_market, raw_facts, filings.",
             "", "## How tables connect", ""]
    lines += [f"- {join}" for join in JOINS]
    lines += ["", "## Rules", ""]
    lines += [f"- {rule}" for rule in RULES]
    for table in ("companies", "annual", "sources"):
        lines += _section(table, columns[table])
    lines += ["", "## figures", "", f"{TABLE_INTRO['figures']} {', '.join(c[0] for c in columns['figures'])}."]
    lines += _section("market", MARKET, "company_market")
    lines += _section("raw_facts", RAW_FACTS) + ["", RAW_DUPLICATES, "", FIRST_REPORTED]
    lines += _section("filings", FILINGS)
    lines += ["", "## Figures"]
    for heading, table in (("annual and companies", "annual, companies"), ("annual only", "annual"),
                           ("companies only", "companies"), ("company_market", "market")):
        lines += ["", f"### {heading}", ""]
        lines += [_figure(entry) for entry in figures if entry["table"] == table]
    return "\n".join(lines) + "\n"
