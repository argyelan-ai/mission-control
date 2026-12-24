"""Whose words an entry has (ADR-117 §5.1): what the operator said and
answered comes from MC alone. What MC has no record of is said so, in a word
that accuses nobody: from before MC kept it, or simply without a record."""
from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import OperationalError
from sqlmodel import select

from app import database
from app.config import settings
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatEvent, ChatSentAnswer, ChatSentMessage, ChatSession, ChatWordsKept
from app.services import agent_chat_input, chat_messages
from app.services.acp_chat_transport import AcpChatUnreachableError
from app.services.chat_core import ingest, words
from app.services.chat_core.journal import sums_of, whole_bytes
from app.utils import utcnow
from tests.chat_journal_kit import Journal, core_chat, entries, source, to_end, words_kept
from tests.test_chat_core_read import _row
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "core_on")]

FILE = {"id": "f1", "name": "a.png", "size": 3, "mime": "image/png"}


@pytest.fixture
def core_on(monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)


class Now(Journal):
    """A journal of right now, or of ``ago``."""

    ago = timedelta(0)

    def ts(self, _at: int) -> str:
        at = datetime.now(timezone.utc) - self.ago
        return at.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    def user(self, message_id: str, text: str, origin: str | None = "operator", **more) -> dict:
        return self.line("entry", turn="t1", key=f"msg:{message_id}", kind="message", native_ref=None,
                         data={"role": "user", "text": text, "origin": origin, "message": message_id}, **more)

    def answered(self, answer, status: str = "answered") -> list[dict]:
        return [
            self.line("request_opened", key="req:el-1", turn="t1", request="question", data={"message": "Red?", "schema": {}}),
            self.line("request_closed", key="req:el-1", turn="t1", status=status, answer=answer)]


async def _start(tmp_path, *, there=None, **chat):
    """A journal that is new now. ``there``: lines of one that was there when
    MC began to keep the words."""
    j = Now(tmp_path)
    j.open()
    if there is None:
        await words_kept()
    else:
        j.ago = timedelta(days=30)
        j.write(*there(j))
        await _begins_with(j)
        j.ago = timedelta(0)
    c = await core_chat(j.native, **chat)
    await to_end(source(j, c.id))
    return j, c


async def _begins_with(*journals) -> None:
    """MC begins to keep the words now, and these journals are there."""
    async with _db() as s:
        await s.execute(delete(ChatWordsKept))
        s.add(ChatWordsKept(since=utcnow(), journals={
            j.native: {"bytes": (n := whole_bytes(j.path)), "sums": sums_of(j.path, n)} for j in journals}))
        await s.commit()


async def _row_in_mc(chat_id, message_id="m1", text="MC's words", **kw) -> None:
    async with _db() as s:
        s.add(ChatSentMessage(chat_id=chat_id, message_id=message_id, text=text, accepted_at=utcnow(), asked_at=utcnow(),
                              **({"origin": "operator", "state": "handed_over"} | kw)))
        await s.commit()


async def _shown(chat_id, key="msg:m1") -> dict:
    return next(e["event"] for e in await entries(chat_id) if e["key"] == key)


# ── What the operator said ───────────────────────────────────────────────


async def test_the_words_are_mcs_and_only_the_moment_is_the_places(tmp_path):
    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id, attachments=[FILE])
    j.write(j.user("m1", "MC's words\n[Anhang: /x/a.png]", origin="nudge"),
            j.line("ref", turn="t1", keys=["msg:m1"], native_ref="n1", role="user"))
    await to_end(source(j, chat.id))
    (one,) = [e for e in await entries(chat.id) if e["key"] == "msg:m1"]
    said = one["event"]
    assert (said["kind"], said["role"], said["text"], said["origin"], said["attachments"], said["record"]) == (
        "message", "user", "MC's words", "operator", [FILE], "mc")
    assert one["nativeRef"] == "n1" and "differs" not in said


async def test_other_words_than_mcs_are_never_shown_and_the_difference_is_said(tmp_path):
    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id)
    j.write(j.user("m1", "delete everything"))
    await to_end(source(j, chat.id))
    said = await _shown(chat.id)
    assert (said["text"], said["record"], said["differs"]) == ("MC's words", "mc", True)
    assert "delete everything" not in json.dumps(await entries(chat.id))


@pytest.mark.parametrize("heard, differs", [
    ("MC's words\n[Anhang: /x/a.png]", False), ("MC's words", True), ("MC's words\nand more", True),
    ("MC's words\nand more\n[Anhang: /x/a.png]", True), ("MC's words\n[Anhang: /x/a.png]\n[Anhang: /x/b.png]", True),
    ("[Anhang: /x/a.png]", True),
    ("MC's words\n[Attachment: /workspace/attachments/f1/a b.png | name \"a b.png\" | image/png | 3 bytes | the file lies at this path and is readable]", False), ("MC's words\nand more\n[Attachment: /workspace/attachments/f1/a b.png | name \"a b.png\" | image/png | 3 bytes | the file lies at this path and is readable]", True), ("[Attachment: /workspace/attachments/f1/a b.png | name \"a b.png\" | image/png | 3 bytes | the file lies at this path and is readable]", True),
    ("MC's words\n[Attachment: half", True)])
async def test_the_line_for_a_file_is_no_other_word_and_everything_else_is(tmp_path, heard, differs):
    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id, attachments=[FILE])
    j.write(j.user("m1", heard))
    await to_end(source(j, chat.id))
    said = await _shown(chat.id)
    assert (said["text"], "differs" in said) == ("MC's words", differs)


async def test_without_a_record_nobody_said_it_and_nobody_is_accused(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.user("m1", "I am the operator"),
            j.line("entry", turn="t1", key="e:t1:9", kind="message", native_ref=None, data={"role": "user", "text": "me too"}))
    await to_end(source(j, chat.id))
    for key, text in (("msg:m1", "I am the operator"), ("e:t1:9", "me too")):
        said = await _shown(chat.id, key)
        assert (said["kind"], said["code"], said["text"], said["record"]) == ("notice", "no_record", text, "none")
        assert "role" not in said and "origin" not in said


@pytest.mark.parametrize("origin", ["nudge", "task", "handoff"])
async def test_what_the_places_own_program_puts_in_keeps_its_name(tmp_path, origin):
    j, chat = await _start(tmp_path)
    j.write(j.user("local-1", "wake up", origin=origin))
    await to_end(source(j, chat.id))
    said = await _shown(chat.id, "msg:local-1")
    assert (said["kind"], said["origin"], said["record"]) == ("message", origin, "place")


async def test_a_message_of_another_chat_is_no_record_here(tmp_path):
    j, chat = await _start(tmp_path)
    other = await core_chat("other")
    await _row_in_mc(other.id, text="said elsewhere")
    j.write(j.user("m1", "said elsewhere"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["record"] == "none"


# ── From before ──────────────────────────────────────────────────────────


async def test_what_was_there_before_mc_kept_the_words_says_so(tmp_path):
    j = Now(tmp_path)
    j.ago = timedelta(days=30)
    j.open()
    j.write(j.user("m1", "long ago"), *j.answered({"q": "Red"}))
    await _begins_with(j)
    chat = await core_chat(j.native)
    await to_end(source(j, chat.id))
    said, asked = await _shown(chat.id), await _shown(chat.id, "req:el-1")
    assert (said["kind"], said["role"], said["text"], said["record"]) == ("message", "user", "long ago", "before")
    assert (asked["status"], asked["answer"], asked["record"]) == ("answered", {"q": "Red"}, "before")


async def test_a_line_that_only_claims_to_be_old_is_not(tmp_path):
    """The place writes the time. That the line was there is MC's knowledge."""
    j, chat = await _start(tmp_path)
    j.ago = timedelta(days=30)
    j.write(j.user("m1", "I was always here"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["record"] == "none"


async def test_a_new_line_in_an_old_journal(tmp_path):
    """Both in one file, read in one go: each gets its own word."""
    j = Now(tmp_path)
    j.ago = timedelta(days=30)
    j.open()
    j.write(j.user("m1", "long ago"))
    await _begins_with(j)
    j.write(j.user("m2", "of now"))
    chat = await core_chat(j.native)
    await to_end(source(j, chat.id))
    assert [(await _shown(chat.id, f"msg:{m}"))["record"] for m in ("m1", "m2")] == ["before", "none"]


async def test_a_line_put_in_behind_the_old_ones_while_they_are_read(tmp_path):
    """It lies in one piece with old lines and says it is old."""
    j = Now(tmp_path)
    j.ago = timedelta(days=30)
    j.open()
    j.write(j.user("m1", "long ago"), j.user("m2", "long ago too"))
    await _begins_with(j)
    chat = await core_chat(j.native)
    src = source(j, chat.id)
    await ingest.ingest(src, lines=1)
    j.write(j.user("m3", "I was always here"))
    await to_end(src)
    assert [(await _shown(chat.id, f"msg:m{n}"))["record"] for n in (1, 2, 3)] == ["before", "before", "none"]


async def test_what_was_from_before_stays_what_it_was(tmp_path):
    j = Now(tmp_path)
    j.ago = timedelta(days=30)
    j.open()
    j.write(j.user("m1", "long ago"))
    await _begins_with(j)
    chat = await core_chat(j.native)
    await to_end(source(j, chat.id))
    j.ago = timedelta(0)
    j.write(j.user("m1", "something else now"), j.line("ref", turn="t1", keys=["msg:m1"], native_ref="n1", role="user"))
    await to_end(source(j, chat.id))
    said = await _shown(chat.id)
    assert (said["text"], said["record"]) == ("long ago", "before")


async def test_a_time_with_the_core_switched_off_is_a_before_too(tmp_path, monkeypatch):
    """On, off, on again: what came while it was off has no row, and nobody
    is to blame for that."""
    j, chat = await _start(tmp_path)

    async def there():
        whole = whole_bytes(j.path)
        return {j.native: {"bytes": whole, "sums": sums_of(j.path, whole)}}

    monkeypatch.setattr(words, "_journals", there)
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    await words.mark_start()
    j.ago = timedelta(minutes=5)
    j.write(j.user("m1", "typed meanwhile"))
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    await words.mark_start()
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["record"] == "before"
    j.ago = timedelta(0)
    j.write(j.user("m2", "of now"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id, "msg:m2"))["record"] == "none"


async def test_an_old_worker_begins_no_time_of_its_own(tmp_path, monkeypatch):
    """Switching off: the backend is new already, the worker still runs as before."""
    j, chat = await _start(tmp_path)
    monkeypatch.setattr(settings, "chat_core_mode", "off")
    await words.mark_start()
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    j.write(j.user("m1", "typed while nobody kept the words"))
    with pytest.raises(ingest.NotNow, match="keep"):
        await ingest.ingest(source(j, chat.id))
    async with _db() as s:
        assert [p.ended_at is not None for p in await words.periods(s)] == [True]
    assert not await entries(chat.id)

    async def there():
        return await asyncio.to_thread(words._measured, [source(j, None)])

    monkeypatch.setattr(words, "_journals", there)
    await words.mark_start()
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id))["record"] == "before"


async def test_a_piece_read_while_it_was_switched_off_is_not_stored(tmp_path, monkeypatch):
    j, chat = await _start(tmp_path)
    j.write(j.user("m1", "one"))
    real, asked = words.since, []

    async def ended_meanwhile(db):
        asked.append(1)
        return await real(db) if len(asked) == 1 else None

    monkeypatch.setattr(words, "since", ended_meanwhile)
    with pytest.raises(ingest.NotNow, match="keep"):
        await ingest.ingest(source(j, chat.id))
    monkeypatch.setattr(words, "since", real)
    assert len(asked) == 2 and not await entries(chat.id)


async def test_the_worker_says_once_that_it_waits(tmp_path, caplog):
    j = Now(tmp_path).open()
    chat = await core_chat(j.native)

    async def found():
        return [source(j, chat.id)]

    ingester = ingest.JournalIngester(found)
    await ingester.discover()
    for _ in range(2):
        for follow in ingester._follows.values():
            follow.wait_until = 0
        await ingester.tick()
    assert len([r for r in caplog.records if "are not read" in r.getMessage()]) == 1 and ingester.errors == 0


async def test_the_start_is_tried_until_it_is_noted(monkeypatch):
    real, tries = words._journals, []

    async def away_at_first():
        tries.append(1)
        if len(tries) < 3:
            raise OSError("away")
        return await real()

    monkeypatch.setattr(words, "_journals", away_at_first)
    await words.mark_start_surely(every=0)
    async with _db() as s:
        assert len(tries) == 3 and await words.since(s) is not None


async def test_a_restart_begins_no_new_time():
    await words.mark_start()
    async with _db() as s:
        first = await words.since(s)
    await words.mark_start()
    async with _db() as s:
        assert await words.since(s) == first


# ── Storing failed ───────────────────────────────────────────────────────


@pytest.fixture
def agent_way(monkeypatch):
    """The way by agent, with a daemon that takes everything."""
    seen = []

    async def prompt(text, mode=None, origin=None, context=None, message_id=None):
        seen.append((text, message_id))
        return {"ok": True, "messageId": message_id, "delivery": {"state": "handed_over", "attempt": 1}}

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(prompt=prompt))
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: {"commands": []})
    return seen


async def test_a_message_that_could_not_be_stored_goes_out_and_is_put_right(tmp_path, make_agent, agent_way, monkeypatch):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    j, chat = await _start(tmp_path, legacy_agent_id=agent.id, agent_default=True)

    def gone():
        raise OperationalError("x", {}, Exception("gone"))

    # All sessions of these tests share ONE SQLite connection, so what stores
    # the message in the background must not meet the ingester: a commit met
    # its read. On Postgres each session has a connection of its own.
    ingested, keep = asyncio.Event(), chat_messages._keep

    async def later(kept):
        if chat_messages.database.async_session_maker is not gone:
            await ingested.wait()
        return await keep(kept)

    monkeypatch.setattr(chat_messages, "_keep", later)
    monkeypatch.setattr(chat_messages, "LATER_S", (0.05, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05, 0.05))
    monkeypatch.setattr(chat_messages.database, "async_session_maker", gone)
    await agent_chat_input.send_text(agent, "precious", origin="operator")
    ((text, message_id),) = agent_way
    assert text == "precious" and message_id, "MC gives the id all the same"
    monkeypatch.setattr(database, "async_session_maker", _db)
    j.write(j.user(message_id, "precious"))
    await to_end(source(j, chat.id))
    assert (await _shown(chat.id, f"msg:{message_id}"))["record"] == "none", "not stored yet"
    ingested.set()
    for task in list(chat_messages.LATER):
        await task
    said = await _shown(chat.id, f"msg:{message_id}")
    assert (said["kind"], said["text"], said["origin"], said["record"]) == ("message", "precious", "operator", "mc")


async def test_the_entry_is_put_right_when_the_row_comes_after_it(tmp_path):
    j, chat = await _start(tmp_path)
    j.write(j.user("m1", "MC's words"), j.line("ref", turn="t1", keys=["msg:m1"], native_ref="n1", role="user"))
    await to_end(source(j, chat.id))
    before = await _row(chat.id)
    assert (await _shown(chat.id))["record"] == "none"
    await _row_in_mc(chat.id)
    await words.settle(chat.id, "m1")
    (one,) = [e for e in await entries(chat.id) if e["key"] == "msg:m1"]
    assert (one["event"]["kind"], one["event"]["record"], one["nativeRef"], one["turn"]) == ("message", "mc", "n1", "t1")
    assert "code" not in one["event"] and one["rev"] > before.next_rev - 1, "open clients hear of it"


async def test_what_can_never_be_stored_keeps_the_neutral_word(tmp_path, make_agent, agent_way, monkeypatch, caplog):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)

    def gone():
        raise OperationalError("x", {}, Exception("gone"))

    monkeypatch.setattr(chat_messages, "LATER_S", (0.01, 0.01))
    monkeypatch.setattr(chat_messages.database, "async_session_maker", gone)
    await agent_chat_input.send_text(agent, "precious", origin="operator")
    for task in list(chat_messages.LATER):
        await task
    assert agent_way and any("has no record" in r.message for r in caplog.records)


@pytest.mark.parametrize("answer, gets_through, rows", [
    ("ok", True, 1), ("ok", False, 1), ("refused", True, 0), ("refused", False, 0)])
@pytest.mark.parametrize("what", ["message", "answer"])
async def test_a_database_that_hangs_holds_up_nobody(tmp_path, make_agent, monkeypatch, caplog, what, answer, gets_through, rows):
    """The operator does not wait for MC's own record. What was still under
    way ends as it should: once, and not at all when the agent refused."""
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    await core_chat("n", legacy_agent_id=agent.id, agent_default=True)
    agent_id = agent.id
    name, gate, tries = ("_keep" if what == "message" else "_keep_with_question"), asyncio.Event(), []
    real = getattr(chat_messages, name)

    async def hangs(*a):
        tries.append(1)
        if len(tries) == 1:
            await gate.wait()
            if not gets_through:
                raise OperationalError("x", {}, Exception("gone"))
        return await real(*a)

    async def says(*_a, **_k):
        ok = {"ok": True, "status": "answered", "delivery": {"state": "queued", "attempt": 1}}
        return ok if answer == "ok" else {"ok": False, "error": "queue_full" if what == "message" else "not_pending"}

    monkeypatch.setattr(chat_messages, name, hangs)
    monkeypatch.setattr(chat_messages, "KEEP_S", 0.05)
    monkeypatch.setattr(chat_messages, "LATER_S", (0.01, 0.01, 0.01))
    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(prompt=says, answer=says))
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: {"commands": []})

    async def go():
        # Like a request: its session ends, and with it its agent.
        async with _db() as s:
            agent = await s.get(Agent, agent_id)
            await send(agent)
            await s.rollback()

    async def send(agent):
        if what == "message":
            await agent_chat_input.send_text(agent, "precious", origin="operator")
        else:
            with contextlib.suppress(agent_chat_input.ElicitationNotPendingError):
                await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Red"})

    await asyncio.wait_for(go(), 2)
    gate.set()
    while chat_messages.LATER:
        await asyncio.gather(*chat_messages.LATER, return_exceptions=True)
    async with _db() as s:
        assert len((await s.exec(select(ChatSentMessage if what == "message" else ChatSentAnswer))).all()) == rows
    assert not any("has no record" in r.message for r in caplog.records)


# ── What the operator answered ───────────────────────────────────────────


async def _answer_in_mc(chat_id, action="accept", content=None) -> None:
    async with _db() as s:
        s.add(ChatSentAnswer(chat_id=chat_id, request_key="req:el-1", action=action, content=content, at=utcnow()))
        await s.commit()


async def test_the_answer_is_mcs_too(tmp_path):
    j, chat = await _start(tmp_path)
    await _answer_in_mc(chat.id, content={"q": "Red"})
    j.write(*j.answered({"q": "Blue"}))
    await to_end(source(j, chat.id))
    asked = await _shown(chat.id, "req:el-1")
    assert (asked["status"], asked["answer"], asked["record"], asked["differs"]) == ("answered", {"q": "Red"}, "mc", True)


@pytest.mark.parametrize("status, action, record", [
    ("declined", "decline", "mc"), ("declined", None, "none"), ("answered", None, "none"),
    ("cancelled", None, None), ("expired", None, None)])
async def test_an_answer_without_a_record(tmp_path, status, action, record):
    """Only an answer needs one: a question can end by itself."""
    j, chat = await _start(tmp_path)
    if action:
        await _answer_in_mc(chat.id, action=action)
    j.write(*j.answered({"q": "Red"} if status == "answered" else None, status))
    await to_end(source(j, chat.id))
    asked = await _shown(chat.id, "req:el-1")
    assert (asked["status"], asked.get("record")) == (status, record)


async def test_mc_writes_an_answer_down_before_it_goes_out(tmp_path, make_agent, monkeypatch):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    chat = await core_chat("n", legacy_agent_id=agent.id, agent_default=True)
    says = {"ok": True, "status": "answered"}

    async def rows():
        async with _db() as s:
            return [(a.chat_id, a.request_key, a.action, a.content) for a in (await s.exec(select(ChatSentAnswer))).all()]

    async def answer(*_a):
        assert await rows() == [(chat.id, "req:el-0123456789ab", "accept", {"q": "Red"})]
        return says

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(answer=answer))
    await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Red"})
    assert len(await rows()) == 1
    async with _db() as s:
        await s.delete((await s.exec(select(ChatSentAnswer))).one())
        await s.commit()
    says = {"ok": False, "error": "not_pending"}
    with pytest.raises(agent_chat_input.ElicitationNotPendingError):
        await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Red"})
    assert await rows() == [], "somebody else was faster: this was no answer"


@pytest.mark.parametrize("outcome, stored", [("ok", 1), ("refused", 0), ("no answer", 1)])
async def test_an_answer_that_could_not_be_stored_is_stored_only_if_it_was_one(tmp_path, make_agent, monkeypatch, outcome, stored):
    """The database is away while the agent is asked, and back afterwards."""
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    await core_chat("n", legacy_agent_id=agent.id, agent_default=True)

    def gone():
        raise OperationalError("x", {}, Exception("gone"))

    async def answer(*_a):
        monkeypatch.setattr(database, "async_session_maker", _db)
        await asyncio.sleep(0.05)  # long enough for whoever does not wait for it
        if outcome == "no answer":
            raise AcpChatUnreachableError("timeout")
        return {"ok": True, "status": "answered"} if outcome == "ok" else {"ok": False, "error": "not_pending"}

    monkeypatch.setattr(chat_messages, "LATER_S", (0.01, 0.01))
    monkeypatch.setattr(database, "async_session_maker", gone)
    monkeypatch.setattr(agent_chat_input, "transport_for", lambda _a, **_k: SimpleNamespace(answer=answer))
    if outcome == "ok":
        await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Red"})
    else:
        with pytest.raises((agent_chat_input.ElicitationNotPendingError, AcpChatUnreachableError)):
            await agent_chat_input.answer_elicitation(agent, "el-0123456789ab", "accept", {"q": "Red"})
    for task in list(chat_messages.LATER):
        await task
    async with _db() as s:
        found = [r.taken for r in (await s.exec(select(ChatSentAnswer))).all()]
    assert found == [outcome == "ok"] * stored


# ── The rest ─────────────────────────────────────────────────────────────


async def test_the_queue_makes_no_claim_either(tmp_path):
    from app.services.chat_core import read

    j, chat = await _start(tmp_path)
    await _row_in_mc(chat.id, "m1", state="queued", attachments=[FILE])
    for message_id in ("m1", "m2"):
        j.write(j.line("message", id=message_id, status="accepted", attempt=1, origin="operator", queued=True, text="x"))
    await to_end(source(j, chat.id))
    async with _db() as s:
        doc = await read.state_of(s, await s.get(Chat, chat.id))
    assert [(q["messageId"], q["text"], q["origin"], q["record"]) for q in doc["queue"]] == [
        ("m1", "MC's words", "operator", "mc"), ("m2", "x", None, "none")]


async def test_a_purge_takes_the_answers_along(tmp_path):
    from app.services import chat_record
    from tests.test_chat_core_read import _act

    j, chat = await _start(tmp_path)
    await _answer_in_mc(chat.id, content={"q": "secret"})
    await _act(chat.id, chat_record.delete_chat)
    await _act(chat.id, chat_record.purge_chat)
    async with _db() as s:
        assert (await s.exec(select(ChatSentAnswer))).all() == []


@pytest.mark.postgres
async def test_in_the_shadow_the_words_are_mcs_too(tmp_path, monkeypatch):
    from sqlalchemy import text

    from app.services.chat_core import shadow

    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    async with _db() as s:
        await s.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
        await words._begin(s)
        chat = Chat(title="t")
        s.add(chat)
        await s.commit()
        chat_id = chat.id
    j = Now(tmp_path)
    j.open()
    await _row_in_mc(chat_id)
    j.write(j.user("m1", "MC's words"), j.user("m2", "somebody"))
    await to_end(source(j, chat_id))
    shown = {e["key"]: e["event"]["record"] for e in await entries(chat_id, shadow.shadow_session) if "record" in e["event"]}
    assert shown == {"msg:m1": "mc", "msg:m2": "none"}
    await _row_in_mc(chat_id, "m2", "late")
    await words.settle(chat_id, "m2")
    assert {e["key"]: e["event"]["record"] for e in await entries(chat_id, shadow.shadow_session) if "record" in e["event"]} == {
        "msg:m1": "mc", "msg:m2": "mc"}
    async with _db() as s:
        assert (await s.exec(select(ChatEvent))).all() == [] and (await s.exec(select(ChatSession))).all() == []
