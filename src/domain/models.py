from dataclasses import dataclass, field, fields
from datetime import datetime, timezone
from enum import Enum
from hashlib import sha256
from html import escape as html_escape
from typing import List, Optional


class ChatType(str, Enum):
    USER = "user"
    GROUP = "group"
    CHANNEL = "channel"
    FORUM = "forum"
    TOPIC = "topic"


@dataclass(frozen=True)
class MediaContent:
    # Documents are streamed; image previews are held in memory.
    data: Optional[bytes]
    mime_type: str


@dataclass
class Chat:
    id: int
    name: str
    unread_count: int
    type: ChatType
    last_message_preview: Optional[str] = None
    image_url: Optional[str] = None
    icon_emoji: Optional[str] = None
    is_pinned: bool = False
    last_message_id: Optional[int] = None
    last_message_date: Optional[datetime] = None
    # Available for one-unread dialogs when Telegram supplied decision metadata.
    unread_message: Optional["Message"] = None
    is_human_private: bool = False


@dataclass(frozen=True)
class BriefMessage:
    id: int
    date: datetime
    text: str
    outgoing: bool
    reply_to: int | None
    forwarded: bool
    has_attachment: bool


@dataclass(frozen=True)
class ForumTopicCursor:
    date: datetime
    message_id: int
    topic_id: int


@dataclass
class ForumTopicPage:
    topics: List[Chat]
    next_cursor: Optional[ForumTopicCursor]


@dataclass
class Reaction:
    emoji: str
    count: int
    is_chosen: bool
    custom_emoji_id: Optional[int] = None


@dataclass(frozen=True)
class AdCheck:
    provider: str
    outcome: str
    probability: float | None = None

    @property
    def retryable(self) -> bool:
        return self.outcome in ("timeout", "failed")

    @property
    def label(self) -> str:
        label = {
            "ad": "Ad",
            "not_ad": "Not an ad",
            "below_cutoff": "Below cutoff",
            "refused": "No verdict",
            "timeout": "Check timed out",
            "failed": "Check failed",
        }[self.outcome]
        if self.probability is None:
            return label
        return f"{label} · {self.probability * 100:g}%"

    @property
    def title(self) -> str:
        provider = "OpenAI Decisions" if self.provider == "decisions" else "Gemini"
        return f"{provider} ad check" + (
            " · score is the probability of an ad"
            if self.probability is not None
            else ""
        )


@dataclass(slots=True)
class Message:
    id: int
    text: str
    date: datetime
    sender_name: str
    is_outgoing: bool
    sender_id: Optional[int] = None
    sender_username: Optional[str] = None
    avatar_url: Optional[str] = None
    sender_color: Optional[str] = None
    sender_initials: Optional[str] = None
    reply_to_msg_id: Optional[int] = None
    reply_to_text: Optional[str] = None
    reply_to_sender_name: Optional[str] = None
    # Media fields
    has_media: bool = False
    is_photo: bool = False
    is_video: bool = False
    is_gif: bool = False
    is_animation: bool = False
    media_width: Optional[int] = None
    media_height: Optional[int] = None
    is_sticker: bool = False
    sticker_emoji: Optional[str] = None
    has_sticker_pack: bool = False
    is_document: bool = False
    file_name: Optional[str] = None
    file_size: Optional[int] = None
    webpage_url: Optional[str] = None
    webpage_title: Optional[str] = None
    webpage_description: Optional[str] = None
    forwarded_from: Optional[str] = None
    # Audio fields
    is_audio: bool = False
    is_voice: bool = False
    audio_title: Optional[str] = None
    audio_performer: Optional[str] = None
    # Poll fields
    is_poll: bool = False
    poll_question: Optional[str] = None
    poll_options: List[str] = field(default_factory=list)
    # Service Messages
    is_service: bool = False
    # Reactions
    reactions: List[Reaction] = field(default_factory=list)
    # Grouping (Albums)
    grouped_id: Optional[int] = None
    album_parts: Optional[List["Message"]] = None  # Holds other messages in the group
    # Raw Telegram text is for decisions; text contains sanitized presentation HTML.
    raw_text: Optional[str] = None
    edit_date: Optional[datetime] = None
    ad_checks: tuple[AdCheck, ...] = ()
    can_comment: bool = False
    sticker_source_id: Optional[str] = None
    is_round_video: bool = False
    sticker_pack_key: Optional[str] = None
    voice_duration: int = 0
    voice_waveform: tuple[int, ...] = ()

    @property
    def classification_text(self) -> str:
        return self.raw_text if self.raw_text is not None else self.text

    @property
    def classification_hash(self) -> str:
        return sha256(self.classification_text.encode()).hexdigest()

    @property
    def edited_text_hash(self) -> str | None:
        return self.classification_hash if self.edit_date is not None else None

    @property
    def comment_target_id(self) -> Optional[int]:
        for message in self.album_parts or [self]:
            if message.can_comment:
                return message.id
        return None

    @property
    def media_geometry(self) -> tuple[int, int, int]:
        # shortcut: unknown or >20:1 dimensions use a 4:3 placeholder;
        # revisit if legitimate Telegram media needs more extreme ratios.
        width, height = self.media_width, self.media_height
        if (
            type(width) is not int
            or type(height) is not int
            or not 0 < width <= 100_000
            or not 0 < height <= 100_000
            or width > height * 20
            or height > width * 20
        ):
            return 320, 4, 3
        return min(520, width, max(1, 480 * width // height)), width, height

    def get_preview_text(self) -> str:
        """Returns a text representation of the message, handling media fallbacks."""
        if self.text:
            return self.text

        if self.has_media:
            if self.is_sticker:
                return f"{html_escape(self.sticker_emoji or '')} Sticker"
            elif self.is_gif or self.is_animation:
                return "GIF"
            elif self.is_video:
                return "📹 Video"
            elif self.is_audio:
                if self.is_voice:
                    return "🎤 Voice"
                performer = self.audio_performer or ""
                title = self.audio_title or "Music"
                return html_escape(
                    f"🎵 {performer} - {title}" if performer else f"🎵 {title}"
                )
            elif self.is_poll:
                return html_escape(f"Poll: {self.poll_question or 'Unknown Poll'}")
            elif self.is_document:
                return html_escape(f"📄 {self.file_name or 'File'}")
            elif self.webpage_title:
                return html_escape(self.webpage_title)
            elif self.album_parts:
                return "📷 Album"
            return "📷 Media"

        return "Message"


@dataclass(frozen=True)
class MessageContext:
    message: Message
    topic_id: Optional[int]
    scope_known: bool


@dataclass
class SystemEvent:
    type: str  # "message", "edited", "deleted", "action", "reaction_update"
    text: str
    chat_name: str
    topic_name: Optional[str] = None
    date: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    chat_id: Optional[int] = None
    topic_id: Optional[int] = None
    link: Optional[str] = None
    message_model: Optional[Message] = None
    rendered_html: Optional[str] = None
    is_read: bool = False
    scope_known: bool = True
    read_origin: Optional[str] = None
    read_through: Optional[int] = None
    edit_pts: Optional[int] = None

    def summary_payload(self) -> dict:
        payload = {f.name: getattr(self, f.name) for f in fields(SystemEvent)}
        payload["message_model"] = None
        payload["rendered_html"] = None
        return payload


@dataclass
class ActionLog:
    action: str
    chat_id: int
    chat_name: str
    reason: str
    date: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    link: Optional[str] = None
    id: Optional[int] = None
