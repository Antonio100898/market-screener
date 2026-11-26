"""Class share counts read from a filing's own XBRL instance, retained at ingest
and read offline by derive."""
import hashlib
import json

from screener import sync
from screener.sources import filing_shares
from helpers import dur, inst, tagdata

INSTANCE = b"""<?xml version="1.0" encoding="utf-8"?>
<xbrli:xbrl xmlns:xbrli="http://www.xbrl.org/2003/instance"
  xmlns:xbrldi="http://xbrl.org/2006/xbrldi"
  xmlns:us-gaap="http://fasb.org/us-gaap/2025"
  xmlns:dei="http://xbrl.sec.gov/dei/2025">
  <xbrli:context id="a"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier>
    <xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonClassAMember</xbrldi:explicitMember></xbrli:segment>
    </xbrli:entity><xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>
  <xbrli:context id="b"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier>
    <xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonClassBMember</xbrldi:explicitMember></xbrli:segment>
    </xbrli:entity><xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>
  <xbrli:context id="cover"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier>
    <xbrli:segment><xbrldi:explicitMember dimension="us-gaap:StatementClassOfStockAxis">us-gaap:CommonClassAMember</xbrldi:explicitMember></xbrli:segment>
    </xbrli:entity><xbrli:period><xbrli:instant>2026-10-15</xbrli:instant></xbrli:period></xbrli:context>
  <xbrli:context id="plain"><xbrli:entity><xbrli:identifier scheme="http://www.sec.gov/CIK">1</xbrli:identifier></xbrli:entity>
    <xbrli:period><xbrli:instant>2026-09-30</xbrli:instant></xbrli:period></xbrli:context>
  <xbrli:unit id="shares"><xbrli:measure>xbrli:shares</xbrli:measure></xbrli:unit>
  <us-gaap:CommonStockSharesOutstanding contextRef="a" unitRef="shares" decimals="-6">82400000</us-gaap:CommonStockSharesOutstanding>
  <us-gaap:CommonStockSharesOutstanding contextRef="b" unitRef="shares" decimals="-6">53400000</us-gaap:CommonStockSharesOutstanding>
  <dei:EntityCommonStockSharesOutstanding contextRef="cover" unitRef="shares" decimals="INF">82465412</dei:EntityCommonStockSharesOutstanding>
  <us-gaap:Assets contextRef="plain" unitRef="shares">1</us-gaap:Assets>
</xbrli:xbrl>"""

Q3 = dict(form="10-Q", accn="0000000001-26-000003", filed="2026-10-22")
CIK = "0000000001"


def test_parse_reads_class_counts_in_the_dataset_spelling():
    entries = filing_shares.parse_instance(INSTANCE, accession=Q3["accn"], form="10-Q",
                                           filed="2026-10-22")
    by = {(e["ns"], e["end"], e["segments"]): e["val"] for e in entries}
    assert by == {
        ("us-gaap", "2026-09-30", "StatementClassOfStock=CommonClassA;"): 82.4e6,
        ("us-gaap", "2026-09-30", "StatementClassOfStock=CommonClassB;"): 53.4e6,
        ("dei", "2026-10-15", "StatementClassOfStock=CommonClassA;"): 82465412,
    }


def _retain(cache, accession=Q3["accn"]):
    document = "x-20260930_htm.xml"
    raw = filing_shares.instance_path(cache, CIK, accession, document)
    raw.parent.mkdir(parents=True)
    raw.write_bytes(INSTANCE)
    record = {"accession": accession, "form": "10-Q", "filed": "2026-10-22",
              "document": document, "sha256": hashlib.sha256(INSTANCE).hexdigest(),
              "entries": filing_shares.parse_instance(INSTANCE, accession=accession,
                                                      form="10-Q", filed="2026-10-22")}
    filing_shares.retained_path(cache, CIK).write_text(json.dumps({"filings": [record]}))


def _companyfacts():
    return {"facts": {"us-gaap": {
        "Assets": tagdata("USD", [inst("2026-09-30", 900e6, **Q3)]),
        "Liabilities": tagdata("USD", [inst("2026-09-30", 400e6, **Q3)]),
        "WeightedAverageNumberOfDilutedSharesOutstanding": tagdata("shares", [
            dur("2026-07-01", "2026-09-30", 120e6, **Q3)]),
    }, "dei": {}}}


def test_derive_reads_retained_class_counts_offline(tmp_path):
    (tmp_path / f"companyfacts_{CIK}.json").write_text(json.dumps(_companyfacts()))
    _, (status, row) = sync._derive_cached_worker((CIK, "NEW", None, str(tmp_path)))
    assert row["shares"] == 120e6                      # weighted proxy, nothing retained
    _retain(tmp_path)
    _, (status, row) = sync._derive_cached_worker((CIK, "NEW", None, str(tmp_path)))
    assert row["shares"] == 135.8e6
    parts = row["sources"]["shares"]["components"]
    assert [p["segments"] for p in parts] == ["StatementClassOfStock=CommonClassA;",
                                             "StatementClassOfStock=CommonClassB;"]
    assert {p["accn"] for p in parts} == {Q3["accn"]}


def test_dataset_wins_for_a_filing_it_covers(tmp_path):
    _retain(tmp_path)
    dataset = {"facts": {"us-gaap": {"CommonStockSharesOutstanding": tagdata("shares", [
        {**inst("2026-09-30", 80e6, **Q3), "segments": "StatementClassOfStock=CommonClassA;"}])}}}
    merged = filing_shares.with_filing_shares(dataset, tmp_path, CIK)
    assert merged is dataset


def test_retained_bytes_that_no_longer_match_are_ignored(tmp_path):
    _retain(tmp_path)
    raw = next((tmp_path / "filing-shares").rglob("*.xml"))
    raw.write_bytes(INSTANCE.replace(b"53400000", b"53400001"))
    assert filing_shares.with_filing_shares(None, tmp_path, CIK) is None
