"""ADR-121, P6 step 3b: the New chat view while places are on. Before its
first message a chat does not exist, so a file is filed by the agent
(``chat_new.attach``); the chat that message makes gets a place of its own,
and its first message takes such a draft over. What the view asks before
(state, commands, files) is answered as for the chat it becomes."""
from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from app.config import settings
from app.models.chat_record import Chat, ChatSentMessage
from app.models.reference_file import ReferenceFile
from app.services import agent_chat_input, chat_journals, chat_messages
from app.services.reference_cleanup import CHAT_DRAFT, CHAT_SENT
from app.services.reference_ingest import references_root
from app.utils import utcnow
from tests.place_fakes import MODEL_ID
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import _png, make_rig

CHATS = "/api/v1/chat-record/chats"


async def new_chat_rig(tmp_path, monkeypatch, make_agent, client, locks=None):
    r = await make_rig(tmp_path, monkeypatch, make_agent, client, locks=locks)
    r.new = f"/api/v1/chat-record/new-chat/{r.agent.id}"
    asked: list[str] = []

    async def writes_one(agent):
        asked.append(agent.slug)

    monkeypatch.setattr(chat_journals, "writes_one", writes_one)
    r.asked = asked
    return r


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):
    return await new_chat_rig(tmp_path, monkeypatch, make_agent, client)


async def _upload(rig, name="notes.txt", body=b"abc", mime="text/plain"):
    return await rig.client.post(f"{rig.new}/attachments", files={"file": (name, body, mime)}, headers=rig.auth)


async def _create(rig) -> Chat:
    r = await rig.client.post(CHATS, json={"agentId": str(rig.agent.id), "core": True, "id": str(uuid.uuid4())},
                              headers=rig.auth)
    assert r.status_code == 201, r.text
    async with _db() as s:
        return await s.get(Chat, uuid.UUID(r.json()["id"]))


def _send(rig, chat: Chat, text="see it", files=(), mid=None):
    return rig.client.post(f"{CHATS}/{chat.id}/messages", headers=rig.auth,
                           json={"messageId": mid or str(uuid.uuid4()), "text": text, "attachments": list(files)})


async def _ref(file_id) -> ReferenceFile:
    async with _db() as s:
        return await s.get(ReferenceFile, uuid.UUID(str(file_id)))


def _shelf(rig, place_id, file_id) -> Path:
    return rig.manager.folder(place_id) / "work" / "attachments" / str(file_id)


async def test_a_new_chat_takes_its_file_to_its_place_and_the_daemon_gets_the_line(rig):
    up = await _upload(rig)
    assert up.status_code == 201, up.text
    file_id = up.json()["id"]
    assert (await _ref(file_id)).agent_id == rig.agent.id, "no chat yet: the agent files it"
    chat = await _create(rig)
    assert chat.place_id is not None and rig.asked == []
    sent = await _send(rig, chat, files=[file_id])
    assert sent.status_code == 200, sent.text
    ref = await _ref(file_id)
    assert (ref.place_id, ref.agent_id, ref.uploaded_by) == (chat.place_id, None, CHAT_SENT)
    assert _shelf(rig, chat.place_id, file_id).is_dir(), "on the place's shelf"
    prompt = next(p for op, p in rig.daemon.ops if op == "prompt")
    assert "notes.txt" in str(prompt) and file_id in str(prompt), prompt
    # The place's now: its chat shows it, and the agent's going leaves it.
    shown = await rig.client.get(f"{CHATS}/{chat.id}/attachments/{file_id}", headers=rig.auth)
    assert shown.status_code == 200 and shown.content == b"abc"
    from app.services import reference_cleanup

    async with _db() as s:
        assert await reference_cleanup.delete_references_for(s, agent_id=rig.agent.id) == 0
        await s.commit()
    assert (Path(references_root()) / (await _ref(file_id)).rel_path).is_file()


async def test_with_places_off_the_same_walk_is_the_one_of_before(rig, monkeypatch):
    monkeypatch.setattr(settings, "places_per_chat", False)
    handed: list[str] = []

    async def hand_over(place, message_id, text, *, before):
        handed.append(text)
        return chat_messages.Sent({"state": "queued"})

    async def confirms(_agent):
        return True

    async def shelve(agent, files):
        return chat_messages._Shelved(None, [])

    monkeypatch.setattr(chat_messages, "_hand_over", hand_over)
    monkeypatch.setattr(chat_messages, "confirms_ids", confirms)
    up = await _upload(rig)
    assert up.status_code == 201, up.text
    file_id = up.json()["id"]
    chat = await _create(rig)
    assert chat.place_id is None and rig.asked == [rig.agent.slug]
    sent = await _send(rig, chat, files=[file_id])
    assert sent.status_code == 200, sent.text
    ref = await _ref(file_id)
    assert (ref.place_id, ref.agent_id, ref.uploaded_by) == (None, rig.agent.id, CHAT_SENT)
    assert len(handed) == 1 and "notes.txt" in handed[0]
    assert rig.daemon.ops == [], "no place was reached"


async def test_only_a_draft_of_its_own_agent_named_by_no_message_and_only_by_the_first_message(rig, make_agent):
    from app.services.reference_ingest import store_reference

    other = await make_agent(name="Other", slug="other-a", harness="omp", runtime_id=rig.agent.runtime_id)
    async with _db() as s:
        theirs = await store_reference(s, contents=b"o", filename="o.txt", mime="text/plain", agent_id=other.id,
                                       uploaded_by=CHAT_DRAFT, allowed_mimes=None, max_files=None)
        kept = await store_reference(s, contents=b"k", filename="k.txt", mime="text/plain", agent_id=rig.agent.id,
                                     uploaded_by="user", allowed_mimes=None, max_files=None)
        named = await store_reference(s, contents=b"n", filename="n.txt", mime="text/plain", agent_id=rig.agent.id,
                                      uploaded_by=CHAT_DRAFT, allowed_mimes=None, max_files=None)
        # A refused message of the agent's own chat still names it: it can be sent again there.
        agents = Chat(title="a", harness="omp", legacy_agent_id=rig.agent.id, next_seq=1, pinned=False, agent_default=False)
        s.add(agents)
        await s.flush()
        s.add(ChatSentMessage(chat_id=agents.id, message_id="m-1", text="x", state="lost", reason="refused",
                              origin="operator", accepted_at=utcnow(), asked_at=utcnow(),
                              attachments=[{"id": str(named.id), "name": "n.txt"}]))
        await s.commit()
    chat = await _create(rig)
    for ref in (theirs, kept, named):
        r = await _send(rig, chat, files=[str(ref.id)])
        assert r.status_code == 422 and r.json()["detail"]["reason"] == "attachment_unknown", (ref.original_name, r.text)
        mine = await _ref(ref.id)
        assert mine.place_id is None and mine.agent_id == ref.agent_id, "left where it was"
    first = await _send(rig, chat, text="first")
    assert first.status_code == 200, first.text
    later = await _upload(rig)
    r = await _send(rig, chat, files=[later.json()["id"]])
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "attachment_unknown", "only the first message takes over"
    assert (await _ref(later.json()["id"])).agent_id == rig.agent.id


async def test_a_name_with_the_drafts_id_in_another_chat_never_holds_the_draft_back(rig):
    """Only a message that names the draft by its id keeps it with the agent."""
    up = await _upload(rig)
    file_id = up.json()["id"]
    async with _db() as s:
        agents = Chat(title="a", harness="omp", legacy_agent_id=rig.agent.id, next_seq=1, pinned=False, agent_default=False)
        s.add(agents)
        await s.flush()
        s.add(ChatSentMessage(chat_id=agents.id, message_id="m-2", text="x", state="lost", reason="refused",
                              origin="operator", accepted_at=utcnow(), asked_at=utcnow(),
                              attachments=[{"id": str(uuid.uuid4()), "name": f"{file_id}.txt"}]))
        await s.commit()
    chat = await _create(rig)
    sent = await _send(rig, chat, files=[file_id])
    assert sent.status_code == 200, sent.text
    assert (await _ref(file_id)).place_id == chat.place_id


async def test_a_refusal_before_it_is_stored_leaves_the_file_and_the_next_try_takes_it(rig, monkeypatch):
    up = await _upload(rig)
    file_id = up.json()["id"]
    chat = await _create(rig)
    monkeypatch.setattr(chat_messages.home, "paused", lambda _chat: True)
    r = await _send(rig, chat, files=[file_id])
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "chat_paused", r.text
    ref = await _ref(file_id)
    assert (ref.agent_id, ref.place_id, ref.uploaded_by) == (rig.agent.id, None, CHAT_DRAFT)
    monkeypatch.setattr(chat_messages.home, "paused", lambda _chat: False)
    r = await _send(rig, chat, files=[file_id])
    assert r.status_code == 200, r.text
    assert (await _ref(file_id)).place_id == chat.place_id


async def test_a_certain_no_leaves_it_a_draft_of_the_place_and_it_goes_again(rig):
    up = await _upload(rig)
    file_id = up.json()["id"]
    chat = await _create(rig)
    rig.daemon.down = {"refuse"}
    r = await _send(rig, chat, files=[file_id])
    assert r.status_code == 409, r.text
    ref = await _ref(file_id)
    assert (ref.agent_id, ref.place_id, ref.uploaded_by) == (None, chat.place_id, CHAT_DRAFT)
    assert not _shelf(rig, chat.place_id, file_id).exists()
    rig.daemon.down = set()
    r = await _send(rig, chat, text="now", files=[file_id])
    assert r.status_code == 200, r.text
    assert _shelf(rig, chat.place_id, file_id).is_dir()


async def test_a_picture_is_taken_at_the_upload_when_the_chat_will_get_a_place(rig, monkeypatch):
    png = _png()
    first = await _upload(rig, "p.png", png, "image/png")
    assert first.status_code == 201, first.text
    second = await _upload(rig, "p.bin", png, "application/octet-stream")
    assert second.status_code == 201, second.text
    async with _db() as s:
        from sqlmodel import select

        refs = (await s.exec(select(ReferenceFile).order_by(ReferenceFile.original_name))).all()
    assert [(r.original_name, r.mime, r.agent_id, r.place_id) for r in refs] == [
        ("p.bin", "application/octet-stream", rig.agent.id, None),
        ("p.png", "image/png", rig.agent.id, None),
    ]
    state = (await rig.client.get(f"{rig.new}/state", headers=rig.auth)).json()
    assert "image" in state["capabilities"]["attachments"] and "file" in state["capabilities"]["attachments"]
    file_id = first.json()["id"]
    chat = await _create(rig)
    sent = await _send(rig, chat, files=[file_id])
    assert sent.status_code == 200, sent.text
    ref = await _ref(file_id)
    assert (ref.place_id, ref.agent_id, ref.uploaded_by) == (chat.place_id, None, CHAT_SENT)
    assert (_shelf(rig, chat.place_id, file_id) / "p.png").read_bytes() == png
    prompt = next(p for op, p in rig.daemon.ops if op == "prompt")
    assert f"/workspace/attachments/{file_id}/p.png" in str(prompt) and "image/png" in str(prompt)
    monkeypatch.setattr(settings, "places_per_chat", False)
    r = await _upload(rig, "p.png", png, "image/png")
    assert r.status_code == 201, "with places off, the agent's chat takes it as before"
    state = (await rig.client.get(f"{rig.new}/state", headers=rig.auth)).json()
    assert "image" in state["capabilities"]["attachments"]


async def test_an_open_place_chat_says_it_takes_pictures(rig):
    got = await rig.client.get(f"{rig.url}/entries", headers=rig.auth)
    assert got.status_code == 200, got.text
    attachments = got.json()["state"]["capabilities"]["attachments"]
    assert "image" in attachments and "file" in attachments


async def test_a_picture_of_one_chat_never_lands_in_anothers_folder(rig):
    png = _png()
    up = await _upload(rig, "p.png", png, "image/png")
    file_id = up.json()["id"]
    first = await _create(rig)
    assert (await _send(rig, first, files=[file_id])).status_code == 200
    second = await _create(rig)
    assert second.place_id is not None and second.place_id != first.place_id
    other = await _send(rig, second, files=[file_id])
    assert other.status_code == 422 and other.json()["detail"]["reason"] == "attachment_unknown", other.text
    assert (_shelf(rig, first.place_id, file_id) / "p.png").read_bytes() == png
    assert not _shelf(rig, second.place_id, file_id).exists()
    assert (await _ref(file_id)).place_id == first.place_id


async def test_what_the_view_asks_before_is_answered_as_for_a_place_chat(rig, monkeypatch):
    async def reported(_agent):
        return {"slashCommands": [{"name": "own-skill", "description": "the agent's skill"}]}

    monkeypatch.setattr(agent_chat_input, "slash_command_capabilities", reported)
    options = [{"id": "model", "category": "model", "currentValue": f"mc-local/{MODEL_ID}",
                "options": [{"value": f"mc-local/{MODEL_ID}", "name": "M"}]},
               {"id": "mode", "category": "mode", "currentValue": "plan",
                "options": [{"value": "plan", "name": "Plan"}, {"value": "code", "name": "Code"}]}]
    monkeypatch.setattr("app.services.acp_chat_transport.read_acp_chat_state", lambda _a: {"newChat": options})
    from app.routers import chat_new

    listed = {"root": "/w", "files": [{"path": "a.txt", "name": "a.txt"}], "truncated": False}
    monkeypatch.setattr(chat_new, "list_files", lambda *_a: listed)  # the agent's folder has files
    got = await rig.client.get(f"{rig.new}/commands", headers=rig.auth)
    assert (got.status_code, got.json()) == (200, {"commands": []}), "the place has none of the agent's skills"
    files = await rig.client.get(f"{rig.new}/files", headers=rig.auth)
    assert (files.status_code, files.json()) == (404, {"detail": {"reason": "no_workspace"}})
    placed = await rig.client.get(f"{rig.url}/files", headers=rig.auth)
    assert (placed.status_code, placed.json()) == (files.status_code, files.json()), "as the chat it becomes"
    state = (await rig.client.get(f"{rig.new}/state", headers=rig.auth)).json()
    row = next(o for o in state["options"] if o["category"] == "mode")
    assert row["value"] is None and [c["value"] for c in row["choices"]] == ["plan", "code"], \
        "the place begins no chat as the agent's last one did: only the choices"
    monkeypatch.setattr(settings, "places_per_chat", False)
    got = await rig.client.get(f"{rig.new}/commands", headers=rig.auth)
    assert got.json() == {"commands": [{"name": "own-skill", "description": "the agent's skill"}]}
    assert (await rig.client.get(f"{rig.new}/files", headers=rig.auth)).json() == listed
    state = (await rig.client.get(f"{rig.new}/state", headers=rig.auth)).json()
    assert next(o for o in state["options"] if o["category"] == "mode")["value"] == "plan"


async def test_a_chat_whose_agent_link_is_gone_takes_over_no_file_of_nobody(rig):
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.legacy_agent_id = None
        s.add(chat)
        stray = ReferenceFile(original_name="s.txt", rel_path="board/s.txt", size=1, uploaded_by=CHAT_DRAFT)
        s.add(stray)
        await s.commit()
    r = await rig.send("take it", files=[str(stray.id)])
    assert r.status_code == 422 and r.json()["detail"]["reason"] == "attachment_unknown", r.text
    assert (await _ref(stray.id)).place_id is None


async def test_places_on_and_an_agent_whose_chats_get_none_is_asked_as_before(rig, make_agent, monkeypatch):
    """No runtime: the chat would get no place, so it is the agent's chat."""
    agent = await make_agent(name="Bare", slug="bare-a", harness="omp")

    async def reported(_agent):
        return {"slashCommands": [{"name": "own-skill", "description": "the agent's skill"}]}

    monkeypatch.setattr(agent_chat_input, "slash_command_capabilities", reported)
    new = f"/api/v1/chat-record/new-chat/{agent.id}"
    r = await rig.client.post(f"{new}/attachments", files={"file": ("p.png", b"png", "image/png")}, headers=rig.auth)
    assert r.status_code == 201, r.text
    got = await rig.client.get(f"{new}/commands", headers=rig.auth)
    assert got.json() == {"commands": [{"name": "own-skill", "description": "the agent's skill"}]}
