"""Deleting a chat from the chat list (soft delete, undo, purge).

The operator deletes a further chat from the list; the row goes at once and
an undo toast offers it back for a few seconds. The backend keeps the chat
soft-deleted (``deleted_at``) — hidden from the list, search and history —
until a purge removes its record after 30 days (or at once on a second,
explicit ``?purge=true``). The importer and the live sink must never bring
a deleted chat back: its native session stays routed to the deleted chat
(also after the purge, which keeps a tombstone row) and is skipped. The
agent's own default chat cannot be deleted.

Fixture lines are the synthetic Claude Code JSONL of tests/test_chat_record.py.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_record, chat_record_import
from app.utils import utcnow
from tests.conftest import test_engine
from tests.test_chat_record import (  # noqa: F401 — fixtures are used by name
    _claude_dir,
    _import_all,
    _session_one,
    _session_two,
    _test_factory,
    _write,
    flag_on,
    host_home,
)
from tests.test_chat_record_many_chats import _chat_texts, _default_chat, _new_chat

_BASE = "/api/v1/chat-record"


async def _chat(chat_id) -> Chat | None:
    async with AsyncSession(test_engine) as s:
        return (await s.exec(select(Chat).where(Chat.id == chat_id))).first()


async def _event_count(chat_id=None) -> int:
    async with AsyncSession(test_engine) as s:
        q = select(func.count()).select_from(ChatEvent)
        if chat_id is not None:
            q = q.where(ChatEvent.chat_id == chat_id)
        return (await s.exec(q)).one()


async def _second_chat_with_history(host_home, make_agent):
    """An agent with its default chat (session one) and a further chat
    (session two, pinned), both imported."""
    agent = await make_agent(name="Alpha", slug="alpha", harness="claude")
    second = await _new_chat(agent, title="Refactor")
    folder = _claude_dir(host_home, "alpha")
    _write(folder / "older.jsonl", _session_one())
    _write(folder / f"{second.native_session_id}.jsonl", _session_two())
    await _import_all()
    assert await _chat_texts(second.id) == ["what about the tests", "The tests are green."]
    return agent, second


async def _service_delete(chat_id):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.id == chat_id))).one()
        await chat_record.delete_chat(s, chat)
        await s.commit()
        return chat


# ── service ─────────────────────────────────────────────────────────────────


async def test_delete_hides_the_chat_and_restore_brings_it_back(host_home, flag_on, make_agent):
    agent, second = await _second_chat_with_history(host_home, make_agent)
    await _service_delete(second.id)

    row = await _chat(second.id)
    assert row.deleted_at is not None
    # Deleting also archives (same instant): every guard that already keeps
    # an archived chat quiet (follower, Claude runner, ACP chats) holds.
    assert row.archived_at == row.deleted_at
    user = type("U", (), {"id": None, "role": "admin"})()
    async with AsyncSession(test_engine) as s:
        listed = await chat_record.list_chats(s, user, agent_id=agent.id)
        assert [c["id"] for c in listed] == [str((await _default_chat(agent)).id)]
        assert await chat_record.get_chat(s, user, second.id) is None
        assert await chat_record.get_chat(s, user, second.id, include_deleted=True) is not None
    # Soft: the record is still there for the undo.
    assert await _event_count(second.id) == 2

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await chat_record.get_chat(s, user, second.id, include_deleted=True)
        await chat_record.restore_chat(s, chat)
        await s.commit()
    row = await _chat(second.id)
    assert row.deleted_at is None and row.archived_at is None
    async with AsyncSession(test_engine) as s:
        listed = await chat_record.list_chats(s, user, agent_id=agent.id)
    assert str(second.id) in [c["id"] for c in listed]


async def test_restore_keeps_a_chat_archived_that_was_archived_before(host_home, flag_on, make_agent):
    _agent, second = await _second_chat_with_history(host_home, make_agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.id == second.id))).one()
        await chat_record.update_chat(s, chat, archived=True)
        await s.commit()
    archived_at = (await _chat(second.id)).archived_at
    await _service_delete(second.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.id == second.id))).one()
        await chat_record.restore_chat(s, chat)
        await s.commit()
    row = await _chat(second.id)
    assert row.deleted_at is None and row.archived_at == archived_at


async def test_default_chat_cannot_be_deleted(host_home, flag_on, make_agent):
    agent, _second = await _second_chat_with_history(host_home, make_agent)
    default = await _default_chat(agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        try:
            await chat_record.delete_chat(s, chat)
        except chat_record.ChatRecordConflict as exc:
            assert exc.reason == "default_chat"
        else:  # pragma: no cover - the assertion is the point
            raise AssertionError("default chat was deleted")
    assert (await _chat(default.id)).deleted_at is None


async def test_import_skips_a_deleted_chat_and_never_resurrects_it(host_home, flag_on, make_agent):
    agent, second = await _second_chat_with_history(host_home, make_agent)
    await _service_delete(second.id)
    default = await _default_chat(agent)
    before_default = await _chat_texts(default.id)

    # The harness keeps writing the native session (the file on disk is the
    # agent's, MC never deletes it).
    path = _claude_dir(host_home, "alpha") / f"{second.native_session_id}.jsonl"
    from tests.test_chat_record import _append, _user

    _append(path, [_user("u9", "2026-11-03T09:00:00.000Z", "after the delete")])
    stats = await _import_all()

    assert stats.files_skipped_deleted == 1
    # Not into the deleted chat …
    assert await _chat_texts(second.id) == ["what about the tests", "The tests are green."]
    # … and not into the default chat either (that would be a resurrection).
    assert await _chat_texts(default.id) == before_default
    assert path.exists()
    # No new chat appeared.
    async with AsyncSession(test_engine) as s:
        assert (await s.exec(select(func.count()).select_from(Chat))).one() == 2


async def test_live_recorder_writes_nothing_into_a_deleted_chat(host_home, flag_on, make_agent):
    from app.services.transcript_adapters import adapter_for

    agent, second = await _second_chat_with_history(host_home, make_agent)
    await _service_delete(second.id)
    path = _claude_dir(host_home, "alpha") / f"{second.native_session_id}.jsonl"
    rec = chat_record.LiveRecorder(agent, adapter_for(agent), None, session_factory=_test_factory)
    rec.record(path, {"kind": "message", "uuid": "x1", "ts": "2026-11-03T08:00:00.000Z",
                      "role": "user", "text": "live after the delete"})
    await rec.wait_idle()
    rec.close()
    assert rec.errors == 0
    assert "live after the delete" not in await _chat_texts(second.id)
    assert "live after the delete" not in await _chat_texts((await _default_chat(agent)).id)


async def test_running_live_recorder_stops_writing_once_the_chat_is_deleted(host_home, flag_on, make_agent):
    """The tailer already holds the chat's session row (its first event was
    written) when the operator deletes the chat: the next event is dropped,
    not written into the hidden chat and not into the default chat."""
    from app.services.transcript_adapters import adapter_for

    agent, second = await _second_chat_with_history(host_home, make_agent)
    path = _claude_dir(host_home, "alpha") / f"{second.native_session_id}.jsonl"
    rec = chat_record.LiveRecorder(agent, adapter_for(agent), None, session_factory=_test_factory)
    rec.record(path, {"kind": "message", "uuid": "x1", "ts": "2026-11-03T08:00:00.000Z",
                      "role": "user", "text": "live before the delete"})
    await rec.wait_idle()
    assert "live before the delete" in await _chat_texts(second.id)
    await _service_delete(second.id)
    rec.record(path, {"kind": "message", "uuid": "x2", "ts": "2026-11-03T08:01:00.000Z",
                      "role": "user", "text": "live after the delete"})
    await rec.wait_idle()
    rec.close()
    assert rec.errors == 0
    assert "live after the delete" not in await _chat_texts(second.id)
    assert "live after the delete" not in await _chat_texts((await _default_chat(agent)).id)


async def test_purge_removes_the_record_after_30_days_and_keeps_a_tombstone(host_home, flag_on, make_agent):
    agent, second = await _second_chat_with_history(host_home, make_agent)
    await _service_delete(second.id)
    default = await _default_chat(agent)
    default_events = await _event_count(default.id)

    async with AsyncSession(test_engine) as s:
        # Inside the window nothing goes.
        assert await chat_record.purge_expired(s, now=utcnow() + timedelta(days=29)) == 0
    assert await _event_count(second.id) == 2
    async with AsyncSession(test_engine) as s:
        assert await chat_record.purge_expired(s, now=utcnow() + timedelta(days=31)) == 1

    assert await _event_count(second.id) == 0
    assert await _event_count(default.id) == default_events
    row = await _chat(second.id)
    # A tombstone: no title, no history — only what keeps its native session
    # routed away from the default chat.
    assert row is not None and row.purged_at is not None and row.title == ""
    async with AsyncSession(test_engine) as s:
        sessions = (await s.exec(select(ChatSession).where(ChatSession.chat_id == second.id))).all()
    assert sessions and all(r.transcript_path is None for r in sessions)

    # The sweep after the purge still does not resurrect it.
    stats = await _import_all()
    assert await _event_count(second.id) == 0
    assert await _event_count(default.id) == default_events
    assert stats.files_skipped_deleted == 1
    # A second purge run has nothing left to do.
    async with AsyncSession(test_engine) as s:
        assert await chat_record.purge_expired(s, now=utcnow() + timedelta(days=60)) == 0


async def test_purge_drops_a_chat_that_never_had_a_session(host_home, flag_on, make_agent):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp")
    chat = await _new_chat(agent, title="Never started")
    await _service_delete(chat.id)
    async with AsyncSession(test_engine) as s:
        assert await chat_record.purge_expired(s, now=utcnow() + timedelta(days=31)) == 1
    assert await _chat(chat.id) is None


async def test_sweep_runs_the_purge(host_home, flag_on, make_agent, monkeypatch):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp")
    chat = await _new_chat(agent, title="Old")
    await _service_delete(chat.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == chat.id))).one()
        row.deleted_at = utcnow() - timedelta(days=40)
        s.add(row)
        await s.commit()
    from app import database

    monkeypatch.setattr(database, "async_session_maker", _test_factory)
    await chat_record_import.ChatRecordSync().sweep_once()
    assert await _chat(chat.id) is None


# ── API ─────────────────────────────────────────────────────────────────────


async def test_api_delete_restore_and_explicit_purge(host_home, flag_on, make_agent, auth_client):
    agent, second = await _second_chat_with_history(host_home, make_agent)
    cid = str(second.id)

    r = await auth_client.delete(f"{_BASE}/chats/{cid}")
    assert r.status_code == 200, r.text
    assert r.json()["deleted"] is True
    listed = (await auth_client.get(f"{_BASE}/chats", params={"agentId": str(agent.id)})).json()["chats"]
    assert cid not in [c["id"] for c in listed]
    assert (await auth_client.get(f"{_BASE}/chats/{cid}/history")).status_code == 404
    hits = (await auth_client.get(f"{_BASE}/search", params={"q": "tests"})).json()["hits"]
    assert cid not in [h["chatId"] for h in hits]
    # Rename / archive of a deleted chat: it is gone for the product.
    assert (await auth_client.patch(f"{_BASE}/chats/{cid}", json={"title": "x"})).status_code == 404

    r = await auth_client.post(f"{_BASE}/chats/{cid}/restore")
    assert r.status_code == 200 and r.json()["deleted"] is False
    hits = (await auth_client.get(f"{_BASE}/search", params={"q": "tests"})).json()["hits"]
    assert cid in [h["chatId"] for h in hits]
    # Restore of a chat that is not deleted.
    r = await auth_client.post(f"{_BASE}/chats/{cid}/restore")
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "not_deleted"}

    # Purge needs the soft delete first (a second, explicit call).
    r = await auth_client.delete(f"{_BASE}/chats/{cid}", params={"purge": "true"})
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "not_deleted"}
    assert (await auth_client.delete(f"{_BASE}/chats/{cid}")).status_code == 200
    r = await auth_client.delete(f"{_BASE}/chats/{cid}", params={"purge": "true"})
    assert r.status_code == 200 and r.json() == {"id": cid, "purged": True}
    assert await _event_count(second.id) == 0
    # Gone for good: no undo after a purge.
    r = await auth_client.post(f"{_BASE}/chats/{cid}/restore")
    assert r.status_code == 410 and r.json()["detail"] == {"reason": "purged"}


async def test_api_refuses_to_delete_the_default_chat(host_home, flag_on, make_agent, auth_client):
    agent, _second = await _second_chat_with_history(host_home, make_agent)
    default = await _default_chat(agent)
    r = await auth_client.delete(f"{_BASE}/chats/{default.id}")
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "default_chat"}
    assert (await _chat(default.id)).deleted_at is None


async def test_api_delete_needs_admin_and_the_flag(host_home, make_agent, client, monkeypatch):
    from app.auth import create_access_token
    from app.config import settings
    from app.models.user import User

    cid = uuid.uuid4()
    r = await client.delete(f"{_BASE}/chats/{cid}")
    assert r.status_code in (401, 403)
    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email="op@mc.local", name="Op", role="operator", is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), 'operator')}"
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    assert (await client.delete(f"{_BASE}/chats/{cid}")).status_code == 403
    assert (await client.post(f"{_BASE}/chats/{cid}/restore")).status_code == 403


async def test_api_delete_is_404_while_flag_is_off(auth_client):
    cid = uuid.uuid4()
    for method, url in (("delete", f"{_BASE}/chats/{cid}"), ("post", f"{_BASE}/chats/{cid}/restore")):
        r = await getattr(auth_client, method)(url)
        assert r.status_code == 404
        assert r.json()["detail"] == {"reason": "chat_record_disabled"}


async def test_agent_token_cannot_reach_a_deleted_chat(host_home, flag_on, make_agent, client):
    """The harness twins (agent token) treat a deleted chat as missing."""
    agent, second = await _second_chat_with_history(host_home, make_agent)
    await _service_delete(second.id)
    from app.routers import chat_record as router_mod

    async with AsyncSession(test_engine) as s:
        try:
            await router_mod._own_chat(s, agent, second.id)
        except Exception as exc:  # HTTPException
            assert getattr(exc, "status_code", None) == 404
        else:  # pragma: no cover
            raise AssertionError("deleted chat reachable with an agent token")
