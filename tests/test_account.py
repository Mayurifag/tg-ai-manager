import gzip
import json
import os
import unittest
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from quart import jsonify
from telethon.errors import FloodWaitError

from src.adapters.telegram import TelethonAdapter
from src.application.interactors import CHAT_PAGE_SIZE, ChatInteractor
from src.config import get_settings
from src.domain.models import Chat, ChatType, SystemEvent
from src.rules.models import Rule
from src.rules.service import RuleService
from src.users.models import User
from src.web import create_app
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
        self.app.tg_adapter = self.adapter
        self.app.chat_interactor = ChatInteractor(self.adapter, None)
        self.user = User(username="@example", session_string="fixture", telegram_id=42)
        self.app.user_repo = SimpleNamespace(get_user=AsyncMock(return_value=self.user))
        self.client = self.app.test_client()

    @staticmethod
    def headers(token):
        return {"X-Requested-With": "XMLHttpRequest", "X-Account-Token": token}

    async def test_stale_page_cannot_read_or_reset_replacement_account(self):
        for path in ("/api/chat/42/read", "/api/settings/reset"):
            body = {"intent": "forget-saved"} if path.endswith("/reset") else {}
            result = await self.client.post(
                path, headers=self.headers("old"), json=body
            )
            self.assertEqual(result.status_code, 409)
        self.adapter.mark_as_read.assert_not_called()
        result = await self.client.post(
            "/api/chat/42/read", headers=self.headers("current"), json={}
        )
        self.assertEqual(result.status_code, 202)
        self.adapter.mark_as_read.assert_awaited_once()

    async def test_stale_page_cannot_subscribe_to_replacement_account(self):
        result = await self.client.get(
            "/api/events/stream?account=old", headers={"Accept": "text/event-stream"}
        )
        self.assertIn(b"account_changed", await result.get_data())
        self.assertEqual(self.app.events.client_count, 0)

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

    async def test_failed_qr_replacement_returns_token_only_to_initiating_page(self):
        app = self.isolated_app()
        async with app.test_app() as running:
            client = running.test_client()
            await app.user_repo.create_user(self.user)
            app.saved_account_labels[1] = self.user.username
            original = app.tg_adapter.account_token
            page = await client.get("/login")
            login_html = await page.get_data(as_text=True)
            self.assertIn(f'data-account="{original}"', login_html)
            self.assertNotIn("Back to all accounts", login_html)
            with patch.object(
                TelethonAdapter,
                "start_qr_login",
                side_effect=FloodWaitError(None, capture=7),
            ):
                failed = await client.post(
                    "/api/auth/qr/start", headers=self.headers(original)
                )
            self.assertEqual(failed.status_code, 429)
            self.assertEqual(failed.headers["Retry-After"], "7")
            token = failed.headers.get("X-Account-Token")
            self.assertEqual(token, app.tg_adapter.account_token)
            self.assertNotEqual(token, original)
            forget = {"intent": "forget-saved"}
            for path, body in (
                ("/api/auth/qr/start", {}),
                ("/api/settings/reset", forget),
            ):
                stale = await client.post(
                    path, headers=self.headers(original), json=body
                )
                self.assertEqual(stale.status_code, 409)
                self.assertNotIn("X-Account-Token", stale.headers)
            self.assertIsNotNone(await app.user_repo.get_user(1))
            result = await client.post(
                "/api/settings/reset", headers=self.headers(token), json=forget
            )
            self.assertEqual(result.status_code, 200)
            self.assertIsNone(await app.user_repo.get_user(1))

    async def test_cancel_after_login_preserves_saved_account_and_rules(self):
        app = self.isolated_app()
        async with app.test_app() as running:
            client = running.test_client()
            await client.get("/accounts/add")
            account_id = app.pending_account_id
            account = app.accounts[account_id]
            self.assertIsNot(account.brief_ai_lock, app.brief_ai_lock)
            adapter = account.tg_adapter
            headers = self.headers(adapter.account_token)
            base = f"/accounts/{account_id}/api"
            adapter._login_attempt_id = "attempt"
            adapter._qr_status = "authorized"
            adapter.self_profile = SimpleNamespace(id=42, username="example")
            with (
                patch.object(adapter, "get_session_string", return_value="fixture"),
                patch.object(adapter, "activate_login"),
                patch("src.web.routes.auth.start_account_jobs"),
            ):
                login = await client.get(f"{base}/auth/qr/status?attempt_id=attempt")
            self.assertEqual(await login.get_json(), {"status": "authorized"})
            self.assertIsNone(app.pending_account_id)
            rules = account.rule_service.rule_repo
            saved = await rules.set_scope(Rule(user_id=account_id, chat_id=7), True)
            await client.get("/accounts/add")
            pending = app.accounts[app.pending_account_id]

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
            account_token="new-attempt",
            start_qr_login=AsyncMock(return_value="fixture-qr"),
        )

        async def replace(**_):
            self.app.tg_adapter = new_adapter

        with patch("src.web.routes.auth.reload_tg_adapter", replace):
            result = await self.client.post(
                "/api/auth/qr/start", headers=self.headers("current"), json={}
            )
        self.assertEqual(result.status_code, 200, await result.get_data())
        self.assertEqual(new_adapter._expected_login_account_id, 42)
        self.assertEqual((await result.get_json())["account_token"], "new-attempt")

    async def test_sidebar_profile(self):
        self.app.saved_account_labels = {1: self.user.username}
        self.adapter.stickers = SimpleNamespace(
            check=lambda: None, prefetch=lambda: None, cached_summaries=lambda: None
        )
        page = await self.client.get("/stickers")
        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        for content in ("Example Person", "@example", "/media/avatar/42"):
            self.assertIn(content, html)
        self.assertIn('class="account-nav-avatar"', html)
        self.assertNotIn('aria-label="All accounts"', html)
        image = await self.client.get("/media/avatar/42")
        self.assertEqual(image.status_code, 200)
        self.assertEqual(await image.get_data(), b"avatar")
        self.assertEqual(image.headers["Cache-Control"], "private, no-cache")
        conditional = {"If-None-Match": image.headers["ETag"]}
        cached = await self.client.get("/media/avatar/42", headers=conditional)
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(await cached.get_data(), b"")
        self.adapter.get_chat_avatar.return_value = b"changed"
        changed = await self.client.get("/media/avatar/42", headers=conditional)
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(await changed.get_data(), b"changed")
        self.adapter.get_chat_avatar.return_value = None
        missing = await self.client.get("/media/avatar/42", headers=conditional)
        self.assertEqual(missing.status_code, 404)
        self.assertEqual(missing.headers["Cache-Control"], "no-store")

    async def test_settings_uses_the_global_gemini_configuration(self):
        config = SimpleNamespace(
            RULES_SYNC_URL=None,
            GEMINI_API_KEY="test-key",
            GEMINI_MODEL="global-model",
        )
        with patch("src.web.routes.settings.get_settings", return_value=config):
            page = await self.client.get("/settings")
            rejected_key = await self.client.patch(
                "/api/settings",
                headers=self.headers("current"),
                json={"ai_api_key": "per-account-key"},
            )
            rejected_model = await self.client.patch(
                "/api/settings",
                headers=self.headers("current"),
                json={"ai_model": "per-account-model"},
            )

        html = await page.get_data(as_text=True)
        self.assertEqual(page.status_code, 200)
        self.assertIn("Configured for all accounts", html)
        self.assertIn("global-model", html)
        self.assertNotIn("Edit AI API Key", html)
        self.assertNotIn("Edit AI Model", html)
        self.assertEqual(rejected_key.status_code, 400)
        self.assertEqual(rejected_model.status_code, 400)

    async def test_rule_service_uses_the_global_gemini_configuration(self):
        classifier = object()
        user = User(
            ai_prompt="test-prompt",
        )
        with patch(
            "src.rules.service.GeminiClassifier", return_value=classifier
        ) as factory:
            service = RuleService(
                None,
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

    async def test_rule_import_requires_explicit_confirmation(self):
        with patch("src.web.routes.settings.import_rules_from_remote") as importer:
            result = await self.client.post(
                "/api/rules/import",
                headers=self.headers("current"),
                json={"replace": 1},
            )
        self.assertEqual(result.status_code, 400)
        importer.assert_not_called()

    async def test_unscoped_export_selects_one_secondary_and_rejects_ambiguity(self):
        def account(account_id):
            return SimpleNamespace(
                account_id=account_id,
                tg_adapter=SimpleNamespace(
                    _retired=False,
                    display_name=f"Account {account_id}",
                    is_connected=lambda: False,
                ),
                rule_service=SimpleNamespace(
                    rule_repo=SimpleNamespace(get_all=AsyncMock(return_value=[]))
                ),
            )

        self.app.accounts[2] = account(2)
        self.app.saved_account_labels = {2: "@second"}
        token = "x" * 32
        with patch(
            "src.web.routes.settings.get_settings",
            return_value=SimpleNamespace(RULES_EXPORT_TOKEN=token),
        ):
            selected = await self.client.get(
                "/api/rules/export", headers={"Authorization": f"Bearer {token}"}
            )
            self.app.accounts[3] = account(3)
            self.app.saved_account_labels[3] = "@third"
            result = await self.client.get(
                "/api/rules/export", headers={"Authorization": f"Bearer {token}"}
            )
        self.assertEqual(selected.status_code, 200)
        self.assertEqual(result.status_code, 409)
        self.assertIn("account-specific", (await result.get_json())["error"])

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
                "/api/rules/export", headers={"Authorization": f"Bearer {token}"}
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
                "/api/rules/export", headers={"Authorization": f"Bearer {token}"}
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
            ("", "Example Person", 42),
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
        page = await self.client.get("/")
        self.assertEqual(page.location, "/login")
        del self.app.saved_account_labels[1]
        page = await self.client.get("/")
        self.assertEqual(page.location, "/accounts/all")

    async def test_navigation_shows_recent_rows_while_fragment_fetches_current_rows(
        self,
    ):
        self.add_second_account()
        await self.client.get("/")
        await self.app.chat_interactor.handle_event(
            SystemEvent("message", "Fixture update", "Fixture", chat_id=42)
        )
        self.adapter.get_chats.return_value = [
            Chat(43, "Updated row", 1, ChatType.USER)
        ]
        for path in ("/", "/accounts/all"):
            page = await self.client.get(path)
            html = await page.get_data(as_text=True)
            self.assertIn("Newer read", html)
            self.assertIn("data-stale", html)
        self.assertEqual(self.adapter.get_chats.await_count, 1)
        fresh = await self.client.get("/api/chats?prefetch=0")
        self.assertIn("Updated row", (await fresh.get_json())["html"])
        self.assertNotIn(
            "data-stale", await (await self.client.get("/")).get_data(as_text=True)
        )

    async def test_combined_feed_marks_the_next_page_without_pagination_links(self):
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

        next_page = await self.client.get("/accounts/all?page=2&fragment=1")
        next_html = await next_page.get_data(as_text=True)
        self.assertEqual(next_html.count('class="chat-card-wrapper"'), 1)
        self.assertIn('title="Chat 21"', next_html)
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

    async def test_all_accounts_redirects_when_only_one_account_is_saved(self):
        self.app.saved_account_labels = {1: "@example"}

        page = await self.client.get("/accounts/all")
        self.assertEqual(page.status_code, 302)
        self.assertEqual(page.location, "/")

        fragment = await self.client.get("/accounts/all?fragment=1")
        self.assertEqual(fragment.status_code, 204)
        self.assertEqual(fragment.headers["X-Account-Redirect"], "/")

        self.add_second_account()
        self.app.saved_account_labels = {2: "@secondary"}
        page = await self.client.get("/accounts/all")
        self.assertEqual(page.location, "/accounts/2/")
        fragment = await self.client.get("/accounts/all?fragment=1")
        self.assertEqual(fragment.status_code, 204)
        self.assertEqual(fragment.headers["X-Account-Redirect"], "/accounts/2/")

    async def test_combined_feed_discards_a_retired_account_response(self):
        other = self.add_second_account()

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

    async def test_health_discards_a_retired_account_response(self):
        self.adapter._source_session_string = "fixture"
        self.adapter._login_attempt_id = None
        self.adapter._login_finalized = True
        self.adapter._self_id = 42
        self.adapter.client = SimpleNamespace(reconnect_count=0)
        self.adapter._write_queue = SimpleNamespace(
            queue_size=lambda: 0, is_running=lambda: True
        )
        self.app.event_bus = SimpleNamespace(_subscribers=[])

        def retire_during_response(payload):
            response = jsonify(payload)
            self.adapter._retired = True
            return response

        with (
            patch(
                "src.web.routes.health._check_sqlite",
                AsyncMock(return_value=True),
            ),
            patch(
                "src.web.routes.health._check_valkey",
                AsyncMock(return_value=True),
            ),
            patch(
                "src.web.routes.health._check_account",
                AsyncMock(return_value=(True, True)),
            ),
            patch(
                "src.web.routes.health.jsonify",
                side_effect=retire_during_response,
            ),
        ):
            result = await self.client.get("/api/health")

        self.assertEqual(result.status_code, 409)
        self.assertNotIn('"status":"ok"', await result.get_data(as_text=True))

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

    async def test_secondary_account_reconciles_its_autoread_rules(self):
        adapter = SimpleNamespace(
            _retired=False,
            is_connected=lambda: True,
            get_all_unread_chats=AsyncMock(return_value=[]),
        )
        rule_repo = SimpleNamespace(
            get_all=AsyncMock(return_value=[Rule(user_id=2, chat_id=7)])
        )
        service = RuleService(rule_repo, None, adapter, None, user_id=2)

        await service.reconcile_autoread(adapter)

        adapter.get_all_unread_chats.assert_awaited_once_with([7])
