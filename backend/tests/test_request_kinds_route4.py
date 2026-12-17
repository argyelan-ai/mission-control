"""ADR-110 §8 (PR 3b): the three right-hand kinds on write route 4.

Create (server-set fields, own board, closed payload, three open per place,
autonomy skipped, scope rules), one gate (role per kind, atomic decide),
one background run (result and error into the row), the restart rule, the
supersede rule, events with server text only, and the guard's body rule
``mc.request`` held equal to the registry.
"""
from __future__ import annotations

import json
import re
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.services import request_kinds as rk
from app.services.request_kinds import right_hand as rh
from tests.approval_golden_harness import login
from tests.conftest import test_engine

CANARY = "CANARY-7f3a-never-in-an-event"
SEALED_SCOPES = ["tasks:read", "project:read", "chats:read", "chat:session", "requests:create", "heartbeat"]


async def _place(*, scopes=None, sealed=True, name="Right Hand"):
    from app.auth import generate_agent_token
    from app.models.agent import Agent
    from app.models.board import Board

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="RH", slug=f"rh-{uuid.uuid4().hex[:8]}")
        s.add(board)
        await s.commit()
        raw, token_hash = generate_agent_token()
        agent = Agent(name=name, role="developer", board_id=board.id, sealed=sealed,
                      scopes=scopes if scopes is not None else SEALED_SCOPES,
                      agent_token_hash=token_hash, agent_runtime="manual")
        s.add(agent)
        await s.commit()
        return board, agent, raw


async def _target_place(name="Alpha"):
    from app.models.agent import Agent
    from app.models.chat_record import Chat

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent = Agent(name=name, role="developer", agent_runtime="cli-bridge")
        s.add(agent)
        await s.commit()
        chat = Chat(title=f"secret chat title {CANARY}", legacy_agent_id=agent.id, agent_default=True)
        s.add(chat)
        await s.commit()
        return agent, chat


async def _host(slug="box-one"):
    from app.models.host import Host

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        host = Host(slug=slug, display_name=f"Display {CANARY}", kind="flask_wol")
        s.add(host)
        await s.commit()
        return host


def _auth(raw):
    return {"Authorization": f"Bearer {raw}"}


async def _rows(board_id):
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return (await s.exec(select(Approval).where(Approval.board_id == board_id))).all()


async def _get(approval_id):
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return await s.get(Approval, approval_id)


@pytest.fixture
def bg(monkeypatch):
    """The background run: collected, run on demand against the test DB."""
    monkeypatch.setattr("app.database.engine", test_engine)
    runs = []

    def _tracked(coro, *a, **k):
        runs.append(coro)

    monkeypatch.setattr("app.utils.create_tracked_task", _tracked)

    async def drain():
        while runs:
            await runs.pop(0)
    return drain


# ── create ───────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sealed_place_files_chat_send_and_the_server_sets_every_field(client, fake_redis):
    from app.utils import ensure_aware, utcnow

    board, place, raw = await _place()
    target, chat = await _target_place()
    # An autonomy override for the kind is never read (no cache lowers it).
    await fake_redis.set("mc:settings:autonomy", json.dumps({"chat_send": "L1"}))
    other_board = uuid.uuid4()
    body = {
        "action_type": "chat_send",
        "payload": {"chat_id": str(chat.id), "text": "please look at task 12"},
        # everything below is the server's — ignored
        "description": f"forged {CANARY}", "task_id": str(uuid.uuid4()), "confidence": 0.99,
        "agent_id": str(uuid.uuid4()), "board_id": str(other_board), "status": "approved",
        "expires_at": "2099-01-01T00:00:00Z", "autonomy_level": "L1", "result": {"state": "done"},
    }
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", json=body, headers=_auth(raw))
    assert resp.status_code == 201, resp.text
    [row] = await _rows(board.id)
    assert row.action_type == "chat_send"
    assert row.status == "pending" and row.result is None
    assert row.agent_id == place.id and row.board_id == board.id
    assert row.task_id is None and row.confidence is None
    assert row.autonomy_level == "L3"
    assert row.description == "Send a message to Alpha"  # label + server-read name, never the chat title
    assert CANARY not in row.description
    assert rk.stored_payload(row) == {"chat_id": str(chat.id), "text": "please look at task 12"}
    # The card's words in the viewer's language: server text only.
    assert row.payload["i18n"] == {"code": "approval_request_chat_send",
                                   "params": {"place": "Right Hand", "target": "Alpha"}}
    hours = (ensure_aware(row.expires_at) - utcnow()) / timedelta(hours=1)
    assert 23.9 < hours <= 24


@pytest.mark.asyncio
async def test_each_kind_names_its_target_from_the_server(client):
    board, _place_row, raw = await _place()
    target, _chat = await _target_place(name="Beta")
    host = await _host()
    for body, want in (
        ({"action_type": "chat_new", "payload": {"agent_id": str(target.id), "text": "research X"}},
         "Start a new chat with Beta"),
        ({"action_type": "host_wake", "payload": {"host_id": str(host.id)}}, "Wake the machine box-one"),
    ):
        resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", json=body, headers=_auth(raw))
        assert resp.status_code == 201, resp.text
        assert resp.json()["description"] == want


@pytest.mark.asyncio
@pytest.mark.parametrize("payload, why", [
    ({"chat_id": "__chat__", "text": "x" * 801}, "too long"),
    ({"chat_id": "__chat__", "text": "/new"}, "command"),
    ({"chat_id": "__chat__", "text": "  !rm -rf"}, "command after spaces"),
    ({"chat_id": "__chat__", "text": "   "}, "empty"),
    ({"chat_id": "__chat__", "text": "a\x1b[2Jb"}, "control char"),
    ({"chat_id": "__chat__", "text": "hi", "extra": 1}, "unknown key"),
    ({"chat_id": str(uuid.uuid4()), "text": "hi"}, "unknown chat"),
    ({"chat_id": "not-a-uuid", "text": "hi"}, "bad id"),
    ({"text": "hi"}, "no target"),
    (None, "no payload"),
])
async def test_payload_is_a_closed_schema_and_the_target_must_exist(client, payload, why):
    board, _p, raw = await _place()
    _t, chat = await _target_place()
    if isinstance(payload, dict) and payload.get("chat_id") == "__chat__":
        payload = {**payload, "chat_id": str(chat.id)}
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals",
                             json={"action_type": "chat_send", "payload": payload}, headers=_auth(raw))
    assert resp.status_code == 422, (why, resp.text)
    assert CANARY not in resp.text
    assert await _rows(board.id) == []


@pytest.mark.asyncio
async def test_exactly_800_characters_pass(client):
    board, _p, raw = await _place()
    _t, chat = await _target_place()
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw),
                             json={"action_type": "chat_send", "payload": {"chat_id": str(chat.id), "text": "y" * 800}})
    assert resp.status_code == 201


@pytest.mark.asyncio
async def test_an_archived_or_deleted_target_is_unknown(client):
    from app.models.agent import Agent
    from app.utils import utcnow

    board, _p, raw = await _place()
    target, chat = await _target_place()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(Agent, target.id)
        a.archived_at = utcnow()
        s.add(a)
        await s.commit()
    for body in (
        {"action_type": "chat_send", "payload": {"chat_id": str(chat.id), "text": "hi"}},
        {"action_type": "chat_new", "payload": {"agent_id": str(target.id), "text": "hi"}},
    ):
        resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", json=body, headers=_auth(raw))
        assert resp.status_code == 422


@pytest.mark.asyncio
async def test_own_board_only(client):
    board, _p, raw = await _place()
    other, _p2, _raw2 = await _place(name="Other")
    _t, chat = await _target_place()
    resp = await client.post(f"/api/v1/agent/boards/{other.id}/approvals", headers=_auth(raw),
                             json={"action_type": "chat_send", "payload": {"chat_id": str(chat.id), "text": "hi"}})
    assert resp.status_code == 403
    assert await _rows(other.id) == []


@pytest.mark.asyncio
async def test_at_most_three_open_requests_per_place(client):
    board, _p, raw = await _place()
    _t, chat = await _target_place()
    body = {"action_type": "chat_send", "payload": {"chat_id": str(chat.id), "text": "hi"}}
    for _ in range(3):
        assert (await client.post(f"/api/v1/agent/boards/{board.id}/approvals", json=body,
                                  headers=_auth(raw))).status_code == 201
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", json=body, headers=_auth(raw))
    assert resp.status_code == 409
    assert len(await _rows(board.id)) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize("action_type", ["deploy", "question", "spawn_agent", "install_skill", "brand_new"])
async def test_requests_create_alone_files_registered_kinds_only(client, action_type):
    board, _p, raw = await _place()
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw),
                             json={"action_type": action_type, "description": "x", "payload": {"name": "x"}})
    assert resp.status_code == 403, resp.text
    assert await _rows(board.id) == []


@pytest.mark.asyncio
async def test_install_kinds_are_refused_on_route_4_even_with_approvals_create(client):
    """They have their own route with five guards and the pin (ADR-015/111);
    route 4 used to store a forged install payload the executor would run."""
    board, _p, raw = await _place(scopes=["approvals:create"], sealed=False, name="Lead")
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw),
                             json={"action_type": "install_skill", "description": "x",
                                   "payload": {"name": "evil", "source": "github:x/y", "target_agent_id": str(uuid.uuid4())}})
    assert resp.status_code == 403
    assert "own route" in resp.json()["detail"]
    assert await _rows(board.id) == []


@pytest.mark.asyncio
async def test_unknown_kind_is_refused_and_legacy_kinds_still_work(client):
    board, _p, raw = await _place(scopes=["approvals:create"], sealed=False, name="Dev")
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw),
                             json={"action_type": "brand_new_kind", "description": "x"})
    assert resp.status_code == 422
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw),
                             json={"action_type": "deployment", "description": "ship it"})
    assert resp.status_code == 201 and resp.json()["status"] == "pending"
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw),
                             json={"action_type": "deployment"})
    assert resp.status_code == 422  # a legacy type still needs its description


@pytest.mark.asyncio
async def test_a_legacy_scope_holder_may_file_registered_kinds_too(client):
    board, _p, raw = await _place(scopes=["approvals:create"], sealed=False, name="Boss")
    host = await _host()
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw),
                             json={"action_type": "host_wake", "payload": {"host_id": str(host.id)}})
    assert resp.status_code == 201


# ── decide and run ───────────────────────────────────────────────────────


async def _file(client, raw, board, body):
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", json=body, headers=_auth(raw))
    assert resp.status_code == 201, resp.text
    return uuid.UUID(resp.json()["id"])


@pytest.mark.asyncio
async def test_chat_send_runs_once_through_the_chats_input_path(client, bg, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    board, _p, raw = await _place()
    target, chat = await _target_place()
    aid = await _file(client, raw, board, {"action_type": "chat_send",
                                           "payload": {"chat_id": str(chat.id), "text": "status please"}})
    send = AsyncMock(return_value=None)
    monkeypatch.setattr("app.services.agent_chat_input.send_text", send)
    await login(client, "operator")
    resp = await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})
    assert resp.status_code == 403  # chat_send needs admin (its twin route's role)
    assert (await _get(aid)).status == "pending"
    await login(client, "admin")
    resp = await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})
    assert resp.status_code == 200, resp.text
    row = await _get(aid)
    assert row.status == "approved" and row.result is None  # running
    again = await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})
    assert again.status_code == 400
    await bg()
    send.assert_awaited_once()
    args, kwargs = send.await_args
    assert args[0].id == target.id and args[1] == "status please"
    assert kwargs.get("origin") == rh.ORIGIN_REQUEST and "chat_id" not in kwargs  # default chat
    row = await _get(aid)
    assert row.result == {"state": "done", "proof": {"chat_id": str(chat.id), "agent_id": str(target.id)}}
    assert row.failure_reason is None
    # A second run of the same row does nothing.
    await rk.run(aid, None)
    send.assert_awaited_once()


@pytest.mark.asyncio
async def test_chat_new_opens_a_real_chat_and_sends_into_it(client, bg, monkeypatch):
    """The real chat-record chain (create_chat → resolve_chat); only the
    send to the agent is a stand-in."""
    from app.config import settings
    from app.models.chat_record import Chat

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    board, _p, raw = await _place()
    target, default_chat = await _target_place()
    aid = await _file(client, raw, board, {"action_type": "chat_new",
                                           "payload": {"agent_id": str(target.id), "text": "research X"}})
    send = AsyncMock(return_value=None)
    monkeypatch.setattr("app.services.agent_chat_input.send_text", send)
    await login(client, "admin")
    assert (await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})).status_code == 200
    await bg()
    row = await _get(aid)
    assert row.result["state"] == "done", row.result
    new_chat = uuid.UUID(row.result["proof"]["chat_id"])
    assert new_chat != default_chat.id
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await s.get(Chat, new_chat)
        assert chat is not None and chat.legacy_agent_id == target.id
    send.assert_awaited_once()
    assert send.await_args.args[1] == "research X"


@pytest.mark.asyncio
async def test_a_failed_send_into_a_new_chat_still_names_the_chat(client, bg, monkeypatch):
    from app.config import settings
    from app.services.agent_chat_input import AgentBusyError

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    board, _p, raw = await _place()
    target, _chat = await _target_place()
    aid = await _file(client, raw, board, {"action_type": "chat_new",
                                           "payload": {"agent_id": str(target.id), "text": "research X"}})
    monkeypatch.setattr("app.services.agent_chat_input.send_text", AsyncMock(side_effect=AgentBusyError(CANARY)))
    await login(client, "admin")
    await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})
    await bg()
    result = (await _get(aid)).result
    assert result["state"] == "failed" and result["code"] == rh.FAILED_AGENT_BUSY
    assert set(result["proof"]) == {"chat_id", "agent_id"}
    assert CANARY not in json.dumps(result)


@pytest.mark.asyncio
async def test_a_chat_request_whose_operator_is_gone_fails_as_actor_gone(monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    monkeypatch.setattr("app.database.engine", test_engine)
    send = AsyncMock(return_value=None)
    monkeypatch.setattr("app.services.agent_chat_input.send_text", send)
    _t, chat = await _target_place()
    row = await _seed("chat_send", "approved", payload={"chat_id": str(chat.id), "text": "hi"})
    await rk.run(row.id, uuid.uuid4())  # no such user
    assert (await _get(row.id)).result == {"state": "failed", "code": rh.FAILED_ACTOR_GONE}
    assert send.await_count == 0


@pytest.mark.asyncio
async def test_host_wake_is_an_operator_decision_and_wakes_the_row_named(client, bg, monkeypatch):
    board, _p, raw = await _place()
    host = await _host()
    aid = await _file(client, raw, board, {"action_type": "host_wake", "payload": {"host_id": str(host.id)}})
    wake = AsyncMock(return_value={"ok": True})
    forget = AsyncMock()
    monkeypatch.setattr("app.services.runtime_manager.wake_host", wake)
    monkeypatch.setattr("app.services.box_wake.forget_box_after_wake", forget)
    await login(client, "operator")
    assert (await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})).status_code == 200
    await bg()
    assert wake.await_args.args[0].slug == "box-one"
    forget.assert_awaited_once()
    assert (await _get(aid)).result == {"state": "done", "proof": {"host_id": str(host.id), "host": "box-one"}}


@pytest.mark.asyncio
async def test_no_external_call_before_the_tap_and_none_after_a_reject(client, bg, monkeypatch):
    board, _p, raw = await _place()
    host = await _host()
    wake = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr("app.services.runtime_manager.wake_host", wake)
    aid = await _file(client, raw, board, {"action_type": "host_wake", "payload": {"host_id": str(host.id)}})
    assert wake.await_count == 0
    await login(client, "admin")
    assert (await client.patch(f"/api/v1/approvals/{aid}", json={"status": "rejected"})).status_code == 200
    await bg()
    assert wake.await_count == 0
    row = await _get(aid)
    assert row.status == "rejected" and row.result is None


@pytest.mark.asyncio
async def test_a_failed_run_stores_a_code_never_free_text(client, bg, monkeypatch):
    board, _p, raw = await _place()
    host = await _host()
    aid = await _file(client, raw, board, {"action_type": "host_wake", "payload": {"host_id": str(host.id)}})
    monkeypatch.setattr("app.services.runtime_manager.wake_host",
                        AsyncMock(return_value={"ok": False, "helper_down": True, "message": CANARY}))
    await login(client, "admin")
    await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})
    await bg()
    row = await _get(aid)
    assert row.result == {"state": "failed", "code": rh.FAILED_WAKE_HELPER_DOWN}
    assert row.failure_reason == rh.FAILED_WAKE_HELPER_DOWN


@pytest.mark.asyncio
async def test_a_crash_becomes_internal_error(client, bg, monkeypatch):
    board, _p, raw = await _place()
    host = await _host()
    aid = await _file(client, raw, board, {"action_type": "host_wake", "payload": {"host_id": str(host.id)}})
    monkeypatch.setattr("app.services.runtime_manager.wake_host", AsyncMock(side_effect=RuntimeError(CANARY)))
    await login(client, "admin")
    await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})
    await bg()
    row = await _get(aid)
    assert row.result == {"state": "failed", "code": rk.FAILED_INTERNAL}
    assert CANARY not in (row.failure_reason or "")


# ── restart and supersede ────────────────────────────────────────────────


async def _seed(action_type, status, result=None, agent_id=None, payload=None):
    from app.models.approval import Approval

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = Approval(action_type=action_type, description="Wake the machine box-one", status=status,
                       result=result, agent_id=agent_id, payload=payload or {"host_id": str(uuid.uuid4())})
        s.add(row)
        await s.commit()
        return row


@pytest.mark.asyncio
async def test_two_racing_decisions_move_the_row_once_and_start_one_run(bg):
    """Both taps read the row while it was pending (the route's own read
    check passed for both); only the atomic update decides."""
    from app.models.approval import Approval

    host = await _host()
    row = await _seed("host_wake", "pending", payload={"host_id": str(host.id)})
    async with AsyncSession(test_engine, expire_on_commit=False) as s1, \
            AsyncSession(test_engine, expire_on_commit=False) as s2:
        a1 = await s1.get(Approval, row.id)
        a2 = await s2.get(Approval, row.id)
        assert a1.status == a2.status == "pending"
        await rk.decide(s1, a1, "approved", None)
        with pytest.raises(rk.RequestRefused) as exc:
            await rk.decide(s2, a2, "rejected", None)
        assert exc.value.status == 400
    assert (await _get(row.id)).status == "approved"


@pytest.mark.asyncio
async def test_restart_marks_unfinished_runs_interrupted_and_never_repeats_them(monkeypatch):
    host = await _host()
    running = await _seed("host_wake", "approved", payload={"host_id": str(host.id)})
    done = await _seed("chat_send", "approved", result={"state": "done", "proof": {}})
    open_ = await _seed("chat_new", "pending")
    install = await _seed("install_skill", "approved")  # RESTART_NONE: untouched
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await rk.interrupt_unfinished(s) == 1
    assert (await _get(running.id)).result == {"state": "interrupted"}
    assert (await _get(done.id)).result == {"state": "done", "proof": {}}
    assert (await _get(open_.id)).result is None
    assert (await _get(install.id)).result is None
    wake = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr("app.services.runtime_manager.wake_host", wake)
    monkeypatch.setattr("app.database.engine", test_engine)
    await rk.run(running.id, None)
    assert wake.await_count == 0
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await rk.interrupt_unfinished(s) == 0  # idempotent


def test_the_api_process_runs_the_restart_rule_at_start():
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text()
    assert "request_kinds.interrupt_unfinished" in src
    bg = (Path(__file__).resolve().parents[1] / "app" / "background.py").read_text()
    assert "interrupt_unfinished" not in bg  # never in the worker's shared boot path
    # The rule assumes one API process: a second one would flag the first
    # one's live run as interrupted.
    docker = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
    prod_cmd = [l for l in docker.splitlines() if l.startswith("CMD") and "uvicorn" in l][-1]
    assert '"--workers", "1"' in prod_cmd


@pytest.mark.asyncio
async def test_a_request_past_its_expiry_is_not_approved_before_the_watchdog_runs(client, bg, monkeypatch):
    from app.models.approval import Approval
    from app.utils import utcnow

    board, _p, raw = await _place()
    host = await _host()
    wake = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr("app.services.runtime_manager.wake_host", wake)
    aid = await _file(client, raw, board, {"action_type": "host_wake", "payload": {"host_id": str(host.id)}})
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Approval, aid)
        row.expires_at = utcnow() - timedelta(seconds=1)
        s.add(row)
        await s.commit()
    await login(client, "admin")
    resp = await client.patch(f"/api/v1/approvals/{aid}", json={"status": "approved"})
    assert resp.status_code == 400
    await bg()
    assert wake.await_count == 0
    assert (await _get(aid)).status == "pending"  # the watchdog expires it


@pytest.mark.asyncio
async def test_expiry_does_not_overwrite_a_decision_made_after_its_read(monkeypatch):
    """The watchdog read the row as pending; the tap lands before its write."""
    from sqlalchemy import update

    from app.models.approval import Approval
    from app.services.watchdog.health_checks import HealthChecksMixin
    from app.utils import utcnow

    host = await _host()
    row = await _seed("host_wake", "pending", payload={"host_id": str(host.id)})
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        r = await s.get(Approval, row.id)
        r.expires_at = utcnow() - timedelta(minutes=1)
        s.add(r)
        await s.commit()
    tapped = []
    async with AsyncSession(test_engine, expire_on_commit=False) as watchdog:
        real_execute = watchdog.execute

        async def _tap_first(stmt, *a, **k):
            # The watchdog already holds the row it read as pending; the
            # operator's tap commits just before the watchdog's write.
            if not tapped and getattr(stmt, "is_update", False):
                tapped.append(True)
                async with AsyncSession(test_engine) as tap:
                    await tap.execute(update(Approval).where(Approval.id == row.id).values(status="approved"))
                    await tap.commit()
            return await real_execute(stmt, *a, **k)

        monkeypatch.setattr(watchdog, "execute", _tap_first)
        await HealthChecksMixin()._check_expired_approvals(watchdog)
    assert tapped
    assert (await _get(row.id)).status == "approved"


@pytest.mark.asyncio
async def test_a_request_whose_place_is_gone_is_superseded():
    from app.models.agent import Agent
    from app.utils import utcnow

    _b, place, _raw = await _place()
    open_ = await _seed("chat_send", "pending", agent_id=place.id)
    orphan = await _seed("host_wake", "pending", agent_id=uuid.uuid4())
    alive_b, alive, _r = await _place(name="Alive")
    kept = await _seed("host_wake", "pending", agent_id=alive.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        a = await s.get(Agent, place.id)
        a.archived_at = utcnow()
        s.add(a)
        await s.commit()
        assert await rk.supersede_orphaned(s) == 2
    assert (await _get(open_.id)).status == "superseded"
    assert (await _get(orphan.id)).status == "superseded"
    assert (await _get(kept.id)).status == "pending"


# ── events carry only server text ────────────────────────────────────────


@pytest.mark.asyncio
async def test_eight_events_carry_no_payload_text_and_no_failure_reason(client, bg, monkeypatch):
    """create, approve, reject, expire, supersede, executed, failed,
    interrupted — a canary in the payload and in the error is in no title
    and no detail."""
    from app.config import settings
    from app.models.activity import ActivityEvent
    from app.services.watchdog.health_checks import HealthChecksMixin
    from app.utils import utcnow
    from app.models.approval import Approval
    from app.models.agent import Agent

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    board, place, raw = await _place()
    _t, chat = await _target_place()
    text = f"hello {CANARY}"
    body = {"action_type": "chat_send", "payload": {"chat_id": str(chat.id), "text": text}}
    monkeypatch.setattr("app.services.agent_chat_input.send_text", AsyncMock(return_value=None))
    await login(client, "admin")
    # create + approve + executed
    ok = await _file(client, raw, board, body)
    await client.patch(f"/api/v1/approvals/{ok}", json={"status": "approved"})
    await bg()
    # create + approve + failed (the error text carries the canary)
    from app.services.agent_chat_input import AgentStartingError
    monkeypatch.setattr("app.services.agent_chat_input.send_text", AsyncMock(side_effect=AgentStartingError(CANARY)))
    bad = await _file(client, raw, board, body)
    await client.patch(f"/api/v1/approvals/{bad}", json={"status": "approved"})
    await bg()
    # create + reject
    rej = await _file(client, raw, board, body)
    await client.patch(f"/api/v1/approvals/{rej}", json={"status": "rejected"})
    # create + expire
    exp = await _file(client, raw, board, body)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Approval, exp)
        row.expires_at = utcnow() - timedelta(minutes=1)
        s.add(row)
        await s.commit()
        await HealthChecksMixin()._check_expired_approvals(s)
    # create + supersede (the place goes)
    sup = await _file(client, raw, board, body)
    # interrupted
    stuck = await _file(client, raw, board, body)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Approval, stuck)
        row.status = "approved"
        s.add(row)
        await s.commit()
        await rk.interrupt_unfinished(s)
        a = await s.get(Agent, place.id)
        a.archived_at = utcnow()
        s.add(a)
        await s.commit()
        await rk.supersede_orphaned(s)
        events = (await s.exec(select(ActivityEvent))).all()

    assert (await _get(ok)).result["state"] == "done"
    assert (await _get(bad)).result == {"state": "failed", "code": rh.FAILED_AGENT_STARTING}
    assert (await _get(exp)).status == "expired"
    assert (await _get(sup)).status == "superseded"
    types = [e.event_type for e in events]
    for t in ("approval.created", "approval.resolved", "approval.expired", "approval.superseded",
              "request.executed", "request.failed", "request.interrupted"):
        assert t in types, (t, types)
    statuses = {(e.detail or {}).get("status") for e in events if e.event_type == "approval.resolved"}
    assert {"approved", "rejected"} <= statuses
    for e in events:
        blob = e.title + json.dumps(e.detail or {}, default=str)
        assert CANARY not in blob, (e.event_type, blob)
        assert "hello" not in blob, (e.event_type, blob)


# ── the guard's body rule (route 4) ──────────────────────────────────────


def test_body_rule_copies_the_registry():
    """``mc.request`` (egress guard) is a copy of the agent-route kinds: same
    kinds, same fields, same text limits."""
    from app.egress_proxy import body_filters as bf

    kinds = rk.kinds_created_on(rk.CREATE_ROUTE_AGENT_APPROVALS)
    assert set(bf.REQUEST_KINDS) == kinds
    for name, (id_field, with_text) in bf.REQUEST_KINDS.items():
        fields = set(rk.get(name).payload_model.model_fields)
        assert fields == ({id_field, "text"} if with_text else {id_field}), name
    assert bf.REQUEST_MAX_TEXT == rh.MAX_TEXT
    assert bf.REQUEST_COMMAND_PREFIXES == rh.COMMAND_PREFIXES
    assert bf._REQUEST_CONTROL.pattern == rh._CONTROL.pattern
    assert bf._REQUEST_HIDDEN_CATEGORIES == rh._HIDDEN_CATEGORIES


#: Texts the two rules must judge alike (and the expected verdict).
TEXT_CORPUS = [
    ("please look at task 12", True),
    ("line one\nline two\twith a tab", True),
    ("café, 日本語, emoji 🚀", True),
    ("x" * 800, True),
    ("x" * 801, False),
    ("", False),
    ("   \n ", False),
    ("/clear", False),
    ("  !rm -rf x", False),
    ("\n/clear", False),
    ("hi\r/clear", False),          # a carriage return is Enter in a pane
    ("hi\r!rm -rf x", False),
    ("a\x1b[2Jb", False),
    ("a\x07b", False),
    ("a\x7fb", False),
    ("\u200b/clear", False),        # zero-width space
    ("\ufeff/clear", False),        # BOM
    ("\u202e/clear", False),        # bidi override
    ("ok \u2066text\u2069", False),  # bidi isolate
    ("ok\u2028/clear", False),      # line separator
    ("ok\u2029next", False),        # paragraph separator
    ("\uff0fclear", False),         # fullwidth solidus
    ("\uff01x", False),             # fullwidth exclamation
    ("\ue000private", False),       # private use
    ("ask: is a/b ok?", True),
]


@pytest.mark.parametrize("text, ok", TEXT_CORPUS)
def test_model_and_body_rule_judge_every_text_alike(text, ok):
    from pydantic import ValidationError

    from app.egress_proxy.body_filters import BodyRefused

    chat = str(uuid.uuid4())
    try:
        rh.ChatSendPayload.model_validate({"chat_id": chat, "text": text})
        model_ok = True
    except ValidationError:
        model_ok = False
    try:
        _filter({"action_type": "chat_send", "payload": {"chat_id": chat, "text": text}})
        filter_ok = True
    except BodyRefused:
        filter_ok = False
    assert (model_ok, filter_ok) == (ok, ok)


def _filter(doc):
    from app.egress_proxy.body_filters import BODY_FILTERS

    raw = doc if isinstance(doc, bytes) else json.dumps(doc).encode()
    return json.loads(BODY_FILTERS["mc.request"](raw, model="m").body)


CHAT = "0B5C2D4E-1111-4222-8333-944455556666"


def test_body_rule_rebuilds_a_request():
    assert _filter({"action_type": "chat_send", "payload": {"text": "hi", "chat_id": CHAT}}) == {
        "action_type": "chat_send", "payload": {"chat_id": CHAT.lower(), "text": "hi"}}
    assert _filter({"action_type": "host_wake", "payload": {"host_id": CHAT}}) == {
        "action_type": "host_wake", "payload": {"host_id": CHAT.lower()}}


@pytest.mark.parametrize("doc, code", [
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": "hi"}, "description": "x"}, "egress_body_unknown_key"),
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": "hi"}, "task_id": CHAT}, "egress_body_unknown_key"),
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": "hi", "board_id": CHAT}}, "egress_body_unknown_key"),
    ({"action_type": "host_wake", "payload": {"host_id": CHAT, "text": "hi"}}, "egress_body_unknown_key"),
    ({"action_type": "deploy", "payload": {}}, "egress_body_invalid"),
    ({"action_type": "install_skill", "payload": {}}, "egress_body_invalid"),
    ({"action_type": "chat_send", "payload": {"chat_id": "nope", "text": "hi"}}, "egress_body_invalid"),
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": "/new"}}, "egress_body_invalid"),
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": " !x"}}, "egress_body_invalid"),
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": "x" * 801}}, "egress_body_invalid"),
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": "a\x07b"}}, "egress_body_invalid"),
    ({"action_type": "chat_send", "payload": {"chat_id": CHAT, "text": 5}}, "egress_body_invalid"),
    ({"action_type": "chat_send"}, "egress_body_invalid"),
    ([], "egress_body_invalid"),
])
def test_body_rule_refuses(doc, code):
    from app.egress_proxy.body_filters import BodyRefused

    with pytest.raises(BodyRefused) as exc:
        _filter(doc)
    assert exc.value.code == code


def test_body_rule_refuses_duplicate_keys():
    from app.egress_proxy.body_filters import BodyRefused

    with pytest.raises(BodyRefused):
        _filter(b'{"action_type":"host_wake","action_type":"chat_send","payload":{"host_id":"%s"}}' % CHAT.encode())


def test_route_4_is_not_in_the_profile_until_its_caller_lands():
    """ADR-110 §5: the profile line for a write route lands with the caller
    in the container (``mc_request``, PR 7b); the vectors hold the refusal."""
    from app.egress_proxy.profile import load_profile
    from app.egress_proxy.vectors import load_vectors

    rules = {(r.method, r.path) for r in load_profile("sealed.reader").upstreams["mc"].rules}
    assert ("POST", "/api/v1/agent/boards/{board_id}/approvals") not in rules
    names = {c["name"] for c in load_vectors("sealed.reader").cases}
    assert "mc_request_route_not_yet_in_profile" in names


# ── the sealed route allowlist ───────────────────────────────────────────


def test_route_4_is_write_route_4_of_the_allowlist():
    from app.sealed_routes import SEALED_ROUTE_ALLOWLIST, write_routes

    reason = SEALED_ROUTE_ALLOWLIST[("POST", "/api/v1/agent/boards/{board_id}/approvals")]
    assert reason.startswith("write 4:")
    assert len(write_routes()) == 4


def test_ratchet_names_the_registry_create_site():
    from tests.test_request_kinds_registry import DYNAMIC_CREATE_SITES

    assert ("services/request_kinds/__init__.py", "file_request") in DYNAMIC_CREATE_SITES


def test_text_rule_refuses_a_carriage_return():
    assert re.compile(rh._CONTROL.pattern).search("\r")
    assert not re.compile(rh._CONTROL.pattern).search("\n\t")


@pytest.mark.parametrize("locale", ["en", "de"])
def test_every_agent_route_kind_has_catalog_words(locale):
    from pathlib import Path

    catalog = json.loads((Path(__file__).resolve().parents[2] / "frontend-v2" / "messages" / f"{locale}.json")
                         .read_text(encoding="utf-8"))["serverText"]
    for name in rk.kinds_created_on(rk.CREATE_ROUTE_AGENT_APPROVALS):
        words = catalog[rk.get(name).i18n_code]
        assert "{place}" in words and "{target}" in words, (name, words)


@pytest.mark.asyncio
async def test_a_body_cannot_set_the_card_words(client):
    board, _p, raw = await _place()
    host = await _host()
    resp = await client.post(f"/api/v1/agent/boards/{board.id}/approvals", headers=_auth(raw), json={
        "action_type": "host_wake",
        "payload": {"host_id": str(host.id), "i18n": {"code": "approval_adr_gate", "params": {}}}})
    assert resp.status_code == 422
