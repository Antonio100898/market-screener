"""Prices every minute (P-22): live market figures laid over the active release's rows.

The release stays immutable. `live_market` holds, per release member, the market fields
re-priced from the newest quote; `company_projection_live` reads release rows with them.
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "20261203_0025"
down_revision = "20261202_0024"
branch_labels = None
depends_on = None

_MARKET = ("market_cap", "price", "off_high", "pe", "pe3", "dividend_yield", "net_net")


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "live_market",
        sa.Column("release_id", sa.BigInteger(), nullable=False),
        sa.Column("security_id", sa.BigInteger(), nullable=False),
        sa.Column("price_asof", sa.DateTime(timezone=True), nullable=False),
        sa.Column("priced_at", sa.DateTime(timezone=True), nullable=False),
        *(sa.Column(name, sa.Double()) for name in _MARKET[:-1]),
        sa.Column("net_net", sa.Boolean(), nullable=False),
        sa.Column("patch", postgresql.JSONB(), nullable=False),
        sa.Column("assumed_patch", postgresql.JSONB(), nullable=False),
        sa.CheckConstraint("jsonb_typeof(patch) = 'object' AND jsonb_typeof(assumed_patch) = 'object'",
                           name="ck_live_market_patch"),
        sa.ForeignKeyConstraint(["release_id", "security_id"], ["release_company.release_id", "release_company.security_id"],
                                name="fk_live_market_member", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("release_id", "security_id", name="pk_live_market"),
    )
    op.create_table(
        "live_market_state",
        sa.Column("singleton_id", sa.SmallInteger(), nullable=False),
        sa.Column("release_id", sa.BigInteger()),
        sa.Column("generation", sa.BigInteger(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True)),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("interval_seconds", sa.Integer(), nullable=False),
        sa.Column("priced", sa.Integer(), nullable=False),
        sa.Column("excluded", sa.Integer(), nullable=False),
        sa.Column("note", sa.Text()),
        sa.CheckConstraint("singleton_id = 1", name="ck_live_market_state_singleton"),
        sa.CheckConstraint("generation >= 0 AND interval_seconds > 0 AND priced >= 0 AND excluded >= 0",
                           name="ck_live_market_state_counts"),
        sa.PrimaryKeyConstraint("singleton_id", name="pk_live_market_state"),
    )
    op.execute("INSERT INTO live_market_state (singleton_id, generation, status, interval_seconds, priced, excluded) "
               "VALUES (1, 0, 'NOT_STARTED', 60, 0, 0)")
    live = lambda name: f"CASE WHEN l.security_id IS NULL THEN p.{name} ELSE l.{name} END AS {name}"
    op.execute(f"""
        CREATE VIEW company_projection_live AS
        SELECT p.release_id, p.security_id, p.projection_revision,
               CASE WHEN l.security_id IS NULL THEN p.enriched_payload ELSE p.enriched_payload || l.patch END
                   AS enriched_payload,
               CASE WHEN l.security_id IS NULL OR p.assumed_payload IS NULL THEN p.assumed_payload
                    ELSE p.assumed_payload || l.assumed_patch END AS assumed_payload,
               p.assumption_status, p.input_bundle_sha256, p.universe_ordinal, p.ticker, p.name, p.sector,
               p.exchange, p.profile, p.search_hay, p.index_memberships, p.positive_eps_years,
               {", ".join(live(name) for name in _MARKET)},
               p.return_quality
        FROM release_company_projection p
        LEFT JOIN live_market l ON l.release_id = p.release_id AND l.security_id = p.security_id
    """)


def downgrade():
    op.execute("DROP VIEW company_projection_live")
    op.drop_table("live_market_state")
    op.drop_table("live_market")
