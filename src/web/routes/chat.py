import asyncio
import re
import time

from quart import Blueprint, Response, abort, jsonify, render_template

from src.ai.prompts import prompt
from src.brief.drafts import valid_text
from src.brief.scan import BriefUnavailable
from src.application.interactors import (
    CHAT_PAGE_SIZE,
    MAX_CHAT_PAGE_SIZE,
)
from src.application.chat_snapshots import ChatSnapshotExpired
from src.domain.errors import AccountChanged, LogUnavailable, ReactionBlocked
from src.domain.models import ChatType
from src.container import (
    current_app,
    account_check,
    account_path,
    get_action_repo,
    get_chat_interactor,
    get_rule_service,
)
from src.infrastructure.telegram_queue import WriteQueueFull
from src.infrastructure.logging import get_logger
from src.infrastructure.tasks import gather_owned, run_with_task_deadline
from src.requests import (
    request,
    BadRequest,
    optional_int,
    parse_mark_read,
    parse_reaction,
    parse_send_message,
    query_values,
    reject_unknown,
    require_body,
)
from src.rules.models import RuleType
from src.web.routes.brief import account_gemini, brief_unavailable, gemini_scope

chat_bp = Blueprint("chat", __name__)
logger = get_logger(__name__)
ACTION_HISTORY_TIMEOUT = 2.0
SEND_CONFIRMATION_TIMEOUT = 25.0
DELIVERY_UNKNOWN = "Could not confirm delivery. Check Telegram before retrying."


@chat_bp.errorhandler(BadRequest)
async def bad_request(error: BadRequest):
    return jsonify({"error": str(error)}), 400


@chat_bp.route("/")
async def index():
    return await _chat_list_page()


async def _chat_list_page(
    *,
    snapshot: str | None = None,
    offset: int = 0,
    limit: int = CHAT_PAGE_SIZE,
    prefetch: bool = True,
    refresh: bool = False,
    fragment: bool = False,
):
    interactor = get_chat_interactor()
    check = account_check()
    try:
        page = await interactor.get_chat_page(
            snapshot,
            offset,
            refresh=refresh,
            limit=limit,
            prefetch=prefetch,
            navigation=not fragment,
            check_current=check,
        )
    except ChatSnapshotExpired:
        check()
        return jsonify({"error": "Chat list expired"}), 410
    check()
    started = time.monotonic()
    if fragment:
        template = current_app.jinja_env.get_template("partials/chat_cards.html.j2")
        html = await template.render_async(
            chats=page.chats, account_path_prefix=account_path("")
        )
        check()
        logger.info(
            "feed_render",
            view="fragment",
            duration_ms=round((time.monotonic() - started) * 1000),
        )
        return jsonify(
            {"html": html, "snapshot": page.snapshot, "next_offset": page.next_offset}
        )
    result = await render_template("index/index.html.j2", page=page)
    logger.info(
        "feed_render",
        view="single",
        duration_ms=round((time.monotonic() - started) * 1000),
    )
    check()
    return result


@chat_bp.route("/api/chats")
async def api_chats():
    params = query_values({"snapshot", "offset", "refresh", "limit", "prefetch"})
    snapshot = params.get("snapshot") or None
    raw_offset = params.get("offset", "0")
    raw_limit = params.get("limit", str(CHAT_PAGE_SIZE))
    refresh = params.get("refresh", "0")
    prefetch = params.get("prefetch", "1")
    if (
        len(raw_offset) > 9
        or not raw_offset.isascii()
        or not raw_offset.isdecimal()
        or len(raw_limit) > len(str(MAX_CHAT_PAGE_SIZE))
        or not raw_limit.isascii()
        or not raw_limit.isdecimal()
        or not 1 <= int(raw_limit) <= MAX_CHAT_PAGE_SIZE
        or (snapshot is None and raw_offset != "0")
        or refresh not in {"0", "1"}
        or prefetch not in {"0", "1"}
        or (refresh == "1" and snapshot is not None)
        or (snapshot is not None and len(snapshot) > 128)
    ):
        return jsonify({"error": "Invalid chat page parameters"}), 400

    return await _chat_list_page(
        snapshot=snapshot,
        offset=int(raw_offset),
        limit=int(raw_limit),
        prefetch=prefetch == "1",
        refresh=refresh == "1",
        fragment=True,
    )


@chat_bp.route("/actions")
async def actions_view():
    check = account_check()

    async def load_actions():
        try:
            check()
            return await get_action_repo().get_logs()
        finally:
            check()

    deadline = asyncio.get_running_loop().time() + ACTION_HISTORY_TIMEOUT
    try:
        logs = await run_with_task_deadline(
            load_actions, deadline, name="action_history_lookup"
        )
    except LogUnavailable, TimeoutError:
        check()
        result = (
            await render_template(
                "actions/log.html.j2", logs=[], logs_unavailable=True
            ),
            503,
        )
    else:
        check()
        result = await render_template("actions/log.html.j2", logs=logs)
    check()
    return result


@chat_bp.route("/chat/<int(signed=True):chat_id>")
async def chat_view(chat_id: int):
    return await _chat_page(chat_id, None)


@chat_bp.route("/chat/<int(signed=True):chat_id>/topic/<int(signed=True):topic_id>")
async def topic_view(chat_id: int, topic_id: int):
    return await _chat_page(chat_id, topic_id)


async def _chat_page(chat_id: int, topic_id: int | None):
    interactor = get_chat_interactor()
    rule_service = get_rule_service()
    check = account_check()
    repository = request._account_adapter

    async def load_chat():
        check()
        return await interactor.get_chat(chat_id)

    async def load_messages():
        check()
        messages = await interactor.get_chat_messages(chat_id, topic_id=topic_id)
        return messages, interactor.transcript_revision(chat_id, topic_id)

    check()
    chat, (messages, transcript_revision) = await gather_owned(load_chat, load_messages)
    check()
    if not chat:
        abort(404)

    rules = await rule_service.rule_repo.get_effective_rules(chat_id, topic_id)
    check()
    autoread_rule = rules.get(RuleType.AUTOREAD)
    ai_autoread_rule = rules.get(RuleType.AI_AUTOREAD)
    react_rule = rules.get(RuleType.AUTOREACT)

    autoreact_status = "off"
    if react_rule:
        autoreact_status = "some" if react_rule.config.get("target_users") else "all"

    account_id = getattr(repository, "verified_account_id", None)
    brief_enabled = (
        topic_id is None
        and chat.is_human_private
        and account_id is not None
        and chat_id != account_id
    )
    result = await render_template(
        "chat/chat.html.j2",
        messages=messages,
        chat=chat,
        chat_id=chat_id,
        topic_id=topic_id,
        brief_enabled=brief_enabled,
        transcript_revision=transcript_revision,
        autoread_enabled=bool(autoread_rule),
        ai_provider=ai_autoread_rule.config.get("provider", "gemini")
        if ai_autoread_rule
        else "off",
        decisions_available=bool(rule_service.openai_api_key),
        voice_polish=bool(rule_service.gemini_api_key and rule_service.gemini_model),
        autoread_inherited=bool(
            topic_id and autoread_rule and autoread_rule.topic_id is None
        ),
        ai_autoread_inherited=bool(
            topic_id and ai_autoread_rule and ai_autoread_rule.topic_id is None
        ),
        autoreact_status=autoreact_status,
    )
    check()
    return result


@chat_bp.route("/api/chat/<int(signed=True):chat_id>/history")
async def api_chat_history(chat_id: int):
    interactor = get_chat_interactor()
    raw_offset = request.args.get("offset_id", "0")
    if (
        not set(request.args).issubset({"offset_id", "topic_id"})
        or len(request.args.getlist("offset_id")) > 1
        or len(request.args.getlist("topic_id")) > 1
        or not raw_offset.isascii()
        or not raw_offset.isdecimal()
        or len(raw_offset) > 10
        or int(raw_offset) >= 2**31
    ):
        return jsonify({"error": "Invalid history offset"}), 400
    topic_id = optional_int(request.args.to_dict(), "topic_id")

    check = account_check()
    messages = await interactor.get_chat_messages(
        chat_id, topic_id=topic_id, offset_id=int(raw_offset)
    )
    check()
    if request.method == "HEAD":
        return Response(mimetype="application/json")
    html_content = await render_template(
        "chat/messages_partial.html.j2", messages=messages, chat_id=chat_id
    )
    check()
    return jsonify({"html": html_content, "count": len(messages)})


@chat_bp.post("/api/voice/polish")
async def polish_voice():
    app, _, account_id, check = gemini_scope()
    body = require_body(await request.get_json())
    reject_unknown(body, {"text"})
    text = body.get("text")
    if not valid_text(text, 8000):
        raise BadRequest("Expected a transcript of up to 8,000 characters.")
    try:
        async with account_gemini(app, account_id, check) as gemini:
            result = await gemini.generate_json(
                {"transcript": text},
                prompt("voice_polish"),
                {
                    "type": "OBJECT",
                    "properties": {"text": {"type": "STRING"}},
                    "required": ["text"],
                },
                max_tokens=8192,
            )
    except BriefUnavailable as error:
        return await brief_unavailable(error)
    except TimeoutError:
        return jsonify(error="Gemini did not respond. Try again."), 503
    check()
    if (
        not isinstance(result, dict)
        or set(result) != {"text"}
        or not valid_text(result["text"], 10000)
    ):
        return jsonify(error="Gemini returned an invalid transcript."), 502
    polished = result["text"].strip()
    numbers = re.compile(r"[+−-]?\d+(?:[.,:/-]\d+)*")
    if numbers.findall(text) != numbers.findall(polished):
        return jsonify(error="Gemini changed a number. Kept the original."), 502
    return jsonify(text=polished)


@chat_bp.route("/api/chat/<int(signed=True):chat_id>/read", methods=["POST"])
async def mark_read(chat_id: int):
    interactor = get_chat_interactor()
    topic_id = parse_mark_read(await request.get_json())

    try:
        await interactor.repository.mark_as_read(chat_id, topic_id=topic_id)
    except WriteQueueFull:
        return jsonify(
            {"error": "Telegram is busy; the read was not queued. Try again."}
        ), 503
    return jsonify({"status": "queued"}), 202


@chat_bp.route("/api/chat/<int(signed=True):chat_id>/messages", methods=["POST"])
async def send_message(chat_id: int):
    interactor = get_chat_interactor()
    repository = request._account_adapter
    check = account_check()
    body = parse_send_message(await request.get_json())

    chat = await interactor.get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404
    if chat.type not in {ChatType.GROUP, ChatType.FORUM, ChatType.CHANNEL}:
        return jsonify(
            {"error": "This chat does not support messages or comments"}
        ), 400

    comment = chat.type == ChatType.CHANNEL
    if comment:
        if body["topic_id"] is not None or body["reply_to"] is None:
            return jsonify({"error": "Select a channel post to comment on"}), 400
        context = await repository.get_message_context(chat_id, body["reply_to"])
        if context is None or not context.message.can_comment:
            return jsonify(
                error="Comments are not available for this post", code="not_sent"
            ), 409
    elif chat.type == ChatType.FORUM:
        if body["topic_id"] is None:
            return jsonify({"error": "Select a forum topic"}), 400
        if body["reply_to"] is not None:
            context = await repository.get_message_context(chat_id, body["reply_to"])
            if (
                context is None
                or not context.scope_known
                or context.topic_id != body["topic_id"]
            ):
                return jsonify(
                    error="Reply target is not in this topic", code="not_sent"
                ), 409
        elif await repository.get_forum_topic(chat_id, body["topic_id"]) is None:
            return jsonify({"error": "Topic not found"}), 404
    elif body["topic_id"] is not None:
        return jsonify({"error": "This chat does not have topics"}), 400

    try:
        async with current_app.login_lock:
            check()
            if not repository.is_connected():
                raise AccountChanged()
            message = await repository.queue_message(
                chat_id,
                body["text"],
                body["topic_id"],
                body["reply_to"],
                comment=comment,
            )
            request._message_delivery = message
    except WriteQueueFull:
        return jsonify(
            error="Telegram is busy; the message was not queued. Try again.",
            code="not_sent",
        ), 503
    try:
        async with asyncio.timeout(SEND_CONFIRMATION_TIMEOUT):
            result = await message.completion
    except TimeoutError:
        if not message.send_started:
            return jsonify(
                error="The request timed out. Nothing was sent. Try again.",
                code="not_sent",
            ), 504
        return jsonify(error=DELIVERY_UNKNOWN, code="delivery_unknown"), 504
    if result.uncertain:
        return jsonify(error=DELIVERY_UNKNOWN, code="delivery_unknown"), 504
    if result.retry_after is not None:
        return (
            jsonify(error=result.error, code="not_sent"),
            429,
            {"Retry-After": str(result.retry_after)},
        )
    if result.error:
        return jsonify(error=result.error, code="not_sent"), 422
    return jsonify(status="sent")


@chat_bp.route("/api/chat/<int(signed=True):chat_id>/authors")
async def api_get_authors(chat_id: int):
    interactor = get_chat_interactor()
    authors = await interactor.get_recent_authors(chat_id)
    return jsonify({"authors": authors})


@chat_bp.route("/api/chat/<int(signed=True):chat_id>/card")
async def api_get_chat_card(chat_id: int):
    interactor = get_chat_interactor()
    check = account_check()
    chat = await interactor.get_chat(chat_id, refresh=True)
    check()
    if not chat:
        return "Chat not found", 404
    template = current_app.jinja_env.get_template("partials/chat_card_wrapper.html.j2")
    result = await template.render_async(
        chat=chat, account_path_prefix=account_path("")
    )
    check()
    return result


@chat_bp.route("/api/chat/<int(signed=True):chat_id>/info")
async def api_get_chat_info(chat_id: int):
    interactor = get_chat_interactor()
    chat = await interactor.get_chat(chat_id)
    if not chat:
        return jsonify({"error": "Chat not found"}), 404

    return jsonify(
        {
            "id": chat.id,
            "name": chat.name,
            "type": chat.type.value,
            "avatar_url": chat.image_url,
        }
    )


@chat_bp.route(
    "/api/chat/<int(signed=True):chat_id>/message/<int(signed=True):msg_id>/reaction",
    methods=["POST"],
)
async def toggle_reaction(chat_id: int, msg_id: int):
    interactor = get_chat_interactor()
    reaction = parse_reaction(await request.get_json())

    try:
        success = await interactor.repository.send_reaction(chat_id, msg_id, reaction)
    except ReactionBlocked as error:
        return jsonify({"error": str(error)}), 409
    except WriteQueueFull:
        return jsonify(
            {"error": "Telegram is busy; the reaction was not queued. Try again."}
        ), 503
    if success:
        return jsonify({"status": "queued"}), 202
    return jsonify({"error": "Failed to set reaction"}), 500
