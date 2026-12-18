import asyncio
from contextlib import AsyncExitStack
from typing import Any, Awaitable, Callable, Optional

from telethon import utils
from telethon.errors import SessionPasswordNeededError
from telethon.sessions import StringSession
from telethon.tl.functions.account import GetPasswordRequest

from src.adapters.telegram.brief_history import BriefHistory
from src.adapters.telegram.chat_query_ops import ChatQueryOps
from src.adapters.telegram.event_handlers import EventHandlers
from src.adapters.telegram.forum_ops import ForumOps
from src.adapters.telegram.write_ops import WriteOps
from src.adapters.telegram.media import MediaManager
from src.adapters.telegram.message_parser import MessageParser
from src.adapters.telegram.query_errors import unavailable
from src.adapters.telegram.recovering_client import RecoveringTelegramClient
from src.adapters.telegram.stickers import StickerWorkspace
from src.adapters.telegram.sticker_video import load_video_document
from src.domain.errors import AccountChanged
from src.domain.models import MediaContent, SystemEvent
from src.infrastructure.logging import get_logger
from src.infrastructure.tasks import raise_if_cancelled, raise_if_task_stopped
from src.infrastructure.telegram_queue import TelegramWriteQueue

logger = get_logger(__name__)
# shortcut: after cancellation, give each remaining cooperative adapter close
# half a second; revisit if post-cancellation cleanup routinely requires longer.
ADAPTER_CANCEL_CLEANUP_TIMEOUT = 0.5


class TelethonAdapter(ChatQueryOps, ForumOps, WriteOps, EventHandlers):
    def __init__(
        self,
        session_string: Optional[str],
        api_id: int,
        api_hash: str,
        *,
        saved_account_id: int | None = None,
    ):
        self.session = StringSession(session_string or "")
        self._source_session_string = session_string
        self.client = RecoveringTelegramClient(
            self.session, api_id, api_hash, flood_sleep_threshold=0
        )

        self._self_id: Optional[int] = None
        self._saved_account_id = saved_account_id
        self.self_profile = None

        self._event_handler_registered = False
        self._retired = False
        self._is_connected_flag = False
        self._connect_lock = asyncio.Lock()

        # QR Login State
        self._qr_login: Any = None
        self._login_finalized = False
        self._login_attempt_id: Optional[str] = None
        self._expected_login_account_id: Optional[int] = None
        self._qr_task: Optional[asyncio.Task] = None
        self._qr_status = (
            "none"  # none, waiting, authorized, needs_password, expired, error
        )

        # Write queue
        self._write_queue = TelegramWriteQueue()

        # Build collaborators
        self._media = MediaManager(self.client)
        self.stickers = StickerWorkspace(self.client, self._media, self._write_queue)
        self._parser = MessageParser(self.client, self._media)

        def is_current():
            return not self._retired

        ChatQueryOps.__init__(
            self,
            client=self.client,
            parser=self._parser,
            media=self._media,
            is_current=is_current,
        )
        ForumOps.__init__(self, client=self.client, is_current=is_current)
        WriteOps.__init__(
            self,
            client=self.client,
            parser=self._parser,
            write_queue=self._write_queue,
            dispatch_fn=self._dispatch,
        )
        EventHandlers.__init__(
            self,
            client=self.client,
            parser=self._parser,
            media=self._media,
            get_topic_name_fn=self.get_topic_name,
            invalidate_topic_name_fn=self.invalidate_topic_name,
        )

    @property
    def account_token(self) -> str:
        return self.stickers.token

    @property
    def verified_account_id(self) -> int | None:
        return self._self_id

    async def open_brief_history(
        self,
        chat_id: int,
        check: Callable[[], None],
        check_cooldown: Callable[[], Awaitable[None]],
    ) -> BriefHistory | None:
        return await BriefHistory.open(self.client, chat_id, check, check_cooldown)

    @property
    def display_name(self) -> str:
        return utils.get_display_name(self.self_profile) if self.self_profile else ""

    @property
    def profile_avatar_id(self) -> int | None:
        photo = getattr(self.self_profile, "photo", None)
        return self._self_id if getattr(photo, "photo_id", None) else None

    def is_connected(self) -> bool:
        return (
            not self._retired
            and self._is_connected_flag
            and self.client.is_connected()
            and self._event_handler_registered
            and self._write_queue.is_running()
        )

    async def connect(self, *, is_current: Optional[Callable[[], bool]] = None):
        async with self._connect_lock:
            raise_if_task_stopped()
            if self._retired or (is_current is not None and not is_current()):
                return
            try:
                await self._connect(is_current=is_current)
            finally:
                # Disconnect may have been cancelled while waiting for this lock.
                await self._disconnect_retired_client()

    async def _disconnect_retired_client(self) -> None:
        if self._retired and self.client.is_connected():
            closing = self.client.disconnect()
            if closing is not None:
                await closing

    async def _connect(self, *, is_current: Optional[Callable[[], bool]] = None):
        def still_current() -> bool:
            raise_if_task_stopped()
            if self._retired or (is_current is not None and not is_current()):
                self._is_connected_flag = False
                return False
            return True

        if not still_current():
            return

        self._is_connected_flag = False
        if not self.client.is_connected():
            await self.client.connect()
        if not still_current():
            return
        await self._fetch_self_id(is_current=is_current)
        if not still_current():
            return
        await self._write_queue.start()
        if not still_current():
            return
        if self._event_handler_registered:
            await self._invalidate_after_gap()
            if not still_current():
                return
            await self.client.catch_up()
            if not still_current():
                return
        else:
            self._register_handlers()
        self._is_connected_flag = True

    async def _fetch_self_id(self, *, is_current: Optional[Callable[[], bool]] = None):
        """Cache the authenticated user ID for reaction parsing."""
        try:
            raise_if_task_stopped()
            if is_current is not None:
                self._ensure_login_current(is_current)
            me = await self.client.get_me()
            raise_if_task_stopped()
            if self._retired:
                return
            if is_current is not None:
                self._ensure_login_current(is_current)
            user_id = getattr(me, "id", None)
            if type(user_id) is not int or user_id <= 0:
                raise RuntimeError("Could not identify the Telegram account")
            if self._saved_account_id is not None and user_id != self._saved_account_id:
                raise AccountChanged()
            self._self_id = user_id
            self.self_profile = me
            self._parser.self_id = user_id
            logger.info("self_id_cached", user_id=self._self_id)
        except Exception as e:
            raise_if_task_stopped()
            logger.error("fetch_self_id_failed", category=type(e).__name__)
            raise

    def _register_handlers(self):
        if not self._event_handler_registered:
            self.register_handlers(self.client)
            self.client.on_reconnect = self._invalidate_after_gap
            self._event_handler_registered = True

    async def _invalidate_after_gap(self) -> None:
        self._media.invalidate_all_messages()
        await self._dispatch(SystemEvent("resync_required", "", ""))

    def retire(self) -> None:
        self._retired = True
        self.client.on_reconnect = None
        self.retire_writes()
        self.stickers.retire()
        # Quiesce writes and QR waits before any asynchronous teardown starts.
        self._write_queue.retire()
        if self._qr_task and not self._qr_task.cancelling():
            self._qr_task.cancel()

    async def disconnect(self):
        self.retire()
        # A reconnect may already be awaiting Telegram. Finish closing only
        # after that attempt exits so it cannot reopen the retired client.
        first_error = None
        cancellation_seen = False

        async def close_component(component, close):
            nonlocal first_error, cancellation_seen
            try:
                task = asyncio.current_task()
                if cancellation_seen or (task is not None and task.cancelling()):
                    async with asyncio.timeout(ADAPTER_CANCEL_CLEANUP_TIMEOUT):
                        await close()
                else:
                    await close()
            except asyncio.CancelledError:
                cancellation_seen = True
                raise
            except Exception as error:
                logger.error(
                    "adapter_cleanup_failed",
                    component=component,
                    category=type(error).__name__,
                )
                if first_error is None:
                    first_error = error

        try:
            async with self._connect_lock:
                async with AsyncExitStack() as cleanup:
                    for component, close in (
                        ("telegram", self._disconnect_retired_client),
                        ("media", self._media.close),
                        ("write_queue", self._write_queue.stop),
                        ("stickers", self.stickers.close),
                        ("write_operations", self.close),
                    ):
                        cleanup.push_async_callback(close_component, component, close)
                    if self._qr_task:
                        # Retirement already cancelled the QR task. Shield the
                        # join so caller cancellation can continue cleanup even
                        # if the waiter takes time to acknowledge cancellation.
                        await asyncio.shield(
                            asyncio.gather(self._qr_task, return_exceptions=True)
                        )
                        self._qr_task = None
        finally:
            self._is_connected_flag = False
        # A component can swallow the caller's cancellation. Finish attempting
        # the remaining closes, but never report a cancelled disconnect as a
        # success to an account-reset or replacement caller.
        task = asyncio.current_task()
        if task is not None and task.cancelling():
            raise asyncio.CancelledError
        if first_error is not None:
            raise first_error

    # --- Auth Methods ---

    async def get_password_hint(self) -> str:
        try:
            pwd_info = await self.client(GetPasswordRequest())
            return pwd_info.hint if pwd_info and pwd_info.hint else "No hint provided"
        except Exception as e:
            logger.error("get_password_hint_failed", category=type(e).__name__)
            return ""

    def _ensure_login_current(
        self, is_current: Optional[Callable[[], bool]] = None
    ) -> None:
        raise_if_task_stopped()
        if self._retired:
            raise RuntimeError("Telegram adapter is retired")
        if is_current is not None and not is_current():
            raise RuntimeError("Telegram login is no longer active")

    async def sign_in_with_password(
        self, password: str, *, is_current: Optional[Callable[[], bool]] = None
    ):
        async with self._connect_lock:
            self._ensure_login_current(is_current)

            try:
                logger.info("2fa_attempt")
                await self.client.sign_in(password=password)
                self._ensure_login_current(is_current)
                await self._fetch_self_id(is_current=is_current)
                self._ensure_login_current(is_current)
                self._qr_status = "authorized"
                logger.info("2fa_success")
            except Exception as e:
                logger.error("2fa_failed", category=type(e).__name__)
                raise
            finally:
                try:
                    await self._disconnect_retired_client()
                finally:
                    raise_if_task_stopped()

    # --- QR Code Logic ---

    async def start_qr_login(
        self, *, is_current: Optional[Callable[[], bool]] = None
    ) -> str:
        async with self._connect_lock:
            self._ensure_login_current(is_current)

            try:
                if not self.client.is_connected():
                    await self.client.connect()
                self._ensure_login_current(is_current)

                authorized = await self.client.is_user_authorized()
                self._ensure_login_current(is_current)
                if authorized:
                    await self._fetch_self_id(is_current=is_current)
                    self._ensure_login_current(is_current)
                    self._qr_status = "authorized"
                    return "authorized"

                if self._qr_task:
                    self._qr_task.cancel()

                qr_login = await self.client.qr_login()
                self._ensure_login_current(is_current)
                self._qr_login = qr_login
                self._qr_status = "waiting"
                self._qr_task = asyncio.create_task(self._qr_wait_loop())
                return self._qr_login.url
            finally:
                # Disconnect may have timed out while waiting for this lock.
                try:
                    if self._retired:
                        self._qr_login = None
                        await self._disconnect_retired_client()
                finally:
                    raise_if_task_stopped()

    async def _qr_wait_loop(self):
        raise_if_cancelled()
        if not self._qr_login:
            logger.error("qr_login_object_missing")
            self._qr_status = "error"
            return

        try:
            logger.info("qr_wait_loop_started")
            await self._qr_login.wait()
            raise_if_cancelled()
            if self._retired:
                return
            await self._fetch_self_id()
            raise_if_cancelled()
            if self._retired:
                return
            self._qr_status = "authorized"
            logger.info("qr_login_success")
        except SessionPasswordNeededError:
            raise_if_cancelled()
            if self._retired:
                return
            self._qr_status = "needs_password"
            logger.info("qr_login_needs_password")
        except asyncio.TimeoutError:
            raise_if_cancelled()
            if self._retired:
                return
            self._qr_status = "expired"
            logger.info("qr_login_expired")
        except Exception as e:
            raise_if_cancelled()
            if self._retired:
                return
            self._qr_status = "error"
            logger.error("qr_login_error", category=type(e).__name__)

    def get_qr_status(self) -> str:
        return self._qr_status

    async def activate_login(self, session_string: str) -> None:
        """Enable account operations only after the login identity is persisted."""
        if self._retired:
            raise AccountChanged()
        self._source_session_string = session_string
        self._saved_account_id = self._self_id
        await self._write_queue.start()
        self._register_handlers()
        self._is_connected_flag = True

    def get_session_string(self) -> str:
        return self.session.save()

    async def can_selectively_read(
        self,
        chat_id: int,
        topic_id: Optional[int],
        message_id: int,
        *,
        classified_text: str | None = None,
    ) -> bool:
        try:
            return await self._read_ops.can_selectively_read(
                chat_id,
                topic_id,
                message_id,
                is_current=lambda: not self._retired,
                classified_text=classified_text,
            )
        except AccountChanged:
            raise
        except Exception as error:
            raise_if_task_stopped()
            if self._retired:
                raise AccountChanged() from error
            raise unavailable(error) from error

    async def download_media(
        self, chat_id: int, message_id: int, size_type: str = "preview"
    ) -> Optional[MediaContent]:
        return await self._media.download_media(chat_id, message_id, size_type)

    async def get_chat_avatar(self, chat_id: int) -> Optional[bytes]:
        return await self._media.get_chat_avatar(chat_id)

    async def get_custom_emoji_media(self, doc_id: int) -> Optional[MediaContent]:
        return await self._media.get_custom_emoji_media(doc_id)

    async def get_stream_document(self, chat_id: int, message_id: int) -> Any:
        return await self._media.get_document(chat_id, message_id)

    async def get_sticker_source(self, chat_id: int, msg_id: int, document_id: int):
        return await load_video_document(self._media, chat_id, msg_id, document_id)

    def stream_document(
        self, chat_id: int, message_id: int, document: Any, start: int, length: int
    ):
        return self._media.open_document_stream(
            chat_id, message_id, document, start, length
        )
