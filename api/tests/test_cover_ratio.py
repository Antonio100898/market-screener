from decimal import Decimal

import pytest

from screener.sources.cover import depositary_ratio


@pytest.mark.parametrize("title, ratio", [
    ("American Depositary Shares, each representing one-half of one ordinary share",
     Decimal("0.5")),
    ("American depositary shares, each representing 0.5 of one ordinary share",
     Decimal("0.5")),
    ("American Depositary Shares, each representing ten (10) ordinary shares", 10),
    ("American Depositary Shares (each representing 1/10 of one ordinary share)",
     Decimal("0.1")),
    ("American Depositary Shares, each representing two hundred fifty ordinary shares", 250),
    ("American Depositary Shares, each representing thirty ordinary shares", 30),
    ("American Depositary Shares, each representing thirty-five Class A ordinary shares", 35),
    ("American Depositary Shares, each representing fourteen ordinary shares", 14),
    ("American Depositary Shares, each representing one-quarter of one ordinary share",
     Decimal("0.25")),
    ("American Depositary Shares, each representing two-thirds of an ordinary share",
     Decimal(2) / 3),
    ("American Depositary Shares, each representing 1,000 Ordinary Shares", 1000),
    ("American Depositary Shares, each of which represents 2.5 ordinary shares",
     Decimal("2.5")),
    ("ADSs, each ADS representing 3 Class A ordinary shares, par value US$0.0001", 3),
    ("American Depositary Shares, each representing one (1) ordinary share", 1),
    # PDD's cover as filed: its layout fused the words at line breaks
    ("American Depositary Shares (one Americandepositary share representing four "
     "Class Aordinary shares, par value US$0.000005 per share)", 4),
    ("American Depositary Shares, each representing one thousand two hundred "
     "ordinary shares", 1200),
])
def test_ratio_reads_numbers_and_fractions(title, ratio):
    assert depositary_ratio(title) == ratio


@pytest.mark.parametrize("title", [
    # a spelled number and its digits that disagree are not trusted
    "American Depositary Shares, each representing ten (12) ordinary shares",
    "American Depositary Shares, each representing 1. 5 ordinary shares",
    "American Depositary Shares, each representing an interest in 20 shares",
    "American Depositary Shares, each representing zero ordinary shares",
    "American Depositary Shares, each representing several ordinary shares",
    "American Depositary Shares, each representing twenty ten ordinary shares",
    "American Depositary Shares, each representing one hundred hundred ordinary shares",
    "American Depositary Shares, each representing 1/0 of one ordinary share",
    "Depositary Shares, each representing a 1/1,000th interest in a share of 6.375% "
    "Series A Preferred Stock",
    "Common Stock, $0.01 par value; each share representing one vote",
    "Depositary Shares each representing 1/100th of a share of 6.125% Series D "
    "Cumulative Redeemable Preferred Stock",
    "American Depositary Shares, each representing one thousand one thousand ordinary shares",
])
def test_ratio_is_none_when_the_quantity_cannot_be_read_exactly(title):
    assert depositary_ratio(title) is None
