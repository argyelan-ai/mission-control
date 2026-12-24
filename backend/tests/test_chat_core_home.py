"""With ``on`` a chat that was handed over is written into the record and
every other one goes on in the shadow (``chat_core/home.py``)."""
from __future__ import annotations

from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatSentAnswer, ChatSentMessage, ChatSession, ChatSetAside
from app.services import chat_messages, chat_record
from app.services.chat_core import home, ingest, shadow, words, write
from app.utils import utcnow
from tests.chat_journal_kit import core_chat, entries, source, to_end
from tests.test_chat_core_answers import KEEP
from tests.test_chat_core_words import Now, _row_in_mc
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.usefixtures("flag_on", "on")]


@pytest.fixture
async def on(monkeypatch):
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)
    async with _db() as s:
        await s.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
        await words._begin(s)
        await s.commit()


async def _chat(tmp_path, *, handed_over: bool):
    j = Now(tmp_path)
    j.open()
    return j, await core_chat(j.native, writer=write.CORE if handed_over else None)


async def _keys(chat_id) -> tuple[list[str], list[str]]:
    """``(record, shadow)``"""
    async with shadow.shadow_session() as s:
        known = await s.get(Chat, chat_id) is not None
    record, other = await entries(chat_id), await entries(chat_id, shadow.shadow_session) if known else []
    return [e["key"] for e in record], [e["key"] for e in other]


async def test_each_chat_has_its_entries_in_one_place(tmp_path):
    j1, mine = await _chat(tmp_path, handed_over=True)
    j2, other = await _chat(tmp_path, handed_over=False)
    for j, chat in ((j1, mine), (j2, other)):
        await _row_in_mc(chat.id)
        j.write(j.user("m1", "MC's words"))
        await to_end(source(j, chat.id))
    assert await _keys(mine.id) == (["msg:m1"], []) and await _keys(other.id) == ([], ["msg:m1"])
    async with _db() as s:
        rows = {r.chat_id: r for r in (await s.exec(select(ChatSession))).all()}
    assert (rows[mine.id].writer, rows[other.id].writer, rows[other.id].journal_offset) == ("core", None, 0), \
        "today's writers keep the other chat"


@pytest.mark.parametrize("handed_over", [True, False])
async def test_what_asks_for_an_entry_finds_it_where_it_is(tmp_path, handed_over):
    j, chat = await _chat(tmp_path, handed_over=handed_over)
    for message_id in ("m1", "m2"):
        await _row_in_mc(chat.id, message_id, state="queued")
    j.write(j.user("m1", "MC's words"), j.user("m3", "late"),
            j.line("request_opened", key="req:el-1", turn="t1", request="question", data=KEEP))
    await to_end(source(j, chat.id))
    async with _db() as s:
        assert [r.message_id for r in await chat_messages._waiting_rows(s, chat.id, "queued")] == ["m2"], \
            "an answered message does not wait, also when its entry is only in the shadow"
    async with await home.session_of(chat.id) as s:
        assert await ingest.question_in(s, chat.id, "req:el-1") == ({"type": "question", **KEEP}, False)
    await _row_in_mc(chat.id, "m3", "late")
    await words.settle(chat.id, "m3")
    async with await home.session_of(chat.id) as s:
        (row,) = (await s.exec(select(ChatEvent).where(ChatEvent.source_key == "msg:m3"))).all()
    assert row.payload["record"] == "mc" and shadow.is_shadow(s) is not handed_over


@pytest.mark.parametrize("handed_over", [True, False])
async def test_a_clear_keeps_the_words_of_what_began_after_it(tmp_path, handed_over):
    j, chat = await _chat(tmp_path, handed_over=handed_over)
    now = utcnow()
    for message_id in ("m1", "m2"):
        await _row_in_mc(chat.id, message_id)
    j.write(j.user("m1", "MC's words"))
    await to_end(source(j, chat.id))
    async with _db() as s:
        for row in (await s.exec(select(ChatSentMessage))).all():
            row.accepted_at = now - timedelta(days=60)
        (await s.get(Chat, chat.id)).cleared_at = now - timedelta(days=40)
        await s.commit()
    async with _db() as s:
        await chat_record.purge_cleared(s)
        assert [r.message_id for r in (await s.exec(select(ChatSentMessage))).all()] == ["m1"]


async def test_back_to_shadow_finds_the_entries_of_a_chat_that_was_handed_over(tmp_path, monkeypatch):
    """The way out when the core as a whole makes trouble."""
    j, chat = await _chat(tmp_path, handed_over=True)
    await _row_in_mc(chat.id, state="queued")
    j.write(j.user("m1", "MC's words"))
    await to_end(source(j, chat.id))
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    async with _db() as s:
        assert await chat_messages._waiting_rows(s, chat.id, "queued") == []
    j.write(j.user("m2", "said then"))
    await to_end(source(j, chat.id))
    assert await _keys(chat.id) == (["msg:m1"], ["msg:m1", "msg:m2"]), "the record rests, and the shadow has all of it"
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    await to_end(source(j, chat.id))
    assert (await _keys(chat.id))[0] == ["msg:m1", "msg:m2"], "switched on again it goes on where it was"


async def test_a_session_of_the_core_that_belongs_to_another_chat_is_given_back(tmp_path):
    """MC pinned it to a chat that nobody has moved. That chat stays as it
    is; what the core had written is set aside, and the shadow begins anew."""
    j, chat = await _chat(tmp_path, handed_over=True)
    j.write(j.user("m1", "x"))
    await to_end(source(j, chat.id))
    target = await core_chat("other", writer=None)
    async with _db() as s:
        assert not await home.in_record(s, target.id)
        await chat_record._move_session(s, await s.get(ChatSession, chat.session), await s.get(Chat, target.id))
        await s.commit()
        assert not await home.in_record(s, target.id)
        assert [r.source_key for r in (await s.exec(select(ChatSetAside))).all()] == ["msg:m1"]
        assert (await s.get(Chat, target.id)).core_since is None
    j.write(j.user("m2", "y"))
    await to_end(source(j, target.id))
    assert await _keys(target.id) == ([], ["msg:m1", "msg:m2"])


async def test_a_move_in_the_shadow_hands_nothing_over(tmp_path):
    j, chat = await _chat(tmp_path, handed_over=False)
    j.write(j.user("m1", "x"))
    await to_end(source(j, chat.id))
    target = await core_chat("other", writer=None)
    j.write(j.user("m2", "y"))
    await to_end(source(j, target.id))
    assert await _keys(target.id) == ([], ["msg:m1", "msg:m2"])
    async with _db() as s:
        assert not await home.in_record(s, target.id)
    async with shadow.shadow_session() as s:
        assert (await s.get(Chat, target.id)).core_since is None


@pytest.mark.parametrize("handed_over", [True, False])
async def test_an_answer_is_kept_with_the_question_where_that_stands(tmp_path, monkeypatch, handed_over):
    j, chat = await _chat(tmp_path, handed_over=handed_over)
    j.write(j.line("request_opened", key="req:el-1", turn="t1", request="question", data=KEEP))
    await to_end(source(j, chat.id))

    async def bound(*_a):
        return chat.id

    monkeypatch.setattr(chat_messages, "_chat_of", bound)
    row = ChatSentAnswer(request_key="req:el-1", action="decline", at=utcnow())
    question = {"type": "question", **KEEP}
    await chat_messages._keep_with_question(None, None, row, words.fingerprint(question))
    async with _db() as s:
        assert [a.asked for a in (await s.exec(select(ChatSentAnswer))).all()] == [question]
