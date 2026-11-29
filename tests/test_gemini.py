import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import httpx2
from google import genai

from src.ai import prompts
from src.ai.gemini import GeminiClassifier
from src.brief.extraction import KINDS, OWNERS, SECTIONS, SUBJECTS, extract


class PromptBundle(unittest.TestCase):
    def tearDown(self):
        prompts.load_prompts.cache_clear()

    def test_loads_only_the_complete_prompt_set(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "prompts.toml"
            path.write_text(
                "\n".join(
                    f'{name} = "{name}"' for name in sorted(prompts._PROMPT_NAMES)
                ),
                encoding="utf-8",
            )
            with patch.object(prompts, "_PROMPT_PATH", path):
                self.assertEqual(prompts.prompt("reply"), "reply")


class GeminiSDKCompatibility(unittest.IsolatedAsyncioTestCase):
    async def test_extraction_rejects_more_facts_than_provider_schema_can_bound(self):
        class Gemini:
            async def generate_json(self, *args, **kwargs):
                if not kwargs.get("json_schema"):
                    raise AssertionError("Extraction did not use JSON Schema")
                return [None] * 25

        with patch("src.brief.extraction.prompt", return_value="extraction"):
            with self.assertRaisesRegex(ValueError, "Invalid fact list"):
                await extract(Gemini(), [], [], [])

    async def test_beta_model_request_keeps_store_disabled(self):
        self.enterContext(patch("src.ai.gemini.prompt", side_effect=lambda name: name))
        self.enterContext(
            patch("src.brief.extraction.prompt", side_effect=lambda name: name)
        )
        requests = []

        async def respond(request):
            requests.append(request)
            body = json.loads(request.content)
            content = body["contents"][0]["parts"][0]["text"]
            result = {"is_ad": True}
            if content.startswith("{"):
                message = json.loads(content)["new_messages"][0]
                quote = message["text"]
                self.assertNotIn("alice+chat@example.org", content)
                self.assertRegex(quote, r"^I teach chess\. Email \w+@example\.invalid$")
                result = [
                    dict(
                        section="person",
                        subject="peer",
                        slot="hobby",
                        value_key="chess",
                        kind="asserted",
                        owner=None,
                        text="Teaches chess",
                        expires_on=None,
                        sources=[dict(msg_id=1, quote=quote)],
                        replaces=[],
                        replaces_in_chunk=[],
                        profile_value=None,
                    )
                ]
            return httpx2.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "role": "model",
                                "parts": [{"text": json.dumps(result)}],
                            },
                            "finishReason": "STOP",
                        }
                    ]
                },
            )

        original_client = genai.Client
        async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as http:

            def client_with_mock_transport(*args, **kwargs):
                kwargs["http_options"].httpx_async_client = http
                return original_client(*args, **kwargs)

            with patch("src.ai.gemini.google.genai.Client", client_with_mock_transport):
                classifier = GeminiClassifier(
                    "test-key",
                    "gemini-flash-latest",
                    prompt="Check alice+chat@example.org",
                )
            try:
                self.assertTrue(
                    await classifier.classify_is_ad("Email alice+chat@example.org")
                )
                text = "I teach chess. Email alice+chat@example.org"
                facts = await extract(
                    classifier,
                    [
                        dict(
                            id=1,
                            text=text,
                            date="2026-01-01",
                            speaker="peer",
                            forwarded=False,
                        )
                    ],
                    [],
                    [],
                )
                self.assertEqual(facts[0].sources[0].quote, text)
            finally:
                await classifier.close()

        self.assertEqual(len(requests), 2)
        request = requests[0]
        self.assertEqual(
            request.url.path, "/v1beta/models/gemini-flash-latest:generateContent"
        )
        body = json.loads(request.content)
        self.assertIs(body["store"], False)
        self.assertEqual(
            body["generationConfig"]["responseMimeType"], "application/json"
        )
        self.assertEqual(
            body["generationConfig"]["responseSchema"],
            {
                "type": "OBJECT",
                "properties": {"is_ad": {"type": "BOOLEAN"}},
                "required": ["is_ad"],
            },
        )
        self.assertRegex(
            body["contents"][0]["parts"][0]["text"], r"^Email \w+@example\.invalid$"
        )
        alias = body["contents"][0]["parts"][0]["text"].removeprefix("Email ")
        self.assertIn(f"Check {alias}", body["systemInstruction"]["parts"][0]["text"])
        extraction_body = json.loads(requests[1].content)
        extraction_config = extraction_body["generationConfig"]
        self.assertNotIn("responseSchema", extraction_config)
        schema = extraction_config["responseJsonSchema"]
        self.assertNotIn("maxItems", schema)
        properties = schema["items"]["properties"]
        for field, values in (
            ("section", SECTIONS),
            ("subject", SUBJECTS),
            ("kind", KINDS),
        ):
            self.assertEqual(properties[field]["enum"], list(values))
        self.assertEqual(
            properties["owner"]["anyOf"],
            [{"type": "string", "enum": list(OWNERS)}, {"type": "null"}],
        )
        self.assertEqual(
            {key: properties["sources"][key] for key in ("minItems", "maxItems")},
            {"minItems": 1, "maxItems": 3},
        )
        for field in ("replaces", "replaces_in_chunk"):
            self.assertEqual(properties[field]["maxItems"], 6)
