from __future__ import annotations

from typing import TYPE_CHECKING, Callable, cast

from quart import current_app as app_proxy

from src.domain.errors import AccountChanged
from src.requests import request

if TYPE_CHECKING:
    from src.adapters.telegram import TelethonAdapter
    from src.adapters.valkey_repo import ValkeyActionRepository
    from src.application.interactors import ChatInteractor
    from src.rules.service import RuleService
    from src.users.sqlite_repo import SqliteUserRepository
    from src.web.account_runtime import AccountRuntime
    from src.web.types import TypedQuart


current_app = cast("TypedQuart", app_proxy)


def get_app() -> TypedQuart:
    return cast("TypedQuart", app_proxy._get_current_object())


def get_account() -> AccountRuntime:
    return request._account_scope


def account_prefix(account_id: int) -> str:
    return f"/accounts/{account_id}"


def account_path(path: str) -> str:
    return account_prefix(get_account().account_id) + path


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
    return current_app.user_repo
