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

from app import database
from app.config import settings
from app.models.runtime import Runtime
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat, ChatSentMessage
from app.models.reference_file import ReferenceFile
from app.services import chat_attachment_shelf, chat_messages, chat_place, place_disk, places
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.utils import utcnow
from tests.place_fakes import IMAGE, IMAGE_ID, build, make_runtime, row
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
        #: what the prompt of one id meets: an exception, or the answer
        self.answers: dict[str, object] = {}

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
            if "refuse" in self.down:
                return {"ok": False, "error": "refused"}
            meets = self.answers.get(message_id)
            if isinstance(meets, BaseException):
                raise meets
            if isinstance(meets, dict):
                return meets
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
        if op == "withdraw" and self.delivered.get(message_id, {}).get("state") not in (None, "queued"):
            return {"ok": False, "error": "not_waiting", "delivery": self.delivered[message_id]}
        return {"ok": True}


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):
    return await make_rig(tmp_path, monkeypatch, make_agent, client)


async def make_rig(tmp_path, monkeypatch, make_agent, client, locks=None, redis=None):
    for key, value in (("chat_record_enabled", True), ("chat_core_mode", "on"), ("places_per_chat", True)):
        monkeypatch.setattr(settings, key, value, raising=False)
    monkeypatch.setattr(database, "async_session_maker", _db)
    manager, docker, states, guard, clock = build(tmp_path, locks=locks, redis=redis, enabled=lambda: settings.places_per_chat)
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
    user, auth = await _user("admin")
    url = f"/api/v1/chat-record/chats/{chat.id}"
    rig = type("Rig", (), {})()
    rig.manager, rig.docker, rig.daemon, rig.agent, rig.chat, rig.place, rig.auth, rig.url, rig.client = (
        manager, docker, daemon, agent, chat, place.id, auth, url, client)
    rig.states, rig.guard, rig.clock, rig.user, rig.runtime = states, guard, clock, user, runtime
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
        ref = ReferenceFile(place_id=rig.place, original_name="notes.txt", rel_path="n.txt", mime="text/plain",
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


@pytest.fixture(params=[
    (place_disk.HOST_LOW, {"status": "waiting", "reason": place_disk.HOST_LOW}),
    (place_disk.DOCKER_LOW, {"status": "waiting", "reason": place_disk.DOCKER_LOW}),
    (place_disk.UNKNOWN, {"status": "deferred", "reason": "disk_unknown"}),
])
def no_room(request):
    """What the disk check says, and what the send answers for it."""
    return request.param


async def test_a_message_kept_for_the_disk_goes_out_by_itself_once_there_is_room(rig, no_room):
    problem, said = no_room
    rig.manager._disk = lambda _path: problem
    mid = str(uuid.uuid4())
    r = await rig.send("wait for the disk", mid)
    assert r.status_code == 200, r.text
    assert r.json()["place"] == said
    assert r.json()["delivery"]["state"] == "accepted"
    assert (await _row(rig.chat.id, mid)).state is None
    assert (await row(rig.place)).state == "off"
    assert rig.daemon.prompts(mid) == []
    await rig.manager.hand_over_waiting()
    assert (await _row(rig.chat.id, mid)).state is None, "still waits: nothing is lost"
    assert rig.daemon.prompts(mid) == []
    rig.manager._disk = lambda _path: None
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts(mid) == [mid]
    assert (await _row(rig.chat.id, mid)).state == "queued"
    assert (await row(rig.place)).state == "on"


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


async def test_a_plain_stop_of_a_place_that_does_not_run_leaves_what_waits(rig):
    """As while it runs: a Stop without ``takeBack`` stops a turn, and none
    runs. What waits goes out as before."""
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    r = await rig.client.post(f"{rig.url}/cancel", json={}, headers=rig.auth)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "nothing_running", r.text
    row = await _row(rig.chat.id, mid)
    assert (row.state, row.reason) == (None, None), "nothing is touched"
    assert _started(rig) == [] and rig.daemon.ops == []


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


async def test_a_command_refused_for_the_disk_does_not_say_the_computers_are_busy(rig):
    rig.manager._disk = lambda _path: place_disk.HOST_LOW
    r = await rig.client.post(f"{rig.url}/mode", json={"mode": "default"}, headers=rig.auth)
    assert r.status_code == 409 and r.json()["detail"] == {"reason": "place_deferred"}
    assert (await row(rig.place)).state == "off"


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


async def test_a_picture_goes_out_like_any_file(rig):
    png = _png()
    up = await rig.client.post(f"{rig.url}/attachments", files={"file": ("p.png", png, "image/png")},
                               headers=rig.auth)
    assert up.status_code == 201, up.text
    file_id = up.json()["id"]
    async with _db() as s:
        ref = await s.get(ReferenceFile, uuid.UUID(file_id))
    assert (ref.place_id, ref.agent_id, ref.mime) == (rig.place, None, "image/png")
    mid = str(uuid.uuid4())
    r = await rig.send("look", mid, files=[file_id])
    assert r.status_code == 200 and r.json()["delivery"]["state"] == "queued", r.text
    assert (await _row(rig.chat.id, mid)).state == "queued"
    copy = rig.manager.folder(rig.place) / "work" / "attachments" / file_id / "p.png"
    assert copy.read_bytes() == png
    text = next(p["text"] for op, p in rig.daemon.ops if op == "prompt")
    assert text.splitlines()[0] == "look", text
    assert f'[Attachment: /workspace/attachments/{file_id}/p.png | name "p.png" | image/png | {len(png)} bytes | the file lies at this path and is readable]' in text
    state = (await rig.client.get(f"{rig.url}/entries", headers=rig.auth)).json()["state"]
    assert "image" in state["capabilities"]["attachments"] and "file" in state["capabilities"]["attachments"]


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


async def _stored_with(rig, mid: str, ref: ReferenceFile | None = None, state: str | None = None) -> None:
    """A message MC has taken and not handed over: one of a backend that
    died, or one MC took before it looked at the bytes."""
    files = [{"id": str(ref.id), "name": ref.original_name, "size": ref.size, "mime": ref.mime}] if ref else []
    async with _db() as s:
        s.add(ChatSentMessage(chat_id=rig.chat.id, message_id=mid, text="see", origin="operator", state=state,
                              reason="refused" if state else None, accepted_at=utcnow(), asked_at=utcnow(),
                              attachments=files))
        await s.commit()


# ── the order, and an earlier one nobody knows about ─────────────────────


async def test_an_earlier_message_with_no_known_end_is_never_overtaken(rig):
    """Its hand over failed for a reason nobody knows: the round ends there,
    and the message sent now waits with MC behind it."""
    for meets, reason in ((RuntimeError("something nobody expected"), "earlier_waiting"),
                          (AcpChatUnreachableError("no answer to this one"), "daemon_unreachable")):
        rig.daemon.answers.clear()
        earlier, later = str(uuid.uuid4()), str(uuid.uuid4())
        await _stored_with(rig, earlier)
        rig.daemon.answers[earlier] = meets
        r = await rig.send("later", later)
        assert r.status_code == 200, r.text
        assert r.json().get("place") == {"status": "deferred", "reason": reason}, (r.text, rig.daemon.ops)
        assert r.json()["delivery"]["state"] == "accepted"
        assert rig.daemon.prompts(later) == [], "never before the earlier one"
        assert (await _row(rig.chat.id, earlier)).state is None and (await _row(rig.chat.id, later)).state is None
        await rig.manager.hand_over_waiting()  # the worker meets the same: it stops there too
        assert rig.daemon.prompts(later) == []
        del rig.daemon.answers[earlier]
        await rig.manager.hand_over_waiting()
        assert rig.daemon.order[-2:] == [earlier, later], "both, in their order"


async def test_a_certain_no_for_an_earlier_message_lets_the_next_one_go(rig):
    earlier, later = str(uuid.uuid4()), str(uuid.uuid4())
    await _waiting(rig, earlier)
    rig.daemon.answers[earlier] = {"ok": False, "error": "refused"}
    r = await rig.send("later", later)
    assert r.status_code == 200 and "place" not in r.json(), r.text
    assert r.json()["delivery"]["state"] == "queued"
    gone = await _row(rig.chat.id, earlier)
    assert (gone.state, gone.reason) == ("lost", "refused"), "it can be sent again"
    assert rig.daemon.order == [later]


async def test_a_daemon_that_keeps_no_ids_gets_nothing_while_an_earlier_one_waits(rig):
    """The earlier one may have reached it before MC stopped: given again,
    it would run twice. So nothing goes out, and the person is told why."""
    earlier, later = str(uuid.uuid4()), str(uuid.uuid4())
    await _waiting(rig, earlier)
    rig.daemon.keeps_ids = False
    rig.daemon.answers[earlier] = AcpChatUnreachableError("never asked")  # a hand over would show here
    r = await rig.send("later", later)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "earlier_unproven", r.text
    assert await _row(rig.chat.id, later) is None, "nothing is stored"
    assert rig.daemon.prompts() == [] and (await _row(rig.chat.id, earlier)).state is None


async def test_a_daemon_that_keeps_no_ids_gets_only_the_message_sent(rig):
    """Sent again (``again``) with nothing earlier: that one goes, and what
    came after it stays with MC."""
    first, later = str(uuid.uuid4()), str(uuid.uuid4())
    r = await rig.send("first", first)
    assert r.status_code == 200, r.text
    async with _db() as s:
        stored = await chat_messages.find(s, rig.chat.id, first)
        stored.state, stored.reason = "lost", "refused"
        s.add(stored)
        await s.commit()
    rig.daemon.delivered.pop(first)
    await _stored_with(rig, later)
    rig.daemon.keeps_ids = False
    again = await rig.client.post(f"{rig.url}/messages/{first}/again", headers=rig.auth)
    assert again.status_code == 200, again.text
    assert again.json()["delivery"]["state"] == "queued"
    assert rig.daemon.prompts(later) == [] and (await _row(rig.chat.id, later)).state is None


# ── places switched off, a place that is gone ────────────────────────────


async def test_switched_off_what_waits_is_lost_and_can_be_taken_back(rig, monkeypatch):
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    monkeypatch.setattr(settings, "places_per_chat", False)
    await rig.manager.hand_over_waiting()
    stored = await _row(rig.chat.id, mid)
    assert (stored.state, stored.reason) == ("lost", "place_off")
    r = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert r.status_code == 200 and r.json()["text"] == "hi", r.text
    assert rig.daemon.ops == []


async def test_switched_off_a_hand_over_under_way_ends_first(rig, monkeypatch):
    """The round takes the place's lock: while a request holds it, nothing
    of that chat is touched, and the next round settles it."""
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    monkeypatch.setattr(settings, "places_per_chat", False)
    async with rig.manager._locks.place(rig.place, wait=True):
        await rig.manager.hand_over_waiting()
        assert (await _row(rig.chat.id, mid)).state is None
    await rig.manager.hand_over_waiting()
    assert (await _row(rig.chat.id, mid)).state == "lost"


async def test_what_waits_for_a_place_that_is_gone_is_lost(rig, monkeypatch):
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)

    async def no_row(place_id):
        return None

    monkeypatch.setattr(rig.manager, "_row", no_row)
    await rig.manager.hand_over_waiting()
    stored = await _row(rig.chat.id, mid)
    assert (stored.state, stored.reason) == ("lost", "place_failed")
    r = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert r.status_code == 200 and r.json()["text"] == "hi", r.text


async def test_a_send_to_a_place_that_is_gone_keeps_nothing(rig, monkeypatch):
    """404 says nothing was done: the message is not stored, and an attempt of
    "again" goes back to what it was."""
    lost = str(uuid.uuid4())
    await _stored_with(rig, lost, state="lost")

    async def no_row(place_id):
        return None

    monkeypatch.setattr(rig.manager, "_row", no_row)
    mid = str(uuid.uuid4())
    r = await rig.send("hi", mid)
    assert r.status_code == 404 and r.json()["detail"]["reason"] == "chat_gone", r.text
    assert await _row(rig.chat.id, mid) is None
    before = await _row(rig.chat.id, lost)
    again = await rig.client.post(f"{rig.url}/messages/{lost}/again", headers=rig.auth)
    assert again.status_code == 404 and again.json()["detail"]["reason"] == "chat_gone", again.text
    after = await _row(rig.chat.id, lost)
    assert (after.state, after.reason, after.attempt) == (before.state, before.reason, before.attempt)


# ── tried, and gone to sleep ─────────────────────────────────────────────


async def _tried_and_asleep(rig) -> str:
    """The prompt arrived and ran; its answer was lost (MC noted nothing),
    and the place went to sleep."""
    mid = str(uuid.uuid4())
    rig.daemon.down = {"prompt!"}
    r = await rig.send("ran already", mid)
    rig.daemon.down = set()
    assert r.status_code == 200 and r.json()["place"]["status"] == "deferred", r.text
    stored = await _row(rig.chat.id, mid)
    assert stored.state is None and stored.handed_at is not None
    assert (await rig.manager.turn_off(rig.place, operator=True)).status == "done"
    assert (await row(rig.place)).state == "off"
    return mid


async def test_a_tried_message_of_a_sleeping_place_is_not_taken_back_for_certain(rig):
    mid = await _tried_and_asleep(rig)
    r = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "outcome_unknown", r.text
    assert r.json()["detail"]["text"] == "ran already"
    assert (await _row(rig.chat.id, mid)).state is None, "it stays with MC"
    # The worker's next round asks the place: it has it, and it is never run twice.
    await rig.manager.hand_over_waiting()
    assert rig.daemon.order == [mid]
    assert (await _row(rig.chat.id, mid)).state == "queued"


async def test_a_stop_of_a_sleeping_place_keeps_what_was_tried(rig):
    tried = await _tried_and_asleep(rig)
    untried = str(uuid.uuid4())
    await _stored_with(rig, untried)
    r = await rig.client.post(f"{rig.url}/cancel", json={"takeBack": True}, headers=rig.auth)
    assert r.status_code == 202, r.text
    assert [m["messageId"] for m in r.json()["withdrawn"]] == [untried] and r.json()["kept"] == [tried]
    assert (await _row(rig.chat.id, tried)).state is None
    listed = await rig.client.post(f"{rig.url}/cancel", json={"takeBack": [], "others": [tried]}, headers=rig.auth)
    assert listed.status_code == 202 and listed.json()["kept"] == [tried] and listed.json()["lost"] == [], listed.text


async def test_a_daemon_that_keeps_no_ids_marks_it_tried_too(rig):
    rig.daemon.keeps_ids = False
    mid = await _tried_and_asleep(rig)
    assert (await _row(rig.chat.id, mid)).ids_confirmed is False
    r = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert r.status_code == 409 and r.json()["detail"]["reason"] == "outcome_unknown", r.text


async def test_again_is_a_new_attempt_not_tried_yet(rig):
    """``again`` clears ``handed_at``; an attempt that waits with MC is then taken
    back for certain while its place sleeps."""
    mid = str(uuid.uuid4())
    await _stored_with(rig, mid, state="lost")
    async with _db() as s:
        row = await chat_messages.find(s, rig.chat.id, mid)
        row.handed_at = utcnow()
        s.add(row)
        await s.commit()
    full = places.PLACE_LIMIT
    places.PLACE_LIMIT = 0
    try:
        r = await rig.client.post(f"{rig.url}/messages/{mid}/again", headers=rig.auth)
    finally:
        places.PLACE_LIMIT = full
    assert r.status_code == 200 and r.json()["place"]["status"] == "waiting", r.text
    assert (await _row(rig.chat.id, mid)).handed_at is None
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 200 and back.json()["text"] == "see", back.text


# ── tried, then lost without its daemon's word ───────────────────────────


async def test_tried_ran_its_note_lost_the_start_fails_sent_again_it_runs_once(rig):
    """Lost to a place that does not start, a tried message may have run:
    taking it back is never certain, sending it again stays possible, and its
    daemon answers the repeat as a duplicate."""
    mid = await _tried_and_asleep(rig)
    rig.docker.images.clear()
    await rig.manager.hand_over_waiting()  # the worker's start fails
    stored = await _row(rig.chat.id, mid)
    assert (stored.state, stored.reason) == ("lost", "place_failed") and stored.handed_at is not None
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 409 and back.json()["detail"]["reason"] == "outcome_unknown", back.text
    assert back.json()["detail"]["text"] == "ran already"
    assert (await _row(rig.chat.id, mid)).state == "lost", "not withdrawn: it can be sent again"
    rig.docker.images[IMAGE] = IMAGE_ID
    again = await rig.client.post(f"{rig.url}/messages/{mid}/again", headers=rig.auth)
    assert again.status_code == 200, again.text
    assert again.json()["delivery"]["state"] == "queued"
    assert rig.daemon.order == [mid], "it ran once"


async def test_a_tried_message_lost_to_places_switched_off_is_not_taken_back_for_certain(rig, monkeypatch):
    mid = await _tried_and_asleep(rig)
    monkeypatch.setattr(settings, "places_per_chat", False)
    await rig.manager.hand_over_waiting()
    assert ((await _row(rig.chat.id, mid)).state, (await _row(rig.chat.id, mid)).reason) == ("lost", "place_off")
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 409 and back.json()["detail"]["reason"] == "outcome_unknown", back.text
    # Seen and known: the operator may clear it away, as any outcome_unknown.
    gone = await rig.client.post(f"{rig.url}/messages/{mid}/dismiss", headers=rig.auth)
    assert gone.status_code == 200, gone.text
    assert (await _row(rig.chat.id, mid)).state == chat_messages.DISMISSED


async def test_a_tried_message_lost_to_a_silent_place_is_not_taken_back_for_certain(rig):
    """Its daemon got it and fell silent: it may have run."""
    mid = await _tried_and_asleep(rig)
    await chat_messages.lose_to_silence(rig.place, [mid])
    assert ((await _row(rig.chat.id, mid)).state, (await _row(rig.chat.id, mid)).reason) == ("lost", "place_silent")
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 409 and back.json()["detail"]["reason"] == "outcome_unknown", back.text


async def test_a_tried_message_its_daemon_refused_for_certain_is_taken_back(rig):
    """The reason counts: a certain "no" is ``lost`` with ``handed_at`` too."""
    mid = str(uuid.uuid4())
    await _waiting(rig, mid)
    rig.daemon.down = {"refuse"}
    await rig.manager.hand_over_waiting()
    rig.daemon.down = set()
    stored = await _row(rig.chat.id, mid)
    assert (stored.state, stored.reason) == ("lost", "refused") and stored.handed_at is not None
    assert (await rig.manager.turn_off(rig.place, operator=True)).status == "done"
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 200 and back.json()["text"] == "hi", back.text
    no = await rig.client.post(f"{rig.url}/messages/{mid}/dismiss", headers=rig.auth)
    assert no.status_code == 409 and no.json()["detail"]["reason"] == "unsupported", no.text


async def test_a_tried_message_lost_for_its_file_is_not_taken_back_for_certain(rig):
    """MC gave it up by itself (its file cannot go any more), after it was tried."""
    mid = await _tried_and_asleep(rig)
    async with _db() as s:
        stored = await chat_messages.find(s, rig.chat.id, mid)
        stored.state, stored.reason = "lost", "attachment_unknown"
        s.add(stored)
        await s.commit()
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 409 and back.json()["detail"]["reason"] == "outcome_unknown", back.text


async def test_a_tried_lost_message_of_a_running_place_asks_its_daemon(rig):
    """While the place runs, its daemon is asked, not MC's note: it ran it."""
    mid = await _tried_and_asleep(rig)
    rig.docker.images.clear()
    await rig.manager.hand_over_waiting()
    rig.docker.images[IMAGE] = IMAGE_ID
    assert (await rig.manager.ensure_on(rig.place)).status == "ready"
    rig.daemon.delivered[mid] = {"state": "ended", "reason": "answered", "attempt": 1}
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 409 and back.json()["detail"]["reason"] == "already_running", back.text
    assert ("delivery", {"messageId": mid}) in [(op, {"messageId": p.get("messageId")}) for op, p in rig.daemon.ops]


async def test_a_tried_lost_message_is_not_withdrawn_when_its_daemon_does_not_answer(rig):
    mid = await _tried_and_asleep(rig)
    rig.docker.images.clear()
    await rig.manager.hand_over_waiting()
    rig.docker.images[IMAGE] = IMAGE_ID
    assert (await rig.manager.ensure_on(rig.place)).status == "ready"
    rig.daemon.down = {"delivery", "withdraw"}
    back = await rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth)
    assert back.status_code == 503 and back.json()["detail"]["reason"] == "agent_unreachable", back.text
    assert (await _row(rig.chat.id, mid)).state == "lost"


# ── lost under the lock ──────────────────────────────────────────────────


async def test_after_a_failed_start_what_waits_is_lost_under_the_lock(rig, monkeypatch):
    """Else somebody who comes in between hears "accepted" of a message that
    is lost the next moment, and may even hand it over meanwhile."""
    held = []
    lose = chat_messages._lose_waiting

    async def watched(chat_id, reason):
        async with rig.manager._locks.place(rig.place, wait=False) as free:
            held.append(not free)
        await lose(chat_id, reason)

    monkeypatch.setattr(chat_messages, "_lose_waiting", watched)
    waited = str(uuid.uuid4())
    await _waiting(rig, waited)
    rig.docker.images.clear()
    await rig.manager.hand_over_waiting()  # the worker's start fails
    r = await rig.send()  # and a request's
    assert r.status_code == 200 and r.json()["place"]["status"] == "failed", r.text
    assert held == [True, True]
    assert (await _row(rig.chat.id, waited)).state == "lost"


# ── a picture, by its bytes ──────────────────────────────────────────────


async def _file(rig, tmp_path, monkeypatch, data: bytes, mime: str) -> ReferenceFile:
    root = tmp_path / "references"
    root.mkdir(exist_ok=True)
    monkeypatch.setattr(chat_attachment_shelf, "references_root", lambda: str(root))
    name = f"{uuid.uuid4().hex}.txt"
    (root / name).write_bytes(data)
    async with _db() as s:
        ref = ReferenceFile(place_id=rig.place, original_name="notes.txt", rel_path=name, mime=mime,
                            size=len(data), uploaded_by="chat_draft")
        s.add(ref)
        await s.commit()
    return ref


async def test_a_picture_under_another_type_goes_out_by_its_bytes(rig, tmp_path, monkeypatch):
    png = _png()
    ref = await _file(rig, tmp_path, monkeypatch, png, "text/plain")
    mid = str(uuid.uuid4())
    r = await rig.send("look", mid, files=[str(ref.id)])
    assert r.status_code == 200 and r.json()["delivery"]["state"] == "queued", r.text
    copy = rig.manager.folder(rig.place) / "work" / "attachments" / str(ref.id) / "notes.txt"
    assert copy.read_bytes() == png
    text = next(p["text"] for op, p in rig.daemon.ops if op == "prompt")
    assert f"/workspace/attachments/{ref.id}/notes.txt" in text and "text/plain" in text


async def test_again_sends_a_picture_too(rig, tmp_path, monkeypatch):
    png = _png()
    ref = await _file(rig, tmp_path, monkeypatch, png, "text/plain")
    mid = str(uuid.uuid4())
    await _stored_with(rig, mid, ref, state="lost")
    r = await rig.client.post(f"{rig.url}/messages/{mid}/again", headers=rig.auth)
    assert r.status_code == 200 and r.json()["delivery"]["state"] == "queued", r.text
    stored = await _row(rig.chat.id, mid)
    assert stored.state == "queued"
    assert rig.daemon.prompts() == [mid]
    copy = rig.manager.folder(rig.place) / "work" / "attachments" / str(ref.id) / "notes.txt"
    assert copy.read_bytes() == png


async def test_a_waiting_picture_goes_out_when_the_place_starts(rig):
    png = _png()
    up = await rig.client.post(f"{rig.url}/attachments", files={"file": ("p.png", png, "image/png")},
                               headers=rig.auth)
    assert up.status_code == 201, up.text
    file_id, mid = up.json()["id"], str(uuid.uuid4())
    full = places.PLACE_LIMIT
    places.PLACE_LIMIT = 0
    try:
        r = await rig.send("look", mid, files=[file_id])
    finally:
        places.PLACE_LIMIT = full
    assert r.status_code == 200 and r.json()["place"]["status"] == "waiting", r.text
    assert (await _row(rig.chat.id, mid)).state is None and rig.daemon.prompts() == []
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts() == [mid] and (await _row(rig.chat.id, mid)).state == "queued"
    copy = rig.manager.folder(rig.place) / "work" / "attachments" / file_id / "p.png"
    assert copy.read_bytes() == png


async def test_an_earlier_waiting_picture_is_handed_over_before_the_next(rig, tmp_path, monkeypatch):
    ref = await _file(rig, tmp_path, monkeypatch, _png(), "image/png")
    earlier, later = str(uuid.uuid4()), str(uuid.uuid4())
    await _stored_with(rig, earlier, ref)
    r = await rig.send("later", later)
    assert r.status_code == 200 and r.json()["delivery"]["state"] == "queued", r.text
    first = await _row(rig.chat.id, earlier)
    assert first.state == "queued"
    assert rig.daemon.order == [earlier, later]


async def test_a_file_that_is_no_picture_goes_out(rig, tmp_path, monkeypatch):
    """The bytes decide both ways: a text file filed as text goes."""
    ref = await _file(rig, tmp_path, monkeypatch, b"plain words", "text/plain")
    monkeypatch.setattr(chat_attachment_shelf, "_put", lambda shelf, ref: True)
    r = await rig.send("see", files=[str(ref.id)])
    assert r.status_code == 200 and r.json()["delivery"]["state"] == "queued", r.text


# ── a wait for the place's lock ends ─────────────────────────────────────


async def test_a_send_that_waits_too_long_stays_with_mc(rig, monkeypatch):
    """No queue among waiters (``place_locks``): a wait has an end, and the
    message is the worker's then."""
    await rig.send("wake up")
    monkeypatch.setattr(places, "REQUEST_WAIT_S", 0.3)
    mid = str(uuid.uuid4())
    async with rig.manager._locks.place(rig.place):
        r = await asyncio.wait_for(rig.send("later", mid), 5)
        assert r.status_code == 200, r.text
        assert r.json()["place"] == {"status": "deferred", "reason": "lock_wait"}
        assert r.json()["delivery"]["state"] == "accepted" and rig.daemon.prompts(mid) == []
        for path, body in (("open", {}), ("requests/req:el-0123456789ab/answer", {"action": "decline"}),
                           ("mode", {"mode": "default"})):
            said = await asyncio.wait_for(rig.client.post(f"{rig.url}/{path}", json=body, headers=rig.auth), 5)
            assert said.status_code == 409 and said.json()["detail"]["reason"] == "place_deferred", (path, said.text)
        back = await asyncio.wait_for(rig.client.delete(f"{rig.url}/messages/{mid}", headers=rig.auth), 5)
        assert back.status_code == 503 and back.json()["detail"]["reason"] == "agent_unreachable", back.text
        seen = await asyncio.wait_for(rig.client.post(f"{rig.url}/messages/{mid}/dismiss", headers=rig.auth), 5)
        assert seen.status_code == 503 and seen.json()["detail"]["reason"] == "agent_unreachable", seen.text
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts(mid) == [mid] and (await _row(rig.chat.id, mid)).state == "queued"


async def _post_and_leave(rig, path: str, body: dict, leave: asyncio.Event) -> list[dict]:
    """A request whose browser goes away once ``leave`` is set."""
    import json

    from app.main import app

    raw = json.dumps(body).encode()
    sent = {"body": False}

    async def receive():
        if not sent["body"]:
            sent["body"] = True
            return {"type": "http.request", "body": raw, "more_body": False}
        if leave.is_set():
            return {"type": "http.disconnect"}
        await leave.wait()
        return {"type": "http.disconnect"}

    said: list[dict] = []

    async def send(message):
        said.append(message)

    headers = [(k.lower().encode(), v.encode()) for k, v in {**rig.auth, "content-type": "application/json"}.items()]
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
             "path": path, "raw_path": path.encode(), "query_string": b"", "headers": headers,
             "client": ("127.0.0.1", 1), "server": ("test", 80), "root_path": ""}
    await app(scope, receive, send)
    return said


async def test_a_send_given_up_by_its_browser_stops_waiting(rig):
    await rig.send("wake up")
    mid, leave = str(uuid.uuid4()), asyncio.Event()
    async with rig.manager._locks.place(rig.place):
        call = asyncio.create_task(_post_and_leave(
            rig, f"{rig.url}/messages", {"messageId": mid, "text": "later", "attachments": []}, leave))
        for _ in range(200):
            if await _row(rig.chat.id, mid) is not None:
                break
            await asyncio.sleep(0.01)
        await asyncio.sleep(0.3)
        assert not call.done(), "it waits for the place"
        leave.set()
        said = await asyncio.wait_for(call, 2)  # long before REQUEST_WAIT_S
        assert said and said[0]["status"] == 200
        assert (await _row(rig.chat.id, mid)).state is None and rig.daemon.prompts(mid) == []
    await rig.manager.hand_over_waiting()
    assert rig.daemon.prompts(mid) == [mid]
