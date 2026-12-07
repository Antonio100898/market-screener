"""Every per-year share count and per-share figure sits on today's split basis."""
from decimal import Decimal

from screener.engine.normalize import (_with_fiscal_calendar,
                                annual_ratios, build_snapshot)

from helpers import GAAP, OE_GAAP, build, dur, facts_doc, inst, tagdata


def _flows(gaap, values, years):
    for tag, value in values:
        gaap[tag] = tagdata("USD", [
            dur(f"{y}-01-01", f"{y}-12-31", value, accn=f"k{str(y)[-2:]}",
                filed=f"{y + 1}-02-15")
            for y in years
        ])


def _two_for_one_in_fy2024_10k():
    """FY2023 EPS 10 -> 5 and its count 10bn -> 20bn in the FY2024 10-K."""
    gaap = dict(OE_GAAP)
    gaap["EarningsPerShareDiluted"] = tagdata("USD/shares", [
        dur("2020-01-01", "2020-12-31", 10, accn="k20", filed="2021-02-15"),
        dur("2023-01-01", "2023-12-31", 10, accn="k23", filed="2024-02-15"),
        dur("2023-01-01", "2023-12-31", 5, accn="k24", filed="2025-02-15"),
        dur("2024-01-01", "2024-12-31", 6, accn="k24", filed="2025-02-15"),
        dur("2025-01-01", "2025-12-31", 7, accn="k25", filed="2026-02-15"),
    ])
    gaap["WeightedAverageNumberOfDilutedSharesOutstanding"] = tagdata("shares", [
        dur("2020-01-01", "2020-12-31", 10e9, accn="k20", filed="2021-02-15"),
        dur("2023-01-01", "2023-12-31", 10e9, accn="k23", filed="2024-02-15"),
        dur("2023-01-01", "2023-12-31", 20e9, accn="k24", filed="2025-02-15"),
        dur("2024-01-01", "2024-12-31", 20e9, accn="k24", filed="2025-02-15"),
        dur("2025-01-01", "2025-12-31", 20e9, accn="k25", filed="2026-02-15"),
    ])
    return gaap


def test_stored_annual_counts_and_history_ratios_use_the_split_basis():
    """NVDA pattern: a pre-split year's count must be rebased like its EPS, or
    the history shows ~1/10 of today's count and a P/B ten times too low."""
    gaap = _two_for_one_in_fy2024_10k()
    _flows(gaap, (("Revenues", 400e9),), range(2020, 2026))
    _flows(gaap, (("NetIncomeLoss", 100e9),
                  ("DepreciationDepletionAndAmortization", 0),
                  ("PaymentsToAcquirePropertyPlantAndEquipment", 0)), (2020, 2025))
    gaap["StockholdersEquity"] = tagdata("USD", [
        inst("2020-12-31", 200e9, form="10-K", accn="k20", filed="2021-02-15")])

    snap = build(gaap)

    count = snap.annual_share_counts[2020]
    assert count.value == Decimal("20e9")
    assert "later split" in count.provenance.concept
    assert snap.annual_eps[2020].value == 5
    assert snap.owner_earnings.annual[2020].diluted_shares.value == Decimal("20e9")

    ratios = annual_ratios(
        _with_fiscal_calendar(gaap, cik="0000000001"), snap.annual_net_income,
        snap.annual_revenue, snap.annual_operating_income,
        annual_eps=snap.annual_eps, annual_share_counts=snap.annual_share_counts)
    assert ratios[2020]["bvps"] == 10
    assert ratios[2020]["sps"] == 20


def _split_seen_only_in_a_later_10q():
    """BKNG pattern: a 5:1 split restates FY2025's first quarter in the 10-Q
    filed after the FY2025 10-K; the 10-K's annual count is still pre-split."""
    gaap = dict(GAAP)
    gaap["EarningsPerShareDiluted"] = tagdata("USD/shares", [
        dur("2024-01-01", "2024-12-31", 5.0, accn="k24", filed="2025-02-15"),
        dur("2025-01-01", "2025-12-31", 6.0, accn="k25", filed="2026-02-15"),
        dur("2025-01-01", "2025-03-31", 1.4, form="10-Q", accn="q125", filed="2025-05-05"),
        dur("2025-01-01", "2025-03-31", 0.28, form="10-Q", accn="q126", filed="2026-05-05"),
        dur("2026-01-01", "2026-03-31", 0.32, form="10-Q", accn="q126", filed="2026-05-05"),
    ])
    gaap["WeightedAverageNumberOfDilutedSharesOutstanding"] = tagdata("shares", [
        dur("2024-01-01", "2024-12-31", 1e9, accn="k24", filed="2025-02-15"),
        dur("2025-01-01", "2025-12-31", 1e9, accn="k25", filed="2026-02-15"),
        dur("2025-01-01", "2025-03-31", 1e9, form="10-Q", accn="q125", filed="2025-05-05"),
        dur("2025-01-01", "2025-03-31", 5e9, form="10-Q", accn="q126", filed="2026-05-05"),
        dur("2026-01-01", "2026-03-31", 5e9, form="10-Q", accn="q126", filed="2026-05-05"),
    ])
    gaap["NetIncomeLoss"] = tagdata("USD", [
        dur("2024-01-01", "2024-12-31", 5e9, accn="k24", filed="2025-02-15"),
        dur("2025-01-01", "2025-12-31", 6e9, accn="k25", filed="2026-02-15"),
    ])
    gaap["CommonStockSharesOutstanding"] = tagdata("shares", [
        inst("2026-03-31", 5e9, accn="q126", filed="2026-05-05")])
    return gaap


def test_a_split_seen_after_the_latest_10k_is_not_a_basis_conflict():
    snap = build(_split_seen_only_in_a_later_10q())

    assert snap.annual_eps[2025].value == Decimal("1.2")
    assert snap.annual_share_counts[2025].value == Decimal("5e9")
    assert snap.basis_conflict is None


def test_derived_eps_uses_the_split_rebased_count():
    """FAST pattern: a year with income and a count but no EPS tag, filed before
    a later split, must not join the rebased series at its pre-split value."""
    gaap = _two_for_one_in_fy2024_10k()
    gaap["WeightedAverageNumberOfDilutedSharesOutstanding"]["units"]["shares"].append(
        dur("2018-01-01", "2018-12-31", 5e9, accn="k18", filed="2019-02-15"))
    _flows(gaap, (("NetIncomeLoss", 50e9),), (2018,))

    snap = build(gaap)

    assert snap.annual_eps[2018].value == 5
    assert "derived" in snap.annual_eps[2018].provenance.concept


def test_a_restatement_spanning_a_known_split_is_not_a_new_split():
    """AEMD: the year-ago quarter restated 50x spans a known 10x and a new 5x;
    it must not be booked as a third 50x split."""
    from screener.engine.normalize import _split_factor
    periods = {
        ("EPS", "2024-04-01", "2025-03-31"): [("2025-06-26", Decimal("-8.58")),
                                              ("2026-06-10", Decimal("-85.8"))],
        ("EPS", "2025-04-01", "2025-06-30"): [("2025-08-13", Decimal("-0.85")),
                                              ("2026-08-13", Decimal("-42.5"))],
        ("EPS", "2025-07-01", "2025-09-30"): [("2025-11-12", Decimal("-3.74")),
                                              ("2026-11-12", Decimal("-18.7"))],
    }
    assert _split_factor(periods, "2026-06-10") == Decimal("0.2")
    assert _split_factor(periods, "2025-06-26") == Decimal("0.02")


def test_a_corrected_share_count_is_not_a_split_against_the_count_trend():
    """IVPR: a 405,484 count corrected to 3,894,331 looks like a 10:1 split on the
    restated figures, while the company's count fell."""
    from screener.engine.normalize import _split_factor
    periods = {("EPS", "2024-01-01", "2024-03-31"): [("2024-05-15", Decimal("-8.97")),
                                                     ("2025-05-15", Decimal("-0.88"))]}
    shares = {
        ("W", "2023-07-01", "2023-09-30"): [("2023-11-14", Decimal("6434432"))],
        ("W", "2023-01-01", "2023-12-31"): [("2024-04-08", Decimal("6692515"))],
        ("W", "2024-01-01", "2024-03-31"): [("2024-05-15", Decimal("405484")),
                                            ("2025-05-15", Decimal("3894331"))],
        ("W", "2025-01-01", "2025-03-31"): [("2025-05-15", Decimal("3800000"))],
    }
    assert _split_factor(periods, "2024-05-15", shares) == 1
