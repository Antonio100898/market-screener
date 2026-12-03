"""Filing share counts that derive merges are retained as input evidence, with the instances they came from."""
import hashlib
import json
from types import SimpleNamespace

from screener.company_import import CompanyImporter, RetainedArtifact
from screener.sources import filing_shares

CIK = "0000001800"


def importer(cache):
    value = object.__new__(CompanyImporter)
    value.cache_dir = cache
    value._retain = lambda raw, media_type, role, locator=None: (
        RetainedArtifact(role, SimpleNamespace(content_sha256=hashlib.sha256(raw).hexdigest(), media_type=media_type), locator), raw)
    return value


def test_records_and_each_matching_instance_are_retained(tmp_path):
    kept, stale = b"<xbrl>kept</xbrl>", b"<xbrl>stale</xbrl>"
    records = [dict(accession="0000001800-26-000077", document="abt-20260930_htm.xml", sha256=hashlib.sha256(kept).hexdigest()),
               dict(accession="0000001800-26-000050", document="abt-20260630_htm.xml", sha256="0" * 64)]
    for record, raw in zip(records, (kept, stale)):
        path = filing_shares.instance_path(tmp_path, CIK, record["accession"], record["document"])
        path.parent.mkdir(parents=True)
        path.write_bytes(raw)
    raw_records = json.dumps({"filings": records}).encode()
    filing_shares.retained_path(tmp_path, CIK).write_bytes(raw_records)
    retained = importer(tmp_path)._filing_shares(CIK)
    assert [(item.role, item.artifact.content_sha256, item.locator) for item in retained] == [
        ("sec_filing_shares_records", hashlib.sha256(raw_records).hexdigest(), None),
        ("sec_filing_shares_instance", records[0]["sha256"], "0000001800-26-000077/abt-20260930_htm.xml")]


def test_company_without_filing_share_counts_retains_nothing_extra(tmp_path):
    assert importer(tmp_path)._filing_shares(CIK) == []
