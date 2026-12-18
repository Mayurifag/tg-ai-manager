import asyncio
from collections.abc import Awaitable, Callable, Iterator
from contextlib import AsyncExitStack, contextmanager

from src.adapters.telegram import TelethonAdapter
from src.adapters.valkey_repo import ValkeyActionRepository, ValkeyEventRepository
from src.application.interactors import ChatInteractor
from src.brief.scan import BriefScans
from src.config import get_settings
from src.container import account_prefix
from src.domain.errors import AccountChanged
from src.domain.models import AdCheck, SystemEvent
from src.infrastructure.event_bus import EventBus
from src.infrastructure.logging import get_logger
from src.infrastructure.maintenance import (
    job_background_maintenance,
    job_startup_scan,
    job_telegram_recovery,
)
from src.infrastructure.tasks import (
    BackgroundTasks,
    raise_if_task_stopped,
    run_with_task_deadline,
)
from src.rules.service import RuleService
from src.rules.sqlite_repo import SqliteRuleRepository
from src.web.events import EventBroadcaster

logger = get_logger(__name__)


async def cleanup_resource(
    component: str, close: Callable[[], Awaitable[None]], *, timeout: float = 3.0
) -> None:
    try:
        await run_with_task_deadline(
            close,
            asyncio.get_running_loop().time() + timeout,
            name=f"cleanup_{component}",
            allow_pending_cancellation=True,
        )
    except Exception as error:
        logger.error(
            "resource_cleanup_failed",
            component=component,
            category=type(error).__name__,
        )


class AccountRuntime:
    def __init__(self, app, account_id, user=None):
        settings = get_settings()
        self.account_id = account_id
        self.user_repo = app.user_repo
        self.brief_store = app.brief_store
        self.brief_scans = BriefScans()
        self.brief_ai_lock = asyncio.Lock()
        self.brief_ai_retry = {}
        self.login_lock = app.login_lock
        self.shutdown_event = asyncio.Event()
        self.events = EventBroadcaster(prefix=account_prefix(account_id))
        self._account_transition_revision = 0
        self._account_transition_depth = 0
        self.failed_relink: tuple[str, str] | None = None
        self.tg_adapter = self._new_adapter(user)
        self.action_repo = ValkeyActionRepository(
            settings.VALKEY_URL, user_id=account_id
        )
        self.event_repo = ValkeyEventRepository(settings.VALKEY_URL, user_id=account_id)
        self.rule_service = RuleService(
            SqliteRuleRepository(settings.DB_PATH, user_id=account_id),
            self.action_repo,
            self.tg_adapter,
            self.user_repo,
            manual_only=settings.MANUAL_ONLY,
            gemini_api_key=settings.GEMINI_API_KEY,
            gemini_model=settings.GEMINI_MODEL,
            openai_api_key=settings.OPENAI_API_KEY,
            on_ad_check=self._ad_check_changed,
        )
        self.chat_interactor = ChatInteractor(
            self.tg_adapter,
            self.action_repo,
            observe_dialogs=self.rule_service.rule_repo.observe_dialogs,
            attach_ad_checks=self.rule_service.rule_repo.attach_ad_checks,
        )
        self.managed_tasks = BackgroundTasks(logger)
        self.event_bus = EventBus()

        async def broadcast(event):
            async with app.app_context():
                await self.events.broadcast(event)

        self.event_bus.subscribe(self.chat_interactor.handle_event)
        self.event_bus.subscribe(broadcast)
        self.event_bus.subscribe(self._persist_event)
        self.event_bus.subscribe(self.rule_service.handle_new_message_event)

    def _ad_check_changed(self, event: SystemEvent, result: AdCheck):
        if event.chat_id is None:
            raise ValueError("An ad check requires a chat")
        self.chat_interactor.ad_check_changed(event.chat_id, event.topic_id)
        self.events.notify_ad_check(event, result)

    def _new_adapter(self, user=None) -> TelethonAdapter:
        settings = get_settings()
        adapter = TelethonAdapter(
            user.session_string if user else None,
            settings.TG_API_ID,
            settings.TG_API_HASH,
            saved_account_id=user.telegram_id if user else None,
        )

        async def dispatch(event: SystemEvent) -> None:
            await self.event_bus.dispatch(
                event,
                is_current=lambda: self.tg_adapter is adapter and not adapter._retired,
            )

        adapter.event_sink = dispatch
        return adapter

    async def _persist_event(self, event: SystemEvent) -> None:
        if event.type in {
            "profile_updated",
            "chat_list_changed",
            "resync_required",
        } or (event.type == "read" and event.read_origin == "remote"):
            return
        await run_with_task_deadline(
            lambda: self.event_repo.add_event(event),
            asyncio.get_running_loop().time() + 2.0,
            name="event_history_write",
        )

    @contextmanager
    def transition(self) -> Iterator[None]:
        self._account_transition_revision += 1
        self._account_transition_depth += 1
        self.brief_scans.cancel()
        try:
            yield
        finally:
            self._account_transition_depth -= 1

    async def restart_login(self) -> TelethonAdapter:
        def check() -> None:
            raise_if_task_stopped()
            if self.shutdown_event.is_set():
                raise AccountChanged()

        check()
        adapter = self._new_adapter()
        old = self.tg_adapter

        async def retire_old() -> None:
            try:
                check()
                await self.rule_service.retire_account()
                check()
                await old.disconnect()
            finally:
                check()

        with self.transition():
            try:
                old.retire()
                self.events.invalidate_clients()
                await run_with_task_deadline(
                    retire_old, None, name="adapter_replacement_cleanup"
                )
                check()
            except BaseException:
                await cleanup_resource("replacement_telegram", adapter.disconnect)
                raise
            self.failed_relink = None
            self._publish_adapter(adapter)
        return adapter

    def _publish_adapter(self, adapter: TelethonAdapter) -> None:
        self.tg_adapter = adapter
        self.chat_interactor.replace_repository(adapter)
        self.rule_service.chat_repo = adapter

    async def restore_saved_login(self, attempt: TelethonAdapter, user) -> None:
        if (
            self.shutdown_event.is_set()
            or self.tg_adapter is not attempt
            or attempt._source_session_string
            or not user
            or not user.session_string
        ):
            return
        with self.transition():
            saved = self._new_adapter(user)
            status = attempt.get_qr_status()
            if attempt._login_attempt_id and status in {"expired", "error"}:
                self.failed_relink = (attempt._login_attempt_id, status)
            attempt.retire()
            self._publish_adapter(saved)
            await cleanup_resource("failed_relink", attempt.disconnect)

    async def watch_relink(self, attempt, user, qr_task) -> None:
        await asyncio.shield(qr_task)
        if attempt.get_qr_status() in {"expired", "error"}:
            async with self.login_lock:
                await self.restore_saved_login(attempt, user)

    def schedule_startup_scan(self, adapter) -> None:
        self.managed_tasks.create(
            job_startup_scan(
                self.rule_service, self.chat_interactor, adapter, self.shutdown_event
            ),
            "startup_scan",
        )

    def start_jobs(self) -> None:
        tasks = self.managed_tasks
        tasks.create(self.chat_interactor.run_prefetch_workers(), "chat_prefetch")
        tasks.create(
            job_telegram_recovery(
                self.rule_service,
                self.user_repo,
                self.shutdown_event,
                self.account_id,
                self.schedule_startup_scan,
            ),
            "telegram_recovery",
        )
        tasks.create(
            job_background_maintenance(
                self.action_repo,
                self.event_repo,
                self.rule_service.rule_repo,
                self.chat_interactor,
                self.user_repo,
                self.shutdown_event,
                self.account_id,
            ),
            "maintenance",
        )

    def stop(self):
        self.shutdown_event.set()
        self.tg_adapter.retire()
        self.events.close()

    async def close(self):
        self.stop()
        async with AsyncExitStack() as cleanup:
            for name, close in (
                ("action_repo", self.action_repo.close),
                ("event_repo", self.event_repo.close),
                ("telegram", self.chat_interactor.shutdown),
                ("ai_clients", self.rule_service.retire_account),
                ("background_tasks", self.managed_tasks.shutdown),
            ):
                cleanup.push_async_callback(cleanup_resource, name, close, timeout=4)
