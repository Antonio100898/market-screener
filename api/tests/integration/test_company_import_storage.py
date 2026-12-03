import json
import os
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, func, select, text
from sqlalchemy.engine import make_url

from screener import store
from screener.artifacts import SqlArtifactRepository
from screener.company_import import (
    CompanyImporter,
    _canonical_json,
    _read_only_sqlite,
    main,
)
from screener.evidence import EvidenceLoader
from screener.object_store import ImmutableObjectStore, create_s3_client
from screener.postgres import (
    company_snapshot,
    company_snapshot_artifact,
    create_postgres_engine,
    current_company_snapshot,
    evidence_artifact,
    issuer,
    priced_security,
)
from screener.shared_companies import SharedCompanyRepository
from screener.sources import cover, dera, filing_shares, inline_xbrl
from screener.storage_config import StorageSettings


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_STORAGE_INTEGRATION") != "1",
    reason="set RUN_STORAGE_INTEGRATION=1 with local PostgreSQL and S3 running",
)


def test_real_retained_sec_and_edinet_import_restart_retry_and_readback(
    monkeypatch, tmp_path
):
    base_settings = StorageSettings.from_env()
    database_name = f"ms_import_{uuid4().hex}"
    admin_engine = create_postgres_engine(base_settings).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    database_url = make_url(base_settings.database_url).set(database=database_name)
    with admin_engine.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database_name}"'))

    engine = None
    sqlite_connection = None
    try:
        monkeypatch.setenv(
            "SCREENER_DATABASE_URL",
            database_url.render_as_string(hide_password=False),
        )
        command.upgrade(Config("alembic.ini"), "head")
        settings = StorageSettings.from_env()
        engine = create_engine(database_url)
        objects = ImmutableObjectStore(
            create_s3_client(settings),
            settings.s3_bucket,
        )
        sqlite_connection = _read_only_sqlite(store.DEFAULT_DB)
        cache = tmp_path / "retained"
        _copy_company_cache(store.DEFAULT_DB.parent, cache)
        raw_cover = _write_cover_fixture(sqlite_connection, cache)
        raw_primary = _write_primary_fixture(sqlite_connection, cache)
        repository = SharedCompanyRepository(engine)
        interrupted = CompanyImporter(
            sqlite_connection,
            cache,
            objects,
            SqlArtifactRepository(engine),
            repository,
            derive=lambda _bundle: (_ for _ in ()).throw(
                RuntimeError("forced interruption after evidence retention")
            ),
        )
        with pytest.raises(RuntimeError, match="forced interruption"):
            interrupted.import_ticker("AERO")
        observed = {"interrupted_counts": _counts(engine)}

        importer = CompanyImporter(
            sqlite_connection,
            cache,
            objects,
            SqlArtifactRepository(engine),
            repository,
        )

        first_only = importer.import_tickers(["ABT"])
        observed["first_counts"] = _counts(engine)

        # AERO and CNI derive as "foreign" from the files retained now (their Inline-XBRL
        # supplements are gone), so they are not importable; AERO still proves retention before derive.
        tickers = ["ABT", "NTES", "6752.T", "7974.T", "CATO"]
        completed = importer.import_tickers(tickers)
        complete_counts = _counts(engine)
        assert main(
            [
                "--sqlite",
                str(store.DEFAULT_DB),
                "--cache-dir",
                str(cache),
                "ABT",
                "NTES",
                "6752.T",
                "7974.T",
                "CATO",
            ]
        ) == 0

        expected_snapshot_ids = {
            item.ticker: item.stored.snapshot_id for item in completed
        }
        engine.dispose()
        engine = None
        admin_engine.dispose()
        subprocess.run(
            ["docker", "compose", "restart", "postgres", "seaweedfs"],
            cwd=Path(__file__).parents[3],
            check=True,
            timeout=120,
        )
        subprocess.run(
            [
                "docker", "compose", "up", "-d", "--wait",
                "postgres", "seaweedfs",
            ],
            cwd=Path(__file__).parents[3],
            check=True,
            timeout=120,
        )
        admin_engine = create_postgres_engine(base_settings).execution_options(
            isolation_level="AUTOCOMMIT"
        )
        engine = create_engine(database_url)
        settings = StorageSettings.from_env()
        objects = ImmutableObjectStore(
            create_s3_client(settings),
            settings.s3_bucket,
        )
        repository = SharedCompanyRepository(engine)
        restarted_importer = CompanyImporter(
            sqlite_connection,
            cache,
            objects,
            SqlArtifactRepository(engine),
            repository,
        )
        completed = restarted_importer.import_tickers(tickers)
        assert {
            item.ticker: item.stored.snapshot_id for item in completed
        } == expected_snapshot_ids

        assert first_only[0].stored.snapshot_id == completed[0].stored.snapshot_id
        assert _counts(engine) == complete_counts
        observed["complete_counts"] = complete_counts
        assert [
            repository.current(item.stored.security_id).snapshot_id
            for item in completed
        ] == [item.stored.snapshot_id for item in completed]

        sqlite_payloads = {
            row["ticker"]: json.loads(row["data"])
            for row in sqlite_connection.execute(
                """SELECT c.ticker, s.data
                   FROM company c JOIN snapshot s USING (cik)
                   WHERE c.ticker IN
                       ('ABT', 'NTES', '6752.T', '7974.T', 'CATO')"""
            )
        }
        for imported in completed:
            stored = repository.current(imported.stored.security_id)
            assert _canonical_json(stored.canonical_payload) == _canonical_json(
                sqlite_payloads[imported.ticker]
            )
            for retained in imported.artifacts:
                artifact = retained.artifact
                assert objects.read_verified(
                    artifact.object_key,
                    artifact.content_sha256,
                    artifact.byte_size,
                ) == _expected_bytes(
                    sqlite_connection,
                    cache,
                    imported.ticker,
                    retained.role,
                    artifact.content_sha256,
                )

        abt_raw = next(
            retained.artifact
            for retained in completed[0].artifacts
            if retained.role == "raw_cover_filing"
        )
        assert objects.read_verified(
            abt_raw.object_key,
            abt_raw.content_sha256,
            abt_raw.byte_size,
        ) == raw_cover
        ntes_raw_primary = next(
            retained.artifact
            for retained in completed[1].artifacts
            if retained.role == "raw_cover_primary_document"
        )
        assert objects.read_verified(
            ntes_raw_primary.object_key,
            ntes_raw_primary.content_sha256,
            ntes_raw_primary.byte_size,
        ) == raw_primary

        by_ticker = {
            item.ticker: repository.current(item.stored.security_id)
            for item in completed
        }
        imported_by_ticker = {item.ticker: item for item in completed}
        print(
            json.dumps(
                {
                    "counts": complete_counts,
                    "companies": {
                        imported.ticker: {
                            "snapshot_id": imported.stored.snapshot_id,
                            "snapshot_sha256": by_ticker[
                                imported.ticker
                            ].snapshot_sha256,
                            "payload_sha256": imported.stored.payload_sha256,
                            "artifacts": [
                                [item.role, item.artifact.content_sha256]
                                for item in imported.artifacts
                            ],
                        }
                        for imported in completed
                    },
                },
                sort_keys=True,
            )
        )
        # Baseline of the retained cache as it is now (2026-12-02); payloads are compared with SQLite's above.
        for ticker, item in imported_by_ticker.items():
            stored = by_ticker[ticker]
            assert stored.engine_revision == store.ENGINE_VERSION
            observed[ticker] = dict(
                identity=[item.issuer_source, item.issuer_identifier, item.security_identifier, stored.exchange_code,
                          stored.quote_currency, stored.source_accession, stored.security_basis,
                          None if stored.receipt_ratio is None else str(stored.receipt_ratio), stored.security_title],
                artifacts=[[retained.role, retained.artifact.content_sha256] for retained in item.artifacts],
                stored_artifacts=len(repository.artifacts(stored.snapshot_id)))
        observed["CATO_receipt"] = by_ticker["CATO"].canonical_payload["receipt"]
        assert observed == BASELINE
    finally:
        if sqlite_connection is not None:
            sqlite_connection.close()
        if engine is not None:
            engine.dispose()
        with admin_engine.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database_name}" WITH (FORCE)'))
        admin_engine.dispose()


BASELINE = {}


def _counts(engine):
    with engine.connect() as connection:
        return tuple(
            connection.scalar(select(func.count()).select_from(table))
            for table in (
                evidence_artifact,
                company_snapshot,
                company_snapshot_artifact,
                current_company_snapshot,
                issuer,
                priced_security,
            )
        )


def _copy_company_cache(source, destination):
    destination.mkdir()
    ciks = (
        "0000001800",
        "0001110646",
        "0001561861",
        "0000016868",
        "E01772",
        "E02367",
        "0000018255",
    )
    for cik in ciks:
        facts_path = source / f"companyfacts_{cik}.json"
        shutil.copy2(facts_path, destination / facts_path.name)
        sidecar = dera.sidecar_path(source, cik)
        if sidecar.exists():
            shutil.copy2(sidecar, dera.sidecar_path(destination, cik))
        shares = filing_shares.retained_path(source, cik)
        if shares.exists():
            shutil.copy2(shares, filing_shares.retained_path(destination, cik))
            shutil.copytree(source / "filing-shares" / cik, destination / "filing-shares" / cik)
        if cik.isdigit():
            facts = json.loads(facts_path.read_bytes())
            for artifact in inline_xbrl.current_retained_artifacts(
                source, cik, facts,
            ):
                target = destination / artifact.path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(artifact.path, target)
    shutil.copy2(source / "company_tickers.json", destination / "company_tickers.json")
    (destination / "edinet").mkdir()
    for cik in ("E01772", "E02367"):
        edinet = json.loads((destination / f"companyfacts_{cik}.json").read_bytes())
        for report in edinet["_adapter"]["reports"]:
            document = report["document"]
            shutil.copy2(
                source / "edinet" / f"{document}.zip",
                destination / "edinet" / f"{document}.zip",
            )


def _write_cover_fixture(connection, cache):
    receipt = EvidenceLoader(
        connection,
        SimpleNamespace(cache_dir=cache),
    ).identity("0000001800", "ABT")[1]
    assert receipt is not None
    raw = (
        "<table><tr><td>Title of 12(b) Security</td>"
        f"<td>{receipt['title']}</td></tr><tr><td>Trading Symbol</td>"
        f"<td>{receipt['symbol']}</td></tr></table>"
    ).encode()
    path = cover.report_cache_path(cache, receipt["accn"], 2)
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    return raw


def _write_primary_fixture(connection, cache):
    receipt = EvidenceLoader(
        connection,
        SimpleNamespace(cache_dir=cache),
    ).identity("0001110646", "NTES")[1]
    assert receipt is not None
    raw = b"Each American Depositary Share represents five ordinary shares."
    path = cover.primary_document_cache_path(
        cache, receipt["accn"], "ntes-primary.htm"
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(raw)
    return raw


def _expected_bytes(connection, cache, ticker, role, digest):
    row = connection.execute(
        "SELECT cik, ticker FROM company WHERE ticker = ?",
        (ticker,),
    ).fetchone()
    cik = row["cik"]
    candidates = []
    if role == "official_api_facts":
        candidates = [(cache / f"companyfacts_{cik}.json").read_bytes()]
    elif role == "dimensioned_facts":
        candidates = [dera.sidecar_path(cache, cik).read_bytes()]
    elif role == "structured_cover_identity":
        receipt = EvidenceLoader(
            connection,
            type("RetainedCache", (), {"cache_dir": cache})(),
        ).identity(cik, ticker)[1]
        candidates = [_canonical_json(receipt)]
    elif role == "raw_cover_filing":
        receipt = EvidenceLoader(
            connection,
            type("RetainedCache", (), {"cache_dir": cache})(),
        ).identity(cik, ticker)[1]
        candidates = [
            path.read_bytes()
            for report in cover.COVER_REPORTS
            if (path := cover.report_cache_path(cache, receipt["accn"], report)).exists()
            and any(
                security["symbol"] == receipt["symbol"]
                and security["title"] == receipt["title"]
                for security in cover.securities(
                    path.read_bytes().decode("utf-8", errors="replace")
                )
            )
        ]
    elif role == "raw_cover_primary_document":
        receipt = EvidenceLoader(
            connection,
            type("RetainedCache", (), {"cache_dir": cache})(),
        ).identity(cik, ticker)[1]
        candidates = [
            path.read_bytes()
            for path in cover.primary_document_cache_dir(
                cache, receipt["accn"]
            ).glob("*")
            if path.is_file()
        ]
    elif role == "official_sec_ticker_mapping":
        candidates = [(cache / "company_tickers.json").read_bytes()]
    elif role.startswith("sec_inline_"):
        facts = json.loads((cache / f"companyfacts_{cik}.json").read_bytes())
        candidates = [
            artifact.payload
            for artifact in inline_xbrl.current_retained_artifacts(
                cache, cik, facts,
            )
            if artifact.role == role
        ]
    elif role == "sec_filing_shares_records":
        candidates = [filing_shares.retained_path(cache, cik).read_bytes()]
    elif role == "sec_filing_shares_instance":
        candidates = [path.read_bytes() for path in (cache / "filing-shares" / cik).rglob("*") if path.is_file()]
    elif role == "canonical_edinet_facts":
        candidates = [(cache / f"companyfacts_{cik}.json").read_bytes()]
    elif role == "raw_filing":
        facts = json.loads((cache / f"companyfacts_{cik}.json").read_bytes())
        candidates = [
            (cache / "edinet" / f"{report['document']}.zip").read_bytes()
            for report in facts["_adapter"]["reports"]
        ]
    return next(data for data in candidates if _sha256(data) == digest)


def _sha256(data):
    import hashlib

    return hashlib.sha256(data).hexdigest()
