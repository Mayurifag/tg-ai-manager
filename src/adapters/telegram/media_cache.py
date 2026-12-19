import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from itertools import count

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from src.infrastructure.logging import get_logger

logger = get_logger(__name__)


class MediaStore:
    def __init__(self) -> None:
        self._storage: tuple[sqlite3.Connection, AESGCM] | None = None
        self._ids = count(1)
        self._discarded: list[tuple[int]] = []
        self._worker: ThreadPoolExecutor | None = None
        self._reads: dict[int, asyncio.Future[bytes | None]] = {}

    def discard(self, row_id: int) -> None:
        self._discarded.append((row_id,))

    def _write(self, data: bytes, discarded: list[tuple[int]]) -> int | None:
        try:
            if self._storage is None:
                cipher = AESGCM(AESGCM.generate_key(bit_length=256))
                db = sqlite3.connect("")
                self._storage = db, cipher
                db.execute("CREATE TABLE media (id INTEGER PRIMARY KEY, data BLOB)")
            else:
                db, cipher = self._storage
            row_id = next(self._ids)
            with db:
                db.executemany("DELETE FROM media WHERE id = ?", discarded)
                ciphertext = cipher.encrypt(row_id.to_bytes(12), data, None)
                db.execute("INSERT INTO media VALUES (?, ?)", (row_id, ciphertext))
            return row_id
        except sqlite3.Error as error:
            logger.warning("media_cache_write_failed", category=type(error).__name__)
            self._reset()
            return None

    async def put(self, data: bytes) -> int | None:
        if self._worker is None:
            self._worker = ThreadPoolExecutor(
                max_workers=1, thread_name_prefix="media-cache"
            )
        discarded, self._discarded = self._discarded, []
        return await asyncio.get_running_loop().run_in_executor(
            self._worker, self._write, data, discarded
        )

    def _read(self, row_id: int) -> bytes | None:
        if self._storage is None:
            return None
        db, cipher = self._storage
        try:
            row = db.execute(
                "SELECT data FROM media WHERE id = ?", (row_id,)
            ).fetchone()
            if row is None:
                return None
            return cipher.decrypt(row_id.to_bytes(12), row[0], None)
        except (sqlite3.Error, InvalidTag) as error:
            logger.warning("media_cache_read_failed", category=type(error).__name__)
            return None

    async def get(self, row_id: int) -> bytes | None:
        if self._worker is None:
            return None
        pending = self._reads.get(row_id)
        if pending is None:
            pending = asyncio.get_running_loop().run_in_executor(
                self._worker, self._read, row_id
            )
            self._reads[row_id] = pending
            pending.add_done_callback(lambda _: self._reads.pop(row_id))
        return await asyncio.shield(pending)

    def _reset(self) -> None:
        if self._storage is not None:
            db, _ = self._storage
            self._storage = None
            db.close()

    async def close(self) -> None:
        self._discarded.clear()
        worker, self._worker = self._worker, None
        if worker is None:
            return
        closing = asyncio.get_running_loop().run_in_executor(worker, self._reset)
        worker.shutdown(wait=False)
        await asyncio.shield(closing)
