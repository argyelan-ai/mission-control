"""ADR-121, P6, on real Postgres: a command that waits for its place holds
no connection of the pool, neither its request's nor one for the lock. More
sends wait for one place than the pool has connections, and another request
still gets its answer at once."""
from __future__ import annotations

import asyncio
import uuid

import pytest
from fastapi import Request
from sqlalchemy.ext.asyncio import create_async_engine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.database import get_session, managed_session
from app.models.chat_record import ChatSentMessage
from app.services.place_locks import PgLocks
from tests.conftest import _PG_TEST_URL, test_engine
from tests.test_chat_place_send import make_rig
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane

POOL = 2


@pytest.fixture
async def small():
    engine = create_async_engine(_PG_TEST_URL, pool_size=POOL, max_overflow=0, pool_timeout=3)
    try:
        yield engine
    finally:
        await engine.dispose()


async def test_sends_that_wait_for_their_place_hold_no_connection(tmp_path, monkeypatch, make_agent, client, small):
    from app.main import app

    # The locks on the same small pool, as in production (one engine).
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, locks=PgLocks(small))

    async def on_the_small_pool(request: Request):
        session = AsyncSession(small, expire_on_commit=False)
        async with managed_session(session, route=request.url.path):
            yield session

    monkeypatch.setitem(app.dependency_overrides, get_session, on_the_small_pool)
    monkeypatch.setattr(database, "async_session_maker", lambda: AsyncSession(small, expire_on_commit=False))
    assert (await rig.send("wake up")).status_code == 200

    rig.daemon.slow = asyncio.Event()
    holder = asyncio.create_task(rig.send("the one that holds"))
    try:
        await asyncio.wait_for(rig.daemon.in_prompt.wait(), 10)
        mids = [str(uuid.uuid4()) for _ in range(POOL + 2)]
        waiting = [asyncio.create_task(rig.send(f"waits {n}", mid)) for n, mid in enumerate(mids)]
        for _ in range(500):
            async with AsyncSession(test_engine) as s:
                stored = (await s.exec(select(ChatSentMessage.message_id).where(
                    ChatSentMessage.message_id.in_(mids)))).all()
            if len(stored) == len(mids):
                break
            await asyncio.sleep(0.02)
        assert len(stored) == len(mids), "every send is taken by MC and waits for the place"
        assert not any(t.done() for t in waiting), "they wait for the place's lock"
        other = await asyncio.wait_for(rig.client.get("/api/v1/chat-record/chats", headers=rig.auth), 10)
        assert other.status_code == 200, other.text
    finally:
        rig.daemon.slow.set()
    answers = await asyncio.gather(holder, *waiting)
    assert [a.status_code for a in answers] == [200] * (len(mids) + 1), [a.text for a in answers]
    assert sorted(rig.daemon.order[-len(mids):]) == sorted(mids), "each once"
