import asyncio
import secrets
import time
from dataclasses import dataclass

from quart import Blueprint, current_app, redirect, render_template, request

from src.adapters.telegram import TelethonAdapter
from src.application.chat_snapshots import ChatSnapshotExpired
from src.application.interactors import CHAT_PAGE_SIZE
from src.container import account_prefix
from src.domain.errors import AccountChanged, TelegramUnavailable
from src.domain.models import Chat
from src.web.account_runtime import AccountRuntime
from src.requests import BadRequest, query_values
from src.infrastructure.logging import get_logger

accounts_bp = Blueprint("accounts", __name__)
logger = get_logger(__name__)

type CombinedScope = tuple[
    dict[int, str | None], tuple[tuple[int, AccountRuntime, TelethonAdapter, bool], ...]
]


@dataclass(frozen=True)
class CombinedSnapshot:
    scope: CombinedScope
    items: list[tuple[Chat, int, str, str, int | None]]
    unavailable: list[tuple[str, str]]


def combined_scope_is_current(app, scope: CombinedScope) -> bool:
    labels, accounts = scope
    return labels == app.saved_account_labels and all(
        app.accounts.get(account_id) is account
        and account.tg_adapter is adapter
        and adapter.is_connected() == connected
        for account_id, account, adapter, connected in accounts
    )


def account_options(app):
    options = []
    for account_id, username in app.saved_account_labels.items():
        account = app.accounts.get(account_id)
        if account is not None:
            adapter = account.tg_adapter
            options.append(
                (
                    account_id,
                    adapter.display_name or username or "Telegram account",
                    account_prefix(account_id),
                    account,
                )
            )
    return options


@accounts_bp.get("/accounts/add")
async def add():
    app = current_app._get_current_object()
    async with app.login_lock:
        if app.shutdown_event.is_set():
            return "Application is shutting down", 503
        if app.pending_account_id is None:
            account_id = secrets.randbelow(2**53 - 1) + 1
            while account_id in app.accounts:
                account_id = secrets.randbelow(2**53 - 1) + 1
            app.accounts[account_id] = AccountRuntime(app, account_id)
            app.pending_account_id = account_id
        return redirect(f"{account_prefix(app.pending_account_id)}/login")


@accounts_bp.get("/")
async def home():
    return redirect("/accounts/all")


@accounts_bp.get("/accounts/all")
async def feed():
    app = current_app._get_current_object()
    try:
        params = query_values({"page", "fragment", "refresh", "through", "snapshot"})
        raw_page = params.get("page", "1")
        fragment = params.get("fragment", "0")
        refresh = params.get("refresh", "0")
        through = params.get("through", "0")
        token = params.get("snapshot")
        if (
            not raw_page.isascii()
            or not raw_page.isdecimal()
            or len(raw_page) > 8
            or int(raw_page) < 1
            or fragment not in {"0", "1"}
            or refresh not in {"0", "1"}
            or through not in {"0", "1"}
            or (through == "1" and fragment != "1")
            or (int(raw_page) > 1 and through == "0" and not token)
            or (token is not None and (not token or len(token) > 128))
            or (token and (fragment != "1" or refresh == "1" or through == "1"))
        ):
            raise BadRequest("Invalid page")
    except BadRequest as error:
        return str(error), 400

    options = account_options(app)
    if len(options) < 2:
        destination = f"{options[0][2]}/" if options else "/accounts/add"
        if fragment == "1":
            return "", 204, {"X-Account-Redirect": destination}
        return redirect(destination)
    stale = False
    if token:
        try:
            snapshot = app.combined_snapshots.get(token)
        except ChatSnapshotExpired:
            return "Chat list expired", 410
        if not combined_scope_is_current(app, snapshot.scope):
            return "Chat list expired", 410
    else:
        scope = (
            app.saved_account_labels.copy(),
            tuple(
                (
                    account_id,
                    account,
                    account.tg_adapter,
                    account.tg_adapter.is_connected(),
                )
                for account_id, _, _, account in options
            ),
        )
        snapshot, stale = await _combined_snapshot(
            options, scope, refresh=refresh == "1", preview=fragment == "0"
        )
        if not combined_scope_is_current(app, scope):
            raise AccountChanged()
        token = app.combined_snapshots.put(snapshot)
    request._combined_account_snapshot = snapshot.scope

    page = int(raw_page)
    end = page * CHAT_PAGE_SIZE
    offset = 0 if through == "1" else end - CHAT_PAGE_SIZE
    started = time.monotonic()
    result = await render_template(
        "index/combined_chats.html.j2" if fragment == "1" else "index/combined.html.j2",
        rows=snapshot.items[offset:end],
        unavailable=snapshot.unavailable,
        first_page=offset == 0,
        next_page=page + 1 if end < len(snapshot.items) else None,
        snapshot=token,
        stale=stale,
    )
    logger.info(
        "feed_render",
        view="combined",
        duration_ms=round((time.monotonic() - started) * 1000),
    )
    return result


async def _combined_snapshot(
    options, scope: CombinedScope, *, refresh: bool, preview: bool
):
    stale = False

    async def load(option):
        nonlocal stale
        _, _, _, account = option
        adapter = account.tg_adapter

        def check():
            if account.tg_adapter is not adapter or not adapter.is_connected():
                raise AccountChanged()

        try:
            check()
            if preview and not refresh:
                cached = account.chat_interactor.navigation_preview()
                if cached is not None:
                    stale = True
                    return adapter, cached
            async with asyncio.timeout(8):
                rows = await account.chat_interactor.get_chat_list(
                    refresh=refresh, check_current=check
                )
                check()
            return adapter, rows
        except AccountChanged, TelegramUnavailable, TimeoutError:
            return adapter, None

    items = []
    unavailable = []
    for option, (adapter, chats) in zip(
        options,
        await asyncio.gather(*(load(option) for option in options)),
        strict=True,
    ):
        account_id, label, prefix, account = option
        if (
            chats is None
            or account.tg_adapter is not adapter
            or not adapter.is_connected()
        ):
            unavailable.append((prefix, label))
            continue
        avatar_id = adapter.profile_avatar_id
        items.extend((chat, account_id, label, prefix, avatar_id) for chat in chats)

    items.sort(
        key=lambda item: (
            item[0].unread_count <= 0,
            -item[0].last_message_date.timestamp()
            if item[0].last_message_date is not None
            else float("inf"),
            item[1],
            item[0].id,
        )
    )
    return CombinedSnapshot(scope, items, unavailable), stale
