import asyncio
import json
import os
import sys
from pathlib import Path
from contextlib import AsyncExitStack

# Alembic Imports
from alembic import command
from alembic.config import Config as AlembicConfig
from jinja2 import pass_context, select_autoescape
from src.web.types import TypedQuart

from src.adapters.telegram import TelethonAdapter
from src.brief.scan import BriefScans
from src.brief.store import BriefStore
from src.config import get_settings
from src.container import account_prefix, get_account
from src.infrastructure.html import html_to_text
from src.infrastructure.json_data import json_serializer
from src.infrastructure.logging import (
    configure_logging,
    configure_web_logger,
    get_logger,
)
from src.infrastructure.security import SecretStorageError
from src.domain.errors import AccountChanged, LogUnavailable
from src.infrastructure.tasks import (
    raise_if_task_stopped,
    run_with_task_deadline,
)
from src.users.sqlite_repo import SqliteUserRepository
from src.web.account_runtime import (
    AccountRuntime,
    cleanup_resource as _cleanup_resource,
    configure_account,
    start_account_jobs,
)
from src.web.routes import register_routes
from src.web.routes.accounts import account_options
from src.web.events import EventBroadcaster
from src.web.private_media import image_scope

logger = get_logger(__name__)
TEMPLATE_EVENT_HISTORY_TIMEOUT = 2.0


def run_migrations(root_path: str):
    """Executes Alembic migrations programmatically."""
    try:
        logger.info("running_migrations")
        alembic_ini_path = os.path.join(root_path, "alembic.ini")
        alembic_cfg = AlembicConfig(alembic_ini_path)
        # The application already owns logging; Alembic must not disable its
        # loggers or replace the server's existing handlers.
        alembic_cfg.attributes["configure_logging"] = False

        script_location = os.path.join(root_path, "migrations")
        alembic_cfg.set_main_option("script_location", script_location)

        command.upgrade(alembic_cfg, "head")
        logger.info("migrations_completed")
    except Exception as e:
        logger.error("migrations_failed", category=type(e).__name__)
        sys.exit(1)


async def _build_tg_adapter(settings, user_repo):
    """Create a TelethonAdapter, loading the session string from the DB if present."""
    try:
        user = await run_with_task_deadline(
            lambda: user_repo.get_user(1), None, name="startup_saved_session"
        )
    except SecretStorageError:
        # Do not silently start as a new account when persisted credentials are unreadable.
        raise
    except Exception as e:
        # A database failure is not evidence that no saved account exists.
        logger.error("session_load_failed", category=type(e).__name__)
        raise

    return (
        TelethonAdapter(
            session_string=user.session_string if user else None,
            api_id=settings.TG_API_ID,
            api_hash=settings.TG_API_HASH,
            saved_account_id=user.telegram_id if user else None,
        ),
        user,
    )


def create_app() -> TypedQuart:
    # Configure structured logging
    configure_logging()

    # Set the project root explicitly
    root_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../"))

    app = TypedQuart(__name__, root_path=root_path, template_folder="src/templates")
    manifest = Path(root_path, "static-assets.sha256")
    app.asset_versions = {}
    if manifest.is_file():
        for line in manifest.read_text().splitlines():
            digest, path = line.split(maxsplit=1)
            app.asset_versions[path.removeprefix("static/")] = digest
    configure_web_logger(app.logger)
    app.account_id = 1
    app.accounts = {}
    app.saved_account_labels = {}
    app.pending_account_id = None
    app.login_lock = asyncio.Lock()
    app._account_transition_revision = 0
    app._account_transition_depth = 0
    app._lifecycle_lock = asyncio.Lock()
    app._startup_owner = None
    app._startup_complete = False
    app._startup_unwinding = False
    app._shutdown_started = False
    app._shutdown_inflight = None
    app.events = EventBroadcaster()
    app.brief_scans = BriefScans()
    app.brief_ai_lock = asyncio.Lock()
    app.brief_ai_retry = {}
    app.shutdown_event = asyncio.Event()
    # Quart's default recognizes .html, but not the project's .html.j2 files.
    app.jinja_env.autoescape = select_autoescape(
        enabled_extensions=("html", "htm", "xml", "xhtml", "svg", "html.j2")
    )

    @app.template_filter("asset_version")
    @pass_context
    def asset_version(_context, path: str) -> int | str:
        if version := app.asset_versions.get(path.removeprefix("static/")):
            return version
        try:
            return int(os.path.getmtime(os.path.join(app.root_path, path)))
        except OSError:
            return 0

    app.jinja_env.filters["plain_text"] = html_to_text

    @app.template_filter("to_json")
    def to_json_filter(obj):
        return json.dumps(obj, default=json_serializer, indent=2)

    # Register routes
    register_routes(app)

    async def start_resources():
        logger.info("application_startup")

        def ensure_startup_active() -> None:
            raise_if_task_stopped()
            if app._shutdown_started or app.shutdown_event.is_set():
                raise RuntimeError("Application is shutting down")

        ensure_startup_active()
        # 1. Run Database Migrations
        run_migrations(root_path)

        settings = get_settings()
        tg_adapter = None
        async with AsyncExitStack() as cleanup:
            try:
                user_repo = SqliteUserRepository(db_path=settings.DB_PATH)
                app.user_repo = user_repo
                app.brief_store = BriefStore(db_path=settings.DB_PATH)
                tg_adapter, saved_user = await _build_tg_adapter(settings, user_repo)
                cleanup.push_async_callback(
                    _cleanup_resource, "telegram", tg_adapter.disconnect
                )
                ensure_startup_active()
                configure_account(app, app, tg_adapter)
                cleanup.push_async_callback(
                    _cleanup_resource, "action_repo", app.action_repo.close
                )
                cleanup.push_async_callback(
                    _cleanup_resource, "event_repo", app.event_repo.close
                )
                cleanup.push_async_callback(
                    _cleanup_resource,
                    "ai_clients",
                    app.rule_service.retire_account,
                    timeout=4,
                )
                cleanup.push_async_callback(
                    _cleanup_resource,
                    "background_tasks",
                    app.managed_tasks.shutdown,
                    timeout=4,
                )

                app.saved_account_labels = dict(await user_repo.list_accounts())
                for account_id in app.saved_account_labels:
                    if account_id == app.account_id:
                        continue
                    user = await user_repo.get_user(account_id)
                    account = AccountRuntime(app, account_id, user)
                    app.accounts[account_id] = account
                    cleanup.push_async_callback(account.close)

                async def connect_accounts():
                    async with asyncio.TaskGroup() as group:
                        if saved_user and saved_user.session_string:
                            group.create_task(app.chat_interactor.initialize())
                        for account in app.accounts.values():
                            group.create_task(account.chat_interactor.initialize())

                await run_with_task_deadline(
                    connect_accounts,
                    None,
                    name="startup_telegram_connect",
                )
                ensure_startup_active()
                if (
                    saved_user
                    and saved_user.telegram_id is None
                    and tg_adapter.is_connected()
                ):
                    await user_repo.update_fields(
                        saved_user.id,
                        {"telegram_id": tg_adapter._self_id},
                        expected_session=saved_user.session_string,
                    )

                ensure_startup_active()
                if saved_user and saved_user.session_string:
                    start_account_jobs(app)
                for account in app.accounts.values():
                    start_account_jobs(account)
            except BaseException:
                # Shutdown must not interrupt a close already unwinding startup.
                app._startup_unwinding = True
                app.shutdown_event.set()
                if tg_adapter is not None:
                    tg_adapter.retire()
                raise
            cleanup.pop_all()
            app._startup_complete = True

    @app.before_serving
    async def startup():
        try:
            async with app._lifecycle_lock:
                await start_resources()
        finally:
            app._startup_unwinding = False

    async def close_started_resources():
        # Unwind every owned resource even if shutdown is cancelled partway
        # through. The original cancellation still propagates after cleanup.
        async with AsyncExitStack() as cleanup:
            for account in app.accounts.values():
                cleanup.push_async_callback(account.close)
            for component, repo in (
                ("event_repo", app.event_repo),
                ("action_repo", app.action_repo),
            ):
                close = getattr(repo, "close", None)
                if close:
                    cleanup.push_async_callback(_cleanup_resource, component, close)
            cleanup.push_async_callback(
                _cleanup_resource, "telegram", app.chat_interactor.shutdown
            )
            # Allow SSE generators to exit gracefully before disconnecting.
            cleanup.push_async_callback(asyncio.sleep, 0.1)
            cleanup.push_async_callback(
                _cleanup_resource,
                "ai_clients",
                app.rule_service.retire_account,
                timeout=4.0,
            )
            cleanup.push_async_callback(
                _cleanup_resource,
                "background_tasks",
                app.managed_tasks.shutdown,
                timeout=4.0,
            )

    @app.after_serving
    async def shutdown():
        logger.info("application_shutdown")
        app._shutdown_started = True
        app.shutdown_event.set()

        # Quiesce published work before waiting for an overlapping startup.
        signal_error = None
        adapter = getattr(app, "tg_adapter", None)
        for signal in (
            *((adapter.retire,) if adapter is not None else ()),
            app.events.close,
            *(account.stop for account in app.accounts.values()),
        ):
            try:
                signal()
            except BaseException as error:
                if signal_error is None:
                    signal_error = error

        owner = app._startup_owner
        if owner is asyncio.current_task():
            raise RuntimeError("Cannot shut down from the startup task")
        if (
            owner is not None
            and not owner.done()
            and not owner.cancelling()
            and not app._startup_unwinding
        ):
            owner.cancel()

        cancelled = False
        while True:
            try:
                await app._lifecycle_lock.acquire()
                break
            except asyncio.CancelledError:
                # Startup still owns its resources until its cleanup finishes.
                cancelled = True
        try:
            if app._startup_complete:
                await close_started_resources()
        finally:
            app._lifecycle_lock.release()
        if cancelled:
            raise asyncio.CancelledError
        if signal_error is not None:
            raise signal_error

    @app.context_processor
    async def inject_globals():
        from quart import has_request_context, request

        typed_app = get_account()
        interactor = typed_app.chat_interactor
        user_repo = typed_app.user_repo
        adapter = (
            getattr(request, "_account_adapter", None)
            if has_request_context()
            else None
        )
        login_check = (
            getattr(request, "_login_page_check", None)
            if has_request_context()
            else None
        )

        def check() -> None:
            raise_if_task_stopped()
            if login_check is not None:
                login_check()
            if adapter is not None:
                interactor._ensure_repository_current(adapter)
                if typed_app.tg_adapter is not adapter:
                    raise AccountChanged()

        async def load_debug_events():
            deadline = (
                asyncio.get_running_loop().time() + TEMPLATE_EVENT_HISTORY_TIMEOUT
            )
            try:
                check()
                return await run_with_task_deadline(
                    typed_app.event_repo.get_recent_events,
                    deadline,
                    name="template_event_history",
                )
            except LogUnavailable, TimeoutError:
                return None
            finally:
                check()

        check()
        combined = has_request_context() and request.endpoint == "accounts.feed"
        try:
            user = None if combined else await user_repo.get_user(typed_app.account_id)
            options = account_options(app)
        finally:
            check()
        active = typed_app.tg_adapter
        image_accounts = {
            prefix: image_scope(scope.tg_adapter)
            for _, _, prefix, scope in options
            if scope.tg_adapter.is_connected()
        }
        prefix = account_prefix(typed_app.account_id)
        if (
            prefix not in image_accounts
            and adapter is not None
            and adapter.is_connected()
        ):
            image_accounts[prefix] = image_scope(adapter)
        return {
            "current_user": user,
            "account_token": None if combined else active.account_token,
            "profile_name": "" if combined else active.display_name,
            "profile_avatar_id": None if combined else active.profile_avatar_id,
            "account_path_prefix": prefix,
            "current_account_id": None if combined else typed_app.account_id,
            "account_options": options,
            "image_accounts": image_accounts,
            "load_debug_events": load_debug_events,
        }

    return app
