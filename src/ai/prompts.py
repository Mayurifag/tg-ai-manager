from functools import lru_cache
from pathlib import Path
import tomllib


class PromptBundleError(RuntimeError):
    pass


_PROMPT_PATH = Path(__file__).with_name("prompts.toml")
_PROMPT_NAMES = {
    "classification",
    "classification_additional_prefix",
    "decisions_ad",
    "extraction",
    "extraction_retry",
    "reply",
    "reply_guided",
    "reply_mixed_language",
    "reply_mixed_language_retry",
    "reply_unguided",
    "voice_polish",
}


@lru_cache(maxsize=1)
def load_prompts() -> dict[str, str]:
    try:
        bundle = tomllib.loads(_PROMPT_PATH.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as error:
        raise PromptBundleError("AI prompt bundle is unavailable") from error
    if (
        not isinstance(bundle, dict)
        or set(bundle) != _PROMPT_NAMES
        or any(
            not isinstance(value, str) or not value.strip() or "\x00" in value
            for value in bundle.values()
        )
    ):
        raise PromptBundleError("AI prompt bundle is invalid")
    return bundle


def prompt(name: str) -> str:
    try:
        return load_prompts()[name]
    except KeyError:
        raise PromptBundleError("Unknown AI prompt") from None
