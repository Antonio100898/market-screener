from datetime import date
from types import SimpleNamespace

import pytest

from decimal import Decimal

from screener.agent_data import export
from screener.sources.fx_rates import StoredRates
from screener.agent_data.guide import render


def _source(accn, end, start=None, filed="2025-02-01", tag="us-gaap:NetIncomeLoss"):
    return {"tag": tag, "form": "10-K", "accn": accn, "start": start, "end": end, "filed": filed}


def payload(net_income_2024=100.0, accn_2024="A-2025", currency=None):
    row = {
        "annual_net_income": {"2023": 80.0, "2024": net_income_2024},
        "annual_revenue": {"2024": 1000.0},
        "annual_sources": {"annual_net_income": {"2023": _source("A-2024", "2023-12-31"),
                                                 "2024": _source(accn_2024, "2024-12-31", "2024-01-01")}},
        "annual_dividends_per_share": {"2024": None},
        "annual_ratios": {
            "2024": {"end": "2024-12-31", "return_on_equity": 12.5, "debt_to_equity": 0.4,
                     "nopat_roic": 9.0, "nopat": None, "operating_return_assumptions": ["short_term_debt"],
                     "unavailable_inputs": ["x"]},
            "2023": {"end": "2023-12-31", "return_on_equity": 10.0, "nopat_roic": 8.0,
                     "operating_return_assumptions": []},
        },
        "owner_earnings": {"annual_per_share": {"2024": {
            "end": "2024-12-31", "free_cash_flow": 50.0, "free_cash_flow_per_share": None,
            "cash_flow_bridge": {"operating_cash_flow": [70.0, "t", "10-K", "A-2025", "2024-12-31", "USD", None,
                                                         _source("A-2025", "2024-12-31", tag="us-gaap:Ocf")],
                                 "total_capital_expenditure": [20.0, "t", "10-K", "A-2025", "2024-12-31", "USD", None,
                                                               _source("A-2025", "2024-12-31", tag="us-gaap:Capex")]},
        }}},
        "total_assets": 500.0, "debt": None, "latest_fy": 2024, "balance_sheet_date": "2024-12-31",
        "asset_quality": {"cash": 30.0}, "profitability": {"on_equity": 12.5},
        "operating_returns_estimate": {"nopat_roic": 7.0, "ronta": 6.0},
        "sources": {"total_assets": _source("A-2025", "2024-12-31", tag="us-gaap:Assets"),
                    "net_income": _source("A-2025", "2024-12-31")},
        "ttm_basis": "latest 12 months",
    }
    if currency:
        row.update(currency=currency, reporting_currency=currency)
    return row


def identity(**overrides):
    values = dict(security_id=7, snapshot_id=1, source_system="EDINET", source_identifier="E02144",
                  ticker="7203.T", name="Toyota", sector="Autos", exchange="TSE", return_quality=58.0,
                  industry="Transportation Equipment", incorporation="M0|Japan")
    return SimpleNamespace(**{**values, **overrides})


def rows_by(annual):
    return {(row[1], row[3]): row for row in annual}


def test_annual_rows_keep_missing_out_and_label_basis():
    rows = {(year, figure): (value, basis, end, source)
            for year, figure, value, basis, end, source in export.annual_rows(payload())}
    assert rows[(2024, "net_income")][:3] == (100.0, "reported", date(2024, 12, 31))
    assert rows[(2024, "net_income")][3]["accn"] == "A-2025"
    assert rows[(2024, "return_on_equity")][1] == "derived"
    assert rows[(2024, "nopat_roic")][1] == "estimated"   # short_term_debt was assumed: capital changes
    assert rows[(2023, "nopat_roic")][1] == "derived"
    assert rows[(2024, "operating_cash_flow")][3]["accn"] == "A-2025"   # bridge source read through the engine
    assert rows[(2024, "capital_expenditure")][0] == 20.0
    assert rows[(2024, "operating_cash_flow")][3]["tag"] == "us-gaap:Ocf"
    # None, absent and non-numeric values never become rows (missing is not zero)
    for missing in ((2024, "nopat"), (2024, "dividends_per_share"), (2024, "free_cash_flow_per_share"),
                    (2023, "revenue"), (2024, "unavailable_inputs")):
        assert missing not in rows
    # a reported value without its own source takes the fiscal year end from the ratios
    assert rows[(2024, "revenue")][2] == date(2024, 12, 31) and rows[(2024, "revenue")][3] is None


def test_annual_holds_exactly_the_documented_columns(tmp_path):
    import pyarrow.parquet as pq
    annual, sources = export._company_tables(identity(), payload(), export.UsdRates(StoredRates({})))
    pq.write_table(export._table(annual, export.COLUMNS["annual"]), tmp_path / "annual.unsorted")
    pq.write_table(export._table(sources, export.COLUMNS["sources"]), tmp_path / "sources.unsorted")
    export._write(tmp_path, [])
    assert sorted(p.name for p in tmp_path.iterdir()) == ["annual.parquet", "companies.parquet", "figures.parquet",
                                                         "sources.parquet"]
    assert pq.read_schema(tmp_path / "annual.parquet").names == [name for name, _, _ in export.COLUMNS["annual"]]
    assert "first_reported" not in pq.read_schema(tmp_path / "annual.parquet").names


def test_only_figures_an_assumed_input_changes_are_estimated():
    cell = {"end": "2024-12-31", "normalized_tax_rate": 21.0, "nopat": 80.0, "invested_capital": 900.0,
            "capital_including_cash": 1000.0, "nopat_roic": 9.0, "nopat_return_including_cash": 8.0,
            "average_net_tangible_operating_assets": 700.0, "ronta": 11.0}

    def basis(assumed):
        rows = export.annual_rows({"annual_ratios": {"2024": {**cell, "operating_return_assumptions": assumed}}})
        return {figure: b for _, figure, _, b, _, _ in rows if figure in export.OPERATING}

    cash = basis(["cash"])
    assert {f for f, b in cash.items() if b == "estimated"} == {
        "invested_capital", "net_tangible_operating_assets", "nopat_roic", "ronta"}
    tax = basis(["tax_rate"])
    assert {f for f, b in tax.items() if b == "estimated"} == {
        "normalized_tax_rate", "nopat", "nopat_roic", "nopat_return_including_cash", "ronta"}
    goodwill = basis(["goodwill"])
    assert {f for f, b in goodwill.items() if b == "estimated"} == {"net_tangible_operating_assets", "ronta"}
    assert set(basis(["something_new"]).values()) == {"estimated"}     # unknown input: assume all
    assert set(basis([]).values()) == {"derived"}


def test_value_usd_uses_the_fiscal_year_end_rate_and_never_guesses():
    jp = payload(currency="JPY")
    jp["annual_eps"] = {"2024": 5.0}
    rates = export.UsdRates(StoredRates({"JPY": ("frb-h10:RXI_N.B.JA", {date(2024, 12, 27): Decimal(160)})}))
    annual, _ = export._company_tables(identity(), jp, rates)
    rows = rows_by(annual)
    assert rows[(2024, "net_income")][5:8] == ("JPY", "JPY", pytest.approx(100.0 / 160.0))
    assert rows[(2024, "eps")][5:8] == ("JPY/share", "JPY", pytest.approx(5.0 / 160.0))
    assert rows[(2023, "net_income")][7] is None            # no rate within 7 days before 2023-12-31
    assert rows[(2024, "return_on_equity")][5:8] == ("%", None, None)
    usd = payload()
    annual, _ = export._company_tables(identity(), usd, export.UsdRates(StoredRates({})))
    assert rows_by(annual)[(2024, "net_income")][5:8] == ("USD", "USD", 100.0)


def test_usd_rates_bound_and_direction():
    rates = export.UsdRates(StoredRates({"JPY": ("frb-h10:RXI_N.B.JA", {date(2024, 1, 5): Decimal(145),
                                                                 date(2024, 1, 12): Decimal(150)})}))
    assert rates("USD", None) == 1.0
    assert rates("JPY", date(2024, 1, 4)) is None            # before the series
    assert rates("JPY", date(2024, 1, 12)) == pytest.approx(1 / 150)
    assert rates("JPY", date(2024, 1, 19)) == pytest.approx(1 / 150)
    assert rates("JPY", date(2024, 1, 20)) is None            # last rate is 8 days old
    assert rates("JPY", None) is None
    assert rates("EUR", date(2024, 1, 12)) is None            # a currency H.10 does not carry


def test_company_row_and_current_sources():
    row = export.company_row(identity(), payload(currency="JPY"))
    assert (row["source"], row["filer_id"], row["country"], row["currency"]) == ("edinet", "E02144", "Japan", "JPY")
    assert (row["total_assets"], row["debt"], row["cash"], row["return_on_equity"]) == (500.0, None, 30.0, 12.5)
    assert (row["nopat_roic_estimate"], row["return_quality"], row["balance_sheet_date"]) == (7.0, 58.0, date(2024, 12, 31))
    assert set(row) == {name for name, _, _ in export.COLUMNS["companies"]}
    assert export._country("DE|DE") == "United States" and export._country("E9|Cayman Islands") == "Cayman Islands"
    assert export._country(None) is None
    _, sources = export._company_tables(identity(), payload(), export.UsdRates(StoredRates({})))
    current = [row for row in sources if row[1] is None]
    assert [row[2] for row in current] == ["total_assets"]    # net_income belongs to annual, not companies
    assert ("us-gaap:Capex", "A-2025") in {(row[3], row[5]) for row in sources if row[2] == "capital_expenditure"}


def test_dictionary_covers_exactly_the_exported_figures():
    export.check_dictionary()
    with pytest.raises(ValueError, match="nopat"):
        export.check_dictionary([f for f in export.FIGURES if f["name"] != "nopat"])
    with pytest.raises(ValueError, match="invented"):
        export.check_dictionary(export.FIGURES + [{**export.FIGURES[0], "name": "invented"}])
    with pytest.raises(ValueError, match="duplicate"):
        export.check_dictionary(export.FIGURES + [export.FIGURES[0]])
    for entry in export.FIGURES:
        assert entry["meaning"] and entry["unit"] in {"currency", "currency/share", "%", "x", "shares", "score",
                                                      "USD", "USD/share", "boolean"}
    assert {f["name"] for f in export.FIGURES if f["table"] == "market"} == {
        "price", "price_usd", "market_cap_usd", "pe", "ptbv", "pe3", "dividend_yield", "net_net"}


def test_guide_lists_every_table_column_and_figure_deterministically():
    text = render(export.FIGURES, export.COLUMNS)
    assert text == render(export.FIGURES, export.COLUMNS)
    for entry in export.FIGURES:
        assert f"- {entry['name']} [" in text
    for table in ("annual", "sources"):
        for name, _, _ in export.COLUMNS[table]:
            assert f"- {name}" in text
    for name, _, _ in export.IDENTITY:
        assert f"- {name}" in text
    assert "NOT normalized" in text and "12.3 means 12.3%" in text and "never 0" in text
    assert "no prices" not in text and "holds no" not in text
    for table in ("## company_market", "## raw_facts", "## filings"):
        assert table in text
    from screener.agent_data import guide
    for name, _ in guide.RAW_FACTS + guide.FILINGS + guide.MARKET:
        assert f"- {name}" in text
    for fact in ("120 annual report", "130 correction", "double counting", "680,000", "month end", "unknown",
                 "4 decimals", "earliest filed", "rounding", "amends", "withdrawn", "annual.value_usd", "price_usd", "market_cap_usd"):
        assert fact in text, fact


def test_dictionary_meanings_match_the_engine():
    by = {f["name"]: f for f in export.FIGURES}
    quality = by["return_quality"]["meaning"] + by["return_quality"]["notes"]
    for fact in ("5.83", "20 when debt_to_equity is at least 1 or missing", "by 2 when debt_to_equity is missing",
                 "capex/OCF median is missing"):
        assert fact in quality, fact
    assert "revenue of at least 1,000,000" in by["return_on_equity"]["meaning"]
    assert "Never forward" in by["pe"]["meaning"] and "450 days" in by["pe"]["meaning"]
