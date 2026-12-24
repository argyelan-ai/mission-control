"""A chat that begins in the chat core, with the real omp: created, its first
message, a step, a question, a Stop, read anew, the daemon started anew.
By hand: ``MC_REAL_OMP=1`` and Postgres (``test_chat_messages_real_omp.py``)."""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import uuid

import pytest
from sqlalchemy import text
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatSession
from app.routers import chat_commands
from app.services import agent_chat_input, chat_journals, chat_messages, chat_record
from app.services.chat_core import handover, words
from app.services.chat_record_import import import_all
from tests.chat_journal_kit import entries
from tests.test_chat_core_begins import count, strangers  # noqa: F401 — fixture used by name
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_messages_real_omp import Box, ToBox, _call
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [
    pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.throwaway_docker, pytest.mark.usefixtures("flag_on"),
    pytest.mark.skipif(not os.environ.get("MC_REAL_OMP"), reason="by hand: MC_REAL_OMP=1, needs the omp image"),
]


class WithMc(Box):
    """The box, and in it what MC says to the daemon about further chats."""

    def begin(self, how: str = "") -> None:
        self._background("python3 /box/mc_api.py")
        super().begin(how)

    def pins(self) -> dict[str, str]:
        out = self._exec("cd /tmp/pins 2>/dev/null && for f in *; do echo $f $(cat $f); done")
        return dict(line.split() for line in out.splitlines() if line.strip() and "*" not in line)

    def copy_sessions(self, to) -> None:
        to.mkdir(parents=True, exist_ok=True)
        tar = subprocess.run(["docker", "exec", "-u", "agent", self.name, "tar", "-C", "/tmp/box/.omp/profiles/mc-agent/agent/sessions",
                              "-cf", "-", "."], capture_output=True, check=False).stdout
        subprocess.run(["tar", "-xf", "-", "-C", str(to)], input=tar, check=True)


class Way(ToBox):
    def __init__(self, box, chat_id=None) -> None:
        super().__init__(box)
        self._chat_id = chat_id


@pytest.fixture
async def there(host_home, make_agent, client, monkeypatch):  # noqa: F811
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)
    async with _db() as s:
        await s.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
        await words._begin(s)
        await s.commit()
    box = WithMc()
    try:
        box.begin()
        for module in (agent_chat_input, chat_messages, chat_commands, chat_journals):
            monkeypatch.setattr(module, "transport_for", lambda _a, chat_id=None, **_k: Way(box, chat_id))

        async def confirms(_agent) -> bool:
            return (await Way(box).state()).get("messageIds") is True

        monkeypatch.setattr(chat_messages, "confirms_ids", confirms)
        agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
        yield There(box, agent, client, (await _user(role="admin"))[1], host_home / ".mc" / "agents" / "omp-a" / "omp-sessions")
    finally:
        box.remove()


class There:
    def __init__(self, box, agent, client, auth, root) -> None:
        self.box, self.agent, self.client, self.auth, self.root, self.id = box, agent, client, auth, root, None

    async def call(self, method, path, **kw):
        got = await self.client.request(method, f"/api/v1/chat-record/chats{path}", headers=self.auth, **kw)
        return got.status_code, got.json()

    async def sync(self) -> None:
        """What the files, the sweep and the ingester do on a live system.
        Today's import comes first, as the quicker one."""
        from app.services.chat_core import ingest

        self.box.copy_sessions(self.root)
        async with _db() as s:
            for chat_id, native in self.box.pins().items():
                chat = await s.get(Chat, uuid.UUID(chat_id))
                if chat.native_session_id is None:
                    await chat_record.pin_native_session(s, chat, native)
            await s.commit()
            assert not (await import_all(s)).errors
        for source in await chat_journals.sources():
            while await ingest.ingest(source):
                pass

    async def shown(self) -> list[dict]:
        await self.sync()
        status, page = await self.call("GET", f"/{self.id}/entries?limit=1000")
        assert status == 200
        self.state, self.rev = page["state"], page["rev"]
        return page["entries"]

    async def send(self, text_) -> str:
        message_id = str(uuid.uuid4())
        status, said = await self.call("POST", f"/{self.id}/messages", json={"messageId": message_id, "text": text_})
        assert status == 200, said
        return message_id

    async def until(self, message_id, word) -> dict:
        for _ in range(200):
            status, said = await self.call("GET", f"/{self.id}/messages/{message_id}")
            if status == 200 and said["delivery"]["state"] == word:
                return said["delivery"]
            await asyncio.sleep(0.2)
        raise AssertionError((said, self.box._exec("tail -5 /tmp/daemon.log")))


def texts(shown, role) -> list[str]:
    return [e["event"]["text"].strip() for e in shown if e["event"]["kind"] == "message" and e["event"].get("role") == role]


async def test_a_chat_begins_in_the_core_and_lives_there(there, strangers):  # noqa: F811
    status, chat = await there.call("POST", "", json={"agentId": str(there.agent.id), "title": "New", "core": True})
    assert (status, chat["core"]) == (201, True)
    there.id = chat["id"]
    assert await there.shown() == [] and there.state["paused"] is False

    # The first message, in the record while it is written too.
    began = time.monotonic()
    first = await there.send("This is the first message.")
    assert (await there.until(first, "ended"))["reason"] == "answered"
    shown = await there.shown()
    print("@@ first answer after", round(time.monotonic() - began, 1), "s;", [e["key"].split(":")[0] for e in shown])
    assert (texts(shown, "user"), texts(shown, "assistant")) == (["This is the first message."], ["First answer, written slowly on purpose."])
    user = next(e["event"] for e in shown if e["key"] == f"msg:{first}")
    assert user["record"] == "mc", "MC's own words, and the agent's program says the same"
    native = there.box.pins()[there.id]

    # A step.
    await there.until(await there.send(_call("bash", i="x", command="echo out-of-the-step")), "ended")
    step = next(e["event"] for e in await there.shown() if e["event"]["kind"] == "tool")
    assert step["status"] == "done" and "out-of-the-step" in step["result"]

    # A question, answered through the route of the new view.
    asks = await there.send("Please ask me two things.")
    for _ in range(100):
        if open_ := [e for e in await there.shown() if e["event"]["kind"] == "request" and e["event"]["status"] == "open"]:
            break
        await asyncio.sleep(0.2)
    assert there.state["requests"], there.state
    fields = open_[0]["event"]["schema"]["properties"]
    colour = next(k for k, f in fields.items() if "Red" in json.dumps(f))
    status, said = await there.call("POST", f"/{there.id}/requests/{open_[0]['key']}/answer", json={
        "action": "accept", "question": open_[0]["event"]["fingerprint"], "content": {colour: "Red", **{
            k: "Rex" for k in fields if k.startswith("q1")}}})
    assert status == 200, said
    await there.until(asks, "ended")
    answered = next(e["event"] for e in await there.shown() if e["key"] == open_[0]["key"])
    assert (answered["status"], answered["answer"][colour], answered["record"]) == ("answered", "Red", "mc")

    # A Stop.
    long = await there.send("Please say it as long text.")
    await there.until(long, "handed_over")
    await asyncio.sleep(1)
    status, _said = await there.call("POST", f"/{there.id}/cancel", json={"takeBack": [], "others": [], "stopId": str(uuid.uuid4())})
    assert status == 202 and (await there.until(long, "ended"))["reason"] == "cancelled"
    shown = await there.shown()
    assert [e["event"]["reason"] for e in shown if e["event"]["kind"] == "turn"][-1] == "cancelled"
    assert there.state["turn"]["status"] == "idle" or there.state["working"] is False, there.state["turn"]

    # Read anew, and nothing new.
    assert await there.shown() == shown
    status, page = await there.call("GET", f"/{there.id}/entries?after_rev={there.rev}")
    assert (page["entries"], page["reload"]) == ([], False)

    # The daemon is started anew: the same conversation goes on.
    there.box.kill()
    there.box.up()
    last = await there.send("This is the second message.")
    assert (await there.until(last, "ended"))["reason"] == "answered"
    after = await there.shown()
    assert there.box.pins() == {there.id: native} and [e["key"] for e in after[:len(shown)]] == [e["key"] for e in shown]
    assert texts(after, "assistant")[-1] == "Second answer."
    assert there.state["queue"] == [] and there.state["record"]["complete"] is True

    # Nobody else has written a word of it.
    assert [k for c, k in strangers if str(c) == there.id] == [] and len({e["key"] for e in after}) == len(after)
    async with _db() as s:
        assert {(await s.get(Chat, c)).agent_default for c, _ in strangers} <= {True}, "only the agent's own chat has today's rows"
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSession).where(ChatSession.chat_id == uuid.UUID(there.id)))).all()
        assert row.writer == "core" and row.last_error is None

    # The way back: today's view has all of it, and there again.
    await handover.take_back(uuid.UUID(there.id))
    await there.sync()
    back = [r["event"] for r in await entries(uuid.UUID(there.id))]
    assert [e["text"].strip() for e in back if e["kind"] == "message" and e["role"] == "user"] == texts(after, "user")
    print("@@ back", [(e["kind"], str(e.get("result") or e.get("text") or e.get("status") or "")[:30]) for e in back])
    assert any("out-of-the-step" in str(e.get("result")) for e in back if e["kind"] == "tool") and any(e["kind"] == "elicitation" for e in back)
    await handover.hand_over(uuid.UUID(there.id))
    assert [e["key"] for e in await there.shown()] == [e["key"] for e in after]


async def test_an_agent_whose_journal_is_off_is_refused(there):
    there.box.kill()
    there.box._background("sed 's/OMP_ACP_CHAT_JOURNAL=1/OMP_ACP_CHAT_JOURNAL=0/' /box/box.sh > /tmp/off.sh; sh /tmp/off.sh daemon")
    for _ in range(50):
        status, said = await there.call("POST", "", json={"agentId": str(there.agent.id), "core": True})
        if status != 503:
            break
        await asyncio.sleep(0.3)
    assert (status, said) == (409, {"detail": {"reason": "no_journal"}}) and await count(Chat) == 0


async def test_two_devices_send_the_first_message_at_once(there, strangers):  # noqa: F811
    """One conversation, both messages in it, each once and each answered.
    The ingester looks at the journal before MC knows whose it is, too."""
    _status, chat = await there.call("POST", "", json={"agentId": str(there.agent.id), "core": True})
    there.id = chat["id"]
    said = ["This is the first message.", "This is the second message."]
    ids = await asyncio.gather(*(there.send(x) for x in said))
    for message_id in ids:
        assert (await there.until(message_id, "ended"))["reason"] == "answered"

    there.box.copy_sessions(there.root)
    ours = [s for s in await chat_journals.sources() if s.native_session_id == there.box.pins()[there.id]]
    first = json.loads(ours[0].path.read_text().splitlines()[0])
    assert (len(ours), first["type"], first["chat"]) == (1, "opened", there.id), "the daemon names the chat"
    async with _db() as s:
        found = await chat_journals.whose(s, there.agent.id, ours[0].path)
        assert found.waits and await ours[0].bind(s) is None

    shown = await there.shown()
    assert sorted(texts(shown, "user")) == sorted(said) and len(texts(shown, "assistant")) == 2
    assert {e["key"] for e in shown if e["key"].startswith("msg:")} == {f"msg:{i}" for i in ids}
    assert len(there.box.pins()) == 1 and there.state["queue"] == [] and there.state["turn"]["status"] != "running"
    assert [k for c, k in strangers if str(c) == there.id] == []
