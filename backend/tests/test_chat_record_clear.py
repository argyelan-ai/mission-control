"""Clearing an agent's main chat ("Verlauf leeren" / "Clear history").

An agent's own (default) chat cannot be deleted — the importer and the live
sink route every session nobody pinned into it. The operator can clear it
instead (decision 28.11.2026): the chat stays in the list, but empty. The
backend sets a clear point (``chats.cleared_at``); list, history and search
show only events after it, and the agent's own chat view (the native
transcript page, ``/agents/{id}/chat/history``) starts after it too. Undo
within the toast window sets the clear point back. The purge removes the
events before a clear point 30 days later, and a re-import never brings
them back (an event from before the clear point is not written again).
Nothing on the agent's side is touched: its transcript files stay, it is not
restarted, and a chat that is working right now is refused (409 ``busy``).

Fixture lines are the synthetic Claude Code JSONL of tests/test_chat_record.py.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent
from app.services import chat_record, chat_record_import
from app.utils import utcnow
from tests.conftest import test_engine
from tests.test_chat_record import (  # noqa: F401 — fixtures are used by name
    _append,
    _assistant_text,
    _claude_dir,
    _import_all,
    _session_one,
    _test_factory,
    _user,
    _write,
    flag_on,
    host_home,
)
from tests.test_chat_record_many_chats import _chat_texts, _default_chat

_BASE = "/api/v1/chat-record"
_ADMIN = type("U", (), {"id": None, "role": "admin"})()


def _later(minutes: int = 1) -> str:
    """A transcript timestamp after any clear point a test sets now."""
    return (utcnow() + timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


async def _main_chat_with_history(host_home, make_agent):
    agent = await make_agent(name="Alpha", slug="alpha", harness="claude")
    _write(_claude_dir(host_home, "alpha") / "older.jsonl", _session_one())
    await _import_all()
    default = await _default_chat(agent)
    assert "please rename the config loader" in await _chat_texts(default.id)
    return agent, default


async def _service_clear(chat_id):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.id == chat_id))).one()
        previous = await chat_record.clear_chat(s, chat)
        await s.commit()
        return chat, previous


async def _history_texts(chat_id) -> list[str]:
    async with AsyncSession(test_engine) as s:
        page = await chat_record.chat_history(s, chat_id)
    return [e["event"].get("text") for e in page["events"] if e["event"].get("kind") == "message"]


async def _all_events(chat_id) -> int:
    async with AsyncSession(test_engine) as s:
        return (await s.exec(select(func.count()).select_from(ChatEvent).where(ChatEvent.chat_id == chat_id))).one()


@pytest.fixture
def idle(monkeypatch):
    """Turn state "idle" for every chat (no transcript scan in API tests)."""
    from app.services import chat_turn_state

    async def _states(_session, chats):
        return {c.id: {"state": "idle", "at": None} for c in chats}

    monkeypatch.setattr(chat_turn_state, "turn_states", _states)


# ── service ─────────────────────────────────────────────────────────────────


async def test_clear_hides_the_history_and_undo_brings_it_back(host_home, flag_on, make_agent):
    agent, default = await _main_chat_with_history(host_home, make_agent)
    chat, previous = await _service_clear(default.id)
    assert previous is None and chat.cleared_at is not None

    # Still in the list (it is the agent's main chat) — but empty.
    async with AsyncSession(test_engine) as s:
        listed = await chat_record.list_chats(s, _ADMIN, agent_id=agent.id)
    assert [c["id"] for c in listed] == [str(default.id)]
    assert listed[0]["events"] == 0
    assert listed[0]["clearedAt"] is not None
    assert await _history_texts(default.id) == []
    async with AsyncSession(test_engine) as s:
        assert await chat_record.search(s, _ADMIN, "config") == []
    from app.services import chat_record_search

    async with AsyncSession(test_engine) as s:
        res = await chat_record_search.search(s, _ADMIN, "config loader", with_meta=True)
    assert res["hits"] == []
    # Soft: the events are still stored for the undo.
    assert await _all_events(default.id) > 0

    # What the agent writes after the clear shows.
    path = _claude_dir(host_home, "alpha") / "older.jsonl"
    _append(path, [_user("u7", _later(), "a fresh start")])
    await _import_all()
    assert await _history_texts(default.id) == ["a fresh start"]

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        await chat_record.unclear_chat(s, row, previous)
        await s.commit()
    texts = await _history_texts(default.id)
    assert texts[0] == "please rename the config loader" and texts[-1] == "a fresh start"


async def test_undo_of_a_second_clear_returns_to_the_first_clear_point(host_home, flag_on, make_agent):
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    first, _ = await _service_clear(default.id)
    _append(_claude_dir(host_home, "alpha") / "older.jsonl", [_user("u7", _later(), "between the clears")])
    await _import_all()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        row.cleared_at = utcnow() + timedelta(minutes=2)  # the second clear, after that line
        s.add(row)
        await s.commit()
    assert await _history_texts(default.id) == []
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        await chat_record.unclear_chat(s, row, first.cleared_at)
        await s.commit()
    assert await _history_texts(default.id) == ["between the clears"]


async def test_unclear_refuses_a_chat_that_is_not_cleared_and_a_later_previous_point(host_home, flag_on, make_agent):
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        with pytest.raises(chat_record.ChatRecordConflict) as exc:
            await chat_record.unclear_chat(s, row, None)
        assert exc.value.reason == "not_cleared"
    chat, _ = await _service_clear(default.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        with pytest.raises(chat_record.ChatRecordInvalid):
            await chat_record.unclear_chat(s, row, chat.cleared_at + timedelta(seconds=1))


async def test_purge_removes_the_events_before_the_clear_point_after_30_days(host_home, flag_on, make_agent):
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    await _service_clear(default.id)
    _append(_claude_dir(host_home, "alpha") / "older.jsonl", [_user("u7", _later(), "kept after the purge")])
    await _import_all()
    stored = await _all_events(default.id)

    async with AsyncSession(test_engine) as s:
        assert await chat_record.purge_cleared(s, now=utcnow() + timedelta(days=29)) == 0
    assert await _all_events(default.id) == stored
    async with AsyncSession(test_engine) as s:
        purged = await chat_record.purge_cleared(s, now=utcnow() + timedelta(days=31))
    assert purged == stored - 1
    assert await _chat_texts(default.id) == ["kept after the purge"]
    # The chat itself stays (it is the agent's main chat).
    async with AsyncSession(test_engine) as s:
        assert (await s.exec(select(Chat).where(Chat.id == default.id))).one().purged_at is None
    # Undo is gone once the purge window has passed.
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        row.cleared_at = utcnow() - timedelta(days=31)
        with pytest.raises(chat_record.ChatRecordGone):
            await chat_record.unclear_chat(s, row, None)


async def test_undo_keeps_an_event_imported_inside_the_undo_window(host_home, flag_on, make_agent):
    """Critic F2: a line written just before the clear but imported after it
    (the sweep runs during the 8 s undo toast) is stored, hidden — and the
    undo shows it. Before, it was dropped for good (and the file offset
    moved past it), so the undo lost data."""
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    just_before = (utcnow() - timedelta(seconds=2)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    _chat, previous = await _service_clear(default.id)
    _append(_claude_dir(host_home, "alpha") / "older.jsonl", [_user("u8", just_before, "written just before")])
    await _import_all()
    assert "written just before" not in await _history_texts(default.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = (await s.exec(select(Chat).where(Chat.id == default.id))).one()
        await chat_record.unclear_chat(s, row, previous)
        await s.commit()
    assert (await _history_texts(default.id))[-1] == "written just before"


async def test_reimport_after_the_purge_does_not_bring_old_events_back(host_home, flag_on, make_agent, monkeypatch):
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    await _service_clear(default.id)
    # 31 days pass: the undo window is over and the purge runs.
    future = utcnow() + timedelta(days=31)
    monkeypatch.setattr(chat_record, "utcnow", lambda: future)
    async with AsyncSession(test_engine) as s:
        await chat_record.purge_cleared(s)
    assert await _all_events(default.id) == 0

    # The agent's transcript file is untouched and keeps growing: the
    # importer reads it from the start again (the dedupe keys are gone).
    path = _claude_dir(host_home, "alpha") / "older.jsonl"
    assert path.exists()
    _append(path, [_assistant_text("a9", _later(), "new answer")])
    await _import_all()
    assert await _chat_texts(default.id) == ["new answer"]
    # A forced full re-import neither.
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        from app.models.agent import Agent

        agent = (await s.exec(select(Agent).where(Agent.slug == "alpha"))).one()
        from app.services.transcript_adapters import adapter_for

        await chat_record_import.import_session_file(s, agent, adapter_for(agent), path, force=True)
        await s.commit()
    assert await _chat_texts(default.id) == ["new answer"]


async def test_live_recorder_does_not_write_an_event_from_before_the_clear_point(
    host_home, flag_on, make_agent, monkeypatch
):
    from app.services.transcript_adapters import adapter_for

    agent, default = await _main_chat_with_history(host_home, make_agent)
    await _service_clear(default.id)
    future = utcnow() + timedelta(days=31)
    monkeypatch.setattr(chat_record, "utcnow", lambda: future)
    async with AsyncSession(test_engine) as s:
        await chat_record.purge_cleared(s)
    path = _claude_dir(host_home, "alpha") / "older.jsonl"
    rec = chat_record.LiveRecorder(agent, adapter_for(agent), None, session_factory=_test_factory)
    rec.record(path, {"kind": "message", "uuid": "u1", "ts": "2026-11-01T10:00:00.000Z",
                      "role": "user", "text": "please rename the config loader"})
    rec.record(path, {"kind": "message", "uuid": "x2", "ts": _later(), "role": "user", "text": "live after"})
    await rec.wait_idle()
    rec.close()
    assert await _chat_texts(default.id) == ["live after"]


async def test_sweep_runs_the_clear_purge(host_home, flag_on, make_agent, monkeypatch):
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    await _service_clear(default.id)
    from app import database

    monkeypatch.setattr(database, "async_session_maker", _test_factory)
    await chat_record_import.ChatRecordSync().sweep_once()
    assert await _all_events(default.id) > 0  # inside the window
    future = utcnow() + timedelta(days=31)
    monkeypatch.setattr(chat_record, "utcnow", lambda: future)
    await chat_record_import.ChatRecordSync().sweep_once()
    assert await _all_events(default.id) == 0


# ── the agent's own chat view (native transcript page) ─────────────────────


def _page(*events, todos=None):
    return {"events": list(events), "hasMore": True, "session": {"sessionId": "sess1"}, "todos": todos}


def test_cleared_page_drops_everything_up_to_the_clear_point():
    cut = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    page = _page(
        {"kind": "message", "uuid": "a", "ts": "2026-11-28T11:00:00Z", "text": "old"},
        {"kind": "tool_output", "uuid": None, "ts": None, "text": "old output"},
        {"kind": "message", "uuid": "b", "ts": "2026-11-28T11:59:59Z", "text": "old too"},
        {"kind": "message", "uuid": "c", "ts": "2026-11-28T12:00:01Z", "text": "new"},
        todos={"kind": "todo", "ts": "2026-11-28T11:30:00Z", "items": []},
    )
    out = chat_record.cleared_history_page(page, cut)
    assert [e["text"] for e in out["events"]] == ["new"]
    # Nothing older to page back to; the todo list from before is gone too.
    assert out["hasMore"] is False
    assert out["todos"] is None
    # A new session id, so an open view drops what it holds and re-seeds.
    assert out["session"]["sessionId"] != "sess1" and out["session"]["sessionId"].startswith("sess1")


def test_cleared_page_filters_each_event_so_an_out_of_order_line_hides_nothing():
    """Critic F1: transcripts step back in time (measured up to ~125 s). One
    line with a pre-clear time after post-clear messages must not take
    those messages with it — each event is judged on its own."""
    cut = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    page = _page(
        {"kind": "message", "uuid": "a", "ts": "2026-11-28T11:00:00Z", "text": "old"},
        {"kind": "tool_output", "uuid": None, "ts": None, "text": "old output"},
        {"kind": "message", "uuid": "c", "ts": "2026-11-28T12:00:30Z", "text": "new"},
        {"kind": "tool_output", "uuid": None, "ts": None, "text": "new output"},
        {"kind": "message", "uuid": "d", "ts": "2026-11-28T11:59:00Z", "text": "late old line"},
        {"kind": "message", "uuid": "e", "ts": "2026-11-28T12:01:00Z", "text": "newer"},
    )
    out = chat_record.cleared_history_page(page, cut)
    assert [e["text"] for e in out["events"]] == ["new", "new output", "newer"]
    assert out["hasMore"] is False


def test_cleared_page_without_a_clear_point_is_unchanged():
    page = _page({"kind": "message", "uuid": "a", "ts": "2026-11-28T11:00:00Z", "text": "old"})
    assert chat_record.cleared_history_page(page, None) == page


def test_cleared_page_keeps_a_page_that_is_all_after_the_clear_point():
    cut = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
    page = _page({"kind": "message", "uuid": "c", "ts": "2026-11-28T12:00:01Z", "text": "new"})
    out = chat_record.cleared_history_page(page, cut)
    assert [e["text"] for e in out["events"]] == ["new"]
    assert out["hasMore"] is True


async def test_agent_chat_history_of_a_cleared_main_chat_is_empty(
    host_home, flag_on, make_agent, auth_client, monkeypatch
):
    agent, default = await _main_chat_with_history(host_home, make_agent)
    from app.routers import agent_chat

    async def _none(*_a, **_k):
        return {}

    for name in ("effort_capabilities", "slash_command_capabilities", "model_options_capabilities", "mode_capabilities"):
        monkeypatch.setattr(agent_chat, name, _none)

    async def _aliveness(*_a, **_k):
        return "idle"

    async def _todos(_s, _a, _ad, todos):
        return todos

    monkeypatch.setattr(agent_chat, "resolve_aliveness", _aliveness)
    monkeypatch.setattr(agent_chat.chat_todo_sync, "chat_todos", _todos)

    before = (await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")).json()
    assert any(e.get("text") == "please rename the config loader" for e in before["events"])
    await _service_clear(default.id)
    after = (await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")).json()
    assert after["events"] == []
    assert after["hasMore"] is False
    assert after["session"]["sessionId"] != before["session"]["sessionId"]
    # The agent's own transcript file is untouched.
    assert (_claude_dir(host_home, "alpha") / "older.jsonl").read_text().count("\n") == 4


# ── API ─────────────────────────────────────────────────────────────────────


async def test_api_clear_and_unclear(host_home, flag_on, make_agent, auth_client, idle):
    agent, default = await _main_chat_with_history(host_home, make_agent)
    cid = str(default.id)
    r = await auth_client.post(f"{_BASE}/chats/{cid}/clear")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["clearedAt"] is not None and body["previousClearedAt"] is None
    assert (await auth_client.get(f"{_BASE}/chats/{cid}/history")).json()["events"] == []
    listed = (await auth_client.get(f"{_BASE}/chats", params={"agentId": str(agent.id)})).json()["chats"]
    assert [c["id"] for c in listed] == [cid]

    r = await auth_client.post(f"{_BASE}/chats/{cid}/unclear", json={"previousClearedAt": None})
    assert r.status_code == 200, r.text
    assert r.json()["clearedAt"] is None
    assert (await auth_client.get(f"{_BASE}/chats/{cid}/history")).json()["events"]
    r = await auth_client.post(f"{_BASE}/chats/{cid}/unclear", json={})
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "not_cleared"}


async def test_unclear_of_a_superseded_clear_changes_nothing(host_home, flag_on, make_agent, auth_client, idle):
    """Critic F3: two devices clear one after the other; the first one's
    undo must not undo the second clear too. The undo names the clear point
    it belongs to (``clearedAt``) and is refused (409 ``superseded``) once a
    later clear has replaced it."""
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    cid = str(default.id)
    first = (await auth_client.post(f"{_BASE}/chats/{cid}/clear")).json()
    second = (await auth_client.post(f"{_BASE}/chats/{cid}/clear")).json()
    assert second["previousClearedAt"] == first["clearedAt"]
    r = await auth_client.post(
        f"{_BASE}/chats/{cid}/unclear",
        json={"previousClearedAt": first["previousClearedAt"], "clearedAt": first["clearedAt"]},
    )
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "superseded"}
    async with AsyncSession(test_engine) as s:
        assert (await s.exec(select(Chat).where(Chat.id == default.id))).one().cleared_at is not None
    # The second clear's own undo still works.
    r = await auth_client.post(
        f"{_BASE}/chats/{cid}/unclear",
        json={"previousClearedAt": second["previousClearedAt"], "clearedAt": second["clearedAt"]},
    )
    assert r.status_code == 200, r.text
    assert r.json()["clearedAt"] is not None
    assert r.json()["clearedAt"][:19] == first["clearedAt"][:19]


async def test_api_refuses_to_clear_a_working_chat(host_home, flag_on, make_agent, auth_client, monkeypatch):
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    from app.services import chat_turn_state

    async def _busy(_session, chats):
        return {c.id: {"state": "busy", "at": None} for c in chats}

    monkeypatch.setattr(chat_turn_state, "turn_states", _busy)
    r = await auth_client.post(f"{_BASE}/chats/{default.id}/clear")
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "busy"}
    async with AsyncSession(test_engine) as s:
        assert (await s.exec(select(Chat).where(Chat.id == default.id))).one().cleared_at is None


async def test_api_clear_does_not_touch_the_agent(host_home, flag_on, make_agent, auth_client, idle, monkeypatch):
    """No restart, no window closed, no queue cleared: only the record."""
    _agent, default = await _main_chat_with_history(host_home, make_agent)
    from app.routers import chat_record as router_mod

    called = []

    async def _stop(*_a, **_k):
        called.append("stop")

    monkeypatch.setattr(router_mod, "_stop_chat_process", _stop)
    path = _claude_dir(host_home, "alpha") / "older.jsonl"
    before = path.read_bytes()
    assert (await auth_client.post(f"{_BASE}/chats/{default.id}/clear")).status_code == 200
    assert called == []
    assert path.read_bytes() == before


async def test_api_clear_needs_admin_and_the_flag(host_home, make_agent, client, monkeypatch):
    import uuid

    from app.auth import create_access_token
    from app.config import settings
    from app.models.user import User

    cid = uuid.uuid4()
    r = await client.post(f"{_BASE}/chats/{cid}/clear")
    assert r.status_code in (401, 403)
    uid = uuid.uuid4()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(User(id=uid, email="op@mc.local", name="Op", role="operator", is_active=True))
        await s.commit()
    client.headers["Authorization"] = f"Bearer {create_access_token(str(uid), 'operator')}"
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    assert (await client.post(f"{_BASE}/chats/{cid}/clear")).status_code == 403
    assert (await client.post(f"{_BASE}/chats/{cid}/unclear")).status_code == 403


async def test_api_clear_is_404_while_flag_is_off(auth_client):
    r = await auth_client.post(f"{_BASE}/chats/00000000-0000-0000-0000-000000000000/clear")
    assert r.status_code == 404 and r.json()["detail"] == {"reason": "chat_record_disabled"}


async def test_api_cannot_clear_a_deleted_chat(host_home, flag_on, make_agent, auth_client, idle):
    from tests.test_chat_record_delete import _second_chat_with_history, _service_delete

    _agent, second = await _second_chat_with_history(host_home, make_agent)
    await _service_delete(second.id)
    assert (await auth_client.post(f"{_BASE}/chats/{second.id}/clear")).status_code == 404
