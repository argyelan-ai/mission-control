"""ADR-110 S2 — the agent read routes behind the sealed tools carry the data.

- ``GET /agent/boards/{board_id}/projects``: a sealed place reaches it; a
  fixed field list (no ``project_config``, no chat-channel id) with task
  counts per project; own board only; project:read or tasks:read.
- ``GET /agent/projects/{id}``: task counts (done of all).
- ``GET /agent/boards/{board_id}/tasks``: each row's project and dates;
  ``project_id`` and ``since`` filters; ``task-counts`` narrows the same way.
- ``GET /agent/boards/{board_id}/agents``: ``operational_mode`` and ``status``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from tests.conftest import test_engine

SEALED_SCOPES = ["tasks:read", "project:read", "heartbeat"]


async def _agent(make_board, make_agent, *, sealed=True, scopes=None, board=None):
    board = board or await make_board(slug=f"s2-{uuid.uuid4().hex[:8]}")
    raw, token_hash = generate_agent_token()
    agent = await make_agent(name=f"A-{uuid.uuid4().hex[:6]}", board_id=board.id, agent_token_hash=token_hash,
                             sealed=sealed, scopes=scopes if scopes is not None else SEALED_SCOPES)
    return board, agent, {"Authorization": f"Bearer {raw}"}


async def _project(board_id, name="Teaser", **kw):
    from app.models.board import Project

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        p = Project(id=uuid.uuid4(), board_id=board_id, name=name, status="active", progress_pct=83,
                    project_config={"internal": "CONFIG-MARKER"},
                    telegram_topic_id=kw.pop("telegram_topic_id", None) or uuid.uuid4().int % 10**9 + 4242000000, **kw)
        s.add(p)
        await s.commit()
        return p


async def _set_updated(task_id, when):
    from app.models.task import Task

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        t = await s.get(Task, task_id)
        t.updated_at = when
        s.add(t)
        await s.commit()


# ── projects list ────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("sealed", [True, False])
async def test_project_list_fixed_fields_and_counts(client, make_board, make_agent, make_task, sealed):
    board, _a, h = await _agent(make_board, make_agent, sealed=sealed)
    p = await _project(board.id, description="DESC")
    for st in ("done", "done", "inbox"):
        await make_task(board.id, status=st, project_id=p.id)
    await make_task(board.id, status="done")  # no project: not counted
    other = await make_board(slug=f"o-{uuid.uuid4().hex[:8]}")
    await _project(other.id, name="Elsewhere")  # another board never listed

    resp = await client.get(f"/api/v1/agent/boards/{board.id}/projects", headers=h)
    assert resp.status_code == 200, resp.text
    [row] = resp.json()
    assert row["id"] == str(p.id) and row["name"] == "Teaser" and row["progress_pct"] == 83
    assert row["description"] == "DESC"
    assert row["task_counts"] == {"total": 3, "done": 2, "by_status": {"done": 2, "inbox": 1}}
    assert "project_config" not in row and "telegram_topic_id" not in row
    assert "CONFIG-MARKER" not in resp.text and str(p.telegram_topic_id) not in resp.text


@pytest.mark.asyncio
async def test_project_list_refuses_another_board(client, make_board, make_agent):
    _b, _a, h = await _agent(make_board, make_agent)
    other = await make_board(slug=f"x-{uuid.uuid4().hex[:8]}")
    resp = await client.get(f"/api/v1/agent/boards/{other.id}/projects", headers=h)
    assert resp.status_code == 403


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes,code", [
    (["project:read", "heartbeat"], 200),
    (["tasks:read", "heartbeat"], 200),  # as before: `mc projects` callers keep working
    (["heartbeat"], 403),
])
async def test_project_list_scopes(client, make_board, make_agent, scopes, code):
    board, _a, h = await _agent(make_board, make_agent, scopes=scopes)
    resp = await client.get(f"/api/v1/agent/boards/{board.id}/projects", headers=h)
    assert resp.status_code == code


@pytest.mark.asyncio
async def test_project_detail_carries_task_counts(client, make_board, make_agent, make_task):
    board, _a, h = await _agent(make_board, make_agent)
    p = await _project(board.id)
    for st in ("done", "inbox", "in_progress"):
        await make_task(board.id, status=st, project_id=p.id)
    body = (await client.get(f"/api/v1/agent/projects/{p.id}", headers=h)).json()
    assert body["task_counts"] == {"total": 3, "done": 1,
                                   "by_status": {"done": 1, "in_progress": 1, "inbox": 1}}
    assert body["progress_pct"] == 83


# ── tasks: project, dates, filters ───────────────────────────────────


@pytest.mark.asyncio
async def test_task_rows_carry_project_and_dates(client, make_board, make_agent, make_task):
    board, _a, h = await _agent(make_board, make_agent)
    p = await _project(board.id)
    done_at = datetime(2026, 12, 8, 17, 45, tzinfo=timezone.utc)
    await make_task(board.id, title="With project", status="done", project_id=p.id, completed_at=done_at)
    await make_task(board.id, title="Loose", status="inbox")
    rows = {r["title"]: r for r in
            (await client.get(f"/api/v1/agent/boards/{board.id}/tasks", headers=h)).json()}
    assert rows["With project"]["project_id"] == str(p.id)
    assert rows["With project"]["project_name"] == "Teaser"
    assert rows["With project"]["completed_at"].startswith("2026-12-08")
    assert rows["With project"]["created_at"] and rows["With project"]["updated_at"]
    assert rows["Loose"]["project_id"] is None and rows["Loose"]["project_name"] is None


@pytest.mark.asyncio
async def test_project_and_since_filters_narrow_list_and_counts(client, make_board, make_agent, make_task):
    board, _a, h = await _agent(make_board, make_agent)
    p = await _project(board.id)
    now = datetime.now(timezone.utc)
    fresh = await make_task(board.id, title="fresh", status="done", project_id=p.id)
    old = await make_task(board.id, title="old", status="done", project_id=p.id)
    loose = await make_task(board.id, title="loose", status="inbox")
    await _set_updated(fresh.id, now - timedelta(days=1))
    await _set_updated(old.id, now - timedelta(days=30))
    await _set_updated(loose.id, now - timedelta(days=1))
    since = (now - timedelta(days=7)).date().isoformat()

    base = f"/api/v1/agent/boards/{board.id}"
    titles = lambda resp: sorted(r["title"] for r in resp.json())  # noqa: E731
    assert titles(await client.get(f"{base}/tasks", params={"project_id": str(p.id)}, headers=h)) == ["fresh", "old"]
    assert titles(await client.get(f"{base}/tasks", params={"since": since}, headers=h)) == ["fresh", "loose"]
    assert titles(await client.get(f"{base}/tasks", params={"since": since, "project_id": str(p.id)},
                                   headers=h)) == ["fresh"]

    counts = await client.get(f"{base}/task-counts", params={"since": since, "project_id": str(p.id)}, headers=h)
    assert counts.json() == {"total": 1, "by_status": {"done": 1}}
    assert (await client.get(f"{base}/task-counts", params={"since": since}, headers=h)).json() == {
        "total": 2, "by_status": {"done": 1, "inbox": 1}}
    assert (await client.get(f"{base}/task-counts", headers=h)).json()["total"] == 3


# ── agents: paused or active ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_board_agents_carry_mode_and_status(client, make_board, make_agent):
    board, me, h = await _agent(make_board, make_agent)
    raw, th = generate_agent_token()
    await make_agent(name="Paused one", board_id=board.id, agent_token_hash=th,
                     operational_mode="paused", status="offline")
    rows = {r["name"]: r for r in (await client.get(f"/api/v1/agent/boards/{board.id}/agents", headers=h)).json()}
    assert rows["Paused one"]["operational_mode"] == "paused"
    assert rows["Paused one"]["status"] == "offline"
    assert rows[me.name]["operational_mode"] == "active"
