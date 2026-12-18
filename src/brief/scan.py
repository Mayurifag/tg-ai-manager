import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from src.brief.drafts import text_payload
from src.brief.extraction import extract
from src.brief.store import BriefStore, ScanOutdated, Scope, scan_cooldown_remaining
from src.domain.errors import AccountChanged, TelegramUnavailable
from src.infrastructure.logging import get_logger
from src.infrastructure.tasks import BackgroundTasks

PAGE_SIZE = 24
CHUNK_CHARACTERS = 18_000
PAGE_INTERVAL = 3.0
logger = get_logger(__name__)


class BriefUnavailable(RuntimeError):
    def __init__(self, message: str, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class TelegramReadCoolingDown(BriefUnavailable):
    pass


class BriefScans:
    def __init__(self) -> None:
        self._active: tuple[Scope, asyncio.Task | None] | None = None
        self.revision = 0

    def active(self, scope: Scope | None = None) -> bool:
        return (
            self._active is not None
            and (scope is None or self._active[0] == scope)
            and (self._active[1] is None or not self._active[1].done())
        )

    def running_or_busy(self, scope: Scope) -> bool:
        if self.active() and not self.active(scope):
            raise BriefUnavailable(
                "A different chat brief is running. Try again when it finishes."
            )
        return self.active(scope)

    def reserve(self, scope: Scope) -> tuple[Scope, None]:
        reservation = (scope, None)
        self._active = reservation
        return reservation

    def is_reserved(self, reservation: tuple[Scope, None]) -> bool:
        return self._active is reservation

    def release(self, entry: tuple[Scope, asyncio.Task | None]) -> None:
        if self._active is entry:
            self._active = None

    def start(
        self,
        tasks: BackgroundTasks,
        reservation: tuple[Scope, None],
        run: Callable[[], Coroutine[Any, Any, None]],
        *,
        on_change: Callable[[], None],
    ) -> bool:
        if not self.is_reserved(reservation):
            return False
        task = tasks.create(run(), "private_brief_scan")
        entry = (reservation[0], task)
        self._active = entry
        self.revision += 1

        def done(_):
            self.release(entry)
            on_change()

        task.add_done_callback(done)
        on_change()
        return True

    def cancel(self, scope: Scope | None = None) -> None:
        if self._active is not None and self.active(scope):
            if (task := self._active[1]) is None:
                self._active = None
            else:
                task.cancel()


async def run_scan(
    store: BriefStore,
    scope: Scope,
    history,
    gemini_context,
    lock: asyncio.Lock,
    check: Callable[[], None],
    notify_cooldown: Callable[[], None],
) -> None:
    async def locked(operation, *args, **kwargs):
        async with lock:
            check()
            result = await operation(scope, *args, **kwargs)
            check()
            return result

    try:
        check()
        status = await store.scan(scope)
        check()
        if scan_cooldown_remaining(status):
            return
        cursor, through = status["cursor"], status["through_id"]
        if through is None:
            async with asyncio.timeout(20):
                through = max(cursor, await history.newest_id())
        await locked(store.begin_scan, cursor, through)

        preceding = []
        page = []
        needs_preceding = cursor > 0
        while True:
            check()
            async with asyncio.timeout(20):
                if not page:
                    page = await history.page(
                        after=cursor, through=through, limit=PAGE_SIZE
                    )
                count = size = 0
                messages = []
                for _, message in page:
                    length = len(message.text) if message else 0
                    if count and size + length > CHUNK_CHARACTERS:
                        break
                    count += 1
                    size += length
                    if message and message.text.strip():
                        messages.append(message)
                earlier = {}
                if messages:
                    if needs_preceding:
                        nearby = await history.recent(before=messages[0].id, limit=5)
                        preceding = [m for m in reversed(nearby) if m.text.strip()]
                        needs_preceding = False
                    earlier = {m.id: m for m in preceding}
                    new_ids = {message.id for message in messages}
                    reply_ids = sorted(
                        {
                            m.reply_to
                            for m in messages
                            if m.reply_to
                            and m.reply_to < m.id
                            and m.reply_to not in earlier
                            and m.reply_to not in new_ids
                        }
                    )
                    for id, message in (await history.exact(reply_ids)).items():
                        if message.text.strip():
                            earlier[id] = message
            check()
            facts = []
            prior = []
            if messages:
                new_messages = [text_payload(message) for message in messages]
                context = [text_payload(earlier[id], 900) for id in sorted(earlier)]
                new_text = " ".join(message["text"] for message in new_messages)
                chunk_text = " ".join(
                    m["text"] for group in (new_messages, context) for m in group
                )
                try:
                    async with gemini_context() as gemini:
                        prior = await locked(store.prior_facts, chunk_text, new_text)

                        async def check_retry():
                            await locked(store.check_prior_facts, prior)

                        facts = await extract(
                            gemini,
                            new_messages,
                            context,
                            prior,
                            check_retry=check_retry,
                        )
                        check()
                except TimeoutError:
                    raise BriefUnavailable(
                        "Gemini did not respond. Resume to retry."
                    ) from None
            end = page[count - 1][0] if count else through
            await locked(
                store.commit_chunk,
                cursor=cursor,
                through=through,
                end=end,
                count=count,
                facts=facts,
                prior=prior,
            )
            if end == through:
                return
            page = page[count:]
            preceding = [*preceding, *messages][-5:]
            cursor = end
            await asyncio.sleep(PAGE_INTERVAL)
    except AccountChanged, ScanOutdated, TelegramReadCoolingDown:
        return
    except Exception as error:
        retry_after = None
        if isinstance(error, TelegramUnavailable):
            message, retry_after = str(error), error.retry_after
        elif isinstance(error, BriefUnavailable):
            message = str(error)
        elif isinstance(error, TimeoutError):
            message = "Telegram did not respond. Resume to retry."
        else:
            message = "The brief stopped before the next checkpoint."
        logger.warning("private_brief_scan_failed", category=type(error).__name__)
        try:
            await locked(
                store.record_scan_issue,
                message,
                retry_after,
                on_commit=notify_cooldown if retry_after is not None else None,
            )
        except AccountChanged:
            return
