"""Balance-sheet anchoring, preferred/NCI netting and debt-bucket rules."""
from datetime import date
from decimal import Decimal

from screener.engine.normalize import (NONCURRENT_INVESTMENT_TAGS, _annual_eps, _debt_elsewhere,
                                _debt_figures,
                                _latest_instant, _short_term_debt, _with_fiscal_calendar)
from screener.engine.models import Fact, Provenance

from helpers import GAAP, build, dur, inst, tagdata


def _q(end, val, accn="q126", form="10-Q"):
    return inst(end, val, form=form, accn=accn, filed="2026-05-05")


def test_a_stopped_assets_tag_does_not_date_the_balance_sheet():
    """TGLO: Assets stops in 2018 while the identity total runs to 2026."""
    gaap = dict(GAAP)
    gaap["Assets"] = tagdata("USD", [inst("2018-12-31", 50e9, form="10-K", accn="k18",
                                          filed="2019-02-15")])
    gaap["LiabilitiesAndStockholdersEquity"] = tagdata("USD", [_q("2026-03-31", 1000e9)])
    snap = build(gaap)

    assert snap.total_assets.provenance.period_end == date(2026, 3, 31)
    assert snap.balance_sheet_date == date(2026, 3, 31)


def test_a_stopped_classified_pair_does_not_outrank_the_newest_totals():
    """DOMH: a current-assets/current-liabilities pair that stopped before the
    newest total-assets date belongs to another balance sheet."""
    gaap = dict(GAAP)
    gaap["AssetsCurrent"] = tagdata("USD", [inst("2025-06-30", 4000e9, accn="q225",
                                                 filed="2025-08-05")])
    gaap["LiabilitiesCurrent"] = tagdata("USD", [inst("2025-06-30", 150e9, accn="q225",
                                                      filed="2025-08-05")])
    snap = build(gaap)

    assert snap.current_assets is None and snap.current_liabilities is None
    assert snap.balance_sheet_date == date(2026, 3, 31)


def test_a_stale_cover_count_is_not_published():
    gaap = dict(GAAP)
    from screener.engine.normalize import build_snapshot
    from helpers import facts_doc
    dei = {"EntityCommonStockSharesOutstanding": tagdata("shares", [
        inst("2020-02-01", 7e9, form="10-K", accn="k19", filed="2020-02-15")])}
    snap = build_snapshot("TEST", "0000000001", facts_doc(gaap, dei))

    assert snap.cover_shares is None


def _derived_year_gaap(income_tag):
    """A 2017 year with income, preferred dividends and a count but no EPS tag,
    beside a 2026 balance sheet (MPLX)."""
    gaap = dict(GAAP)
    gaap[income_tag] = tagdata("USD", [
        dur("2017-01-01", "2017-12-31", 1000e6, accn="k17", filed="2018-02-15")])
    gaap["PreferredStockDividendsIncomeStatementImpact"] = tagdata("USD", [
        dur("2017-01-01", "2017-12-31", 100e6, accn="k17", filed="2018-02-15")])
    gaap["WeightedAverageNumberOfDilutedSharesOutstanding"] = tagdata("shares", [
        dur("2017-01-01", "2017-12-31", 500e6, accn="k17", filed="2018-02-15")])
    return gaap


def test_an_old_year_nets_its_own_preferred_dividends():
    snap = build(_derived_year_gaap("NetIncomeLoss"))

    assert snap.annual_eps[2017].value == Decimal("1.8")


def test_income_already_available_to_common_is_not_netted_twice():
    snap = build(_derived_year_gaap("NetIncomeLossAvailableToCommonStockholdersBasic"))

    assert snap.annual_eps[2017].value == 2


def test_a_replaced_eps_keeps_its_fiscal_year():
    gaap = {
        "EarningsPerShareDiluted": tagdata("USD/shares", [
            dur("2019-12-29", "2021-01-02", 0.86, accn="k20", filed="2021-03-16"),
            dur("2019-12-29", "2021-01-02", 1.76, accn="k21", filed="2022-03-17"),
        ]),
        "NetIncomeLoss": tagdata("USD", [
            dur("2019-12-29", "2021-01-02", 5405522, accn="k20", filed="2021-03-16"),
            dur("2019-12-29", "2021-01-02", 5405522, accn="k21", filed="2022-03-17"),
        ]),
        "WeightedAverageNumberOfDilutedSharesOutstanding": tagdata("shares", [
            dur("2019-12-29", "2021-01-02", 6264521, accn="k20", filed="2021-03-16"),
            dur("2019-12-29", "2021-01-02", 6264521, accn="k21", filed="2022-03-17"),
        ]),
    }
    assert _annual_eps(gaap)[2020].provenance.fiscal_year == 2020


def _debt(**tags):
    return _with_fiscal_calendar({
        tag: tagdata("USD", [_q("2026-03-31", value)]) for tag, value in tags.items()})


def _debts(**tags):
    total, long, short = _debt_figures(_debt(**tags), None, None)
    return tuple(None if f is None else float(f.value) for f in (total, long, short))


def test_gt_long_term_total_with_maturities_plus_short_borrowings():
    """GT, 2026-09-30: the lease-inclusive total holding current maturities, plus
    the 349M of short-term borrowings that are not maturities."""
    assert _debts(ShortTermBorrowings=349e6, LongTermDebtAndCapitalLeaseObligationsCurrent=990e6,
                  DebtCurrent=1339e6, LongTermDebtAndCapitalLeaseObligations=6030e6,
                  DebtAndCapitalLeaseObligations=7020e6, LongTermDebt=6765e6) == (
        7369e6, 6030e6, 1339e6)


def test_ba_rollup_total_never_adds_debt_current():
    """BA: LongTermDebt 45,606M holds current maturities; DebtCurrent is not added."""
    assert _debts(DebtCurrent=4569e6, LongTermDebt=45606e6,
                  LongTermDebtAndCapitalLeaseObligations=41351e6) == (45606e6, 41351e6, 4569e6)


def test_mmm_long_term_is_the_rollup_less_its_noncurrent_twin():
    assert _debts(DebtCurrent=2439e6, LongTermDebt=14994e6,
                  LongTermDebtNoncurrent=12558e6) == (14994e6, 12558e6, 2439e6)


def test_noncurrent_plus_everything_due_within_a_year():
    assert _debts(LongTermDebtNoncurrent=800e6, DebtCurrent=150e6) == (950e6, 800e6, 150e6)


def test_a_credit_line_is_added_unless_it_is_the_current_maturities():
    """ARTW's 3.6M revolver is a separate borrowing; BRO's 413M credit line is its
    LongTermDebtCurrent and already inside LongTermDebt."""
    total, _, _ = _debts(LinesOfCreditCurrent=3.645e6, LongTermDebt=2.36e6,
                         LongTermDebtNoncurrent=2.0e6)
    assert total == 2.36e6 + 3.645e6
    total, long, short = _debts(LinesOfCreditCurrent=413e6, LongTermDebtCurrent=413e6,
                                LongTermDebt=7759e6, LongTermDebtNoncurrent=7346e6)
    assert (total, long, short) == (7759e6, 7346e6, 413e6)


def test_a_filed_all_in_total_is_used_as_filed():
    assert _debts(DebtLongtermAndShorttermCombinedAmount=1000e6, LongTermDebt=700e6,
                  ShortTermBorrowings=250e6)[0] == 1000e6


def _dated(**tags):
    return _with_fiscal_calendar({tag: tagdata("USD", [inst(end, value, accn=end, filed="2026-11-10")
                                                       for end, value in points])
                                  for tag, points in tags.items()})


def test_a_whole_lease_line_gives_way_to_a_newer_current_part():
    """TDW: the 10-K's 24.4M lease was all current; the September 10-Q states that
    current part as zero, so the old whole is not added to September's total."""
    total, long, short = _debt_figures(_dated(
        LongTermDebt=[("2026-09-30", 890e6)],
        LongTermDebtNoncurrent=[("2026-09-30", 803e6)],
        LongTermDebtCurrent=[("2026-09-30", 87e6)],
        FinanceLeaseLiability=[("2025-12-31", 24e6)],
        FinanceLeaseLiabilityCurrent=[("2025-12-31", 24e6), ("2026-09-30", 0)]), None, None)
    assert (float(total.value), float(long.value), float(short.value)) == (890e6, 803e6, 87e6)
    # MNRO files only the noncurrent part quarterly: the whole keeps its current part
    total, _, _ = _debt_figures(_dated(
        LongTermDebt=[("2026-09-26", 100e6)], LongTermDebtNoncurrent=[("2026-09-26", 100e6)],
        FinanceLeaseLiability=[("2026-03-28", 230e6)],
        FinanceLeaseLiabilityNoncurrent=[("2026-09-26", 176e6)]), None, None)
    assert float(total.value) == 330e6


def test_a_borrowings_line_that_is_the_current_maturities_is_not_added():
    """AMD: the 10-K tags one 874M as short-term borrowings and as current
    maturities; the September 10-Q states the maturities repaid."""
    short = _short_term_debt(_dated(
        ShortTermBorrowings=[("2025-12-27", 874e6)],
        LongTermDebtCurrent=[("2025-12-27", 874e6), ("2026-09-26", 0)]), None)
    assert float(short.value) == 0
    # Uber: a borrowings line newer than the filed maturities is their newest reading
    short = _short_term_debt(_dated(
        ShortTermBorrowings=[("2026-06-30", 1997e6)],
        LongTermDebt=[("2026-06-30", 12723e6)], LongTermDebtNoncurrent=[("2026-06-30", 10726e6)],
        LongTermDebtCurrent=[("2025-12-31", 0)]), None)
    assert float(short.value) == 1997e6






def _lease(value, end="2026-03-31"):
    return Fact(value=Decimal(str(value)), provenance=Provenance(
        concept="lease", tag="FinanceLeaseLiability", fiscal_year=None, form="10-Q",
        accession="q", filed=date(2026, 5, 5), period_end=date.fromisoformat(end)))


def _interest(tag, value, year=2025):
    return {tag: tagdata("USD", [dur(f"{year}-01-01", f"{year}-12-31", value,
                                     accn=f"k{year}", filed=f"{year + 1}-02-15")])}


def test_net_interest_income_is_not_a_debt_bill():
    assert not _debt_elsewhere(_interest("InterestIncomeExpenseNet", 900e6), _lease(100e6))
    assert _debt_elsewhere(_interest("InterestIncomeExpenseNet", -900e6), _lease(100e6))


def test_interest_from_another_capital_structure_does_not_count():
    assert not _debt_elsewhere(_interest("InterestExpense", 900e6, year=2019), _lease(100e6))
    assert _debt_elsewhere(_interest("InterestExpense", 900e6), _lease(100e6))


def test_the_long_term_investments_total_outranks_its_other_component():
    gaap = _debt(OtherLongTermInvestments=30e9, LongTermInvestments=100e9)
    found = _latest_instant(gaap, "Noncurrent investments", NONCURRENT_INVESTMENT_TAGS)

    assert found.value == 100e9


def test_debt_larger_than_total_assets_is_marked_rejected_not_left_blank():
    from screener.engine.normalize import annual_ratios
    k = lambda v: [inst("2025-12-31", v, form="10-K", accn="k25", filed="2026-02-15")]
    gaap = _with_fiscal_calendar({
        "Assets": tagdata("USD", k(100e6)),
        "StockholdersEquity": tagdata("USD", k(50e6)),
        "DebtLongtermAndShorttermCombinedAmount": tagdata("USD", k(500e6)),
        "NetIncomeLoss": tagdata("USD", [dur("2025-01-01", "2025-12-31", 5e6,
                                             accn="k25", filed="2026-02-15")]),
    })
    row = annual_ratios(gaap, {}, {}, {})[2025]

    assert "debt_to_equity" not in row
    assert row["combined_debt_rejected"] == "exceeds total assets"


def test_dera_month_end_dates_take_the_filings_own_dates():
    """MTRN's quarter ends 2026-10-02; DERA reads it as 2026-09-30."""
    from screener.engine.normalize import _with_exact_dera_dates
    companyfacts = {"us-gaap": {"Revenues": tagdata("USD", [
        dur("2026-07-04", "2026-10-02", 1, form="10-Q", accn="q3")])}}
    dimensioned = {"facts": {"us-gaap": {"Revenues": tagdata("USD", [
        {**dur("2026-07-01", "2026-09-30", 1, form="10-Q", accn="q3"),
         "end_rounded_to_month": True},
        {**dur("2026-07-01", "2026-09-30", 1, form="10-Q", accn="other"),
         "end_rounded_to_month": True},
    ])}}}
    snapped, unwitnessed = _with_exact_dera_dates(dimensioned, companyfacts)[
        "facts"]["us-gaap"]["Revenues"]["units"]["USD"]

    assert (snapped["start"], snapped["end"]) == ("2026-07-04", "2026-10-02")
    assert (unwitnessed["end"], unwitnessed["end_rounded_to_month"]) == ("2026-09-30", True)


def test_a_sheet_without_total_assets_still_withholds_stale_facts():
    """MNY tags no Assets; its 2021 goodwill must not sit beside a 2026 sheet."""
    gaap = {k: v for k, v in GAAP.items() if k != "Assets"}
    gaap["Goodwill"] = tagdata("USD", [inst("2021-12-31", 50e9, form="10-K", accn="k21",
                                            filed="2022-02-15")])
    snap = build(gaap)

    assert snap.total_assets is None
    assert snap.balance_sheet_date == date(2026, 3, 31)
    assert snap.goodwill is None
