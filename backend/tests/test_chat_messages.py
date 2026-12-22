"""Sending to a chat (ADR-117 §5, docs/specs/chat-commands.md): MC has the
words first, one id is one message, and whatever dies in between, nothing is
sent twice and nothing is lost without a word.

``Daemon`` keeps the promises of the chat daemon's delivery ledger
(``docker/omp-bridge/acp_chat_delivery.py``).
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from app import database
from app.config import settings
from app.models.activity import ActivityEvent
from app.models.chat_record import Chat, ChatEvent, ChatSentMessage, ChatSession
from app.models.reference_file import ReferenceFile
from app.routers import chat_commands
from app.services import acp_chat_chats, agent_chat_input, chat_messages, chat_record, reference_cleanup
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.services.chat_core import state
from tests.test_chat_core_read import BASE, _act, _user
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]


class Died(Exception):
    """A process is gone; nothing after this line runs."""


class Daemon:
    def __init__(self) -> None:
        self.ledger: dict[str, dict] = {}
        self.ran: list[str] = []
        self.seen: list[dict] = []
        self.busy = False
        self.knows_ids = True
        #: Where it dies: "before" / "after" the message is on its disk.
        self.dies: str | None = None
        self.down = False
        self.refuses: str | None = None
        self.stopped: list[bool] = []

    def restart(self) -> None:
        self.down, self.dies = False, None
        for row in self.ledger.values():
            if row["state"] == "queued":
                row.update(state="lost", reason="restarted")
            elif row["state"] == "handed_over":
                row.update(state="ended", reason="interrupted")

    def _up(self) -> None:
        if self.down:
            raise AcpChatUnreachableError("socket unreachable")

    async def prompt(self, text, mode=None, origin=None, context=None, message_id=None):
        self._up()
        self.seen.append({"text": text, "origin": origin, "id": message_id})
        if self.refuses:
            return {"ok": False, "error": self.refuses}
        if self.dies == "before":
            self.down = True
            raise AcpChatUnreachableError("timeout")
        if not self.knows_ids or message_id is None:
            self.ran.append(text)
            return {"ok": True, "turn": 1}
        known = self.ledger.get(message_id)
        if known and known.get("reason") == "withdrawn":
            return {"ok": False, "error": "message_withdrawn", "delivery": self._said(message_id)}
        if known and known["text"] != text:
            return {"ok": False, "error": "message_id_conflict"}
        again = known and (known["state"] == "lost" or known["state"] == "ended"
                           and known["reason"] not in ("answered", "cancelled", "withdrawn", "empty_turn"))
        if known and not again:
            return {"ok": True, "duplicate": True, "messageId": message_id, "delivery": self._said(message_id)}
        self.ledger[message_id] = {"text": text, "attempt": known["attempt"] + 1 if known else 1,
                                   "state": "queued" if self.busy else "handed_over"}
        if self.dies == "after":
            self.down = True
            raise AcpChatUnreachableError("timeout")
        if not self.busy:
            self.ran.append(text)
        return {"ok": True, "messageId": message_id, "delivery": self._said(message_id)}

    def _said(self, message_id):
        return {k: v for k, v in self.ledger[message_id].items() if k != "text"}

    async def delivery(self, message_id):
        self._up()
        if not self.knows_ids:
            return {"ok": False, "error": "unknown_op"}
        if message_id not in self.ledger:
            return {"ok": False, "error": "message_unknown", "certain": True}
        return {"ok": True, "delivery": self._said(message_id)}

    async def withdraw(self, message_id):
        self._up()
        if not self.knows_ids:
            return {"ok": False, "error": "unknown_op"}
        row = self.ledger.setdefault(message_id, {"text": None, "state": "lost", "attempt": 1})
        if row.get("reason") != "withdrawn":
            if row["state"] not in ("queued", "lost"):
                return {"ok": False, "error": "not_waiting" if row["state"] == "ended" else "already_running",
                        "delivery": self._said(message_id)}
            row.update(state="ended", reason="withdrawn")
        return {"ok": True, "text": row["text"], "delivery": self._said(message_id)}

    async def state(self):
        self._up()
        return {"ok": True, "busy": self.busy, "queue": [r for r in self.ledger.values() if r["state"] == "queued"]}

    async def cancel(self, take_back=False):
        self._up()
        self.stopped.append(take_back)
        self.busy = False
        out = []
        for message_id, row in self.ledger.items():
            if take_back and self.knows_ids and row["state"] == "queued":
                row.update(state="ended", reason="withdrawn")
                out.append({"messageId": message_id, "text": row["text"]})
        return {"ok": True, **({"withdrawn": out} if take_back and self.knows_ids else {})}


@pytest.fixture
def daemon(monkeypatch) -> Daemon:
    d = Daemon()
    monkeypatch.setattr(database, "async_session_maker", _db)
    for module in (agent_chat_input, chat_messages, chat_commands):
        monkeypatch.setattr(module, "transport_for", lambda _a, **_k: d)
    commands = {"commands": []}
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: commands)
    return d


@pytest.fixture
async def chat(make_agent, daemon, client):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    user, auth = await _user(role="admin")
    async with _db() as s:
        row = Chat(title="own", harness="omp", legacy_agent_id=agent.id, agent_default=True)
        s.add(row)
        await s.commit()
        chat_id = row.id

    async def call(method: str, path: str, **kw):
        got = await client.request(method, f"{BASE}/{chat_id}{path}", headers=auth, **kw)
        return got.status_code, got.json()

    async def send(text="hello", message_id=None, attachments=()):
        body = {"messageId": message_id or ID, "text": text, "attachments": [str(a) for a in attachments]}
        return await call("POST", "/messages", json=body)

    async def ask(message_id=None):
        return await call("GET", f"/messages/{message_id or ID}")

    async def back(message_id=None):
        return await call("DELETE", f"/messages/{message_id or ID}")

    async def again(message_id=None):
        return await call("POST", f"/messages/{message_id or ID}/again")

    async def stop():
        return await call("POST", "/cancel", json={"takeBack": True})

    async def queue():
        async with _db() as s:
            row = await s.get(Chat, chat_id)
            if row.state is None:
                row.state = state.merge([("s", state.empty())])
                await s.commit()
        _s, body = await call("GET", "/entries")
        return [(q["messageId"], q["state"], q["text"]) for q in body["state"]["queue"]]

    return SimpleNamespace(id=chat_id, agent=agent, user=user, send=send, ask=ask, back=back, again=again, stop=stop,
                           queue=queue, call=call)


ID = "11111111-1111-4111-8111-111111111111"
LATER = "22222222-2222-4222-8222-222222222222"


async def rows() -> list[ChatSentMessage]:
    async with _db() as s:
        return list((await s.exec(select(ChatSentMessage).order_by(ChatSentMessage.accepted_at))).all())


def words(status: str, attempt: int = 1, **more) -> dict:
    return {"state": status, "attempt": attempt, **more}


ACCEPTED = (200, {"messageId": ID, "delivery": words("accepted")})


async def a_while_later() -> None:
    async with _db() as s:
        for row in (await s.exec(select(ChatSentMessage))).all():
            row.asked_at -= timedelta(minutes=5)
        await s.commit()


def _no(status: int, reason: str) -> tuple:
    return status, {"detail": {"reason": reason}}


# ── Send ─────────────────────────────────────────────────────────────────


async def test_mc_has_the_words_before_anything_leaves(chat, daemon, monkeypatch):
    there = []
    prompt = daemon.prompt

    async def look(*a, **k):
        there.extend(await rows())
        return await prompt(*a, **k)

    daemon.prompt = look
    said = await chat.send("  hello\nthere ")
    assert said == (200, {"messageId": ID, "duplicate": False, "delivery": {"state": "handed_over", "attempt": 1}})
    assert [(r.text, r.origin, r.user_id, r.state) for r in there] == [("  hello\nthere ", "operator", chat.user.id, None)]
    assert daemon.seen == [{"text": "hello\nthere", "origin": "operator", "id": ID}]
    assert [(r.state, r.attempt) for r in await rows()] == [("handed_over", 1)]


async def test_one_id_is_one_message(chat, daemon):
    await chat.send()
    status, said = await chat.send()
    assert (status, said["duplicate"]) == (200, True) and daemon.ran == ["hello"] and len(await rows()) == 1
    assert await chat.send("other words") == _no(409, "message_id_conflict")
    assert await chat.send(attachments=[uuid.uuid4()]) == _no(422, "attachment_unknown")
    assert daemon.ran == ["hello"] and (await rows())[0].text == "hello"


async def test_files_travel_by_their_id_and_only_those_of_this_place(chat, daemon, make_agent):
    other = await make_agent(name="O", slug="o", harness="omp")
    async with _db() as s:
        mine = [ReferenceFile(agent_id=chat.agent.id, rel_path=f"a/{n}", original_name=n, size=3, mime="image/png")
                for n in ("b.png", "a.png")]
        theirs = ReferenceFile(agent_id=other.id, rel_path="o/x", original_name="x", size=1)
        s.add_all([*mine, theirs])
        await s.commit()
        ids, foreign = [m.id for m in mine], theirs.id
    assert await chat.send(attachments=[foreign]) == _no(422, "attachment_unknown") and await rows() == []
    assert (await chat.send("see", attachments=ids))[0] == 200
    lines = daemon.seen[0]["text"].split("\n")
    assert lines[0] == "see" and [x.rsplit("/", 1)[1] for x in lines[1:]] == ["b.png]", "a.png]"]
    row = (await rows())[0]
    assert row.text == "see" and [a["name"] for a in row.attachments] == ["b.png", "a.png"]
    assert set(row.attachments[0]) == {"id", "name", "size", "mime"}, "no path"
    assert (await chat.send("", LATER, attachments=ids[:1]))[0] == 200, "a file alone is a message"


@pytest.mark.parametrize("text, reason", [("  \n", "empty"), ("x" * 20_001, "too_long"), ("a\x00b", "bad_text"),
                                          ("/plugin install x", "install_blocked")])
async def test_what_is_never_taken(chat, daemon, text, reason):
    assert await chat.send(text) == _no(422, reason)
    assert await rows() == [] and daemon.seen == []
    assert await chat.ask() == _no(404, "message_unknown")


@pytest.mark.parametrize("error, wanted", [("queue_full", (409, "queue_full")), ("not_recorded", (409, "agent_refused")),
                                           ("message_id_conflict", (409, "message_id_conflict"))])
async def test_a_no_of_the_agent_leaves_nothing_behind(chat, daemon, error, wanted):
    daemon.refuses = error
    assert await chat.send() == _no(*wanted)
    assert await rows() == [] and await chat.queue() == []
    daemon.refuses = None
    assert (await chat.send())[0] == 200 and daemon.ran == ["hello"]


async def test_a_no_to_the_second_attempt_does_not_undo_the_first(chat, daemon):
    daemon.busy = True
    await chat.send()
    daemon.restart()
    daemon.refuses = "queue_full"
    assert await chat.again() == _no(409, "queue_full") and len(await rows()) == 1
    daemon.refuses = None
    assert (await chat.ask())[1]["delivery"]["state"] == "lost"


# ── Something dies ───────────────────────────────────────────────────────


async def test_the_database_dies_while_storing(chat, daemon, monkeypatch):
    class Broken:
        async def __aenter__(self):
            raise OperationalError("x", {}, Exception("gone"))

        async def __aexit__(self, *_a):
            return None

    monkeypatch.setattr(chat_messages.database, "async_session_maker", Broken)
    assert await chat.send() == _no(503, "not_stored")
    assert daemon.seen == [], "nothing leaves that MC does not have"


async def test_mc_dies_before_it_hands_over(chat, daemon, monkeypatch):
    async def die(*_a, **_k):
        raise Died

    hand_over = chat_messages._hand_over
    monkeypatch.setattr(chat_messages, "_hand_over", die)
    with pytest.raises(Died):
        await chat.send()
    assert await chat.ask() == ACCEPTED, "it could still be on its way"
    assert await chat.queue() == [(ID, "accepted", "hello")]
    await a_while_later()
    assert await chat.queue() == [(ID, "accepted", "hello")], "nobody has asked: unknown stays unknown"
    assert (await chat.ask())[1]["delivery"] == {"state": "lost", "attempt": 1, "reason": "not_handed_over"}
    assert daemon.ran == [], "never sent on its own"
    assert await chat.queue() == [(ID, "lost", "hello")]
    monkeypatch.setattr(chat_messages, "_hand_over", hand_over)
    assert (await chat.again())[1]["duplicate"] is False and daemon.ran == ["hello"]


@pytest.mark.parametrize("dies, busy, then, ran", [
    ("before", False, {"state": "lost", "attempt": 1, "reason": "not_handed_over"}, 0),
    ("after", True, {"state": "lost", "attempt": 1, "reason": "restarted"}, 0),
    ("after", False, {"state": "ended", "attempt": 1, "reason": "interrupted"}, 0)])
async def test_the_daemon_dies(chat, daemon, dies, busy, then, ran):
    daemon.dies, daemon.busy = dies, busy
    assert await chat.send() == _no(503, "agent_unreachable")
    assert await chat.ask() == _no(503, "agent_unreachable"), "nobody can say anything now"
    assert len(await rows()) == 1
    daemon.restart()
    await a_while_later()
    assert (await chat.ask())[1]["delivery"] == then and len(daemon.ran) == ran
    daemon.busy = False
    status, said = await chat.again()
    assert (status, said["duplicate"]) == (200, False) and daemon.ran == ["hello"]


async def test_mc_dies_before_it_notes_the_answer(chat, daemon, monkeypatch):
    async def die(*_a, **_k):
        raise Died

    note = chat_messages._note
    monkeypatch.setattr(chat_messages, "_note", die)
    with pytest.raises(Died):
        await chat.send()
    assert (await rows())[0].state is None and daemon.ran == ["hello"]
    monkeypatch.setattr(chat_messages, "_note", note)
    await a_while_later()
    assert (await chat.ask())[1]["delivery"] == {"state": "handed_over", "attempt": 1}
    assert (await chat.send())[1]["duplicate"] is True and daemon.ran == ["hello"]


async def test_the_database_dies_before_the_answer_is_noted(chat, daemon, monkeypatch):
    maker, calls = database.async_session_maker, []

    def broken_after_the_first():
        calls.append(1)
        if daemon.ran:
            raise OperationalError("x", {}, Exception("gone"))
        return maker()

    monkeypatch.setattr(database, "async_session_maker", broken_after_the_first)
    status, said = await chat.send()
    assert (status, said["delivery"]["state"]) == (200, "handed_over"), "it was sent, so that is the answer"
    monkeypatch.setattr(database, "async_session_maker", maker)
    assert (await chat.ask())[1]["delivery"]["state"] == "handed_over"


async def test_a_daemon_that_is_not_sure_is_not_quoted_as_sure(chat, daemon):
    daemon.dies = "before"
    await chat.send()
    daemon.restart()
    await a_while_later()
    for answer in ({"error": "message_unknown", "certain": False}, {"error": "chat_opening"}, {"error": "not_started"}):
        async def unsure(_id, _said=answer):
            return {"ok": False, **_said}

        daemon.delivery = daemon.withdraw = unsure
        assert await chat.ask() == ACCEPTED
        assert await chat.back() == _no(503, "agent_unreachable")


# ── An agent that knows no ids ───────────────────────────────────────────


async def test_where_nobody_else_can_tell_a_repeat_mc_does(chat, daemon):
    daemon.knows_ids = False
    accepted = {"messageId": ID, "delivery": words("accepted")}
    assert await chat.send() == (200, accepted | {"duplicate": False})
    assert await chat.send() == (200, accepted | {"duplicate": True})
    assert await chat.again() == (200, accepted | {"duplicate": True})
    assert await chat.send("other words") == _no(409, "message_id_conflict"), "nobody else would notice"
    assert daemon.ran == ["hello"]
    assert await chat.ask() == (200, accepted)
    assert await chat.back() == _no(409, "unsupported")
    assert await chat.stop() == (202, {"withdrawn": [], "kept": []}) and daemon.stopped == [True], "it stops all the same"


# ── Try again ────────────────────────────────────────────────────────────


async def test_again_uses_mcs_words_whatever_the_client_still_has(chat, daemon):
    long = "x" * 6000 + "END"
    daemon.busy = True
    await chat.send(long)
    daemon.restart()
    daemon.busy = False
    assert (await chat.again())[1] == {"messageId": ID, "duplicate": False, "delivery": words("handed_over", 2)}
    assert daemon.ran == [long]
    assert (await chat.again())[1]["duplicate"] is True and daemon.ran == [long]
    assert await chat.again(LATER) == _no(404, "message_unknown")


async def test_again_after_the_turn_broke_off_but_not_after_it_was_done(chat, daemon):
    await chat.send()
    for reason, ran in (("answered", 1), ("cancelled", 1), ("empty_turn", 1), ("stop_incomplete", 1), ("interrupted", 2)):
        daemon.ledger[ID] |= {"state": "ended", "reason": reason}
        async with _db() as s:
            (await s.exec(select(ChatSentMessage))).one().state = "handed_over"
            await s.commit()
        await chat.ask()
        assert (await chat.again())[1]["duplicate"] is (ran == 1) and len(daemon.ran) == ran, reason


async def test_again_with_a_file_that_is_gone(chat, daemon):
    async with _db() as s:
        ref = ReferenceFile(agent_id=chat.agent.id, rel_path="a/x", original_name="x", size=1)
        s.add(ref)
        await s.commit()
        ref_id = ref.id
    daemon.busy = True
    await chat.send("see", attachments=[ref_id])
    daemon.restart()
    async with _db() as s:
        await s.delete(await s.get(ReferenceFile, ref_id))
        await s.commit()
    assert await chat.again() == _no(422, "attachment_unknown") and daemon.ran == []


# ── Take back ────────────────────────────────────────────────────────────


def back(text: str, message_id: str = "", attachments=()) -> dict:
    return {"messageId": message_id or ID, "text": text, "attachments": list(attachments)}


async def test_the_whole_text_comes_back_as_often_as_it_is_asked_for(chat, daemon):
    long = "x" * 6000 + "END"
    daemon.busy = True
    await chat.send(long)
    assert await chat.queue() == [(ID, "queued", long[:4000])]
    for _ in range(3):
        assert await chat.back() == (200, back(long))
    assert await chat.queue() == []
    assert await chat.send(long) == await chat.again() == _no(409, "message_withdrawn")
    assert (await chat.ask())[1]["delivery"] == words("withdrawn") and daemon.ran == []


async def test_what_the_agent_has_stays(chat, daemon):
    await chat.send()
    for status in ("starting", "handed_over", "ended"):
        daemon.ledger[ID] |= {"state": status, **({"reason": "answered"} if status == "ended" else {})}
        assert await chat.back() == _no(409, "already_running")
    daemon.down = True
    assert await chat.back() == _no(503, "agent_unreachable")


async def test_a_withdrawal_that_was_not_written_is_none(chat, daemon):
    daemon.busy = True
    await chat.send()

    async def full(_id):
        return {"ok": False, "error": "not_recorded"}

    daemon.withdraw = full
    assert await chat.back() == _no(409, "agent_refused") and await chat.queue() == [(ID, "queued", "hello")]


async def test_a_request_that_arrives_after_it_was_thrown_away_surprises_nobody(chat, daemon):
    assert await chat.back() == (200, back("")) and daemon.seen == []
    assert await chat.send() == _no(409, "message_withdrawn")
    assert await chat.again() == _no(409, "message_withdrawn")
    assert await chat.back() == (200, back("")) and await chat.queue() == []
    assert (await chat.ask())[1]["delivery"] == words("withdrawn") and daemon.ran == []


async def test_taken_back_while_it_is_on_its_way_to_the_agent(chat, daemon):
    """Between "stored" and "handed over": the daemon refuses it on arrival."""
    prompt, got = daemon.prompt, []

    async def slow(*a, **k):
        got.append(await chat.back())
        return await prompt(*a, **k)

    daemon.prompt = slow
    assert await chat.send("precious") == _no(409, "message_withdrawn")
    assert got == [(200, back("precious"))] and daemon.ran == [] and len(await rows()) == 1


# ── Stop ─────────────────────────────────────────────────────────────────


async def test_stop_and_all_that_waits_comes_back_whole_to_one_of_two(chat, daemon):
    long = "y" * 6000 + "END"
    daemon.busy = True
    await chat.send(long)
    await chat.send("two", LATER)
    assert await chat.stop() == (202, {"withdrawn": [back(long), back("two", LATER)], "kept": []})
    assert await chat.queue() == [] and daemon.ran == []
    assert await chat.stop() in ((202, {"withdrawn": [], "kept": []}), _no(409, "nothing_running"))
    assert await chat.back(LATER) == (200, back("two", LATER)), "a lost answer is no lost text"


async def test_stop_takes_back_what_the_agent_has_not_even_seen(chat, daemon, monkeypatch):
    async def die(*_a, **_k):
        raise Died

    monkeypatch.setattr(chat_messages, "_hand_over", die)
    with pytest.raises(Died):
        await chat.send("precious")
    assert await chat.stop() == (202, {"withdrawn": [back("precious")], "kept": []})
    assert daemon.ledger[ID]["reason"] == "withdrawn", "when it arrives it is refused"


async def test_nothing_runs_but_something_waits(chat, daemon):
    await chat.queue()  # the state is known, and it says that nothing works
    daemon.busy = True
    await chat.send("one")
    daemon.busy = False
    assert await chat.stop() == (202, {"withdrawn": [back("one")], "kept": []})
    assert await chat.stop() == _no(409, "nothing_running")


async def test_something_waits_that_only_mc_knows_of(chat, daemon, monkeypatch):
    """Neither the state nor the daemon has heard of it, and it must not run
    after a Stop."""
    async def die(*_a, **_k):
        raise Died

    monkeypatch.setattr(chat_messages, "_hand_over", die)
    with pytest.raises(Died):
        await chat.send("precious")
    await chat.queue()
    assert await chat.stop() == (202, {"withdrawn": [back("precious")], "kept": []})


async def test_a_late_word_does_not_undo_a_withdrawal(chat, daemon, monkeypatch):
    """The answer to the send is noted after somebody took it back."""
    daemon.busy = True
    note, held = chat_messages._note, []

    async def later(*a):
        held.append(a)

    monkeypatch.setattr(chat_messages, "_note", later)
    await chat.send()
    monkeypatch.setattr(chat_messages, "_note", note)
    await chat.back()
    await note(*held[0])
    assert (await rows())[0].state == "withdrawn"


async def test_mc_dies_after_the_stop_before_it_notes_what_came_back(chat, daemon, monkeypatch):
    daemon.busy = True
    await chat.send("precious")

    async def die(*_a, **_k):
        raise Died

    note = chat_messages._note
    monkeypatch.setattr(chat_messages, "_note", die)
    with pytest.raises(Died):
        await chat.stop()
    monkeypatch.setattr(chat_messages, "_note", note)
    assert await chat.queue() == [(ID, "queued", "precious")], "no device has the text, so it is still shown"
    assert await chat.back() == (200, back("precious")) and await chat.queue() == [] and daemon.ran == []


async def test_stop_works_when_taking_back_does_not(chat, daemon):
    daemon.busy = True
    await chat.send("one")

    async def old(take_back=False):
        return {"ok": True}

    daemon.cancel = old
    assert await chat.stop() == (202, {"withdrawn": [], "kept": [ID]}), "stopped, and honest about the rest"
    assert await chat.queue() == [(ID, "queued", "one")]


async def test_what_could_not_be_taken_back_is_named_and_stays_visible(chat, daemon, monkeypatch):
    daemon.busy = True
    await chat.send("one")
    await chat.send("two", LATER)
    cancel = daemon.cancel

    async def disk_full(take_back=False):
        row = daemon.ledger.pop(ID)
        said = await cancel(take_back)
        daemon.ledger[ID] = row
        return said | {"kept": [ID]}

    daemon.cancel = disk_full
    assert await chat.stop() == (202, {"withdrawn": [back("two", LATER)], "kept": [ID]})
    assert await chat.queue() == [(ID, "queued", "one")]


@pytest.mark.parametrize("error", ["not_started", "chat_opening"])
async def test_a_daemon_that_is_not_open_has_not_said_no(chat, daemon, error):
    daemon.refuses = error
    assert await chat.send() == _no(503, "agent_unreachable")
    assert len(await rows()) == 1 and await chat.queue() == [(ID, "accepted", "hello")]


async def test_what_came_by_agent_comes_back_with_the_agents_text(chat, daemon):
    daemon.busy = True
    daemon.ledger["old"] = {"text": "typed in the old view", "state": "queued", "attempt": 1}
    assert (await chat.stop())[1] == {"withdrawn": [back("typed in the old view", "old")], "kept": []}


# ── /new ─────────────────────────────────────────────────────────────────


async def test_new_opens_one_chat_however_often_it_is_sent(chat, daemon):
    status, said = await chat.send("/new")
    assert status == 201 and said["newChat"]["id"] != str(chat.id) and daemon.seen == []
    assert set(said) == {"messageId", "duplicate", "newChat"}
    again = await chat.send("/new")
    assert again[0] == 201 and again[1]["newChat"]["id"] == said["newChat"]["id"] and again[1]["duplicate"] is True
    async with _db() as s:
        assert len((await s.exec(select(Chat))).all()) == 2
        event = (await s.exec(select(ActivityEvent))).one()
    assert event.detail["new_chat_id"] == said["newChat"]["id"] and event.detail["actor"] == "operator"
    assert await chat.queue() == [], "it is no message that waits"


async def test_new_never_ends_this_conversation_instead(chat, daemon, monkeypatch):
    monkeypatch.setattr(acp_chat_chats, "further_chats_supported", lambda _a: False)
    assert await chat.send("/new") == _no(409, "unsupported") and daemon.seen == [] and await rows() == []


# ── The queue ────────────────────────────────────────────────────────────


async def test_a_message_is_in_the_queue_until_it_is_an_entry_and_never_in_neither(chat, daemon):
    daemon.busy = True
    await chat.send("one")
    await chat.send("two", LATER)
    assert await chat.queue() == [(ID, "queued", "one"), (LATER, "queued", "two")]
    async with _db() as s:  # the journal tells it now, in the place's words
        row = await s.get(Chat, chat.id)
        facts = state.empty() | {"queue": [{"messageId": ID, "state": "queued", "attempt": 1, "origin": "operator",
                                            "at": None, "text": "one [Anhang: /x]"}]}
        row.state = state.merge([("s", facts)])
        await s.commit()
    assert await chat.queue() == [(ID, "queued", "one"), (LATER, "queued", "two")]
    async with _db() as s:  # its turn begins
        row = await s.get(Chat, chat.id)
        row.state = state.merge([("s", state.empty())])
        sess = ChatSession(chat_id=chat.id, native_session_id="n", writer="core")
        s.add(sess)
        await s.flush()
        s.add(ChatEvent(chat_id=chat.id, session_id=sess.id, seq=1, rev=1, source_key=f"msg:{ID}", kind="message", payload={}))
        await s.commit()
    assert await chat.queue() == [(LATER, "queued", "two")]


async def test_the_document_is_there_as_soon_as_mc_holds_a_message_and_claims_nothing_else(chat, daemon):
    async def doc():
        return (await chat.call("GET", "/entries"))[1]["state"]

    assert await doc() is None
    await chat.send("one")
    known = await doc()
    assert [q["text"] for q in known["queue"]] == ["one"]
    assert (known["working"], known["canStop"], known["turn"], known["background"], known["adapter"]["alive"]) == (
        "unknown", "unknown", {"status": "unknown", "turns": []}, None, "unknown")
    assert (known["context"], known["lastStop"], known["mode"], known["model"]["confirmed"]) == (None, None, None, None)
    assert known["capabilities"]["messageIds"] is True


async def test_the_queue_carries_the_files(chat, daemon):
    async with _db() as s:
        ref = ReferenceFile(agent_id=chat.agent.id, rel_path="a/x", original_name="x.png", size=1, mime="image/png")
        s.add(ref)
        await s.commit()
        ref_id = ref.id
    daemon.busy = True
    await chat.send("", attachments=[ref_id])
    file = {"id": str(ref_id), "name": "x.png", "size": 1, "mime": "image/png"}
    assert (await chat.call("GET", "/entries"))[1]["state"]["queue"][0]["attachments"] == [file]
    assert await chat.back() == (200, back("", attachments=[file]))


async def test_open_clients_hear_of_a_message_when_it_is_taken(chat, monkeypatch):
    from app.services.chat_core import signal

    woken = []

    async def publish(ids):
        woken.extend(ids)

    async def die(*_a, **_k):
        raise Died

    monkeypatch.setattr(signal, "_publish", publish)
    monkeypatch.setattr(chat_messages, "_hand_over", die)
    with pytest.raises(Died):
        await chat.send()
    await asyncio.sleep(0)
    assert woken == [chat.id], "before anybody knows what becomes of it"


# ── The ways by agent ────────────────────────────────────────────────────


async def test_with_the_core_off_the_old_way_is_what_it_was(chat, daemon):
    assert settings.chat_core_mode == "off"
    await agent_chat_input.send_text(chat.agent, "typed", origin="operator")
    assert daemon.seen == [{"text": "typed", "origin": "operator", "id": None}] and await rows() == []


async def test_with_the_core_on_the_old_ways_leave_mcs_words_too(chat, daemon, monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    assert await agent_chat_input.send_text(chat.agent, "typed", origin="operator") is None, "same answer as ever"
    said = await agent_chat_input.send_text(chat.agent, "with id", origin="odd", message_id=ID)
    assert said.message_id == ID
    kept = await rows()
    assert [(r.text, r.origin, r.state) for r in kept] == [("typed", "operator", "handed_over"), ("with id", None, "handed_over")]
    assert [s["id"] for s in daemon.seen] == [r.message_id for r in kept]
    daemon.refuses = "busy"
    with pytest.raises(agent_chat_input.AgentBusyError):
        await agent_chat_input.send_text(chat.agent, "no")
    assert len(await rows()) == 2


async def test_the_old_way_does_not_fail_over_the_new_record(chat, daemon, monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")

    def gone():
        raise OperationalError("x", {}, Exception("gone"))

    monkeypatch.setattr(chat_messages.database, "async_session_maker", gone)
    await agent_chat_input.send_text(chat.agent, "typed", origin="operator")
    assert daemon.ran == ["typed"]


# ── Gone for good ────────────────────────────────────────────────────────


async def _file(tmp_path, agent_id, uploaded_by: str, days: float, name: str) -> uuid.UUID:
    path = tmp_path / ".mc" / "references" / "a" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    async with _db() as s:
        ref = ReferenceFile(agent_id=agent_id, rel_path=f"a/{name}", original_name=name, size=1, uploaded_by=uploaded_by,
                            created_at=chat_messages.utcnow() - timedelta(days=days))
        s.add(ref)
        await s.commit()
        return ref.id


async def test_only_a_file_that_was_never_sent_goes_after_a_day(chat, daemon, tmp_path, monkeypatch):
    """Nothing of today's view may go: it keeps no list of what it has sent."""
    from app.services.chat_record_import import UNSENT_FILES_KEPT

    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    assert settings.chat_core_mode == "off"
    await _file(tmp_path, chat.agent.id, "chat", 400, "old-view-sent-long-ago")
    await _file(tmp_path, chat.agent.id, "slack", 400, "slack")
    await _file(tmp_path, chat.agent.id, "chat-draft", 0.9, "young")
    unsent = await _file(tmp_path, chat.agent.id, "chat-draft", 1.1, "unsent")
    named = await _file(tmp_path, chat.agent.id, "chat-draft", 1.1, "named")
    assert (await chat.send("see", attachments=[named]))[0] == 200
    async with _db() as s:
        assert await reference_cleanup.delete_unsent_chat_files(s, before=chat_messages.utcnow() - UNSENT_FILES_KEPT) == 1
    left = {p.name for p in (tmp_path / ".mc" / "references" / "a").iterdir()}
    assert left == {"old-view-sent-long-ago", "slack", "young", "named"}
    assert await chat.send("see", LATER, attachments=[unsent]) == _no(422, "attachment_unknown")


async def test_the_two_ways_to_upload_leave_different_marks(chat, client, tmp_path, monkeypatch):
    """The proof on the real routes: what today's view uploads is never a draft."""
    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    _u, auth = await _user(role="admin")
    old = await client.post(f"/api/v1/agents/{chat.agent.id}/chat/attachment", headers=auth, files={"file": ("o.txt", b"o")})
    new = await chat.call("POST", "/attachments", files={"file": ("n.txt", b"n")})
    assert (old.status_code, new[0]) == (201, 201)
    async with _db() as s:
        for ref in (await s.exec(select(ReferenceFile))).all():
            ref.created_at -= timedelta(days=400)
        await s.commit()
        assert {r.original_name: r.uploaded_by for r in (await s.exec(select(ReferenceFile))).all()} == {
            "o.txt": "chat", "n.txt": "chat-draft"}
        await reference_cleanup.delete_unsent_chat_files(s, before=chat_messages.utcnow())
        assert [r.original_name for r in (await s.exec(select(ReferenceFile))).all()] == ["o.txt"]


async def test_a_purge_takes_the_words_along(chat, daemon):
    async with _db() as s:
        more = Chat(title="m", harness="omp", legacy_agent_id=chat.agent.id, native_session_id="n-1")
        s.add(more)
        await s.flush()
        s.add(ChatSentMessage(chat_id=more.id, message_id=ID, text="secret", accepted_at=chat_messages.utcnow(),
                          asked_at=chat_messages.utcnow()))
        await s.commit()
        more_id = more.id
    await _act(more_id, chat_record.delete_chat)
    await _act(more_id, chat_record.purge_chat)
    assert await rows() == []
