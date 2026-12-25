import asyncio
import json
import re
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from quart import request
from telethon import TelegramClient, events, types
from telethon.sessions import MemorySession

from src.adapters.telegram.chat_query_ops import ChatQueryOps
from src.adapters.telegram.event_handlers import EventHandlers
from src.adapters.telegram.media import MediaManager
from src.adapters.telegram.message_parser import MessageParser
from src.adapters.telegram.write_ops import MessageSendResult, PendingMessage, WriteOps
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
from src.infrastructure.telegram_queue import TelegramWriteQueue
from src.web import create_app
from src.web.events import EventBroadcaster


class TranscriptStream(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.messages = [self.message(1, "Originally rendered")]
        self.chat_type = ChatType.GROUP
        self.history_reads = 0
        self.app = app = create_app()
        app.before_serving_funcs.clear()
        app.after_serving_funcs.clear()
        self.adapter = SimpleNamespace(
            _retired=False,
            account_token="fixture",
            display_name="Fixture User",
            profile_avatar_id=None,
            is_connected=lambda: True,
            get_chat=self.get_chat,
            get_messages=self.get_messages,
            get_message_context=AsyncMock(),
            queue_message=AsyncMock(side_effect=self.confirm_send),
        )
        app.user_repo = SimpleNamespace(get_user=self.empty)
        self.account = app.accounts[1] = SimpleNamespace(
            account_id=1,
            tg_adapter=self.adapter,
            chat_interactor=ChatInteractor(self.adapter, None),
            rule_service=SimpleNamespace(
                rule_repo=SimpleNamespace(get_effective_rules=self.empty),
                openai_api_key=None,
                gemini_api_key=None,
                gemini_model=None,
            ),
            events=EventBroadcaster(prefix="/accounts/1"),
        )

    @staticmethod
    def message(msg_id, text):
        return Message(msg_id, text, datetime.now(UTC), "Fixture", False)

    @staticmethod
    async def empty(*args):
        return {}

    @staticmethod
    async def confirm_send(*args, **kwargs):
        completion = asyncio.get_running_loop().create_future()
        completion.set_result(MessageSendResult())
        return PendingMessage(completion)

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
            await self.account.chat_interactor.handle_event(event)
            await self.account.events.broadcast(event)

    async def open_transcript(self, client, topic_id=None):
        url = "/accounts/1/chat/42"
        if topic_id is not None:
            url += f"/topic/{topic_id}"
        page = await client.get(url)
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200, html)
        self.assertIn("Originally rendered", html)
        self.assertNotIn("In the gap", html)
        snapshot = re.search(r'snapshot: "([^"]+)"', html).group(1)
        topic = "" if topic_id is None else f"&topic_id={topic_id}"
        return client.request(
            f"/accounts/1/api/events/stream?chat_id=42{topic}&snapshot={snapshot}&account=fixture",
            headers={"Accept": "text/event-stream"},
        )

    @staticmethod
    def mutation_headers():
        return {
            "X-Requested-With": "XMLHttpRequest",
            "X-Account-Token": "fixture",
        }

    async def test_topic_reply_confirms_the_selected_message(self):
        self.chat_type = ChatType.FORUM
        self.adapter.get_message_context.return_value = MessageContext(
            self.messages[0], 7, True
        )
        async with self.app.test_app():
            response = await self.app.test_client().post(
                "/accounts/1/api/chat/42/messages",
                headers=self.mutation_headers(),
                json={"text": "A reply", "topic_id": 7, "reply_to": 1},
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(await response.get_json(), {"status": "sent"})
        self.adapter.queue_message.assert_awaited_once_with(
            42, "A reply", 7, 1, comment=False
        )

    async def test_channel_comment_uses_a_linked_discussion_target(self):
        self.chat_type = ChatType.CHANNEL
        self.messages[0].can_comment = True
        self.adapter.get_message_context.return_value = MessageContext(
            self.messages[0], None, True
        )
        async with self.app.test_app():
            client = self.app.test_client()
            page = await client.get("/accounts/1/chat/42")
            response = await client.post(
                "/accounts/1/api/chat/42/messages",
                headers=self.mutation_headers(),
                json={"text": "A comment", "reply_to": 1},
            )

        html = await page.get_data(as_text=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn('data-channel="true"', html)
        self.assertIn('data-comment-id="1"', html)
        self.assertIn("Select a post to comment on", html)
        self.adapter.queue_message.assert_awaited_once_with(
            42, "A comment", None, 1, comment=True
        )

    async def test_topic_reply_rejects_a_target_from_another_topic(self):
        self.chat_type = ChatType.FORUM
        self.adapter.get_message_context.return_value = MessageContext(
            self.messages[0], 8, True
        )
        async with self.app.test_app():
            response = await self.app.test_client().post(
                "/accounts/1/api/chat/42/messages",
                headers=self.mutation_headers(),
                json={"text": "Wrong topic", "topic_id": 7, "reply_to": 1},
            )

        self.assertEqual(response.status_code, 409)
        self.adapter.queue_message.assert_not_awaited()

    async def test_send_awaits_confirmation_without_holding_account_lock(self):
        submitted = asyncio.Event()
        completion = asyncio.get_running_loop().create_future()

        async def enqueue(*args, **kwargs):
            submitted.set()
            return PendingMessage(completion)

        self.adapter.queue_message.side_effect = enqueue
        async with (
            self.app.test_app(),
            asyncio.timeout(3),
            asyncio.TaskGroup() as tasks,
        ):
            response = tasks.create_task(
                self.app.test_client().post(
                    "/accounts/1/api/chat/42/messages",
                    headers=self.mutation_headers(),
                    json={"text": "Draft"},
                )
            )
            await submitted.wait()
            self.assertFalse(response.done())
            async with self.app.login_lock:
                completion.set_result(
                    MessageSendResult("Telegram rejected the message.")
                )
        self.assertEqual(response.result().status_code, 422)
        self.assertEqual((await response.result().get_json())["code"], "not_sent")

    async def test_send_deadline_does_not_dispatch_a_message_still_waiting_in_queue(
        self,
    ):
        release_worker, drained = asyncio.Event(), asyncio.Event()
        transport = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=types.InputPeerChat(42)),
            send_message=AsyncMock(),
        )
        queue = TelegramWriteQueue()
        self.addAsyncCleanup(queue.stop)
        await queue.start()
        await queue.enqueue(release_worker.wait)
        self.adapter.queue_message = WriteOps(
            transport, None, queue, None
        ).queue_message

        async def finish():
            drained.set()

        async with self.app.test_app(), asyncio.timeout(3):
            with patch("src.web.routes.chat.SEND_CONFIRMATION_TIMEOUT", 0.01):
                response = await self.app.test_client().post(
                    "/accounts/1/api/chat/-42/messages",
                    headers=self.mutation_headers(),
                    json={"text": "Draft"},
                )
            self.assertEqual(response.status_code, 504)
            self.assertEqual((await response.get_json())["code"], "not_sent")
            await queue.enqueue(finish)
            release_worker.set()
            await drained.wait()
        transport.send_message.assert_not_awaited()

    async def test_account_change_reports_whether_a_send_started(self):
        async with self.app.test_app(), asyncio.timeout(3):
            for started, code in ((False, "not_sent"), (True, "delivery_unknown")):
                with self.subTest(started=started):
                    submitted = asyncio.Event()
                    message = PendingMessage(asyncio.get_running_loop().create_future())

                    async def enqueue(*args, **kwargs):
                        submitted.set()
                        return message

                    self.adapter._retired = False
                    self.adapter.queue_message.side_effect = enqueue
                    async with asyncio.TaskGroup() as tasks:
                        response = tasks.create_task(
                            self.app.test_client().post(
                                "/accounts/1/api/chat/42/messages",
                                headers=self.mutation_headers(),
                                json={"text": "Draft"},
                            )
                        )
                        await submitted.wait()
                        message.send_started = started
                        self.adapter._retired = True
                        message.completion.set_result(
                            MessageSendResult("Old account result")
                        )
                    self.assertEqual(response.result().status_code, 409)
                    payload = await response.result().get_json()
                    self.assertEqual(payload["code"], code)
                    self.assertNotIn("Old account result", payload["error"])

    async def test_send_deadline_during_telegram_call_keeps_delivery_unknown(self):
        started, release = asyncio.Event(), asyncio.Event()

        async def send(*args, **kwargs):
            started.set()
            await release.wait()
            return self.messages[0]

        transport = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=types.InputPeerChat(42)),
            send_message=AsyncMock(side_effect=send),
        )
        queue = TelegramWriteQueue()
        self.addAsyncCleanup(queue.stop)
        await queue.start()
        self.adapter.queue_message = WriteOps(
            transport, None, queue, None
        ).queue_message
        async with self.app.test_app(), asyncio.timeout(3):
            with patch("src.web.routes.chat.SEND_CONFIRMATION_TIMEOUT", 0.05):
                response = await self.app.test_client().post(
                    "/accounts/1/api/chat/-42/messages",
                    headers=self.mutation_headers(),
                    json={"text": "Draft"},
                )
            self.assertTrue(started.is_set())
            self.assertEqual(response.status_code, 504)
            self.assertEqual((await response.get_json())["code"], "delivery_unknown")
            release.set()
            await queue.join()
        transport.send_message.assert_awaited_once()

    async def test_list_summary_keeps_display_text_and_omits_full_transcript(self):
        client = self.account.events.subscribe()
        for text, expected in (
            ("A new message", "A new message"),
            ("A &amp; B<br><b>next</b>", "A & B\nnext"),
            ("Fish &amp; chips", "Fish & chips"),
        ):
            await self.publish(2, text)
            summary = json.loads(client.queue.get_nowait())
            self.assertEqual(summary["text_plain"], expected)
            self.assertEqual(summary["chat_id"], "42")
            self.assertIsNone(summary["rendered_html"])
            self.assertEqual(
                set(summary["message_model"]), {"id", "date", "is_outgoing"}
            )

    async def test_topic_catches_up_once_then_delivers_live_events(self):
        @self.app.context_processor
        async def during_render():
            if request.path == "/accounts/1/api/events/stream":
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
            prefetch = await client.head("/accounts/1/api/chat/42/history")
            self.assertEqual(prefetch.status_code, 200)
            self.assertEqual(await prefetch.get_data(), b"")
            self.assertEqual(self.history_reads, 1)
            connection = await self.open_transcript(client)
            async with connection as stream, asyncio.timeout(3):
                self.assertEqual(await stream.receive(), b": connected\n\n")
                await self.publish(2, "Live without catch-up")
                live = json.loads((await stream.receive()).removeprefix(b"data: "))
                self.assertEqual(live["type"], "message")
                self.assertEqual(live["message_model"]["id"], 2)
                self.assertEqual(self.history_reads, 1)
                await stream.disconnect()

    async def test_repeated_resync_cannot_hold_the_history_lock_indefinitely(self):
        async def unstable_history(*args, **kwargs):
            if load.await_count <= 3:
                await self.account.chat_interactor.handle_event(
                    SystemEvent("resync_required", "", "")
                )
            return self.messages.copy()

        load = self.adapter.get_messages = AsyncMock(side_effect=unstable_history)
        client = self.app.test_client()
        path = "/accounts/1/api/chat/42/history"
        self.assertEqual((await client.get(path)).status_code, 503)
        self.assertEqual(load.await_count, 3)
        self.assertEqual((await client.get(path)).status_code, 200)

    async def test_video_renders_telegram_thumbnail_as_its_poster(self):
        video = self.message(2, "")
        video.has_media = True
        video.is_video = True
        video.media_width = 1280
        video.media_height = 720
        self.messages = [video]
        async with self.app.test_app():
            client = self.app.test_client()
            page = await client.get("/accounts/1/chat/42")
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
                poster = await client.get("/accounts/1/media/42/2/poster")
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200, html)
        self.assertIn('data-preview="/accounts/1/media/42/2/poster"', html)
        self.assertIn('src="/accounts/1/media/stream/42/2"', html)
        self.assertEqual(poster.status_code, 200)
        self.assertEqual(poster.mimetype, "image/jpeg")
        self.assertEqual(await poster.get_data(), b"\xff\xd8poster\xff\xd9")
        adapter.download_media.assert_awaited_once_with(42, 2, "poster")

    async def test_video_range_requests_fetch_only_the_needed_blocks(self):
        data = bytes(range(251)) * 5000
        document = types.Document(
            1, 1, b"x", datetime.now(UTC), "video/mp4", len(data), 1, []
        )
        telegram = TelegramClient(MemorySession(), 1, "fixture")
        telegram.session.set_dc(1, "localhost", 443)
        self.addAsyncCleanup(telegram.disconnect)
        media = MediaManager(telegram)
        self.addAsyncCleanup(media.close)
        self.adapter.get_stream_document = AsyncMock(return_value=document)
        self.adapter.stream_document = media.open_document_stream
        reads = []
        interrupted_offsets = []

        async def read(_, rpc):
            if rpc.offset == 524288 and rpc.limit == 524288:
                interrupted_offsets.append(rpc.offset)
                if len(interrupted_offsets) == 1:
                    raise ConnectionResetError
            block = data[rpc.offset : rpc.offset + rpc.limit]
            reads.append(len(block))
            return SimpleNamespace(bytes=block)

        async with self.app.test_app():
            client = self.app.test_client()
            with patch.object(telegram, "_call", side_effect=read):
                for header, start, end, budget in (
                    ("bytes=0-1", 0, 2, 4096),
                    ("bytes=524287-524288", 524287, 524289, 8192),
                    ("bytes=-2000000", 0, len(data), len(data)),
                ):
                    with self.subTest(header=header):
                        reads.clear()
                        response = await client.get(
                            "/accounts/1/media/stream/42/2", headers={"Range": header}
                        )
                        self.assertEqual(response.status_code, 206)
                        self.assertEqual(
                            response.headers["Content-Range"],
                            f"bytes {start}-{end - 1}/{len(data)}",
                        )
                        self.assertEqual(await response.get_data(), data[start:end])
                        self.assertLessEqual(sum(reads), budget)
        self.assertEqual(interrupted_offsets, [524288, 524288])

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
            page = await self.app.test_client().get("/accounts/1/chat/42")

        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200, html)
        self.assertNotIn("hover-reaction", html)
        self.assertIn('class="reaction-pill', html)
        video = re.search(r'<video class="message-sticker"[^>]*>', html).group()
        self.assertIn('data-animation="/accounts/1/media/42/2"', video)
        self.assertNotIn(" autoplay", video)
        self.assertNotIn(" controls", video)
        self.assertIn(
            'class="sticker-pack-trigger" data-msg-id="2"',
            html,
        )
        self.assertIn(
            'class="custom-emoji" '
            'data-media-src="/accounts/1/media/custom_emoji/5217979398820499845" alt="⭐"',
            html,
        )

    async def test_reply_preview_resolves_only_in_the_original_chat(self):
        peer = types.PeerChannel(42)
        messages = [
            types.Message(
                number,
                peer,
                date=datetime.now(UTC),
                message="Reply",
                reply_to=types.MessageReplyHeader(
                    reply_to_msg_id=1, reply_to_peer_id=origin
                ),
            )
            for number, origin in ((3, types.PeerChannel(43)), (2, None))
        ]
        messages.append(types.Message(1, peer, date=datetime.now(UTC), message="Local"))
        client = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=types.InputPeerChannel(42, 1)),
            get_messages=AsyncMock(return_value=messages),
        )
        media = MediaManager(client)
        self.addAsyncCleanup(media.close)
        query = ChatQueryOps(client, MessageParser(client, media), media)

        external, local, _ = await query.get_messages(-1000000000042)

        self.assertIsNone(external.reply_to_msg_id)
        self.assertIsNone(external.reply_to_text)
        self.assertEqual(local.reply_to_msg_id, 1)
        self.assertEqual(local.reply_to_text, "Local")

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
        handlers.event_sink = self.account.events.broadcast
        telegram = Mock()
        handlers.register_handlers(telegram)
        on_edit = next(
            call.args[0]
            for call in telegram.add_event_handler.call_args_list
            if len(call.args) == 2 and isinstance(call.args[1], events.MessageEdited)
        )
        async with self.app.test_app():
            page = await self.app.test_client().get("/accounts/1/chat/42")
            self.assertEqual(page.status_code, 200)
            self.assertIn(
                f'data-edit-date="{current.edit_date.isoformat()}"',
                await page.get_data(as_text=True),
            )
            client = self.account.events.subscribe(42)
            async with self.app.app_context():
                await on_edit(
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
                    thumbs=[
                        types.PhotoSize("x", 640, 360, len(b"\xff\xd8poster\xff\xd9"))
                    ],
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
