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

from src.application.chat_snapshots import ChatSnapshots
from src.brief.store import BriefStore
from src.config import get_settings
from src.container import account_prefix
from src.infrastructure.html import html_to_text
from src.infrastructure.json_data import json_serializer
from src.infrastructure.logging import (
    configure_logging,
    configure_web_logger,
    get_logger,
)
from src.domain.errors import AccountChanged, LogUnavailable
from src.infrastructure.tasks import (
    raise_if_task_stopped,
    run_with_task_deadline,
)
from src.users.sqlite_repo import SqliteUserRepository
from src.web.account_runtime import AccountRuntime
from src.web.routes import register_routes
from src.web.routes.accounts import account_options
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
    app.accounts = {}
    app.combined_snapshots = ChatSnapshots()
    app.saved_account_labels = {}
    app.pending_account_id = None
    app.login_lock = asyncio.Lock()
    app._lifecycle_lock = asyncio.Lock()
    app._startup_owner = None
    app._startup_complete = False
    app._startup_unwinding = False
    app._shutdown_started = False
    app._shutdown_inflight = None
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
        async with AsyncExitStack() as cleanup:
            try:
                app.user_repo = SqliteUserRepository(db_path=settings.DB_PATH)
                app.brief_store = BriefStore(db_path=settings.DB_PATH)
                labels = dict(await app.user_repo.list_accounts())
                accounts = []
                for account_id in labels:
                    user = await app.user_repo.get_user(account_id)
                    ensure_startup_active()
                    if user is None or not user.session_string:
                        raise AccountChanged()
                    account = AccountRuntime(app, account_id, user)
                    app.accounts[account_id] = account
                    accounts.append((account, user))
                    cleanup.push_async_callback(account.close)
                app.saved_account_labels = labels

                async def connect_accounts():
                    async with asyncio.TaskGroup() as group:
                        for account, user in accounts:
                            group.create_task(account.connect_saved(user))

                await run_with_task_deadline(
                    connect_accounts,
                    None,
                    name="startup_telegram_connect",
                )
                ensure_startup_active()
                for account in app.accounts.values():
                    account.start_jobs()
            except BaseException:
                # Shutdown must not interrupt a close already unwinding startup.
                app._startup_unwinding = True
                app.shutdown_event.set()
                for account in app.accounts.values():
                    account.stop()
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

    @app.after_serving
    async def shutdown():
        logger.info("application_shutdown")
        app._shutdown_started = True
        app.shutdown_event.set()

        # Quiesce published work before waiting for an overlapping startup.
        signal_error = None
        for account in app.accounts.values():
            try:
                account.stop()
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
        from quart import request

        account = getattr(request, "_account_scope", None)
        adapter = getattr(request, "_account_adapter", None)
        login_check = getattr(request, "_login_page_check", None)

        def check() -> None:
            raise_if_task_stopped()
            if login_check is not None:
                login_check()
            if adapter is not None:
                account.chat_interactor._ensure_repository_current(adapter)
                if account.tg_adapter is not adapter:
                    raise AccountChanged()

        async def load_debug_events():
            deadline = (
                asyncio.get_running_loop().time() + TEMPLATE_EVENT_HISTORY_TIMEOUT
            )
            try:
                check()
                return await run_with_task_deadline(
                    account.event_repo.get_recent_events,
                    deadline,
                    name="template_event_history",
                )
            except LogUnavailable, TimeoutError:
                return None
            finally:
                check()

        check()
        try:
            user = await app.user_repo.get_user(account.account_id) if account else None
            options = account_options(app)
        finally:
            check()
        active = account.tg_adapter if account else None
        image_accounts = {
            prefix: image_scope(scope.tg_adapter)
            for _, _, prefix, scope in options
            if scope.tg_adapter.is_connected()
        }
        prefix = account_prefix(account.account_id) if account else ""
        if (
            prefix not in image_accounts
            and adapter is not None
            and adapter.is_connected()
        ):
            image_accounts[prefix] = image_scope(adapter)
        return {
            "current_user": user,
            "account_token": active.account_token if active else None,
            "profile_name": active.display_name if active else "",
            "profile_avatar_id": active.profile_avatar_id if active else None,
            "account_path_prefix": prefix,
            "current_account_id": account.account_id if account else None,
            "account_options": options,
            "image_accounts": image_accounts,
            "load_debug_events": load_debug_events,
        }

    return app
