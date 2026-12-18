import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any, Dict, List, Optional

from src.infrastructure.db import BaseSqliteRepository
from src.infrastructure.json_data import load_json
from src.domain.errors import InheritedRuleError, InvalidRuleConfiguration
from src.domain.models import AdCheck, Message
from src.requests import BadRequest, parse_autoreact_config
from src.rules.models import Rule, RuleType
from src.users.models import User
from src.users.sqlite_repo import SqliteUserRepository

type RuleSnapshot = tuple[User | None, dict[RuleType, Rule]]

AD_CHECK_RETENTION_DAYS = 30
_AD_CHECK_CUTOFF = f"unixepoch('now', '-{AD_CHECK_RETENTION_DAYS} days')"


class SqliteRuleRepository(BaseSqliteRepository):
    def __init__(self, db_path: str, *, user_id: int):
        super().__init__(db_path)
        self.user_id = user_id

    async def save_ad_check(self, chat_id: int, msg: Message, result: AdCheck):
        def save():
            with self._connect() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO ad_checks (user_id, chat_id, message_id, edit_date, edited_text_hash, provider, outcome, probability, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, unixepoch())",
                    (
                        self.user_id,
                        chat_id,
                        msg.id,
                        msg.edit_date.isoformat() if msg.edit_date else None,
                        msg.edited_text_hash,
                        result.provider,
                        result.outcome,
                        result.probability,
                    ),
                )

        await self._execute(save)

    async def cleanup_ad_checks(self) -> None:
        def cleanup():
            with self._connect() as conn:
                conn.execute(
                    f"DELETE FROM ad_checks WHERE user_id = ? AND checked_at <= {_AD_CHECK_CUTOFF}",
                    (self.user_id,),
                )

        await self._execute(cleanup)

    async def attach_ad_checks(
        self, chat_id: int, messages: list[Message]
    ) -> list[Message]:
        if not messages:
            return messages

        def fetch():
            with self._connect() as conn:
                marks = ",".join("?" for _ in messages)
                checks: dict[tuple[int, str | None, str | None], list[AdCheck]] = {}
                for row in conn.execute(
                    "SELECT message_id, edit_date, edited_text_hash, provider, outcome, probability "
                    "FROM ad_checks WHERE user_id = ? AND chat_id = ? "
                    f"AND message_id IN ({marks}) AND likely(checked_at > {_AD_CHECK_CUTOFF}) "
                    "ORDER BY message_id, provider",
                    (self.user_id, chat_id, *(msg.id for msg in messages)),
                ):
                    key = row["message_id"], row["edit_date"], row["edited_text_hash"]
                    checks.setdefault(key, []).append(
                        AdCheck(row["provider"], row["outcome"], row["probability"])
                    )
                return checks

        checks = await self._execute(fetch)
        result = []
        for msg in messages:
            key = (
                msg.id,
                msg.edit_date.isoformat() if msg.edit_date else None,
                msg.edited_text_hash,
            )
            current = tuple(checks.get(key, ()))
            result.append(
                msg if msg.ad_checks == current else replace(msg, ad_checks=current)
            )
        return result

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

    def _effective_rules(self, conn, chat_id: int, topic_id: int | None):
        rows = conn.execute(
            """
            SELECT * FROM rules
            WHERE user_id = ? AND chat_id = ? AND (topic_id = ? OR topic_id IS NULL)
            ORDER BY topic_id ASC NULLS FIRST
            """,
            (self.user_id, chat_id, topic_id),
        )
        return {rule.rule_type: rule for rule in map(self._row_to_rule, rows)}

    async def get_effective_rules(
        self, chat_id: int, topic_id: int | None
    ) -> dict[RuleType, Rule]:
        def _fetch():
            with self._connect() as conn:
                return self._effective_rules(conn, chat_id, topic_id)

        return await self._execute(_fetch)

    async def get_snapshot(
        self, users: SqliteUserRepository, chat_id: int, topic_id: int | None
    ) -> RuleSnapshot:
        def fetch():
            with self._connect() as conn:
                conn.execute("BEGIN")
                user = users.read_user(conn, self.user_id)
                return user, self._effective_rules(conn, chat_id, topic_id)

        return await self._execute(fetch)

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
