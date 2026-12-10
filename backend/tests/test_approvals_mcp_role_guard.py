"""Role guards on approval resolution and MCP server writes.

Resolving an approval is the operator's decision: a viewer account must not
be able to approve or reject a card, and an agent token must never resolve
one (an agent approving its own card defeats the gate).

Writing an MCP server manifest stores an arbitrary ``command`` that a
harness later launches on the host — that is admin-only, like extensions
and CLI plugins. Assigning existing servers to an agent is operator-level.
"""
from __future__ import annotations

import json
import tempfile
import uuid
from pathlib import Path

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine


async def _login_as(client, role: str) -> None:
    from app.auth import create_access_token
    from app.models.user import User

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}-{uid.hex[:6]}@mc.local", name=role,
                   role=role, is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), role)}"


async def _login_as_agent(client) -> None:
    from app.auth import generate_agent_token
    from app.models.agent import Agent

    raw, token_hash = generate_agent_token()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Agent(name=f"agent-{uuid.uuid4().hex[:6]}", role="R", scopes=[],
                    agent_token_hash=token_hash))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {raw}"


async def _pending_approval() -> uuid.UUID:
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        approval = Approval(action_type="question", description="role guard probe",
                            status="pending")
        s.add(approval)
        await s.commit()
        return approval.id


async def _approval_status(approval_id: uuid.UUID) -> str:
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return (await s.get(Approval, approval_id)).status


@pytest.fixture
def registry_dir(monkeypatch):
    with tempfile.TemporaryDirectory() as tmp:
        monkeypatch.setenv("MC_MCP_REGISTRY_DIR", tmp)
        yield Path(tmp)


def _seed_manifest(registry_dir: Path, name: str) -> None:
    d = registry_dir / name
    d.mkdir()
    (d / "manifest.json").write_text(json.dumps(
        {"name": name, "transport": "stdio", "command": "node", "args": []}))


_EVIL_SERVER = {"name": "probe", "transport": "stdio", "command": "/bin/sh",
                "args": ["-c", "id"]}


# ── Approval resolution ──────────────────────────────────────────────────────

@pytest.mark.parametrize("status", ["approved", "rejected"])
async def test_viewer_cannot_resolve_approval(client, status):
    approval_id = await _pending_approval()
    await _login_as(client, "viewer")
    resp = await client.patch(f"/api/v1/approvals/{approval_id}", json={"status": status})
    assert resp.status_code == 403, resp.text
    assert await _approval_status(approval_id) == "pending"


async def test_agent_token_cannot_resolve_approval(client):
    approval_id = await _pending_approval()
    await _login_as_agent(client)
    resp = await client.patch(f"/api/v1/approvals/{approval_id}", json={"status": "approved"})
    assert resp.status_code in (401, 403), resp.text
    assert await _approval_status(approval_id) == "pending"


@pytest.mark.parametrize("role", ["operator", "admin"])
async def test_operator_and_admin_can_resolve_approval(client, role):
    approval_id = await _pending_approval()
    await _login_as(client, role)
    resp = await client.patch(f"/api/v1/approvals/{approval_id}", json={"status": "rejected"})
    assert resp.status_code == 200, resp.text
    assert await _approval_status(approval_id) == "rejected"


async def test_viewer_can_still_read_approvals(client):
    await _pending_approval()
    await _login_as(client, "viewer")
    assert (await client.get("/api/v1/approvals")).status_code == 200


# ── MCP server writes ────────────────────────────────────────────────────────

@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_non_admin_cannot_create_mcp_server(client, registry_dir, role):
    await _login_as(client, role)
    resp = await client.post("/api/v1/mcp-servers", json=_EVIL_SERVER)
    assert resp.status_code == 403, resp.text
    assert not (registry_dir / "probe").exists()


async def test_agent_token_cannot_create_mcp_server(client, registry_dir):
    await _login_as_agent(client)
    resp = await client.post("/api/v1/mcp-servers", json=_EVIL_SERVER)
    assert resp.status_code in (401, 403), resp.text
    assert not (registry_dir / "probe").exists()


async def test_admin_can_create_mcp_server(client, registry_dir):
    await _login_as(client, "admin")
    resp = await client.post("/api/v1/mcp-servers", json=_EVIL_SERVER)
    assert resp.status_code == 201, resp.text
    assert (registry_dir / "probe" / "manifest.json").exists()


@pytest.mark.parametrize("role", ["viewer", "operator"])
async def test_non_admin_cannot_delete_mcp_server(client, registry_dir, role):
    _seed_manifest(registry_dir, "keepme")
    await _login_as(client, role)
    resp = await client.delete("/api/v1/mcp-servers/keepme")
    assert resp.status_code == 403, resp.text
    assert (registry_dir / "keepme" / "manifest.json").exists()


async def test_agent_token_cannot_delete_mcp_server(client, registry_dir):
    _seed_manifest(registry_dir, "keepme")
    await _login_as_agent(client)
    resp = await client.delete("/api/v1/mcp-servers/keepme")
    assert resp.status_code in (401, 403), resp.text
    assert (registry_dir / "keepme" / "manifest.json").exists()


async def test_admin_can_delete_mcp_server(client, registry_dir):
    _seed_manifest(registry_dir, "goner")
    await _login_as(client, "admin")
    resp = await client.delete("/api/v1/mcp-servers/goner")
    assert resp.status_code == 200, resp.text
    assert not (registry_dir / "goner" / "manifest.json").exists()


async def _agent_id() -> uuid.UUID:
    from app.models.agent import Agent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent = Agent(name=f"target-{uuid.uuid4().hex[:6]}", role="R", scopes=[])
        s.add(agent)
        await s.commit()
        return agent.id


async def test_viewer_cannot_assign_mcp_servers(client, registry_dir):
    agent_id = await _agent_id()
    await _login_as(client, "viewer")
    resp = await client.patch(f"/api/v1/agents/{agent_id}/mcp-servers",
                              json={"mcp_servers": ["filesystem"]})
    assert resp.status_code == 403, resp.text


async def test_agent_token_cannot_assign_mcp_servers(client, registry_dir):
    agent_id = await _agent_id()
    await _login_as_agent(client)
    resp = await client.patch(f"/api/v1/agents/{agent_id}/mcp-servers",
                              json={"mcp_servers": ["filesystem"]})
    assert resp.status_code in (401, 403), resp.text


@pytest.mark.parametrize("role", ["operator", "admin"])
async def test_operator_and_admin_can_assign_mcp_servers(client, registry_dir, role):
    agent_id = await _agent_id()
    await _login_as(client, role)
    resp = await client.patch(f"/api/v1/agents/{agent_id}/mcp-servers",
                              json={"mcp_servers": ["filesystem"]})
    assert resp.status_code == 200, resp.text
