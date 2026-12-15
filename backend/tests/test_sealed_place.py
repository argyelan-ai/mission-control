"""ADR-110 PR 1 — the sealed flag, the scopes, the opt-in set, no work.

- ``agents.sealed`` is set only at creation; a sealed row has a board, no
  Discord channel and a non-empty scope list within SEALED_ALLOWED — on
  every write path (model listeners), not only on the create route;
- one opt-in set: the empty-list fallback never grants comms:talk,
  chats:read or requests:create;
- the two own-chat PUTs accept chat:write or chat:session;
- ``require_unsealed`` closes the task loop; a sealed place is left out of
  dispatch, assignment and groups; its heartbeat takes idle/working only;
- ``/agent/me`` reports ``sealed`` and the effective scopes; a cached
  token entry stops matching when the seal or the scopes change;
- the web search needs ``web:search`` for an agent token.
"""
from __future__ import annotations

import uuid

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import _agent_token_cache_key, generate_agent_token
from app.models.agent import Agent, SealedPlaceError
from app.scopes import (
    ALL_SCOPES,
    DEFAULT_ALL_SCOPES,
    DEFAULT_SCOPES,
    OPT_IN_SCOPES,
    SEALED_ALLOWED,
    AgentRole,
    Scope,
    get_agent_effective_scopes,
)
from tests.conftest import test_engine

SEALED_SCOPES = ["tasks:read", "project:read", "chat:session", "heartbeat"]


async def _sealed(make_board, make_agent, **kw):
    board = kw.pop("board", None) or await make_board(slug=f"s-{uuid.uuid4().hex[:8]}")
    raw, token_hash = generate_agent_token()
    agent = await make_agent(
        name=f"Sealed-{uuid.uuid4().hex[:6]}", board_id=board.id, sealed=True,
        scopes=kw.pop("scopes", SEALED_SCOPES), agent_token_hash=token_hash, **kw,
    )
    return board, agent, raw


async def _plain(make_board, make_agent, board=None, **kw):
    board = board or await make_board(slug=f"p-{uuid.uuid4().hex[:8]}")
    raw, token_hash = generate_agent_token()
    kw.setdefault("scopes", list(DEFAULT_ALL_SCOPES))
    agent = await make_agent(
        name=f"Plain-{uuid.uuid4().hex[:6]}", board_id=board.id, agent_token_hash=token_hash, **kw,
    )
    return board, agent, raw


def _h(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


# ── scopes and the opt-in set ─────────────────────────────────────────


def test_new_scopes_exist():
    for value in ("chats:read", "requests:create", "chat:session", "web:search"):
        assert value in ALL_SCOPES


def test_opt_in_set_is_exactly_the_three():
    assert OPT_IN_SCOPES == {"comms:talk", "chats:read", "requests:create"}


def test_sealed_allowed_is_the_adr_set():
    assert SEALED_ALLOWED == {
        "tasks:read", "project:read", "chats:read", "chat:session", "requests:create", "heartbeat",
    }
    assert "web:search" not in SEALED_ALLOWED  # E4


def test_empty_list_fallback_never_grants_an_opt_in_scope():
    effective = set(get_agent_effective_scopes(Agent(name="x", scopes=[])))
    assert effective == set(ALL_SCOPES) - OPT_IN_SCOPES
    assert not (effective & OPT_IN_SCOPES)
    assert {"chat:session", "web:search"} <= effective


def test_role_defaults_never_hold_an_opt_in_scope():
    for role, scopes in DEFAULT_SCOPES.items():
        assert not (set(scopes) & OPT_IN_SCOPES), role


def test_explicit_opt_in_counts_when_listed():
    agent = Agent(name="x", scopes=["tasks:read", "chats:read"])
    assert "chats:read" in get_agent_effective_scopes(agent)


def test_sealed_effective_scopes_capped_and_empty_grants_nothing():
    assert get_agent_effective_scopes(Agent(name="x", sealed=True, scopes=[])) == []
    capped = get_agent_effective_scopes(Agent(name="x", sealed=True, scopes=["tasks:read", "tasks:write"]))
    assert capped == ["tasks:read"]


def test_comms_talk_reads_the_same_opt_in_rule():
    from app.services.comms_directory import agent_may_talk

    assert not agent_may_talk(Agent(name="x", scopes=[]))
    assert agent_may_talk(Agent(name="x", scopes=["comms:talk"]))
    assert not agent_may_talk(Agent(name="x", sealed=True, scopes=["comms:talk", "tasks:read"]))


def test_lead_role_default_lost_only_opt_in_scopes():
    assert set(DEFAULT_SCOPES[AgentRole.LEAD]) == set(ALL_SCOPES) - OPT_IN_SCOPES


# ── the flag: validators on every write path ───────────────────────────


@pytest.mark.asyncio
async def test_create_route_seals_a_valid_row(auth_client, make_board):
    board = await make_board(slug="seal-create")
    resp = await auth_client.post("/api/v1/agents", json={
        "name": "Right Hand", "board_id": str(board.id), "agent_runtime": "manual",
        "scopes": SEALED_SCOPES, "sealed": True,
    })
    assert resp.status_code == 201, resp.text
    assert resp.json()["sealed"] is True
    assert resp.json()["token"]
    async with AsyncSession(test_engine) as s:
        row = await s.get(Agent, uuid.UUID(resp.json()["id"]))
        assert row.sealed is True
        assert row.provision_status == "local"  # never provisioned as a fleet agent


@pytest.mark.asyncio
@pytest.mark.parametrize("body,needle", [
    ({"scopes": SEALED_SCOPES}, "board"),
    ({"scopes": ["tasks:read", "tasks:write"], "board": True}, "outside the sealed set"),
    ({"scopes": ["tasks:read", "web:search"], "board": True}, "web:search"),
    ({"scopes": ["tasks:read", "comms:talk"], "board": True}, "comms:talk"),
])
async def test_create_route_refuses_an_invalid_sealed_row(auth_client, make_board, body, needle):
    payload = {"name": f"Bad-{uuid.uuid4().hex[:4]}", "agent_runtime": "manual", "sealed": True,
               "scopes": body["scopes"]}
    if body.get("board"):
        payload["board_id"] = str((await make_board(slug=f"b-{uuid.uuid4().hex[:6]}")).id)
    resp = await auth_client.post("/api/v1/agents", json=payload)
    assert resp.status_code == 422, resp.text
    assert needle in resp.text


@pytest.mark.asyncio
async def test_create_route_refuses_empty_scopes_for_sealed(auth_client, make_board):
    board = await make_board(slug="seal-empty")
    resp = await auth_client.post("/api/v1/agents", json={
        "name": "Empty", "board_id": str(board.id), "agent_runtime": "manual", "scopes": [], "sealed": True,
    })
    assert resp.status_code == 422


@pytest.mark.asyncio
async def test_sealed_cannot_be_set_after_creation(make_board, make_agent):
    """Sabotage target: the before_update listener."""
    _board, agent, _raw = await _plain(make_board, make_agent, scopes=SEALED_SCOPES)
    async with AsyncSession(test_engine) as s:
        row = await s.get(Agent, agent.id)
        row.sealed = True
        s.add(row)
        with pytest.raises(SealedPlaceError, match="only when it is created"):
            await s.commit()


@pytest.mark.asyncio
async def test_patch_route_cannot_seal(auth_client, make_board, make_agent):
    _board, agent, _raw = await _plain(make_board, make_agent, scopes=SEALED_SCOPES)
    resp = await auth_client.patch(f"/api/v1/agents/{agent.id}", json={"sealed": True})
    assert resp.status_code == 200, resp.text  # unknown field: ignored, never applied
    async with AsyncSession(test_engine) as s:
        assert (await s.get(Agent, agent.id)).sealed is False


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value,needle", [
    ("discord_channel_id", "123", "Discord"),
    ("board_id", None, "board"),
    ("scopes", [], "non-empty"),
    ("scopes", ["tasks:read", "deploy:execute"], "deploy:execute"),
])
async def test_sealed_row_rules_hold_on_update(make_board, make_agent, field, value, needle):
    _board, agent, _raw = await _sealed(make_board, make_agent)
    async with AsyncSession(test_engine) as s:
        row = await s.get(Agent, agent.id)
        setattr(row, field, value)
        s.add(row)
        with pytest.raises(SealedPlaceError, match=needle):
            await s.commit()


@pytest.mark.asyncio
async def test_sealed_row_rules_hold_on_insert(make_agent):
    with pytest.raises(SealedPlaceError):
        await make_agent(name="No board", sealed=True, scopes=SEALED_SCOPES)


@pytest.mark.asyncio
async def test_patch_breaking_a_sealed_rule_answers_422(auth_client, make_board, make_agent):
    _board, agent, _raw = await _sealed(make_board, make_agent)
    resp = await auth_client.patch(f"/api/v1/agents/{agent.id}/assign-board", json={"board_id": None})
    assert resp.status_code == 422, resp.text
    assert "board" in resp.json()["detail"]
    async with AsyncSession(test_engine) as s:
        assert (await s.get(Agent, agent.id)).board_id is not None


# ── /agent/me ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agent_me_reports_sealed_and_effective_scopes(client, make_board, make_agent):
    _b, _sealed_agent, sealed_raw = await _sealed(make_board, make_agent)
    me = (await client.get("/api/v1/agent/me", headers=_h(sealed_raw))).json()
    assert me["sealed"] is True
    assert sorted(me["effective_scopes"]) == sorted(SEALED_SCOPES)

    _b, _plain_agent, plain_raw = await _plain(make_board, make_agent, scopes=[])
    me = (await client.get("/api/v1/agent/me", headers=_h(plain_raw))).json()
    assert me["sealed"] is False
    assert set(me["effective_scopes"]) == set(ALL_SCOPES) - OPT_IN_SCOPES


# ── token cache purge ─────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["scopes", "unseal", "token"])
async def test_cached_token_entry_is_purged_on_change(session, make_board, isolate_redis_singleton, change):
    from app.auth import _resolve_agent_from_token

    board = await make_board(slug=f"c-{uuid.uuid4().hex[:6]}")
    raw, token_hash = generate_agent_token()
    agent = Agent(name="Cache", board_id=board.id, sealed=True, scopes=list(SEALED_SCOPES),
                  agent_token_hash=token_hash, agent_runtime="manual")
    session.add(agent)
    await session.commit()
    await session.refresh(agent)

    assert (await _resolve_agent_from_token(raw, session)).id == agent.id
    key = _agent_token_cache_key(raw)
    before = await isolate_redis_singleton.get(key)
    assert before is not None

    if change == "scopes":
        agent.scopes = ["tasks:read", "heartbeat"]
    elif change == "unseal":
        agent.sealed = False
    else:
        agent.agent_token_hash = generate_agent_token()[1]
    session.add(agent)
    await session.commit()

    # The old entry no longer matches the row: purged on the next lookup.
    resolved = await _resolve_agent_from_token(raw, session)
    after = await isolate_redis_singleton.get(key)
    if change == "token":
        assert resolved is None
        assert after is None
    else:
        assert resolved.id == agent.id
        assert after is not None and after != before


# ── own-chat PUTs: chat:write or chat:session ─────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes,ok", [
    (["chat:session"], True),
    (["chat:write"], True),
    (["tasks:read"], False),
])
async def test_own_chat_puts_accept_chat_write_or_chat_session(
    client, make_board, make_agent, monkeypatch, scopes, ok,
):
    from app.config import settings
    from app.models.chat_record import Chat

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    _b, agent, raw = await _plain(make_board, make_agent, scopes=scopes)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = Chat(title="own", legacy_agent_id=agent.id)
        s.add(chat)
        await s.commit()
    resp = await client.put(
        f"/api/v1/chat-record/agent/me/chats/{chat.id}/native-session",
        json={"nativeSessionId": str(uuid.uuid4())}, headers=_h(raw),
    )
    if ok:
        assert resp.status_code not in (401, 403), resp.text
    else:
        assert resp.status_code == 403
    resp = await client.put(
        f"/api/v1/chat-record/agent/me/chats/{chat.id}/switch/{uuid.uuid4()}/result",
        json={"status": "failed"}, headers=_h(raw),
    )
    if ok:
        assert resp.status_code not in (401, 403), resp.text
    else:
        assert resp.status_code == 403


# ── require_unsealed: no work for a sealed place ──────────────────────

TASK_LOOP = [
    ("GET", "/api/v1/agent/me/poll"),
    ("GET", "/api/v1/agent/me/active-task-recovery"),
    ("POST", "/api/v1/agent/me/recover-task"),
    ("GET", "/api/v1/agent/me/inbox"),
    ("POST", "/api/v1/agent/me/inbox/ack"),
    ("POST", "/api/v1/agent/heartbeat"),
    ("GET", "/api/v1/agent/boards/{board_id}/tasks/next"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", TASK_LOOP)
async def test_task_loop_refuses_a_sealed_token(client, make_board, make_agent, method, path):
    board, _agent, raw = await _sealed(make_board, make_agent)
    resp = await client.request(method, path.format(board_id=board.id), json={}, headers=_h(raw))
    assert resp.status_code == 403, resp.text
    assert "sealed" in resp.text


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", TASK_LOOP)
async def test_task_loop_still_open_for_a_plain_agent(client, make_board, make_agent, method, path):
    board, _agent, raw = await _plain(make_board, make_agent)
    resp = await client.request(method, path.format(board_id=board.id), json={}, headers=_h(raw))
    assert resp.status_code != 403 or "sealed" not in resp.text, resp.text


# ── heartbeat: idle / working only ─────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("status_value,code", [("idle", 200), ("working", 200), ("online", 422), ("blocked", 422)])
async def test_sealed_heartbeat_takes_two_statuses(client, make_board, make_agent, status_value, code):
    _b, agent, raw = await _sealed(make_board, make_agent)
    resp = await client.post(
        "/api/v1/agent/me/heartbeat", json={"status": status_value, "context_pct": 50}, headers=_h(raw),
    )
    assert resp.status_code == code, resp.text
    if code == 200:
        async with AsyncSession(test_engine) as s:
            row = await s.get(Agent, agent.id)
            assert row.context_tokens in (0, None)  # nothing else stored
            assert row.current_task_id is None


@pytest.mark.asyncio
async def test_plain_heartbeat_unchanged(client, make_board, make_agent):
    _b, _agent, raw = await _plain(make_board, make_agent)
    resp = await client.post("/api/v1/agent/me/heartbeat", json={"status": "online"}, headers=_h(raw))
    assert resp.status_code == 200, resp.text


# ── dispatch, assignment, groups ──────────────────────────────────────


@pytest.mark.asyncio
async def test_dispatch_never_targets_a_sealed_place(make_board, make_agent, make_task):
    from app.services.dispatch import find_dispatch_target

    board, sealed_agent, _raw = await _sealed(make_board, make_agent, is_board_lead=True, role="orchestrator")
    task = await make_task(board_id=board.id, title="work")
    async with AsyncSession(test_engine) as s:
        target, reason = await find_dispatch_target(s, task, board.id)
    assert target is None or target.id != sealed_agent.id, reason

    _b, plain, _raw = await _plain(make_board, make_agent, board=board)
    async with AsyncSession(test_engine) as s:
        target, _reason = await find_dispatch_target(s, task, board.id)
    assert target is not None and target.id == plain.id


@pytest.mark.asyncio
async def test_check_dispatch_allowed_refuses_a_sealed_place(make_board, make_agent, make_task):
    from app.services.operations import check_dispatch_allowed

    board, agent, _raw = await _sealed(make_board, make_agent)
    task = await make_task(board_id=board.id, title="work")
    async with AsyncSession(test_engine) as s:
        allowed, reason = await check_dispatch_allowed(task, agent, s)
    assert allowed is False and "sealed" in reason


@pytest.mark.asyncio
async def test_a_task_is_never_assigned_to_a_sealed_place(make_board, make_agent, make_task):
    board, agent, _raw = await _sealed(make_board, make_agent)
    with pytest.raises(SealedPlaceError):
        await make_task(board_id=board.id, title="direct", assigned_agent_id=agent.id)
    task = await make_task(board_id=board.id, title="later")
    from app.models.task import Task

    async with AsyncSession(test_engine) as s:
        row = await s.get(Task, task.id)
        row.assigned_agent_id = agent.id
        s.add(row)
        with pytest.raises(SealedPlaceError):
            await s.commit()


@pytest.mark.asyncio
async def test_user_route_assignment_answers_422(auth_client, make_board, make_agent, make_task):
    board, agent, _raw = await _sealed(make_board, make_agent)
    task = await make_task(board_id=board.id, title="assign me")
    resp = await auth_client.patch(
        f"/api/v1/boards/{board.id}/tasks/{task.id}", json={"assigned_agent_id": str(agent.id)},
    )
    assert resp.status_code == 422, resp.text
    assert "sealed" in resp.json()["detail"]
    from app.models.task import Task

    async with AsyncSession(test_engine) as s:
        assert (await s.get(Task, task.id)).assigned_agent_id is None


@pytest.mark.asyncio
async def test_sealed_place_is_no_group_member(auth_client, make_board, make_agent):
    _b, sealed_agent, _raw = await _sealed(make_board, make_agent, comm_v2=True)
    _b2, plain, _raw2 = await _plain(make_board, make_agent, comm_v2=True)
    eligible = (await auth_client.get("/api/v1/groups/eligible-members")).json()
    ids = {row["id"] for row in eligible}
    assert str(plain.id) in ids and str(sealed_agent.id) not in ids

    from app.models.group import GroupMember
    from app.services import group_service

    with pytest.raises(group_service.GroupMemberNotCapable):
        async with AsyncSession(test_engine) as s:
            await group_service._load_capable_agents(s, [sealed_agent.id])
    with pytest.raises(SealedPlaceError):
        async with AsyncSession(test_engine) as s:
            s.add(GroupMember(group_id=uuid.uuid4(), agent_id=sealed_agent.id))
            await s.commit()


# ── web search ────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("scopes,refused", [
    (["tasks:read"], True),
    (["tasks:read", "web:search"], False),
    ([], False),
])
async def test_web_search_needs_web_search_for_agents(client, make_board, make_agent, scopes, refused):
    _b, _agent, raw = await _plain(make_board, make_agent, scopes=scopes)
    resp = await client.get("/api/v1/search", params={"q": "x"}, headers=_h(raw))
    if refused:
        assert resp.status_code == 403, resp.text
    else:
        assert resp.status_code != 403, resp.text


@pytest.mark.asyncio
async def test_sealed_place_never_searches_the_web(client, make_board, make_agent):
    _b, _agent, raw = await _sealed(make_board, make_agent)
    resp = await client.get("/api/v1/search", params={"q": "x"}, headers=_h(raw))
    assert resp.status_code == 403


# ── fleet rendering ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_compose_renderer_never_renders_a_sealed_place(make_board, make_agent, fake_redis, tmp_path):
    """A sealed row is never a fleet service; the plain twin on the same
    board is (the control that the render would show it)."""
    from pathlib import Path
    from unittest.mock import patch

    from app.services import compose_renderer

    board, sealed_agent, _raw = await _sealed(make_board, make_agent, agent_runtime="cli-bridge")
    _b, plain, _raw2 = await _plain(make_board, make_agent, board=board, agent_runtime="cli-bridge")
    template = Path(compose_renderer.__file__).resolve().parents[3] / "docker" / compose_renderer.COMPOSE_TEMPLATE_FILENAME
    (tmp_path / compose_renderer.COMPOSE_TEMPLATE_FILENAME).write_text(template.read_text(encoding="utf-8"), encoding="utf-8")

    async def _get_redis():
        return fake_redis

    with patch("app.services.compose_renderer.get_redis", _get_redis):
        async with AsyncSession(test_engine) as s:
            rendered = await compose_renderer.render_compose_agents(s, compose_path=tmp_path / "docker-compose.agents.yml")
    assert plain.slug in rendered
    assert sealed_agent.slug not in rendered


@pytest.mark.asyncio
async def test_provision_route_never_provisions_a_sealed_place_as_a_fleet_agent(auth_client, make_board, make_agent):
    """PR 5 replaced the 409 with the sealed path (tests/test_sealed_places.py);
    a row the sealed path cannot carry is refused, never fleet-provisioned."""
    _b, agent, _raw = await _sealed(make_board, make_agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/provision")
    assert resp.status_code == 422, resp.text
    assert "model runtime" in resp.text
    async with AsyncSession(test_engine) as s:
        assert (await s.get(Agent, agent.id)).provision_status == "local"


def test_scope_enum_has_no_duplicate_values():
    assert len(set(ALL_SCOPES)) == len(ALL_SCOPES) == len(list(Scope))
