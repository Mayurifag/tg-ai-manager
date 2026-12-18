import asyncio
from contextlib import contextmanager
import json
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx2
from alembic import command
from alembic.config import Config
from google.genai.errors import APIError
from telethon import errors, types

from src.adapters.telegram.brief_history import BriefHistory
from src.application.interactors import ChatInteractor
from src.brief.extraction import Evidence, Fact
from src.brief.scan import BriefScans
from src.brief.store import BriefStore
from src.domain.models import Chat, ChatType, Message
from src.infrastructure.logging import get_logger
from src.infrastructure.tasks import BackgroundTasks
from src.web import create_app, run_migrations
from src.web.events import EventBroadcaster

NOW = datetime.now(UTC)
PEER = 42


def telegram_message(id, text, peer=PEER):
    return types.Message(id, types.PeerUser(peer), date=NOW, message=text)


def claim(message, *, slot="city", value="lyon", kind="asserted", **fields):
    return {
        "section": "person",
        "subject": "peer",
        "slot": slot,
        "value_key": value,
        "kind": kind,
        "owner": None,
        "text": message["text"],
        "expires_on": None,
        "sources": [{"msg_id": message["id"], "quote": message["text"]}],
        "replaces": [],
        "replaces_in_chunk": [],
        "profile_value": None,
        **fields,
    }


class FixtureTelegram:
    def __init__(self):
        self.messages = {}
        self.pages = []

    async def get_input_entity(self, peer):
        return types.InputPeerUser(peer, 1)

    async def get_entity(self, peer):
        return types.User(peer.user_id)

    async def get_messages(
        self, peer, *, ids=None, offset_id=0, min_id=0, max_id=0, reverse=False, limit=0
    ):
        if ids is not None:
            return [self.messages.get(id) for id in ids]
        if reverse:
            self.pages.append(min_id)
        return [
            message
            for id, message in sorted(self.messages.items(), reverse=not reverse)
            if message.peer_id.user_id == peer.user_id
            and min_id < id
            and (not max_id or id < max_id)
            and (not offset_id or id < offset_id)
        ][:limit]


class PrivateBrief(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = self.enterContext(TemporaryDirectory())
        db_path = str(Path(temp) / "test.db")
        with patch(
            "src.config.get_settings",
            return_value=SimpleNamespace(DB_PATH=db_path, TG_API_HASH="fixture"),
        ):
            run_migrations(str(Path(__file__).resolve().parents[1]))
        self.app = app = create_app()
        app.before_serving_funcs.clear()
        app.after_serving_funcs.clear()
        app.brief_store = BriefStore(db_path, api_hash="fixture")
        app.user_repo = SimpleNamespace(get_user=self.get_user)
        self.account = app.accounts[1] = SimpleNamespace(
            account_id=1,
            brief_store=app.brief_store,
            user_repo=app.user_repo,
            brief_scans=BriefScans(),
            brief_ai_lock=asyncio.Lock(),
            brief_ai_retry={},
            login_lock=app.login_lock,
            shutdown_event=asyncio.Event(),
            _account_transition_depth=0,
            _account_transition_revision=0,
            events=EventBroadcaster(prefix="/accounts/1"),
            managed_tasks=BackgroundTasks(get_logger(__name__)),
            rule_service=SimpleNamespace(
                rule_repo=SimpleNamespace(get_effective_rules=self.empty_rules),
                openai_api_key=None,
                gemini_api_key="test-key",
                gemini_model="global-model",
            ),
        )
        self.addAsyncCleanup(self.account.managed_tasks.shutdown)
        self.telegram = FixtureTelegram()
        self.set_account(1)
        self.client = app.test_client()
        self.gemini_factory = self.enterContext(
            patch("src.web.routes.brief.GeminiJSON", return_value=self)
        )
        self.enterContext(
            patch(
                "src.web.routes.brief.get_settings",
                return_value=SimpleNamespace(
                    GEMINI_API_KEY="test-key",
                    GEMINI_MODEL="global-model",
                ),
            )
        )
        self.enterContext(
            patch("src.brief.drafts.prompt", side_effect=lambda name: name)
        )
        self.enterContext(
            patch("src.brief.extraction.prompt", side_effect=lambda name: name)
        )
        self.enterContext(patch("src.brief.scan.PAGE_SIZE", 1))
        self.enterContext(patch("src.brief.scan.PAGE_INTERVAL", 0))

    def set_account(self, id):
        async def open_history(peer, check, check_cooldown):
            return await BriefHistory.open(self.telegram, peer, check, check_cooldown)

        account = self.account
        account.tg_adapter = SimpleNamespace(
            verified_account_id=id,
            account_token=f"account-{id}",
            is_connected=lambda: True,
            open_brief_history=open_history,
            get_chat=self.get_chat,
            get_messages=self.get_transcript,
            display_name="Fixture",
            profile_avatar_id=None,
        )
        account.chat_interactor = ChatInteractor(account.tg_adapter, None)

    @staticmethod
    async def get_chat(id):
        return Chat(id, "Fixture Peer", 0, ChatType.USER, is_human_private=True)

    async def get_transcript(self, id, *, topic_id, offset_id):
        return [
            Message(m.id, m.message, m.date, "Fixture Peer", False)
            for m in sorted(self.telegram.messages.values(), key=lambda m: -m.id)
            if m.peer_id.user_id == id
        ]

    @staticmethod
    async def empty_rules(*args):
        return {}

    async def get_user(self, _):
        return SimpleNamespace(
            telegram_id=self.account.tg_adapter.verified_account_id,
        )

    async def test_scan_uses_the_global_gemini_configuration(self):
        self.telegram.messages[10] = telegram_message(10, "No durable fact")

        async def respond(_):
            return []

        self.respond = respond
        await self.scan()
        self.gemini_factory.assert_called_with(
            "test-key", "global-model", timeout_ms=25_000
        )

    async def generate_json(
        self, text, instruction, schema, *, max_tokens, json_schema=False
    ):
        return await self.respond(text)

    async def close(self):
        pass

    async def test_polish_sends_only_one_transcript_and_rejects_price_changes(self):
        self.enterContext(patch("src.web.routes.chat.prompt", return_value="polish"))
        original = "Ну, смета полная будет стоить 40 000 рублей."
        polished = "Полная смета будет стоить 40 000 рублей."
        payloads = []

        async def respond(payload):
            payloads.append(payload)
            return {"text": polished}

        self.respond = respond

        async def polish(text, **extra):
            return await self.client.post(
                "/accounts/1/api/voice/polish",
                headers={
                    "X-Account-Token": self.account.tg_adapter.account_token,
                    "X-Requested-With": "XMLHttpRequest",
                },
                json={"text": text, **extra},
            )

        self.assertEqual((await polish(original, history=["private"])).status_code, 400)
        self.assertEqual((await polish(" ")).status_code, 400)
        self.assertEqual((await polish("x" * 8001)).status_code, 400)
        response = await polish(original)
        self.assertEqual(await response.get_json(), {"text": polished})
        self.assertEqual(payloads, [{"transcript": original}])
        polished = polished.replace("40 000", "80 000")
        response = await polish(original)
        self.assertEqual(response.status_code, 502)
        self.assertNotIn("text", await response.get_json())

    async def api(self, path, *, body=None, status=200, token=None, peer=PEER):
        response = await self.client.open(
            f"/accounts/1/api/chat/{peer}/brief" + path,
            method="GET" if body is None else "POST",
            headers={
                "X-Account-Token": token or self.account.tg_adapter.account_token,
                "X-Requested-With": "XMLHttpRequest",
            },
            json=body,
        )
        self.assertEqual(
            response.status_code, status, await response.get_data(as_text=True)
        )
        return await response.get_json()

    async def scan(self):
        await self.api("/scan", body={}, status=202)
        async with asyncio.timeout(3):
            while (result := await self.api("/memory"))["running"]:
                await asyncio.sleep(0.01)
        return result

    async def test_scan_events_notify_only_this_chat_at_start_and_after_checkpoint(
        self,
    ):
        same_chat = self.account.events.subscribe(PEER)
        other_chat = self.account.events.subscribe(99)
        topic = self.account.events.subscribe(PEER, topic_id=1)
        self.telegram.messages[10] = telegram_message(10, "I live in Lyon")
        release = asyncio.Event()

        async def respond(payload):
            await release.wait()
            return [claim(payload["new_messages"][0])]

        self.respond = respond
        async with asyncio.timeout(3):
            await self.api("/scan", body={}, status=202)
            self.assertEqual(
                json.loads(await same_chat.queue.get()), {"type": "brief_scan_changed"}
            )
            running = await self.api("/memory")
            self.assertTrue(running["running"])
            self.assertEqual(running["facts"], [])
            release.set()
            self.assertEqual(
                json.loads(await same_chat.queue.get()), {"type": "brief_scan_changed"}
            )

        completed = await self.api("/memory")
        self.assertFalse(completed["running"])
        self.assertEqual(completed["scan"]["cursor"], 10)
        self.assertEqual(
            [fact["text"] for fact in completed["facts"]], ["I live in Lyon"]
        )
        self.assertTrue(other_chat.queue.empty())
        self.assertTrue(topic.queue.empty())

    async def test_update_sends_only_matching_prior_facts_to_gemini(self):
        self.telegram.messages[10] = telegram_message(10, "I live in Lyon")
        self.telegram.messages[20] = telegram_message(20, "I read about violins")
        requests = {}

        async def respond(payload):
            (message,) = payload["new_messages"]
            requests[message["id"]] = payload
            if message["id"] == 10:
                return [claim(message)]
            if message["id"] == 20:
                return [claim(message, slot="hobby", value="violins")]
            return []

        self.respond = respond
        self.assertEqual(len((await self.scan())["facts"]), 2)
        self.telegram.messages.clear()
        excerpt = "coffee " * 128 + "now "
        self.assertEqual(len(excerpt), 900)
        self.telegram.messages[20] = telegram_message(20, excerpt + "Lyon")
        self.telegram.messages[30] = telegram_message(30, "How about coffee tomorrow?")
        self.telegram.messages[40] = telegram_message(40, "Visiting Lyon soon?")
        self.telegram.messages[50] = telegram_message(50, "See you then!")
        self.assertEqual((await self.scan())["scan"]["cursor"], 50)
        self.assertEqual(
            [m["text"] for m in requests[30]["earlier_context"]], [excerpt]
        )
        self.assertEqual(requests[30]["prior_facts"], [])
        for message_id in (40, 50):
            self.assertEqual(
                [fact["text"] for fact in requests[message_id]["prior_facts"]],
                ["I live in Lyon"],
            )

    async def test_explicit_change_receives_prior_fact_after_context_moves_on(self):
        self.telegram.messages[10] = telegram_message(10, "I live in Lyon")
        change_prior = []

        async def respond(payload):
            (message,) = payload["new_messages"]
            if message["id"] == 10:
                return [claim(message)]
            if message["id"] == 70:
                change_prior.extend(payload["prior_facts"])
                replacements = [change_prior[0]["id"]] if change_prior else []
                return [claim(message, value="paris", replaces=replacements)]
            return []

        self.respond = respond
        await self.scan()
        for message_id in range(20, 70, 10):
            self.telegram.messages[message_id] = telegram_message(
                message_id, f"Unrelated message {message_id}"
            )
        self.telegram.messages[70] = telegram_message(70, "I moved to Paris")

        updated = await self.scan()

        self.assertEqual([fact["text"] for fact in change_prior], ["I live in Lyon"])
        current = next(
            fact for fact in updated["facts"] if fact["text"].endswith("Paris")
        )
        archive = await self.api("/archive")
        previous = next(
            fact for fact in archive["facts"] if fact["text"].endswith("Lyon")
        )
        self.assertEqual(previous["superseded_by"], current["id"])

    async def test_removing_a_prior_fact_pauses_the_chunk_before_retry_or_commit(self):
        self.enterContext(patch("src.brief.extraction.SERVER_RETRY_DELAYS", (0,)))
        for outcome in ("timeout", "server", "invalid", "success"):
            with self.subTest(outcome=outcome):
                await self.api("/clear", body={})
                self.telegram.messages = {10: telegram_message(10, "I live in Lyon")}
                started, release = asyncio.Event(), asyncio.Event()
                requests = []

                async def respond(payload):
                    (message,) = payload["new_messages"]
                    if message["id"] == 10:
                        return [claim(message)]
                    requests.append([row["text"] for row in payload["prior_facts"]])
                    if len(requests) == 1:
                        started.set()
                        await release.wait()
                        if outcome == "timeout":
                            raise httpx2.ReadTimeout("timeout")
                        if outcome == "server":
                            raise APIError(503, {})
                        if outcome == "invalid":
                            return [None]
                    return [claim(message, value="paris")]

                self.respond = respond
                (fact,) = (await self.scan())["facts"]
                self.telegram.messages = {20: telegram_message(20, "I moved to Paris")}
                async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                    pending = group.create_task(self.scan())
                    await started.wait()
                    await self.api(f"/fact/{fact['id']}", body={"action": "remove"})
                    release.set()

                paused = pending.result()
                self.assertEqual(requests, [["I live in Lyon"]])
                self.assertEqual(paused["facts"], [])
                self.assertEqual(paused["scan"]["cursor"], 10)
                self.assertEqual(paused["scan"]["through_id"], 20)
                self.assertIsNone(paused["scan"]["failure"])
                resumed = await self.scan()
                self.assertEqual(requests, [["I live in Lyon"], []])
                self.assertEqual(resumed["scan"]["cursor"], 20)
                self.assertEqual(resumed["facts"][0]["text"], "I moved to Paris")

    async def test_upgrade_removes_deleted_details_and_preserves_chat_specific_suppression(
        self,
    ):
        root = Path(__file__).resolve().parents[1]
        path = str(Path(self.app.brief_store.db_path).with_name("old.db"))
        store = BriefStore(path, api_hash="fixture")
        with patch(
            "src.config.get_settings",
            return_value=SimpleNamespace(DB_PATH=path, TG_API_HASH="fixture"),
        ):
            config = Config(str(root / "alembic.ini"))
            config.set_main_option("script_location", str(root / "migrations"))
            config.attributes["configure_logging"] = False
            command.upgrade(config, "021_stable_rule_ids")
            with store._connect() as db:
                db.execute("""
                    INSERT INTO brief_facts
                        (id,account_id,peer_id,section,subject,speaker,slot,value_key,kind,text,source_last)
                    VALUES (1,1,42,'person','peer','peer','city','lyon','asserted',NULL,10),
                           (2,1,43,'person','peer','peer','city','lyon','asserted',NULL,11),
                           (3,1,43,'person','peer','peer','city','paris','asserted','Lives in Paris',12)
                """)
            run_migrations(str(root))

        with store._connect() as db:
            self.assertNotIn("lyon", "\n".join(db.iterdump()).lower())
            self.assertEqual(
                db.execute("SELECT text FROM brief_facts").fetchone()[0],
                "Lives in Paris",
            )
            self.assertEqual(
                db.execute(
                    "SELECT COUNT(DISTINCT fingerprint) FROM brief_deletions"
                ).fetchone()[0],
                2,
            )

        self.app.brief_store = self.account.brief_store = store
        self.telegram.messages[20] = telegram_message(20, "I live in Lyon")

        async def respond(payload):
            return [claim(payload["new_messages"][0])]

        self.respond = respond
        self.assertEqual((await self.scan())["facts"], [])
        await self.api("/clear", body={})
        (fact,) = (await self.scan())["facts"]
        self.assertEqual(fact["text"], "I live in Lyon")
        with store._connect() as db:
            self.assertEqual(
                db.execute("SELECT id FROM brief_deletions").fetchone()[0], 2
            )

    async def test_deleted_fact_still_retires_the_fact_that_it_replaces(self):
        self.telegram.messages[10] = telegram_message(10, "I live in Paris")

        async def respond(payload):
            (message,) = payload["new_messages"]
            value = {10: "paris", 20: "lyon", 30: "paris"}[message["id"]]
            replacements = (
                [payload["prior_facts"][0]["id"]] if message["id"] == 30 else []
            )
            return [claim(message, value=value, replaces=replacements)]

        self.respond = respond
        (deleted,) = (await self.scan())["facts"]
        await self.api(f"/fact/{deleted['id']}", body={"action": "remove"})
        with self.app.brief_store._connect() as db:
            self.assertIsNone(db.execute("SELECT * FROM brief_facts").fetchone())
            self.assertIsNone(db.execute("SELECT * FROM brief_evidence").fetchone())
            self.assertNotIn("paris", "\n".join(db.iterdump()).lower())

        self.telegram.messages[20] = telegram_message(20, "I moved to Lyon")
        (current,) = (await self.scan())["facts"]
        self.assertEqual(current["text"], "I moved to Lyon")

        self.telegram.messages[30] = telegram_message(30, "I moved back to Paris")
        self.assertEqual((await self.scan())["facts"], [])
        (previous,) = (await self.api("/archive"))["facts"]
        self.assertEqual(previous["text"], "I moved to Lyon")
        self.assertEqual(previous["superseded_by"], deleted["id"])
        await self.api("/clear", body={})
        self.telegram.messages = {10: telegram_message(10, "I live in Paris")}
        (restored,) = (await self.scan())["facts"]
        self.assertEqual(restored["text"], "I live in Paris")

    async def test_failed_chunk_resumes_and_keeps_original_source(self):
        self.telegram.messages.update(
            {
                10: telegram_message(10, "I live in Lyon"),
                20: telegram_message(20, "Still living in Lyon"),
            }
        )
        fail_second = True

        async def respond(payload):
            (message,) = payload["new_messages"]
            if message["id"] == 20 and fail_second:
                raise ValueError("fixture response rejected")
            if message["id"] == 30:
                return [
                    claim(
                        message,
                        value="paris",
                        profile_value="Paris",
                        replaces=[payload["prior_facts"][0]["id"]],
                    )
                ]
            return [claim(message)]

        self.respond = respond
        partial = await self.scan()
        self.assertEqual(partial["scan"]["cursor"], 10)
        self.assertIsNotNone(partial["scan"]["failure"])
        fail_second = False
        complete = await self.scan()
        self.assertEqual(self.telegram.pages, [0, 10, 10])
        self.assertEqual(complete["scan"]["cursor"], 20)
        self.assertIsNotNone(complete["scan"]["last_success"])
        (fact,) = complete["facts"]
        self.assertEqual(fact["text"], "I live in Lyon")
        self.telegram.messages[10] = telegram_message(10, "Edited message")
        source_path = f"/source/{fact['id']}/10"
        source = await self.api(source_path)
        self.assertEqual(source["current"]["text"], "Edited message")
        self.assertEqual(source["saved"]["quote"], "I live in Lyon")
        self.telegram.messages[10] = telegram_message(10, "Another peer", peer=99)
        source = await self.api(source_path)
        self.assertEqual(source["status"], "unavailable")
        self.assertEqual(source["saved"]["quote"], "I live in Lyon")
        self.assertIsNone(source["current"])
        await self.api("/profile", body={"city": "Lyon"})
        self.telegram.messages[30] = telegram_message(30, "I moved to Paris")
        updated = await self.scan()
        self.assertEqual(self.telegram.pages, [0, 10, 10, 20])
        self.assertEqual(updated["scan"]["cursor"], 30)
        (current,) = updated["facts"]
        archive = await self.api("/archive")
        self.assertEqual(
            [f["text"] for f in archive["facts"]],
            ["I moved to Paris", "I live in Lyon"],
        )
        self.assertEqual(archive["facts"][1]["superseded_by"], current["id"])
        (difference,) = updated["profile_differences"]
        self.assertEqual(difference["value"], "Paris")
        self.assertEqual(difference["link"], current["sources"][0]["link"])
        await self.api("/clear", body={})
        self.assertEqual((await self.api(""))["profile"], {"city": "Lyon"})
        self.assertEqual((await self.api("/archive"))["facts"], [])

    async def test_drafts_before_scan_and_after_account_switch(self):
        self.telegram.messages[10] = telegram_message(10, "Want to try the pool?")
        page = await self.client.get(f"/accounts/1/chat/{PEER}")
        self.assertEqual(page.status_code, 200)
        self.assertIn('id="private-brief"', await page.get_data(as_text=True))
        await self.api("/profile", body={"city": "Private entry"})
        drafts = [
            "Which pool?",
            "I can check prices",
            "Maybe!",
            "Not today",
            "Are you free Saturday?",
        ]
        blocked, release = asyncio.Event(), asyncio.Event()
        wait_for_switch = False

        async def respond(payload):
            self.assertEqual(payload["target"]["id"], 10)
            self.assertNotIn("Private entry", json.dumps(payload))
            if wait_for_switch:
                blocked.set()
                await release.wait()
            return drafts

        self.respond = respond
        self.assertEqual((await self.api("/drafts", body={}))["drafts"], drafts)

        async def guided(payload):
            self.assertEqual(payload["reply_intent"], "Saturday after 6, casual")
            self.assertEqual(payload["target"]["id"], 10)
            return ["Saturday after 6 works!", "I'm free Sat after six"]

        self.respond = guided
        guided_result = await self.api(
            "/drafts", body={"intent": "Saturday after 6, casual"}
        )
        self.assertEqual(len(guided_result["drafts"]), 2)
        await self.api("/drafts", body={"intent": "x" * 501}, status=400)
        await self.api("/drafts", body={"msg_id": 10}, status=400)
        self.respond = respond
        self.assertEqual((await self.api("/memory"))["scan"]["cursor"], 0)
        self.assertEqual(self.telegram.pages, [])
        wait_for_switch = True
        async with asyncio.TaskGroup() as group, asyncio.timeout(3):
            group.create_task(self.api("/drafts", body={}, status=409))
            await blocked.wait()
            self.set_account(2)
            release.set()
        await self.api("", token="account-1", status=409)
        self.assertEqual((await self.api(""))["profile"], {})

    async def test_edited_fact_keeps_its_quote_and_informs_drafts(self):
        self.telegram.messages[10] = telegram_message(10, "I live in Lyon")

        async def extract_city(payload):
            return [claim(payload["new_messages"][0])]

        self.respond = extract_city
        (fact,) = (await self.scan())["facts"]
        await self.api(
            f"/fact/{fact['id']}",
            body={"action": "edit", "value": "I live in Paris"},
        )

        (edited,) = (await self.api("/memory"))["facts"]
        self.assertEqual(edited["text"], "I live in Paris")
        self.assertEqual(edited["correction"], "I live in Paris")
        self.assertEqual(edited["sources"][0]["quote"], "I live in Lyon")
        source = await self.api(f"/source/{fact['id']}/10")
        self.assertEqual(source["saved"]["quote"], "I live in Lyon")

        self.telegram.messages[20] = telegram_message(20, "How is Paris?")

        async def suggest(payload):
            self.assertEqual(payload["current_facts"][0]["fact"], "I live in Paris")
            return ["It's nice", "Pretty good", "I like it", "It's fine", "Great!"]

        self.respond = suggest
        await self.api("/drafts", body={})
        await self.api(
            f"/fact/{fact['id']}",
            body={"action": "edit", "value": "   "},
            status=400,
        )

    async def test_gemini_cooldown_does_not_follow_another_account(self):
        self.telegram.messages[10] = telegram_message(10, "Want to try the pool?")
        calls = 0

        async def respond(_):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise APIError(429, {})
            return ["Which pool?", "Maybe!", "Not today", "What time?", "I'll check."]

        self.respond = respond
        streams = [self.account.events.subscribe(peer) for peer in (PEER, 99)]
        await self.api("/drafts", body={}, status=429)
        await self.api("/drafts", body={}, status=429)
        for stream in streams:
            self.assertEqual(
                json.loads(stream.queue.get_nowait()),
                {"type": "brief_cooldown"},
            )
            self.assertTrue(stream.queue.empty())
        for peer in (PEER, 99):
            memory = await self.api("/memory", peer=peer)
            self.assertIsNone(memory["scan"]["retry_at"])
            self.assertGreater(memory["retry_after"], 0)
        await self.app.brief_store.record_scan_issue(
            (1, 99), "Telegram requested a pause.", 90
        )
        response = await self.client.post(
            "/accounts/1/api/chat/99/brief/scan",
            json={},
            headers={
                "X-Account-Token": self.account.tg_adapter.account_token,
                "X-Requested-With": "XMLHttpRequest",
            },
        )
        self.assertEqual(response.status_code, 429)
        retry_after = int(response.headers["Retry-After"])
        self.assertGreater(retry_after, 60)
        self.assertLessEqual(retry_after, 91)
        self.assertEqual(calls, 1)
        self.set_account(2)
        self.assertEqual((await self.api("/memory"))["retry_after"], 0)
        await self.api("/drafts", body={})
        self.assertEqual(calls, 2)

    async def test_scan_gemini_cooldown_does_not_block_telegram_only_operations(self):
        self.telegram.messages[10] = telegram_message(10, "I live in Lyon")

        async def respond(payload):
            return [claim(payload["new_messages"][0])]

        self.respond = respond
        (fact,) = (await self.scan())["facts"]
        self.telegram.messages[20] = telegram_message(20, "Still in Lyon")

        async def rate_limited(_):
            raise APIError(429, {})

        self.respond = rate_limited
        stopped = await self.scan()
        self.assertEqual(stopped["scan"]["cursor"], 10)
        self.assertGreater(stopped["retry_after"], 0)
        self.assertIsNone(stopped["scan"]["retry_at"])
        await self.api("/scan", body={}, status=429)
        saved = await self.api("/profile", body={"city": "Lyon"})
        self.assertEqual(saved["profile"], {"city": "Lyon"})
        source = await self.api(f"/source/{fact['id']}/10")
        self.assertEqual(source["status"], "available")

    async def test_removing_a_fact_discards_an_inflight_draft_that_used_it(self):
        self.telegram.messages[10] = telegram_message(10, "I live in Lyon")

        async def extract_city(payload):
            return [claim(payload["new_messages"][0])]

        self.respond = extract_city
        (fact,) = (await self.scan())["facts"]
        self.telegram.messages[20] = telegram_message(20, "How is Lyon?")
        started, release = asyncio.Event(), asyncio.Event()

        async def suggest(payload):
            self.assertEqual(payload["current_facts"][0]["fact"], "I live in Lyon")
            started.set()
            await release.wait()
            return ["It's nice", "Pretty good", "I like it", "It's fine", "Great!"]

        self.respond = suggest
        same_chat, other_chat = [
            self.account.events.subscribe(peer) for peer in (PEER, 99)
        ]
        async with asyncio.TaskGroup() as group, asyncio.timeout(3):
            pending = group.create_task(self.api("/drafts", body={}, status=409))
            await started.wait()
            await self.api(f"/fact/{fact['id']}", body={"action": "remove"})
            release.set()
        self.assertEqual(
            pending.result(), {"error": "Saved facts changed. Generate new drafts."}
        )
        self.assertEqual(
            json.loads(same_chat.queue.get_nowait()),
            {"type": "brief_deletion", "fact_id": fact["id"]},
        )
        self.assertTrue(other_chat.queue.empty())
        await self.api(f"/source/{fact['id']}/10", status=404)

    async def test_new_relevant_fact_discards_an_inflight_draft(self):
        self.telegram.messages.update(
            {
                10: telegram_message(10, "I live in Lyon"),
                20: telegram_message(20, "How is Lyon?"),
            }
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def suggest(payload):
            self.assertNotIn("current_facts", payload)
            started.set()
            await release.wait()
            return ["It's nice", "Pretty good", "I like it", "It's fine", "Great!"]

        self.respond = suggest
        async with asyncio.TaskGroup() as group, asyncio.timeout(3):
            pending = group.create_task(self.api("/drafts", body={}, status=409))
            await started.wait()
            await self.app.brief_store.begin_scan((1, PEER), 0, 10)
            await self.app.brief_store.commit_chunk(
                (1, PEER),
                cursor=0,
                through=10,
                end=10,
                count=1,
                prior=[],
                facts=[
                    Fact(
                        "person",
                        "peer",
                        "peer",
                        "city",
                        "lyon",
                        "asserted",
                        None,
                        "I live in Lyon",
                        None,
                        10,
                        (Evidence(10, NOW.isoformat(), "I live in Lyon"),),
                        (),
                        (),
                    )
                ],
            )
            release.set()
        self.assertEqual(
            pending.result(), {"error": "Saved facts changed. Generate new drafts."}
        )

    async def test_a_resolved_plan_does_not_dispute_a_new_plan(self):
        self.telegram.messages.update(
            {
                10: telegram_message(10, "Let's play chess"),
                20: telegram_message(20, "Finished the chess game"),
                30: telegram_message(30, "Let's play chess again"),
            }
        )

        async def respond(payload):
            (message,) = payload["new_messages"]
            value, kind = {
                10: ("first_game", "plan"),
                20: ("finished", "resolved"),
                30: ("another_game", "plan"),
            }[message["id"]]
            replacements = (
                [payload["prior_facts"][0]["id"]] if kind == "resolved" else []
            )
            return [
                claim(
                    message,
                    slot="chess",
                    value=value,
                    kind=kind,
                    section="follow_up",
                    owner="me" if kind == "plan" else None,
                    replaces=replacements,
                )
            ]

        self.respond = respond
        result = await self.scan()
        (fact,) = result["facts"]
        self.assertEqual(fact["text"], "Let's play chess again")
        self.assertFalse(fact["disputed"])
        self.assertTrue(fact["owed"])
        self.assertEqual(fact["sources"][0]["msg_id"], 30)
        archive = await self.api("/archive")
        self.assertEqual(
            [f["kind"] for f in archive["facts"]], ["plan", "resolved", "plan"]
        )
        self.assertEqual(
            archive["facts"][2]["superseded_by"], archive["facts"][1]["id"]
        )

        async def draft_response(payload):
            (fact,) = payload["current_facts"]
            self.assertEqual(fact["fact"], "Let's play chess again")
            return ["I'm in", "Where?", "How about Sunday?", "Pick a time", "I'll pass"]

        self.respond = draft_response
        await self.api("/drafts", body={})

    async def test_transport_disconnect_reports_failure_but_pause_does_not(self):
        self.telegram.messages[10] = telegram_message(10, "Let's play chess")
        get_messages = self.telegram.get_messages
        reading_page = asyncio.Event()
        disconnect = False

        async def read(peer, **params):
            if params.get("reverse"):
                reading_page.set()
                future = asyncio.get_running_loop().create_future()
                if disconnect:
                    future.cancel()
                return await future
            return await get_messages(peer, **params)

        with patch.object(self.telegram, "get_messages", read):
            await self.api("/scan", body={}, status=202)
            async with asyncio.timeout(3):
                await reading_page.wait()
            await self.api("/scan/pause", body={}, status=202)
            async with asyncio.timeout(3):
                while (paused := await self.api("/memory"))["running"]:
                    await asyncio.sleep(0.01)
            self.assertEqual(paused["scan"]["cursor"], 0)
            self.assertIsNone(paused["scan"]["failure"])

            disconnect = True
            failed = await self.scan()
            self.assertEqual(failed["scan"]["cursor"], 0)
            self.assertEqual(failed["scan"]["through_id"], 10)
            self.assertEqual(
                failed["scan"]["failure"], "Telegram is temporarily unavailable"
            )

    async def test_scan_flood_wait_publishes_only_to_the_affected_chat(self):
        self.telegram.messages[10] = telegram_message(10, "Let's play chess")
        get_messages = self.telegram.get_messages
        same_chat, other_chat = [
            self.account.events.subscribe(peer) for peer in (PEER, 99)
        ]

        async def read(peer, **params):
            if params.get("reverse"):
                raise errors.FloodWaitError(None, capture=30)
            return await get_messages(peer, **params)

        with patch.object(self.telegram, "get_messages", read):
            await self.api("/scan", body={}, status=202)
            async with asyncio.timeout(1):
                events = [json.loads(await same_chat.queue.get()) for _ in range(3)]

        self.assertEqual(
            events,
            [
                {"type": "brief_scan_changed"},
                {"type": "brief_cooldown"},
                {"type": "brief_scan_changed"},
            ],
        )
        self.assertTrue(other_chat.queue.empty())
        memory = await self.api("/memory")
        self.assertGreater(memory["retry_after"], 0)
        await self.api("/scan", body={}, status=429)

    async def test_scan_history_lookup_flood_wait_persists_before_returning(self):
        stream = self.account.events.subscribe(PEER)
        with patch.object(
            self.telegram,
            "get_entity",
            side_effect=errors.FloodWaitError(None, capture=30),
        ) as lookup:
            await self.api("/scan", body={}, status=429)
            memory = await self.api("/memory")
            self.assertGreater(memory["retry_after"], 0)
            self.assertFalse(memory["running"])
            self.assertIsNone(memory["scan"]["through_id"])
            self.assertEqual(
                json.loads(stream.queue.get_nowait()), {"type": "brief_cooldown"}
            )
            await self.api("/scan", body={}, status=429)
            lookup.assert_awaited_once()

    async def test_persisted_flood_wait_does_not_expire_early_at_fractional_time(self):
        with (
            patch("src.brief.store.time", return_value=1000.75),
            patch.object(
                self.telegram,
                "get_entity",
                side_effect=errors.FloodWaitError(None, capture=5),
            ),
        ):
            await self.api("/scan", body={}, status=429)

        with patch("src.brief.store.time", return_value=1005.25):
            memory = await self.api("/memory")
            self.assertEqual(memory["retry_after"], 0.75)
            await self.api("/scan", body={}, status=429)

        with patch("src.brief.store.time", return_value=1006):
            memory = await self.api("/memory")
            self.assertEqual(memory["retry_after"], 0)
            await self.api("/scan", body={}, status=202)

    async def test_draft_history_flood_wait_blocks_scan_without_marking_it_failed(self):
        stream = self.account.events.subscribe(PEER)
        with patch.object(
            self.telegram,
            "get_entity",
            side_effect=[errors.FloodWaitError(None, capture=30), types.User(PEER)],
        ) as lookup:
            await self.api("/drafts", body={}, status=429)
            memory = await self.api("/memory")
            self.assertGreater(memory["retry_after"], 0)
            self.assertIsNone(memory["scan"]["failure"])
            self.assertEqual(
                json.loads(stream.queue.get_nowait()), {"type": "brief_cooldown"}
            )
            await self.api("/scan", body={}, status=429)
            await self.api("/drafts", body={}, status=429)
            lookup.assert_awaited_once()

    async def test_draft_skips_reply_lookup_when_flood_wait_arrives_during_recent(self):
        self.telegram.messages.update(
            (id, telegram_message(id, f"Message {id}")) for id in range(1, 35)
        )
        self.telegram.messages[34].reply_to = types.MessageReplyHeader(
            reply_to_msg_id=1
        )
        reading, release = asyncio.Event(), asyncio.Event()
        get_messages = self.telegram.get_messages

        async def read(peer, **params):
            if not params.get("ids") and not reading.is_set():
                reading.set()
                await release.wait()
            return await get_messages(peer, **params)

        async def respond(payload):
            self.assertEqual(payload["reply_context"]["text"], "Message 1")
            return ["Sure", "No thanks", "When?", "Where?", "Later works"]

        self.respond = respond
        with patch.object(self.telegram, "get_messages", side_effect=read) as history:
            async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                group.create_task(self.api("/drafts", body={}, status=429))
                await reading.wait()
                with patch.object(
                    self.telegram,
                    "get_entity",
                    side_effect=errors.FloodWaitError(None, capture=30),
                ):
                    await self.api("", status=429)
                release.set()
            history.assert_awaited_once()

            memory = await self.api("/memory")
            with patch("src.brief.store.time", return_value=memory["scan"]["retry_at"]):
                drafts = await self.api("/drafts", body={})
            self.assertEqual(drafts["msg_id"], 34)
            self.assertEqual(history.await_args.kwargs, {"ids": [1]})

    async def test_profile_flood_wait_reaches_scan_and_blocks_profile_retries(self):
        stream = self.account.events.subscribe(PEER)
        with patch.object(
            self.telegram,
            "get_entity",
            side_effect=[errors.FloodWaitError(None, capture=30), types.User(PEER)],
        ) as lookup:
            await self.api("", status=429)
            memory = await self.api("/memory")
            self.assertGreater(memory["retry_after"], 0)
            self.assertIsNone(memory["scan"]["failure"])
            self.assertEqual(
                json.loads(stream.queue.get_nowait()), {"type": "brief_cooldown"}
            )
            await self.api("/scan", body={}, status=429)
            await self.api("/profile", body={"name": "Ada"}, status=429)
            lookup.assert_awaited_once()
        with patch("src.brief.store.time", return_value=memory["scan"]["retry_at"]):
            self.assertEqual((await self.api(""))["profile"], {})
            saved = await self.api("/profile", body={"name": "Ada"})
            self.assertEqual(saved["profile"], {"name": "Ada"})

    async def test_committed_flood_wait_is_published_even_if_request_is_cancelled(self):
        store = self.app.brief_store
        connect = store._connect
        loop = asyncio.get_running_loop()
        committed = asyncio.Event()
        release = Event()
        same_chat, other_chat = [
            self.account.events.subscribe(peer) for peer in (PEER, 99)
        ]

        @contextmanager
        def hold_after_commit():
            with connect() as db:
                yield db
                changed = bool(db.total_changes)
            if changed:
                loop.call_soon_threadsafe(committed.set)
                if not release.wait(3):
                    raise TimeoutError("Test did not release the committed write")

        with (
            patch.object(store, "_connect", hold_after_commit),
            patch.object(
                self.telegram,
                "get_entity",
                side_effect=errors.FloodWaitError(None, capture=30),
            ),
        ):
            async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                pending = group.create_task(self.api("", status=429))
                await committed.wait()
                pending.cancel()
                try:
                    await asyncio.sleep(0)
                    self.assertFalse(pending.done())
                finally:
                    release.set()
                with self.assertRaises(asyncio.CancelledError):
                    await pending

        memory = await self.api("/memory")
        self.assertGreater(memory["retry_after"], 0)
        self.assertEqual(
            json.loads(same_chat.queue.get_nowait()), {"type": "brief_cooldown"}
        )
        self.assertTrue(other_chat.queue.empty())

    async def test_source_flood_wait_keeps_quote_and_blocks_telegram_retries(self):
        quote = "I live in Lyon"
        self.telegram.messages[10] = telegram_message(10, quote)

        async def respond(payload):
            return [claim(payload["new_messages"][0])]

        self.respond = respond
        (fact,) = (await self.scan())["facts"]
        stream = self.account.events.subscribe(PEER)
        source_path = f"/source/{fact['id']}/10"
        with patch.object(
            self.telegram,
            "get_messages",
            side_effect=errors.FloodWaitError(None, capture=30),
        ) as lookup:
            source = await self.api(source_path)
            self.assertEqual(source["saved"]["quote"], quote)
            self.assertIsNone(source["current"])
            self.assertEqual(source["status"], "unreachable")
            self.assertGreater((await self.api("/memory"))["retry_after"], 0)
            self.assertEqual(
                json.loads(stream.queue.get_nowait()), {"type": "brief_cooldown"}
            )
            self.assertEqual(await self.api(source_path), source)
            await self.api("/scan", body={}, status=429)
            lookup.assert_awaited_once()

    async def test_empty_memory_flood_wait_defers_peer_verification_until_expiry(self):
        stream = self.account.events.subscribe(PEER)
        with patch.object(
            self.telegram,
            "get_entity",
            side_effect=[errors.FloodWaitError(None, capture=30), types.User(PEER)],
        ) as lookup:
            await self.api("/memory", status=429)
            memory = await self.api("/memory")
            self.assertGreater(memory["retry_after"], 0)
            self.assertIsNone(memory["scan"]["failure"])
            self.assertEqual(memory["facts"], [])
            self.assertEqual(
                json.loads(stream.queue.get_nowait()), {"type": "brief_cooldown"}
            )
            await self.api("/scan", body={}, status=429)
            lookup.assert_awaited_once()
            with patch("src.brief.store.time", return_value=memory["scan"]["retry_at"]):
                self.assertEqual((await self.api("/memory"))["retry_after"], 0)
            self.assertEqual(lookup.await_count, 2)
            self.assertTrue(stream.queue.empty())

    async def test_memory_reports_flood_wait_saved_during_peer_verification(self):
        verifying, release = asyncio.Event(), asyncio.Event()

        async def lookup(peer):
            if verifying.is_set():
                raise errors.FloodWaitError(None, capture=30)
            verifying.set()
            await release.wait()
            return types.User(peer.user_id)

        with patch.object(self.telegram, "get_entity", side_effect=lookup) as read:
            async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                pending = group.create_task(self.api("/memory"))
                await verifying.wait()
                await self.api("", status=429)
                release.set()
            self.assertEqual(read.await_count, 2)

        memory = pending.result()
        self.assertGreater(memory["retry_after"], 0)
        self.assertGreater(memory["scan"]["retry_at"], 0)
        self.assertEqual(memory["facts"], [])

    async def test_peer_verification_stops_between_telegram_calls_on_flood_wait(self):
        resolving, release = asyncio.Event(), asyncio.Event()
        stream = self.account.events.subscribe(PEER)
        get_input_entity = self.telegram.get_input_entity

        async def resolve(peer):
            if not resolving.is_set():
                resolving.set()
                await release.wait()
            return await get_input_entity(peer)

        with (
            patch.object(self.telegram, "get_input_entity", side_effect=resolve),
            patch.object(
                self.telegram,
                "get_entity",
                side_effect=[errors.FloodWaitError(None, capture=30), types.User(PEER)],
            ) as lookup,
        ):
            async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                group.create_task(self.api("/memory", status=429))
                await resolving.wait()
                await self.api("", status=429)
                release.set()
            lookup.assert_awaited_once()

            self.assertEqual(
                json.loads(stream.queue.get_nowait()), {"type": "brief_cooldown"}
            )
            self.assertTrue(stream.queue.empty())
            memory = await self.api("/memory")
            with patch("src.brief.store.time", return_value=memory["scan"]["retry_at"]):
                self.assertEqual((await self.api("/memory"))["retry_after"], 0)
            self.assertEqual(lookup.await_count, 2)

    async def test_peer_verification_rechecks_after_the_route_preflight(self):
        opening, release = asyncio.Event(), asyncio.Event()
        adapter = self.account.tg_adapter
        open_history = adapter.open_brief_history
        get_input_entity = self.telegram.get_input_entity

        async def hold_first_open(*args):
            if not opening.is_set():
                opening.set()
                await release.wait()
            return await open_history(*args)

        with (
            patch.object(adapter, "open_brief_history", side_effect=hold_first_open),
            patch.object(
                self.telegram, "get_input_entity", wraps=get_input_entity
            ) as resolve,
            patch.object(
                self.telegram,
                "get_entity",
                side_effect=[errors.FloodWaitError(None, capture=30), types.User(PEER)],
            ) as lookup,
        ):
            async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                group.create_task(self.api("/drafts", body={}, status=429))
                await opening.wait()
                await self.api("", status=429)
                release.set()
            resolve.assert_awaited_once()
            lookup.assert_awaited_once()

            memory = await self.api("/memory")
            with patch("src.brief.store.time", return_value=memory["scan"]["retry_at"]):
                self.assertEqual((await self.api("/memory"))["retry_after"], 0)
            self.assertEqual(resolve.await_count, 2)
            self.assertEqual(lookup.await_count, 2)

    async def test_memory_refreshes_a_snapshot_if_a_flood_wait_was_saved(self):
        self.telegram.messages[10] = telegram_message(10, "I live in Lyon")

        async def respond(payload):
            return [claim(payload["new_messages"][0])]

        self.respond = respond
        (fact,) = (await self.scan())["facts"]
        captured, release = asyncio.Event(), asyncio.Event()
        read_memory = self.app.brief_store.memory

        async def hold_first_snapshot(scope):
            snapshot = await read_memory(scope)
            if not captured.is_set():
                self.assertIsNone(snapshot["scan"]["retry_at"])
                captured.set()
                await release.wait()
            return snapshot

        with (
            patch.object(
                self.app.brief_store, "memory", side_effect=hold_first_snapshot
            ),
            patch.object(
                self.telegram,
                "get_entity",
                side_effect=errors.FloodWaitError(None, capture=30),
            ) as lookup,
        ):
            async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                pending = group.create_task(self.api("/memory"))
                await captured.wait()
                await self.api("", status=429)
                release.set()
            lookup.assert_awaited_once()

        memory = pending.result()
        self.assertGreater(memory["retry_after"], 0)
        self.assertGreater(memory["scan"]["retry_at"], 0)
        self.assertEqual(memory["facts"], [fact])

    async def test_clear_memory_preserves_an_active_telegram_flood_wait(self):
        self.telegram.messages.update(
            {
                10: telegram_message(10, "I live in Lyon"),
                20: telegram_message(20, "Still in Lyon"),
            }
        )
        get_messages = self.telegram.get_messages

        async def read(peer, **params):
            if params.get("reverse") and params["min_id"] == 10:
                raise errors.FloodWaitError(None, capture=30)
            return await get_messages(peer, **params)

        async def respond(payload):
            return [claim(payload["new_messages"][0])]

        self.respond = respond
        with patch.object(self.telegram, "get_messages", read):
            before = await self.scan()
        (fact,) = before["facts"]
        self.assertEqual(before["scan"]["cursor"], 10)
        self.assertEqual(before["scan"]["through_id"], 20)
        self.assertGreater(before["retry_after"], 0)

        await self.api("/clear", body={})
        with patch.object(
            self.telegram, "get_input_entity", wraps=self.telegram.get_input_entity
        ) as lookup:
            await self.api("/scan", body={}, status=429)
            after = await self.api("/memory")
            lookup.assert_not_awaited()

        self.assertEqual(after["facts"], [])
        self.assertEqual(
            after["scan"],
            dict(
                cursor=0,
                through_id=None,
                processed=0,
                last_success=None,
                failure=None,
                retry_at=before["scan"]["retry_at"],
            ),
        )
        self.assertGreater(after["retry_after"], 0)
        self.assertEqual((await self.api("/archive"))["facts"], [])
        await self.api(f"/source/{fact['id']}/10", status=404)

    async def test_clear_during_scan_lookup_keeps_a_late_telegram_flood_wait(self):
        started, release = asyncio.Event(), asyncio.Event()
        stream = self.account.events.subscribe(PEER)
        get_entity = self.telegram.get_entity

        async def lookup(peer):
            if started.is_set():
                return await get_entity(peer)
            started.set()
            await release.wait()
            raise errors.FloodWaitError(None, capture=30)

        with patch.object(self.telegram, "get_entity", side_effect=lookup) as read:
            async with asyncio.TaskGroup() as group, asyncio.timeout(3):
                group.create_task(self.api("/scan", body={}, status=429))
                await started.wait()
                await self.api("/clear", body={})
                release.set()
            await self.api("/scan", body={}, status=429)
            memory = await self.api("/memory")
            read.assert_awaited_once()

        self.assertGreater(memory["retry_after"], 0)
        self.assertFalse(memory["running"])
        self.assertEqual(memory["facts"], [])
        self.assertEqual(
            memory["scan"],
            dict(
                cursor=0,
                through_id=None,
                processed=0,
                last_success=None,
                failure=None,
                retry_at=memory["scan"]["retry_at"],
            ),
        )
        self.assertEqual(
            [json.loads(stream.queue.get_nowait()) for _ in range(2)],
            [
                {"type": "brief_deletion", "fact_id": None},
                {"type": "brief_cooldown"},
            ],
        )

    async def test_scan_completion_preserves_a_concurrent_draft_flood_wait(self):
        self.telegram.messages[10] = telegram_message(10, "Let's play chess")
        started, release = asyncio.Event(), asyncio.Event()

        async def respond(_):
            started.set()
            await release.wait()
            return []

        self.respond = respond
        await self.api("/scan", body={}, status=202)
        async with asyncio.timeout(3):
            await started.wait()
            with patch.object(
                self.telegram,
                "get_entity",
                side_effect=errors.FloodWaitError(None, capture=30),
            ):
                await self.api("/drafts", body={}, status=429)
            release.set()
            while (memory := await self.api("/memory"))["running"]:
                await asyncio.sleep(0.01)
        self.assertIsNotNone(memory["scan"]["last_success"])
        self.assertGreater(memory["retry_after"], 0)
        await self.api("/scan", body={}, status=429)

    async def test_scan_checkpoints_before_next_page_during_a_draft_flood_wait(self):
        self.telegram.messages.update(
            {
                10: telegram_message(10, "Let's play chess"),
                20: telegram_message(20, "Tomorrow works"),
            }
        )
        started, release = asyncio.Event(), asyncio.Event()

        async def respond(payload):
            if payload["new_messages"][0]["id"] == 10:
                started.set()
                await release.wait()
            return []

        self.respond = respond
        with patch.object(
            self.telegram, "get_messages", wraps=self.telegram.get_messages
        ) as history:
            await self.api("/scan", body={}, status=202)
            async with asyncio.timeout(3):
                await started.wait()
                with patch.object(
                    self.telegram,
                    "get_entity",
                    side_effect=errors.FloodWaitError(None, capture=30),
                ):
                    await self.api("/drafts", body={}, status=429)
                reads_at_cooldown = history.await_count
                release.set()
                while (memory := await self.api("/memory"))["running"]:
                    await asyncio.sleep(0.01)
            self.assertEqual(history.await_count, reads_at_cooldown)
        self.assertEqual(self.telegram.pages, [0])
        self.assertEqual(memory["scan"]["cursor"], 10)
        self.assertEqual(memory["scan"]["through_id"], 20)
        self.assertEqual(memory["scan"]["processed"], 1)
        self.assertIsNone(memory["scan"]["failure"])
        self.assertGreater(memory["retry_after"], 0)
        await self.api("/scan", body={}, status=429)

        with patch("src.brief.store.time", return_value=memory["scan"]["retry_at"]):
            resumed = await self.scan()
        self.assertEqual(self.telegram.pages, [0, 10])
        self.assertEqual(resumed["scan"]["cursor"], 20)
        self.assertEqual(resumed["scan"]["processed"], 2)
        self.assertIsNone(resumed["scan"]["through_id"])
