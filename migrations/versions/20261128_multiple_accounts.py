from alembic import op


revision = "011_multiple_accounts"
down_revision = "010_brief_profile_evidence"


def upgrade():
    op.create_index("uq_users_telegram_id", "users", ["telegram_id"], unique=True)


def downgrade():
    op.drop_index("uq_users_telegram_id", table_name="users")
