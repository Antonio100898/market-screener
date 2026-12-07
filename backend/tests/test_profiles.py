"""Applicability profile and the filing questions a row must disclose."""
from screener.engine.profiles import (PROFILE_FINANCIAL, PROFILE_OPERATING, PROFILE_REVIEW,
                               PROFILE_SPECIAL, PROFILE_UTILITY, enrich, profile_for)


def screen_row():
    return {
        "sector": "Industrials",
        "listed": "y",
        "shares": 10_000_000,
    }


def test_profile_mapping_follows_the_sector():
    assert profile_for("Industrials") == PROFILE_OPERATING
    assert profile_for("Utilities") == PROFILE_UTILITY
    assert profile_for("Financials") == PROFILE_FINANCIAL
    assert profile_for("Real estate") == PROFILE_FINANCIAL
    assert profile_for("Shell & blank-check") == PROFILE_SPECIAL
    assert profile_for(None) == PROFILE_REVIEW
    assert set(enrich({**screen_row(), "sector": "Financials"})) == {"graham_profile", "prose_gaps"}


def test_a_bare_symbol_on_the_cover_does_not_answer_the_receipt_question():
    """AMRN's cover tags its symbol but no security title. That is not evidence
    that its statement share count and ADS price use the same basis."""
    row = screen_row()
    row.update(
        incorporation="X0|United Kingdom",
        receipt={"symbol": "AMRN", "title": "", "ratio": None, "accn": "k25"},
    )
    assert any("depositary receipt" in gap["what"] for gap in enrich(row)["prose_gaps"])


def test_a_cover_that_has_been_read_answers_the_question_instead_of_asking_it():
    """Onconova's cover says "each representing 13 Ordinary Shares": once read, the
    ratio has been applied to every per-share figure and nothing is left to ask."""
    row = screen_row()
    row["receipt"] = {"title": "American Depositary Shares, each representing 13 Ordinary Shares",
                      "ratio": "13", "accn": "0001628280-26-011946"}
    row["incorporation"] = "E9|Cayman Islands"
    assert enrich(row)["prose_gaps"] == []


def test_prose_gaps_name_the_question_the_figures_and_the_filing():
    """A foreign issuer's depositary ratio is prose on the cover. The row records what
    cannot be settled, which figures it would move, and where to read it — rather than
    guessing at a ratio or silently shipping four wrong multiples."""
    row = screen_row()
    row.update(incorporation="E9|Cayman Islands", shares=1_122_445_390,
               cover_shares=88_592_343, sources={"eps": {"accn": "0001704292-26-000015"}})
    gap = enrich(row)["prose_gaps"][0]
    assert "depositary receipt" in gap["what"] and "12.7x apart" in gap["what"]
    assert "P/NCAV" in gap["affects"]
    assert gap["accn"] == "0001704292-26-000015"


def test_a_plain_domestic_filer_has_nothing_to_check():
    row = screen_row()
    row["incorporation"] = "DE|DE"
    assert enrich(row)["prose_gaps"] == []


def test_a_symbol_sec_no_longer_lists_is_marked_not_dropped():
    """American Electric Power still files 10-Qs while its submissions index carries no
    ticker and no exchange; Farmer Brothers filed a Form 15 in May. Both still carry a
    Yahoo price here, and a price for a security nobody can buy is the one number this
    screen must never present as ordinary — so the row says so instead of hiding it."""
    row = screen_row()
    row["listed"] = None
    gap = enrich(row)["prose_gaps"][0]
    assert "still tradable" in gap["what"] and "Form 25 or Form 15" in gap["where"]
    assert "dividend yield" in gap["affects"]
