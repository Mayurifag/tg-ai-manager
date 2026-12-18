from alembic import op

from src.brief.deletions import deletion_key, deletion_record
from src.config import get_settings

revision = "022_brief_deletions"
down_revision = "021_stable_rule_ids"


def upgrade() -> None:
    if op.get_context().as_sql:
        raise RuntimeError("Private fact deletion requires an online SQLite migration.")
    db = op.get_bind().connection.driver_connection
    db.execute("PRAGMA secure_delete=ON")
    db.execute("""
        CREATE TABLE brief_deletions (
            id INTEGER PRIMARY KEY, scope BLOB NOT NULL, fingerprint BLOB NOT NULL
        )
    """)
    db.execute(
        "CREATE INDEX ix_brief_deletion_scope ON brief_deletions(scope, fingerprint)"
    )
    rows = db.execute("""
        SELECT account_id, peer_id, id, subject, slot, value_key
        FROM brief_facts WHERE text IS NULL
    """)
    key = deletion_key(get_settings().TG_API_HASH)
    db.executemany(
        "INSERT INTO brief_deletions VALUES (?, ?, ?)",
        (
            deletion_record(key, (account, peer), *fields)
            for account, peer, *fields in rows
        ),
    )
    db.execute(
        "DELETE FROM brief_evidence WHERE fact_id IN (SELECT id FROM brief_deletions)"
    )
    db.execute("DELETE FROM brief_facts WHERE text IS NULL")


def downgrade() -> None:
    if (
        op.get_context().as_sql
        or op.get_bind()
        .exec_driver_sql("SELECT 1 FROM brief_deletions LIMIT 1")
        .first()
    ):
        raise RuntimeError("Cannot reconstruct deleted facts from fingerprints.")
    op.drop_table("brief_deletions")
