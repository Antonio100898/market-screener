"""Retained-evidence changes reach a new release only through candidates and the publication checks."""
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

from screener.storage.artifacts import SqlArtifactRepository, store_evidence
from screener.ingest.company_import import ImportedCompany, RetainedArtifact
from screener.publish.company_queries import CompanyQueryRepository
from screener.publish.display_publication import DisplayReleasePreparer
from screener.scheduler.durable_jobs import DurableJobRepository
from screener.storage.object_store import ImmutableObjectStore, create_s3_client
from screener.db.postgres import (publication_candidate, release_company, release_company_lineage,
                               release_company_source, source_item, source_observation)
from screener.publish.publication import PublicationRepository, PublicationRequired
from screener.publish.retained_release import RETRIEVAL, RetainedReleaseStep, carried_sources, display_inputs
from screener.ingest.shared_companies import SharedCompanyRepository, SnapshotArtifact
from screener.ingest.source_observations import SourceObservationRepository
from screener.storage.storage_config import StorageSettings

from test_publication_storage import storage, pytestmark  # noqa: F401  (fixture and skip marker)


ACCESSION = "0000001800-26-000001"


def _objects():
    settings = StorageSettings.from_env()
    return ImmutableObjectStore(create_s3_client(settings), settings.s3_bucket)


def _claim(engine):
    jobs = DurableJobRepository(engine)
    now = datetime.now(timezone.utc)
    jobs.enqueue_scheduled(schedule_key="retained", scheduled_for=now, kind="retained", parameters={}, due_at=now)
    return jobs.claim_next(owner="retained", lease_duration=timedelta(minutes=10), allowed_kinds={"retained"}).lease


class FakeImporter:
    """Stands in for CompanyImporter.stage_ticker: retained inputs plus one derived payload."""

    def __init__(self, engine, objects):
        self.companies = SharedCompanyRepository(engine)
        self.artifacts = SqlArtifactRepository(engine)
        self.objects = objects
        self.payloads = {}
        self.inputs = {}

    def retain(self, ticker, roles):
        self.inputs[ticker] = tuple(RetainedArtifact(role, store_evidence(raw, "application/json", self.objects, self.artifacts), locator)
                                    for role, raw, locator in roles)

    def values(self, ticker, engine_revision):
        system, issuer = ("EDINET", "E00001") if ticker.endswith(".T") else ("SEC", "0000001800")
        return dict(issuer_source=system, issuer_identifier=issuer, security_identifier=f"{system.lower()}:{issuer}:primary",
                    ticker=ticker, security_title="Common Stock" if system == "SEC" else None,
                    source_accession=ACCESSION if system == "SEC" else None,
                    security_basis="PRIMARY_COMMON_SHARE" if system == "SEC" else "PRIMARY_ORDINARY_SHARE",
                    engine_revision=engine_revision, canonical_payload=self.payloads[ticker],
                    artifacts=tuple(SnapshotArtifact(item.artifact.content_sha256, item.role) for item in self.inputs[ticker]))

    def stage_ticker(self, ticker, lease, *, preserve_unavailable=False):
        values = self.values(ticker, 199)
        stored = self.companies.store_candidate(lease, **values)
        return ImportedCompany(ticker, values["issuer_source"], values["issuer_identifier"],
                               values["security_identifier"], stored, self.inputs[ticker])

    def record_unavailability(self, *args, **kwargs):
        raise AssertionError("no unavailable company in this case")


def _row(ticker, cik, price):
    return dict(ticker=ticker, cik=cik, name=ticker, price=price, price_asof="2026-11-24", quote_currency="USD",
                shares=100, pe=5, annual_eps={"2025": 2, "2024": 2, "2023": 2}, index_memberships=["S&P 500"])


def test_retained_changes_publish_through_candidates_with_lineage_and_history(storage):
    engine, _ = storage
    objects = _objects()
    importer = FakeImporter(engine, objects)
    importer.retain("ABT", [("official_api_facts", b'{"facts": 1}', None), ("dimensioned_facts", b'{"dera": 1}', None),
                            ("structured_cover_identity", b'{"accn": "cover"}', None),
                            ("official_sec_ticker_mapping", b'{"0": "ABT"}', None),
                            ("sec_filing_shares_records", b'{"filings": []}', None),
                            ("sec_filing_shares_instance", b"<xbrl>class counts</xbrl>", "0000001800-26-000077/abt-q3.xml")])
    importer.retain("1234.T", [("raw_filing", b"zip-2025", "S100AAAA")])
    importer.payloads = {"ABT": {"ticker": "ABT", "cik": "0000001800", "debt": 10.0},
                         "1234.T": {"ticker": "1234.T", "cik": "E00001", "debt": 5.0}}
    for ticker in importer.payloads:
        importer.companies.store_and_select(**importer.values(ticker, 198))
    lease = _claim(engine)
    publications = PublicationRepository(engine)
    first = publications.bootstrap(lease, request_key="initial")
    # After the first release, selections cannot change outside a publication.
    with pytest.raises(PublicationRequired):
        importer.companies.store_and_select(**{**importer.values("ABT", 199), "canonical_payload": {"ticker": "ABT", "cik": "0000001800", "debt": 11.0}})

    # ABT: same inputs, a new derivation. 1234.T: a new retained archive. New: 5678.T.
    importer.payloads["ABT"] = {"ticker": "ABT", "cik": "0000001800", "debt": 12.5}
    importer.retain("1234.T", [("raw_filing", b"zip-2026", "S100BBBB")])
    importer.payloads["1234.T"] = {"ticker": "1234.T", "cik": "E00001", "debt": 6.0}
    observations = SourceObservationRepository(engine)
    step = RetainedReleaseStep(engine, importer, publications, observations, importer.companies)
    staged = step.stage(lease, ["ABT", "1234.T"], parent_release_id=first.release_id, progress=lambda _: None)
    assert staged.failed == {}
    assert {c.ticker: c.cause_type for c in staged.candidates} == {"ABT": "calculation_change", "1234.T": "source_change"}

    memberships = {c.security_id: dict(security_id=c.security_id, snapshot_id=c.snapshot_id) for c in staged.candidates}
    dashboard = {"generated": "2026-11-24T10:00:00+00:00", "engine_version": 199,
                 "rows": [_row("ABT", "0000001800", 10), _row("1234.T", "E00001", 20)]}
    inputs = display_inputs(engine, objects, importer.artifacts, memberships=list(memberships.values()), dashboard=dashboard,
        provider="test export", unavailable_reason="not built here",
        candidate_sources={c.security_id: c.source_observation_ids for c in staged.candidates})
    prepared = DisplayReleasePreparer(engine, objects).prepare(inputs, capture_mode="regression_import", limitations=["fixture"])
    release = publications.publish_display(lease, request_key="retained-display", expected_parent_release_id=first.release_id,
        candidate_ids=[c.candidate_id for c in staged.candidates], prepared=prepared, object_store=objects)
    assert publications.active() == release

    with engine.connect() as connection:
        members = dict(connection.execute(select(release_company.c.security_id, release_company.c.snapshot_id).where(
            release_company.c.release_id == release.release_id)).all())
        assert members == {c.security_id: c.snapshot_id for c in staged.candidates}
        lineage = set(connection.scalars(select(release_company_lineage.c.assessment).where(
            release_company_lineage.c.release_id == release.release_id)))
        assert lineage == {"COMPLETE"}
        cited = connection.execute(select(source_item.c.item_kind, source_item.c.source_key,
            source_observation.c.canonical_metadata).select_from(source_item).join(source_observation,
            source_observation.c.source_item_id == source_item.c.source_item_id).join(release_company_source,
            release_company_source.c.source_observation_id == source_observation.c.source_observation_id).where(
            release_company_source.c.release_id == release.release_id)).all()
        assert {(kind, key) for kind, key, _ in cited} >= {
            ("filing", f"retained/{ACCESSION}"), ("aggregate", "retained/official_api_facts/0000001800"),
            ("filing", "retained/S100BBBB"), ("aggregate", "retained/sec_filing_shares_records/0000001800"),
            ("resource", "retained/0000001800-26-000077/sec_filing_shares_instance/abt-q3.xml")}
        assert all(metadata["retrieval"] == RETRIEVAL for *_, metadata in cited)
        assert set(connection.scalars(select(publication_candidate.c.cause_type))) == {"calculation_change", "source_change"}

    abt = next(c for c in staged.candidates if c.ticker == "ABT")
    history = CompanyQueryRepository(engine, cursor_secret=b"retained-release-test-cursor-secret-123")
    revisions = history.revisions(security_id=abt.security_id)["revisions"]
    assert [r["cause_type"] for r in revisions] == ["INITIAL_RELEASE", "calculation_change"]
    assert revisions[1]["changes"] == [{"path": "debt", "old": 10.0, "new": 12.5, "status": "CHANGED"}]
    assert (revisions[1]["previous_engine_revision"], revisions[1]["engine_revision"]) == (198, 199)
    assert {s["role"] for s in revisions[1]["sources"]} >= {"filing", "official_api_facts"}

    # Rerun against the new release: nothing changed, so nothing is staged.
    again = step.stage(lease, ["ABT", "1234.T"], parent_release_id=release.release_id, progress=lambda _: None)
    assert again.candidates == [] and sorted(again.unchanged) == ["1234.T", "ABT"]

    # Unchanged members carried into later releases keep the sources their snapshot was published with.
    parent = release
    for key in ("carried-1", "carried-2"):
        with engine.connect() as connection:
            carried = carried_sources(connection, parent.release_id)
        dashboard["rows"] = [_row("ABT", "0000001800", 11), _row("1234.T", "E00001", 21)]   # a new day's prices
        inputs = display_inputs(engine, objects, importer.artifacts, memberships=list(memberships.values()),
            dashboard=dashboard, provider="test export", unavailable_reason="not built here",
            candidate_sources={}, parent_sources=carried)
        prepared = DisplayReleasePreparer(engine, objects).prepare(inputs, capture_mode="regression_import", limitations=["fixture"])
        parent = publications.publish_display(lease, request_key=key, expected_parent_release_id=parent.release_id,
                                              prepared=prepared, object_store=objects)
        with engine.connect() as connection:
            assert set(connection.scalars(select(release_company_lineage.c.assessment).where(
                release_company_lineage.c.release_id == parent.release_id))) == {"COMPLETE"}
            assert carried_sources(connection, parent.release_id) == carried


def test_release_serves_assumed_detail_and_says_when_it_shows_strict(storage, monkeypatch):
    from fastapi.testclient import TestClient
    from screener.publish import retained_release
    from screener.api import app as api
    from screener.api import company_query_api
    engine, _ = storage
    objects = _objects()
    importer = FakeImporter(engine, objects)
    importer.retain("ABT", [("official_api_facts", b'{"facts": 2}', None)])
    importer.retain("1234.T", [("raw_filing", b"zip-assumed", "S100CCCC")])
    importer.payloads = {"ABT": {"ticker": "ABT", "cik": "0000001800"}, "1234.T": {"ticker": "1234.T", "cik": "E00001"}}
    for ticker in importer.payloads:
        importer.companies.store_and_select(**importer.values(ticker, 199))
    lease = _claim(engine)
    publications = PublicationRepository(engine)
    first = publications.bootstrap(lease, request_key="initial")
    with engine.connect() as connection:
        memberships = [dict(row) for row in connection.execute(select(release_company.c.security_id, release_company.c.snapshot_id)
                                                               .where(release_company.c.release_id == first.release_id)).mappings()]
    abt, japanese = _row("ABT", "0000001800", 10), _row("1234.T", "E00001", 20)
    assumed = {**abt, "assumed_zero": {"fields": ["long_term_debt"], "ratios": {"2025": ["debt_to_equity"]}},
               "assumption_mode": {"requested": True, "status": "APPLIED", "applied": ["long_term_debt"], "details": [],
                                   "note": "fixture", "basis_sha256": "0" * 64}}
    reason = "The local retained evidence no longer derives the released snapshot."
    built = {}

    def build(items, sqlite_path, **_):
        built.update({security: base["ticker"] for security, _, base in items})
        return {security: (assumed, None) if ticker == "ABT" else (None, reason) for security, ticker in built.items()}
    monkeypatch.setattr(retained_release.assumed_view, "build", build)
    inputs = display_inputs(engine, objects, importer.artifacts, memberships=memberships, sqlite_path="screener.db",
        dashboard={"generated": "2026-12-02T10:00:00+00:00", "engine_version": 199, "rows": [abt, japanese]},
        provider="test export", unavailable_reason="no diagnosis here", candidate_sources={})
    assert sorted(built.values()) == ["1234.T", "ABT"]
    prepared = DisplayReleasePreparer(engine, objects).prepare(inputs, capture_mode="regression_import", limitations=["fixture"])
    release = publications.publish_display(lease, request_key="assumed-display", expected_parent_release_id=first.release_id,
                                           prepared=prepared, object_store=objects)

    repository = CompanyQueryRepository(engine, cursor_secret=b"retained-release-test-cursor-secret-123")
    monkeypatch.setattr(company_query_api, "query_repository", lambda: repository)
    client = TestClient(api.app)
    detail = client.get(f"/api/v1/companies/by-ticker/ABT?release={release.release_id}").json()
    assert detail["row"]["assumption_mode"]["status"] == "APPLIED"
    assert detail["row"]["assumed_zero"] == {"fields": ["long_term_debt"], "ratios": {"2025": ["debt_to_equity"]}}
    strict = client.get(f"/api/v1/companies/by-ticker/ABT?release={release.release_id}&assume_absent_zero=false").json()
    assert set(strict) == set(detail) and "assumption_mode" not in strict["row"] and "assumed_zero" not in strict["row"]
    fallback = client.get(f"/api/v1/companies/by-ticker/1234.T?release={release.release_id}").json()["row"]
    assert fallback["assumption_mode"]["status"] == "UNAVAILABLE" and "strict filing values are shown" in fallback["assumption_mode"]["note"]
    assert "assumed_zero" not in fallback and fallback["price"] == 20


def test_company_leaving_the_export_leaves_the_release_with_its_reason_and_history(storage):
    from screener.db.postgres import release_company_exit
    from screener.publish.publication import PublicationIdentityConflict
    engine, _ = storage
    objects = _objects()
    importer = FakeImporter(engine, objects)
    importer.retain("ABT", [("official_api_facts", b'{"facts": 3}', None)])
    importer.retain("1234.T", [("raw_filing", b"zip-leaving", "S100DDDD")])
    importer.payloads = {"ABT": {"ticker": "ABT", "cik": "0000001800"}, "1234.T": {"ticker": "1234.T", "cik": "E00001"}}
    for ticker in importer.payloads:
        importer.companies.store_and_select(**importer.values(ticker, 199))
    lease = _claim(engine)
    publications = PublicationRepository(engine)
    first = publications.bootstrap(lease, request_key="initial")
    with engine.connect() as connection:
        members = {row.security_id: row.snapshot_id for row in connection.execute(select(
            release_company.c.security_id, release_company.c.snapshot_id).where(release_company.c.release_id == first.release_id))}
    leaving = next(security for security in members if importer.companies.snapshot(members[security]).snapshot.ticker == "1234.T")
    staying = [dict(security_id=security, snapshot_id=snapshot) for security, snapshot in members.items() if security != leaving]
    inputs = display_inputs(engine, objects, importer.artifacts, memberships=staying, candidate_sources={},
        dashboard={"generated": "2026-12-02T10:00:00+00:00", "engine_version": 201, "rows": [_row("ABT", "0000001800", 10)]},
        provider="test export", unavailable_reason="not built here")
    prepared = DisplayReleasePreparer(engine, objects).prepare(inputs, capture_mode="regression_import", limitations=["fixture"])
    reason = "1234.T left the export: the issuer is no longer in the SEC or Tokyo Stock Exchange listings used for coverage."
    publish = lambda **kwargs: publications.publish_display(lease, request_key="leaving", expected_parent_release_id=first.release_id,
                                                            prepared=prepared, object_store=objects, **kwargs)
    with pytest.raises(ValueError, match="parent member"):
        publish(exits={leaving: reason, 999999: "not a member"})
    with pytest.raises(ValueError, match="selected snapshot"):
        publish()  # the release would silently drop the company without recording why
    release = publish(exits={leaving: reason})
    assert publish(exits={leaving: reason}) == release
    with pytest.raises(PublicationIdentityConflict):
        publish(exits={leaving: "another reason"})
    with engine.connect() as connection:
        assert set(connection.scalars(select(release_company.c.security_id).where(release_company.c.release_id == release.release_id))) == {
            security for security in members if security != leaving}
        assert connection.execute(select(release_company_exit.c.security_id, release_company_exit.c.parent_release_id,
            release_company_exit.c.reason)).all() == [(leaving, first.release_id, reason)]
        # the earlier release keeps the company
        assert connection.scalar(select(release_company.c.snapshot_id).where(
            release_company.c.release_id == first.release_id, release_company.c.security_id == leaving)) == members[leaving]
    history = CompanyQueryRepository(engine, cursor_secret=b"retained-release-test-cursor-secret-123").revisions(security_id=leaving)
    assert [r["release_id"] for r in history["revisions"]] == [first.release_id]
    assert [(e["release_id"], e["reason"]) for e in history["exits"]] == [(release.release_id, reason)]


def test_member_sec_no_longer_lists_leaves_the_release_with_the_p20_reason(storage):
    from screener.ingest.company_import import UnlistedTickerError
    from screener.publish.retained_release import exit_reasons
    engine, _ = storage
    objects = _objects()
    importer = FakeImporter(engine, objects)
    importer.retain("ABT", [("official_api_facts", b'{"facts": 4}', None)])
    importer.payloads = {"ABT": {"ticker": "ABT", "cik": "0000001800"}}
    importer.companies.store_and_select(**importer.values("ABT", 199))
    lease = _claim(engine)
    publications = PublicationRepository(engine)
    first = publications.bootstrap(lease, request_key="initial")

    def unlisted(ticker, lease, **_):
        raise UnlistedTickerError(f"{ticker}: retained SEC ticker mapping does not map 0000001800 to {ticker}")
    importer.stage_ticker = unlisted
    step = RetainedReleaseStep(engine, importer, publications, SourceObservationRepository(engine), importer.companies)
    staged = step.stage(lease, ["ABT"], parent_release_id=first.release_id, progress=lambda _: None)
    assert staged.unlisted == ["ABT"] and "ABT" in staged.failed

    exits = exit_reasons(None, engine, first.release_id, [], unlisted=staged.unlisted)
    assert list(exits.values()) == [
        "ABT left the release: SEC's current ticker list no longer maps the issuer to this ticker (P-20)."]
    assert exit_reasons(None, engine, first.release_id, [], unlisted=["NOT-A-MEMBER"]) == {}
