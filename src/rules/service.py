import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import Any, Dict, Optional, Tuple
from weakref import WeakValueDictionary

import regex
from telethon.errors import FloodPremiumWaitError, FloodWaitError

from src.adapters.telegram.client import TelethonAdapter
from src.adapters.valkey_repo import ValkeyActionRepository
from src.ai.decisions import AD_PROBABILITY_THRESHOLD, DecisionsClassifier
from src.ai.gemini import GeminiClassifier
from src.domain.errors import AccountChanged
from src.domain.models import ActionLog, AdCheck, Chat, ChatType, Message, SystemEvent
from src.infrastructure.action_logging import record_action
from src.infrastructure.logging import get_logger
from src.infrastructure.tasks import (
    raise_if_task_stopped,
    run_with_task_deadline,
)
from src.requests import BadRequest
from src.rules.models import (
    ReactDecision,
    ReadDecision,
    Rule,
    RuleType,
)
from src.rules.sqlite_repo import RuleSnapshot, SqliteRuleRepository
from src.users.models import User
from src.users.sqlite_repo import SqliteUserRepository

logger = get_logger(__name__)

AI_MAX_INPUT_CHARACTERS = 8000
AI_MAX_CONCURRENT = 4
AI_TIMEOUT_SECONDS = 10
# shortcut: give retired AI clients three seconds to close; revisit if normal
# provider cleanup routinely needs longer.
AI_CLOSE_TIMEOUT_SECONDS = 3


@dataclass
class _AIPolicyEpoch:
    revision: int = 0
    changes: int = 0


@dataclass
class _DecisionsCheck:
    message: Message
    verdict: asyncio.Future[AdCheck | None]
    automatic_claimed: bool


class RuleService:
    def __init__(
        self,
        rule_repo: SqliteRuleRepository,
        action_repo: ValkeyActionRepository,
        chat_repo: TelethonAdapter,
        user_repo: SqliteUserRepository,
        *,
        manual_only: bool = False,
        gemini_api_key: Optional[str] = None,
        gemini_model: Optional[str] = None,
        openai_api_key: Optional[str] = None,
        on_ad_check: Callable[[SystemEvent, AdCheck], None] | None = None,
    ):
        self.rule_repo = rule_repo
        self.manual_only = manual_only
        self.action_repo = action_repo
        self.chat_repo = chat_repo
        self.user_repo = user_repo
        self.gemini_api_key = gemini_api_key
        self.gemini_model = gemini_model
        self.openai_api_key = openai_api_key
        self.on_ad_check = on_ad_check
        self._ai_classifier: Optional[GeminiClassifier] = None
        self._ai_classifier_key: Optional[Tuple[str, str, Optional[str]]] = None
        self._decisions_classifier: DecisionsClassifier | None = None
        self._retired_ai_classifiers: list[GeminiClassifier | DecisionsClassifier] = []
        self._ai_active = 0
        self._decisions_in_flight: dict[tuple[int, int, int], _DecisionsCheck] = {}
        self._ai_policy_global = _AIPolicyEpoch()
        self._ai_policy_chats: WeakValueDictionary[int, _AIPolicyEpoch] = (
            WeakValueDictionary()
        )

        # Pending work does not expire while waiting in the Telegram queue.
        self._album_reaction_pending: Dict[Tuple[int, int], object] = {}
        # Completed reactions are retained briefly to suppress replayed events.
        self._album_reaction_cache: OrderedDict[tuple[int, int], float] = OrderedDict()
        self._bot_list = ""
        self._bot_usernames: set[str] = set()
        self._regex_slots = asyncio.Semaphore(4)
        self._account_generation = 0

    async def retire_account(self) -> None:
        """Invalidate in-flight decisions before closing the cached AI client."""
        self._account_generation += 1
        await self.invalidate_ai(close_active=True)
        self._album_reaction_pending.clear()
        self._album_reaction_cache.clear()
        self._bot_list = ""
        self._bot_usernames.clear()

    async def invalidate_ai(self, *, close_active: bool = False) -> None:
        self._ai_policy_global.revision += 1
        if self._ai_classifier:
            self._retired_ai_classifiers.append(self._ai_classifier)
        self._ai_classifier = None
        self._ai_classifier_key = None
        if self._decisions_classifier is not None:
            self._retired_ai_classifiers.append(self._decisions_classifier)
            self._decisions_classifier = None
        if close_active or self._ai_active == 0:
            await self._close_retired_ai_classifiers()

    def _ai_policy_for_chat(self, chat_id: int) -> _AIPolicyEpoch:
        policy = self._ai_policy_chats.get(chat_id)
        if policy is None:
            policy = _AIPolicyEpoch()
            self._ai_policy_chats[chat_id] = policy
        return policy

    @contextmanager
    def ai_policy_change(self, chat_id: Optional[int] = None) -> Iterator[None]:
        """Invalidate AI decisions across an in-progress policy mutation."""
        policy = (
            self._ai_policy_global
            if chat_id is None
            else self._ai_policy_for_chat(chat_id)
        )
        policy.revision += 1
        policy.changes += 1
        try:
            yield
        finally:
            policy.changes -= 1
            policy.revision += 1

    def _capture_ai_policy(
        self, chat_id: int, adapter: TelethonAdapter, generation: int
    ) -> Callable[[], bool]:
        global_policy = self._ai_policy_global
        chat_policy = self._ai_policy_for_chat(chat_id)
        global_revision, chat_revision = global_policy.revision, chat_policy.revision

        def is_current() -> bool:
            return (
                generation == self._account_generation
                and adapter is self.chat_repo
                and not getattr(adapter, "_retired", False)
                and not global_policy.changes
                and not chat_policy.changes
                and global_policy.revision == global_revision
                and chat_policy.revision == chat_revision
            )

        return is_current

    async def _close_retired_ai_classifiers(self) -> None:
        retired, self._retired_ai_classifiers = self._retired_ai_classifiers, []
        started = [False] * len(retired)

        async def close_classifier(
            index: int, classifier: GeminiClassifier | DecisionsClassifier
        ) -> None:
            started[index] = True
            try:
                await classifier.close()
            except Exception as exc:
                logger.warning("ai_client_close_failed", category=type(exc).__name__)

        if not retired:
            return
        tasks = [
            asyncio.create_task(close_classifier(index, client))
            for index, client in enumerate(retired)
        ]
        try:
            async with asyncio.timeout(AI_CLOSE_TIMEOUT_SECONDS):
                await asyncio.gather(*tasks)
        except TimeoutError:
            logger.warning("ai_client_close_timed_out", count=len(retired))
        except BaseException:
            for task in tasks:
                if not task.done():
                    task.cancel()
            raise
        finally:
            # Cancellation can reach gather before its children ever run. Keep
            # ownership of clients whose close was not even attempted so a
            # later retirement can retry them.
            self._retired_ai_classifiers.extend(
                client for index, client in enumerate(retired) if not started[index]
            )

    def _create_ai_classifier(self, user: User) -> GeminiClassifier:
        key = (self.gemini_api_key or "", self.gemini_model or "", user.ai_prompt)
        if self._ai_classifier_key != key or self._ai_classifier is None:
            classifier = GeminiClassifier(
                api_key=key[0],
                model=key[1],
                prompt=key[2],
            )
            if self._ai_classifier:
                self._retired_ai_classifiers.append(self._ai_classifier)
            self._ai_classifier = classifier
            self._ai_classifier_key = key
        return self._ai_classifier

    async def _match_global_autoread(
        self, user: User, message: Message
    ) -> ReadDecision | None:
        if user.autoread_service_messages and message.is_service:
            return ReadDecision(True, "global_service_msg")

        if user.autoread_polls and message.is_poll:
            return ReadDecision(True, "global_poll")

        if user.autoread_bots and message.sender_username:
            if user.autoread_bots != self._bot_list:
                self._bot_usernames = {
                    name.lstrip("@").lower()
                    for entry in user.autoread_bots.split(",")
                    if (name := entry.strip())
                }
                self._bot_list = user.autoread_bots
            sender_username = message.sender_username.lower()
            if sender_username in self._bot_usernames:
                return ReadDecision(True, f"global_bot_{sender_username}")

        raw_text = message.classification_text
        if user.autoread_regex and raw_text and len(raw_text) <= 16000:
            try:
                async with self._regex_slots:
                    matched = await asyncio.to_thread(
                        regex.search,
                        user.autoread_regex,
                        raw_text,
                        flags=regex.IGNORECASE | regex.VERSION0,
                        timeout=0.05,
                    )
                if matched:
                    return ReadDecision(
                        True, "global_regex", None if message.is_service else raw_text
                    )
            except regex.error, ValueError, RecursionError, TimeoutError:
                logger.warning("autoread_regex_failed_or_timed_out")

        return None

    async def handle_new_message_event(self, event: SystemEvent):
        raise_if_task_stopped()
        if self.manual_only:
            return
        # Strict type guard: we can only process events with a valid chat_id
        if not event.chat_id or not event.scope_known:
            return

        if event.type not in ("message", "action") or not event.message_model:
            return

        msg = event.message_model
        adapter = self.chat_repo
        generation = self._account_generation
        ai_policy_current = self._capture_ai_policy(event.chat_id, adapter, generation)

        def check_account() -> None:
            self._ensure_account_current(adapter, generation)

        try:
            snapshot = await self._read_snapshot(
                event.chat_id, event.topic_id, check_current=check_account
            )
        except AccountChanged:
            return
        raise_if_task_stopped()
        if self.chat_repo is not adapter or self._account_generation != generation:
            return
        decision = await self.get_read_decision(
            event, msg, snapshot, ai_policy_current=ai_policy_current
        )
        raise_if_task_stopped()
        if self.chat_repo is not adapter or self._account_generation != generation:
            return

        if decision.should_read:
            await self._queue_automatic_read(
                adapter,
                generation,
                snapshot,
                event.chat_id,
                event.topic_id,
                msg.id,
                decision=decision,
                chat_name=event.chat_name,
                topic_name=event.topic_name,
                link=event.link,
                event=event,
                ai_policy_current=ai_policy_current
                if decision.reason == "ai_ad_detected"
                else None,
            )
            raise_if_task_stopped()

        # --- AutoReact Logic ---
        if self.chat_repo is adapter and self._account_generation == generation:
            await self.apply_autoreact(
                event.chat_id,
                event.topic_id,
                msg,
                snapshot=snapshot,
                adapter=adapter,
                generation=generation,
            )
            raise_if_task_stopped()

    async def get_read_decision(
        self,
        event: SystemEvent,
        msg: Message,
        snapshot: RuleSnapshot,
        *,
        ai_policy_current: Callable[[], bool] | None,
    ) -> ReadDecision:
        raise_if_task_stopped()
        user, rules = snapshot
        generation, adapter = self._account_generation, self.chat_repo
        if not user:
            return ReadDecision(False, "no_account")
        if RuleType.AUTOREAD in rules:
            return ReadDecision(True, "autoread_rule")

        # Outgoing messages are not unread incoming messages. Their presence at
        # the top of a dialog cannot authorize clearing an older unread message.
        if msg.is_outgoing:
            return ReadDecision(False, "outgoing")

        match = await self._match_global_autoread(user, msg)
        raise_if_task_stopped()
        if match:
            return match

        if (
            self.chat_repo is adapter
            and self._account_generation == generation
            and RuleType.AI_AUTOREAD in rules
        ):
            if ai_policy_current is None:
                return ReadDecision(False, "ai_not_evaluated")
            reason = await self._get_ai_read_reason(
                event, msg, snapshot, ai_policy_current=ai_policy_current
            )
            if reason:
                return ReadDecision(
                    True, reason, None if msg.is_service else msg.classification_text
                )

        return ReadDecision(False, "no_match_or_ai_unavailable")

    async def _read_snapshot(
        self,
        chat_id: int,
        topic_id: Optional[int],
        *,
        check_current: Callable[[], None],
    ) -> RuleSnapshot:
        check_current()
        try:
            return await self.rule_repo.get_snapshot(self.user_repo, chat_id, topic_id)
        finally:
            check_current()

    async def _snapshot_current(
        self,
        adapter: TelethonAdapter,
        generation: int,
        chat_id: int,
        topic_id: int | None,
        snapshot: RuleSnapshot,
    ) -> bool:
        def check() -> None:
            self._ensure_account_current(adapter, generation)

        try:
            current, rules = await self._read_snapshot(
                chat_id, topic_id, check_current=check
            )
        except AccountChanged:
            return False
        previous, expected = snapshot
        return (
            current is not None
            and previous is not None
            and current.automation_policy == previous.automation_policy
            and rules == expected
        )

    async def _queue_automatic_read(
        self,
        adapter: TelethonAdapter,
        generation: int,
        snapshot: RuleSnapshot,
        chat_id: int,
        topic_id: Optional[int],
        max_id: Optional[int],
        *,
        decision: ReadDecision,
        chat_name: str,
        link: Optional[str],
        topic_name: Optional[str] = None,
        event: Optional[SystemEvent] = None,
        action: str = "autoread",
        ai_policy_current: Optional[Callable[[], bool]] = None,
    ) -> bool:
        raise_if_task_stopped()
        user, rules = snapshot
        reason = decision.reason
        selective = reason not in {
            "autoread_rule",
            "autoread_rule_startup",
            "autoread_reconcile",
        }
        if (
            self.chat_repo is not adapter
            or self._account_generation != generation
            or getattr(adapter, "_retired", False)
            or not user
            or type(max_id) is not int
            or max_id <= 0
            or (
                reason == "ai_ad_detected"
                and (ai_policy_current is None or not ai_policy_current())
            )
        ):
            return False
        required = (
            RuleType.AUTOREAD
            if not selective
            else (RuleType.AI_AUTOREAD if reason == "ai_ad_detected" else None)
        )
        if required and required not in rules:
            return False

        async def validate() -> bool:
            if ai_policy_current is not None and not ai_policy_current():
                return False
            return await self._snapshot_current(
                adapter, generation, chat_id, topic_id, snapshot
            ) and (ai_policy_current is None or ai_policy_current())

        async def on_success() -> None:
            if (
                self.chat_repo is not adapter
                or self._account_generation != generation
                or getattr(adapter, "_retired", False)
            ):
                return
            if event:
                event.is_read = True
            await record_action(
                self.action_repo,
                ActionLog(
                    action=action,
                    chat_id=chat_id,
                    chat_name=(
                        f"{chat_name} (Topic {topic_name})"
                        if topic_name is not None and event is None
                        else chat_name
                    ),
                    reason=reason,
                    link=link,
                ),
            )

        accepted = await adapter.mark_automatic_as_read(
            chat_id,
            topic_id,
            max_id,
            validate,
            on_success,
            selective=selective,
            chat_name=chat_name,
            topic_name=topic_name,
            classified_text=decision.classified_text,
        )
        raise_if_task_stopped()
        return accepted

    async def _get_ai_read_reason(
        self,
        event: SystemEvent,
        msg: Message,
        snapshot: RuleSnapshot,
        *,
        ai_policy_current: Callable[[], bool],
    ) -> str:
        raise_if_task_stopped()
        user, rules = snapshot
        rule = rules[RuleType.AI_AUTOREAD]
        provider = rule.config.get("provider", "gemini")
        raw_text = msg.classification_text
        if (
            not event.chat_id
            or not user
            or not raw_text.strip()
            or provider not in ("gemini", "decisions")
            or (
                provider == "gemini" and not (self.gemini_api_key and self.gemini_model)
            )
            or (provider == "decisions" and (not self.openai_api_key or msg.is_service))
        ):
            return ""
        if len(raw_text) > AI_MAX_INPUT_CHARACTERS:
            logger.warning(
                "ai_classification_skipped",
                reason="input_limit",
                chat_id=event.chat_id,
            )
            return ""
        adapter, generation = self.chat_repo, self._account_generation
        if not ai_policy_current():
            return ""

        if not await self._snapshot_current(
            adapter, generation, event.chat_id, event.topic_id, snapshot
        ):
            return ""
        result = await self._run_ad_check(
            event, provider, raw_text, ai_policy_current, user=user
        )
        return (
            "ai_ad_detected"
            if result and result.outcome == "ad" and ai_policy_current()
            else ""
        )

    async def _run_ad_check(
        self,
        event: SystemEvent,
        provider: str,
        raw_text: str,
        authorized: Callable[[], bool],
        *,
        user: User | None = None,
        only_once: bool = False,
    ) -> AdCheck | None:
        chat_id, msg = event.chat_id, event.message_model
        if chat_id is None or msg is None or not authorized():
            return None
        key = (self._account_generation, chat_id, msg.id)
        check = None
        if provider == "decisions":
            while pending := self._decisions_in_flight.get(key):
                if (
                    only_once
                    or pending.automatic_claimed
                    or pending.message.edit_date != msg.edit_date
                    or pending.message.classification_text != raw_text
                ):
                    return None
                pending.automatic_claimed = True
                verdict = await asyncio.shield(pending.verdict)
                if not authorized():
                    return None
                if verdict is not None:
                    return verdict
            check = _DecisionsCheck(
                msg,
                asyncio.get_running_loop().create_future(),
                automatic_claimed=not only_once,
            )
            self._decisions_in_flight[key] = check
        result = None
        try:
            if only_once:
                (stored,) = await self.rule_repo.attach_ad_checks(chat_id, [msg])
                for cached in stored.ad_checks:
                    if cached.provider == provider and not cached.retryable:
                        result = cached
                        return result
            if not authorized() or self._ai_active >= AI_MAX_CONCURRENT:
                return None
            result = await self._classify_ad(
                event, provider, raw_text, authorized, user
            )
            if result and authorized():
                try:
                    await self.rule_repo.save_ad_check(chat_id, msg, result)
                    if authorized() and self.on_ad_check:
                        self.on_ad_check(event, result)
                except Exception as error:
                    logger.warning(
                        "ad_check_save_failed", category=type(error).__name__
                    )
                    if only_once:
                        return None
                raise_if_task_stopped()
                return result
            return None
        finally:
            if check is not None:
                del self._decisions_in_flight[key]
                check.verdict.set_result(result)

    async def _classify_ad(
        self,
        event: SystemEvent,
        provider: str,
        raw_text: str,
        authorized: Callable[[], bool],
        user: User | None,
    ) -> AdCheck | None:
        async def classify() -> AdCheck | None:
            if not authorized():
                return None
            raise_if_task_stopped()
            if provider == "decisions" and self.openai_api_key:
                if self._decisions_classifier is None:
                    self._decisions_classifier = DecisionsClassifier()
                score = await self._decisions_classifier.ad_probability(
                    self.openai_api_key, raw_text
                )
                if score is None:
                    return AdCheck(provider, "refused")
                return AdCheck(
                    provider,
                    "ad" if score >= AD_PROBABILITY_THRESHOLD else "below_cutoff",
                    score,
                )
            if provider == "gemini" and user:
                is_ad = await self._create_ai_classifier(user).classify_is_ad(raw_text)
                return AdCheck(provider, "ad" if is_ad is True else "not_ad")
            return None

        self._ai_active += 1
        try:
            return await run_with_task_deadline(
                classify,
                asyncio.get_running_loop().time() + AI_TIMEOUT_SECONDS,
                name="ai_classification",
            )
        except TimeoutError:
            logger.warning(
                "ai_classification_skipped", reason="timeout", chat_id=event.chat_id
            )
            return AdCheck(provider, "timeout")
        except Exception as e:
            logger.warning(
                "ai_classification_failed",
                chat_id=event.chat_id,
                category=type(e).__name__,
            )
            return AdCheck(provider, "failed")
        finally:
            self._ai_active -= 1
            try:
                if self._ai_active == 0:
                    await self._close_retired_ai_classifiers()
            finally:
                raise_if_task_stopped()

    async def apply_autoreact(
        self,
        chat_id: int,
        topic_id: Optional[int],
        message: Message,
        *,
        snapshot: RuleSnapshot,
        adapter: TelethonAdapter,
        generation: int,
    ):
        raise_if_task_stopped()
        if not snapshot[0]:
            return
        rule = snapshot[1].get(RuleType.AUTOREACT)
        decision = self._react_decision(rule, message)
        if (
            not decision.should_react
            or self.chat_repo is not adapter
            or self._account_generation != generation
            or getattr(adapter, "_retired", False)
        ):
            return

        album_key = None
        album_attempt = None
        if message.grouped_id:
            now = time.monotonic()
            completed = self._album_reaction_cache
            while completed and now - next(iter(completed.values())) >= 60:
                completed.popitem(last=False)
            album_key = (chat_id, message.grouped_id)
            if album_key in self._album_reaction_pending or album_key in completed:
                return
            album_attempt = object()
            self._album_reaction_pending[album_key] = album_attempt

        async def validate() -> bool:
            return await self._snapshot_current(
                adapter, generation, chat_id, topic_id, snapshot
            )

        async def on_complete(success: Optional[bool]) -> None:
            raise_if_task_stopped()
            # An unknown outcome must not permit another album part to react.
            if (
                success is not None
                and album_key is not None
                and self.chat_repo is adapter
                and self._account_generation == generation
                and not getattr(adapter, "_retired", False)
                and self._album_reaction_pending.get(album_key) is album_attempt
            ):
                completed_at = time.monotonic() if success else 0.0
                raise_if_task_stopped()
                self._album_reaction_pending.pop(album_key)
                if success:
                    self._album_reaction_cache[album_key] = completed_at
                    if len(self._album_reaction_cache) > 500:
                        self._album_reaction_cache.popitem(last=False)

        try:
            accepted = await adapter.send_automatic_reaction(
                chat_id, message.id, decision.emoji, validate, on_complete
            )
        except BaseException:
            if (
                album_key is not None
                and self._album_reaction_pending.get(album_key) is album_attempt
            ):
                self._album_reaction_pending.pop(album_key)
            raise
        if (
            not accepted
            and album_key is not None
            and self._album_reaction_pending.get(album_key) is album_attempt
        ):
            self._album_reaction_pending.pop(album_key)
        raise_if_task_stopped()

    @staticmethod
    def _react_decision(rule: Optional[Rule], message: Message) -> ReactDecision:
        if message.is_outgoing:
            return ReactDecision(False, reason="outgoing")
        if message.is_service:
            return ReactDecision(False, reason="service_message")
        if not rule:
            return ReactDecision(False, reason="no_rule")

        emoji = rule.config["emoji"]
        target_users = rule.config["target_users"]

        if target_users and message.sender_id not in target_users:
            return ReactDecision(False, reason="sender_mismatch")

        for reaction in message.reactions:
            if reaction.is_chosen and (
                reaction.emoji == emoji
                or (reaction.custom_emoji_id and str(reaction.custom_emoji_id) == emoji)
            ):
                return ReactDecision(False, reason="already_chosen")

        return ReactDecision(True, emoji, "rule_enabled")

    def _ensure_account_current(
        self, adapter: TelethonAdapter, generation: int
    ) -> None:
        raise_if_task_stopped()
        if (
            self.chat_repo is not adapter
            or self._account_generation != generation
            or getattr(adapter, "_retired", False)
        ):
            raise AccountChanged()

    async def run_startup_scan(self, adapter: TelethonAdapter) -> None:
        await self._run_read_scan(adapter, startup=True)

    async def reconcile_autoread(self, adapter: TelethonAdapter) -> None:
        """Repair missed updates only for explicitly enabled auto-read scopes."""
        await self._run_read_scan(adapter, startup=False)

    async def _run_read_scan(self, adapter: TelethonAdapter, *, startup: bool) -> None:
        raise_if_task_stopped()
        if (
            self.manual_only
            or self.chat_repo is not adapter
            or not adapter.is_connected()
        ):
            return
        generation = self._account_generation

        async def scan() -> None:
            try:
                await self._scan_unread(adapter, generation, startup=startup)
            except AccountChanged:
                return

        await run_with_task_deadline(scan, None, name="autoread_scan")

    @staticmethod
    def _has_global_read_rules(user: User | None) -> bool:
        return bool(
            user
            and (
                user.autoread_service_messages
                or user.autoread_polls
                or user.autoread_bots
                or user.autoread_regex
            )
        )

    async def _scan_unread(
        self, adapter: TelethonAdapter, generation: int, *, startup: bool
    ) -> None:
        def check() -> None:
            self._ensure_account_current(adapter, generation)

        explicit_reason = "autoread_rule_startup" if startup else "autoread_reconcile"
        action = "startup_read" if startup else "autoread"

        async def queue_scope(chat: Chat, topic: Chat | None = None) -> bool:
            topic_id = topic.id if topic else None
            snapshot = await self._read_snapshot(chat.id, topic_id, check_current=check)
            user, rules = snapshot
            max_id = (topic or chat).last_message_id
            if RuleType.AUTOREAD in rules:
                decision = ReadDecision(True, explicit_reason)
            elif (
                include_global
                and topic is None
                and chat.unread_count == 1
                and user is not None
                and self._has_global_read_rules(user)
            ):
                message = chat.unread_message
                if message is None:
                    messages = await adapter.get_messages(chat.id, limit=1)
                    check()
                    message = messages[0] if messages else None
                if message is None or message.is_outgoing:
                    return False
                decision = await self._match_global_autoread(user, message)
                max_id = message.id
                if not decision:
                    return False
            else:
                return False
            check()
            return await self._queue_automatic_read(
                adapter,
                generation,
                snapshot,
                chat.id,
                topic_id,
                max_id,
                decision=decision,
                chat_name=chat.name,
                topic_name=topic.name if topic else None,
                link=f"/forum/{chat.id}" if topic else f"/chat/{chat.id}",
                action=action,
            )

        check()
        include_global = startup and self._has_global_read_rules(
            await self.user_repo.get_user(self.rule_repo.user_id)
        )
        check()
        stored_rules = await self.rule_repo.get_all(rule_type=RuleType.AUTOREAD)
        check()
        scopes: dict[int, set[int | None]] = {}
        for rule in stored_rules:
            scopes.setdefault(rule.chat_id, set()).add(rule.topic_id)
        if (not scopes and not include_global) or not adapter.is_connected():
            return

        unread_chats = await adapter.get_all_unread_chats(
            None if include_global else sorted(scopes)
        )
        check()
        queued = 0
        for chat in unread_chats:
            check()
            if not chat.unread_count:
                continue
            try:
                if chat.type != ChatType.FORUM:
                    queued += await queue_scope(chat)
                    continue
                topic_ids = scopes.get(chat.id)
                if not topic_ids:
                    continue
                topics = await adapter.get_unread_topics(
                    chat.id,
                    None
                    if None in topic_ids
                    else sorted(i for i in topic_ids if i is not None),
                )
                check()
                for topic in topics:
                    check()
                    queued += await queue_scope(chat, topic)
            except AccountChanged, FloodWaitError, FloodPremiumWaitError:
                raise
            except Exception as error:
                check()
                if not startup and chat.type != ChatType.FORUM:
                    raise
                logger.warning(
                    "autoread_scan_chat_failed",
                    chat_id=chat.id,
                    category=type(error).__name__,
                )
        check()
        if startup:
            logger.info(
                "startup_scan_completed",
                chats_processed=len(unread_chats),
                reads_queued=queued,
            )

    async def set_rule(
        self,
        chat_id: int,
        topic_id: Optional[int],
        rule_type: RuleType,
        enabled: bool,
        config: Optional[Dict[str, Any]] = None,
        *,
        chat_name: str | None = None,
        topic_name: str | None = None,
    ) -> Optional[Rule]:
        guard = (
            self.ai_policy_change(chat_id)
            if rule_type == RuleType.AI_AUTOREAD
            else nullcontext()
        )
        with guard:
            return await self.rule_repo.set_scope(
                chat_id,
                topic_id,
                rule_type,
                enabled,
                config,
                chat_name=chat_name,
                topic_name=topic_name,
            )

    async def check_message_with_decisions(
        self,
        chat_id: int,
        msg_id: int,
        *,
        topic_id: int | None = None,
        revision: str | None = None,
    ) -> tuple[SystemEvent, AdCheck]:
        if not self.openai_api_key:
            raise BadRequest("OpenAI Decisions is not configured.")
        adapter, generation = self.chat_repo, self._account_generation

        def authorized() -> bool:
            self._ensure_account_current(adapter, generation)
            return True

        authorized()
        context = await adapter.get_message_context(chat_id, msg_id)
        authorized()
        if not context:
            raise BadRequest("Message not found.")
        if not context.scope_known or (
            topic_id is not None and context.topic_id != topic_id
        ):
            raise BadRequest("Message topic does not match this view.")
        msg = context.message
        if revision is not None and revision != msg.classification_hash:
            raise BadRequest("This post changed. Reload and review it before checking.")
        raw_text = msg.classification_text
        if (
            msg.is_service
            or not raw_text.strip()
            or len(raw_text) > AI_MAX_INPUT_CHARACTERS
        ):
            raise BadRequest("This post has no eligible text or caption.")
        event = SystemEvent(
            type="ad_check",
            text="",
            chat_name="",
            chat_id=chat_id,
            topic_id=context.topic_id,
            message_model=msg,
        )
        result = await self._run_ad_check(
            event, "decisions", raw_text, authorized, only_once=True
        )
        authorized()
        if result is None:
            raise BadRequest(
                "The check is busy or could not be saved. Check the post before trying again."
            )
        return event, result

    async def simulate_process_message(
        self,
        chat_id: int,
        msg_id: int,
        *,
        topic_id: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Evaluate the production decisions without enqueuing Telegram writes."""
        raise_if_task_stopped()
        adapter, generation = self.chat_repo, self._account_generation

        async def simulate() -> Dict[str, Any]:
            return await self._simulate_process_message(
                adapter, generation, chat_id, msg_id, topic_id
            )

        return await run_with_task_deadline(simulate, None, name="dry_run_processing")

    async def _simulate_process_message(
        self,
        adapter: TelethonAdapter,
        generation: int,
        chat_id: int,
        msg_id: int,
        topic_id: Optional[int],
    ) -> Dict[str, Any]:
        def ensure_current() -> None:
            self._ensure_account_current(adapter, generation)

        ensure_current()
        context = await adapter.get_message_context(chat_id, msg_id)
        ensure_current()
        if not context:
            return {"error": "Message not found"}
        if not context.scope_known:
            return {"error": "Message topic is unknown"}
        if topic_id is not None and topic_id != context.topic_id:
            return {"error": "Message does not belong to this topic"}
        topic_id, msg = context.topic_id, context.message
        snapshot = await self._read_snapshot(
            chat_id, topic_id, check_current=ensure_current
        )
        ensure_current()
        event = SystemEvent(
            type="action" if msg.is_service else "message",
            text=msg.text,
            chat_name="",
            chat_id=chat_id,
            topic_id=topic_id,
            message_model=msg,
        )
        read = await self.get_read_decision(
            event, msg, snapshot, ai_policy_current=None
        )
        ensure_current()
        read_rule = None
        if read.reason == "autoread_rule":
            read_rule = snapshot[1][RuleType.AUTOREAD]
        elif read.reason == "ai_not_evaluated":
            read_rule = snapshot[1][RuleType.AI_AUTOREAD]
        read_result: Dict[str, Any] = {
            "status": "would_read" if read.should_read else "skipped",
            "reason": read.reason,
            "inherited": bool(
                topic_id is not None and read_rule and read_rule.topic_id is None
            ),
            "safety": "not_applicable"
            if read.reason == "autoread_rule"
            else "not_checked",
        }
        if read.reason == "ai_not_evaluated":
            read_result["status"] = "not_evaluated"
        elif read.should_read and read.reason != "autoread_rule":
            allowed = await adapter.can_selectively_read(
                chat_id, topic_id, msg.id, classified_text=read.classified_text
            )
            ensure_current()
            read_result["safety"] = "passed_current_state" if allowed else "vetoed"
            if not allowed:
                read_result.update(
                    status="blocked",
                    matched_reason=read.reason,
                    reason="unread_safety_veto",
                )

        react_rule = snapshot[1].get(RuleType.AUTOREACT)
        react = self._react_decision(react_rule, msg)
        if not snapshot[0]:
            react = ReactDecision(False, reason="no_account")
        elif react.should_react and msg.grouped_id:
            album_key = (chat_id, msg.grouped_id)
            last = self._album_reaction_cache.get(album_key)
            if album_key in self._album_reaction_pending or (
                last is not None and time.monotonic() - last < 60
            ):
                react = ReactDecision(False, reason="album_already_pending_or_reacted")

        return {
            "scope": {"chat_id": chat_id, "topic_id": topic_id},
            "autoread": read_result,
            "autoreact": {
                "status": "would_react" if react.should_react else "skipped",
                "reason": react.reason,
                "detail": f"emoji: {react.emoji}"
                if react.should_react
                else react.reason,
                "inherited": bool(
                    topic_id is not None and react_rule and react_rule.topic_id is None
                ),
            },
            "note": "Current state only; queued actions are revalidated before execution.",
        }
