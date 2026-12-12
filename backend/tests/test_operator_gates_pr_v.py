"""Operator gates (Jarvis plan PR V).

1. Approval resolve needs the operator on all three resolvers. The MC route
   checks the login role. The quick-resolve link and the Telegram button
   carry no MC login: they stand for the operator only for the kinds MC
   pushes to those channels. Every other kind (installs, agent creation,
   X posts, ...) is refused there and must be decided in MC.
2. Creating an agent needs the operator role and an explicit, non-empty,
   valid scope list (an empty list means "all scopes" in the model). An
   approval that creates an agent needs the same list before it can be
   approved.
3. ``POST /agents/{id}/reset`` with an agent token needs ``agents:manage``.
4. The session cookie authenticates only live streams and MC file routes,
   and only for GET/HEAD. Everything else needs the bearer header.
"""
from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine


# ── helpers ──────────────────────────────────────────────────────────────────

async def _login_as(client, role: str) -> str:
    from app.auth import create_access_token
    from app.models.user import User

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}-{uid.hex[:6]}@mc.local", name=role,
                   role=role, is_active=True))
        await s.commit()
    token = create_access_token(str(uid), role)
    client.headers["Authorization"] = f"Bearer {token}"
    return token


async def _agent_with_token(scopes: list[str]) -> tuple[uuid.UUID, str]:
    from app.auth import generate_agent_token
    from app.models.agent import Agent

    raw, token_hash = generate_agent_token()
    agent_id = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Agent(id=agent_id, name=f"agent-{agent_id.hex[:6]}", role="developer",
                    scopes=scopes, agent_token_hash=token_hash, agent_runtime="host"))
        await s.commit()
    return agent_id, raw


async def _pending(action_type: str, payload: dict | None = None) -> uuid.UUID:
    from app.models.approval import Approval
    from app.utils import utcnow

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        approval = Approval(action_type=action_type, description="gate probe",
                            status="pending", payload=payload or {},
                            expires_at=utcnow() + timedelta(hours=1))
        s.add(approval)
        await s.commit()
        return approval.id


async def _status(approval_id: uuid.UUID) -> str:
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return (await s.get(Approval, approval_id)).status


# Kinds MC never pushes to Telegram/Slack — a link or button must not
# resolve them (an install card would read "approved" without installing).
NON_CHANNEL_KINDS = ["install_skill", "install_mcp", "spawn_agent", "x_post", "config_change"]


# ── 1. Approval resolve: one gate, three resolvers ──────────────────────────

def test_channel_kinds_are_exactly_the_pushed_kinds():
    """The link/Telegram allowlist is the set of kinds MC pushes there."""
    from app.routers.approvals import CHANNEL_RESOLVABLE_ACTION_TYPES

    assert CHANNEL_RESOLVABLE_ACTION_TYPES == frozenset({
        "blocker_decision", "clarification_question", "dispatch_escalation",
        "lead_escalation", "loop_gate", "group_gate",
    })


@pytest.mark.parametrize("kind", NON_CHANNEL_KINDS)
async def test_quick_resolve_link_refuses_kinds_not_pushed_to_channels(client, kind):
    approval_id = await _pending(kind, {"name": "Probe", "role": "developer"})
    with (
        patch("app.routers.approvals.consume_action_token", new_callable=AsyncMock) as consume,
        patch("app.routers.approvals.emit_event", new_callable=AsyncMock),
    ):
        consume.return_value = {"approval_id": str(approval_id), "action": "approve"}
        resp = await client.post(
            f"/api/v1/approvals/{approval_id}/quick-resolve/confirm",
            data={"token": "t"},
        )
    assert resp.status_code == 403, resp.text
    assert await _status(approval_id) == "pending"


async def test_quick_resolve_link_page_refuses_kinds_not_pushed_to_channels(client):
    approval_id = await _pending("install_skill")
    with patch("app.routers.approvals.peek_action_token", new_callable=AsyncMock) as peek:
        peek.return_value = {"approval_id": str(approval_id), "action": "approve"}
        resp = await client.get(
            f"/api/v1/approvals/{approval_id}/quick-resolve?token=t",
        )
    assert resp.status_code == 403, resp.text
    assert "quick-resolve/confirm" not in resp.text


async def test_quick_resolve_link_still_resolves_a_loop_gate(client):
    approval_id = await _pending("loop_gate")
    with (
        patch("app.routers.approvals.consume_action_token", new_callable=AsyncMock) as consume,
        patch("app.routers.approvals.emit_event", new_callable=AsyncMock),
        patch("app.services.loop_runner.apply_loop_gate_decision", new_callable=AsyncMock),
        patch("app.services.operator_approvals.update_resolved", new_callable=AsyncMock),
    ):
        consume.return_value = {"approval_id": str(approval_id), "action": "reject"}
        resp = await client.post(
            f"/api/v1/approvals/{approval_id}/quick-resolve/confirm",
            data={"token": "t"},
        )
    assert resp.status_code == 200, resp.text
    assert await _status(approval_id) == "rejected"


@pytest.fixture
def _tg_engine():
    with patch("app.database.engine", test_engine):
        yield


@pytest.mark.parametrize("kind", NON_CHANNEL_KINDS)
async def test_telegram_button_refuses_kinds_not_pushed_to_channels(_tg_engine, kind):
    from app.services.telegram_bot import telegram_bot

    approval_id = await _pending(kind)
    assert await telegram_bot._resolve_approval(approval_id, "approve") == "refused"
    assert await _status(approval_id) == "pending"


async def test_telegram_button_answers_refused_and_leaves_card(_tg_engine, monkeypatch):
    from app.config import settings
    from app.services.telegram_bot import telegram_bot

    monkeypatch.setattr(settings, "telegram_chat_id", "42")
    approval_id = await _pending("install_mcp")
    answered = AsyncMock()
    edited = AsyncMock()
    monkeypatch.setattr(telegram_bot, "answer_callback_query", answered)
    monkeypatch.setattr(telegram_bot, "update_resolved_telegram", edited)
    await telegram_bot._handle_callback({
        "id": "cb", "data": f"approve:{approval_id}",
        "message": {"chat": {"id": 42}},
    })
    assert "Mission Control" in answered.await_args.args[1]
    edited.assert_not_awaited()
    assert await _status(approval_id) == "pending"


async def test_mc_route_uses_the_shared_gate(client):
    """Defense in depth: the PATCH handler asks the same gate, so a future
    dependency change cannot silently open it."""
    from app.auth import Role
    from app.routers import approvals as approvals_mod
    from app.models.user import User

    viewer = User(email="v@mc.local", name="v", role="viewer", is_active=True)
    operator = User(email="o@mc.local", name="o", role="operator", is_active=True)
    a = type("A", (), {"action_type": "install_skill"})()
    assert approvals_mod.resolve_refusal(a, channel="mc", user=viewer) is not None
    assert approvals_mod.resolve_refusal(a, channel="mc", user=None) is not None
    assert approvals_mod.resolve_refusal(a, channel="mc", user=operator) is None
    assert approvals_mod.resolve_refusal(a, channel="link") is not None
    assert approvals_mod.resolve_refusal(a, channel="telegram") is not None
    b = type("B", (), {"action_type": "blocker_decision"})()
    assert approvals_mod.resolve_refusal(b, channel="telegram") is None
    assert approvals_mod.MIN_RESOLVE_ROLE == Role.OPERATOR
    with pytest.raises(ValueError):
        approvals_mod.resolve_refusal(b, channel="slack-dm")


# ── 2. Agent creation: operator + explicit scope list ───────────────────────

@pytest.fixture
def _no_provision(monkeypatch):
    import app.routers.agents as agents_module

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr(agents_module, "_auto_provision_cli_bridge", _noop)
    monkeypatch.setattr(agents_module, "_provision_agent_background", _noop)


async def test_viewer_cannot_create_an_agent(client, _no_provision):
    await _login_as(client, "viewer")
    resp = await client.post("/api/v1/agents",
                             json={"name": "Viewer Made", "scopes": ["tasks:read"]})
    assert resp.status_code == 403, resp.text


@pytest.mark.parametrize("scopes", [None, [], ["tasks:read", "root:everything"]])
async def test_create_agent_needs_an_explicit_valid_scope_list(client, _no_provision, scopes):
    await _login_as(client, "operator")
    body: dict = {"name": f"No Scopes {uuid.uuid4().hex[:4]}"}
    if scopes is not None:
        body["scopes"] = scopes
    resp = await client.post("/api/v1/agents", json=body)
    assert resp.status_code == 422, resp.text


async def test_operator_creates_agent_with_explicit_scopes(client, _no_provision):
    await _login_as(client, "operator")
    resp = await client.post("/api/v1/agents", json={
        "name": "Scoped One", "agent_runtime": "manual",
        "scopes": ["tasks:read", "chat:write", "tasks:read"],
    })
    assert resp.status_code == 201, resp.text
    assert resp.json()["scopes"] == ["tasks:read", "chat:write"]


@pytest.mark.parametrize("scopes", [None, [], ["tasks:read", "root:everything"]])
async def test_spawn_card_without_valid_scope_list_cannot_be_approved(auth_client, scopes):
    payload = {"name": "Spawned Probe", "role": "developer", "reason": "probe"}
    if scopes is not None:
        payload["scopes"] = scopes
    approval_id = await _pending("spawn_agent", payload)
    resp = await auth_client.patch(f"/api/v1/approvals/{approval_id}",
                                   json={"status": "approved"})
    assert resp.status_code == 422, resp.text
    assert await _status(approval_id) == "pending"


async def test_spawn_card_without_scope_list_can_still_be_rejected(auth_client):
    approval_id = await _pending("spawn_agent", {"name": "Spawned Probe", "role": "developer"})
    resp = await auth_client.patch(f"/api/v1/approvals/{approval_id}",
                                   json={"status": "rejected"})
    assert resp.status_code == 200, resp.text
    assert await _status(approval_id) == "rejected"


async def test_spawn_card_with_scope_list_creates_agent_with_exactly_those(auth_client, monkeypatch):
    from sqlmodel import select
    from app.models.agent import Agent

    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr("app.services.provisioning.provision_agent_background", _noop)
    approval_id = await _pending("spawn_agent", {
        "name": "Spawned Scoped", "role": "developer", "reason": "probe",
        "scopes": ["tasks:read", "chat:write"],
    })
    resp = await auth_client.patch(f"/api/v1/approvals/{approval_id}",
                                   json={"status": "approved"})
    assert resp.status_code == 200, resp.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent = (await s.exec(select(Agent).where(Agent.name == "Spawned Scoped"))).first()
    assert agent is not None
    assert agent.scopes == ["tasks:read", "chat:write"]


# ── 2b. Agent-made agents: explicit list, never more than the caller holds ──

async def _board_lead(scopes: list[str]) -> tuple[uuid.UUID, str]:
    from app.auth import generate_agent_token
    from app.models.agent import Agent
    from app.models.board import Board

    raw, token_hash = generate_agent_token()
    board_id, agent_id = uuid.uuid4(), uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(id=board_id, name=f"Board {board_id.hex[:6]}", slug=f"b-{board_id.hex[:8]}"))
        await s.commit()
        s.add(Agent(id=agent_id, board_id=board_id, name=f"lead-{agent_id.hex[:6]}",
                    role="orchestrator", is_board_lead=True, scopes=scopes,
                    agent_token_hash=token_hash, agent_runtime="host"))
        await s.commit()
    return agent_id, raw


async def _template(name: str, scopes: list[str]) -> uuid.UUID:
    from app.models.agent_template import AgentTemplate

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        template = AgentTemplate(name=name, role="developer", scopes=scopes)
        s.add(template)
        await s.commit()
        return template.id


@pytest.fixture
def _no_agent_provision(monkeypatch):
    async def _noop(*_a, **_k):
        return None

    monkeypatch.setattr("app.services.provisioning.provision_agent_background", _noop)


LEAD_SCOPES = ["agents:manage", "tasks:read"]


@pytest.mark.parametrize("scopes", [None, [], ["tasks:read", "root:everything"]])
async def test_lead_cannot_create_an_agent_without_an_explicit_valid_list(
    client, _no_agent_provision, scopes,
):
    _, token = await _board_lead(LEAD_SCOPES)
    body: dict = {"name": f"Lead Made {uuid.uuid4().hex[:4]}", "role": "developer"}
    if scopes is not None:
        body["scopes"] = scopes
    resp = await client.post("/api/v1/agent/agents", json=body,
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 422, resp.text


async def test_lead_cannot_grant_a_scope_it_does_not_hold(client, _no_agent_provision):
    _, token = await _board_lead(LEAD_SCOPES)
    resp = await client.post("/api/v1/agent/agents", json={
        "name": "Escalated", "role": "developer",
        "scopes": ["tasks:read", "credentials:read"],
    }, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403, resp.text
    assert "credentials:read" in resp.json()["detail"]


async def test_lead_creates_agent_with_exactly_a_subset_of_its_scopes(client, _no_agent_provision):
    _, token = await _board_lead(LEAD_SCOPES)
    resp = await client.post("/api/v1/agent/agents", json={
        "name": "Lead Scoped", "role": "developer", "scopes": ["tasks:read"],
    }, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["agent"]["scopes"] == ["tasks:read"]


async def test_lead_cannot_instantiate_a_template_wider_than_itself(client, _no_agent_provision):
    _, token = await _board_lead(LEAD_SCOPES)
    # No scopes and a non-role name: the template resolves to every scope.
    template_id = await _template(f"Wide {uuid.uuid4().hex[:4]}", [])
    resp = await client.post(f"/api/v1/agent/templates/{template_id}/instantiate",
                             json={"name": "From Wide"},
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 403, resp.text


async def test_lead_instantiates_a_template_within_its_scopes(client, _no_agent_provision):
    _, token = await _board_lead(LEAD_SCOPES)
    template_id = await _template(f"Narrow {uuid.uuid4().hex[:4]}", ["tasks:read"])
    resp = await client.post(f"/api/v1/agent/templates/{template_id}/instantiate",
                             json={"name": "From Narrow"},
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 201, resp.text
    assert resp.json()["agent"]["scopes"] == ["tasks:read"]


@pytest.mark.parametrize("scopes", [None, [], ["tasks:read", "root:everything"]])
async def test_spawn_request_needs_an_explicit_valid_list(client, scopes):
    _, token = await _board_lead(LEAD_SCOPES)
    body: dict = {"name": f"Spawn {uuid.uuid4().hex[:6]}", "role": "developer", "reason": "probe"}
    if scopes is not None:
        body["scopes"] = scopes
    resp = await client.post("/api/v1/agent/agents/request-spawn", json=body,
                             headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 422, resp.text


async def test_template_spawn_request_carries_the_template_list(client):
    from app.models.approval import Approval

    _, token = await _board_lead(LEAD_SCOPES)
    template_id = await _template(f"Tpl {uuid.uuid4().hex[:4]}", ["tasks:read", "chat:write"])
    resp = await client.post("/api/v1/agent/agents/request-spawn", json={
        "name": f"Spawn {uuid.uuid4().hex[:6]}", "role": "developer", "reason": "probe",
        "template_id": str(template_id),
    }, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        approval = await s.get(Approval, uuid.UUID(resp.json()["approval_id"]))
    assert approval.payload["scopes"] == ["tasks:read", "chat:write"]


async def test_template_spawn_request_for_a_missing_template_is_404(client):
    _, token = await _board_lead(LEAD_SCOPES)
    resp = await client.post("/api/v1/agent/agents/request-spawn", json={
        "name": f"Spawn {uuid.uuid4().hex[:6]}", "role": "developer", "reason": "probe",
        "template_id": str(uuid.uuid4()),
    }, headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 404, resp.text


# ── 3. Agent reset with an agent token needs agents:manage ──────────────────

async def test_agent_token_without_agents_manage_cannot_reset(client):
    target, _ = await _agent_with_token(["tasks:read"])
    _, raw = await _agent_with_token(["tasks:read", "chat:write"])
    client.headers["Authorization"] = f"Bearer {raw}"
    with patch("app.routers.cli_terminal._host_agent_lifecycle",
               new_callable=AsyncMock) as lifecycle:
        resp = await client.post(f"/api/v1/agents/{target}/reset")
    assert resp.status_code == 403, resp.text
    lifecycle.assert_not_awaited()


async def test_agent_token_with_agents_manage_can_reset(client):
    target, _ = await _agent_with_token(["tasks:read"])
    _, raw = await _agent_with_token(["agents:manage"])
    client.headers["Authorization"] = f"Bearer {raw}"
    with patch("app.routers.cli_terminal._host_agent_lifecycle",
               new_callable=AsyncMock) as lifecycle:
        lifecycle.return_value = {"ok": True}
        resp = await client.post(f"/api/v1/agents/{target}/reset")
    assert resp.status_code == 200, resp.text
    lifecycle.assert_awaited_once()


async def test_operator_login_can_still_reset(client):
    target, _ = await _agent_with_token(["tasks:read"])
    await _login_as(client, "operator")
    with patch("app.routers.cli_terminal._host_agent_lifecycle",
               new_callable=AsyncMock) as lifecycle:
        lifecycle.return_value = {"ok": True}
        resp = await client.post(f"/api/v1/agents/{target}/reset")
    assert resp.status_code == 200, resp.text


# ── 4. Session cookie: streams and file routes only ─────────────────────────

@pytest.fixture
async def cookie_only(client):
    token = await _login_as(client, "admin")
    client.headers.pop("Authorization")
    client.cookies.set("mc_sse_token", token)
    try:
        yield client
    finally:
        client.cookies.clear()


@pytest.mark.parametrize("method,path", [
    ("GET", "/api/v1/auth/me"),
    ("GET", "/api/v1/agents"),
    ("GET", "/api/v1/approvals"),
    ("POST", "/api/v1/auth/logout"),
])
async def test_cookie_is_refused_outside_streams_and_file_routes(cookie_only, method, path):
    resp = await cookie_only.request(method, path)
    assert resp.status_code == 401, resp.text


async def test_cookie_still_opens_an_mc_file_route(cookie_only):
    # Auth passes; the reference does not exist → 404, not 401.
    resp = await cookie_only.get(f"/api/v1/references/{uuid.uuid4()}/download")
    assert resp.status_code == 404, resp.text


async def test_bearer_header_still_opens_every_route(client):
    await _login_as(client, "admin")
    assert (await client.get("/api/v1/auth/me")).status_code == 200


def test_every_cookie_route_exists_as_a_get_route():
    """A renamed file route would silently lose its cookie (and break the
    operator's <img>/<a href>) — the allowlist must match the app."""
    from fastapi.routing import APIRoute

    from app.auth import COOKIE_FILE_ROUTES
    from app.main import app

    get_paths: set[str] = set()

    def walk(routes):
        for r in routes:
            if isinstance(r, APIRoute) and "GET" in r.methods:
                get_paths.add(r.path)
            inner = getattr(r, "original_router", None)
            if inner is not None:
                walk(inner.routes)

    walk(app.routes)
    missing = sorted(p for p in COOKIE_FILE_ROUTES if p not in get_paths)
    assert not missing, missing
    streams = sorted(p for p in get_paths if p.endswith("/stream"))
    assert streams, "expected SSE stream routes"


@pytest.mark.parametrize("method,path,allowed", [
    ("GET", "/api/v1/files/content", True),
    ("HEAD", "/api/v1/files/content", True),
    ("GET", "/api/v1/agents/stream", True),
    ("GET", "/api/v1/agents/{agent_id}/chat/stream", True),
    ("POST", "/api/v1/files/content", False),
    ("GET", "/api/v1/auth/me", False),
    ("GET", "/api/v1/agents/{agent_id}", False),
    ("GET", "/api/v1/streamers", False),
    (None, None, False),
])
def test_cookie_route_rule(method, path, allowed):
    from app.auth import _cookie_route_allowed

    route = type("R", (), {"path": path})() if path else None
    req = type("Q", (), {"method": method or "GET", "scope": {"route": route} if route else {}})()
    assert _cookie_route_allowed(req) is allowed
