"""ADR-110 7a: what MC offers for a sealed place's chat.

The chat list shows the place (so its main chat and "+ New chat" exist),
held jobs go back to its own container, a chat of it never switches pair,
thinking level or model, the options sheet reads its seal, and only a
confirmed admin takes the seal off.
"""
from __future__ import annotations

import asyncio
import uuid
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import create_access_token
from app.egress_proxy.tool_catalog import load_tool_catalog
from app.models.agent import Agent
from app.models.chat_record import Chat
from app.models.user import User
from app.services import sealed_places
from app.services import sealed_workloads as sw
from tests.conftest import test_engine
from tests.test_sealed_places import SEALED_SCOPES, _get, _place, fleet  # noqa: F401
from tests.test_sealed_places_lifecycle import FakeDocker


class _Proc:
    def __init__(self, out: bytes):
        self._out = out
        self.returncode = 0

    async def communicate(self, *_a):
        return self._out, b""


async def _headers(role: str) -> dict:
    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}-{uid.hex[:6]}@mc.local", name=role, role=role, is_active=True))
        await s.commit()
    return {"Authorization": f"Bearer {create_access_token(str(uid), role)}"}


# ── the chat list offers the place ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_the_chat_list_offers_a_running_sealed_place(client, make_board, make_agent, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    place = await _place(make_board, make_agent)
    listing = f"mc-sealed-{place.slug}\trunning\nmc-agent-{place.name.lower()}\texited\n".encode()

    async def fake_exec(*args, **kwargs):
        return _Proc(listing)

    with patch("asyncio.create_subprocess_exec", side_effect=fake_exec):
        resp = await client.get("/api/v1/docker-sessions/agents", headers=await _headers("admin"))
    assert resp.status_code == 200, resp.text
    rows = [r for r in resp.json() if r["id"] == str(place.id)]
    assert len(rows) == 1
    row = rows[0]
    assert row["container_state"] == "running"   # its own container, not mc-agent-<name>
    assert row["sealed"] is True
    assert row["headless_chat"] is True
    assert row["can_start_chat"] is True          # "+ New chat"
    assert row["chat_mode"] == "many"


# ── held jobs go back to the sealed container ───────────────────────────────


def test_held_jobs_are_sent_back_to_the_sealed_container(monkeypatch):
    from app.services import acp_chat_chats
    from app.services import acp_chat_transport as t

    seen: list[list[str]] = []

    async def fake_exec(*argv, **kw):
        seen.append(list(argv))
        return _Proc(b'{"ok": true}')

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)
    driver = acp_chat_chats.OmpChatDriver()
    place = SimpleNamespace(slug="hand", sealed=True)

    async def go():
        driver._hold(place.slug, "c1", [{"text": "a", "origin": "operator"}], **t.sealed_kw(place))
        await driver._replay(place.slug, "c1")   # the timer path: no flag passed
        driver._hold("fleet", "c2", [{"text": "b"}])
        await driver._replay("fleet", "c2")

    asyncio.run(go())
    containers = [a[a.index("agent") + 1] for a in seen]
    assert containers == ["mc-sealed-hand", "mc-agent-fleet"]


# ── no switch, no thinking level, no model offer ─────────────────────────────


@pytest.mark.asyncio
async def test_a_sealed_chat_never_switches(make_board, make_agent):
    from app.services import chat_switch

    place = await _place(make_board, make_agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = Chat(title="x", harness="omp", legacy_agent_id=place.id, agent_default=False,
                    runtime_id=place.runtime_id)
        s.add(chat)
        await s.commit()
        for call in (
            lambda: chat_switch.request_switch(s, None, chat, harness="claude", runtime_id=None, model=None),
            lambda: chat_switch.request_switch(s, None, chat, harness="omp", runtime_id=chat.runtime_id, model="other"),
            lambda: chat_switch.switch_back(s, None, chat),
        ):
            with pytest.raises(chat_switch.SwitchError) as exc:
                await call()
            assert (exc.value.status, exc.value.code) == (409, "sealed_place")


@pytest.mark.asyncio
async def test_a_sealed_chat_offers_no_thinking_level_and_no_model(monkeypatch):
    from app.services import agent_chat_input as aci

    place = SimpleNamespace(slug="hand", sealed=True, agent_runtime="cli-bridge", harness="omp", id=uuid.uuid4())
    monkeypatch.setattr(aci, "read_acp_chat_state", lambda a: {"configOptions": [
        {"id": "model", "currentValue": "m1", "options": [{"value": "m1", "name": "m1"}, {"value": "m2", "name": "m2"}]},
        {"id": "thinking", "category": "thought_level", "currentValue": "off",
         "options": [{"value": "off"}, {"value": "high"}]},
    ]})
    caps = await aci.effort_capabilities(place)
    assert caps["canSwitchEffort"] is False and caps["effortReason"] == "sealed_place"
    models = await aci.model_options_capabilities(place)
    assert models["modelOptions"] == []
    with pytest.raises(aci.InputNotSupportedError):
        await aci.set_effort(place, "high")
    with pytest.raises(aci.InputNotSupportedError):
        await aci.set_model(place, "m2")


# ── the seal in the options sheet ────────────────────────────────────────────


def test_every_catalog_tool_has_words_in_the_sheet():
    tools = load_tool_catalog(sw.PROFILE_ID).tool_names()
    missing = [t for t in tools if t not in sealed_places.CAPABILITY_OF_TOOL]
    assert missing == [], f"give these catalog tools a capability key (and EN/DE words): {missing}"
    assert set(sealed_places.CAPABILITY_OF_TOOL.values()) <= set(sealed_places.CAPABILITY_ORDER)


def test_capabilities_follow_the_catalog_and_the_scopes():
    agent = SimpleNamespace(scopes=SEALED_SCOPES, sealed=True)
    caps = sealed_places.capabilities(agent, ["mc_tasks", "mc_box_status"])
    assert caps == {"read": ["tasks", "boxes"], "may": ["own_chats"]}
    no_chat = SimpleNamespace(scopes=["tasks:read", "heartbeat"], sealed=True)
    assert sealed_places.capabilities(no_chat, ["mc_tasks"])["may"] == []


@pytest.mark.asyncio
async def test_the_seal_route_reads_the_place(auth_client, make_board, make_agent, fleet, monkeypatch):
    place = await _place(make_board, make_agent)
    docker = FakeDocker(running=(sw.sealed_service_name(place.slug),))
    monkeypatch.setattr(sealed_places, "_docker", docker)
    resp = await auth_client.get(f"/api/v1/agents/{place.id}/seal")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["sealed"] is True and body["state"] == "running"
    assert body["read"] == ["tasks", "projects", "deliverables", "agents", "boxes", "extensions"]
    assert body["may"] == ["own_chats"]
    assert body["model"] and body["thinking"] == "off"

    plain = await make_agent(name=f"Plain-{uuid.uuid4().hex[:5]}")
    assert (await auth_client.get(f"/api/v1/agents/{plain.id}/seal")).json() == {"sealed": False}


@pytest.mark.asyncio
async def test_a_failed_seal_shows_its_case(auth_client, make_board, make_agent, fleet, monkeypatch):
    place = await _place(make_board, make_agent)
    docker = FakeDocker(exited={sw.sealed_service_name(place.slug): {"ExitCode": 10}})
    monkeypatch.setattr(sealed_places, "_docker", docker)
    body = (await auth_client.get(f"/api/v1/agents/{place.id}/seal")).json()
    assert body["state"] == "stopped" and body["case"] == "interfaces"


# ── unseal: admin, confirmed, explained ──────────────────────────────────────


@pytest.mark.asyncio
async def test_unseal_is_admin_only_and_needs_the_confirmation(client, make_board, make_agent, fleet):
    place = await _place(make_board, make_agent)
    for role in ("operator", "viewer"):
        resp = await client.post(f"/api/v1/agents/{place.id}/unseal", json={"confirm": True},
                                 headers=await _headers(role))
        assert resp.status_code == 403, (role, resp.text)
    admin = await _headers("admin")
    for body in ({"confirm": False}, {}):
        resp = await client.post(f"/api/v1/agents/{place.id}/unseal", json=body, headers=admin)
        assert resp.status_code == 422, resp.text
    assert (await _get(place.id)).sealed is True


@pytest.mark.asyncio
async def test_unseal_removes_the_sealed_place_then_clears_the_flag(
        client, make_board, make_agent, fleet, monkeypatch, tmp_path):
    from app.services import omp_chat, sealed_chat_mirror

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    place = await _place(make_board, make_agent)
    copy = sealed_chat_mirror.mirror_root(place.slug)
    (copy / "--work--").mkdir(parents=True)
    (copy / "--work--" / "1.jsonl").write_text("{}\n")
    name = sw.sealed_service_name(place.slug)
    docker = FakeDocker(running=(name,))
    monkeypatch.setattr(sealed_places, "_docker", docker)

    resp = await client.post(f"/api/v1/agents/{place.id}/unseal", json={"confirm": True},
                             headers=await _headers("admin"))
    assert resp.status_code == 200, resp.text
    assert resp.json()["sealed"] is False
    row = await _get(place.id)
    assert row.sealed is False and row.agent_token_hash is None and row.provision_status == "local"
    assert name not in docker.containers           # the sealed container is gone first
    assert not copy.parent.exists()                # MC's copy of its chat went with it
    # a second time: not sealed any more
    resp = await client.post(f"/api/v1/agents/{place.id}/unseal", json={"confirm": True},
                             headers=await _headers("admin"))
    assert resp.status_code == 409


@pytest.mark.asyncio
async def test_unseal_changes_nothing_when_the_container_stays(client, make_board, make_agent, fleet, monkeypatch):
    place = await _place(make_board, make_agent)
    docker = FakeDocker(running=(sw.sealed_service_name(place.slug),), defer=("rm",))
    monkeypatch.setattr(sealed_places, "_docker", docker)
    resp = await client.post(f"/api/v1/agents/{place.id}/unseal", json={"confirm": True},
                             headers=await _headers("admin"))
    assert resp.status_code == 409, resp.text
    row = await _get(place.id)
    assert row.sealed is True and row.agent_token_hash is not None
