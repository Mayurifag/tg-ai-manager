import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from src.infrastructure.logging import get_logger
from src.infrastructure.tasks import raise_if_cancelled

logger = get_logger(__name__)

MAX_PENDING_WRITES = 256
MANUAL_WRITE_RESERVE = 32
MAX_MANUAL_OVERTAKES = 3


@dataclass(slots=True)
class _Write:
    run: Callable[[], Awaitable[None]]
    automatic: bool
    chat_id: int | None


class WriteQueueFull(RuntimeError):
    """The operation was not accepted; callers may retry later."""


class TelegramWriteQueue:
    """Serial write queue for Telegram API operations.

    Enqueued coroutines are executed one at a time by a single worker.
    A write must manage its own retries without holding the worker during delays.
    Dropping pending operations on shutdown is acceptable (in-memory only).
    """

    def __init__(
        self,
        max_pending: int = MAX_PENDING_WRITES,
        manual_reserve: int = MANUAL_WRITE_RESERVE,
    ) -> None:
        if max_pending <= 0 or not 0 <= manual_reserve < max_pending:
            raise ValueError("Invalid write queue capacity")
        self._pending: list[_Write] = []
        self._available = asyncio.Event()
        self._idle = asyncio.Event()
        self._idle.set()
        self._overtakes = 0
        self._max_pending = max_pending
        self._automatic_limit = max_pending - manual_reserve
        self._worker_task: asyncio.Task[None] | None = None
        self._running = False
        self._closed = False

    async def enqueue(
        self,
        coro_fn: Callable[[], Awaitable[None]],
        *,
        automatic: bool = False,
        chat_id: int | None = None,
    ) -> None:
        """Accept immediately or reject, reserving some capacity for manual work."""
        if self._closed:
            raise RuntimeError("Write queue is closed")
        if len(self._pending) >= (
            self._automatic_limit if automatic else self._max_pending
        ):
            logger.warning(
                "write_queue_full", automatic=automatic, pending=len(self._pending)
            )
            raise WriteQueueFull("Telegram write queue is full; try again later")
        self._pending.append(_Write(coro_fn, automatic, chat_id))
        self._idle.clear()
        self._available.set()

    def _next_index(self) -> int:
        if self._overtakes >= MAX_MANUAL_OVERTAKES:
            return 0
        earlier_chats = set()
        for index, write in enumerate(self._pending):
            if write.chat_id is None:
                return 0
            if not write.automatic:
                return 0 if write.chat_id in earlier_chats else index
            earlier_chats.add(write.chat_id)
        return 0

    async def join(self) -> None:
        await self._idle.wait()

    def queue_size(self) -> int:
        """Current number of pending operations."""
        return len(self._pending)

    async def start(self) -> None:
        """Start the background worker. Call after the Telegram client connects."""
        if self._closed:
            raise RuntimeError("Write queue is closed")
        if self.is_running():
            return
        self._running = True
        self._worker_task = asyncio.create_task(self._worker())
        logger.info("write_queue_started")

    def is_running(self) -> bool:
        return bool(
            self._running and self._worker_task and not self._worker_task.done()
        )

    def retire(self) -> None:
        """Stop accepting work and cancel the worker without awaiting cleanup."""
        if self._closed:
            return
        self._closed = True
        self._running = False
        if self._worker_task is not None:
            self._worker_task.cancel()

    async def stop(self) -> None:
        """Stop the background worker. Pending operations are dropped."""
        self.retire()
        if self._worker_task is not None:
            # gather distinguishes the worker's expected cancellation from
            # cancellation of the caller, which must abort account changes.
            (result,) = await asyncio.gather(self._worker_task, return_exceptions=True)
            if isinstance(result, BaseException) and not isinstance(
                result, asyncio.CancelledError
            ):
                raise result
            self._worker_task = None
        dropped = len(self._pending)
        self._pending.clear()
        self._available.clear()
        self._idle.set()
        logger.info("write_queue_stopped", dropped=dropped)

    async def _worker(self) -> None:
        while self._running:
            await self._available.wait()
            index = self._next_index()
            self._overtakes = self._overtakes + 1 if index else 0
            write = self._pending.pop(index)
            if not self._pending:
                self._available.clear()
            try:
                await write.run()
            except asyncio.CancelledError:
                raise_if_cancelled()
                logger.warning("write_queue_operation_cancelled")
            except Exception as e:
                logger.error("write_queue_operation_failed", category=type(e).__name__)
            finally:
                del write
                if not self._pending:
                    self._idle.set()
