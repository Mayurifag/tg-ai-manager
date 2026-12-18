from alembic import op

revision = "021_stable_rule_ids"
down_revision = "020_ad_check_retention"


def _rebuild_rules(*, autoincrement: bool) -> None:
    if (
        not op.get_context().as_sql
        and not op.get_bind().connection.driver_connection.in_transaction
    ):
        op.execute("BEGIN IMMEDIATE")
    allocation = "AUTOINCREMENT" if autoincrement else ""
    op.execute(f"""
        CREATE TABLE rules_next (
            id INTEGER NOT NULL PRIMARY KEY {allocation},
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            rule_type TEXT NOT NULL,
            chat_id INTEGER NOT NULL,
            topic_id INTEGER,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            config TEXT DEFAULT '{{}}',
            chat_name TEXT,
            topic_name TEXT,
            missing_since TEXT
        )
    """)
    columns = (
        "id, user_id, rule_type, chat_id, topic_id, created_at, updated_at, "
        "config, chat_name, topic_name, missing_since"
    )
    op.execute(f"INSERT INTO rules_next ({columns}) SELECT {columns} FROM rules")
    op.drop_table("rules")
    op.rename_table("rules_next", "rules")
    op.create_index("idx_rules_user_chat", "rules", ["user_id", "chat_id"])
    op.create_index("idx_rules_chat_topic", "rules", ["chat_id", "topic_id"])
    op.execute("""
        CREATE UNIQUE INDEX idx_rules_unique_scope
        ON rules (user_id, rule_type, chat_id, COALESCE(topic_id, -1))
    """)


def upgrade() -> None:
    _rebuild_rules(autoincrement=True)


def downgrade() -> None:
    _rebuild_rules(autoincrement=False)
