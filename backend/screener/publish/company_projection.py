"""Build display/query fields at publication, over the complete eligible release.

Inputs are JSON display rows already enriched by the existing financial engine.
These projections never replace reported observations or export-settled figures.
Request handlers read the stored projections; they must not rank a result page.
"""
from __future__ import annotations

from bisect import bisect_right
from math import isfinite
from typing import Any, Iterable, Mapping, Sequence


PROJECTION_REVISION = 1
# Row fields set by the current quote and exchange rate (sync._set_quote, sync._set_fx_records,
# sync.apply_price, price statistics, and the projection's market values). They live only in the
# market table; a release stores the rest. Fiscal-year multiples (annual_ratios) are priced from
# past closes and past rates, so they stay in the release.
MARKET_FIELDS = frozenset({
    "price", "price_asof", "price_session", "market_state", "market_timezone", "market_state_asof", "price_source",
    "quote_refresh_warning", "fx", "valuation_fx", "fx_warning", "price_reporting_currency",
    "pe", "ptbv", "dividend_yield", "price_stats",
    "mcap", "mcapUsd", "priceUsd", "netNet", "pncav", "pe3", "dividendYield",
})


def split_market(row: Mapping[str, Any] | None) -> tuple[dict | None, dict | None]:
    """(price-free fields, market fields) of one row; (None, None) for no row."""
    if row is None:
        return None, None
    return ({key: value for key, value in row.items() if key not in MARKET_FIELDS},
            {key: value for key, value in row.items() if key in MARKET_FIELDS})


_METRICS = (("roe", False), ("roic", False), ("ronta", False),
            ("fcfRevenue", False), ("capexOcf", True), ("debtToEquity", True))


def _finite(value: Any) -> bool:
    return type(value) in (int, float) and isfinite(value)


def _number(value: Any) -> float | None:
    return float(value) if _finite(value) else None


def _first(*values: Any) -> Any:
    return next((value for value in values if value is not None), None)


def _sum_numbers(values) -> float:
    # Python's compensated sum changes nearly cancelling EPS denominators.
    total = 0.0
    for value in values:
        total += float(value)
    return total


def valuation_price(row: Mapping[str, Any]) -> float | None:
    reporting = _first(row.get("reporting_currency"), row.get("currency"), "USD")
    quote = _first(row.get("quote_currency"), row.get("currency"), "USD")
    return row.get("price" if reporting == quote else "price_reporting_currency")


def latest_eps_label(annual: Mapping[str, Any] | None, latest_fy: Any = None) -> int | None:
    """The newest EPS fiscal year, a shipped year without a value included."""
    labels = [int(year) for year in annual or {}]
    if type(latest_fy) is int or (type(latest_fy) is float and latest_fy.is_integer()):
        labels.append(int(latest_fy))
    return max(labels) if labels else None


def to_usd(row: Mapping[str, Any], amount: Any) -> float | None:
    """Mirror of web/src/screen.js toUsd(): a quote-currency amount in USD through
    the row's explicit USD rate, else unknown."""
    if amount is None:
        return None
    quote = _first(row.get("quote_currency"), row.get("currency"), "USD")
    if quote == "USD":
        return amount
    fx = row.get("fx")
    if not isinstance(fx, Mapping):
        return None
    rate = fx.get("rate")
    usable = fx.get("base") == "USD" and fx.get("counter") == quote and _finite(rate) and rate > 0
    return amount / rate if usable else None


def pe3(row: Mapping[str, Any]) -> float | None:
    annual = row.get("annual_eps") or {}
    price = valuation_price(row)
    years = sorted((int(year) for year in annual), reverse=True)[:3]
    if not price or len(years) < 3:
        return None
    if latest_eps_label(annual, row.get("latest_fy")) > years[0]:
        return None
    price_year = int((row.get("price_asof") or "")[:4] or 0)
    if price_year and years[0] < price_year - 2:
        return None
    # The existing table treats an explicit null EPS in a selected key as zero.
    average = _sum_numbers(annual.get(str(year), annual.get(year)) or 0 for year in years) / 3
    return float(price) / average if average > 0 else None


def eps_evidence(annual: Mapping[str, Any] | None, latest_fy: Any = None) -> dict[str, Any] | None:
    annual = annual or {}
    latest = latest_eps_label(annual, latest_fy)
    if latest is None:
        return None
    years = list(range(latest - 9, latest + 1))
    value = lambda year: annual.get(str(year), annual.get(year))
    values = [value(year) for year in years]
    present = [item for item in values if item is not None]
    positive = sum(item > 0 for item in present)
    base_years = list(range(latest - 12, latest - 9))
    recent_years = list(range(latest - 2, latest + 1))
    base = [value(year) for year in base_years]
    recent = [value(year) for year in recent_years]
    growth = None
    if all(item is not None for item in base + recent):
        first_average = _sum_numbers(base) / 3
        last_average = _sum_numbers(recent) / 3
        if first_average > 0:
            growth = (last_average / first_average - 1) * 100
    return {"years": years, "values": values, "present": len(present),
            "positive": positive, "stable": len(present) == 10 and positive == 10,
            "growth": growth, "latest": latest, "growthBaseYears": base_years,
            "growthRecentYears": recent_years}


def _bridge_value(point: Any) -> Any:
    if isinstance(point, list):
        return point[0] if point else None
    return point.get("value") if isinstance(point, dict) else point


def _median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    middle = len(ordered) // 2
    median = ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2
    return _number(median)


ESTIMATED_RETURN_CREDIT = 0.75


def _penalized_quality(base: float, debt: float | None, capex: float | None) -> float:
    # An unknown uncapped CapEx penalty cannot safely be treated as no penalty.
    if capex is None:
        return 0
    debt_divisor = 1 + min(debt, 1) if debt is not None else 2
    return base / debt_divisor / (1 + capex / 100)


def _annual_cells(row: Mapping[str, Any]) -> list[tuple[Mapping[str, Any], int]]:
    """The cash table's latest ten fiscal-year slots."""
    oe = row.get("owner_earnings") or {}
    latest = oe.get("fiscal_year")
    if not (_finite(latest) and int(latest) == latest):
        return []
    annual = oe.get("annual_per_share") or {}
    return [(annual.get(str(year), annual.get(year)) or {}, year)
            for year in range(int(latest) - 9, int(latest) + 1)]


def _annual_ratio_history(row: Mapping[str, Any], inputs) -> tuple[float | None, int]:
    margins = []
    for cell, year in _annual_cells(row):
        numerator, denominator = inputs(cell, year)
        if _finite(numerator) and _finite(denominator) and denominator > 0:
            margin = numerator / denominator * 100
            if isfinite(margin):
                margins.append(margin)
    return _median(margins), len(margins)


def _quality_inputs(row: Mapping[str, Any]) -> dict[str, Any]:
    """Mirror of web/src/screen.js returnQuality(); the JavaScript oracle pins parity."""
    overlay = row.get("return_quality_assumption") or {}
    assumption = overlay if overlay.get("status") == "APPLIED" else None
    overlay = row.get("operating_returns_estimate") or {}
    estimate = overlay if not assumption and overlay.get("status") == "CONSERVATIVE_LOWER_BOUND" else {}
    applied = assumption or {}
    input_assumptions = applied.get("input_assumptions") or {}

    def ranking_estimate(name: str, value: Any) -> float | None:
        # Older overlays did not validate capital and can contain inverted returns.
        if ((applied.get("invalid_inputs") or {}).get(name)
                or "operating_income" in (input_assumptions.get(name) or ())
                or not (name == "debt_to_equity" or "invalid_inputs" in applied)):
            return None
        return value if _finite(value) else None

    on_equity = (row.get("profitability") or {}).get("on_equity")
    roe = on_equity if _finite(on_equity) else ranking_estimate("roe", applied.get("roe"))

    def metric(name: str) -> tuple[float | None, bool, bool]:
        exact = (row.get("operating_returns") or {}).get(name)
        if _finite(exact):
            return exact, False, False
        if assumption is not None:
            value = ranking_estimate(name, assumption.get(name))
            assumed = len(input_assumptions.get(name) or ()) > 0
            return value, assumed, value is not None and assumed
        lower_bound = estimate.get(name)
        return (lower_bound, False, True) if _finite(lower_bound) else (None, False, False)

    roic, roic_assumed, roic_estimated = metric("nopat_roic")
    ronta, ronta_assumed, ronta_estimated = metric("ronta")
    revenue = row.get("annual_revenue") or {}
    fcf_median, fcf_years = _annual_ratio_history(row, lambda cell, year: (
        cell.get("free_cash_flow"), revenue.get(str(year), revenue.get(year))))

    def capex_inputs(cell, _year):
        bridge = cell.get("cash_flow_bridge") or {}
        capex = _bridge_value(bridge.get("total_capital_expenditure"))
        return (abs(capex) if _finite(capex) else None), _bridge_value(bridge.get("operating_cash_flow"))

    capex_median, capex_years = _annual_ratio_history(row, capex_inputs)
    cells = [cell for cell, _ in _annual_cells(row)]
    has_fcf = any(_finite(cell.get("free_cash_flow")) for cell in cells)
    has_ocf = any(_finite(_bridge_value((cell.get("cash_flow_bridge") or {}).get("operating_cash_flow")))
                  for cell in cells)
    cash_flow_missing = not has_fcf or not has_ocf
    reported_debt = row.get("debt_to_equity")
    debt = reported_debt if _finite(reported_debt) else ranking_estimate(
        "debt_to_equity", applied.get("debt_to_equity"))
    debt = debt if debt is not None and debt >= 0 else None
    returns = [(value, credit) for value, credit in (
        (roe, 1), (roic, ESTIMATED_RETURN_CREDIT if roic_estimated else 1),
        (ronta, ESTIMATED_RETURN_CREDIT if ronta_estimated else 1), (fcf_median, 1))
        if _finite(value)]
    return_score = 0
    if not cash_flow_missing and returns:
        total = 0
        for value, credit in returns:
            total += credit * (50 + 50 * (value / (20 + abs(value))))
        return_score = total / 4
    names = {"ROE": roe, "ROIC": roic, "RONTA": ronta, "FCF/revenue": fcf_median,
             "D/E": debt, "CapEx/OCF": capex_median}
    missing = [name for name, value in names.items() if not _finite(value)]
    assumed_inputs = {
        "roe": not _finite(on_equity) and len(input_assumptions.get("roe") or ()) > 0,
        "roic": roic_assumed, "ronta": ronta_assumed,
        "debtToEquity": (not _finite(reported_debt)
                         and len(input_assumptions.get("debt_to_equity") or ()) > 0),
    }
    selected_returns = {"roe": roe, "nopat_roic": roic, "ronta": ronta}
    invalid_inputs = {name: value for name, value in (applied.get("invalid_inputs") or {}).items()
                      if not _finite(selected_returns.get(name))}
    return {"score": _penalized_quality(return_score, debt, capex_median),
            "returnScore": return_score, "missingInputs": missing,
            "inputsPresent": 6 - len(missing), "noReturnEvidence": not returns,
            "cashFlowMissing": cash_flow_missing,
            "roe": roe, "roic": roic, "ronta": ronta,
            "fcfRevenue": fcf_median, "fcfRevenueYears": fcf_years,
            "capexOcf": capex_median, "capexOcfYears": capex_years, "debtToEquity": debt,
            "assumptionMode": assumption is not None,
            "assumptionApplied": any(assumed_inputs.values()),
            "assumedInputs": assumed_inputs,
            "debtAssumed": assumed_inputs["debtToEquity"] and debt is not None,
            "estimated": roic_estimated or ronta_estimated,
            "estimatedInputs": {"roic": roic_estimated, "ronta": ronta_estimated},
            "assumptions": _first(applied.get("applied"), estimate.get("operating_return_assumptions"), []),
            "estimateNote": _first(applied.get("note"), estimate.get("note")),
            "invalidInputs": invalid_inputs}


def return_quality_percentiles(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    return _ranked([_quality_inputs(row) for row in rows])


def _ranked(qualities: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Score each company's quality inputs against the whole cohort's."""
    cohorts = {key: sorted(quality[key] for quality in qualities if _finite(quality[key]))
               for key, _ in _METRICS}
    for quality in qualities:
        if quality["cashFlowMissing"]:
            quality.update(score=0, returnScore=0)
            continue
        high_debt = quality["debtToEquity"] is None or quality["debtToEquity"] >= 1
        weights = {"roe": 5.8333333333 if high_debt else 15.8333333333, "roic": 15.8333333333,
                   "ronta": 15.8333333333, "fcfRevenue": 22.5, "capexOcf": 20,
                   "debtToEquity": 20 if high_debt else 10}
        weighted = 0.0
        for key, lower_better in _METRICS:
            value, cohort = quality[key], cohorts[key]
            if not _finite(value):
                continue
            rank = 1 if len(cohort) < 2 else (bisect_right(cohort, value) - 1) / (len(cohort) - 1)
            credit = ESTIMATED_RETURN_CREDIT if quality["estimatedInputs"].get(key) else 1
            weighted += weights[key] * (100 * (1 - rank if lower_better else rank)) * credit
        total_weight = 0
        for weight in weights.values():
            total_weight += weight
        return_score = weighted / total_weight
        quality.update(score=_penalized_quality(return_score, quality["debtToEquity"], quality["capexOcf"]),
                       returnScore=return_score, highDebtWeight=high_debt)
    return qualities


def project_companies(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Return aligned, persistable projections; pass the entire release, never a page.

    Rows are read once, in order, so a caller may parse them one at a time: only the small
    projections and quality inputs are kept until the cohort is ranked."""
    from ..ingest.company_availability import validate_unavailable_row
    projections, qualities = [], []
    for row in rows:
        validate_unavailable_row(row)
        qualities.append(_quality_inputs(row))
        price = valuation_price(row)
        ncav = row.get("ncavps")
        usable_ncav = ncav is not None and price is not None and ncav > 0
        incorporation = (row.get("incorporation") or "").split("|")
        fields = [row.get(key) for key in ("ticker", "name", "sector", "industry", "exchange", "graham_profile")]
        fields.append(incorporation[1] if len(incorporation) > 1 else None)
        mcap = float(row["price"]) * float(row["shares"]) if row.get("price") and row.get("shares") else None
        projections.append({
            "mcap": mcap, "mcapUsd": to_usd(row, mcap), "priceUsd": to_usd(row, row.get("price")),
            "eps10": eps_evidence(row.get("annual_eps"), row.get("latest_fy")),
            "netNet": bool(usable_ncav and price <= ncav),
            "pncav": float(price) / float(ncav) if usable_ncav else None,
            "idx": _first(row.get("index_memberships"), []), "pe3": pe3(row),
            # settled once at export by sync.apply_price; never recomputed here
            "pe": row.get("pe"), "returnQuality": None,
            "dividendYield": row.get("dividend_yield"),
            "roic": (row.get("owner_earnings") or {}).get("all_capex_return"),
            "profile": _first(row.get("graham_profile"), "REVIEW"),
            "hay": " ".join(str(value) for value in fields if value).lower(),
        })
    for projection, quality in zip(projections, _ranked(qualities)):
        projection["returnQuality"] = quality
    return projections
