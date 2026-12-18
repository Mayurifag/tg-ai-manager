from collections.abc import Callable
from datetime import UTC, datetime
from heapq import nlargest
import json
from math import ceil
import re
from time import time

from src.brief.deletions import deletion_key, deletion_record, fingerprint
from src.brief.extraction import Fact
from src.brief.profile import PROFILE_FIELDS, matches_profile_value
from src.brief.relevance import CHANGE_CUES, STOP_WORDS, relevant_facts
from src.infrastructure.db import BaseSqliteRepository

Scope = tuple[int, int]
ARCHIVE_PAGE_SIZE = 24
PRIOR_TEXT_LIMIT = 200
EMPTY_SCAN = dict(
    cursor=0,
    through_id=None,
    processed=0,
    last_success=None,
    failure=None,
    retry_at=None,
)
DISPLAY_FACT = """
    f.id, COALESCE(f.correction, f.text) AS text,
    f.section, f.subject, f.speaker, f.kind, f.owner,
    f.pinned, f.correction, f.superseded_by,
    f.expires_on<date('now') AS expired
"""
DISPUTED = """
    f.kind NOT IN ('resolved', 'wish', 'joke', 'forwarded') AND EXISTS (
        SELECT 1 FROM brief_facts AS competing
        WHERE competing.account_id=f.account_id AND competing.peer_id=f.peer_id
          AND competing.subject=f.subject AND competing.slot=f.slot AND competing.value_key<>f.value_key
          AND competing.kind NOT IN ('resolved', 'wish', 'joke', 'forwarded')
          AND competing.text IS NOT NULL AND competing.superseded_by IS NULL
          AND (competing.expires_on IS NULL OR competing.expires_on>=date('now'))
    )
"""


class ScanOutdated(RuntimeError):
    pass


def scan_cooldown_remaining(status: dict) -> float:
    return max(0.0, (status["retry_at"] or 0) - time())


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[^\W_]{4,}", text.casefold()))


class BriefStore(BaseSqliteRepository):
    def __init__(self, db_path: str, *, api_hash: str) -> None:
        super().__init__(db_path)
        self._deletion_key = deletion_key(api_hash)
        self.deletion_revision = 0
        self.scan_issue_revision = 0

    @staticmethod
    def _profile(db, scope: Scope) -> dict:
        row = db.execute(
            "SELECT profile, age_entered FROM brief_profiles WHERE account_id=? AND peer_id=?",
            scope,
        ).fetchone()
        return {
            "profile": json.loads(row["profile"]) if row else {},
            "age_entered": row["age_entered"] if row else None,
        }

    async def profile(self, scope: Scope) -> dict:
        def read():
            with self._connect() as db:
                return self._profile(db, scope)

        return await self._execute(read)

    async def save_profile(self, scope: Scope, profile: dict) -> dict:
        def write():
            with self._connect() as db:
                row = db.execute(
                    """INSERT INTO brief_profiles VALUES (?, ?, ?, ?)
                    ON CONFLICT(account_id, peer_id) DO UPDATE SET
                        profile=excluded.profile,
                        age_entered=CASE
                            WHEN json_extract(brief_profiles.profile,'$.age') IS json_extract(excluded.profile,'$.age')
                            THEN brief_profiles.age_entered ELSE excluded.age_entered END
                        RETURNING age_entered""",
                    (
                        *scope,
                        json.dumps(profile),
                        datetime.now(UTC).date().isoformat()
                        if "age" in profile
                        else None,
                    ),
                ).fetchone()
                return {"profile": profile, "age_entered": row["age_entered"]}

        return await self._execute(write)

    @staticmethod
    def _scan(db, scope: Scope) -> dict:
        row = db.execute(
            """SELECT cursor, through_id, processed, last_success, failure, retry_at
               FROM brief_scans WHERE account_id=? AND peer_id=?""",
            scope,
        ).fetchone()
        return dict(row) if row else EMPTY_SCAN.copy()

    async def scan(self, scope: Scope) -> dict:
        def read():
            with self._connect() as db:
                return self._scan(db, scope)

        return await self._execute(read)

    async def begin_scan(self, scope: Scope, cursor: int, through: int) -> None:
        def write():
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                status = self._scan(db, scope)
                if status["cursor"] != cursor or status["through_id"] not in (
                    None,
                    through,
                ):
                    raise ScanOutdated()
                db.execute(
                    """INSERT INTO brief_scans(account_id, peer_id, through_id) VALUES (?, ?, ?)
                       ON CONFLICT(account_id, peer_id) DO UPDATE SET
                            through_id=excluded.through_id, failure=NULL,
                            retry_at=CASE WHEN retry_at>unixepoch() THEN retry_at END""",
                    (*scope, through),
                )

        await self._execute(write)

    async def record_scan_issue(
        self,
        scope: Scope,
        message: str | None,
        retry_after: int | None,
        *,
        on_commit: Callable[[], None] | None = None,
    ) -> None:
        def write():
            with self._connect() as db:
                db.execute(
                    """INSERT INTO brief_scans(account_id, peer_id, failure, retry_at) VALUES (?, ?, ?, ?)
                       ON CONFLICT(account_id, peer_id) DO UPDATE SET
                            failure=COALESCE(excluded.failure, brief_scans.failure),
                            retry_at=NULLIF(MAX(COALESCE(excluded.retry_at, 0),
                                CASE WHEN brief_scans.retry_at>unixepoch() THEN brief_scans.retry_at ELSE 0 END
                            ), 0)""",
                    (
                        *scope,
                        message,
                        ceil(time() + retry_after) if retry_after else None,
                    ),
                )
            return True

        async def publish():
            self.scan_issue_revision += 1
            if on_commit is not None:
                on_commit()

        await self._write(write, publish)

    def _insert_fact(
        self, db, scope: Scope, fact: Fact, replacements: set[int]
    ) -> tuple[int | None, set[int]]:
        deleted = db.execute(
            """SELECT id FROM brief_deletions WHERE scope=? AND fingerprint=?
               ORDER BY id DESC LIMIT 1""",
            (
                fingerprint(self._deletion_key, scope),
                fingerprint(
                    self._deletion_key, scope, fact.subject, fact.slot, fact.value_key
                ),
            ),
        ).fetchone()
        if deleted:
            return (deleted["id"] if replacements else None), replacements
        existing = db.execute(
            """SELECT id, source_last, profile_value, correction FROM brief_facts
               WHERE account_id=? AND peer_id=? AND subject=? AND slot=?
                 AND (value_key=? OR text=?)
                 AND superseded_by IS NULL AND kind=? AND owner IS ? AND expires_on IS ?
               ORDER BY source_last DESC, id DESC LIMIT 1""",
            (
                *scope,
                fact.subject,
                fact.slot,
                fact.value_key,
                fact.text,
                fact.kind,
                fact.owner,
                fact.expires_on,
            ),
        ).fetchone()
        if existing:
            newer_profile_evidence = (
                fact.profile_value is not None
                and existing["correction"] is None
                and (existing["profile_value"] is None or fact.slot == "age")
            )
            if (
                not (replacements or newer_profile_evidence)
                or existing["source_last"] >= fact.source_last
            ):
                return existing["id"], replacements
            replacements = replacements | {existing["id"]}
        fact_id = db.execute(
            """INSERT INTO brief_facts(
                   account_id, peer_id, slot, value_key, section, subject, speaker, kind, owner, text, source_last,
                   expires_on, profile_value
               ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                *scope,
                fact.slot,
                fact.value_key,
                fact.section,
                fact.subject,
                fact.speaker,
                fact.kind,
                fact.owner,
                fact.text,
                fact.source_last,
                fact.expires_on,
                fact.profile_value,
            ),
        ).lastrowid
        db.executemany(
            "INSERT INTO brief_evidence (fact_id, msg_id, date, quote, link) VALUES (?, ?, ?, ?, ?)",
            [
                (
                    fact_id,
                    source.msg_id,
                    source.date,
                    source.quote,
                    f"/chat/{scope[1]}#brief-source-{fact_id}-{source.msg_id}",
                )
                for source in fact.sources
            ],
        )
        return fact_id, replacements

    @staticmethod
    def _check_prior_facts(db, scope: Scope, prior: list[dict]) -> None:
        if not prior:
            return
        expected = {fact["id"]: fact["text"] for fact in prior}
        placeholders = ",".join("?" for _ in expected)
        rows = db.execute(
            f"""SELECT id, COALESCE(correction, text) AS text FROM brief_facts
                WHERE account_id=? AND peer_id=? AND text IS NOT NULL
                  AND superseded_by IS NULL AND id IN ({placeholders})""",
            (*scope, *expected),
        )
        if {row["id"]: row["text"][:PRIOR_TEXT_LIMIT] for row in rows} != expected:
            raise ScanOutdated()

    async def check_prior_facts(self, scope: Scope, prior: list[dict]) -> None:
        def read():
            with self._connect() as db:
                self._check_prior_facts(db, scope, prior)

        if prior:
            await self._execute(read)

    async def commit_chunk(
        self,
        scope: Scope,
        *,
        cursor: int,
        through: int,
        end: int,
        count: int,
        facts: list[Fact],
        prior: list[dict],
    ) -> None:
        def write():
            with self._connect() as db:
                db.execute("BEGIN IMMEDIATE")
                status = self._scan(db, scope)
                if status["cursor"] != cursor or status["through_id"] != through:
                    raise ScanOutdated()
                self._check_prior_facts(db, scope, prior)
                local = {}
                for fact in facts:
                    replacements = set(fact.replaces)
                    for source_id in fact.replaces_in_chunk:
                        old_id = local[fact.subject, fact.slot, source_id]
                        if old_id is not None:
                            replacements.add(old_id)
                    fact_id, replacements = self._insert_fact(
                        db, scope, fact, replacements
                    )
                    local[fact.subject, fact.slot, fact.source_last] = fact_id
                    if fact_id is None:
                        continue
                    for old_id in replacements - {fact_id}:
                        db.execute(
                            """UPDATE brief_facts SET superseded_by=?
                               WHERE account_id=? AND peer_id=? AND id=?
                                 AND subject=? AND slot=? AND source_last<? AND superseded_by IS NULL""",
                            (
                                fact_id,
                                *scope,
                                old_id,
                                fact.subject,
                                fact.slot,
                                fact.source_last,
                            ),
                        )
                db.execute(
                    """UPDATE brief_scans
                       SET cursor=?, through_id=?, processed=processed+?,
                            last_success=COALESCE(?, last_success), failure=NULL,
                            retry_at=CASE WHEN retry_at>unixepoch() THEN retry_at END
                       WHERE account_id=? AND peer_id=?""",
                    (
                        end,
                        None if end == through else through,
                        count,
                        datetime.now(UTC).isoformat() if end == through else None,
                        *scope,
                    ),
                )

        await self._execute(write)

    async def prior_facts(
        self, scope: Scope, chunk_text: str, new_text: str
    ) -> list[dict]:
        words = _tokens(chunk_text) - STOP_WORDS
        explicit_change = CHANGE_CUES.search(new_text) is not None

        if not words and not explicit_change:
            return []

        def matches(rows):
            for row in rows:
                terms = _tokens(f"{row['text']} {row['slot']} {row['value_key']}")
                overlap = len(words & terms)
                if overlap or explicit_change:
                    yield (
                        overlap,
                        row["section"] == "follow_up",
                        row["source_last"],
                        row["id"],
                        row,
                    )

        def read():
            with self._connect() as db:
                rows = db.execute(
                    """SELECT id, section, subject, slot, value_key, kind, owner,
                              COALESCE(correction, text) AS text, source_last, expires_on
                       FROM brief_facts
                       WHERE account_id=? AND peer_id=? AND superseded_by IS NULL AND text IS NOT NULL""",
                    scope,
                )
                return [
                    dict(row, text=row["text"][:PRIOR_TEXT_LIMIT])
                    for *_, row in nlargest(60, matches(rows))
                ]

        return await self._execute(read)

    @staticmethod
    def _with_evidence(db, rows) -> list[dict]:
        facts = {row["id"]: dict(row, sources=[]) for row in rows}
        if facts:
            placeholders = ",".join("?" for _ in facts)
            for item in db.execute(
                f"""SELECT fact_id, msg_id, date, quote, link FROM brief_evidence
                    WHERE fact_id IN ({placeholders}) ORDER BY msg_id DESC""",
                tuple(facts),
            ):
                evidence = dict(item)
                facts[evidence.pop("fact_id")]["sources"].append(evidence)
        return list(facts.values())

    def _profile_differences(self, db, scope: Scope) -> list[dict]:
        profile_data = self._profile(db, scope)
        manual = profile_data["profile"]
        if not manual:
            return []
        keys = ",".join("?" for _ in manual)
        rows = db.execute(
            f"""WITH claims AS (
                    SELECT f.slot, f.profile_value, e.date, e.link,
                           ROW_NUMBER() OVER (
                               PARTITION BY f.slot ORDER BY f.source_last DESC, f.id DESC
                           ) AS position
                    FROM brief_facts f JOIN brief_evidence e
                        ON e.fact_id=f.id AND e.msg_id=f.source_last
                    WHERE f.account_id=? AND f.peer_id=? AND f.slot IN ({keys})
                      AND f.profile_value IS NOT NULL AND f.text IS NOT NULL
                      AND f.correction IS NULL AND f.superseded_by IS NULL
                      AND (f.expires_on IS NULL OR f.expires_on>=date('now'))
                      AND NOT ({DISPUTED})
                )
                SELECT slot, profile_value, date, link FROM claims WHERE position=1 ORDER BY slot""",
            (*scope, *manual),
        )
        differences = []
        for row in rows:
            field = row["slot"]
            value = row["profile_value"]
            entered = profile_data["age_entered"]
            if field == "age" and entered and row["date"][:10] <= entered:
                continue
            if not matches_profile_value(manual[field], value):
                differences.append(
                    {
                        "label": PROFILE_FIELDS[field],
                        "value": value,
                        "date": row["date"],
                        "link": row["link"],
                    }
                )
        return differences

    async def memory(self, scope: Scope) -> dict:
        def read():
            with self._connect() as db:
                db.execute("BEGIN")
                status = self._scan(db, scope)
                rows = db.execute(
                    f"""WITH candidates AS (
                           SELECT id, pinned, source_last, CASE
                                WHEN superseded_by IS NOT NULL OR kind='resolved'
                                    OR expires_on<date('now') THEN 'kept'
                                WHEN section='follow_up' AND owner='me'
                                    AND kind IN ('asserted', 'plan')
                                    AND NOT ({DISPUTED}) THEN 'owed'
                                ELSE section END AS category
                           FROM brief_facts f
                           WHERE account_id=? AND peer_id=? AND text IS NOT NULL
                              AND (pinned OR correction IS NOT NULL OR (
                                  superseded_by IS NULL AND kind<>'resolved'
                                  AND (expires_on IS NULL OR expires_on>=date('now'))
                              ))
                       ), ranked AS (
                           SELECT id, category, ROW_NUMBER() OVER (
                                      PARTITION BY category
                                      ORDER BY pinned DESC, source_last DESC, id DESC
                                  ) AS position
                           FROM candidates
                       )
                         SELECT {DISPLAY_FACT}, {DISPUTED} AS disputed, category='owed' AS owed
                         FROM ranked JOIN brief_facts f ON f.id=ranked.id
                         WHERE position<=30 ORDER BY position, f.id DESC""",
                    scope,
                )
                return {
                    "scan": status,
                    "facts": self._with_evidence(db, rows),
                    "profile_differences": self._profile_differences(db, scope),
                }

        return await self._execute(read)

    async def archive(self, scope: Scope, before: int | None) -> dict:
        def read():
            with self._connect() as db:
                db.execute("BEGIN")
                rows = db.execute(
                    f"""SELECT {DISPLAY_FACT}, {DISPUTED} AS disputed
                       FROM brief_facts f
                       WHERE account_id=? AND peer_id=? AND text IS NOT NULL AND id<?
                       ORDER BY id DESC LIMIT ?""",
                    (
                        *scope,
                        before if before is not None else 2**63 - 1,
                        ARCHIVE_PAGE_SIZE + 1,
                    ),
                ).fetchall()
                return {
                    "facts": self._with_evidence(db, rows[:ARCHIVE_PAGE_SIZE]),
                    "next": rows[ARCHIVE_PAGE_SIZE - 1]["id"]
                    if len(rows) > ARCHIVE_PAGE_SIZE
                    else None,
                }

        return await self._execute(read)

    async def draft_facts(self, scope: Scope, context: dict) -> dict[int, dict]:
        def read():
            with self._connect() as db:
                rows = db.execute(
                    f"""SELECT f.id, COALESCE(f.correction, f.text) AS text,
                               f.slot, f.value_key, f.section, f.subject, f.owner,
                               f.source_last, e.date, e.quote, f.expires_on
                         FROM brief_facts f JOIN brief_evidence e
                             ON e.fact_id=f.id AND e.msg_id=f.source_last
                         WHERE f.account_id=? AND f.peer_id=? AND f.source_last<=?
                           AND f.text IS NOT NULL AND f.superseded_by IS NULL
                           AND f.kind IN ('asserted', 'plan', 'event')
                           AND (f.expires_on IS NULL OR f.expires_on>=date('now'))
                           AND NOT ({DISPUTED})""",
                    (*scope, context["target"]["id"]),
                )
                return relevant_facts(context, rows)

        return await self._execute(read)

    async def evidence(self, scope: Scope, fact_id: int, msg_id: int) -> dict | None:
        def read():
            with self._connect() as db:
                row = db.execute(
                    """SELECT e.msg_id, e.date, e.quote, e.link
                       FROM brief_evidence e JOIN brief_facts f ON f.id=e.fact_id
                       WHERE f.account_id=? AND f.peer_id=? AND f.text IS NOT NULL
                         AND f.id=? AND e.msg_id=?""",
                    (*scope, fact_id, msg_id),
                ).fetchone()
                return dict(row) if row else None

        return await self._execute(read)

    async def edit_fact(
        self,
        scope: Scope,
        fact_id: int,
        action: str,
        value: str | bool | None,
        *,
        on_delete: Callable[[], None],
    ) -> bool:
        def write():
            with self._connect() as db:
                if action == "remove":
                    db.execute("PRAGMA secure_delete=ON")
                    removed = db.execute(
                        """DELETE FROM brief_facts WHERE account_id=? AND peer_id=? AND id=?
                           RETURNING subject, slot, value_key""",
                        (*scope, fact_id),
                    ).fetchone()
                    if not removed:
                        return False
                    db.execute(
                        "INSERT INTO brief_deletions VALUES (?, ?, ?)",
                        deletion_record(self._deletion_key, scope, fact_id, *removed),
                    )
                    return True
                elif action == "pin":
                    updated = db.execute(
                        """UPDATE brief_facts SET pinned=?
                            WHERE account_id=? AND peer_id=? AND id=? AND text IS NOT NULL""",
                        (value, *scope, fact_id),
                    ).rowcount
                elif action == "edit":
                    updated = db.execute(
                        """UPDATE brief_facts
                           SET correction=CASE WHEN text=? THEN NULL ELSE ? END
                           WHERE account_id=? AND peer_id=? AND id=? AND text IS NOT NULL""",
                        (value, value, *scope, fact_id),
                    ).rowcount
                else:
                    raise ValueError("Unknown fact action")
                return bool(updated)

        if action == "remove":
            return await self._delete(write, on_delete)
        return await self._execute(write)

    async def clear(self, scope: Scope, *, on_delete: Callable[[], None]) -> None:
        def write():
            with self._connect() as db:
                db.execute("PRAGMA secure_delete=ON")
                db.execute(
                    "DELETE FROM brief_deletions WHERE scope=?",
                    (fingerprint(self._deletion_key, scope),),
                )
                db.execute(
                    "DELETE FROM brief_facts WHERE account_id=? AND peer_id=?", scope
                )
                db.execute(
                    """DELETE FROM brief_scans WHERE account_id=? AND peer_id=?
                       AND (retry_at IS NULL OR retry_at<=unixepoch())""",
                    scope,
                )
                db.execute(
                    """UPDATE brief_scans SET cursor=0, through_id=NULL, processed=0,
                           last_success=NULL, failure=NULL
                       WHERE account_id=? AND peer_id=?""",
                    scope,
                )

            return True

        await self._delete(write, on_delete)

    async def _delete(
        self, write: Callable[[], bool], on_delete: Callable[[], None]
    ) -> bool:
        async def publish():
            self.deletion_revision += 1
            on_delete()

        return await self._write(write, publish)
