"""Prices move out of the release: one market table holds each member's price and every field computed from it.

Each release member gets one `company_market` row with its current market fields (the live
values where the live price loop had re-priced it, else the published ones). Release rows keep
only price-free fields; `live_market` and the release's market columns are removed.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261207_0027"
down_revision = "20261203_0026"
branch_labels = None
depends_on = None

# screener.publish.company_projection.MARKET_FIELDS at this revision.
_FIELDS = ("price", "price_asof", "price_session", "market_state", "market_timezone", "market_state_asof", "price_source",
           "quote_refresh_warning", "fx", "valuation_fx", "fx_warning", "price_reporting_currency",
           "pe", "ptbv", "dividend_yield", "price_stats",
           "mcap", "mcapUsd", "priceUsd", "netNet", "pncav", "pe3", "dividendYield")
_COLUMNS = ("market_cap", "price", "off_high", "pe", "pe3", "dividend_yield")
_KEYS = "ARRAY[" + ", ".join(f"'{name}'" for name in _FIELDS) + "]::text[]"


def _market(payload: str) -> str:
    return (f"(SELECT coalesce(jsonb_object_agg(key, value), '{{}}'::jsonb) FROM jsonb_each({payload}) "
            f"WHERE key = ANY({_KEYS}))")


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    connection = op.get_bind()
    foreign = connection.scalar(sa.text(
        f"SELECT count(*) FROM live_market, jsonb_object_keys(patch || assumed_patch) AS key WHERE NOT key = ANY({_KEYS})"))
    if foreign:
        raise RuntimeError("live_market patches carry fields outside the market fields; they would be lost")
    op.create_table(
        "company_market",
        sa.Column("release_id", sa.BigInteger(), nullable=False),
        sa.Column("security_id", sa.BigInteger(), nullable=False),
        sa.Column("repriced_at", sa.DateTime(timezone=True)),
        *(sa.Column(name, sa.Double()) for name in _COLUMNS),
        sa.Column("net_net", sa.Boolean(), nullable=False),
        sa.Column("payload", postgresql.JSONB(), nullable=False),
        sa.Column("assumed_payload", postgresql.JSONB()),
        sa.CheckConstraint("jsonb_typeof(payload) = 'object' AND (assumed_payload IS NULL OR jsonb_typeof(assumed_payload) = 'object')",
                           name="ck_company_market_payload"),
        sa.ForeignKeyConstraint(["release_id", "security_id"], ["release_company.release_id", "release_company.security_id"],
                                name="fk_company_market_member", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("release_id", "security_id", name="pk_company_market"),
    )
    for name in ("pe", "pe3"):
        op.create_index(f"ix_company_market_positive_{name}", "company_market", ["release_id", name],
                        postgresql_where=sa.text(f"{name} > 0"))
    live = lambda name: f"CASE WHEN l.security_id IS NULL THEN p.{name} ELSE l.{name} END"
    op.execute(f"""
        INSERT INTO company_market (release_id, security_id, repriced_at, {", ".join(_COLUMNS)}, net_net, payload, assumed_payload)
        SELECT p.release_id, p.security_id, l.priced_at, {", ".join(live(name) for name in _COLUMNS)}, {live("net_net")},
               {_market("p.enriched_payload || coalesce(l.patch, '{}'::jsonb)")},
               CASE WHEN jsonb_typeof(p.assumed_payload) IS DISTINCT FROM 'object' THEN NULL
                    ELSE {_market("p.assumed_payload || coalesce(l.assumed_patch, '{}'::jsonb)")} END
        FROM release_company_projection p
        LEFT JOIN live_market l ON l.release_id = p.release_id AND l.security_id = p.security_id
    """)
    op.execute("DROP VIEW company_projection_live")
    op.drop_table("live_market")
    # Published rows are frozen; this one rewrite removes their market fields, which now live in company_market.
    op.execute("ALTER TABLE release_company_projection DISABLE TRIGGER freeze_release_company_projection")
    op.execute(f"UPDATE release_company_projection SET enriched_payload = enriched_payload - {_KEYS}, "
               f"assumed_payload = CASE WHEN jsonb_typeof(assumed_payload) = 'object' "
               f"THEN assumed_payload - {_KEYS} ELSE assumed_payload END")
    op.execute("ALTER TABLE release_company_projection ENABLE TRIGGER freeze_release_company_projection")
    for name in (*_COLUMNS, "net_net"):
        op.drop_column("release_company_projection", name)
    op.execute("""
        CREATE OR REPLACE FUNCTION validate_display_release_seal() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.published_at IS NOT NULL AND OLD.published_at IS NULL THEN
                IF NEW.projection_revision IS NULL THEN
                    IF EXISTS (SELECT 1 FROM release_company_projection WHERE release_id=NEW.release_id) THEN
                        RAISE EXCEPTION 'canonical release cannot contain display rows' USING ERRCODE='23514';
                    END IF;
                ELSE
                    IF NEW.projection_revision <> 1 OR
                       (SELECT count(*) FROM release_company WHERE release_id=NEW.release_id) = 0 OR
                       EXISTS (SELECT 1 FROM release_company c LEFT JOIN release_company_projection p
                               ON p.release_id=c.release_id AND p.security_id=c.security_id
                               LEFT JOIN company_market m ON m.release_id=c.release_id AND m.security_id=c.security_id
                               WHERE c.release_id=NEW.release_id
                                 AND (p.security_id IS NULL OR m.security_id IS NULL OR p.projection_revision<>NEW.projection_revision)) THEN
                        RAISE EXCEPTION 'display release requires complete supported projection coverage and a market row per member' USING ERRCODE='23514';
                    END IF;
                END IF;
            END IF;
            RETURN NEW;
        END $$
    """)
    op.execute(f"""
        CREATE VIEW company_projection_live AS
        SELECT p.release_id, p.security_id, p.projection_revision,
               p.enriched_payload || m.payload AS enriched_payload,
               p.assumed_payload || m.assumed_payload AS assumed_payload,
               p.assumption_status, p.input_bundle_sha256, p.universe_ordinal, p.ticker, p.name, p.sector,
               p.exchange, p.profile, p.search_hay, p.index_memberships, p.positive_eps_years, p.return_quality,
               {", ".join(f"m.{name}" for name in _COLUMNS)}, m.net_net
        FROM release_company_projection p
        JOIN company_market m ON m.release_id = p.release_id AND m.security_id = p.security_id
    """)


def downgrade():
    raise RuntimeError("prices left the release; live re-priced values cannot be restored into it. Use a forward migration")
