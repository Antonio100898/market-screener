"""Immutable release display fields; publication owns their insertion and sealing."""
from sqlalchemy import (BigInteger, Boolean, CheckConstraint, Column, DateTime, Double, ForeignKey, MetaData,
                        ForeignKeyConstraint, Index, Integer, JSON, PrimaryKeyConstraint, SmallInteger, Table, Text)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from .postgres import metadata


QUERY_COLLATION = "market_screener_en_us"
# Existing persistence unit fixtures create shared metadata on SQLite.
_ordered_text = Text(collation=QUERY_COLLATION).with_variant(Text(), "sqlite")
release_company_projection = Table(
    "release_company_projection", metadata,
    Column("release_id", BigInteger, nullable=False),
    Column("security_id", BigInteger, nullable=False),
    Column("projection_revision", Integer, nullable=False),
    Column("enriched_payload", JSONB, nullable=False),
    Column("assumed_payload", JSONB),
    Column("assumption_status", Text, nullable=False),
    Column("input_bundle_sha256", Text, ForeignKey("evidence_artifact.content_sha256", name="fk_company_projection_input_bundle"), nullable=False),
    Column("universe_ordinal", BigInteger, nullable=False),
    Column("ticker", _ordered_text, nullable=False),
    Column("name", _ordered_text, nullable=False),
    Column("sector", _ordered_text),
    Column("exchange", Text),
    Column("profile", Text, nullable=False),
    Column("search_hay", Text, nullable=False),
    Column("index_memberships", ARRAY(Text).with_variant(JSON(), "sqlite"), nullable=False),
    Column("positive_eps_years", SmallInteger),
    Column("net_net", Boolean, nullable=False),
    *(Column(name, Double) for name in
      ("market_cap", "price", "off_high", "pe", "pe3", "dividend_yield")),
    Column("return_quality", Double, nullable=False),
    PrimaryKeyConstraint("release_id", "security_id", name="pk_release_company_projection"),
    ForeignKeyConstraint(["release_id", "security_id"], ["release_company.release_id", "release_company.security_id"], name="fk_company_projection_release_company"),
    CheckConstraint("projection_revision > 0", name="ck_company_projection_revision"),
    CheckConstraint("universe_ordinal >= 0", name="ck_company_projection_ordinal"),
    CheckConstraint("positive_eps_years BETWEEN 0 AND 10", name="ck_company_projection_eps"),
    CheckConstraint("return_quality BETWEEN 0 AND 100", name="ck_company_projection_quality"),
    CheckConstraint("assumption_status IN ('APPLIED','UNAVAILABLE')", name="ck_company_projection_assumption"),
    CheckConstraint("assumption_status <> 'APPLIED' OR assumed_payload IS NOT NULL", name="ck_company_projection_assumed_payload"),
    CheckConstraint("jsonb_typeof(enriched_payload) = 'object'", name="ck_company_projection_payload").ddl_if(dialect="postgresql"),
)
Index("uq_company_projection_ticker", release_company_projection.c.release_id,
      release_company_projection.c.ticker.collate("C"), unique=True).ddl_if(dialect="postgresql")
Index("ix_company_projection_ticker", release_company_projection.c.release_id,
      release_company_projection.c.ticker, release_company_projection.c.security_id)
for name in ("pe", "pe3"):
    Index(f"ix_company_projection_positive_{name}", release_company_projection.c.release_id,
          release_company_projection.c[name], release_company_projection.c.ticker,
          release_company_projection.c.security_id,
          postgresql_where=release_company_projection.c[name] > 0)

# Prices every minute (P-22): the active release's market fields re-priced from the newest quote.
MARKET_COLUMNS = ("market_cap", "price", "off_high", "pe", "pe3", "dividend_yield")
live_market = Table(
    "live_market", metadata,
    Column("release_id", BigInteger, nullable=False),
    Column("security_id", BigInteger, nullable=False),
    Column("price_asof", DateTime(timezone=True), nullable=False),
    Column("priced_at", DateTime(timezone=True), nullable=False),
    *(Column(name, Double) for name in MARKET_COLUMNS),
    Column("net_net", Boolean, nullable=False),
    Column("patch", JSONB().with_variant(JSON(), "sqlite"), nullable=False),
    Column("assumed_patch", JSONB().with_variant(JSON(), "sqlite"), nullable=False),
    CheckConstraint("jsonb_typeof(patch) = 'object' AND jsonb_typeof(assumed_patch) = 'object'",
                    name="ck_live_market_patch").ddl_if(dialect="postgresql"),
    ForeignKeyConstraint(["release_id", "security_id"], ["release_company.release_id", "release_company.security_id"],
                         name="fk_live_market_member", ondelete="CASCADE"),
    PrimaryKeyConstraint("release_id", "security_id", name="pk_live_market"),
)
live_market_state = Table(
    "live_market_state", metadata,
    Column("singleton_id", SmallInteger, nullable=False),
    Column("release_id", BigInteger),
    Column("generation", BigInteger, nullable=False),
    Column("updated_at", DateTime(timezone=True)),
    Column("status", Text, nullable=False),
    Column("interval_seconds", Integer, nullable=False),
    Column("priced", Integer, nullable=False),
    Column("excluded", Integer, nullable=False),
    Column("note", Text),
    CheckConstraint("singleton_id = 1", name="ck_live_market_state_singleton"),
    CheckConstraint("generation >= 0 AND interval_seconds > 0 AND priced >= 0 AND excluded >= 0",
                    name="ck_live_market_state_counts"),
    PrimaryKeyConstraint("singleton_id", name="pk_live_market_state"),
)

# A database view (migration 20261203_0025), not a table: release rows with live market fields.
# Its own MetaData, so schema creation never makes it a table.
company_projection_live = Table(
    "company_projection_live", MetaData(),
    *(Column(column.name, column.type) for column in release_company_projection.columns),
)
