import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import date
import re

import httpx2
from google.genai.errors import APIError

from src.ai.prompts import prompt
from src.brief.drafts import valid_text
from src.brief.profile import PROFILE_FIELDS

SECTIONS = ("context", "follow_up", "person", "history")
SUBJECTS = ("me", "peer", "both", "other")
KINDS = (
    "asserted",
    "uncertain",
    "plan",
    "wish",
    "joke",
    "forwarded",
    "event",
    "resolved",
)
OWNERS = ("me", "peer", "both")
UPDATE_KINDS = {"asserted", "plan", "event", "resolved"}
MAX_FACTS = 24
MAX_QUOTE = 180
SERVER_RETRY_DELAYS = (1.0, 2.0)


class _SourceQuoteMismatch(ValueError):
    pass


@dataclass(frozen=True)
class Evidence:
    msg_id: int
    date: str
    quote: str


@dataclass(frozen=True)
class Fact:
    section: str
    subject: str
    speaker: str
    slot: str
    value_key: str
    kind: str
    owner: str | None
    text: str
    expires_on: str | None
    source_last: int
    sources: tuple[Evidence, ...]
    replaces: tuple[int, ...]
    replaces_in_chunk: tuple[int, ...]
    profile_value: str | None = None


def array_of(
    items: dict, *, min_items: int | None = None, max_items: int | None = None
) -> dict:
    schema = {"type": "array", "items": items}
    if min_items is not None:
        schema["minItems"] = min_items
    if max_items is not None:
        schema["maxItems"] = max_items
    return schema


def object_of(**fields) -> dict:
    return {
        "type": "object",
        "properties": fields,
        "required": list(fields),
        "additionalProperties": False,
    }


def enum_of(values) -> dict:
    return {"type": "string", "enum": list(values)}


def nullable(schema: dict) -> dict:
    return {"anyOf": [schema, {"type": "null"}]}


STRING = {"type": "string"}
INTEGER = {"type": "integer"}
EXTRACT_SCHEMA = array_of(
    object_of(
        section=enum_of(SECTIONS),
        subject=enum_of(SUBJECTS),
        slot=STRING,
        value_key=STRING,
        kind=enum_of(KINDS),
        owner=nullable(enum_of(OWNERS)),
        text=STRING,
        expires_on=nullable(STRING),
        sources=array_of(
            object_of(msg_id=INTEGER, quote=STRING), min_items=1, max_items=3
        ),
        replaces=array_of(INTEGER, max_items=6),
        replaces_in_chunk=array_of(INTEGER, max_items=6),
        profile_value=nullable(STRING),
    )
)
KEY = re.compile(r"[a-z0-9][a-z0-9_]{0,79}")


def _key(value) -> bool:
    return isinstance(value, str) and KEY.fullmatch(value) is not None


def _record(item, schema: dict) -> bool:
    return isinstance(item, dict) and set(item) == set(schema["required"])


def _source_quote(value, source_text: str, anchor) -> str:
    if not isinstance(value, str) or not valid_text(value, len(value)):
        raise ValueError("Invalid source quote")
    if value not in source_text:
        raise _SourceQuoteMismatch("Source quote does not match")
    if len(value) <= MAX_QUOTE:
        return value
    value = value.strip()
    if len(value) <= MAX_QUOTE:
        return value
    start = 0
    if isinstance(anchor, str) and 0 < len(anchor) <= MAX_QUOTE:
        anchor_start = value.find(anchor)
        if anchor_start >= 0:
            padding = (MAX_QUOTE - len(anchor)) // 2
            start = min(max(anchor_start - padding, 0), len(value) - MAX_QUOTE)
    return value[start : start + MAX_QUOTE].strip()


async def extract(
    gemini, messages: list[dict], context: list[dict], prior: list[dict]
) -> list[Fact]:
    fresh = {m["id"]: m for m in messages}
    prior_by_id = {row["id"]: row for row in prior}
    payload = {
        "new_messages": messages,
        "earlier_context": context,
        "prior_facts": prior,
    }
    supplied = {m["id"]: m for m in context} | fresh

    async def generate(instruction: str):
        async def request():
            return await gemini.generate_json(
                payload,
                instruction,
                EXTRACT_SCHEMA,
                max_tokens=8192,
                json_schema=True,
            )

        for delay in SERVER_RETRY_DELAYS:
            try:
                return await request()
            except APIError as error:
                if not 500 <= error.code < 600:
                    raise
                await asyncio.sleep(delay)
            except httpx2.TimeoutException:
                await asyncio.sleep(delay)
        return await request()

    instruction = prompt("extraction")
    try:
        return _facts_from_result(
            await generate(instruction), fresh, prior_by_id, supplied
        )
    except ValueError as error:
        retry = prompt("extraction_retry").format(reason=str(error))
        return _facts_from_result(
            await generate(instruction + retry),
            fresh,
            prior_by_id,
            supplied,
            omit_invalid_fields=True,
            omit_unanchored=True,
            omit_invalid_replacements=True,
        )


def _facts_from_result(
    result,
    fresh: dict[int, dict],
    prior_by_id: dict[int, dict],
    supplied: dict[int, dict],
    *,
    omit_invalid_fields: bool = False,
    omit_unanchored: bool = False,
    omit_invalid_replacements: bool = False,
) -> list[Fact]:
    if not isinstance(result, list) or len(result) > MAX_FACTS:
        raise ValueError("Invalid fact list")
    facts = []
    for item in result:
        if not _record(item, EXTRACT_SCHEMA["items"]):
            raise ValueError("Invalid fact")
        section, subject, kind, owner = (
            item[key] for key in ("section", "subject", "kind", "owner")
        )
        expires_on = item["expires_on"]
        if expires_on is not None:
            if (
                not isinstance(expires_on, str)
                or re.fullmatch(r"\d{4}-\d{2}-\d{2}", expires_on, re.ASCII) is None
            ):
                raise ValueError("Invalid expiration date")
            date.fromisoformat(expires_on)
        if (
            section not in SECTIONS
            or subject not in SUBJECTS
            or kind not in KINDS
            or (
                owner is not None
                and (
                    owner not in OWNERS or section != "follow_up" or kind == "resolved"
                )
            )
            or not _key(item["slot"])
            or not _key(item["value_key"])
            or not valid_text(item["text"], 360)
        ):
            if omit_invalid_fields:
                continue
            raise ValueError("Invalid fact fields")
        sources = item["sources"]
        if not isinstance(sources, list) or not 1 <= len(sources) <= 3:
            raise ValueError("Invalid fact sources")
        evidence = {}
        for source in sources:
            if not _record(
                source, EXTRACT_SCHEMA["items"]["properties"]["sources"]["items"]
            ):
                raise ValueError("Invalid source")
            msg_id, quote = source["msg_id"], source["quote"]
            if type(msg_id) is not int or msg_id in evidence or msg_id not in supplied:
                raise ValueError("Unknown or repeated source")
            message = supplied[msg_id]
            anchor = item["profile_value"]
            if (
                not isinstance(quote, str)
                or not isinstance(anchor, str)
                or anchor not in quote
            ):
                anchor = (
                    item["text"]
                    if isinstance(quote, str) and item["text"] in quote
                    else None
                )
            quote = _source_quote(quote, message["text"], anchor)
            evidence[msg_id] = Evidence(msg_id, message["date"], quote)
        source_last = max(evidence)
        primary = fresh.get(source_last)
        if primary is None or (primary["forwarded"] and kind != "forwarded"):
            if omit_unanchored:
                continue
            raise ValueError("Fact lacks a valid new primary source")
        slot = item["slot"]
        profile_value = item["profile_value"]
        if profile_value is not None:
            valid_kind = kind == "asserted" or (slot == "met" and kind == "event")
            if (
                slot not in PROFILE_FIELDS
                or subject != ("both" if slot == "met" else "peer")
                or not valid_kind
                or not valid_text(profile_value, MAX_QUOTE)
                or not re.search(
                    rf"(?<!\w){re.escape(profile_value)}(?!\w)",
                    evidence[source_last].quote,
                )
                or (
                    slot == "age"
                    and not (
                        profile_value.isdecimal()
                        and len(profile_value) <= 3
                        and int(profile_value) <= 130
                    )
                )
            ):
                raise ValueError("Invalid profile value or source")
        replaces = item["replaces"]
        local = item["replaces_in_chunk"]
        if (
            not isinstance(replaces, list)
            or len(replaces) > 6
            or any(type(id) is not int or id not in prior_by_id for id in replaces)
            or len(replaces) != len(set(replaces))
            or not isinstance(local, list)
            or len(local) > 6
            or any(
                type(id) is not int or id not in fresh or id >= source_last
                for id in local
            )
            or len(local) != len(set(local))
            or ((replaces or local) and kind not in UPDATE_KINDS)
        ):
            raise ValueError("Invalid fact replacement")
        valid_replacements = [
            id
            for id in replaces
            if prior_by_id[id]["source_last"] < source_last
            and prior_by_id[id]["slot"] == slot
            and prior_by_id[id]["subject"] == subject
        ]
        if len(valid_replacements) != len(replaces):
            if not omit_invalid_replacements:
                raise ValueError(
                    "Fact replacement has a different scope or no newer source"
                )
            replaces = valid_replacements
        facts.append(
            Fact(
                section,
                subject,
                primary["speaker"],
                slot,
                item["value_key"],
                kind,
                owner,
                item["text"].strip(),
                expires_on,
                source_last,
                tuple(evidence[id] for id in sorted(evidence, reverse=True)),
                tuple(replaces),
                tuple(local),
                profile_value,
            )
        )
    local_keys = Counter((f.subject, f.slot, f.source_last) for f in facts)
    if any(
        local_keys[f.subject, f.slot, id] != 1
        for f in facts
        for id in f.replaces_in_chunk
    ):
        raise ValueError("Local replacement must match exactly one fact")
    return sorted(facts, key=lambda fact: fact.source_last)
