"""Deleting an agent whose chats are pointed at by tasks (Postgres lane).

Live finding: DELETE /agents/{id} failed with a foreign-key error on
tasks.origin_thread_id / tasks.thread_id when a task pointed at a chat of the
agent. Only a real Postgres has those constraints and the transition trigger.

Run: MC_TEST_DATABASE_URL=postgresql+asyncpg://test:test@localhost:5432/test
"""
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.models.board import Board
from app.models.deliverable import TaskDeliverable
from app.models.task import Task
from app.models.thread import Thread
from app.utils import utcnow


async def _seed(session, make_agent, *, own_thread=True, status="in_progress"):
    agent = await make_agent(name="ThreadOwner", agent_runtime="cli-bridge", archived_at=utcnow())
    board = Board(name="PG", slug=f"pg-{uuid.uuid4().hex[:6]}")
    session.add(board)
    await session.commit()
    thread = Thread(kind="dm", agent_id=agent.id)
    session.add(thread)
    await session.commit()
    task = Task(
        board_id=board.id,
        title="points at the chat",
        status=status,
        assigned_agent_id=agent.id,
        thread_id=thread.id if own_thread else None,
        origin_thread_id=thread.id,
    )
    session.add(task)
    await session.commit()
    deliverable = TaskDeliverable(task_id=task.id, agent_id=agent.id, title="d", deliverable_type="file")
    session.add(deliverable)
    await session.commit()
    return agent, thread, task, deliverable


@pytest.mark.postgres
async def test_delete_agent_with_tasks_pointing_at_its_chat(auth_client, make_agent, session):
    agent, thread, task, deliverable = await _seed(session, make_agent)
    with patch("app.services.docker_agent_sync.remove_docker_agent_container", return_value={"ok": "true"}):
        resp = await auth_client.delete(f"/api/v1/agents/{agent.id}")
    assert resp.status_code == 204, resp.text

    row = (await session.execute(
        text("SELECT thread_id, origin_thread_id, assigned_agent_id FROM tasks WHERE id = :i"),
        {"i": task.id},
    )).one()
    assert row == (None, None, None) or tuple(row) == (None, None, None)
    # The task stays (a vanished chat never deletes work) and so does the
    # deliverable, without an agent.
    kept = (await session.execute(
        text("SELECT agent_id FROM task_deliverables WHERE id = :i"), {"i": deliverable.id}
    )).one()
    assert kept[0] is None


@pytest.mark.postgres
@pytest.mark.parametrize("status", ["in_progress", "done", "review"])
async def test_delete_agent_with_task_origin_in_its_chat(auth_client, make_agent, session, status):
    """Only origin_thread_id points at the chat (the live message named it)."""
    agent, thread, task, deliverable = await _seed(session, make_agent, own_thread=False, status=status)
    with patch("app.services.docker_agent_sync.remove_docker_agent_container", return_value={"ok": "true"}):
        resp = await auth_client.delete(f"/api/v1/agents/{agent.id}")
    assert resp.status_code == 204, resp.text
