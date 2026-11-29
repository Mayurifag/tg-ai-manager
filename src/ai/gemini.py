import json
import re
import secrets
from time import perf_counter

import google.genai
from google.genai import types

from src.ai.ports import AIClassifier
from src.ai.prompts import prompt
from src.infrastructure.json_data import load_json
from src.infrastructure.logging import get_logger

logger = get_logger(__name__)

_EMAIL = re.compile(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")


def _map_text(value, transform):
    if isinstance(value, str):
        return transform(value) if "@" in value else value
    if isinstance(value, dict):
        return {key: _map_text(item, transform) for key, item in value.items()}
    if isinstance(value, list):
        return [_map_text(item, transform) for item in value]
    return value


class GeminiJSON:
    def __init__(self, api_key: str, model: str, *, timeout_ms: int = 10_000) -> None:
        self._model = model
        self._client = google.genai.Client(
            api_key=api_key,
            http_options=types.HttpOptions(api_version="v1beta", timeout=timeout_ms),
        )

    async def generate_json(
        self,
        text: str | dict,
        instruction: str,
        schema: dict,
        *,
        max_tokens: int,
        json_schema: bool = False,
    ):
        aliases = {}
        originals = {}

        def alias(match):
            address = match[0]
            if address not in aliases:
                masked = f"{secrets.token_hex(6)}@example.invalid"
                originals[masked] = address
                aliases[address] = masked
            return aliases[address]

        def mask(value):
            return _EMAIL.sub(alias, value)

        content = _map_text(text, mask)
        if isinstance(content, dict):
            content = json.dumps(content, ensure_ascii=False, separators=(",", ":"))
        schema_config = (
            {"response_json_schema": schema}
            if json_schema
            else {"response_schema": schema}
        )
        config = types.GenerateContentConfig(
            store=False,
            automatic_continuation=False,
            system_instruction=_map_text(instruction, mask),
            response_mime_type="application/json",
            max_output_tokens=max_tokens,
            **schema_config,
        )
        started = perf_counter()
        received = False
        try:
            response = await self._client.aio.models.generate_content(
                model=self._model,
                contents=content,
                config=config,
            )
            received = True
        finally:
            logger.info(
                "gemini_request_finished",
                sdk_request_ms=round((perf_counter() - started) * 1000, 1),
                response_received=received,
            )
        candidates = response.candidates or []
        feedback = response.prompt_feedback
        if len(candidates) != 1 or (
            feedback
            and (
                feedback.block_reason
                not in (None, types.BlockedReason.BLOCKED_REASON_UNSPECIFIED)
                or feedback.block_reason_message
                or any(rating.blocked for rating in feedback.safety_ratings or [])
            )
        ):
            raise ValueError("Invalid Gemini response")
        candidate = candidates[0]
        content = candidate.content
        if (
            candidate.finish_reason != types.FinishReason.STOP
            or candidate.continuation_token
            or any(rating.blocked for rating in candidate.safety_ratings or [])
            or content is None
            or content.role != "model"
            or not content.parts
        ):
            raise ValueError("Invalid Gemini response")
        text_parts = []
        for part in content.parts:
            # Do not silently discard tool calls or other non-text output.
            if part.model_dump(
                exclude={"text", "thought", "thought_signature"}, exclude_none=True
            ):
                raise ValueError("Invalid Gemini response")
            if not part.thought:
                if not isinstance(part.text, str):
                    raise ValueError("Invalid Gemini response")
                text_parts.append(part.text)
        try:
            result = load_json("".join(text_parts))
        except TypeError, ValueError:
            raise ValueError("Invalid Gemini JSON") from None
        if originals:
            return _map_text(
                result,
                lambda value: _EMAIL.sub(lambda m: originals.get(m[0], m[0]), value),
            )
        return result

    async def close(self) -> None:
        try:
            await self._client.aio.aclose()
        except BaseException:
            try:
                self._client.close()
            except Exception as error:
                logger.warning(
                    "ai_sync_client_close_failed", category=type(error).__name__
                )
            raise
        self._client.close()


class GeminiClassifier(GeminiJSON, AIClassifier):
    """AIClassifier implementation backed by Google Gemini via google-genai SDK."""

    def __init__(self, api_key: str, model: str, prompt: str | None = None) -> None:
        super().__init__(api_key, model)
        self._prompt = prompt

    async def classify_is_ad(self, text: str) -> bool:
        instruction = prompt("classification")
        if self._prompt:
            instruction += prompt("classification_additional_prefix") + self._prompt
        result = await self.generate_json(
            text,
            instruction,
            {
                "type": "OBJECT",
                "properties": {"is_ad": {"type": "BOOLEAN"}},
                "required": ["is_ad"],
            },
            max_tokens=128,
        )
        if (
            not isinstance(result, dict)
            or set(result) != {"is_ad"}
            or type(result["is_ad"]) is not bool
        ):
            raise ValueError("Invalid AI classification response")
        return result["is_ad"]
