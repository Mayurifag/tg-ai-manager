import hmac
import re
from contextlib import nullcontext

from quart import Blueprint, current_app, jsonify, render_template, request

from src.config import get_settings
from src.container import (
    _get_tg_adapter,
    account_transition,
    get_account,
    get_chat_interactor,
    get_rule_service,
    get_user_repo,
    reload_tg_adapter,
)
from src.domain.errors import AccountChanged
from src.rules.models import DEFAULT_AUTOREACT_EMOJI, RuleType
from src.rules.ports import InheritedRuleError
from src.rules.sync import RulesImportError, import_rules_from_remote
from src.infrastructure.logging import get_logger
from src.users.models import User
from src.requests import optional_int, require_int
from src.web.requests import (
    ApplyAllTopicsRequest,
    AutoreactConfigRequest,
    BadRequest,
    DebugProcessRequest,
    SettingsPatch,
    ToggleRuleRequest,
    optional_empty_json_body,
    query_values,
    require_account_token,
)

settings_bp = Blueprint("settings", __name__)
logger = get_logger(__name__)


def bad_request(error: BadRequest):
    return jsonify({"error": str(error), "code": "invalid_request"}), 400


def inherited_rule_error(error: InheritedRuleError):
    return jsonify({"error": str(error), "code": "inherited_rule"}), 409


def rule_result(rule, topic_id):
    return jsonify(
        {
            "status": "ok",
            "enabled": bool(rule),
            "inherited": bool(rule and topic_id is not None and rule.topic_id is None),
        }
    )


async def _account_bound_read(operation):
    """Keep a settings read bound to the request's adapter."""
    interactor = get_chat_interactor()
    repository = getattr(request, "_account_adapter", None)
    if repository is None:
        raise AccountChanged()

    def check() -> None:
        interactor._ensure_repository_current(repository)
        if _get_tg_adapter() is not repository:
            raise AccountChanged()

    check()
    result = await operation(check)
    check()
    return result


@settings_bp.route("/settings", methods=["GET"])
async def settings_view():
    user_repo = get_user_repo()

    async def render_page(check):
        user = await user_repo.get_user(get_account().account_id)
        check()
        if not user:
            user = User()
        config = get_settings()
        return await render_template(
            "settings/settings.html.j2",
            settings=user,
            rules_import_configured=bool(config.RULES_SYNC_URL),
            gemini_api_key_configured=bool(config.GEMINI_API_KEY),
        )

    return await _account_bound_read(render_page)


@settings_bp.route("/api/settings", methods=["PATCH", "POST"])
async def save_settings():
    repo = get_user_repo()
    try:
        patch = SettingsPatch.from_json(await request.get_json())
    except BadRequest as e:
        return bad_request(e)

    current_user = await repo.get_user(get_account().account_id)
    if not current_user:
        return jsonify({"error": "User not found"}), 404

    ai_changed = bool(patch.values.keys() & {"ai_provider", "ai_model", "ai_prompt"})
    rule_service = get_rule_service() if ai_changed else None
    with rule_service.ai_policy_change() if rule_service else nullcontext():
        updated = await repo.update_fields(
            current_user.id, patch.values, expected_session=current_user.session_string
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
        return bad_request(
            BadRequest("Specify whether to cancel sign-in or forget the saved account.")
        )
    cancel_pending = body["intent"] == "cancel-pending"
    try:
        async with current_app.login_lock:
            if current_app.shutdown_event.is_set():
                return jsonify(error="Application is shutting down"), 503
            require_account_token(_get_tg_adapter())
            account = get_account()
            if (
                account.account_id != 1
                and current_app.accounts.get(account.account_id) is not account
            ):
                raise AccountChanged()
            repo = get_user_repo()
            if cancel_pending and (
                current_app.pending_account_id != account.account_id
                or await repo.get_user(account.account_id) is not None
            ):
                raise AccountChanged()
            with account_transition():
                if account.account_id == 1:
                    await reload_tg_adapter(session_string=None)
                if not cancel_pending:
                    await repo.delete_user(account.account_id)
                current_app.saved_account_labels.pop(account.account_id, None)
                if account.account_id != 1:
                    current_app.accounts.pop(account.account_id)
                    if current_app.pending_account_id == account.account_id:
                        current_app.pending_account_id = None
                    await account.close()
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


# --- Rule API Endpoints ---


@settings_bp.route("/api/rules/autoread/toggle", methods=["POST"])
async def api_toggle_autoread():
    rule_service = get_rule_service()
    try:
        body = ToggleRuleRequest.from_json(await request.get_json())
    except BadRequest as e:
        return bad_request(e)

    try:
        rule = await rule_service.toggle_autoread(
            body.chat_id, body.topic_id, body.enabled
        )
    except InheritedRuleError as e:
        return inherited_rule_error(e)
    return rule_result(rule, body.topic_id)


@settings_bp.route("/api/rules/ai_autoread/toggle", methods=["POST"])
async def api_toggle_ai_autoread():
    rule_service = get_rule_service()
    try:
        body = ToggleRuleRequest.from_json(await request.get_json())
    except BadRequest as e:
        return bad_request(e)

    try:
        rule = await rule_service.toggle_ai_autoread(
            body.chat_id, body.topic_id, body.enabled
        )
    except InheritedRuleError as e:
        return inherited_rule_error(e)
    return rule_result(rule, body.topic_id)


@settings_bp.route("/api/rules/autoread/apply_all", methods=["POST"])
async def api_apply_autoread_all_topics():
    rule_service = get_rule_service()
    try:
        body = ApplyAllTopicsRequest.from_json(await request.get_json())
    except BadRequest as e:
        return bad_request(e)

    await rule_service.apply_autoread_to_all_topics(body.forum_id, body.enabled)
    return jsonify({"status": "ok"})


@settings_bp.route("/api/rules/autoreact/config", methods=["POST"])
async def api_set_autoreact():
    rule_service = get_rule_service()
    try:
        body = AutoreactConfigRequest.from_json(await request.get_json())
    except BadRequest as e:
        return bad_request(e)

    try:
        rule = await rule_service.set_autoreact(
            body.chat_id, body.topic_id, body.enabled, body.config
        )
    except InheritedRuleError as e:
        return inherited_rule_error(e)
    return rule_result(rule, body.topic_id)


@settings_bp.route("/api/rules/autoreact/get", methods=["GET"])
async def api_get_autoreact():
    rule_service = get_rule_service()
    try:
        params = query_values({"chat_id", "topic_id"})
        chat_id = require_int(params, "chat_id")
        topic_id = optional_int(params, "topic_id")
    except BadRequest as e:
        return bad_request(e)

    async def read_rule(check):
        rule = await rule_service.get_rule(chat_id, topic_id, RuleType.AUTOREACT)
        check()
        if rule:
            return jsonify(
                {
                    "enabled": True,
                    "config": rule.config,
                    "inherited": bool(topic_id and rule.topic_id is None),
                }
            )
        return jsonify({"enabled": False, "config": {}, "inherited": False})

    return await _account_bound_read(read_rule)


@settings_bp.route("/api/debug/process", methods=["POST"])
async def api_debug_process():
    rule_service = get_rule_service()
    try:
        body = DebugProcessRequest.from_json(await request.get_json())
    except BadRequest as e:
        return bad_request(e)

    result = await rule_service.simulate_process_message(
        body.chat_id, body.msg_id, topic_id=body.topic_id
    )
    return jsonify(result), 400 if "error" in result else 200


@settings_bp.route("/api/rules/<int:rule_id>", methods=["DELETE"])
async def api_delete_rule(rule_id: int):
    try:
        await optional_empty_json_body()
    except BadRequest as error:
        return bad_request(error)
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
        if (
            get_account().account_id == 1
            and current_app.account_id not in current_app.saved_account_labels
        ):
            if len(current_app.saved_account_labels) == 1:
                account_id = next(iter(current_app.saved_account_labels))
                account = current_app.accounts.get(account_id)
                if account is None:
                    raise AccountChanged()
                request._account_scope = account
            elif len(current_app.saved_account_labels) > 1:
                response = jsonify(
                    {
                        "error": "Use an account-specific export URL when multiple accounts are saved."
                    }
                )
                response.headers["Cache-Control"] = "no-store"
                return response, 409
        all_rules = await get_rule_service().rule_repo.get_all()
        user = await get_user_repo().get_user(get_account().account_id)
        adapter = _get_tg_adapter()
        request._account_adapter = adapter
        account_id = getattr(user, "telegram_id", None)
        if (type(account_id) is not int or account_id <= 0) and adapter.is_connected():
            account_id = getattr(adapter, "_self_id", None)
    if not user:
        user = User()

    rules_list = []
    for rule in all_rules:
        config = rule.config
        if rule.rule_type == RuleType.AUTOREACT and isinstance(config, dict):
            # Older saved rules may omit fields that were implicit at runtime.
            # Make those defaults explicit without weakening import validation.
            config = dict(config)
            config.setdefault("emoji", DEFAULT_AUTOREACT_EMOJI)
            if config.get("target_users") is None:
                config["target_users"] = []
        rules_list.append(
            {
                "rule_type": rule.rule_type.value,
                "chat_id": rule.chat_id,
                "topic_id": rule.topic_id,
                "config": config,
            }
        )

    user_settings = {
        "autoread_service_messages": user.autoread_service_messages,
        "autoread_polls": user.autoread_polls,
        "autoread_self": user.autoread_self,
        "autoread_bots": user.autoread_bots,
        "autoread_regex": user.autoread_regex,
        "debug_mode": user.debug_mode,
        "ai_provider": user.ai_provider,
        "ai_model": user.ai_model,
        "ai_prompt": user.ai_prompt,
    }

    if type(account_id) is not int or account_id <= 0:
        account_id = None
    response = jsonify(
        {"account_id": account_id, "rules": rules_list, "user_settings": user_settings}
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
        return bad_request(BadRequest("Confirm that the import replaces local rules."))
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
    rule_repo = get_rule_service().rule_repo

    async def read_rules(check):
        all_rules = await rule_repo.get_all()
        check()
        grouped: dict = {}
        for rule in all_rules:
            cid = rule.chat_id
            if cid not in grouped:
                grouped[cid] = {"chat_rules": [], "topics": {}}
            if rule.topic_id is None:
                grouped[cid]["chat_rules"].append(
                    {
                        "id": rule.id,
                        "rule_type": rule.rule_type.value,
                        "config": rule.config,
                        "topic_id": None,
                    }
                )
            else:
                tid = rule.topic_id
                if tid not in grouped[cid]["topics"]:
                    grouped[cid]["topics"][tid] = []
                grouped[cid]["topics"][tid].append(
                    {
                        "id": rule.id,
                        "rule_type": rule.rule_type.value,
                        "config": rule.config,
                        "topic_id": tid,
                    }
                )
        return jsonify(grouped)

    return await _account_bound_read(read_rules)
