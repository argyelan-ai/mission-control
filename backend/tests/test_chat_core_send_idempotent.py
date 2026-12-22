"""``messageId`` from the chat input route to the chat daemon (ADR-117 §5.2).

The daemon is the REAL one (``docker/omp-bridge/acp_chat.py``) on a scripted
agent: what counts is how often the agent got the text, not which fields a
double was called with.
"""
from __future__ import annotations

import sys
import uuid
from pathlib import Path

import pytest

BRIDGE = Path(__file__).resolve().parents[2] / "docker" / "omp-bridge"


class _Agent:
    """The agent's process, as the daemon sees it."""

    last_session_result = {"sessionId": "sid-1"}

    def __init__(self):
        self.prompts: list[str] = []

    def on_event(self, cb):
        self._cb = cb

    def on_permission(self, cb): ...

    def _ensure_process(self): ...

    def initialize(self, timeout=30.0): ...

    def new_session(self, cwd, mcp_servers=None, timeout=60.0):
        return "sid-1"

    def prompt(self, session_id, text, timeout=600.0):
        import acp_client

        self.prompts.append(text)
        self._cb({"sessionId": session_id, "update": {
            "sessionUpdate": "agent_message_chunk", "content": {"type": "text", "text": "hi"}}})
        return acp_client.PromptResult(stopReason="end_turn", usage={"totalTokens": 1})

    def close(self, timeout=5.0): ...


@pytest.fixture
def daemon(tmp_path, monkeypatch):
    """The input route wired to a real chat daemon session."""
    monkeypatch.syspath_prepend(str(BRIDGE))
    import acp_chat

    from app.services import acp_chat_transport, agent_chat_input

    agent = _Agent()
    session = acp_chat.ChatSession(
        client_factory=lambda: agent, cwd=str(tmp_path),
        state_dir=tmp_path / "state", sessions_dir=tmp_path / "sessions")
    session.start()

    class _Direct(acp_chat_transport.DockerCtlTransport):
        async def _call(self, op, payload=None):
            return acp_chat.dispatch(session, {"op": op, **(payload or {})})

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda a, chat_id=None: _Direct(a.slug))
    yield session, agent
    session.close()
    for name in [m for m in sys.modules if m.startswith("acp_")]:
        sys.modules.pop(name)


async def _post(client, agent, **body):
    return await client.post(f"/api/v1/agents/{agent.id}/chat/input", json=body)


@pytest.mark.asyncio
async def test_the_same_id_is_delivered_once(auth_client, make_agent, daemon):
    session, program = daemon
    agent = await make_agent(agent_runtime="cli-bridge", harness="omp")
    mid = str(uuid.uuid4())

    first = await _post(auth_client, agent, text="hello", messageId=mid)
    assert first.status_code == 200, first.text
    assert first.json() == {"messageId": mid, "duplicate": False,
                            "delivery": {"state": "queued", "attempt": 1}}
    assert session.wait_idle(5)
    again = await _post(auth_client, agent, text="hello", messageId=mid)
    assert again.json() == {"messageId": mid, "duplicate": True, "delivery": {
        "state": "ended", "attempt": 1, "reason": "answered"}}
    assert program.prompts == ["hello"]

    conflict = await _post(auth_client, agent, text="other", messageId=mid)
    assert conflict.status_code == 409
    assert conflict.json() == {"reason": "acp_refused", "error": "message_id_conflict"}
    assert (await _post(auth_client, agent, text="x", messageId="no")).status_code == 422


@pytest.mark.asyncio
async def test_without_an_id_every_call_is_a_message(auth_client, make_agent, daemon):
    session, program = daemon
    agent = await make_agent(agent_runtime="cli-bridge", harness="omp")
    for _ in range(2):
        assert (await _post(auth_client, agent, text="hello")).status_code == 204
        assert session.wait_idle(5)
    assert program.prompts == ["hello", "hello"]


@pytest.mark.asyncio
async def test_an_image_without_ids_is_not_reported_as_safe_to_repeat(monkeypatch):
    from types import SimpleNamespace

    from app.services import acp_chat_transport, agent_chat_input

    class _Old(acp_chat_transport.DockerCtlTransport):
        async def _call(self, op, payload=None):
            return {"ok": True, "turn": 1}

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda a: _Old(a.slug))
    agent = SimpleNamespace(slug="acp-one", id="acp-one", agent_runtime="cli-bridge", harness="omp")
    sent = await agent_chat_input.send_text(agent, "hello", message_id="m-1")
    assert sent.delivery is None and sent.duplicate is False


def test_the_id_is_on_the_wire_only_when_set():
    from app.services.acp_chat_transport import _prompt_payload

    assert _prompt_payload("t", "queue", None) == {"text": "t", "mode": "queue"}
    assert _prompt_payload("t", "queue", None, None, "m-1") == {
        "text": "t", "messageId": "m-1", "mode": "queue"}
