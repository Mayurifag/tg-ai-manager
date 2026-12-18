import hmac
import json


def deletion_key(api_hash: str) -> bytes:
    if not api_hash:
        raise ValueError("TG_API_HASH is required for private fact deletion.")
    return hmac.digest(api_hash.encode(), b"brief-deletions-v1", "sha256")


def fingerprint(key: bytes, scope: tuple[int, int], *fields: str) -> bytes:
    data = json.dumps([*scope, *fields], separators=(",", ":")).encode()
    return hmac.digest(key, data, "sha256")


def deletion_record(
    key: bytes, scope: tuple[int, int], fact_id, subject, slot, value_key
):
    return (
        fact_id,
        fingerprint(key, scope),
        fingerprint(key, scope, subject, slot, value_key),
    )
