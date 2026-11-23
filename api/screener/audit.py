"""Check every number the panel shows against the filing it claims to come from.

Re-running the engine proves nothing: a wrong rule is wrong twice. So nothing here
imports the extraction code. Each figure is checked two ways, both independent of
how it was produced:

  SOURCED   the value is really in the filing its own provenance names. The row
            says `total_assets` came from tag `Assets` in accession X for period
            ending Y; this opens raw Company Facts (or the SEC DERA sidecar for an
            exact dimensioned fact), finds that exact fact, and compares the
            number. Catches a value that drifted away from its recorded evidence.

  DERIVED   the figures computed from those facts are the arithmetic they claim.
            The current ratio is current assets over current liabilities and
            nothing else; book value per share is common equity over the share
            count. Written out here as one line of plain arithmetic per figure, so
            the check is obviously right by reading it.

A third class is reported but never failed: figures whose inputs the payload does
not carry (the trailing EPS composite, the ten-year statistics). They are listed as
UNCHECKED rather than silently counted as passing.

    python -m screener.audit                    # a spread of 20 companies
    python -m screener.audit --ticker KO,MSFT
    python -m screener.audit --sample 200 --quiet
    python -m screener.audit --all --quiet
"""
from __future__ import annotations

import argparse
import json
import re
from datetime import date
from pathlib import Path

from .normalize import _is_annual_form, _is_financial_form
from .sources import dera, statements
from .sources.edgar import EdgarClient
from .sync import DASHBOARD_JSON

# A displayed figure and the sources entry that must vouch for it. Only figures
# that come straight from one tagged fact appear here; anything summed or chosen
# between tags is checked as an identity below instead.
SOURCED = (
    ("total_assets", "total_assets"),
    ("current_assets", "current_assets"),
    ("current_liabilities", "current_liabilities"),
    ("total_liabilities", "total_liabilities"),
    ("goodwill", "goodwill"),
    ("intangibles", "intangibles"),
    ("shares", "shares"),
    ("options", "options"),
    ("noncontrolling_interest", "noncontrolling_interest"),
    ("operating_lease_liability", "operating_lease_liability"),
    ("lease_cost", "lease_cost"),
    ("asset_quality.inventory", "inventory"),
    ("asset_quality.receivables", "receivables"),
    ("asset_quality.cash", "cash"),
    ("asset_quality.short_term_investments", "short_term_investments"),
    ("long_term_debt", "long_term_debt"),
    ("short_term_debt", "short_term_debt"),
    ("total_debt", "total_debt"),
    ("preferred_stock", "preferred_stock"),
    ("temporary_equity", "temporary_equity"),
)
TOLERANCE = 0.005          # a rounded display figure, not a different number


def _facts(cik: str, cache: Path) -> dict:
    path = cache / f"companyfacts_{cik}.json"
    facts = json.loads(path.read_text()) if path.exists() else {"facts": {}}
    # Company Facts omits dimensioned observations. The independent SEC DERA
    # sidecar retains them, so an exact share-class source can still be checked
    # against accession, period, unit and dimension instead of being waived.
    dimensioned = dera.load_sidecar(cache, cik)
    if dimensioned is None:
        return facts
    for namespace, tags in (dimensioned.get("facts") or {}).items():
        for tag, data in tags.items():
            for unit, entries in (data.get("units") or {}).items():
                target = (facts.setdefault("facts", {}).setdefault(namespace, {})
                          .setdefault(tag, {"units": {}}).setdefault("units", {})
                          .setdefault(unit, []))
                target.extend(entries)
    return facts


def _same_end(entry: dict, end: str | None) -> bool:
    """DERA rounds a period end to the month end, so a flagged entry matches
    any end in the same year and month."""
    if entry.get("end") == end:
        return True
    return bool(entry.get("end_rounded_to_month") and end and entry.get("end")
                and entry["end"][:7] == end[:7])


def _same_start(entry: dict, start: str | None) -> bool:
    """A flagged entry's start is the first of a month derived from its rounded
    end; a 52-53 week year can truly start a few days earlier."""
    if start is None or entry.get("start") == start:
        return True
    if not (entry.get("end_rounded_to_month") and entry.get("start")):
        return False
    return abs((date.fromisoformat(entry["start"]) - date.fromisoformat(start)).days) <= 7


def _payload_field(row: dict, path: str):
    value = row
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


def _ratio(row: dict) -> float:
    """How many ordinary shares one listed receipt stands for, or 1.

    Zai Lab's share count is filed in ordinary shares and displayed in the American
    depositary shares the price belongs to, ten to one. The provenance still names
    the ordinary fact, so the check has to divide before comparing or every
    depositary filer reads as wrong by its own ratio."""
    value = ((row.get("receipt") or {}).get("ratio"))
    try:
        return float(value) if value else 1.0
    except (TypeError, ValueError):
        return 1.0


def _at_period_end(facts: dict, tag_text: str, end: str | None) -> float | None:
    """One concept's value at one balance-sheet date, latest-filed, any accession."""
    ns, _, tag = tag_text.partition(":")
    best = None
    for units in (facts.get("facts", {}).get(ns or "us-gaap", {}).get(tag) or {}).get("units", {}).values():
        for e in units:
            if _same_end(e, end) and "start" not in e:
                if best is None or e.get("filed", "") > best.get("filed", ""):
                    best = e
    return float(best["val"]) if best else None


def _fact_in_filing(facts: dict, source: dict) -> float | None:
    """The value the named accession actually reports for the named period.

    A provenance naming two tags is a figure the engine derived by subtraction or
    addition (total liabilities from the balance-sheet identity, a minority interest
    summed with its redeemable half). Those are resolved from their own components
    rather than reported as unfindable."""
    tag_text = source.get("tag") or ""
    # A summed figure records where each half came from, and the halves may be
    # filed separately: Cohen & Steers tags its permanent minority interest every
    # quarter and its redeemable half only in the 10-K, so the two carry different
    # accessions and dates. Each is looked up in its own filing — forcing them into
    # the parent's reads the figure as wrong when it is merely composite.
    parts = source.get("components") or ()
    if len(parts) > 1 and " + " in tag_text:
        found = [_fact_in_filing(facts, part) for part in parts]
        return None if any(v is None for v in found) else sum(found)
    for operator, combine in ((" - ", lambda a, b: a - b), (" + ", lambda a, b: a + b)):
        if operator in tag_text:
            # Each half at the same balance-sheet date, from whichever filing states
            # it: Isabella Bank's goodwill for 2025-12-31 is carried by an earlier
            # accession than the combined line, and a half that cannot be found is
            # NOT zero — treating it so read the whole combined figure as intangible
            # and called a correct 0 an error.
            halves = [_at_period_end(facts, part.strip(), source.get("end"))
                      for part in tag_text.split(operator, 1)]
            if any(h is None for h in halves):
                return None
            return combine(*halves)
    ns, _, tag = tag_text.partition(":")
    found = _values_in_filing(facts, ns or "us-gaap", tag, source)
    return found[0] if found else None


def _operand_signs(tag_text: str) -> list[int]:
    """The sign each tag carries in a derived formula, brackets honoured:
    "A - (B - C)" is +A, -B, +C — not the -C a left-to-right reading gives.
    Operators are spaced (" - "), so the hyphen in "us-gaap" is never one."""
    signs, stack, sign = [], [1], 1
    for token in re.findall(r"\(|\)|(?<=\s)[+-](?=\s)|[^\s()]+", tag_text):
        if token == "(":
            stack.append(stack[-1] * sign)
            sign = 1
        elif token == ")":
            stack.pop()
        elif token in "+-":
            sign = -1 if token == "-" else 1
        else:
            signs.append(stack[-1] * sign)
            sign = 1
    return signs


def _values_in_filing(facts: dict, ns: str, tag: str, source: dict) -> list[float]:
    """Every value the named filing reports for that exact period context.

    Usually one. But a weighted-average share count is a DURATION fact, and a
    quarterly report states several for the same end date — the three months, the
    six, the year to date. Existing compact sources record only the end, so for
    those the check asks whether the figure is one of the numbers in the filing.
    New duration sources that carry a start are matched to that exact context.
    """
    # A canonical adapter displays its exact workbook row as the provenance tag.
    # The normalized concept is retained separately so the audit can locate the
    # cached value without pretending that row was a US-GAAP element.
    if source.get("canonical_tag"):
        ns, tag = "canonical", source["canonical_tag"]
    out = []
    available_units = (facts.get("facts", {}).get(ns, {}).get(tag) or {}).get("units", {})
    selected_units = ({source["unit"]: available_units.get(source["unit"], [])}
                      if source.get("unit") else available_units)
    for units in selected_units.values():
        for e in units:
            if (e.get("accn") == source.get("accn")
                    and _same_end(e, source.get("end"))
                    and _same_start(e, source.get("start"))
                    and (e.get("segments") or "")
                    == (source.get("segments") or "")
                    and (not source.get("document")
                         or e.get("_source_document") == source.get("document"))
                    and (not source.get("canonical_tag")
                         or e.get("_source_tag")
                         == (source.get("tag") or "").partition(":")[2])):
                out.append(float(e["val"]))
    return out


def _source_values(facts: dict, source: dict) -> list[float]:
    """Every filed value a provenance tree can represent.

    Foreign reports commonly tag the same concept in both their presentation
    currency and USD. A summed figure therefore has several legitimate component
    combinations; retaining all candidates lets the audit verify the USD value the
    engine selected instead of silently taking whichever unit appears first.
    """
    tag_text = source.get("tag") or ""
    if source.get("canonical_tag"):
        return _values_in_filing(facts, "canonical", source["canonical_tag"], source)
    parts = source.get("components") or ()
    operator = " + " if " + " in tag_text else " - " if " - " in tag_text else None
    operands = list(parts)
    if operator and len(operands) < 2:
        operands = [
            {"tag": tag, "accn": source.get("accn"), "end": source.get("end")}
            for tag in tag_text.split(operator, 1)
        ]
    if len(operands) > 1 and operator:
        signs = _operand_signs(tag_text)
        if len(signs) != len(operands):
            signs = [1] + [-1 if operator == " - " else 1] * (len(operands) - 1)
        totals = [0.0]
        for sign, part in zip(signs, operands):
            values = _source_values(facts, part)
            if not values:
                return []
            totals = [total + sign * value for total in totals for value in values]
        return totals
    if " - " not in tag_text and " + " not in tag_text:
        ns, _, tag = tag_text.partition(":")
        return _values_in_filing(facts, ns or "us-gaap", tag, source)
    value = _fact_in_filing(facts, source)
    return [] if value is None else [value]


# The panel rounds a displayed ratio to two decimals, so 0.0669 is shown as 0.07.
# On a small figure that is a 5% relative gap and nothing is wrong, which a purely
# relative tolerance calls a defect.
ROUNDING = 0.005
# 0.6532 / 1.84 is exactly 0.355, displayed 0.35, and the binary difference is
# 0.0050000000000000044: half a cent must not fail on representation error.
FLOAT_MARGIN = 1e-9


def _close(a, b, slack: float = 0.0) -> bool:
    if a is None or b is None:
        return a is b
    return abs(a - b) <= max(ROUNDING, slack,
                             TOLERANCE * max(abs(a), abs(b), 1e-9)) + FLOAT_MARGIN


def _identities(row: dict) -> list[tuple]:
    """(name, shown, expected, formula) for every figure the panel computes.

    Each is the whole of its arithmetic. Where an input is missing the check is
    skipped rather than assumed — that is the same rule the engine follows, and a
    check that treats missing as zero would pass exactly where the engine is
    wrong.
    """
    out = []

    def check(name, shown, expected, formula, slack=0.0):
        if shown is not None and expected is not None:
            out.append((name, shown, expected, formula, slack))

    ca, cl = row.get("current_assets"), row.get("current_liabilities")
    shares, quote_price = row.get("shares"), row.get("price")
    reporting_currency = (row.get("reporting_currency") or row.get("currency")
                          or "USD").upper()
    quote_currency = (row.get("quote_currency") or row.get("currency")
                      or "USD").upper()
    if quote_currency != reporting_currency:
        price = row.get("price_reporting_currency")
        fx = row.get("fx") or {}
        if (quote_price is not None and fx.get("base") == quote_currency
                and fx.get("counter") == reporting_currency and fx.get("rate")):
            check("price_reporting_currency", price,
                  quote_price * fx["rate"],
                  f"{quote_currency} quote x {quote_currency}/{reporting_currency} rate")
    else:
        price = quote_price
    assets, liabilities = row.get("total_assets"), row.get("total_liabilities")
    # the same three deductions `_common_equity` makes — what is left is the
    # common's, and omitting the preferred overstates it by exactly that claim
    senior = ((row.get("noncontrolling_interest") or 0) + (row.get("preferred_stock") or 0)
              + (row.get("temporary_equity") or 0))
    equity = None if assets is None or liabilities is None else assets - liabilities - senior

    if equity is not None and shares:
        check("bvps", row.get("bvps"), equity / shares,
              "(assets - liabilities - preferred - minority - temporary equity) / shares")
        intangible = (row.get("goodwill") or 0) + (row.get("intangibles") or 0)
        check("tbvps", row.get("tbvps"), (equity - intangible) / shares,
              "(common equity - goodwill - intangibles) / shares")
    if ca is not None and liabilities is not None and shares:
        check("ncavps", row.get("ncavps"), (ca - liabilities - senior) / shares,
              "(current assets - all liabilities - preferred - minority) / shares")
    if price and row.get("ttm_eps"):
        check("pe", row.get("pe"), price / row["ttm_eps"], "price / trailing EPS",
              _rounding_slack(price, row["ttm_eps"]))
    if price and row.get("tbvps"):
        check("ptbv", row.get("ptbv"), price / row["tbvps"], "price / tangible book per share",
              _rounding_slack(price, row["tbvps"]))
    dividend_year = row.get("dividend_yield_year")
    dividends = (row.get("annual_dividends_per_share") or {}).get(str(dividend_year))
    if price and dividends is not None:
        check("dividend_yield", row.get("dividend_yield"), dividends / price * 100,
              f"FY{dividend_year} dividends per share / price x 100")
    # Graham's chapter-13 margin is struck on a fiscal year, not on trailing
    # quarters: a year of sales against the same year's profit. The payload carries
    # both series, so the check uses the newest year they share.
    # ...on a year whose sales are large enough for the percentage to mean anything.
    # The engine skips a year under $1M of revenue, because a company with $40,000
    # of sales and a $500,000 loss has a margin of -1,250% and no margin at all.
    revenue, income = row.get("annual_revenue") or {}, row.get("annual_net_income") or {}
    shared = [y for y in sorted(set(revenue) & set(income), reverse=True)
              if (revenue[y] or 0) >= 1_000_000]
    if shared:
        year = shared[0]
        check("net_margin", (row.get("profitability") or {}).get("net"),
              income[year] / revenue[year] * 100, f"FY{year} net income / FY{year} revenue x 100")
    profitability = row.get("profitability") or {}
    goodwill, intangibles = row.get("goodwill"), row.get("intangibles")
    if equity is not None and goodwill is not None and intangibles is not None:
        tangible = equity - goodwill - intangibles
        check("profitability.net_tangible_assets", profitability.get("net_tangible_assets"),
              tangible, "common equity - goodwill - intangibles")
        profit_year = str(profitability.get("fiscal_year"))
        if tangible > 0 and income.get(profit_year) is not None:
            check("return_on_net_tangible_assets",
                  profitability.get("on_net_tangible_assets"),
                  income[profit_year] / tangible * 100,
                  f"FY{profit_year} net income / current net tangible assets x 100")
    average_equity = profitability.get("average_common_equity")
    profit_year = str(profitability.get("fiscal_year"))
    if average_equity is not None and average_equity > 0 and income.get(profit_year) is not None:
        check("return_on_equity", profitability.get("on_equity"),
              income[profit_year] / average_equity * 100,
              f"FY{profit_year} net income / average common equity x 100")
    combined_debt = row.get("debt")
    if equity is not None and equity > 0 and combined_debt is not None:
        check("debt_to_equity", row.get("debt_to_equity"), combined_debt / equity,
              "combined interest-bearing debt / common equity")
    if row.get("options") is not None and row.get("rsus") is None and shares:
        check("equity_awards", row.get("equity_awards"), row["options"],
              "options alone, no restricted stock on file")
    if row.get("options") is not None and row.get("rsus") is not None:
        check("equity_awards", row.get("equity_awards"), row["options"] + row["rsus"],
              "options + restricted stock")
    # The settled debt shown in the panel. A newer representation wins because mixing
    # dates is not conservative, it is incoherent; only representations struck
    # on the same date are reconciled by taking the larger.
    lt, st, total = row.get("long_term_debt"), row.get("short_term_debt"), row.get("total_debt")
    parts = sum(v for v in (lt, st) if v is not None)
    if row.get("debt") is not None and (total is not None or lt is not None or st is not None):
        sources = row.get("sources") or {}
        total_end = (sources.get("total_debt") or {}).get("end")
        part_ends = [
            (sources.get(name) or {}).get("end")
            for name, value in (("long_term_debt", lt), ("short_term_debt", st))
            if value is not None and (sources.get(name) or {}).get("end")
        ]
        parts_end = max(part_ends, default=None)
        if total is None:
            expected = parts
        elif total_end and parts_end and total_end != parts_end:
            expected = parts if parts_end > total_end else total
        else:
            expected = max(total, parts)
        check("debt", row["debt"], expected, "max(total-debt tag, long + short) at one date")
    return out


# What each figure is called on a printed balance sheet, and what it may be
# derived from where the company prints no such line. Coca-Cola states no "total
# liabilities" at all — it prints total equity and the identity closes the gap.
PRINTED = (
    ("total_assets", ("total assets",), None),
    ("current_assets", ("total current assets",), None),
    ("current_liabilities", ("total current liabilities",), None),
    ("total_liabilities", ("total liabilities",), ("total assets", "total equity")),
    ("goodwill", ("goodwill", "goodwill, net"), None),
    ("intangibles", ("intangible assets, net", "other intangible assets, net",
                     "intangible assets", "other intangibles, net",
                     "intangibles, net", "other assets, intangible, net"), None),
    ("noncontrolling_interest", ("noncontrolling interests", "noncontrolling interest",
                                 "total noncontrolling interests",
                                 "redeemable noncontrolling interests"), None),
)
# Every "total ..." form before any bare one. An income statement often opens with
# a bare "Revenues:" as the heading of the section that follows, and a heading row
# can carry a stray figure — Robinhood's read $2,628M against a $4,473M year.
PRINTED_INCOME = (
    ("revenue", ("total net revenues", "total net revenue", "total revenues",
                 # Authid prints gross "Revenues" above "Revenues, net"; the net
                 # line is the one its own XBRL tags and the one a reader wants
                 "revenues, net", "revenue, net",
                 # Phillips 66's sales line, beneath a total that adds equity
                 # earnings and disposal gains — neither of which is a sale
                 "sales and other operating revenues",
                 # Expand Energy totals to "Total revenues and other", which adds
                 # derivative gains to the sales line
                 "total revenues and other", "revenues and other income",
                 "total revenue", "total operating revenues", "total net sales",
                 "total revenues and other income", "net operating revenues",
                 "revenues and other income", "net revenues", "net sales",
                 "revenues", "sales")),
    ("gross_profit", ("gross profit", "gross profit (loss)", "gross margin")),
    # the parent's share first: Apollo prints consolidated net income of $5,401M
    # and $3,492M attributable to itself, and `NetIncomeLoss` is the second
    # The parent company by name first, then the after-preferred line, then the
    # consolidated one. Cohen & Steers calls the parent's share "attributable to
    # common stockholders" while Uniti uses that same phrase for the figure after
    # preferred dividends, so the label alone cannot separate them — but a line
    # naming the company outranks both wherever one exists.
    ("net_income", ("net income attributable to*", "net income (loss) attributable to*",
                    # "attributed to" is the same line under a different participle;
                    # AEP heads its own share "EARNINGS ATTRIBUTABLE TO AEP MEMBER"
                    "net income attributed to*", "net loss attributed to*",
                    "earnings attributable to*", "earnings attributed to*",
                    "net income (loss) attributed to*",
                    # utilities write "available to": Edison's parent line is
                    # "Net income available to Edison International common shareholders"
                    "net income available to*", "net income (loss) available to*",
                    "net earnings available to*",
                    "net earnings attributable to*", "net loss attributable to*",
                    # insurers write it this way; Markel's is "Net Income to Shareholders"
                    # small filers merge the two statements into one caption
                    "net loss and comprehensive loss", "net income and comprehensive income",
                    "net income (loss) and comprehensive income (loss)",
                    "net income to shareholders", "net earnings to shareholders",
                    "net income (loss) to shareholders",
                    # Cummins heads the parent's share "Cummins share of net income"
                    "*share of net income", "*share of net earnings",
                    "net income attributable to common stockholders",
                    "net income (loss) attributable to common shareholders",
                    "net loss attributable to common shareholders",
                    "net income", "net income (loss)", "net earnings", "net loss",
                    "consolidated net income")),
    # the printed per-share line: the only part of the earnings chain a statement
    # can confirm, since the trailing figure is stitched from quarters
    ("eps", ("diluted net income per share", "diluted earnings per share",
             "diluted net income (loss) per share", "diluted net loss per share",
             "net income per share diluted", "earnings per share diluted",
             "diluted income (loss) per share", "net income (loss) per share diluted",
             # Berkshire states one per-share line and names the shareholders in it
             "net earnings per share attributable to*", "net income per share attributable to*",
             "earnings per share attributable to*", "net earnings per share",
             "net income per share", "earnings per share",
             # Apple names the line simply "Diluted", under a unit suffix the
             # renderer adds; the bare word is only reached after every fuller form
             "diluted")),
    ("operating_income", ("total operating income", "operating income",
                          "operating income (loss)", "income from operations",
                          "operating profit", "operating income (expense)")),
)
FILING_TOLERANCE = 0.01     # the printed figure is rounded to the header's scale


def _the_finite_part_only(facts: dict, sources: dict, printed_values: list) -> bool:
    """Whether the printed intangibles line is the filer's own finite-lived figure."""
    source = sources.get("intangibles") or {}
    if "IntangibleAssetsNetExcludingGoodwill" not in (source.get("tag") or ""):
        return False
    finite = _at_period_end(facts, "us-gaap:FiniteLivedIntangibleAssetsNet", source.get("end"))
    if finite is None:
        return False
    return any(abs(finite - v) <= FILING_TOLERANCE * max(abs(finite), abs(v), 1e-9)
               for v in printed_values)


def _only_the_scale_differs(shown: float, printed: float) -> bool:
    """Whether the two are the same number under a different declared scale.

    A rendered statement states its own units in its header, and a small filer
    often leaves a template's "$ in Millions" above figures reported in whole
    dollars: ABVC heads its balance sheet that way and then prints cash of
    "$ 31,944", which at millions would be $31.9 trillion. The tagged values carry
    no such ambiguity, so where the panel and the page differ by exactly a
    thousand, a million or a billion it is the header that is wrong and the figure
    that agrees.
    """
    if not shown or not printed:
        return False
    ratio = abs(printed) / abs(shown)
    return any(abs(ratio - power) <= 0.01 * power or abs(ratio - 1 / power) <= 0.01 / power
               for power in (1e3, 1e6, 1e9))


def _absent_concept(tagged: dict, provenance_tag: str | None) -> bool:
    """Whether a plain concept the panel names is simply not on this statement."""
    if not provenance_tag or any(op in provenance_tag for op in (" - ", " + ")):
        return False                    # assembled figures have no single concept
    return provenance_tag.replace(":", "_") not in tagged


def _by_element(tagged: dict, provenance_tag: str | None, columns: list) -> list:
    """The printed values for the exact concept the panel's provenance names."""
    if not provenance_tag or not tagged:
        return []
    out = []
    for part in re.split(r" [-+] ", provenance_tag):
        key = part.strip().replace(":", "_")
        values = tagged.get(key)
        if values:
            out += [(key, values[col]) for col in columns
                    if col < len(values) and values[col] is not None]
    return out


def _element_row_is_incomplete(tagged: dict, provenance_tag: str | None,
                               statement_width: int) -> bool:
    """Whether the renderer linked a concept to fewer cells than the statement.

    EXDW's FY2025 balance sheet visibly prints both current and comparative
    intangibles, but the SEC-rendered element link covers only the comparative
    cell. Indexing that one value as column zero reverses the year.
    """
    if not provenance_tag or not tagged or statement_width <= 1:
        return False
    for part in re.split(r" [-+] ", provenance_tag):
        values = tagged.get(part.strip().replace(":", "_"))
        if (values and
                (len(values) < statement_width
                 or sum(value is not None for value in values) < statement_width)):
            return True
    return False


def _reconciled_operating_income(tagged: dict, source: dict,
                                 column: int) -> list[tuple[str, float]]:
    """Independently rebuild a derived operating-income statement subtotal.

    The extractor accepts gross profit less operating expenses only when the
    filed nonoperating lines bridge that subtotal exactly to pretax income. The
    payload records those component tags; verify both equations from the rendered
    statement rather than looking for an operating-income line that does not
    exist.
    """
    if "derived and reconciled" not in (source.get("concept") or "").lower():
        return []

    by_name: dict[str, list[float]] = {}
    for component in source.get("components") or []:
        tag = component.get("tag") or ""
        local = tag.rsplit(":", 1)[-1]
        by_name.setdefault(local, []).extend(
            float(value) for _, value in _by_element(tagged, tag, [column])
        )

    gross = by_name.get("GrossProfit") or []
    expenses = [
        *by_name.get("OperatingExpenses", []),
        *by_name.get("SellingGeneralAndAdministrativeExpense", []),
    ]
    pretax = [
        value for name, values in by_name.items()
        if "BeforeIncomeTax" in name
        for value in values
    ]
    aggregate = by_name.get("NonoperatingIncomeExpense") or []
    interest = by_name.get("InterestIncomeExpenseNonoperatingNet") or []
    other = by_name.get("OtherNonoperatingIncomeExpense") or []
    separate_interest_income = [
        *by_name.get("InvestmentIncomeInterest", []),
        *by_name.get("InterestIncomeNonoperating", []),
    ]
    separate_interest_expense = [
        *by_name.get("InterestExpenseNonoperating", []),
        *by_name.get("InterestExpense", []),
    ]
    research = [
        *by_name.get("ResearchAndDevelopmentExpenseExcludingAcquiredInProcessCost", []),
    ]
    restructuring = by_name.get("RestructuringCharges") or []

    def close(left: float, right: float) -> bool:
        return abs(left - right) <= FILING_TOLERANCE * max(
            abs(left), abs(right), 1e-9)

    out = []
    if "pretax less complete nonoperating lines" in (
            source.get("concept") or "").lower():
        selling = by_name.get("SellingGeneralAndAdministrativeExpense") or []
        for pretax_value in pretax:
            for income_value in separate_interest_income:
                for expense_value in separate_interest_expense:
                    for other_value in other:
                        # Rendered income statements present the three rows on an
                        # expense basis: income is parenthesized/negative and an
                        # expense is positive. Adding those printed values back to
                        # pretax therefore removes the complete nonoperating bridge.
                        operating = (pretax_value + income_value + expense_value
                                     + other_value)
                        for gross_value in gross:
                            for selling_value in selling:
                                for research_value in research:
                                    restructuring_values = restructuring or [0.0]
                                    for restructuring_value in restructuring_values:
                                        known_costs = (selling_value + research_value
                                                       + restructuring_value)
                                        residual = gross_value - operating - known_costs
                                        if (gross_value > 0 and residual >= 0
                                                and residual <= gross_value * 0.05):
                                            out.append((
                                                "tagged pretax less complete "
                                                "nonoperating lines", operating))
        return out

    for gross_value in gross:
        for expense_value in expenses:
            operating = gross_value - expense_value
            # SEC's rendered statement applies the presentation/calculation sign:
            # NIKE's Company Facts value for interest income is +50m while the
            # published expense row displays (50m), parsed here as -50m. Preserve
            # the filed magnitude and allow either statement orientation for each
            # bridge component.
            bridges = ([signed * value for value in aggregate for signed in (1, -1)]
                       if aggregate else
                       [a_sign * a + b_sign * b
                        for a in interest for b in other
                        for a_sign in (1, -1) for b_sign in (1, -1)])
            if any(close(operating + bridge, pretax_value)
                   for bridge in bridges for pretax_value in pretax):
                out.append(("tagged gross profit less operating expenses", operating))
    return out


def _read_statement(row: dict, edgar, kind: str, source_override: dict | None = None):
    """The published statement's rows and the column the panel's date belongs to.

    Not every filer prints the newest period first, and one emerging from Chapter 11
    prints successor and predecessor periods side by side, so the column is chosen
    by its own heading rather than by position.
    """
    source = source_override or (
        (row.get("sources") or {}).get(
            "total_assets" if kind == "balance_sheet" else "eps") or {})
    accn, end = source.get("accn"), source.get("end")
    if not accn:
        return (None, {}), None, None, "no provenance for the statement"
    bare, cik = accn.replace("-", ""), int(row["cik"])
    summary = edgar._get_text(statements.SUMMARY_URL.format(cik=cik, accn=bare))
    file = statements.find(summary, kind)
    if not file:
        # closed-end funds publish a statement of assets and liabilities, not a
        # balance sheet; nothing is wrong, there is simply nothing to compare
        return (None, {}), None, None, f"no {kind} rendered in {accn}"
    document = edgar._get_text(statements.REPORT_URL.format(cik=cik, accn=bare, file=file))
    printed, headings = statements.lines(document), statements.columns(document)
    tagged = statements.elements(document)
    # A rendered header sometimes carries more dates than the table has columns —
    # Great Elm's income statement heads four and states three, the extra one
    # repeating a year from a subtitle — and every column then reads one place off.
    # The rows are the authority on how many columns there are.
    width = max((len(v) for _, v in printed), default=0)
    if width and len(headings) > width:
        # A rendered header can repeat its dates across several rows, or carry one
        # from a subtitle: Nektar's balance sheet heads five for two columns and
        # Great Elm's income statement four for three. A statement prints its periods
        # newest first, so the columns are the first run of that many in descending
        # order — taking the first or the last few gets one of the two wrong.
        headings = next(
            (headings[i:i + width] for i in range(len(headings) - width + 1)
             if all(headings[j] > headings[j + 1] for j in range(i, i + width - 1))),
            headings[:width])
    if not printed:
        return (None, {}), None, None, f"{file} held no numbered rows"
    wanted = date.fromisoformat(end) if end else None
    # A rendered table can carry the same period twice — Great Wall's runs
    # 2025, 2024, 2025, 2024, two blocks side by side — and the figure may sit in
    # either. Every column bearing the date is a candidate.
    matching = [i for i, heading in enumerate(headings) if heading == wanted]
    if headings and wanted and not matching:
        return (None, {}), None, None, f"{end} is not among the printed columns {headings}"
    return (printed, tagged), matching or [0], headings, None


def against_filing(row: dict, edgar, facts: dict | None = None) -> list[tuple]:
    """Compare the displayed balance-sheet figures against the published statement.

    The only check here that does not share an ancestor with what it is checking:
    every other test compares one reading of the XBRL against another, and a
    mis-tagged fact passes them all. This one reads the document a person opens and
    asks whether the number on the page is the number on the panel.
    """
    sources = row.get("sources") or {}
    anchor_source = sources.get("total_assets") or {}
    try:
        (printed, tagged), wanted_columns, headings, why = _read_statement(
            row, edgar, "balance_sheet")
    except Exception as exc:
        return [("FILING?", "balance_sheet", None, None, f"could not read: {exc!r}"[:110])]
    if printed is None:
        return [("FILING?", "balance_sheet", None, None, why)]

    out = []
    facts = facts or {}
    ratio = _ratio(row)
    reports = {
        anchor_source.get("accn"): (
            (printed, tagged), wanted_columns, headings, why),
    }
    for field, phrases, identity in PRINTED:
        shown = row.get(field)
        if shown is None:
            continue
        # the same abstention the sourced check makes: where one tag carries both
        # goodwill and intangibles, the engine puts all of it in the second and
        # zeroes the first, and says so. Comparing the zero against the combined
        # line it names is comparing a bookkeeping choice against a figure.
        field_source = sources.get(field) or {}
        if "contained in" in (field_source.get("concept") or ""):
            continue
        # A snapshot can legitimately combine exact-date facts from different
        # filings. Verify each figure against the accession its own provenance
        # names, not whichever accession happened to supply total assets. FOXF's
        # later 10-Q reuses the intangibles tag for a narrower row and otherwise
        # makes its correct 10-K total look wrong.
        source_accn = field_source.get("accn")
        if source_accn not in reports:
            try:
                reports[source_accn] = _read_statement(
                    row, edgar, "balance_sheet", field_source)
            except Exception as exc:
                out.append(("FILING?", field, shown, None,
                            f"could not read source accession: {exc!r}"[:110]))
                continue
        ((field_printed, field_tagged), field_columns,
         field_headings, field_why) = reports[source_accn]
        if field_printed is None:
            out.append(("FILING?", field, shown, None, field_why))
            continue
        # each figure against the column of ITS OWN balance-sheet date: a filer may
        # carry one line from a later filing than another, and Fervent's current
        # assets are stated a quarter behind its total assets
        own = field_source.get("end")
        here = field_columns
        if own:
            here = [i for i, heading in enumerate(field_headings)
                    if heading.isoformat() == own]
            if not here:
                # The figure belongs to a balance sheet this filing does not print.
                # ProtoKinetix states current assets a year behind its total assets,
                # because both legs of a current ratio must come from one moment and
                # its current liabilities were last tagged then. Correct, disclosed
                # by the provenance, and not answerable from this document.
                out.append(("FILING?", field, shown, None,
                            f"stated at {own}, which this filing does not print"))
                continue
        # A statement can print the same caption twice — Creatd states "Total
        # Liabilities" as a zeroed section line and again as the real total — so the
        # question is whether the panel's figure is one of the values printed under
        # that caption, not whether it is the first of them.
        # The concept the panel names, looked up as the concept the statement tagged.
        # Labels were only ever a proxy for this: Apple prints its NON-CURRENT
        # intangibles under a caption reading like the whole, and Hercules its GROSS
        # ones, and no reading of the words separates those from a disagreement.
        exact = _by_element(field_tagged, field_source.get("tag"), here)
        if (not exact and field_tagged
                and _absent_concept(field_tagged, field_source.get("tag"))):
            # The statement does not state this concept at all, and a caption that
            # reads like it is a different figure: Apple prints
            # `aapl_...NoncurrentIntangibleAssets` under "Intangible assets, net" and
            # Hercules prints `FiniteLivedIntangibleAssetsGross` under "Intangible
            # assets". Falling back to the words is what turned those into
            # disagreements.
            out.append(("FILING?", field, shown, None,
                        "the statement tags no such concept; its nearest caption is "
                        "a different one"))
            continue
        # A malformed renderer can attach the element link to only one comparative
        # cell. Keep the exact concept first, but also admit the visible caption
        # when it independently contains the shown value (EXDW FY2025).
        labelled = [hit for col in here for hit in statements.all_matching(
            field_printed, *phrases, column=col)]
        options = exact + labelled
        scaled = [float(v) / (ratio if field == "shares" else 1) for _, v in options]
        note = f"printed as {options[0][0]!r}" if options else None
        if not scaled and identity:
            halves = [statements.value_for(field_printed, name, column=here[0])
                      for name in identity]
            if all(halves):
                scaled = [float(halves[0][1] - halves[1][1])]
                note = f"not printed; {identity[0]} - {identity[1]}"
        if not scaled:
            out.append(("FILING?", field, shown, None, "no matching line on the statement"))
            continue
        agree = [v for v in scaled if abs(shown - v)
                 <= FILING_TOLERANCE * max(abs(shown), abs(v), 1e-9)]
        if agree:
            out.append(("FILING-OK", field, shown, agree[0], note))
        elif field == "intangibles" and any(
                abs((shown + (row.get("goodwill") or 0)) - v)
                <= FILING_TOLERANCE * max(abs(shown + (row.get("goodwill") or 0)), abs(v), 1e-9)
                for v in scaled):
            # A caption reading "Intangible assets" is often the combined line.
            # Affinity Bancshares prints $17,984,000 against $17,200,000 of goodwill
            # and $765,000 of intangibles, and tangible book deducts the sum either
            # way — the split differs, the deduction does not.
            out.append(("FILING-OK", field, shown, shown, "printed combined with goodwill"))
        elif field == "intangibles" and _the_finite_part_only(facts, sources, scaled):
            # `IntangibleAssetsNetExcludingGoodwill` is finite-lived plus
            # indefinite-lived; a balance sheet often prints only the first under a
            # caption that reads like the whole. Apple's $25.4bn against a printed
            # $20.3bn is the $5.1bn of indefinite-lived assets, and tangible book
            # deducts both. Confirmed against the filer's own finite-lived tag
            # rather than assumed from the size of the gap.
            out.append(("FILING?", field, shown, scaled[0],
                        "the total of finite and indefinite intangibles; the printed "
                        "line states the finite part"))
        elif any(op in (field_source.get("tag") or "") for op in (" - ", " + ")):
            # An assembled figure is not the line the statement prints. Total
            # liabilities from assets-minus-equity necessarily contains the mezzanine
            # a balance sheet shows between the two — Crawford Capital's $176.5M of
            # shares subject to redemption sits there. And a summed one is wider than
            # any single caption: Nephros' intangibles are $302,000 of finite-lived
            # assets plus a $148,000 licence, and only the first is printed under
            # "Intangible assets, net" though tangible book must deduct both.
            out.append(("FILING?", field, shown, scaled[0],
                        "assembled from components; the printed line is one of them"))
        elif _element_row_is_incomplete(
                field_tagged, field_source.get("tag"), len(field_headings)):
            out.append(("FILING?", field, shown, scaled[0],
                        "the SEC-rendered element link covers fewer cells than the "
                        "statement and cannot identify this fiscal column"))
        elif any(_only_the_scale_differs(shown, v) for v in scaled):
            out.append(("FILING?", field, shown, scaled[0],
                        "the same figure under the scale the statement's header "
                        "declares, which its own numbers contradict"))
        else:
            out.append(("FILING", field, shown, scaled[0], note))
    return out


def _by_subtraction(printed, column: int, shown: float) -> bool:
    """Whether the panel's profit is the consolidated total less the minority's share.

    Read off the printed page, where both lines are visible, rather than derived from
    tags — the tagged version of this identity is unreliable (TKO files only the
    redeemable half of its minority interest), but the statement prints what it
    prints.
    """
    totals = statements.all_matching(printed, "net income", "net income (loss)",
                                     "net loss", "consolidated net income", column=column)
    minority = [values[column] for label, values in printed
                if re.search(r"noncontrolling|non-controlling|minority", label, re.I)
                and column < len(values)]
    for _, total in totals:
        for share in minority:
            for candidate in (float(total) - float(share), float(total) + float(share)):
                if abs(shown - candidate) <= FILING_TOLERANCE * max(
                        abs(shown), abs(candidate), 1e-9):
                    return True
    return False


def _by_fresh_start_periods(printed, headings: list[date], column: int,
                            phrases: tuple[str, ...], shown: float) -> bool:
    """Whether two same-year statement columns add to the displayed full year.

    Fresh-start accounting presents the predecessor and successor as separate
    columns even though an annual fact can state their combined fiscal-year
    result. Spirit's 2025 statement, for example, prints +$72.216m through
    March 12 beside -$2,832.669m from March 13 through year end; the annual-report
    total is -$2,760.453m. Accept only one adjacent, earlier same-calendar-year
    column and only the identical printed row label, so ordinary comparative
    columns cannot be combined opportunistically.
    """
    if not (0 <= column < len(headings)):
        return False
    neighbours = [
        other for other in (column - 1, column + 1)
        if (0 <= other < len(headings)
            and headings[other].year == headings[column].year
            and headings[other] < headings[column])
    ]
    if len(neighbours) != 1:
        return False
    other = neighbours[0]
    current = statements.all_matching(
        printed, *phrases, column=column, only_the_parent=True)
    earlier = statements.all_matching(
        printed, *phrases, column=other, only_the_parent=True)
    for label, value in current:
        for earlier_label, earlier_value in earlier:
            if label != earlier_label:
                continue
            combined = float(value) + float(earlier_value)
            if _agrees(shown, combined, label):
                return True
    return False


def _same_concept_in_another_filed_unit(facts: dict, source: dict,
                                        shown: float,
                                        printed_values: list[float]) -> bool:
    """Whether a 20-F filed this exact fact in two currencies/units.

    SEC's rendered statement chooses one presentation currency while Company
    Facts can carry the issuer's convenience translation as a second unit. A USD
    dashboard value and the same tagged CNY line are corroborating evidence, not
    a scale error. Require both numbers in the exact accession/context and in
    distinct units; a coincidental ratio is never enough.
    """
    tag_text = source.get("tag") or ""
    if any(op in tag_text for op in (" - ", " + ")) or ":" not in tag_text:
        return False
    namespace, tag = tag_text.split(":", 1)
    units = (facts.get("facts", {}).get(namespace, {}).get(tag) or {}).get(
        "units", {})

    def close(left: float, right: float) -> bool:
        return abs(left - right) <= FILING_TOLERANCE * max(
            abs(left), abs(right), 1e-9)

    matching: dict[str, list[float]] = {}
    for unit, entries in units.items():
        values = []
        for entry in entries:
            if ((not source.get("accn")
                 or entry.get("accn") == source.get("accn"))
                    and _same_end(entry, source.get("end"))
                    and _same_start(entry, source.get("start"))):
                values.append(float(entry["val"]))
        if values:
            matching[unit] = values
    shown_units = {unit for unit, values in matching.items()
                   if any(close(shown, value) for value in values)}
    printed_units = {unit for unit, values in matching.items()
                     if any(close(printed, value) for value in values
                            for printed in printed_values)}
    return bool(shown_units and printed_units and shown_units.isdisjoint(printed_units))


def _historical_income_source(facts: dict, source: dict, end: str,
                              shown: float) -> dict | None:
    """The annual filing that actually supplied one historical series value.

    The payload keeps one source record per series, for its newest value. Older
    years can originate in an earlier annual report that a newer filing does not
    repeat. Comparing such a year only with the newest rendered statement creates
    a false scale defect (AHII FY2012: $16,375 was compared with FY2013's $13).
    Locate the exact displayed value in raw Company Facts, then let the independent
    statement reader verify the filing that carried it.
    """
    tag_text = source.get("tag") or ""
    if any(op in tag_text for op in (" - ", " + ")) or ":" not in tag_text:
        return None
    namespace, tag = tag_text.split(":", 1)
    units = (facts.get("facts", {}).get(namespace, {}).get(tag) or {}).get(
        "units", {})

    candidates = []
    for entries in units.values():
        for entry in entries:
            if (entry.get("end") != end or "start" not in entry
                    or not _is_annual_form(entry.get("form") or "")):
                continue
            value = float(entry.get("val") or 0)
            if abs(shown - value) > FILING_TOLERANCE * max(
                    abs(shown), abs(value), 1e-9):
                continue
            if entry.get("accn"):
                candidates.append(entry)
    if not candidates:
        return None
    entry = max(candidates, key=lambda item: (
        item.get("filed", ""), item.get("accn", "")))
    return {
        **source,
        "accn": entry["accn"],
        "form": entry.get("form"),
        "start": entry.get("start"),
        "end": entry["end"],
    }


def against_income(row: dict, edgar, facts: dict | None = None) -> list[tuple]:
    """Every year the annual report prints, against the series the panel shows.

    A statement of operations carries two or three fiscal years side by side and the
    panel holds a series for each of revenue, profit, operating profit and earnings
    per share. Each printed column is checked against its own year rather than only
    the newest: three times the evidence for one request, and it reaches the history
    the ratio table is built from.

    Earnings per share needed this most. It is a printed line, and the trailing
    figure the P/E divides by is stitched from quarters and matches no line
    anywhere — the annual series is the only part of that chain a statement can
    confirm at all.
    """
    source = (row.get("sources") or {}).get("eps") or {}
    if not _is_annual_form(source.get("form") or ""):
        return []                       # only an annual report prints annual columns
    try:
        (printed, tagged), _, headings, why = _read_statement(row, edgar, "income")
    except Exception:
        return []
    if printed is None:
        return [("FILING?", "income", None, None, why)]

    facts = facts or {}
    series = {
        "revenue": row.get("annual_revenue") or {},
        "gross_profit": row.get("annual_gross_profit") or {},
        "net_income": row.get("annual_net_income") or {},
        "eps": row.get("annual_eps") or {},
        "operating_income": row.get("annual_operating_income") or {},
    }
    concepts = row.get("sources") or {}
    out = []
    # Which fiscal year each printed column IS, from the dates the panel already
    # carries. Guessing it from the heading fails for the retail convention — a year
    # ending 2026-02-01 is fiscal 2025 at Lululemon and Gap and Dollar General — and
    # SEC's own frame, which the engine honours, is the authority rather than the
    # month. Fifteen companies read as wrong for this alone.
    by_end = {v["end"]: y for y, v in (row.get("annual_ratios") or {}).items()
              if isinstance(v, dict) and v.get("end")}
    visited = set()
    for column, heading in enumerate(headings):
        year = by_end.get(heading.isoformat())
        if year is None or year in visited:
            continue                    # a column the panel holds no year for
        visited.add(year)
        # SEC's rendered report can expose both a quarter and the full year under
        # the same end date (AZTA/DCO), or repeat the same annual block (GWLL).
        # This audit asks whether the displayed annual value is present in any of
        # those same-dated columns and emits one result per fiscal year.
        columns = [i for i, candidate in enumerate(headings)
                   if by_end.get(candidate.isoformat()) == year]
        for field, phrases in PRINTED_INCOME:
            shown = series[field].get(year)
            if shown is None:
                continue
            field_source = concepts.get(field) or {}
            derived_operating = (
                field == "operating_income"
                and "derived and reconciled" in
                (field_source.get("concept") or "").lower()
            )
            # the parent-attribution guard is about whose profit a line states and
            # says nothing useful about a per-share figure, which it would exclude
            # outright for containing the words "per share"
            exact = (
                [hit for candidate in columns
                 for hit in _reconciled_operating_income(
                     tagged, field_source, candidate)]
                if derived_operating else
                _by_element(tagged, field_source.get("tag"), columns)
            )
            if derived_operating and not exact:
                out.append(("FILING?", f"FY{year} {field}", shown, None,
                            "the tagged subtotal components do not reconcile on "
                            "the rendered statement"))
                continue
            if not exact and tagged and _absent_concept(tagged, field_source.get("tag")):
                # The statement does not state this concept. New Mountain Finance is
                # a business development company and the panel carries its net
                # investment income per share, while its statement prints earnings
                # per share, which includes realised and unrealised gains. Two
                # different questions about the same year.
                out.append(("FILING?", f"FY{year} {field}", shown, None,
                            "the statement tags no such concept"))
                continue
            options = exact or [
                hit for candidate in columns
                for hit in statements.all_matching(
                    printed, *phrases, column=candidate,
                    only_the_parent=(field != "eps"), money_only=(field == "eps"))
            ]
            if any(_agrees(shown, float(v), label) for label, v in options):
                out.append(("FILING-OK", f"FY{year} {field}", shown, shown, None))
                continue
            # One source record represents the newest member of a serialized
            # series, not every historical year. If this value came from an older
            # annual filing, verify that exact accession before calling the newer
            # statement a contradiction.
            historical_source = _historical_income_source(
                facts, field_source, heading.isoformat(), shown)
            if (historical_source is not None
                    and historical_source.get("accn") != source.get("accn")):
                try:
                    ((historical_printed, historical_tagged), historical_columns,
                     _, historical_why) = _read_statement(
                        row, edgar, "income", historical_source)
                except Exception:
                    historical_printed, historical_tagged = None, {}
                    historical_columns, historical_why = [], None
                if historical_printed is not None:
                    matched_historical = False
                    for historical_column in historical_columns:
                        historical_exact = _by_element(
                            historical_tagged, field_source.get("tag"),
                            [historical_column])
                        historical_options = historical_exact or statements.all_matching(
                            historical_printed, *phrases,
                            column=historical_column,
                            only_the_parent=(field != "eps"),
                            money_only=(field == "eps"))
                        if any(_agrees(shown, float(value), label)
                               for label, value in historical_options):
                            out.append((
                                "FILING-OK", f"FY{year} {field}", shown, shown,
                                f"printed in source accession "
                                f"{historical_source['accn']}",
                            ))
                            matched_historical = True
                            break
                    if matched_historical:
                        continue
            period_source = {**field_source, "end": heading.isoformat()}
            # Historical series do not serialize per-year provenance. Locate the
            # displayed value among every filing for this exact period; a later
            # 20-F often repeats only its CNY columns while the original annual
            # report supplied the USD convenience translation shown by the UI.
            if heading.isoformat() != field_source.get("end"):
                period_source.pop("accn", None)
                period_source.pop("start", None)
            if _same_concept_in_another_filed_unit(
                    facts, period_source, shown, [float(v) for _, v in options]):
                out.append(("FILING?", f"FY{year} {field}", shown,
                            float(options[0][1]) if options else None,
                            "the same concept is filed in another currency/unit; "
                            "the rendered statement chose that presentation"))
                continue
            if (field == "net_income"
                    and any(_by_subtraction(printed, candidate, shown)
                            for candidate in columns)):
                out.append(("FILING-OK", f"FY{year} {field}", shown, shown, None))
                continue
            if (field == "net_income"
                    and any(_by_fresh_start_periods(
                        printed, headings, candidate, phrases, shown)
                            for candidate in columns)):
                out.append(("FILING-OK", f"FY{year} {field}", shown, shown,
                            "sum of predecessor and successor statement periods"))
                continue
            concept = (concepts.get(field) or {}).get("tag", "")
            if (field == "revenue" and "RevenueFromContractWithCustomer" in concept
                    and options and all("other" in label.lower() for label, _ in options)):
                out.append(("FILING?", f"FY{year} {field}", shown, None,
                            "tagged as revenue from contracts with customers; the "
                            "statement totals only to a line that adds other income"))
                continue
            if field == "net_income" and "AvailableToCommon" in concept:
                out.append(("FILING?", f"FY{year} {field}", shown, None,
                            "tagged as income available to the common, which the "
                            "statement does not print"))
                continue
            if not options:
                out.append(("FILING?", f"FY{year} {field}", shown, None, "no matching line"))
                continue
            label, value = options[0]
            if _only_the_scale_differs(shown, float(value)):
                out.append(("FILING?", f"FY{year} {field}", shown, float(value),
                            "the same figure under the scale the statement declares"))
                continue
            ratio = _ratio(row)
            if field == "eps" and ratio != 1 and abs(abs(shown / float(value)) - ratio) <= 0.02 * ratio:
                # A depositary receipt earns what its ordinary shares earn, times the
                # number it stands for. DBV Technologies' statement is per ordinary
                # share and the panel is per receipt, five to one.
                out.append(("FILING?", f"FY{year} {field}", shown, float(value),
                            f"per receipt, which is {ratio:g} ordinary shares"))
                continue
            split_value = next((float(candidate) for _, candidate in options
                                if field == "eps" and _split_since(
                                    facts, heading, shown, float(candidate))), None)
            if split_value is not None:
                out.append(("FILING?", f"FY{year} {field}", shown, split_value,
                            "split-adjusted; this filing predates the split"))
                continue
            if any(_only_the_scale_differs(shown, float(v)) for _, v in options):
                out.append(("FILING?", f"FY{year} {field}", shown, float(value),
                            "the same figure under the scale the statement declares"))
                continue
            if _restated_since(facts, field, heading, shown):
                out.append(("FILING?", f"FY{year} {field}", shown, float(value),
                            "restated after this filing, which prints the original"))
                continue
            if field == "eps" and (concepts.get(field) or {}).get("segments"):
                # A rendered statement may repeat the same EPS concept for several
                # classes.  Its definition link identifies the concept but not the
                # XBRL context/member, and `statements.elements` therefore cannot
                # tell Berkshire's Class A line from its Equivalent Class B line.
                # The provenance records that missing discriminator explicitly, so
                # report the page comparison as uncheckable instead of comparing the
                # selected class with whichever repeated row the renderer exposed.
                out.append(("FILING?", f"FY{year} {field}", shown, float(value),
                            "filed under a share-class dimension that the rendered "
                            "statement reader cannot distinguish"))
                continue
            out.append(("FILING", f"FY{year} {field}", shown, float(value),
                        f"no printed line matches; nearest is {label!r}"))
    return out


# What each series is tagged as, for asking whether a later filing revised it.
_CONCEPT_TAGS = {
    "revenue": ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax",
                "RevenueFromContractWithCustomerIncludingAssessedTax", "SalesRevenueNet",
                "Revenue", "RevenueFromContractsWithCustomers"),
    "net_income": ("NetIncomeLoss", "ProfitLoss",
                   "NetIncomeLossAvailableToCommonStockholdersBasic",
                   "ProfitLossAttributableToOwnersOfParent"),
    "eps": ("EarningsPerShareDiluted", "EarningsPerShareBasicAndDiluted",
            "IncomeLossFromContinuingOperationsPerDilutedShare",
            "DilutedEarningsLossPerShare", "BasicEarningsLossPerShare"),
    "operating_income": ("OperatingIncomeLoss", "ProfitLossFromOperatingActivities"),
}


def _split_since(facts: dict, heading, shown: float, printed: float) -> bool:
    """Whether the gap is a share split the panel has applied and the filing has not.

    Mueller Industries' 10-K prints $6.86 of diluted earnings for 2025 and the panel
    shows $3.43, because the company split two for one afterwards and every
    per-share figure was restated onto the new count. The evidence is the share
    count itself: for one period end the February filing states 111,179,750 and the
    July filing 222,359,500.
    """
    if not shown or not printed:
        return False
    factor = printed / shown
    # Either direction. A forward split divides the per-share figures the panel
    # carries and a reverse split multiplies them, and small companies do the
    # second far more often — Palatin's earnings are fifty times the printed
    # figure, Yarrow's fifty, Sunlands twelve.
    if abs(factor) < 1:
        factor = 1 / factor
    if not 1.5 <= abs(factor) <= 10000:
        return False
    # A split restates the whole series, so the evidence is looked for at any period
    # end the filer reports twice — not only at this column's. Mueller's doubled
    # count stands against 2025-12-27 and the panel adjusts 2023 and 2024 with it.
    by_end: dict[str, set] = {}
    for namespace, tags in (
        ("us-gaap", ("CommonStockSharesOutstanding",
                     "WeightedAverageNumberOfDilutedSharesOutstanding")),
        ("ifrs-full", ("NumberOfSharesOutstanding", "AdjustedWeightedAverageShares",
                       "WeightedAverageShares")),
    ):
        for tag in tags:
            for units in (facts.get("facts", {}).get(namespace, {}).get(tag) or {}).get("units", {}).values():
                for e in units:
                    value = float(e.get("val") or 0)
                    if value > 0 and e.get("end"):
                        by_end.setdefault(e["end"], set()).add(value)
    return any(abs(big / small - factor) <= 0.02 * factor
               for counts in by_end.values()
               for small in counts for big in counts if small)


def _filer_restated_per_share(facts: dict, filed: str, shown: float, printed: float) -> bool:
    """Whether the filer itself later restated a per-share period by this factor.

    Caspi's 1:30 reverse split shows in its own November 10-Q, which restates the
    September quarter's EPS from -1.22 to -36.54, while no share count is ever
    stated twice for one date. The filer's own restatement is the evidence."""
    if not shown or not printed or not filed:
        return False
    factor = printed / shown
    by_period: dict[tuple, list] = {}
    for namespace in ("us-gaap", "ifrs-full"):
        for tag, data in (facts.get("facts", {}).get(namespace) or {}).items():
            if "PerShare" not in tag:
                continue
            for units in (data.get("units") or {}).values():
                for e in units:
                    if e.get("val"):
                        by_period.setdefault((tag, e.get("start"), e.get("end")), []).append(
                            (e.get("filed", ""), float(e["val"])))
    for values in by_period.values():
        values.sort()
        for (_, old), (later, new) in zip(values, values[1:]):
            if later > filed and abs(old / new - factor) <= 0.02 * abs(factor):
                return True
    return False


def _restated_since(facts: dict, field: str, heading, shown: float) -> bool:
    """Whether the panel's figure is a later filing's revision of this one.

    An annual report prints the year as it stood when it was written. Berkshire
    restated 2016 revenue from $223.6bn to $215.1bn in its 2019 report, and
    Trans-American revised one year three times; the panel carries the latest, which
    is the restatement rule working exactly as intended. Reading an older statement
    then shows a real difference that is not a disagreement.

    Confirmed rather than assumed: the figure on the panel has to actually appear in
    a LATER filing for the same period.
    """
    end = heading.isoformat()
    for namespace in ("us-gaap", "ifrs-full"):
        for tag in _CONCEPT_TAGS.get(field, ()):
            for units in (facts.get("facts", {}).get(namespace, {}).get(tag) or {}).get("units", {}).values():
                for e in units:
                    if e.get("end") != end or "start" not in e:
                        continue
                    value = float(e["val"])
                    if abs(shown - value) <= FILING_TOLERANCE * max(abs(shown), abs(value), 1e-9):
                        return True
    return False


def _agrees(shown: float, printed_value: float, label: str) -> bool:
    """Whether the shown figure is the printed one, allowing for a loss stated as a
    magnitude under a caption that carries the sign."""
    if abs(shown - printed_value) <= FILING_TOLERANCE * max(
            abs(shown), abs(printed_value), 1e-9):
        return True
    return ("loss" in label.lower() and shown < 0
            and abs(abs(shown) - abs(printed_value))
            <= FILING_TOLERANCE * max(abs(shown), abs(printed_value), 1e-9))


# Cash-flow-statement components behind the explicitly labelled all-capex floor.
# Reported earnings comes from the income statement, so only these are read here.
CASH_FLOW = {
    "operating cash flow": (
        "us-gaap_NetCashProvidedByUsedInOperatingActivities",
        "us-gaap_NetCashProvidedByUsedInOperatingActivitiesContinuingOperations",
        "ifrs-full_CashFlowsFromUsedInOperatingActivities"),
    "+ depreciation & amortisation": (
        "us-gaap_DepreciationDepletionAndAmortization",
        "us-gaap_DepreciationAmortizationAndAccretionNet",
        "us-gaap_DepreciationAndAmortization",
        "us-gaap_DepreciationDepletionAndAmortizationExcludingAmortizationOfDeferredFinancingFeesAndDebtDiscounts",
        "fusb_DepreciationAndAmortizationOfPropertyPlantAndEquipmentAndComputerPrograms",
        "ifrs-full_AdjustmentsForDepreciationAndAmortisationExpense"),
    "- total capital expenditure": (
        "us-gaap_PaymentsToAcquirePropertyPlantAndEquipment",
        "us-gaap_PaymentsToAcquireProductiveAssets",
        "us-gaap_PaymentsToAcquireOtherPropertyPlantAndEquipment",
        "ifrs-full_PurchaseOfPropertyPlantAndEquipmentClassifiedAsInvestingActivities"),
}


def against_cash_flow(row: dict, edgar) -> list[tuple]:
    """The all-capex-floor components against the cash-flow statement."""
    earnings = row.get("owner_earnings") or {}
    components = dict(earnings.get("components") or [])
    components.update(dict(earnings.get("free_cash_flow_components") or []))
    if not components:
        return []
    try:
        (printed, tagged), _, headings, why = _read_statement(row, edgar, "cash_flow")
    except Exception:
        return []
    if printed is None:
        return [("FILING?", "all-capex evidence", None, None, why)]
    # the column for the year the figure was struck in, which is not always one the
    # filing prints: Berkshire's per-share provenance points at a 2017 report, and
    # its all-capex evidence is a recent year's
    year = str(earnings.get("fiscal_year"))
    # by the date the panel says that year ended, not by the calendar year the date
    # falls in: Walmart's fiscal 2025 ends 2026-01-31, and matching on the year
    # alone read its cash flow a year out
    ends = {str(y): v.get("end") for y, v in (row.get("annual_ratios") or {}).items()
            if isinstance(v, dict)}
    wanted = ends.get(year)
    columns = [i for i, heading in enumerate(headings) if heading.isoformat() == wanted]
    if not columns:
        return [("FILING?", "all-capex evidence", None, None,
                 f"FY{year} is not among this statement's columns")]

    out = []
    for name, concepts in CASH_FLOW.items():
        shown = components.get(name)
        if shown is None:
            continue
        values = [v for concept in concepts if concept in tagged
                  for col in columns if col < len(tagged[concept])
                  if tagged[concept][col] is not None
                  for v in (float(tagged[concept][col]),)]
        if not values:
            out.append(("FILING?", f"all-capex evidence {name}", shown, None,
                        "the statement tags no such concept"))
            continue
        # capital expenditure is a payment, so its sign is the filer's convention
        if any(abs(abs(shown) - abs(v)) <= FILING_TOLERANCE * max(abs(shown), abs(v), 1e-9)
               for v in values):
            out.append(("FILING-OK", f"all-capex evidence {name}", shown, shown, None))
        else:
            # A filer may tag several depreciation concepts of overlapping scope and
            # print one of them: Vistra states $1,986M of depreciation, depletion and
            # amortisation and $2,950M with accretion added, and accretion is not
            # depreciation. XPO's cash flow line includes $58M of intangible
            # amortisation the panel's element excludes. A choice of definition, and
            # the panel's is the narrower and more conservative one.
            out.append(("FILING?", f"all-capex evidence {name}", shown, values[0],
                        "the statement adds back a wider depreciation concept"))
    return out


def _one_moment(row: dict, facts: dict) -> list[tuple]:
    """Components struck at an older date THAN THE FILER HAS SINCE PUBLISHED.

    A balance sheet is one moment, but not every line is republished every quarter:
    Cohen & Steers tags its permanent minority interest quarterly and its redeemable
    half only in the 10-K, so a June total legitimately carries a December piece.
    Overstating a deduction from common equity is the conservative direction, and
    the provenance names both dates, so that case is disclosed rather than wrong.

    What is wrong is a component left behind when a newer value for the same
    concept exists — Energy Transfer's redeemable interest read $250M from December
    while $256M stood in the June filing under a renamed element. So the test is not
    "do the dates differ" but "did the filer already say something newer".
    """
    out = []
    currency = (row.get("reporting_currency") or row.get("currency") or "USD").upper()
    for name, source in (row.get("sources") or {}).items():
        parent = (source or {}).get("end")
        if not parent:
            continue
        for part in (source or {}).get("components") or ():
            end, tag = part.get("end"), (part.get("tag") or "")
            if not end or end >= parent:
                continue
            ns, _, bare = tag.partition(":")
            units = ((facts.get("facts", {}).get(ns or "us-gaap", {}).get(bare) or {})
                     .get("units", {}))
            # the piece's own unit: a yen filer's pieces are filed in JPY
            unit = part.get("unit") or (
                "shares" if name in ("shares", "options", "rsus", "cover_shares")
                else f"{currency}/shares" if name == "eps"
                else currency
            )
            entries = list(units.get(unit, ()))
            # only forms the engine itself reads. Cycurion's line of credit has a
            # newer figure, but it stands in an S-1 — a registration statement, not
            # a periodic report — and the engine deliberately reads neither, so its
            # 10-K figure is not superseded by anything it was ever going to see.
            newer = [e for e in entries if "start" not in e and e.get("end", "") > end
                     and _is_financial_form(e.get("form", ""))]
            if newer:
                out.append((name, parent, [f"a newer {bare} stands at {max(e['end'] for e in newer)}"]))
    return out


STALE_DAYS = 400   # an instant fact older than this against the balance sheet is missing
BALANCE_FIELDS = ("total_assets", "total_liabilities", "current_assets",
                  "current_liabilities", "goodwill", "intangibles", "long_term_debt",
                  "short_term_debt", "total_debt", "preferred_stock", "temporary_equity",
                  "noncontrolling_interest", "shares")


def _ends(source: dict | None) -> set[str]:
    """Every balance-sheet date a figure rests on: its own and each piece's."""
    source = source or {}
    pieces = source.get("components") or ()
    return {p["end"] for p in pieces if p.get("end")} or (
        {source["end"]} if source.get("end") else set())


def _one_date(row: dict) -> list[tuple]:
    """Inputs too old for the balance sheet.

    `_one_moment` asks whether the filer has said something newer for the same
    tag; a discontinued tag never has, so age against the balance sheet is
    checked on its own."""
    out = []
    sources = row.get("sources") or {}
    bsd = row.get("balance_sheet_date")
    if bsd:
        for name in BALANCE_FIELDS:
            if row.get(name) is None:
                continue
            for end in sorted(_ends(sources.get(name))):
                days = (date.fromisoformat(bsd[:10]) - date.fromisoformat(end)).days
                if days > STALE_DAYS:
                    out.append((name, bsd, [f"dated {end}, {days} days before the balance sheet"]))
    return out


def _mixed_dates(row: dict) -> list[tuple]:
    """Ratios whose inputs carry different dates inside the stale window.

    Informational: a 10-K debt line beside 10-Q current figures is how filers
    report, not an error. The note may name the dates instead."""
    out = []
    sources = row.get("sources") or {}
    senior = ("preferred_stock", "noncontrolling_interest", "temporary_equity")
    groups = (
        ("current_ratio", row.get("current_assets") is not None
         and bool(row.get("current_liabilities")),
         ("current_assets", "current_liabilities")),
        ("tbvps", row.get("tbvps") is not None,
         ("total_assets", "total_liabilities", "goodwill", "intangibles") + senior),
        ("ncavps", row.get("ncavps") is not None,
         ("current_assets", "total_liabilities") + senior),
    )
    for name, shown, fields in groups:
        if not shown:
            continue
        by_end = {}
        for field in fields:
            if row.get(field) is not None:
                for end in _ends(sources.get(field)):
                    by_end.setdefault(end, []).append(field)
        if len(by_end) > 1:
            out.append((name, max(by_end), ["inputs at more than one date: " + "; ".join(
                f"{', '.join(sorted(set(f)))} at {end}" for end, f in sorted(by_end.items()))]))
    return out


def _rounding_slack(numerator: float, denominator: float) -> float:
    """How far a ratio can move because its denominator was stored rounded.

    The engine divides an exact book value; the payload keeps it to four decimals.
    That is nothing for a $25 share and everything for a sub-penny one: Transportation
    and Logistics Systems' book value stores as $0.0016, which is $0.0016 give or take
    3%, and the ratio built on it inherits that.
    """
    if not denominator:
        return 0.0
    # Both inputs are serialized to four decimals. Normally the numerator term
    # is microscopic; for MVCO's $0.0011 historical price it is almost one cent
    # on the displayed multiple and cannot be ignored.
    numerator_error = 0.00005 / abs(denominator)
    denominator_error = abs(numerator / denominator) * (0.00005 / abs(denominator))
    continuous = numerator_error + denominator_error
    # A ratio exactly on a half-cent boundary can round either way once the hidden
    # fifth decimal of either serialized input is restored. TATT stores 5.3000 /
    # 8.4800 = 0.625, while the unrounded close lies just above it: 0.63 is valid
    # even though recomputing from the payload alone uses banker's rounding to 0.62.
    centre = round(numerator / denominator, 2)
    low = round((numerator - 0.00005) / (denominator + 0.00005), 2)
    high = round((numerator + 0.00005) / (denominator - 0.00005), 2)
    return max(continuous, abs(low - centre), abs(high - centre))


def _derived_series(row: dict) -> list[tuple]:
    """The ratio table and the chapter-13 statistics, against their own inputs.

    Nothing here needs a filing: every one of these is arithmetic on figures the
    statement checks have already confirmed. They had never been checked at all, and
    they are most of what a reader compares one company to another with — the
    per-year multiples in the table, and the growth and stability figures beneath
    it.
    """
    out = []

    def check(name, shown, expected, formula, slack=0.0):
        if shown is not None and expected is not None:
            out.append((name, shown, expected, formula, slack))

    earnings = row.get("owner_earnings") or {}
    component_map = dict(earnings.get("components") or [])
    parts = list(component_map.values())
    if parts and earnings.get("all_capex_floor") is not None:
        check("owner_earnings.all_capex_floor", earnings["all_capex_floor"], sum(parts),
              "reported earnings plus D&A less total capex")
    reported = (component_map.get("reported earnings available to common")
                if "reported earnings available to common" in component_map
                else component_map.get("reported earnings attributable to owners"))
    if reported is not None and earnings.get("maintenance_estimate") is not None:
        check("owner_earnings.maintenance_estimate", earnings["maintenance_estimate"],
              reported, "reported earnings when maintenance capex is assumed equal to D&A")
    cash_parts = [value for _, value in (earnings.get("free_cash_flow_components") or [])]
    if cash_parts and earnings.get("free_cash_flow") is not None:
        check("owner_earnings.free_cash_flow", earnings["free_cash_flow"],
              sum(cash_parts), "operating cash flow less total capex")
    reconciliation = earnings.get("fcf_reconciliation") or {}
    for method, detail in (reconciliation.get("methods") or {}).items():
        components = [value for _, value in (detail.get("components") or [])]
        if components and detail.get("value") is not None:
            check(f"owner_earnings.fcf_reconciliation.{method}", detail["value"],
                  sum(components), detail.get("formula") or "sum of displayed components")
    methods = list((reconciliation.get("methods") or {}).values())
    method_values = [method.get("value") for method in methods
                     if method.get("value") is not None]
    if len(method_values) == 3:
        check("owner_earnings.fcf_reconciliation.spread", reconciliation.get("spread"),
              max(method_values) - min(method_values), "maximum method less minimum method")
    capital = earnings.get("invested_capital")
    capital_evidence = earnings.get("invested_capital_evidence") or {}
    beginning = (capital_evidence.get("beginning") or {}).get("value")
    ending = (capital_evidence.get("ending") or {}).get("value")
    if beginning is not None and ending is not None:
        check("owner_earnings.invested_capital", capital,
              (beginning + ending) / 2,
              "average of exact beginning and ending invested capital")
    ntoa = earnings.get("average_net_tangible_operating_assets")
    ntoa_evidence = earnings.get("net_tangible_operating_assets_evidence") or {}
    ntoa_beginning = (ntoa_evidence.get("beginning") or {}).get("value")
    ntoa_ending = (ntoa_evidence.get("ending") or {}).get("value")
    if ntoa_beginning is not None and ntoa_ending is not None:
        check("owner_earnings.average_net_tangible_operating_assets", ntoa,
              (ntoa_beginning + ntoa_ending) / 2,
              "average of exact beginning and ending net tangible operating assets")
    lease_neutral_ntoa = earnings.get(
        "average_lease_neutral_net_tangible_operating_assets")
    lease_neutral_evidence = (
        earnings.get("lease_neutral_net_tangible_operating_assets_evidence") or {})
    lease_neutral_beginning = (
        lease_neutral_evidence.get("beginning") or {}).get("value")
    lease_neutral_ending = (
        lease_neutral_evidence.get("ending") or {}).get("value")
    if lease_neutral_beginning is not None and lease_neutral_ending is not None:
        check("owner_earnings.average_lease_neutral_net_tangible_operating_assets",
              lease_neutral_ntoa,
              (lease_neutral_beginning + lease_neutral_ending) / 2,
              "average of exact beginning and ending lease-neutral NTOA")
    if earnings.get("all_capex_return") is not None and capital:
        check("owner_earnings.all_capex_return", earnings["all_capex_return"],
              earnings["all_capex_floor"] / capital * 100,
              "all-capex floor over invested capital")
    if earnings.get("maintenance_estimate_return") is not None and capital:
        check("owner_earnings.maintenance_estimate_return",
              earnings["maintenance_estimate_return"],
              earnings["maintenance_estimate"] / capital * 100,
              "maintenance≈D&A estimate over invested capital")
    for field, deduction, formula in (
        ("free_cash_flow_after_stock_compensation", "stock_compensation",
         "free cash flow less stock compensation"),
        ("free_cash_flow_after_acquisitions", "cash_acquisitions",
         "free cash flow less cash acquisitions"),
        ("expanded_free_cash_flow", "capitalized_intangible_investment",
         "free cash flow less capitalized software and intangible investment"),
    ):
        if (earnings.get(field) is not None and earnings.get("free_cash_flow") is not None
                and earnings.get(deduction) is not None):
            check(f"owner_earnings.{field}", earnings[field],
                  earnings["free_cash_flow"] - abs(earnings[deduction]), formula)
    if (earnings.get("nopat_roic") is not None and earnings.get("nopat") is not None
            and capital):
        check("owner_earnings.nopat_roic", earnings["nopat_roic"],
              earnings["nopat"] / capital * 100,
              "NOPAT over average invested capital")
    if earnings.get("ronta") is not None and earnings.get("nopat") is not None and ntoa:
        check("owner_earnings.ronta", earnings["ronta"],
              earnings["nopat"] / ntoa * 100,
              "NOPAT over average net tangible operating assets")
    if (earnings.get("lease_neutral_ronta") is not None
            and earnings.get("nopat") is not None and lease_neutral_ntoa):
        check("owner_earnings.lease_neutral_ronta",
              earnings["lease_neutral_ronta"],
              earnings["nopat"] / lease_neutral_ntoa * 100,
              "NOPAT over average lease-neutral net tangible operating assets")
    for year, cell in (earnings.get("annual_per_share") or {}).items():
        if not isinstance(cell, dict):
            continue
        bridge = cell.get("cash_flow_bridge") or {}

        def bridge_value(name):
            point = bridge.get(name)
            if isinstance(point, dict):       # engine <=117 compatibility
                return point.get("value")
            if isinstance(point, list):
                return point[0] if point else None
            return point if isinstance(point, (int, float)) else None

        net_income = bridge_value("net_income")
        depreciation = bridge_value("depreciation_and_amortisation")
        stock_compensation = bridge_value("stock_compensation")
        other_adjustments = bridge_value("other_operating_cash_flow_adjustments")
        working_capital = bridge_value("working_capital_cash_effect")
        operating_cash = bridge_value("operating_cash_flow")
        if all(value is not None for value in (
                net_income, depreciation, other_adjustments, operating_cash)):
            check(f"owner_earnings.annual_per_share.{year}.cash_flow_bridge."
                  "operating_cash_flow", operating_cash,
                  net_income + depreciation + (stock_compensation or 0)
                  + other_adjustments + (working_capital or 0),
                  "net income + D&A + separately filed SBC + other residual "
                  "+ working-capital cash effect")
        capex = bridge_value("total_capital_expenditure")
        free_cash_flow = bridge_value("free_cash_flow")
        if operating_cash is not None and capex is not None and free_cash_flow is not None:
            check(f"owner_earnings.annual_per_share.{year}.cash_flow_bridge."
                  "free_cash_flow", free_cash_flow, operating_cash - capex,
                  "operating cash flow less cash capital expenditure")
        shares = cell.get("diluted_shares")
        for total_key, share_key, label in (
            ("all_capex_floor", "all_capex_floor_per_share", "all-capex floor"),
            ("maintenance_estimate", "maintenance_estimate_per_share",
             "maintenance≈D&A estimate"),
            ("free_cash_flow", "free_cash_flow_per_share", "free cash flow"),
            ("free_cash_flow_after_stock_compensation",
             "free_cash_flow_after_stock_compensation_per_share",
             "free cash flow after stock compensation"),
            ("free_cash_flow_after_acquisitions",
             "free_cash_flow_after_acquisitions_per_share",
             "free cash flow after acquisitions"),
            ("expanded_free_cash_flow", "expanded_free_cash_flow_per_share",
             "expanded free cash flow"),
        ):
            total = cell.get(total_key)
            if total is not None and shares:
                check(f"owner_earnings.annual_per_share.{year}.{share_key}",
                      cell.get(share_key), total / shares,
                      f"{label} over diluted weighted shares")

    for year, cell in (row.get("annual_ratios") or {}).items():
        if not isinstance(cell, dict):
            continue
        price, book = cell.get("price"), cell.get("bvps")
        if price and book:
            check(f"annual_ratios.{year}.pb", cell.get("pb"), round(price / book, 2),
                  "that year's price over that year's book value per share",
                  _rounding_slack(price, book))
        tangible = cell.get("tbvps")
        if price and tangible and tangible > 0:
            check(f"annual_ratios.{year}.ptbv", cell.get("ptbv"), round(price / tangible, 2),
                  "that year's price over its tangible book value per share",
                  _rounding_slack(price, tangible))
        sales = cell.get("sps")
        if price and sales and sales > 0:
            check(f"annual_ratios.{year}.ps", cell.get("ps"), round(price / sales, 2),
                  "that year's price over its revenue per share",
                  _rounding_slack(price, sales))
        revenue = (row.get("annual_revenue") or {}).get(year)
        gross_profit = (row.get("annual_gross_profit") or {}).get(year)
        income = (row.get("annual_net_income") or {}).get(year)
        if revenue is not None:
            check(f"annual_ratios.{year}.revenue", cell.get("revenue"), revenue,
                  "that year's reported revenue")
        if revenue and gross_profit is not None:
            check(f"annual_ratios.{year}.gross_margin", cell.get("gross_margin"),
                  gross_profit / revenue * 100,
                  "that year's gross profit over revenue")
        if revenue and income is not None:
            check(f"annual_ratios.{year}.net_margin", cell.get("net_margin"),
                  round(income / revenue * 100, 4), "that year's profit over its sales")
        net_tangible_assets = cell.get("net_tangible_assets")
        if net_tangible_assets is not None and net_tangible_assets > 0 and income is not None:
            check(f"annual_ratios.{year}.return_on_net_tangible_assets",
                  cell.get("return_on_net_tangible_assets"),
                  income / net_tangible_assets * 100,
                  "that year's profit over its net tangible assets")
        average_equity = cell.get("average_common_equity")
        if average_equity is not None and average_equity > 0 and income is not None:
            check(f"annual_ratios.{year}.return_on_equity",
                  cell.get("return_on_equity"), income / average_equity * 100,
                  "that year's profit over average common equity")
        common_equity, combined_debt = (cell.get("common_equity"),
                                        cell.get("combined_debt"))
        if common_equity is not None and common_equity > 0 and combined_debt is not None:
            check(f"annual_ratios.{year}.debt_to_equity", cell.get("debt_to_equity"),
                  combined_debt / common_equity,
                  "that year's combined interest-bearing debt over common equity")
        operating_income = cell.get("operating_income_for_nopat")
        tax_rate = cell.get("normalized_tax_rate")
        nopat = cell.get("nopat")
        if operating_income is not None and tax_rate is not None:
            check(f"annual_ratios.{year}.nopat", nopat,
                  operating_income * (1 - tax_rate / 100),
                  "operating income x (1 - normalized effective tax rate)")
        evidence = cell.get("operating_return_evidence") or {}
        for field, beginning_key, ending_key, label in (
            ("invested_capital", "invested_capital_beginning",
             "invested_capital_ending", "cash-excluded invested capital"),
            ("capital_including_cash", "capital_including_cash_beginning",
             "capital_including_cash_ending", "capital including cash"),
            ("average_net_tangible_operating_assets",
             "net_tangible_operating_assets_beginning",
             "net_tangible_operating_assets_ending",
             "net tangible operating assets"),
            ("average_lease_neutral_net_tangible_operating_assets",
             "lease_neutral_net_tangible_operating_assets_beginning",
             "lease_neutral_net_tangible_operating_assets_ending",
             "lease-neutral net tangible operating assets"),
        ):
            beginning = (evidence.get(beginning_key) or {}).get("value")
            ending = (evidence.get(ending_key) or {}).get("value")
            if (cell.get(field) is not None
                    and beginning is not None and ending is not None):
                check(f"annual_ratios.{year}.{field}", cell.get(field),
                      (beginning + ending) / 2,
                      f"average beginning and ending {label}")
        for field, denominator, label in (
            ("nopat_roic", cell.get("invested_capital"),
             "NOPAT over average cash-excluded invested capital"),
            ("nopat_return_including_cash", cell.get("capital_including_cash"),
             "NOPAT over average capital including cash"),
            ("ronta", cell.get("average_net_tangible_operating_assets"),
             "NOPAT over average net tangible operating assets"),
            ("lease_neutral_ronta",
             cell.get("average_lease_neutral_net_tangible_operating_assets"),
             "NOPAT over average lease-neutral net tangible operating assets"),
        ):
            if nopat is not None and denominator is not None and denominator > 0:
                check(f"annual_ratios.{year}.{field}", cell.get(field),
                      nopat / denominator * 100, label)

    estimate = row.get("operating_returns_estimate") or {}
    if estimate:
        assumptions = set(estimate.get("operating_return_assumptions") or ())
        allowed = {
            "short_term_investments", "noncurrent_investments",
            "goodwill", "intangibles",
        }
        strict = row.get("operating_returns") or {}
        check("operating_returns_estimate.status_guard",
              int(estimate.get("status") == "CONSERVATIVE_LOWER_BOUND"), 1,
              "the estimate is explicitly segregated from reported returns")
        check("operating_returns_estimate.assumption_guard",
              int(bool(assumptions) and assumptions <= allowed), 1,
              "only absent optional denominator deductions may be bounded at zero")
        check("operating_returns_estimate.strict_gap_guard",
              int(any(strict.get(field) is None and estimate.get(field) is not None
                      for field in ("nopat_roic", "ronta"))), 1,
              "an estimate is published only when it fills a strict ROIC/RONTA gap")
        check("operating_returns_estimate.positive_guard",
              int(all((estimate.get(field) or 0) > 0
                      for field in ("nopat", "nopat_roic", "ronta"))), 1,
              "a zero deduction is a lower bound only for a positive return")
        operating_income = estimate.get("operating_income_for_nopat")
        tax_rate = estimate.get("normalized_tax_rate")
        nopat = estimate.get("nopat")
        if operating_income is not None and tax_rate is not None:
            check("operating_returns_estimate.nopat", nopat,
                  operating_income * (1 - tax_rate / 100),
                  "operating income x (1 - normalized effective tax rate)")
        invested = estimate.get("invested_capital")
        capital_including_cash = estimate.get("capital_including_cash")
        if invested is not None and capital_including_cash is not None:
            check("operating_returns_estimate.denominator_floor_guard",
                  int(invested >= capital_including_cash * 0.02), 1,
                  "cash-excluded invested capital is at least 2% of capital including cash")
        for field, denominator, label in (
            ("nopat_roic", invested,
             "NOPAT over conservatively bounded average invested capital"),
            ("ronta", estimate.get("average_net_tangible_operating_assets"),
             "NOPAT over conservatively bounded average NTOA"),
            ("lease_neutral_ronta",
             estimate.get("average_lease_neutral_net_tangible_operating_assets"),
             "NOPAT over conservatively bounded average lease-neutral NTOA"),
        ):
            if nopat is not None and denominator is not None and denominator > 0:
                check(f"operating_returns_estimate.{field}", estimate.get(field),
                      nopat / denominator * 100, label)
        if strict.get("nopat") is not None:
            check("operating_returns_estimate.nopat_matches_strict", nopat,
                  strict["nopat"],
                  "the estimate changes denominator deductions, never NOPAT")

    quality = row.get("return_quality_assumption") or {}
    if quality:
        check("return_quality_assumption.status_guard",
              int(quality.get("status") in {"APPLIED", "UNAVAILABLE"}), 1,
              "the Return Quality overlay declares whether assumption mode ran")
        if quality.get("status") == "APPLIED":
            by_input = quality.get("input_assumptions") or {}
            disclosed = {
                assumption
                for assumptions in by_input.values()
                for assumption in (assumptions or ())
            }
            check("return_quality_assumption.disclosure_guard",
                  int(disclosed == set(quality.get("applied") or ())), 1,
                  "every zero substitution is assigned to an affected score input")
            check("return_quality_assumption.roe_strict_guard",
                  int(not (by_input.get("roe") or ())), 1,
                  "ROE remains filing-strict because the ratio table does not invent it")
            strict_returns = row.get("operating_returns") or {}
            comparisons = (
                ("roe", quality.get("roe"),
                 (row.get("profitability") or {}).get("on_equity")),
                ("nopat_roic", quality.get("nopat_roic"),
                 strict_returns.get("nopat_roic")),
                ("ronta", quality.get("ronta"), strict_returns.get("ronta")),
                ("debt_to_equity", quality.get("debt_to_equity"),
                 row.get("debt_to_equity")),
            )
            for field, shown, strict_value in comparisons:
                if strict_value is not None and not (by_input.get(field) or ()):
                    check(f"return_quality_assumption.{field}.strict_match",
                          shown, strict_value,
                          "an input with no substitution matches the strict calculation")
    return out


# One of each shape the engine has to handle, so a pass means something: a
# December mega-cap, a June filer, a financial, a REIT, a depositary receipt, a
# dual-class, a loss-maker, a partnership, a small cap, a recent listing.
SPREAD = ("KO", "MSFT", "JPM", "O", "ZLAB", "GOOGL", "RIVN", "ET", "EML", "AAPL", "JNJ", "FUSB",
          "BRK-B", "PG", "XOM", "UNH", "T", "F", "PLTR", "MKL", "NKE", "ORCL")


def audit(rows: list[dict], cache: Path, quiet: bool = False, edgar=None) -> dict:
    totals = {"sourced_ok": 0, "sourced_bad": 0, "derived_ok": 0, "derived_bad": 0,
              "unchecked": 0, "mixed_dates": 0, "filing_ok": 0, "filing_bad": 0,
              "filing_unknown": 0, "mixed_info": 0}
    problems = []
    uncheckable = []
    for row in rows:
        facts = _facts(row["cik"], cache)
        sources = row.get("sources") or {}
        lines = []
        annual_eps = row.get("annual_eps") or {}
        newest_eps = (("annual_eps", annual_eps[max(annual_eps, key=int)], "eps")
                      if annual_eps else None)
        sourced = [(field, _payload_field(row, field), key) for field, key in SOURCED]
        for field, shown, key in sourced + ([newest_eps] if newest_eps else []):
            source = sources.get(key)
            if shown is None:
                continue
            # HCA's goodwill tag died in 2011, so the engine carries the whole
            # combined intangibles line as intangibles and sets goodwill to 0 — the
            # provenance says so in as many words. The pair is what tangible book
            # deducts, so the pair is what must equal the combined filed line.
            if "contained in" in (source or {}).get("concept", ""):
                field = f"{field} + intangibles" if field == "goodwill" else field
                shown = (row.get("goodwill") or 0) + (row.get("intangibles") or 0)
            if not source or not source.get("accn"):
                totals["unchecked"] += 1
                lines.append(("UNCHECKED", field, shown, None, "no provenance recorded"))
                continue
            ns, _, bare = (source.get("tag") or "").partition(":")
            ratio = _ratio(row) if field in ("shares", "cover_shares") else 1
            candidates = [v / ratio for v in _source_values(facts, source)]
            if field == "annual_eps":
                # a receipt's earnings are the ordinary share's times the ratio
                candidates += [v * _ratio(row) for v in candidates if _ratio(row) != 1]
                # a disclosed correction of a sign the filer tagged backwards
                if "sign corrected" in source.get("concept", ""):
                    candidates += [-v for v in candidates]
            if not candidates:                      # a derived or summed provenance
                one = _fact_in_filing(facts, source)
                candidates = [] if one is None else [one / ratio]
            filed = next((v for v in candidates if _close(shown, v)),
                         candidates[0] if candidates else None)
            if filed is None:
                totals["unchecked"] += 1
                lines.append(("UNCHECKED", field, shown, None,
                              f"{source['tag']} @ {source['accn']} not in the cached filing"))
            elif _close(shown, filed) or (
                    field == "annual_eps" and (
                        _split_since(facts, None, shown, filed)
                        or _filer_restated_per_share(facts, source.get("filed"), shown, filed))):
                totals["sourced_ok"] += 1
            else:
                totals["sourced_bad"] += 1
                lines.append(("SOURCED", field, shown, filed,
                              f"{source['tag']} {source['end']} {source['accn']}"))
        # Each yearly dividend figure against the exact filing context it names.
        # Per-share figures may sit on a later split or receipt basis than the
        # filing, exactly as EPS does; dividends paid never moves.
        for field, series_key in (("annual_dividends_per_share", "per_share"),
                                  ("annual_dividends_paid", "paid")):
            year_sources = (row.get("dividend_sources") or {}).get(series_key) or {}
            for year, shown in (row.get(field) or {}).items():
                source = year_sources.get(year)
                filed = (_fact_in_filing(facts, source)
                         if source and source.get("accn") else None)
                name = f"{field}[{year}]"
                if filed is None:
                    totals["unchecked"] += 1
                    lines.append(("UNCHECKED", name, shown, None,
                                  "dividend provenance not in the cached filing"))
                elif series_key == "paid" and _close(shown, filed):
                    totals["sourced_ok"] += 1
                elif series_key == "per_share" and (
                        _close(shown, filed * _ratio(row))
                        or _split_since(facts, None, shown, filed)
                        or _filer_restated_per_share(facts, source.get("filed"), shown, filed)):
                    totals["sourced_ok"] += 1
                else:
                    totals["sourced_bad"] += 1
                    lines.append(("SOURCED", name, shown, filed,
                                  f"{source['tag']} {source['end']} {source['accn']}"))
        for name, shown, expected, formula, *slack in _identities(row) + _derived_series(row):
            if _close(shown, expected, slack[0] if slack else 0.0):
                totals["derived_ok"] += 1
            else:
                totals["derived_bad"] += 1
                lines.append(("DERIVED", name, shown, expected, formula))
        for name, parent, stale in _one_moment(row, facts) + _one_date(row):
            totals["mixed_dates"] = totals.get("mixed_dates", 0) + 1
            lines.append(("ONE-DATE", name, parent, None,
                          "; ".join(stale)))
        for name, parent, dates in _mixed_dates(row):
            totals["mixed_info"] += 1
            lines.append(("DATES", name, parent, None, "; ".join(dates)))
        if edgar is not None:
            for line in (against_filing(row, edgar, facts)
                         + against_income(row, edgar, facts)
                         + against_cash_flow(row, edgar)):
                bucket = {"FILING": "filing_bad", "FILING-OK": "filing_ok"}.get(
                    line[0], "filing_unknown")
                totals[bucket] += 1
                if line[0] != "FILING-OK":       # matches are counted, not printed
                    lines.append(line)
        bad = [ln for ln in lines if ln[0] not in ("UNCHECKED", "FILING?", "DATES")]
        uncheckable.extend((row["ticker"], line) for line in lines
                           if line[0] == "UNCHECKED")
        if bad:
            problems.append((row["ticker"], bad))
        if not quiet or bad:
            mark = "FAIL" if bad else "ok"
            print(f"  {row['ticker']:8s} {mark}")
            for kind, name, shown, expected, why in (bad if quiet else lines):
                print(f"      {kind:9s} {name:16s} shows {shown!r} "
                      f"{'vs ' + repr(round(expected, 4)) if expected is not None else ''}   {why}")
    return {"totals": totals, "problems": problems,
            "uncheckable": uncheckable}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ticker", help="comma-separated, instead of the standard spread")
    ap.add_argument("--all", action="store_true",
                    help="audit every company in the selected UI payload")
    ap.add_argument("--sample", type=int, help="this many companies at random")
    ap.add_argument("--seed", type=int, default=0,
                    help="which random sample: the same seed always draws the same "
                         "companies, so a run is reproducible and a new seed covers new ground")
    ap.add_argument("--quiet", action="store_true", help="only the failures")
    ap.add_argument("--show-unchecked", action="store_true",
                    help="list values that the payload cannot independently substantiate")
    ap.add_argument("--filings", action="store_true",
                    help="also read each company's published statements (network)")
    ap.add_argument("--dashboard", type=Path, default=Path(DASHBOARD_JSON),
                    help="UI payload to audit without replacing the shipped dashboard")
    args = ap.parse_args(argv)

    everything = json.loads(args.dashboard.read_text())["rows"]
    by_ticker = {r["ticker"]: r for r in everything if r.get("ticker")}
    if args.ticker:
        asked = [t.strip().upper() for t in args.ticker.split(",") if t.strip()]
        unknown = [t for t in asked if t not in by_ticker]
        if unknown:
            print(f"not in the payload: {', '.join(unknown)}")
            return 2
        wanted = [by_ticker[t] for t in asked]
    elif args.all:
        wanted = everything
    elif args.sample:
        import random
        random.seed(args.seed)
        wanted = random.sample(everything, min(args.sample, len(everything)))
    else:
        wanted = [by_ticker[t] for t in SPREAD if t in by_ticker]

    print(f"auditing {len(wanted)} companies\n")
    edgar = EdgarClient()
    result = audit(wanted, Path(edgar.cache_dir), args.quiet, edgar if args.filings else None)
    t = result["totals"]
    print(f"\n  values matching the filing they name : {t['sourced_ok']} ok, {t['sourced_bad']} wrong")
    print(f"  figures matching their own arithmetic: {t['derived_ok']} ok, {t['derived_bad']} wrong")
    print(f"  stale or superseded inputs           : {t['mixed_dates']}")
    print(f"  ratios with inputs at several dates  : {t.get('mixed_info', 0)} (informational)")
    print(f"  matching the published statement     : {t['filing_ok']} ok, {t['filing_bad']} wrong"
          f" ({t['filing_unknown']} lines not printed)")
    print(f"  not checkable from the payload       : {t['unchecked']}")
    if args.show_unchecked and result.get("uncheckable"):
        print("\n  uncheckable values:")
        for ticker, (_, field, shown, _, why) in result["uncheckable"]:
            print(f"    {ticker:8s} {field}: {shown!r} ({why})")
    if result["problems"]:
        print(f"\n  {len(result['problems'])} companies with at least one defect: "
              + ", ".join(t for t, _ in result["problems"]))
    return 1 if result["problems"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
