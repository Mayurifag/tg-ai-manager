from functools import lru_cache
from typing import Optional

from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    VALKEY_URL: str = "redis://valkey:6379/0"
    DB_PATH: str = "data.db"
    MANUAL_ONLY: bool = False

    TG_API_ID: int
    TG_API_HASH: str

    GEMINI_API_KEY: Optional[str] = None
    GEMINI_MODEL: Optional[str] = None
    OPENAI_API_KEY: Optional[str] = None

    # Configured source for explicit rules imports
    RULES_SYNC_URL: Optional[str] = None
    RULES_SYNC_TOKEN: Optional[str] = None
    RULES_EXPORT_TOKEN: Optional[str] = None


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()  # type: ignore
