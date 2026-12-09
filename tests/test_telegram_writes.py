import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, call, patch

from telethon import errors, functions, types, utils

from src.adapters.telegram import TelethonAdapter
from src.adapters.telegram.chat_query_ops import ChatQueryOps
from src.adapters.telegram.event_handlers import EventHandlers
from src.adapters.telegram.message_parser import MessageParser
from src.adapters.telegram.read_ops import ReadOps
from src.adapters.telegram.write_ops import WriteOps
from src.infrastructure.telegram_queue import TelegramWriteQueue


class TelegramWrites(unittest.IsolatedAsyncioTestCase):
    async def test_messages_use_topic_reply_and_channel_comment_targets(self):
        peer = types.InputPeerChannel(42, 1)
        client = SimpleNamespace(
            get_input_entity=AsyncMock(return_value=peer),
            send_message=AsyncMock(),
        )
        queue = TelegramWriteQueue()
        ops = WriteOps(client, None, queue, None)
        await queue.start()
        try:
            pending = [
                await ops.queue_message(42, "Topic message", topic_id=7),
                await ops.queue_message(42, "Topic reply", topic_id=7, reply_to=9),
                await ops.queue_message(
                    42, "Channel comment", reply_to=11, comment=True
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
            rejected = await (await ops.queue_message(42, "Rejected")).completion
            unknown = await (await ops.queue_message(42, "Unknown")).completion
            limited = await (await ops.queue_message(42, "Too soon")).completion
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
                first = await adapter.queue_message(42, "First")
                await started.wait()
                second = await adapter.queue_message(42, "Second")
                adapter.retire()
                inflight, queued = await asyncio.gather(
                    first.completion, second.completion
                )
                self.assertTrue(inflight.uncertain)
                self.assertFalse(queued.uncertain)
                self.assertIsNotNone(queued.error)
            transport.assert_awaited_once()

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

            async def send_read_acknowledge(self, peer, *, max_id):
                writes.append(max_id)
                if len(writes) == 1:
                    first_write.set()
                    raise errors.FloodWaitError(None, capture=1)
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
            async with asyncio.timeout(3):
                await ops.mark_as_read(42)
                await first_write.wait()
                await queue.enqueue(other_write)
                await unrelated.wait()
                self.assertEqual(writes, [9])
                await finished.wait()
            self.assertEqual(writes, [9, 9])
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
        ):
            with self.subTest(
                error=type(error).__name__, still_eligible=still_eligible
            ):
                await self.check_selective_read_retry(error, still_eligible)

    async def test_false_automatic_read_ack_checks_the_server_read_bound(self):
        peer = types.InputPeerChannel(42, 1)
        chat_id = utils.get_peer_id(peer)

        for read_max in (8, 9):
            with self.subTest(read_max=read_max):
                requests, events = [], []
                received = asyncio.Event()

                class Client:
                    get_input_entity = AsyncMock(return_value=peer)
                    send_read_acknowledge = AsyncMock(return_value=False)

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
                    client.send_read_acknowledge.side_effect = [False, True]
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
                        await queue._queue.join()
                        self.assertEqual(len(requests), 1)
                        self.assertIsInstance(
                            requests[0], functions.messages.GetPeerDialogsRequest
                        )
                        self.assertEqual(requests[0].peers[0].peer, peer)
                        if read_max == 9:
                            client.send_read_acknowledge.assert_awaited_once_with(
                                peer, max_id=9
                            )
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
                                client.send_read_acknowledge.await_args_list,
                                [call(peer, max_id=9)] * 2,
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
            send_read_acknowledge = AsyncMock(return_value=True)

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
                await queue._queue.join()
                if still_eligible:
                    await completed.wait()
                    client.send_read_acknowledge.assert_awaited_once_with(
                        types.InputPeerUser(42, 1), max_id=9
                    )
                else:
                    client.send_read_acknowledge.assert_not_awaited()
                    self.assertFalse(completed.is_set())
        finally:
            await queue.stop()
            await ops.close()

    async def test_inaccessible_peer_does_not_abort_the_rest_of_the_batch(self):
        class Client:
            private_lookups = 0

            async def get_input_entity(self, peer):
                return types.InputPeerUser(peer, 1)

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
        client = SimpleNamespace(
            get_messages=AsyncMock(return_value=[SimpleNamespace(reactions=full)])
        )
        handlers = EventHandlers(client, MessageParser(client, None), None, AsyncMock())
        receive = AsyncMock()
        handlers.event_sink = receive
        update = types.UpdateMessageReactions(types.PeerUser(42), 7, partial)
        update._entities = {42: types.User(42, first_name="Fixture")}
        await handlers._handle_other_updates(update)
        client.get_messages.assert_awaited_once_with(42, ids=[7])
        self.assertTrue(receive.await_args.args[0].message_model.reactions[0].is_chosen)
