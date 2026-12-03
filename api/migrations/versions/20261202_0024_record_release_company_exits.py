"""Record companies that leave a release, with the reason; earlier releases keep their rows."""
from alembic import op
import sqlalchemy as sa

revision = "20261202_0024"
down_revision = "20261123_0023"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "release_company_exit",
        sa.Column("release_id", sa.BigInteger(), nullable=False),
        sa.Column("security_id", sa.BigInteger(), nullable=False),
        sa.Column("parent_release_id", sa.BigInteger(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=False),
        sa.CheckConstraint("length(trim(reason)) > 0", name="ck_release_company_exit_reason"),
        sa.CheckConstraint("parent_release_id < release_id", name="ck_release_company_exit_parent"),
        sa.ForeignKeyConstraint(["release_id"], ["data_release.release_id"], name="fk_release_exit_release"),
        sa.ForeignKeyConstraint(["parent_release_id", "security_id"], ["release_company.release_id", "release_company.security_id"],
                                name="fk_release_exit_parent_member"),
        sa.PrimaryKeyConstraint("release_id", "security_id", name="pk_release_company_exit"),
    )
    op.execute("CREATE TRIGGER freeze_release_company_exit BEFORE INSERT OR UPDATE OR DELETE ON release_company_exit "
               "FOR EACH ROW EXECUTE FUNCTION freeze_publication_members()")


def downgrade():
    op.execute("DROP TRIGGER freeze_release_company_exit ON release_company_exit")
    op.drop_table("release_company_exit")
