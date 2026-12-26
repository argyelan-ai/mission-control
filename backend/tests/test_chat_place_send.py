"""ADR-121, P6 step 3: every command of a chat with a place of its own goes
through ``chat_place.reaching``. A send stores the message first, then
starts or wakes the place, and only then asks its daemon and fills its
shelf; a place that is not ready leaves the message with MC, and the worker
hands it over once and in its order. What only asks or stops never wakes a
place. The real place manager runs against the stand-ins of
``place_fakes``; the place's chat daemon is a stand-in that still checks
the hold on every call."""
from __future__ import annotations

import asyncio
import io
import uuid

import pytest
from sqlmodel import func, select

from app import database
from app.config import settings
from app.models.runtime import Runtime
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatSentMessage
from app.models.reference_file import ReferenceFile
from app.services import chat_attachment_shelf, chat_messages, chat_place, places
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.utils import utcnow
from tests.place_fakes import build, make_runtime, row
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db


class ChatDaemon:
    """The chat daemon of a place: one id is delivered once."""

    def __init__(self) -> None:
        self.ops: list[tuple[str, dict]] = []
        self.delivered: dict[str, dict] = {}
        self.order: list[str] = []
        self.busy = False
        self.keeps_ids = True
        self.slow: asyncio.Event | None = None  # a prompt waits for it
        #: ops that fail as an unreachable daemon; ``"prompt!"``: the prompt
        #: arrives, and its answer is lost on the way back
        self.down: set[str] = set()
        self.in_prompt = asyncio.Event()

    def prompts(self, message_id: str | None = None) -> list[str]:
        return [p.get("messageId") for op, p in self.ops if op == "prompt" and message_id in (None, p.get("messageId"))]

    async def call(self, transport, op: str, payload: dict | None = None) -> dict:
        transport._request(op, payload)  # refuses outside a hold, as the real one
        payload = payload or {}
        self.ops.append((op, payload))
        if op in self.down:
            raise AcpChatUnreachableError(f"{op}: no answer")
        message_id = payload.get("messageId")
        if op == "state":
            return {"ok": True, "messageIds": self.keeps_ids, "busy": self.busy, "queue": []}
        if op == "prompt":
            if self.slow is not None:
                self.in_prompt.set()
                await self.slow.wait()
            if "opening" in self.down:
                return {"ok": False, "error": "chat_opening"}
            if message_id in self.delivered:
                return {"ok": True, "duplicate": True, "delivery": self.delivered[message_id]}
            self.delivered[message_id] = {"state": "queued", "attempt": 1}
            self.order.append(message_id)
            if "prompt!" in self.down:
                raise AcpChatUnreachableError("the answer was lost")
            return {"ok": True, "delivery": self.delivered[message_id]}
        if op == "delivery":
            if message_id in self.delivered:
                return {"ok": True, "delivery": self.delivered[message_id]}
            return {"ok": False, "error": "message_unknown", "certain": True, "since": None}
        if op in ("cancel", "cancel_turn"):
            return {"ok": True, "withdrawn": [], "kept": [], "lost": []}
        return {"ok": True}


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):
    return await make_rig(tmp_path, monkeypatch, make_agent, client)


async def make_rig(tmp_path, monkeypatch, make_agent, client, locks=None):
    for key, value in (("chat_record_enabled", True), ("chat_core_mode", "on"), ("places_per_chat", True)):
        monkeypatch.setattr(settings, key, value, raising=False)
    monkeypatch.setattr(database, "async_session_maker", _db)
    manager, docker, _daemon, _guard, _clock = build(tmp_path, locks=locks, enabled=lambda: settings.places_per_chat)
    monkeypatch.setattr(places, "manager", lambda: manager)
    monkeypatch.setattr(places, "place_root", lambda: tmp_path / "places")
    daemon = ChatDaemon()

    async def call(transport, op, payload=None):
        return await daemon.call(transport, op, payload)

    monkeypatch.setattr(chat_place._HeldPlaceTransport, "_call", call)
    runtime = await make_runtime()
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", runtime_id=runtime.id)
    async with _db() as s:
        place = ChatPlace()
        s.add(place)
        await s.flush()
        chat = Chat(title="t", harness="omp", runtime_id=runtime.id, legacy_agent_id=agent.id, place_id=place.id,
                    core_since=utcnow(), next_seq=1, pinned=False, agent_default=False)
        s.add(chat)
        await s.commit()
    _u, auth = await _user("admin")
    url = f"/api/v1/chat-record/chats/{chat.id}"
    rig = type("Rig", (), {})()
    rig.manager, rig.docker, rig.daemon, rig.agent, rig.chat, rig.place, rig.auth, rig.url, rig.client = (
        manager, docker, daemon, agent, chat, place.id, auth, url, client)
    rig.send = lambda text="hi", mid=None, files=(): client.post(
        f"{url}/messages", json={"messageId": mid or str(uuid.uuid4()), "text": text, "attachments": list(files)},
        headers=auth)
    return rig


def _started(rig) -> list[list[str]]:
    return [c for c in rig.docker.calls if c[0] in ("run", "start", "unpause")]


async def _row(chat_id, message_id) -> ChatSentMessage | None:
    async with _db() as s:
        return await chat_messages.find(s, chat_id, message_id)


async def _waiting(rig, mid):
    """The place is full: the message stays with MC."""
    full = places.PLACE_LIMIT
    places.PLACE_LIMIT = 0
    try:
        r = await rig.send(mid=mid)
    finally:
        places.PLACE_LIMIT = full
    assert r.status_code == 200, r.text
    return r.json()


# ── a send ───────────────────────────────────────────────────────────────


async def test_a_message_starts_the_place_goes_out_once_and_lets_go(rig):
    mid = str(uuid.uuid4())
    r = await rig.send("hello", mid)
    assert r.status_code == 200, r.text
    assert r.json()["delivery"]["state"] == "queued" and "place" not in r.json()
    assert (await row(rig.place)).state == "on"
    assert rig.daemon.prompts() == [mid]
    stored = await _row(rig.chat.id, mid)
    assert stored.state == "queued" and stored.ids_confirmed is True
    # The hold was the hand over, not the answer: the lock is free while it runs.
    async with rig.manager._locks.place(rig.place, wait=False) as got:
        assert got


async def test_the_daemon_is_asked_and_the_shelf_filled_only_while_held(rig, monkeypatch):
    held_at = []
    put = chat_attachment_shelf.put

    async def watched(shelf, refs):
        held_at.append(any(h.live for h in chat_place._HELD.get()))
        return await put(shelf, refs)

    monkeypatch.setattr(chat_attachment_shelf, "put", watched)
    async with _db() as s:
        ref = ReferenceFile(agent_id=rig.agent.id, original_name="notes.txt", rel_path="n.txt", mime="text/plain",
                            size=5, uploaded_by="chat_draft")
        s.add(ref)
        await s.commit()
    monkeypatch.setattr(chat_attachment_shelf, "_put", lambda shelf, ref: True)  # the copy itself is ADR-119's
    r = await rig.send("see the file", files=[str(ref.id)])
    assert r.status_code == 200, r.text
    assert held_at == [True]
    text = next(p["text"] for op, p in rig.daemon.ops if op == "prompt")
    assert "notes.txt" in text and "/workspace/attachments" in text
    first = [op for op, _ in rig.daemon.ops]
    assert first.index("state") < first.index("prompt"), "it keeps ids: asked before the hand over"


async def test_a_full_house_keeps_the_message_and_the_worker_sends_it_once(rig):
    mid = str(uuid.uuid4())
    said = await _waiting(rig, mid)
    assert said["place"] == {"status": "waiting", "working": 0}
    assert said["delivery"]["state"] == "accepted" and rig.daemon.ops == []
    assert (await _row(rig.chat.id, mid)).state is None
    await rig.manager.hand_over_waiting()
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts() == [mid]
    assert (await _row(rig.chat.id, mid)).state == "queued"


async def test_a_deferred_start_keeps_the_message_until_docker_answers(rig):
    rig.docker.drained = True
    mid = str(uuid.uuid4())
    r = await rig.send(mid=mid)
    assert r.status_code == 200 and r.json()["place"]["status"] == "deferred"
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts() == []
    rig.docker.drained = False
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts() == [mid]


async def test_a_place_that_does_not_start_loses_the_message_to_be_sent_again(rig):
    images = dict(rig.docker.images)
    rig.docker.images.clear()
    mid = str(uuid.uuid4())
    r = await rig.send(mid=mid)
    assert r.status_code == 200, r.text
    assert r.json()["place"] == {"status": "failed", "reason": "image_missing"}
    stored = await _row(rig.chat.id, mid)
    assert (stored.state, stored.reason) == ("lost", "place_failed")
    await rig.manager.hand_over_waiting()
    assert rig.daemon.ops == [], "never by itself after a failed start"
    rig.docker.images.update(images)
    again = await rig.client.post(f"{rig.url}/messages/{mid}/again", headers=rig.auth)
    assert again.status_code == 200, again.text
    assert rig.daemon.prompts() == [mid] and (await _row(rig.chat.id, mid)).state == "queued"


async def test_a_second_message_during_a_start_is_neither_lost_nor_first(rig, monkeypatch):
    starting, go_on = asyncio.Event(), asyncio.Event()
    docker = rig.manager._docker

    async def slow(args):
        if args[0] == "run":
            starting.set()
            await go_on.wait()
        return await docker(args)

    rig.manager._docker = slow
    first, second = str(uuid.uuid4()), str(uuid.uuid4())
    one = asyncio.create_task(rig.send("first", first))
    await starting.wait()
    two = asyncio.create_task(rig.send("second", second))
    for _ in range(200):
        if await _row(rig.chat.id, second) is not None:
            break
        await asyncio.sleep(0.01)
    assert await _row(rig.chat.id, second) is not None, "MC has it while the place starts"
    go_on.set()
    answers = await asyncio.gather(one, two)
    assert [a.status_code for a in answers] == [200, 200], [a.text for a in answers]
    assert rig.daemon.order == [first, second] and rig.daemon.prompts() == [first, second]
    assert len(_started(rig)) == 1


async def test_a_request_and_the_worker_at_once_hand_it_over_once(rig):
    """The worker comes while the request hands the message over and the
    row still says nothing: the lock keeps it out, and what it reads under
    the lock is what the request noted."""
    wake, mid = str(uuid.uuid4()), str(uuid.uuid4())
    await rig.send("wake up", wake)  # the place is on now
    rig.daemon.slow = asyncio.Event()
    send = asyncio.create_task(rig.send("once", mid))
    await asyncio.wait_for(rig.daemon.in_prompt.wait(), 5)
    assert (await _row(rig.chat.id, mid)).state is None
    worker = asyncio.create_task(rig.manager.hand_over_waiting())
    for _ in range(20):
        await asyncio.sleep(0.01)
    rig.daemon.slow.set()
    await asyncio.gather(send, worker)
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts() == [wake, mid], "each once: what the place has goes never again"


async def test_a_backend_that_died_between_hand_over_and_note_sends_it_once(rig):
    """The row says nothing, the daemon has it: the worker sends the same id,
    and the daemon's answer (a duplicate) is noted. It ran once."""
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    rig.daemon.delivered[mid] = {"state": "queued", "attempt": 1}
    rig.daemon.order.append(mid)  # handed over by the backend that died
    await rig.manager.hand_over_waiting()
    assert rig.daemon.order == [mid] and rig.daemon.prompts(mid) == [mid]
    assert (await _row(rig.chat.id, mid)).state == "queued"
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts(mid) == [mid]


async def test_the_worker_hands_nothing_to_a_daemon_that_keeps_no_ids(rig):
    """Without ids nobody can promise "once": what waits stays with MC."""
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    rig.daemon.keeps_ids = False
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts() == [] and (await _row(rig.chat.id, mid)).state is None


async def test_a_daemon_that_does_not_answer_keeps_the_message_with_mc(rig):
    """One story: the place is held and its daemon is silent. The person
    hears that MC keeps it (``deferred``), and the worker sends it later."""
    # Before ids are asked, at the hand over, its answer lost, and a daemon that is still opening its chat.
    for down in ("state", "prompt", "prompt!", "opening"):
        rig.daemon.down = {down}
        mid = str(uuid.uuid4())
        r = await rig.send(mid=mid)
        assert r.status_code == 200, (down, r.text)
        assert r.json()["place"] == {"status": "deferred", "reason": "daemon_unreachable"}, down
        assert r.json()["delivery"]["state"] == "accepted" and (await _row(rig.chat.id, mid)).state is None
        if down != "prompt!":  # (that daemon had it, and answers a duplicate)
            await rig.manager.hand_over_waiting()  # still silent: nothing is lost, nothing escapes
            assert (await _row(rig.chat.id, mid)).state is None, down
        rig.daemon.down = set()
        await rig.manager.hand_over_waiting()
        assert (await _row(rig.chat.id, mid)).state == "queued", down
        assert rig.daemon.order.count(mid) == 1, "the daemon delivers it once, also when it had it already"


# ── what only asks or stops ──────────────────────────────────────────────


async def test_stop_works_while_an_answer_runs(rig):
    """The answer runs as soon as the daemon has the message; the send lets
    go of the place then, so a Stop reaches it (the turn keeps the place on
    through the daemon's state, not through the lock)."""
    rig.daemon.busy = True
    send = asyncio.create_task(rig.send("a long answer"))
    try:
        for _ in range(500):
            if rig.daemon.prompts():
                break
            await asyncio.sleep(0.01)
        r = await asyncio.wait_for(rig.client.post(f"{rig.url}/cancel", json={}, headers=rig.auth), 5)
    finally:
        rig.daemon.busy = False
        await send
    assert r.status_code == 202, r.text
    assert [op for op, _ in rig.daemon.ops if op.startswith("cancel")] == ["cancel"]


async def test_stop_of_a_place_that_does_not_run_wakes_nothing(rig):
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    r = await rig.client.post(f"{rig.url}/cancel", json={"takeBack": True}, headers=rig.auth)
    assert r.status_code == 202, r.text
    assert [m["messageId"] for m in r.json()["withdrawn"]] == [mid]
    assert _started(rig) == [] and rig.daemon.ops == []
    assert (await _row(rig.chat.id, mid)).state == "withdrawn"
    nothing = await rig.client.post(f"{rig.url}/cancel", json={}, headers=rig.auth)
    assert nothing.status_code == 409 and nothing.json()["detail"]["reason"] == "nothing_running"


async def test_a_look_never_wakes_a_place_nor_waits_for_its_start(rig):
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    r = await rig.client.get(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert r.status_code == 200 and r.json()["delivery"]["state"] == "accepted"
    async with rig.manager._locks.place(rig.place):  # a start holds it
        r = await asyncio.wait_for(rig.client.get(f"{rig.url}/messages/{mid}", headers=rig.auth), 5)
    assert r.status_code == 200
    assert _started(rig) == [] and rig.daemon.ops == []


async def test_a_waiting_message_is_taken_back_without_its_place(rig):
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    r = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert r.status_code == 200, r.text
    assert r.json()["text"] == "hi" and _started(rig) == [] and rig.daemon.ops == []
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts() == [], "taken back: never sent"


async def test_commands_that_need_a_running_program_do_not_wake_it(rig):
    for path, body, reason in (("open", {}, "nothing_to_open"),
                               ("requests/req:el-0123456789ab/answer", {"action": "decline"}, "conflict")):
        r = await rig.client.post(f"{rig.url}/{path}", json=body, headers=rig.auth)
        assert r.status_code == 409 and r.json()["detail"]["reason"] == reason, (path, r.text)
    assert _started(rig) == [] and rig.daemon.ops == []


async def test_a_setting_wakes_the_place_and_says_when_it_cannot(rig):
    full = places.PLACE_LIMIT
    places.PLACE_LIMIT = 0
    try:
        r = await rig.client.post(f"{rig.url}/mode", json={"mode": "default"}, headers=rig.auth)
    finally:
        places.PLACE_LIMIT = full
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "place_waiting", "working": 0}
    r = await rig.client.post(f"{rig.url}/mode", json={"mode": "default"}, headers=rig.auth)
    assert r.status_code == 200, r.text
    assert (await row(rig.place)).state == "on" and ("config", {"id": "mode", "value": "default"}) in rig.daemon.ops


async def test_with_places_off_a_place_chat_stores_nothing(rig, monkeypatch):
    monkeypatch.setattr(settings, "places_per_chat", False)
    mid = str(uuid.uuid4())
    r = await rig.send(mid=mid)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "place_off"
    assert await _row(rig.chat.id, mid) is None
    r = await rig.client.post(f"{rig.url}/mode", json={"mode": "default"}, headers=rig.auth)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "place_off"
    assert rig.docker.calls == []


async def test_with_places_off_a_known_message_is_a_duplicate_as_everywhere(rig, monkeypatch):
    """A phone that repeats after a lost answer must not hear "nothing was stored"."""
    mid = str(uuid.uuid4())
    first = await rig.send("hello", mid)
    assert first.status_code == 200, first.text
    monkeypatch.setattr(settings, "places_per_chat", False)
    again = await rig.send("hello", mid)
    assert again.status_code == 200, again.text
    assert again.json()["duplicate"] is True and again.json()["delivery"] == first.json()["delivery"]
    other = await rig.send("other words", mid)
    assert other.status_code == 409 and other.json()["detail"]["reason"] == "message_id_conflict"
    assert rig.daemon.prompts() == [mid]


# ── pictures and /new ────────────────────────────────────────────────────


def _png() -> bytes:
    from PIL import Image

    out = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(out, format="PNG")
    return out.getvalue()


async def test_a_picture_is_refused_before_anything_is_stored(rig):
    async def files() -> int:
        async with _db() as s:
            return (await s.exec(select(func.count()).select_from(ReferenceFile))).one()

    up = await rig.client.post(f"{rig.url}/attachments", files={"file": ("x.bin", _png(), "application/octet-stream")},
                               headers=rig.auth)
    assert up.status_code == 409 and up.json()["detail"]["reason"] == "images_unsupported"
    assert await files() == 0
    async with _db() as s:  # one attached before the chat was made, on its agent
        ref = ReferenceFile(agent_id=rig.agent.id, original_name="p.png", rel_path="p.png", mime="image/png",
                            size=10, uploaded_by="chat_draft")
        s.add(ref)
        await s.commit()
    mid = str(uuid.uuid4())
    r = await rig.send("look", mid, files=[str(ref.id)])
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "images_unsupported"
    assert await _row(rig.chat.id, mid) is None and rig.docker.calls == []
    async with _db() as s:
        assert (await s.get(ReferenceFile, ref.id)).uploaded_by == "chat_draft"


async def test_new_in_a_place_chat_opens_a_chat_with_a_place_of_its_own(rig):
    r = await rig.send("/new")
    assert r.status_code == 201, r.text
    async with _db() as s:
        fresh = await s.get(Chat, uuid.UUID(r.json()["newChat"]["id"]))
    assert fresh.place_id is not None and fresh.place_id != rig.place and fresh.core_since is not None
    assert rig.docker.calls == [] and rig.daemon.ops == [], "nothing of this chat's place is reached for it"


async def test_new_in_a_place_chat_whose_agent_can_have_none_now_opens_a_chat_without_one(rig):
    """Its runtime moved where no guard reaches: the new chat is made as in
    an agent's chat. (An agent is never sealed later: only when it is made.)
    The chat that has its place keeps it: it was asked once, when it was made."""
    async with _db() as s:
        runtime = await s.get(Runtime, rig.agent.runtime_id)
        runtime.endpoint = "https://models.example.com/v1"
        s.add(runtime)
        await s.commit()
    r = await rig.send("/new")
    assert r.status_code == 201, r.text
    async with _db() as s:
        fresh = await s.get(Chat, uuid.UUID(r.json()["newChat"]["id"]))
        this = await s.get(Chat, rig.chat.id)
    assert fresh.place_id is None and fresh.legacy_agent_id == rig.agent.id
    assert this.place_id == rig.place
