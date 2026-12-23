"""Try again after an attempt that has an entry: the second attempt waits in
the queue, and is asked after, until a turn of that attempt has begun. The
entry ``msg:<id>`` is the same for every attempt, so it cannot tell."""

from __future__ import annotations

import pytest
from sqlmodel import select

from app.models.chat_record import ChatEvent, ChatSentMessage, ChatSession
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, chat, daemon  # noqa: F401 — fixtures used by name
from tests.test_chat_messages_lost import note, nothing_asked_yet, older, seen  # noqa: F401
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]


async def entries(chat, *keys: tuple[str, str, dict]) -> None:  # noqa: F811
    """What the journal has read in: ``(source_key, kind, payload)``."""
    async with _db() as s:
        sess = ChatSession(chat_id=chat.id, native_session_id="n", writer="core")
        s.add(sess)
        await s.flush()
        for n, (key, kind, payload) in enumerate(keys, start=1):
            s.add(ChatEvent(chat_id=chat.id, session_id=sess.id, seq=n, rev=n, source_key=key, kind=kind, payload=payload))
        await s.commit()


async def second_attempt(state: str | None = "queued") -> None:
    async with _db() as s:
        row = (await s.exec(select(ChatSentMessage))).one()
        row.attempt, row.state, row.reason = 2, state, None
        await s.commit()


def first_turn() -> list[tuple[str, str, dict]]:
    return [(f"msg:{ID}", "message", {}), ("turn:t-1", "turn", {"message": ID, "attempt": 1})]


async def test_the_second_attempt_waits_beside_the_entry_of_the_first(chat, daemon, note):  # noqa: F811
    await chat.send("one")
    await entries(chat, *first_turn())
    assert await seen(chat) == [], "attempt 1 began: nothing waits"
    await second_attempt("queued")
    assert await seen(chat) == [(ID, "queued")], "attempt 2 has not begun: the entry is attempt 1's"


async def test_the_second_attempt_is_asked_after(chat, daemon, note):  # noqa: F811
    asked, real = [], daemon.delivery

    async def delivery(message_id):
        asked.append(message_id)
        return await real(message_id)

    daemon.delivery = delivery
    await chat.send("one")
    await entries(chat, *first_turn())
    await second_attempt("queued")
    await older()
    await seen(chat)
    assert asked == [ID]


async def test_a_lost_second_attempt_is_shown_as_lost(chat, daemon, note):  # noqa: F811
    await chat.send("one")
    await entries(chat, *first_turn())
    await second_attempt("lost")
    assert await seen(chat) == [(ID, "lost")]


async def test_the_second_attempt_leaves_the_queue_when_its_turn_begins(chat, daemon, note):  # noqa: F811
    await chat.send("one")
    await second_attempt("queued")
    await entries(chat, *first_turn(), ("turn:t-2", "turn", {"message": ID, "attempt": 2}))
    assert await seen(chat) == []


async def test_a_turn_of_another_message_or_an_older_attempt_does_not_count(chat, daemon, note):  # noqa: F811
    await chat.send("one")
    await second_attempt("queued")
    await entries(chat, *first_turn(), ("turn:t-9", "turn", {"message": "other", "attempt": 2}))
    assert await seen(chat) == [(ID, "queued")]


async def test_without_any_turn_written_the_second_attempt_is_not_held(chat, daemon, note):  # noqa: F811
    """An agent that writes no journal never has a turn: its absence says
    nothing, and a message that ran must not stand there as queued."""
    await chat.send("one")
    await entries(chat, (f"msg:{ID}", "message", {}))
    await second_attempt("queued")
    assert await seen(chat) == []


async def test_a_turn_of_a_later_attempt_that_has_ended_still_counts(chat, daemon, note):  # noqa: F811
    """A turn keeps ``message`` and ``attempt`` after its end: the message does
    not come back into the queue when the turn is over."""
    await chat.send("one")
    await second_attempt("queued")
    await entries(chat, *first_turn(), ("turn:t-2", "turn", {
        "message": ID, "attempt": 2, "status": "ended", "reason": "completed"}))
    assert await seen(chat) == []
