"""ADR-121, P6 step 3b, on real Postgres: an agent's files are deleted while
the first message of a chat with a place of its own takes one of them over.
Whoever has the file's row first decides, in both orders, and neither waits
for the other for ever."""
from __future__ import annotations

import asyncio
import uuid

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_place import ChatPlace
from app.models.reference_file import ReferenceFile
from app.services import chat_messages, reference_cleanup
from app.services.reference_cleanup import CHAT_DRAFT
from tests.conftest import test_engine
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


def _session() -> AsyncSession:
    return AsyncSession(test_engine, expire_on_commit=False)


async def _draft(make_agent):
    agent = await make_agent(name="Omp", slug=f"omp-{uuid.uuid4().hex[:8]}", harness="omp")
    async with _session() as s:
        place = ChatPlace()
        ref = ReferenceFile(agent_id=agent.id, original_name="n.txt", rel_path="agent/x/n.txt", mime="text/plain",
                            size=1, uploaded_by=CHAT_DRAFT)
        s.add_all([place, ref])
        await s.commit()
        return agent.id, place.id, ref.id


async def _deletes(agent_id) -> int:
    async with _session() as s:
        gone = await reference_cleanup.delete_references_for(s, agent_id=agent_id)
        await s.commit()
        return gone


async def test_a_take_over_first_keeps_the_file_from_the_agents_delete(make_agent):
    agent_id, place_id, file_id = await _draft(make_agent)
    async with _session() as taking:
        ref = await chat_messages._draft_of(taking, agent_id, file_id)
        ref.agent_id, ref.place_id = None, place_id
        taking.add(ref)
        await taking.flush()
        deleting = asyncio.create_task(_deletes(agent_id))
        await asyncio.sleep(0.5)  # it has read the agent's files, and waits for this row
        assert not deleting.done()
        await taking.commit()
    assert await asyncio.wait_for(deleting, 10) == 0
    async with _session() as s:
        kept = await s.get(ReferenceFile, file_id)
        assert kept is not None and kept.place_id == place_id


async def test_an_agents_delete_first_leaves_nothing_to_take_over(make_agent):
    agent_id, place_id, file_id = await _draft(make_agent)
    async with _session() as deleting:
        assert await reference_cleanup.delete_references_for(deleting, agent_id=agent_id) == 1
        await deleting.flush()

        async def take():
            async with _session() as taking:
                return await chat_messages._draft_of(taking, agent_id, file_id)

        taking = asyncio.create_task(take())
        await asyncio.sleep(0.5)
        assert not taking.done(), "it waits for the row the delete holds"
        await deleting.commit()
    assert await asyncio.wait_for(taking, 10) is None
    async with _session() as s:
        assert await s.get(ReferenceFile, file_id) is None
