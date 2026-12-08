"""Publish companies whose retained evidence or derived result changed, through a data release.

Retained local files (SEC company facts, DERA sidecars, cover identities, Inline-XBRL
supplements, EDINET archives) already sit in S3. This step records each one as a source
observation, stages the re-derived snapshot without selecting it, registers a publication
candidate with that lineage, and publishes a display release through PublicationRepository.
Nothing is refetched: every observation names bytes this machine already retained.

Only companies whose derived snapshot differs from the active release (or that are new) are
staged, so the same step serves a small incremental correction or a full engine change.
"""
from __future__ import annotations

import argparse
import gc
import hashlib
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable, Mapping

from sqlalchemy import func, select

from ..engine import assumed_view, store
from ..storage import source_files
from ..storage.artifacts import SqlArtifactRepository, store_evidence
from ..ingest.company_availability import ARTIFACT_ROLE, read_snapshot_info
from ..ingest.company_import import CompanyImporter, ImportedCompany, UnlistedTickerError, _read_only_sqlite
from .display_publication import (CAPTURE_FIELDS, IO_THREADS, DisplayCompanyInput, DisplayReleasePreparer, batches,
                                  canonical_bytes, capture_fields, registered_artifacts)
from ..scheduler.durable_jobs import DurableJobRepository, JobIdentityConflict, LeaseToken
from ..storage.object_store import ImmutableObjectStore, create_s3_client
from ..db.company_query_schema import company_market, release_company_projection
from ..db.postgres import (company_snapshot, company_snapshot_artifact, create_postgres_engine, durable_job, issuer,
                       priced_security, release_company, release_company_source, source_observation)
from .publication import PublicationRepository
from ..ingest.shared_companies import SharedCompanyRepository
from ..sources import filing_shares
from ..ingest.source_validity import current_observation_id
from ..ingest.source_observations import SourceItemIdentity, SourceObservationRepository
from ..storage.storage_config import StorageSettings


RETRIEVAL = "RETAINED_LOCAL_EVIDENCE"
JOB_KIND = "retained-evidence-release"
# Inputs computed from other retained inputs; publication exempts them from source lineage.
DERIVED_ROLES = frozenset({"canonical_edinet_facts", "sec_inline_current_manifest"})
_SEC_AGGREGATES = {
    "official_api_facts": "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik}.json",
    "dimensioned_facts": "https://www.sec.gov/dera/data/financial-statement-data-sets",
    "official_sec_ticker_mapping": "https://www.sec.gov/files/company_tickers.json",
}
_SEC_FILING_RESOURCES = frozenset({"structured_cover_identity", "raw_cover_filing", "raw_cover_primary_document"})
_SEC_ARCHIVE = "https://www.sec.gov/Archives/edgar/data/{cik}/{accession}/"
_SEC_SUBMISSIONS = "https://data.sec.gov/submissions/CIK{cik}.json"
_EDINET_DOCUMENT = "https://api.edinet-fsa.go.jp/api/v2/documents/{document}"
NOTE = "Observed from bytes already retained in object storage; no new source request was made."


class RetainedReleaseError(RuntimeError):
    pass


def payload_sha256(value) -> str:
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                                     allow_nan=False).encode()).hexdigest()


@dataclass(frozen=True)
class Changes:
    """Dashboard-eligible tickers to stage, against one parent release."""
    changed: tuple[str, ...]
    new: tuple[str, ...]
    no_longer_eligible: tuple[str, ...]

    @property
    def to_stage(self) -> tuple[str, ...]:
        return tuple(sorted(set(self.changed) | set(self.new)))


def detect_changes(sqlite_connection: sqlite3.Connection, engine, release_id: int, files=None) -> Changes:
    """Compare SQLite's derived snapshots with the release's: only differences need work.

    A released snapshot that lacks the retained filing share counts its company now derives from
    is changed too, so the next release rests on stored bytes."""
    eligible = set(store.dashboard_ciks(sqlite_connection))
    derived, ciks = {}, {}
    for row in sqlite_connection.execute("SELECT c.cik, c.ticker, s.data FROM snapshot s JOIN company c USING (cik) "
                                         "WHERE s.data IS NOT NULL AND c.ticker IS NOT NULL"):
        if row["cik"] in eligible:
            derived[row["ticker"]], ciks[row["ticker"]] = payload_sha256(json.loads(row["data"])), row["cik"]
    with engine.connect() as connection:
        released = dict(connection.execute(select(company_snapshot.c.ticker, company_snapshot.c.payload_sha256).join(
            release_company, release_company.c.snapshot_id == company_snapshot.c.snapshot_id).where(
            release_company.c.release_id == release_id)).all())
        with_shares = set(connection.scalars(select(company_snapshot.c.ticker).join(
            release_company, release_company.c.snapshot_id == company_snapshot.c.snapshot_id).join(
            company_snapshot_artifact, company_snapshot_artifact.c.snapshot_id == company_snapshot.c.snapshot_id).where(
            release_company.c.release_id == release_id, company_snapshot_artifact.c.role == "sec_filing_shares_records")))
    unretained = set() if files is None else {ticker for ticker in released if ticker in ciks and ticker not in with_shares
                                              and files.latest(filing_shares.KIND, ciks[ticker]) is not None}
    return Changes(tuple(sorted(t for t, sha in derived.items() if t in released and (released[t] != sha or t in unretained))),
                   tuple(sorted(t for t in derived if t not in released)),
                   tuple(sorted(t for t in released if t not in derived)))


def source_records(company: ImportedCompany, *, accession: str | None):
    """(item, url, metadata, artifact_sha256, declare) for every non-derived retained input.

    Declared rows are the filings; resources and aggregates of the issuer are bound by
    publication itself. An input role without a mapping fails closed.
    """
    system, issuer = company.issuer_source, company.issuer_identifier
    base = dict(retrieval=RETRIEVAL, issuer=issuer, note=NOTE)
    records, by_role = [], {}
    for retained in company.artifacts:
        role, digest = retained.role, retained.artifact.content_sha256
        by_role.setdefault(role, digest)
        if role in DERIVED_ROLES or role == ARTIFACT_ROLE:
            continue
        if system == "EDINET":
            if role != "raw_filing" or not retained.locator:
                raise RetainedReleaseError(f"{company.ticker}: no retained-source mapping for EDINET role {role}")
            records.append((SourceItemIdentity("EDINET", "filing", f"retained/{retained.locator}", issuer),
                            _EDINET_DOCUMENT.format(document=retained.locator),
                            dict(base, role=role, document=retained.locator), digest, True))
        elif role in _SEC_AGGREGATES:
            records.append((SourceItemIdentity("SEC", "aggregate", f"retained/{role}/{issuer}", issuer),
                            _SEC_AGGREGATES[role].format(cik=issuer), dict(base, role=role), digest, False))
        elif role == "sec_filing_shares_records":  # class counts read from filings listed in the issuer's submissions
            records.append((SourceItemIdentity("SEC", "aggregate", f"retained/{role}/{issuer}", issuer),
                            _SEC_SUBMISSIONS.format(cik=issuer), dict(base, role=role), digest, False))
        elif role == "sec_filing_shares_instance":  # the periodic filing's own XBRL instance, by its own accession
            if not retained.locator or "/" not in retained.locator:
                raise RetainedReleaseError(f"{company.ticker}: filing share instance has no accession and document")
            filing, document = retained.locator.split("/", 1)
            records.append((SourceItemIdentity("SEC", "resource", f"retained/{filing}/{role}/{document}", issuer),
                            _SEC_ARCHIVE.format(cik=int(issuer), accession=filing.replace("-", "")) + document,
                            dict(base, role=role, accession=filing, document=document), digest, False))
        elif role in _SEC_FILING_RESOURCES or role.startswith("sec_inline_"):
            if not accession:
                raise RetainedReleaseError(f"{company.ticker}: filing input {role} has no filing accession")
            key = f"retained/{accession}/{role}" + (f"/{retained.locator}" if retained.locator else f"/{digest}")
            records.append((SourceItemIdentity("SEC", "resource", key, issuer),
                            _SEC_ARCHIVE.format(cik=int(issuer), accession=accession.replace("-", "")),
                            dict(base, role=role, accession=accession), digest, False))
        else:
            raise RetainedReleaseError(f"{company.ticker}: no retained-source mapping for SEC role {role}")
    if system == "SEC":
        # The filing behind the snapshot: its cover identity when one was read, else the
        # SEC company-facts aggregate that lists the issuer's filings.
        digest = by_role.get("structured_cover_identity") or by_role.get("official_api_facts")
        if digest is None:
            raise RetainedReleaseError(f"{company.ticker}: no retained filing evidence")
        key = f"retained/{accession}" if accession else f"retained/company-facts-filings/{issuer}"
        url = (_SEC_ARCHIVE.format(cik=int(issuer), accession=accession.replace("-", "")) if accession
               else _SEC_AGGREGATES["official_api_facts"].format(cik=issuer))
        records.append((SourceItemIdentity("SEC", "filing", key, issuer), url,
                        dict(base, role="filing", accession=accession,
                             evidence="structured_cover_identity" if accession else "official_api_facts"), digest, True))
    return records


@dataclass
class StagedCandidate:
    ticker: str
    security_id: int
    snapshot_id: int
    candidate_id: int
    cause_type: str
    source_observation_ids: tuple[int, ...]


@dataclass
class StageResult:
    candidates: list[StagedCandidate] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)
    unlisted: list[str] = field(default_factory=list)   # failed because SEC no longer lists the ticker (P-20)


class RetainedReleaseStep:
    def __init__(self, engine, importer: CompanyImporter, publications: PublicationRepository,
                 observations: SourceObservationRepository, companies: SharedCompanyRepository):
        self.engine, self.importer, self.publications = engine, importer, publications
        self.observations, self.companies = observations, companies

    def record_sources(self, lease: LeaseToken, company: ImportedCompany) -> tuple[int, ...]:
        """Record every retained input; return the filing observations to declare."""
        selected = self.companies.snapshot(company.stored.snapshot_id)
        if any(item.role == ARTIFACT_ROLE for item in company.artifacts):
            return tuple(self.importer.record_unavailability(company, lease, self.observations,
                item_outcome_key=f"retained:availability:{company.stored.snapshot_id}"))
        declared = []
        for item, url, metadata, digest, declare in source_records(company, accession=selected.snapshot.source_accession):
            stored = self.observations.record(lease, item=item, item_outcome_key=f"retained:{item.source_key}:{digest}",
                state="present", metadata=metadata, source_url=url, artifact_sha256=digest)
            if declare:
                declared.append(stored.observation.source_observation_id)
        return tuple(sorted(set(declared)))

    def cause_type(self, parent_release_id: int, security_id: int, snapshot_id: int) -> str:
        """Changed inputs are a source change; the same inputs derived anew are a calculation change."""
        with self.engine.connect() as connection:
            previous = connection.scalar(select(release_company.c.snapshot_id).where(
                release_company.c.release_id == parent_release_id, release_company.c.security_id == security_id))
            inputs = lambda snapshot: set(connection.scalars(select(company_snapshot_artifact.c.content_sha256).where(
                company_snapshot_artifact.c.snapshot_id == snapshot)))
            if previous is not None:
                return "calculation_change" if inputs(previous) == inputs(snapshot_id) else "source_change"
            engine = connection.scalar(select(company_snapshot.c.engine_revision).where(company_snapshot.c.snapshot_id == snapshot_id))
            released = connection.scalar(select(func.max(company_snapshot.c.engine_revision)).join(
                release_company, release_company.c.snapshot_id == company_snapshot.c.snapshot_id).where(
                release_company.c.release_id == parent_release_id))
            return "calculation_change" if released is not None and engine > released else "source_change"

    def _same_diagnosis(self, parent_release_id: int, security_id: int, previous: int | None, staged: int) -> bool:
        """A re-assessed unavailable company is unchanged when only the assessment time differs
        and the release's recorded assessment is still the current source revision."""
        if previous is None:
            return False
        with self.engine.connect() as connection:
            before, after = read_snapshot_info(connection, previous), read_snapshot_info(connection, staged)
            if before is None or after is None:
                return False
            cited = connection.execute(select(source_observation.c.source_item_id, source_observation.c.source_observation_id).join(
                release_company_source, release_company_source.c.source_observation_id == source_observation.c.source_observation_id).where(
                release_company_source.c.release_id == parent_release_id, release_company_source.c.security_id == security_id)).all()
            if not cited or any(current_observation_id(connection, item) != observation for item, observation in cited):
                return False
        strip = lambda info: {k: v for k, v in info[0].json_record().items() if k != "assessed_at"}
        return strip(before) == strip(after)

    def stage(self, lease: LeaseToken, tickers: Iterable[str], *, parent_release_id: int, progress=print) -> StageResult:
        result = StageResult()
        with self.engine.connect() as connection:
            released = dict(connection.execute(select(release_company.c.security_id, release_company.c.snapshot_id).where(
                release_company.c.release_id == parent_release_id)).all())
        for index, ticker in enumerate(tickers, 1):
            try:
                company = self.importer.stage_ticker(ticker, lease, preserve_unavailable=True)
                previous = released.get(company.stored.security_id)
                if previous == company.stored.snapshot_id or self._same_diagnosis(
                        parent_release_id, company.stored.security_id, previous, company.stored.snapshot_id):
                    result.unchanged.append(ticker)
                    continue
                declared = self.record_sources(lease, company)
                cause = self.cause_type(parent_release_id, company.stored.security_id, company.stored.snapshot_id)
                candidate = self.publications.register_candidate(lease,
                    request_key=f"retained:{parent_release_id}:{company.stored.snapshot_id}",
                    snapshot_id=company.stored.snapshot_id, expected_parent_release_id=parent_release_id,
                    source_observation_ids=declared, cause_type=cause)
                result.candidates.append(StagedCandidate(ticker, company.stored.security_id, company.stored.snapshot_id,
                    candidate.candidate_id, cause, tuple(candidate.source_observation_ids)))
            except Exception as error:  # one company's evidence never blocks the others
                result.failed[ticker] = f"{type(error).__name__}: {error}"
                if isinstance(error, UnlistedTickerError):
                    result.unlisted.append(ticker)
            if index % 50 == 0:
                progress(f"staged {index}: {len(result.candidates)} candidates, {len(result.failed)} failed")
        return result


def display_inputs(engine, objects, artifacts, *, memberships, dashboard: Mapping, provider: str,
                   candidate_sources: Mapping[int, tuple[int, ...]], unavailable_reason: str,
                   parent_sources: Mapping[int, tuple[int, ...]] = {}, sqlite_path: Path | None = None,
                   reusable_assumed: Mapping[int, str] = {}, load_assumed=lambda security_ids: {},
                   workers: int | None = None, progress=lambda message: None):
    """One display row per release member: the exported row, or the stored diagnosis.

    With the retained SQLite store, each exported row also gets its assumed-zero detail view."""
    generated = dashboard["generated"]
    rows = {row["ticker"]: (index, row) for index, row in enumerate(dashboard["rows"])}

    def captures(row, inputs):
        """Each role's captured bytes, or None when the row carries no value for it."""
        result = {}
        for role in CAPTURE_FIELDS:
            fields = capture_fields(role, row)
            result[role] = canonical_bytes(dict(role=role, row_fields=fields, provider=provider, captured_at=generated,
                input_artifacts=list(inputs))) if any(value not in (None, [], {}) for value in fields.values()) else None
        return result

    def store_captures(batch):
        """Capture records for a batch of rows; bytes already registered are not written again."""
        contents = [captures(row, inputs) for _, _, row, inputs, _ in batch]
        written = {hashlib.sha256(raw).hexdigest(): raw for content in contents for raw in content.values() if raw is not None}
        registered = registered_artifacts(engine, written)
        missing = [raw for sha, raw in written.items() if sha not in registered]
        with ThreadPoolExecutor(IO_THREADS) as pool:
            list(pool.map(lambda raw: store_evidence(raw, "application/json", objects, artifacts), missing))
        return [{role: dict(status="CAPTURED", artifact_sha256=hashlib.sha256(raw).hexdigest()) if raw is not None else
                 dict(status="ABSENT", reason="The exported row carries no value for these fields")
                 for role, raw in content.items()} for content in contents]

    snapshot_ids = [member["snapshot_id"] for member in memberships]
    tickers, payload_hashes, diagnosed = {}, {}, set()
    with engine.connect() as connection:
        for chunk in batches(snapshot_ids):
            for row in connection.execute(select(company_snapshot.c.snapshot_id, company_snapshot.c.ticker,
                    company_snapshot.c.payload_sha256, company_snapshot.c.canonical_payload.has_key("data_availability")).where(
                    company_snapshot.c.snapshot_id.in_(chunk))):
                tickers[row[0]], payload_hashes[row[0]] = row[1], row[2]
                if row[3]:
                    diagnosed.add(row[0])
        # Only a stored diagnosis is displayed from the snapshot itself; every other row is exported.
        diagnoses = {}
        for snapshot in diagnosed:
            if read_snapshot_info(connection, snapshot) is not None:
                diagnoses[snapshot] = connection.scalar(select(company_snapshot.c.canonical_payload).where(
                    company_snapshot.c.snapshot_id == snapshot))
    companies, missing = [], []
    for member in memberships:
        ticker = tickers.get(member["snapshot_id"])
        payload = diagnoses.get(member["snapshot_id"])
        sources = tuple(candidate_sources.get(member["security_id"], ()))
        if not sources and (payload is not None or member["security_id"] not in candidate_sources):
            # an unchanged member, or an unchanged diagnosis, keeps the lineage its release recorded
            sources = tuple(parent_sources.get(member["security_id"], ()))
        if payload is not None:
            order = rows.get(ticker, (len(rows),))[0]
            companies.append((order, member, payload, [payload["data_availability"]["evidence_sha256"]], sources))
        elif ticker not in rows:
            missing.append(ticker)
        else:
            order, row = rows[ticker]
            companies.append((order, member, row, (), sources))
    if missing:
        raise RetainedReleaseError(f"release members without an exported row: {missing[:20]} ({len(missing)})")
    companies.sort(key=lambda item: item[0])
    assumed = {} if sqlite_path is None else assumed_view.build(
        [(member["security_id"], payload_hashes[member["snapshot_id"]], row)
         for _, member, row, inputs, _ in companies if member["snapshot_id"] not in diagnoses],
        sqlite_path, reusable=reusable_assumed, load=load_assumed, workers=workers, progress=progress)
    stored = [capture for batch in batches(companies) for capture in store_captures(batch)]
    result = []
    for (_, member, row, _, sources), capture in zip(companies, stored):
        view, reason = assumed.pop(member["security_id"], (None, unavailable_reason))
        # As bytes, the cohort's rows cost a fraction of their parsed size until preparation reads them.
        result.append(DisplayCompanyInput(member["security_id"], member["snapshot_id"], canonical_bytes(row), capture, sources,
                                          assumed_row=view,
                                          assumption_unavailable_reason=reason or unavailable_reason))
    return result


def carried_sources(connection, release_id: int) -> dict[int, list[int]]:
    """Each member's source dependencies, from the newest release that recorded them for the
    member's current snapshot: the same snapshot rests on the same retained evidence."""
    member = release_company.alias("member")
    rows = connection.execute(
        select(release_company.c.security_id, release_company.c.release_id, release_company_source.c.source_observation_id)
        .join(release_company_source, (release_company_source.c.release_id == release_company.c.release_id)
              & (release_company_source.c.security_id == release_company.c.security_id))
        .join(member, (member.c.security_id == release_company.c.security_id)
              & (member.c.snapshot_id == release_company.c.snapshot_id))
        .where(member.c.release_id == release_id, release_company.c.release_id <= release_id))
    newest, result = {}, {}
    for security, release, source in rows:
        if release > newest.get(security, 0):
            newest[security], result[security] = release, []
        if release == newest[security]:
            result[security].append(source)
    return result


def exit_reasons(sqlite_connection: sqlite3.Connection, engine, release_id: int, tickers,
                 unlisted=()) -> dict[int, str]:
    """Why each released ticker leaves: it left the export, or SEC no longer lists it (P-20); by its security."""
    tickers, unlisted = set(tickers), set(unlisted)
    if not tickers | unlisted:
        return {}
    with engine.connect() as connection:
        members = connection.execute(select(company_snapshot.c.ticker, company_snapshot.c.security_id, issuer.c.source_identifier).join(
            release_company, release_company.c.snapshot_id == company_snapshot.c.snapshot_id).join(
            priced_security, priced_security.c.security_id == company_snapshot.c.security_id).join(issuer).where(
            release_company.c.release_id == release_id, company_snapshot.c.ticker.in_(sorted(tickers | unlisted)))).all()
    result = {}
    for ticker, security, cik in members:
        if ticker in unlisted:
            result[security] = (f"{ticker} left the release: SEC's current ticker list no longer maps "
                                f"the issuer to this ticker (P-20).")
            continue
        company = sqlite_connection.execute("SELECT c.ticker, s.status FROM company c LEFT JOIN snapshot s USING (cik) "
                                            "WHERE c.cik = ?", (cik,)).fetchone()
        if company is None:
            detail = "the issuer is no longer in the SEC or Tokyo Stock Exchange listings used for coverage"
        elif company["ticker"] is None:
            detail = "SEC's current ticker list no longer maps the issuer to a ticker (P-20)"
        elif company["ticker"] != ticker:
            detail = f"the issuer is now listed as {company['ticker']}, which is not in the export"
        elif company["status"] != "ok":
            detail = f"its retained filings now derive as '{company['status']}', not a supported company"
        else:
            detail = "it no longer meets the export's coverage rules"
        result[security] = f"{ticker} left the export: {detail}."
    return result


def parent_views(engine, release_id: int, *, exclude=frozenset()):
    """The parent release's assumed views that unchanged members may keep: each one's exported-row
    basis, and a reader of their canonical bytes in batches. A view the live price loop has re-priced
    since publication no longer matches its basis row's prices, so it is derived again."""
    view, market = release_company_projection, company_market
    joined = view.join(market, (market.c.release_id == view.c.release_id) & (market.c.security_id == view.c.security_id))
    unpriced = (view.c.release_id == release_id) & market.c.repriced_at.is_(None)
    with engine.connect() as connection:
        basis = {security: sha for security, sha in connection.execute(select(view.c.security_id,
            view.c.assumed_payload["assumption_mode"]["basis_sha256"].astext).select_from(joined).where(
            unpriced, view.c.assumption_status == "APPLIED")) if sha and security not in exclude}

    def load(security_ids):
        result = {}
        with engine.connect() as connection:
            for chunk in batches(security_ids):
                for security, payload, prices in connection.execute(select(
                        view.c.security_id, view.c.assumed_payload, market.c.assumed_payload).select_from(joined).where(
                        unpriced, view.c.security_id.in_(chunk))):
                    result[security] = canonical_bytes({key: value for key, value in {**payload, **prices}.items()
                                                        if key != "publication_inputs"})
        return result
    return basis, load


def _lease(jobs: DurableJobRepository, engine, key: str) -> LeaseToken:
    now = datetime.now(timezone.utc)
    try:
        jobs.enqueue_scheduled(schedule_key=key, scheduled_for=datetime(2026, 1, 1, tzinfo=timezone.utc),
                               kind=JOB_KIND, parameters={"schedule": key}, due_at=datetime(2026, 1, 1, tzinfo=timezone.utc))
    except JobIdentityConflict:
        pass
    jobs.recover_expired(now=now)  # a killed run's expired lease is requeued, then claimed below
    claimed = jobs.claim_next(owner=key, lease_duration=timedelta(hours=3), now=now, allowed_kinds={JOB_KIND})
    if claimed is not None:
        return claimed.lease
    with engine.connect() as connection:  # this owner's own interrupted run resumes; never another owner's
        job = connection.execute(select(durable_job).where(durable_job.c.kind == JOB_KIND, durable_job.c.owner == key,
            durable_job.c.status == "running")).mappings().one_or_none()
    if job is None:
        raise RetainedReleaseError(f"release job {key} is completed or owned by another worker")
    lease = LeaseToken(job["job_id"], key, job["ownership_generation"])
    jobs.renew(lease, lease_duration=timedelta(hours=3))
    return lease


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Publish retained-evidence changes through a data release.")
    parser.add_argument("--dashboard", type=Path, required=True, help="frozen exported dashboard.json basis")
    parser.add_argument("--sqlite", type=Path, default=store.DEFAULT_DB)
    parser.add_argument("--report", type=Path, help="write a JSON summary here")
    parser.add_argument("--dry-run", action="store_true", help="only list the companies that would be staged")
    parser.add_argument("--workers", type=int, help="assumed-view processes (default: what free memory allows)")
    args = parser.parse_args(argv)

    log = lambda message: print(f"{datetime.now().isoformat(timespec='seconds')} {message}", flush=True)
    settings = StorageSettings.from_env()
    engine = create_postgres_engine(settings)
    objects = ImmutableObjectStore(create_s3_client(settings), settings.s3_bucket)
    artifacts = SqlArtifactRepository(engine)
    sqlite_connection = _read_only_sqlite(args.sqlite)
    publications = PublicationRepository(engine)
    parent = publications.active()
    if parent is None:
        raise RetainedReleaseError("no active release; publish the first release with bootstrap")
    files = source_files.open_local()
    changes = detect_changes(sqlite_connection, engine, parent.release_id, files)
    log(f"parent release {parent.release_id}: {len(changes.changed)} changed, {len(changes.new)} new, "
        f"{len(changes.no_longer_eligible)} no longer eligible")
    if args.dry_run:
        print(json.dumps({"changed": changes.changed, "new": changes.new, "leaving": changes.no_longer_eligible}, indent=1))
        return 0
    raw = args.dashboard.read_bytes()
    dashboard_sha256 = hashlib.sha256(raw).hexdigest()
    key = f"retained-release:{parent.release_id}:{dashboard_sha256[:16]}"
    jobs = DurableJobRepository(engine)
    lease = _lease(jobs, engine, key)
    stop = threading.Event()

    def heartbeat():
        while not stop.wait(900):
            try:
                jobs.renew(lease, lease_duration=timedelta(hours=3))
            except Exception as error:  # publication's own lease checks decide
                log(f"lease renewal failed: {error}")
    threading.Thread(target=heartbeat, daemon=True).start()

    companies = SharedCompanyRepository(engine)
    observations = SourceObservationRepository(engine)
    importer = CompanyImporter(sqlite_connection, files, objects, artifacts, companies)
    step = RetainedReleaseStep(engine, importer, publications, observations, companies)
    staged = step.stage(lease, changes.to_stage, parent_release_id=parent.release_id, progress=log)
    log(f"candidates {len(staged.candidates)}, unchanged {len(staged.unchanged)}, failed {len(staged.failed)}")

    with engine.connect() as connection:
        memberships = {row.security_id: dict(security_id=row.security_id, snapshot_id=row.snapshot_id)
                       for row in connection.execute(select(release_company.c.security_id, release_company.c.snapshot_id)
                                                     .where(release_company.c.release_id == parent.release_id))}
        parent_sources = carried_sources(connection, parent.release_id)
    reusable, load_assumed = parent_views(engine, parent.release_id, exclude={c.security_id for c in staged.candidates})
    for candidate in staged.candidates:
        memberships[candidate.security_id] = dict(security_id=candidate.security_id, snapshot_id=candidate.snapshot_id)
    # A member whose ticker left the export, or that SEC no longer lists, leaves the release, unless its security was just staged
    # under another ticker; earlier releases keep its rows and the reason is recorded.
    staged_securities = {candidate.security_id for candidate in staged.candidates}
    exits = {security: reason for security, reason in exit_reasons(sqlite_connection, engine, parent.release_id,
             changes.no_longer_eligible, unlisted=staged.unlisted).items() if security not in staged_securities}
    for security in exits:
        del memberships[security]
    log(f"leaving the release: {len(exits)}")
    dashboard = json.loads(raw)
    del raw
    provider = f"dashboard.json export, engine {dashboard['engine_version']}, sha256 {dashboard_sha256}"
    reason = "A company without available filing data has no assumed-zero view; its stored diagnosis is shown."
    sqlite_connection.close()
    inputs = display_inputs(engine, objects, artifacts, memberships=list(memberships.values()), dashboard=dashboard,
        provider=provider, unavailable_reason=reason, parent_sources=parent_sources,
        candidate_sources={c.security_id: c.source_observation_ids for c in staged.candidates},
        sqlite_path=args.sqlite, reusable_assumed=reusable, load_assumed=load_assumed, workers=args.workers, progress=log)
    del dashboard, reusable
    del importer, step
    gc.collect()
    log(f"display inputs {len(inputs)}")
    prepared = DisplayReleasePreparer(engine, objects).prepare(inputs, capture_mode="regression_import", limitations=[
        "Display rows are the exported dashboard.json rows; their financial values are certified by the "
        "engine regression gate (regress/audit), not by this publication.",
        f"Market, FX and metadata inputs were captured by that export at {provider}; raw provider responses "
        "were not retained.",
        "Assumed-zero detail views were derived at publication from the local retained filings and stored price "
        "and FX history that derived each released snapshot; any other company shows its strict view with the reason.",
        reason])
    del inputs
    gc.collect()
    log(f"prepared {prepared.input_bundle_sha256}")
    release = publications.publish_display(lease, request_key=f"{key}:display", exits=exits,
        candidate_ids=[c.candidate_id for c in staged.candidates], expected_parent_release_id=parent.release_id,
        prepared=prepared, object_store=objects)
    stop.set()
    jobs.complete(lease, final_checkpoint={"release_id": release.release_id, "parent_release_id": parent.release_id,
                                           "dashboard_sha256": dashboard_sha256})
    summary = {"parent_release_id": parent.release_id, "release_id": release.release_id, "members": release.member_count,
               "dashboard_sha256": dashboard_sha256,
               "candidates": [dict(ticker=c.ticker, cause_type=c.cause_type, snapshot_id=c.snapshot_id) for c in staged.candidates],
               "unchanged": staged.unchanged, "failed": staged.failed,
               "leaving": [dict(security_id=security, reason=reason) for security, reason in sorted(exits.items())]}
    if args.report:
        args.report.write_text(json.dumps(summary, indent=1))
    log(f"release {release.release_id} members={release.member_count}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
