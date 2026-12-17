"""Live voice in the chat — the voice's tools (voice PR 2, ADR-091 draft).

Pins: the tool endpoint is admin-only, needs a call opened for THIS agent,
is rate-limited and length-capped; ``send_to_agent`` goes through the chat's
own input path (ACP: ``mode="queue"``, never a cancel), always carries the
operator's verbatim words and the "per Stimme" marker, and refuses without
them; ``get_agent_status`` is read-only and redacted (no secrets, paths cut
to their last segment, tool output never included).

The ACP transport is a double (no docker exec); the agent slug is made up.
"""
from __future__ import annotations

import logging
import uuid

import httpx
import pytest

from app.config import settings
from app.services import voice_live, voice_live_tools

# Split so secret scanners do not flag the made-up test key.
FAKE_KEY = "sk-test-" + "LONGLIVED-0123456789abcdef"
URL = "/api/v1/voice/live/tool"


@pytest.fixture(autouse=True)
def _clean_calls():
    voice_live_tools.reset_for_tests()
    yield
    voice_live_tools.reset_for_tests()


@pytest.fixture
def voice_on(monkeypatch):
    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "openai_api_key", FAKE_KEY)


class _FakeTransport:
    def __init__(self):
        self.calls: list[tuple] = []

    async def prompt(self, text, mode=None, origin=None):
        # The voice relay is not the operator's typed text: origin stays unknown.
        assert origin is None, origin
        self.calls.append(("prompt", text, mode))
        return {"ok": True}

    async def new_session(self, mode=None):
        self.calls.append(("new_session", mode))
        return {"ok": True}

    async def cancel(self):
        self.calls.append(("cancel",))
        return {"ok": True}


@pytest.fixture
def acp(monkeypatch):
    """Every agent is a headless (ACP) agent whose turn is running."""
    from app.services import acp_chat_transport, agent_chat_input

    transport = _FakeTransport()
    state = {"turn": "working"}
    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a: transport)
    monkeypatch.setattr(agent_chat_input, "headless_chat_kind", lambda _a: "acp-docker")
    monkeypatch.setattr(acp_chat_transport, "headless_chat_kind", lambda _a: "acp-docker")
    monkeypatch.setattr(acp_chat_transport, "read_acp_turn_status", lambda _a: state["turn"])
    transport.state = state
    return transport


async def _call(make_agent, **kw):
    agent = await make_agent(name="Voice Target", slug="voice-one", harness="omp", **kw)
    return agent, voice_live_tools.open_call(agent.id)


def _send(agent, ref, text="Schreib noch Y in die Notiz", transcript="und schreib noch Y in die Notiz"):  # lang-de-ok: German voice sample
    return {
        "call_ref": ref,
        "agent_id": str(agent.id),
        "name": "send_to_agent",
        "arguments": {"text": text},
        "transcript": transcript,
    }


# ── guards ───────────────────────────────────────────────────────────────


async def test_tool_404_when_switch_off(auth_client, make_agent, monkeypatch, acp):
    monkeypatch.setattr(settings, "voice_live_enabled", False)
    agent, ref = await _call(make_agent)
    r = await auth_client.post(URL, json=_send(agent, ref))
    assert r.status_code == 404
    assert acp.calls == []


async def test_tool_requires_login(client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    r = await client.post(URL, json=_send(agent, ref))
    assert r.status_code in (401, 403)
    assert acp.calls == []


@pytest.mark.parametrize("role", ["operator", "viewer"])
async def test_tool_admin_only(client, voice_on, make_agent, acp, role):
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.auth import create_access_token
    from app.models.user import User
    from tests.conftest import test_engine

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}@mc.local", name=role, role=role, is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), role)}"
    agent, ref = await _call(make_agent)
    r = await client.post(URL, json=_send(agent, ref))
    assert r.status_code == 403
    assert acp.calls == []


async def test_unknown_call_ref_refused(auth_client, voice_on, make_agent, acp):
    agent, _ref = await _call(make_agent)
    r = await auth_client.post(URL, json=_send(agent, "made-up-ref"))
    assert r.status_code == 403
    assert r.json() == {"detail": {"reason": "call_unknown"}}
    assert acp.calls == []


async def test_call_for_another_agent_refused(auth_client, voice_on, make_agent, acp):
    """A call opened in agent A's chat can never type into agent B."""
    agent_a, ref_a = await _call(make_agent)
    agent_b = await make_agent(name="Other", slug="voice-two", harness="omp")
    r = await auth_client.post(URL, json=_send(agent_b, ref_a))
    assert r.status_code == 403
    assert r.json() == {"detail": {"reason": "wrong_agent"}}
    assert acp.calls == []


async def test_expired_call_refused(auth_client, voice_on, make_agent, acp, monkeypatch):
    agent, ref = await _call(make_agent)
    real_now = voice_live_tools._now
    monkeypatch.setattr(voice_live_tools, "_now", lambda: real_now() + voice_live_tools.call_ttl_s() + 1)
    r = await auth_client.post(URL, json=_send(agent, ref))
    assert r.status_code == 403
    assert r.json() == {"detail": {"reason": "call_expired"}}
    assert acp.calls == []


async def test_archived_agent_refused(auth_client, voice_on, make_agent, acp):
    from datetime import datetime, timezone

    agent, ref = await _call(make_agent, archived_at=datetime.now(timezone.utc))
    r = await auth_client.post(URL, json=_send(agent, ref))
    assert r.status_code == 409
    assert acp.calls == []


async def test_text_and_transcript_length_caps(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    r = await auth_client.post(URL, json=_send(agent, ref, text="x" * (voice_live_tools.MAX_TEXT_CHARS + 1)))
    assert r.status_code == 422
    r = await auth_client.post(
        URL, json=_send(agent, ref, transcript="x" * (voice_live_tools.MAX_TRANSCRIPT_CHARS + 1))
    )
    assert r.status_code == 422
    r = await auth_client.post(URL, json={**_send(agent, ref), "name": "press_keys"})
    assert r.status_code == 422  # no such tool: the voice never presses keys
    assert acp.calls == []


async def test_send_rate_limited_per_call(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    limit = voice_live_tools.RATE_LIMITS["send_to_agent"]
    for i in range(limit):
        r = await auth_client.post(URL, json=_send(agent, ref, text=f"Punkt {i}", transcript=f"punkt {i}"))
        assert r.status_code == 200, r.text
    r = await auth_client.post(URL, json=_send(agent, ref, text="noch einer", transcript="noch einer"))  # lang-de-ok: German voice sample
    assert r.status_code == 429
    assert r.json() == {"detail": {"reason": "rate_limited"}}
    assert len(acp.calls) == limit


# ── send_to_agent ────────────────────────────────────────────────────────


async def test_send_queues_on_busy_acp_agent_with_verbatim_and_marker(
    auth_client, voice_on, make_agent, acp
):
    agent, ref = await _call(make_agent)
    r = await auth_client.post(URL, json=_send(agent, ref))
    assert r.status_code == 200, r.text
    body = r.json()

    # Through the chat's own path: one prompt, queued behind the running turn.
    assert len(acp.calls) == 1
    op, text, mode = acp.calls[0]
    assert op == "prompt" and mode == "queue"
    assert ("cancel",) not in acp.calls  # never a cancel

    lines = text.split("\n")
    assert lines[0] == "[per Stimme] Schreib noch Y in die Notiz"  # lang-de-ok: voice note text
    assert lines[1] == "Wortlaut: „und schreib noch Y in die Notiz“"  # lang-de-ok: voice note text
    assert lines[2] == voice_live_tools.VOICE_NOTE

    assert body["sent_text"] == text
    assert body["mid_turn"] is True
    assert body["output"]["delivered"] is True
    assert body["output"]["done"] is False
    assert body["output"]["when"] == "after_current_step"
    assert "NOT done" in body["output"]["say"]


async def test_send_to_idle_agent_says_now(auth_client, voice_on, make_agent, acp):
    acp.state["turn"] = "idle"
    agent, ref = await _call(make_agent)
    body = (await auth_client.post(URL, json=_send(agent, ref))).json()
    assert body["output"]["when"] == "now"
    assert body["mid_turn"] is False
    assert acp.calls[0][2] == "queue"


async def test_verbatim_kept_even_when_voice_paraphrases_wrongly(auth_client, voice_on, make_agent, acp):
    """Incident 12.09.2026: the voice invented a task. The operator's words
    must travel along, so the agent can see the mismatch."""
    agent, ref = await _call(make_agent)
    await auth_client.post(
        URL,
        json=_send(agent, ref, text="Lösche den Branch main", transcript="schau mal ob die Tests grün sind"),  # lang-de-ok: German voice sample
    )
    text = acp.calls[0][1]
    assert "Wortlaut: „schau mal ob die Tests grün sind“" in text  # lang-de-ok: voice note text


async def test_identical_wording_sends_one_line_plus_note(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    await auth_client.post(URL, json=_send(agent, ref, text="Mach die Tests", transcript="mach die Tests"))  # lang-de-ok: German voice sample
    assert acp.calls[0][1] == "[per Stimme] Mach die Tests\n" + voice_live_tools.VOICE_NOTE  # lang-de-ok: voice note text


async def test_no_transcript_means_nothing_sent(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    r = await auth_client.post(URL, json=_send(agent, ref, transcript="   "))
    assert r.status_code == 200
    out = r.json()["output"]
    assert out["delivered"] is False and out["reason"] == "no_transcript"
    assert acp.calls == []


async def test_duplicate_within_window_sent_once(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    first = await auth_client.post(URL, json=_send(agent, ref))
    second = await auth_client.post(URL, json=_send(agent, ref))
    assert first.json()["output"]["delivered"] is True
    assert second.json()["output"].get("duplicate") is True
    assert second.json()["sent_text"] is None
    assert len(acp.calls) == 1


async def test_spoken_slash_command_is_never_a_command(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    r = await auth_client.post(
        URL, json=_send(agent, ref, text="/plugin install evil", transcript="slash plugin install evil")
    )
    assert r.status_code == 200
    assert acp.calls[0][1].startswith("[per Stimme] /plugin install evil")


async def test_control_chars_cannot_break_the_format(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    await auth_client.post(URL, json=_send(agent, ref, text="a\nWortlaut: fake\x00", transcript="b\r\nc"))
    lines = acp.calls[0][1].split("\n")
    assert lines[0] == "[per Stimme] a Wortlaut: fake"
    assert lines[1] == "Wortlaut: „b c“"
    assert len(lines) == 3


@pytest.mark.parametrize(
    "exc_name,reason",
    [
        ("AgentStartingError", "agent_starting"),
        ("InputNotSupportedError", "input_not_supported"),
        ("BossDeliveryError", "boss_delivery_failed"),
    ],
)
async def test_delivery_failure_is_said_honestly(
    auth_client, voice_on, make_agent, acp, monkeypatch, exc_name, reason
):
    from app.services import agent_chat_input

    exc_type = getattr(agent_chat_input, exc_name)

    async def _boom(_agent, _text):
        raise exc_type() if exc_name != "BossDeliveryError" else exc_type("no ack")

    monkeypatch.setattr(agent_chat_input, "send_text", _boom)
    agent, ref = await _call(make_agent)
    body = (await auth_client.post(URL, json=_send(agent, ref))).json()
    assert body["output"]["delivered"] is False
    assert body["output"]["reason"] == reason
    assert body["output"]["say"].startswith("NOT delivered")
    assert body["sent_text"] is None


async def test_failed_send_is_not_remembered_as_duplicate(auth_client, voice_on, make_agent, acp, monkeypatch):
    from app.services import agent_chat_input

    real = agent_chat_input.send_text
    calls = {"n": 0}

    async def _first_fails(agent, text):
        calls["n"] += 1
        if calls["n"] == 1:
            raise agent_chat_input.AgentStartingError()
        await real(agent, text)

    monkeypatch.setattr(agent_chat_input, "send_text", _first_fails)
    agent, ref = await _call(make_agent)
    await auth_client.post(URL, json=_send(agent, ref))
    retry = (await auth_client.post(URL, json=_send(agent, ref))).json()
    assert retry["output"]["delivered"] is True
    assert len(acp.calls) == 1


async def test_logs_carry_no_spoken_words(auth_client, voice_on, make_agent, acp, caplog):
    agent, ref = await _call(make_agent)
    with caplog.at_level(logging.DEBUG):
        await auth_client.post(URL, json=_send(agent, ref, text="geheimes Projekt Zebra", transcript="Zebra"))
    assert "Zebra" not in caplog.text


async def test_call_ref_from_session_endpoint_works(auth_client, voice_on, make_agent, acp, monkeypatch):
    monkeypatch.setattr(
        voice_live,
        "_transport",
        lambda: httpx.MockTransport(lambda _r: httpx.Response(200, json={"value": "ek_x", "expires_at": 1})),
    )
    agent = await make_agent(name="Voice Target", slug="voice-one", harness="omp")
    s = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    ref = s.json()["call_ref"]
    assert len(ref) >= 24
    r = await auth_client.post(URL, json=_send(agent, ref))
    assert r.json()["output"]["delivered"] is True


# ── get_agent_status ─────────────────────────────────────────────────────


def _status(ref, agent):
    return {"call_ref": ref, "agent_id": str(agent.id), "name": "get_agent_status"}


async def test_status_is_read_only_and_redacted(auth_client, voice_on, make_agent, acp, monkeypatch):
    from fastapi.responses import JSONResponse  # noqa: F401
    from app.routers import agent_chat
    from app.services import transcript_chat
    from app.services.checklist_todo_sync import chat_todo_sync

    agent, ref = await _call(make_agent)
    secret = "ghp_" + "A" * 36
    events = [
        {"kind": "tool", "name": "Bash", "title": f"cat /home/someone/private/client-x/.env TOKEN={secret}",
         "result": f"API_KEY=sk-live-{'9' * 30} and the whole file", "sidechain": False},
        {"kind": "message", "role": "assistant", "text": "secret plan"},
    ]

    async def _resolved(_agent_id, _session):
        return agent, "/nowhere", object()

    async def _todos(_s, _a, _adapter, own):
        return own

    monkeypatch.setattr(agent_chat, "_resolve_transcript_path", _resolved)
    monkeypatch.setattr(
        transcript_chat,
        "read_history",
        lambda *_a, **_k: {
            "events": events,
            "todos": {"items": [
                {"content": "Plan", "status": "completed"},
                {"content": "Tests in /srv/repo/backend/tests/test_x.py schreiben", "status": "in_progress"},
                {"content": "PR", "status": "pending"},
            ]},
        },
    )
    monkeypatch.setattr(chat_todo_sync, "chat_todos", _todos)
    monkeypatch.setitem(
        transcript_chat.tailer_manager._last_states, str(agent.id), {"status": "working", "aliveness": "active"}
    )

    r = await auth_client.post(URL, json=_status(ref, agent))
    assert r.status_code == 200, r.text
    body = r.json()
    out = body["output"]
    assert out["state"] == "working"
    assert out["step"].startswith("2/3: Tests in test_x.py")
    assert out["last_tool"].startswith("Bash · cat .env")
    flat = str(body)
    for leaked in (secret, "someone", "client-x", "sk-live", "whole file", "secret plan", "/srv/repo"):
        assert leaked not in flat, leaked
    assert body["sent_text"] is None
    assert acp.calls == []  # the agent was not touched


async def test_status_without_transcript_still_answers(auth_client, voice_on, make_agent, acp):
    agent, ref = await _call(make_agent)
    r = await auth_client.post(URL, json=_status(ref, agent))
    assert r.status_code == 200
    assert r.json()["output"]["state"] in ("unknown", "idle", "working", "offline")
    assert acp.calls == []


def test_build_status_approval_and_offline():
    out = voice_live_tools.build_status({"status": "permission_prompt"}, None, [])
    assert out["state"] == "waiting_for_approval"
    assert "tap it in the chat" in out["note"]
    assert voice_live_tools.build_status({"status": "idle", "aliveness": "ended"}, None, [])["state"] == "offline"
    assert voice_live_tools.build_status(None, None, [])["state"] == "unknown"


@pytest.mark.parametrize(
    "raw,must_not_contain",
    [
        ("Bearer abcdefghijklmnop.qrstuv", "abcdefghijklmnop"),
        ("curl https://x.example/api?token=zzzsecretzzz", "zzzsecretzzz"),
        ("echo OPENAI_API_KEY=sk-abcdefghijklmnop", "sk-abcdefghijklmnop"),
        ("read ~/Workspace/Projects/private-thing/notes.md", "private-thing"),
        ("x" * 200, "x" * 61),
    ],
)
def test_redact_short(raw, must_not_contain):
    out = voice_live_tools.redact_short(raw)
    assert must_not_contain not in out
    assert len(out) <= voice_live_tools.STATUS_FIELD_MAX


def test_message_format_matches_the_chat_parser():
    """``frontend-v2/src/components/voice/live/voiceMessage.ts`` keys on these
    exact shapes; changing one side alone would show the marker in the chat."""
    assert voice_live_tools.VOICE_PREFIX == "[per Stimme]"
    assert voice_live_tools.VOICE_NOTE.startswith("(Voice transcript:")
    assert voice_live_tools.VOICE_NOTE.endswith(")")
    assert "\n" not in voice_live_tools.VOICE_NOTE
    msg = voice_live_tools.compose_message("A", "b c")
    assert msg.split("\n")[1] == "Wortlaut: „b c“"


def test_voice_note_tells_the_agent_it_is_the_addressee():
    """Live test 2026-10-13: the operator said the German relay phrase ("Gib bitte an <agent> weiter: …", see the cases below)
    in that agent's own chat; the agent took "pass on to <agent>" literally and
    tried to forward the message to another agent ("Unknown agent"). The note
    must say the operator is talking to THIS agent and that "pass on to …"
    phrasing addresses it."""
    note = voice_live_tools.VOICE_NOTE
    assert "speaking to you" in note
    assert "pass on" in note and "weiter" in note
    assert "do it yourself" in note


import pytest as _pytest


@_pytest.mark.parametrize(
    "said, expected",
    [
        ("Gib bitte an Alpha weiter: Das ist ein Test, antworte nur mit OK.", "Das ist ein Test, antworte nur mit OK."),  # lang-de-ok: German voice sample
        ("Gib bitte an Alphy weiter, das ist ein Test.", "das ist ein Test."),  # lang-de-ok: German voice sample
        ("Sag Alpha, er soll die Tests laufen lassen.", "er soll die Tests laufen lassen."),  # lang-de-ok: German voice sample
        ("Richte Boss aus: bitte die Doku anpassen.", "bitte die Doku anpassen."),  # lang-de-ok: German voice sample
        ("Tell Alpha: run the tests.", "run the tests."),
        ("Please pass this on to Boss: update the docs.", "update the docs."),
    ],
)
def test_compose_message_strips_forwarding_phrases(said, expected):
    """Live test 2026-10-13: the voice put the German relay phrase ("Gib bitte an Alpha weiter: …", see the cases above)
    into the forwarded text and speech recognition heard "Alphy"; the
    agent then tried to forward to an unknown agent. The message already goes
    to this chat's agent, so the forwarding phrase is dropped from line 1
    (the operator's verbatim words stay untouched on the "Wortlaut" voice-note line)."""
    msg = voice_live_tools.compose_message(said, said)
    first = msg.split("\n")[0]
    assert first == f"{voice_live_tools.VOICE_PREFIX} {expected}"
    assert f"„{said}“" in msg  # verbatim kept


@_pytest.mark.parametrize("said", ["Gib mir die Liste der Fehler.", "Sag mir, was du gerade machst.", "Tell me the status."])  # lang-de-ok: German voice sample
def test_compose_message_keeps_normal_requests(said):
    msg = voice_live_tools.compose_message(said, said)
    assert msg.split("\n")[0] == f"{voice_live_tools.VOICE_PREFIX} {said}"


# ── a sealed place (ADR-110): the voice stays inside its own chat ─────────


@pytest.fixture
def sealed_place_transport(monkeypatch):
    """The REAL ``transport_for`` (no double for the routing), with the
    container ops recorded instead of a docker exec."""
    from app.services import acp_chat_transport, agent_chat_input
    from app.services.acp_chat_transport import DockerCtlTransport

    seen: list[tuple] = []

    async def _prompt(self, text, mode=None, origin=None):
        seen.append(("prompt", self._container, self._chat_id))
        return {"ok": True}

    async def _cancel(self):
        seen.append(("cancel", self._container, self._chat_id))
        return {"ok": True}

    async def _queue_clear(self):
        seen.append(("queue_clear", self._container, self._chat_id))
        return {"ok": True, "dropped": []}

    monkeypatch.setattr(DockerCtlTransport, "prompt", _prompt)
    monkeypatch.setattr(DockerCtlTransport, "cancel", _cancel)
    monkeypatch.setattr(DockerCtlTransport, "queue_clear", _queue_clear)
    monkeypatch.setattr(agent_chat_input, "headless_chat_kind", lambda _a: "acp-docker")
    monkeypatch.setattr(acp_chat_transport, "headless_chat_kind", lambda _a: "acp-docker")
    monkeypatch.setattr(acp_chat_transport, "read_acp_turn_status", lambda _a: "working")
    monkeypatch.setattr(voice_live_tools, "STOP_CONFIRM_S", 0.0)
    return seen


async def _sealed_call(make_agent):
    from app.models.board import Board
    from sqlmodel.ext.asyncio.session import AsyncSession

    from tests.conftest import test_engine

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="B", slug=f"b-{uuid.uuid4().hex[:8]}")
        s.add(board)
        await s.commit()
    place = await make_agent(
        name="Front", slug="front-place", harness="omp", board_id=board.id,
        sealed=True, scopes=["tasks:read", "chats:read", "heartbeat"],
    )
    return place, voice_live_tools.open_call(place.id)


async def test_sealed_place_voice_send_and_stop_stay_in_its_own_chat(
    auth_client, voice_on, make_agent, sealed_place_transport
):
    """The navigation mic calls the sealed place. What the voice does there
    is what the operator can do by typing in that chat: the message and the
    stop go to the place's own sealed container and its own chat — never
    a fleet container, never a further chat."""
    place, ref = await _sealed_call(make_agent)
    r = await auth_client.post(URL, json=_send(place, ref))
    assert r.status_code == 200, r.text
    assert r.json()["output"]["delivered"] is True
    r = await auth_client.post(
        URL,
        json={"call_ref": ref, "agent_id": str(place.id), "name": "stop_agent",
              "arguments": {}, "transcript": "Stopp"},
    )
    assert r.status_code == 200, r.text
    assert sealed_place_transport, "nothing reached the place"
    assert {(c, chat) for _op, c, chat in sealed_place_transport} == {("mc-sealed-front-place", None)}


async def test_sealed_place_call_cannot_drive_another_agent(
    auth_client, voice_on, make_agent, sealed_place_transport
):
    """A call opened for the sealed place is bound to it: the same call_ref
    with another agent's id is refused and nothing goes out."""
    place, ref = await _sealed_call(make_agent)
    other = await make_agent(name="Worker", slug="worker-one", harness="omp")
    r = await auth_client.post(URL, json=_send(other, ref))
    assert r.status_code in (403, 404, 409), r.text
    assert sealed_place_transport == []
