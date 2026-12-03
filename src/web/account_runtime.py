import asyncio
from collections.abc import Awaitable, Callable
from contextlib import AsyncExitStack

from src.adapters.telegram import TelethonAdapter
from src.adapters.valkey_repo import ValkeyActionRepository, ValkeyEventRepository
from src.application.interactors import ChatInteractor
from src.brief.scan import BriefScans
from src.config import get_settings
from src.container import account_prefix, bind_adapter_events
from src.infrastructure.event_bus import EventBus
from src.infrastructure.logging import get_logger
from src.infrastructure.maintenance import (
    job_background_maintenance,
    job_telegram_recovery,
)
from src.infrastructure.tasks import BackgroundTasks, run_with_task_deadline
from src.rules.service import RuleService
from src.rules.sqlite_repo import SqliteRuleRepository
from src.web.events import EventBroadcaster

logger = get_logger(__name__)


async def cleanup_resource(
    component: str, close: Callable[[], Awaitable[None]], *, timeout: float = 3.0
) -> None:
    def log_error(error: Exception) -> None:
        logger.error(
            "resource_cleanup_failed",
            component=component,
            category=type(error).__name__,
        )

    async def close_resource() -> None:
        try:
            async with asyncio.timeout(timeout):
                await close()
        except Exception as error:
            log_error(error)

    try:
        await run_with_task_deadline(
            close_resource,
            None,
            name=f"cleanup_{component}",
            allow_pending_cancellation=True,
        )
    except Exception as error:
        log_error(error)


def configure_account(app, account, adapter):
    settings = get_settings()
    user_id = account.account_id
    account.tg_adapter = adapter
    account.action_repo = ValkeyActionRepository(settings.VALKEY_URL, user_id=user_id)
    account.event_repo = ValkeyEventRepository(settings.VALKEY_URL, user_id=user_id)
    account.rule_service = RuleService(
        SqliteRuleRepository(settings.DB_PATH, user_id=user_id),
        account.action_repo,
        adapter,
        app.user_repo,
        gemini_api_key=settings.GEMINI_API_KEY,
        gemini_model=settings.GEMINI_MODEL,
        user_id=user_id,
    )
    account.chat_interactor = ChatInteractor(adapter, account.action_repo)
    account.managed_tasks = BackgroundTasks(logger)
    account.event_bus = bus = EventBus()
    bus.subscribe(account.chat_interactor.handle_event)

    async def broadcast(event):
        async with app.app_context():
            await account.events.broadcast(event)

    async def persist(event):
        if event.type in {"profile_updated", "chat_list_changed"} or (
            event.type == "read" and event.read_origin == "remote"
        ):
            return
        await run_with_task_deadline(
            lambda: account.event_repo.add_event(event),
            asyncio.get_running_loop().time() + 2.0,
            name="event_history_write",
        )

    bus.subscribe(broadcast)
    bus.subscribe(persist)
    bus.subscribe(account.rule_service.handle_new_message_event)
    bind_adapter_events(account, adapter)


def start_account_jobs(account):
    tasks = account.managed_tasks
    if account.tg_adapter.is_connected():
        tasks.create(account.chat_interactor.get_chat_list(), "warm_dialog_list")
    tasks.create(
        account.rule_service.run_startup_scan(account.tg_adapter), "startup_scan"
    )
    tasks.create(account.chat_interactor.run_prefetch_workers(), "chat_prefetch")
    tasks.create(
        job_telegram_recovery(
            account.rule_service,
            account.user_repo,
            account.shutdown_event,
            account.account_id,
        ),
        "telegram_recovery",
    )
    tasks.create(
        job_background_maintenance(
            account.action_repo,
            account.event_repo,
            account.chat_interactor,
            account.user_repo,
            account.shutdown_event,
            account.account_id,
        ),
        "maintenance",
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
        configure_account(
            app,
            self,
            TelethonAdapter(
                user.session_string if user else None,
                settings.TG_API_ID,
                settings.TG_API_HASH,
                saved_account_id=user.telegram_id if user else None,
            ),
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
