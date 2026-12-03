import asyncio
import json
import re
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from quart import request
from telethon import types

from src.adapters.telegram.event_handlers import EventHandlers
from src.adapters.telegram.media import MediaManager
from src.adapters.telegram.message_parser import MessageParser
from src.application.interactors import ChatInteractor
from src.domain.models import (
    Chat,
    ChatType,
    MediaContent,
    Message,
    MessageContext,
    Reaction,
    SystemEvent,
)
from src.web import create_app


class TranscriptStream(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.messages = [self.message(1, "Originally rendered")]
        self.chat_type = ChatType.GROUP
        self.history_reads = 0
        self.app = app = create_app()
        app.before_serving_funcs.clear()
        app.after_serving_funcs.clear()
        app.tg_adapter = SimpleNamespace(
            _retired=False,
            account_token="fixture",
            display_name="Fixture User",
            profile_avatar_id=None,
            is_connected=lambda: True,
            get_chat=self.get_chat,
            get_messages=self.get_messages,
            get_message_context=AsyncMock(),
            send_message=AsyncMock(),
        )
        app.chat_interactor = ChatInteractor(app.tg_adapter, None)
        app.rule_service = SimpleNamespace(get_effective_rules=self.empty)
        app.user_repo = SimpleNamespace(get_user=self.empty)

    @staticmethod
    def message(msg_id, text):
        return Message(msg_id, text, datetime.now(UTC), "Fixture", False)

    @staticmethod
    async def empty(*args):
        return {}

    async def get_chat(self, chat_id):
        return Chat(chat_id, "Fixture", 0, self.chat_type)

    async def get_messages(self, chat_id, *, topic_id, offset_id):
        self.history_reads += 1
        return self.messages.copy()

    async def publish(self, msg_id, text, topic_id=None):
        message = self.message(msg_id, text)
        self.messages.insert(0, message)
        event = SystemEvent(
            "message",
            text,
            "Fixture",
            chat_id=42,
            topic_id=topic_id,
            message_model=message,
        )
        async with self.app.app_context():
            await self.app.chat_interactor.handle_event(event)
            await self.app.events.broadcast(event)

    async def open_transcript(self, client, topic_id=None):
        url = "/chat/42" if topic_id is None else f"/chat/42/topic/{topic_id}"
        page = await client.get(url)
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200, html)
        self.assertIn("Originally rendered", html)
        self.assertNotIn("In the gap", html)
        snapshot = re.search(r'snapshot: "([^"]+)"', html).group(1)
        topic = "" if topic_id is None else f"&topic_id={topic_id}"
        return client.request(
            f"/api/events/stream?chat_id=42{topic}&snapshot={snapshot}&account=fixture",
            headers={"Accept": "text/event-stream"},
        )

    @staticmethod
    def mutation_headers():
        return {
            "X-Requested-With": "XMLHttpRequest",
            "X-Account-Token": "fixture",
        }

    async def test_topic_reply_queues_the_selected_message(self):
        self.chat_type = ChatType.FORUM
        self.app.tg_adapter.get_message_context.return_value = MessageContext(
            self.messages[0], 7, True
        )
        async with self.app.test_app():
            response = await self.app.test_client().post(
                "/api/chat/42/messages",
                headers=self.mutation_headers(),
                json={"text": "A reply", "topic_id": 7, "reply_to": 1},
            )

        self.assertEqual(response.status_code, 202)
        self.app.tg_adapter.send_message.assert_awaited_once_with(
            42, "A reply", 7, 1, comment=False
        )

    async def test_channel_comment_uses_a_linked_discussion_target(self):
        self.chat_type = ChatType.CHANNEL
        self.messages[0].can_comment = True
        self.app.tg_adapter.get_message_context.return_value = MessageContext(
            self.messages[0], None, True
        )
        async with self.app.test_app():
            client = self.app.test_client()
            page = await client.get("/chat/42")
            response = await client.post(
                "/api/chat/42/messages",
                headers=self.mutation_headers(),
                json={"text": "A comment", "reply_to": 1},
            )

        html = await page.get_data(as_text=True)
        self.assertEqual(response.status_code, 202)
        self.assertIn('data-channel="true"', html)
        self.assertIn('data-comment-id="1"', html)
        self.assertIn("Select a post to comment on", html)
        self.app.tg_adapter.send_message.assert_awaited_once_with(
            42, "A comment", None, 1, comment=True
        )

    async def test_topic_reply_rejects_a_target_from_another_topic(self):
        self.chat_type = ChatType.FORUM
        self.app.tg_adapter.get_message_context.return_value = MessageContext(
            self.messages[0], 8, True
        )
        async with self.app.test_app():
            response = await self.app.test_client().post(
                "/api/chat/42/messages",
                headers=self.mutation_headers(),
                json={"text": "Wrong topic", "topic_id": 7, "reply_to": 1},
            )

        self.assertEqual(response.status_code, 409)
        self.app.tg_adapter.send_message.assert_not_awaited()

    async def test_topic_catches_up_once_then_delivers_live_events(self):
        @self.app.context_processor
        async def during_render():
            if request.path == "/api/events/stream":
                await self.publish(3, "During snapshot render", topic_id=7)
            return {}

        async with self.app.test_app():
            client = self.app.test_client()
            connection = await self.open_transcript(client, topic_id=7)
            await self.publish(2, "In the gap", topic_id=7)
            async with connection as stream, asyncio.timeout(3):
                self.assertEqual(await stream.receive(), b": connected\n\n")
                snapshot = json.loads((await stream.receive()).removeprefix(b"data: "))
                self.assertEqual(snapshot["type"], "transcript_snapshot")
                self.assertIn("In the gap", snapshot["html"])
                self.assertNotIn("During snapshot render", snapshot["html"])
                live = json.loads((await stream.receive()).removeprefix(b"data: "))
                self.assertEqual(live["message_model"]["id"], 3)
                self.assertEqual(self.history_reads, 2)
                await stream.disconnect()

    async def test_current_transcript_opens_without_another_history_read(self):
        async with self.app.test_app():
            client = self.app.test_client()
            connection = await self.open_transcript(client)
            async with connection as stream, asyncio.timeout(3):
                self.assertEqual(await stream.receive(), b": connected\n\n")
                await self.publish(2, "Live without catch-up")
                live = json.loads((await stream.receive()).removeprefix(b"data: "))
                self.assertEqual(live["type"], "message")
                self.assertEqual(live["message_model"]["id"], 2)
                self.assertEqual(self.history_reads, 1)
                await stream.disconnect()

    async def test_video_renders_telegram_thumbnail_as_its_poster(self):
        video = self.message(2, "")
        video.has_media = True
        video.is_video = True
        video.media_width = 1280
        video.media_height = 720
        self.messages = [video]
        async with self.app.test_app():
            client = self.app.test_client()
            page = await client.get("/chat/42")
            adapter = SimpleNamespace(
                download_media=AsyncMock(
                    return_value=MediaContent(
                        data=b"\xff\xd8poster\xff\xd9",
                        mime_type="image/jpeg",
                    )
                )
            )
            with patch(
                "src.web.routes.media._get_tg_adapter",
                return_value=adapter,
            ):
                poster = await client.get("/media/42/2/poster")
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200, html)
        self.assertIn('poster="/media/42/2/poster"', html)
        self.assertIn('src="/media/stream/42/2"', html)
        self.assertEqual(poster.status_code, 200)
        self.assertEqual(poster.mimetype, "image/jpeg")
        self.assertEqual(await poster.get_data(), b"\xff\xd8poster\xff\xd9")
        adapter.download_media.assert_awaited_once_with(42, 2, "poster")

    async def test_video_sticker_autoplays_with_custom_reaction_fallback(self):
        sticker = self.message(2, "")
        sticker.has_media = True
        sticker.is_sticker = True
        sticker.is_video = True
        sticker.sticker_emoji = "🌟"
        sticker.has_sticker_pack = True
        sticker.reactions = [Reaction("⭐", 1, False, 5217979398820499845)]
        self.messages = [sticker]

        async with self.app.test_app():
            page = await self.app.test_client().get("/chat/42")

        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200, html)
        self.assertNotIn("hover-reaction", html)
        self.assertIn('class="reaction-pill', html)
        video = re.search(r'<video class="message-sticker"[^>]*>', html).group()
        self.assertIn(" autoplay", video)
        self.assertNotIn(" controls", video)
        self.assertIn(
            'class="sticker-pack-trigger" data-msg-id="2"',
            html,
        )
        self.assertIn(
            'class="custom-emoji" '
            'data-media-src="/media/custom_emoji/5217979398820499845" alt="⭐"',
            html,
        )

    async def test_parser_marks_stickers_that_belong_to_a_pack(self):
        media = MediaManager(SimpleNamespace())
        self.addAsyncCleanup(media.close)
        document = SimpleNamespace(
            mime_type="video/webm",
            size=12,
            attributes=[
                types.DocumentAttributeSticker(
                    "🌟",
                    types.InputStickerSetID(7200000000000000001, 1),
                )
            ],
        )
        telegram_message = SimpleNamespace(
            id=2,
            message="",
            entities=[],
            date=datetime.now(UTC),
            media=types.MessageMediaDocument(document=document),
            action=None,
            fwd_from=None,
            from_id=None,
            post=False,
            sender=None,
            reply_to=None,
            reactions=None,
            grouped_id=None,
            out=False,
            edit_date=None,
            replies=types.MessageReplies(0, 0, comments=True),
        )

        message = await MessageParser(None, media)._parse_message(
            telegram_message, chat_id=42
        )

        self.assertTrue(message.is_sticker)
        self.assertTrue(message.has_sticker_pack)
        self.assertTrue(message.can_comment)

    def test_custom_emoji_entity_survives_message_sanitizing(self):
        text = MessageParser(None, None)._extract_text(
            SimpleNamespace(
                message="🙂",
                entities=[
                    types.MessageEntityCustomEmoji(
                        offset=0,
                        length=2,
                        document_id=5217979398820499845,
                    )
                ],
            )
        )

        self.assertEqual(
            text,
            '<tg-emoji emoji-id="5217979398820499845">🙂</tg-emoji>',
        )

    async def test_edit_revision_in_transcript_and_live_edit(self):
        current = self.messages[0]
        current.edit_date = datetime(2026, 11, 23, 12, 2, tzinfo=UTC)
        older = self.message(current.id, "Older edit")
        older.edit_date = datetime(2026, 11, 23, 12, 1, tzinfo=UTC)
        original = types.UpdateEditMessage(
            types.Message(older.id, types.PeerChat(42), date=older.date),
            pts=123,
            pts_count=1,
        )
        parser = SimpleNamespace(
            _cache_message_chat=Mock(), _parse_message=AsyncMock(return_value=older)
        )
        handlers = EventHandlers(None, parser, Mock(), self.empty)
        handlers.add_event_listener(self.app.events.broadcast)
        async with self.app.test_app():
            page = await self.app.test_client().get("/chat/42")
            self.assertEqual(page.status_code, 200)
            self.assertIn(
                f'data-edit-date="{current.edit_date.isoformat()}"',
                await page.get_data(as_text=True),
            )
            client = self.app.events.subscribe(42)
            async with self.app.app_context():
                await handlers._handle_edited_message(
                    SimpleNamespace(
                        original_update=original,
                        message=original.message,
                        chat_id=42,
                        get_chat=AsyncMock(return_value=types.ChatEmpty(42)),
                    )
                )
            event = json.loads(client.queue.get_nowait())
            self.assertEqual(event["edit_pts"], 123)
            self.assertEqual(
                event["message_model"]["edit_date"], older.edit_date.isoformat()
            )
            self.assertIn(
                f'data-edit-date="{older.edit_date.isoformat()}"',
                event["rendered_html"],
            )


class VideoPoster(unittest.IsolatedAsyncioTestCase):
    async def test_document_poster_downloads_a_static_thumbnail(self):
        class Client:
            def __init__(self):
                self.thumbs = []

            async def download_media(self, media, *, file, thumb=None):
                self.thumbs.append(thumb)
                if getattr(thumb, "type", thumb) != "x":
                    return None
                file.write(b"\xff\xd8poster\xff\xd9")
                return file

        client = Client()
        media = MediaManager(client)
        self.addAsyncCleanup(media.close)
        message = SimpleNamespace(
            id=7,
            media=types.MessageMediaDocument(
                document=SimpleNamespace(
                    attributes=[],
                    mime_type="video/mp4",
                    thumbs=[types.PhotoSize("x", 640, 360, 12)],
                )
            ),
        )
        media.remember_messages(42, [message])

        poster = await media.download_media(42, 7, "poster")

        self.assertEqual(poster.data, b"\xff\xd8poster\xff\xd9")
        self.assertEqual(poster.mime_type, "image/jpeg")
        self.assertEqual(client.thumbs, [message.media.document.thumbs[0]])

    async def test_custom_emoji_downloads_a_static_thumbnail(self):
        document = SimpleNamespace(
            mime_type="application/x-tgsticker",
            thumbs=[types.PhotoSize("m", 100, 100, 12)],
        )

        class Client:
            def __init__(self):
                self.request = None
                self.thumbs = []

            async def __call__(self, request):
                self.request = request
                return [document]

            async def download_media(self, media, *, file, thumb=None):
                self.thumbs.append(thumb)
                file.write(b"\xff\xd8emoji\xff\xd9")
                return file

        client = Client()
        media = MediaManager(client)
        self.addAsyncCleanup(media.close)

        emoji = await media.get_custom_emoji_media(5217979398820499845)

        self.assertEqual(
            client.request.document_id,
            [5217979398820499845],
        )
        self.assertEqual(client.thumbs, [document.thumbs[0]])
        self.assertEqual(emoji.data, b"\xff\xd8emoji\xff\xd9")
        self.assertEqual(emoji.mime_type, "image/jpeg")
