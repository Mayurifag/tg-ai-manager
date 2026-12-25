import asyncio
import gzip
import json
import os
import re
import sqlite3
import unittest
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
from alembic import command
from alembic.config import Config
from quart import jsonify
from telethon import types
from telethon.crypto import AuthKey
from telethon.errors import FloodWaitError
from telethon.sessions import StringSession

from src.adapters.telegram import TelethonAdapter
from src.adapters.valkey_repo import ValkeyEventRepository
from src.ai.decisions import DecisionsClassifier
from src.application.interactors import (
    CHAT_PAGE_SIZE,
    MESSAGE_CACHE_TTL,
    ChatInteractor,
)
from src.config import get_settings
from src.domain.errors import AccountChanged
from src.domain.models import (
    AdCheck,
    Chat,
    ChatType,
    ForumTopicPage,
    Message,
    MessageContext,
    Reaction,
    SystemEvent,
)
from src.infrastructure.maintenance import job_telegram_recovery
from src.rules.models import Rule, RuleType
from src.rules.service import RuleService
from src.rules.sqlite_repo import SqliteRuleRepository
from src.users.models import User
from src.users.sqlite_repo import SqliteUserRepository
from src.web import create_app, run_migrations
from src.web.events import EventBroadcaster


class AccountScope(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.app = create_app()
        self.app.before_serving_funcs.clear()
        self.app.after_serving_funcs.clear()
        self.adapter = SimpleNamespace(
            _retired=False,
            account_token="current",
            is_connected=lambda: True,
            mark_as_read=AsyncMock(),
            display_name="Example Person",
            profile_avatar_id=42,
            get_chat_avatar=AsyncMock(return_value=b"avatar"),
        )
        self.account = self.app.accounts[1] = SimpleNamespace(
            account_id=1,
            tg_adapter=self.adapter,
            chat_interactor=ChatInteractor(self.adapter, None),
            events=EventBroadcaster(prefix="/accounts/1"),
        )
        self.user = User(
            id=1, username="@example", session_string="fixture", telegram_id=42
        )
        self.app.user_repo = SimpleNamespace(get_user=AsyncMock(return_value=self.user))
        self.client = self.app.test_client()

    @staticmethod
    def headers(token):
        return {"X-Requested-With": "XMLHttpRequest", "X-Account-Token": token}

    async def test_stale_page_cannot_read_or_reset_replacement_account(self):
        for path in ("/accounts/1/api/chat/42/read", "/accounts/1/api/settings/reset"):
            body = {"intent": "forget-saved"} if path.endswith("/reset") else {}
            result = await self.client.post(
                path, headers=self.headers("old"), json=body
            )
            self.assertEqual(result.status_code, 409)
        self.adapter.mark_as_read.assert_not_called()
        result = await self.client.post(
            "/accounts/1/api/chat/42/read", headers=self.headers("current"), json={}
        )
        self.assertEqual(result.status_code, 202)
        self.adapter.mark_as_read.assert_awaited_once()

    async def test_stale_page_cannot_subscribe_to_replacement_account(self):
        result = await self.client.get(
            "/accounts/1/api/events/stream?account=old",
            headers={"Accept": "text/event-stream"},
        )
        self.assertIn(b"account_changed", await result.get_data())
        self.assertEqual(self.account.events.client_count, 0)

    def isolated_app(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(
            patch.dict(
                os.environ,
                DB_PATH=str(Path(directory) / "test.db"),
                TG_API_ID="1",
                TG_API_HASH="fixture",
            )
        )
        get_settings.cache_clear()
        self.addCleanup(get_settings.cache_clear)
        return create_app()

    async def saved_account_app(self):
        app = self.isolated_app()
        run_migrations(app.root_path)
        session = StringSession()
        session.set_dc(1, "192.0.2.1", 443)
        session.auth_key = AuthKey(b"\x01" * 256)
        self.user.session_string = session.save()
        await SqliteUserRepository(get_settings().DB_PATH).create_user(self.user)
        self.enterContext(patch("src.web.account_runtime.AccountRuntime.start_jobs"))
        await app.startup()
        self.addAsyncCleanup(app.shutdown)
        return app

    async def disconnect_after_commit(self, app, path, *, headers=None, body=None):
        loop = asyncio.get_running_loop()
        committed, release = asyncio.Event(), Event()
        connect = app.user_repo._connect

        @contextmanager
        def hold_after_commit():
            with connect() as db:
                yield db
                changed = db.total_changes
            if changed:
                loop.call_soon_threadsafe(committed.set)
                if not release.wait(3):
                    raise TimeoutError("Test did not release the write")

        async with (
            asyncio.timeout(3),
            app.test_client().request(
                path, method="POST" if body else "GET", headers=headers
            ) as request,
        ):
            with patch.object(app.user_repo, "_connect", hold_after_commit):
                try:
                    if body:
                        await request.send(body)
                    await request.send_complete()
                    await committed.wait()
                    await request.disconnect()
                    await asyncio.sleep(0)
                finally:
                    release.set()
        self.assertFalse(app.login_lock.locked())

    async def test_disconnect_after_login_commit_still_activates_account(self):
        app = self.isolated_app()
        async with app.test_app() as running:
            await running.test_client().get("/accounts/add")
            account = app.accounts[app.pending_account_id]
            adapter = account.tg_adapter
            adapter._login_attempt_id = "attempt"
            adapter._qr_status = "authorized"
            adapter._self_id = 42
            adapter.self_profile = SimpleNamespace(id=42, username="example")
            with (
                patch.object(adapter, "get_session_string", return_value="fixture"),
                patch.object(account, "start_jobs") as start,
            ):
                await self.disconnect_after_commit(
                    app,
                    f"/accounts/{account.account_id}/api/auth/qr/status?attempt_id=attempt",
                )
            saved = await app.user_repo.get_user(account.account_id)
            self.assertEqual(saved.telegram_id, 42)
            self.assertEqual(app.saved_account_labels, {account.account_id: "@example"})
            self.assertIsNone(app.pending_account_id)
            self.assertEqual(adapter._source_session_string, saved.session_string)
            self.assertTrue(adapter._login_finalized)
            start.assert_called_once()

    async def test_disconnect_after_forget_commit_still_retires_account(self):
        app = await self.saved_account_app()
        account = app.accounts[1]
        adapter = account.tg_adapter
        await self.disconnect_after_commit(
            app,
            "/accounts/1/api/settings/reset",
            headers=self.headers(adapter.account_token)
            | {"Content-Type": "application/json"},
            body=b'{"intent":"forget-saved"}',
        )
        self.assertIsNone(await app.user_repo.get_user(1))
        self.assertNotIn(1, app.accounts)
        self.assertNotIn(1, app.saved_account_labels)
        self.assertTrue(adapter._retired)

    async def test_failed_qr_replacement_returns_token_only_to_initiating_page(self):
        app = await self.saved_account_app()
        async with app.app_context():
            account = app.accounts[1]
            running = app
            client = running.test_client()
            original = account.tg_adapter.account_token
            page = await client.get("/accounts/1/login")
            login_html = await page.get_data(as_text=True)
            self.assertIn(f'data-account="{original}"', login_html)
            self.assertNotIn("Back to all accounts", login_html)
            with patch.object(
                TelethonAdapter,
                "start_qr_login",
                side_effect=FloodWaitError(None, capture=7),
            ):
                failed = await client.post(
                    "/accounts/1/api/auth/qr/start", headers=self.headers(original)
                )
            self.assertEqual(failed.status_code, 429)
            self.assertEqual(failed.headers["Retry-After"], "7")
            token = failed.headers.get("X-Account-Token")
            self.assertEqual(token, account.tg_adapter.account_token)
            self.assertNotEqual(token, original)
            self.assertEqual(
                account.rule_service.chat_repo._source_session_string,
                self.user.session_string,
            )
            forget = {"intent": "forget-saved"}
            for path, body in (
                ("/accounts/1/api/auth/qr/start", {}),
                ("/accounts/1/api/settings/reset", forget),
            ):
                stale = await client.post(
                    path, headers=self.headers(original), json=body
                )
                self.assertEqual(stale.status_code, 409)
                self.assertNotIn("X-Account-Token", stale.headers)
            self.assertIsNotNone(await app.user_repo.get_user(1))
            result = await client.post(
                "/accounts/1/api/settings/reset",
                headers=self.headers(token),
                json=forget,
            )
            self.assertEqual(result.status_code, 200)
            self.assertIsNone(await app.user_repo.get_user(1))

    async def test_disconnect_during_relink_teardown_restores_saved_session(self):
        app = await self.saved_account_app()
        account = app.accounts[1]
        old = account.tg_adapter
        closing = asyncio.Event()

        async def disconnect():
            closing.set()
            await asyncio.Future()

        with (
            patch.object(old.client, "is_connected", lambda: not closing.is_set()),
            patch.object(old.client, "disconnect", disconnect),
        ):
            async with (
                asyncio.timeout(3),
                app.test_client().request(
                    "/accounts/1/api/auth/qr/start",
                    method="POST",
                    headers=self.headers(old.account_token),
                ) as request,
            ):
                await request.send_complete()
                await closing.wait()
                await request.disconnect()

        restored = account.tg_adapter
        self.assertFalse(restored._retired)
        self.assertEqual(restored._source_session_string, self.user.session_string)
        self.assertIs(account.chat_interactor.repository, restored)
        self.assertIs(account.rule_service.chat_repo, restored)

    async def test_expired_relink_restores_saved_session_without_polling(self):
        app = await self.saved_account_app()
        account = app.accounts[1]
        expire = asyncio.Event()
        qr = SimpleNamespace(url="fixture-qr")

        async def wait():
            await expire.wait()
            raise TimeoutError

        qr.wait = wait
        with (
            patch("telethon.TelegramClient.connect", new_callable=AsyncMock),
            patch("telethon.TelegramClient.is_user_authorized", return_value=False),
            patch("telethon.TelegramClient.qr_login", return_value=qr),
        ):
            result = await app.test_client().post(
                "/accounts/1/api/auth/qr/start",
                headers=self.headers(account.tg_adapter.account_token),
                json={},
            )
            self.assertEqual(result.status_code, 200)
            attempt = account.tg_adapter
            expire.set()
            async with asyncio.timeout(1):
                while account.rule_service.chat_repo is attempt:
                    await asyncio.sleep(0.01)
            restored = account.tg_adapter
            self.assertTrue(attempt._retired)
            self.assertIs(account.chat_interactor.repository, restored)
            self.assertIs(account.rule_service.chat_repo, restored)
            self.assertEqual(restored._source_session_string, self.user.session_string)
            attempt_id = (await result.get_json())["attempt_id"]
            status = await app.test_client().get(
                f"/accounts/1/api/auth/qr/status?attempt_id={attempt_id}"
            )
            self.assertEqual(await status.get_json(), {"status": "expired"})

    async def test_cancel_after_login_preserves_saved_account_and_rules(self):
        app = self.isolated_app()
        async with app.test_app() as running:
            client = running.test_client()
            await client.get("/accounts/add")
            account_id = app.pending_account_id
            account = app.accounts[account_id]
            adapter = account.tg_adapter
            headers = self.headers(adapter.account_token)
            base = f"/accounts/{account_id}/api"
            adapter._login_attempt_id = "attempt"
            adapter._qr_status = "authorized"
            adapter.self_profile = SimpleNamespace(id=42, username="example")
            with (
                patch.object(adapter, "get_session_string", return_value="fixture"),
                patch.object(adapter, "activate_login"),
                patch.object(account, "start_jobs"),
            ):
                login = await client.get(f"{base}/auth/qr/status?attempt_id=attempt")
            self.assertEqual(await login.get_json(), {"status": "authorized"})
            self.assertIsNone(app.pending_account_id)
            rules = account.rule_service.rule_repo
            saved = await rules.set_scope(7, None, RuleType.AUTOREAD, True)
            await client.get("/accounts/add")
            pending = app.accounts[app.pending_account_id]
            self.assertIsNot(account.brief_ai_lock, pending.brief_ai_lock)

            for options, expected in (
                ({}, 400),
                ({"json": {"intent": "cancel-pending"}}, 409),
            ):
                result = await client.post(
                    f"{base}/settings/reset", headers=headers, **options
                )
                self.assertEqual(result.status_code, expected)
                self.assertIs(app.accounts[account_id], account)
                self.assertEqual(
                    (await app.user_repo.get_user(account_id)).telegram_id, 42
                )
                self.assertEqual(await rules.get_all(), [saved])

            cancel = await client.post(
                f"/accounts/{pending.account_id}/api/settings/reset",
                headers=self.headers(pending.tg_adapter.account_token),
                json={"intent": "cancel-pending"},
            )
            self.assertEqual(cancel.status_code, 200)
            self.assertIsNone(app.pending_account_id)
            self.assertNotIn(pending.account_id, app.accounts)
            self.assertEqual(await rules.get_all(), [saved])

            forget = await client.post(
                f"{base}/settings/reset",
                headers=headers,
                json={"intent": "forget-saved"},
            )
            self.assertEqual(forget.status_code, 200)
            self.assertIsNone(await app.user_repo.get_user(account_id))
            self.assertEqual(await rules.get_all(), [])

    async def test_saved_identity_allows_qr_start_without_old_connection(self):
        self.adapter.is_connected = lambda: False
        new_adapter = SimpleNamespace(
            _retired=False,
            _qr_task=None,
            account_token="new-attempt",
            start_qr_login=AsyncMock(return_value="fixture-qr"),
        )

        async def restart():
            self.account.tg_adapter = new_adapter
            return new_adapter

        self.account.restart_login = restart
        self.account.shutdown_event = self.app.shutdown_event
        result = await self.client.post(
            "/accounts/1/api/auth/qr/start", headers=self.headers("current"), json={}
        )
        self.assertEqual(result.status_code, 200, await result.get_data())
        self.assertEqual(new_adapter._expected_login_account_id, 42)
        self.assertEqual((await result.get_json())["account_token"], "new-attempt")

    async def test_sidebar_profile(self):
        self.app.saved_account_labels = {1: self.user.username}
        self.adapter.stickers = SimpleNamespace(
            check=lambda: None, prefetch=lambda: None, cached_summaries=lambda: None
        )
        page = await self.client.get("/accounts/1/stickers")
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        for content in ("Example Person", "@example", "/media/avatar/42"):
            self.assertIn(content, html)
        self.assertIn('class="account-nav-avatar"', html)
        self.assertNotIn('aria-label="All accounts"', html)
        image = await self.client.get("/accounts/1/media/avatar/42")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(await image.get_data(), b"avatar")
        self.assertEqual(image.headers["Cache-Control"], "private, no-cache")
        conditional = {"If-None-Match": image.headers["ETag"]}
        cached = await self.client.get(
            "/accounts/1/media/avatar/42", headers=conditional
        )
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(await cached.get_data(), b"")
        self.adapter.get_chat_avatar.return_value = b"changed"
        changed = await self.client.get(
            "/accounts/1/media/avatar/42", headers=conditional
        )
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(await changed.get_data(), b"changed")
        self.adapter.get_chat_avatar.return_value = None
        missing = await self.client.get(
            "/accounts/1/media/avatar/42", headers=conditional
        )
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.headers["Cache-Control"], "no-store")

    async def test_settings_uses_the_global_gemini_configuration(self):
        config = SimpleNamespace(
            RULES_SYNC_URL=None,
            GEMINI_API_KEY="test-key",
            GEMINI_MODEL="global-model",
        )
        with patch("src.web.routes.settings.get_settings", return_value=config):
            page = await self.client.get("/accounts/1/settings")
            rejected_key = await self.client.patch(
                "/accounts/1/api/settings",
                headers=self.headers("current"),
                json={"ai_api_key": "per-account-key"},
            )
            rejected_model = await self.client.patch(
                "/accounts/1/api/settings",
                headers=self.headers("current"),
                json={"ai_model": "per-account-model"},
            )

        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Configured for all accounts", html)
        self.assertIn("masks ordinary email addresses", html)
        self.assertIn("Saved ad check results expire after 30 days.", html)
        self.assertIn("global-model", html)
        self.assertNotIn("Edit AI API Key", html)
        self.assertNotIn("Edit AI Model", html)
        self.assertEqual(rejected_key.status_code, 400)
        self.assertEqual(rejected_model.status_code, 400)

    async def test_rule_service_uses_the_global_gemini_configuration(self):
        classifier = object()
        user = User(
            id=1,
            ai_prompt="test-prompt",
        )
        with patch(
            "src.rules.service.GeminiClassifier", return_value=classifier
        ) as factory:
            service = RuleService(
                SimpleNamespace(user_id=1),
                None,
                self.adapter,
                self.app.user_repo,
                gemini_api_key="global-key",
                gemini_model="global-model",
            )
            result = service._create_ai_classifier(user)

        self.assertIs(result, classifier)
        factory.assert_called_once_with(
            api_key="global-key",
            model="global-model",
            prompt="test-prompt",
        )

    async def test_decisions_ad_rule_from_http_to_selective_read(self):
        app = self.isolated_app()
        run_migrations(app.root_path)
        repo = SqliteUserRepository(get_settings().DB_PATH)
        await repo.create_user(replace(self.user, session_string=None))
        rules = SqliteRuleRepository(get_settings().DB_PATH, user_id=1)
        service = self.account.rule_service = RuleService(
            rules, None, self.adapter, repo
        )
        self.adapter.mark_automatic_as_read = AsyncMock(return_value=True)
        endpoint = "/accounts/1/api/rules/ai_autoread/toggle"
        body = {"chat_id": -42, "enabled": True, "config": {"provider": "decisions"}}
        with patch("src.web.routes.settings.rule_names", return_value=("Test", None)):

            async def save():
                return await self.client.post(
                    endpoint, headers=self.headers("current"), json=body
                )

            self.assertEqual((await save()).status_code, 400)
            service.openai_api_key = "fixture"
            self.assertEqual((await save()).status_code, 200)

        message = Message(
            7,
            "rendered HTML",
            datetime.now(timezone.utc),
            "sender",
            False,
            raw_text="Coupon: email deals+today@example.org for 20% off",
        )
        event = SystemEvent("message", "", "Test", chat_id=-42, message_model=message)
        transport = httpx2.AsyncClient
        calls = []
        clients = []

        def create_client(**kwargs):
            client = transport(transport=httpx2.MockTransport(respond), **kwargs)
            clients.append(client)
            return client

        def respond(request):
            payload = json.loads(request.content)
            calls.append(payload["input"])
            self.assertEqual(str(request.url), "https://api.openai.com/v1/decisions")
            self.assertEqual(request.headers["Authorization"], "Bearer fixture")
            self.assertNotIn("Cookie", request.headers)
            self.assertEqual(payload["model"], "gpt-6-luna")
            self.assertEqual(payload["questions"][0]["type"], "predicate")
            alias = payload["input"].split()[2]
            self.assertEqual(payload["questions"][0]["instructions"], f"Check {alias}")
            return httpx2.Response(
                status, json={"answers": [answer]}, headers={"Set-Cookie": "id=fixture"}
            )

        with (
            patch("src.ai.decisions.httpx2.AsyncClient", create_client),
            patch(
                "src.ai.decisions.prompt", return_value="Check deals+today@example.org"
            ),
        ):
            for status, answer, expected in (
                (
                    200,
                    {"type": "predicate", "name": "is_ad", "probability": 0.899},
                    False,
                ),
                (
                    200,
                    {"type": "predicate", "name": "is_ad", "probability": True},
                    False,
                ),
                (200, {"type": "predicate", "name": "other", "probability": 1}, False),
                (200, {"type": "refusal", "name": "is_ad"}, False),
                (429, {}, False),
                (
                    200,
                    {"type": "predicate", "name": "is_ad", "probability": 0.90},
                    True,
                ),
            ):
                with self.subTest(status=status, answer=answer):
                    await service.handle_new_message_event(event)
                    self.assertEqual(
                        self.adapter.mark_automatic_as_read.await_count, int(expected)
                    )
            self.assertTrue(
                self.adapter.mark_automatic_as_read.await_args.kwargs["selective"]
            )
            self.assertEqual(
                self.adapter.mark_automatic_as_read.await_args.kwargs[
                    "classified_text"
                ],
                message.raw_text,
            )
            self.assertEqual(len(calls), 6)
            for text in calls:
                self.assertRegex(
                    text, r"^Coupon: email [0-9a-f]+@example\.invalid for 20% off$"
                )
            self.assertEqual(len(set(calls)), 6)
            body = {"chat_id": -42, "enabled": False}
            self.assertEqual((await save()).status_code, 200)
            await service.handle_new_message_event(event)
            self.assertEqual(len(calls), 6)
            self.assertEqual(len(clients), 1)
            self.assertFalse(clients[0].is_closed)
            await service.retire_account()
            self.assertTrue(clients[0].is_closed)

    async def test_busy_checks_keep_read_before_reaction_for_admitted_messages(self):
        started, release = asyncio.Event(), asyncio.Event()
        actions = []
        calls = []

        async def classify(key, text):
            calls.append(text)
            if len(calls) == 4:
                started.set()
            await release.wait()
            return 0.99

        async def read(chat_id, *args, **kwargs):
            actions.append((chat_id, "read"))
            return True

        async def react(chat_id, *args):
            actions.append((chat_id, "react"))
            return True

        def snapshot(chat_id):
            return self.user, {
                RuleType.AI_AUTOREAD: Rule(
                    1,
                    chat_id,
                    rule_type=RuleType.AI_AUTOREAD,
                    config={"provider": "decisions"},
                ),
                RuleType.AUTOREACT: Rule(
                    1,
                    chat_id,
                    rule_type=RuleType.AUTOREACT,
                    config={"emoji": "👍", "target_users": []},
                ),
            }

        snapshots = {i: snapshot(i) for i in range(1, 13)}
        rules = SimpleNamespace(
            get_snapshot=AsyncMock(side_effect=lambda _, chat, topic: snapshots[chat]),
            save_ad_check=AsyncMock(),
        )
        self.adapter.mark_automatic_as_read = read
        self.adapter.send_automatic_reaction = react
        service = RuleService(rules, None, self.adapter, None, openai_api_key="fixture")

        async def dispatch(i):
            msg = Message(i, str(i), datetime.now(timezone.utc), "Peer", False)
            await service.handle_new_message_event(
                SystemEvent("message", "", "Group", chat_id=i, message_model=msg)
            )

        self.addAsyncCleanup(service.retire_account)
        with patch.object(DecisionsClassifier, "ad_probability", side_effect=classify):
            async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                for i in range(1, 5):
                    group.create_task(dispatch(i))
                await started.wait()
                for i in range(5, 13):
                    await dispatch(i)
                self.assertEqual(actions, [(i, "react") for i in range(5, 13)])
                release.set()
        self.assertCountEqual(calls, ["1", "2", "3", "4"])
        for i in range(1, 5):
            self.assertEqual([a for chat, a in actions if chat == i], ["read", "react"])

    async def test_bot_matches_follow_the_current_snapshot(self):
        service = RuleService(None, None, self.adapter, None)
        msg = Message(
            1,
            "Hello",
            datetime.now(timezone.utc),
            "Peer",
            False,
            sender_username="NewsBot",
        )
        event = SystemEvent("message", "", "Group", chat_id=-7, message_model=msg)
        for setting, expected in (
            (" @NEWSbot, , Other ", True),
            ("other", False),
            ("", False),
            ("newsbot", True),
        ):
            user = replace(self.user, autoread_bots=setting)
            result = await service.get_read_decision(
                event, msg, (user, {}), ai_policy_current=None
            )
            self.assertEqual(result.should_read, expected)

    async def test_album_replay_window_starts_on_completion(self):
        pending = {}

        async def react(chat, msg, emoji, validate, complete):
            pending[msg] = complete
            return True

        self.adapter.send_automatic_reaction = react
        service = RuleService(None, None, self.adapter, None)
        rule = Rule(
            1,
            7,
            rule_type=RuleType.AUTOREACT,
            config={"emoji": "👍", "target_users": []},
        )

        async def part(i, album):
            msg = Message(
                i, "", datetime.now(timezone.utc), "Peer", False, grouped_id=album
            )
            await service.apply_autoreact(
                7,
                None,
                msg,
                snapshot=(self.user, {RuleType.AUTOREACT: rule}),
                adapter=self.adapter,
                generation=0,
            )

        with patch("src.rules.service.time") as clock:
            clock.monotonic.return_value = 0
            await part(1, 11)
            await part(2, 22)
            await pending[2](True)
            clock.monotonic.return_value = 59
            await part(3, 22)
            clock.monotonic.return_value = 60
            await part(4, 11)
            await pending[1](True)
            await part(5, 22)
            await part(6, 11)
            await pending[5](False)
            await part(7, 22)
        self.assertEqual(list(pending), [1, 2, 5, 7])

    def test_ad_check_notification_only_reaches_matching_transcripts(self):
        events = self.account.events
        clients = [
            events.subscribe(*scope) for scope in [(7,), (7, 3), (7, 4), (8,), ()]
        ]
        msg = Message(1, "Offer", datetime.now(timezone.utc), "Peer", False)
        event = SystemEvent(
            "message", "", "Group", chat_id=7, topic_id=3, message_model=msg
        )
        events.notify_ad_check(event, AdCheck("decisions", "ad", 0.99))
        self.assertEqual([c.queue.qsize() for c in clients], [1, 1, 0, 0, 0])
        for client in clients[:2]:
            self.assertEqual(json.loads(client.queue.get_nowait())["label"], "Ad · 99%")

    async def test_cached_album_refreshes_checks_for_chat_and_topic_without_extending_ttl(
        self,
    ):
        run_migrations(self.isolated_app().root_path)
        path = get_settings().DB_PATH
        await SqliteUserRepository(path).create_user(self.user)
        rules = SqliteRuleRepository(path, user_id=1)
        stamp = datetime.now(timezone.utc)
        head = Message(8, "", stamp, "Peer", False, grouped_id=11, edit_date=stamp)
        caption = replace(head, id=7, text="Offer")
        self.adapter.get_messages = AsyncMock(
            side_effect=lambda chat, **kw: (
                [] if kw["topic_id"] == 4 else [head, caption]
            )
        )
        attach = AsyncMock(wraps=rules.attach_ad_checks)
        history = ChatInteractor(self.adapter, None, attach_ad_checks=attach)
        read = history.get_chat_messages
        with patch("src.application.interactors.time") as clock:
            clock.monotonic.return_value = 0
            for topic in (None, 3, 4):
                await read(7, topic)
            revision = history.transcript_revision(7, 3)
            clock.monotonic.return_value = 1
            ad = AdCheck("decisions", "ad", 0.99)
            await rules.save_ad_check(7, caption, ad)
            history.ad_check_changed(7, 3, caption)
            self.assertNotEqual(history.transcript_revision(7, 3), revision)
            reaction = Reaction("👍", 1, False)
            await history.handle_event(
                SystemEvent(
                    "reaction_update",
                    "",
                    "",
                    chat_id=7,
                    message_model=replace(caption, reactions=[reaction]),
                )
            )
            for topic in (None, 3):
                (album,) = await read(7, topic)
                self.assertEqual(
                    (album.id, album.text, album.ad_checks), (8, "Offer", ())
                )
                self.assertEqual(
                    album.album_parts,
                    [replace(caption, ad_checks=(ad,), reactions=[reaction]), head],
                )
            await read(7, 4)
            await read(7, 3)
            self.assertEqual(attach.await_count, 5)
            self.assertEqual(self.adapter.get_messages.await_count, 3)
            clock.monotonic.return_value = MESSAGE_CACHE_TTL
            await read(7, 3)
            self.assertEqual(self.adapter.get_messages.await_count, 4)
            edited = replace(caption, text="New")
            self.adapter.get_messages.side_effect = None
            self.adapter.get_messages.return_value = [head, edited]
            history.ad_check_changed(7, 3, edited)
            (album,) = await read(7, 3)
            self.assertEqual(album.text, "New")
            self.assertFalse(album.album_parts[0].ad_checks)

    async def test_check_refresh_discards_racing_labels_edits_and_retired_account(self):
        msg = Message(8, "Old", datetime.now(timezone.utc), "Peer", False)
        self.adapter.get_messages = AsyncMock(return_value=[msg])
        history = ChatInteractor(self.adapter, None)
        read = history.get_chat_messages
        result = AdCheck("decisions", "ad", 0.93)

        async def attach(chat, rows):
            if change := changes.pop(0):
                await change()
                return rows
            return [replace(row, ad_checks=(result,)) for row in rows]

        async def relabel():
            history.ad_check_changed(7, None)

        async def edit():
            self.adapter.get_messages.return_value = [replace(msg, text="New")]
            await history.handle_event(SystemEvent("edited", "New", "", chat_id=7))

        async def retire():
            history.replace_repository(SimpleNamespace())

        await read(7)
        history.attach_ad_checks = attach
        changes = [relabel, None, edit, None, retire]
        await relabel()
        page, other = await asyncio.gather(read(7), read(7))
        self.assertEqual(page, other)
        self.assertEqual(page[0].ad_checks, (result,))
        self.adapter.get_messages.assert_awaited_once()
        await relabel()
        self.assertEqual((await read(7))[0].text, "New")
        await relabel()
        with self.assertRaises(AccountChanged):
            await read(7)

    async def test_manual_ad_check_rechecks_same_second_edits_and_expired_results(self):
        run_migrations(self.isolated_app().root_path)
        db = get_settings().DB_PATH
        users = self.app.user_repo = SqliteUserRepository(db)
        await users.create_user(replace(self.user, debug_mode=True))
        self.account.rule_service = RuleService(
            SqliteRuleRepository(db, user_id=1),
            None,
            self.adapter,
            users,
            openai_api_key="fixture",
        )
        stamp = datetime.now(timezone.utc).replace(microsecond=0)
        offer = Message(7, "Sale today", stamp, "Sender", False, edit_date=stamp)
        update = replace(offer, text="Meeting today")
        self.adapter.get_message_context = AsyncMock()

        async def check(message, label):
            self.adapter.get_message_context.return_value = MessageContext(
                message, None, True
            )
            result = await self.client.post(
                "/accounts/1/api/debug/decisions",
                headers=self.headers("current"),
                json={"chat_id": 42, "msg_id": 7},
            )
            self.assertEqual(result.status_code, 200)
            self.assertEqual((await result.get_json())["label"], label)

        self.addAsyncCleanup(self.account.rule_service.retire_account)
        with patch.object(
            DecisionsClassifier, "ad_probability", side_effect=[0.99, 0.01, 0.92]
        ):
            await check(offer, "Ad · 99%")
            await check(update, "Below cutoff · 1%")
            await check(update, "Below cutoff · 1%")
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute(
                    "UPDATE ad_checks SET checked_at = unixepoch('now', '-30 days')"
                )
            await check(update, "Ad · 92%")

    async def test_manual_check_rejects_unseen_edits_before_provider_call(self):
        run_migrations(self.isolated_app().root_path)
        db = get_settings().DB_PATH
        users = self.app.user_repo = SqliteUserRepository(db)
        await users.create_user(replace(self.user, debug_mode=True))
        self.account.rule_service = RuleService(
            SqliteRuleRepository(db, user_id=1),
            None,
            self.adapter,
            users,
            openai_api_key="fixture",
        )
        stamp = datetime.now(timezone.utc).replace(microsecond=0)
        shown = Message(7, "Sale", stamp, "Sender", False, edit_date=stamp)
        latest = replace(shown, text="Private update")
        self.adapter.get_message_context = AsyncMock(
            return_value=MessageContext(latest, None, True)
        )

        async def check(revision):
            return await self.client.post(
                "/accounts/1/api/debug/decisions",
                headers=self.headers("current"),
                json={"chat_id": 42, "msg_id": 7, "revision": revision},
            )

        self.addAsyncCleanup(self.account.rule_service.retire_account)
        with patch.object(
            DecisionsClassifier, "ad_probability", return_value=0.01
        ) as provider:
            for revision in [None, "", 42]:
                self.assertEqual((await check(revision)).status_code, 400)
            original = replace(shown, text="Offer", edit_date=None)
            for revision in [original.classification_hash, shown.classification_hash]:
                result = await check(revision)
                self.assertEqual(result.status_code, 400)
                self.assertIn("changed", (await result.get_json())["error"])
            provider.assert_not_called()
            result = await check(latest.classification_hash)
            self.assertEqual(result.status_code, 200)
            provider.assert_awaited_once()

    async def test_manual_ad_check_can_retry_a_temporary_failure(self):
        run_migrations(self.isolated_app().root_path)
        db = get_settings().DB_PATH
        users = self.app.user_repo = SqliteUserRepository(db)
        await users.create_user(replace(self.user, debug_mode=True))
        self.account.rule_service = RuleService(
            SqliteRuleRepository(db, user_id=1),
            None,
            self.adapter,
            users,
            openai_api_key="fixture",
        )
        message = Message(7, "An offer", datetime.now(timezone.utc), "Sender", False)
        self.adapter.get_message_context = AsyncMock(
            return_value=MessageContext(message, None, True)
        )
        self.addAsyncCleanup(self.account.rule_service.retire_account)
        with patch.object(
            DecisionsClassifier, "ad_probability", side_effect=[TimeoutError(), 0.9]
        ) as classify:
            for label, retryable in (
                ("Check timed out", True),
                ("Ad · 90%", False),
                ("Ad · 90%", False),
            ):
                response = await self.client.post(
                    "/accounts/1/api/debug/decisions",
                    headers=self.headers("current"),
                    json={"chat_id": 42, "msg_id": 7},
                )
                self.assertEqual(response.status_code, 200)
                result = await response.get_json()
                self.assertEqual(
                    (result["label"], result["retryable"]), (label, retryable)
                )
            self.assertEqual(classify.await_count, 2)

    async def test_manual_check_shares_only_the_matching_automatic_verdict(self):
        run_migrations(self.isolated_app().root_path)
        path = get_settings().DB_PATH
        users = self.app.user_repo = SqliteUserRepository(path)
        await users.create_user(replace(self.user, debug_mode=True))
        rules = SqliteRuleRepository(path, user_id=1)
        service = self.account.rule_service = RuleService(
            rules, None, self.adapter, users, openai_api_key="fixture"
        )
        self.addAsyncCleanup(service.retire_account)
        self.adapter.mark_automatic_as_read = AsyncMock(return_value=True)
        stamp = datetime.now(timezone.utc).replace(microsecond=0)
        for index, scenario in enumerate(("match", "edited", "disabled"), 1):
            with self.subTest(scenario=scenario):
                await service.set_rule(
                    42, None, RuleType.AI_AUTOREAD, True, {"provider": "decisions"}
                )
                msg = Message(index, "Sale", stamp, "Sender", False, edit_date=stamp)
                latest = replace(msg, text="Offer") if scenario == "edited" else msg
                self.adapter.get_message_context = AsyncMock(
                    return_value=MessageContext(latest, None, True)
                )
                started, release = asyncio.Event(), asyncio.Event()

                async def classify(key, text):
                    started.set()
                    await release.wait()
                    return 0.99

                snapshots = 0
                validated = asyncio.Event()
                read = rules.get_snapshot

                async def snapshot(*args):
                    nonlocal snapshots
                    result = await read(*args)
                    snapshots += 1
                    if snapshots == 2:
                        validated.set()
                    return result

                self.adapter.mark_automatic_as_read.reset_mock()
                with (
                    patch("src.rules.service.AI_MAX_CONCURRENT", 1),
                    patch.object(
                        DecisionsClassifier, "ad_probability", side_effect=classify
                    ) as ai,
                    patch.object(rules, "get_snapshot", snapshot),
                ):
                    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                        manual = group.create_task(
                            self.client.post(
                                "/accounts/1/api/debug/decisions",
                                headers=self.headers("current"),
                                json={"chat_id": 42, "msg_id": index},
                            )
                        )
                        await started.wait()
                        self.adapter.mark_automatic_as_read.assert_not_awaited()
                        group.create_task(
                            service.handle_new_message_event(
                                SystemEvent(
                                    "message", "", "Chat", chat_id=42, message_model=msg
                                )
                            )
                        )
                        await validated.wait()
                        if scenario == "disabled":
                            await service.set_rule(
                                42, None, RuleType.AI_AUTOREAD, False
                            )
                        release.set()
                self.assertEqual(manual.result().status_code, 200)
                ai.assert_awaited_once_with("fixture", latest.text)
                queued = self.adapter.mark_automatic_as_read
                if scenario == "match":
                    queued.assert_awaited_once()
                    call = queued.await_args
                    self.assertTrue(call.kwargs["selective"])
                    self.assertEqual(call.kwargs["classified_text"], msg.text)
                    self.assertTrue(await call.args[3]())
                else:
                    queued.assert_not_awaited()

    async def test_asset_version_updates_without_recompiling_template(self):
        with patch("src.web.os.path.getmtime", return_value=100) as mtime:
            template = self.app.jinja_env.from_string(
                '{{ "static/js/stickers.js" | asset_version }}'
            )
            self.assertEqual(await template.render_async(), "100")
            mtime.return_value = 200
            self.assertEqual(await template.render_async(), "200")

    async def test_versioned_static_negotiates_encoding_without_caching_a_stale_url(
        self,
    ):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.app.static_folder = str(directory)
        self.app.asset_versions["page.js"] = "current"
        data = b"let ready = true;"
        (directory / "page.js").write_bytes(data)
        (directory / "page.js.gz").write_bytes(gzip.compress(data))
        compressed = await self.client.get(
            "/static/page.js?t=current", headers={"Accept-Encoding": "gzip"}
        )
        self.assertEqual(gzip.decompress(await compressed.get_data()), data)
        self.assertEqual(compressed.headers["Content-Encoding"], "gzip")
        self.assertIn("Accept-Encoding", compressed.vary)
        self.assertTrue(compressed.cache_control.immutable)
        plain = await self.client.get(
            "/static/page.js?t=old", headers={"Accept-Encoding": "gzip;q=0"}
        )
        self.assertEqual(await plain.get_data(), data)
        self.assertNotIn("Content-Encoding", plain.headers)
        self.assertNotEqual(compressed.headers["ETag"], plain.headers["ETag"])
        self.assertEqual(plain.cache_control.max_age, 0)
        self.assertFalse(plain.cache_control.immutable)

    def test_interrupted_upgrade_rolls_back_schema_and_data_before_retry(self):
        root = self.isolated_app().root_path
        config = Config(str(Path(root) / "alembic.ini"))
        config.set_main_option("script_location", str(Path(root) / "migrations"))
        config.attributes["configure_logging"] = False
        command.upgrade(config, "019_ad_check_text_hash")
        path = get_settings().DB_PATH
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("INSERT INTO users (id) VALUES (1)")
            db.execute(
                """INSERT INTO ad_checks (user_id, chat_id, message_id, provider, outcome)
                   VALUES (1, 42, 7, 'decisions', 'ad')"""
            )
            db.execute(
                """CREATE TRIGGER interrupt_upgrade BEFORE UPDATE ON alembic_version
                   WHEN NEW.version_num = '020_ad_check_retention'
                   BEGIN SELECT RAISE(ABORT, 'interrupted'); END"""
            )
            schema = db.execute("PRAGMA table_info(ad_checks)").fetchall()
            rows = db.execute("SELECT * FROM ad_checks").fetchall()

        with self.assertRaises(SystemExit):
            run_migrations(root)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(
                db.execute("SELECT version_num FROM alembic_version").fetchone(),
                ("019_ad_check_text_hash",),
            )
            self.assertEqual(
                db.execute("PRAGMA table_info(ad_checks)").fetchall(), schema
            )
            self.assertEqual(db.execute("SELECT * FROM ad_checks").fetchall(), rows)
            db.execute("DROP TRIGGER interrupt_upgrade")

        run_migrations(root)
        with closing(sqlite3.connect(path)) as db:
            self.assertEqual(
                db.execute(
                    "SELECT message_id, outcome, checked_at > 0 FROM ad_checks"
                ).fetchall(),
                [(7, "ad", 1)],
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])

    async def test_rule_upgrade_preserves_existing_scopes_and_id_high_water_mark(self):
        root = self.isolated_app().root_path
        config = Config(str(Path(root) / "alembic.ini"))
        config.set_main_option("script_location", str(Path(root) / "migrations"))
        config.attributes["configure_logging"] = False
        command.upgrade(config, "020_ad_check_retention")
        path = get_settings().DB_PATH
        users = SqliteUserRepository(path)
        await users.create_user(self.user)
        await users.create_user(User(id=2, telegram_id=43))
        stamp = "2026-12-10T12:00:00"
        rows = [
            (3, 1, "autoread", -7, None, stamp, stamp, None, "Forum", None, stamp),
            (
                28,
                1,
                "autoreact",
                -7,
                9,
                stamp,
                stamp,
                '{"emoji":"👍","target_users":[42]}',
                "Forum",
                "News",
                None,
            ),
            (101, 2, "autoread", -7, None, stamp, stamp, "{}", "Forum", None, None),
        ]

        def indexes(db):
            return {
                " ".join(sql.split())
                for (sql,) in db.execute(
                    "SELECT sql FROM sqlite_schema WHERE type='index' AND tbl_name='rules'"
                )
            }

        with closing(sqlite3.connect(path)) as db, db:
            db.executemany("INSERT INTO rules VALUES (?,?,?,?,?,?,?,?,?,?,?)", rows)
            columns = db.execute("PRAGMA table_info(rules)").fetchall()
            original_indexes = indexes(db)
            references = db.execute("PRAGMA foreign_key_list(rules)").fetchall()

        run_migrations(root)
        with closing(sqlite3.connect(path)) as db, db:
            self.assertEqual(
                db.execute("SELECT * FROM rules ORDER BY id").fetchall(), rows
            )
            self.assertEqual(db.execute("PRAGMA table_info(rules)").fetchall(), columns)
            self.assertEqual(indexes(db), original_indexes)
            self.assertEqual(
                db.execute("PRAGMA foreign_key_list(rules)").fetchall(), references
            )
            self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
            with self.assertRaises(sqlite3.IntegrityError):
                db.execute("UPDATE rules SET user_id = 1 WHERE id = 101")

        await users.delete_user(2)
        self.assertEqual(await SqliteRuleRepository(path, user_id=2).get_all(), [])
        rules = SqliteRuleRepository(path, user_id=1)
        created = await rules.set_scope(-8, None, RuleType.AUTOREAD, True)
        self.assertGreater(created.id, 101)

    async def test_stale_rule_delete_cannot_remove_a_new_or_imported_rule(self):
        run_migrations(self.isolated_app().root_path)
        db = get_settings().DB_PATH
        users = self.app.user_repo = SqliteUserRepository(db)
        await users.create_user(self.user)
        self.account.rule_service = RuleService(
            SqliteRuleRepository(db, user_id=1), None, self.adapter, users
        )
        self.adapter._self_id = self.user.telegram_id
        self.adapter.get_chat = AsyncMock(return_value=None)
        headers = self.headers("current")
        base = "/accounts/1/api/rules"

        async def create(chat_id):
            response = await self.client.post(
                f"{base}/autoread/toggle",
                headers=headers,
                json={"chat_id": chat_id, "enabled": True},
            )
            self.assertEqual(response.status_code, 200)

        async def delete(rule_id):
            response = await self.client.delete(f"{base}/{rule_id}", headers=headers)
            self.assertEqual(response.status_code, 200)

        async def listed():
            return await (await self.client.get(base)).get_json()

        await create(-7)
        first = (await listed())["-7"]["chat_rules"][0]["id"]
        await delete(first)
        self.assertEqual(await listed(), {})
        await create(-8)
        second = (await listed())["-8"]["chat_rules"][0]["id"]
        await delete(first)
        with self.subTest(flow="recreate"):
            self.assertIn("-8", await listed())

        export = {
            "account_id": self.user.telegram_id,
            "rules": [{"chat_id": -9, "rule_type": "autoread"}],
        }
        transport = httpx2.MockTransport(
            lambda _: httpx2.Response(
                200, stream=httpx2.ByteStream(json.dumps(export).encode())
            )
        )
        with (
            patch.object(get_settings(), "RULES_SYNC_URL", "http://localhost/export"),
            patch(
                "src.rules.sync.httpx2.AsyncClient",
                return_value=httpx2.AsyncClient(transport=transport),
            ),
        ):
            response = await self.client.post(
                f"{base}/import", headers=headers, json={"replace": True}
            )
        self.assertEqual(response.status_code, 200, await response.get_data())
        imported = await listed()
        self.assertEqual(set(imported), {"-9"})
        await delete(second)
        with self.subTest(flow="import"):
            self.assertEqual(await listed(), imported)

    async def test_rule_import_requires_explicit_confirmation(self):
        with patch("src.web.routes.settings.import_rules_from_remote") as importer:
            result = await self.client.post(
                "/accounts/1/api/rules/import",
                headers=self.headers("current"),
                json={"replace": 1},
            )
        self.assertEqual(result.status_code, 400)
        importer.assert_not_called()

    async def test_disconnected_export_uses_the_saved_telegram_identity(self):
        account = SimpleNamespace(
            account_id=2,
            tg_adapter=SimpleNamespace(
                _retired=False,
                display_name="Second Account",
                is_connected=lambda: False,
            ),
            rule_service=SimpleNamespace(
                rule_repo=SimpleNamespace(get_all=AsyncMock(return_value=[]))
            ),
        )
        self.app.accounts[2] = account
        self.app.saved_account_labels = {2: "@second"}
        token = "x" * 32

        with patch(
            "src.web.routes.settings.get_settings",
            return_value=SimpleNamespace(RULES_EXPORT_TOKEN=token),
        ):
            result = await self.client.get(
                "/accounts/2/api/rules/export",
                headers={"Authorization": f"Bearer {token}"},
            )

        self.assertEqual(result.status_code, 200)
        self.assertEqual((await result.get_json())["account_id"], 42)

    async def test_export_discards_a_retired_account_response(self):
        adapter = SimpleNamespace(
            _retired=False,
            display_name="Second Account",
            is_connected=lambda: False,
        )
        account = SimpleNamespace(
            account_id=2,
            tg_adapter=adapter,
            rule_service=SimpleNamespace(
                rule_repo=SimpleNamespace(get_all=AsyncMock(return_value=[]))
            ),
        )
        self.app.accounts[2] = account
        self.app.saved_account_labels = {2: "@second"}
        token = "x" * 32

        def retire_during_response(payload):
            response = jsonify(payload)
            adapter._retired = True
            return response

        with (
            patch(
                "src.web.routes.settings.get_settings",
                return_value=SimpleNamespace(RULES_EXPORT_TOKEN=token),
            ),
            patch(
                "src.web.routes.settings.jsonify",
                side_effect=retire_during_response,
            ),
        ):
            result = await self.client.get(
                "/accounts/2/api/rules/export",
                headers={"Authorization": f"Bearer {token}"},
            )

        self.assertEqual(result.status_code, 409)
        self.assertNotIn('"account_id":42', await result.get_data(as_text=True))

    def add_second_account(self):
        def chat(name, unread, day):
            return Chat(
                id=42,
                name=name,
                unread_count=unread,
                type=ChatType.USER,
                image_url="/media/avatar/42",
                last_message_date=datetime(2026, 11, day, tzinfo=timezone.utc),
            )

        self.adapter.get_chats = AsyncMock(return_value=[chat("Newer read", 0, 28)])
        other = SimpleNamespace(
            _retired=False,
            account_token="secondary",
            is_connected=lambda: True,
            mark_as_read=AsyncMock(),
            display_name="Second Account",
            profile_avatar_id=84,
            get_chats=AsyncMock(return_value=[chat("Older unread", 3, 27)]),
            get_chat_avatar=AsyncMock(return_value=b"second-avatar"),
        )
        account = SimpleNamespace(
            account_id=2,
            tg_adapter=other,
            chat_interactor=ChatInteractor(other, None),
            user_repo=self.app.user_repo,
            events=EventBroadcaster(prefix="/accounts/2"),
        )
        self.app.accounts[2] = account
        self.app.saved_account_labels = {1: "@example", 2: "@secondary"}
        second = User(id=2, username="@secondary", session_string="second-fixture")
        self.app.user_repo.get_user.side_effect = {1: self.user, 2: second}.get
        return other

    async def test_combined_feed_keeps_and_labels_same_chat_under_both_accounts(self):
        other = self.add_second_account()
        page = await self.client.get("/accounts/all")
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertLess(html.index("Older unread"), html.index("Newer read"))
        for prefix, name, avatar_id in (
            ("/accounts/1", "Example Person", 42),
            ("/accounts/2", "Second Account", 84),
        ):
            self.assertIn(f'aria-label="Account: {name}"', html)
            self.assertIn(f'href="{prefix}/chat/42"', html)
            self.assertIn(f'data-media-src="{prefix}/media/avatar/42"', html)
            self.assertIn(f'data-media-src="{prefix}/media/avatar/{avatar_id}"', html)
            self.assertNotIn(f' src="{prefix}/media/avatar/', html)
            self.assertIn(f'aria-label="{name}"', html)
        self.assertNotIn('class="chat-account"', html)

        page = await self.client.get("/accounts/2/")
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Older unread", html)
        self.assertNotIn("Newer read", html)

        other.is_connected = lambda: False
        page = await self.client.get("/accounts/all?fragment=1")
        html = await page.get_data(as_text=True)
        self.assertIn("Unavailable accounts", html)
        self.assertIn("Newer read", html)
        self.assertNotIn("Older unread", html)

        self.adapter.is_connected = lambda: False
        page = await self.client.get("/accounts/1/")
        self.assertEqual(page.status_code, 503)
        self.assertIn('id="account-reconnecting"', await page.get_data(as_text=True))
        page = await self.client.get("/")
        self.assertEqual(page.location, "/accounts/all")

    async def test_navigation_shows_recent_rows_while_fragment_fetches_current_rows(
        self,
    ):
        self.add_second_account()
        await self.client.get("/accounts/1/")
        await self.account.chat_interactor.handle_event(
            SystemEvent("message", "Fixture update", "Fixture", chat_id=42)
        )
        self.adapter.get_chats.return_value = [
            Chat(43, "Updated row", 1, ChatType.USER)
        ]
        for path in ("/accounts/1/", "/accounts/all"):
            page = await self.client.get(path)
            html = await page.get_data(as_text=True)
            self.assertIn("Newer read", html)
            self.assertIn("data-stale", html)
        self.assertEqual(self.adapter.get_chats.await_count, 1)
        fresh = await self.client.get("/accounts/1/api/chats?prefetch=0")
        self.assertIn("Updated row", (await fresh.get_json())["html"])
        self.assertNotIn(
            "data-stale",
            await (await self.client.get("/accounts/1/")).get_data(as_text=True),
        )

    async def test_combined_feed_keeps_page_boundaries_when_a_chat_becomes_unread(self):
        other = self.add_second_account()
        self.adapter.get_chats = AsyncMock(
            return_value=[
                Chat(
                    id=index,
                    name=f"Chat {index}",
                    unread_count=0,
                    type=ChatType.USER,
                    last_message_date=datetime(2026, 11, 28, tzinfo=timezone.utc),
                )
                for index in range(1, CHAT_PAGE_SIZE + 2)
            ]
        )
        other.get_chats = AsyncMock(return_value=[])

        page = await self.client.get("/accounts/all")
        html = await page.get_data(as_text=True)
        self.assertEqual(html.count('class="chat-card-wrapper"'), CHAT_PAGE_SIZE)
        self.assertIn('data-next-page="2"', html)
        self.assertNotIn("Previous chats", html)
        self.assertNotIn("Next chats", html)

        snapshot = re.search(r'data-snapshot="([^"]+)"', html).group(1)
        rows = self.adapter.get_chats.return_value
        self.adapter.get_chats.return_value = [
            *rows[:-1],
            replace(rows[-1], unread_count=1),
        ]
        await self.account.chat_interactor.handle_event(
            SystemEvent("message", "Fixture update", "Chat 21", chat_id=21)
        )
        next_path = f"/accounts/all?page=2&fragment=1&snapshot={snapshot}"
        next_page = await self.client.get(next_path)
        next_html = await next_page.get_data(as_text=True)
        self.assertEqual(next_html.count('class="chat-card-wrapper"'), 1)
        self.assertIn('title="Chat 21"', next_html)
        self.assertEqual(self.adapter.get_chats.await_count, 1)
        self.assertIn('data-next-page=""', next_html)
        self.assertNotIn("Previous chats", next_html)
        self.assertNotIn("Next chats", next_html)

        other.get_chats.return_value = [
            Chat(id=42, name="New unread", unread_count=1, type=ChatType.GROUP)
        ]
        refreshed = await self.client.get(
            "/accounts/all?page=2&fragment=1&through=1&refresh=1"
        )
        refreshed_html = await refreshed.get_data(as_text=True)
        self.assertEqual(refreshed.status_code, 200)
        self.assertEqual(
            refreshed_html.count('class="chat-card-wrapper"'), CHAT_PAGE_SIZE + 2
        )
        self.assertLess(
            refreshed_html.index("New unread"), refreshed_html.index("Chat 1")
        )
        self.assertIn('title="Chat 21"', refreshed_html)
        other.is_connected = lambda: False
        expired = await self.client.get(next_path)
        self.assertEqual(expired.status_code, 410)

    async def test_browsing_lists_and_live_updates_leave_history_on_demand(self):
        interactor = self.account.chat_interactor
        group = Chat(-7, "Group", 1, ChatType.GROUP, image_url="/media/avatar/-7")
        forum = Chat(-8, "Forum", 1, ChatType.FORUM)
        topic = Chat(10, "Topic", 1, ChatType.TOPIC)
        self.adapter.get_chats = AsyncMock(return_value=[group, forum])
        self.adapter.get_forum_topics_page = AsyncMock(
            return_value=ForumTopicPage([topic], None)
        )
        latest = Message(1, "First", datetime.now(timezone.utc), "Peer", False)
        self.adapter.get_messages = AsyncMock(return_value=[latest])
        workers = asyncio.create_task(interactor.run_prefetch_workers())
        try:
            async with asyncio.timeout(3):
                self.assertEqual(
                    (await self.client.get("/accounts/1/")).status_code, 200
                )
                await interactor._prefetch_queue.join()
                self.adapter.get_chat_avatar.assert_awaited_once_with(-7)
                self.adapter.get_forum_topics_page.assert_not_awaited()
                self.assertEqual(
                    (await self.client.get("/accounts/1/forum/-8")).status_code, 200
                )
                await interactor._prefetch_queue.join()
                self.adapter.get_messages.assert_not_awaited()
                self.assertEqual(await interactor.get_chat_messages(-7), [latest])
                await interactor.handle_event(
                    SystemEvent("message", "Next", "Group", chat_id=-7)
                )
                await interactor._prefetch_queue.join()
                self.adapter.get_messages.assert_awaited_once()
                updated = replace(latest, id=2, text="Next")
                self.adapter.get_messages.return_value = [updated]
                self.assertEqual(await interactor.get_chat_messages(-7), [updated])
        finally:
            workers.cancel()
            await asyncio.gather(workers, return_exceptions=True)

    async def test_full_scan_reuses_cards_unless_an_event_races_the_scan(self):
        interactor = self.account.chat_interactor
        original = Chat(42, "Original", 0, ChatType.USER)
        fresh = replace(original, name="Fresh")
        latest = replace(original, name="Latest")
        event = SystemEvent("message", "Changed", "Fixture", chat_id=42)
        self.adapter.get_chats = AsyncMock(return_value=[original])
        self.adapter.get_chat = AsyncMock(return_value=latest)
        await interactor.get_chat_list()
        await interactor.handle_event(event)
        self.adapter.get_chats.return_value = [fresh]
        await interactor.get_chat_list()
        self.assertEqual(await interactor.get_chat(42), fresh)
        self.adapter.get_chat.assert_not_awaited()

        async def raced_scan():
            await interactor.handle_event(event)
            return [fresh]

        self.adapter.get_chats.side_effect = raced_scan
        await interactor.get_chat_list(refresh=True)
        self.assertEqual(await interactor.get_chat(42), latest)
        self.adapter.get_chat.assert_awaited_once_with(42)

        async def scan_with_live_card_refresh():
            await interactor.handle_event(event)
            self.assertEqual(await interactor.get_chat(42, refresh=True), latest)
            return [fresh]

        self.adapter.get_chats.side_effect = scan_with_live_card_refresh
        await interactor.get_chat_list(refresh=True)
        self.assertEqual(await interactor.get_chat(42), latest)

    async def test_debug_history_does_not_store_message_previews(self):
        repo = ValkeyEventRepository("redis://127.0.0.1:6379", user_id=1)
        self.addAsyncCleanup(repo.close)
        pipe = MagicMock()
        pipe.__aenter__.return_value = pipe
        pipe.execute = AsyncMock()
        text = "Private message preview"
        event = SystemEvent(
            "message",
            text,
            "Fixture",
            chat_id=21,
            message_model=Message(1, text, datetime.now(timezone.utc), "Peer", False),
            rendered_html=f"<b>{text}</b>",
        )
        with patch.object(repo.redis, "pipeline", return_value=pipe):
            await repo.add_event(event)
        payload = json.loads(next(iter(pipe.zadd.call_args.args[1])))
        self.assertEqual(payload["text"], "New message")
        self.assertEqual(payload["chat_id"], 21)
        self.assertIsNone(payload["message_model"])
        self.assertIsNone(payload["rendered_html"])
        self.assertEqual(event.text, text)

    async def test_all_accounts_redirects_when_fewer_than_two_accounts_are_saved(self):
        self.add_second_account()
        for labels, destination in (
            ({2: "@secondary"}, "/accounts/2/"),
            ({}, "/accounts/add"),
        ):
            self.app.saved_account_labels = labels
            page = await self.client.get("/accounts/all")
            self.assertEqual(page.status_code, 302)
            self.assertEqual(page.location, destination)
            fragment = await self.client.get("/accounts/all?fragment=1")
            self.assertEqual(fragment.status_code, 204)
            self.assertEqual(fragment.headers["X-Account-Redirect"], destination)

    async def test_combined_feed_discards_a_retired_account_response(self):
        other = self.add_second_account()
        other.is_connected = lambda: not other._retired

        async def retire_during_render(*_, **__):
            other._retired = True
            return "stale account content"

        with patch(
            "src.web.routes.accounts.render_template",
            side_effect=retire_during_render,
        ):
            page = await self.client.get("/accounts/all")

        self.assertEqual(page.status_code, 409)
        self.assertNotIn("stale account content", await page.get_data(as_text=True))
        page = await self.client.get("/accounts/all")
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Unavailable accounts", html)
        self.assertIn("Newer read", html)
        self.assertNotIn("Older unread", html)

    async def test_health_marks_a_disconnected_account_without_hiding_healthy_account(
        self,
    ):
        offline = self.add_second_account()
        offline.is_connected = lambda: False
        for adapter in (self.adapter, offline):
            adapter.client = SimpleNamespace(reconnect_count=0)
            adapter._write_queue = SimpleNamespace(
                queue_size=lambda: 0, is_running=adapter.is_connected
            )
        self.isolated_app()
        run_migrations(self.app.root_path)
        repo = self.app.user_repo = SqliteUserRepository(get_settings().DB_PATH)
        await repo.create_user(self.user)
        await repo.create_user(User(id=2, username="@secondary", session_string="two"))
        with patch("src.web.routes.health.Redis.ping", AsyncMock(return_value=True)):
            result = await self.client.get("/api/health")
            self.adapter.is_connected = lambda: False
            unavailable = await self.client.get("/api/health")
            self.adapter.is_connected = lambda: True
            await repo.delete_user(1)
            missing = await self.client.get("/api/health")
        self.assertEqual(result.status_code, 200)
        payload = await result.get_json()
        self.assertEqual(payload["status"], "degraded")
        self.assertEqual(
            [(account["id"], account["connected"]) for account in payload["accounts"]],
            [(1, True), (2, False)],
        )
        self.assertEqual(unavailable.status_code, 503)
        self.assertEqual(missing.status_code, 503)

    async def test_scoped_mutation_and_media_only_use_the_selected_account(self):
        other = self.add_second_account()
        path = "/accounts/2/api/chat/42/read"
        stale = await self.client.post(path, headers=self.headers("current"), json={})
        self.assertEqual(stale.status_code, 409)
        other.mark_as_read.assert_not_called()
        result = await self.client.post(
            path, headers=self.headers("secondary"), json={}
        )
        self.assertEqual(result.status_code, 202)
        other.mark_as_read.assert_awaited_once()
        self.adapter.mark_as_read.assert_not_called()

        image = await self.client.get("/accounts/2/media/avatar/42")
        self.assertEqual(await image.get_data(), b"second-avatar")
        self.adapter.get_chat_avatar.assert_not_called()

    async def test_batch_uses_one_account_and_revalidates_current_content(self):
        other = self.add_second_account()
        other.get_chat_avatar.side_effect = lambda i: (
            b"secondary photo" if i == 42 else None
        )
        url = "/accounts/2/media/images/avatar?ids=-7,42"
        image = await self.client.get(url)
        self.assertEqual(image.status_code, 200)
        self.assertIn(b'name="42"; filename="image"', await image.get_data())
        self.assertNotIn(b'name="-7"', await image.get_data())
        self.assertIn(b"secondary photo", await image.get_data())
        self.assertEqual(image.headers["Cache-Control"], "private, no-cache")
        headers = {"If-None-Match": image.headers["ETag"]}
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 304)
        self.adapter.get_chat_avatar.assert_not_called()
        other.get_chat_avatar.reset_mock()
        for ids in ("1,2,3,4,5", "1,1", "0", "9999999999999999999", "2,x"):
            self.assertEqual(
                (
                    await self.client.get(f"/accounts/2/media/images/avatar?ids={ids}")
                ).status_code,
                400,
            )
        other.get_chat_avatar.assert_not_called()

        def retire(_):
            other._retired = True
            return b"retired photo"

        other.get_chat_avatar.side_effect = retire
        retired = await self.client.get(url, headers=headers)
        self.assertEqual(retired.status_code, 409)
        self.assertNotIn(b"photo", await retired.get_data())

    async def test_combined_feed_image_scope_changes_with_account(self):
        other = self.add_second_account()

        async def scopes(path):
            page = await self.client.get(path)
            html = await page.get_data(as_text=True)
            return json.loads(html.split("data-image-accounts='")[1].split("'")[0])

        feed = await scopes("/accounts/all")
        fragment_url = "/accounts/all?fragment=1"
        self.assertEqual(await scopes(fragment_url), feed)
        other.account_token = "replacement"
        fresh = await scopes(fragment_url)
        self.assertNotEqual(fresh["/accounts/2"], feed["/accounts/2"])
        url = "/accounts/2/media/images/avatar?ids=42"
        headers = {
            "Accept": "application/x-ndjson",
            "X-Image-Scope": feed["/accounts/2"],
        }
        self.assertEqual((await self.client.get(url, headers=headers)).status_code, 409)
        other.get_chat_avatar.assert_not_called()
        headers["X-Image-Scope"] = fresh["/accounts/2"]
        response = await self.client.get(url, headers=headers)
        self.assertEqual(
            json.loads(await response.get_data()),
            ["42", "image/jpeg", "c2Vjb25kLWF2YXRhcg=="],
        )

    async def test_queued_read_survives_unrelated_changes_but_not_rule_removal(self):
        run_migrations(self.isolated_app().root_path)
        path = get_settings().DB_PATH
        users = self.app.user_repo = SqliteUserRepository(path)
        await users.create_user(self.user)
        rules = SqliteRuleRepository(path, user_id=1)
        await rules.set_scope(-7, None, RuleType.AUTOREAD, True)
        self.adapter.mark_automatic_as_read = AsyncMock(return_value=True)
        service = RuleService(rules, None, self.adapter, users)
        message = Message(8, "News", datetime.now(timezone.utc), "Sender", False)
        await service.handle_new_message_event(
            SystemEvent("message", "News", "Group", chat_id=-7, message_model=message)
        )
        validate = self.adapter.mark_automatic_as_read.await_args.args[3]
        await rules.observe_dialogs(42, {-7: "Group"})
        self.assertTrue(await validate())
        response = await self.client.patch(
            "/accounts/1/api/settings",
            headers=self.headers("current"),
            json={"auto_install_video_packs": False},
        )
        self.assertEqual(response.status_code, 200)
        self.assertTrue(await validate())
        await rules.set_scope(-7, None, RuleType.AUTOREAD, False)
        self.assertFalse(await validate())

    async def test_failed_dialog_discovery_recovers_without_opening_the_ui(self):
        app = await self.saved_account_app()
        account = app.accounts[1]
        adapter = account.tg_adapter
        service = account.rule_service
        await service.set_rule(7, None, RuleType.AUTOREAD, True)
        adapter.is_connected = lambda: True
        adapter._self_id = 42
        user = types.User(7, first_name="Peer", access_hash=123)
        dialog = SimpleNamespace(
            id=7,
            name="Peer",
            is_user=True,
            entity=user,
            pinned=False,
            message=None,
            peer=types.PeerUser(7),
            unread_count=1,
            top_message=19,
            read_inbox_max_id=18,
        )
        client = AsyncMock(
            return_value=SimpleNamespace(dialogs=[dialog], chats=[], users=[user])
        )
        client.is_connected = lambda: False
        client.get_dialogs.side_effect = [ConnectionError(), [dialog]]
        adapter.client = client

        async def resolve(peer):
            if client.get_dialogs.await_count < 2:
                raise ValueError("Peer not cached")
            return types.InputPeerUser(peer.user_id, user.access_hash)

        async def queue_read(chat_id, topic_id, max_id, validate, _, **kwargs):
            self.assertTrue(await validate())
            account.shutdown_event.set()
            return True

        client.get_input_entity.side_effect = resolve
        adapter.mark_automatic_as_read = AsyncMock(side_effect=queue_read)
        with patch("src.infrastructure.maintenance.TELEGRAM_RECOVERY_INTERVAL", 0):
            async with asyncio.timeout(3):
                await job_telegram_recovery(
                    service,
                    app.user_repo,
                    account.shutdown_event,
                    1,
                    account.schedule_startup_scan,
                )
        self.assertEqual(adapter.client.get_dialogs.await_count, 2)
        self.assertEqual(
            adapter.mark_automatic_as_read.await_args.args[:3], (7, None, 19)
        )

    async def test_disconnect_during_reconciliation_does_not_stop_recovery(self):
        shutdown = asyncio.Event()
        adapter = self.adapter
        adapter._source_session_string = self.user.session_string
        adapter.connected = True
        adapter.is_connected = lambda: adapter.connected

        async def reconnect(*, is_current):
            self.assertTrue(is_current())
            adapter.connected = True

        async def reconcile(current):
            if service.reconcile_autoread.await_count == 1:
                current.connected = False
                reply = asyncio.get_running_loop().create_future()
                reply.cancel()
                await reply
            shutdown.set()

        adapter.connect = AsyncMock(side_effect=reconnect)
        service = SimpleNamespace(
            chat_repo=adapter, reconcile_autoread=AsyncMock(side_effect=reconcile)
        )
        with patch("src.infrastructure.maintenance.TELEGRAM_RECOVERY_INTERVAL", 0):
            async with asyncio.timeout(2):
                await job_telegram_recovery(
                    service, self.app.user_repo, shutdown, 1, MagicMock()
                )
        adapter.connect.assert_awaited_once()
        self.assertEqual(service.reconcile_autoread.await_count, 2)

    async def test_reconnect_discards_history_cached_before_the_gap(self):
        adapter = TelethonAdapter(None, 1, "fixture")
        self.addAsyncCleanup(adapter.disconnect)
        interactor = ChatInteractor(adapter, None)
        adapter.event_sink = interactor.handle_event
        connected = False

        async def connect():
            nonlocal connected
            connected = True

        adapter.client.is_connected = lambda: connected
        adapter.client.connect = connect
        adapter.client.disconnect = AsyncMock()
        adapter.client.get_me = AsyncMock(return_value=SimpleNamespace(id=42))
        adapter.get_messages = AsyncMock(return_value=[])
        await adapter.connect()
        await interactor.get_chat_messages(7)
        revision = interactor.transcript_revision(7, None)
        connected = False
        message = Message(8, "News", datetime.now(timezone.utc), "Sender", False)
        adapter.get_messages.return_value = [message]
        await adapter.connect()
        self.assertNotEqual(interactor.transcript_revision(7, None), revision)
        self.assertEqual(await interactor.get_chat_messages(7), [message])

        revision = interactor.transcript_revision(7, None)
        adapter.get_messages.return_value = []
        await adapter.client._sender._auto_reconnect_callback()
        self.assertEqual(await interactor.get_chat_messages(7), [])
        self.assertNotEqual(interactor.transcript_revision(7, None), revision)

    async def test_secondary_account_reconciles_its_autoread_rules(self):
        adapter = SimpleNamespace(
            _retired=False,
            is_connected=lambda: True,
            get_all_unread_chats=AsyncMock(return_value=[]),
        )
        rule_repo = SimpleNamespace(
            user_id=2, get_all=AsyncMock(return_value=[Rule(user_id=2, chat_id=7)])
        )
        service = RuleService(rule_repo, None, adapter, None)

        await service.reconcile_autoread(adapter)

        adapter.get_all_unread_chats.assert_awaited_once_with([7])

    async def test_startup_and_recovery_share_explicit_scopes_without_widening_writes(
        self,
    ):
        app = self.isolated_app()
        run_migrations(app.root_path)
        path = get_settings().DB_PATH
        users = SqliteUserRepository(path)
        await users.create_user(
            User(id=2, telegram_id=42, autoread_service_messages=True)
        )
        rules = SqliteRuleRepository(path, user_id=2)
        await rules.set_scope(-7, 3, RuleType.AUTOREAD, True)
        now = datetime.now(timezone.utc)
        service_message = Message(10, "Joined", now, "Fixture", False, is_service=True)
        forum = Chat(-7, "Forum", 3, ChatType.FORUM)
        topic = Chat(3, "Watched", 1, ChatType.TOPIC, last_message_id=19)
        group = Chat(
            -8, "One unread", 1, ChatType.GROUP, unread_message=service_message
        )
        backlog = Chat(-9, "Two unread", 2, ChatType.GROUP)
        scans = []
        reads = []

        async def unread(ids):
            scans.append(ids)
            return [forum, group, backlog] if ids is None else [forum]

        async def queue_read(
            chat_id, topic_id, max_id, validate, _, *, selective, **names
        ):
            self.assertTrue(await validate())
            reads.append((chat_id, topic_id, max_id, selective))
            return True

        adapter = SimpleNamespace(
            _retired=False,
            is_connected=lambda: True,
            get_all_unread_chats=unread,
            get_unread_topics=AsyncMock(return_value=[topic]),
            mark_automatic_as_read=queue_read,
        )
        service = RuleService(rules, None, adapter, users)
        await service.run_startup_scan(adapter)
        self.assertEqual(reads, [(-7, 3, 19, False), (-8, None, 10, True)])
        reads.clear()
        await service.reconcile_autoread(adapter)
        self.assertEqual(reads, [(-7, 3, 19, False)])
        self.assertEqual(scans, [None, [-7]])
        self.assertEqual(
            [call.args for call in adapter.get_unread_topics.await_args_list],
            [(-7, [3]), (-7, [3])],
        )
        manual = RuleService(rules, None, adapter, users, manual_only=True)
        reads.clear()
        scans.clear()
        await manual.run_startup_scan(adapter)
        await manual.reconcile_autoread(adapter)
        await manual.handle_new_message_event(
            SystemEvent(
                "message",
                "Joined",
                "One unread",
                chat_id=-8,
                message_model=service_message,
                scope_known=True,
            )
        )
        self.assertEqual((scans, reads), ([], []))
