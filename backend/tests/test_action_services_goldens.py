"""Golden tests for the operator action routes whose logic lives in
services (ADR-115 build order, PR 1: no behaviour change).

Each test pins one route's status code, answer and side effects (DB rows,
activity events, calls out) on fixed data. They were written against the
routes before the logic moved into ``app.services.*_actions`` and must stay
green after the move. Head stop and restart are pinned by
``tests/test_heads_api.py``; the admin vault note by
``tests/test_vault_admin_create.py`` plus the extra case below.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from tests.conftest import test_engine

TASK_REF = "5f0c2a8e-1d2b-4c3d-9e4f-a1b2c3d4e5f6"


async def _events(event_type: str):
    from app.models.activity import ActivityEvent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return list((await s.exec(select(ActivityEvent).where(ActivityEvent.event_type == event_type))).all())


# ── A5: task comment + thread message ───────────────────────────────────


@pytest.mark.asyncio
async def test_task_comment_golden(auth_client, make_board, make_task):
    from app.models.task import TaskComment

    board = await make_board(slug=f"c-{uuid.uuid4().hex[:6]}")
    task = await make_task(board.id, title="Write the docs", status="in_progress")

    r = await auth_client.post(f"/api/v1/boards/{board.id}/tasks/{task.id}/comments",
                               json={"content": "please add a table", "comment_type": "feedback"})
    assert r.status_code == 201
    body = r.json()
    assert (body["task_id"], body["content"], body["author_type"], body["comment_type"]) == (
        str(task.id), "please add a table", "user", "feedback")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rows = (await s.exec(select(TaskComment).where(TaskComment.task_id == task.id))).all()
    assert [(str(c.id), c.content) for c in rows] == [(body["id"], "please add a table")]
    ev = await _events("task.commented")
    assert [(e.title, e.board_id, e.task_id) for e in ev] == [("Comment on Write the docs", board.id, task.id)]

    other = await make_board(slug=f"o-{uuid.uuid4().hex[:6]}")
    r404 = await auth_client.post(f"/api/v1/boards/{other.id}/tasks/{task.id}/comments", json={"content": "x"})
    assert (r404.status_code, r404.json()["detail"]) == (404, "Task not found")


@pytest.mark.asyncio
async def test_task_thread_message_golden(auth_client, make_board, make_task):
    from app.models.thread import Message, Thread

    board = await make_board(slug=f"t-{uuid.uuid4().hex[:6]}")
    task = await make_task(board.id, title="Thread task", status="in_progress")

    r = await auth_client.post(f"/api/v1/tasks/{task.id}/thread/messages",
                               json={"body": "status: halfway", "message_type": "status"})
    assert r.status_code == 201
    body = r.json()
    assert set(body) == {"message_id", "thread_id", "task_status"}
    assert body["task_status"] == "in_progress"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        msg = await s.get(Message, uuid.UUID(body["message_id"]))
        thread = await s.get(Thread, uuid.UUID(body["thread_id"]))
    assert (msg.body, msg.message_type, msg.sender_type, str(msg.thread_id)) == (
        "status: halfway", "status", "user", body["thread_id"])
    assert thread is not None

    again = (await auth_client.post(f"/api/v1/tasks/{task.id}/thread/messages", json={"body": "more"})).json()
    assert again["thread_id"] == body["thread_id"]  # one thread per task

    r404 = await auth_client.post(f"/api/v1/tasks/{uuid.uuid4()}/thread/messages", json={"body": "x"})
    assert (r404.status_code, r404.json()["detail"]) == (404, "Task not found")


# ── B3: agent restart ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_reset_golden(auth_client, client, make_board, make_agent):
    board = await make_board(slug=f"r-{uuid.uuid4().hex[:6]}")
    bridge = await make_agent(name="Bridge Worker", board_id=board.id, agent_runtime="cli-bridge")
    host = await make_agent(name="Host Worker", board_id=board.id, agent_runtime="host")
    old = await make_agent(name="Old Worker", board_id=board.id, agent_runtime="manual")

    calls = []

    def fake_bridge_post(path, body):
        calls.append((path, body))
        return {"ok": True, "pid": 7}

    with patch("app.routers.cli_terminal._bridge_post", side_effect=fake_bridge_post):
        r = await auth_client.post(f"/api/v1/agents/{bridge.id}/reset")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "message": "Worker für Bridge Worker neu gestartet.",  # lang-de-ok
                        "bridge_result": {"ok": True, "pid": 7}}
    assert calls == [("/worker/bridge-worker/restart", {})]

    with patch("app.routers.cli_terminal._bridge_post", return_value={"ok": False}):
        failed = await auth_client.post(f"/api/v1/agents/{bridge.id}/reset")
    assert (failed.status_code, failed.json()["detail"]) == (503, "Worker restart fehlgeschlagen: {'ok': False}")

    lifecycle = AsyncMock(return_value={"ok": True, "action": "restart"})
    with patch("app.routers.cli_terminal._host_agent_lifecycle", lifecycle):
        hr = await auth_client.post(f"/api/v1/agents/{host.id}/reset")
    assert (hr.status_code, hr.json()) == (200, {"ok": True, "action": "restart"})
    assert lifecycle.await_args.args[0].id == host.id and lifecycle.await_args.args[1] == "restart"

    gone = await auth_client.post(f"/api/v1/agents/{old.id}/reset")
    assert gone.status_code == 410
    missing = await auth_client.post(f"/api/v1/agents/{uuid.uuid4()}/reset")
    assert (missing.status_code, missing.json()["detail"]) == (404, "Agent not found")

    # An agent token without agents:manage is refused before any lookup (auth stays in the route).
    raw, token_hash = generate_agent_token()
    await make_agent(name="Caller", board_id=board.id, agent_token_hash=token_hash, scopes=["tasks:read"],
                     agent_runtime="manual")
    client.headers.pop("Authorization", None)
    denied = await client.post(f"/api/v1/agents/{bridge.id}/reset", headers={"Authorization": f"Bearer {raw}"})
    assert (denied.status_code, denied.json()["detail"]) == (403, "Missing scope: agents:manage")


# ── E1: admin vault note (the parts tests/test_vault_admin_create.py does not pin) ──


@pytest.mark.asyncio
async def test_vault_note_golden(auth_client, tmp_path, monkeypatch, fake_redis):
    import frontmatter

    import app.config
    from app.main import app as fastapi_app

    vault = tmp_path / "vault"
    vault.mkdir()
    monkeypatch.setattr(app.config.settings, "vault_path", vault)
    index = MagicMock()
    embeddings = MagicMock()
    embeddings.upsert = AsyncMock()
    monkeypatch.setattr(fastapi_app.state, "vault_index", index, raising=False)
    monkeypatch.setattr(fastapi_app.state, "vault_embeddings", embeddings, raising=False)
    published = []

    async def fake_publish(redis, event):
        published.append(event)

    monkeypatch.setattr("app.routers.vault.publish_vault_event", fake_publish)

    r = await auth_client.post("/api/v1/vault/note", json={
        "title": "  Decision about caching ", "content": "Use one cache.", "type": "lesson",
        "tags": ["#infra", "infra", " ", "cache"], "agent": "Ops Desk", "task_id": TASK_REF,
    })
    assert r.status_code == 200, r.text
    body = r.json()
    path = body["path"]
    assert path.startswith("agents/ops-desk/lessons/decision-about-caching-") and path.endswith(".md")
    fm = body["frontmatter"]
    assert fm["title"] == "Decision about caching" and fm["agent"] == "ops-desk"
    assert (fm["type"], fm["tags"], fm["related"], fm["task"]) == ("lesson", ["infra", "cache"], [], TASK_REF)
    assert fm["id"].startswith("ops-desk-")
    assert (body["ok"], body["content"]) == (True, "Use one cache.")
    on_disk = frontmatter.load(vault / path)
    assert on_disk.content == "Use one cache." and on_disk["tags"] == ["infra", "cache"]
    assert index.upsert.call_args.args[0] == vault / path
    assert embeddings.upsert.await_args.kwargs == {"vault_path": vault}
    assert published == [{"type": "created", "path": path}]
    assert not list(vault.rglob("*.tmp"))

    bad = await auth_client.post("/api/v1/vault/note", json={"title": "Bad ref", "content": "a", "task_id": "t-1"})
    assert (bad.status_code, bad.json()["detail"]) == (422, "invalid task 't-1': must be a UUID string")

    # The same second: the file exists → 409, nothing overwritten.
    fixed = datetime(2026, 5, 1, 12, 0, 0, tzinfo=timezone.utc)

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed

    monkeypatch.setattr("app.routers.vault.datetime", _Clock)
    first = await auth_client.post("/api/v1/vault/note", json={"title": "Same note", "content": "a"})
    assert first.status_code == 200
    second = await auth_client.post("/api/v1/vault/note", json={"title": "Same note", "content": "b"})
    assert second.status_code == 409
    assert second.json()["detail"] == f"note already exists at {first.json()['path']}"


# ── F1: schedule jobs ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_schedule_job_actions_golden(auth_client):
    from app.models.scheduled_job import ScheduledJob

    sched = MagicMock()
    sched.add_job = AsyncMock()
    sched.trigger_now = AsyncMock()
    with patch("app.routers.schedule.scheduler", sched):
        r = await auth_client.post("/api/v1/schedule/jobs", json={
            "name": "Morning digest", "schedule_type": "daily", "schedule_time": "07:30",
            "action_type": "chat_send", "message": "digest please",
        })
        assert r.status_code == 201
        job = r.json()
        assert (job["name"], job["schedule_time"], job["action_type"], job["message"], job["enabled"]) == (
            "Morning digest", "07:30", "chat_send", "digest please", True)
        assert sched.add_job.await_args.args[0].id == uuid.UUID(job["id"])

        before = datetime.now(timezone.utc)
        snoozed = await auth_client.patch(f"/api/v1/schedule/jobs/{job['id']}/snooze", json={"hours": 3})
        assert snoozed.status_code == 200
        until = datetime.fromisoformat(snoozed.json()["snoozed_until"])
        if until.tzinfo is None:
            until = until.replace(tzinfo=timezone.utc)
        assert timedelta(hours=3) - timedelta(seconds=5) < until - before < timedelta(hours=3, seconds=5)
        default = await auth_client.patch(f"/api/v1/schedule/jobs/{job['id']}/snooze", json={})
        until24 = datetime.fromisoformat(default.json()["snoozed_until"])
        if until24.tzinfo is None:
            until24 = until24.replace(tzinfo=timezone.utc)
        assert timedelta(hours=23, minutes=59) < until24 - before < timedelta(hours=24, seconds=5)
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            assert (await s.get(ScheduledJob, uuid.UUID(job["id"]))).snoozed_until is not None

        t = await auth_client.post(f"/api/v1/schedule/jobs/{job['id']}/trigger")
        assert (t.status_code, t.json()) == (202, {"status": "triggered", "job_id": job["id"]})
        sched.trigger_now.assert_awaited_once_with(job["id"])

        missing = uuid.uuid4()
        assert (await auth_client.patch(f"/api/v1/schedule/jobs/{missing}/snooze", json={})).status_code == 404
        tm = await auth_client.post(f"/api/v1/schedule/jobs/{missing}/trigger")
        assert (tm.status_code, tm.json()["detail"]) == (404, "Job not found")
        assert sched.trigger_now.await_count == 1

        frozen = await auth_client.post("/api/v1/schedule/jobs", json={
            "name": "Loop", "schedule_type": "daily", "action_type": "start_loop"})
        assert frozen.status_code == 410
        assert sched.add_job.await_count == 1


# ── F2: loops ───────────────────────────────────────────────────────────


async def _loop(**kw):
    from app.models.board import Board
    from app.models.loop import Loop

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="LoopBoard", slug=f"lb-{uuid.uuid4().hex[:6]}", auto_dispatch_enabled=False)
        s.add(board)
        await s.flush()
        loop = Loop(board_id=board.id, name="Polish", goal="g", backlog_source="markdown",
                    backlog_md="- [ ] a", max_rounds=5, **kw)
        s.add(loop)
        await s.commit()
        return board, loop


async def _gate(board_id, loop_id):
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = Approval(board_id=board_id, action_type="loop_gate", description="x", payload={"loop_id": str(loop_id)})
        s.add(a)
        await s.commit()
        return a.id


async def _approval_status(aid):
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return (await s.get(Approval, aid)).status


@pytest.mark.asyncio
async def test_loop_pause_and_stop_golden(auth_client, make_task):
    from app.models.loop import LoopRound

    board, loop = await _loop(status="running", rounds_completed=2, current_round_no=3)
    gate = await _gate(board.id, loop.id)
    p = await auth_client.post(f"/api/v1/loops/{loop.id}/pause")
    assert p.status_code == 200
    assert (p.json()["id"], p.json()["status"]) == (str(loop.id), "paused")
    assert await _approval_status(gate) != "pending"
    assert [(e.title, e.detail) for e in await _events("loop.paused")] == [
        ("Loop 'Polish' pausiert (Operator)", {"loop_id": str(loop.id), "reason": "operator"})]
    again = await auth_client.post(f"/api/v1/loops/{loop.id}/pause")
    assert (again.status_code, again.json()["detail"]) == (409, "Loop is not active (status 'paused')")

    task = await make_task(board.id, title="Round 3")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        from app.models.loop import Loop

        row = await s.get(Loop, loop.id)
        row.current_task_id = task.id
        s.add(row)
        rnd = LoopRound(loop_id=loop.id, round_no=3, task_id=task.id)
        s.add(rnd)
        await s.commit()
    gate2 = await _gate(board.id, loop.id)
    st = await auth_client.post(f"/api/v1/loops/{loop.id}/stop")
    assert st.status_code == 200
    body = st.json()
    assert (body["status"], body["current_task_id"]) == ("done", None)
    assert body["finished_at"] is not None
    assert await _approval_status(gate2) != "pending"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        stored = await s.get(LoopRound, rnd.id)
    assert (stored.outcome, stored.report) == ("aborted", "Loop wurde vom Operator beendet — Runde abgebrochen.")  # lang-de-ok
    assert stored.finished_at is not None
    assert [(e.title, e.detail) for e in await _events("loop.finished")] == [
        ("Loop 'Polish' vom Operator beendet (2 Runden)", {"loop_id": str(loop.id), "reason": "operator_stop"})]
    done = await auth_client.post(f"/api/v1/loops/{loop.id}/stop")
    assert (done.status_code, done.json()["detail"]) == (409, "Loop is already finished")

    for verb in ("start", "pause", "stop"):
        r = await auth_client.post(f"/api/v1/loops/{uuid.uuid4()}/{verb}")
        if verb == "start":
            assert r.status_code == 410  # frozen answers before the lookup
        else:
            assert (r.status_code, r.json()["detail"]) == (404, "Loop not found")


@pytest.mark.asyncio
async def test_loop_start_golden(auth_client, monkeypatch):
    from app.services import loop_runner

    _b, loop = await _loop(status="draft")
    frozen = await auth_client.post(f"/api/v1/loops/{loop.id}/start")
    assert (frozen.status_code, frozen.json()["detail"]) == (410, loop_runner.FROZEN_DETAIL)

    monkeypatch.setattr(loop_runner, "FROZEN", False)
    r = await auth_client.post(f"/api/v1/loops/{loop.id}/start")
    assert (r.status_code, r.json()["status"]) == (200, "running")
    missing = await auth_client.post(f"/api/v1/loops/{uuid.uuid4()}/start")
    assert (missing.status_code, missing.json()["detail"]) == (404, "Loop not found")

    board2, active = await _loop(status="running")
    from app.models.loop import Loop

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        other = Loop(board_id=board2.id, name="Second", goal="g", backlog_source="markdown", backlog_md="- [ ] a",
                     status="draft")
        s.add(other)
        await s.commit()
    clash = await auth_client.post(f"/api/v1/loops/{other.id}/start")
    assert clash.status_code == 409 and "Polish" in clash.json()["detail"]
