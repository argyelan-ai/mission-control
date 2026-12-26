"""ADR-121, P6 step 3b: the files of a chat with a place of its own are filed
by that place (``reference_files.place_id``, 0247), never by the agent the
chat was begun on. They outlive that agent, no other chat or place can name
them, and they go with the place."""
from __future__ import annotations

import uuid
from pathlib import Path
from unittest.mock import patch

import pytest

from app.models.chat_place import ChatPlace
from app.models.reference_file import ReferenceFile
from app.services import reference_cleanup
from app.services.reference_ingest import references_root
from app.utils import utcnow
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import make_rig


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):
    return await make_rig(tmp_path, monkeypatch, make_agent, client)


async def _upload(rig, name="notes.txt", body=b"abc") -> dict:
    r = await rig.client.post(f"{rig.url}/attachments", files={"file": (name, body, "text/plain")}, headers=rig.auth)
    assert r.status_code == 201, r.text
    return r.json()


async def _ref(file_id) -> ReferenceFile | None:
    async with _db() as s:
        return await s.get(ReferenceFile, uuid.UUID(str(file_id)))


async def test_an_upload_is_filed_by_the_place_not_by_the_agent(rig):
    up = await _upload(rig)
    ref = await _ref(up["id"])
    assert ref.place_id == rig.place and ref.agent_id is None
    assert ref.rel_path.startswith(f"place/{rig.place}/")
    assert (Path(references_root()) / ref.rel_path).read_bytes() == b"abc"


async def test_deleting_the_agent_leaves_the_places_files(rig):
    up = await _upload(rig)
    sent = await rig.send("see it", files=[up["id"]])
    assert sent.status_code == 200, sent.text
    async with _db() as s:
        agent = await s.get(type(rig.agent), rig.agent.id)
        agent.archived_at = utcnow()
        s.add(agent)
        await s.commit()
    with patch("app.services.docker_agent_sync.remove_docker_agent_container", return_value={"ok": "true"}):
        r = await rig.client.delete(f"/api/v1/agents/{rig.agent.id}", headers=rig.auth)
    assert r.status_code == 204, r.text
    ref = await _ref(up["id"])
    assert ref is not None and (Path(references_root()) / ref.rel_path).is_file()
    shown = await rig.client.get(f"/api/v1/chat-record/chats/{rig.chat.id}/attachments/{up['id']}", headers=rig.auth)
    assert shown.status_code == 200 and shown.content == b"abc"


async def test_the_agents_own_files_are_not_the_places_and_the_other_way_round(rig, make_agent):
    from app.services.reference_ingest import store_reference

    async with _db() as s:
        theirs = await store_reference(s, contents=b"agent's", filename="a.txt", mime="text/plain",
                                       agent_id=rig.agent.id, allowed_mimes=None, max_files=None)
        other = ChatPlace()
        s.add(other)
        await s.commit()
        elsewhere = await store_reference(s, contents=b"other place's", filename="o.txt", mime="text/plain",
                                          place_id=other.id, allowed_mimes=None, max_files=None)
    for file_id in (theirs.id, elsewhere.id):
        r = await rig.send("take it", files=[str(file_id)])
        assert r.status_code == 422 and r.json()["detail"]["reason"] == "attachment_unknown", r.text
    assert rig.daemon.prompts() == []


async def test_the_places_files_go_with_the_place(rig):
    up = await _upload(rig)
    sent = await rig.send("see it", files=[up["id"]])
    assert sent.status_code == 200, sent.text
    on_disk = Path(references_root()) / (await _ref(up["id"])).rel_path
    assert (await rig.manager.delete(rig.place)).status == "done"
    assert await _ref(up["id"]) is None and not on_disk.exists()
    async with _db() as s:
        assert await s.get(ChatPlace, rig.place) is None


async def test_an_agents_references_go_with_it_and_only_its_own(make_agent):
    agent = await make_agent(name="Gone", slug="gone")
    async with _db() as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
        mine = ReferenceFile(agent_id=agent.id, original_name="m", rel_path="agent/m", size=1)
        placed = ReferenceFile(place_id=place.id, original_name="p", rel_path="place/p", size=1)
        s.add(mine)
        s.add(placed)
        await s.commit()
        assert await reference_cleanup.delete_references_for(s, agent_id=agent.id) == 1
        await s.commit()
        assert await s.get(ReferenceFile, placed.id) is not None and await s.get(ReferenceFile, mine.id) is None
        assert await reference_cleanup.delete_references_for(s, place_id=place.id) == 1


async def test_a_refused_message_takes_its_copy_off_the_places_shelf(rig):
    """The daemon says no for certain: the file is a draft again, and its
    copy leaves the place's folder, not an agent's."""
    up = await _upload(rig)
    shelf = rig.manager.folder(rig.place) / "work" / "attachments" / up["id"]
    rig.daemon.down = {"refuse"}
    r = await rig.send("see it", files=[up["id"]])
    assert r.status_code == 409, r.text
    assert (await _ref(up["id"])).uploaded_by == reference_cleanup.CHAT_DRAFT
    assert not shelf.exists()
    rig.daemon.down = set()
    r = await rig.send("see it now", files=[up["id"]])
    assert r.status_code == 200, r.text
    assert shelf.is_dir(), "the copy is made where the place reads it"


async def test_a_file_shown_in_its_chat_is_still_needed_and_nobody_elses_counts(rig):
    from app.models.chat_record import Chat, ChatEvent, ChatSession
    from app.services.chat_attachments import _needed

    up = await _upload(rig)
    ref = await _ref(up["id"])
    assert not await _needed_now(ref, _needed)
    async with _db() as s:
        other = Chat(title="o", harness="omp", legacy_agent_id=None, next_seq=1, pinned=False, agent_default=False)
        s.add(other)
        await s.flush()
        for chat_id in (other.id, rig.chat.id):
            row = ChatSession(chat_id=chat_id, native_session_id=f"n-{chat_id}", harness="omp")
            s.add(row)
            await s.flush()
            s.add(ChatEvent(chat_id=chat_id, session_id=row.id, seq=1, rev=1, kind="message", role="user",
                            source_key=f"k-{chat_id}", payload={"text": f"see {up['id']}"}, ts=utcnow()))
            await s.commit()
            if chat_id == other.id:
                assert not await _needed_now(ref, _needed), "a chat of nobody names nothing of this place"
    assert await _needed_now(ref, _needed)


async def _needed_now(ref, needed) -> bool:
    async with _db() as s:
        return await needed(s, await s.get(ReferenceFile, ref.id))


async def test_a_file_of_nobody_is_named_by_no_program_and_needed_by_no_chat():
    """``== NULL`` would be every file of nobody, and every chat of nobody."""
    from types import SimpleNamespace

    from app.models.chat_record import Chat, ChatEvent, ChatSession
    from app.services.chat_attachments import _needed
    from app.services.chat_messages import _files
    from app.services.chat_place import Refused

    async with _db() as s:
        stray = ReferenceFile(original_name="s", rel_path="board/s.txt", size=1)
        chat = Chat(title="o", harness="omp", legacy_agent_id=None, next_seq=1, pinned=False, agent_default=False)
        s.add(stray)
        s.add(chat)
        await s.flush()
        row = ChatSession(chat_id=chat.id, native_session_id="n", harness="omp")
        s.add(row)
        await s.flush()
        s.add(ChatEvent(chat_id=chat.id, session_id=row.id, seq=1, rev=1, kind="message", role="user",
                        source_key="k", payload={"text": f"see {stray.id}"}, ts=utcnow()))
        await s.commit()
        with pytest.raises(Refused, match="attachment_unknown"):
            await _files(s, SimpleNamespace(id=None, place_id=None), [stray.id])
        assert not await _needed(s, await s.get(ReferenceFile, stray.id))
