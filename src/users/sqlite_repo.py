import json
from typing import Any, Optional

from src.infrastructure.db import BaseSqliteRepository, CommitAction
from src.infrastructure.security import CryptoManager
from src.rules.models import Rule
from src.users.models import User


class SqliteUserRepository(BaseSqliteRepository):
    _UPDATE_FIELDS = frozenset(
        {
            "username",
            "session_string",
            "telegram_id",
            "is_premium",
            "autoread_service_messages",
            "autoread_polls",
            "autoread_bots",
            "autoread_regex",
            "debug_mode",
            "ai_prompt",
            "auto_install_video_packs",
        }
    )

    def __init__(self, db_path: str = "data.db"):
        super().__init__(db_path)
        self.crypto = CryptoManager()

    async def get_user(self, user_id: int) -> Optional[User]:
        def _fetch():
            with self._connect() as conn:
                return self.read_user(conn, user_id)

        return await self._execute(_fetch)

    def read_user(self, conn, user_id: int) -> User | None:
        row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
        if row is None:
            return None
        return User(
            id=row["id"],
            username=row["username"],
            session_string=self.crypto.decrypt(row["session_string"]),
            telegram_id=row["telegram_id"],
            autoread_service_messages=bool(row["autoread_service_messages"]),
            autoread_polls=bool(row["autoread_polls"]),
            autoread_bots=row["autoread_bots"] or "",
            autoread_regex=row["autoread_regex"] or "",
            is_premium=bool(row["is_premium"]),
            debug_mode=bool(row["debug_mode"]),
            ai_prompt=row["ai_prompt"],
            auto_install_video_packs=bool(row["auto_install_video_packs"]),
        )

    async def list_accounts(self) -> list[tuple[int, str | None]]:
        def fetch():
            with self._connect() as conn:
                return [
                    (row["id"], row["username"])
                    for row in conn.execute(
                        "SELECT id, username FROM users WHERE session_string IS NOT NULL ORDER BY id"
                    )
                ]

        return await self._execute(fetch)

    async def has_unverified_account(self) -> bool:
        def find():
            with self._connect() as conn:
                return (
                    conn.execute(
                        "SELECT 1 FROM users WHERE session_string IS NOT NULL AND telegram_id IS NULL LIMIT 1"
                    ).fetchone()
                    is not None
                )

        return await self._execute(find)

    async def create_user(
        self, user: User, *, on_commit: CommitAction | None = None
    ) -> None:
        enc_session = self.crypto.encrypt(user.session_string)

        def _create():
            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO users (
                        id, username, session_string, telegram_id,
                        autoread_service_messages, autoread_polls,
                        autoread_bots, autoread_regex, is_premium, debug_mode,
                        ai_prompt, auto_install_video_packs
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        user.id,
                        user.username,
                        enc_session,
                        user.telegram_id,
                        int(user.autoread_service_messages),
                        int(user.autoread_polls),
                        user.autoread_bots,
                        user.autoread_regex,
                        int(user.is_premium),
                        int(user.debug_mode),
                        user.ai_prompt,
                        int(user.auto_install_video_packs),
                    ),
                )

            return True

        await self._write(_create, on_commit)

    async def update_fields(
        self,
        user_id: int,
        fields: dict[str, Any],
        *,
        expected_session: Optional[str],
        on_commit: CommitAction | None = None,
    ) -> bool:
        if not fields or not fields.keys() <= self._UPDATE_FIELDS:
            raise ValueError("Invalid user fields")
        values = dict(fields)
        if "session_string" in values:
            values["session_string"] = self.crypto.encrypt(values["session_string"])

        def _update() -> bool:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT session_string FROM users WHERE id = ?", (user_id,)
                ).fetchone()
                if (
                    not row
                    or self.crypto.decrypt(row["session_string"]) != expected_session
                ):
                    return False
                assignments = ", ".join(f"{field} = ?" for field in values)
                conn.execute(
                    f"UPDATE users SET {assignments} WHERE id = ?",
                    (*values.values(), user_id),
                )
                return True

        return await self._write(_update, on_commit)

    async def replace_rules_and_settings(
        self,
        user_id: int,
        rules: list[Rule],
        fields: dict[str, Any],
        *,
        expected_session: Optional[str],
    ) -> bool:
        allowed = self._UPDATE_FIELDS - {
            "session_string",
            "username",
            "is_premium",
            "telegram_id",
        }
        if not fields.keys() <= allowed or any(
            rule.user_id != user_id for rule in rules
        ):
            raise ValueError("Invalid import fields")

        def _replace() -> bool:
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT session_string FROM users WHERE id = ?", (user_id,)
                ).fetchone()
                if (
                    not row
                    or self.crypto.decrypt(row["session_string"]) != expected_session
                ):
                    return False
                conn.execute("DELETE FROM rules WHERE user_id = ?", (user_id,))
                for rule in rules:
                    conn.execute(
                        "INSERT INTO rules (user_id, rule_type, chat_id, topic_id, config, created_at, updated_at, chat_name, topic_name) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (
                            user_id,
                            rule.rule_type.value,
                            rule.chat_id,
                            rule.topic_id,
                            json.dumps(rule.config),
                            rule.created_at.isoformat(),
                            rule.updated_at.isoformat(),
                            rule.chat_name,
                            rule.topic_name,
                        ),
                    )
                if fields:
                    assignments = ", ".join(f"{field} = ?" for field in fields)
                    conn.execute(
                        f"UPDATE users SET {assignments} WHERE id = ?",
                        (*fields.values(), user_id),
                    )
                return True

        return await self._execute(_replace)

    async def chat_sticker_pack(self, user_id: int, chat_id: int) -> str | None:
        def fetch():
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT pack_id FROM chat_sticker_packs WHERE user_id = ? AND chat_id = ?",
                    (user_id, chat_id),
                ).fetchone()
                return str(row[0]) if row else None

        return await self._execute(fetch)

    async def video_sticker_target(self, user_id, chat_id, message_id, document_id):
        def fetch():
            with self._connect() as conn:
                row = conn.execute(
                    "SELECT pack_id, sticker_id, start, duration FROM video_sticker_targets "
                    "WHERE user_id=? AND chat_id=? AND message_id=? AND document_id=?",
                    (user_id, chat_id, message_id, document_id),
                ).fetchone()
                if row is None:
                    return None
                return dict(
                    pack_id=str(row["pack_id"]),
                    sticker_id=str(row["sticker_id"]),
                    start=row["start"],
                    duration=row["duration"],
                )

        return await self._execute(fetch)

    async def remember_video_sticker(
        self,
        user_id,
        chat_id,
        message_id,
        document_id,
        pack_id,
        sticker_id,
        start,
        duration,
    ):
        def store():
            with self._connect() as conn:
                conn.execute(
                    "INSERT INTO chat_sticker_packs (user_id, chat_id, pack_id) VALUES (?, ?, ?) "
                    "ON CONFLICT(user_id, chat_id) DO UPDATE SET pack_id = excluded.pack_id",
                    (user_id, chat_id, int(pack_id)),
                )
                conn.execute(
                    "INSERT INTO video_sticker_targets (user_id, chat_id, message_id, document_id, pack_id, sticker_id, start, duration) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(user_id, chat_id, message_id, document_id) "
                    "DO UPDATE SET pack_id=excluded.pack_id, sticker_id=excluded.sticker_id, "
                    "start=excluded.start, duration=excluded.duration",
                    (
                        user_id,
                        chat_id,
                        message_id,
                        document_id,
                        int(pack_id),
                        sticker_id,
                        start,
                        duration,
                    ),
                )

        await self._execute(store)

    async def delete_user(
        self, user_id: int, *, on_commit: CommitAction | None = None
    ) -> None:
        def _delete():
            with self._connect() as conn:
                conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
            return True

        await self._write(_delete, on_commit)
