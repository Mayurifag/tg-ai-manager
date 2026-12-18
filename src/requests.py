import re
from typing import TYPE_CHECKING, Any, Callable, Optional, cast

import regex
from quart import Request, request as request_proxy
from quart.json.provider import DefaultJSONProvider

from src.domain.errors import AccountChanged
from src.infrastructure.json_data import load_json

if TYPE_CHECKING:
    from src.adapters.telegram import TelethonAdapter
    from src.adapters.telegram.write_ops import PendingMessage
    from src.web.account_runtime import AccountRuntime
    from src.web.routes.accounts import CombinedScope


class BadRequest(ValueError):
    pass


def require_account_token(adapter) -> None:
    if request.headers.get("X-Account-Token") != adapter.account_token:
        raise AccountChanged()


class ValidatedRequest(Request):
    _account_scope: AccountRuntime
    _account_adapter: TelethonAdapter
    _account_mutation_lock: bool
    _combined_account_snapshot: CombinedScope
    _login_page_check: Callable[[], None]
    _message_delivery: PendingMessage

    async def get_json(
        self, force: bool = False, silent: bool = False, cache: bool = True
    ) -> Any:
        try:
            return await super().get_json(force=force, silent=silent, cache=cache)
        except UnicodeDecodeError as error:
            if silent:
                return None
            return self.on_json_loading_failed(error)


request = cast(ValidatedRequest, request_proxy)


def _reject_request_constant(_value: str) -> None:
    raise ValueError("Invalid JSON numeric constant")


class ValidatedJSONProvider(DefaultJSONProvider):
    def loads(self, s: str | bytes, **kwargs):
        kwargs.setdefault("parse_constant", _reject_request_constant)
        return load_json(s, **kwargs)


async def optional_empty_json_body() -> None:
    if not await request.get_data(cache=True):
        return
    if not request.is_json or await request.get_json() != {}:
        raise BadRequest("Expected an empty JSON object")


def query_values(allowed: set[str]) -> dict[str, str]:
    if not set(request.args).issubset(allowed) or any(
        len(request.args.getlist(key)) != 1 for key in request.args
    ):
        raise BadRequest("Invalid query parameters")
    return request.args.to_dict()


def require_body(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise BadRequest("JSON object required")
    return data


def reject_unknown(data: dict[str, Any], allowed: set[str]) -> None:
    if not data.keys() <= allowed:
        raise BadRequest("Unknown request field")


def require_int(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    if value is None or value == "":
        raise BadRequest(f"{key} required")
    if type(value) is int:
        result = value
    elif isinstance(value, str) and re.fullmatch(r"-?[0-9]{1,19}", value, re.ASCII):
        result = int(value)
    else:
        raise BadRequest(f"{key} must be an integer")
    if not -(2**63) <= result < 2**63 or result == 0:
        raise BadRequest(f"{key} is out of range")
    if key in {"topic_id", "msg_id", "reply_to"} and not 0 < result < 2**31:
        raise BadRequest(f"{key} must be a positive Telegram message ID")
    return result


def optional_int(data: dict[str, Any], key: str) -> Optional[int]:
    value = data.get(key)
    if value is None:
        return None
    return require_int(data, key)


def bool_value(data: dict[str, Any], key: str) -> bool:
    value = data.get(key)
    if type(value) is not bool:
        raise BadRequest(f"{key} must be a boolean")
    return value


def parse_settings(data: Any) -> dict[str, Any]:
    values = require_body(data)
    bool_fields = {
        "auto_install_video_packs",
        "autoread_service_messages",
        "autoread_polls",
        "debug_mode",
    }
    text_limits = {
        "autoread_bots": 4096,
        "autoread_regex": 1024,
        "ai_prompt": 16384,
    }
    if not values or not values.keys() <= bool_fields | text_limits.keys():
        raise BadRequest("Unknown or empty settings")
    for key, value in values.items():
        if key in bool_fields:
            bool_value(values, key)
        elif value is None and key == "ai_prompt":
            continue
        elif (
            not isinstance(value, str)
            or len(value) > text_limits[key]
            or any(0xD800 <= ord(char) <= 0xDFFF for char in value)
        ):
            raise BadRequest(f"Invalid {key}")
    if values.get("autoread_regex"):
        try:
            regex.compile(values["autoread_regex"], regex.IGNORECASE | regex.VERSION0)
        except (regex.error, ValueError, RecursionError) as exc:
            raise BadRequest("Invalid regular expression") from exc
    return dict(values)


def parse_toggle_rule(data: Any) -> dict[str, Any]:
    body = require_body(data)
    reject_unknown(body, {"chat_id", "topic_id", "enabled"})
    return {
        "chat_id": require_int(body, "chat_id"),
        "topic_id": optional_int(body, "topic_id"),
        "enabled": bool_value(body, "enabled"),
    }


def parse_ai_config(config: Any) -> dict[str, str]:
    if not isinstance(config, dict):
        raise BadRequest("AI Read config must be an object")
    reject_unknown(config, {"provider"})
    if config.get("provider", "gemini") not in ("gemini", "decisions"):
        raise BadRequest("Unknown AI Read provider")
    return config


def parse_apply_all_topics(data: Any) -> dict[str, Any]:
    body = require_body(data)
    reject_unknown(body, {"forum_id", "enabled"})
    return {
        "forum_id": require_int(body, "forum_id"),
        "enabled": bool_value(body, "enabled"),
    }


def parse_autoreact_config(data: Any) -> dict[str, Any]:
    body = require_body(data)
    reject_unknown(body, {"chat_id", "topic_id", "enabled", "config"})
    enabled = bool_value(body, "enabled")
    config = body.get("config", {})
    if not isinstance(config, dict):
        raise BadRequest("config must be an object")
    reject_unknown(config, {"emoji", "target_users"})
    if enabled and config.keys() != {"emoji", "target_users"}:
        raise BadRequest("Enabled autoreact requires emoji and target_users")
    if "emoji" in config:
        validate_reaction(config["emoji"])
    if "target_users" in config:
        target_users = config["target_users"]
        if (
            not isinstance(target_users, list)
            or len(target_users) > 1000
            or not all(
                type(user_id) is int and -(2**63) <= user_id < 2**63 and user_id != 0
                for user_id in target_users
            )
        ):
            raise BadRequest(
                "target_users must be a list of integers within Telegram's ID range"
            )
    return {
        "chat_id": require_int(body, "chat_id"),
        "topic_id": optional_int(body, "topic_id"),
        "enabled": enabled,
        "config": config,
    }


def parse_debug_process(data: Any) -> dict[str, Any]:
    body = require_body(data)
    reject_unknown(body, {"chat_id", "msg_id", "topic_id"})
    return {
        "chat_id": require_int(body, "chat_id"),
        "msg_id": require_int(body, "msg_id"),
        "topic_id": optional_int(body, "topic_id"),
    }


def parse_mark_read(data: Any) -> int | None:
    body = require_body(data)
    reject_unknown(body, {"topic_id"})
    return optional_int(body, "topic_id")


def parse_send_message(data: Any) -> dict[str, Any]:
    body = require_body(data)
    reject_unknown(body, {"text", "topic_id", "reply_to"})
    text = body.get("text")
    if (
        not isinstance(text, str)
        or not text.strip()
        or len(text) > 4096
        or any(0xD800 <= ord(char) <= 0xDFFF for char in text)
    ):
        raise BadRequest("Message text must contain 1 to 4096 valid characters")
    return {
        "text": text,
        "topic_id": optional_int(body, "topic_id"),
        "reply_to": optional_int(body, "reply_to"),
    }


def validate_reaction(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > 32:
        raise BadRequest("Invalid reaction")
    if re.fullmatch(r"[0-9]+", value, re.ASCII):
        if len(value) > 19 or not 0 < int(value) < 2**63:
            raise BadRequest("Invalid custom reaction ID")
        return value
    if (
        regex.fullmatch(r"\X", value) is None
        or regex.search(r"\p{Cc}|\p{Cs}", value)
        or not regex.search(
            r"\p{Extended_Pictographic}|\p{Regional_Indicator}|\u20e3", value
        )
    ):
        raise BadRequest("Reaction must be an emoji or a custom reaction ID")
    return value


def parse_reaction(data: Any) -> str:
    body = require_body(data)
    reject_unknown(body, {"reaction"})
    return validate_reaction(body.get("reaction"))


def parse_password(data: Any) -> str:
    body = require_body(data)
    reject_unknown(body, {"password", "attempt_id"})
    password = body.get("password")
    if not isinstance(password, str) or not password or len(password) > 1024:
        raise BadRequest("password required")
    if any(0xD800 <= ord(char) <= 0xDFFF for char in password):
        raise BadRequest("Invalid password")
    return password
