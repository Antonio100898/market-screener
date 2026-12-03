import pytest
from types import SimpleNamespace

from screener.company_import import ImportedCompany, RetainedArtifact
from screener.company_queries import _changes
from screener.retained_release import RETRIEVAL, RetainedReleaseError, source_records


def _company(system, issuer, roles, ticker="ABT"):
    artifacts = tuple(RetainedArtifact(role, SimpleNamespace(content_sha256=f"{index:064x}"), locator)
                      for index, (role, locator) in enumerate(roles, 1))
    return ImportedCompany(ticker, system, issuer, f"{system.lower()}:{issuer}", SimpleNamespace(snapshot_id=1), artifacts)


def test_sec_inputs_become_issuer_aggregates_and_one_declared_cover_filing():
    company = _company("SEC", "0000001800", [("official_api_facts", None), ("dimensioned_facts", None),
                                             ("structured_cover_identity", None), ("official_sec_ticker_mapping", None)])
    records = source_records(company, accession="0000001800-26-000001")
    kinds = {(item.item_kind, item.source_key): (url, declare) for item, url, _, _, declare in records}
    assert kinds[("aggregate", "retained/official_api_facts/0000001800")] == (
        "https://data.sec.gov/api/xbrl/companyfacts/CIK0000001800.json", False)
    assert ("aggregate", "retained/dimensioned_facts/0000001800") in kinds
    assert ("aggregate", "retained/official_sec_ticker_mapping/0000001800") in kinds
    assert ("resource", f"retained/0000001800-26-000001/structured_cover_identity/{3:064x}") in kinds
    filing = [r for r in records if r[0].item_kind == "filing"]
    assert len(filing) == 1 and filing[0][4] is True and filing[0][3] == f"{3:064x}"
    assert filing[0][0].source_key == "retained/0000001800-26-000001"
    assert all(item.issuer_source_identifier == "0000001800" for item, *_ in records)
    assert all(metadata["retrieval"] == RETRIEVAL for _, _, metadata, _, _ in records)


def test_sec_without_cover_declares_the_company_facts_filing_list():
    company = _company("SEC", "0000001800", [("official_api_facts", None), ("official_sec_ticker_mapping", None)])
    filing = [r for r in source_records(company, accession=None) if r[0].item_kind == "filing"]
    assert filing[0][0].source_key == "retained/company-facts-filings/0000001800"
    assert filing[0][3] == f"{1:064x}"


def test_edinet_archives_are_declared_filings_and_derived_facts_are_skipped():
    company = _company("EDINET", "E00001", [("canonical_edinet_facts", None), ("raw_filing", "S100ABCD"),
                                            ("raw_filing", "S100EFGH")], ticker="1234.T")
    records = source_records(company, accession=None)
    assert [(r[0].item_kind, r[0].source_key, r[4]) for r in records] == [
        ("filing", "retained/S100ABCD", True), ("filing", "retained/S100EFGH", True)]


@pytest.mark.parametrize("system,issuer,roles,accession", [
    ("SEC", "0000001800", [("official_api_facts", None), ("unexpected_input", None)], None),
    ("SEC", "0000001800", [("official_api_facts", None), ("structured_cover_identity", None)], None),
    ("EDINET", "E00001", [("raw_filing", None)], None),
    ("COMPANY_ADAPTER", "IFRS-ADIDAS-AG", [("raw_filing", "x")], None),
])
def test_unmapped_or_unlocated_inputs_fail_closed(system, issuer, roles, accession):
    with pytest.raises(RetainedReleaseError):
        source_records(_company(system, issuer, roles), accession=accession)


def test_revision_changes_list_old_and_new_values_and_never_zero_for_missing():
    old = {"debt": 10.0, "eps": {"2024": 1, "2025": 2}, "gone": 3, "same": [1, 2]}
    new = {"debt": 12.5, "eps": {"2024": 1, "2025": 2.5}, "added": 0, "same": [1, 2]}
    assert _changes(old, new) == [
        {"path": "added", "old": None, "new": 0, "status": "ADDED"},
        {"path": "debt", "old": 10.0, "new": 12.5, "status": "CHANGED"},
        {"path": "eps.2025", "old": 2, "new": 2.5, "status": "CHANGED"},
        {"path": "gone", "old": 3, "new": None, "status": "REMOVED"},
    ]
    assert _changes({"x": 1}, {"x": 1.0}) == []


def test_filing_share_inputs_are_observed_under_their_own_filing():
    company = _company("SEC", "0000001800", [("official_api_facts", None), ("sec_filing_shares_records", None),
                                             ("sec_filing_shares_instance", "0000001800-26-000077/abt-20260930_htm.xml")])
    kinds = {(item.item_kind, item.source_key): (url, metadata, declare) for item, url, metadata, _, declare in
             source_records(company, accession=None)}
    url, _, declare = kinds[("aggregate", "retained/sec_filing_shares_records/0000001800")]
    assert url == "https://data.sec.gov/submissions/CIK0000001800.json" and declare is False
    url, metadata, declare = kinds[("resource", "retained/0000001800-26-000077/sec_filing_shares_instance/abt-20260930_htm.xml")]
    assert url == "https://www.sec.gov/Archives/edgar/data/1800/000000180026000077/abt-20260930_htm.xml"
    assert (metadata["accession"], declare) == ("0000001800-26-000077", False)
    with pytest.raises(RetainedReleaseError, match="accession and document"):
        source_records(_company("SEC", "0000001800", [("official_api_facts", None), ("sec_filing_shares_instance", None)]),
                       accession=None)
