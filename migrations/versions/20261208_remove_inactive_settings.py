import sqlalchemy as sa
from alembic import op

revision = "012_remove_inactive_settings"
down_revision = "011_multiple_accounts"


def upgrade() -> None:
    op.execute(
        """UPDATE rules SET config = '{}'
           WHERE rule_type = 'autoreact' AND (config IS NULL OR config = '')"""
    )
    op.execute(
        """UPDATE rules
           SET config = json_object('emoji',
               CASE WHEN json_type(config, '$.emoji') IS NULL THEN '💩'
                    ELSE config -> '$.emoji' END,
               'target_users',
               CASE WHEN coalesce(json_type(config, '$.target_users'), 'null') = 'null'
                    THEN json('[]') ELSE config -> '$.target_users' END)
           WHERE rule_type = 'autoreact'
             AND CASE WHEN json_valid(config)
                      THEN json_type(config) = 'object' AND NOT EXISTS (
                          SELECT 1 FROM json_each(rules.config)
                          GROUP BY key HAVING count(*) > 1
                      ) ELSE 0 END"""
    )
    for column in ("autoread_self", "ai_provider", "ai_model", "ai_api_key"):
        op.drop_column("users", column)


def downgrade() -> None:
    op.add_column(
        "users",
        sa.Column("autoread_self", sa.Boolean(), server_default="0", nullable=False),
    )
    for column in ("ai_provider", "ai_model", "ai_api_key"):
        op.add_column("users", sa.Column(column, sa.Text()))
