"""A task has exactly ONE task thread — and briefings are no inbox post.

Live incident 2026-08-04 (live proof of the chat-reply SOUL package): the
dispatcher had held its task object since the claim; the operator meanwhile
posted a thread message (created the task thread and set
``task.thread_id``). ``ensure_task_thread`` trusted the stale object
(``thread_id=None``) and created a SECOND kind='task' thread —
``task.thread_id`` was overwritten, the operator message was invisible to the
agent (thread scope runs via ``task.thread_id``). `mc inbox`
delivered the persisted dispatch briefing as "New message" instead,
and the agent dismissed the entire inbox as "redelivery of my briefing".

Three fixes, pinned here:
1. ``ensure_task_thread`` looks up select-first by (kind, task_id) instead of
   trusting ``task.thread_id``.
2. Partial unique index ``uq_threads_task_per_task`` (model + migration
   0173) makes the real race lose cleanly.
3. Briefing marker messages appear in no delivery (poll + inbox),
   but still advance cursor/ack targets as before.
"""
import datetime as dt
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.board import Board
from app.models.task import Task
from app.models.thread import Thread
from app.services.dispatch_delivery import _briefing_marker
from app.services.messaging import ensure_task_thread, post_message


async def _board_agent_task(async_session: AsyncSession, *, comm_v2: bool = True):
    board = Board(name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    async_session.add(board)
    await async_session.commit()
    await async_session.refresh(board)

    raw_token, token_hash = generate_agent_token()
    agent = Agent(
        name=f"Probe-{uuid.uuid4().hex[:6]}",
        agent_runtime="host",
        agent_token_hash=token_hash,
        board_id=board.id,
        comm_v2=comm_v2,
    )
    async_session.add(agent)
    await async_session.commit()
    await async_session.refresh(agent)

    now = dt.datetime.now(tz=dt.timezone.utc)
    task = Task(
        board_id=board.id,
        assigned_agent_id=agent.id,
        title="Thread probe",
        status="in_progress",
        dispatched_at=now,
        ack_at=now,
    )
    async_session.add(task)
    await async_session.commit()
    await async_session.refresh(task)
    return board, agent, raw_token, task


@pytest.mark.asyncio
async def test_stale_task_object_reuses_existing_thread(async_session):
    """The core of the incident: a second call with a task object whose
    ``thread_id`` is still None (stale) must NOT create a second thread."""
    _board, _agent, _token, task = await _board_agent_task(async_session)

    first = await ensure_task_thread(async_session, task)

    # Simulate staleness: the object does not know the thread created in the
    # meantime (this is how the dispatcher saw the task — loaded before the commit of the
    # operator post). The old code ran into the create path with it.
    task.thread_id = None
    second = await ensure_task_thread(async_session, task)

    assert second.id == first.id
    threads = (
        await async_session.exec(
            select(Thread).where(Thread.kind == "task", Thread.task_id == task.id)
        )
    ).all()
    assert len(threads) == 1
    assert task.thread_id == first.id  # the stale object was repaired


@pytest.mark.asyncio
async def test_unique_index_blocks_duplicate_task_threads(async_session):
    """Belt and braces: even bypassing the service the race now loses at
    the DB (model and migration 0173 must carry the same index — tests
    build the tables from the model, production from the migration)."""
    _board, _agent, _token, task = await _board_agent_task(async_session)
    await ensure_task_thread(async_session, task)

    async_session.add(Thread(kind="task", task_id=task.id))
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()


@pytest.mark.asyncio
async def test_side_threads_stay_unrestricted(async_session):
    """The index is partial — several side threads per task stay allowed."""
    _board, _agent, _token, task = await _board_agent_task(async_session)
    await ensure_task_thread(async_session, task)

    async_session.add(Thread(kind="side", task_id=task.id))
    async_session.add(Thread(kind="side", task_id=task.id))
    await async_session.commit()


@pytest.mark.asyncio
async def test_inbox_skips_briefing_but_keeps_operator_message(
    async_session, client: AsyncClient
):
    """`mc inbox` must never deliver the persisted dispatch briefing as "New
    message" — the operator message next to it very well. The
    ack target stays the thread maximum (incl. briefing seq), so that an ack
    cleanly moves past everything."""
    _board, _agent, token, task = await _board_agent_task(async_session)
    thread = await ensure_task_thread(async_session, task)

    await post_message(
        async_session, thread_id=thread.id, sender_type="system",
        message_type="system",
        body=f"{_briefing_marker('attempt-1')}\n# New Task: probe",
    )
    await post_message(
        async_session, thread_id=thread.id, sender_type="user",
        message_type="message", body="Please reply in the thread.",
    )

    resp = await client.get(
        "/api/v1/agent/me/inbox", headers={"Authorization": f"Bearer {token}"}
    )
    assert resp.status_code == 200
    data = resp.json()
    bodies = [m["body"] for m in data["messages"]]
    assert any("reply in the thread" in b for b in bodies)
    assert not any("mc:briefing" in b for b in bodies)
    # Ack target = highest seq in the thread (2), not just the delivered one (2 here,
    # but the point: the briefing keeps counting for the cursor).
    assert data["threads"][str(thread.id)] == 2


@pytest.mark.asyncio
async def test_poll_delivery_skips_briefing_too(async_session):
    """Same rule on the poll delivery path (_collect_new_messages) — both
    paths share the filter, neither may echo the briefing."""
    from app.routers.agents import _collect_new_messages

    _board, agent, _token, task = await _board_agent_task(async_session)
    thread = await ensure_task_thread(async_session, task)

    await post_message(
        async_session, thread_id=thread.id, sender_type="system",
        message_type="system",
        body=f"{_briefing_marker('attempt-2')}\n# New Task: probe",
    )
    await post_message(
        async_session, thread_id=thread.id, sender_type="user",
        message_type="message", body="Still there?",
    )

    delivered = await _collect_new_messages(async_session, agent, acked={})
    bodies = [m["body"] for m in delivered]
    assert any("Still there?" in b for b in bodies)
    assert not any("mc:briefing" in b for b in bodies)
