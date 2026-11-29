"""Persist private chat scan checkpoints, facts and captured evidence."""

from alembic import op

revision = "009_private_chat_memory"
down_revision = "008_private_chat_profile"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("""
        CREATE TABLE brief_scans (
            account_id INTEGER NOT NULL, peer_id INTEGER NOT NULL,
            cursor INTEGER NOT NULL DEFAULT 0, through_id INTEGER,
            processed INTEGER NOT NULL DEFAULT 0, last_success TEXT,
            failure TEXT, retry_at INTEGER,
            PRIMARY KEY (account_id, peer_id)
        )
    """)
    op.execute("""
        CREATE TABLE brief_facts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            account_id INTEGER NOT NULL, peer_id INTEGER NOT NULL,
            slot TEXT NOT NULL, value_key TEXT NOT NULL, section TEXT NOT NULL,
            subject TEXT NOT NULL, speaker TEXT NOT NULL, kind TEXT NOT NULL,
            owner TEXT, text TEXT, source_last INTEGER NOT NULL, expires_on TEXT,
            pinned INTEGER NOT NULL DEFAULT 0, correction TEXT, superseded_by INTEGER
        )
    """)
    op.execute(
        "CREATE INDEX ix_brief_fact_scope ON brief_facts (account_id, peer_id, id)"
    )
    op.execute("""
        CREATE INDEX ix_brief_fact_slot
            ON brief_facts (account_id, peer_id, subject, slot)
    """)
    op.execute("""
        CREATE TABLE brief_evidence (
            fact_id INTEGER NOT NULL REFERENCES brief_facts(id) ON DELETE CASCADE,
            msg_id INTEGER NOT NULL, date TEXT NOT NULL, quote TEXT NOT NULL, link TEXT NOT NULL,
            PRIMARY KEY (fact_id, msg_id)
        )
    """)


def downgrade() -> None:
    op.drop_table("brief_evidence")
    op.drop_table("brief_facts")
    op.drop_table("brief_scans")
