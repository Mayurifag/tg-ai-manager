import secrets
import time
from collections import OrderedDict

CHAT_SNAPSHOT_TTL = 60 * 60
MAX_CHAT_SNAPSHOTS = 8


class ChatSnapshotExpired(Exception):
    pass


class ChatSnapshots[T]:
    def __init__(self) -> None:
        self._entries: OrderedDict[str, tuple[float, T]] = OrderedDict()

    def put(self, value: T) -> str:
        token = secrets.token_urlsafe(18)
        if len(self._entries) >= MAX_CHAT_SNAPSHOTS:
            self._entries.popitem(last=False)
        self._entries[token] = (time.monotonic(), value)
        return token

    def get(self, token: str) -> T:
        now = time.monotonic()
        entry = self._entries.pop(token, None)
        if entry is None or now - entry[0] >= CHAT_SNAPSHOT_TTL:
            raise ChatSnapshotExpired
        self._entries[token] = (now, entry[1])
        return entry[1]

    def clear(self) -> None:
        self._entries.clear()
