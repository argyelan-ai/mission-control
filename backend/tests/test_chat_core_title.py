"""What a chat is called (chat_core/title.py)."""
from __future__ import annotations

import pytest

from app import database
from app.config import settings
from app.models.agent import Agent
from app.models.chat_record import Chat
from app.services import chat_record
from app.services.chat_core import read, title
from app.utils import utcnow
from tests.chat_journal_kit import core_chat
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on")]


@pytest.mark.parametrize("text, name", [
    ("Look at the logs", "Look at the logs"),
    ("  Look\n\n at   the logs\n", "Look at the logs"),
    ("# Plan\n\n- [ ] **bold** and *thin* and `code`", "Plan bold and thin and code"),
    ("> 1. quoted ~~gone~~", "quoted gone"),
    ("See [the page](https://example.org/a) and ![a picture](x.png)", "See the page and a picture"),
    ("```python\nprint(1)\n```\nWhat does this do?", "print(1) What does this do?"),
    ("| a | b |\n|---|---|\nWhy?", "| a | b | Why?"),
    ("Fix this\n[Anhang: shot.png (/tmp/shot.png)]", "Fix this"),
    ("snake_case_name and 2 * 3 * 4", "snake_case_name and 2 * 3 * 4"),
    ("/compact", ""), ("/new now", ""), ("---", ""), ("", ""), ("\n \n", ""),
    ("/etc/hosts is broken", "/etc/hosts is broken"),
    ("Why does the importer read the same file twice when it was only renamed?", "Why does the importer read the same file twice when it was…"),
    ("The importer reads the file twice, always, and nobody knew that", "The importer reads the file twice, always, and nobody knew…"),
    ("x" * 80, "x" * 60 + "…"),
    ("a " + "x" * 80, "a " + "x" * 58 + "…"),
    ("Grüsse 你好 مرحبا 👋", "Grüsse 你好 مرحبا 👋"),
    ("invoice‮fdp.sh", "invoice⟨U+202E⟩fdp.sh"),
])
async def test_the_beginning_of_a_message(text, name):
    assert title.beginning(text) == name


async def test_a_long_message_costs_nothing():
    for text in ("*" * 200_000, "[" * 200_000, "- " * 100_000, "`" * 200_000 + " a", "[a](" * 60_000, "*a " * 60_000):
        began = utcnow()
        title.beginning(text)
        assert (utcnow() - began).total_seconds() < 0.5


def said(text_, n=0, **more):
    return (f"msg:m{n}", {"kind": "message", "role": "user", "text": text_, "origin": "operator", "record": "mc",
                          "ts": f"2026-12-22T10:0{n}:00.000Z"} | more)


@pytest.fixture
def chat(make_agent, monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)

    class Named:
        async def make(self, title="Omp", program=None, **more):
            self.agent = await make_agent(name="Omp", slug="omp-a", harness="omp")
            self.row = await core_chat("n-1", writer=None, **{"legacy_agent_id": self.agent.id, "harness": "omp"} | more)
            async with _db() as s:
                row = await s.get(Chat, self.row.id)
                row.title = title
                if program:
                    row.state = {**_empty(), "settings": {"title": program}}
                await s.commit()
            return self

        async def says(self, *messages):
            async with _db() as s:
                await chat_record.upsert_events(s, self.row.id, self.row.session, list(messages))
                await s.commit()
            return self

        async def name(self):
            async with _db() as s:
                return (await read.state_of(s, await s.get(Chat, self.row.id)))["title"]

    return Named()


def _empty():
    from app.services.chat_core import state

    return state.empty()


async def test_the_first_message_the_operator_wrote(chat):
    await chat.make()
    assert await chat.name() is None, "nothing is claimed of a new one"
    await chat.says(said("Second thought", 2), said("Look at the logs", 1))
    assert await chat.name() == "Look at the logs"


@pytest.mark.parametrize("other", [
    {"origin": "task"}, {"origin": "nudge"}, {"origin": "handoff"}, {"origin": "voice"}, {"origin": "request"}, {"origin": None},
    {"record": "place"}, {"withdrawn": True}, {"kind": "notice", "record": "none", "role": None}, {"text": "/compact"}, {"text": "/compact", "attachments": [{"id": "1", "name": "shot.png"}]}])
async def test_what_never_names_a_chat(chat, other):
    await (await chat.make()).says(said("Somebody else", **other))
    assert await chat.name() is None
    await chat.says(said("Mine", 1))
    assert await chat.name() == "Mine"


async def test_a_picture_alone_is_called_like_its_file(chat):
    await (await chat.make()).says(said("", attachments=[{"id": "1", "name": "shot.png"}]))
    assert await chat.name() == "shot.png"


async def test_a_name_wins_then_the_program_then_the_words(chat):
    await (await chat.make(program="From the program")).says(said("Mine"))
    assert await chat.name() == "From the program"
    async with _db() as s:
        await chat_record.update_chat(s, await s.get(Chat, chat.row.id), title="Named by me")
        await s.commit()
    assert await chat.name() == "Named by me"


async def test_an_agents_own_chat_is_called_like_the_agent(chat):
    await (await chat.make(agent_default=True, program="From the program")).says(said("Mine"))
    assert await chat.name() == "Omp"


async def test_a_renamed_agent_has_not_named_its_chats(chat):
    await (await chat.make()).says(said("Mine"))
    async with _db() as s:
        s.add(Chat(title="Omp", legacy_agent_id=chat.agent.id, agent_default=True))
        (await s.get(Agent, chat.agent.id)).name = "Another"
        await s.commit()
    assert await chat.name() == "Mine"


async def test_a_cleared_chat_begins_again(chat):
    await (await chat.make()).says(said("Before", 0), said("After", 2))
    async with _db() as s:
        (await s.get(Chat, chat.row.id)).cleared_at = chat_record.parse_ts("2026-12-22T10:01:00.000Z")
        await s.commit()
    assert await chat.name() == "After"


async def test_a_message_that_is_no_entry_yet(chat):
    await chat.make()
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        waits = [{"text": "Look at the logs", "origin": "operator", "record": "mc", "messageId": "m"}]
        assert await title.title_of(s, row, None, waits) == "Look at the logs"
        assert await title.title_of(s, row, None, [waits[0] | {"origin": "task"}]) is None
