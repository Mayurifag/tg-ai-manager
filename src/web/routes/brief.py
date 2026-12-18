import asyncio
from contextlib import aclosing, asynccontextmanager
from email.utils import parsedate_to_datetime
from math import ceil
from time import time

from google.genai.errors import APIError
from quart import Blueprint, abort, jsonify, request
from werkzeug.exceptions import NotFound

from src.ai.gemini import GeminiJSON
from src.brief.drafts import draft_batches, draft_context, valid_text
from src.brief.profile import PROFILE_FIELDS
from src.brief.scan import BriefUnavailable, TelegramReadCoolingDown, run_scan
from src.brief.store import EMPTY_SCAN, ScanOutdated, scan_cooldown_remaining
from src.config import get_settings
from src.container import get_account
from src.domain.errors import AccountChanged, TelegramUnavailable
from src.infrastructure.logging import get_logger
from src.requests import (
    BadRequest,
    bool_value,
    optional_empty_json_body,
    optional_int,
    query_values,
    reject_unknown,
    require_account_token,
    require_body,
    require_int,
)

brief_bp = Blueprint("brief", __name__, url_prefix="/api/chat/<int:chat_id>/brief")
logger = get_logger(__name__)
BRIEF_REVISION_HEADER = "X-Brief-Deletion-Revision"
GEMINI_PAUSE_MESSAGE = "Gemini requested a pause. Try again later."


@brief_bp.errorhandler(BriefUnavailable)
async def brief_unavailable(error):
    if error.retry_after is None:
        return jsonify({"error": str(error)}), 503
    return jsonify({"error": str(error)}), 429, {"Retry-After": str(error.retry_after)}


@brief_bp.errorhandler(BadRequest)
async def invalid_brief_request(error):
    return jsonify({"error": str(error)}), 400


def gemini_scope():
    app = get_account()
    adapter = getattr(request, "_account_adapter", None)
    if adapter is None:
        raise AccountChanged()
    require_account_token(adapter)
    account_id = adapter.verified_account_id
    revision = app._account_transition_revision

    def check():
        app.chat_interactor._ensure_repository_current(adapter)
        if (
            app.tg_adapter is not adapter
            or app.shutdown_event.is_set()
            or app._account_transition_depth
            or app._account_transition_revision != revision
            or adapter.verified_account_id != account_id
            or type(account_id) is not int
            or account_id <= 0
        ):
            raise AccountChanged()

    check()
    return app, adapter, account_id, check


def brief_scope(chat_id: int):
    app, adapter, account_id, check = gemini_scope()
    if chat_id == account_id:
        abort(404)
    return app, adapter, (account_id, chat_id), check


async def open_history(app, adapter, scope, check):
    async def check_cooldown():
        async with app.login_lock:
            check()
            await check_telegram_cooldown(app, scope, check)

    try:
        async with asyncio.timeout(12):
            history = await adapter.open_brief_history(scope[1], check, check_cooldown)
    except TimeoutError:
        check()
        raise BriefUnavailable("Telegram did not respond. Try again.") from None
    check()
    if history is None:
        abort(404)
    return history


def retry_after(response) -> int:
    value = (getattr(response, "headers", None) or {}).get("Retry-After") or ""
    if value.isascii() and value.isdecimal() and len(value) < 8:
        return max(1, int(value))
    if value:
        try:
            return max(1, ceil(parsedate_to_datetime(value).timestamp() - time()))
        except ValueError, OverflowError, OSError:
            pass
    return 60


def gemini_cooldown_remaining(app, account_id) -> float:
    return max(
        0.0,
        app.brief_ai_retry.get(account_id, 0) - asyncio.get_running_loop().time(),
    )


def check_gemini_cooldown(app, account_id):
    if remaining := gemini_cooldown_remaining(app, account_id):
        raise BriefUnavailable(GEMINI_PAUSE_MESSAGE, ceil(remaining))


async def telegram_cooldown_remaining(app, scope, check) -> float:
    status = await app.brief_store.scan(scope)
    check()
    return scan_cooldown_remaining(status)


async def check_brief_cooldown(app, scope, check):
    telegram_wait = await telegram_cooldown_remaining(app, scope, check)
    gemini_wait = gemini_cooldown_remaining(app, scope[0])
    if remaining := max(gemini_wait, telegram_wait):
        message = (
            GEMINI_PAUSE_MESSAGE
            if remaining == gemini_wait
            else "The service requested a pause. Try again later."
        )
        raise BriefUnavailable(message, ceil(remaining))


@asynccontextmanager
async def record_telegram_flood_wait(app, scope, check, *, reservation=None):
    try:
        yield
    except TelegramUnavailable as error:
        if error.retry_after is not None:
            async with app.login_lock:
                check()
                message = (
                    str(error)
                    if reservation is not None
                    and app.brief_scans.is_reserved(reservation)
                    else None
                )
                await app.brief_store.record_scan_issue(
                    scope,
                    message,
                    error.retry_after,
                    on_commit=lambda: app.events.notify_brief_cooldown(scope[1]),
                )
                check()
        raise


async def check_telegram_cooldown(app, scope, check):
    if remaining := await telegram_cooldown_remaining(app, scope, check):
        raise TelegramReadCoolingDown(
            "Telegram is temporarily unavailable. Try again later.", ceil(remaining)
        )


async def verify_profile_chat(app, adapter, scope, check):
    async with record_telegram_flood_wait(app, scope, check):
        await open_history(app, adapter, scope, check)


@asynccontextmanager
async def account_gemini(app, account_id, check):
    async with asyncio.timeout(35), app.brief_ai_lock:
        check()
        check_gemini_cooldown(app, account_id)
        user = await app.user_repo.get_user(app.account_id)
        check()
        if not user or user.telegram_id != account_id:
            raise AccountChanged()
        settings = get_settings()
        api_key = settings.GEMINI_API_KEY
        model = settings.GEMINI_MODEL
        if not api_key or not model:
            raise BriefUnavailable("Configure the deployment Gemini API key and model.")
        client = None
        try:
            client = GeminiJSON(api_key, model, timeout_ms=25_000)
            yield client
        except AccountChanged, ScanOutdated:
            raise
        except Exception as error:
            check()
            logger.warning("brief_gemini_failed", category=type(error).__name__)
            if isinstance(error, APIError) and error.code == 429:
                seconds = retry_after(error.response)
                now = asyncio.get_running_loop().time()
                app.brief_ai_retry = {
                    id: until for id, until in app.brief_ai_retry.items() if until > now
                }
                app.brief_ai_retry[account_id] = now + seconds
                app.events.notify_brief_cooldown()
                raise BriefUnavailable(GEMINI_PAUSE_MESSAGE, seconds) from None
            raise BriefUnavailable(
                "Gemini could not complete the request. Try again."
            ) from None
        finally:
            if client is not None:
                try:
                    async with asyncio.timeout(3):
                        await client.close()
                except Exception as error:
                    logger.warning(
                        "brief_gemini_close_failed", category=type(error).__name__
                    )


@brief_bp.get("")
async def get_brief(chat_id):
    app, adapter, scope, check = brief_scope(chat_id)
    await verify_profile_chat(app, adapter, scope, check)
    result = await app.brief_store.profile(scope)
    check()
    return jsonify(result)


@brief_bp.post("/profile")
async def save_profile(chat_id):
    app, adapter, scope, check = brief_scope(chat_id)
    data = require_body(await request.get_json())
    reject_unknown(data, set(PROFILE_FIELDS))
    profile = {}
    for field, value in data.items():
        if isinstance(value, str) and not value.strip():
            continue
        if field == "age":
            if type(value) is not int or not 0 <= value <= 130:
                raise BadRequest("Age must be a whole number from 0 to 130.")
            profile[field] = value
        else:
            if not valid_text(value, 200):
                raise BadRequest(f"Invalid {PROFILE_FIELDS[field]}.")
            profile[field] = value.strip()
    await verify_profile_chat(app, adapter, scope, check)
    async with app.login_lock:
        check()
        result = await app.brief_store.save_profile(scope, profile)
        check()
    return jsonify(result)


@brief_bp.post("/drafts")
async def suggest_replies(chat_id):
    app, adapter, scope, check = brief_scope(chat_id)
    data = require_body(await request.get_json())
    reject_unknown(data, {"intent"})
    intent = data.get("intent", "")
    if intent != "" and not valid_text(intent, 500):
        raise BadRequest("Enter a reply intent of up to 500 characters.")
    await check_brief_cooldown(app, scope, check)
    try:
        async with record_telegram_flood_wait(app, scope, check):
            history = await open_history(app, adapter, scope, check)
            async with asyncio.timeout(20):
                context = await draft_context(history)
    except TimeoutError:
        check()
        raise BriefUnavailable("Telegram did not respond. Try again.") from None
    check()
    if context is None:
        return jsonify({"error": "No message is available to reply to."}), 404
    if intent:
        context["reply_intent"] = intent.strip()

    async def read_facts() -> dict[int, dict]:
        async with app.login_lock:
            check()
            current = await app.brief_store.draft_facts(scope, context)
            check()
        return current

    drafts = None
    facts = {}
    try:
        async with account_gemini(app, scope[0], check) as gemini:
            facts = await read_facts()
            if facts:
                context["current_facts"] = list(facts.values())

            async def can_retry() -> bool:
                return await read_facts() == facts

            async with aclosing(
                draft_batches(gemini, context, can_retry=can_retry)
            ) as batches:
                async for batch in batches:
                    check()
                    drafts = batch
    except (BriefUnavailable, TimeoutError) as error:
        if drafts is None:
            check()
            if isinstance(error, TimeoutError):
                raise BriefUnavailable("Gemini did not respond. Try again.") from None
            raise
    if await read_facts() != facts:
        return jsonify({"error": "Saved facts changed. Generate new drafts."}), 409
    return jsonify({"drafts": drafts, "msg_id": context["target"]["id"]})


@brief_bp.get("/memory")
async def memory(chat_id):
    app, adapter, scope, check = brief_scope(chat_id)
    scans = app.brief_scans
    store = app.brief_store
    if request.method == "HEAD":
        async with app.login_lock:
            check()
            return "", 204, {BRIEF_REVISION_HEADER: str(store.deletion_revision)}
    verified_peer = False
    while True:
        scan_revision = scans.revision
        deletion_revision = store.deletion_revision
        scan_issue_revision = store.scan_issue_revision
        was_running = scans.active(scope)
        result = await store.memory(scope)
        check()
        if (
            deletion_revision != store.deletion_revision
            or scan_issue_revision != store.scan_issue_revision
        ):
            continue
        scan_status = result["scan"]
        telegram_wait = scan_cooldown_remaining(scan_status)
        if (
            not verified_peer
            and not scans.active(scope)
            and not telegram_wait
            and dict(scan_status, retry_at=None) == EMPTY_SCAN
        ):
            async with record_telegram_flood_wait(app, scope, check):
                await open_history(app, adapter, scope, check)
            verified_peer = True
            continue
        running = scans.active(scope)
        if running or (not was_running and scan_revision == scans.revision):
            retry_after = max(
                gemini_cooldown_remaining(app, scope[0]),
                telegram_wait,
            )
            response = jsonify(dict(result, running=running, retry_after=retry_after))
            response.headers[BRIEF_REVISION_HEADER] = str(deletion_revision)
            return response


@brief_bp.get("/archive")
async def archive(chat_id):
    app, _, scope, check = brief_scope(chat_id)
    before = optional_int(query_values({"before"}), "before")
    if before is not None and before <= 0:
        raise BadRequest("Invalid archive page.")
    store = app.brief_store
    while True:
        deletion_revision = store.deletion_revision
        result = await store.archive(scope, before)
        check()
        if deletion_revision == store.deletion_revision:
            response = jsonify(result)
            response.headers[BRIEF_REVISION_HEADER] = str(deletion_revision)
            return response


@brief_bp.post("/scan")
async def scan(chat_id):
    app, adapter, scope, check = brief_scope(chat_id)
    await optional_empty_json_body()
    scans = app.brief_scans
    async with app.login_lock:
        check()
        if scans.running_or_busy(scope):
            return jsonify({"running": True}), 202
        await check_brief_cooldown(app, scope, check)
        reservation = scans.reserve(scope)

    try:
        async with record_telegram_flood_wait(
            app, scope, check, reservation=reservation
        ):
            history = await open_history(app, adapter, scope, check)

        async def run():
            await run_scan(
                app.brief_store,
                scope,
                history,
                lambda: account_gemini(app, scope[0], check),
                app.login_lock,
                check,
                lambda: app.events.notify_brief_cooldown(chat_id),
            )

        def notify_change():
            try:
                check()
            except AccountChanged:
                return
            app.events.notify_brief_scan_changed(chat_id)

        running = scans.start(
            app.managed_tasks, reservation, run, on_change=notify_change
        )
        return jsonify({"running": running}), 202
    finally:
        scans.release(reservation)


@brief_bp.post("/scan/pause")
async def pause_scan(chat_id):
    app, _, scope, check = brief_scope(chat_id)
    await optional_empty_json_body()
    check()
    app.brief_scans.cancel(scope)
    return jsonify({"status": "pausing"}), 202


@brief_bp.post("/clear")
async def clear_memory(chat_id):
    app, _, scope, check = brief_scope(chat_id)
    await optional_empty_json_body()
    check()
    app.brief_scans.cancel(scope)
    await app.brief_store.clear(
        scope, on_delete=lambda: app.events.notify_brief_deletion(chat_id, None)
    )
    check()
    return jsonify({"status": "cleared"})


@brief_bp.post("/fact/<int:fact_id>")
async def edit_fact(chat_id, fact_id):
    app, _, scope, check = brief_scope(chat_id)
    require_int({"fact_id": fact_id}, "fact_id")
    body = require_body(await request.get_json())
    action = body.get("action")
    if action == "pin":
        reject_unknown(body, {"action", "value"})
        value = bool_value(body, "value")
    elif action == "edit":
        reject_unknown(body, {"action", "value"})
        value = body.get("value")
        if not valid_text(value, 360):
            raise BadRequest("Enter fact text of up to 360 characters.")
        value = value.strip()
    elif action == "remove":
        reject_unknown(body, {"action"})
        value = None
    else:
        raise BadRequest("Unknown fact action.")
    check()
    changed = await app.brief_store.edit_fact(
        scope,
        fact_id,
        action,
        value,
        on_delete=lambda: app.events.notify_brief_deletion(chat_id, fact_id),
    )
    check()
    if not changed:
        return jsonify({"error": "Saved fact is unavailable."}), 404
    return jsonify({"status": "saved"})


@brief_bp.get("/source/<int:fact_id>/<int:msg_id>")
async def source(chat_id, fact_id, msg_id):
    app, adapter, scope, check = brief_scope(chat_id)
    require_int({"fact_id": fact_id}, "fact_id")
    require_int({"msg_id": msg_id}, "msg_id")

    async def current_evidence():
        async with app.login_lock:
            check()
            evidence = await app.brief_store.evidence(scope, fact_id, msg_id)
            check()
        return evidence

    if request.method == "HEAD":
        return "", 204 if await current_evidence() is not None else 404

    evidence = await app.brief_store.evidence(scope, fact_id, msg_id)
    check()
    if evidence is None:
        return jsonify({"error": "Saved source is unavailable in this chat."}), 404
    current = None
    status = "unavailable"
    try:
        async with record_telegram_flood_wait(app, scope, check):
            history = await open_history(app, adapter, scope, check)
            async with asyncio.timeout(15):
                current = (await history.exact([msg_id])).get(msg_id)
    except NotFound:
        pass
    except TelegramUnavailable, BriefUnavailable, TimeoutError:
        status = "unreachable"
    evidence = await current_evidence()
    if evidence is None:
        return jsonify({"error": "Saved source is unavailable in this chat."}), 404
    return jsonify(
        {
            "saved": evidence,
            "status": "available" if current else status,
            "current": (
                {
                    "text": current.text,
                    "speaker": "me" if current.outgoing else "peer",
                }
                if current
                else None
            ),
        }
    )
