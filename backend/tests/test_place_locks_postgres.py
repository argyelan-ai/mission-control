"""The place manager's locks on real Postgres (ADR-121 §2): session advisory
locks on a connection of their own, given back when that connection dies."""
from __future__ import annotations

import asyncio
import uuid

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
