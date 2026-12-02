"""App-scoped service accessors."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Callable, Optional, cast

from quart import current_app, has_request_context, request

from src.adapters.telegram import TelethonAdapter
from src.adapters.valkey_repo import ValkeyActionRepository
from src.application.interactors import ChatInteractor
from src.config import get_settings
from src.domain.errors import AccountChanged
from src.infrastructure.event_bus import EventBus
from src.domain.models import SystemEvent
from src.infrastructure.logging import get_logger
from src.infrastructure.tasks import raise_if_task_stopped, run_with_task_deadline
from src.rules.service import RuleService
from src.users.sqlite_repo import SqliteUserRepository

if TYPE_CHECKING:
    from src.web.types import TypedQuart

logger = get_logger(__name__)


def _app() -> TypedQuart:
    return cast("TypedQuart", current_app._get_current_object())  # noqa: SLF001


def get_account():
    if has_request_context():
        account = getattr(request, "_account_scope", None)
        if account is not None:
            return account
    return _app()


def account_prefix(account_id: int) -> str:
    return f"/accounts/{account_id}" if account_id != 1 else ""


def account_path(path: str) -> str:
    return account_prefix(get_account().account_id) + path


@contextmanager
def account_transition() -> Iterator[None]:
    """Invalidate login-page snapshots throughout an account transition."""
    app = get_account()
    app._account_transition_revision += 1
    app._account_transition_depth += 1
    app.brief_scans.cancel()
    try:
        yield
    finally:
        app._account_transition_depth -= 1


def _get_tg_adapter() -> TelethonAdapter:
    return get_account().tg_adapter


def get_chat_interactor() -> ChatInteractor:
    return get_account().chat_interactor


def account_check() -> Callable[[], None]:
    interactor = get_chat_interactor()
    repository = getattr(request, "_account_adapter", None)
    if repository is None:
        raise AccountChanged()

    def check() -> None:
        interactor._ensure_repository_current(repository)
        if _get_tg_adapter() is not repository:
            raise AccountChanged()

    check()
    return check


def get_rule_service() -> RuleService:
    return get_account().rule_service


def get_action_repo() -> ValkeyActionRepository:
    return get_account().action_repo


def get_user_repo() -> SqliteUserRepository:
    return _app().user_repo


def get_event_bus() -> EventBus:
    return get_account().event_bus


def bind_adapter_events(app, adapter: TelethonAdapter) -> None:
    """Keep an old adapter's delayed events out of a replacement account."""

    async def dispatch(event: SystemEvent) -> None:
        await app.event_bus.dispatch(
            event,
            is_current=lambda: app.tg_adapter is adapter and not adapter._retired,
        )

    adapter.add_event_listener(dispatch)


async def reload_tg_adapter(session_string: Optional[str] = None) -> None:
    with account_transition():
        await _reload_tg_adapter(session_string)


async def _reload_tg_adapter(session_string: Optional[str]) -> None:
    app = get_account()

    def ensure_active() -> None:
        raise_if_task_stopped()
        if _app().shutdown_event.is_set() or app.shutdown_event.is_set():
            raise RuntimeError("Application is shutting down")

    ensure_active()
    settings = get_settings()
    new_adapter = TelethonAdapter(
        session_string=session_string,
        api_id=settings.TG_API_ID,
        api_hash=settings.TG_API_HASH,
    )

    old_adapter = app.tg_adapter
    try:
        bind_adapter_events(app, new_adapter)
        old_adapter.retire()
        app.events.invalidate_clients()

        async def retire_old_adapter() -> None:
            try:
                ensure_active()
                await app.rule_service.retire_account()
                ensure_active()
                await old_adapter.disconnect()
            finally:
                ensure_active()

        # A cleanup dependency may clear its task's cancellation. Keep the
        # requesting task as owner and publish only after the child is joined.
        await run_with_task_deadline(
            retire_old_adapter, None, name="adapter_replacement_cleanup"
        )
        ensure_active()
    except BaseException:
        # Until published, this adapter belongs to the replacement attempt.
        try:
            await new_adapter.disconnect()
        except Exception as error:
            logger.error("replacement_cleanup_failed", category=type(error).__name__)
        raise
    app.tg_adapter = new_adapter
    app.chat_interactor.replace_repository(new_adapter)
    app.rule_service.chat_repo = new_adapter
