"""Agent-scoped routes with ``{board_id}`` in the path must check that the
calling agent belongs to that board — not only that the task belongs to it.

Before this guard, an agent of board A with ``tasks:read`` could read the
deliverables, event history and checkpoints of any card on board B simply
by putting board B's id into the URL, and could post approvals, board chat,
help requests and clarifications into board B. The rule is the one
``agent_create_deliverable`` and the task routes already apply: 403
"Agent not assigned to this board".

Each case is paired with an own-board control so a blanket 403 cannot pass.
"""

import uuid

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine

_SCOPES = [
    "tasks:read", "tasks:write", "tasks:create", "tasks:help",
    "approvals:create", "chat:write",
]


async def _seed():
    from app.auth import generate_agent_token
    from app.models.agent import Agent
    from app.models.board import Board
    from app.models.checkpoint import TaskCheckpoint
    from app.models.deliverable import TaskDeliverable
    from app.models.task import Task

    ids: dict = {}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        for side in ("a", "b"):
            board_id = uuid.uuid4()
            agent_id = uuid.uuid4()
            task_id = uuid.uuid4()
            deliverable_id = uuid.uuid4()
            s.add(Board(id=board_id, name=f"Board {side}", slug=f"iso-{side}-{uuid.uuid4().hex[:6]}"))
            raw, hashed = generate_agent_token()
            s.add(Agent(
                id=agent_id, name=f"Worker {side}", role="developer",
                board_id=board_id, agent_token_hash=hashed, scopes=list(_SCOPES),
                provision_status="provisioned",
            ))
            s.add(Task(
                id=task_id, board_id=board_id, title=f"Card {side}", status="in_progress",
                assigned_agent_id=agent_id, owner_agent_id=agent_id,
            ))
            s.add(TaskDeliverable(
                id=deliverable_id, task_id=task_id, agent_id=agent_id,
                deliverable_type="document", title=f"Secret {side}",
                content=f"content of board {side}",
            ))
            s.add(TaskCheckpoint(
                task_id=task_id, agent_id=agent_id, state_summary=f"state {side}",
            ))
            ids[side] = {
                "board": board_id, "agent": agent_id, "task": task_id,
                "deliverable": deliverable_id, "token": raw,
            }
        await s.commit()
    return ids


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


# ── Reads ──────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    "deliverables",
    "deliverables?include_content=true&include_subtasks=true",
    "deliverables/{deliverable}",
    "events",
    "checkpoint",
])
async def test_agent_cannot_read_other_board_card(client, fake_redis, suffix):
    ids = await _seed()
    a, b = ids["a"], ids["b"]
    path = suffix.format(deliverable=b["deliverable"])
    resp = await client.get(
        f"/api/v1/agent/boards/{b['board']}/tasks/{b['task']}/{path}",
        headers=_auth(a["token"]),
    )
    assert resp.status_code == 403, resp.text
    assert resp.json()["detail"] == "Agent not assigned to this board"
    assert "content of board b" not in resp.text
    assert "state b" not in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", [
    "deliverables",
    "deliverables/{deliverable}",
    "events",
    "checkpoint",
])
async def test_agent_reads_own_board_card(client, fake_redis, suffix):
    ids = await _seed()
    a = ids["a"]
    path = suffix.format(deliverable=a["deliverable"])
    resp = await client.get(
        f"/api/v1/agent/boards/{a['board']}/tasks/{a['task']}/{path}",
        headers=_auth(a["token"]),
    )
    assert resp.status_code == 200, resp.text


@pytest.mark.asyncio
async def test_checkpoint_refuses_task_of_another_board_under_own_board(client, fake_redis):
    """The checkpoint read also never checked that the task belongs to the
    board in the URL: own board id + a foreign task id leaked the foreign
    checkpoint."""
    ids = await _seed()
    a, b = ids["a"], ids["b"]
    resp = await client.get(
        f"/api/v1/agent/boards/{a['board']}/tasks/{b['task']}/checkpoint",
        headers=_auth(a["token"]),
    )
    assert resp.status_code == 404, resp.text
    assert "state b" not in resp.text


# ── Writes into a board ──────────────────────────────────────────────────


def _write_cases(ids):
    a, b = ids["a"], ids["b"]
    return {
        "approvals": {"action_type": "isolation_probe", "description": "probe"},
        "chat": {"content": "hello"},
        "help-request": {"needed_role": "developer", "title": "t", "context": "c"},
        "clarification": {"question": "q?"},
        "delegate": {"title": "t", "description": "d", "assigned_agent_id": str(b["agent"])},
    }, a, b


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["approvals", "chat", "help-request", "clarification", "delegate"])
async def test_agent_cannot_write_into_other_board(client, fake_redis, route):
    ids = await _seed()
    bodies, a, b = _write_cases(ids)
    resp = await client.post(
        f"/api/v1/agent/boards/{b['board']}/{route}",
        json=bodies[route],
        headers=_auth(a["token"]),
    )
    assert resp.status_code == 403, resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("route", ["approvals", "chat", "help-request", "clarification", "delegate"])
async def test_agent_writes_into_own_board(client, fake_redis, route):
    """Own board passes the board guard. approvals/chat succeed; the three
    task-bound routes then stop at their own rules (no active task -> 409),
    which proves the request got past the board check."""
    ids = await _seed()
    bodies, a, _ = _write_cases(ids)
    resp = await client.post(
        f"/api/v1/agent/boards/{a['board']}/{route}",
        json=bodies[route],
        headers=_auth(a["token"]),
    )
    expected = 201 if route in ("approvals", "chat") else 409
    assert resp.status_code == expected, resp.text


@pytest.mark.asyncio
async def test_board_chat_from_other_board_writes_nothing(client, fake_redis):
    from sqlmodel import select
    from app.models.chat import ChatMessage

    ids = await _seed()
    a, b = ids["a"], ids["b"]
    await client.post(
        f"/api/v1/agent/boards/{b['board']}/chat",
        json={"content": "cross-board"},
        headers=_auth(a["token"]),
    )
    async with AsyncSession(test_engine) as s:
        rows = (await s.exec(select(ChatMessage).where(ChatMessage.board_id == b["board"]))).all()
    assert rows == []
