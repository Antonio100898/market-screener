"""SEC cover identity parsing and class policy."""

from decimal import Decimal

import pytest

from screener.sources import cover
from tests.helpers import ixbrl_cover


def test_primary_document_is_stored_under_its_accession_and_a_path_name_is_refused(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from screener.sources.edgar import EdgarClient
    from tests.helpers import source_files
    files = source_files()
    client = EdgarClient(cache_dir=tmp_path, files=files)
    fetched = []
    monkeypatch.setattr(client, "fetch", lambda url: fetched.append(url) or SimpleNamespace(data=b"<html/>"))

    assert client.main_document("0000001800", "0001104659-26-043468", "issuer-20251231.htm") == b"<html/>"
    stored = files.filing("sec_main_document", "0001104659-26-043468")
    assert stored.url == fetched[0] == (
        "https://www.sec.gov/Archives/edgar/data/1800/000110465926043468/issuer-20251231.htm")

    assert client.main_document("0000001800", "0001104659-26-043469", "../other.htm") is None
    assert len(fetched) == 1
    assert files.filing("sec_main_document", "0001104659-26-043469") is None


def test_later_filing_lists_one_exact_class_symbol_and_exchange():
    page = (
        "Our Class A Ordinary Shares are listed on Nasdaq Capital Market tier "
        "of The Nasdaq Stock Market LLC under the symbol “ZTG”."
    )

    assert cover.listed_securities(page) == [{
        "title": "Class A Ordinary Shares",
        "symbol": "ZTG",
        "exchange": "Nasdaq",
    }]


def test_later_filing_does_not_treat_an_otc_alias_as_a_listed_exchange():
    page = "Our Ordinary Shares are traded on OTC Markets under the symbol ABLZF."

    assert cover.listed_securities(page) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "American Depositary Shares, each representing four (4) ordinary shares",
            Decimal("4"),
        ),
        (
            "American Depositary Shares, each representing one-tenth of one ordinary share",
            Decimal("0.1"),
        ),
        (
            "American depositary shares, every 3 of which represent 40 Class A common shares",
            Decimal(40) / Decimal(3),
        ),
        (
            "American Depositary Shares, each representing one half of one ordinary share",
            Decimal("0.5"),
        ),
        (
            "American depositary shares, each six (6) ADSs representing one (1) "
            "Class A ordinary share",
            Decimal(1) / Decimal(6),
        ),
        (
            "American depositary shares, each ADS representing one and one quarter "
            "ordinary shares",
            Decimal("1.25"),
        ),
        (
            "American depositary shares, with every 13 ADSs representing 10 "
            "Class A ordinary shares",
            Decimal(10) / Decimal(13),
        ),
        ("Where ADSs are held, two ADSs represent one share", Decimal("0.5")),
        (
            "ADSs, representing an equal number of Ordinary Shares, are traded on NYSE",
            Decimal("1"),
        ),
        (
            "The Class A American Depositary Shares each represent one Class A Ordinary Share",
            Decimal("1"),
        ),
        (
            "Our ADSs have been listed since 2003, each representing one common "
            "ordinary share",
            Decimal("1"),
        ),
        (
            "American Depositary Shares, each representing half a Class B Share",
            Decimal("0.5"),
        ),
        (
            "American Depositary Shares, every threerepresenting two Class A "
            "ordinary shares",
            Decimal(2) / Decimal(3),
        ),
        (
            "American Depositary Shares, each representing five thousand Ordinary Shares",
            Decimal("5000"),
        ),
        (
            "American Depositary Shares(each representing one RELX PLC ordinary share)",
            Decimal("1"),
        ),
        (
            "American Depositary Shares, or ADSs,** each representing one of our "
            "common shares",
            Decimal("1"),
        ),
        (
            "American depositary shares (one American depositary share representing "
            "twenty Class A Ordinary Shares)",
            Decimal("20"),
        ),
        (
            "American Depositary Shares, each representing five ordinary shares",
            Decimal("5"),
        ),
        (
            "American Depositary Shares, each representing eight ordinary shares",
            Decimal("8"),
        ),
        (
            "American Depositary Shares. Each receipt represents ten shares of "
            "common stock.",
            Decimal("10"),
        ),
    ],
)
def test_direct_depositary_relations_return_exact_decimals(text, expected):
    assert cover.depositary_ratio(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "American Depositary Shares, each representing 10 BD units",
        "American Depositary Shares, each representing 10 units",
        "American Depositary Shares, each representing one preferred share",
        (
            "Each ADS represents ten CPOs and each CPO represents one Series A share. "
            "Our ADSs, each representing 10 of our Series A shares, are listed on NYSE."
        ),
        "American Depositary Shares, each representing zero ordinary shares",
        "American Depositary Shares, each representing -2 ordinary shares",
        "Common Stock, $0.25 Par Value",
    ],
)
def test_non_direct_or_nonpositive_relations_stay_unresolved(text):
    assert cover.depositary_ratio(text) is None


def test_all_direct_relations_must_agree():
    assert cover.depositary_ratio(
        "Two ADSs represent one ordinary share. Each ADS represents one half "
        "of one ordinary share."
    ) == Decimal("0.5")
    assert cover.depositary_ratio(
        "Each ADS represents eight common shares. Historical ADSs each represented "
        "one common share."
    ) is None


@pytest.mark.parametrize("title,expected", [
    ("American depositary shares, each of which represents two shares of common stock", Decimal("2")),
    ("American Depositary Receipts, each of which represents one half of one ordinary share", Decimal("0.5")),
    ("American Depositary Shares, each of which represents two (2) Class A ordinary shares", Decimal("2")),
    ("American Depositary Shares, each of which represents two (3) ordinary shares", None),
    ("American Depositary Shares, each of which represents zero ordinary shares", None),
    ("American Depositary Shares, each of which represents -2 ordinary shares", None),
    ("American Depositary Shares, each of which represents two preferred shares", None),
    ("American Depositary Shares, each of which represents two CPOs", None),
    ("American Depositary Shares, some of which represent two ordinary shares", None),
    ("American Depositary Shares, each of which may represent two ordinary shares", None),
    ("American Depositary Shares, each of which represents two ordinary shares. Each ADS represents three ordinary shares.", None),
])
def test_distributive_depositary_relation_keeps_positive_unique_direct_basis(title, expected):
    assert cover.depositary_ratio(title) == expected


@pytest.mark.parametrize("title,expected", [
    ("Common Shares (including Rights under Shareholder Rights Plan) of TC Energy Corporation", True),
    ("Common Stock, including Rights under the Shareholder Rights Plan", True),
    ("Ordinary Shares (including Rights under Shareholder Rights Plan)", True),
    ("Rights under Shareholder Rights Plan to purchase Common Shares", False),
    ("Common Share Rights under Shareholder Rights Plan", False),
    ("Preferred Shares (including Rights under Shareholder Rights Plan)", False),
    ("Warrants to Purchase Common Shares (including Rights under Shareholder Rights Plan)", False),
    ("Common Shares (including Subscription Rights under Shareholder Rights Plan)", False),
    ("Common Shares (including Rights under Shareholder Rights Plan and warrants)", False),
    ("Common Shares (including Rights under Shareholder Rights Plan), Preferred Shares", False),
])
def test_attached_shareholder_plan_rights_do_not_change_the_primary_class(title, expected):
    assert cover.is_common_equity_security(title) is expected


def test_cover_keeps_one_compound_ads_class_and_matches_its_exact_component():
    page = ixbrl_cover(
        ("dei:AdrMember", "American Depositary Shares, each representing one common share",
         "SUZB3/SUZ"),
        ("suz:Notes2029Member", "6.000% Notes due 2029", "SUZ/29"),
    )

    assert cover.securities(page) == [
        {"title": "American Depositary Shares, each representing one common share",
         "symbol": "SUZB3/SUZ"},
        {"title": "6.000% Notes due 2029", "symbol": "SUZ/29"},
    ]
    assert cover.symbol_matches(
        "SUZB3/SUZ", "American Depositary Shares", "SUZ"
    ) is True
    assert cover.symbol_matches("SUZ/29", "6.000% Notes due 2029", "SUZ") is False


def test_tagged_cover_pairs_title_and_symbol_by_share_class():
    page = ixbrl_cover(
        ("us-gaap:CommonClassAMember", "Class A Common Stock", "GOOGL"),
        ("goog:CapitalClassCMember", "Class C Capital Stock", "GOOG"),
    )
    # the symbol fact can sit far from its title, in another context with the same class
    page = page.replace(
        b'<ix:nonNumeric name="dei:TradingSymbol" contextRef="c1">GOOG</ix:nonNumeric>', b""
    ).replace(b"</ix:resources>", b'<xbrli:context id="later"><xbrli:entity><xbrli:identifier '
              b'scheme="http://www.sec.gov/CIK">0000000001</xbrli:identifier><xbrli:segment>'
              b'<xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">'
              b"goog:CapitalClassCMember</xbrldi:explicitMember></xbrli:segment></xbrli:entity>"
              b"<xbrli:period><xbrli:startDate>2025-01-01</xbrli:startDate><xbrli:endDate>"
              b"2025-12-31</xbrli:endDate></xbrli:period></xbrli:context></ix:resources>"
    ).replace(b"</body>", b'<p><ix:nonNumeric name="dei:TradingSymbol" contextRef="later">'
              b"GOOG</ix:nonNumeric></p></body>")

    assert cover.securities(page) == [
        {"title": "Class A Common Stock", "symbol": "GOOGL"},
        {"title": "Class C Capital Stock", "symbol": "GOOG"},
    ]


def test_tagged_cover_drops_classes_without_a_real_symbol():
    page = ixbrl_cover(
        ("us-gaap:CommonStockMember", "Ordinary Shares", None),
        ("dei:AdrMember", "American depositary shares", "ADAG"),
        ("x:PlaceholderMember", "Class A Ordinary shares", "N/A"),
    )

    assert cover.securities(page) == [
        {"title": "American depositary shares", "symbol": "ADAG"},
    ]


def test_tagged_cover_reads_one_undimensioned_class():
    page = ixbrl_cover((None, "American Depositary Shares, each representing twenty (20) "
                              "Ordinary Shares", "AMRN"))

    assert cover.securities(page) == [{
        "title": "American Depositary Shares, each representing twenty (20) Ordinary Shares",
        "symbol": "AMRN",
    }]


def test_tagged_cover_title_follows_continuations_and_skips_excluded_text():
    page = ixbrl_cover(("dei:AdrMember", "American Depositary Shares,", "ZLAB")).replace(
        b"American Depositary Shares,</ix:nonNumeric>",
        b"American Depositary Shares,<ix:exclude> page 2 </ix:exclude></ix:nonNumeric>",
    ).replace(b'contextRef="c0">American', b'contextRef="c0" continuedAt="k1">American').replace(
        b"</body>", b'<ix:continuation id="k1">each representing 10 Ordinary Shares'
                    b"</ix:continuation></body>",
    )

    [security] = cover.securities(page)
    assert security["title"] == "American Depositary Shares, each representing 10 Ordinary Shares"
    assert cover.depositary_ratio(security["title"]) == Decimal("10")


def test_tagged_cover_withholds_a_class_tagged_with_two_different_values():
    page = ixbrl_cover(("us-gaap:CommonStockMember", "Common Stock", "ABC")).replace(
        b"</body>", b'<ix:nonNumeric name="dei:TradingSymbol" contextRef="c0">XYZ'
                    b"</ix:nonNumeric></body>",
    )

    assert cover.securities(page) == []


def test_tagged_cover_ignores_untagged_documents_and_other_namespaces():
    assert cover.securities(b"<html><body>Title of 12(b) Security Common Stock "
                            b"Trading Symbol ABC</body></html>") == []
    assert cover.securities(b"not xml <<") == []
    other = ixbrl_cover((None, "Common Stock", "ABC")).replace(
        b'xmlns:dei="http://xbrl.sec.gov/dei/2024"', b'xmlns:dei="http://example.com/other"'
    )
    assert cover.securities(other) == []

def test_common_class_with_attached_rights_is_not_a_rights_security():
    accepted = (
        "American Depositary Shares, each representing the right to receive one ordinary share, "
        "par value €0.49 per share",
        "Common Stock, including the Preferred Stock Purchase Rights",
        "Common Shares, including associated Preferred Share Purchase Rights under the agreement",
        "Common Shares, $0.001 par value, including associated Share Purchase Rights under the "
        "Shareholder Protection Rights Agreement",
        "Common shares, no par value (together with associatedcommon share purchase rights)",
        "Common shares (including common share purchase rights)",
    )
    rejected = (
        "Rights to purchase Common Shares",
        "Subscription Rights to purchase Ordinary Shares",
        "Share Purchase Rights",
        "Common Share Purchase Rights",
        "Preferred Shares, together with associated common share purchase rights",
        "Common Shares, including common share purchase rights and warrants",
        "Warrants to Purchase Common Stock",
        "Preferred shares",
        "6.000% Notes due 2029",
        "Gold Shares ETNs due 2033",
    )

    assert all(cover.is_common_equity_security(title) for title in accepted)
    assert not any(cover.is_common_equity_security(title) for title in rejected)


@pytest.mark.parametrize("title,expected", [
    ("CMS Energy Corporation Depositary Shares", False),
    ("Depositary Shares, each representing a 1/1,000th interest in a share", False),
    ("Depositary Shrs, each representing 1/40th intrst in a shr of 5.875% Non-Cum. Perp Pref Stock, Srs E", False),
    ("Depository Shares, Each Representing 1/40th Interest in a Share of 4.375% Fixed Rate", False),
    ("American Depositary Shares", True),
    ("Global Depositary Shares", True),
    ("ADSs, each representing two ordinary shares", True),
    ("Depositary Shares, each representing two ordinary shares", True),
    ("Depositary Units of Icahn Enterprises L.P. Representing Limited Partner Interests", True),
])
def test_plain_depositary_shares_are_preferred_interests_not_common_equity(title, expected):
    assert cover.is_common_equity_security(title) is expected


def test_partnership_depositary_units_are_the_partnership_units_not_receipts():
    title = "Depositary Units of Icahn Enterprises L.P. Representing Limited Partner Interests"
    assert cover.is_common_equity_security(title)
    assert not cover.is_depositary_security(title)
    assert cover.depositary_ratio(title) is None
    assert cover.is_depositary_security("American Depositary Shares, each representing 10 units")
