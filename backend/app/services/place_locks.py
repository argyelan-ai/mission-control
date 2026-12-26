"""The locks of the place manager (ADR-121 §2, §8).

One per place, one global for counting and reserving, and one install lock
per place (``place_install``: held for minutes, so not the place lock). On
Postgres: session advisory locks, each on a connection of its own that is held for the
whole operation and never inside a request's transaction; Postgres gives them
back when the process dies. On SQLite (tests, one process): asyncio locks.
Under the global lock nobody waits for a place's lock: ``wait=False`` answers
at once whether it was free.
"""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import text

_LOCK_PLACE, _LOCK_ALL, _LOCK_INSTALL = 1210, 1211, 1212


def _objid(place_id: uuid.UUID) -> int:
    return int.from_bytes(place_id.bytes[:4], "big", signed=True)


class PgLocks:
    def __init__(self, engine) -> None:
        self._engine = engine

    @asynccontextmanager
    async def _hold(self, a: int, b: int, wait: bool) -> AsyncIterator[bool]:
        conn = await self._engine.connect()
        clean = False
        try:
            fn = "pg_advisory_lock" if wait else "pg_try_advisory_lock"
            result = await conn.execute(text(f"SELECT {fn}(:a, :b)"), {"a": a, "b": b})
            got = wait or bool(result.scalar())
            await conn.commit()  # the lock is the session's; no transaction stays open
            yield got
            if got:
                await conn.execute(text("SELECT pg_advisory_unlock(:a, :b)"), {"a": a, "b": b})
                await conn.commit()
            clean = True
        finally:
            if not clean:
                # An error or a cancel, perhaps while the lock was being
                # granted: the connection never goes back into the pool.
                await conn.invalidate()
            await conn.close()

    def place(self, place_id: uuid.UUID, *, wait: bool = True):
        return self._hold(_LOCK_PLACE, _objid(place_id), wait)

    def install(self, place_id: uuid.UUID, *, wait: bool = True):
        """Held for a whole install (``place_install``). Under a place lock only
        tried, never waited for."""
        return self._hold(_LOCK_INSTALL, _objid(place_id), wait)

    def all(self):
        return self._hold(_LOCK_ALL, 0, True)


class MemoryLocks:
    """One process only (SQLite, tests)."""

    def __init__(self) -> None:
        self._places: dict[uuid.UUID, asyncio.Lock] = {}
        self._installs: dict[uuid.UUID, asyncio.Lock] = {}
        self._all = asyncio.Lock()

    @asynccontextmanager
    async def _hold(self, lock: asyncio.Lock, wait: bool) -> AsyncIterator[bool]:
        if not wait and lock.locked():
            yield False
            return
        async with lock:
            yield True

    def place(self, place_id: uuid.UUID, *, wait: bool = True):
        return self._hold(self._places.setdefault(place_id, asyncio.Lock()), wait)

    def install(self, place_id: uuid.UUID, *, wait: bool = True):
        return self._hold(self._installs.setdefault(place_id, asyncio.Lock()), wait)

    def all(self):
        return self._hold(self._all, True)


def locks_for(engine):
    return PgLocks(engine) if engine.dialect.name == "postgresql" else MemoryLocks()
