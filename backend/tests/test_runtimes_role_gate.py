"""Every state-changing route under /api/v1/runtimes needs at least the
operator role.

Before this, load/unload/delete/download of models, creating runtimes,
start/stop/restart, schedules, autostart, agent sync and the arbitrary-URL
``probe-endpoint`` only required *a* login — a viewer could do all of it.

Two halves:

* structural: every POST/PUT/PATCH/DELETE route of the runtimes routers
  carries a ``require_role`` dependency of operator or higher (new routes are
  covered automatically);
* behavioural: a viewer gets 403 on each of them over HTTP, and an operator
  gets past the gate (shown on ``probe-endpoint`` with the probe stubbed).

Read-only GETs stay open to every logged-in user.
"""
from __future__ import annotations

import re
import uuid

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import ROLE_HIERARCHY, Role, create_access_token
from app.routers import runtime_schedules, runtimes
from tests.conftest import test_engine

MUTATING = {"POST", "PUT", "PATCH", "DELETE"}
OPERATOR_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
VIEWER_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b3")


def _mutating_routes():
    out = []
    for router in (runtimes.router, runtime_schedules.router):
        for route in router.routes:
            for method in sorted(getattr(route, "methods", set()) & MUTATING):
                out.append((method, route))
    return out


def _minimum_role(route) -> Role | None:
    """The strongest ``require_role(...)`` minimum among the route's
    dependencies, or None when it only has ``require_user``."""
    best: Role | None = None
    for dep in route.dependant.dependencies:
        call = dep.call
        if getattr(call, "__qualname__", "") != "require_role.<locals>._check":
            continue
        closure = dict(zip(call.__code__.co_freevars, call.__closure__ or ()))
        cell = closure.get("minimum_role")
        role = cell.cell_contents if cell is not None else None
        if role is not None and (best is None or ROLE_HIERARCHY[role] > ROLE_HIERARCHY[best]):
            best = role
    return best


def _concrete(path: str) -> str:
    # A UUID fits both str and uuid.UUID path params.
    return re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-00000000dead", path)


ROUTES = _mutating_routes()


def test_runtime_routers_have_mutating_routes():
    # Guards the parametrised tests below against an empty list.
    assert len(ROUTES) >= 20


@pytest.mark.parametrize(
    "method,route", ROUTES, ids=[f"{m} {r.path}" for m, r in ROUTES],
)
def test_mutating_runtime_route_requires_operator(method, route):
    role = _minimum_role(route)
    assert role is not None, f"{method} {route.path} only requires a login"
    assert ROLE_HIERARCHY[role] >= ROLE_HIERARCHY[Role.OPERATOR], (
        f"{method} {route.path} requires only {role}"
    )


async def _seed(uid: uuid.UUID, role: str) -> str:
    from app.models.user import User

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        if await s.get(User, uid) is None:
            s.add(User(id=uid, email=f"{role}-rt@mc.local", name=role, role=role, is_active=True))
            await s.commit()
    return create_access_token(str(uid), role)


@pytest.mark.parametrize(
    "method,route", ROUTES, ids=[f"{m} {r.path}" for m, r in ROUTES],
)
async def test_viewer_is_refused_on_mutating_runtime_route(client, method, route):
    token = await _seed(VIEWER_ID, "viewer")
    resp = await client.request(
        method, _concrete(route.path), json={},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403, f"{method} {route.path}: {resp.status_code} {resp.text}"


async def test_operator_passes_the_probe_endpoint_gate(client, monkeypatch):
    async def fake_probe(url: str) -> dict:
        return {"reachable": False, "models": [], "detected_type": None,
                "suggested_model": None, "error": "stub"}

    monkeypatch.setattr(runtimes, "probe_endpoint_url", fake_probe)
    token = await _seed(OPERATOR_ID, "operator")
    resp = await client.post(
        "/api/v1/runtimes/probe-endpoint", json={"url": "http://engine.invalid:1234"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["error"] == "stub"


async def test_viewer_can_still_read_runtimes(client):
    token = await _seed(VIEWER_ID, "viewer")
    resp = await client.get("/api/v1/runtimes", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200, resp.text
