from collections.abc import AsyncIterator, Awaitable, Callable
import re
import unicodedata

from src.ai.prompts import prompt
from src.domain.models import BriefMessage

REPLY_SCHEMA = {
    "type": "ARRAY",
    "minItems": 5,
    "maxItems": 6,
    "items": {"type": "STRING"},
}
CYRILLIC = re.compile(r"[\u0400-\u04ff]{2,}")
LATIN_PHRASE = re.compile(
    r"\b(?:[A-Za-z]{2,}[ \t]+[A-Za-z]+|[A-Za-z]+[ \t]+[A-Za-z]{2,})\b"
)


def text_payload(message: BriefMessage, limit: int | None = None) -> dict:
    return {
        "id": message.id,
        "date": message.date.isoformat(),
        "speaker": "me" if message.outgoing else "peer",
        "text": message.text[:limit],
        "reply_to": message.reply_to,
        "forwarded": message.forwarded,
        "has_attachment": message.has_attachment,
    }


def valid_text(value, limit: int) -> bool:
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and bool(value.strip())
        and not any(0xD800 <= ord(char) <= 0xDFFF or char == "\x00" for char in value)
    )


async def draft_context(history, target_id: int | None) -> dict | None:
    before = target_id + 1 if target_id and target_id < 2**31 - 1 else 0
    recent = await history.recent(before=before)
    if not recent or (target_id is not None and recent[0].id != target_id):
        return None
    target = recent[0]
    exchange = recent[1:17]

    reply_context = None
    if target.reply_to and all(m.id != target.reply_to for m in exchange):
        reply_context = next((m for m in recent[17:] if m.id == target.reply_to), None)
        if reply_context is None:
            reply_context = (await history.exact([target.reply_to])).get(
                target.reply_to
            )

    examples = []
    for message in recent:
        if message.outgoing and message.text.strip() and not message.forwarded:
            examples.append(text_payload(message, 500))
            if len(examples) == 8:
                break
    return {
        "target": text_payload(target),
        "exchange": [text_payload(m, 900) for m in reversed(exchange)],
        "reply_context": text_payload(reply_context, 900) if reply_context else None,
        "my_writing": examples,
    }


async def draft_batches(
    gemini, context: dict, *, can_retry: Callable[[], Awaitable[bool]]
) -> AsyncIterator[list[str]]:
    def has_both_scripts(text: str) -> bool:
        return bool(CYRILLIC.search(text) and LATIN_PHRASE.search(text))

    mixed_style = any(
        has_both_scripts(m["text"])
        for m in [context["target"], *context["exchange"][-4:]]
        if not m["forwarded"]
    ) and any(has_both_scripts(m["text"]) for m in context["my_writing"][:4])
    instruction = prompt("reply")
    guided = "reply_intent" in context
    if guided:
        instruction += prompt("reply_guided")
    else:
        instruction += prompt("reply_unguided")
    schema = dict(REPLY_SCHEMA, minItems=2, maxItems=2) if guided else REPLY_SCHEMA
    if mixed_style:
        instruction = prompt("reply_mixed_language") + instruction
    visible = {context["target"]["id"], *(m["id"] for m in context["exchange"])}
    if context["reply_context"]:
        visible.add(context["reply_context"]["id"])
    payload = dict(
        context,
        my_writing=[
            m["id"] if m["id"] in visible else m["text"] for m in context["my_writing"]
        ],
    )

    async def generate(instruction: str) -> list[str]:
        return _validate_drafts(
            await gemini.generate_json(payload, instruction, schema, max_tokens=4096),
            schema,
        )

    def prioritize_mixed(drafts: list[str]) -> float:
        mixed = [index for index, draft in enumerate(drafts) if has_both_scripts(draft)]
        if mixed:
            drafts.insert(0, drafts.pop(mixed[0]))
        return len(mixed) / len(drafts)

    drafts = await generate(instruction)
    coverage = prioritize_mixed(drafts) if mixed_style else 0
    yield drafts
    if guided or not mixed_style or coverage > 0.5 or not await can_retry():
        return
    retry = await generate(instruction + prompt("reply_mixed_language_retry"))
    if prioritize_mixed(retry) > coverage:
        yield retry


def _validate_drafts(result, schema) -> list[str]:
    if (
        not isinstance(result, list)
        or not schema["minItems"] <= len(result) <= schema["maxItems"]
        or not all(valid_text(draft, 600) for draft in result)
    ):
        raise ValueError("Invalid reply suggestions")
    drafts = [draft.strip() for draft in result]
    normalized = {
        tuple(
            "".join(
                c
                for c in unicodedata.normalize("NFKC", draft.casefold())
                if not unicodedata.category(c).startswith("P")
            ).split()
        )
        for draft in drafts
    }
    if len(normalized) != len(drafts):
        raise ValueError("Duplicate reply suggestions")
    return drafts
