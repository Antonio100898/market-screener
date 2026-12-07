"""Filing share counts that derive merges are retained as input evidence, with the instances they came from."""
import hashlib
import json
from types import SimpleNamespace

from screener.ingest.company_import import CompanyImporter, RetainedArtifact
from screener.sources import filing_shares
from tests.helpers import source_files, store_filing_shares_instance

CIK = "0000001800"


def importer(files):
    value = object.__new__(CompanyImporter)
    value.files = files
    value._retain = lambda raw, media_type, role, locator=None: (
        RetainedArtifact(role, SimpleNamespace(content_sha256=hashlib.sha256(raw).hexdigest(), media_type=media_type), locator), raw)
    return value


def test_records_and_the_newest_instance_of_each_filing_are_retained():
    files = source_files()
    older, newer, other = b"<xbrl>older</xbrl>", b"<xbrl>newer</xbrl>", b"<xbrl>other</xbrl>"
    q3 = dict(accession="0000001800-26-000077", form="10-Q", filed="2026-11-01")
    q2 = dict(accession="0000001800-26-000050", form="10-Q", filed="2026-08-01")
    store_filing_shares_instance(files, CIK, q3, "abt-20260930_htm.xml", older)
    store_filing_shares_instance(files, CIK, q3, "abt-20260930_htm.xml", newer)  # SEC changed the filing
    store_filing_shares_instance(files, CIK, q2, "abt-20260630_htm.xml", other)
    retained = importer(files)._filing_shares(CIK)
    # the records are what derive merges: the canonical JSON of filing_shares.load
    records = json.dumps(filing_shares.load(files, CIK), sort_keys=True, separators=(",", ":"),
                         ensure_ascii=False, allow_nan=False).encode()
    assert [(item.role, item.artifact.content_sha256, item.locator) for item in retained] == [
        ("sec_filing_shares_records", hashlib.sha256(records).hexdigest(), None),
        ("sec_filing_shares_instance", hashlib.sha256(other).hexdigest(), "0000001800-26-000050/abt-20260630_htm.xml"),
        ("sec_filing_shares_instance", hashlib.sha256(newer).hexdigest(), "0000001800-26-000077/abt-20260930_htm.xml")]


def test_company_without_filing_share_counts_retains_nothing_extra():
    assert importer(source_files())._filing_shares(CIK) == []
