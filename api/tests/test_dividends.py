"""Dividends are shown as each fiscal year reported them, with provenance."""
import json
from decimal import Decimal

from screener import audit
from screener.portfolio import valuation_at_price
from screener.sync import _derive, _provenance_source, apply_price

from helpers import GAAP, build, dur, facts_doc, tagdata


def _year(year, value, accn=None):
    return dur(f"{year}-01-01", f"{year}-12-31", value, accn=accn or f"k{str(year)[-2:]}",
               filed=f"{year + 1}-02-15")


def test_dividends_per_share_prefer_cash_paid_and_keep_missing_and_zero_years():
    gaap = dict(GAAP)
    gaap["CommonStockDividendsPerShareDeclared"] = tagdata("USD/shares", [
        _year(2022, 1.0), _year(2024, 0), _year(2025, 1.5)])
    gaap["CommonStockDividendsPerShareCashPaid"] = tagdata("USD/shares", [_year(2025, 1.4)])
    dps = build(gaap).annual_dividends_per_share

    assert dps[2025].value == Decimal("1.4")
    assert dps[2025].provenance.tag == "us-gaap:CommonStockDividendsPerShareCashPaid"
    assert dps[2024].value == 0          # a reported zero stays zero
    assert 2023 not in dps               # a year with nothing reported stays missing
    assert dps[2022].provenance.tag == "us-gaap:CommonStockDividendsPerShareDeclared"


def test_dividends_per_share_are_on_todays_split_basis_like_eps():
    gaap = dict(GAAP)   # GAAP's EPS restates FY2023 from 4.0 to 4.1: no split
    gaap["EarningsPerShareDiluted"] = tagdata("USD/shares", [
        _year(2023, 10, "k23"), dur("2023-01-01", "2023-12-31", 5, accn="k24",
                                    filed="2025-02-15"),
        _year(2024, 6), _year(2025, 7)])
    gaap["CommonStockDividendsPerShareDeclared"] = tagdata("USD/shares", [
        _year(2023, 2.0, "k23"), _year(2025, 1.2)])
    dps = build(gaap).annual_dividends_per_share

    assert dps[2023].value == 1          # filed before the 2:1 split
    assert dps[2025].value == Decimal("1.2")
    # the divisor the engine applied travels with the source, so the audit can
    # compare the filed figure without guessing which splits came after it
    assert dps[2023].provenance.split_divisor == 2
    assert dps[2025].provenance.split_divisor is None
    assert _provenance_source(dps[2023].provenance)["split_divisor"] == 2.0


def _quarter_and_year(year, rate, paid):
    """One 10-K and its first-quarter 10-Q tagging the same per-share rate."""
    gaap = dict(GAAP)
    gaap["CommonStockDividendsPerShareDeclared"] = tagdata("USD/shares", [
        dur(f"{year}-01-01", f"{year}-03-31", rate, form="10-Q", accn="q1",
            filed=f"{year}-05-01"),
        _year(year, rate)])
    gaap["PaymentsOfDividends"] = tagdata("USD", [_year(year, paid)])
    gaap["WeightedAverageNumberOfSharesOutstandingBasic"] = tagdata("shares", [
        _year(year, 100e6)])
    return gaap


def test_a_quarterly_rate_repeated_as_the_years_figure_is_withheld():
    """Booking tags its $9.60 quarterly dividend in the full-year context while
    the same 10-K pays $38 a share in cash: the figure is not the year's total."""
    snap = build(_quarter_and_year(2025, 9.6, 3840e6))
    assert 2025 not in snap.annual_dividends_per_share
    assert "per-payment rate" in snap.withheld_dividends_per_share[2025]


def test_a_once_a_year_dividend_repeats_its_quarter_and_stands():
    snap = build(_quarter_and_year(2025, 9.6, 960e6))
    assert snap.annual_dividends_per_share[2025].value == Decimal("9.6")
    assert snap.withheld_dividends_per_share == {}


def test_cash_paid_across_a_year_end_does_not_withhold_a_declared_figure():
    """Southwest declared $0.18 in 2020 and paid twice: once for a 2019 declaration.
    Its declared dollars agree with the figure; cash paid alone stays under 2.5x."""
    gaap = _quarter_and_year(2020, 0.18, 36e6)
    assert 2020 in build(gaap).annual_dividends_per_share
    gaap["DividendsCash"] = tagdata("USD", [_year(2020, 18e6)])
    assert 2020 in build(gaap).annual_dividends_per_share


def test_declared_dollars_expose_a_semiannual_rate():
    gaap = _quarter_and_year(2025, 0.03, 6e6)
    gaap["DividendsCommonStock"] = tagdata("USD", [_year(2025, 6e6)])
    assert 2025 in build(gaap).withheld_dividends_per_share


def test_dividends_paid_come_from_the_cash_flow_statement():
    gaap = {k: v for k, v in GAAP.items() if k != "PaymentsOfDividendsCommonStock"}
    gaap["PaymentsOfDividends"] = tagdata("USD", [_year(2024, 8e9), _year(2025, 9e9)])
    gaap["PaymentsOfDividendsCommonStock"] = tagdata("USD", [_year(2025, 8.5e9)])
    paid = build(gaap).annual_dividends_paid

    assert paid[2025].value == Decimal("8.5e9")
    assert paid[2025].provenance.tag == "us-gaap:PaymentsOfDividendsCommonStock"
    assert paid[2024].value == Decimal("8e9")


def _exported():
    gaap = dict(GAAP)
    gaap["NetIncomeLoss"] = tagdata("USD", [_year(y, 60e9) for y in range(2014, 2026)])
    gaap["CommonStockDividendsPerShareDeclared"] = tagdata("USD/shares", [
        _year(y, 1.0 + (y - 2014) / 10) for y in range(2014, 2026)])
    gaap["PaymentsOfDividendsCommonStock"] = tagdata("USD", [_year(2025, 20e9)])
    status, row = _derive("0000000001", "TEST", facts_doc(gaap))
    assert status == "ok"
    return row


def test_export_carries_ten_fiscal_year_slots_with_sources():
    row = _exported()

    assert sorted(row["annual_dividends_per_share"]) == [str(y) for y in range(2016, 2026)]
    assert row["annual_dividends_per_share"]["2025"] == 2.1
    assert row["annual_dividends_paid"] == {"2025": 20e9}
    assert row["dividend_yield_year"] == 2025
    source = row["dividend_sources"]["per_share"]["2025"]
    assert (source["tag"], source["accn"], source["end"]) == (
        "us-gaap:CommonStockDividendsPerShareDeclared", "k25", "2025-12-31")
    assert row["annual_ratios"][2025]["dividends_per_share"] == 2.1


def test_yield_is_newest_year_dividends_over_the_statement_basis_price():
    row = {"ttm_eps": 5.0, "tbvps": 10.0, "dividend_yield_year": 2025,
           "annual_dividends_per_share": {"2025": 2.0}}
    assert apply_price(dict(row), price=40.0)["dividend_yield"] == 5.0

    foreign = {**row, "reporting_currency": "JPY", "quote_currency": "USD"}
    assert apply_price(foreign, price=40.0)["dividend_yield"] is None   # no FX, no yield

    unpaid = {**row, "dividend_yield_year": None}
    assert apply_price(unpaid, price=40.0)["dividend_yield"] is None


def test_portfolio_yield_reads_the_same_newest_year_dividends():
    row = {"dividend_yield_year": 2025, "annual_dividends_per_share": {"2025": 0.5}}
    assert valuation_at_price(row, 10)["dividend_yield"] == 5.0


def test_audit_checks_the_yield_and_each_year_against_its_filing(tmp_path):
    cik = "0000000001"
    entry = {"start": "2025-01-01", "end": "2025-12-31", "accn": "k25",
             "form": "10-K", "filed": "2026-02-15"}
    (tmp_path / f"companyfacts_{cik}.json").write_text(json.dumps({"facts": {"us-gaap": {
        "CommonStockDividendsPerShareDeclared": {"units": {"USD/shares": [
            {**entry, "val": 2.0}]}},
        "PaymentsOfDividends": {"units": {"USD": [{**entry, "val": 9e9}]}},
    }}}), encoding="utf-8")
    source = {**entry, "tag": "us-gaap:CommonStockDividendsPerShareDeclared"}
    row = {"cik": cik, "ticker": "TEST", "price": 40.0, "dividend_yield": 5.0,
           "dividend_yield_year": 2025,
           "annual_dividends_per_share": {"2025": 2.0},
           "annual_dividends_paid": {"2025": 9e9},
           "dividend_sources": {
               "per_share": {"2025": source},
               "paid": {"2025": {**entry, "tag": "us-gaap:PaymentsOfDividends"}}}}

    good = audit.audit([row], tmp_path, quiet=True)["totals"]
    assert good["sourced_ok"] == 2 and good["sourced_bad"] == 0
    assert good["derived_bad"] == 0

    wrong = audit.audit([{**row, "dividend_yield": 6.0,
                          "annual_dividends_paid": {"2025": 8e9}}],
                        tmp_path, quiet=True)["totals"]
    assert wrong["sourced_bad"] == 1 and wrong["derived_bad"] == 1


def test_audit_divides_the_filed_dividend_by_the_recorded_split_divisor(tmp_path):
    """Mueller split 2:1 twice; its 2017 dividend of $8.40 shows as $2.10."""
    cik = "0000000001"
    entry = {"start": "2017-01-01", "end": "2017-12-30", "accn": "k20",
             "form": "10-K", "filed": "2020-02-26"}
    (tmp_path / f"companyfacts_{cik}.json").write_text(json.dumps({"facts": {"us-gaap": {
        "CommonStockDividendsPerShareDeclared": {"units": {"USD/shares": [
            {**entry, "val": 8.4}]}}}}}), encoding="utf-8")
    source = {**entry, "tag": "us-gaap:CommonStockDividendsPerShareDeclared", "split_divisor": 4.0}
    row = {"cik": cik, "ticker": "TEST", "annual_dividends_per_share": {"2017": 2.1},
           "dividend_sources": {"per_share": {"2017": source}}}

    assert audit.audit([row], tmp_path, quiet=True)["totals"]["sourced_ok"] == 1
    row["annual_dividends_per_share"] = {"2017": 4.2}   # one split short
    assert audit.audit([row], tmp_path, quiet=True)["totals"]["sourced_bad"] == 1
