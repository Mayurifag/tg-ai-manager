import sqlalchemy as sa
from alembic import op

revision = "013_rule_labels"
down_revision = "012_remove_inactive_settings"


def upgrade():
    for column in ("chat_name", "topic_name", "missing_since"):
        op.add_column("rules", sa.Column(column, sa.Text()))


def downgrade():
    for column in ("chat_name", "topic_name", "missing_since"):
        op.drop_column("rules", column)
