import json
import os
from pathlib import Path
from uuid import uuid4

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url

from screener.engine import store
from screener.api import app as api
from screener.api.routes import routes
from screener.storage.artifacts import SqlArtifactRepository
from screener.ingest.company_import import CompanyImporter, _read_only_sqlite
from screener.storage.object_store import ImmutableObjectStore, create_s3_client
from screener.db.postgres import create_postgres_engine
from screener.ingest.shared_companies import SharedCompanyRepository
from screener.storage.storage_config import StorageSettings


pytestmark = pytest.mark.skipif(
    os.getenv("RUN_STORAGE_INTEGRATION") != "1",
    reason="set RUN_STORAGE_INTEGRATION=1 with local PostgreSQL and S3 running",
)


_EXPORT_ENRICHED_FIELDS = {
    "annual_ratios",
    "asset_quality",
    "context_notes",
    # sync.ship_row compacts owner_earnings for the payload; the snapshot keeps it whole.
    "owner_earnings",
}


def test_real_three_company_import_is_read_through_fastapi(monkeypatch):
    base_settings = StorageSettings.from_env()
    database_name = f"ms_company_api_{uuid4().hex}"
    admin_engine = create_postgres_engine(base_settings).execution_options(
        isolation_level="AUTOCOMMIT"
    )
    database_url = make_url(base_settings.database_url).set(database=database_name)
    with admin_engine.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{database_name}"'))

    import_engine = None
    api_repository = None
    sqlite_connection = None
    try:
        monkeypatch.setenv(
            "SCREENER_DATABASE_URL",
            database_url.render_as_string(hide_password=False),
        )
        command.upgrade(Config("alembic.ini"), "head")
        settings = StorageSettings.from_env()
        import_engine = create_engine(database_url)
        sqlite_connection = _read_only_sqlite(store.DEFAULT_DB)
        importer = CompanyImporter(
            sqlite_connection,
            store.DEFAULT_DB.parent,
            ImmutableObjectStore(
                create_s3_client(settings),
                settings.s3_bucket,
            ),
            SqlArtifactRepository(import_engine),
            SharedCompanyRepository(import_engine),
        )
        imported = importer.import_tickers(["ABT", "NTES", "6752.T"])

        sqlite_payloads = {
            row["ticker"]: json.loads(row["data"])
            for row in sqlite_connection.execute(
                """SELECT c.ticker, s.data
                   FROM company c JOIN snapshot s USING (cik)
                   WHERE c.ticker IN ('ABT', 'NTES', '6752.T')"""
            )
        }
        dashboard_rows = _dashboard_rows(sqlite_payloads)
        routes._shared_company_repository.cache_clear()
        client = TestClient(api.app)
        responses = {}

        for ticker in ("ABT", "NTES", "6752.T"):
            response = client.get(f"/companies/{ticker.lower()}")
            assert response.status_code == 200, response.text
            body = response.json()
            responses[ticker] = body
            assert body["canonical_payload"] == sqlite_payloads[ticker]
            _assert_dashboard_canonical_fields(
                body["canonical_payload"],
                dashboard_rows.get(ticker),
            )

        by_ticker = {item.ticker: item for item in imported}
        for ticker, body in responses.items():
            assert body["revision"]["snapshot_id"] == (
                by_ticker[ticker].stored.snapshot_id
            )
            assert body["revision"]["payload_sha256"] == (
                by_ticker[ticker].stored.payload_sha256
            )

        ntes = responses["NTES"]
        assert ntes["security"]["source_accession"] == (
            "0001104659-26-043468"
        )
        assert ntes["security"]["receipt_ratio"] == "5"
        # The retained cache is refreshed over time; the API must name exactly the bytes the import retained.
        retained = {
            ticker: {item.role: item.artifact.content_sha256 for item in by_ticker[ticker].artifacts}
            for ticker in responses
        }
        assert {
            item["role"]: item["content_sha256"] for item in ntes["artifacts"]
        } == retained["NTES"]
        assert set(retained["NTES"]) == {
            "official_api_facts", "dimensioned_facts", "structured_cover_identity",
        }

        panasonic = responses["6752.T"]
        assert panasonic["security"]["quote_currency"] == "JPY"
        assert panasonic["security"]["security_basis"] == (
            "PRIMARY_ORDINARY_SHARE"
        )
        assert panasonic["security"]["receipt_ratio"] is None
        assert {
            item["role"]: item["content_sha256"]
            for item in panasonic["artifacts"]
        }["raw_filing"] == retained["6752.T"]["raw_filing"]

        api_repository = routes._shared_company_repository()
        print(
            json.dumps(
                {
                    ticker: {
                        "status": 200,
                        "revision": body["revision"],
                        "issuer": body["issuer"],
                        "security": body["security"],
                        "artifacts": body["artifacts"],
                        "sqlite_payload_equal": True,
                        "dashboard_canonical_fields_equal": (
                            ticker in dashboard_rows
                        ),
                    }
                    for ticker, body in responses.items()
                },
                sort_keys=True,
            )
        )
    finally:
        if sqlite_connection is not None:
            sqlite_connection.close()
        if api_repository is not None:
            api_repository.engine.dispose()
        routes._shared_company_repository.cache_clear()
        if import_engine is not None:
            import_engine.dispose()
        with admin_engine.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{database_name}" WITH (FORCE)'))
        admin_engine.dispose()


def _dashboard_rows(sqlite_payloads):
    path = routes.STATIC / "dashboard.json"
    if not path.exists():
        return {}
    with path.open(encoding="utf-8") as handle:
        return {
            row["ticker"]: row
            for row in json.load(handle)["rows"]
            if row.get("ticker") in sqlite_payloads
        }


def _assert_dashboard_canonical_fields(canonical_payload, dashboard_row):
    if dashboard_row is None:
        return
    fields = (
        canonical_payload.keys()
        & dashboard_row.keys()
        - _EXPORT_ENRICHED_FIELDS
    )
    assert fields
    assert {field: canonical_payload[field] for field in fields} == {
        field: dashboard_row[field] for field in fields
    }
