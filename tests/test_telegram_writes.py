import asyncio
import unittest
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

from telethon import errors, functions, types, utils

from src.adapters.telegram import TelethonAdapter
from src.adapters.telegram.chat_query_ops import ChatQueryOps
from src.adapters.telegram.event_handlers import EventHandlers
from src.adapters.telegram.message_parser import MessageParser
from src.adapters.telegram.read_ops import ReadOps
from src.adapters.telegram.recovering_client import _WriteAwarePacker
from src.adapters.telegram.write_ops import WriteOps
from src.domain.errors import TelegramUnavailable
from src.domain.models import Chat, ChatType, Message, SystemEvent
from src.infrastructure.telegram_queue import TelegramWriteQueue, WriteQueueFull
from src.rules.models import Rule, RuleType
from src.rules.service import RuleService
from src.users.models import User


class TelegramWrites(unittest.IsolatedAsyncioTestCase):
    async def test_sends_pass_unrelated_reads_without_starving_them(self):
        order = []
        started, release = asyncio.Event(), asyncio.Event()

        async def read(request):
            order.append(request.max_id)
            started.set()
            await release.wait()
            return True

        async def send(peer, text, **kwargs):
            order.append(text)
            return True

        client = SimpleNamespace(
            get_input_entity=AsyncMock(
                side_effect=lambda p: types.InputPeerChat(p.chat_id)
            ),
            send_once=read,
            send_message=send,
        )
        queue = TelegramWriteQueue()
        ops = WriteOps(client, None, queue, None)
        rules = {-i: Rule(1, -i) for i in range(1, 7)}

        async def snapshot(users, chat_id, topic_id):
            return User(1), {RuleType.AUTOREAD: rules[chat_id]}

        service = RuleService(
            SimpleNamespace(get_snapshot=snapshot), AsyncMock(), ops, None
        )
        self.addAsyncCleanup(ops.close)
        self.addAsyncCleanup(queue.stop)
        async with asyncio.timeout(2):
            for offset in (0, 6):
                for i in range(1, 7):
                    bound = offset + i
                    message = Message(bound, "News", datetime.now(UTC), "Peer", False)
                    await service.handle_new_message_event(
                        SystemEvent(
                            "message",
                            "News",
                            "Group",
                            chat_id=-i,
                            message_model=message,
                        )
                    )
            await queue.start()
            await started.wait()
            messages = [await ops.queue_message(-10, str(i)) for i in range(8)]
            release.set()
            await queue.join()
        self.assertEqual(order[:2], [1, "0"])
        self.assertLess(order.index(2), order.index("7"))
        self.assertEqual(
            [x for x in order if isinstance(x, int)],
            list(range(1, 7)) + list(range(7, 13)),
        )
        self.assertEqual(
            [x for x in order if isinstance(x, str)], list(map(str, range(8)))
        )
        self.assertTrue(all(m.completion.result().error is None for m in messages))

    async def test_automatic_reads_respect_topic_policy_and_manual_order(self):
        peer = types.InputPeerChannel(42, 1)
        chat_id = utils.get_peer_id(peer)
        writes = []

        async def read(request):
            writes.append((request.msg_id, request.read_max_id))
            return True

        async def send(*args, **kwargs):
            writes.append("sent")
            return True

        client = AsyncMock(return_value=SimpleNamespace(topics=[]))
        client.get_input_entity.return_value = peer
        client.send_once = read
        client.send_message = send
        queue = TelegramWriteQueue()
        ops = WriteOps(client, None, queue, None)
        self.addAsyncCleanup(ops.close)
        self.addAsyncCleanup(queue.stop)

        async def enqueue(topic, bound, *, selective=False, valid=True):
            await ops.mark_automatic_as_read(
                chat_id,
                topic,
                bound,
                AsyncMock(return_value=valid),
                AsyncMock(),
                selective=selective,
                chat_name="Forum",
                topic_name="Topic",
            )

        await enqueue(7, 10)
        await enqueue(7, 11)
        await enqueue(8, 12)
        await enqueue(7, 13, selective=True)
        await enqueue(7, 14)
        await ops.queue_message(chat_id, "Reply", topic_id=7)
        await enqueue(7, 15)
        await enqueue(7, 16, valid=False)
        await queue.start()
        async with asyncio.timeout(2):
            await queue.join()
        client.assert_awaited_once()
        self.assertEqual(writes, [(7, 10), (7, 11), (8, 12), (7, 14), "sent", (7, 15)])

    async def test_full_queue_keeps_manual_reserve_and_unscoped_barriers(self):
        queue = TelegramWriteQueue(max_pending=3, manual_reserve=1)
        self.addAsyncCleanup(queue.stop)
        order = []

        async def append(value):
            order.append(value)

        await queue.enqueue(lambda: append("read"), automatic=True, chat_id=1)
        await queue.enqueue(lambda: append("sticker"))
        with self.assertRaises(WriteQueueFull):
            await queue.enqueue(lambda: append("overflow"), automatic=True, chat_id=2)
        await queue.enqueue(lambda: append("send"), chat_id=3)
        with self.assertRaises(WriteQueueFull):
            await queue.enqueue(lambda: append("overflow"), chat_id=4)
        await queue.start()
        async with asyncio.timeout(2):
            await queue.join()
        self.assertEqual(order, ["read", "sticker", "send"])
        self.assertEqual(queue.queue_size(), 0)

    async def test_reads_and_writes_reject_a_cached_peer_with_the_same_bare_id(self):
        adapter = TelethonAdapter(None, 1, "fixture")
        self.addAsyncCleanup(adapter.disconnect)
        client = adapter.client
        client._mb_entity_cache.extend([types.User(42, access_hash=1)], [])
        chat_id = utils.get_peer_id(types.PeerChannel(42))
        client.send_message = AsyncMock()
        client.send_once = AsyncMock()
        client._sender.send = Mock(side_effect=AssertionError("Unexpected RPC"))
        client.get_messages = AsyncMock(
            return_value=[
                types.Message(
                    7, types.PeerUser(42), message="Private", date=datetime.now(UTC)
                )
            ]
        )
        with self.assertRaises(TelegramUnavailable):
            await adapter.get_messages(chat_id)
        with self.assertRaises(TelegramUnavailable):
            await adapter.get_message_context(chat_id, 7)
        with self.assertRaises(TelegramUnavailable):
            await adapter.get_stream_document(chat_id, 7)
        client.get_messages.assert_not_awaited()
        await adapter._write_queue.start()
        async with asyncio.timeout(2):
            message = await adapter.queue_message(chat_id, "Stay in the group")
            await adapter.send_reaction(chat_id, 7, "👍")
            await adapter.mark_as_read(chat_id, max_id=7)
            await adapter._write_queue.join()
        self.assertIsNotNone(message.completion.result().error)
        client.send_message.assert_not_awaited()
        client.send_once.assert_not_awaited()
        client._sender.send.assert_not_called()
        group = await adapter.queue_message(-42, "Basic group")
        self.assertIsNone((await group.completion).error)
        client.send_message.assert_awaited_once_with(
            types.InputPeerChat(42), "Basic group", reply_to=None, parse_mode=None
        )

    async def test_service_updates_reach_the_action_handler_once(self):
        adapter = TelethonAdapter(None, 1, "fixture")
        self.addAsyncCleanup(adapter.disconnect)
        client = adapter.client
        client._mb_entity_cache.set_self_user(1, False, 1)
        adapter.event_sink = AsyncMock()
        adapter.register_handlers(client)
        now = datetime.now(UTC)
        peer = types.PeerChannel(42)
        chat_id = utils.get_peer_id(peer)
        forum = types.Channel(
            42, "Forum", types.ChatPhotoEmpty(), now, megagroup=True, forum=True
        )
        for i, action in enumerate(
            (
                types.MessageActionTopicCreate("News", 0),
                types.MessageActionTopicEdit(title="Announcements"),
                types.MessageActionChatJoinedByRequest(),
                types.MessageActionChatAddUser([2]),
            ),
            start=7,
        ):
            message = types.MessageService(
                i,
                peer,
                date=now,
                from_id=types.PeerUser(2),
                action=action,
                reply_to=types.MessageReplyHeader(forum_topic=True, reply_to_msg_id=7)
                if i == 8
                else None,
            )
            update = types.UpdateNewChannelMessage(message, pts=i, pts_count=1)
            update._entities = {chat_id: forum, 2: types.User(2, first_name="Sender")}
            await client._dispatch_update(update)
        events = [entry.args[0] for entry in adapter.event_sink.await_args_list]
        self.assertEqual(
            [(e.type, e.message_model.id, e.topic_id) for e in events],
            [("action", 7, 7), ("action", 8, 7), ("action", 9, 1), ("action", 10, 1)],
        )
        self.assertTrue(
            all(e.scope_known and e.message_model.is_service for e in events)
        )

    async def test_messages_use_topic_reply_and_channel_comment_targets(self):
        peer = types.InputPeerChannel(42, 1)
        chat_id = utils.get_peer_id(peer)
        client = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=peer),
            send_message=AsyncMock(),
        )
        queue = TelegramWriteQueue()
        ops = WriteOps(client, None, queue, None)
        await queue.start()
        try:
            pending = [
                await ops.queue_message(chat_id, "Topic message", topic_id=7),
                await ops.queue_message(chat_id, "Topic reply", topic_id=7, reply_to=9),
                await ops.queue_message(
                    chat_id, "Channel comment", reply_to=11, comment=True
                ),
            ]
            for result in await asyncio.gather(*(m.completion for m in pending)):
                self.assertIsNone(result.error)
                self.assertFalse(result.uncertain)
        finally:
            await queue.stop()
            await ops.close()

        self.assertEqual(
            client.send_message.await_args_list,
            [
                unittest.mock.call(peer, "Topic message", reply_to=7, parse_mode=None),
                unittest.mock.call(peer, "Topic reply", reply_to=9, parse_mode=None),
                unittest.mock.call(
                    peer, "Channel comment", comment_to=11, parse_mode=None
                ),
            ],
        )

    async def test_rejected_send_is_distinct_from_unknown_delivery(self):
        client = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=types.InputPeerChat(42)),
            send_message=AsyncMock(
                side_effect=[
                    errors.ChatWriteForbiddenError(None),
                    ConnectionError(),
                    errors.SlowModeWaitError(None, capture=18),
                ]
            ),
        )
        queue = TelegramWriteQueue()
        ops = WriteOps(client, None, queue, None)
        await queue.start()
        try:
            rejected = await (await ops.queue_message(-42, "Rejected")).completion
            unknown = await (await ops.queue_message(-42, "Unknown")).completion
            limited = await (await ops.queue_message(-42, "Too soon")).completion
        finally:
            await queue.stop()
            await ops.close()

        self.assertFalse(rejected.uncertain)
        self.assertEqual(rejected.error, "Telegram could not send the message.")
        self.assertTrue(unknown.uncertain)
        self.assertEqual(limited.retry_after, 18)
        self.assertFalse(limited.uncertain)
        self.assertEqual(client.send_message.await_count, 3)

    async def test_definite_reaction_rejection_does_not_block_other_messages(self):
        client = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=types.InputPeerUser(42, 1)),
            get_messages=AsyncMock(return_value=[SimpleNamespace(reactions=None)]),
            send_once=AsyncMock(side_effect=errors.ReactionInvalidError(None)),
        )
        ops = WriteOps(client, None, None, None)
        self.assertIs(await ops._send_reaction(42, 1, "👍"), False)
        self.assertIsNone(ops._reaction_blocked(42, 1))
        client.send_once.side_effect = TimeoutError
        self.assertIsNone(await ops._send_reaction(42, 1, "👍"))
        self.assertIsNotNone(ops._reaction_blocked(42, 1))
        self.assertIsNone(ops._reaction_blocked(42, 2))

    async def test_retirement_resolves_inflight_and_queued_messages(self):
        started = asyncio.Event()

        async def send(*args, **kwargs):
            started.set()
            await asyncio.Future()

        adapter = TelethonAdapter(None, 1, "fixture")
        self.addAsyncCleanup(adapter.disconnect)
        with (
            patch.object(
                adapter.client, "get_input_entity", return_value=types.InputPeerChat(42)
            ),
            patch.object(adapter.client, "send_message", side_effect=send) as transport,
        ):
            await adapter._write_queue.start()
            async with asyncio.timeout(2):
                first = await adapter.queue_message(-42, "First")
                await started.wait()
                second = await adapter.queue_message(-42, "Second")
                adapter.retire()
                inflight, queued = await asyncio.gather(
                    first.completion, second.completion
                )
                self.assertTrue(inflight.uncertain)
                self.assertFalse(queued.uncertain)
                self.assertIsNotNone(queued.error)
            transport.assert_awaited_once()

    async def test_manual_read_server_retry_yields_to_another_chat(self):
        adapter = TelethonAdapter(None, 1, "fixture")
        self.addAsyncCleanup(adapter.disconnect)
        sender = adapter.client._sender
        sender._send_queue = _WriteAwarePacker(sender._state, sender._loggers)
        adapter.client.get_input_entity = AsyncMock(
            return_value=types.InputPeerChat(42)
        )
        order = []
        retried = asyncio.Event()

        def send(request, **kwargs):
            order.append(request.max_id)
            reply = asyncio.get_running_loop().create_future()
            if len(order) == 1:
                reply.set_exception(errors.ServerError(request, "INTERNAL"))
            else:
                reply.set_result(types.messages.AffectedMessages(1, 1))
                retried.set()
            return reply

        async def other_write():
            order.append("other")

        sender.send = send
        queue = adapter._write_queue
        await adapter.mark_as_read(-42, max_id=7)
        await queue.enqueue(other_write, chat_id=-43)
        await queue.start()
        async with asyncio.timeout(4):
            await retried.wait()
            await queue.join()
        self.assertEqual(order, [7, "other", 7])

    async def test_manual_read_retries_same_bound_without_blocking_other_work(self):
        first_write, finished, unrelated = (asyncio.Event() for _ in range(3))
        writes = []

        class Client:
            get_input_entity = AsyncMock(return_value=types.InputPeerUser(42, 1))

            async def __call__(self, request):
                self.lookups += 1
                return SimpleNamespace(
                    dialogs=[
                        SimpleNamespace(
                            peer=types.PeerUser(42),
                            read_inbox_max_id=0,
                            top_message=9 if self.lookups == 1 else 12,
                            unread_count=1,
                        )
                    ]
                )

            lookups = 0

            async def send_once(self, request):
                writes.append(request.max_id)
                if len(writes) == 1:
                    first_write.set()
                    raise errors.FloodWaitError(None, capture=1)
                if len(writes) == 2:
                    reply = asyncio.get_running_loop().create_future()
                    reply.cancel()
                    return await reply
                return True

        async def notify(event):
            if event.type == "read":
                finished.set()

        async def other_write():
            unrelated.set()

        client, queue = Client(), TelegramWriteQueue()
        ops = ReadOps(client, queue, notify)
        await queue.start()
        try:
            async with asyncio.timeout(5):
                await ops.mark_as_read(42)
                await first_write.wait()
                await queue.enqueue(other_write)
                await unrelated.wait()
                self.assertEqual(writes, [9])
                await finished.wait()
                self.assertEqual(writes, [9, 9, 9])
            self.assertEqual(client.lookups, 1)
        finally:
            await queue.stop()
            await ops.close()

    async def test_selective_read_rechecks_unread_state_before_retry(self):
        for error, still_eligible in (
            (errors.FloodWaitError(None, capture=1), True),
            (errors.FloodWaitError(None, capture=1), False),
            (ConnectionResetError(), True),
            (ConnectionResetError(), False),
            (asyncio.CancelledError(), True),
            (asyncio.CancelledError(), False),
        ):
            with self.subTest(
                error=type(error).__name__, still_eligible=still_eligible
            ):
                await self.check_selective_read_retry(error, still_eligible)

    async def test_topic_read_server_error_rechecks_rule_before_resending(self):
        adapter = TelethonAdapter(None, 1, "fixture")
        self.addAsyncCleanup(adapter.disconnect)
        sender = adapter.client._sender
        sender._send_queue = _WriteAwarePacker(sender._state, sender._loggers)
        peer = types.InputPeerChannel(42, 1)
        adapter.client.get_input_entity = AsyncMock(return_value=peer)
        attempts = []
        rechecked = asyncio.Event()

        def send(request, **kwargs):
            attempts.append(request)
            reply = asyncio.get_running_loop().create_future()
            if len(attempts) == 1:
                reply.set_exception(errors.ServerError(request, "INTERNAL"))
            else:
                reply.set_result(True)
            return reply

        async def validate():
            if attempts:
                rechecked.set()
                return False
            return True

        sender.send = send
        on_success = AsyncMock()
        await adapter._write_queue.start()
        async with asyncio.timeout(4):
            await adapter.mark_automatic_as_read(
                utils.get_peer_id(peer),
                7,
                9,
                validate,
                on_success,
                selective=False,
                chat_name="Forum",
                topic_name="Topic",
            )
            await adapter._write_queue.join()
            self.assertEqual(
                attempts, [functions.messages.ReadDiscussionRequest(peer, 7, 9)]
            )
            await rechecked.wait()
            await adapter._write_queue.join()
        self.assertEqual(len(attempts), 1)
        on_success.assert_not_awaited()

    async def test_automatic_flood_wait_also_blocks_manual_reads_of_the_same_kind(self):
        client = AsyncMock(return_value=True)
        client.get_input_entity.side_effect = [
            types.InputPeerUser(42, 1),
            types.InputPeerChat(42),
            types.InputPeerChannel(42, 1),
        ]
        client.send_once.side_effect = [errors.FloodWaitError(None, capture=60), True]
        ops = ReadOps(client, None, None)
        self.addAsyncCleanup(ops.close)
        with self.assertRaises(errors.FloodWaitError):
            await ops._send_mark_as_read(42, None, 7, origin="automatic")
        with self.assertRaises(errors.FloodWaitError):
            await ops._send_mark_as_read(-42, None, 8)
        client.assert_not_awaited()
        client.send_once.assert_awaited_once()
        channel = utils.get_peer_id(types.PeerChannel(42))
        self.assertTrue(await ops._send_mark_as_read(channel, None, 9))
        client.send_once.assert_awaited_with(
            functions.channels.ReadHistoryRequest(types.InputChannel(42, 1), 9)
        )
        self.assertEqual(client.send_once.await_count, 2)

    async def test_regex_reads_recheck_message_text_at_startup_and_on_arrival(self):
        peer = types.InputPeerUser(42, 1)

        class Client:
            get_input_entity = AsyncMock(return_value=peer)
            send_once = AsyncMock(return_value=types.messages.AffectedMessages(1, 1))

            async def __call__(self, request):
                return SimpleNamespace(
                    dialogs=[
                        SimpleNamespace(
                            peer=types.PeerUser(42),
                            read_inbox_max_id=8,
                            unread_count=1,
                            top_message=9,
                        )
                    ],
                    messages=[types.Message(9, types.PeerUser(42), message=self.text)],
                )

        client, queue = Client(), TelegramWriteQueue()
        ops = WriteOps(client, None, queue, None)
        message = Message(
            9,
            "<b>Sale</b> today",
            datetime.now(UTC),
            "Shop",
            False,
            raw_text="Sale today",
        )
        chat = Chat(42, "Shop", 1, ChatType.USER, unread_message=message)
        adapter = SimpleNamespace(
            is_connected=lambda: True,
            get_all_unread_chats=AsyncMock(return_value=[chat]),
            mark_automatic_as_read=ops.mark_automatic_as_read,
        )
        user = User(1, autoread_regex="^Sale")
        rules = SimpleNamespace(
            user_id=1,
            get_snapshot=AsyncMock(return_value=(user, {})),
            get_all=AsyncMock(return_value=[]),
        )
        users = SimpleNamespace(get_user=AsyncMock(return_value=user))
        service = RuleService(rules, AsyncMock(), adapter, users)
        await queue.start()
        try:
            client.text = "Meeting today"
            async with asyncio.timeout(2):
                await service.run_startup_scan(adapter)
                await queue.join()
                client.send_once.assert_not_awaited()
                for text in ("Meeting today", "Sale today"):
                    client.text = text
                    await service.handle_new_message_event(
                        SystemEvent(
                            "message",
                            message.text,
                            chat.name,
                            chat_id=42,
                            message_model=message,
                        )
                    )
                    await queue.join()
                    self.assertEqual(
                        client.send_once.await_count,
                        int(text == "Sale today"),
                    )
        finally:
            await queue.stop()
            await ops.close()

    async def test_false_automatic_read_ack_checks_the_server_read_bound(self):
        peer = types.InputPeerChannel(42, 1)
        chat_id = utils.get_peer_id(peer)

        for read_max in (8, 9):
            with self.subTest(read_max=read_max):
                requests, events = [], []
                received = asyncio.Event()

                class Client:
                    get_input_entity = AsyncMock(return_value=peer)
                    send_once = AsyncMock(return_value=False)

                    async def __call__(self, request):
                        requests.append(request)
                        return SimpleNamespace(
                            dialogs=[
                                SimpleNamespace(
                                    peer=types.PeerChannel(42),
                                    read_inbox_max_id=read_max,
                                    unread_count=10 - read_max,
                                    top_message=10,
                                )
                            ]
                        )

                async def receive(event):
                    events.append(event)
                    received.set()

                confirmed = asyncio.Event()
                on_success = AsyncMock(side_effect=confirmed.set)
                client, queue = Client(), TelegramWriteQueue()
                if read_max < 9:
                    client.send_once.side_effect = [False, True]
                ops = ReadOps(client, queue, receive)
                await queue.start()
                try:
                    async with asyncio.timeout(3):
                        await ops.mark_automatic_as_read(
                            chat_id,
                            None,
                            9,
                            AsyncMock(return_value=True),
                            on_success,
                            selective=False,
                            chat_name="Fixture",
                            topic_name=None,
                        )
                        await received.wait()
                        await queue.join()
                        self.assertEqual(len(requests), 1)
                        self.assertIsInstance(
                            requests[0], functions.messages.GetPeerDialogsRequest
                        )
                        self.assertEqual(requests[0].peers[0].peer, peer)
                        read = functions.channels.ReadHistoryRequest(
                            types.InputChannel(42, 1), 9
                        )
                        if read_max == 9:
                            client.send_once.assert_awaited_once_with(read)
                            self.assertEqual(
                                [
                                    (e.type, e.read_origin, e.read_through)
                                    for e in events
                                ],
                                [("read", "remote", 9)],
                            )
                            on_success.assert_not_awaited()
                        else:
                            await confirmed.wait()
                            self.assertEqual(
                                client.send_once.await_args_list,
                                [call(read)] * 2,
                            )
                            self.assertEqual(
                                [e.read_origin for e in events], ["automatic"]
                            )
                            on_success.assert_awaited_once()
                finally:
                    await queue.stop()
                    await ops.close()

    async def check_selective_read_retry(self, error, still_eligible):
        limited, rechecked, unrelated, completed = (asyncio.Event() for _ in range(4))
        peer = types.PeerUser(42)

        class Client:
            get_input_entity = AsyncMock(return_value=types.InputPeerUser(42, 1))
            send_once = AsyncMock(return_value=True)

            async def __call__(self, request):
                if not limited.is_set():
                    limited.set()
                    raise error
                rechecked.set()
                return SimpleNamespace(
                    dialogs=[
                        SimpleNamespace(
                            peer=peer,
                            read_inbox_max_id=0,
                            top_message=9 if still_eligible else 10,
                            unread_count=1 if still_eligible else 2,
                        )
                    ]
                )

        async def on_success():
            completed.set()

        async def other_write():
            unrelated.set()

        client, queue = Client(), TelegramWriteQueue()
        ops = ReadOps(client, queue, None)
        try:
            await queue.start()
            async with asyncio.timeout(3):
                await ops.mark_automatic_as_read(
                    42,
                    None,
                    9,
                    AsyncMock(return_value=True),
                    on_success,
                    selective=True,
                    chat_name="Fixture",
                    topic_name=None,
                )
                await limited.wait()
                await queue.enqueue(other_write)
                await unrelated.wait()
                self.assertFalse(rechecked.is_set())
                await rechecked.wait()
                await queue.join()
                if still_eligible:
                    await completed.wait()
                    client.send_once.assert_awaited_once_with(
                        functions.messages.ReadHistoryRequest(
                            types.InputPeerUser(42, 1), 9
                        )
                    )
                else:
                    client.send_once.assert_not_awaited()
                    self.assertFalse(completed.is_set())
        finally:
            await queue.stop()
            await ops.close()

    async def test_inaccessible_peer_does_not_abort_the_rest_of_the_batch(self):
        class Client:
            private_lookups = 0

            async def get_input_entity(self, peer):
                return types.InputPeerUser(peer.user_id, 1)

            async def __call__(self, request):
                peers = [entry.peer.user_id for entry in request.peers]
                if 1 in peers:
                    self.private_lookups += 1
                    raise errors.ChannelPrivateError(request)
                return SimpleNamespace(
                    chats=[],
                    users=[types.User(2, first_name="Valid")],
                    dialogs=[
                        SimpleNamespace(
                            peer=types.PeerUser(2),
                            unread_count=1,
                            top_message=5,
                            read_inbox_max_id=0,
                        )
                    ],
                )

        client = Client()
        ops = ChatQueryOps(client, None, None)
        with (
            patch("src.adapters.telegram.chat_query_ops.time") as clock,
            patch("src.adapters.telegram.chat_query_ops.logger") as logger,
        ):
            for now, expected_attempts in ((0, 2), (299, 2), (300, 4), (600, 4)):
                clock.monotonic.return_value = now
                self.assertEqual(
                    [chat.id for chat in await ops.get_all_unread_chats([1, 2])], [2]
                )
                self.assertEqual(client.private_lookups, expected_attempts)
            logger.warning.assert_called_once_with(
                "reconcile_chat_unavailable",
                chat_id=1,
                category="ChannelPrivateError",
                retry_after_seconds=300,
            )

    async def test_partial_reactions_use_authoritative_selection(self):
        emoji = types.ReactionEmoji("👍")
        full = types.MessageReactions([types.ReactionCount(emoji, 2, chosen_order=0)])
        partial = types.MessageReactions([types.ReactionCount(emoji, 2)], min=True)
        peer = types.InputPeerUser(42, 1)
        client = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=peer),
            get_messages=AsyncMock(return_value=[SimpleNamespace(reactions=full)]),
        )
        handlers = EventHandlers(client, MessageParser(client, None), None, AsyncMock())
        receive = AsyncMock()
        handlers.event_sink = receive
        update = types.UpdateMessageReactions(types.PeerUser(42), 7, partial)
        update._entities = {42: types.User(42, first_name="Fixture")}
        await handlers._handle_other_updates(update)
        client.get_messages.assert_awaited_once_with(peer, ids=[7])
        self.assertTrue(receive.await_args.args[0].message_model.reactions[0].is_chosen)
