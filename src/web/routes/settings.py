import hmac
import re
from contextlib import nullcontext

from quart import Blueprint, jsonify, render_template

from src.ai.decisions import AD_PROBABILITY_THRESHOLD
from src.config import get_settings
from src.container import (
    current_app,
    _get_tg_adapter,
    account_check,
    get_account,
    get_chat_interactor,
    get_rule_service,
    get_user_repo,
)
from src.domain.errors import AccountChanged, InheritedRuleError, TelegramUnavailable
from src.rules.models import RuleType
from src.rules.sqlite_repo import AD_CHECK_RETENTION_DAYS
from src.rules.sync import RulesImportError, import_rules_from_remote
from src.infrastructure.logging import get_logger
from src.requests import (
    request,
    BadRequest,
    optional_int,
    optional_empty_json_body,
    parse_ai_config,
    parse_apply_all_topics,
    parse_autoreact_config,
    parse_debug_process,
    parse_settings,
    parse_toggle_rule,
    query_values,
    require_account_token,
    require_body,
    require_int,
)
from src.web.events import ad_check_payload

settings_bp = Blueprint("settings", __name__)
logger = get_logger(__name__)


@settings_bp.errorhandler(BadRequest)
async def bad_request(error: BadRequest):
    return jsonify({"error": str(error), "code": "invalid_request"}), 400


@settings_bp.errorhandler(InheritedRuleError)
async def inherited_rule_error(error: InheritedRuleError):
    return jsonify({"error": str(error), "code": "inherited_rule"}), 409


@settings_bp.route("/settings", methods=["GET"])
async def settings_view():
    check = account_check()
    user = await get_user_repo().get_user(get_account().account_id)
    check()
    if not user:
        raise AccountChanged()
    config = get_settings()
    result = await render_template(
        "settings/settings.html.j2",
        settings=user,
        rules_import_configured=bool(config.RULES_SYNC_URL),
        gemini_api_key_configured=bool(config.GEMINI_API_KEY),
        gemini_model=config.GEMINI_MODEL,
        decisions_threshold=AD_PROBABILITY_THRESHOLD,
        ad_check_retention_days=AD_CHECK_RETENTION_DAYS,
    )
    check()
    return result


@settings_bp.patch("/api/settings")
async def save_settings():
    repo = get_user_repo()
    patch = parse_settings(await request.get_json())

    current_user = await repo.get_user(get_account().account_id)
    if not current_user:
        return jsonify({"error": "User not found"}), 404

    rule_service = get_rule_service() if "ai_prompt" in patch else None
    with rule_service.ai_policy_change() if rule_service else nullcontext():
        updated = await repo.update_fields(
            current_user.id, patch, expected_session=current_user.session_string
        )
    if not updated:
        return jsonify({"error": "Account changed; retry the request"}), 409
    if rule_service:
        await rule_service.invalidate_ai()
    return jsonify({"status": "ok"})


@settings_bp.route("/api/settings/reset", methods=["POST"])
async def reset_account():
    body = await request.get_json(silent=True)
    if body not in ({"intent": "cancel-pending"}, {"intent": "forget-saved"}):
        raise BadRequest(
            "Specify whether to cancel sign-in or forget the saved account."
        )
    cancel_pending = body["intent"] == "cancel-pending"
    try:
        async with current_app.login_lock:
            if current_app.shutdown_event.is_set():
                return jsonify(error="Application is shutting down"), 503
            require_account_token(_get_tg_adapter())
            account = get_account()
            if current_app.accounts.get(account.account_id) is not account:
                raise AccountChanged()
            repo = get_user_repo()
            if cancel_pending and (
                current_app.pending_account_id != account.account_id
                or await repo.get_user(account.account_id) is not None
            ):
                raise AccountChanged()

            async def remove_account():
                current_app.saved_account_labels.pop(account.account_id, None)
                current_app.accounts.pop(account.account_id)
                current_app.combined_snapshots.clear()
                if current_app.pending_account_id == account.account_id:
                    current_app.pending_account_id = None
                await account.close()

            with account.transition():
                if cancel_pending:
                    await remove_account()
                else:
                    await repo.delete_user(account.account_id, on_commit=remove_account)
    except AccountChanged:
        raise
    except Exception as error:
        logger.error("account_reset_failed", category=type(error).__name__)
        return jsonify(
            {
                "error": "Could not complete the reset. Refresh and check before retrying."
            }
        ), 503

    return jsonify({"status": "ok"})


async def rule_names(chat_id: int, topic_id: int | None, enabled: bool):
    if not enabled:
        return None, None
    interactor = get_chat_interactor()
    check = account_check()
    chat = topic = None
    try:
        chat = await interactor.get_chat(chat_id)
        check()
        if topic_id is not None:
            topic = await interactor.get_forum_topic(chat_id, topic_id)
    except TelegramUnavailable:
        pass
    check()
    return chat.name if chat else None, topic.name if topic else None


@settings_bp.post("/api/rules/autoread/toggle", defaults={"kind": RuleType.AUTOREAD})
@settings_bp.post(
    "/api/rules/ai_autoread/toggle", defaults={"kind": RuleType.AI_AUTOREAD}
)
@settings_bp.post("/api/rules/autoreact/config", defaults={"kind": RuleType.AUTOREACT})
async def set_rule(kind: RuleType):
    data = require_body(await request.get_json()).copy()
    if kind == RuleType.AUTOREACT:
        body = parse_autoreact_config(data)
    elif kind == RuleType.AI_AUTOREAD and "config" in data:
        config = parse_ai_config(data.pop("config"))
        body = parse_toggle_rule(data)
        if (
            body["enabled"]
            and config.get("provider") == "decisions"
            and not get_rule_service().openai_api_key
        ):
            raise BadRequest("OpenAI Decisions requires OPENAI_API_KEY on the server.")
        body["config"] = config
    else:
        body = parse_toggle_rule(data)
    chat_name, topic_name = await rule_names(
        body["chat_id"], body["topic_id"], body["enabled"]
    )
    rule = await get_rule_service().set_rule(
        rule_type=kind, chat_name=chat_name, topic_name=topic_name, **body
    )
    return jsonify(
        status="ok",
        enabled=bool(rule),
        inherited=bool(rule and body["topic_id"] is not None and rule.topic_id is None),
    )


@settings_bp.route("/api/rules/autoread/apply_all", methods=["POST"])
async def api_apply_autoread_all_topics():
    rule_service = get_rule_service()
    body = parse_apply_all_topics(await request.get_json())
    chat_name, _ = await rule_names(body["forum_id"], None, body["enabled"])
    await rule_service.rule_repo.set_forum_autoread(
        body["forum_id"], body["enabled"], chat_name=chat_name
    )
    return jsonify({"status": "ok"})


@settings_bp.route("/api/rules/autoreact/get", methods=["GET"])
async def api_get_autoreact():
    params = query_values({"chat_id", "topic_id"})
    chat_id = require_int(params, "chat_id")
    topic_id = optional_int(params, "topic_id")
    check = account_check()
    rules = await get_rule_service().rule_repo.get_effective_rules(chat_id, topic_id)
    rule = rules.get(RuleType.AUTOREACT)
    check()
    return jsonify(
        enabled=bool(rule),
        config=rule.config if rule else {},
        inherited=bool(rule and topic_id is not None and rule.topic_id is None),
    )


@settings_bp.route("/api/debug/process", methods=["POST"])
async def api_debug_process():
    rule_service = get_rule_service()
    body = parse_debug_process(await request.get_json())

    result = await rule_service.simulate_process_message(**body)
    return jsonify(result), 400 if "error" in result else 200


@settings_bp.post("/api/debug/decisions")
async def api_debug_decisions():
    check = account_check()
    values = require_body(await request.get_json()).copy()
    revision = None
    if "revision" in values:
        revision = values.pop("revision")
        if not isinstance(revision, str) or not re.fullmatch("[0-9a-f]{64}", revision):
            raise BadRequest("Invalid post revision.")
    body = parse_debug_process(values)
    user = await get_user_repo().get_user(get_account().account_id)
    check()
    if not user or not user.debug_mode:
        return jsonify(error="Enable Debug mode to check a post with Decisions."), 403
    event, result = await get_rule_service().check_message_with_decisions(
        **body, revision=revision
    )
    check()
    return jsonify(ad_check_payload(event, result))


@settings_bp.route("/api/rules/<int:rule_id>", methods=["DELETE"])
async def api_delete_rule(rule_id: int):
    await optional_empty_json_body()
    rule_service = get_rule_service()
    # The rule ID alone does not identify its chat or type until storage is
    # consulted, so briefly guard all AI decisions while deleting it.
    with rule_service.ai_policy_change():
        await rule_service.rule_repo.delete(rule_id)
    return jsonify({"status": "ok"})


@settings_bp.route("/api/rules/export", methods=["GET"])
async def api_export_rules():
    settings = get_settings()
    expected = settings.RULES_EXPORT_TOKEN
    authorization = request.headers.get("Authorization", "")
    supplied = (
        authorization.removeprefix("Bearer ")
        if authorization.startswith("Bearer ")
        else ""
    )
    if (
        not isinstance(expected, str)
        or not re.fullmatch(r"[A-Za-z0-9._~-]{32,256}", expected, re.ASCII)
        or not hmac.compare_digest(supplied.encode("utf-8"), expected.encode("ascii"))
    ):
        response = jsonify({"error": "Export authorization required"})
        response.headers["Cache-Control"] = "no-store"
        return response, 403
    # Account replacement and reset use this same lock. Do not label rules
    # fetched from one account with a subsequently activated account's ID.
    async with current_app.login_lock:
        account = get_account()
        if account.account_id not in current_app.saved_account_labels:
            raise AccountChanged()
        request._account_adapter = account.tg_adapter
        user = await get_user_repo().get_user(account.account_id)
        if user is None:
            raise AccountChanged()
        if not user.telegram_id:
            return jsonify(error="Reconnect this account before exporting rules."), 409
        all_rules = await account.rule_service.rule_repo.get_all()

    rules_list = [
        {
            "rule_type": rule.rule_type.value,
            "chat_id": rule.chat_id,
            "topic_id": rule.topic_id,
            "config": rule.config,
            "chat_name": rule.chat_name,
            "topic_name": rule.topic_name,
        }
        for rule in all_rules
    ]

    user_settings = {
        "autoread_service_messages": user.autoread_service_messages,
        "autoread_polls": user.autoread_polls,
        "autoread_bots": user.autoread_bots,
        "autoread_regex": user.autoread_regex,
        "debug_mode": user.debug_mode,
        "auto_install_video_packs": user.auto_install_video_packs,
        "ai_prompt": user.ai_prompt,
    }

    response = jsonify(
        {
            "account_id": user.telegram_id,
            "rules": rules_list,
            "user_settings": user_settings,
        }
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@settings_bp.post("/api/rules/import")
async def api_import_rules():
    body = await request.get_json()
    if (
        not isinstance(body, dict)
        or body.keys() != {"replace"}
        or body["replace"] is not True
    ):
        raise BadRequest("Confirm that the import replaces local rules.")
    settings = get_settings()
    if not settings.RULES_SYNC_URL:
        return jsonify(error="No rules export server is configured."), 400
    adapter = _get_tg_adapter()
    try:
        imported = await import_rules_from_remote(
            settings.RULES_SYNC_URL,
            get_user_repo(),
            expected_account_id=adapter._self_id,
            user_id=get_account().account_id,
            token=settings.RULES_SYNC_TOKEN,
            ai_policy_change=get_rule_service().ai_policy_change,
            is_current=lambda: (
                not current_app.shutdown_event.is_set() and adapter.is_connected()
            ),
        )
    except RulesImportError as error:
        return jsonify(error=str(error)), 400
    return jsonify(imported=imported)


@settings_bp.route("/api/rules", methods=["GET"])
async def api_get_all_rules():
    check = account_check()
    rules = await get_rule_service().rule_repo.get_all()
    check()
    grouped = {}
    for rule in rules:
        chat = grouped.setdefault(rule.chat_id, {"chat_rules": [], "topics": {}})
        target = (
            chat["chat_rules"]
            if rule.topic_id is None
            else chat["topics"].setdefault(rule.topic_id, [])
        )
        target.append(
            {
                "id": rule.id,
                "rule_type": rule.rule_type.value,
                "config": rule.config,
                "topic_id": rule.topic_id,
                "chat_name": rule.chat_name,
                "topic_name": rule.topic_name,
                "missing_since": rule.missing_since,
            }
        )
    return jsonify(grouped)
