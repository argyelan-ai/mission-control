"""What the operator deletes for good is gone everywhere in the database, the
shadow included, whatever the switches of the chat core say by then."""
from __future__ import annotations

import asyncio
from datetime import timedelta

import pytest
from sqlalchemy import text

from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatMove, ChatSentAnswer, ChatSentMessage, ChatSession, ChatSetAside, ChatStop
from app.services import chat_record
from app.services.chat_core import shadow
from app.utils import utcnow
from tests.chat_journal_kit import source, to_end
from tests.conftest import test_engine
from tests.test_chat_core_shadow import clean_shadow, shadow_chat, shadow_mode  # noqa: F401 — fixtures used by name
from tests.test_chat_core_words import Now
from tests.test_chat_core_write import _db

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.usefixtures("shadow_mode")]

WORD = "nevermore"


async def _where() -> set[str]:
    """Every table of the database that has the word in any of its columns."""
    async with test_engine.connect() as c:
        tables = (await c.execute(text(
            "SELECT table_schema, table_name FROM information_schema.tables "
            "WHERE table_type = 'BASE TABLE' AND table_schema NOT IN ('pg_catalog', 'information_schema')"))).all()
        return {f"{s}.{t}" for s, t in tables if (await c.execute(text(
            f'SELECT 1 FROM "{s}"."{t}" x WHERE x::text ILIKE :w LIMIT 1'), {"w": f"%{WORD}%"})).first()}


@pytest.fixture
async def chat(tmp_path):
    """The word is in every place a chat has for words."""
    chat_id = await shadow_chat()
    async with _db() as s:
        (await s.get(Chat, chat_id)).title = f"{WORD} title"
        await s.commit()
    j = Now(tmp_path / WORD)
    j.open()
    j.write(
        j.user("m-1", f"{WORD} typed"), j.say("e:t1:1", f"{WORD} answered"), *j.answered({"q": WORD}),
        j.line("message", id="m-2", status="accepted", queued=True, attempt=1, origin="operator", text=f"{WORD} waits"),
        j.line("state", title=f"{WORD} title"))
    await to_end(source(j, chat_id))
    now = utcnow()
    async with _db() as s:
        row = ChatSession(chat_id=chat_id, native_session_id="n-1", transcript_path=f"/x/{WORD}", cwd=f"/x/{WORD}")
        s.add(row)
        await s.flush()
        s.add(ChatEvent(chat_id=chat_id, session_id=row.id, seq=1, rev=1, source_key="k", kind="message",
                        payload={"text": WORD}, search_text=WORD, ts=now))
        s.add(ChatSentMessage(chat_id=chat_id, message_id="m-1", text=WORD, accepted_at=now, asked_at=now))
        s.add(ChatSentAnswer(chat_id=chat_id, request_key="req:el-1", action="accept", content={"q": WORD}, asked={"m": WORD}, at=now))
        s.add(ChatStop(chat_id=chat_id, stop_id=row.id, at=now, answer={"text": WORD}))
        move = ChatMove(chat_id=chat_id, direction="there", at=now, counts={"said": WORD})
        s.add(move)
        await s.flush()
        s.add(ChatSetAside(move_id=move.id, id=row.id, chat_id=chat_id, session_id=row.id, seq=2, rev=2, source_key="a", kind="message",
                           payload={"text": WORD}, search_text=WORD, ts=now, created_at=now))
        await s.commit()
    return chat_id, j


HELD = {"public.chats", "public.chat_sessions", "public.chat_events", "public.chat_sent_messages", "public.chat_sent_answers",
        "public.chat_stops", "public.chat_moves", "public.chat_set_aside", "chat_shadow.chats", "chat_shadow.chat_sessions", "chat_shadow.chat_events"}


async def _purge(chat_id) -> None:
    async with _db() as s:
        row = await s.get(Chat, chat_id)
        await chat_record.delete_chat(s, row)
        await s.flush()
        await chat_record.purge_chat(s, row)
        await s.commit()
        assert (await s.execute(text("SHOW search_path"))).scalar_one() == '"$user", public'


@pytest.mark.parametrize("mode", ["shadow", "off", "on"])
async def test_a_chat_that_is_deleted_for_good_leaves_no_word(chat, monkeypatch, mode):
    chat_id, _ = chat
    assert await _where() == HELD, "the word stands everywhere before"
    monkeypatch.setattr(settings, "chat_core_mode", mode)
    await _purge(chat_id)
    assert await _where() == set()


async def test_the_worker_brings_nothing_back(chat):
    chat_id, j = chat
    await _purge(chat_id)
    j.write(j.say("e:t1:9", f"{WORD} once more"))
    await to_end(source(j, chat_id))
    # The path of the journal, on the disk, is no word of the chat.
    async with shadow.shadow_session() as s:
        assert (await s.execute(text("SELECT count(*) FROM chat_events"))).scalar_one() == 0
        assert (await s.execute(text("SELECT title, state FROM chats"))).one() == ("", None)
    assert await _where() <= {"chat_shadow.chat_sessions"}


async def test_a_worker_that_is_just_at_it_is_waited_for(chat):
    """It has read that the chat is there. If the purge went on now, the
    worker would write by that."""
    chat_id, _ = chat
    async with shadow.shadow_session() as worker:
        assert await shadow.open_chat(worker, chat_id)
        purge = asyncio.create_task(_purge(chat_id))
        await asyncio.sleep(0.5)
        assert not purge.done()
        await worker.commit()
    await purge
    assert await _where() == set()


@pytest.mark.parametrize("mode, titled", [("shadow", False), ("off", False), ("shadow", True)])
async def test_a_cleared_history_is_gone_for_good_a_month_later(chat, monkeypatch, mode, titled):
    chat_id, j = chat
    async with _db() as s:
        await chat_record.clear_chat(s, await s.get(Chat, chat_id))
        await s.commit()
    j.ago = -timedelta(seconds=5)
    j.write(*([j.line("state", title="named later")] if titled else []), j.say("e:t2:1", "after it"), j.line("message", id="m-3", status="accepted", queued=True, attempt=1, origin="operator", text="waits now"))
    await to_end(source(j, chat_id))
    monkeypatch.setattr(settings, "chat_core_mode", mode)
    async with _db() as s:
        assert await chat_record.purge_cleared(s, now=utcnow() + timedelta(days=29)) == 0
    assert "chat_shadow.chat_events" in await _where()
    async with _db() as s:
        assert await chat_record.purge_cleared(s, now=utcnow() + timedelta(days=31)) == 1
    async with shadow.shadow_session() as s:
        assert (await s.execute(text("SELECT payload ->> 'text' FROM chat_events"))).scalars().all() == ["after it"]
        held = (await s.execute(text("SELECT journal_state FROM chat_sessions"))).scalar_one()
        assert [m["messageId"] for m in held["queue"]] == ["m-3"]
        assert [m["messageId"] for m in (await s.execute(text("SELECT state FROM chats"))).scalar_one()["queue"]] == ["m-3"]
        doc = (await s.execute(text("SELECT state FROM chats"))).scalar_one()
        assert held["settings"].get("title") == doc["settings"].get("title") == ("named later" if titled else None)
    async with _db() as s:
        assert (await s.get(Chat, chat_id)).title == f"{WORD} title", "a person's name for it stays"
    async with test_engine.connect() as c:
        for table in ("public.chat_events", "public.chat_sent_messages", "public.chat_sent_answers", "public.chat_set_aside", "chat_shadow.chat_events"):
            assert (await c.execute(text(f"SELECT count(*) FROM {table} x WHERE x::text LIKE :w"), {"w": f"%{WORD}%"})).scalar_one() == 0, table


async def test_a_chat_without_a_shadow(chat):
    async with test_engine.begin() as c:
        await c.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
    await _purge(chat[0])
    assert await _where() == set()


async def test_the_rest_of_the_purge_works_on_the_record_again(tmp_path):
    """A chat without a session in the record goes altogether. The one in the
    shadow does not count."""
    chat_id = await shadow_chat()
    j = Now(tmp_path)
    j.open()
    j.write(j.say("e:t1:1", WORD))
    await to_end(source(j, chat_id))
    await _purge(chat_id)
    async with _db() as s:
        assert await s.get(Chat, chat_id) is None
    assert await _where() == set()


async def test_an_error_of_the_database_names_no_words():
    from sqlalchemy.exc import DBAPIError
    from sqlalchemy.ext.asyncio import create_async_engine

    from app import database

    assert database.engine.sync_engine.hide_parameters is True
    engine = create_async_engine(test_engine.url, hide_parameters=database.engine.sync_engine.hide_parameters)
    try:
        with pytest.raises(DBAPIError) as failed:
            async with engine.connect() as c:
                await c.execute(text("SELECT CAST(:w AS TEXT), 1 / 0"), {"w": WORD})
        assert "1 / 0" in str(failed.value) and WORD not in str(failed.value)
    finally:
        await engine.dispose()
