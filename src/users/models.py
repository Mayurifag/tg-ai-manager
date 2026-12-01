from dataclasses import dataclass
from typing import Optional


@dataclass
class User:
    id: int = 1
    username: Optional[str] = None
    session_string: Optional[str] = None
    telegram_id: Optional[int] = None
    is_premium: bool = False

    # Settings (Strict Booleans)
    autoread_service_messages: bool = False
    autoread_polls: bool = False
    autoread_self: bool = False

    # Debug
    debug_mode: bool = False

    autoread_bots: str = "@lolsBotCatcherBot"
    autoread_regex: str = ""

    # AI configuration
    ai_provider: Optional[str] = None
    ai_prompt: Optional[str] = None

    def is_authenticated(self) -> bool:
        return bool(self.session_string)
