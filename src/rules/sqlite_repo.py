import json
from datetime import UTC, datetime
from typing import Any, Dict, List, Optional

from src.infrastructure.db import BaseSqliteRepository
from src.infrastructure.json_data import load_json
from src.domain.errors import InheritedRuleError, InvalidRuleConfiguration
from src.requests import BadRequest, parse_autoreact_config
from src.rules.models import Rule, RuleType


class SqliteRuleRepository(BaseSqliteRepository):
    def __init__(self, db_path: str, *, user_id: int):
        super().__init__(db_path)
        self.user_id = user_id

    def _parse_config(
        self, config_str: Optional[str], rule_id: Optional[int] = None
    ) -> Dict[str, Any]:
        if config_str is None or config_str == "":
            return {}
        try:
            config = load_json(config_str)
        except (ValueError, TypeError) as error:
            raise InvalidRuleConfiguration(rule_id) from error
        if not isinstance(config, dict):
            raise InvalidRuleConfiguration(rule_id)
        return config

    def _row_to_rule(self, row) -> Rule:
        rule = Rule(
            id=row["id"],
            user_id=row["user_id"],
            rule_type=RuleType(row["rule_type"]),
            chat_id=row["chat_id"],
            topic_id=row["topic_id"],
            config=self._parse_config(row["config"], row["id"]),
            created_at=datetime.fromisoformat(row["created_at"]),
            updated_at=datetime.fromisoformat(row["updated_at"]),
            chat_name=row["chat_name"],
            topic_name=row["topic_name"],
            missing_since=row["missing_since"],
        )
        if rule.rule_type == RuleType.AUTOREACT:
            try:
                parse_autoreact_config(
                    {
                        "chat_id": rule.chat_id,
                        "topic_id": rule.topic_id,
                        "enabled": True,
                        "config": rule.config,
                    }
                )
            except BadRequest as error:
                raise InvalidRuleConfiguration(rule.id) from error
        return rule

    async def set_scope(
        self,
        chat_id: int,
        topic_id: int | None,
        rule_type: RuleType,
        enabled: bool,
        config: dict | None = None,
        *,
        chat_name: str | None = None,
        topic_name: str | None = None,
    ) -> Optional[Rule]:
        def _set():
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                scope = (self.user_id, rule_type.value, chat_id, topic_id)
                if enabled:
                    now = datetime.now().isoformat()
                    on_conflict = (
                        "UPDATE SET config = excluded.config, updated_at = excluded.updated_at"
                        if config is not None
                        else "NOTHING"
                    )
                    conn.execute(
                        "INSERT INTO rules (user_id, rule_type, chat_id, topic_id, config, created_at, updated_at, chat_name, topic_name) "
                        f"VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT DO {on_conflict}",
                        (
                            *scope,
                            json.dumps(config or {}),
                            now,
                            now,
                            chat_name,
                            topic_name,
                        ),
                    )
                    if chat_name or topic_name:
                        conn.execute(
                            "UPDATE rules SET chat_name = coalesce(chat_name, ?), topic_name = coalesce(topic_name, ?) "
                            "WHERE user_id = ? AND rule_type = ? AND chat_id = ? AND topic_id IS ?",
                            (chat_name, topic_name, *scope),
                        )
                else:
                    if (
                        topic_id is not None
                        and conn.execute(
                            "SELECT 1 FROM rules WHERE user_id = ? AND rule_type = ? "
                            "AND chat_id = ? AND topic_id IS NULL",
                            scope[:3],
                        ).fetchone()
                    ):
                        raise InheritedRuleError(
                            "This topic inherits an enabled forum rule; disable the forum rule first."
                        )
                    conn.execute(
                        "DELETE FROM rules WHERE user_id = ? AND rule_type = ? AND chat_id = ? AND topic_id IS ?",
                        scope,
                    )
                row = conn.execute(
                    "SELECT * FROM rules WHERE user_id = ? AND rule_type = ? AND chat_id = ? "
                    "AND (topic_id IS ? OR topic_id IS NULL) ORDER BY topic_id DESC NULLS LAST LIMIT 1",
                    scope,
                ).fetchone()
                return self._row_to_rule(row) if row else None

        return await self._execute(_set)

    async def set_forum_autoread(
        self, chat_id: int, enabled: bool, *, chat_name: str | None = None
    ) -> None:
        if enabled:
            await self.set_scope(
                chat_id, None, RuleType.AUTOREAD, True, chat_name=chat_name
            )
            return

        def _set():
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM rules WHERE user_id = ? AND chat_id = ? AND rule_type = ?",
                    (self.user_id, chat_id, RuleType.AUTOREAD.value),
                )

        await self._execute(_set)

    async def observe_dialogs(self, telegram_id: int, names: dict[int, str]) -> None:
        def _observe():
            with self._connect() as conn:
                conn.execute("BEGIN IMMEDIATE")
                now = datetime.now(UTC).isoformat()
                rows = conn.execute(
                    "SELECT r.id, r.chat_id, r.chat_name, r.missing_since FROM rules r "
                    "JOIN users u ON u.id = r.user_id WHERE u.id = ? AND u.telegram_id = ?",
                    (self.user_id, telegram_id),
                ).fetchall()
                for row in rows:
                    chat_id = row["chat_id"]
                    name = row["chat_name"] or names.get(chat_id) or None
                    missing = None if chat_id in names else row["missing_since"] or now
                    if (name, missing) != (row["chat_name"], row["missing_since"]):
                        conn.execute(
                            "UPDATE rules SET chat_name = ?, missing_since = ? WHERE id = ?",
                            (name, missing, row["id"]),
                        )

        await self._execute(_observe)

    async def get_by_chat_and_topic(
        self, chat_id: int, topic_id: Optional[int] = None
    ) -> List[Rule]:
        def _fetch():
            with self._connect() as conn:
                cursor = conn.execute(
                    """
                    SELECT *
                    FROM rules
                    WHERE user_id = ? AND chat_id = ? AND (topic_id = ? OR topic_id IS NULL)
                    ORDER BY topic_id DESC NULLS LAST
                """,
                    (self.user_id, chat_id, topic_id),
                )
                return [self._row_to_rule(row) for row in cursor]

        return await self._execute(_fetch)

    async def get_all(self, *, rule_type: Optional[RuleType] = None) -> List[Rule]:
        def _fetch():
            with self._connect() as conn:
                kind = rule_type.value if rule_type is not None else None
                cursor = conn.execute(
                    """
                    SELECT *
                    FROM rules
                    WHERE user_id = ? AND (? IS NULL OR rule_type = ?)
                    ORDER BY chat_id ASC, topic_id ASC NULLS FIRST
                """,
                    (self.user_id, kind, kind),
                )
                return [self._row_to_rule(row) for row in cursor]

        return await self._execute(_fetch)

    async def delete(self, rule_id: int) -> None:
        def _delete():
            with self._connect() as conn:
                conn.execute(
                    "DELETE FROM rules WHERE user_id = ? AND id = ?",
                    (self.user_id, rule_id),
                )

        await self._execute(_delete)
