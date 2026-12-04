"""A further chat streams its answer live, exactly like the agent's own chat.

Live finding 04.12.2026: in a further chat of an omp agent ("<agent> ·
chat 7") no word of the answer appeared until the whole answer stood there
at once, while the agent's own chat ran in word by word. The bridge writes
the preview snapshots for EVERY chat session (each has its own file under
``.mc/previews/``); the only reader was the agent's chat tailer, which
follows the DEFAULT session, and a further chat's view never opened a
stream.

Contract:

* the further chat's own preview snapshots reach its own live channel
  (``RedisKeys.chat_live_channel``) as ``kind: "preview", source: "acp"``
  events — the same events the agent's own chat gets;
* the snapshots of the agent's DEFAULT session never reach a further
  chat's channel (one chat, one answer);
* ``GET /chat-record/chats/{id}/stream`` refuses the agent's own chat
  (it streams on the agent's ``/chat/stream``) and an unknown chat.

Fixture lines are synthetic copies of the omp / bridge JSONL schema.
Slugs are made up.
"""
from __future__ import annotations

import asyncio
import json
import uuid

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.redis_client import RedisKeys
from app.services import chat_live, chat_record
from tests.conftest import test_engine
from tests.test_chat_record import (  # noqa: F401 — fixtures used by name
    _append,
    _test_factory,
    _write,
    flag_on,
    host_home,
)

pytestmark = pytest.mark.asyncio

_HEAD = {"type": "session", "version": 3, "timestamp": "2026-12-04T08:00:00.000Z",
         "cwd": "/workspace", "bridge": "acp"}


def _preview(text: str, ts: str) -> dict:
    return {"type": "custom_message", "customType": "acp-preview", "content": text,
            "display": True, "attribution": "agent", "id": uuid.uuid4().hex[:8],
            "parentId": None, "timestamp": ts}


async def _further_chat(make_agent, native: str):
    agent = await make_agent(name="Omp Live", slug="omp-live", agent_runtime="cli-bridge", harness="omp")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await chat_record.create_chat(s, None, agent, title="Chat 7")
        await s.commit()
        row = await s.get(type(chat), chat.id)
        await chat_record.pin_native_session(s, row, native)
        await s.commit()
    return agent, chat


async def _wait(predicate, timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.02)
    return predicate()


async def test_further_chat_preview_reaches_its_own_live_channel(
    make_agent, host_home, flag_on, monkeypatch,  # noqa: F811
):
    agent, chat = await _further_chat(make_agent, "s-further")
    ws = host_home / ".mc" / "agents" / "omp-live" / "omp-sessions" / "--workspace--"
    # The agent's own chat (default session) and the further chat: two bridge
    # copies side by side in .mc/, each with its own preview file.
    _write(ws / ".mc" / "2026-12-04T08-00-00_s-main.jsonl", [{**_HEAD, "id": "s-main"}])
    _write(ws / ".mc" / "2026-12-04T08-01-00_s-further.jsonl", [{**_HEAD, "id": "s-further"}])
    main_preview = ws / ".mc" / "previews" / "2026-12-04T08-00-00_s-main_aaaaaa.jsonl"
    further_preview = ws / ".mc" / "previews" / "2026-12-04T08-01-00_s-further_bbbbbb.jsonl"
    # Snapshots of an answer that ended BEFORE anyone looked: never replayed.
    _write(main_preview, [_preview("old main answer", "2026-12-04T08:00:05.000Z")])
    _write(further_preview, [_preview("old further answer", "2026-12-04T08:01:05.000Z")])

    published: list[tuple[str, dict]] = []

    async def _fake(channel, event_type, data):
        published.append((channel, json.loads(json.dumps(data))))

    monkeypatch.setattr(chat_live.sse, "broadcast", _fake)
    manager = chat_live.ChatLiveManager(session_factory=_test_factory)
    manager.POLL_INTERVAL = 0.02
    key = str(chat.id)
    await manager.acquire(key, agent)
    try:
        await asyncio.sleep(0.3)  # the stream found the chat's file
        _append(main_preview, [_preview("main chat is writing", "2026-12-04T08:02:00.000Z")])
        _append(further_preview, [_preview("Hello from", "2026-12-04T08:02:01.000Z")])
        _append(further_preview, [_preview("Hello from chat seven", "2026-12-04T08:02:01.100Z")])
        assert await _wait(lambda: any(d.get("text") == "Hello from chat seven" for _, d in published)), published
        await asyncio.sleep(0.1)
    finally:
        await manager.release(key)

    channels = {c for c, _ in published}
    assert channels == {RedisKeys.chat_live_channel(key)}, channels
    texts = [d["text"] for _, d in published]
    assert texts == ["Hello from", "Hello from chat seven"], texts
    assert all(d["kind"] == "preview" and d["source"] == "acp" and d["uuid"] is None for _, d in published)
    assert not manager.watching(key)


async def test_stream_route_refuses_the_agents_own_chat_and_unknown_chats(
    auth_client, make_agent, flag_on,  # noqa: F811
):
    agent = await make_agent(name="Omp Own", slug="omp-own", agent_runtime="cli-bridge", harness="omp")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        own = await chat_record.ensure_agent_chat(s, agent)
        await s.commit()
    resp = await auth_client.get(f"/api/v1/chat-record/chats/{own.id}/stream")
    assert resp.status_code == 404, resp.text
    resp = await auth_client.get(f"/api/v1/chat-record/chats/{uuid.uuid4()}/stream")
    assert resp.status_code == 404, resp.text


async def test_stream_route_is_off_with_the_record(auth_client):
    resp = await auth_client.get(f"/api/v1/chat-record/chats/{uuid.uuid4()}/stream")
    assert resp.status_code == 404
    assert resp.json()["detail"]["reason"] == "chat_record_disabled"
