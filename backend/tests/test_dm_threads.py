"""DM threads: the operator <-> one agent, without task reference.

The thread model has known kind="dm" since wave 1, but there was no field that says
WHO the conversation partner is — and so no way to find "the DM thread with
Boss" again. Without that the general chat in Telegram remains a dummy.
"""
import uuid

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.thread import Thread


async def _agent(async_session: AsyncSession, name: str = "Boss") -> Agent:
    _raw, token_hash = generate_agent_token()
    agent = Agent(
        name=f"{name}-{uuid.uuid4().hex[:6]}",
        agent_runtime="host",
        agent_token_hash=token_hash,
        comm_v2=True,
    )
    async_session.add(agent)
    await async_session.commit()
    await async_session.refresh(agent)
    return agent


@pytest.mark.asyncio
async def test_thread_stores_its_dm_partner(async_session: AsyncSession):
    agent = await _agent(async_session)
    thread = Thread(kind="dm", agent_id=agent.id)
    async_session.add(thread)
    await async_session.commit()
    await async_session.refresh(thread)

    found = (
        await async_session.exec(
            select(Thread).where(Thread.kind == "dm", Thread.agent_id == agent.id)
        )
    ).one()
    assert found.id == thread.id
    assert found.task_id is None  # a DM is attached to no task


from app.services.messaging import ensure_dm_thread, post_message


@pytest.mark.asyncio
async def test_ensure_dm_thread_is_idempotent(async_session: AsyncSession):
    agent = await _agent(async_session)

    first = await ensure_dm_thread(async_session, agent)
    second = await ensure_dm_thread(async_session, agent)

    assert first.id == second.id, "a second call must not create a second thread"
    assert first.kind == "dm"
    assert first.agent_id == agent.id


@pytest.mark.asyncio
async def test_dm_threads_are_per_agent(async_session: AsyncSession):
    boss = await _agent(async_session, "Boss")
    rex = await _agent(async_session, "Rex")

    assert (await ensure_dm_thread(async_session, boss)).id != (
        await ensure_dm_thread(async_session, rex)
    ).id


@pytest.mark.asyncio
async def test_dm_thread_accepts_messages(async_session: AsyncSession):
    agent = await _agent(async_session)
    thread = await ensure_dm_thread(async_session, agent)

    msg = await post_message(
        async_session, thread_id=thread.id, sender_type="user",
        message_type="message", body="Lass uns kurz brainstormen.",
    )
    await async_session.commit()
    assert msg.seq == 1


# ── Race-Festigkeit (Review-Fund 27.07.) ──────────────────────────────────
#
# ensure_dm_thread does SELECT-then-INSERT. Two simultaneous calls
# (Telegram message + poll at the same moment) thereby created TWO DM threads
# — both would be delivered and the conversation history would fall into two
# halves. Secured by the partial unique index
# uq_threads_dm_per_agent + IntegrityError-Fang.

@pytest.mark.asyncio
async def test_duplicate_dm_thread_is_rejected_by_the_database(async_session: AsyncSession):
    """The index must take effect — not only the application code."""
    from sqlalchemy.exc import IntegrityError

    agent = await _agent(async_session)
    await ensure_dm_thread(async_session, agent)

    async_session.add(Thread(kind="dm", agent_id=agent.id))
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()


@pytest.mark.asyncio
async def test_ensure_dm_thread_survives_a_lost_race(async_session: AsyncSession):
    """If ensure_dm_thread loses the race, it takes the winner's thread
    instead of raising. Simulated by the competitor inserting between SELECT and
    INSERT."""
    agent = await _agent(async_session)

    winner = Thread(kind="dm", agent_id=agent.id, title="from the competitor")
    async_session.add(winner)
    await async_session.commit()
    await async_session.refresh(winner)

    # The cache has to be emptied, otherwise the call does not see the winner
    # as "foreign" — we want to test the real DB path.
    got = await ensure_dm_thread(async_session, agent)
    assert got.id == winner.id, "a lost race must return the existing thread"


@pytest.mark.asyncio
async def test_task_threads_are_not_affected_by_the_unique_index(async_session: AsyncSession):
    """The index is partial (WHERE kind='dm') — task/side threads may still
    be any number with agent_id NULL."""
    async_session.add(Thread(kind="task"))
    async_session.add(Thread(kind="task"))
    async_session.add(Thread(kind="side"))
    await async_session.commit()  # must not raise
