"""Export against real PostgreSQL releases, read back with DuckDB."""
import hashlib
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import duckdb
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, text, update
from sqlalchemy.engine import make_url

from screener.agent_data import export
from screener.sources.fx_rates import StoredRates
from screener.db import company_query_schema
from screener.db.company_query_schema import release_company_projection as projection
from screener.db.postgres import active_data_release, data_release, evidence_artifact, release_company
from screener.ingest.shared_companies import SharedCompanyRepository
from screener.scheduler.durable_jobs import DurableJobRepository
from screener.storage.storage_config import StorageSettings
from test_export import payload

pytestmark = pytest.mark.skipif(os.getenv("RUN_STORAGE_INTEGRATION") != "1", reason="requires real local PostgreSQL")
NOW = datetime(2026, 12, 7, 10, tzinfo=timezone.utc)


@pytest.fixture
def database(monkeypatch):
    """A fresh migrated database of its own, dropped afterwards."""
    settings = StorageSettings.from_env()
    name = f"ms_agent_export_{uuid4().hex}"
    admin = create_engine(settings.database_url, isolation_level="AUTOCOMMIT")
    url = make_url(settings.database_url).set(database=name)
    with admin.connect() as connection:
        connection.execute(text(f'CREATE DATABASE "{name}"'))
    engine = create_engine(url)
    try:
        monkeypatch.setenv("SCREENER_DATABASE_URL", url.render_as_string(hide_password=False))
        command.upgrade(Config(str(Path(__file__).parents[3] / "alembic.ini")), "head")
        yield engine
    finally:
        engine.dispose()
        with admin.connect() as connection:
            connection.execute(text(f'DROP DATABASE "{name}" WITH (FORCE)'))
        admin.dispose()


class Releases:
    """Stores engine rows as snapshots and publishes releases of them, the way publication leaves them."""

    def __init__(self, engine):
        self.engine = engine
        self.companies = SharedCompanyRepository(engine)
        self.job = DurableJobRepository(engine).enqueue_scheduled(
            schedule_key="agent-export", scheduled_for=NOW, kind="agent-export", parameters={}, due_at=NOW).job_id
        self.digest = hashlib.sha256(b"agent export input bundle").hexdigest()
        with engine.begin() as connection:
            connection.execute(evidence_artifact.insert().values(content_sha256=self.digest, object_key=f"fixture/{self.digest}",
                                                                 byte_size=1, media_type="application/json", verified_at=NOW))
        self.published, self.active = 0, None

    def snapshot(self, source, filer, ticker, row):
        return self.companies.store_and_select(
            issuer_source=source, issuer_identifier=filer, security_identifier=f"{source.lower()}:{filer}:primary",
            ticker=ticker, security_title="Common Stock", source_accession="fixture", security_basis="PRIMARY_COMMON_SHARE",
            engine_revision=203, canonical_payload=row)

    def publish(self, members, *, publish=True):
        """members: [(stored snapshot, identity dict)]; returns the release id."""
        with self.engine.begin() as connection:
            release = connection.scalar(data_release.insert().values(
                request_key=uuid4().hex, parent_release_id=self.active, publishing_job_id=self.job, projection_revision=1,
                input_bundle_sha256=self.digest).returning(data_release.c.release_id))
            for ordinal, (stored, ident) in enumerate(members):
                connection.execute(release_company.insert().values(release_id=release, security_id=stored.security_id,
                                                                   snapshot_id=stored.snapshot_id))
                values = dict(release_id=release, security_id=stored.security_id, projection_revision=1,
                              enriched_payload={"industry": ident.get("industry"), "incorporation": ident.get("incorporation"),
                                                "price": 999.0},
                              assumption_status="UNAVAILABLE", input_bundle_sha256=self.digest, universe_ordinal=ordinal,
                              ticker=ident["ticker"], name=ident["name"], sector=ident.get("sector"),
                              exchange=ident.get("exchange"), profile="OPERATING", search_hay=ident["ticker"].lower(),
                              index_memberships=[], return_quality=ident.get("return_quality", 0.0))
                if "net_net" in projection.c:
                    values["net_net"] = False
                connection.execute(projection.insert().values(**values))
                market = getattr(company_query_schema, "company_market", None)
                if market is not None:  # publication seals a release only with a market row per member
                    connection.execute(market.insert().values(release_id=release, security_id=stored.security_id,
                                                              price=999.0, net_net=False, payload={"price": 999.0}))
            if publish:
                self.published += 1
                connection.execute(update(data_release).where(data_release.c.release_id == release)
                                   .values(published_at=NOW + timedelta(hours=self.published)))
                connection.execute(update(active_data_release).where(active_data_release.c.singleton_id == 1)
                                   .values(release_id=release))
                self.active = release
        return release


def test_export_writes_a_release_the_agent_can_query(database, tmp_path):
    releases = Releases(database)
    us = {"ticker": "AAA", "name": "Alpha Inc.", "sector": "Technology", "exchange": "Nasdaq",
          "industry": "Services-Prepackaged Software", "incorporation": "DE|DE", "return_quality": 71.0}
    jp = {"ticker": "7203.T", "name": "Toyota", "sector": "Transportation Equipment", "exchange": "TSE",
          "industry": "Transportation Equipment", "incorporation": "M0|Japan", "return_quality": 58.0}
    us_first = releases.snapshot("SEC", "0000000001", "AAA", payload(100.0, "A-2025"))
    jp_only = releases.snapshot("EDINET", "E02144", "7203.T", payload(currency="JPY"))
    us_restated = releases.snapshot("SEC", "0000000001", "AAA", payload(90.0, "A-2026"))
    first = releases.publish([(us_first, us), (jp_only, jp)])
    unpublished = releases.publish([(us_restated, us), (jp_only, jp)], publish=False)
    second = releases.publish([(us_restated, us), (jp_only, jp)])

    with pytest.raises(ValueError, match="not published"):
        export.export(database, tmp_path, unpublished)
    rates = export.UsdRates(StoredRates({"JPY": ("frb-h10:RXI_N.B.JA", {date(2024, 12, 27): Decimal(160)})}))
    path = export.export(database, tmp_path, usd_rate=rates)            # the active release by default
    assert path == tmp_path / f"release={second}"
    assert sorted(p.name for p in tmp_path.iterdir()) == [f"release={second}"]   # nothing half-written left
    assert sorted(p.name for p in path.iterdir()) == ["annual.parquet", "companies.parquet", "figures.parquet",
                                                     "guide.md", "sources.parquet"]
    assert export.export(database, tmp_path, second) == path              # a written release is left as it is
    export.export(database, tmp_path, first, usd_rate=rates)

    con = duckdb.connect()
    q = lambda sql: con.execute(sql.replace("R/", f"{path}/")).fetchall()
    assert q("SELECT ticker, source, filer_id, country, currency, total_assets, return_quality FROM 'R/companies.parquet' "
             "ORDER BY ticker") == [("7203.T", "edinet", "E02144", "Japan", "JPY", 500.0, 58.0),
                                    ("AAA", "sec", "0000000001", "United States", "USD", 500.0, 71.0)]
    for table in ("companies", "annual", "sources", "figures"):    # exactly the documented columns, no prices
        assert [row[0] for row in q(f"DESCRIBE SELECT * FROM read_parquet('R/{table}.parquet', hive_partitioning = false)")] == [c[0] for c in export.COLUMNS[table]]
    net_income = q("SELECT c.ticker, value, accession, value_usd FROM 'R/annual.parquet' a "
                 "JOIN 'R/companies.parquet' c USING (company_id) WHERE figure = 'net_income' AND fiscal_year = 2024 "
                 "ORDER BY c.ticker")
    assert net_income == [("7203.T", 100.0, "A-2025", pytest.approx(0.625)),
                        ("AAA", 90.0, "A-2026", 90.0)]
    figures = [row[0] for row in q("SELECT figure FROM 'R/annual.parquet'")]
    assert figures == sorted(figures)                                       # sorted by figure first
    assert {row[0] for row in q("SELECT DISTINCT figure FROM 'R/annual.parquet'")} <= {
        row[0] for row in q("SELECT name FROM 'R/figures.parquet'")}
    assert q("SELECT count(*) FROM 'R/annual.parquet' WHERE value IS NULL OR value = 0") == [(0,)]
    assert q("SELECT tag, accession FROM 'R/sources.parquet' s JOIN 'R/companies.parquet' c USING (company_id) "
             "WHERE ticker = 'AAA' AND figure = 'net_income' AND fiscal_year = 2024") == [("us-gaap:NetIncomeLoss", "A-2026")]
    assert all(row[0] == "zstd".upper() for row in q("SELECT DISTINCT compression FROM parquet_metadata('R/annual.parquet')"))
    guide = (path / "guide.md").read_text()
    assert guide.startswith("# Market Screener data\n") and "parquet" not in guide and "- nopat_roic [%" in guide
