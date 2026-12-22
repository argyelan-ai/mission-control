"""The live call knows its chat; the card signal per chat (ADR-113 PR C).

Contract:

* ``POST /voice/live/session`` answers the call's ``chat_id``: the agent's
  own (default) chat when the browser names none, a further chat of THAT
  agent when it names one. A chat of another agent, of another user, a
  deleted one, or any chat while the record is off → 404, and OpenAI is
  never asked. The call keeps the chat (``voice_live_tools.call_chat``).
* The card signal is content-free (``type`` / ``chat_id`` / ``event_id``)
  and goes to ONE chat: a further chat's signal only on its own channel,
  the agent's own chat's only on the agent channel — and the reverse.
* ``signal_filter`` passes only this chat's signal, rebuilt from the three
  keys; the chat's text on the same channel never passes.
* ``GET /voice/live/chats/{id}/cards`` (the compact bar's "N cards") and
  ``…/cards/stream`` (the signal): the operator only, the chat's owner (or
  an ownerless agent chat) only; agent tokens and other users get nothing.
"""
from __future__ import annotations

import json
import uuid

import httpx
import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.redis_client import RedisKeys
from app.services import chat_card_signal, chat_record, voice_live, voice_live_tools
from tests.conftest import test_engine

pytestmark = pytest.mark.asyncio

FAKE_KEY = "sk-test-" + "LONGLIVED-0123456789abcdef"
ADMIN_ID = uuid.UUID("00000000-0000-0000-0000-000000000099")


@pytest.fixture
def voice_on(monkeypatch):
    monkeypatch.setattr(settings, "voice_live_enabled", True)
    monkeypatch.setattr(settings, "openai_api_key", FAKE_KEY)


@pytest.fixture
def record_on(monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)


@pytest.fixture
def upstream(monkeypatch):
    seen: list[httpx.Request] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(
            200,
            json={"value": "ek_x", "expires_at": 1_900_000_000, "session": json.loads(request.content)["session"]},
        )

    monkeypatch.setattr(voice_live, "_transport", lambda: httpx.MockTransport(_handler))
    return seen


async def _omp_agent(make_agent, name="Omp", slug="omp-a"):
    return await make_agent(name=name, slug=slug, harness="omp")


async def _default_chat(agent):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await chat_record.ensure_agent_chat(s, agent)
        await s.commit()
        return chat


async def _further_chat(agent, owner_id=ADMIN_ID, title="Chat 2"):
    from app.models.user import User

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        owner = await s.get(User, owner_id) if owner_id else None
        chat = await chat_record.create_chat(s, owner, agent, title=title)
        await s.commit()
        return chat


async def _user(role: str, email: str) -> tuple[uuid.UUID, str]:
    from app.auth import create_access_token
    from app.models.user import User

    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email=email, name=email, role=role, is_active=True))
        await s.commit()
    return uid, create_access_token(str(uid), role)


async def _card_rows(chat, n: int, kind: str = "card"):
    from app.models.chat_record import ChatEvent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(type(chat), chat.id)
        sess = await chat_record.ensure_session(
            s, row, native_session_id=f"n-{uuid.uuid4().hex[:6]}", harness="omp",
            runtime_id=None, model=None, place=None, transcript_path=None,
        )
        base = uuid.uuid4().int % 10**9
        for i in range(n):
            s.add(ChatEvent(
                chat_id=chat.id, session_id=sess.id, seq=base + i, rev=base + i, source_key=f"card:{uuid.uuid4()}",
                kind=kind, payload={"kind": kind},
            ))
        await s.commit()


# ── the call knows its chat ──────────────────────────────────────────────


async def test_session_binds_the_agents_own_chat(auth_client, voice_on, record_on, upstream, make_agent):
    agent = await _omp_agent(make_agent)
    own = await _default_chat(agent)
    r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["chat_id"] == str(own.id)
    assert voice_live_tools.call_chat(body["call_ref"]) == own.id


async def test_session_binds_a_further_chat_of_the_same_agent(
    auth_client, voice_on, record_on, upstream, make_agent
):
    agent = await _omp_agent(make_agent)
    await _default_chat(agent)
    further = await _further_chat(agent)
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "chat_id": str(further.id)}
    )
    assert r.status_code == 200, r.text
    assert r.json()["chat_id"] == str(further.id)
    assert voice_live_tools.call_chat(r.json()["call_ref"]) == further.id


async def test_session_without_record_has_no_chat(auth_client, voice_on, upstream, make_agent, monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", False, raising=False)
    agent = await _omp_agent(make_agent)
    r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 200, r.text
    assert r.json()["chat_id"] is None


async def test_session_never_creates_the_default_chat(auth_client, voice_on, record_on, upstream, make_agent):
    """Starting a call reads the record, it never writes a chat row."""
    from sqlmodel import select

    from app.models.chat_record import Chat

    agent = await _omp_agent(make_agent)
    r = await auth_client.post("/api/v1/voice/live/session", json={"agent_id": str(agent.id)})
    assert r.status_code == 200, r.text
    assert r.json()["chat_id"] is None
    async with AsyncSession(test_engine) as s:
        assert (await s.exec(select(Chat))).all() == []


@pytest.mark.parametrize("case", ["other_agent", "other_owner", "deleted", "unknown", "record_off"])
async def test_session_refuses_a_chat_it_may_not_bind(
    auth_client, voice_on, record_on, upstream, make_agent, monkeypatch, case
):
    agent = await _omp_agent(make_agent)
    other = await _omp_agent(make_agent, name="Other", slug="omp-b")
    await _default_chat(agent)
    if case == "other_agent":
        chat_id = (await _further_chat(other)).id
    elif case == "other_owner":
        uid, _ = await _user("admin", "second@mc.local")
        chat_id = (await _further_chat(agent, owner_id=uid)).id
    elif case == "deleted":
        chat = await _further_chat(agent)
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            await chat_record.delete_chat(s, await s.get(type(chat), chat.id))
            await s.commit()
        chat_id = chat.id
    elif case == "unknown":
        chat_id = uuid.uuid4()
    else:
        chat_id = (await _further_chat(agent)).id
        monkeypatch.setattr(settings, "chat_record_enabled", False, raising=False)
    r = await auth_client.post(
        "/api/v1/voice/live/session", json={"agent_id": str(agent.id), "chat_id": str(chat_id)}
    )
    assert r.status_code == 404, r.text
    assert r.json()["detail"]["reason"] == "chat_not_found"
    assert upstream == []  # OpenAI is never asked for a chat MC refused


# ── the signal: content-free, per chat ───────────────────────────────────


async def _listen(fake_redis, *channels):
    pubsub = fake_redis.pubsub()
    await pubsub.subscribe(*channels)
    for _ in channels:  # the subscribe confirmations
        await pubsub.get_message(timeout=1)
    return pubsub


async def _drain(pubsub) -> list[tuple[str, dict]]:
    out = []
    for _ in range(10):
        msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.05)
        if msg is None:
            break
        out.append((msg["channel"], json.loads(msg["data"])))
    return out


@pytest.fixture
def signal_redis(fake_redis, monkeypatch):
    from app.services import sse

    async def _get():
        return fake_redis

    monkeypatch.setattr(sse, "get_redis", _get)
    return fake_redis


async def test_further_chat_signal_lands_only_on_its_own_channel(signal_redis, make_agent):
    agent = await _omp_agent(make_agent)
    own = await _default_chat(agent)
    further = await _further_chat(agent)
    other = await _further_chat(agent, title="Chat 3")
    agent_ch = RedisKeys.agent_chat_channel(str(agent.id))
    further_ch = RedisKeys.chat_live_channel(str(further.id))
    other_ch = RedisKeys.chat_live_channel(str(other.id))
    own_ch = RedisKeys.chat_live_channel(str(own.id))
    pubsub = await _listen(signal_redis, agent_ch, further_ch, other_ch, own_ch)
    event_id = uuid.uuid4()

    await chat_card_signal.publish_card_signal(further, event_id)

    got = await _drain(pubsub)
    assert [ch for ch, _ in got] == [further_ch]  # the agent's own chat stays silent
    payload = got[0][1]
    assert payload["event"] == "chat_card"
    assert payload["data"] == {"type": "card_added", "chat_id": str(further.id), "event_id": str(event_id)}


async def test_own_chat_signal_lands_only_on_the_agent_channel(signal_redis, make_agent):
    agent = await _omp_agent(make_agent)
    own = await _default_chat(agent)
    further = await _further_chat(agent)
    agent_ch = RedisKeys.agent_chat_channel(str(agent.id))
    further_ch = RedisKeys.chat_live_channel(str(further.id))
    pubsub = await _listen(signal_redis, agent_ch, further_ch)

    await chat_card_signal.publish_card_signal(own, uuid.uuid4())

    got = await _drain(pubsub)
    assert [ch for ch, _ in got] == [agent_ch]  # the further chat stays silent


async def test_signal_carries_ids_only(signal_redis, make_agent):
    agent = await _omp_agent(make_agent, name="Secret Name")
    further = await _further_chat(agent, title="Secret Title")
    pubsub = await _listen(signal_redis, RedisKeys.chat_live_channel(str(further.id)))
    await chat_card_signal.publish_card_signal(further, uuid.uuid4())
    [(_, payload)] = await _drain(pubsub)
    assert set(payload["data"]) == chat_card_signal.SIGNAL_KEYS
    raw = json.dumps(payload)
    assert "Secret" not in raw


def test_signal_filter_passes_only_this_chats_signal_rebuilt():
    mine, theirs = str(uuid.uuid4()), str(uuid.uuid4())
    keep = chat_card_signal.signal_filter(mine)
    ev = str(uuid.uuid4())
    # The chat's own text on the same (agent) channel never passes.
    assert keep("c", {"event": "chat_event", "data": {"kind": "message", "text": "secret"}}) is None
    assert keep("c", {"event": "chat_card", "data": {"type": "card_added", "chat_id": theirs, "event_id": ev}}) is None
    assert keep("c", {"event": "chat_card", "data": {"type": "other", "chat_id": mine, "event_id": ev}}) is None
    assert keep("c", {"event": "chat_card", "data": "nope"}) is None
    # Extra keys a careless publisher added are dropped: rebuilt from ids.
    out = keep("c", {"event": "chat_card", "data": {"type": "card_added", "chat_id": mine, "event_id": ev, "text": "x"}})
    assert out == {"event": "chat_card", "data": {"type": "card_added", "chat_id": mine, "event_id": ev}}


# ── "N cards" and the signal stream: who may read them ───────────────────


async def test_card_count_counts_card_rows_of_this_chat_only(auth_client, voice_on, record_on, make_agent):
    agent = await _omp_agent(make_agent)
    own = await _default_chat(agent)
    further = await _further_chat(agent)
    await _card_rows(further, 2)
    await _card_rows(further, 1, kind="message")
    await _card_rows(own, 1)
    r = await auth_client.get(f"/api/v1/voice/live/chats/{further.id}/cards")
    assert r.status_code == 200, r.text
    assert r.json() == {"chat_id": str(further.id), "count": 2}
    r = await auth_client.get(f"/api/v1/voice/live/chats/{own.id}/cards")
    assert r.json() == {"chat_id": str(own.id), "count": 1}


async def test_card_count_is_zero_today(auth_client, voice_on, record_on, make_agent):
    """Nothing writes card rows before PR W: the bar shows nothing."""
    agent = await _omp_agent(make_agent)
    own = await _default_chat(agent)
    r = await auth_client.get(f"/api/v1/voice/live/chats/{own.id}/cards")
    assert r.json()["count"] == 0


async def test_card_count_hides_cleared_cards(auth_client, voice_on, record_on, make_agent):
    agent = await _omp_agent(make_agent)
    further = await _further_chat(agent)
    await _card_rows(further, 2)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        from datetime import timedelta

        row = await s.get(type(further), further.id)
        await chat_record.clear_chat(s, row)
        row.cleared_at = row.cleared_at + timedelta(seconds=5)
        await s.commit()
    r = await auth_client.get(f"/api/v1/voice/live/chats/{further.id}/cards")
    assert r.json()["count"] == 0


def _stub_stream(monkeypatch):
    """The real stream subscribes to Redis forever; record what it would
    subscribe to and end at once."""
    from app.routers import voice_live as router_mod

    seen: dict = {}

    async def _gen(channels, transform=None):
        seen["channels"] = channels
        seen["transform"] = transform
        yield {"event": "ping", "data": "{}"}

    monkeypatch.setattr(router_mod, "_signal_stream", _gen)
    return seen


@pytest.mark.parametrize("which", ["further", "own"])
async def test_signal_stream_subscribes_to_this_chats_channel_through_the_filter(
    auth_client, voice_on, record_on, make_agent, monkeypatch, which
):
    seen = _stub_stream(monkeypatch)
    agent = await _omp_agent(make_agent)
    own = await _default_chat(agent)
    further = await _further_chat(agent)
    chat = further if which == "further" else own
    r = await auth_client.get(f"/api/v1/voice/live/chats/{chat.id}/cards/stream")
    assert r.status_code == 200, r.text
    expected = (
        RedisKeys.chat_live_channel(str(further.id))
        if which == "further"
        else RedisKeys.agent_chat_channel(str(agent.id))
    )
    assert seen["channels"] == [expected]
    keep = seen["transform"]
    ev = str(uuid.uuid4())
    assert keep("c", {"event": "chat_event", "data": {"kind": "message", "text": "x"}}) is None
    assert keep("c", {"event": "chat_card", "data": chat_card_signal.card_signal(chat.id, ev)}) is not None
    other = further if which == "own" else own
    assert keep("c", {"event": "chat_card", "data": chat_card_signal.card_signal(other.id, ev)}) is None


@pytest.mark.parametrize("path", ["cards", "cards/stream"])
async def test_another_users_chat_is_not_there(client, voice_on, record_on, make_agent, monkeypatch, path):
    """An admin who does not own the chat gets 404 — like an unknown chat."""
    _stub_stream(monkeypatch)
    agent = await _omp_agent(make_agent)
    owner_id, _ = await _user("admin", "owner@mc.local")
    chat = await _further_chat(agent, owner_id=owner_id)
    _, token = await _user("admin", "intruder@mc.local")
    client.headers["Authorization"] = f"Bearer {token}"
    r = await client.get(f"/api/v1/voice/live/chats/{chat.id}/{path}")
    assert r.status_code == 404
    r = await client.get(f"/api/v1/voice/live/chats/{uuid.uuid4()}/{path}")
    assert r.status_code == 404


@pytest.mark.parametrize("path", ["cards", "cards/stream"])
@pytest.mark.parametrize("role", ["operator", "viewer"])
async def test_owner_without_operator_role_gets_nothing(
    client, voice_on, record_on, make_agent, monkeypatch, path, role
):
    _stub_stream(monkeypatch)
    agent = await _omp_agent(make_agent)
    uid, token = await _user(role, f"{role}@mc.local")
    chat = await _further_chat(agent, owner_id=uid)
    client.headers["Authorization"] = f"Bearer {token}"
    r = await client.get(f"/api/v1/voice/live/chats/{chat.id}/{path}")
    assert r.status_code == 403


@pytest.mark.parametrize("path", ["cards", "cards/stream"])
async def test_agent_token_gets_nothing_not_even_its_own_chat(
    client, voice_on, record_on, make_agent, monkeypatch, path
):
    from app.auth import generate_agent_token

    seen = _stub_stream(monkeypatch)
    raw, token_hash = generate_agent_token()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", agent_token_hash=token_hash)
    other = await _omp_agent(make_agent, name="Other", slug="omp-b")
    own = await _default_chat(agent)
    foreign = await _further_chat(other)
    client.headers["Authorization"] = f"Bearer {raw}"
    for chat in (own, foreign):
        r = await client.get(f"/api/v1/voice/live/chats/{chat.id}/{path}")
        assert r.status_code in (401, 403), r.text
    assert seen == {}  # never subscribed


@pytest.mark.parametrize("path", ["cards", "cards/stream"])
async def test_record_off_or_voice_off_is_404(auth_client, voice_on, make_agent, monkeypatch, path):
    _stub_stream(monkeypatch)
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    agent = await _omp_agent(make_agent)
    own = await _default_chat(agent)
    monkeypatch.setattr(settings, "chat_record_enabled", False, raising=False)
    assert (await auth_client.get(f"/api/v1/voice/live/chats/{own.id}/{path}")).status_code == 404
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    monkeypatch.setattr(settings, "voice_live_enabled", False)
    assert (await auth_client.get(f"/api/v1/voice/live/chats/{own.id}/{path}")).status_code == 404


async def test_deleted_chat_is_not_there(auth_client, voice_on, record_on, make_agent, monkeypatch):
    _stub_stream(monkeypatch)
    agent = await _omp_agent(make_agent)
    chat = await _further_chat(agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await chat_record.delete_chat(s, await s.get(type(chat), chat.id))
        await s.commit()
    assert (await auth_client.get(f"/api/v1/voice/live/chats/{chat.id}/cards")).status_code == 404
    assert (await auth_client.get(f"/api/v1/voice/live/chats/{chat.id}/cards/stream")).status_code == 404


def test_stream_path_may_get_a_ticket():
    from app.services.stream_tickets import is_stream_path

    assert is_stream_path(f"/api/v1/voice/live/chats/{uuid.uuid4()}/cards/stream")

