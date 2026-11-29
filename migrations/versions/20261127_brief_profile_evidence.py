"""Store exact chat values for comparison with the private profile."""

import sqlalchemy as sa
from alembic import op

revision = "010_brief_profile_evidence"
down_revision = "009_private_chat_memory"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("brief_facts", sa.Column("profile_value", sa.Text()))


def downgrade() -> None:
    op.drop_column("brief_facts", "profile_value")
