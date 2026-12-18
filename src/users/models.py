from dataclasses import dataclass
from typing import Optional


@dataclass
class User:
    id: int
    username: Optional[str] = None
    session_string: Optional[str] = None
    telegram_id: Optional[int] = None
    is_premium: bool = False

    # Settings (Strict Booleans)
    autoread_service_messages: bool = False
    autoread_polls: bool = False

    # Debug
    debug_mode: bool = False

    autoread_bots: str = ""
    autoread_regex: str = ""

    # AI configuration
    ai_prompt: Optional[str] = None
    auto_install_video_packs: bool = True

    @property
    def automation_policy(self):
        return (
            self.id,
            self.telegram_id,
            self.session_string,
            self.autoread_service_messages,
            self.autoread_polls,
            self.autoread_bots,
            self.autoread_regex,
            self.ai_prompt,
        )

    def is_authenticated(self) -> bool:
        return bool(self.session_string)
