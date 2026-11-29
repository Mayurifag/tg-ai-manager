from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from heapq import nlargest
import re
import unicodedata

STOP_WORDS = frozenset(
    """
about actually again after alright also been being better both could did does doing
done even from going good have here just kind know last later let like liked maybe
more much never next okay only other really said say should some something still
such sure take tell than that their them then there these they thing this those
though time today tomorrow very want was well were what when where which who will
with would yeah year yes you your
была были было быть вчера вообще вроде где давай даже если есть ещё зато здесь
знаю или как какая когда конечно куда ладно лучше меня мне мог можно может надо
наш нет ничего норм она они опять очень пока потом почему просто разве раньше
сама себе сегодня сейчас скажи скоро снова спасибо там тебя тебе тоже тогда
только уже хочу хотел чего чем что чтобы это этой этот завтра больше
""".split()
)
CHANGE_CUES = re.compile(
    r"\b(?:moved|cancel(?:led|ed)?|rescheduled|no longer|not anymore|not going|"
    r"changed my mind|actually not|переехал\w*|отмен\w*|перен[её]с\w*|передумал\w*|больше не)\b",
    re.IGNORECASE,
)
CLAUSE_BOUNDARY = re.compile(
    r"[.!?;\n]+|\b(?:but|however|но|зато|хотя)\b", re.IGNORECASE
)


def _terms(text: str) -> set[str]:
    text = unicodedata.normalize("NFKC", text.casefold()).replace("ё", "е")
    return {
        token
        for token in re.findall(r"[^\W_]+", text)
        if len(token) >= 3 and not token.isdecimal() and token not in STOP_WORDS
    }


def relevant_facts(context: dict, candidates: Iterable) -> dict[int, dict]:
    """Prefer omission to guessing when the exchange has no clear topic match."""
    target = context["target"]
    exchange = context["exchange"]
    visible = {m["id"]: m for m in [*exchange, target]}
    if context["reply_context"]:
        message = context["reply_context"]
        visible[message["id"]] = message
    reply = visible.get(target["reply_to"])
    anchor = _terms(target["text"]) | (_terms(reply["text"]) if reply else set())
    nearby = _terms(" ".join(m["text"] for m in exchange[-4:] if not m["forwarded"]))
    changes = [
        (m["id"], _terms(clause))
        for m in visible.values()
        if not m["forwarded"]
        for clause in CLAUSE_BOUNDARY.split(m["text"])
        if CHANGE_CUES.search(clause)
    ]
    now = datetime.now(UTC)
    window_start = exchange[0]["id"] if exchange else target["id"]
    ranked = []
    for row in candidates:
        direct_ref = target["reply_to"] == row["source_last"]
        source = visible.get(row["source_last"])
        if source is None and (direct_ref or row["source_last"] >= window_start):
            continue
        if source is not None and row["quote"] not in source["text"]:
            continue
        source_date = datetime.fromisoformat(row["date"])
        if (
            row["section"] in {"context", "follow_up"}
            and not row["expires_on"]
            and now - source_date > timedelta(days=14)
        ):
            continue
        if row["slot"] == "age" and now - source_date > timedelta(days=90):
            continue

        keys = _terms(f"{row['slot']} {row['value_key']}")
        text_terms = _terms(row["text"])
        strong = anchor & keys
        shared = anchor & text_terms
        if direct_ref or strong or shared:
            score = 7 * direct_ref + 4 * len(strong) + 2 * len(shared)
        elif len(anchor) <= 1 and (keys & nearby or len(text_terms & nearby) >= 2):
            score = 1
        else:
            continue

        if any(
            id > row["source_last"] and terms & (keys | text_terms)
            for id, terms in changes
        ):
            continue
        ranked.append((score, row["source_last"], row["id"], row))
    return {
        fact_id: {
            "fact": row["text"],
            "as_of": row["date"][:10],
            "subject": row["subject"],
            **({"next_actor": row["owner"]} if row["owner"] else {}),
        }
        for _, _, fact_id, row in nlargest(4, ranked, key=lambda item: item[:3])
    }
