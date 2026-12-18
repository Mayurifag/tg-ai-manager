from quart import Quart, request, send_from_directory
import asyncio
import mimetypes
from typing import TYPE_CHECKING

from src.application.chat_snapshots import ChatSnapshots
from src.brief.store import BriefStore
from src.users.sqlite_repo import SqliteUserRepository
from src.web.account_runtime import AccountRuntime
from src.requests import ValidatedJSONProvider, ValidatedRequest

if TYPE_CHECKING:
    from src.web.routes.accounts import CombinedSnapshot


class TypedQuart(Quart):
    json_provider_class = ValidatedJSONProvider
    request_class = ValidatedRequest
    asset_versions: dict[str, str]

    async def send_static_file(self, filename: str):
        version = self.asset_versions.get(filename)
        if version is None or self.static_folder is None:
            return await super().send_static_file(filename)
        compressed = request.accept_encodings.best_match(["gzip", "identity"]) == "gzip"
        immutable = request.args.get("t") == version
        response = await send_from_directory(
            self.static_folder,
            filename + ".gz" if compressed else filename,
            mimetype=mimetypes.guess_type(filename)[0],
            cache_timeout=31536000 if immutable else 0,
        )
        response.vary.add("Accept-Encoding")
        if immutable:
            response.cache_control.immutable = True
        if compressed:
            response.headers["Content-Encoding"] = "gzip"
        return response

    async def startup(self) -> None:
        owner = asyncio.current_task()
        owns_startup = False
        try:
            if self._shutdown_started:
                self.shutdown_event.set()
                raise RuntimeError("Application is shutting down")
            if self._startup_owner is not None or self._startup_complete:
                raise RuntimeError(
                    "Application startup already in progress or complete"
                )
            self._startup_owner = owner
            owns_startup = True
            await super().startup()
        except Exception:
            # Quart forwards lifespan failure text to the server, whose process
            # traceback can otherwise include chained provider exceptions.
            raise RuntimeError("Application startup failed") from None
        finally:
            if owns_startup and self._startup_owner is owner:
                self._startup_owner = None

    async def shutdown(self) -> None:
        inflight = self._shutdown_inflight
        if inflight is not None:
            # A concurrent caller joins the existing pass without cancelling
            # its owner, even if this waiter is itself cancelled repeatedly.
            cancelled = False
            while not inflight.done():
                try:
                    await asyncio.shield(inflight)
                except asyncio.CancelledError:
                    cancelled = True
            outcome = inflight.result()
            if cancelled or outcome == "cancelled":
                raise asyncio.CancelledError
            if outcome != "complete":
                raise RuntimeError("Application shutdown failed") from None
            return

        inflight = asyncio.get_running_loop().create_future()
        self._shutdown_inflight = inflight
        outcome = "failed"
        try:
            self._shutdown_started = True
            self.shutdown_event.set()
            owner = self._startup_owner
            if (
                owner is not None
                and owner is not asyncio.current_task()
                and not owner.done()
                and not owner.cancelling()
                and not self._startup_unwinding
            ):
                owner.cancel()
            try:
                await super().shutdown()
            except Exception:
                raise RuntimeError("Application shutdown failed") from None
            outcome = "complete"
        except asyncio.CancelledError:
            outcome = "cancelled"
            raise
        finally:
            inflight.set_result(outcome)
            self._shutdown_inflight = None

    accounts: dict[int, AccountRuntime]
    combined_snapshots: ChatSnapshots[CombinedSnapshot]
    saved_account_labels: dict[int, str | None]
    pending_account_id: int | None
    user_repo: SqliteUserRepository
    brief_store: BriefStore
    login_lock: asyncio.Lock
    _lifecycle_lock: asyncio.Lock
    _startup_owner: asyncio.Task[None] | None
    _startup_complete: bool
    _startup_unwinding: bool
    _shutdown_started: bool
    _shutdown_inflight: asyncio.Future[str] | None
