"""POST /api/v1/voice/display only accepts https URLs for the url card kind.

The url card opens a link on the operator's device, so the backend is the
first gate: anything but an absolute https URL with a host is rejected with
422 and never reaches the Redis channel. The card's host is derived from the
URL itself, so a sender cannot claim a different domain than the link opens.
"""

import json
import uuid

import fakeredis.aioredis
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine


def _make_voice_app(fake_redis, monkeypatch) -> FastAPI:
    from app.database import get_session
    from app.redis_client import get_redis
    import app.routers.voice as voice_mod

    fa = FastAPI()
    fa.include_router(voice_mod.router)

    async def override_get_session():
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            yield s

    async def override_get_redis():
        return fake_redis

    fa.dependency_overrides[get_session] = override_get_session
    fa.dependency_overrides[get_redis] = override_get_redis
    # The route calls get_redis() directly, not only via Depends.
    monkeypatch.setattr(voice_mod, "get_redis", override_get_redis)
    return fa


@pytest.fixture
async def fake_redis_local():
    server = fakeredis.aioredis.FakeServer()
    redis = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    yield redis
    await redis.aclose()


async def _voice_agent_token() -> str:
    from app.auth import generate_agent_token
    from app.models.agent import Agent
    from app.scopes import Scope

    raw_token, token_hash = generate_agent_token()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(
            Agent(
                id=uuid.uuid4(),
                name=f"voice-{uuid.uuid4().hex[:6]}",
                role="voice",
                agent_token_hash=token_hash,
                scopes=[Scope.VAULT_READ.value],
            )
        )
        await s.commit()
    return raw_token


async def _post_display(app_instance, token: str, body: dict):
    transport = ASGITransport(app=app_instance)
    headers = {"Authorization": f"Bearer {token}"}
    async with AsyncClient(transport=transport, base_url="http://test", headers=headers) as ac:
        return await ac.post("/api/v1/voice/display", json=body)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/a",
        "javascript:alert(1)",
        "data:text/html,<b>x</b>",
        "ftp://example.com/file",
        "//example.com/protocol-relative",
        "https://",
        "not a url",
        "",
    ],
)
async def test_url_card_rejects_non_https(url, fake_redis_local, monkeypatch):
    token = await _voice_agent_token()
    app_instance = _make_voice_app(fake_redis_local, monkeypatch)

    pubsub = fake_redis_local.pubsub()
    await pubsub.subscribe("voice:display")
    await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)

    r = await _post_display(app_instance, token, {"kind": "url", "data": {"url": url}})
    assert r.status_code == 422, r.text

    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.3)
    assert msg is None, "a rejected card must never be published"
    await pubsub.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [{}, {"url": 42}, {"domain": "example.com"}])
async def test_url_card_requires_a_url_string(data, fake_redis_local, monkeypatch):
    token = await _voice_agent_token()
    app_instance = _make_voice_app(fake_redis_local, monkeypatch)
    r = await _post_display(app_instance, token, {"kind": "url", "data": data})
    assert r.status_code == 422, r.text


@pytest.mark.asyncio
async def test_url_card_accepts_https_and_derives_the_host(fake_redis_local, monkeypatch):
    token = await _voice_agent_token()
    app_instance = _make_voice_app(fake_redis_local, monkeypatch)

    pubsub = fake_redis_local.pubsub()
    await pubsub.subscribe("voice:display")
    await pubsub.get_message(ignore_subscribe_messages=True, timeout=0.1)

    r = await _post_display(
        app_instance,
        token,
        {
            "kind": "url",
            "data": {"url": "https://Docs.Example.com/page", "domain": "bank.example.org"},
            "title": "Docs",
        },
    )
    assert r.status_code == 200, r.text
    assert r.json()["ok"] is True

    msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
    assert msg is not None
    published = json.loads(msg["data"])
    assert published["data"]["url"] == "https://Docs.Example.com/page"
    # Host comes from the URL, not from the sender's claim.
    assert published["data"]["domain"] == "docs.example.com"
    await pubsub.aclose()


@pytest.mark.asyncio
async def test_other_kinds_are_not_affected(fake_redis_local, monkeypatch):
    token = await _voice_agent_token()
    app_instance = _make_voice_app(fake_redis_local, monkeypatch)
    r = await _post_display(
        app_instance, token, {"kind": "task", "data": {"task_id": "t1", "title": "x"}}
    )
    assert r.status_code == 200, r.text
