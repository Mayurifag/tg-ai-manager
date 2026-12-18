from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, Optional


class RuleType(str, Enum):
    AUTOREAD = "autoread"
    AUTOREACT = "autoreact"
    AI_AUTOREAD = "ai_autoread"


@dataclass
class Rule:
    user_id: int
    chat_id: int
    id: Optional[int] = None
    rule_type: RuleType = RuleType.AUTOREAD
    topic_id: Optional[int] = None  # None means applies to whole chat
    config: Dict[str, Any] = field(default_factory=dict)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    chat_name: str | None = field(default=None, compare=False)
    topic_name: str | None = field(default=None, compare=False)
    missing_since: str | None = field(default=None, compare=False)


@dataclass(frozen=True)
class ReadDecision:
    should_read: bool
    reason: str = ""
    classified_text: str | None = None


@dataclass(frozen=True)
class ReactDecision:
    should_react: bool
    emoji: str = ""
    reason: str = ""
