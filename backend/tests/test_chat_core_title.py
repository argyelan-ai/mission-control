"""What a chat is called (chat_core/title.py)."""
from __future__ import annotations

import asyncio
import uuid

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



# Invented secrets, joined from pieces so that no whole key-shaped string stands in this file.
_GH = "gh" + "p_" + "a1B2c3D4" + "e5F6g7H8" + "i9J0k1L2" + "m3N4o5P6" + "q7R8"
_SK = "s" + "k-" + "x" * 40
_ENV = "API_" + "TOKEN" + "=" + "abcdef" + "123456"
_VAL = "abcdef" + "123456"
_PW = "pass" + "word" + "=" + "hunter2" + "hunter2"
_JWT = ".".join(["ey" + "JhbGciOiJIUzI1NiJ9", "ey" + "JzdWIiOiIxIn0", "abcdefghij"])

@pytest.mark.parametrize("text, name", [
    ("Look at the logs", "Look at the logs"),
    ("  Look\n\n at   the logs\n", "Look at the logs"),
    ("# Plan\n\n- [ ] **bold** and *thin* and `code`", "Plan bold and thin and code"),
    ("> 1. quoted ~~gone~~", "quoted gone"),
    ("See [the page](https://example.org/a) and ![a picture](x.png)", "See the page and a picture"),
    ("```python\nprint(1)\n```\nWhat does this do?", "What does this do?"),
    ("```\nonly code\n```", ""), ("```\nnever closed\nWhat is this?", ""),
    ("~~~\nx = 1\n~~~\nExplain x", "Explain x"),
    ("| a | b |\n|---|---|\nWhy?", "| a | b | Why?"),
    ("Fix this\n[Anhang: shot.png (/tmp/shot.png)]", "Fix this"),
    ("Fix this\n[Attachment: /workspace/attachments/f1/a b.png | name \"a b.png\" | image/png | 3 bytes | the file lies at this path and is readable]", "Fix this"),
    ("snake_case_name and 2 * 3 * 4", "snake_case_name and 2 * 3 * 4"),
    ("/compact", ""), ("/new now", ""), ("---", ""), ("", ""), ("\n \n", ""),
    ("/etc/hosts is broken", "/etc/hosts is broken"),
    ("Why does the importer read the same file twice when it was only renamed?", "Why does the importer read the same file twice when it was…"),
    ("The importer reads the file twice, always, and nobody knew that", "The importer reads the file twice, always, and nobody knew…"),
    ("x" * 80, "x" * 60 + "…"),
    ("a " + "x" * 80, "a " + "x" * 58 + "…"),
    ("Çeşme 你好 مرحبا 👋", "Çeşme 你好 مرحبا 👋"),
    ("invoice‮fdp.sh", "invoice⟨U+202E⟩fdp.sh"),
    # a link alone is called by its site: no path, no query, nothing a link can carry
    ("https://example.org/a/b?id=7#x", "example.org"), ("https://example.org/a/b?" + "tok" + "en=" + "abc123#x", ""),
    ("Read https://docs.example.org/guide?id=7 please", "Read docs.example.org please"),
    ("[the guide](https://example.org/g?k=1)", "the guide"),
    # what looks like code or data, not like words, names nothing
    ("{\"a\": [1, 2, {\"b\": null}]}", ""), ("$(( (1 << 4) ^ 0xff ))", ""), ("}}});;;]]]", ""),
    # a secret is never lifted into a title: the message gives none, however far it stands
    ("Use " + _GH + " to log in", ""),
    ("Please check this key " + _SK, ""),
    ("deploy with " + _ENV + " set", ""),
    ("Look at this " + "word " * 30 + _PW, ""),
    ("curl -H 'Authorization: Bearer " + _JWT + "' x", ""),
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


async def test_the_note_about_busy_chats_uses_the_same_names(chat):
    from app.services import chat_messages
    from app.services.chat_place import Place

    await (await chat.make()).says(said("Look at the logs"))
    async with _db() as s:
        place = Place(chat=await s.get(Chat, chat.row.id), agent=chat.agent, further=True)
        s.add(Chat(id=(new := uuid.uuid4()), title="Omp", legacy_agent_id=chat.agent.id, harness="omp"))
        await s.commit()
    told = await chat_messages.who_is_busy(place, {"limit": 3, "chats": [str(new), str(chat.row.id)]})
    assert told["chats"] == [{"chatId": str(new), "title": None}, {"chatId": str(chat.row.id), "title": "Look at the logs"}]


@pytest.mark.parametrize("change, told", [({"title": "Named"}, True), ({"archived": True}, True), ({"title": "Omp"}, False), ({"pinned": True}, False)])
async def test_a_page_that_is_open_hears_of_a_new_name(chat, monkeypatch, change, told):
    from app.services.chat_core import signal

    woken = []
    monkeypatch.setattr(signal, "_publish", lambda ids: _note(woken, ids))
    await (await chat.make()).says(said("Mine"))
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        row.state = _empty()
        await s.commit()
    await asyncio.sleep(0)
    woken.clear()
    async with _db() as s:
        before = (await read.state_of(s, await s.get(Chat, chat.row.id)))["rev"]
        row = await chat_record.update_chat(s, await s.get(Chat, chat.row.id), **change)
        await s.commit()
        after = await read.state_of(s, row)
    await asyncio.sleep(0)
    assert (after["rev"] > before, bool(woken)) == (told, told)
    if "title" in change and told:
        assert after["title"] == "Named"


async def _note(woken, ids):
    woken.extend(ids)


@pytest.mark.parametrize("name, weak", [
    ("hey", True), ("Hi!", True), ("hello there", True), ("test", True), ("ok", True), ("👋", True), ("?", True),
    ("Guten Morgen", True), ("hallo zusammen", True), ("Hey, wie geht's?", True), ("Hello world in rust", True), ("good morning to you", True),  # lang-de-ok
    ("Fix login", True), ("fix the login", False), ("Look at the logs", False),
    ("Hi, can you fix the login bug?", False), ("example.org", True), ("shot.png", True),
])
async def test_a_bare_greeting_is_a_weak_name(name, weak):
    assert title.weak(name) is weak


async def test_a_greeting_gives_way_to_the_first_message_with_content(chat):
    await (await chat.make()).says(said("hey", 0))
    assert await chat.name() == "hey", "with nothing else it still stands: the chat is not called like nobody"
    await chat.says(said("Hello again", 1), said("Why does the importer read the file twice?", 2), said("Another matter entirely", 3))
    assert await chat.name() == "Why does the importer read the file twice?"
    await chat.says(said("A third question about something else", 4))
    assert await chat.name() == "Why does the importer read the file twice?", "once it has content it stays"


async def test_a_title_changes_only_from_weak_to_strong(chat):
    await (await chat.make()).says(said("hi", 0))
    seen = [await chat.name()]
    for n, text in enumerate(["hello", "thanks", "Look at the logs of the nightly job", "Also the disk", "And the mail"], 1):
        await chat.says(said(text, n))
        seen.append(await chat.name())
    # weak, weak, weak, strong, then fixed: one change in all
    assert seen == ["hi", "hi", "hi", "Look at the logs of the nightly job", "Look at the logs of the nightly job", "Look at the logs of the nightly job"]


async def test_a_message_with_a_secret_gives_no_title_but_the_next_one_does(chat):
    await (await chat.make()).says(said("Use " + _GH, 0), said("Fix the deploy script", 1))
    assert await chat.name() == "Fix the deploy script"
    assert _GH[:4] not in (await chat.name())


async def test_a_link_alone_is_called_by_its_site(chat):
    await (await chat.make()).says(said("https://example.org/private/path?id=7", 0))
    assert await chat.name() == "example.org"


_OLD = {"kind": "message", "role": "user", "uuid": "u1", "ts": "2026-11-02T10:00:00.000Z"}


@pytest.mark.parametrize("text", [
    "Why is the printer offline?",  # a typed line: nothing in an old chat says it was typed
    "# New Task: Fix the importer\n\n**Task ID:** 0b9c1a52-3f0e-4a47-8f55-5a3a0d7b9e10\n\nDo it.",
    "# Code Review: Fix the importer\n\n**Task ID:** 0b9c1a52-3f0e-4a47-8f55-5a3a0d7b9e10",
    "Telegram from Sam: where is the invoice?",
    "<system-reminder>be short</system-reminder>", "[context] task 4",
])
async def test_a_line_with_no_record_of_who_said_it_names_nothing(chat, text):
    from app.services.chat_core import title as t

    await (await chat.make()).says(("u1", _OLD | {"text": text}), ("u2", _OLD | {"uuid": "u2", "text": "Side question", "sidechain": True}))
    assert await chat.name() is None
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        assert next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"] == "Omp"
        assert (await t.titles_of(s, [row]))[row.id] is None


async def test_a_message_that_was_withdrawn_names_nothing_so_the_next_one_does(chat):
    await (await chat.make()).says(said("Fix the first thing", 0, withdrawn=True), said("Fix the second thing", 1))
    assert await chat.name() == "Fix the second thing"
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        assert next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"] == "Fix the second thing"


async def test_the_list_takes_the_first_of_two_messages_with_content(chat):
    await (await chat.make()).says(said("Look at the logs of the job", 0), said("Fix the deploy script now", 1))
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        assert next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"] == "Look at the logs of the job"
        # no matter how the database hands the rows back, the first said is the first
        assert (await read.state_of(s, row))["title"] == "Look at the logs of the job"


async def test_only_the_first_messages_are_looked_at_in_the_list_and_in_the_header(chat):
    from app.services.chat_core import title as t

    weak_ones = [said("hey", n % 10) | {} for n in range(0)]
    many = [(f"msg:w{n}", {"kind": "message", "role": "user", "text": "hey", "origin": "operator", "record": "mc",
                           "ts": f"2026-12-22T10:{n // 60:02d}:{n % 60:02d}.000Z"}) for n in range(t._LOOK)]
    last = ("msg:z", {"kind": "message", "role": "user", "text": "Look at the logs of the job", "origin": "operator", "record": "mc",
                      "ts": "2026-12-22T11:30:00.000Z"})
    await (await chat.make()).says(*many, last)
    assert weak_ones == []
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        listed = next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"]
        assert listed == (await read.state_of(s, row))["title"] == "hey"


async def test_the_list_says_what_the_header_says_for_a_first_message_that_only_waits(chat):
    from app.models.chat_record import ChatSentMessage
    from app.services.chat_core import title as t

    await chat.make()
    async with _db() as s:
        now = utcnow()
        s.add(ChatSentMessage(chat_id=chat.row.id, message_id="m-1", text="Look at the logs of the job", origin="operator",
                              state="queued", accepted_at=now, asked_at=now))
        await s.commit()
        row = await s.get(Chat, chat.row.id)
        header = (await read.state_of(s, row))["title"]
        listed = next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"]
        assert header == listed == (await t.titles_of(s, [row]))[row.id] == "Look at the logs of the job"


async def test_a_long_empty_or_attachment_only_first_message(chat):
    await (await chat.make()).says(said("   \n ", 0), said("", 1, attachments=[{"id": "1", "name": "notes.3mf"}]))
    assert await chat.name() == "notes.3mf"
    await chat.says(said("x " * 5000, 2))
    assert await chat.name() == "x " * 29 + "x…", "a long message is cut at the width of a title"


# ── the same title in the list, in the header, in the search ─────────────────

class _Admin:
    role = "admin"
    id = None


async def test_list_header_and_search_say_the_same_title(chat):
    await (await chat.make()).says(said("hey", 0), said("Why does the importer read the file twice?", 1))
    want = "Why does the importer read the file twice?"
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        listed = next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))
        viewed = await chat_record.chat_view(s, row)
        found = await chat_record.search(s, _Admin(), "importer")
        from app.services import chat_record_search

        best = await chat_record_search.search(s, _Admin(), "importer")
    assert listed["title"] == viewed["title"] == want
    assert [h["chatTitle"] for h in found] == [want]
    assert [h["chatTitle"] for h in best] == [want]
    assert (await read.state_of(s, row))["title"] == want


async def test_the_list_keeps_a_name_given_by_hand_and_the_program_title(chat):
    await (await chat.make(program="From the program")).says(said("Mine", 1))
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        assert next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"] == "From the program"
        await chat_record.update_chat(s, row, title="Named by me")
        await s.commit()
        assert next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"] == "Named by me"


async def test_the_list_says_the_agents_name_where_nothing_names_the_chat(chat):
    await (await chat.make()).says(said("/compact", 0))
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        assert next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"] == "Omp"


async def test_the_list_asks_the_database_a_fixed_number_of_times(chat):
    from sqlalchemy import event

    await (await chat.make()).says(said("Look at the logs", 0))
    async with _db() as s:
        for _ in range(8):
            s.add(Chat(title="Omp", legacy_agent_id=chat.agent.id, harness="omp"))
        await s.commit()
        count = []
        engine = s.bind
        listener = lambda *a: count.append(1)  # noqa: E731
        event.listen(engine.sync_engine, "before_cursor_execute", listener)
        try:
            await chat_record.list_chats(s, _Admin())
            few = len(count)
            for _ in range(20):
                s.add(Chat(title="Omp", legacy_agent_id=chat.agent.id, harness="omp"))
            await s.commit()
            count.clear()
            await chat_record.list_chats(s, _Admin())
        finally:
            event.remove(engine.sync_engine, "before_cursor_execute", listener)
    assert len(count) == few, "twenty more chats must not mean twenty more questions"


async def test_the_list_of_a_cleared_chat_begins_again_too(chat):
    await (await chat.make()).says(said("Before the clear", 0), said("After the clear is a new matter", 2))
    async with _db() as s:
        (await s.get(Chat, chat.row.id)).cleared_at = chat_record.parse_ts("2026-12-22T10:01:00.000Z")
        await s.commit()
        row = await s.get(Chat, chat.row.id)
        assert next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"] == "After the clear is a new matter"


async def test_a_secret_never_reaches_the_title_in_search_or_from_the_program(chat):
    from app.services import chat_record_search

    await (await chat.make(program="Deploy with " + _ENV)).says(said("Use " + _GH + " for the importer", 0), said("Fix the importer", 1))
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        listed = next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"]
        viewed = (await chat_record.chat_view(s, row))["title"]
        state = (await read.state_of(s, row))["title"]
        found = [h["chatTitle"] for h in await chat_record.search(s, _Admin(), "importer")]
        best = [h["chatTitle"] for h in await chat_record_search.search(s, _Admin(), "importer")]
    for shown in (listed, viewed, state, *found, *best):
        assert shown == "Fix the importer", shown


_BRIDGE_SECRET_TITLES = [
    "Deploy " + _GH, "Key " + _SK, _ENV, _PW, "The " + "pass" + "word" + " is hunter2hunter2", "Use " + _JWT,
    "Deploy " + _GH[:12] + "\u200b" + _GH[12:],
]


@pytest.mark.parametrize("given", _BRIDGE_SECRET_TITLES)
def test_a_title_the_omp_bridge_hands_over_is_refused_by_the_server_when_it_carries_a_secret(given):
    """The bridge refuses such a title itself (acp_chat_title.clean); the server
    does not rely on it: the program's title goes through the same check."""
    assert title._program(given) is None


def test_a_plain_title_from_the_omp_bridge_is_taken():
    assert title._program("Fixing the importer") == "Fixing the importer"


async def test_a_message_with_a_secret_names_nothing_in_the_list_and_in_search(chat):
    from app.services import chat_record_search

    await (await chat.make()).says(said("Use " + _GH + " for the importer", 0))
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        listed = next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"]
        found = [h["chatTitle"] for h in await chat_record.search(s, _Admin(), "importer")]
        best = [h["chatTitle"] for h in await chat_record_search.search(s, _Admin(), "importer")]
    for shown in (listed, *found, *best):
        assert _GH[:6] not in shown and "importer" not in shown, shown


@pytest.mark.parametrize("text", [
    "Use " + _GH[:10] + "**" + _GH[10:22] + "**" + _GH[22:] + " for the importer",   # bold marks inside the key
    "Use " + _GH[:10] + "`" + _GH[10:22] + "`" + _GH[22:] + " for the importer",
    "Use " + _GH[:12] + "\n" + _GH[12:] + " for the importer",                       # split by a line break
    "Use " + _GH[:12] + "\n\n" + _GH[12:] + " for the importer",
    "word " * 9 + "**" + _GH[:8] + "**" + _GH[8:] + " and more words after it",     # the cut would split the key
    "Das Passwort ist hunter2hunter2 für den Server", "Passwort: hunter2hunter2", "Kennwort lautet hunter2hunter2",  # lang-de-ok
    "my token is " + _VAL, "the secret = " + _VAL + " stays",
])
async def test_a_secret_that_markdown_or_a_line_break_hid_names_nothing(text):
    assert title.beginning(text) == ""


@pytest.mark.parametrize("text", ["How do I reset a password?", "Why is the token endpoint slow?", "Wie ändere ich mein Passwort?"])  # lang-de-ok
async def test_the_word_for_a_secret_alone_is_no_secret(text):
    assert title.beginning(text)


@pytest.mark.parametrize("url", [
    "redis://:" + "pa" + "ss@cache.example.org:6379", "postgres://user:" + "pa" + "ss@db.example.org/app", "ssh://git@host.example.org/x.git",
])
async def test_a_link_of_any_kind_is_called_by_its_host(url):
    name = title.beginning(f"Connect to {url} please")
    assert "pa" + "ss" not in name and "user" not in name and "git@" not in name
    assert name == "" or ".example.org" in name


async def test_the_name_of_an_attachment_that_is_a_secret_names_nothing(chat):
    await (await chat.make()).says(said("", 0, attachments=[{"id": "1", "name": _GH + ".txt"}]), said("Fix the importer", 1))
    assert await chat.name() == "Fix the importer"


@pytest.mark.parametrize("text", [
    "The token is expired after every deploy, why?",
    "Das Passwort ist abgelaufen, wie setze ich es zurück?",  # lang-de-ok
    "The API key is missing from the config",
    "Mein Geheimtipp ist ein kleiner Router",  # lang-de-ok
])
async def test_a_sentence_about_a_secret_keeps_its_title(text):
    assert title.beginning(text).startswith(text[:20])


@pytest.mark.parametrize("text", [
    "Passwort ist hunter2x", "Passwort: sonnenblume", "token = p@ss!w0rd please", "The secret: " + _VAL,  # lang-de-ok
    "Use " + _GH[:12] + "\u200b" + _GH[12:] + " for it", "Use " + _GH[:12] + "\u2060" + _GH[12:] + " for it",
    # ":" and "=" after a secret word always mean a secret, whatever follows
    "pass" + "word=sunflowerdaisy for the staging db please", "api_" + "key: abcdefghijklmnopqrst in the config is wrong",
    "curl --" + "token=abcdefghijklmnop https://example.org", "user=bob pass" + "word=sunflower token=moonlightxyz go",
    "pwd=sunflowerdaisy then restart", "Token: wie viele verbraucht der Bench pro Lauf?",  # lang-de-ok
    "Secret: what makes the landing page feel premium?", "Kennwort lautet sonnenblume",  # lang-de-ok
])
async def test_a_value_after_a_secret_word_and_a_key_split_by_an_invisible_character_name_nothing(text):
    assert title.beginning(text) == ""


async def _queue(chat_id, message_id, text, when=None):
    from app.models.chat_record import ChatSentMessage

    async with _db() as s:
        now = when or utcnow()
        s.add(ChatSentMessage(chat_id=chat_id, message_id=message_id, text=text, origin="operator", state="queued", accepted_at=now, asked_at=now))
        await s.commit()


@pytest.mark.parametrize("entries", [[("hey", 0)], [("/compact", 0)], [("hey", 0), ("ok", 1)]])
async def test_a_real_question_that_waits_names_the_chat_when_what_was_said_does_not(chat, entries):
    from app.services.chat_core import title as t

    await (await chat.make()).says(*[said(text_, n) for text_, n in entries])
    await _queue(chat.row.id, "m-q", "Look at the logs of the job")
    async with _db() as s:
        row = await s.get(Chat, chat.row.id)
        header = (await read.state_of(s, row))["title"]
        listed = next(c for c in await chat_record.list_chats(s, _Admin()) if c["id"] == str(row.id))["title"]
        assert header == listed == (await t.titles_of(s, [row]))[row.id] == "Look at the logs of the job"


async def test_the_list_asks_for_the_queues_of_many_chats_in_one_question(chat):
    from sqlalchemy import event

    await (await chat.make()).says(said("hey", 0))
    async with _db() as s:
        for _ in range(6):
            s.add(Chat(title="Omp", legacy_agent_id=chat.agent.id, harness="omp"))
        await s.commit()
        seen = []
        listener = lambda conn, cur, statement, *a: seen.append(statement)  # noqa: E731
        event.listen(s.bind.sync_engine, "before_cursor_execute", listener)
        try:
            await chat_record.list_chats(s, _Admin())
        finally:
            event.remove(s.bind.sync_engine, "before_cursor_execute", listener)
        assert sum("chat_sent_messages" in q for q in seen) == 1, seen


async def test_what_waits_in_one_chat_never_lands_in_another(chat):
    from app.services import chat_messages

    await chat.make()
    other = await core_chat("n-2", writer=None, legacy_agent_id=chat.agent.id, harness="omp")
    await _queue(chat.row.id, "m-1", "first chat words")
    await _queue(other.id, "m-1", "other chat words")   # the same id in another chat is allowed
    await _queue(other.id, "m-2", "only the other chat has this")
    async with _db() as s:
        got = await chat_messages.waiting_of(s, {chat.row.id: [{"messageId": "m-1", "origin": "operator", "state": "queued"}], other.id: []})
    assert {q["messageId"]: q["text"] for q in got[chat.row.id]} == {"m-1": "first chat words"}
    assert {q["messageId"]: q["text"] for q in got[other.id]} == {"m-1": "other chat words", "m-2": "only the other chat has this"}
