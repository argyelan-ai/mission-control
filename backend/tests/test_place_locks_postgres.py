"""The place manager's locks on real Postgres (ADR-121 §2): session advisory
locks on a connection of their own, given back when that connection dies."""
from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import text

from app.services import places
from app.services.place_locks import PgLocks
from tests.conftest import test_engine
from tests.place_fakes import build, make_place, make_runtime, row
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


async def test_a_place_lock_is_one_holder_at_a_time():
    locks, pid, order = PgLocks(test_engine), uuid.uuid4(), []

    async def hold(tag):
        async with locks.place(pid):
            order.append(f"{tag}+")
            await asyncio.sleep(0.2)
            order.append(f"{tag}-")

    await asyncio.gather(hold("a"), hold("b"))
    assert order in (["a+", "a-", "b+", "b-"], ["b+", "b-", "a+", "a-"])
    async with locks.place(pid):
        async with PgLocks(test_engine).place(pid, wait=False) as got:
            assert got is False  # nobody waits under the global lock
        async with locks.place(uuid.uuid4(), wait=False) as other:
            assert other is True
    async with locks.place(pid, wait=False) as got:
        assert got is True  # given back


async def test_no_transaction_stays_open_and_a_dead_holder_gives_the_lock_back():
    locks, pid = PgLocks(test_engine), uuid.uuid4()
    async with locks.all():
        async with test_engine.connect() as probe:
            states = (await probe.execute(text(
                "SELECT state FROM pg_stat_activity WHERE datname = current_database() "
                "AND pid <> pg_backend_pid()"))).scalars().all()
            assert "idle in transaction" not in states

    entered, release = asyncio.Event(), asyncio.Event()

    async def holder():
        async with locks.place(pid):
            entered.set()
            await release.wait()

    task = asyncio.create_task(holder())
    await entered.wait()
    async with test_engine.connect() as admin:
        holders = (await admin.execute(text(
            "SELECT pid FROM pg_locks WHERE locktype = 'advisory' AND classid = 1210 AND granted"))).scalars().all()
        assert len(holders) == 1
        await admin.execute(text("SELECT pg_terminate_backend(:p)"), {"p": holders[0]})  # the process dies
        await admin.commit()
    for _ in range(50):
        async with locks.place(pid, wait=False) as got:
            if got:
                break
        await asyncio.sleep(0.1)
    assert got
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_two_starts_for_the_last_free_slot_on_postgres(tmp_path):
    manager, docker, daemon, guard, clock = build(tmp_path, locks=PgLocks(test_engine))
    runtime = await make_runtime()
    for _ in range(places.PLACE_LIMIT - 1):
        assert (await manager.ensure_on(await make_place(runtime))).status == "ready"
    a, b = await make_place(runtime), await make_place(runtime)
    outs = await asyncio.gather(manager.ensure_on(a), manager.ensure_on(b))
    assert sorted(o.status for o in outs) == ["ready", "waiting"]
    assert sorted([(await row(a)).state, (await row(b)).state]) == ["off", "on"]


async def test_the_install_lock_is_its_own_and_goes_with_its_connection():
    """``mc install`` (§8): one install per place, the place lock stays free
    for a message, and a backend that dies takes its install lock along."""
    locks, pid = PgLocks(test_engine), uuid.uuid4()
    entered, release = asyncio.Event(), asyncio.Event()

    async def install():
        async with locks.install(pid):
            entered.set()
            await release.wait()

    task = asyncio.create_task(install())
    await entered.wait()
    async with PgLocks(test_engine).place(pid, wait=False) as place:
        assert place is True  # a message is not held up by the install
    async with PgLocks(test_engine).install(pid, wait=False) as second:
        assert second is False
    async with test_engine.connect() as admin:  # the backend's connection dies
        await admin.execute(text(
            "SELECT pg_terminate_backend(pid) FROM pg_locks WHERE locktype = 'advisory' "
            "AND classid = 1212 AND pid <> pg_backend_pid()"))
        await admin.commit()
    for _ in range(50):
        async with PgLocks(test_engine).install(pid, wait=False) as free:
            if free:
                break
        await asyncio.sleep(0.05)
    assert free is True
    release.set()
    await asyncio.gather(task, return_exceptions=True)


# ── who waits holds no connection ────────────────────────────────────────


@pytest.fixture
async def own_engine():
    """A pool of its own, to count what stays checked out."""
    from sqlalchemy.ext.asyncio import create_async_engine

    from tests.conftest import _PG_TEST_URL

    engine = create_async_engine(_PG_TEST_URL, pool_size=3, max_overflow=0, pool_timeout=3)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _locks_of(pid) -> int:
    """Advisory place locks of this place in all of Postgres, granted or not."""
    from app.services.place_locks import _objid

    async with test_engine.connect() as admin:
        return (await admin.execute(text(
            "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 1210 AND objid = :o"),
            {"o": _objid(pid) % 2 ** 32})).scalar()


async def _settled(pid, engine, locks: int, checked_out: int | None = None) -> None:
    """So many locks of the place in Postgres, and so many connections of
    ``engine`` out of its pool (as many as locks, unless said)."""
    out = locks if checked_out is None else checked_out
    for _ in range(100):
        if await _locks_of(pid) == locks and engine.pool.checkedout() == out:
            return
        await asyncio.sleep(0.02)
    assert (await _locks_of(pid), engine.pool.checkedout()) == (locks, out)


async def _held_by_another(pid, entered, release):
    async with PgLocks(test_engine).place(pid):
        entered.set()
        await release.wait()


async def test_a_waiter_holds_no_connection_and_a_cancel_leaves_nothing(own_engine):
    pid, entered, release = uuid.uuid4(), asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_held_by_another(pid, entered, release))
    await entered.wait()
    import gc
    import warnings

    tries = []
    with warnings.catch_warnings(record=True) as said:
        warnings.simplefilter("always")
        waiting = asyncio.create_task(_enter(PgLocks(own_engine), pid, tries))
        for _ in range(100):
            if len(tries) >= 3:
                break
            await asyncio.sleep(0.02)
        assert own_engine.pool.checkedout() <= 1, "at most the one try of this moment"
        waiting.cancel()
        await asyncio.gather(waiting, return_exceptions=True)
        gc.collect()
    left = [str(w.message) for w in said if "non-checked-in connection" in str(w.message)]
    assert not left, "every try gave its connection back itself, none was left to the collector"
    await _settled(pid, own_engine, 1, checked_out=0)  # the other's lock only
    release.set()
    await holder
    assert await _locks_of(pid) == 0


async def _enter(locks, pid, tries, **kw):
    """Takes the place's lock, and counts the tries on the way."""
    connect = locks._engine.connect

    def counted():
        tries.append(1)
        return connect()

    locks._engine = type("Counted", (), {"connect": staticmethod(counted)})()
    async with locks.place(pid, **kw) as got:
        await asyncio.sleep(3600) if got else None
        return got


async def test_a_cancel_right_after_the_lock_is_taken_leaves_nothing(own_engine, monkeypatch):
    """Between the try that took it and the block, and in the block."""
    pid = uuid.uuid4()
    task = asyncio.create_task(_enter(PgLocks(own_engine), pid, []))
    await _settled(pid, own_engine, 1)  # it has the lock, on its connection
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await _settled(pid, own_engine, 0)

    from sqlalchemy.ext.asyncio import AsyncConnection

    granted, go_on = asyncio.Event(), asyncio.Event()
    commit = AsyncConnection.commit

    async def slow_commit(self):  # the lock is granted, the try not over yet
        granted.set()
        await go_on.wait()
        return await commit(self)

    monkeypatch.setattr(AsyncConnection, "commit", slow_commit)
    task = asyncio.create_task(_enter(PgLocks(own_engine), pid, []))
    await granted.wait()
    assert await _locks_of(pid) == 1
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    monkeypatch.setattr(AsyncConnection, "commit", commit)
    await _settled(pid, own_engine, 0)


async def test_the_first_try_is_at_once_and_the_next_ones_back_off(monkeypatch):
    from app.services import place_locks

    pause = place_locks._pause
    monkeypatch.setattr(place_locks, "_pause", lambda tries: 5.0)  # a pause would show
    pid, tries = uuid.uuid4(), []
    started = asyncio.get_running_loop().time()
    task = asyncio.create_task(_enter(PgLocks(test_engine), pid, tries))
    await _settled_on(pid, 1)
    assert asyncio.get_running_loop().time() - started < 2.0, "no pause before the first try"
    assert len(tries) == 1, "a free lock costs one try, as before"
    monkeypatch.setattr(place_locks, "_pause", pause)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    pauses = [place_locks._pause(n) for n in range(8) for _ in range(50)]
    assert min(pauses) >= 0.05 and max(pauses) <= 0.25 and len(set(pauses)) > 300
    assert max(place_locks._pause(0) for _ in range(200)) <= 0.05 * 1.0001
    assert max(place_locks._pause(5) for _ in range(200)) > 0.2


async def _settled_on(pid, locks: int) -> None:
    for _ in range(100):
        if await _locks_of(pid) == locks:
            return
        await asyncio.sleep(0.02)
    assert await _locks_of(pid) == locks


async def test_nobody_waits_for_ever_against_a_stream_of_short_holders():
    """No queue among waiters: a waiter that never gets a gap still ends,
    after ``within``, with ``False``; one that gets a gap has the lock."""
    pid, stop = uuid.uuid4(), asyncio.Event()

    async def short_holder():
        while not stop.is_set():
            async with PgLocks(test_engine).place(pid):
                await asyncio.sleep(0.03)

    holders = [asyncio.create_task(short_holder()) for _ in range(3)]
    try:
        await asyncio.sleep(0.1)
        started = asyncio.get_running_loop().time()
        async with PgLocks(test_engine).place(pid, within=1.0) as got:
            took = asyncio.get_running_loop().time() - started
        assert took < 1.0 + 0.3 + 0.2, took  # the wait, one pause, one try
        assert got in (True, False)
    finally:
        stop.set()
        await asyncio.gather(*holders)
    entered, release = asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_held_by_another(pid, entered, release))
    await entered.wait()
    started = asyncio.get_running_loop().time()
    async with PgLocks(test_engine).place(pid, within=0.5) as got:
        assert got is False
    assert asyncio.get_running_loop().time() - started < 0.5 + 0.3 + 0.2
    release.set()
    await holder


async def test_a_wait_ends_when_nobody_waits_for_the_answer():
    pid, entered, release, given_up = uuid.uuid4(), asyncio.Event(), asyncio.Event(), asyncio.Event()
    holder = asyncio.create_task(_held_by_another(pid, entered, release))
    await entered.wait()

    async def gone() -> bool:
        return given_up.is_set()

    waiting = asyncio.create_task(_enter(PgLocks(test_engine), pid, [], gone=gone))
    await asyncio.sleep(0.3)
    assert not waiting.done()
    given_up.set()
    assert await asyncio.wait_for(waiting, 1.0) is False
    release.set()
    await holder


async def test_install_and_the_global_lock_wait_without_a_connection_too(own_engine):
    locks, pid = PgLocks(test_engine), uuid.uuid4()
    for take in (lambda lk: lk.install(pid), lambda lk: lk.all()):
        entered, release = asyncio.Event(), asyncio.Event()

        async def holder():
            async with take(locks):
                entered.set()
                await release.wait()

        task = asyncio.create_task(holder())
        await entered.wait()

        async def waiter():
            async with take(PgLocks(own_engine)):
                pass

        waiting = asyncio.create_task(waiter())
        await asyncio.sleep(0.4)
        assert not waiting.done() and own_engine.pool.checkedout() <= 1
        release.set()
        await asyncio.wait_for(waiting, 2)
        await task
        assert own_engine.pool.checkedout() == 0
