"""Chat controls of a further chat: every control route carries the chat id.

A further chat of a headless omp agent (chat record S2) has its own session
in the chat daemon. Its question card, its held messages, its stop, its
mode and its thinking level live in THAT session — a control without the
chat id reached the agent's own (default) chat instead: the answer to a
card came back ``not_pending`` (409) while the further chat's turn waited
forever, and taking back a queued message emptied the wrong queue.

Contract (same as ``/chat/input``):

* ``chatId`` of a further chat -> the transport of that chat
  (``transport_for(agent, chat_id=...)``);
* no ``chatId`` -> the one-argument transport, exactly as before;
* the agent's default chat id -> the agent's own chat;
* refusals: 404 ``chat_record_disabled`` (flag off), 404
  ``chat_not_found``, nothing sent;
* a further chat whose session is not open holds no open card: 409
  ``elicitation_not_pending``.

The transport is a double: no ``docker exec``. Slugs are made up.
"""
from __future__ import annotations

import uuid

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_record import Chat
from tests.conftest import test_engine

pytestmark = pytest.mark.asyncio

_EL = "el-0123456789ab"


class _FakeTransport:
    def __init__(self, chat_id=None, answer_error=None):
        self.chat_id = chat_id
        self.answer_error = answer_error
        self.calls: list[tuple] = []

    async def queue_clear(self):
        self.calls.append(("queue_clear", self.chat_id))
        return {"ok": True, "dropped": [{"text": f"held in {self.chat_id or 'default'}"}]}

    async def cancel(self):
        self.calls.append(("cancel", self.chat_id))
        return {"ok": True}

    async def config(self, id, value):
        self.calls.append(("config", self.chat_id, id, value))
        return {"ok": True}

    async def answer(self, id, action, content=None):
        self.calls.append(("answer", self.chat_id, id, action))
        if self.answer_error:
            return {"ok": False, "error": self.answer_error}
        return {"ok": True, "status": "answered"}


_STATE = {
    "version": 1, "busy": False, "commands": [],
    "configOptions": [
        {"id": "mode", "currentValue": "default",
         "options": [{"value": "default", "name": "Default"}, {"value": "plan", "name": "Plan"}]},
        {"id": "thinking", "category": "thought_level", "currentValue": "low",
         "options": [{"value": "low", "name": "Low"}, {"value": "high", "name": "High"}]},
    ],
}


@pytest.fixture
def wire(monkeypatch):
    """Every transport a control asks for, with the chat it names.
    ``wire.one_arg`` counts calls without a ``chat_id`` argument at all."""
    from app.services import agent_chat_input

    made: list[_FakeTransport] = []
    one_arg: list[int] = []
    errors: dict[str, str] = {}

    def _for(agent, *args, **kw):
        assert not args and set(kw) <= {"chat_id"}
        if "chat_id" not in kw:
            one_arg.append(1)
        chat_id = kw.get("chat_id")
        t = _FakeTransport(chat_id, errors.get("answer"))
        made.append(t)
        return t

    monkeypatch.setattr(agent_chat_input, "transport_for", _for)
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: _STATE)
    # A further chat's thinking level is checked against its own state file.
    monkeypatch.setattr(agent_chat_input, "read_further_chat_state", lambda agent, chat_id: _STATE)

    class _Wire:
        pass

    w = _Wire()
    w.made, w.one_arg, w.errors = made, one_arg, errors
    w.calls = lambda: [c for t in made for c in t.calls]
    return w


@pytest.fixture
def new_as_chat(monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    monkeypatch.setattr(settings, "chat_record_new_as_chat", True, raising=False)


async def _omp(make_agent, slug="omp-controls"):
    return await make_agent(name="Omp Controls", slug=slug, agent_runtime="cli-bridge", harness="omp")


async def _further_chat(auth_client, agent) -> str:
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/input", json={"text": "/new"})
    assert resp.status_code == 201, resp.text
    return resp.json()["newChat"]["id"]


async def _default_chat_id(agent) -> str:
    async with AsyncSession(test_engine) as s:
        chats = (await s.exec(select(Chat).where(Chat.legacy_agent_id == agent.id))).all()
    return str(next(c for c in chats if c.agent_default).id)


def _routes(agent):
    """Every chat control: (url, body without chatId, call it makes)."""
    base = f"/api/v1/agents/{agent.id}/chat"
    return [
        (f"{base}/elicitation/{_EL}", {"action": "decline"}, "answer"),
        (f"{base}/queue/clear", {}, "queue_clear"),
        (f"{base}/keys", {"keys": ["Escape"]}, "cancel"),
        (f"{base}/mode", {"mode": "plan"}, "config"),
        (f"{base}/effort", {"level": "high"}, "config"),
    ]


# ── a further chat: its own session ──────────────────────────────────────


async def test_every_control_of_a_further_chat_reaches_that_chat(auth_client, make_agent, wire, new_as_chat):
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)
    for url, body, op in _routes(agent):
        before = len(wire.calls())
        resp = await auth_client.post(url, json={**body, "chatId": chat_id})
        assert resp.status_code in (200, 204), (url, resp.text)
        sent = wire.calls()[before:]
        assert [c[:2] for c in sent] == [(op, chat_id)], url
    assert wire.one_arg == []


async def test_answering_a_further_chats_card_answers_it_there(auth_client, make_agent, wire, new_as_chat):
    """The live bug: the card's answer went to the default chat -> 409."""
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)
    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/elicitation/{_EL}",
        json={"action": "accept", "content": {"value": "Yes"}, "chatId": chat_id},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"status": "answered", "stopped": False}
    assert wire.calls() == [("answer", chat_id, _EL, "accept")]


async def test_queue_clear_gives_back_the_further_chats_own_messages(auth_client, make_agent, wire, new_as_chat):
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/queue/clear", json={"chatId": chat_id})
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"dropped": [f"held in {chat_id}"]}


async def test_a_card_of_a_chat_that_is_not_open_is_no_longer_pending(auth_client, make_agent, wire, new_as_chat):
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)
    wire.errors["answer"] = "chat_not_open"
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/elicitation/{_EL}",
                                  json={"action": "decline", "chatId": chat_id})
    assert resp.status_code == 409 and resp.json() == {"reason": "elicitation_not_pending"}


# ── without a chat id / the default chat: exactly as before ─────────────


async def test_without_a_chat_id_every_control_is_the_agents_own_chat(auth_client, make_agent, wire, new_as_chat):
    agent = await _omp(make_agent)
    for url, body, op in _routes(agent):
        resp = await auth_client.post(url, json=body)
        assert resp.status_code in (200, 204), (url, resp.text)
    assert [c[:2] for c in wire.calls()] == [(op, None) for _, _, op in _routes(agent)]
    assert len(wire.one_arg) == len(_routes(agent))


async def test_queue_clear_without_a_body_is_the_agents_own_chat(auth_client, make_agent, wire, new_as_chat):
    agent = await _omp(make_agent)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/queue/clear")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"dropped": ["held in default"]}
    assert wire.calls() == [("queue_clear", None)] and wire.one_arg == [1]


async def test_the_default_chat_id_is_the_agents_own_chat(auth_client, make_agent, wire, new_as_chat):
    agent = await _omp(make_agent)
    await _further_chat(auth_client, agent)
    default_id = await _default_chat_id(agent)
    for url, body, _op in _routes(agent):
        resp = await auth_client.post(url, json={**body, "chatId": default_id})
        assert resp.status_code in (200, 204), (url, resp.text)
    assert all(c[1] is None for c in wire.calls())
    assert len(wire.one_arg) == len(_routes(agent))


# ── refusals: the same mapping as /chat/input, nothing sent ──────────────


async def test_flag_off_a_chat_id_is_refused_not_dropped(auth_client, make_agent, wire, monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", False, raising=False)
    agent = await _omp(make_agent)
    for url, body, _op in _routes(agent):
        resp = await auth_client.post(url, json={**body, "chatId": str(uuid.uuid4())})
        assert resp.status_code == 404 and resp.json() == {"reason": "chat_record_disabled"}, url
    assert wire.calls() == []


async def test_another_agents_chat_is_not_found(auth_client, make_agent, wire, new_as_chat):
    first = await _omp(make_agent, slug="omp-ctl-first")
    second = await _omp(make_agent, slug="omp-ctl-second")
    chat_id = await _further_chat(auth_client, first)
    for target_id in (chat_id, str(uuid.uuid4())):
        for url, body, _op in _routes(second):
            resp = await auth_client.post(url, json={**body, "chatId": target_id})
            assert resp.status_code == 404 and resp.json() == {"reason": "chat_not_found"}, url
    assert wire.calls() == []


# ── a further Claude chat: its own window, never the agent's ─────────────


async def test_keys_of_a_further_claude_chat_go_to_its_own_window(monkeypatch):
    from app.services import agent_chat_input, claude_chat_runner
    from types import SimpleNamespace

    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    argvs: list[list[str]] = []

    async def _exec(argv):
        argvs.append(argv)

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _exec)
    agent = SimpleNamespace(slug="claude-x", agent_runtime="cli-bridge", harness="claude", id="c")
    chat_id = str(uuid.uuid4())
    await agent_chat_input.send_keys(agent, ["Escape"], chat_id=chat_id)
    assert argvs[-1][argvs[-1].index("-t") + 1] == claude_chat_runner.chat_target("claude-x", chat_id)
    await agent_chat_input.send_keys(agent, ["Escape"])
    assert argvs[-1][argvs[-1].index("-t") + 1] == "claude-x:0"

    # effort is typed into the agent's own pane: a further chat refuses it
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_effort(agent, "high", chat_id=chat_id)
