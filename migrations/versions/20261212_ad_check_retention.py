import sqlalchemy as sa
from alembic import op

revision = "020_ad_check_retention"
down_revision = "019_ad_check_text_hash"


def upgrade():
    op.add_column(
        "ad_checks",
        sa.Column("checked_at", sa.Integer, nullable=False, server_default="0"),
    )
    op.execute("UPDATE ad_checks SET checked_at = unixepoch()")
    op.create_index("ix_ad_checks_age", "ad_checks", ["user_id", "checked_at"])


def downgrade():
    op.drop_index("ix_ad_checks_age", table_name="ad_checks")
    op.drop_column("ad_checks", "checked_at")
