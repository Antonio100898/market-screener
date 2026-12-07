from datetime import date

from screener.engine import store, sync
from screener.sources import edinet_mapper
from screener.sources.edinet import EdinetError

import pytest

from helpers import source_files, store_edinet_archive


@pytest.fixture(autouse=True)
def _parsed_cache(tmp_path, monkeypatch):
    """Mapped reports are cached in this test's folder, never the machine's."""
    monkeypatch.setattr(sync, "EDINET_PARSED_CACHE", tmp_path / "edinet-parsed")


class StoringClient:
    """Stands in for EdinetClient's archive download: stores what it fetches."""

    def __init__(self):
        self.files = source_files()
        self.calls = 0

    def archive_for(self, record):
        return b"filing archive"

    def xbrl_archive(self, record):
        stored = self.files.filing("edinet_archive", record["docID"])
        if stored is not None:
            return self.files.read(stored)
        self.calls += 1
        archive = self.archive_for(record)
        store_edinet_archive(self.files, record, archive)
        return archive


def bundle(doc, value, published):
    return {
        "cik": "E01772", "entityName": "Panasonic Holdings Corporation",
        "facts": {"canonical": {"Assets": {"units": {"JPY": [{
            "accn": doc, "val": value, "end": "2026-03-31",
        }]}}}},
        "_adapter": {
            "kind": "edinet_xbrl", "statement_basis": "canonical",
            "reporting_currency": "JPY", "quote_currency": "JPY",
            "accounting_standard": "IFRS",
            "ticker": "6752.T", "reports": [{"document": doc, "published": published}],
        },
    }


def test_reimport_replaces_same_filing_and_keeps_other_years():
    first = bundle("S100A001", "100", "2025-06-19")
    second = bundle("S100YETA", "200", "2026-06-19")
    merged = edinet_mapper.merge_companyfacts(first, second)
    assert [entry["val"] for entry in merged["facts"]["canonical"]["Assets"]["units"]["JPY"]] == [
        "100", "200"]
    refreshed = edinet_mapper.merge_companyfacts(merged, bundle("S100YETA", "201", "2026-06-19"))
    assert [entry["val"] for entry in refreshed["facts"]["canonical"]["Assets"]["units"]["JPY"]] == [
        "100", "201"]
    assert [report["document"] for report in refreshed["_adapter"]["reports"]] == [
        "S100A001", "S100YETA"]


def test_import_uses_verified_listing_and_can_repeat_from_cached_archive(tmp_path, monkeypatch):
    class Client(StoringClient):
        def documents_on(self, day):
            if day != "2026-06-19":
                return []
            return [{"docID": "S100YETA", "edinetCode": "E01772",
                     "secCode": "67520", "docTypeCode": "120", "xbrlFlag": "1",
                     "submitDateTime": "2026-06-19 10:48"}]

    monkeypatch.setattr(edinet_mapper, "build_edinet_companyfacts",
                        lambda record, archive, ticker: bundle(record["docID"], "200", "2026-06-19"))
    monkeypatch.setattr(sync, "_derive_evidence",
                        lambda evidence: ("ok", {"cik": evidence.cik, "ticker": evidence.ticker,
                                                 "criteria": [], "verdict": "INDETERMINATE"}))
    conn = store.connect(tmp_path / "screener.db")
    client = Client()
    listings = {"6752": {"name": "Panasonic Holdings Corporation",
                         "industry": "Electric Appliances"}}
    for _ in range(2):
        assert sync.import_edinet(
            conn, date(2026, 6, 19), date(2026, 6, 19),
            client=client, listings=listings, only_code="6752",
            progress=lambda *args: None) == 1
    assert client.calls == 1
    row = conn.execute("SELECT ticker, name, listed, exchange, incorporation FROM company "
                       "WHERE cik = 'E01772'").fetchone()
    assert tuple(row) == ("6752.T", "Panasonic Holdings Corporation", "external", "TSE",
                          "M0|Japan")
    files = source_files()
    assert [stored.accession for stored in files.all("edinet_archive", "E01772")] == ["S100YETA"]
    saved = edinet_mapper.stored_companyfacts(files, "E01772", set())
    assert len(saved["facts"]["canonical"]["Assets"]["units"]["JPY"]) == 1
    assert len(store.dashboard_rows(conn)) == 1


def test_one_unsupported_edinet_report_does_not_hide_other_listed_companies(
        tmp_path, monkeypatch):
    class Client(StoringClient):
        def documents_on(self, day):
            return [
                {"docID": doc, "edinetCode": entity, "secCode": code,
                 "docTypeCode": "120", "xbrlFlag": "1",
                 "submitDateTime": "2026-06-19 10:48"}
                for doc, entity, code in [
                    ("S100A001", "E00001", "11110"),
                    ("S100YETA", "E01772", "67520"),
                ]
            ]

    def map_filing(record, archive, *, ticker):
        if record["docID"] == "S100A001":
            raise ValueError("no coherent statement currency")
        return bundle(record["docID"], "200", "2026-06-19")

    monkeypatch.setattr(edinet_mapper, "build_edinet_companyfacts", map_filing)
    monkeypatch.setattr(sync, "_derive_evidence",
                        lambda evidence: ("ok", {"cik": evidence.cik, "ticker": evidence.ticker}))
    messages = []
    conn = store.connect(tmp_path / "screener.db")
    count = sync.import_edinet(
        conn, date(2026, 6, 19), date(2026, 6, 19), client=Client(),
        listings={"1111": {"name": "Unsupported", "industry": "Other"},
                  "6752": {"name": "Panasonic", "industry": "Electric Appliances"}},
        progress=lambda message, *args: messages.append(message))
    assert count == 1
    assert any("S100A001 skipped" in message for message in messages)
    assert [row["ticker"] for row in store.dashboard_rows(conn)] == ["6752.T"]


def correction(doc, corrects, value, published):
    data = bundle(doc, value, published)
    data["_adapter"]["reports"][0]["corrects"] = corrects
    return data


def test_correction_replaces_the_report_it_corrects_and_survives_reimport():
    def values(data):
        return [entry["val"] for entry in data["facts"]["canonical"]["Assets"]["units"]["JPY"]]

    data = edinet_mapper.merge_companyfacts(bundle("S100A001", "100", "2025-06-19"),
                                    bundle("S100YETA", "200", "2026-06-19"))
    data = edinet_mapper.merge_companyfacts(data, correction("S100ZD09", "S100YETA", "190", "2026-11-10"))
    assert values(data) == ["100", "190"]
    data = edinet_mapper.merge_companyfacts(data, bundle("S100YETA", "200", "2026-06-19"))
    assert values(data) == ["100", "190"]
    data = edinet_mapper.merge_companyfacts(data, correction("S100ZE00", "S100YETA", "185", "2026-11-20"))
    data = edinet_mapper.merge_companyfacts(data, correction("S100ZD09", "S100YETA", "190", "2026-11-10"))
    assert values(data) == ["100", "185"]
    assert [report["document"] for report in data["_adapter"]["reports"]] == [
        "S100A001", "S100ZE00"]


def test_rebuild_merges_each_company_once_from_retained_filings(tmp_path, monkeypatch):
    days = {
        "2025-06-19": [("S100A001", "E01772", "67520", "120", None)],
        "2026-06-19": [("S100YETA", "E01772", "67520", "120", None),
                       ("S100B002", "E00001", "11110", "120", None)],  # not listed
        "2026-11-10": [("S100ZD09", "E01772", "67520", "130", "S100YETA")],
    }

    class Client:
        def documents_on(self, day):
            return [{"docID": doc, "edinetCode": entity, "secCode": code,
                     "docTypeCode": kind, "xbrlFlag": "1", "parentDocID": parent,
                     "submitDateTime": f"{day} 10:48"}
                    for doc, entity, code, kind, parent in days.get(day, [])]

        def xbrl_archive(self, doc):
            raise AssertionError("a rebuild reads retained archives only")

    values = {"S100A001": "100", "S100YETA": "200", "S100ZD09": "190"}

    def map_filing(record, archive, *, ticker):
        assert archive == record["docID"].encode()
        published = record["submitDateTime"][:10]
        if record["docTypeCode"] == "130":
            return correction(record["docID"], record["parentDocID"],
                              values[record["docID"]], published)
        return bundle(record["docID"], values[record["docID"]], published)

    derived = []
    monkeypatch.setattr(edinet_mapper, "build_edinet_companyfacts", map_filing)
    monkeypatch.setattr(sync, "_derive_evidence", lambda evidence: (
        derived.append(evidence.cik)
        or ("ok", {"cik": evidence.cik, "ticker": evidence.ticker,
                   "criteria": [], "verdict": "INDETERMINATE"})))
    files = source_files()
    for day in days:
        for record in Client().documents_on(day):
            if record["docID"] in values:
                store_edinet_archive(files, record, record["docID"].encode())
    conn = store.connect(tmp_path / "screener.db")
    assert sync.rebuild_edinet(
        conn, date(2025, 6, 19), date(2026, 11, 10), client=Client(),
        listings={"6752": {"name": "Panasonic", "industry": "Electric Appliances"}},
        workers=1, progress=lambda *args: None) == 1
    assert derived == ["E01772"]
    saved = edinet_mapper.stored_companyfacts(files, "E01772", set())
    assert [entry["val"] for entry in saved["facts"]["canonical"]["Assets"]["units"]["JPY"]] == [
        "100", "190"]
    assert conn.execute("SELECT last_filing FROM company WHERE cik = 'E01772'"
                        ).fetchone()[0] == "2026-11-10"
    assert [row["ticker"] for row in store.dashboard_rows(conn)] == ["6752.T"]


def test_history_keeps_only_the_latest_statement_scope():
    parent_only = bundle("S100A001", "100", "2020-06-19")
    parent_only["_adapter"]["reports"][0].update(scope="standalone", period_end="2020-03-31")
    group = bundle("S100YETA", "900", "2021-06-19")
    group["_adapter"]["reports"][0].update(scope="consolidated", period_end="2021-03-31")
    late_fix = correction("S100ZD09", "S100A001", "101", "2026-11-10")
    late_fix["_adapter"]["reports"][0].update(scope="standalone", period_end="2020-03-31")

    data = edinet_mapper.merge_companyfacts(edinet_mapper.merge_companyfacts(parent_only, group), late_fix)

    assert [entry["val"] for entry in data["facts"]["canonical"]["Assets"]["units"]["JPY"]] == ["900"]
    assert [report["document"] for report in data["_adapter"]["reports"]] == ["S100YETA"]
    assert data["_adapter"]["statement_scope"] == "consolidated"


def test_import_leaves_withdrawn_reports_out_of_stored_facts(tmp_path, monkeypatch):
    values = {"S100A001": "100", "S100YETA": "200", "S100ZD09": "101"}

    def map_filing(record, archive, *, ticker):
        published = record["submitDateTime"][:10]
        if record.get("parentDocID"):
            return correction(record["docID"], record["parentDocID"],
                              values[record["docID"]], published)
        return bundle(record["docID"], values[record["docID"]], published)

    monkeypatch.setattr(edinet_mapper, "build_edinet_companyfacts", map_filing)
    files = source_files()
    for doc, kind, parent, day in [("S100A001", "120", None, "2025-06-19"),
                                   ("S100YETA", "120", None, "2026-06-19"),
                                   ("S100ZD09", "130", "S100A001", "2025-11-10")]:
        store_edinet_archive(files, {"docID": doc, "edinetCode": "E01772", "secCode": "67520",
                                     "docTypeCode": kind, "parentDocID": parent,
                                     "submitDateTime": f"{day} 10:48"}, doc.encode())
    conn = store.connect(tmp_path / "screener.db")
    store.upsert_company(conn, "E01772", "6752.T", "Panasonic")
    store.put_snapshot(conn, "E01772", "ok", {"cik": "E01772"})

    class Client(StoringClient):
        def documents_on(self, day):
            if day != "2026-11-20":
                return []
            # the withdrawal notice names the withdrawn report as its parent
            return [{"docID": "S100W001", "parentDocID": "S100YETA",
                     "withdrawalStatus": "1", "docTypeCode": "120"}]

    messages = []
    assert sync.import_edinet(
        conn, date(2026, 11, 20), date(2026, 11, 20), client=Client(), listings={},
        progress=lambda message, *args: messages.append(message)) == 0

    # the withdrawn report stays stored but is left out when facts are rebuilt
    assert files.filing("edinet_archive", "S100YETA") is not None
    saved = edinet_mapper.stored_companyfacts(files, "E01772", {"S100YETA"})
    assert [r["document"] for r in saved["_adapter"]["reports"]] == ["S100ZD09"]
    assert [e["accn"] for e in saved["facts"]["canonical"]["Assets"]["units"]["JPY"]] == [
        "S100ZD09"]
    assert store.needs_recompute(conn) == ["E01772"]
    assert any("S100YETA left out" in message for message in messages)


def test_an_unreadable_edinet_archive_skips_only_that_filing(tmp_path, monkeypatch):
    class Client(StoringClient):
        def documents_on(self, day):
            if day != "2026-06-19":
                return []
            return [{"docID": doc, "edinetCode": entity, "secCode": code,
                     "docTypeCode": "120", "xbrlFlag": "1",
                     "submitDateTime": "2026-06-19 10:48"}
                    for doc, entity, code in [("S100A001", "E00001", "11110"),
                                              ("S100YETA", "E01772", "67520")]]

        def archive_for(self, record):
            if record["docID"] == "S100A001":
                raise EdinetError("archive unavailable")
            return b"archive"

    monkeypatch.setattr(edinet_mapper, "build_edinet_companyfacts",
                        lambda record, archive, *, ticker: bundle(record["docID"], "200",
                                                                  "2026-06-19"))
    monkeypatch.setattr(sync, "_derive_evidence",
                        lambda evidence: ("ok", {"cik": evidence.cik, "ticker": evidence.ticker}))
    messages = []
    conn = store.connect(tmp_path / "screener.db")
    count = sync.import_edinet(
        conn, date(2026, 6, 19), date(2026, 6, 19), client=Client(),
        listings={"1111": {"name": "Other", "industry": "Other"},
                  "6752": {"name": "Panasonic", "industry": "Electric Appliances"}},
        progress=lambda message, *args: messages.append(message))
    assert count == 1
    assert any("S100A001 skipped: archive unavailable" in message for message in messages)
