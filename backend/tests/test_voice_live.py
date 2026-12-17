"""Live voice in the chat — client-secret minting (voice PR 1, ADR-091 draft).

Pins: switch off / no key → 404; admin only; the long-lived OpenAI key never
appears in a response body or a log line (also on upstream errors that echo
it); quota → ``no_credits``; the session config is server-owned (model,
semantic VAD with barge-in, transcription, persona) and the persona is a
snapshot (a wording change must be a visible diff).
"""
from __future__ import annotations

import json
import logging
import uuid

import httpx
import pytest

from app.config import settings
from app.services import voice_live

# Split so secret scanners do not flag the made-up test key.
FAKE_KEY = "sk-test-" + "LONGLIVED-0123456789abcdef"
FAKE_EK = "ek_shortlived_abc123"


@pytest.fixture
def voice_on(monkeypatch):
    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "openai_api_key", FAKE_KEY)


def _upstream(monkeypatch, handler):
    seen: list[httpx.Request] = []

    def _wrapped(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    monkeypatch.setattr(voice_live, "_transport", lambda: httpx.MockTransport(_wrapped))
    return seen


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "value": FAKE_EK,
            "expires_at": 1_900_000_000,
            "session": json.loads(request.content)["session"],
        },
    )


async def _agent(make_agent, name="Boss"):
    return await make_agent(name=name)


# ── switch and auth ──────────────────────────────────────────────────────


async def test_config_404_when_switch_off(auth_client, monkeypatch):
    monkeypatch.setattr(settings, "voice_live_enabled", False)
    monkeypatch.setattr(settings, "openai_api_key", FAKE_KEY)
    r = await auth_client.get("/api/v1/voice/live/config")
    assert r.status_code == 404


async def test_config_404_when_key_missing(auth_client, monkeypatch):
    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "openai_api_key", "")
    r = await auth_client.get("/api/v1/voice/live/config")
    assert r.status_code == 404


async def test_config_on(auth_client, voice_on):
    r = await auth_client.get("/api/v1/voice/live/config")
    assert r.status_code == 200
    body = r.json()
    # PR 6: the brakes the browser enforces and today's budget come along.
    assert {k: body.pop(k) for k in ("limits", "budget")}.keys() == {"limits", "budget"}
    assert body == {"enabled": True, "model": "gpt-realtime-2.1", "voice": "marin"}
    assert FAKE_KEY not in r.text


async def test_session_404_when_switch_off_and_no_upstream_call(auth_client, make_agent, monkeypatch):
    monkeypatch.setattr(settings, "voice_live_enabled", False)
    monkeypatch.setattr(settings, "openai_api_key", FAKE_KEY)
    seen = _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent)
    r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 404
    assert seen == []


async def test_session_requires_login(client, voice_on, make_agent):
    agent = await _agent(make_agent)
    r = await client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code in (401, 403)


@pytest.mark.parametrize("role", ["operator", "viewer"])
async def test_session_admin_only(client, voice_on, make_agent, monkeypatch, role):
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.auth import create_access_token
    from app.models.user import User
    from tests.conftest import test_engine

    seen = _upstream(monkeypatch, _ok)
    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}@mc.local", name=role, role=role, is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), role)}"
    agent = await _agent(make_agent)
    r = await client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 403
    assert seen == []


async def test_session_unknown_agent_404(auth_client, voice_on, monkeypatch):
    seen = _upstream(monkeypatch, _ok)
    r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(uuid.uuid4())})
    assert r.status_code == 404
    assert seen == []


async def test_session_rejects_unknown_lang(auth_client, voice_on, make_agent, monkeypatch):
    _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent)
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "lang": "fr"}
    )
    assert r.status_code == 422


# ── minting ──────────────────────────────────────────────────────────────


async def test_session_mints_client_secret_with_server_owned_config(
    auth_client, voice_on, make_agent, monkeypatch
):
    seen = _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent, name="Boss")
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "lang": "de"}
    )
    assert r.status_code == 200, r.text
    body = r.json()
    assert isinstance(body.pop("call_ref"), str)
    assert set(body.pop("limits")) == {"idle_hangup_s", "idle_warn_s", "max_call_s"}
    assert body == {
        "client_secret": FAKE_EK,
        "expires_at": 1_900_000_000,
        "model": "gpt-realtime-2.1",
        "voice": "marin",
        "calls_url": "https://api.openai.com/v1/realtime/calls",
        "agent_name": "Boss",
        # ADR-113 PR C: the call's chat; none while the chat record is off.
        "chat_id": None,
    }

    assert len(seen) == 1
    req = seen[0]
    assert str(req.url) == "https://api.openai.com/v1/realtime/client_secrets"
    assert req.headers["Authorization"] == f"Bearer {FAKE_KEY}"
    sent = json.loads(req.content)
    assert sent["expires_after"] == {"anchor": "created_at", "seconds": 60}
    s = sent["session"]
    assert s["type"] == "realtime"
    assert s["model"] == "gpt-realtime-2.1"
    assert s["audio"]["output"]["voice"] == "marin"
    assert s["audio"]["input"]["turn_detection"] == {
        "type": "semantic_vad",
        "create_response": True,
        "interrupt_response": True,
    }
    assert s["audio"]["input"]["transcription"]["model"]
    assert "language" not in s["audio"]["input"]["transcription"]
    # PR 2: two hands, both run by MC — never a stop/keys tool (PR 4).
    assert [t["name"] for t in s["tools"]] == ["send_to_agent", "stop_agent", "get_agent_status"]
    assert s["tool_choice"] == "auto"
    assert "Boss" in s["instructions"]
    assert "German" in s["instructions"].split("# Language and length")[1].splitlines()[1]


# ── voice language preference (operator request 13.10.2026) ─────────────
# "Automatic" (default) keeps following the UI locale, as above. An explicit
# preference overrides the UI and also sets the realtime transcription hint,
# so German answers happen even on an English UI.


async def _set_voice_language(auth_client, value):
    r = await auth_client.put("/api/v1/settings/voice_language", json={"value": {"language": value}})
    assert r.status_code == 200, r.text


async def test_voice_language_preference_sets_transcription_hint_and_persona(
    auth_client, voice_on, make_agent, monkeypatch
):
    await _set_voice_language(auth_client, "de")
    seen = _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent, name="Boss")
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "lang": "en"}
    )
    assert r.status_code == 200, r.text
    sent = json.loads(seen[0].content)
    s = sent["session"]
    assert s["audio"]["input"]["transcription"]["language"] == "de"
    assert "German" in s["instructions"].split("# Language and length")[1].splitlines()[1]


async def test_voice_language_preference_english_overrides_german_ui(
    auth_client, voice_on, make_agent, monkeypatch
):
    await _set_voice_language(auth_client, "en")
    seen = _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent, name="Boss")
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "lang": "de"}
    )
    assert r.status_code == 200, r.text
    sent = json.loads(seen[0].content)
    s = sent["session"]
    assert s["audio"]["input"]["transcription"]["language"] == "en"
    assert "English" in s["instructions"].split("# Language and length")[1].splitlines()[1]


async def test_voice_language_preference_auto_follows_ui_like_before(
    auth_client, voice_on, make_agent, monkeypatch
):
    await _set_voice_language(auth_client, "auto")
    seen = _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent, name="Boss")
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "lang": "de"}
    )
    assert r.status_code == 200, r.text
    sent = json.loads(seen[0].content)
    s = sent["session"]
    assert "language" not in s["audio"]["input"]["transcription"]
    assert "German" in s["instructions"].split("# Language and length")[1].splitlines()[1]


async def test_voice_language_preference_unknown_value_falls_back_to_auto(
    auth_client, voice_on, make_agent, monkeypatch
):
    # A stray/garbage stored value must never break minting — fall back to
    # following the UI, exactly like "auto".
    await _set_voice_language(auth_client, "fr")
    seen = _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent, name="Boss")
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "lang": "en"}
    )
    assert r.status_code == 200, r.text
    sent = json.loads(seen[0].content)
    s = sent["session"]
    assert "language" not in s["audio"]["input"]["transcription"]
    assert "English" in s["instructions"].split("# Language and length")[1].splitlines()[1]


@pytest.mark.parametrize(
    "status,payload,reason,expected_status",
    [
        (429, {"error": {"type": "insufficient_quota", "code": "insufficient_quota"}}, "no_credits", 402),
        (429, {"error": {"type": "requests", "code": "rate_limit_exceeded"}}, "rate_limited", 429),
        (401, {"error": {"code": "invalid_api_key"}}, "upstream_auth", 502),
        (500, {"error": {"code": "server_error"}}, "upstream_error", 502),
    ],
)
async def test_upstream_errors_map_to_reason_without_key(
    auth_client, voice_on, make_agent, monkeypatch, caplog, status, payload, reason, expected_status
):
    # Upstream echoes the key in its message (OpenAI does this for a wrong
    # key: "Incorrect API key provided: sk-…") — it must not travel on.
    payload["error"]["message"] = f"Incorrect API key provided: {FAKE_KEY}"
    _upstream(monkeypatch, lambda _r: httpx.Response(status, json=payload))
    agent = await _agent(make_agent)
    with caplog.at_level(logging.DEBUG):
        r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == expected_status
    assert r.json() == {"detail": {"reason": reason}}
    assert FAKE_KEY not in r.text
    assert FAKE_KEY not in caplog.text


async def test_network_error_no_key_in_logs(auth_client, voice_on, make_agent, monkeypatch, caplog):
    def _boom(request):
        raise httpx.ConnectError(f"connect failed for {request.headers['Authorization']}")

    _upstream(monkeypatch, _boom)
    agent = await _agent(make_agent)
    with caplog.at_level(logging.DEBUG):
        r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 502
    assert r.json() == {"detail": {"reason": "upstream_unreachable"}}
    assert FAKE_KEY not in r.text
    assert FAKE_KEY not in caplog.text


async def test_never_hands_out_the_long_lived_key(auth_client, voice_on, make_agent, monkeypatch, caplog):
    """Sabotage guard: an upstream (or a bug) that answers with the real key
    as 'value' must not reach the browser."""
    _upstream(monkeypatch, lambda _r: httpx.Response(200, json={"value": FAKE_KEY, "expires_at": 1}))
    agent = await _agent(make_agent)
    with caplog.at_level(logging.DEBUG):
        r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 502
    assert FAKE_KEY not in r.text
    assert FAKE_KEY not in caplog.text


async def test_success_logs_no_secret(auth_client, voice_on, make_agent, monkeypatch, caplog):
    _upstream(monkeypatch, _ok)
    agent = await _agent(make_agent)
    with caplog.at_level(logging.DEBUG):
        r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 200
    assert FAKE_KEY not in caplog.text
    assert FAKE_EK not in caplog.text


# ── persona ──────────────────────────────────────────────────────────────


def test_persona_v3_snapshot():
    text = voice_live.build_instructions("Boss", "en")
    assert voice_live.PERSONA_VERSION == "v3"
    # Order recommended by OpenAI's realtime prompting guide (bauplan B2).
    heads = [line for line in text.splitlines() if line.startswith("# ")]
    assert heads == [
        "# Personality",
        "# Language and length",
        "# Backchannel",
        "# Interruptions",
        "# Stopping",
        "# Delegation",
        "# Status",
        "# Progress updates",
        "# Hard rules",
    ]
    for rule in (
        "Notiert, geb ich weiter.",
        "Got it, passing it on.",
        "never a cancel",
        "Do NOT delegate only when",
        "Default: pass it on.",
        "Never say something is done, finished or successful unless Boss reported it",
        "Approvals are never given by voice",
        "bitte im Chat antippen",
        # voice PR 4: stop by voice, only on a pure stop command, confirmed by MC
        "Call stop_agent only when the operator's whole utterance is a stop command",
        "\"Stopp den Container\"",
        "pass them on with send_to_agent",
        "Say \"Gestoppt.\" (or \"Stopped.\") only when the stop_agent result says stopped=true",
        "Talking over you never stops the agent.",
        "Bitte im Chat antippen.",
        "One or two short sentences",
        # voice PR 3: progress items + the no-success guard
        "[MC progress",
        "agent_final=true",
        "[MC correction",
        "Never interrupt the operator",
    ):
        assert rule in text, rule
    assert "not built yet" not in text  # PR 1 wording is gone
    assert "not available yet" not in text  # PR 2-3 wording ("stopping not available yet") is gone
    assert "Start in English" in text
    assert "Start in German" in voice_live.build_instructions("Boss", "de")


def test_persona_clamps_agent_name():
    text = voice_live.build_instructions("x" * 500, "en")
    assert "x" * 81 not in text


def test_resolve_voice_language_explicit_preference_wins():
    assert voice_live.resolve_voice_language("de", "en") == ("de", "de")
    assert voice_live.resolve_voice_language("en", "de") == ("en", "en")


def test_resolve_voice_language_auto_or_unknown_follows_ui_with_no_hint():
    assert voice_live.resolve_voice_language("auto", "de") == ("de", None)
    assert voice_live.resolve_voice_language(None, "en") == ("en", None)
    assert voice_live.resolve_voice_language("fr", "en") == ("en", None)



def test_voice_delegates_by_default_not_general_questions():
    """Live test 13.10.2026: "Antworte bitte nur mit dem Wort Kirsche" was  # lang-de-ok: German quote as data
    answered by the voice itself instead of reaching the agent. The operator's
    rule: the chat mic talks to THIS agent (like Hermes) — the voice answers
    itself only for status, greetings/line checks and approvals."""
    from app.services import voice_live
    src = __import__("inspect").getsource(voice_live)
    assert "general question you can answer" not in src
    assert "Default: pass it on." in src


# ── default target: the navigation mic talks to the lead agent (voice PR 5) ──


async def _board(async_session, name="Board", slug=None):
    from app.models.board import Board

    board = Board(name=name, slug=slug or f"b-{uuid.uuid4().hex[:8]}")
    async_session.add(board)
    await async_session.commit()
    await async_session.refresh(board)
    return board


async def test_default_target_404_when_switch_off(auth_client, make_agent, async_session, monkeypatch):
    monkeypatch.setattr(settings, "voice_live_enabled", False)
    board = await _board(async_session)
    await make_agent(name="Lead", board_id=board.id, is_board_lead=True)
    r = await auth_client.get("/api/v1/voice/live/default-target")
    assert r.status_code == 404


@pytest.mark.parametrize("role", ["operator", "viewer"])
async def test_default_target_admin_only(client, voice_on, role):
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.auth import create_access_token
    from app.models.user import User
    from tests.conftest import test_engine

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=f"{role}@mc.local", name=role, role=role, is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), role)}"
    r = await client.get("/api/v1/voice/live/default-target")
    assert r.status_code == 403


async def test_default_target_is_the_board_lead(auth_client, voice_on, make_agent, async_session):
    board = await _board(async_session)
    await make_agent(name="Worker", board_id=board.id, is_board_lead=False)
    lead = await make_agent(name="Chief", board_id=board.id, is_board_lead=True)
    r = await auth_client.get("/api/v1/voice/live/default-target", params={"board_id": str(board.id)})
    assert r.status_code == 200
    assert r.json() == {"agent_id": str(lead.id), "agent_name": "Chief"}


async def test_default_target_follows_the_active_board(auth_client, voice_on, make_agent, async_session):
    a = await _board(async_session, "A")
    b = await _board(async_session, "B")
    await make_agent(name="Lead A", board_id=a.id, is_board_lead=True)
    lead_b = await make_agent(name="Lead B", board_id=b.id, is_board_lead=True)
    r = await auth_client.get("/api/v1/voice/live/default-target", params={"board_id": str(b.id)})
    assert r.json()["agent_id"] == str(lead_b.id)


async def test_default_target_falls_back_to_any_lead(auth_client, voice_on, make_agent, async_session):
    """No board picked yet (fresh browser) or a board without a lead: the
    one lead the fleet has still answers — never Jarvis by surprise."""
    a = await _board(async_session, "A")
    empty = await _board(async_session, "Empty")
    lead = await make_agent(name="Chief", board_id=a.id, is_board_lead=True)
    for params in ({}, {"board_id": str(empty.id)}):
        r = await auth_client.get("/api/v1/voice/live/default-target", params=params)
        assert r.status_code == 200
        assert r.json()["agent_id"] == str(lead.id)


async def test_default_target_skips_archived_leads(auth_client, voice_on, make_agent, async_session):
    from datetime import datetime, timezone

    board = await _board(async_session)
    await make_agent(
        name="Old", board_id=board.id, is_board_lead=True, archived_at=datetime.now(timezone.utc)
    )
    r = await auth_client.get("/api/v1/voice/live/default-target", params={"board_id": str(board.id)})
    assert r.status_code == 404
    assert r.json()["detail"] == "no_lead"


async def test_default_target_404_without_any_lead(auth_client, voice_on, make_agent):
    await make_agent(name="Solo")
    r = await auth_client.get("/api/v1/voice/live/default-target")
    assert r.status_code == 404
    assert r.json()["detail"] == "no_lead"


# ── default target: the sealed place first (ADR-110, "Jarvis in front") ──

_SEALED_SCOPES = ["tasks:read", "chats:read", "heartbeat"]


async def _place(make_agent, board, name, **kw):
    """A sealed place (ADR-110 §4): a board, a scope list within
    ``SEALED_ALLOWED``, no Discord channel. The name is made up."""
    return await make_agent(name=name, board_id=board.id, sealed=True, scopes=_SEALED_SCOPES, **kw)


async def test_default_target_is_the_sealed_place_not_the_lead(auth_client, voice_on, make_agent, async_session):
    board = await _board(async_session)
    await make_agent(name="Chief", board_id=board.id, is_board_lead=True)
    place = await _place(make_agent, board, "Front")
    r = await auth_client.get("/api/v1/voice/live/default-target", params={"board_id": str(board.id)})
    assert r.status_code == 200
    assert r.json() == {"agent_id": str(place.id), "agent_name": "Front"}


async def test_default_target_prefers_the_active_boards_sealed_place(auth_client, voice_on, make_agent, async_session):
    from datetime import datetime, timedelta, timezone

    a = await _board(async_session, "A")
    b = await _board(async_session, "B")
    now = datetime.now(timezone.utc)
    await _place(make_agent, a, "Older", created_at=now - timedelta(days=2))
    on_b = await _place(make_agent, b, "On B", created_at=now)
    r = await auth_client.get("/api/v1/voice/live/default-target", params={"board_id": str(b.id)})
    assert r.json()["agent_id"] == str(on_b.id)


async def test_default_target_falls_back_to_the_oldest_sealed_place(auth_client, voice_on, make_agent, async_session):
    """No board picked, or a board without a sealed place: the oldest
    sealed place anywhere still beats the lead — even the active board's."""
    from datetime import datetime, timedelta, timezone

    a = await _board(async_session, "A")
    b = await _board(async_session, "B")
    now = datetime.now(timezone.utc)
    await make_agent(name="Chief", board_id=b.id, is_board_lead=True)
    oldest = await _place(make_agent, a, "First", created_at=now - timedelta(days=3))
    await _place(make_agent, a, "Second", created_at=now - timedelta(days=1))
    for params in ({}, {"board_id": str(b.id)}):
        r = await auth_client.get("/api/v1/voice/live/default-target", params=params)
        assert r.status_code == 200
        assert r.json()["agent_id"] == str(oldest.id)


async def test_default_target_skips_archived_sealed_places(auth_client, voice_on, make_agent, async_session):
    from datetime import datetime, timezone

    board = await _board(async_session)
    lead = await make_agent(name="Chief", board_id=board.id, is_board_lead=True)
    await _place(make_agent, board, "Gone", archived_at=datetime.now(timezone.utc))
    r = await auth_client.get("/api/v1/voice/live/default-target", params={"board_id": str(board.id)})
    assert r.status_code == 200
    assert r.json()["agent_id"] == str(lead.id)


def test_pinned_voice_language_never_switches():
    """Operator 13.10.2026: with "Deutsch" chosen in Settings the voice must
    speak German even when spoken to in English (live: an English greeting
    got an English answer). "Automatic" keeps mirroring the speaker."""
    from app.services import voice_live
    pinned = voice_live.build_session_config("Lead", "de", "de")["instructions"]
    assert "Always speak German" in pinned
    assert "switch to English" not in pinned
    auto = voice_live.build_session_config("Lead", "de", None)["instructions"]
    assert "switch to English" in auto
