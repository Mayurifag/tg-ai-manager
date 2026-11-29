import asyncio
from collections.abc import Awaitable, Callable

from telethon import types, utils

from src.adapters.telegram.query_errors import unavailable
from src.domain.errors import TelegramUnavailable
from src.domain.models import BriefMessage
from src.infrastructure.tasks import raise_if_cancelled

TELEGRAM_NOTIFICATIONS_ID = 777000


async def _read(check, call, *args, **kwargs):
    check()
    try:
        result = await call(*args, **kwargs)
    except asyncio.CancelledError:
        raise_if_cancelled()
        check()
        raise TelegramUnavailable() from None
    except Exception as error:
        check()
        raise unavailable(error) from None
    check()
    return result


def is_human_private(entity) -> bool:
    return (
        isinstance(entity, types.User)
        and entity.id != TELEGRAM_NOTIFICATIONS_ID
        and not entity.min
        and not entity.bot
        and not entity.is_self
    )


class BriefHistory:
    def __init__(
        self,
        client,
        peer,
        check: Callable[[], None],
        check_cooldown: Callable[[], Awaitable[None]],
    ):
        self.client = client
        self.peer = peer
        self.check = check
        self.check_cooldown = check_cooldown

    @classmethod
    async def open(
        cls,
        client,
        chat_id: int,
        check: Callable[[], None],
        check_cooldown: Callable[[], Awaitable[None]],
    ):
        check()
        if chat_id <= 0:
            return None
        await check_cooldown()
        peer = await _read(check, client.get_input_entity, chat_id)
        if not isinstance(peer, types.InputPeerUser) or peer.user_id != chat_id:
            return None
        await check_cooldown()
        entity = await _read(check, client.get_entity, peer)
        if not is_human_private(entity) or entity.id != chat_id:
            return None
        return cls(client, peer, check, check_cooldown)

    def _same_peer(self, message) -> bool:
        peer = getattr(message, "peer_id", None)
        return peer is not None and utils.get_peer_id(peer) == self.peer.user_id

    def _text(self, message) -> BriefMessage:
        reply = message.reply_to
        reply_peer = getattr(reply, "reply_to_peer_id", None)
        local_reply = (
            reply_peer is None or utils.get_peer_id(reply_peer) == self.peer.user_id
        )
        return BriefMessage(
            message.id,
            message.date,
            message.message or "",
            bool(message.out),
            getattr(reply, "reply_to_msg_id", None) if local_reply else None,
            message.fwd_from is not None,
            message.media is not None
            and not isinstance(message.media, types.MessageMediaEmpty),
        )

    async def exact(self, ids: list[int]) -> dict[int, BriefMessage]:
        if not ids:
            self.check()
            return {}
        messages = await self._read_messages(ids=ids)
        expected = set(ids)
        return {
            message.id: self._text(message)
            for message in messages
            if isinstance(message, types.Message)
            and message.id in expected
            and self._same_peer(message)
        }

    async def _read_messages(self, **params) -> list:
        await self.check_cooldown()
        return await _read(self.check, self.client.get_messages, self.peer, **params)

    async def _window(self, **params) -> list:
        messages = await self._read_messages(**params)
        if any(not self._same_peer(message) for message in messages):
            raise TelegramUnavailable()
        return messages

    async def recent(self, *, before: int = 0, limit: int = 32) -> list[BriefMessage]:
        messages = await self._window(offset_id=before, limit=limit)
        return [
            self._text(message)
            for message in messages
            if isinstance(message, types.Message)
        ]

    async def newest_id(self) -> int:
        messages = await self._window(limit=1)
        return messages[0].id if messages else 0

    async def page(self, *, after: int, through: int, limit: int):
        if after >= through:
            return []
        messages = await self._window(
            reverse=True,
            min_id=after,
            max_id=through + 1 if through < 2**31 - 1 else 0,
            limit=limit,
        )
        previous = after
        page = []
        for message in messages:
            if not previous < message.id <= through or not isinstance(
                message, (types.Message, types.MessageService)
            ):
                raise TelegramUnavailable()
            previous = message.id
            page.append(
                (
                    message.id,
                    self._text(message) if isinstance(message, types.Message) else None,
                )
            )
        return page
