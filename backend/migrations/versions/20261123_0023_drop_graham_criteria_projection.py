"""Drop the Graham criteria columns from release display projections."""
from alembic import op

revision = "20261123_0023"
down_revision = "20261013_0022"
branch_labels = None
depends_on = None

_TABLE = "release_company_projection"
_COLUMNS = ("enterprising_verdict", "defensive_verdict", "enterprising_gap",
            "criteria_passed", "unjudged", "inapplicable")


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.drop_constraint("ck_company_projection_criteria", _TABLE, type_="check")
    for name in _COLUMNS:
        op.drop_column(_TABLE, name)


def downgrade():
    raise RuntimeError("Graham criteria were removed from the product; use a forward migration")
