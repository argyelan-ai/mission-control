"""ADR-121, P6: a chat with a place of its own outlives the agent it was
begun on. The operator deletes that agent; ``chats.legacy_agent_id`` is ON
DELETE SET NULL. The chat stays, and everything works in full on a chat
whose link is NULL: list, live line, entries, state, stream, history,
search, title, send, stop and delete."""
from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import patch

import pytest
from sqlmodel import select

from app.config import settings
from app.models.agent import Agent
from app.models.chat_record import Chat
from app.models.reference_file import ReferenceFile
from app.services import chat_journals, sealed_chat_mirror
from app.services.chat_place import program_of
from app.utils import utcnow
from tests.test_chat_core_read import Open, _user, wired  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import _row, make_rig

CHATS = "/api/v1/chat-record/chats"


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):
    return await make_rig(tmp_path, monkeypatch, make_agent, client)


async def _the_agent_is_deleted(rig) -> None:
    """As the operator does it: archive, then the delete route."""
    async with _db() as s:
        agent = await s.get(Agent, rig.agent.id)
        agent.archived_at = utcnow()
        s.add(agent)
        await s.commit()
    with patch("app.services.docker_agent_sync.remove_docker_agent_container", return_value={"ok": "true"}):
        r = await rig.client.delete(f"/api/v1/agents/{rig.agent.id}", headers=rig.auth)
    assert r.status_code == 204, r.text
    async with _db() as s:
        assert await s.get(Agent, rig.agent.id) is None
        chat = await s.get(Chat, rig.chat.id)
        if chat.legacy_agent_id is not None:  # SQLite keeps no ON DELETE rule: as Postgres does it
            chat.legacy_agent_id = None
            s.add(chat)
            await s.commit()


async def _chat(rig) -> Chat:
    async with _db() as s:
        return await s.get(Chat, rig.chat.id)


async def test_deleting_the_agent_leaves_its_place_chats(rig):
    await _the_agent_is_deleted(rig)
    chat = await _chat(rig)
    assert chat.deleted_at is None and chat.archived_at is None and chat.legacy_agent_id is None


async def test_the_agents_own_chats_still_go_with_it(rig):
    async with _db() as s:
        own = Chat(title="own", harness="omp", legacy_agent_id=rig.agent.id, next_seq=1, pinned=False,
                   agent_default=False)
        s.add(own)
        await s.commit()
    await _the_agent_is_deleted(rig)
    async with _db() as s:
        assert (await s.get(Chat, own.id)).deleted_at is not None


async def test_a_place_chat_without_its_agent_works_in_full(rig, monkeypatch):
    await _the_agent_is_deleted(rig)
    refreshed = []
    monkeypatch.setattr(sealed_chat_mirror, "refresh", lambda agent: refreshed.append(agent))
    get = lambda path, **kw: rig.client.get(f"{CHATS}{path}", headers=rig.auth, **kw)  # noqa: E731
    listed = (await get("")).json()
    assert str(rig.chat.id) in [c["id"] for c in listed["chats"]], listed
    assert (await get("/live")).status_code == 200
    mid = str(uuid.uuid4())
    sent = await rig.send("still here", mid)
    assert sent.status_code == 200, sent.text
    assert rig.daemon.prompts() == [mid] and (await _row(rig.chat.id, mid)).state == "queued"
    entries = await get(f"/{rig.chat.id}/entries")
    assert entries.status_code == 200, entries.text
    assert entries.json()["state"]["canSend"] is True, entries.json()["state"]
    history = await get(f"/{rig.chat.id}/history")
    assert history.status_code == 200, history.text
    assert refreshed == [], "a place chat's history copies no agent's mirror"
    found = await rig.client.get("/api/v1/chat-record/search", params={"q": "still"}, headers=rig.auth)
    assert found.status_code == 200, found.text
    rig.daemon.busy = True
    stop = await rig.client.post(f"{rig.url}/cancel", json={}, headers=rig.auth)
    assert stop.status_code == 202, stop.text
    rig.daemon.busy = False
    renamed = await rig.client.patch(f"{CHATS}/{rig.chat.id}", json={"title": "kept"}, headers=rig.auth)
    assert renamed.status_code == 200, renamed.text
    gone = await rig.client.delete(f"{CHATS}/{rig.chat.id}", headers=rig.auth)
    assert gone.status_code in (200, 204), gone.text
    assert (await _chat(rig)).deleted_at is not None


async def test_the_stream_of_a_place_chat_without_its_agent_opens(rig, wired):  # noqa: F811
    await _the_agent_is_deleted(rig)
    user, _ = await _user("admin")
    async with Open(user, await _chat(rig), 0) as s:
        frame = await s.next()
        assert frame["event"] == "state" and frame["data"]["canSend"] is True, frame


async def test_its_history_copies_no_agents_mirror_also_with_the_link(rig, monkeypatch):
    refreshed = []

    async def refresh(agent):
        refreshed.append(agent)

    monkeypatch.setattr(sealed_chat_mirror, "refresh", refresh)
    r = await rig.client.get(f"{CHATS}/{rig.chat.id}/history", headers=rig.auth)
    assert r.status_code == 200, r.text
    assert refreshed == []


async def test_a_model_switch_works_with_and_without_its_agent(rig):
    """ADR-121 P6 step 4: the chat's row and its place, no agent needed."""
    for turn, model in enumerate(("other-model", "third-model")):
        if turn:
            await _the_agent_is_deleted(rig)
        r = await rig.client.post(f"{CHATS}/{rig.chat.id}/switch", json={"harness": "omp", "runtimeId": str(rig.chat.runtime_id), "model": model}, headers=rig.auth)
        assert r.status_code == 200, r.text
        assert (await _chat(rig)).model == model


async def test_hand_over_to_the_core_says_it_is_there_without_its_agent(rig, monkeypatch):
    from app.services.chat_core import handover

    monkeypatch.setattr(settings, "chat_core_mode", "on")
    await _the_agent_is_deleted(rig)
    assert await handover.hand_over(rig.chat.id) is None  # the core's from its first line, not "no_agent"


async def test_its_open_file_is_its_places_without_its_agent(rig, tmp_path):
    await _the_agent_is_deleted(rig)
    found = await chat_journals.open_file_of(rig.chat.id, "s1")
    assert found is None or str(tmp_path / "places") in str(found.path)
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        program = await program_of(s, chat)
    assert program is not None and program.place_id == rig.place


async def test_a_name_mc_gave_is_no_name_by_hand_also_without_its_agent():
    from app.services.chat_core.title import _by_hand

    placed = Chat(title="Chat", harness="omp", place_id=uuid.uuid4(), legacy_agent_id=None, agent_default=False)
    assert _by_hand(placed, None, None) is None
    placed.title = "Plans for Tuesday"
    assert _by_hand(placed, None, None) == "Plans for Tuesday"
    agents = Chat(title="Chat", harness="omp", legacy_agent_id=None, agent_default=False)
    assert _by_hand(agents, None, None) == "Chat", "a chat of no agent and no place: as before"


async def test_without_its_agent_its_files_work_and_nobody_elses_can_be_named(rig):
    """Its files are its place's (0247): uploads work without the agent. A
    file of nobody (a board's, say) is never one of them: ``== NULL``
    would be every such file."""
    from app.services.reference_ingest import references_root

    await _the_agent_is_deleted(rig)
    root = Path(references_root())
    root.mkdir(parents=True, exist_ok=True)
    (root / "b.txt").write_bytes(b"its")  # a file that is there: only the owner can stop it
    async with _db() as s:
        stray = ReferenceFile(agent_id=None, original_name="board.txt", rel_path="b.txt", mime="text/plain",
                              size=3, uploaded_by="user")
        s.add(stray)
        await s.commit()
    mid = str(uuid.uuid4())
    r = await rig.send("take it", mid, files=[str(stray.id)])
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "attachment_unknown", r.text
    assert await _row(rig.chat.id, mid) is None and rig.daemon.prompts() == []
    up = await rig.client.post(f"{rig.url}/attachments", files={"file": ("a.txt", b"abc", "text/plain")},
                               headers=rig.auth)
    assert up.status_code == 201, up.text
    sent = await rig.send("see the file", files=[up.json()["id"]])
    assert sent.status_code == 200, sent.text
    assert "a.txt" in next(p["text"] for op, p in rig.daemon.ops if op == "prompt")


async def test_deleting_a_place_chat_types_nothing_into_its_agent(rig, monkeypatch):
    from app.routers import chat_record as chat_record_router

    stopped = []

    async def stop(agent, chat):
        stopped.append(chat.id)

    monkeypatch.setattr(chat_record_router, "_chat_stoppers", lambda: {"omp": (lambda agent: True, stop)})
    gone = await rig.client.delete(f"{CHATS}/{rig.chat.id}", headers=rig.auth)
    assert gone.status_code in (200, 204), gone.text
    assert stopped == [], "its agent's chat daemon has nothing of it"


async def test_todays_writers_never_hand_a_place_chats_session_to_the_core(rig, monkeypatch):
    looked = []
    monkeypatch.setattr(chat_journals, "_journals_of", lambda agent: looked.append(agent) or [])
    async with _db() as s:
        await chat_journals.leave_to_core(s, await s.get(Chat, rig.chat.id), "s1")
    assert looked == [], "its agent's journals are not its own"


async def test_a_place_program_that_is_no_daemon_is_never_typed_into(rig):
    from app.services import agent_chat_input
    from app.services.chat_place import program_for

    chat = await _chat(rig)
    chat.harness = "claude"
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.send_text(program_for(chat), "hi", stored=True)


async def test_no_chat_of_a_deleted_agent_is_left_with_its_link(rig):
    await _the_agent_is_deleted(rig)
    async with _db() as s:
        assert (await s.exec(select(Chat).where(Chat.legacy_agent_id == rig.agent.id))).all() == []


async def test_its_place_daemon_reaches_every_route_of_its_token_without_its_agent(client, monkeypatch):
    """The routes a place token has (``sealed_routes.PLACE_TOKEN_ROUTES``),
    walked for a chat whose link is NULL: the pin of its session, the
    resume plan, a switch's result. (``mc install`` is the place's, not a
    chat's: tests/test_place_install.py runs it on a place chat without an agent.)"""
    from sqlmodel.ext.asyncio.session import AsyncSession

    from app.models.chat_record import ChatEvent, ChatSession
    from app.services.chat_switch import SWITCH_KIND
    from tests.conftest import test_engine
    from tests.test_place_token_routes import PREFIX, _bearer, _place_with_chat

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    one = await _place_with_chat(harness="omp", agent_default=False)
    assert one.chat.legacy_agent_id is None
    first, second = "11111111-2222-3333-4444-555555555555", "66666666-7777-8888-9999-000000000000"
    async with _db() as s:  # a chat of nobody that names the same session: never the place's
        s.add(Chat(title="of nobody", harness="omp", native_session_id=first, agent_default=False))
        await s.commit()
    pin = await client.put(f"{PREFIX}/{one.chat.id}/native-session", headers=_bearer(one.raw),
                           json={"nativeSessionId": first})
    assert pin.status_code == 200, pin.text
    again = await client.put(f"{PREFIX}/{one.chat.id}/native-session", headers=_bearer(one.raw),
                             json={"nativeSessionId": first})
    assert again.status_code == 200 and again.json()["movedEvents"] == 0, again.text
    plan = await client.get(f"{PREFIX}/{one.chat.id}/resume", headers=_bearer(one.raw))
    assert plan.status_code == 200, plan.text
    assert plan.json()["acp"] == {"method": "session/load", "sessionId": first}
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        part = ChatSession(chat_id=one.chat.id, ordinal=1, harness="omp", native_session_id=first)
        s.add(part)
        await s.commit()
        event = ChatEvent(chat_id=one.chat.id, session_id=part.id, seq=1, rev=1, source_key="switch:1",
                          kind=SWITCH_KIND, payload={"path": "restart", "status": "pending", "to": {"harness": "omp"}})
        s.add(event)
        await s.commit()
    done = await client.put(f"{PREFIX}/{one.chat.id}/switch/{event.id}/result", headers=_bearer(one.raw),
                            json={"status": "done", "nativeSessionId": second})
    assert done.status_code == 200 and done.json()["status"] == "done", done.text
    async with _db() as s:
        assert (await s.get(Chat, one.chat.id)).native_session_id == second
