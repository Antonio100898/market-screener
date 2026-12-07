"""Receipt and unary transforms retain honest source evidence."""
from dataclasses import replace
from datetime import date
from decimal import Decimal

from screener.engine import normalize, sync
from screener.engine.models import Fact, Provenance
from tests.helpers import OE_GAAP, build, inst, tagdata


def rich_provenance():
    return Provenance("EPS", "native:EPS", 2025, "6-K", "source", date(2026, 2, 1),
        date(2025, 12, 31), date(2025, 1, 1), segments="Class=Ordinary",
        unit="AUD/shares", document="statement.htm", canonical_tag="EarningsPerShareDiluted",
        annual_accession="annual", annual_form="20-F", annual_filed=date(2026, 3, 1))


def test_receipt_transform_retains_exact_source_metadata_and_components():
    p = replace(rich_provenance(), components=(rich_provenance(),))
    fact = Fact(Decimal("2"), p)
    parts = {"annual_eps": {2025: fact}, "ttm_eps_inputs": (fact,),
             "shares": fact, "annual_dividends_per_share": {2025: fact}}
    normalize._restate_onto_receipt(parts, Decimal("40"), "cover-accession")
    for output, value in ((parts["annual_eps"][2025], Decimal("80")),
        (parts["ttm_eps_inputs"][0], Decimal("80")), (parts["shares"], Decimal(".05")),
        (parts["annual_dividends_per_share"][2025], Decimal("80"))):
        assert output.value == value
        assert output.provenance == replace(p, concept=output.provenance.concept)


def test_owner_capital_sources_share_complete_provenance_serializer():
    snap = build(OE_GAAP)
    p = rich_provenance()
    leaf = Fact(Decimal("100"), p)
    capital = Fact(Decimal("100"), replace(p, components=(p,)))
    oe = replace(snap.owner_earnings, invested_capital_beginning=capital,
        all_capex_floor=replace(snap.owner_earnings.all_capex_floor,
            provenance=replace(p, components=(p, p, p))))
    row = sync._owner_earnings_row(replace(snap, owner_earnings=oe))
    expected = sync._source(leaf)
    assert expected["start"] == "2025-01-01"
    assert expected["canonical_tag"] == "EarningsPerShareDiluted"
    assert row["invested_capital_evidence"]["beginning"]["sources"] == [expected]
    assert row["sources"]["reported_earnings"] == expected


def test_combined_intangibles_unary_zero_preserves_source_context():
    e = {**inst("2025-12-31", 100, form="20-F"), "segments": "Class=Ordinary",
         "_source_unit": "EUR", "_source_document": "report.htm",
         "_annual_accession": "annual", "_annual_form": "20-F", "_annual_filed": "2026-03-01"}
    goodwill, combined = normalize._combined_goodwill_and_intangibles(
        {"IntangibleAssetsNetIncludingGoodwill": tagdata("USD", [e])}, None)
    assert goodwill.value == 0 and combined.value == 100
    assert goodwill.provenance == replace(combined.provenance, concept=goodwill.provenance.concept)
