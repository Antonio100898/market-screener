"""Capture caller-enriched display inputs before the SQL publication transaction.

This boundary verifies identities, captured bytes and output consistency. It does
not certify financial derivation: the existing engine and financial regression
gate still own that proof. No source or mutable market reads occur at query time.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from itertools import islice
from dataclasses import dataclass, field
import hashlib
import json
from math import isfinite
from typing import Iterable, Mapping, Sequence

from sqlalchemy import select

from ..storage.artifacts import SqlArtifactRepository, store_evidence
from .company_projection import PROJECTION_REVISION, project_companies, split_market
from ..db.company_query_schema import company_market, release_company_projection
from ..ingest.complete_accounting import CompleteAccounting, load_accounting
from ..db.postgres import (company_snapshot, company_snapshot_artifact, data_release, evidence_artifact, issuer,
                       priced_security, release_company)

# Object reads and writes wait on the store, not the CPU; a few in flight hide that latency.
IO_THREADS = 16
# Bounds IN lists and the small captured objects held at once.
BATCH = 2000


def batches(values: Iterable, size: int = BATCH):
    values = list(values)
    for start in range(0, len(values), size):
        yield values[start:start + size]


def registered_artifacts(engine, hashes):
    """Registry rows of the given artifacts, one query per batch. A registered artifact was read back when stored."""
    registered = {}
    with engine.connect() as connection:
        for chunk in batches(set(hashes)):
            registered.update((row.content_sha256, row) for row in connection.execute(select(
                evidence_artifact.c.content_sha256, evidence_artifact.c.object_key, evidence_artifact.c.byte_size).where(
                evidence_artifact.c.content_sha256.in_(chunk))))
    return registered


# Exact captured output fields. Raw provider inputs can also be retained in
# each capture's input_artifacts; they are never called filed observations.
CAPTURE_FIELDS = {
    "quote": ("price", "price_asof", "quote_currency", "price_source", "price_session", "market_state", "market_timezone", "market_state_asof", "quote_refresh_warning"),
    "fx": ("fx", "valuation_fx", "price_reporting_currency", "fx_warning"),
    "history": ("price_stats", "price_history_warning", "annual_ratios", "ttm_eps_vintage"),
    "metadata": ("name", "sector", "industry", "exchange", "graham_profile", "incorporation", "currency", "reporting_currency"),
    "filing_metadata": ("filing_events", "latest_quarterly_filing", "events_from", "last_filing"),
    "index": ("index_memberships",),
}


@dataclass(frozen=True)
class DisplayCompanyInput:
    security_id: int
    snapshot_id: int
    # A row is a mapping or its JSON bytes; bytes keep a whole cohort small until preparation parses it.
    strict_row: Mapping | bytes
    captures: Mapping[str, Mapping]
    source_observation_ids: tuple[int, ...] = ()
    assumed_row: Mapping | bytes | None = None
    assumption_unavailable_reason: str = "Pinned assumption inputs have not been assembled"
    exact_bundle_id: int | None = None
    expected_exact_run_key: str | None = None


@dataclass(frozen=True)
class PreparedDisplayRelease:
    """Only immutable JSON bytes cross from preparation into publication."""
    projection_revision: int
    input_bundle_sha256: str
    manifest_bytes: bytes
    # The canonical JSON array of projection rows, or that array's rows as a tuple of canonical
    # objects; prepare() returns the tuple so no single buffer ever holds the whole release.
    rows_bytes: bytes | tuple
    # Artifacts this same preparation read back and hashed, or wrote and read back; verify() reads the rest.
    verified_sha256s: frozenset = field(default=frozenset(), compare=False, repr=False)


def joined_rows(prepared: PreparedDisplayRelease) -> bytes:
    """The rows as one canonical JSON array."""
    raw = prepared.rows_bytes
    return b"[" + b",".join(raw) + b"]" if isinstance(raw, tuple) else raw


class RowStream:
    """The projection rows of a prepared release, parsed one at a time instead of all at once."""

    def __init__(self, prepared: PreparedDisplayRelease):
        raw = prepared.rows_bytes
        self._parts = raw if isinstance(raw, tuple) else None
        self._whole = json.loads(raw) if self._parts is None else None

    def __len__(self):
        return len(self._parts if self._whole is None else self._whole)

    def __iter__(self):
        if self._whole is not None:
            yield from self._whole
            return
        for part in self._parts:
            row = json.loads(part)
            if not isinstance(row, dict):
                raise ValueError("display row must be one JSON object")
            yield row


def canonical_bytes(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def digest(value):
    return hashlib.sha256(canonical_bytes(value)).hexdigest()


def _copy(row):
    """A private parsed copy: caller mutation cannot change retained rows after preparation."""
    return json.loads(row if isinstance(row, bytes) else canonical_bytes(row))


def capture_fields(role, row):
    return {key: row[key] for key in CAPTURE_FIELDS[role] if key in row}


def market_columns(row):
    """The query columns of one projected row. Market cap and price are in USD so one range
    or sort compares every quote currency."""
    values = dict(market_cap=row["mcapUsd"], price=row["priceUsd"],
                  off_high=(row.get("price_stats") or {}).get("pct_below_52w_high"), pe=row["pe"], pe3=row["pe3"],
                  dividend_yield=row["dividendYield"], net_net=row["netNet"])
    for key, value in values.items():
        if key != "net_net" and value is not None and (type(value) not in (int, float) or not isfinite(value)):
            raise ValueError(f"nonfinite or nonnumeric display field: {key}")
    return values


def merged(release_part, market_part):
    """A whole row from its release fields and its market fields."""
    return None if release_part is None else {**release_part, **market_part}


def typed_projection(row, *, ordinal, security_id, input_bundle_sha256, assumed_row=None):
    """Query columns come only from the accepted projected row. Market fields go to the
    member's market row (`market`); the release keeps the price-free rest."""
    enriched, market = split_market(row)
    assumed, assumed_market = split_market(assumed_row)
    values = dict(security_id=security_id, projection_revision=PROJECTION_REVISION,
                  enriched_payload=enriched, assumed_payload=assumed,
                  assumption_status="APPLIED" if assumed_row is not None else "UNAVAILABLE",
                  input_bundle_sha256=input_bundle_sha256, universe_ordinal=ordinal,
                  ticker=row["ticker"], name=row.get("name") or "", sector=row.get("sector"), exchange=row.get("exchange"),
                  profile=row["profile"], search_hay=row["hay"], index_memberships=row["idx"],
                  positive_eps_years=(row["eps10"] or {}).get("positive"), return_quality=row["returnQuality"]["score"],
                  market=dict(payload=market, assumed_payload=assumed_market, **market_columns(row)))
    value = values["return_quality"]
    if value is not None and (type(value) not in (int, float) or not isfinite(value)):
        raise ValueError("nonfinite or nonnumeric display field: return_quality")
    if not isinstance(row["ticker"], str) or row["ticker"] != row["ticker"].upper() or not row["ticker"]:
        raise ValueError("display ticker must be an exact uppercase identity")
    if not isinstance(values["index_memberships"], list) or any(not isinstance(value, str) for value in values["index_memberships"]):
        raise ValueError("index memberships must be strings")
    return values


class DisplayReleasePreparer:
    def __init__(self, engine, object_store):
        self.engine = engine
        self.object_store = object_store
        self.artifacts = SqlArtifactRepository(engine)

    def _read(self, artifact_hash):
        artifact = self.artifacts.get(artifact_hash)
        return self.object_store.read_verified(artifact.object_key, artifact.content_sha256, artifact.byte_size)

    def _store(self, value):
        return store_evidence(canonical_bytes(value), "application/json", self.object_store, self.artifacts).content_sha256

    def _store_many(self, values):
        with ThreadPoolExecutor(IO_THREADS) as pool:
            return list(pool.map(self._store, values))

    def _read_many(self, hashes, *, keep=True):
        """Verified bytes of each distinct artifact, read concurrently.

        keep=False only proves the bytes exist with their hash and drops them."""
        hashes = sorted(set(hashes))
        registered = self._registered(hashes)
        if len(registered) != len(hashes):
            raise ValueError("verified evidence artifact does not exist")

        def read(sha):
            data = self.object_store.read_verified(registered[sha].object_key, sha, registered[sha].byte_size)
            return data if keep else None
        with ThreadPoolExecutor(IO_THREADS) as pool:
            return dict(zip(hashes, pool.map(read, hashes)))

    def _registered(self, hashes):
        return registered_artifacts(self.engine, hashes)

    def _published(self, snapshot_ids):
        """Snapshots already selected by a published release, whose input bytes that publication verified.

        Retained objects are immutable, so those inputs are not read again."""
        published = set()
        with self.engine.connect() as connection:
            for chunk in batches(set(snapshot_ids)):
                published.update(connection.scalars(select(release_company.c.snapshot_id).distinct().join(
                    data_release, data_release.c.release_id == release_company.c.release_id).where(
                    data_release.c.published_at.is_not(None), release_company.c.snapshot_id.in_(chunk))))
        return published

    @staticmethod
    def _snapshot_inputs(connection, companies):
        """Each company's canonical snapshot identity and its input artifacts, in two queries per batch."""
        snapshots, inputs = {}, {}
        for chunk in batches({company.snapshot_id for company in companies}):
            for row in connection.execute(select(
                    company_snapshot.c.snapshot_id, company_snapshot.c.security_id, company_snapshot.c.ticker,
                    company_snapshot.c.snapshot_sha256, company_snapshot.c.payload_sha256,
                    company_snapshot.c.canonical_payload["cik"].label("cik"), issuer.c.source_system,
                    issuer.c.source_identifier).join(priced_security, priced_security.c.security_id == company_snapshot.c.security_id).join(
                    issuer).where(company_snapshot.c.snapshot_id.in_(chunk))).mappings():
                snapshots[row["snapshot_id"]] = row
            for row in connection.execute(select(company_snapshot_artifact.c.snapshot_id, company_snapshot_artifact.c.content_sha256,
                    company_snapshot_artifact.c.role).where(company_snapshot_artifact.c.snapshot_id.in_(chunk)).order_by(
                    company_snapshot_artifact.c.snapshot_id, company_snapshot_artifact.c.role,
                    company_snapshot_artifact.c.content_sha256)).mappings():
                inputs.setdefault(row["snapshot_id"], []).append(dict(content_sha256=row["content_sha256"], role=row["role"]))
        return snapshots, inputs

    def record_accounting(self, accounting: CompleteAccounting) -> str:
        """Retain diagnostic accounting without creating or activating a release."""
        accounting = self._verify_accounting(accounting)
        return self._store(dict(kind="COMPLETE_ACCOUNTING_DIAGNOSTIC", accounting=accounting.model_dump(mode="json")))

    def _verify_accounting(self, accounting):
        if not isinstance(accounting, CompleteAccounting):
            raise ValueError("complete accounting requires the typed contract")
        accounting = load_accounting(accounting.model_dump_json().encode())
        for artifact in sorted({digest for item in accounting.universe for digest in item.artifact_sha256s}):
            self._read(artifact)
        return accounting

    def prepare_complete(self, companies: Sequence[DisplayCompanyInput], *, accounting: CompleteAccounting,
                         capture_mode: str, limitations: Sequence[str]) -> PreparedDisplayRelease:
        accounting = self._verify_accounting(accounting)
        accounting.validate_display([dict(security_id=c.security_id, snapshot_id=c.snapshot_id,
            exact_bundle_id=c.exact_bundle_id) for c in companies])
        return self.prepare(companies, capture_mode=capture_mode, limitations=limitations, _accounting=accounting)

    def prepare(self, companies: Sequence[DisplayCompanyInput], *, capture_mode: str, limitations: Sequence[str],
                _accounting: CompleteAccounting | None = None) -> PreparedDisplayRelease:
        if capture_mode not in ("caller_captured_enrichment", "regression_import"):
            raise ValueError("unsupported display capture mode")
        if not companies or not limitations or any(not isinstance(item, str) or not item.strip() for item in limitations):
            raise ValueError("display preparation requires a cohort and explicit financial verification limitations")
        # Copy first: caller mutation cannot change retained rows after preparation.
        # Copy row by row: one row of serialized bytes at a time, never the whole release.
        # Projections rank the whole cohort from rows parsed one at a time; each row is parsed
        # again on its own below, so the cohort is never held parsed at once.
        projections = project_companies(_copy(company.strict_row) for company in companies)
        from ..ingest.company_availability import validate_unavailable_row, validate_source_rows
        from ..ingest.figure_history import FigureHistoryRepository
        from .publication import PublicationRepository
        publications = PublicationRepository(self.engine)
        entries, parts, tickers, ciks, securities = [], [], set(), set(), set()
        captured, unread_inputs = [], set()
        published = self._published(company.snapshot_id for company in companies)
        with self.engine.connect() as connection:
            snapshots, snapshot_inputs = self._snapshot_inputs(connection, companies)
            for ordinal, (company, projection) in enumerate(zip(companies, projections)):
                row = _copy(company.strict_row)
                snapshot = snapshots.get(company.snapshot_id)
                source_artifacts = snapshot_inputs.get(company.snapshot_id, [])
                if snapshot is None or snapshot["security_id"] != company.security_id or row.get("ticker") != snapshot["ticker"]:
                    raise ValueError("display input must identify its exact canonical snapshot/security/ticker")
                unavailable = validate_unavailable_row(row)
                if unavailable is not None:
                    assessment, diagnostic_sha256 = unavailable
                    canonical = connection.scalar(select(company_snapshot.c.canonical_payload).where(
                        company_snapshot.c.snapshot_id == company.snapshot_id))
                    if row != canonical or company.assumed_row is not None:
                        raise ValueError("unavailable display must keep its exact diagnosis without assumptions")
                    if json.loads(self._read(diagnostic_sha256)) != assessment.json_record():
                        raise ValueError("unavailable diagnostic artifact does not match the stored assessment")
                    validate_source_rows(assessment, diagnostic_sha256,
                                         PublicationRepository._source_rows(connection, company.source_observation_ids))
                sources = tuple(sorted(set(company.source_observation_ids)))
                binding = None
                if company.exact_bundle_id is None and company.expected_exact_run_key is not None:
                    raise ValueError("expected_exact_run_key requires exact_bundle_id")
                if company.exact_bundle_id is not None:
                    binding = FigureHistoryRepository(self.engine).validate_publication_binding_on_connection(connection,
                        company.exact_bundle_id, security_id=company.security_id, snapshot_id=company.snapshot_id,
                        expected_run_key=company.expected_exact_run_key)
                    sources = tuple(sorted(set(sources) | set(binding["source_observation_ids"])))
                if sources or capture_mode == "caller_captured_enrichment":
                    sources = publications._bound_dependencies(connection, sources, company.security_id, company.snapshot_id)
                if company.snapshot_id not in published:
                    unread_inputs.update(artifact["content_sha256"] for artifact in source_artifacts)
                cik = row.get("cik")
                canonical_cik = snapshot["cik"]
                if canonical_cik is None and snapshot["source_system"] == "SEC":
                    canonical_cik = snapshot["source_identifier"]
                if cik != canonical_cik or not cik:
                    raise ValueError("display CIK must match canonical issuer identity")
                if row["ticker"] in tickers or cik in ciks or company.security_id in securities:
                    raise ValueError("duplicate display ticker, CIK or security")
                tickers.add(row["ticker"]); ciks.add(cik); securities.add(company.security_id)
                if set(company.captures) != set(CAPTURE_FIELDS):
                    raise ValueError("every capture role must be present or explicitly absent")
                captures = json.loads(canonical_bytes(company.captures))
                for role, capture in captures.items():
                    expected = capture_fields(role, row)
                    if capture.get("status") == "ABSENT":
                        if not capture.get("reason") or any(value not in (None, [], {}) for value in expected.values()):
                            raise ValueError(f"absent {role} capture contradicts retained display fields")
                    elif capture.get("status") == "CAPTURED":
                        captured.append((role, capture.get("artifact_sha256"), expected))
                    else:
                        raise ValueError("unsupported input capture status")
                enriched = {**row, **projection}
                input_status = dict(capture_mode=capture_mode, financial_verification="REQUIRES_EXISTING_ENGINE_REGRESSION_GATE", limitations=list(limitations))
                enriched["publication_inputs"] = input_status
                assumed = None
                if company.assumed_row is not None:
                    assumed = _copy(company.assumed_row)
                    for role in CAPTURE_FIELDS:
                        if role != "history" and capture_fields(role, assumed) != capture_fields(role, row):
                            raise ValueError("assumed view must use the same captured market and metadata inputs")
                    if assumed.get("ticker") != row["ticker"] or assumed.get("cik") != cik or (assumed.get("assumption_mode") or {}).get("status") != "APPLIED":
                        raise ValueError("assumed view requires pinned identity and explicit APPLIED disclosure")
                    assumed["publication_inputs"] = input_status
                elif not company.assumption_unavailable_reason.strip():
                    raise ValueError("unavailable assumed view requires a reason")
                entry = dict(security_id=company.security_id, snapshot_id=company.snapshot_id,
                             snapshot_sha256=snapshot["snapshot_sha256"], canonical_payload_sha256=snapshot["payload_sha256"],
                             canonical_input_artifacts=source_artifacts,
                             strict_row_sha256=digest(enriched), assumed_row_sha256=digest(assumed) if assumed is not None else None,
                             assumption_status="APPLIED" if assumed is not None else "UNAVAILABLE",
                             assumption_unavailable_reason=company.assumption_unavailable_reason if assumed is None else None,
                             source_observation_ids=list(sources), captures=captures,
                             capture_mode=capture_mode, limitations=list(limitations))
                if binding is not None:
                    entry.update({key: binding[key] for key in ("exact_bundle_id", "exact_bundle_sha256", "expected_exact_run_key")})
                # A bundle is the content address of its canonical entry; it is written after the checks below.
                bundle = digest(entry)
                entries.append({**entry, "input_bundle_sha256": bundle})
                # As bytes: the cohort's rows are never all parsed at once.
                parts.append(canonical_bytes(typed_projection(enriched, ordinal=ordinal, security_id=company.security_id,
                                                              input_bundle_sha256=bundle, assumed_row=assumed)))
        for batch in batches(captured):
            contents = self._read_many(sha for _, sha, _ in batch)
            for role, sha, expected in batch:
                content = json.loads(contents[sha])
                if content.get("role") != role or content.get("row_fields") != expected:
                    raise ValueError(f"{role} capture does not match display inputs")
                if not content.get("provider") or not content.get("captured_at"):
                    raise ValueError("captured inputs require provider and capture time")
                inputs = content.get("input_artifacts", [])
                if capture_mode == "caller_captured_enrichment" and not inputs:
                    raise ValueError("caller captures require retained derivation input bytes")
                unread_inputs.update(inputs)
        self._read_many(unread_inputs, keep=False)
        bundles = self._store_many({key: value for key, value in entry.items() if key != "input_bundle_sha256"} for entry in entries)
        if bundles != [entry["input_bundle_sha256"] for entry in entries]:
            raise ValueError("stored company input bundle differs from its content address")
        verified = unread_inputs | {sha for _, sha, _ in captured} | set(bundles)
        manifest = dict(contract_revision=2 if any(company.exact_bundle_id is not None for company in companies) else 1, projection_revision=PROJECTION_REVISION,
                        financial_verification="REQUIRES_EXISTING_ENGINE_REGRESSION_GATE", members=entries)
        if _accounting is not None:
            _accounting.validate_artifacts(entries)
            manifest.update(contract_revision=3, complete_accounting=_accounting.model_dump(mode="json"))
        manifest_bytes = canonical_bytes(manifest)
        return PreparedDisplayRelease(PROJECTION_REVISION, self._store(manifest), manifest_bytes, tuple(parts),
                                      verified_sha256s=frozenset(verified))

    def verify(self, prepared: PreparedDisplayRelease):
        if prepared.projection_revision != PROJECTION_REVISION or self._read(prepared.input_bundle_sha256) != prepared.manifest_bytes:
            raise ValueError("display release manifest/revision does not match verified bytes")
        manifest, rows = json.loads(prepared.manifest_bytes), RowStream(prepared)
        if manifest.get("contract_revision") not in (1, 2, 3) or manifest.get("projection_revision") != PROJECTION_REVISION:
            raise ValueError("unsupported display manifest contract")
        if manifest["contract_revision"] == 3:
            from ..sources.sec_json import decode_object
            manifest = decode_object(prepared.manifest_bytes, "complete display manifest")
            rows = decode_object(b'{"rows":' + joined_rows(prepared) + b'}', "complete display rows")["rows"]
            if any(type(value) is not int for value in (manifest["contract_revision"],
                    manifest["projection_revision"], prepared.projection_revision)):
                raise ValueError("complete display revisions require exact integers")
            accounting = self._verify_accounting(load_accounting(canonical_bytes(manifest["complete_accounting"])))
            accounting.validate_display(manifest["members"])
            accounting.validate_artifacts(manifest["members"])
            for entry in manifest["members"]:
                if any(type(value) is not int or not 0 < value <= 2**63 - 1
                       for value in entry["source_observation_ids"]):
                    raise ValueError("complete display source identities require positive exact integers")
            for ordinal, row in enumerate(rows):
                if (type(row["security_id"]) is not int or type(row["projection_revision"]) is not int
                        or type(row["universe_ordinal"]) is not int or row["universe_ordinal"] != ordinal):
                    raise ValueError("complete display row identities require exact integers")
        elif "complete_accounting" in manifest:
            raise ValueError("complete accounting requires its named display contract")
        members = manifest["members"]
        if len(rows) != len(members) or not rows:
            raise ValueError("display projection coverage differs from manifest")
        published = self._published(entry["snapshot_id"] for entry in members)
        unread_inputs = set()
        for ordinal, (entry, row) in enumerate(zip(members, rows)):
            keys = {"exact_bundle_id", "exact_bundle_sha256", "expected_exact_run_key"}
            present = keys.intersection(entry)
            if (manifest["contract_revision"] == 1 and present) or (present and present != keys):
                raise ValueError("display manifest exact binding contract differs")
            if present:
                from ..ingest.figure_history import FigureHistoryRepository
                with self.engine.connect() as connection:
                    identity = FigureHistoryRepository.publication_identity_on_connection(connection, entry["exact_bundle_id"],
                        security_id=entry["security_id"], snapshot_id=entry["snapshot_id"], expected_run_key=entry["expected_exact_run_key"])
                if identity["exact_bundle_sha256"] != entry["exact_bundle_sha256"]:
                    raise ValueError("display exact graph hash differs from sealed binding")
            if entry["snapshot_id"] not in published:
                unread_inputs.update(artifact["content_sha256"] for artifact in entry["canonical_input_artifacts"])
            bundle = row["input_bundle_sha256"]
            # Bundles are content-addressed canonical entries: a changed entry cannot keep its bundle.
            if bundle != entry["input_bundle_sha256"] or bundle != digest(
                    {key: value for key, value in entry.items() if key != "input_bundle_sha256"}):
                raise ValueError("company input manifest differs from retained bytes")
            market = row.get("market") or {}
            strict = merged(row["enriched_payload"], market.get("payload") or {})
            assumed = merged(row["assumed_payload"], market.get("assumed_payload") or {})
            if digest(strict) != entry["strict_row_sha256"] or (digest(assumed) if assumed is not None else None) != entry["assumed_row_sha256"]:
                raise ValueError("display rows differ from retained hashes")
            expected = typed_projection(strict, ordinal=ordinal, security_id=entry["security_id"], input_bundle_sha256=bundle, assumed_row=assumed)
            if row != expected:
                raise ValueError("typed query values differ from the actual projected row")
        trusted = prepared.verified_sha256s
        for batch in batches(members):
            bundles = self._read_many(entry["input_bundle_sha256"] for entry in batch
                                      if entry["input_bundle_sha256"] not in trusted)
            for entry in batch:
                if entry["input_bundle_sha256"] in bundles and json.loads(bundles[entry["input_bundle_sha256"]]) != {
                        key: value for key, value in entry.items() if key != "input_bundle_sha256"}:
                    raise ValueError("company input manifest differs from retained bytes")
            contents = self._read_many(capture["artifact_sha256"] for entry in batch for capture in entry["captures"].values()
                                       if capture["status"] == "CAPTURED" and capture["artifact_sha256"] not in trusted)
            for content in contents.values():
                unread_inputs.update(json.loads(content).get("input_artifacts", []))
        self._read_many(unread_inputs - trusted, keep=False)
        return manifest, rows

    @staticmethod
    def insert(connection, release_id, memberships, manifest, rows):
        actual = {(member["security_id"], member["snapshot_id"], member.get("exact_bundle_id")) for member in memberships}
        captured = {(member["security_id"], member["snapshot_id"], member.get("exact_bundle_id")) for member in manifest["members"]}
        if actual != captured or len(actual) != len(rows):
            raise ValueError("display release requires exactly one projection per selected snapshot")
        for entry in manifest["members"]:
            if entry.get("exact_bundle_id") is not None:
                from ..ingest.figure_history import FigureHistoryRepository
                identity = FigureHistoryRepository(connection.engine).validate_publication_binding_on_connection(connection,
                    entry["exact_bundle_id"], security_id=entry["security_id"], snapshot_id=entry["snapshot_id"],
                    expected_run_key=entry.get("expected_exact_run_key"))
                if identity["exact_bundle_sha256"] != entry.get("exact_bundle_sha256"):
                    raise ValueError("display exact graph hash differs from sealed binding")
        for batch in batches(manifest["members"]):
            stored = {row.snapshot_id: (row.snapshot_sha256, row.payload_sha256) for row in connection.execute(select(
                company_snapshot.c.snapshot_id, company_snapshot.c.snapshot_sha256, company_snapshot.c.payload_sha256).where(
                company_snapshot.c.snapshot_id.in_([entry["snapshot_id"] for entry in batch])))}
            for entry in batch:
                if stored.get(entry["snapshot_id"]) != (entry["snapshot_sha256"], entry["canonical_payload_sha256"]):
                    raise ValueError("canonical display selection changed")
        rows = iter(rows)
        while batch := list(islice(rows, 500)):
            connection.execute(release_company_projection.insert(), [
                {"release_id": release_id, **{key: value for key, value in row.items() if key != "market"}} for row in batch])
            connection.execute(company_market.insert(), [
                dict(release_id=release_id, security_id=row["security_id"], **row["market"]) for row in batch])
