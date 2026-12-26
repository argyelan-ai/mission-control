"""ADR-121, P6 step 4, on real Postgres: every test of the place's life
around its chat again, with the place locks as they run in production
(session advisory locks on a connection of their own) and the round's
queries on the real database."""
from __future__ import annotations

import pytest

from app.config import settings
from app.services.place_locks import PgLocks
from tests.conftest import test_engine
from tests.test_chat_place_lifecycle import *  # noqa: F403 — the same tests, here with these locks
from tests.test_chat_place_lifecycle import _on, row
from tests.test_chat_place_send import make_rig
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client, redis):  # noqa: F811 — the locks of production
    monkeypatch.setattr(settings, "chat_media_root", str(tmp_path / "media"), raising=False)
    rig = await make_rig(tmp_path, monkeypatch, make_agent, client, locks=PgLocks(test_engine), redis=redis)
    rig.redis = redis
    return rig


async def test_a_create_under_way_keeps_an_old_place_that_no_chat_names_yet(rig, tmp):
    """The round reads a place that no committed chat names; a chat that names
    it is being written meanwhile. The place's row is held for the question,
    so it waits for that chat and then leaves the place."""
    import asyncio

    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.chat_record import Chat
    from app.utils import utcnow
    from tests.test_chat_core_write import _db
    from tests.test_chat_place_lifecycle import _made_long_ago

    await _on(rig)
    await _made_long_ago(rig)
    async with _db() as s:
        await s.delete(await s.get(Chat, rig.chat.id))
        await s.commit()
    async with AsyncSession(test_engine, expire_on_commit=False) as writing:
        writing.add(Chat(title="t", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                         place_id=rig.place, core_since=utcnow(), next_seq=1, pinned=False, agent_default=False))
        await writing.flush()
        settling = asyncio.create_task(rig.manager.settle_chats())
        await asyncio.sleep(0.5)
        assert not settling.done(), "it waits for the chat being written"
        await writing.commit()
    await asyncio.wait_for(settling, 10)
    assert (await row(rig.place)) is not None
    assert rig.manager.name(rig.place) in rig.docker.containers, "nothing of it went"
