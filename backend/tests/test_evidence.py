"""Evidence assembly and invalidation — the boundary shared by every pipeline."""
import hashlib
import json
import zipfile
from datetime import date

import pytest

from screener.engine import evidence, store
from screener.sources import dera, inline_xbrl
from helpers import source_files, store_company_facts, store_dera_sidecar, store_inline_file


def test_dera_candidate_is_the_immediately_preceding_closed_quarter():
    """A missing newest zip is already a harmless 404 in ``download``; holding
    the cursor back an extra quarter instead hides datasets that SEC did publish."""
    assert dera.latest_published(date(2026, 1, 1)) == dera.Quarter(2025, 4)
    assert dera.latest_published(date(2026, 4, 1)) == dera.Quarter(2026, 1)
    assert dera.latest_published(date(2026, 9, 8)) == dera.Quarter(2026, 2)


class EdgarStub:
    def __init__(self, cache_dir):
        self.cache_dir = cache_dir
        self.files = source_files()

    def company_facts(self, cik):  # pragma: no cover - supplied facts should win
        raise AssertionError("unexpected network fetch")


def _write_manifest(tmp_path, cik="0000000001", accession="0000000001-26-000001", *, skip=()):
    """Store the filing files and the company's current manifest; ``skip`` roles
    are named by the manifest but never stored."""
    files = source_files()
    documents = {
        "index": "index.json",
        "instance": "annual_htm.xml",
        "filing_summary": "FilingSummary.xml",
        "presentation": "issuer_pre.xml",
        "schema": "issuer.xsd",
        "primary_document": "annual.htm",
    }
    records = {}
    base = ("https://www.sec.gov/Archives/edgar/data/"
            f"{int(cik)}/{accession.replace('-', '')}/")
    for role, document in documents.items():
        raw = f"{role}-bytes".encode()
        if role not in skip:
            store_inline_file(files, cik, accession, document, raw)
        records[role] = {
            "document": document,
            "url": base + document,
            "sha256": hashlib.sha256(raw).hexdigest(),
            "size": len(raw),
        }
    manifest = {
        "schema": inline_xbrl.MANIFEST_SCHEMA,
        "parser_contract_revision": inline_xbrl.PARSER_CONTRACT_REVISION,
        "relationship": "direct_annual",
        "cik": cik,
        "entity_name": "Example PLC",
        "annual": {
            "accession": accession,
            "form": "20-F",
            "filed": "2026-03-01",
            "report_date": "2025-12-31",
            "document": "annual.htm",
        },
        "source": {
            "accession": accession,
            "form": "20-F",
            "filed": "2026-03-01",
            "document": "annual.htm",
        },
        "files": records,
    }
    inline_xbrl.store_current_manifest(files, cik, manifest)
    return manifest, files


def _current_facts(accession="0000000001-26-000001"):
    return {"cik": "0000000001", "facts": {"dei": {"EntityPublicFloat": {
        "units": {"USD": [{
            "val": 1, "end": "2025-12-31", "accn": accession,
            "form": "20-F", "filed": "2026-03-01",
        }]},
    }}}}


def test_loader_always_adds_dimensioned_and_cover_evidence(tmp_path):
    cik, ticker = "0000000001", "ADR"
    facts = {"facts": {"us-gaap": {}}}
    dimensioned = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {}}}}
    store_dera_sidecar(source_files(), cik, dimensioned)
    conn = store.connect(tmp_path / "store.db")
    store.set_cover(conn, cik, [{
        "symbol": ticker,
        "title": "American Depositary Shares, each representing 13 Ordinary Shares",
        "ratio": 13,
    }], "accn-1")

    bundle = evidence.EvidenceLoader(conn, EdgarStub(tmp_path)).load(cik, ticker, facts)

    assert bundle.facts is facts
    assert bundle.dimensioned == dimensioned
    assert bundle.receipt["ratio"] == "13"
    assert bundle.receipt["accn"] == "accn-1"


def test_loader_merges_only_a_verified_current_manifest(tmp_path, monkeypatch):
    manifest, _ = _write_manifest(tmp_path)
    supplemental = {
        "cik": "0000000001",
        "facts": {"ifrs-full": {"Assets": {"units": {"USD": [{
            "val": "10", "end": "2025-12-31",
            "accn": manifest["annual"]["accession"], "form": "20-F",
            "filed": "2026-03-01", "_source_context_id": "instant",
        }]}}}},
        "_inline_xbrl": {"source_accession": manifest["annual"]["accession"]},
    }
    monkeypatch.setattr(inline_xbrl, "parse_inline_xbrl_bytes", lambda *args: supplemental)

    bundle = evidence.EvidenceLoader(
        store.connect(tmp_path / "store.db"), EdgarStub(tmp_path)
    ).load("0000000001", "TEST", _current_facts())

    assert bundle.supplement_state == "applied"
    assert bundle.facts["facts"]["ifrs-full"]["Assets"]["units"]["USD"][0][
        "_source_context_id"
    ] == "instant"


def test_loader_ignores_a_stale_manifest_with_explicit_state(tmp_path, monkeypatch):
    _write_manifest(tmp_path)
    monkeypatch.setattr(
        inline_xbrl, "parse_inline_xbrl_bytes",
        lambda *args: pytest.fail("stale manifest must not be parsed"),
    )
    facts = _current_facts("0000000001-26-000002")

    bundle = evidence.EvidenceLoader(
        store.connect(tmp_path / "store.db"), EdgarStub(tmp_path)
    ).load("0000000001", "TEST", facts)

    assert bundle.facts is facts
    assert bundle.supplement_state == "stale"


def test_loader_fails_closed_for_missing_or_changed_retained_bytes(tmp_path, monkeypatch):
    monkeypatch.setattr(inline_xbrl, "parse_inline_xbrl_bytes", lambda *args: {})
    loader = lambda: evidence.EvidenceLoader(
        store.connect(tmp_path / "store.db"), EdgarStub(tmp_path))

    # a file the manifest names that was never stored
    _write_manifest(tmp_path, skip=("instance",))
    with pytest.raises(ValueError, match="missing retained Inline-XBRL file: instance"):
        loader().load("0000000001", "TEST", _current_facts())

    # stored bytes that differ from the manifest's record
    manifest, files = _write_manifest(tmp_path)
    manifest["files"]["instance"]["size"] += 1
    inline_xbrl.store_current_manifest(files, "0000000001", manifest)
    with pytest.raises(ValueError, match="file verification failed: instance"):
        loader().load("0000000001", "TEST", _current_facts())


def test_loader_rejects_an_incorporated_source_relationship(tmp_path):
    manifest, files = _write_manifest(tmp_path)
    manifest["source"]["accession"] = "0000000001-26-000099"
    inline_xbrl.store_current_manifest(files, "0000000001", manifest)

    with pytest.raises(
        inline_xbrl.UnsupportedInlineXbrlRelationship,
        match="incorporated_filing_relationship",
    ):
        evidence.EvidenceLoader(
            store.connect(tmp_path / "store.db"), EdgarStub(tmp_path)
        ).load("0000000001", "TEST", _current_facts())


def _prior_security(title="Class A Ordinary Shares, par value $0.001 per share"):
    return {
        "symbol": "OLD",
        "title": title,
        "ratio": None,
        "accn": "annual-1",
    }


def test_later_sec_filing_proves_same_class_ticker_continuity():
    filing = (
        "Securities offered: Class A Ordinary Shares, par value $0.001 per share. "
        "Our Class A Ordinary Shares are listed on the Nasdaq Capital Market "
        "under the symbol “NEW”."
    )

    resolved = evidence.continuity_security(
        [_prior_security()], filing.encode(), "NEW", "Nasdaq"
    )

    assert resolved == {
        **_prior_security(),
        "previous_symbol": "OLD",
        "symbol": "NEW",
        "exchange": "Nasdaq",
        "basis_accn": "annual-1",
    }


def test_short_listing_phrase_requires_the_exact_full_annual_title_in_same_filing():
    filing = (
        "Our Class A Ordinary Shares are listed on the Nasdaq Capital Market "
        "under the symbol NEW."
    )

    assert evidence.continuity_security(
        [_prior_security()], filing.encode(), "NEW", "Nasdaq"
    ) is None


def test_later_sec_filing_rejects_ambiguous_or_changed_classes():
    ambiguous = (
        "Ordinary Shares, par value $0.001 per share. "
        "Ordinary Shares, no par value. Our Ordinary Shares are listed on "
        "the Nasdaq Capital Market under the symbol NEW."
    )
    priors = [
        _prior_security("Ordinary Shares, par value $0.001 per share"),
        {**_prior_security("Ordinary Shares, no par value"), "symbol": "OLD2"},
    ]
    changed = (
        "Class B Ordinary Shares, par value $0.001 per share. "
        "Our Class B Ordinary Shares are listed on the Nasdaq Capital Market "
        "under the symbol NEW."
    )

    assert evidence.continuity_security(priors, ambiguous.encode(), "NEW", "Nasdaq") is None
    assert evidence.continuity_security(
        [_prior_security()], changed.encode(), "NEW", "Nasdaq"
    ) is None


def test_later_sec_filing_rejects_changed_exchange_and_otc_alias():
    filing = (
        "Class A Ordinary Shares, par value $0.001 per share. "
        "Our Class A Ordinary Shares are listed on the Nasdaq Capital Market "
        "under the symbol NEW."
    )

    assert evidence.continuity_security(
        [_prior_security()], filing.encode(), "NEW", "NYSE"
    ) is None
    assert evidence.continuity_security(
        [_prior_security()], filing.encode(), "NEW", "OTC"
    ) is None


def test_unbound_later_filing_prose_cannot_replace_the_annual_depositary_ratio():
    prior = _prior_security("American Depositary Shares")
    prior["ratio"] = "2"
    base = (
        "American Depositary Shares. Our American Depositary Shares are listed "
        "on the New York Stock Exchange under the symbol ADR."
    )

    kept = evidence.continuity_security([prior], base.encode(), "ADR", "NYSE")
    unrelated = evidence.continuity_security(
        [prior], (base + " Each ADS represents five ordinary shares.").encode(), "ADR", "NYSE"
    )

    assert kept["ratio"] == "2"
    assert unrelated["ratio"] == "2"


def test_tagged_later_filing_proves_continuity_by_exact_class_title():
    from tests.helpers import ixbrl_cover
    filing = ixbrl_cover(
        ("us-gaap:CommonClassAMember", "Class A Ordinary Shares, par value $0.001 per share", "NEW"),
        ("x:WarrantsMember", "Warrants", "NEWW"),
    )

    resolved = evidence.continuity_security([_prior_security()], filing, "NEW", "Nasdaq")

    assert resolved["symbol"] == "NEW"
    assert resolved["previous_symbol"] == "OLD"
    assert resolved["basis_accn"] == "annual-1"


def test_tagged_later_filing_with_another_class_title_proves_nothing():
    from tests.helpers import ixbrl_cover
    # the tags name a different class; a listing sentence in the same filing is not read
    filing = ixbrl_cover(("us-gaap:CommonClassBMember", "Class B Ordinary Shares", "NEW")).replace(
        b"</body>", b"<p>Class A Ordinary Shares, par value $0.001 per share. Our Class A "
                    b"Ordinary Shares are listed on the Nasdaq Capital Market under the "
                    b"symbol NEW.</p></body>")

    assert evidence.continuity_security([_prior_security()], filing, "NEW", "Nasdaq") is None


def test_cover_storage_retains_annual_and_later_observations(tmp_path):
    conn = store.connect(tmp_path / "store.db")
    prior = _prior_security()
    store.set_cover(conn, "0000000001", [prior], "annual-1", "2025-03-01")
    later = {
        **prior,
        "previous_symbol": "OLD",
        "symbol": "NEW",
        "exchange": "Nasdaq",
        "basis_accn": "annual-1",
    }
    store.set_cover_continuity(
        conn, "0000000001", later, "later-1", "2025-07-01"
    )

    observations = conn.execute(
        """SELECT accn, symbol, basis_accn FROM security_cover_observation
           WHERE cik = ? ORDER BY accn""",
        ("0000000001",),
    ).fetchall()

    assert [tuple(row) for row in observations] == [
        ("annual-1", "OLD", "annual-1"),
        ("later-1", "NEW", "annual-1"),
    ]
    assert store.cover_for(conn, "0000000001", "OLD") is None
    assert store.cover_for(conn, "0000000001", "NEW")["accn"] == "later-1"
    _, selected = evidence.EvidenceLoader(conn, EdgarStub(tmp_path)).identity(
        "0000000001", "NEW"
    )
    assert selected["basis_accn"] == "annual-1"


def test_loader_uses_stored_symbol_when_current_sec_mapping_is_absent(tmp_path):
    cik, ticker = "0000000001", "OLD"
    facts = {"facts": {"us-gaap": {}}}
    conn = store.connect(tmp_path / "store.db")
    store.upsert_company(conn, cik, ticker, "Formerly listed")
    store.set_cover(conn, cik, [{
        "symbol": ticker,
        "title": "Class A common stock",
        "ratio": None,
    }], "accn-1")

    bundle = evidence.EvidenceLoader(conn, EdgarStub(tmp_path)).load(cik, None, facts)

    assert bundle.ticker == ticker
    assert bundle.receipt["symbol"] == ticker
    assert bundle.receipt["title"] == "Class A common stock"


def test_loader_reinterprets_a_stored_cover_title_without_refetching(tmp_path):
    """A parser repair applies to immutable evidence already in SQLite. AMBO's
    title always said 20 ordinary shares per ADS; only the old grammar missed it."""
    cik, ticker = "0000000001", "AMBO"
    facts = {"facts": {"us-gaap": {}}}
    conn = store.connect(tmp_path / "store.db")
    store.set_cover(conn, cik, [{
        "symbol": ticker,
        "title": ("American depositary shares (one American depositary share "
                  "representing twenty Class A Ordinary Shares)"),
        "ratio": None,
    }], "accn-1")

    bundle = evidence.EvidenceLoader(conn, EdgarStub(tmp_path)).load(cik, ticker, facts)

    assert bundle.receipt["ratio"] == "20"


@pytest.mark.parametrize("cik,ticker,title,accession,expected_ratio", [
    ("0001232384", "TRP", "Common Shares (including Rights under Shareholder Rights Plan) of TC Energy Corporation", "0001232384-26-000015", None),
    ("0001335730", "MFG", "American depositary shares, each of which represents two shares of common stock", "0001193125-26-283791", "2"),
])
def test_loader_repairs_retained_current_cover_grammar_without_rewriting_evidence(tmp_path, cik, ticker, title, accession, expected_ratio):
    conn = store.connect(tmp_path / "store.db")
    store.set_cover(conn, cik, [{"symbol": ticker, "title": title, "ratio": None}], accession)
    facts = {"facts": {"us-gaap": {}}}
    edgar = EdgarStub(tmp_path)
    store_company_facts(edgar.files, cik, facts)
    before = dict(store.cover_for(conn, cik, ticker))
    bundle = evidence.EvidenceLoader(conn, edgar).load(cik, ticker)
    assert bundle.receipt["title"] == title
    assert bundle.receipt["accn"] == accession
    assert bundle.receipt["ratio"] == expected_ratio
    assert dict(store.cover_for(conn, cik, ticker)) == before
    stored = edgar.files.all("sec_company_facts", cik)
    assert len(stored) == 1 and json.loads(edgar.files.read(stored[0])) == facts


def test_store_prefers_the_priced_equity_when_cover_rows_share_a_symbol(tmp_path):
    conn = store.connect(tmp_path / "store.db")
    store.set_cover(conn, "0000000001", [
        {"symbol": "LX", "title": "Class A ordinary shares*", "ratio": None},
        {"symbol": "LX", "title": "American Depositary Shares, each representing "
         "2 Class A ordinary shares", "ratio": 2},
    ], "accn-1")

    saved = store.cover_for(conn, "0000000001", "LX")
    assert saved["ratio"] == "2"
    assert saved["title"].startswith("American Depositary")


def test_loader_selects_exact_ticker_from_a_filed_compound_symbol(tmp_path):
    cik, ticker = "0000000001", "SUZ"
    from tests.helpers import ixbrl_cover
    page = ixbrl_cover(
        ("dei:AdrMember", "American Depositary Shares", "SUZB3/SUZ"),
        ("suz:Notes2029Member", "6.000% Notes due 2029", "SUZ/29"),
    )
    conn = store.connect(tmp_path / "store.db")
    from screener.sources import cover

    store.set_cover(conn, cik, cover.securities(page), "accn-1")

    _, receipt = evidence.EvidenceLoader(conn, EdgarStub(tmp_path)).identity(cik, ticker)
    assert receipt["symbol"] == "SUZB3/SUZ"
    assert receipt["title"] == "American Depositary Shares"


def test_loader_rejects_ambiguous_compound_symbol_components(tmp_path):
    conn = store.connect(tmp_path / "store.db")
    store.set_cover(conn, "0000000001", [
        {"symbol": "LOCAL1/ADS", "title": "American Depositary Shares", "ratio": 1},
        {"symbol": "LOCAL2/ADS", "title": "Class A Common Shares", "ratio": None},
    ], "accn-1")

    _, receipt = evidence.EvidenceLoader(conn, EdgarStub(tmp_path)).identity(
        "0000000001", "ADS"
    )
    assert receipt is None


def test_loader_rejects_stale_noncommon_or_unlisted_cover_collisions(tmp_path):
    conn = store.connect(tmp_path / "store.db")
    # Insert directly to reproduce rows damaged by the pre-fix parser; the fixed
    # set_cover() would no longer persist either collision over the priced class.
    conn.execute(
        "INSERT INTO security_cover (cik, symbol, accn, title, read_at) VALUES (?, ?, ?, ?, ?)",
        ("0000000001", "HON", "a1", "2.800% Senior Notes due 2030", store._now()),
    )
    conn.execute(
        "INSERT INTO security_cover (cik, symbol, accn, title, read_at) VALUES (?, ?, ?, ?, ?)",
        ("0000000002", "LX", "a2", "Class A ordinary shares*", store._now()),
    )

    loader = evidence.EvidenceLoader(conn, EdgarStub(tmp_path))
    assert loader.identity("0000000001", "HON")[1] is None
    assert loader.identity("0000000002", "LX")[1] is None


def test_changed_cover_invalidates_current_snapshot_until_recomputed(tmp_path):
    cik = "0000000001"
    conn = store.connect(tmp_path / "store.db")
    store.put_snapshot(conn, cik, "ok", {"ticker": "ADR"})
    assert store.needs_recompute(conn) == []

    security = {"symbol": "ADR", "title": "ADS, each representing 2 Ordinary Shares",
                "ratio": 2}
    store.set_cover(conn, cik, [security], "accn-1")
    assert store.needs_recompute(conn) == [cik]

    store.put_snapshot(conn, cik, "ok", {"ticker": "ADR", "receipt_ratio": 2})
    assert store.needs_recompute(conn) == []
    # Reading the identical cover again is idempotent and must not dirty the row.
    store.set_cover(conn, cik, [security], "accn-1")
    assert store.needs_recompute(conn) == []


def test_dera_merge_reports_only_real_evidence_changes(tmp_path):
    cik = "0000000001"
    harvested = {cik: {"facts": {"us-gaap": {"Assets": {"units": {"USD": [{
        "end": "2026-03-31", "val": 10, "accn": "a", "form": "10-Q",
        "filed": "2026-05-01", "fy": 0, "fp": "FY", "segments": "",
    }]}}}}}}
    quarter = dera.Quarter(2026, 1)

    files = source_files()
    assert dera.merge_into_sidecars(harvested, files, quarter) == {cik}
    assert dera.merge_into_sidecars(harvested, files, quarter) == set()


def test_dera_recognizes_ifrs_version_as_standard_and_keeps_per_share_fact(tmp_path):
    archive = tmp_path / "2026q1.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(
            "sub.txt",
            "adsh\tcik\tform\tfiled\nifrs-1\t1\t20-F\t20260325\n",
        )
        z.writestr(
            "num.txt",
            "adsh\ttag\tversion\tcoreg\tvalue\tddate\tqtrs\tuom\tsegments\n"
            "ifrs-1\tBasicEarningsLossPerShare\tifrs/2024\t\t1.25\t"
            "20251231\t4\tUSD\tClassesOfShareCapital=ClassA;\n",
        )

    harvested = dera.harvest(
        archive, {"0000000001"}, frozenset({"BasicEarningsLossPerShare"}),
        frozenset({"BasicEarningsLossPerShare"}),
    )

    entries = harvested["0000000001"]["facts"]["ifrs-full"] \
        ["BasicEarningsLossPerShare"]["units"]["USD/shares"]
    assert entries[0]["val"] == 1.25
    assert entries[0]["segments"] == "ClassesOfShareCapital=ClassA;"


def test_dera_keeps_allowlisted_small_statement_extension_below_materiality_floor(tmp_path):
    archive = tmp_path / "2025q1.zip"
    tag = "DepreciationAndAmortizationOfPropertyPlantAndEquipmentAndComputerPrograms"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr(
            "sub.txt",
            "adsh\tcik\tform\tfiled\nfusb-k24\t717806\t10-K\t20250314\n",
        )
        z.writestr(
            "num.txt",
            "adsh\ttag\tversion\tcoreg\tvalue\tddate\tqtrs\tuom\tsegments\n"
            f"fusb-k24\t{tag}\tfusb/2024\t\t1581000\t20231231\t4\tUSD\t\n"
            "fusb-k24\tUnrelatedSmallExtension\tfusb/2024\t\t2000000\t"
            "20231231\t4\tUSD\t\n",
        )

    harvested = dera.harvest(
        archive, {"0000717806"}, frozenset({tag}),
    )["0000717806"]["facts"]

    assert harvested["ext:fusb/2024"][tag]["units"]["USD"][0]["val"] == 1_581_000
    assert "UnrelatedSmallExtension" not in harvested["ext:fusb/2024"]
