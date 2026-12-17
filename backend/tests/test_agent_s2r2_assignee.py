"""ADR-110 S2r2 — the task list and the task counts filter by assignee on the server.

In trial S2r2 (2026-12-17, live sealed place) ``mc_tasks(agent_name=…)``
filtered only the newest rows it had fetched ("applies to the 15 rows shown
only"). The model re-fetched with 15 → 20 → 200 rows (p06: 6 rounds, 19.3 s,
9.2 s of it prefill for 200 rows) and hedged its answers. The filter now runs
on the server, over the whole own board, on both routes, so the total and the
list count the same set:

- ``assignee`` is an agent id or an agent name of the own board (name: exact,
  any case; else a unique part of a name);
- an unknown name is 404, a part of several names is 409 naming them;
- ``task-counts`` with ``assignee`` counts exactly the rows the list returns
  and names the agent it resolved.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from tests.conftest import test_engine

SEALED_SCOPES = ["tasks:read", "project:read", "heartbeat"]
BASE = datetime(2026, 1, 1, tzinfo=timezone.utc)


async def _place(make_board, make_agent):
    board = await make_board(slug=f"s2r2-{uuid.uuid4().hex[:8]}")
    raw, token_hash = generate_agent_token()
    reader = await make_agent(name=f"Reader-{uuid.uuid4().hex[:6]}", board_id=board.id,
                              agent_token_hash=token_hash, sealed=True, scopes=SEALED_SCOPES)
    return board, reader, {"Authorization": f"Bearer {raw}"}


async def _tasks(board_id, agent_id, n: int, *, start: int = 0, status: str = "done"):
    from app.models.task import Task

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        for i in range(n):
            t = Task(id=uuid.uuid4(), board_id=board_id, title=f"card {start + i}", status=status,
                     assigned_agent_id=agent_id)
            t.created_at = BASE + timedelta(minutes=start + i)
            s.add(t)
        await s.commit()


async def _board_with_a_lead(make_board, make_agent):
    """250 cards: 30 old ones for the lead, 220 newer ones for a builder —
    none of the lead's cards is among the newest 200."""
    board, _reader, h = await _place(make_board, make_agent)
    lead = await make_agent(name="Lead Agent", board_id=board.id)
    builder = await make_agent(name="Builder", board_id=board.id)
    await _tasks(board.id, lead.id, 29, start=0)
    await _tasks(board.id, lead.id, 1, start=29, status="inbox")
    await _tasks(board.id, builder.id, 220, start=30)
    return board, lead, builder, h


def _url(board, route="tasks"):
    return f"/api/v1/agent/boards/{board.id}/{route}"


@pytest.mark.asyncio
async def test_assignee_filters_the_whole_board_not_the_newest_rows(client, make_board, make_agent):
    board, lead, _b, h = await _board_with_a_lead(make_board, make_agent)
    newest = (await client.get(_url(board), params={"limit": 200}, headers=h)).json()
    assert not [r for r in newest if r["assigned_agent_name"] == "Lead Agent"]  # the S2r2 gap

    resp = await client.get(_url(board), params={"assignee": "Lead Agent", "limit": 200}, headers=h)
    assert resp.status_code == 200, resp.text
    rows = resp.json()
    assert len(rows) == 30
    assert {r["assigned_agent_id"] for r in rows} == {str(lead.id)}


@pytest.mark.asyncio
async def test_counts_with_assignee_match_the_list(client, make_board, make_agent):
    board, lead, _b, h = await _board_with_a_lead(make_board, make_agent)
    counts = (await client.get(_url(board, "task-counts"), params={"assignee": "Lead Agent"}, headers=h))
    assert counts.status_code == 200, counts.text
    body = counts.json()
    assert body["total"] == 30
    assert body["by_status"] == {"done": 29, "inbox": 1}
    assert body["assignee"] == {"id": str(lead.id), "name": "Lead Agent"}
    rows = (await client.get(_url(board), params={"assignee": "Lead Agent", "limit": 200}, headers=h)).json()
    assert len(rows) == body["total"]
    done = (await client.get(_url(board), params={"assignee": "Lead Agent", "status": "done", "limit": 200},
                             headers=h)).json()
    assert len(done) == body["by_status"]["done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("value", ["lead agent", "LEAD AGENT", "Lead", "lead ag"])
async def test_assignee_by_name_any_case_or_a_unique_part(client, make_board, make_agent, value):
    board, lead, _b, h = await _board_with_a_lead(make_board, make_agent)
    body = (await client.get(_url(board, "task-counts"), params={"assignee": value}, headers=h)).json()
    assert body["assignee"]["id"] == str(lead.id)
    assert body["total"] == 30


@pytest.mark.asyncio
async def test_assignee_by_agent_id(client, make_board, make_agent):
    board, lead, _b, h = await _board_with_a_lead(make_board, make_agent)
    rows = (await client.get(_url(board), params={"assignee": str(lead.id), "limit": 200}, headers=h)).json()
    assert len(rows) == 30
    body = (await client.get(_url(board, "task-counts"), params={"assignee": str(lead.id)}, headers=h)).json()
    assert body["total"] == 30 and body["assignee"]["name"] == "Lead Agent"


@pytest.mark.asyncio
async def test_exact_name_wins_over_a_longer_name(client, make_board, make_agent):
    board, _reader, h = await _place(make_board, make_agent)
    short = await make_agent(name="Lead", board_id=board.id)
    longer = await make_agent(name="Lead Two", board_id=board.id)
    await _tasks(board.id, short.id, 2)
    await _tasks(board.id, longer.id, 5, start=2)
    body = (await client.get(_url(board, "task-counts"), params={"assignee": "lead"}, headers=h)).json()
    assert body["assignee"]["id"] == str(short.id) and body["total"] == 2


@pytest.mark.asyncio
async def test_part_of_several_names_is_refused_naming_them(client, make_board, make_agent):
    board, _reader, h = await _place(make_board, make_agent)
    await make_agent(name="Code One", board_id=board.id)
    await make_agent(name="Code Two", board_id=board.id)
    for route in ("tasks", "task-counts"):
        resp = await client.get(_url(board, route), params={"assignee": "code"}, headers=h)
        assert resp.status_code == 409, resp.text
        assert "Code One" in resp.text and "Code Two" in resp.text


@pytest.mark.asyncio
async def test_unknown_assignee_is_404_on_both_routes(client, make_board, make_agent):
    board, _reader, h = await _place(make_board, make_agent)
    for route in ("tasks", "task-counts"):
        for value in ("Nobody", str(uuid.uuid4())):
            resp = await client.get(_url(board, route), params={"assignee": value}, headers=h)
            assert resp.status_code == 404, (route, value, resp.text)
            assert "no agent" in resp.text.lower()


@pytest.mark.asyncio
async def test_assignee_stays_on_the_own_board(client, make_board, make_agent):
    """An agent of another board is not resolved, by name or by id, and its
    cards there are never listed."""
    board, _reader, h = await _place(make_board, make_agent)
    other = await make_board(slug=f"other-{uuid.uuid4().hex[:8]}")
    stranger = await make_agent(name="Stranger", board_id=other.id)
    await _tasks(other.id, stranger.id, 3)
    for value in ("Stranger", str(stranger.id)):
        resp = await client.get(_url(board), params={"assignee": value}, headers=h)
        assert resp.status_code == 404, resp.text
    resp = await client.get(f"/api/v1/agent/boards/{other.id}/task-counts", params={"assignee": "Stranger"},
                            headers=h)
    assert resp.status_code == 403


@pytest.mark.asyncio
async def test_counts_without_assignee_unchanged(client, make_board, make_agent):
    board, _lead, _b, h = await _board_with_a_lead(make_board, make_agent)
    body = (await client.get(_url(board, "task-counts"), headers=h)).json()
    assert body == {"total": 250, "by_status": {"done": 249, "inbox": 1}}
