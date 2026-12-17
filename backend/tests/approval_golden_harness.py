"""Behaviour snapshot of every approval kind (ADR-110 PR 3, golden harness).

Recorded on ``main`` before the approval registry landed; the registry
refactor must leave every line of it unchanged. Per kind it drives:

- **resolve** through ``PATCH /api/v1/approvals/{id}`` as viewer, operator
  and admin, approve and reject: status code, the row afterwards, the task
  afterwards, the events written, which side effect ran;
- **gate**: ``resolve_refusal`` for the quick link and the Telegram button;
- **expiry**: one pass of the watchdog's ``_check_expired_approvals``;
- **create** through the agent route ``POST /agent/boards/{id}/approvals``.

Outward effects (install executor, X post, provisioning, dispatch, loop and
group gates, channel mirror) are replaced by recorders; everything else is
the real code against the test database.

Regenerate only on purpose: ``MC_REGEN_APPROVAL_GOLDEN=1 pytest
tests/test_approval_kinds_golden.py`` — and say in the PR which lines moved
and why.
"""
from __future__ import annotations

import json
import re
import uuid
from contextlib import ExitStack
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from sqlalchemy import delete
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine

GOLDEN = Path(__file__).parent / "fixtures" / "approval_kinds_golden.json"

# Every approval kind MC itself creates (or that an agent names on the
# agent route), as of the snapshot. Install kinds: ADR-015/016.
KINDS: tuple[str, ...] = (
    # core-handled in resolve_approval
    "blocker_decision", "promote_approval", "visual_review", "clarification_question",
    "loop_gate", "group_gate", "spawn_agent", "x_post",
    "install_skill", "uninstall_skill", "install_plugin", "uninstall_plugin",
    "install_mcp", "uninstall_mcp",
    # created by core, handled by hooks or nobody
    "dispatch_escalation", "lead_escalation", "review_escalation", "review_stuck",
    "dependency_zombie", "bench_result", "comms_continue", "credential_read",
    "import_persona", "adr_gate", "spawn_timeout",
    # free kinds agents name on the agent route (autonomy defaults, TOOLS.md example)
    "deploy", "external_post", "config_change", "browser_action", "question",
    "code_change", "mark_done", "recovery_failed", "deployment",
)

# Task state each kind is raised in (the state its handler acts on).
_TASK_STATE = {
    "blocker_decision": {"status": "blocked"},
    "clarification_question": {"status": "blocked"},
    "promote_approval": {"status": "inbox", "dispatch_phase": "planning"},
    "visual_review": {"status": "review"},
    "review_stuck": {"status": "review"},
    "dispatch_escalation": {"status": "inbox"},
}

_PAYLOAD = {
    "spawn_agent": {"name": "Spawned One", "role": "developer", "scopes": ["tasks:read"]},
    "x_post": {"text": "hello"},
    "clarification_question": {"question": "which one?"},
    "blocker_decision": {"reason": "stuck"},
}

_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_HEX32 = re.compile(r"\b[0-9a-f]{32}\b")


def norm(value):
    """Ids out, so two runs compare equal."""
    if isinstance(value, str):
        return _HEX32.sub("<hex>", _UUID.sub("<uuid>", value))
    if isinstance(value, dict):
        return {k: norm(v) for k, v in sorted(value.items())}
    if isinstance(value, (list, tuple)):
        return [norm(v) for v in value]
    return value


def _install_payload(kind: str, target_id: uuid.UUID) -> dict:
    return {
        "name": "web-perf", "source": "~/.mc/skills/web-perf",
        "target_agent_id": str(target_id), "target_agent_name": "Golden Target",
        "requester_agent_id": str(target_id), "requester_agent_name": "Golden Target",
    }


async def seed(kind: str, *, status: str = "pending", expired: bool = False) -> SimpleNamespace:
    from app.models.agent import Agent
    from app.models.approval import Approval
    from app.models.board import Board
    from app.models.task import Task
    from app.utils import utcnow

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="Golden", slug=f"golden-{uuid.uuid4().hex[:8]}")
        s.add(board)
        await s.commit()
        agent = Agent(name="Golden Target", role="developer", board_id=board.id,
                      agent_runtime="cli-bridge", cli_skills=[])
        s.add(agent)
        await s.commit()
        state = _TASK_STATE.get(kind, {"status": "inbox"})
        task = Task(board_id=board.id, title="golden task", assigned_agent_id=agent.id, **state)
        s.add(task)
        await s.commit()
        if kind.startswith(("install_", "uninstall_")):
            payload = _install_payload(kind, agent.id)
        else:
            payload = dict(_PAYLOAD.get(kind, {"note": "golden"}))
        approval = Approval(
            board_id=board.id, agent_id=agent.id, task_id=task.id, action_type=kind,
            description=f"golden {kind}", payload=payload, status=status,
            expires_at=(utcnow() - timedelta(minutes=1)) if expired else utcnow() + timedelta(hours=1),
        )
        s.add(approval)
        await s.commit()
        return SimpleNamespace(board=board, agent=agent, task=task, approval=approval)


async def _events() -> list:
    from app.models.activity import ActivityEvent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rows = (await s.exec(select(ActivityEvent).order_by(ActivityEvent.created_at))).all()  # type: ignore[attr-defined]
    return [
        norm({"type": r.event_type, "title": r.title, "severity": r.severity,
              "detail_keys": sorted((r.detail or {}).keys())})
        for r in rows
    ]


async def clear_events() -> None:
    from app.models.activity import ActivityEvent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await s.exec(delete(ActivityEvent))  # type: ignore[call-overload]
        await s.commit()


async def snapshot(seeded) -> dict:
    from app.models.agent import Agent
    from app.models.approval import Approval
    from app.models.task import Task

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(Approval, seeded.approval.id)
        t = await s.get(Task, seeded.task.id)
        tasks = (await s.exec(select(Task).where(Task.board_id == seeded.board.id))).all()
        agents = (await s.exec(select(Agent).where(Agent.board_id == seeded.board.id))).all()
    return norm({
        "approval": {
            "status": a.status, "resolver_note": a.resolver_note,
            "failure_reason": a.failure_reason, "resolved": a.resolved_at is not None,
            "payload_keys": sorted((a.payload or {}).keys()),
        },
        "task_status": t.status if t else None,
        "tasks_on_board": len(tasks),
        "agents_on_board": sorted(x.name for x in agents),
        "events": await _events(),
    })


class Recorders:
    """The outward effects, each a recorder."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def _rec(self, name: str, result=None):
        async def _fn(*args, **kwargs):
            self.calls.append(name)
            return result
        return _fn

    def enter(self, stack: ExitStack) -> None:
        from app.verticals import hooks

        install_result = SimpleNamespace(result="success", error=None, installed_version="1.0",
                                         install_log_id=uuid.uuid4())

        class _Exec:
            def __init__(inner, session):  # noqa: N805
                pass

            async def execute(inner, approval):  # noqa: N805
                self.calls.append("install_executor")
                return install_result

        def _tracked(coro, *a, **k):
            self.calls.append("tracked_task")
            coro.close()

        stack.enter_context(patch("app.services.request_kinds.install.InstallExecutor", _Exec))
        stack.enter_context(patch("app.services.x_publisher.post_text",
                                  self._rec("x_post_text", {"ok": True, "url": "https://x.test/1"})))
        stack.enter_context(patch("app.services.x_publisher.post_media",
                                  self._rec("x_post_media", {"ok": True, "url": "https://x.test/1"})))
        stack.enter_context(patch("app.utils.create_tracked_task", _tracked))
        stack.enter_context(patch("app.services.provisioning.provision_agent_background",
                                  self._rec("provision")))
        stack.enter_context(patch("app.services.loop_runner.apply_loop_gate_decision",
                                  self._rec("loop_gate_decision")))
        stack.enter_context(patch("app.services.group_runner.apply_group_gate_decision",
                                  self._rec("group_gate_decision")))
        stack.enter_context(patch("app.services.dispatch_gating.promote_task_to_ready",
                                  self._rec("promote_task_to_ready")))
        stack.enter_context(patch("app.services.operator_approvals.update_resolved",
                                  self._rec("channel_mirror")))
        stack.enter_context(patch("app.services.operator_approvals.send_approval",
                                  self._rec("channel_send")))
        stack.enter_context(patch("app.services.secrets_helper.upsert_agent_token_secret",
                                  self._rec("token_secret")))

        async def _hook(session, approval, status):
            self.calls.append(f"vertical_hook:{status}")

        stack.enter_context(patch.object(hooks, "approval_resolved_hooks", [_hook]))
        stack.enter_context(patch.object(hooks, "x_post_resolved_hooks", []))


async def login(client, role: str) -> None:
    from app.auth import create_access_token
    from app.models.user import User

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"golden-{role}-{uid.hex[:6]}@mc.local", name=f"golden {role}",
                   role=role, is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), role)}"


async def resolve_case(client, kind: str, role: str, status: str) -> dict:
    await clear_events()
    seeded = await seed(kind)
    await login(client, role)
    rec = Recorders()
    with ExitStack() as stack:
        rec.enter(stack)
        resp = await client.patch(f"/api/v1/approvals/{seeded.approval.id}",
                                  json={"status": status, "resolver_note": "golden note"})
    out = await snapshot(seeded)
    out["http"] = resp.status_code
    out["calls"] = rec.calls
    return out


def gate_case(kind: str) -> dict:
    from app.routers.approvals import resolve_refusal

    row = SimpleNamespace(action_type=kind)
    return {ch: resolve_refusal(row, channel=ch) for ch in ("link", "telegram")}


async def expiry_case(kind: str) -> dict:
    from app.services.watchdog.health_checks import HealthChecksMixin

    await clear_events()
    seeded = await seed(kind, expired=True)
    rec = Recorders()
    with ExitStack() as stack:
        rec.enter(stack)
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            await HealthChecksMixin()._check_expired_approvals(s)
    out = await snapshot(seeded)
    out["calls"] = rec.calls
    return out


async def create_case(client, kind: str) -> dict:
    from app.auth import generate_agent_token
    from app.models.agent import Agent
    from app.models.approval import Approval
    from app.models.board import Board
    from app.utils import utcnow

    await clear_events()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="Golden create", slug=f"golden-c-{uuid.uuid4().hex[:8]}")
        s.add(board)
        await s.commit()
        raw, token_hash = generate_agent_token()
        agent = Agent(name="Golden Asker", role="developer", board_id=board.id,
                      scopes=["approvals:create"], agent_token_hash=token_hash,
                      agent_runtime="cli-bridge")
        s.add(agent)
        await s.commit()
    client.headers["Authorization"] = f"Bearer {raw}"
    body = {"action_type": kind, "description": f"please {kind}",
            "payload": {"k": "v"}, "confidence": 0.5}
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", json=body)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rows = (await s.exec(select(Approval).where(Approval.board_id == board.id))).all()
    stored = None
    if rows:
        r = rows[0]
        hours = None
        if r.expires_at is not None:
            from app.utils import ensure_aware
            hours = round((ensure_aware(r.expires_at) - utcnow()).total_seconds() / 3600)
        stored = {"status": r.status, "autonomy_level": r.autonomy_level, "description": r.description,
                  "payload": r.payload, "confidence": r.confidence, "agent": r.agent_id == agent.id,
                  "expires_in_h": hours, "task_id": r.task_id}
    body = resp.json()
    return norm({
        "http": resp.status_code,
        "body_status": body.get("status") if isinstance(body, dict) else None,
        "rows": len(rows), "stored": stored, "events": await _events(),
    })


def load_golden() -> dict:
    return json.loads(GOLDEN.read_text())


def write_golden(data: dict) -> None:
    GOLDEN.parent.mkdir(parents=True, exist_ok=True)
    GOLDEN.write_text(json.dumps(data, indent=1, sort_keys=True, ensure_ascii=False) + "\n")
