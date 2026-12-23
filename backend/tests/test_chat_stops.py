"""One tap on Stop is one stop, however often its request arrives
(``services/chat_stops.py``)."""
from __future__ import annotations

import asyncio
import uuid
from datetime import timedelta

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from app.models.chat_record import Chat, ChatSentMessage, ChatStop
from app.services import chat_messages, chat_record, chat_record_import, chat_stops
from app.services.acp_chat_transport import AcpChatUnreachableError
from tests.test_chat_core_read import _act
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, LATER, Died, _no, back, chat, daemon  # noqa: F401 — fixtures used by name
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]

TAP, NEXT = str(uuid.uuid4()), str(uuid.uuid4())
UNKNOWN = _no(503, "stop_unknown")


@pytest.fixture
def stop(chat, monkeypatch):  # noqa: F811
    monkeypatch.setattr(chat_stops, "LOOK_S", 0.01)

    async def _stop(tap: str | None = TAP, take_back: bool = True):
        body = {"takeBack": take_back} | ({"stopId": tap} if tap else {})
        return await asyncio.wait_for(chat.call("POST", "/cancel", json=body), 10)

    return _stop


async def stops() -> list[ChatStop]:
    async with _db() as s:
        return list((await s.exec(select(ChatStop))).all())


async def _older(by: timedelta) -> None:
    async with _db() as s:
        for row in (await s.exec(select(ChatStop))).all():
            row.at -= by
        await s.commit()


async def test_a_repeat_gets_the_first_answer_and_stops_nothing(chat, daemon, stop):  # noqa: F811
    daemon.busy = True
    long = "x" * 6000 + "END"
    await chat.send(long)
    first = await stop()
    assert first == (202, {"withdrawn": [back(long)], "kept": []})
    daemon.busy = True  # the next message has begun since
    for _ in range(2):
        assert await stop() == first
    assert len(daemon.stopped) == 1 and daemon.busy, "what began since still runs"
    assert (await stop(NEXT))[0] == 202 and len(daemon.stopped) == 2, "another tap is another stop"
    assert long not in str([r.answer for r in await stops()]), "the text stands in the message only"


async def test_mine_come_back_and_the_others_can_be_sent_again(chat, daemon):  # noqa: F811
    daemon.busy = True
    await chat.send("mine")
    await chat.send("another device's", LATER)
    body = {"takeBack": [ID, str(uuid.uuid4())], "stopId": TAP}
    first = await chat.call("POST", "/cancel", json=body)
    assert first == (202, {"withdrawn": [back("mine")], "kept": [], "lost": [LATER]})
    assert await chat.call("POST", "/cancel", json=body) == first and len(daemon.stopped) == 1, "the same answer, and no second stop"
    assert await chat.queue() == [(LATER, "lost", "another device's")]
    assert (await chat.ask(LATER))[1]["delivery"] == {"state": "lost", "attempt": 1, "reason": "cancelled"}
    status, said = await chat.again(LATER)
    assert (status, said["delivery"]["attempt"]) == (200, 2) and (await chat.queue())[0][1] != "lost"


async def test_what_was_written_after_the_press_is_left_alone(chat, daemon):  # noqa: F811
    daemon.busy, newer = True, str(uuid.uuid4())
    for text, message_id in (("mine", ID), ("another device's", LATER), ("after the press", newer)):
        await chat.send(text, message_id)
    body = {"takeBack": [ID], "others": [LATER], "stopId": TAP}
    said = await chat.call("POST", "/cancel", json=body)
    assert said == (202, {"withdrawn": [back("mine")], "kept": [], "lost": [LATER]})
    assert [(q[0], q[1]) for q in await chat.queue()] == [(LATER, "lost"), (newer, "queued")]
    assert await chat.call("POST", "/cancel", json=body) == said and len(daemon.stopped) == 1


LOCAL = "local-3365d15b0dcc"  # the journal's name for a message that came without an id


async def test_a_message_without_an_id_of_its_own_never_keeps_a_stop_from_stopping(chat, daemon):  # noqa: F811
    daemon.busy = True
    await chat.send("mine")
    daemon.ledger[LOCAL] = {"text": "without an id", "state": "queued", "attempt": 1}
    body = {"takeBack": [ID], "others": [LOCAL], "stopId": TAP}
    first = await chat.call("POST", "/cancel", json=body)
    assert first == (202, {"withdrawn": [back("mine")], "kept": [], "lost": [LOCAL]})
    assert daemon.stopped == [[ID]] and not daemon.busy
    assert await chat.call("POST", "/cancel", json=body) == first and len(daemon.stopped) == 1
    assert LOCAL not in str(await chat.queue()), "MC makes no message out of a name"


@pytest.mark.parametrize("which", ["takeBack", "others"])
@pytest.mark.parametrize("odd", ["not an id", "", "x" * 65, "../x", "\u0000", 7, None, True, {"a": 1}, [ID]], ids=repr)
async def test_an_entry_nobody_can_read_never_keeps_a_stop_from_stopping(chat, daemon, which, odd):  # noqa: F811
    daemon.busy = True
    await chat.send("mine")
    await chat.send("another device's", LATER)
    body = {"takeBack": [ID], "others": [LATER]}
    body[which] = [odd, *body[which]]
    assert await chat.call("POST", "/cancel", json=body) == (
        202, {"withdrawn": [back("mine")], "kept": [], "lost": [LATER], "ignored": 1})
    assert daemon.stopped == [[ID]]


async def test_nor_does_a_list_without_end(chat, daemon):  # noqa: F811
    """Two hundred count; twenty can wait."""
    daemon.busy = True
    await chat.send("mine")
    said = await chat.call("POST", "/cancel", json={"takeBack": [ID] * 5000, "others": [LATER.upper()] * 201})
    assert said == (202, {"withdrawn": [back("mine")], "kept": [], "lost": [], "ignored": 4801})
    assert len(daemon.stopped[0]) == 200


async def test_an_id_counts_however_it_is_written(chat, daemon):  # noqa: F811
    daemon.busy = True
    letters = "abcdefab-0000-4000-8000-00000000000a"
    await chat.send("mine", letters)
    said = (await chat.call("POST", "/cancel", json={"takeBack": [letters.upper()], "others": []}))[1]
    assert [m["messageId"] for m in said["withdrawn"]] == [letters]


async def test_todays_stop_leaves_what_is_sent_after_it_on_its_way(chat, daemon):  # noqa: F811
    """The program has not seen it yet, and it was written after the press."""
    daemon.busy, cancel, real = True, daemon.cancel, daemon.prompt
    under_way, arrives = asyncio.Event(), asyncio.Event()

    async def slow(*a, **k):
        under_way.set()
        await arrives.wait()
        return await real(*a, **k)

    sending = []

    async def then_somebody_writes(*a, **k):
        said = await cancel(*a, **k)
        sending.append(asyncio.create_task(chat.send("after the press")))
        await under_way.wait()
        return said

    daemon.prompt, daemon.cancel = slow, then_somebody_writes
    assert await chat.call("POST", "/cancel", json={"takeBack": True}) == (202, {"withdrawn": [], "kept": []})
    arrives.set()
    assert (await sending[0])[1]["delivery"]["state"] != "withdrawn" and daemon.ledger[ID]["state"] != "ended"


async def test_nothing_comes_back_when_none_is_mine(chat, daemon):  # noqa: F811
    daemon.busy = True
    await chat.send("another device's")
    assert await chat.call("POST", "/cancel", json={"takeBack": []}) == (202, {"withdrawn": [], "kept": [], "lost": [ID]})
    assert (await chat.back())[1]["text"] == "another device's", "thrown away, on any device"


async def test_a_stop_for_a_turn_that_is_over_touches_nothing(chat, daemon):  # noqa: F811
    daemon.busy = True
    await chat.send("waits")
    body = {"turn": "t-0", "takeBack": True, "stopId": TAP}
    for _ in range(2):
        assert await chat.call("POST", "/cancel", json=body) == _no(409, "turn_over")
    assert daemon.stopped == [] and daemon.busy and (await chat.queue())[0][1] == "queued"
    daemon.turn = "t-0"
    assert await chat.call("POST", "/cancel", json=body) == _no(409, "turn_over"), "the first answer, whatever runs now"
    assert (await chat.call("POST", "/cancel", json=body | {"stopId": NEXT}))[0] == 202 and daemon.stopped == [True]
    assert (await chat.call("POST", "/cancel", json={"turn": "t-0"})) == (202, {"withdrawn": [], "kept": []})


@pytest.mark.parametrize("turn, reason", [("t-0", "turn_over"), ("t-own", "turn_not_alone")])
async def test_the_lists_of_a_stop_count_when_there_is_nothing_to_stop(chat, daemon, turn, reason):  # noqa: F811
    daemon.busy, daemon.own, newer = True, "t-own", str(uuid.uuid4())
    for text, message_id in (("mine", ID), ("another device's", LATER), ("after the press", newer)):
        await chat.send(text, message_id)
    body = {"turn": turn, "takeBack": [ID], "others": [LATER], "stopId": TAP}
    first = await chat.call("POST", "/cancel", json=body)
    assert first == (200, {"stopped": False, "reason": reason, "withdrawn": [back("mine")], "kept": [], "lost": [LATER]})
    assert daemon.busy and daemon.stopped == [], "what runs now is left alone"
    assert [(q[0], q[1]) for q in await chat.queue()] == [(LATER, "lost"), (newer, "queued")]
    assert await chat.call("POST", "/cancel", json=body) == first, "the same answer and the same status"


async def test_an_older_image_touches_nothing_then_and_that_is_said(chat, daemon):  # noqa: F811
    daemon.busy = daemon.old_lists = True
    await chat.send("mine")
    assert await chat.call("POST", "/cancel", json={"turn": "t-0", "takeBack": [ID], "others": []}) == _no(409, "turn_over")
    assert (await chat.queue())[0][1] == "queued"


async def test_mine_that_arrives_before_mc_can_forbid_it_does_not_run(chat, daemon):  # noqa: F811
    daemon.busy, real, withdraw = True, daemon.prompt, daemon.withdraw
    under_way, arrives = asyncio.Event(), asyncio.Event()

    async def slow(*a, **k):
        under_way.set()  # MC has stored it
        await arrives.wait()
        return await real(*a, **k)

    async def later(message_id):
        arrives.set()
        await asyncio.sleep(0.05)
        return await withdraw(message_id)

    daemon.prompt, daemon.withdraw = slow, later
    sending = asyncio.create_task(chat.send("precious"))
    await under_way.wait()
    assert (await chat.call("POST", "/cancel", json={"takeBack": [ID], "others": []}))[0] == 202
    assert await sending == _no(409, "message_withdrawn") and daemon.ran == []
    assert (await chat.back()) == (200, back("precious"))


async def test_try_again_is_told_to_the_agent_as_that(chat, daemon):  # noqa: F811
    """Else the Stop that named it before would swallow it."""
    daemon.busy = True
    await chat.send("another device's")
    await chat.call("POST", "/cancel", json={"takeBack": [], "others": [ID]})
    daemon.ended_ahead[ID] = {"state": "lost", "reason": "cancelled"}
    assert (await chat.again())[1]["delivery"] == {"state": "queued", "attempt": 2}
    assert [s.get("again") for s in daemon.seen] == [None, True]


async def test_a_turn_that_is_not_alone_is_said(chat, daemon):  # noqa: F811
    daemon.busy, daemon.own = True, "t-own"
    assert await chat.call("POST", "/cancel", json={"turn": "t-own"}) == _no(409, "turn_not_alone") and daemon.busy


@pytest.mark.parametrize("take", [[], [ID], True])
async def test_the_answer_to_the_send_comes_after_the_stop(chat, daemon, take):  # noqa: F811
    """The program has the message and said "queued". Then somebody stops, and
    only then MC hears that word."""
    daemon.busy, real = True, daemon.prompt
    there, arrives = asyncio.Event(), asyncio.Event()

    async def slow(*a, **k):
        said = await real(*a, **k)
        there.set()
        await arrives.wait()
        return said

    daemon.prompt = slow
    sending = asyncio.create_task(chat.send("precious"))
    await there.wait()
    assert (await chat.call("POST", "/cancel", json={"takeBack": take}))[0] == 202
    arrives.set()
    await sending
    daemon.prompt = real
    if take:
        assert await chat.queue() == []
        return
    assert await chat.queue() == [(ID, "lost", "precious")]
    assert (await chat.again())[1]["delivery"]["attempt"] == 2
    assert (await chat.queue())[0][1] in ("queued", "starting"), "the next attempt is said"


async def test_only_the_same_attempt_stays_lost(chat, daemon):  # noqa: F811
    daemon.busy = True
    await chat.send("precious")
    assert (await chat.call("POST", "/cancel", json={"takeBack": []}))[1]["lost"] == [ID]
    for attempt, state in ((1, "lost"), (2, "queued")):
        await chat_messages._note(chat.id, ID, {"state": "queued", "attempt": attempt})
        assert (await chat.queue())[0][1] == state


async def test_an_image_that_cannot_stop_one_turn_stops_nothing(chat, daemon):  # noqa: F811
    daemon.busy, daemon.turn = True, None
    assert await chat.call("POST", "/cancel", json={"turn": "t-1"}) == _no(409, "unsupported") and daemon.busy


async def test_the_id_is_on_disk_before_the_agent_is_asked(chat, daemon, stop):  # noqa: F811
    seen, cancel = [], daemon.cancel

    async def look(*a, **k):
        seen.append([str(r.stop_id) for r in await stops()])
        return await cancel(*a, **k)

    daemon.cancel = look
    await stop()
    assert seen == [[TAP]]


@pytest.mark.postgres  # on SQLite all sessions share a connection: a reader's rollback takes the answer along
async def test_a_repeat_during_the_first_waits_for_its_answer(chat, daemon, stop):  # noqa: F811
    daemon.busy = True
    await chat.send("precious")
    gate, asked, cancel = asyncio.Event(), asyncio.Event(), daemon.cancel

    async def slow(*a, **k):
        asked.set()
        await gate.wait()
        return await cancel(*a, **k)

    daemon.cancel = slow
    first = asyncio.create_task(stop())
    await asyncio.wait_for(asked.wait(), 5)
    repeats = [asyncio.create_task(stop()) for _ in range(3)]
    await asyncio.sleep(0.1)
    assert not any(t.done() for t in repeats)
    gate.set()
    assert await asyncio.gather(first, *repeats) == [(202, {"withdrawn": [back("precious")], "kept": []})] * 4
    assert len(daemon.stopped) == 1


@pytest.mark.parametrize("dies", ["before the stop", "after the stop"])
async def test_mc_dies_in_between_and_the_repeat_is_honest(chat, daemon, stop, monkeypatch, dies):  # noqa: F811
    daemon.busy = True
    await chat.send("precious")

    async def die(*_a, **_k):
        raise Died

    with monkeypatch.context() as m:
        if dies == "before the stop":
            m.setattr(daemon, "cancel", die)
        else:
            m.setattr(chat_stops, "_keep", die)
        with pytest.raises(Died):
            await stop()
    daemon.busy = False
    await _older(timedelta(minutes=1))
    count = len(daemon.stopped)
    assert await stop() == await stop() == UNKNOWN and len(daemon.stopped) == count
    assert await chat.back() == (200, back("precious")), "the way of the spec from here"


async def test_a_repeat_right_after_mc_died_waits_and_then_says_so(chat, daemon, stop, monkeypatch):  # noqa: F811
    async def die(*_a, **_k):
        raise Died

    monkeypatch.setattr(chat_stops, "UNDER_WAY", timedelta(seconds=0.3))
    with monkeypatch.context() as m:
        m.setattr(daemon, "cancel", die)
        with pytest.raises(Died):
            await stop()
    assert await stop() == UNKNOWN


async def test_an_agent_that_does_not_answer_leaves_it_unknown(chat, daemon, stop):  # noqa: F811
    async def no_answer(*_a, **_k):
        raise AcpChatUnreachableError("timeout")

    cancel, daemon.cancel = daemon.cancel, no_answer
    assert await stop() == _no(503, "agent_unreachable")
    daemon.cancel = cancel
    await _older(timedelta(minutes=1))
    assert await stop() == UNKNOWN and daemon.stopped == []


async def test_a_certain_no_is_an_answer_too(chat, daemon, stop, monkeypatch):  # noqa: F811
    from app.services.chat_core import read

    async def idle(*_a, **_k):
        return {"canStop": "no"}

    monkeypatch.setattr(read, "state_of", idle)
    assert await stop() == _no(409, "nothing_running")
    daemon.busy = True
    assert await stop() == _no(409, "nothing_running") and daemon.stopped == [], "the late repeat stops nothing new"


async def test_a_text_that_has_no_other_place_is_kept(chat, daemon, stop):  # noqa: F811
    async def cancel(take_back=False):
        daemon.stopped.append(take_back)
        return {"ok": True, "withdrawn": [{"messageId": None, "text": "typed elsewhere"}, {"messageId": "old", "text": "b"}]}

    daemon.cancel = cancel
    first = await stop()
    assert [m["text"] for m in first[1]["withdrawn"]] == ["typed elsewhere", "b"]
    assert await stop() == first and len(daemon.stopped) == 1


async def test_what_was_cleared_since_does_not_come_back(chat, daemon, stop):  # noqa: F811
    daemon.busy = True
    for text, message_id in (("one", ID), ("two", LATER)):
        await chat.send(text, message_id)
    await stop()
    async with _db() as s:
        await s.delete((await s.exec(select(ChatSentMessage).where(ChatSentMessage.message_id == ID))).one())
        await s.commit()
    assert await stop() == (202, {"withdrawn": [back("two", LATER)], "kept": []})


async def test_nothing_is_stopped_when_the_id_cannot_be_stored(chat, daemon, stop, monkeypatch):  # noqa: F811
    async def gone(*_a):
        raise OperationalError("x", {}, Exception("gone"))

    monkeypatch.setattr(chat_stops, "_begin", gone)
    assert await stop() == _no(503, "not_stored") and daemon.stopped == []


async def test_an_answer_that_cannot_be_kept_is_given_all_the_same(chat, daemon, stop, monkeypatch):  # noqa: F811
    class Gone:
        def __call__(self):
            raise OperationalError("x", {}, Exception("gone"))

    keep, session = chat_stops._keep, chat_stops.database.async_session_maker

    async def away(*a):
        monkeypatch.setattr(chat_stops.database, "async_session_maker", Gone())
        await keep(*a)
        monkeypatch.setattr(chat_stops.database, "async_session_maker", session)

    monkeypatch.setattr(chat_stops, "_keep", away)
    assert (await stop())[0] == 202
    await _older(timedelta(minutes=1))
    assert await stop() == UNKNOWN


async def test_the_same_id_in_another_chat_is_another_stop(chat, daemon, stop):  # noqa: F811
    await stop()
    async with _db() as s:
        other = Chat(title="b", harness="omp", legacy_agent_id=chat.agent.id, native_session_id="n-2")
        s.add(other)
        await s.commit()
        other_id = other.id
    assert await chat_stops._begin(other_id, uuid.UUID(TAP)) is True


async def test_without_an_id_nothing_is_kept(chat, daemon, stop):  # noqa: F811
    assert (await stop(None))[0] == 202 and await stops() == []
    assert await stop("no uuid") == _no(422, "bad_request")


async def test_the_ids_go_after_a_day_and_with_the_chat(chat, daemon, stop, monkeypatch):  # noqa: F811
    await stop()
    await _older(timedelta(days=2))
    await stop(NEXT)
    await chat_record_import.ChatRecordSync().sweep_once()
    assert [str(r.stop_id) for r in await stops()] == [NEXT]
    async with _db() as s:
        (await s.get(Chat, chat.id)).agent_default = False
        await s.commit()
    await _act(chat.id, chat_record.delete_chat)
    await _act(chat.id, chat_record.purge_chat)
    assert await stops() == []


@pytest.mark.parametrize("with_id", [True, False])
async def test_the_database_dies_after_the_stop_and_the_texts_come_along(chat, daemon, monkeypatch, with_id):  # noqa: F811
    """They stand nowhere else: one was sent without an id."""
    daemon.busy = True
    await chat.send("one")
    daemon.ledger[None] = {"text": "typed in the old view", "state": "queued", "attempt": 1}
    find, cancel = chat_messages.find, daemon.cancel

    async def gone(*_a, **_k):
        raise OperationalError("x", {}, Exception("gone"))

    async def stops(**kw):
        monkeypatch.setattr(chat_messages, "find", gone)
        return await cancel(**kw)

    daemon.cancel = stops
    body = {"takeBack": True, **({"stopId": TAP} if with_id else {})}
    said = await chat.call("POST", "/cancel", json=body)
    texts = [back("one", origin=None), {**back("typed in the old view", origin=None), "messageId": None}]
    assert said == (503, {"detail": {"reason": "stop_unknown", "withdrawn": texts, "kept": []}})
    monkeypatch.setattr(chat_messages, "find", find)
    if with_id:
        assert await chat.call("POST", "/cancel", json=body) == said and len(daemon.stopped) == 1, "the repeat has them too"


async def test_the_database_dies_while_a_repeat_waits(chat, daemon, stop, monkeypatch):  # noqa: F811
    daemon.busy = True
    await stop()

    async def gone(*_a):
        raise OperationalError("x", {}, Exception("gone"))

    monkeypatch.setattr(chat_stops, "_answer_of_the_first", gone)
    assert await stop() == UNKNOWN, "the first one may well have reached the agent"


async def test_half_way_through_what_was_known_is_kept(chat, daemon, stop, monkeypatch):  # noqa: F811
    daemon.busy = True
    for text, message_id in (("one", ID), ("two", LATER)):
        await chat.send(text, message_id)
    find, asked = chat_messages.find, []

    async def dies_at_the_second(db, chat_id, message_id, **kw):
        asked.append(message_id)
        if len(asked) == 2:
            raise OperationalError("x", {}, Exception("gone"))
        return await find(db, chat_id, message_id, **kw)

    monkeypatch.setattr(chat_messages, "find", dies_at_the_second)
    status, said = await stop()
    assert (status, said["detail"]["withdrawn"]) == (503, [back("one"), back("two", LATER, origin=None)])
