"""Store manual profiles by verified Telegram account and peer."""

import sqlalchemy as sa
from alembic import op

revision = "008_private_chat_profile"
down_revision = "007_saved_telegram_identity"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "brief_profiles",
        sa.Column("account_id", sa.BigInteger(), primary_key=True),
        sa.Column("peer_id", sa.BigInteger(), primary_key=True),
        sa.Column("profile", sa.Text(), nullable=False),
        sa.Column("age_entered", sa.Text()),
    )


def downgrade() -> None:
    op.drop_table("brief_profiles")
