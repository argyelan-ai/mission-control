"""What the program's word does not settle yet: a Try again that is under
way, a word whose entry is not read in, a journal that knows a message its
program has forgotten, and a program that no longer knows what it queued."""

from __future__ import annotations

import asyncio

import pytest

from app.models.chat_record import Chat
from app.services import chat_messages
from app.services.chat_core import read, state
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, chat, daemon  # noqa: F401 — fixtures used by name
from tests.test_chat_messages_lost import give_up, note, nothing_asked_yet, older, opened, seen, words_of  # noqa: F401
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]


async def in_journal(chat, attempt: int) -> None:  # noqa: F811
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        row.state = state.merge([("s", state.empty() | {"queue": [
            {"messageId": ID, "state": "starting", "attempt": attempt, "origin": "operator", "at": None, "text": "one"}]})])
        await s.commit()


async def test_an_old_attempts_word_does_not_overwrite_the_attempt_under_way(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    give_up(daemon)  # the program knows attempt 1 as lost
    await opened(chat)
    real, gate, there = daemon.prompt, asyncio.Event(), asyncio.Event()

    async def prompt(*a, **k):
        there.set()
        await gate.wait()
        return await real(*a, **k)

    daemon.prompt = prompt
    press = asyncio.create_task(chat.again())
    await there.wait()  # attempt 2 is on its way, the program has not heard
    assert await words_of(ID) == (None, None, 2)
    await older(30)
    read._asked.clear()
    await seen(chat)
    assert await words_of(ID) == (None, None, 2), "the word about attempt 1 says nothing of attempt 2"
    gate.set()
    await press


async def test_a_finished_message_without_an_entry_is_not_shown_as_starting(chat, daemon, note):  # noqa: F811
    """An ended message whose entry never comes (no journal, an agent of
    another kind, a chat from before the journal) must not stand in the queue
    for ever: nothing in MC tells whether its entry is still on its way."""
    daemon.busy = True
    for i, message_id in enumerate((ID, "22222222-2222-4222-8222-222222222222")):
        await chat.send(f"m{i}", message_id)
    await opened(chat)
    await older()
    for row in daemon.ledger.values():
        row.update(state="ended", reason="answered")
    await seen(chat)  # asks, and the words are written down
    assert await words_of(ID) == ("ended", "answered", 1)
    assert await seen(chat) == []


async def test_a_message_the_journal_knows_and_its_program_forgot_is_asked_after(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    await in_journal(chat, 1)
    daemon.restart()
    give_up(daemon)  # the new program knows it as lost
    await older(3600)
    await seen(chat)
    assert await words_of(ID) == ("lost", "restarted", 1)
    assert await seen(chat) == [(ID, "lost")]


async def test_the_journal_s_newer_attempt_is_not_called_lost(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    give_up(daemon)
    await in_journal(chat, 2)
    await older(3600)
    await seen(chat)
    assert await seen(chat) == [(ID, "starting")]


async def test_a_message_that_was_queued_and_the_program_forgot_is_lost(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    await opened(chat)
    assert await words_of(ID) == ("queued", None, 1)
    await older(3600)
    daemon.ledger.clear()
    await seen(chat)
    assert await words_of(ID) == ("lost", "not_handed_over", 1)
    assert await seen(chat) == [(ID, "lost")]


async def test_a_queued_message_of_a_program_that_began_keeping_ids_later_is_not_lost(chat, daemon, note):  # noqa: F811
    daemon.busy = True
    await chat.send("one")
    await opened(chat)
    await older(3600)
    daemon.ledger.clear()
    daemon.knows_ids = False
    daemon.knows_ids = True  # an image that keeps ids since now
    await seen(chat)
    assert await words_of(ID) == ("queued", None, 1)
