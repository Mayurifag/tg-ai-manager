import httpx2

from src.ai.email_masking import EmailMask
from src.ai.prompts import prompt

AD_PROBABILITY_THRESHOLD = 0.90


async def ad_probability(api_key: str, text: str) -> float | None:
    emails = EmailMask()
    async with httpx2.AsyncClient(follow_redirects=False) as client:
        response = await client.post(
            "https://api.openai.com/v1/decisions",
            headers={"Authorization": f"Bearer {api_key}"},
            json={
                "model": "gpt-6-luna",
                "input": emails.text(text),
                "questions": [
                    {
                        "type": "predicate",
                        "name": "is_ad",
                        "instructions": emails.text(prompt("decisions_ad")),
                    }
                ],
            },
        )
        response.raise_for_status()
        match response.json():
            case {
                "answers": [
                    {"type": "predicate", "name": "is_ad", "probability": probability}
                ]
            } if type(probability) in (float, int) and 0 <= probability <= 1:
                return float(probability)
            case {"answers": [{"type": "refusal", "name": "is_ad"}]}:
                return None
            case _:
                raise ValueError("Invalid Decisions predicate response")
