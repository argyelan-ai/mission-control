"""The locks of the place manager (ADR-121 §2, §8).

One per place, one global for counting and reserving, and one install lock
per place (``place_install``: held for minutes, so not the place lock). On
Postgres: session advisory locks, each on the connection that took it, held
for the whole operation and never inside a request's transaction; Postgres
gives them back when the process dies. On SQLite (tests, one process):
asyncio locks. Under the global lock nobody waits for a place's lock:
``wait=False`` answers at once whether it was free.

Who waits holds no connection (Postgres): every lock that waits tries
again and again (``pg_try_advisory_lock``), each try on a connection
borrowed for that moment, the first at once and then after a short pause
with jitter (``_pause``). There is no queue among waiters; what must never
wait for ever says how long it waits (``within``) and when nobody waits for
the answer any more (``gone``), and then gets ``False`` as if the lock were
taken. Only holders keep a connection: one per place lock and per install
lock held, and one for the global lock. With the six places of
``PLACE_LIMIT`` that is at most 6 + 6 + 1 = 13, below the pool of 30
(``database.engine``); a holder that waits for another lock keeps its own
and borrows one more for each try.
"""
from __future__ import annotations

import asyncio
import random
import time
import uuid
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import AsyncIterator

from sqlalchemy import text

_LOCK_PLACE, _LOCK_ALL, _LOCK_INSTALL = 1210, 1211, 1212
#: The pause between two tries, in seconds: from the first to the last.
_PAUSE_FIRST_S, _PAUSE_MOST_S = 0.05, 0.25

#: ``True`` once nobody waits for the answer any more (the browser has gone).
Gone = Callable[[], Awaitable[bool]]


def _objid(place_id: uuid.UUID) -> int:
    return int.from_bytes(place_id.bytes[:4], "big", signed=True)


def _pause(tries: int) -> float:
    """A little longer after each try, never alike for two who wait. The
    exponent stops at 8: a waiter without an end (an install, a delete, the
    global lock) tries thousands of times, and ``2.0 ** 1024`` overflows."""
    return random.uniform(_PAUSE_FIRST_S, min(_PAUSE_MOST_S, _PAUSE_FIRST_S * 2.0 ** min(tries, 8)))


async def _give_up(deadline: float | None, gone: Gone | None) -> bool:
    if deadline is not None and time.monotonic() >= deadline:
        return True
    return gone is not None and await gone()


class PgLocks:
    def __init__(self, engine) -> None:
        self._engine = engine

    async def _try(self, a: int, b: int):
        """One try on a connection of its own: the connection when it has the
        lock (it never goes back to the pool before the lock is given back),
        else ``None`` and the connection is back."""
        conn = await self._engine.connect()
        got = False
        try:
            result = await conn.execute(text("SELECT pg_try_advisory_lock(:a, :b)"), {"a": a, "b": b})
            got = bool(result.scalar())
            await conn.commit()  # the lock is the session's; no transaction stays open
        except BaseException:
            # A cancel or an error, perhaps after the lock was granted: the
            # connection is closed, never put back, and the lock dies with it.
            await asyncio.shield(_drop(conn))
            raise
        if got:
            return conn
        await asyncio.shield(conn.close())
        return None

    @asynccontextmanager
    async def _hold(self, a: int, b: int, wait: bool, within: float | None = None,
                    gone: Gone | None = None) -> AsyncIterator[bool]:
        deadline = None if within is None else time.monotonic() + within
        conn, tries = await self._try(a, b), 0
        while conn is None and wait and not await _give_up(deadline, gone):
            await asyncio.sleep(_pause(tries))
            tries += 1
            conn = await self._try(a, b)
        if conn is None:
            yield False
            return
        clean = False
        try:
            yield True
            await conn.execute(text("SELECT pg_advisory_unlock(:a, :b)"), {"a": a, "b": b})
            await conn.commit()
            clean = True
        finally:
            if clean:
                await asyncio.shield(conn.close())
            else:
                await asyncio.shield(_drop(conn))

    def place(self, place_id: uuid.UUID, *, wait: bool = True, within: float | None = None, gone: Gone | None = None):
        """``within``/``gone``: how long it may wait, and whether anybody still
        waits for the answer; then ``False``. Without them it waits until it
        has the lock."""
        return self._hold(_LOCK_PLACE, _objid(place_id), wait, within, gone)

    def install(self, place_id: uuid.UUID, *, wait: bool = True):
        """Held for a whole install (``place_install``). Under a place lock only
        tried, never waited for."""
        return self._hold(_LOCK_INSTALL, _objid(place_id), wait)

    def all(self):
        return self._hold(_LOCK_ALL, 0, True)


async def _drop(conn) -> None:
    """The connection out of the pool for good: its session, and every lock
    it held, end with it."""
    try:
        await conn.invalidate()
    finally:
        await conn.close()


class MemoryLocks:
    """One process only (SQLite, tests). The same ``within`` and ``gone``."""

    def __init__(self) -> None:
        self._places: dict[uuid.UUID, asyncio.Lock] = {}
        self._installs: dict[uuid.UUID, asyncio.Lock] = {}
        self._all = asyncio.Lock()

    @asynccontextmanager
    async def _hold(self, lock: asyncio.Lock, wait: bool, within: float | None = None,
                    gone: Gone | None = None) -> AsyncIterator[bool]:
        if not wait and lock.locked():
            yield False
            return
        if within is None and gone is None:
            async with lock:
                yield True
            return
        deadline = None if within is None else time.monotonic() + within
        while True:
            try:
                await asyncio.wait_for(lock.acquire(), _PAUSE_MOST_S)
                break
            except TimeoutError:
                if await _give_up(deadline, gone):
                    yield False
                    return
        try:
            yield True
        finally:
            lock.release()

    def place(self, place_id: uuid.UUID, *, wait: bool = True, within: float | None = None, gone: Gone | None = None):
        return self._hold(self._places.setdefault(place_id, asyncio.Lock()), wait, within, gone)

    def install(self, place_id: uuid.UUID, *, wait: bool = True):
        return self._hold(self._installs.setdefault(place_id, asyncio.Lock()), wait)

    def all(self):
        return self._hold(self._all, True)


def locks_for(engine):
    return PgLocks(engine) if engine.dialect.name == "postgresql" else MemoryLocks()
