"""P-21: a new listing with quarters but no annual report, prospectus full years,
and a share count reported only by class."""
from decimal import Decimal

from screener import sync
from screener.audit import _annualized_checks
from screener.normalize import build_snapshot
from helpers import GAAP, dur, facts_doc, inst, tagdata, texts

Q3 = dict(form="10-Q", accn="q326", filed="2026-10-22")
BALANCE = {
    "Assets": tagdata("USD", [inst("2026-09-30", 900e6, **Q3)]),
    "Liabilities": tagdata("USD", [inst("2026-09-30", 400e6, **Q3)]),
}


def _new_listing(**extra):
    return {
        **BALANCE,
        "RevenueFromContractWithCustomerExcludingAssessedTax": tagdata("USD", [
            dur("2026-01-01", "2026-09-30", 270e6, **Q3),
            dur("2026-07-01", "2026-09-30", 100e6, **Q3),
            dur("2025-01-01", "2025-09-30", 200e6, **Q3),
        ]),
        "NetIncomeLoss": tagdata("USD", [dur("2026-01-01", "2026-09-30", 45e6, **Q3)]),
        "EarningsPerShareDiluted": tagdata("USD/shares", [
            dur("2026-01-01", "2026-09-30", 0.90, **Q3),
            dur("2026-07-01", "2026-09-30", 0.40, **Q3),
        ]),
        "CommonStockSharesOutstanding": tagdata("shares", [inst("2026-09-30", 50e6, **Q3)]),
        **extra,
    }


def test_nine_month_year_to_date_is_scaled_to_twelve():
    s = build_snapshot("NEW", "0000000001", facts_doc(_new_listing()))
    assert s.ttm_revenue == Decimal("360e6")
    assert s.ttm_net_income == Decimal("60e6")
    assert s.ttm_eps == Decimal("1.2")
    estimate = s.ttm_eps_inputs[0]
    assert estimate.provenance.accession == "q326"
    assert estimate.provenance.period_start.isoformat() == "2026-01-01"
    assert [c.tag for c in estimate.provenance.components] == ["us-gaap:EarningsPerShareDiluted"]
    assert sync._ttm_basis(s) == "estimate: 9 months to 2026-09-30 scaled to 12"
    assert any("year-to-date interim figure x 12" in t for t in texts(s))
    # the estimate stays out of every annual series
    assert not s.annual_revenue and not s.annual_eps and not s.annual_net_income


def test_no_estimate_when_an_annual_report_exists():
    s = build_snapshot("TEST", "0000000001", facts_doc(GAAP))
    assert s.ttm_eps == Decimal("6.2")          # FY 6.0 + Q1 1.6 - Q1 1.4
    assert sync._ttm_basis(s) == "latest 12 months"
    assert not any("year-to-date interim" in t for t in texts(s))


def test_year_to_date_shorter_than_a_quarter_is_not_annualized():
    gaap = _new_listing(EarningsPerShareDiluted=tagdata("USD/shares", [
        dur("2026-08-01", "2026-09-30", 0.30, **Q3)]))
    assert build_snapshot("NEW", "0000000001", facts_doc(gaap)).ttm_eps is None


def test_estimated_loss_leaves_pe_blank():
    gaap = _new_listing(EarningsPerShareDiluted=tagdata("USD/shares", [
        dur("2026-01-01", "2026-09-30", -0.15, **Q3)]))
    s = build_snapshot("NEW", "0000000001", facts_doc(gaap))
    assert s.ttm_eps == Decimal("-0.2")
    row = sync.apply_price({"ttm_eps": float(s.ttm_eps), "tbvps": 10.0}, 25.0)
    assert row["pe"] is None


def test_audit_verifies_the_annualization():
    s = build_snapshot("NEW", "0000000001", facts_doc(_new_listing()))
    row = {"ttm_eps": float(s.ttm_eps), "ttm_revenue": float(s.ttm_revenue),
           "sources": {"ttm_eps": sync._annualized_source(s.ttm_eps_inputs),
                       "ttm_revenue": sync._annualized_source(s.ttm_revenue_inputs)}}
    facts = facts_doc(_new_listing())
    assert {line[0] for line in _annualized_checks(row, facts)} == {"SOURCED-OK", "DERIVED-OK"}
    row["ttm_revenue"] = 270e6 * 12 / 8      # scaled by the wrong months
    assert "DERIVED" in {line[0] for line in _annualized_checks(row, facts)}


PROSPECTUS = dict(form="S-1", accn="s1", filed="2026-03-10")


def test_prospectus_full_year_anchors_a_real_trailing_figure():
    gaap = _new_listing(
        RevenueFromContractWithCustomerExcludingAssessedTax=tagdata("USD", [
            dur("2025-01-01", "2025-12-31", 300e6, **PROSPECTUS),
            dur("2024-01-01", "2024-12-31", 220e6, **PROSPECTUS),
            dur("2026-01-01", "2026-09-30", 270e6, **Q3),
            dur("2025-01-01", "2025-09-30", 200e6, **Q3),
        ]))
    s = build_snapshot("NEW", "0000000001", facts_doc(gaap))
    assert {f.provenance.form for f in s.annual_revenue.values()} == {"S-1"}
    assert sorted(s.annual_revenue) == [2024, 2025]
    assert s.ttm_revenue == Decimal("370e6")    # 300 + 270 - 200, not an estimate
    assert len(s.ttm_revenue_inputs) == 3


def test_prospectus_stub_period_is_not_annual():
    gaap = _new_listing(
        RevenueFromContractWithCustomerExcludingAssessedTax=tagdata("USD", [
            dur("2025-01-01", "2025-12-31", 300e6, **PROSPECTUS),
            dur("2026-01-01", "2026-06-30", 150e6, **PROSPECTUS),   # interim stub
            dur("2026-01-01", "2026-09-30", 270e6, **Q3),
        ]),
        NetIncomeLoss=tagdata("USD", [
            dur("2025-01-01", "2025-12-31", 30e6, **PROSPECTUS),
            dur("2025-07-01", "2026-06-30", 90e6, **PROSPECTUS),    # twelve months, not a fiscal year
            dur("2026-01-01", "2026-09-30", 45e6, **Q3),
        ]),
        Assets=tagdata("USD", [inst("2025-12-31", 700e6, **PROSPECTUS),
                               inst("2026-06-30", 800e6, **PROSPECTUS),  # stub balance sheet
                               inst("2026-09-30", 900e6, **Q3)]))
    s = build_snapshot("NEW", "0000000001", facts_doc(gaap))
    assert {f.provenance.period_end.isoformat() for f in s.annual_revenue.values()} == {"2025-12-31"}
    assert {f.provenance.period_end.isoformat() for f in s.annual_net_income.values()} == {"2025-12-31"}
    from screener.normalize import _annual_balances, _with_fiscal_calendar
    balances = _annual_balances(_with_fiscal_calendar(gaap), ("Assets",))
    assert {f.provenance.period_end.isoformat() for f in balances.values()} == {"2025-12-31"}


def test_later_annual_report_outranks_the_prospectus_for_the_same_year():
    gaap = _new_listing(
        RevenueFromContractWithCustomerExcludingAssessedTax=tagdata("USD", [
            dur("2025-01-01", "2025-12-31", 300e6, form="S-1/A", accn="s1a", filed="2026-06-10"),
            dur("2025-01-01", "2025-12-31", 301e6, form="10-K", accn="k25", filed="2026-03-01"),
        ]))
    s = build_snapshot("NEW", "0000000001", facts_doc(gaap))
    assert s.annual_revenue[2025].provenance.form == "10-K"


def test_shares_reported_only_by_class_are_summed():
    gaap = _new_listing()
    del gaap["CommonStockSharesOutstanding"]
    gaap["WeightedAverageNumberOfDilutedSharesOutstanding"] = tagdata("shares", [
        dur("2026-07-01", "2026-09-30", 120e6, **Q3)])
    classes = {"facts": {"us-gaap": {"CommonStockSharesOutstanding": tagdata("shares", [
        {**inst("2026-09-30", 82.4e6, **Q3), "segments": "StatementClassOfStock=CommonClassA;"},
        {**inst("2026-09-30", 53.4e6, **Q3), "segments": "StatementClassOfStock=CommonClassB;"},
        {**inst("2026-09-30", 1e6, **Q3), "segments": "StatementClassOfStock=SeriesAPreferredStock;"},
        {**inst("2026-06-30", 70e6, form="10-Q", accn="q226", filed="2026-08-04"),
         "segments": "StatementClassOfStock=CommonClassA;"},
    ])}}}
    s = build_snapshot("NEW", "0000000001", facts_doc(gaap), dimensioned=classes)
    shares = s.shares_outstanding
    assert shares.value == Decimal("135.8e6")
    assert [c.segments for c in shares.provenance.components] == [
        "StatementClassOfStock=CommonClassA;", "StatementClassOfStock=CommonClassB;"]
    assert {c.accession for c in shares.provenance.components} == {"q326"}


def _classed_listing(weighted):
    gaap = _new_listing()
    del gaap["CommonStockSharesOutstanding"]
    gaap["WeightedAverageNumberOfDilutedSharesOutstanding"] = tagdata("shares", [
        dur("2026-07-01", "2026-09-30", weighted, **Q3)])
    return gaap


def test_class_sum_needs_the_weighted_count_to_agree():
    """An Up-C's Class B votes without owning the equity: A + B is twice the
    weighted count of the shares that earn, so the weighted proxy stands."""
    classes = {"facts": {"us-gaap": {"CommonStockSharesOutstanding": tagdata("shares", [
        {**inst("2026-09-30", 70e6, **Q3), "segments": "ClassOfStock=CommonClassA;"},
        {**inst("2026-09-30", 65e6, **Q3), "segments": "ClassOfStock=CommonClassB;"},
    ])}}}
    s = build_snapshot("NEW", "0000000001", facts_doc(_classed_listing(70e6)), dimensioned=classes)
    assert "proxy" in s.shares_outstanding.provenance.concept


def test_class_sum_from_an_older_balance_sheet_is_not_used():
    classes = {"facts": {"us-gaap": {"CommonStockSharesOutstanding": tagdata("shares", [
        {**inst("2026-06-30", 70e6, form="10-Q", accn="q226", filed="2026-08-04"),
         "segments": "ClassOfStock=CommonClassA;"},
        {**inst("2026-06-30", 50e6, form="10-Q", accn="q226", filed="2026-08-04"),
         "segments": "ClassOfStock=CommonClassB;"},
    ])}}}
    s = build_snapshot("NEW", "0000000001", facts_doc(_classed_listing(120e6)), dimensioned=classes)
    assert "proxy" in s.shares_outstanding.provenance.concept


def test_prospectus_yields_any_year_a_10k_already_covers():
    """A prospectus that restates a year the 10-K settled, under a narrower EPS
    element or on a shifted fiscal calendar, changes nothing."""
    gaap = _new_listing(
        EarningsPerShareDiluted=tagdata("USD/shares", [
            dur("2025-01-01", "2025-12-31", -1.18, form="10-K", accn="k25", filed="2026-03-01")]),
        IncomeLossFromContinuingOperationsPerDilutedShare=tagdata("USD/shares", [
            dur("2025-01-01", "2025-12-31", -37.0, form="S-1/A", accn="s1a", filed="2026-06-10")]),
        NetIncomeLoss=tagdata("USD", [
            dur("2025-01-01", "2025-12-31", -20e6, form="10-K", accn="k25", filed="2026-03-01"),
            dur("2024-10-01", "2025-09-30", -25e6, form="S-1/A", accn="s1a", filed="2026-06-10")]))
    s = build_snapshot("NEW", "0000000001", facts_doc(gaap))
    assert s.annual_eps[2025].value == Decimal("-1.18")
    assert [f.provenance.form for f in s.annual_net_income.values()] == ["10-K"]
