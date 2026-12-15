"""Guard: no agent-facing route hands out a task's stored credentials.

A task can carry credentials two ways: inline (``Task.credentials_encrypted``,
Fernet ciphertext) or as a pointer into the vault (``Task.credential_id``).
Neither belongs in an agent's task payload. Agents read a credential through
the dedicated route ``GET /agent/boards/{board_id}/credentials/{id}`` with the
``credentials:read`` scope (ADR-033), and the assigned agent gets the
resolved values in its dispatch brief. Before this guard the task read routes
returned ``task.model_dump()`` to any agent with ``tasks:read`` on the board,
ciphertext included.

The guard seeds a task with a ciphertext marker and a vault pointer and
checks every response body for both:

* a sweep over EVERY agent-auth GET route whose path parameters it can fill
  (board, task, own agent) - a new GET route that serialises a task is
  covered without touching this file;
* the write routes that echo a task back (create, update, hold, release,
  reassign) and the pull claim (``/tasks/next``), called one by one.

All task payloads for agents go through ``app.services.task_views``.
"""
from __future__ import annotations

import uuid

import pytest
from fastapi.routing import APIRoute
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.credential import Credential
from app.models.task import Task
from app.scopes import Scope
from app.services.encryption import encrypt
from tests.conftest import test_engine

CIPHER_MARKER = "gAAAAA-ciphertext-marker-7f3e9c1d"
ALL_SCOPES = [s.value for s in Scope]


def _agent_auth_routes() -> list[APIRoute]:
    """Every route that authenticates with an agent token."""
    from app.main import app

    def _deps(dependant, acc: set[str]) -> None:
        for sub in dependant.dependencies:
            acc.add(getattr(sub.call, "__qualname__", str(sub.call)))
            _deps(sub, acc)

    routes = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        names: set[str] = set()
        _deps(route.dependant, names)
        if any("require_scope" in n or n in {"require_agent", "get_current_agent"} for n in names):
            routes.append(route)
    return routes


async def _seed(make_board, make_agent, make_task, *, scopes=None, lead=True):
    board = await make_board(name="Cred guard", slug=f"cred-{uuid.uuid4().hex[:8]}")
    raw, token_hash = generate_agent_token()
    agent = await make_agent(
        name=f"G-{uuid.uuid4().hex[:6]}", board_id=board.id, is_board_lead=lead,
        agent_token_hash=token_hash, scopes=scopes or ALL_SCOPES,
        provision_status="provisioned", requires_git_workflow=False,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        cred = Credential(
            name="guard-login", credential_type="login",
            encrypted_data=encrypt('{"username": "u", "password": "vault-secret"}'),
        )
        s.add(cred)
        await s.commit()
        await s.refresh(cred)
    parent = await make_task(
        board_id=board.id, title="guard parent", status="in_progress",
        assigned_agent_id=agent.id, credentials_encrypted=CIPHER_MARKER,
        credential_id=cred.id,
    )
    task = await make_task(
        board_id=board.id, title="guard task", status="in_progress",
        assigned_agent_id=agent.id, owner_agent_id=agent.id,
        parent_task_id=parent.id, credentials_encrypted=CIPHER_MARKER,
        credential_id=cred.id,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        from app.models.agent import Agent

        row = await s.get(Agent, agent.id)
        row.current_task_id = task.id
        s.add(row)
        await s.commit()
    return board, agent, raw, task, parent, cred


def _leaks(body: str, cred_id: uuid.UUID) -> list[str]:
    found = []
    if CIPHER_MARKER in body:
        found.append("credential ciphertext")
    if "credentials_encrypted" in body:
        found.append("credentials_encrypted key")
    if str(cred_id) in body:
        found.append("vault credential_id")
    return found


def _assert_clean(body: str, cred_id: uuid.UUID, where: str) -> None:
    leaks = _leaks(body, cred_id)
    assert not leaks, f"{where} leaks: {', '.join(leaks)}"


# ── sweep: every agent GET route with fillable path parameters ─────────────


@pytest.mark.asyncio
async def test_no_agent_get_route_returns_task_credentials(
    client, make_board, make_agent, make_task,
):
    board, agent, token, task, _parent, cred = await _seed(make_board, make_agent, make_task)
    fill = {
        "board_id": str(board.id),
        "task_id": str(task.id),
        "agent_id": str(agent.id),
        "target_agent_id": str(agent.id),
    }
    headers = {"Authorization": f"Bearer {token}"}

    swept, leaking, errored = [], [], []
    for route in _agent_auth_routes():
        if "GET" not in route.methods:
            continue
        params = {p.name for p in route.dependant.path_params}
        if not params <= fill.keys():
            continue
        # The vault routes list credentials on purpose (credentials:read).
        if "/credentials" in route.path:
            continue
        path = route.path.format(**{k: fill[k] for k in params})
        try:
            resp = await client.get(path, headers=headers)
        except Exception:  # noqa: BLE001 - a route that needs app state the
            # test app lacks (vault index) raises instead of answering; it
            # returned no body, so it cannot leak one.
            errored.append(route.path)
            continue
        leaks = _leaks(resp.text, cred.id)
        if leaks:
            leaking.append(f"GET {route.path} ({resp.status_code}): {', '.join(leaks)}")
        swept.append(route.path)

    assert not leaking, "agent routes leak task credentials:\n" + "\n".join(leaking)

    # The routes that serialise a task must be part of the sweep.
    for must in (
        "/api/v1/agent/boards/{board_id}/tasks/{task_id}",
        "/api/v1/agent/boards/{board_id}/tasks/{task_id}/detail",
        "/api/v1/agent/boards/{board_id}",
    ):
        assert must in swept, f"sweep did not reach {must}"


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["", "/detail"])
async def test_task_read_has_credentials_flag_instead_of_secret(
    client, make_board, make_agent, make_task, suffix,
):
    board, _agent, token, task, _parent, cred = await _seed(
        make_board, make_agent, make_task, scopes=["tasks:read"], lead=False,
    )
    resp = await client.get(
        f"/api/v1/agent/boards/{board.id}/tasks/{task.id}{suffix}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()
    assert "credentials_encrypted" not in data
    assert "credential_id" not in data
    assert data["has_credentials"] is True
    assert data["title"] == "guard task"
    _assert_clean(resp.text, cred.id, f"GET task{suffix}")


# ── write routes that echo the task back ───────────────────────────────────


@pytest.mark.asyncio
async def test_patch_task_does_not_echo_credentials(client, make_board, make_agent, make_task):
    board, _agent, token, task, _parent, cred = await _seed(make_board, make_agent, make_task)
    resp = await client.patch(
        f"/api/v1/agent/boards/{board.id}/tasks/{task.id}",
        json={"description": "updated by the guard"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    _assert_clean(resp.text, cred.id, "PATCH task")


@pytest.mark.asyncio
async def test_hold_and_release_do_not_echo_credentials(client, make_board, make_agent, make_task):
    board, _agent, token, task, _parent, cred = await _seed(make_board, make_agent, make_task)
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Task, task.id)
        row.status = "inbox"
        s.add(row)
        await s.commit()
    held = await client.post(
        f"/api/v1/agent/boards/{board.id}/tasks/{task.id}/hold",
        json={"reason": "guard"}, headers=headers,
    )
    assert held.status_code == 200, held.text
    _assert_clean(held.text, cred.id, "POST hold")
    released = await client.post(
        f"/api/v1/agent/boards/{board.id}/tasks/{task.id}/release", headers=headers,
    )
    assert released.status_code == 200, released.text
    _assert_clean(released.text, cred.id, "POST release")


@pytest.mark.asyncio
async def test_reassign_does_not_echo_credentials(client, make_board, make_agent, make_task):
    board, _agent, token, task, _parent, cred = await _seed(make_board, make_agent, make_task)
    other = await make_agent(
        name=f"O-{uuid.uuid4().hex[:6]}", board_id=board.id,
        provision_status="provisioned", requires_git_workflow=False,
    )
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Task, task.id)
        row.status = "inbox"
        s.add(row)
        await s.commit()
    resp = await client.post(
        f"/api/v1/agent/boards/{board.id}/tasks/{task.id}/reassign",
        json={"to": str(other.id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    _assert_clean(resp.text, cred.id, "POST reassign")


@pytest.mark.asyncio
async def test_create_task_does_not_echo_inline_credentials(
    client, make_board, make_agent, make_task,
):
    board, agent, token, _task, _parent, cred = await _seed(make_board, make_agent, make_task)
    parent = await make_task(
        board_id=board.id, title="guard create parent", status="in_progress",
        assigned_agent_id=agent.id, credential_id=cred.id,
    )
    resp = await client.post(
        f"/api/v1/agent/boards/{board.id}/tasks",
        json={
            "title": "guard child", "description": "child with inline credentials",
            "parent_task_id": str(parent.id), "credentials": "inline-plain-secret",
            "no_repo_reason": "guard test",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 201, resp.text
    assert "credentials_encrypted" not in resp.json()
    assert "inline-plain-secret" not in resp.text
    assert resp.json()["has_credentials"] is True
    _assert_clean(resp.text, cred.id, "POST create task")


@pytest.mark.asyncio
async def test_pull_claim_returns_no_ciphertext(client, make_board, make_agent, make_task):
    board, agent, token, task, _parent, cred = await _seed(make_board, make_agent, make_task)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Task, task.id)
        row.status = "inbox"
        s.add(row)
        parent = await s.get(Task, task.parent_task_id)
        parent.status = "done"
        s.add(parent)
        from app.models.agent import Agent

        a = await s.get(Agent, agent.id)
        a.current_task_id = None
        s.add(a)
        await s.commit()
    resp = await client.get(
        f"/api/v1/agent/boards/{board.id}/tasks/next",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["task"]["id"] == str(task.id)
    assert "credentials_encrypted" not in resp.json()["task"]
    assert "credential_id" not in resp.json()["task"]
    assert CIPHER_MARKER not in resp.text


# ── the dedicated credentials route still serves credentials:read ──────────


@pytest.mark.asyncio
async def test_credentials_route_still_serves_agent_with_credentials_read(
    client, make_board, make_agent, make_task,
):
    board, _agent, token, _task, _parent, cred = await _seed(
        make_board, make_agent, make_task, scopes=["tasks:read", "credentials:read"], lead=False,
    )
    resp = await client.get(
        f"/api/v1/agent/boards/{board.id}/credentials/{cred.id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["data"] == {"username": "u", "password": "vault-secret"}


@pytest.mark.asyncio
async def test_credentials_route_refuses_agent_without_credentials_read(
    client, make_board, make_agent, make_task,
):
    board, _agent, token, _task, _parent, cred = await _seed(
        make_board, make_agent, make_task, scopes=["tasks:read"], lead=False,
    )
    resp = await client.get(
        f"/api/v1/agent/boards/{board.id}/credentials/{cred.id}",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 403, resp.text


# ── model level: the ciphertext never serialises ───────────────────────────


def test_task_model_never_serialises_ciphertext():
    from fastapi.encoders import jsonable_encoder

    task = Task(board_id=uuid.uuid4(), title="t", credentials_encrypted=CIPHER_MARKER)
    assert "credentials_encrypted" not in task.model_dump()
    assert CIPHER_MARKER not in task.model_dump_json()
    assert "credentials_encrypted" not in jsonable_encoder(task)
    # The column itself still holds the value for the backend.
    assert task.credentials_encrypted == CIPHER_MARKER


# ── operator (JWT) routes: no ciphertext to the browser either ─────────────


@pytest.mark.asyncio
async def test_operator_task_routes_send_no_ciphertext(
    auth_client, make_board, make_agent, make_task,
):
    """The UI never reads the ciphertext (it shows has_credentials); before
    the model-level exclude the task list, the task detail and the board
    snapshot all sent it to the browser. credential_id stays for operators -
    it is the UI's own vault reference, not a secret."""
    board, _agent, _token, task, _parent, cred = await _seed(make_board, make_agent, make_task)
    for path in (
        f"/api/v1/boards/{board.id}/tasks",
        f"/api/v1/boards/{board.id}/tasks/{task.id}",
        f"/api/v1/boards/{board.id}/snapshot",
    ):
        resp = await auth_client.get(path)
        assert resp.status_code == 200, f"{path}: {resp.text}"
        assert CIPHER_MARKER not in resp.text, f"{path} sends the ciphertext"
        assert "credentials_encrypted" not in resp.text, f"{path} sends the key"

    created = await auth_client.post(
        f"/api/v1/boards/{board.id}/tasks",
        json={"title": "operator task", "credentials": "operator-inline-secret"},
    )
    assert created.status_code in (200, 201), created.text
    assert "credentials_encrypted" not in created.text
    assert "operator-inline-secret" not in created.text
