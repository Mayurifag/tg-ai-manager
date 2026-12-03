import asyncio
import secrets
import time

from quart import Blueprint, current_app, redirect, render_template, request

from src.application.interactors import CHAT_PAGE_SIZE
from src.container import account_prefix
from src.domain.errors import AccountChanged, TelegramUnavailable
from src.web.account_runtime import AccountRuntime
from src.requests import BadRequest, query_values
from src.infrastructure.logging import get_logger

accounts_bp = Blueprint("accounts", __name__)
logger = get_logger(__name__)


def account_options(app):
    options = []
    for account_id, username in app.saved_account_labels.items():
        account = app if account_id == app.account_id else app.accounts.get(account_id)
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
            account_id = secrets.randbelow(2**53 - 2) + 2
            while account_id in app.accounts:
                account_id = secrets.randbelow(2**53 - 2) + 2
            app.accounts[account_id] = AccountRuntime(app, account_id)
            app.pending_account_id = account_id
        return redirect(f"{account_prefix(app.pending_account_id)}/login")


@accounts_bp.get("/accounts/all")
async def feed():
    app = current_app._get_current_object()
    try:
        params = query_values({"page", "fragment", "refresh", "through"})
        raw_page = params.get("page", "1")
        fragment = params.get("fragment", "0")
        refresh = params.get("refresh", "0")
        through = params.get("through", "0")
        if (
            not raw_page.isascii()
            or not raw_page.isdecimal()
            or len(raw_page) > 8
            or int(raw_page) < 1
            or fragment not in {"0", "1"}
            or refresh not in {"0", "1"}
            or through not in {"0", "1"}
            or (through == "1" and fragment != "1")
        ):
            raise BadRequest("Invalid page")
    except BadRequest as error:
        return str(error), 400

    options = account_options(app)
    if not options and fragment == "0":
        return redirect("/login")
    if len(options) == 1:
        destination = f"{options[0][2]}/"
        if fragment == "1":
            return "", 204, {"X-Account-Redirect": destination}
        return redirect(destination)
    request._combined_account_snapshot = (
        app.saved_account_labels.copy(),
        tuple(
            (account_id, account, account.tg_adapter)
            for account_id, _, _, account in options
        ),
    )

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
            if fragment == "0" and refresh == "0" and raw_page == "1":
                preview = account.chat_interactor.navigation_preview()
                if preview is not None:
                    stale = True
                    return adapter, preview
            async with asyncio.timeout(8):
                rows = await account.chat_interactor.get_chat_list(
                    refresh=refresh == "1", check_current=check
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
        if account_id != app.account_id and app.accounts.get(account_id) is not account:
            continue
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
    page = int(raw_page)
    end = page * CHAT_PAGE_SIZE
    offset = 0 if through == "1" else end - CHAT_PAGE_SIZE
    started = time.monotonic()
    result = await render_template(
        "index/combined_chats.html.j2" if fragment == "1" else "index/combined.html.j2",
        rows=items[offset:end],
        unavailable=unavailable,
        page_number=page,
        first_page=offset == 0,
        has_next=end < len(items),
        available=bool(items),
        stale=stale,
    )
    logger.info(
        "feed_render",
        view="combined",
        duration_ms=round((time.monotonic() - started) * 1000),
    )
    return result
