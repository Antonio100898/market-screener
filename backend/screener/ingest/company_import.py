"""Import companies from retained SQLite evidence into shared storage."""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
from dataclasses import dataclass
from decimal import Decimal
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Callable, Iterable, Mapping

from ..storage import source_files
from ..engine import store, sync
from ..storage.artifacts import EvidenceArtifact, SqlArtifactRepository, store_evidence
from ..engine.evidence import EvidenceBundle, EvidenceLoader
from ..storage.object_store import ImmutableObjectStore, create_s3_client
from ..db.postgres import create_postgres_engine
from .shared_companies import SharedCompanyRepository, SnapshotArtifact, StoredCompany
from ..sources import cover, dera, filing_shares, inline_xbrl, edinet
from ..sources.edinet_mapper import (ADAPTER_KIND as EDINET_ADAPTER, stored_companyfacts,
                                    stored_reports, stored_withdrawn)
from ..sources.edinet import EdinetError, EdinetInputCeilingError, validate_xbrl_archive
from ..storage.storage_config import StorageSettings


class CompanyImportError(RuntimeError):
    pass


class RetainedInputError(CompanyImportError):
    pass


class UnlistedTickerError(RetainedInputError):
    """SEC's current ticker list does not map the issuer to this ticker (P-20)."""


class RetainedInputMissing(RetainedInputError):
    def __init__(self, name: str):
        super().__init__(f"missing retained input: {name}")
        self.input_name = name


class RetainedInputCeiling(RetainedInputError):
    def __init__(self, reason, *, inputs=()):
        super().__init__(reason)
        self.inputs = tuple(inputs)


class DerivationError(CompanyImportError):
    pass


@dataclass(frozen=True)
class RetainedArtifact:
    role: str
    artifact: EvidenceArtifact
    # The source document this artifact was read from, when one file has many (an EDINET document ID).
    locator: str | None = None


@dataclass(frozen=True)
class ImportedCompany:
    ticker: str
    issuer_source: str
    issuer_identifier: str
    security_identifier: str
    stored: StoredCompany
    artifacts: tuple[RetainedArtifact, ...]
    data_status: str = "AVAILABLE"
    unavailability_reason: str | None = None


@dataclass(frozen=True)
class ImportFailure:
    ticker: str
    reason: str


@dataclass(frozen=True)
class BulkImportSummary:
    imported: tuple[str, ...]
    reused: tuple[str, ...]
    failed: tuple[ImportFailure, ...]
    unavailable: tuple[ImportFailure, ...] = ()

    def as_dict(self) -> dict:
        return {
            "imported": list(self.imported),
            "reused": list(self.reused),
            "failed": [
                {"ticker": failure.ticker, "reason": failure.reason}
                for failure in self.failed
            ],
            **({"unavailable": [{"ticker": item.ticker, "reason": item.reason}
                                 for item in self.unavailable]} if self.unavailable else {}),
        }


@dataclass(frozen=True)
class _PreparedCompany:
    ticker: str
    issuer_source: str
    issuer_identifier: str
    security_identifier: str
    exchange_code: str | None
    quote_currency: str
    security_title: str | None
    source_accession: str | None
    security_basis: str
    receipt_ratio: Decimal | str | int | None
    bundle: EvidenceBundle
    artifacts: tuple[RetainedArtifact, ...]


class CompanyImporter:
    """Move retained evidence through the existing derivation and storage owners."""

    def __init__(
        self,
        sqlite_connection: sqlite3.Connection,
        files: source_files.SourceFiles,
        object_store: ImmutableObjectStore,
        artifact_repository: SqlArtifactRepository,
        company_repository: SharedCompanyRepository,
        derive: Callable[[EvidenceBundle], tuple[str, dict | None]] = sync._derive_evidence,
    ):
        self.sqlite = sqlite_connection
        self.files = files
        self.objects = object_store
        self.artifacts = artifact_repository
        self.companies = company_repository
        self.derive = derive
        self._sec_ticker_mapping: tuple[dict, RetainedArtifact] | None = None
        self.loader = EvidenceLoader(sqlite_connection, SimpleNamespace(files=files))

    def import_tickers(self, tickers: Iterable[str], *, preserve_unavailable: bool = False) -> list[ImportedCompany]:
        if type(preserve_unavailable) is not bool:
            raise TypeError("preserve_unavailable must be a boolean")
        requested = [ticker.strip() for ticker in tickers]
        if not requested or any(not ticker for ticker in requested):
            raise ValueError("at least one non-empty ticker is required")
        return [self.import_ticker(ticker, **({"preserve_unavailable": True} if preserve_unavailable else {})) for ticker in requested]

    def import_dashboard(self, *, preserve_unavailable: bool = False) -> BulkImportSummary:
        if type(preserve_unavailable) is not bool:
            raise TypeError("preserve_unavailable must be a boolean")
        imported = []
        reused = []
        failed = []
        unavailable = []
        for ticker in self._dashboard_tickers():
            try:
                result = self.import_ticker(ticker, **({"preserve_unavailable": True} if preserve_unavailable else {}))
            except Exception as exc:
                reason = str(exc) or type(exc).__name__
                failed.append(ImportFailure(ticker, reason))
            else:
                (imported if result.stored.created else reused).append(ticker)
                if getattr(result, "data_status", "AVAILABLE") == "UNAVAILABLE":
                    unavailable.append(ImportFailure(ticker, result.unavailability_reason))
        return BulkImportSummary(tuple(imported), tuple(reused), tuple(failed), tuple(unavailable))

    def stage_ticker(self, ticker: str, lease, *, preserve_unavailable: bool = False) -> ImportedCompany:
        """Derive like import_ticker, but stage an unselected snapshot for a release candidate.

        After the first data release, selections change only through a publication.
        """
        if lease is None:
            raise ValueError("staging requires a live job lease")
        self._lease = lease
        try:
            return self.import_ticker(ticker, preserve_unavailable=preserve_unavailable)
        finally:
            self._lease = None

    def _save(self, **values):
        lease = getattr(self, "_lease", None)
        if lease is None:
            return self.companies.store_and_select(**values)
        return self.companies.store_candidate(lease, **values)

    def import_ticker(self, ticker: str, *, preserve_unavailable: bool = False) -> ImportedCompany:
        if type(preserve_unavailable) is not bool:
            raise TypeError("preserve_unavailable must be a boolean")
        row = self._company(ticker)
        try:
            source = _issuer_source(str(row["cik"]))
            if source == "EDINET":
                prepared = self._prepare_edinet(row)
            else:
                prepared = self._prepare_sec(row)
        except RetainedInputMissing as error:
            if not preserve_unavailable:
                raise
            return self._store_unavailable(row, "LOCAL_INPUT_MISSING",
                f"Retained input {error.input_name} is missing locally; remote availability was not checked.")
        except RetainedInputCeiling as error:
            if not preserve_unavailable:
                raise
            return self._store_unavailable(row, "NORMALIZATION_UNSUPPORTED",
                f"Retained EDINET evidence exceeded a supported input ceiling: {error}. "
                "The filing was not fully validated; remote availability was not checked.",
                inputs=error.inputs)
        status, payload = self.derive(prepared.bundle)
        pending_row = status == "pending_facts" and payload is not None and (
            "cik" in payload or "ticker" in payload
        )
        if pending_row and (
            (payload.get("cik"), payload.get("ticker")) != (prepared.issuer_identifier, prepared.ticker)
            or not isinstance(payload.get("data_pending"), Mapping) or not payload["data_pending"]
        ):
            raise DerivationError(f"{prepared.ticker}: pending row identity or warning is invalid")
        if (status != "ok" and not pending_row) or payload is None:
            if preserve_unavailable and status in {"foreign", "pending_facts"}:
                return self._store_unavailable(row,
                    "FILING_FACTS_PENDING" if status == "pending_facts" else "NORMALIZATION_UNSUPPORTED",
                    "Retained evidence does not support a current normalized financial snapshot.",
                    inputs=prepared.artifacts)
            raise DerivationError(
                f"{prepared.ticker}: retained evidence derived as {status}, not ok"
            )
        stored = self._save(
            issuer_source=prepared.issuer_source,
            issuer_identifier=prepared.issuer_identifier,
            security_identifier=prepared.security_identifier,
            ticker=prepared.ticker,
            exchange_code=prepared.exchange_code,
            quote_currency=prepared.quote_currency,
            security_title=prepared.security_title,
            source_accession=prepared.source_accession,
            security_basis=prepared.security_basis,
            receipt_ratio=prepared.receipt_ratio,
            engine_revision=store.ENGINE_VERSION,
            canonical_payload=payload,
            artifacts=(
                SnapshotArtifact(item.artifact.content_sha256, item.role)
                for item in prepared.artifacts
            ),
        )
        return ImportedCompany(
            ticker=prepared.ticker,
            issuer_source=prepared.issuer_source,
            issuer_identifier=prepared.issuer_identifier,
            security_identifier=prepared.security_identifier,
            stored=stored,
            artifacts=prepared.artifacts,
        )

    def import_source_unavailable(self, ticker: str, *, observation_ids: Iterable[int], reason: str) -> ImportedCompany:
        """Keep an actual captured unavailable result, without making a source request."""
        from .company_availability import REMOTE_KIND, validate_source_rows
        from ..publish.publication import PublicationRepository
        row = self._company(ticker)
        ids = tuple(observation_ids)
        assessment = self._unavailable_assessment(row, "REMOTE_SOURCE_UNAVAILABLE", reason,
            (), kind=REMOTE_KIND, observation_ids=ids)
        with self.companies.engine.connect() as connection:
            actual = PublicationRepository._source_rows(connection, ids)
        validate_source_rows(assessment, "0" * 64, actual)
        return self._store_unavailable(row, "REMOTE_SOURCE_UNAVAILABLE", reason,
            kind=REMOTE_KIND, observation_ids=ids)

    def record_unavailability(self, imported: ImportedCompany, lease, observations, *, item_outcome_key: str) -> tuple[int, ...]:
        """Bind a real local assessment to the existing source-generation ledger."""
        from .company_availability import (ARTIFACT_ROLE, REMOTE_KIND, load_assessment,
            local_observation_metadata, local_source_item, local_source_url)
        diagnostic = next(item.artifact for item in imported.artifacts if item.role == ARTIFACT_ROLE)
        raw = self.objects.read_verified(diagnostic.object_key, diagnostic.content_sha256, diagnostic.byte_size)
        assessment = load_assessment(json.loads(raw))
        if assessment.kind == REMOTE_KIND:
            return assessment.remote_observation_ids
        recorded = observations.record(lease, item=local_source_item(assessment),
            item_outcome_key=item_outcome_key, state="present",
            metadata=local_observation_metadata(assessment, diagnostic.content_sha256),
            source_url=local_source_url(assessment), artifact_sha256=diagnostic.content_sha256,
            detected_at=assessment.assessed_at)
        return (recorded.observation.source_observation_id,)

    @staticmethod
    def _unavailable_assessment(row, code, reason, inputs, *, kind=None, observation_ids=()):
        from .company_availability import LOCAL_KIND, load_assessment
        from .shared_companies import _issuer_values
        cik = str(row["cik"])
        identity = _issuer_values(_issuer_source(cik), cik)
        return load_assessment(dict(kind=kind or LOCAL_KIND,
            issuer_source=identity["source_system"],
            issuer_identifier=identity["source_identifier"], ticker=str(row["ticker"]).upper(), reason_code=code,
            reason=reason, assessed_at=datetime.now(timezone.utc).isoformat(),
            input_artifact_sha256s=sorted({item.artifact.content_sha256 for item in inputs}),
            remote_observation_ids=list(observation_ids)))

    def _store_unavailable(self, row, code, reason, *, inputs=(), kind=None, observation_ids=()):
        from .company_availability import ARTIFACT_ROLE, unavailable_row
        inputs = list(inputs)
        identity, identity_artifact = self._json_bytes(_canonical_json(dict(
            kind="RETAINED_COMPANY_IDENTITY", cik=str(row["cik"]), ticker=str(row["ticker"]),
            name=row["name"], exchange=row["exchange"])), "retained_company_identity")
        inputs.append(identity_artifact)
        # Remote IDs were checked before retaining the diagnostic, not inferred from a local read failure.
        assessment = self._unavailable_assessment(row, code, reason, inputs,
            kind=kind, observation_ids=observation_ids)
        _, diagnostic = self._json_bytes(_canonical_json(assessment.json_record()), ARTIFACT_ROLE)
        payload = unavailable_row(assessment, diagnostic.artifact.content_sha256,
            name=identity["name"], exchange=identity["exchange"])
        source, cik = assessment.issuer_source, assessment.issuer_identifier
        security = f"edinet:{cik}:primary-ordinary" if source == "EDINET" else f"sec:{cik}:primary-listed-security"
        artifacts = (diagnostic, *inputs)
        stored = self._save(issuer_source=source, issuer_identifier=cik,
            security_identifier=security, ticker=assessment.ticker, exchange_code=row["exchange"],
            quote_currency=None, security_title=None, source_accession=None, security_basis="UNASSESSED",
            receipt_ratio=None, engine_revision=store.ENGINE_VERSION, canonical_payload=payload,
            artifacts=(SnapshotArtifact(item.artifact.content_sha256, item.role) for item in artifacts))
        return ImportedCompany(assessment.ticker, source, cik, security, stored, tuple(artifacts),
                               "UNAVAILABLE", assessment.reason)

    def _company(self, ticker: str) -> sqlite3.Row:
        rows = self.sqlite.execute(
            """SELECT cik, ticker, name, exchange
               FROM company
               WHERE upper(ticker) = upper(?)""",
            (ticker,),
        ).fetchall()
        if not rows:
            raise RetainedInputError(f"{ticker}: no retained SQLite company")
        if len(rows) != 1:
            raise RetainedInputError(f"{ticker}: retained SQLite ticker is ambiguous")
        return rows[0]

    def _prepare_sec(self, row: Mapping[str, str | None]) -> _PreparedCompany:
        cik = str(row["cik"])
        if not (cik.isdigit() and len(cik) == 10):
            raise RetainedInputError(f"{row['ticker']}: unsupported retained issuer {cik}")

        facts, facts_artifact = self._json_file("sec_company_facts", cik, "official_api_facts")
        retained = [facts_artifact]
        if self.files.latest(dera.SIDECAR_KIND, cik) is not None:
            retained.append(self._json_file(dera.SIDECAR_KIND, cik, "dimensioned_facts")[1])
        retained.extend(self._filing_shares(cik))

        inline_artifacts = inline_xbrl.current_retained_artifacts(self.files, cik, facts)
        for source in inline_artifacts:
            artifact, verified = self._retain(
                source.payload, source.media_type, source.role,
            )
            if (artifact.artifact.content_sha256 != source.sha256
                    or artifact.artifact.byte_size != source.byte_size
                    or verified != source.payload):
                raise RetainedInputError(
                    f"{row['ticker']}: retained Inline-XBRL readback mismatch"
                )
            retained.append(artifact)

        # One evidence path: derive's loader reads the same retained files (and
        # repairs DERA sidecar periods), so import and derive cannot diverge.
        bundle = self.loader.load(cik, str(row["ticker"]), facts)
        ticker, receipt = bundle.ticker, bundle.receipt
        title = str((receipt or {}).get("title") or "")
        accession = str((receipt or {}).get("accn") or "")
        raw_cover = self._raw_cover_artifact(receipt)
        if raw_cover is not None:
            retained.append(raw_cover)
        if receipt is None or not title or not accession:
            mapping, mapping_artifact = self._official_sec_ticker_mapping()
            _verify_sec_ticker_mapping(mapping, cik, ticker)
            retained.append(mapping_artifact)
            return _PreparedCompany(
                ticker=ticker,
                issuer_source="SEC",
                issuer_identifier=cik,
                security_identifier=f"sec:{cik}:primary-listed-security",
                exchange_code=row["exchange"],
                quote_currency="USD",
                security_title=None,
                source_accession=None,
                security_basis="SEC_TICKER_MAPPING_ONLY",
                receipt_ratio=None,
                bundle=bundle,
                artifacts=tuple(retained),
            )
        receipt, cover_artifact = self._json_bytes(
            _canonical_json(receipt),
            "structured_cover_identity",
        )
        retained.append(cover_artifact)
        depositary = cover.is_depositary_security(title)
        ratio = receipt.get("ratio")
        if depositary and ratio is None:
            raise RetainedInputError(f"{ticker}: depositary receipt ratio is missing")

        return _PreparedCompany(
            ticker=ticker,
            issuer_source="SEC",
            issuer_identifier=cik,
            security_identifier=f"sec:{cik}:primary-listed-security",
            exchange_code=row["exchange"],
            quote_currency="USD",
            security_title=title,
            source_accession=accession,
            security_basis=(
                "PRIMARY_DEPOSITARY_RECEIPT" if depositary else "PRIMARY_COMMON_SHARE"
            ),
            receipt_ratio=ratio,
            bundle=bundle,
            artifacts=tuple(retained),
        )

    def _raw_cover_artifact(
        self, receipt: Mapping | None
    ) -> RetainedArtifact | None:
        """The retained main filing document whose cover tags name this class."""
        if receipt is None or not receipt.get("accn"):
            return None
        stored = self.files.filing("sec_main_document", str(receipt["accn"]))
        if stored is None:
            return None
        raw = self.files.read(stored)
        title = str(receipt.get("title") or "")
        if not any(
            security["symbol"] == receipt.get("symbol") and security["title"] == title
            for security in cover.securities(raw)
        ):
            return None
        ratio = receipt.get("ratio")
        if (ratio is not None and cover.depositary_ratio(title) is None
                and cover.depositary_ratio(cover.text_of(raw.decode("utf-8", errors="replace")))
                != Decimal(str(ratio))):
            return None
        return self._retain(raw, "text/html", "raw_cover_primary_document")[0]

    def _official_sec_ticker_mapping(self) -> tuple[dict, RetainedArtifact]:
        if self._sec_ticker_mapping is None:
            stored = next(iter(self.files.all("sec_ticker_list")), None)
            if stored is None:
                raise RetainedInputMissing("sec_ticker_list")
            self._sec_ticker_mapping = self._json_bytes(
                self.files.read(stored), "official_sec_ticker_mapping")
        return self._sec_ticker_mapping

    def _dashboard_tickers(self) -> list[str]:
        eligible = set(store.dashboard_ciks(self.sqlite))
        rows = self.sqlite.execute(
            "SELECT cik, ticker FROM company WHERE ticker IS NOT NULL"
        ).fetchall()
        return sorted(
            (str(row["ticker"]) for row in rows if row["cik"] in eligible),
            key=lambda ticker: (ticker.upper(), ticker),
        )

    def _prepare_edinet(self, row: Mapping[str, str | None]) -> _PreparedCompany:
        entity_id = str(row["cik"])
        ticker = str(row["ticker"])
        withdrawn = stored_withdrawn(self.files)
        reports = stored_reports(self.files, entity_id, withdrawn)
        if not reports:
            raise RetainedInputMissing(f"edinet_archive/{entity_id}")

        retained = []
        for _, stored in reports:
            document = str(stored.accession or "")
            if not re.fullmatch(r"[A-Z0-9]+", document):
                raise RetainedInputError(f"{ticker}: invalid stored EDINET document")
            try:
                if stored.size > edinet._XBRL_INPUT_LIMIT:  # refused before reading it
                    raise EdinetInputCeilingError("EDINET archive exceeds the 16 MiB source ceiling")
                raw = self.files.read(stored)
                validate_xbrl_archive(raw, document)
            except EdinetInputCeilingError as exc:
                raise RetainedInputCeiling(f"{ticker}: {exc}", inputs=retained) from exc
            except EdinetError as exc:
                raise RetainedInputError(
                    f"{ticker}: retained EDINET filing is invalid: {exc}"
                ) from exc
            artifact, verified = self._retain(raw, "application/zip", "raw_filing", locator=document)
            if verified != raw:
                raise RetainedInputError(f"{ticker}: retained EDINET archive readback differs")
            retained.append(artifact)

        # The bundle derive maps from the same stored archives; a report it cannot
        # map is an import error here, not a report silently left out.
        skipped: dict[str, str] = {}
        try:
            facts = stored_companyfacts(self.files, entity_id, withdrawn, skipped=skipped)
        except EdinetInputCeilingError as exc:
            raise RetainedInputCeiling(f"{ticker}: {exc}", inputs=retained) from exc
        except (EdinetError, ValueError) as exc:
            raise RetainedInputError(f"{ticker}: {exc}") from exc
        if skipped:
            document, reason = sorted(skipped.items())[0]
            raise RetainedInputError(f"{ticker}: retained EDINET filing {document} cannot be mapped: {reason}")
        adapter = (facts or {}).get("_adapter") or {}
        if adapter.get("kind") != EDINET_ADAPTER:
            raise RetainedInputError(
                f"{ticker}: retained canonical facts are not EDINET evidence"
            )
        if adapter.get("ticker") != ticker:
            raise RetainedInputError(
                f"{ticker}: retained EDINET primary security does not match SQLite"
            )
        reports = adapter.get("reports") or []
        if not reports:
            raise RetainedInputError(f"{ticker}: retained EDINET report manifest is empty")
        quote_currency = str(adapter.get("quote_currency") or "").upper()
        security_basis = str(adapter.get("security_basis") or "")
        if not quote_currency or security_basis != "PRIMARY_ORDINARY_SHARE":
            raise RetainedInputError(
                f"{ticker}: retained EDINET primary-security metadata is incomplete"
            )
        facts, facts_artifact = self._json_bytes(_canonical_json(facts), "canonical_edinet_facts")
        retained.insert(0, facts_artifact)

        latest = max(
            reports,
            key=lambda report: (
                str(report.get("published") or ""),
                str(report.get("document") or ""),
            ),
        )
        return _PreparedCompany(
            ticker=ticker,
            issuer_source="EDINET",
            issuer_identifier=entity_id,
            security_identifier=f"edinet:{entity_id}:primary-ordinary",
            exchange_code=row["exchange"],
            quote_currency=quote_currency,
            security_title=security_basis,
            source_accession=str(latest["document"]),
            security_basis=security_basis,
            receipt_ratio=None,
            bundle=EvidenceBundle(entity_id, ticker, facts, None, None),
            artifacts=tuple(retained),
        )

    def _filing_shares(self, cik: str) -> list[RetainedArtifact]:
        """The class share counts derive merges, and each filing instance they were read from."""
        records = filing_shares.load(self.files, cik)
        if not records:
            return []
        retained = [self._retain(_canonical_json(records), "application/json", "sec_filing_shares_records")[0]]
        for record in records:
            locator = f"{record['accession']}/{record['document']}"
            raw = inline_xbrl.stored_file(self.files, record["url"], record["sha256"])
            if raw is None:
                raise RetainedInputMissing(f"{filing_shares.KIND}/{locator}")
            instance, _ = self._retain(raw, "application/xml", "sec_filing_shares_instance", locator)
            if instance.artifact.content_sha256 != record["sha256"]:
                raise RetainedInputError(f"{cik}: filing share instance {locator} changed while it was retained")
            retained.append(instance)
        return retained

    def _json_file(self, kind: str, company: str, role: str) -> tuple[dict, RetainedArtifact]:
        """The company's newest stored file of this kind, retained under ``role``."""
        stored = self.files.latest(kind, company)
        if stored is None:
            raise RetainedInputMissing(f"{kind}/{company}")
        return self._json_bytes(self.files.read(stored), role)

    def _json_bytes(self, raw: bytes, role: str) -> tuple[dict, RetainedArtifact]:
        artifact, verified = self._retain(raw, "application/json", role)
        return _parse_json(verified, role), artifact

    def _retain(
        self,
        raw: bytes,
        media_type: str,
        role: str,
        locator: str | None = None,
    ) -> tuple[RetainedArtifact, bytes]:
        artifact = store_evidence(raw, media_type, self.objects, self.artifacts)
        verified = self.objects.read_verified(
            artifact.object_key,
            artifact.content_sha256,
            artifact.byte_size,
        )
        return RetainedArtifact(role, artifact, locator), verified


def _issuer_source(identifier: str) -> str:
    if re.fullmatch(r"E\d{5}", identifier):
        return "EDINET"
    if identifier.isdigit():
        return "SEC"
    raise RetainedInputError("retained issuer has no supported explicit source kind")


def _canonical_json(value: Mapping | list) -> bytes:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    ).encode()


def _parse_json(raw: bytes, source: str) -> dict:
    try:
        value = json.loads(raw)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RetainedInputError(f"invalid retained JSON: {source}") from exc
    if not isinstance(value, dict):
        raise RetainedInputError(f"retained JSON must be an object: {source}")
    return value


def _verify_sec_ticker_mapping(mapping: Mapping, cik: str, ticker: str) -> None:
    for row in mapping.values():
        if not isinstance(row, Mapping):
            continue
        try:
            mapped_cik = f"{int(row.get('cik_str')):010d}"
        except (TypeError, ValueError):
            continue
        if mapped_cik == cik and row.get("ticker") == ticker:
            return
    raise UnlistedTickerError(
        f"{ticker}: retained SEC ticker mapping does not map {cik} to {ticker}"
    )


def _read_only_sqlite(path: Path) -> sqlite3.Connection:
    try:
        connection = sqlite3.connect(f"file:{path.resolve()}?mode=ro", uri=True)
    except sqlite3.OperationalError as exc:
        raise RetainedInputError(f"cannot open retained SQLite store: {path}") from exc
    connection.row_factory = sqlite3.Row
    return connection


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Import companies from retained evidence without source fetches."
    )
    parser.add_argument("tickers", nargs="*")
    parser.add_argument(
        "--all-dashboard",
        action="store_true",
        help="import every SQLite dashboard-eligible company",
    )
    parser.add_argument("--sqlite", type=Path, default=store.DEFAULT_DB)
    parser.add_argument("--preserve-unavailable", action="store_true",
                        help="retain explicit diagnoses for missing or unsupported inputs, without financial figures")
    args = parser.parse_args(argv)
    if args.all_dashboard and args.tickers:
        parser.error("--all-dashboard cannot be combined with named tickers")
    if not args.all_dashboard and not args.tickers:
        parser.error("provide named tickers or --all-dashboard")

    settings = StorageSettings.from_env()
    sqlite_connection = _read_only_sqlite(args.sqlite)
    engine = create_postgres_engine(settings)
    try:
        importer = CompanyImporter(
            sqlite_connection,
            source_files.open_local(),
            ImmutableObjectStore(create_s3_client(settings), settings.s3_bucket),
            SqlArtifactRepository(engine),
            SharedCompanyRepository(engine),
        )
        if args.all_dashboard:
            summary = importer.import_dashboard(**({"preserve_unavailable": True} if args.preserve_unavailable else {}))
            print(json.dumps(summary.as_dict(), sort_keys=True))
            return 1 if summary.failed else 0

        imported = importer.import_tickers(args.tickers, **({"preserve_unavailable": True} if args.preserve_unavailable else {}))
        for result in imported:
            print(
                json.dumps(
                    {
                        "ticker": result.ticker,
                        "security_identifier": result.security_identifier,
                        "snapshot_id": result.stored.snapshot_id,
                        "payload_sha256": result.stored.payload_sha256,
                        "artifacts": [
                            {
                                "role": retained.role,
                                "content_sha256": retained.artifact.content_sha256,
                            }
                            for retained in result.artifacts
                        ],
                        **({"data_status": result.data_status, "unavailability_reason": result.unavailability_reason}
                           if result.data_status == "UNAVAILABLE" else {}),
                    },
                    sort_keys=True,
                )
            )
    finally:
        sqlite_connection.close()
        engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
