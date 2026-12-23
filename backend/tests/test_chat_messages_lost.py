"""What became of a message stays known after the one who knew it is gone.

A chat whose program does not start gives its messages up; only its state
file says so (``chatsNotOpen``), and that note is gone as soon as the chat
opens. A message nobody asked about meanwhile would wait for ever in MC's
words. So MC asks the program about a message it has handed over and of
which nothing has a trace, and writes down what it says.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlmodel import select

from app.models.chat_record import Chat, ChatSentMessage
from app.services import acp_chat_transport, chat_messages
from app.services.chat_core import read, state
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, LATER, _set, chat, daemon  # noqa: F401 — fixtures used by name
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]

GIVEN_UP = {"since": "2026-12-23T12:00:00Z", "code": "chat_open_failed", "nextTry": None}


@pytest.fixture(autouse=True)
def nothing_asked_yet(monkeypatch):
    monkeypatch.setattr(read, "_asked", {})


@pytest.fixture
def note(monkeypatch, daemon):  # noqa: F811
    """What the program's state file says about the chat that does not open."""
    said: dict = {}

    def state_file(_agent):
        return {"messageIds": daemon.knows_ids, **({"chatsNotOpen": dict(said)} if said else {})}

    monkeypatch.setattr(acp_chat_transport, "read_acp_chat_state", state_file)
    return said


async def seen(chat) -> list[tuple[str, str]]:  # noqa: F811
    """The queue as the operator sees it, after whatever that look set off."""
    _s, body = await chat.call("GET", "/entries")
    await asyncio.gather(*chat_messages.LATER)
    return [(q["messageId"], q["state"]) for q in body["state"]["queue"]]


async def words_of(message_id: str) -> tuple[str | None, str | None, int]:
    async with _db() as s:
        row = (await s.exec(select(ChatSentMessage).where(ChatSentMessage.message_id == message_id))).one()
        return row.state, row.reason, row.attempt


def give_up(daemon) -> None:  # noqa: F811
    """What the program does with what waited when the chat does not open."""
    for row in daemon.ledger.values():
        row.update(state="lost", reason="restarted")


async def opened(chat, *waiting: str) -> None:  # noqa: F811
    """The chat has a journal now, and it knows only ``waiting``."""
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        facts = state.empty() | {"queue": [{"messageId": m, "state": "starting", "attempt": 2, "origin": "operator",
                                            "at": None, "text": "two"} for m in waiting]}
        row.state = state.merge([("s", facts)])
        await s.commit()


async def older(seconds: float = 120) -> None:
    async with _db() as s:
        for row in (await s.exec(select(ChatSentMessage))).all():
            row.asked_at -= timedelta(seconds=seconds)
        await s.commit()


async def test_a_message_the_program_gave_up_stays_lost_once_the_chat_opens(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    await chat.send("two", LATER)
    give_up(daemon)
    note[str(chat.id)] = GIVEN_UP
    assert await seen(chat) == [(ID, "lost"), (LATER, "lost")]
    note.clear()  # the program works again; the operator sends the second once more
    daemon.busy = False
    assert (await chat.again(LATER))[0] == 200 and daemon.ran == ["two"]
    await opened(chat, LATER)
    assert await seen(chat) == [(LATER, "starting"), (ID, "lost")]
    assert await words_of(ID) == ("lost", "restarted", 1), "written down, not only shown"
    assert (await chat.again(ID))[0] == 200 and daemon.ran == ["two", "one"], "and it can be sent again"


async def test_what_nobody_looked_at_meanwhile_is_asked_after(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    await chat.send("two", LATER)
    give_up(daemon)  # nobody had the chat open while the note stood
    daemon.busy = False
    assert (await chat.again(LATER))[0] == 200
    await opened(chat, LATER)
    await older()
    await seen(chat)
    assert await seen(chat) == [(LATER, "starting"), (ID, "lost")]


async def test_a_daemon_that_ended_while_it_tried(chat, daemon, note):  # noqa: F811
    """The next one says the chat is given up, and knows the messages as lost."""
    daemon.busy = True
    await chat.send("one")
    daemon.restart()
    note[str(chat.id)] = GIVEN_UP
    await seen(chat)
    note.clear()
    assert await words_of(ID) == ("lost", "restarted", 1)


async def test_asked_while_it_was_tried_and_again_when_it_is_given_up(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    await older()
    await seen(chat)  # a long outage: asked after, and it waits
    assert await words_of(ID) == ("queued", None, 1)
    give_up(daemon)
    note[str(chat.id)] = GIVEN_UP
    await seen(chat)
    assert await words_of(ID) == ("lost", "restarted", 1)


async def test_what_still_waits_is_never_called_lost(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    await opened(chat)
    await older(3600)
    assert await seen(chat) == [(ID, "queued")]
    assert await seen(chat) == [(ID, "queued")] and await words_of(ID) == ("queued", None, 1)


async def test_a_stale_note_does_not_end_the_attempt_that_opens_the_chat(chat, daemon, note):  # noqa: F811
    """The note still stands for a moment after the message that opens the
    chat anew: the program is asked, and its word counts."""
    daemon.busy = True
    await chat.send("one")
    give_up(daemon)
    daemon.busy = False
    assert (await chat.again())[0] == 200
    note[str(chat.id)] = GIVEN_UP
    await seen(chat)
    assert await words_of(ID) == ("handed_over", None, 2)


async def test_asked_once_however_often_it_is_read(chat, daemon, note):  # noqa: F811
    asked = []
    real = daemon.delivery

    async def delivery(message_id):
        asked.append(message_id)
        return await real(message_id)

    daemon.delivery = delivery
    daemon.busy = True
    await chat.send("one")
    await opened(chat)
    await older()
    for _ in range(5):
        await seen(chat)
    assert asked == [ID]


async def test_a_message_just_handed_over_is_not_asked_after(chat, daemon, note):  # noqa: F811
    asked = []
    daemon.delivery = lambda m: asked.append(m)  # never awaited if never asked
    daemon.busy = True
    await chat.send("one")
    await opened(chat)
    await seen(chat)
    assert asked == []


async def test_first_asked_after_twenty_seconds_then_once_a_minute(chat, daemon, note):  # noqa: F811
    asked = []
    real = daemon.delivery

    async def delivery(message_id):
        asked.append(message_id)
        return await real(message_id)

    def later(seconds):  # what was asked, as if it was asked that long ago
        for key in read._asked:
            read._asked[key] -= seconds

    daemon.delivery = delivery
    daemon.busy = True
    await chat.send("one")
    await opened(chat)
    await older(17)
    await seen(chat)
    assert asked == [], "17 s without a trace is not yet asked"
    await older(4)
    await seen(chat)
    assert asked == [ID], "21 s is"
    later(30)
    await seen(chat)
    assert asked == [ID], "not again half a minute later"
    later(31)
    await seen(chat)
    assert asked == [ID, ID], "again a minute later"


async def test_over_two_minutes_it_is_asked_twice(chat, daemon, note, monkeypatch):  # noqa: F811
    """Read every 5 s for two minutes, as a watched chat is: one ask at 20 s,
    one at 80 s, and no more; a long opening costs one look a minute."""
    asked = []
    real = daemon.delivery

    async def delivery(message_id):
        asked.append(message_id)
        return await real(message_id)

    clock = [1000.0]
    monkeypatch.setattr(read.time, "monotonic", lambda: clock[0])
    daemon.delivery = delivery
    daemon.busy = True
    await chat.send("one")
    await opened(chat)
    for _ in range(24):
        clock[0] += 5
        await older(5)
        await seen(chat)
    assert asked == [ID, ID]


async def test_after_a_move_the_same_program_is_asked_and_its_book_counts(chat, daemon, note, monkeypatch):  # noqa: F811
    """A move of the chat into the core's record changes no program: the
    same one is asked, with the record of what it was given (``ledger``).
    A message it was handed before the move and that MC noted as waiting
    is still waiting after it, and "Try again" runs nothing."""
    import inspect

    from app.config import settings
    from app.models.chat_record import ChatSession
    from app.services.chat_core import handover, write
    from app.utils import utcnow

    assert not any(word in inspect.getsource(handover) for word in ("acp_chat", "transport", "chat_messages")), \
        "the move talks to no program"
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    asked, real = [], daemon.delivery

    async def delivery(message_id):
        asked.append(message_id)
        return await real(message_id)

    daemon.delivery = delivery
    daemon.busy = True
    await chat.send("one")
    assert (await words_of(ID))[0] == "queued"
    async with _db() as s:  # what the move writes (handover._move)
        (await s.get(Chat, chat.id)).core_since = utcnow()
        for row in (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).all():
            row.writer = write.CORE
        await s.commit()
    await opened(chat)
    await older(3600)
    assert await seen(chat) == [(ID, "queued")] and asked == [ID], "asked, after the move"
    assert await words_of(ID) == ("queued", None, 1), "the program's book, never lost"
    await chat.again()
    assert daemon.ran == [], "nothing runs twice"
