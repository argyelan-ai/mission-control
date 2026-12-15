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
import contextlib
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


def _taking_turns():
    """A session factory for the follow AND the test's own writes that lets
    only one of them hold a session at a time.

    The SQLite lane's engine is a ``StaticPool``: every session gets the SAME
    connection. When the follow's read session closes (a rollback) between
    the test's flush and its commit, that rollback silently undoes the
    test's write — the chat is never marked deleted and the follow rightly
    goes on (CI run 49438927941; about 2 in 5 runs on a loaded machine).
    Postgres gives each session its own transaction, so there the two never
    touch; here they take turns, which is what separate transactions mean.
    """
    lock = asyncio.Lock()

    @contextlib.asynccontextmanager
    async def _session():
        async with lock:
            async with _test_factory() as s:
                yield s

    return _session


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


# ── review M2: the route refuses what the viewer may not stream ────────────


async def test_stream_route_refuses_a_chat_owned_by_someone_else(make_agent, flag_on, client):  # noqa: F811
    from app.auth import create_access_token
    from app.models.user import User

    agent, chat = await _further_chat(make_agent, "s-other")
    other, viewer = uuid.uuid4(), uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=other, email="o@mc.local", name="O", role="operator", is_active=True))
        s.add(User(id=viewer, email="v@mc.local", name="V", role="operator", is_active=True))
        await s.commit()
        row = await s.get(type(chat), chat.id)
        row.owner_user_id = other
        s.add(row)
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(viewer), 'operator')}"
    resp = await client.get(f"/api/v1/chat-record/chats/{chat.id}/stream")
    assert resp.status_code == 404, resp.text


async def test_stream_route_refuses_an_archived_chat(auth_client, make_agent, flag_on):  # noqa: F811
    from datetime import datetime, timezone

    _agent, chat = await _further_chat(make_agent, "s-arch")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(type(chat), chat.id)
        row.archived_at = datetime.now(timezone.utc).replace(tzinfo=None)
        s.add(row)
        await s.commit()
    resp = await auth_client.get(f"/api/v1/chat-record/chats/{chat.id}/stream")
    assert resp.status_code == 404, resp.text


async def test_stream_route_refuses_a_deleted_chat(auth_client, make_agent, flag_on):  # noqa: F811
    _agent, chat = await _further_chat(make_agent, "s-del")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(type(chat), chat.id)
        await chat_record.delete_chat(s, row)
        await s.commit()
    resp = await auth_client.get(f"/api/v1/chat-record/chats/{chat.id}/stream")
    assert resp.status_code == 404, resp.text


async def test_stream_route_needs_a_login(client, make_agent, flag_on):  # noqa: F811
    _agent, chat = await _further_chat(make_agent, "s-anon")
    client.headers.pop("Authorization", None)
    resp = await client.get(f"/api/v1/chat-record/chats/{chat.id}/stream")
    assert resp.status_code in (401, 403), resp.text


# ── review M2: one task per chat, shared by its viewers ─────────────────────


async def test_two_viewers_share_one_follow_and_the_last_one_ends_it(make_agent, flag_on):  # noqa: F811
    agent, chat = await _further_chat(make_agent, "s-ref")
    manager = chat_live.ChatLiveManager(session_factory=_test_factory)
    key = str(chat.id)
    await manager.acquire(key, agent)
    task = manager._tasks[key]
    await manager.acquire(key, agent)
    assert manager._tasks[key] is task, "a second viewer must not start a second follow"
    await manager.release(key)
    await asyncio.sleep(0.05)
    assert manager.watching(key), "one viewer is still there"
    await manager.release(key)
    assert not manager.watching(key)
    assert task.done()


# ── review m2/m3/m4: what the follow stops on, skips, and how often it asks ─


async def test_the_follow_stops_when_the_chat_is_deleted_or_changes_owner(
    make_agent, host_home, flag_on,  # noqa: F811
):
    agent, chat = await _further_chat(make_agent, "s-gone")
    session = _taking_turns()
    manager = chat_live.ChatLiveManager(session_factory=session)
    manager.POLL_INTERVAL = 0.01
    manager.RESOLVE_PENDING_SECONDS = 0.01
    manager.RESOLVE_PENDING_MAX = 0.02
    key = str(chat.id)
    await manager.acquire(key, agent)
    try:
        await asyncio.sleep(0.1)
        assert manager.watching(key)
        async with session() as s:
            row = await s.get(type(chat), chat.id)
            row.owner_user_id = uuid.uuid4()
            s.add(row)
            await s.commit()
        assert await _wait(lambda: not manager.watching(key), 3.0), "owner changed: the follow must end"
    finally:
        await manager.release(key)

    agent2, chat2 = await _further_chat(make_agent, "s-gone2")
    key2 = str(chat2.id)
    await manager.acquire(key2, agent2)
    try:
        await asyncio.sleep(0.1)
        async with session() as s:
            # deleted_at alone (delete_chat also archives — the follow must
            # not depend on that).
            from datetime import datetime, timezone

            row = await s.get(type(chat2), chat2.id)
            row.deleted_at = datetime.now(timezone.utc).replace(tzinfo=None)
            s.add(row)
            await s.commit()
        assert await _wait(lambda: not manager.watching(key2), 3.0), "deleted: the follow must end"
    finally:
        await manager.release(key2)


async def test_a_preview_outside_the_agents_folder_or_refused_by_the_harness_is_not_streamed(
    make_agent, host_home, flag_on, monkeypatch, tmp_path,  # noqa: F811
):
    agent, chat = await _further_chat(make_agent, "s-gate")
    ws = host_home / ".mc" / "agents" / "omp-live" / "omp-sessions" / "--workspace--"
    _write(ws / ".mc" / "2026-12-04T08-01-00_s-gate.jsonl", [{**_HEAD, "id": "s-gate"}])
    outside = tmp_path / "elsewhere" / "2026-12-04T08-01-00_s-gate_cccccc.jsonl"
    _write(outside, [])
    from app.services import transcript_adapters

    real = transcript_adapters.adapter_for

    def _adapter(a):
        import dataclasses

        return dataclasses.replace(real(a), preview_channel=lambda path: outside)

    monkeypatch.setattr(transcript_adapters, "adapter_for", _adapter)
    published: list[dict] = []

    async def _fake(channel, event_type, data):
        published.append(data)

    monkeypatch.setattr(chat_live.sse, "broadcast", _fake)
    manager = chat_live.ChatLiveManager(session_factory=_test_factory)
    manager.POLL_INTERVAL = 0.02
    key = str(chat.id)
    await manager.acquire(key, agent)
    try:
        await asyncio.sleep(0.2)
        _append(outside, [_preview("leaked", "2026-12-04T08:02:00.000Z")])
        await asyncio.sleep(0.3)
    finally:
        await manager.release(key)
    assert published == [], "a preview file outside the agent's folder must never stream"


async def test_a_chat_without_a_file_is_looked_up_less_and_less_often(make_agent, flag_on, monkeypatch):  # noqa: F811
    agent, chat = await _further_chat(make_agent, "s-never")
    manager = chat_live.ChatLiveManager(session_factory=_test_factory)
    manager.POLL_INTERVAL = 0.005
    manager.RESOLVE_PENDING_SECONDS = 0.02
    manager.RESOLVE_PENDING_MAX = 0.16
    calls: list[float] = []
    real = manager._resolve

    async def _counting(*a, **kw):
        calls.append(asyncio.get_running_loop().time())
        return await real(*a, **kw)

    monkeypatch.setattr(manager, "_resolve", _counting)
    key = str(chat.id)
    await manager.acquire(key, agent)
    try:
        await asyncio.sleep(0.8)
    finally:
        await manager.release(key)
    gaps = [b - a for a, b in zip(calls, calls[1:])]
    # Without back-off: ~40 look-ups at 0.02 s; with it the gaps grow to 0.16 s.
    assert len(calls) <= 12, len(calls)
    assert gaps and max(gaps) >= 0.15, gaps
