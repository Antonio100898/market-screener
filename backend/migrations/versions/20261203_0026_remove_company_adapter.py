"""Shared company data comes only from SEC and EDINET: the Adidas workbook adapter is removed.

No adapter row was ever stored; the upgrade refuses to run if one exists.
"""
from alembic import op
import sqlalchemy as sa

revision = "20261203_0026"
down_revision = "20261203_0025"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    connection = op.get_bind()
    stored = connection.scalar(sa.text(
        "SELECT (SELECT count(*) FROM issuer WHERE source_system = 'COMPANY_ADAPTER')"
        " + (SELECT count(*) FROM source_item WHERE source_system = 'COMPANY_ADAPTER')"))
    if stored:
        raise RuntimeError("company adapter rows exist; they must be retired before the adapter source is removed")
    op.drop_constraint("ck_issuer_source_system", "issuer", type_="check")
    op.create_check_constraint("ck_issuer_source_system", "issuer", "source_system IN ('SEC', 'EDINET')")
    op.drop_constraint("ck_source_item_source_system", "source_item", type_="check")
    op.create_check_constraint("ck_source_item_source_system", "source_item", "source_system IN ('SEC', 'EDINET')")


def downgrade():
    op.drop_constraint("ck_issuer_source_system", "issuer", type_="check")
    op.create_check_constraint("ck_issuer_source_system", "issuer",
        "source_system IN ('SEC', 'EDINET', 'COMPANY_ADAPTER') "
        "AND (source_system <> 'COMPANY_ADAPTER' OR source_identifier = 'IFRS-ADIDAS-AG')")
    op.drop_constraint("ck_source_item_source_system", "source_item", type_="check")
    op.create_check_constraint("ck_source_item_source_system", "source_item",
        "source_system IN ('SEC', 'EDINET', 'COMPANY_ADAPTER') "
        "AND (source_system <> 'COMPANY_ADAPTER' OR "
        "(issuer_source_identifier IS NOT NULL AND issuer_source_identifier = 'IFRS-ADIDAS-AG'))")
