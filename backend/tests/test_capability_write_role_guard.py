"""Role guards on every direct write route of the capabilities routers.

Changing what an agent can do (MCP servers, CLI plugins, skills) and creating
an agent from a template is the operator's decision: a viewer account must
get 403 on every write route, an operator must pass the gate. Routes that
#1134 made admin-only (an MCP manifest carries an arbitrary command) and the
plugin shell stay admin-only.

The write routes are found by introspecting the routers, not from a hand
list: a new write route without an operator (or stricter) role dependency
turns this test red on its own.

Agent tokens are rejected (401) on all of these user routes today and stay
so; agents reach template instantiation only through their own scoped route
(``/api/v1/agent/templates/{id}/instantiate``), which calls the shared helper
``_do_instantiate`` and is not touched here.
"""
from __future__ import annotations

import inspect
import re
import tempfile
import uuid
from pathlib import Path

import pytest
from fastapi.routing import APIRoute
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import ROLE_HIERARCHY, Role
from tests.conftest import test_engine

WRITE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _guarded_routes() -> list[tuple[str, str, APIRoute]]:
    """(method, path, route) for every write route this PR guards."""
    from app.routers import agent_templates, cli_plugins, mcp_servers, skills

    out: list[tuple[str, str, APIRoute]] = []
    for module in (mcp_servers, cli_plugins, skills):
        for route in module.router.routes:
            if not isinstance(route, APIRoute):
                continue  # the plugin-shell websocket has its own admin check
            for method in sorted(route.methods & WRITE_METHODS):
                out.append((method, route.path, route))
    for route in agent_templates.router.routes:
        if isinstance(route, APIRoute) and route.path.endswith("/instantiate"):
            for method in sorted(route.methods & WRITE_METHODS):
                out.append((method, route.path, route))
    return out


def _min_role(route: APIRoute) -> Role | None:
    """The minimum role of the route's ``require_role`` dependency, if any."""
    stack = list(route.dependant.dependencies)
    found: list[Role] = []
    while stack:
        dep = stack.pop()
        call = dep.call
        if call is not None and getattr(call, "__qualname__", "").startswith("require_role."):
            minimum = inspect.getclosurevars(call).nonlocals.get("minimum_role")
            if minimum is not None:
                found.append(Role(minimum))
        stack.extend(dep.dependencies)
    if not found:
        return None
    return max(found, key=lambda r: ROLE_HIERARCHY[r])


GUARDED = _guarded_routes()
_IDS = [f"{m} {p}" for m, p, _ in GUARDED]


def test_introspection_finds_the_write_routes():
    """Guard against an empty or truncated walk silently passing."""
    paths = {(m, p) for m, p, _ in GUARDED}
    assert ("POST", "/api/v1/plugins/install") in paths
    assert ("PUT", "/api/v1/skills/{skill_name}/content") in paths
    assert ("PATCH", "/api/v1/agents/{agent_id}/skills") in paths
    assert ("PATCH", "/api/v1/agents/{agent_id}/mcp-servers") in paths
    assert ("POST", "/api/v1/agent-templates/{template_id}/instantiate") in paths
    assert len(GUARDED) >= 12


@pytest.mark.parametrize("method,path,route", GUARDED, ids=_IDS)
def test_every_write_route_requires_operator_or_higher(method, path, route):
    minimum = _min_role(route)
    assert minimum is not None, f"{method} {path} has no role dependency (plain login is not enough)"
    assert ROLE_HIERARCHY[minimum] >= ROLE_HIERARCHY[Role.OPERATOR], (
        f"{method} {path} requires only {minimum}"
    )


def test_admin_routes_stay_admin():
    """#1134 and the plugin shell: stricter than operator, never loosened."""
    by_key = {(m, p): r for m, p, r in GUARDED}
    for key in [
        ("POST", "/api/v1/mcp-servers"),
        ("DELETE", "/api/v1/mcp-servers/{name}"),
        ("POST", "/api/v1/plugins/shell"),
        ("DELETE", "/api/v1/plugins/shell"),
    ]:
        assert _min_role(by_key[key]) == Role.ADMIN, key


# ── Behaviour: walk every guarded route over HTTP ───────────────────────────

_PARAM = re.compile(r"\{(\w+)(?::\w+)?\}")
_ROLE_BELOW = {Role.OPERATOR: "viewer", Role.ADMIN: "operator"}


def _concrete(path: str) -> str:
    return _PARAM.sub(lambda _m: str(uuid.uuid4()), path)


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


@pytest.fixture
def bridge_calls(monkeypatch):
    """Record CLI-bridge calls instead of reaching a bridge."""
    import app.routers.cli_terminal as cli_terminal

    calls: list[tuple[str, str]] = []

    def _post(path, payload=None, timeout=None):
        calls.append(("POST", path))
        return {"ok": True}

    def _delete(path, *args, **kwargs):
        calls.append(("DELETE", path))
        return {"ok": True}

    monkeypatch.setattr(cli_terminal, "_bridge_post", _post)
    monkeypatch.setattr(cli_terminal, "_bridge_delete", _delete)
    return calls


@pytest.fixture
def sandbox_dirs(monkeypatch):
    """MCP registry and skills directory in a temp dir, never the real home."""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        (root / "mcp").mkdir()
        (root / ".mc" / "skills").mkdir(parents=True)
        monkeypatch.setenv("MC_MCP_REGISTRY_DIR", str(root / "mcp"))
        monkeypatch.setenv("HOME_HOST", str(root))
        yield root


@pytest.mark.parametrize("method,path,route", GUARDED, ids=_IDS)
async def test_role_below_minimum_gets_403_and_changes_nothing(
    client, bridge_calls, sandbox_dirs, method, path, route,
):
    minimum = _min_role(route) or Role.OPERATOR
    await _login_as(client, _ROLE_BELOW[minimum])
    resp = await client.request(method, _concrete(path), json={})
    assert resp.status_code == 403, f"{method} {path}: {resp.status_code} {resp.text}"
    assert bridge_calls == []
    assert list((sandbox_dirs / "mcp").iterdir()) == []
    assert list((sandbox_dirs / ".mc" / "skills").iterdir()) == []


@pytest.mark.parametrize("method,path,route", GUARDED, ids=_IDS)
async def test_minimum_role_passes_the_gate(
    client, bridge_calls, sandbox_dirs, method, path, route,
):
    """At its minimum role the route answers past the role check (dummy ids
    give 404/422 and that is fine — the gate is what is tested here; the
    happy paths below show 2xx)."""
    minimum = _min_role(route) or Role.OPERATOR
    await _login_as(client, str(minimum))
    resp = await client.request(method, _concrete(path), json={})
    assert resp.status_code not in (401, 403), f"{method} {path}: {resp.status_code} {resp.text}"


@pytest.mark.parametrize("method,path,route", GUARDED, ids=_IDS)
async def test_agent_token_stays_rejected(client, bridge_calls, sandbox_dirs, method, path, route):
    await _login_as_agent(client)
    resp = await client.request(method, _concrete(path), json={})
    assert resp.status_code == 401, f"{method} {path}: {resp.status_code} {resp.text}"
    assert bridge_calls == []


# ── Happy paths: operator gets 2xx ──────────────────────────────────────────

async def _agent() -> uuid.UUID:
    from app.models.agent import Agent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent = Agent(name=f"target-{uuid.uuid4().hex[:6]}", role="R", scopes=[])
        s.add(agent)
        await s.commit()
        return agent.id


async def test_operator_can_install_update_and_remove_plugin(client, bridge_calls, sandbox_dirs):
    await _login_as(client, "operator")
    key = "probe-plugin@probe-market"
    assert (await client.post("/api/v1/plugins/install", json={"plugin_key": key})).status_code == 200
    assert (await client.post(f"/api/v1/plugins/{key}/update")).status_code == 200
    assert (await client.delete(f"/api/v1/plugins/{key}")).status_code == 200
    assert bridge_calls == [
        ("POST", "/plugins/install"),
        ("POST", f"/plugins/{key}/update"),
        ("DELETE", f"/plugins/{key}"),
    ]


async def test_operator_can_write_skill_content(client, sandbox_dirs):
    await _login_as(client, "operator")
    resp = await client.put("/api/v1/skills/probe-skill/content", json={"content": "# probe\n"})
    assert resp.status_code == 200, resp.text
    assert (sandbox_dirs / ".mc" / "skills" / "probe-skill" / "SKILL.md").read_text() == "# probe\n"


async def test_operator_can_set_agent_skills(client, sandbox_dirs):
    agent_id = await _agent()
    await _login_as(client, "operator")
    resp = await client.patch(f"/api/v1/agents/{agent_id}/skills", json={"skills": ["probe"]})
    assert resp.status_code == 200, resp.text


async def test_operator_can_assign_mcp_servers(client, sandbox_dirs):
    agent_id = await _agent()
    await _login_as(client, "operator")
    resp = await client.patch(f"/api/v1/agents/{agent_id}/mcp-servers", json={"mcp_servers": []})
    assert resp.status_code == 200, resp.text


async def test_operator_can_instantiate_template(client, monkeypatch):
    import app.routers.agent_templates as tpl_module
    from app.models.agent_template import AgentTemplate
    from app.models.board import Board

    async def _no_provision(*_a, **_k):
        return None

    monkeypatch.setattr(tpl_module, "_provision_agent_background", _no_provision)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="Role Board", slug=f"role-board-{uuid.uuid4().hex[:6]}")
        template = AgentTemplate(name="Probe Template", role="developer")
        s.add(board)
        s.add(template)
        await s.commit()
        board_id, template_id = board.id, template.id

    await _login_as(client, "viewer")
    denied = await client.post(f"/api/v1/agent-templates/{template_id}/instantiate",
                               json={"board_id": str(board_id), "name": "viewer-made"})
    assert denied.status_code == 403, denied.text

    await _login_as(client, "operator")
    resp = await client.post(f"/api/v1/agent-templates/{template_id}/instantiate",
                             json={"board_id": str(board_id), "name": f"op-{uuid.uuid4().hex[:6]}"})
    assert resp.status_code == 201, resp.text
