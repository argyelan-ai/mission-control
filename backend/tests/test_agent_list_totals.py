"""ADR-110 §6 / PR 4 — agent list routes give the totals a slice hides.

- ``GET /agent/boards/{board_id}/task-counts``: all tasks of the own board
  and per status, counts only; own board only, ``tasks:read``; a sealed
  place reaches it (it is on the sealed route allowlist and in the profile).
- ``GET /agent/install-requests`` carries ``total`` next to its newest-first
  ``requests`` slice.
"""
from __future__ import annotations

import uuid

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.scopes import DEFAULT_ALL_SCOPES
from tests.conftest import test_engine


async def _agent(make_board, make_agent, *, board=None, sealed=False, scopes=None):
    board = board or await make_board(slug=f"t-{uuid.uuid4().hex[:8]}")
    raw, token_hash = generate_agent_token()
    agent = await make_agent(
        name=f"A-{uuid.uuid4().hex[:6]}", board_id=board.id, agent_token_hash=token_hash, sealed=sealed,
        scopes=scopes if scopes is not None else (["tasks:read", "heartbeat"] if sealed else list(DEFAULT_ALL_SCOPES)),
    )
    return board, agent, {"Authorization": f"Bearer {raw}"}


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed", [False, True])
async def test_task_counts_total_and_per_status(client, make_board, make_agent, make_task, sealed):
    board, _a, h = await _agent(make_board, make_agent, sealed=sealed)
    for _ in range(25):
        await make_task(board.id, status="done")
    await make_task(board.id, status="inbox")
    other = await make_board(slug=f"o-{uuid.uuid4().hex[:8]}")
    await make_task(other.id, status="done")  # another board never counts

    listed = await client.get(f"/api/v1/agent/boards/{board.id}/tasks", params={"limit": 20}, headers=h)
    assert len(listed.json()) == 20  # the slice

    resp = await client.get(f"/api/v1/agent/boards/{board.id}/task-counts", headers=h)
    assert resp.status_code == 200
    assert resp.json() == {"total": 26, "by_status": {"done": 25, "inbox": 1}}


@pytest.mark.asyncio
async def test_task_counts_refuses_another_board(client, make_board, make_agent):
    _board, _a, h = await _agent(make_board, make_agent)
    other = await make_board(slug=f"x-{uuid.uuid4().hex[:8]}")
    resp = await client.get(f"/api/v1/agent/boards/{other.id}/task-counts", headers=h)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_task_counts_needs_tasks_read(client, make_board, make_agent):
    board, _a, h = await _agent(make_board, make_agent, scopes=["heartbeat"])
    resp = await client.get(f"/api/v1/agent/boards/{board.id}/task-counts", headers=h)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_task_counts_empty_board(client, make_board, make_agent):
    board, _a, h = await _agent(make_board, make_agent)
    resp = await client.get(f"/api/v1/agent/boards/{board.id}/task-counts", headers=h)
    assert resp.json() == {"total": 0, "by_status": {}}


@pytest.mark.asyncio
async def test_install_requests_list_carries_the_total(client, make_board, make_agent):
    from app.models.approval import Approval

    _board, agent, h = await _agent(make_board, make_agent)
    me, other = str(agent.id), str(uuid.uuid4())
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        for i in range(23):
            s.add(Approval(agent_id=None, action_type="install_skill", description="x",
                           payload={"name": f"n{i}", "requester_agent_id": me, "target_agent_id": me},
                           autonomy_level="L2", status="pending"))
        for i in range(4):  # someone else's requests never count
            s.add(Approval(agent_id=None, action_type="install_skill", description="x",
                           payload={"name": f"o{i}", "requester_agent_id": other, "target_agent_id": other},
                           autonomy_level="L2", status="pending"))
        await s.commit()
    body = (await client.get("/api/v1/agent/install-requests", headers=h)).json()
    assert len(body["requests"]) == 20
    assert body["total"] == 23
