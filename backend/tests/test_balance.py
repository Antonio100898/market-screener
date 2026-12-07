"""Settled debt and the dated inputs behind tangible book."""
from dataclasses import replace
from datetime import date
from decimal import Decimal

from screener.engine.balance import (oldest_end, settled_debt, tangible_book_inputs,
                              tangible_book_refusal)
from screener.engine.models import Fact, FinancialSnapshot, Provenance


def F(concept, value, end=date(2026, 3, 31)):
    return Fact(
        Decimal(str(value)),
        Provenance(concept, f"us-gaap:{concept}", 2026, "10-K", "0000000000-26-000001",
                   date(2026, 5, 2), end),
    )


def snap(**overrides):
    base = dict(
        cik="0000000001",
        ticker="TEST",
        annual_eps={},
        annual_net_income={},
        ttm_net_income=None,
        ttm_eps=None,
        ttm_eps_inputs=(),
        current_assets=F("AssetsCurrent", 300),
        current_liabilities=F("LiabilitiesCurrent", 150),
        long_term_debt=F("LongTermDebtNoncurrent", 100),
        short_term_debt=F("LongTermDebtCurrent", 10),
        total_assets=F("Assets", 1000),
        total_liabilities=F("Liabilities", 400),
        goodwill=F("Goodwill", 50),
        intangibles=F("IntangibleAssetsNetExcludingGoodwill", 30),
        preferred_stock=None,
        shares_outstanding=F("CommonStockSharesOutstanding", 10),
        balance_sheet_date=date(2026, 3, 31),
    )
    base.update(overrides)
    return FinancialSnapshot(**base)


def test_long_plus_short_debt_is_the_settled_figure():
    assert settled_debt(snap())[0] == Decimal("110")


def test_missing_debt_tag_is_unknown_not_zero():
    value, _, missing = settled_debt(snap(short_term_debt=None))
    assert value is None
    assert missing == ["short-term debt"]


def test_assumed_zero_debt_settles_at_zero():
    value, _, _ = settled_debt(snap(long_term_debt=None, short_term_debt=None,
                                    assumed_zero=frozenset({"debt"})))
    assert value == Decimal("0")


def test_a_rollup_smaller_than_its_parts_does_not_win():
    """PANL: a $38.5M current-line rollup beside $276.8M of tagged parts. The
    engine never offers such a fragment as the total; the parts settle it."""
    from screener.engine.normalize import build_snapshot
    from helpers import GAAP, facts_doc, inst, tagdata
    gaap = dict(GAAP)
    for tag, value in (
            ("LongTermDebtAndCapitalLeaseObligationsIncludingCurrentMaturities", 38521000),
            ("LongTermDebtAndCapitalLeaseObligations", 235638000),
            ("LongTermDebtCurrent", 41155000)):
        gaap[tag] = tagdata("USD", [inst("2026-03-31", value, accn="q126")])
    value, _, _ = settled_debt(build_snapshot("TEST", "0000000001", facts_doc(gaap)))
    assert value == Decimal("276793000")


def test_a_rollup_larger_than_the_parts_still_wins():
    value, _, _ = settled_debt(snap(total_debt=F("DebtAndCapitalLeaseObligations", 652600000),
                                    long_term_debt=F("LongTermDebtNoncurrent", 15300000),
                                    short_term_debt=F("LongTermDebtCurrent", 7300000)))
    assert value == Decimal("652600000")


def test_newer_representation_wins_over_the_larger_one():
    old = date(2025, 12, 31)
    value, inputs, _ = settled_debt(snap(total_debt=F("DebtCurrentAndNoncurrent", 500),
                                         long_term_debt=F("LongTermDebtNoncurrent", 900, old),
                                         short_term_debt=F("LongTermDebtCurrent", 10, old)))
    assert value == Decimal("500")
    assert [f.provenance.concept for f in inputs] == ["DebtCurrentAndNoncurrent"]


def test_tangible_book_is_dated_by_its_oldest_piece():
    piece = replace(F("SecuredDebt", 1).provenance, period_end=date(2024, 6, 30))
    assets = Fact(Decimal(1000), replace(F("Assets", 1000).provenance, components=(piece,)))
    s = snap(total_assets=assets)
    assert oldest_end(tangible_book_inputs(s)) == date(2024, 6, 30)
    assert "2024-06-30" in tangible_book_refusal(s)


def test_missing_tangible_book_input_is_unknown_not_refused():
    assert tangible_book_refusal(snap(goodwill=None)) is None


def test_non_positive_share_count_refuses_tangible_book():
    s = snap(shares_outstanding=F("CommonStockSharesOutstanding", 0))
    assert tangible_book_refusal(s) == "non-positive shares outstanding"


def test_current_tangible_book_is_not_refused():
    assert tangible_book_refusal(snap()) is None
