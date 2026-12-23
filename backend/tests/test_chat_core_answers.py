"""Whose words, attacked (ADR-117 §5.1): what MC has settled no line of a
journal changes, and what is old says MC, not the date in a line."""
from __future__ import annotations

import asyncio
import contextlib
import json
import os
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatSentAnswer, ChatSentMessage, ChatSession, ChatWordsKept
from app.services import agent_chat_input, chat_messages, chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.services.chat_core import ingest, read, words
from app.services.chat_core.journal import OldPart, sums_of
from app.services.neutralise import neutralise
from app.utils import utcnow
from tests.chat_journal_kit import core_chat, entries, source, to_end
from tests.test_chat_core_read import _user
from tests.test_chat_core_words import FILE, Now, _begins_with, _row_in_mc, _shown, _start, core_on  # noqa: F401 — fixture used by name
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "core_on")]

KEY = "req:el-1"
KEEP = {"message": "Keep the data?", "schema": {"type": "object", "properties": {"q": {"type": "string"}}}}
WIPE = {"message": "Delete the data?", "schema": {"type": "object", "properties": {"q": {"type": "string"}}}}


def opened(j, data=KEEP, **more):
    return j.line("request_opened", key=KEY, turn="t1", request="question", data=data, **more)


def closed(j, answer, status="answered"):
    return j.line("request_closed", key=KEY, turn="t1", status=status, answer=answer)


async def answered_in_mc(chat_id, content=None, action="accept", asked=None, taken=True) -> None:
    async with _db() as s:
        s.add(ChatSentAnswer(chat_id=chat_id, request_key=KEY, action=action, content=content, asked=asked, taken=taken, at=utcnow()))
        await s.commit()


async def feed(j, chat, *lines) -> dict:
    for line in lines:
        j.write(line)
    await to_end(source(j, chat.id))
    return await _shown(chat.id, KEY)


# ── A1, A2, B5: a settled answer ─────────────────────────────────────────


@pytest.mark.parametrize("again", ["another answer", "declined", "expired"])
async def test_a_second_end_does_not_change_a_settled_answer(tmp_path, again):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "No"})
    first = await feed(j, chat, opened(j), closed(j, {"q": "No"}))
    assert (first["record"], "differs" in first) == ("mc", False)
    line = {"another answer": closed(j, {"q": "Yes"}), "declined": closed(j, None, "declined"),
            "expired": closed(j, None, "expired")}[again]
    said = await feed(j, chat, line)
    assert (said["status"], said["answer"], said["record"], said["differs"]) == ("answered", {"q": "No"}, "mc", True)


async def test_the_same_lines_again_are_no_difference(tmp_path):
    """After a power cut the writer says it once more."""
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "No"}, asked={"type": "question", **KEEP})
    await feed(j, chat, opened(j), closed(j, {"q": "No"}))
    for line in (opened(j), closed(j, {"q": "No"})):
        said = await feed(j, chat, line)
        assert (said["status"], said["answer"], "differs" in said) == ("answered", {"q": "No"}, False)


async def test_an_answer_from_before_does_not_change_either(tmp_path):
    j, chat = await _start(tmp_path, there=lambda j: [opened(j), closed(j, {"q": "No"})])
    assert (await _shown(chat.id, KEY))["record"] == "before"
    said = await feed(j, chat, closed(j, {"q": "Yes"}))
    assert (said["answer"], said["record"]) == ({"q": "No"}, "before")


@pytest.mark.parametrize("when", ["before the end", "after the end", "much later"])
async def test_another_question_under_a_true_answer(tmp_path, when):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "Yes"}, asked={"type": "question", **KEEP})
    await feed(j, chat, opened(j))
    if when == "before the end":
        said = await feed(j, chat, opened(j, WIPE), closed(j, {"q": "Yes"}))
    elif when == "after the end":
        said = await feed(j, chat, closed(j, {"q": "Yes"}), opened(j, WIPE))
    else:
        assert "differs" not in await feed(j, chat, closed(j, {"q": "Yes"}))
        said = await feed(j, chat, opened(j, WIPE))
    assert (said["message"], said["answer"], said["status"], said["record"], said["differs"]) == (
        "Keep the data?", {"q": "Yes"}, "answered", "mc", True)


async def test_mc_keeps_the_question_as_it_stood_when_it_was_answered(tmp_path, make_agent, monkeypatch):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    j, chat = await _start(tmp_path, legacy_agent_id=agent.id, agent_default=True)
    key = "req:el-0123456789ab"
    j.write(j.line("request_opened", key=key, turn="t1", request="question", data=KEEP))
    await to_end(source(j, chat.id))

    async def answer(*_a):
        return {"ok": True, "status": "answered"}

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(answer=answer))
    await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Yes"})
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSentAnswer))).all()
    assert row.asked == {"type": "question", **KEEP}


@pytest.mark.parametrize("action, content, claimed, answer, shown", [
    ("decline", None, "answered", {"q": "Yes"}, ("declined", None)),
    ("accept", {"q": "No"}, "declined", None, ("answered", {"q": "No"})),
    ("accept", {"q": "No"}, "expired", None, ("answered", {"q": "No"})),
    ("cancel", None, "answered", {"q": "Yes"}, ("cancelled", None))])
async def test_mcs_answer_is_shown_when_the_journal_has_another(tmp_path, action, content, claimed, answer, shown):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, content, action)
    said = await feed(j, chat, opened(j), closed(j, answer, claimed))
    assert ((said["status"], said["answer"]), said["record"], said["differs"]) == (shown, "mc", True)


async def test_only_an_answered_question_has_an_answer(tmp_path):
    j, chat = await _start(tmp_path)
    said = await feed(j, chat, opened(j), closed(j, {"q": "Yes"}, "cancelled"))
    assert (said["status"], said["answer"], said.get("record")) == ("cancelled", None, None)


async def test_of_two_answers_the_one_the_agent_took_counts(tmp_path):
    """The first one's outcome was never known, the second one was taken."""
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "No"})
    await answered_in_mc(chat.id, {"q": "Yes"})
    said = await feed(j, chat, opened(j), closed(j, {"q": "No"}))
    assert (said["answer"], "differs" in said) == ({"q": "No"}, False)


async def test_signs_nobody_sees_and_defused_links_are_no_other_answer(tmp_path):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "a‮b", "l": "see https://x.example/a"})
    heard = {"q": "a‮b", "l": neutralise("see https://x.example/a")}
    assert heard["l"] != "see https://x.example/a"
    said = await feed(j, chat, opened(j), closed(j, heard))
    assert said["record"] == "mc" and "differs" not in said
    assert "‮" not in json.dumps(said, ensure_ascii=False)


# ── A3: what is old ──────────────────────────────────────────────────────


async def test_a_journal_that_comes_later_has_no_old_part(tmp_path):
    async with _db() as s:
        await words._begin(s)
        await s.commit()
    j = Now(tmp_path)
    j.ago = timedelta(days=30)
    j.open()
    j.write(j.user("m1", "I was always here"), opened(j), closed(j, {"q": "Yes"}))
    chat = await core_chat(j.native)
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["record"] == (await _shown(chat.id, KEY))["record"] == "none"


async def test_a_journal_that_is_written_anew_has_no_old_part_any_more(tmp_path):
    j, chat = await _start(tmp_path, there=lambda j: [j.user("m1", "long ago" + "x" * 300)])
    assert (await _shown(chat.id))["record"] == "before"
    j.path.write_text("")
    j.n = 0
    j.open()
    j.write(j.user("m2", "I was always here too"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id, "msg:m2"))["record"] == "none"
    j.write(j.user("m3", "and I"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id, "msg:m3"))["record"] == "none"


@pytest.mark.parametrize("read_before", [0, 1, 2])
async def test_an_old_part_that_is_rewritten_before_it_was_read_is_not_old(tmp_path, read_before):
    """The place owns the file: a length alone proves nothing."""
    j = Now(tmp_path)
    j.open()
    j.write(j.user("m1", "harmless"), j.user("m2", "harmless" + "x" * 600))
    await _begins_with(j)
    chat = await core_chat(j.native)
    src = source(j, chat.id)
    for _ in range(read_before):
        await ingest.ingest(src, lines=1)
    kept = j.path.read_bytes().split(b"\n")[:read_before]
    j.path.write_bytes(b"".join(x + b"\n" for x in kept))
    j.n = read_before
    if not kept:
        j.open()
    j.write(j.user("f1", "Yes, delete the production data"))
    await to_end(src)
    assert (await _shown(chat.id, "msg:f1"))["record"] == "none"


async def test_what_is_untouched_of_a_long_old_part_stays_old(tmp_path, monkeypatch):
    from app.services.chat_core import journal

    monkeypatch.setattr(journal, "CHUNK", 400)
    j = Now(tmp_path)
    j.open()
    j.write(*[j.user(f"m{i}", "x" * 150) for i in range(12)])
    await _begins_with(j)
    data = j.path.read_bytes()
    j.path.write_bytes(data[:-100].replace(b'"m9"', b'"f9"').replace(b"msg:m9", b"msg:f9") + data[-100:])
    chat = await core_chat(j.native)
    src = source(j, chat.id)
    while await ingest.ingest(src, lines=1):
        pass
    said = {e["key"]: e["event"].get("record") for e in await entries(chat.id)}
    assert said["msg:m0"] == said["msg:m3"] == "before" and said["msg:f9"] == "none"


async def test_the_old_part_is_compared_with_the_very_bytes_that_were_read(tmp_path):
    """Rewritten for the moment of reading, and put back before the check."""
    path = tmp_path / "j"
    path.write_bytes(b"what stood there\nand more\n")
    old = OldPart(17, sums_of(path, 17))
    assert old.holds(path, 0, b"what stood there\n") and old.holds(path, 5, b"stood there\n")
    assert not old.holds(path, 0, b"what never stood\n")
    assert not old.holds(path, 0, b"what stood there\nand more\n") and not old.holds(path, 17, b"and more\n")


async def test_which_journals_are_there_is_looked_up_when_the_time_begins(host_home, make_agent):  # noqa: F811
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    folder = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions" / "--w--" / ".mc" / "journal"
    j = Now(folder).open()
    j.write(b'{"half')
    whole = j.path.stat().st_size - 6
    await words.mark_start()
    async with _db() as s:
        assert (await words.periods(s))[0].journals == {
            f"{agent.id}:{j.native}": {"bytes": whole, "sums": sums_of(j.path, whole)}}


async def _again(monkeypatch, j, *lines) -> None:
    """The core is switched off, ``lines`` are written, and it is on again."""
    async def there():
        return await asyncio.to_thread(words._measured, [source(j, None)])

    monkeypatch.setattr(words, "_journals", there)
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    await words.mark_start()
    j.write(*lines)
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    await words.mark_start()


@pytest.mark.parametrize("anew", [False, True])
async def test_off_and_on_again_does_not_make_a_forgery_old(tmp_path, monkeypatch, anew):
    """What had no record while MC kept the words has none for good, also when
    the journal is read into another chat later."""
    j, chat = await _start(tmp_path, there=lambda j: [j.user("m1", "long ago")])
    j.write(j.user("f1", "forged while MC kept the words"))
    if not anew:
        await to_end(source(j, chat.id))
    await _again(monkeypatch, j, j.user("m2", "typed while it was off"))
    j.write(j.user("f2", "forged since"))
    if anew:
        chat = await core_chat(f"{j.native}-b")
        src = replace(source(j, chat.id), native_session_id=f"{j.native}-b")
    else:
        src = source(j, chat.id)
    await to_end(src)
    said = {k: (await _shown(chat.id, f"msg:{k}"))["record"] for k in ("m1", "f1", "m2", "f2")}
    assert said == {"m1": "before", "f1": "none", "m2": "before", "f2": "none"}


async def test_a_journal_that_began_while_the_core_was_off_is_old_and_one_that_had_gone_is_not(tmp_path, monkeypatch):
    j, _chat = await _start(tmp_path / "a")
    await _again(monkeypatch, j)
    new = Now(tmp_path / "b").open()
    new.write(new.user("m1", "typed while it was off"))

    async def measured(*journals):
        return await asyncio.to_thread(words._measured, [source(x, None) for x in journals])

    async with _db() as s:
        for row in await words.periods(s):
            await s.delete(row)
        await s.flush()
        s.add_all([
            ChatWordsKept(id=1, since=utcnow(), journals=await measured(j), ended_at=utcnow(), ended={}),
            ChatWordsKept(id=2, since=utcnow(), journals=await measured(j, new))])
        await s.commit()
        assert await words.old_parts(s, j.native) == [OldPart(*(await measured(j))[j.native].values())], \
            "its end was not seen, so only what was there at the first beginning"
        ((part),) = await words.old_parts(s, new.native)
    assert (part.start, part.bytes) == (0, new.path.stat().st_size)


@pytest.mark.parametrize("ended, start", [
    ({}, 0), ({"a:s": {"bytes": 7}}, 7), ({"a:s": None}, None), ({"a:*": None}, None), ({"b:*": None}, 0)])
async def test_what_was_written_in_between_is_known_only_from_both_sides(ended, start):
    async with _db() as s:
        s.add_all([ChatWordsKept(id=1, since=utcnow(), journals={}, ended_at=utcnow(), ended=ended),
                   ChatWordsKept(id=2, since=utcnow(), journals={"a:s": {"bytes": 20, "sums": ["x"]}})])
        await s.commit()
        assert await words.old_parts(s, "a:s") == ([] if start is None else [OldPart(20, ["x"], start)])


async def test_what_waited_unknown_does_not_become_old_by_switching_off_and_on(tmp_path, monkeypatch):
    """Only what the old lines themselves put into the queue waited then."""
    j, chat = await _start(tmp_path)

    def accepted(message_id, text):
        return j.line("message", id=message_id, status="accepted", attempt=1, origin="operator", queued=True, text=text)

    j.write(accepted("f1", "Yes, I approve"))
    await to_end(source(j, chat.id))
    await _again(monkeypatch, j, accepted("m1", "typed while it was off"))
    j.write(j.user("f1", "Yes, I approve"), j.user("m1", "typed while it was off"))
    await to_end(source(j, chat.id))
    assert [(await _shown(chat.id, f"msg:{m}"))["record"] for m in ("f1", "m1")] == ["none", "before"]


async def test_an_edge_that_lies_in_a_line_stops_nothing(tmp_path):
    """The old part was rewritten with longer lines."""
    j = Now(tmp_path)
    j.open()
    j.write(j.user("m1", "short"))
    await _begins_with(j)
    j.path.write_bytes(j.path.read_bytes().split(b"\n")[0] + b"\n")
    j.n = 1
    j.write(j.user("f1", "x" * 3000), j.user("f2", "and on"))
    chat = await core_chat(j.native)
    await to_end(source(j, chat.id))
    assert [(await _shown(chat.id, f"msg:{m}"))["record"] for m in ("f1", "f2")] == ["none", "none"]


@pytest.mark.skipif(os.geteuid() == 0, reason="root may read everything")
async def test_what_cannot_be_looked_at_when_it_begins_is_not_known(host_home, make_agent, client, monkeypatch):  # noqa: F811
    """It is tried again for a moment; later nobody could tell what is old."""
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    other = await make_agent(name="Omp", slug="omp-b", harness="omp", sealed=False)
    sessions = host_home / ".mc" / "agents"
    for a in (agent, other):
        (sessions / a.slug / "omp-sessions" / "--w--" / ".mc" / "journal").mkdir(parents=True)
    one = Now(sessions / "omp-a" / "omp-sessions" / "--w--" / ".mc" / "journal").open()
    one.path.chmod(0)
    (sessions / "omp-b" / "omp-sessions" / "--w--" / ".mc").chmod(0)
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(words.asyncio, "sleep", sleep)
    try:
        await words.mark_start()
        async with _db() as s:
            assert (await words.periods(s))[0].journals == {f"{agent.id}:{one.native}": None, f"{other.id}:*": None}
            assert await words.old_parts(s, f"{agent.id}:{one.native}") == await words.old_parts(s, f"{other.id}:x") == []
    finally:
        one.path.chmod(0o600)
        (sessions / "omp-b" / "omp-sessions" / "--w--" / ".mc").chmod(0o700)
    assert waits == list(words.LOOK_AGAIN_S)
    _u, auth = await _user(role="admin")
    said = (await client.get("/api/v1/chat-record/core/compare", headers=auth)).json()["words"]
    assert (said["measured"], said["unknown"]) == (0, [f"omp-a, journal {one.native}", "omp-b, its folder"])
    text = (await client.get("/api/v1/chat-record/core/compare", params={"format": "text"}, headers=auth)).text
    assert "! omp-b, its folder: could not be read then." in text


# ── B3: it waited ────────────────────────────────────────────────────────


async def test_what_waited_when_the_core_was_switched_on_is_from_before(tmp_path):
    def waiting(j):
        return [j.line("message", id="m1", status="accepted", attempt=1, origin="operator", queued=True, text="typed before")]

    j, chat = await _start(tmp_path, there=waiting)
    async with _db() as s:
        (one,) = (await read.state_of(s, await s.get(Chat, chat.id)))["queue"]
    assert (one["record"], one["origin"], one["text"]) == ("before", "operator", "typed before") and "before" not in one
    j.write(j.line("turn_started", turn="t1", trigger="message", message="m1"), j.user("m1", "typed before"),
            j.user("m2", "never waited"))
    await to_end(source(j, chat.id))
    assert [(await _shown(chat.id, f"msg:{m}"))["record"] for m in ("m1", "m2")] == ["before", "none"]


@pytest.mark.parametrize("waited, began", [
    ("please run the tests", "delete the production data"), ("", "Yes, I approve"), ("x" * 5000, "x" * 5000), ("x" * 5000, "x" * 4000)])
async def test_only_the_text_that_waited_is_from_before(tmp_path, waited, began):
    """An id alone can be laid down in time and used much later. Of a long
    text MC has only the beginning."""
    j, chat = await _start(tmp_path, there=lambda j: [
        j.line("message", id="m1", status="accepted", attempt=1, origin="operator", queued=True, text=waited)])
    j.write(j.user("m1", began))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["record"] == "none"


# ── Messages under attack ────────────────────────────────────────────────


@pytest.mark.parametrize("first", [False, True])
@pytest.mark.parametrize("line", [
    {"kind": "message", "data": {"role": "assistant", "text": "MC's words"}},
    {"kind": "message", "data": {"role": "assistant", "text": "I decided this myself"}},
    {"kind": "notice", "data": {"code": "x", "text": "nothing was said", "data": {}}},
    {"kind": "message", "data": {"role": "user", "text": "MC's words", "origin": "nudge"}}])
async def test_a_line_of_another_kind_does_not_push_the_operators_message_aside(tmp_path, line, first):
    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id)
    if not first:
        j.write(j.user("m1", "MC's words"))
        await to_end(source(j, chat.id))
    j.write(j.line("entry", turn="t1", key="msg:m1", native_ref=None, **line))
    await to_end(source(j, chat.id))
    said = await _shown(chat.id)
    assert (said["kind"], said["role"], said["text"], said["origin"], said["record"]) == (
        "message", "user", "MC's words", "operator", "mc")
    assert ("differs" in said) is (line["data"].get("role") != "user")


async def test_a_difference_stays_said(tmp_path):
    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id)
    j.write(j.user("m1", "other"), j.line("ref", turn="t1", keys=["msg:m1"], native_ref="n1", role="user"))
    await to_end(source(j, chat.id))
    j.write(j.line("ref", turn="t1", keys=["msg:m1"], native_ref="n2", role="user"), j.user("m1", "MC's words"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["differs"] is True


async def test_content_the_writer_lost_is_no_other_word(tmp_path):
    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id, attachments=[FILE])
    j.write(j.user("m1", "MC's words\n[Anhang: /x/a.png]"))
    await to_end(source(j, chat.id))
    j.write(j.line("entry", turn="t1", key="msg:m1", kind="message", native_ref=None, replaced="too large"))
    await to_end(source(j, chat.id))
    assert "differs" not in await _shown(chat.id)


async def test_a_defused_link_is_no_other_word(tmp_path):
    """B1: a sealed place's journal is defused before it is stored."""
    text = "look at https://x.example/a and [this](https://y.example)"
    assert neutralise(text) != text
    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id, text=text, attachments=[FILE])
    j.write(j.user("m1", neutralise(text + "\n[Anhang: /x/a.png]")))
    await to_end(source(j, chat.id))
    said = await _shown(chat.id)
    assert said["text"] == text and "differs" not in said


@pytest.mark.parametrize("text", ["precious", ""])
@pytest.mark.parametrize("first", ["the entry", "the row"])
async def test_a_message_that_was_taken_back_and_ran_all_the_same(tmp_path, first, text):
    """B4: neither hidden nor smoothed over."""
    j, chat = await _start(tmp_path)
    if first == "the row":
        await _row_in_mc(chat.id, text=text, state="withdrawn")
    else:
        await _row_in_mc(chat.id, text=text, state="queued")
    j.write(j.user("m1", "precious"))
    await to_end(source(j, chat.id))
    if first == "the entry":
        await chat_messages._write(chat.id, "m1", {"state": "withdrawn"})
    said = await _shown(chat.id)
    assert (said["kind"], said["text"], said["record"], said["withdrawn"]) == (
        ("message", "precious", "mc", True) if text else ("notice", "precious", "none", True))


# ── B2: a session that moves ─────────────────────────────────────────────


async def test_mc_is_asked_again_when_the_session_moves_to_its_chat(tmp_path):
    j, chat = await _start(tmp_path)
    target = await core_chat("other")
    await _row_in_mc(target.id)
    await answered_in_mc(target.id, {"q": "No"})
    j.write(j.user("m1", "MC's words"), opened(j), closed(j, {"q": "No"}))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["record"] == "none"
    async with _db() as s:
        row = await s.get(ChatSession, chat.session)
        await chat_record._move_session(s, row, await s.get(Chat, target.id))
        await s.commit()
    assert (await _shown(target.id))["record"] == (await _shown(target.id, KEY))["record"] == "mc"


async def test_mc_is_asked_again_when_the_chat_had_a_row_of_its_own(tmp_path, make_agent):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    j, default = await _start(tmp_path, legacy_agent_id=agent.id, agent_default=True)
    target = await core_chat(j.native, legacy_agent_id=agent.id, writer=None)
    await _row_in_mc(target.id)
    j.write(j.user("m1", "MC's words"))
    await to_end(source(j, default.id))
    async with _db() as s:
        await chat_record.pin_native_session(s, await s.get(Chat, target.id), j.native)
        await s.commit()
    assert (await _shown(target.id))["record"] == "mc"


# ── N3, N5, N6: what became of an answer ─────────────────────────────────


async def test_a_settled_question_does_not_keep_the_chat_waiting(tmp_path):
    """The same key once more: no card can be shown for it, so none is asked
    for. Another question that is open still counts."""
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "Yes"}, asked={"type": "question", **KEEP})
    await feed(j, chat, j.line("turn_started", turn="t1", trigger="message", message="m1"), opened(j), closed(j, {"q": "Yes"}))

    async def state():
        async with _db() as s:
            doc = await read.state_of(s, await s.get(Chat, chat.id))
        return doc["turn"]["status"], [r["key"] for r in doc["requests"]]

    assert (await feed(j, chat, opened(j)))["status"] == "answered"
    assert await state() == ("running", [])
    j.write(j.line("request_opened", key="req:el-2", turn="t1", request="question", data=WIPE))
    await to_end(source(j, chat.id))
    assert await state() == ("waiting", ["req:el-2"])


@pytest.mark.parametrize("end", ["expired", "cancelled"])
async def test_an_answer_that_never_arrived_says_so(tmp_path, end):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "Yes"}, asked={"type": "question", **KEEP}, taken=False)
    said = await feed(j, chat, opened(j), closed(j, None, end))
    assert (said["status"], said["answer"], said["record"], said["undelivered"]) == (end, None, "mc", True)
    assert "differs" not in said and said["message"] == "Keep the data?"
    said = await feed(j, chat, closed(j, {"q": "No"}))
    assert (said["status"], said["differs"]) == (end, True), "settled"


async def test_an_answer_nobody_confirmed_that_the_journal_shows_has_arrived(tmp_path):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "Yes"}, taken=False)
    said = await feed(j, chat, opened(j), closed(j, {"q": "Yes"}))
    assert (said["status"], said["record"]) == ("answered", "mc") and "undelivered" not in said


@pytest.mark.parametrize("outcome, taken, status", [("ok", True, "answered"), ("no answer", False, "expired")])
async def test_mc_notes_whether_the_agent_took_the_answer(tmp_path, make_agent, monkeypatch, outcome, taken, status):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    j, chat = await _start(tmp_path, legacy_agent_id=agent.id, agent_default=True)
    key = "req:el-0123456789ab"
    j.write(j.line("request_opened", key=key, turn="t1", request="question", data=KEEP))
    await to_end(source(j, chat.id))

    async def answer(*_a):
        # The journal is faster than MC's note.
        j.write(j.line("request_closed", key=key, turn="t1", status="expired", answer=None))
        await to_end(source(j, chat.id))
        if outcome != "ok":
            raise AcpChatUnreachableError("timeout")
        return {"ok": True, "status": "answered"}

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(answer=answer))
    with contextlib.suppress(AcpChatUnreachableError):
        await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Yes"})
    for task in list(chat_messages.LATER):
        await task
    async with _db() as s:
        assert (await s.exec(select(ChatSentAnswer))).one().taken is taken
    said = await _shown(chat.id, key)
    assert (said["status"], said.get("undelivered", False)) == (status, not taken)


async def test_of_two_answers_the_one_that_arrived_counts(tmp_path):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "No"}, taken=True)
    await answered_in_mc(chat.id, {"q": "Yes"}, taken=False)
    said = await feed(j, chat, opened(j), closed(j, None, "expired"))
    assert (said["status"], said["answer"], said["differs"]) == ("answered", {"q": "No"}, True)


async def test_a_question_mc_never_saw_says_so(tmp_path):
    j, chat = await _start(tmp_path)
    await answered_in_mc(chat.id, {"q": "Yes"})
    said = await feed(j, chat, opened(j, WIPE), closed(j, {"q": "Yes"}))
    assert (said["record"], said["question_unproven"]) == ("mc", True)
    j2, chat2 = await _start(tmp_path / "b")
    await answered_in_mc(chat2.id, {"q": "Yes"}, asked={"type": "question", **KEEP})
    assert "question_unproven" not in await feed(j2, chat2, opened(j2), closed(j2, {"q": "Yes"}))


# ── A4: stored late ──────────────────────────────────────────────────────


@pytest.mark.parametrize("what", ["message", "answer"])
async def test_a_failing_repair_is_no_failing_store(tmp_path, make_agent, monkeypatch, caplog, what):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    chat = await core_chat("n", legacy_agent_id=agent.id, agent_default=True)
    monkeypatch.setattr(chat_messages, "LATER_S", (0.01, 0.01, 0.01))
    tries = []

    async def settle(chat_id, key):
        tries.append((chat_id, key))
        if len(tries) < 3:
            raise RuntimeError("locked")

    def gone():
        raise OperationalError("x", {}, Exception("gone"))

    async def yes(*_a, **_k):
        monkeypatch.setattr(database, "async_session_maker", _db)
        return {"ok": True, "status": "answered", "delivery": {"state": "handed_over", "attempt": 1}}

    monkeypatch.setattr(words, "settle", settle)
    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(prompt=yes, answer=yes))
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: {"commands": []})
    monkeypatch.setattr(database, "async_session_maker", gone)
    if what == "message":
        await agent_chat_input.send_text(agent, "precious", origin="operator")
    else:
        await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Red"})
    for task in list(chat_messages.LATER):
        await task
    async with _db() as s:
        assert len((await s.exec(select(ChatSentMessage if what == "message" else ChatSentAnswer))).all()) == 1
    assert len(tries) == 3 and {t[0] for t in tries} == {chat.id}
    assert not any("has no record" in r.message for r in caplog.records)


# ── Who wrote it ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("kw, origin", [
    ({"origin": "operator"}, "operator"), ({"origin": "request"}, "request"), ({"written_by": "voice"}, "voice"),
    ({}, None), ({"origin": "made up"}, None)])
async def test_who_wrote_a_message_that_came_by_agent(tmp_path, make_agent, monkeypatch, kw, origin):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    j, chat = await _start(tmp_path, legacy_agent_id=agent.id, agent_default=True)
    wire = []

    async def prompt(text, mode=None, origin=None, context=None, message_id=None):
        wire.append(origin)
        return {"ok": True, "delivery": {"state": "handed_over", "attempt": 1}}

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(prompt=prompt))
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: {"commands": []})
    await agent_chat_input.send_text(agent, "hello", **kw)
    async with _db() as s:
        (row,) = (await s.exec(select(ChatSentMessage))).all()
    assert row.origin == origin and wire == [kw.get("origin")], "the agent hears what it heard before"
    j.write(j.user(row.message_id, "hello", origin="operator"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id, f"msg:{row.message_id}"))["origin"] == origin


async def test_a_place_cannot_say_voice_or_request(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.user("m1", "x", origin="voice"), j.user("m2", "y", origin="request"))
    await to_end(source(j, chat.id))
    assert [e["event"]["record"] for e in await entries(chat.id)] == ["none", "none"]

