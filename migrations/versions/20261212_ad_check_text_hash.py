import sqlalchemy as sa
from alembic import op

revision = "019_ad_check_text_hash"
down_revision = "018_ad_checks"


def upgrade():
    op.add_column("ad_checks", sa.Column("edited_text_hash", sa.Text))


def downgrade():
    op.drop_column("ad_checks", "edited_text_hash")
