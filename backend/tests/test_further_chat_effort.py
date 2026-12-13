"""The thinking level of a further chat: read from THAT chat, switched there.

A further chat of a headless omp agent (chat record S2) runs its own session
in the chat daemon; the daemon mirrors that session's state into the chat's
own ``acp-chat-state.json`` under ``<session folder>/.mc/chats/<chat id>/``
(``docker/omp-bridge/acp_chat_pool.py``). The composer of a further chat had
no effort chip at all: the record view carried no capabilities. Contract:

* ``GET /agents/{id}/chat/effort?chatId=`` answers the chip's block
  (``effortLevels``, ``canSwitchEffort``, ``effort`` …) from the further
  chat's own state file — never from the agent's default chat;
* no ``chatId`` (or the default chat's id) = the agent's own chat;
* a further chat whose daemon has not written a state yet answers
  ``acp_state_missing`` — no levels are guessed;
* ``POST /chat/effort`` with that ``chatId`` checks the level against the
  same file (a level only the default chat offers is 422);
* refusals as every chat control: 404 ``chat_record_disabled``.

Files under ``tmp_path``; the transport is a double (no ``docker exec``).
"""
from __future__ import annotations

import json
import uuid

import pytest

from app.config import settings


def _state(levels: list[str], current: str) -> dict:
    return {
        "version": 1, "busy": False, "commands": [],
        "configOptions": [
            {"id": "thinking", "category": "thought_level", "currentValue": current,
             "options": [{"value": v, "name": v.title()} for v in levels]},
        ],
    }


_DEFAULT = _state(["low", "high"], "low")
_FURTHER = _state(["minimal", "low", "medium", "high"], "medium")


class _FakeTransport:
    calls: list[tuple] = []

    def __init__(self, chat_id=None):
        self.chat_id = chat_id

    async def config(self, id, value):
        _FakeTransport.calls.append(("config", self.chat_id, id, value))
        return {"ok": True}


@pytest.fixture
def tree(tmp_path, monkeypatch):
    """A sessions root with the default chat's state in its cwd folder."""
    from app.services import agent_chat_input, omp_chat

    root = tmp_path / "sessions"
    cwd = root / "--workspace--"
    cwd.mkdir(parents=True)
    (cwd / "acp-chat-state.json").write_text(json.dumps(_DEFAULT), encoding="utf-8")
    monkeypatch.setattr(omp_chat, "resolve_transcript_dir", lambda agent: root)
    _FakeTransport.calls = []
    monkeypatch.setattr(
        agent_chat_input, "transport_for",
        lambda agent, chat_id=None: _FakeTransport(chat_id),
    )
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    monkeypatch.setattr(settings, "chat_record_new_as_chat", True, raising=False)

    def write_chat(chat_id: str, state: dict) -> None:
        folder = cwd / ".mc" / "chats" / chat_id
        folder.mkdir(parents=True)
        (folder / "acp-chat-state.json").write_text(json.dumps(state), encoding="utf-8")

    return write_chat


async def _omp(make_agent):
    return await make_agent(name="Omp Effort", slug="omp-effort", agent_runtime="cli-bridge", harness="omp")


async def _further_chat(auth_client, agent) -> str:
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/input", json={"text": "/new"})
    assert resp.status_code == 201, resp.text
    return resp.json()["newChat"]["id"]


# -- the file lookup ---------------------------------------------------------


def test_the_further_chats_state_file_is_found_below_the_session_folder(tmp_path):
    from app.services.omp_chat import further_chat_state_file

    chat_id = str(uuid.uuid4())
    folder = tmp_path / "--cwd--" / ".mc" / "chats" / chat_id
    folder.mkdir(parents=True)
    (folder / "acp-chat-state.json").write_text("{}", encoding="utf-8")
    assert further_chat_state_file(tmp_path, chat_id) == folder / "acp-chat-state.json"
    assert further_chat_state_file(tmp_path, str(uuid.uuid4())) is None


def test_a_chat_id_that_is_no_uuid_never_reaches_the_file_system(tmp_path):
    from app.services.omp_chat import further_chat_state_file

    (tmp_path / "x" / ".mc" / "chats" / "*").mkdir(parents=True)
    (tmp_path / "x" / ".mc" / "chats" / "*" / "acp-chat-state.json").write_text("{}", encoding="utf-8")
    assert further_chat_state_file(tmp_path, "*") is None
    assert further_chat_state_file(tmp_path, "../x") is None


# -- the route ---------------------------------------------------------------


async def test_a_further_chat_reports_its_own_levels_and_current_level(auth_client, make_agent, tree):
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)
    tree(chat_id, _FURTHER)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/effort", params={"chatId": chat_id})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["canSwitchEffort"] is True
    assert body["effortLevels"] == ["minimal", "low", "medium", "high"]
    assert body["effort"] == "medium"
    assert body["effortScope"] == "session"


async def test_without_a_chat_id_the_agents_own_chat_answers(auth_client, make_agent, tree):
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)
    tree(chat_id, _FURTHER)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/effort")

    assert resp.status_code == 200, resp.text
    assert resp.json()["effortLevels"] == ["low", "high"]
    assert resp.json()["effort"] == "low"


async def test_a_further_chat_without_a_state_guesses_no_levels(auth_client, make_agent, tree):
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/effort", params={"chatId": chat_id})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["canSwitchEffort"] is False
    assert body["effortLevels"] == []
    assert body["effortReason"] == "acp_state_missing"


async def test_flag_off_a_chat_id_is_refused(auth_client, make_agent, tree, monkeypatch):
    agent = await _omp(make_agent)
    monkeypatch.setattr(settings, "chat_record_enabled", False, raising=False)

    resp = await auth_client.get(
        f"/api/v1/agents/{agent.id}/chat/effort", params={"chatId": str(uuid.uuid4())}
    )

    assert resp.status_code == 404
    assert resp.json()["reason"] == "chat_record_disabled"


async def test_switching_checks_the_level_against_the_further_chat(auth_client, make_agent, tree):
    agent = await _omp(make_agent)
    chat_id = await _further_chat(auth_client, agent)
    tree(chat_id, _FURTHER)
    url = f"/api/v1/agents/{agent.id}/chat/effort"

    # `medium` is offered by the further chat only: it switches there.
    ok = await auth_client.post(url, json={"level": "medium", "chatId": chat_id})
    assert ok.status_code == 204, ok.text
    assert _FakeTransport.calls == [("config", chat_id, "thinking", "medium")]

    # The agent's own chat does not offer it.
    refused = await auth_client.post(url, json={"level": "medium"})
    assert refused.status_code == 422
    assert len(_FakeTransport.calls) == 1
