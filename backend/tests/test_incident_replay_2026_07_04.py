"""E2E replay of the incident of 2026-07-04 (autonomy hardening, regression test).

Original flow (Minecraft chain): phase rewrite opened all 3 subtasks
in parallel → verifier ran before the fix (wrong blocker → approval #1) →
coder turn ended without sentinel (blocker → approval #2 + Telegram) →
dependency_zombie 60s later (approval #3) → lead resolved correctly, but was
locked out by the 403 gate → chain stood still ~45min until the operator click.

Target assertion after fixes A+C+D: the same flow produces
**0 operator approvals** — the lead resolves everything itself, the chain runs.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from unittest.mock import AsyncMock, patch

import pytest
from httpx import AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.approval import Approval
from app.models.task import Task, TaskComment, TaskDependency

from tests.conftest import test_engine


def _naive_utcnow() -> datetime:
    return datetime.utcnow()


async def _pending_approvals(board_id) -> list[Approval]:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        res = await s.exec(
            select(Approval).where(
                Approval.board_id == board_id,
                Approval.status == "pending",
            )
        )
        return list(res.all())


@pytest.mark.asyncio
async def test_incident_replay_zero_operator_approvals(client: AsyncClient, fake_redis):
    from app.auth import generate_agent_token
    from app.models.agent import Agent
    from app.models.board import Board

    board_id = uuid.uuid4()
    tokens: dict[str, str] = {}
    agents: dict[str, Agent] = {}

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(
            id=board_id, name="Replay", slug=f"rp-{uuid.uuid4().hex[:6]}",
            blocker_triage_minutes=15,
        ))
        await s.commit()
        specs = [
            ("Lead", "orchestrator", True),
            ("Coder", "Workhorse Developer", False),
            ("Deployer", "Deployment Specialist", False),
            ("Verifier", "QA Tester", False),
        ]
        for name, role, is_lead in specs:
            raw, th = generate_agent_token()
            a = Agent(
                id=uuid.uuid4(), name=name, role=role, is_board_lead=is_lead,
                board_id=board_id, agent_runtime="host", agent_token_hash=th,
                scopes=["heartbeat", "tasks:read", "tasks:write", "tasks:help"],
                model="x", provision_status="provisioned",
            )
            s.add(a)
            await s.commit()
            await s.refresh(a)
            tokens[name] = raw
            agents[name] = a

        parent = Task(board_id=board_id, title="Game", status="in_progress",
                      assigned_agent_id=agents["Lead"].id)
        s.add(parent)
        await s.commit()
        await s.refresh(parent)

        code = Task(board_id=board_id, title="Code game", status="done",
                    parent_task_id=parent.id, assigned_agent_id=agents["Coder"].id)
        deploy = Task(board_id=board_id, title="Deploy game", status="done",
                      parent_task_id=parent.id, assigned_agent_id=agents["Deployer"].id)
        verify = Task(board_id=board_id, title="Verify game", status="done",
                      parent_task_id=parent.id, assigned_agent_id=agents["Verifier"].id)
        s.add_all([code, deploy, verify])
        await s.commit()
        for t in (code, deploy, verify):
            await s.refresh(t)
        s.add_all([
            TaskDependency(task_id=deploy.id, depends_on_task_id=code.id),
            TaskDependency(task_id=verify.id, depends_on_task_id=deploy.id),
        ])
        approval_task = Task(
            board_id=board_id, title="Phase Approval: Game", status="in_progress",
            parent_task_id=parent.id, assigned_agent_id=agents["Lead"].id,
            delegation_type="phase_approval",
        )
        s.add(approval_task)
        await s.commit()
        await s.refresh(approval_task)

    triage_redis = patch(
        "app.services.blocker_triage.get_redis", AsyncMock(return_value=fake_redis),
    )
    telegram = patch(
        "app.services.telegram_bot.telegram_bot.send_approval_telegram",
        new_callable=AsyncMock,
    )

    dispatched: list = []

    async def _capture_dispatch(task_id, *_args, **_kw):
        dispatched.append(task_id)

    # ── Act 1: reviewer found a bug → lead triggers phase rewrite ────
    with triage_redis, telegram as tg, \
         patch("app.services.dispatch.auto_dispatch_task", new=_capture_dispatch):
        r = await client.post(
            f"/api/v1/agent/boards/{board_id}/tasks/{approval_task.id}/comments",
            headers={"Authorization": f"Bearer {tokens['Lead']}"},
            json={
                "content": (
                    f"subtask: {code.id}, grund: Bug in core mechanics\n"
                    f"subtask: {deploy.id}, grund: Re-deploy after the fix\n"
                    f"subtask: {verify.id}, grund: Verify after the re-deploy\n"
                ),
                "comment_type": "phase_rewrite_request",
            },
        )
        assert r.status_code in (200, 201), r.text
        import asyncio as _aio
        await _aio.sleep(0)

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        code_f = await s.get(Task, code.id)
        deploy_f = await s.get(Task, deploy.id)
        verify_f = await s.get(Task, verify.id)
    # Fix C: only the upstream starts — no verifier race any more. Dependents
    # stay in_progress-undispatched (done→inbox is forbidden by the prod
    # Transition-Trigger).
    assert code_f.status == "in_progress"
    assert deploy_f.status == "in_progress"
    assert deploy_f.dispatched_at is None
    assert verify_f.status == "in_progress"
    assert verify_f.dispatched_at is None
    assert dispatched == [code.id]
    assert await _pending_approvals(board_id) == []

    # ── Act 2: coder runtime aborts (in the original: turn without sentinel;
    # the bridge now nudges 2x — here the remaining case: budget exhausted,
    # blocker technical_problem is reported) ──────────────────────────
    with triage_redis, telegram as tg:
        r = await client.patch(
            f"/api/v1/agent/boards/{board_id}/tasks/{code.id}",
            headers={"Authorization": f"Bearer {tokens['Coder']}"},
            json={
                "status": "blocked",
                "blocker_type": "technical_problem",
                "blocker_question": "omp turn ended without sentinel — continue?",
            },
        )
        assert r.status_code == 200, r.text
        tg.assert_not_awaited()

    # Fix A stage 1: no operator approval, the lead was informed actionably.
    assert await _pending_approvals(board_id) == []
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        notes = (await s.exec(
            select(TaskComment).where(
                TaskComment.task_id == code.id,
                TaskComment.comment_type == "blocker_lead_notify",
            )
        )).all()
    assert len(notes) == 1

    # ── Act 3: dependency_zombie watchdog runs WHILE the blocker is open ──
    from app.services.watchdog.core import WatchdogService
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        with patch("app.services.watchdog.task_monitor.get_redis",
                   AsyncMock(return_value=fake_redis)), \
             patch("app.services.watchdog.task_monitor.utcnow", _naive_utcnow), \
             patch("app.services.watchdog.task_monitor.emit_event",
                   new_callable=AsyncMock):
            await WatchdogService()._check_dependency_zombies(s)
    # Fix D: no second approval for the same incident.
    assert await _pending_approvals(board_id) == []

    # ── Act 4: lead triages and resolves the blocker itself ──────────────
    with triage_redis, telegram:
        r = await client.post(
            f"/api/v1/agent/boards/{board_id}/tasks/{code.id}/comments",
            headers={"Authorization": f"Bearer {tokens['Lead']}"},
            json={
                "content": "Runtime abort, no real problem — continue with the fix.",
                "comment_type": "resolution",
            },
        )
        assert r.status_code in (200, 201), r.text
        r = await client.patch(
            f"/api/v1/agent/boards/{board_id}/tasks/{code.id}",
            headers={"Authorization": f"Bearer {tokens['Lead']}"},
            json={"status": "in_progress"},
        )
        # The incident core: NO 403 any more for the lead.
        assert r.status_code == 200, f"Lead unblock must not 403: {r.text}"

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        code_f = await s.get(Task, code.id)
    assert code_f.status == "in_progress"

    # ── Act 5: coder delivers the fix → done cascade wakes the waiting
    # Dependent (in_progress-undispatched) ──────────────────────────────
    dispatched.clear()
    with triage_redis, telegram, \
         patch("app.services.dispatch.auto_dispatch_task", new=_capture_dispatch):
        r = await client.post(
            f"/api/v1/agent/boards/{board_id}/tasks/{code.id}/comments",
            headers={"Authorization": f"Bearer {tokens['Coder']}"},
            json={
                "content": (
                    "## Was wurde gemacht\nReplaced intersectBoxes with intersectObjects "  # lang-de-ok: reflection heading
                    "and pushed.\n\n## Was hat funktioniert\nFix + "  # lang-de-ok: reflection heading
                    "local verification via grep.\n\n## Was war unklar\n"  # lang-de-ok: reflection heading
                    "Nothing.\n\n## Lesson fuer Agent-Memory\nCheck API existence "  # lang-de-ok: reflection heading
                    "against the docs before use."
                ),
                "comment_type": "reflection",
            },
        )
        assert r.status_code in (200, 201), r.text
        # Akt 4's Lead-Unblock (blocked -> in_progress) rotiert seither
        # dispatch_attempt_id unbedingt (task_lifecycle.apply_unblock_notify_reset
        # / this PR) — before that the field stayed None for this card throughout the
        # whole chain, so the PATCH below ran without a header. Now
        # a real value stands on the row, and the guard rightly demands it:
        # a real coder (via mc CLI) would have sent exactly this value
        # from /tmp/mc-context.env. The flow stays the same —
        # only the simulated caller now reads the current state
        # instead of ignoring it.
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            code_before_done = await s.get(Task, code.id)
        r = await client.patch(
            f"/api/v1/agent/boards/{board_id}/tasks/{code.id}",
            headers={
                "Authorization": f"Bearer {tokens['Coder']}",
                **(
                    {"X-Dispatch-Attempt-Id": code_before_done.dispatch_attempt_id}
                    if code_before_done.dispatch_attempt_id
                    else {}
                ),
            },
            json={"status": "done"},
        )
        assert r.status_code == 200, r.text
        import asyncio as _aio2
        await _aio2.sleep(0)
    assert deploy.id in dispatched, (
        "Done cascade must dispatch the waiting rewrite dependent"
    )
    assert verify.id not in dispatched, (
        "Verify keeps waiting for deploy (topology order)"
    )

    # ── Final assertion: the whole incident ran WITHOUT operator ────────
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        all_approvals = (await s.exec(
            select(Approval).where(Approval.board_id == board_id)
        )).all()
    assert all_approvals == [], (
        f"The incident replay must NOT produce an operator approval, "
        f"but found: {[(a.action_type, a.status) for a in all_approvals]}"
    )
