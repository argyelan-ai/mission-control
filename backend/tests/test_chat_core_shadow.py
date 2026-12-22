"""The shadow schema (migration 0236): the same tables, the same write
function, nothing of it in the record. Postgres only."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from sqlalchemy import text
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatSession
from app.services import chat_record
from app.services.chat_core import shadow, signal
from app.utils import utcnow
from tests.chat_journal_kit import Journal, all_rows, entries, source, to_end
from tests.conftest import test_engine
from tests.test_chat_core_write import _db

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres]


@pytest.fixture
async def clean_shadow():
    async with test_engine.begin() as conn:
        await conn.execute(text("TRUNCATE chat_shadow.chats CASCADE"))


@pytest.fixture
def shadow_mode(monkeypatch, clean_shadow):
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    monkeypatch.setattr(database, "async_session_maker", _db)


async def shadow_chat(**kw) -> uuid.UUID:
    """A real chat; its shadow is made by the ingester."""
    async with _db() as s:
        chat = Chat(title="t", **kw)
        s.add(chat)
        await s.commit()
        return chat.id


async def test_the_shadow_has_the_same_columns_indexes_and_keys():
    """A migration that changes one of the three tables changes both."""
    async with test_engine.connect() as conn:
        for table in ("chats", "chat_sessions", "chat_events"):
            def q(sql):
                return conn.execute(text(sql), {"t": table})
            cols = (await q(
                "SELECT table_schema, column_name, data_type, character_maximum_length, is_nullable, column_default "
                "FROM information_schema.columns WHERE table_name = :t ORDER BY column_name")).all()
            by = {s: [tuple(c)[1:] for c in cols if c[0] == s] for s in ("public", "chat_shadow")}
            assert by["public"] == by["chat_shadow"] and by["public"], table
            idx = (await q("SELECT schemaname, indexdef FROM pg_indexes WHERE tablename = :t")).all()
            def shape(schema):
                return sorted(d.split(" USING ", 1)[1] + str(" UNIQUE " in d) for s, d in idx if s == schema)
            assert shape("public") == shape("chat_shadow"), table


async def test_the_record_stays_as_it_is_and_nobody_is_woken(tmp_path, shadow_mode, monkeypatch):
    woken = []

    async def publish(ids):
        woken.append(ids)

    monkeypatch.setattr(signal, "_publish", publish)
    chat_id = await shadow_chat()
    j = Journal(tmp_path).open()
    j.write(j.say("msg:m1", "hello"), j.say("e:t1:1", "hi"))
    await to_end(source(j, chat_id))
    assert [e["event"]["text"] for e in await entries(chat_id, shadow.shadow_session)] == ["hello", "hi"]
    assert await all_rows() == [] and woken == []
    async with _db() as s:
        real = (await s.exec(select(Chat).where(Chat.id == chat_id))).one()
        assert (real.next_rev, real.next_seq, real.last_activity_at) == (1, 1, None)
        assert (await s.exec(select(ChatSession))).all() == []
        # The pool's connection is back on the usual path.
        assert (await s.execute(text("SHOW search_path"))).scalar_one() == '"$user", public'


async def test_a_session_that_mc_binds_later_moves_with_its_entries(tmp_path, shadow_mode, make_agent):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp")
    default = await shadow_chat(legacy_agent_id=agent.id, agent_default=True)
    further = await shadow_chat(legacy_agent_id=agent.id)
    j = Journal(tmp_path).open()
    j.write(j.say("msg:m1", "one"))
    await to_end(source(j, default))
    j.write(j.say("msg:m2", "two"))
    await to_end(source(j, further))
    assert await entries(default, shadow.shadow_session) == []
    assert [e["event"]["text"] for e in await entries(further, shadow.shadow_session)] == ["one", "two"]


async def test_another_agents_session_of_the_same_name_is_left_alone(tmp_path, shadow_mode, make_agent):
    """The file name is the place's to choose: it must not pull a foreign
    session's entries over."""
    a = await make_agent(name="A", slug="a", harness="omp")
    b = await make_agent(name="B", slug="b", harness="omp")
    mine = await shadow_chat(legacy_agent_id=a.id, agent_default=True)
    theirs = await shadow_chat(legacy_agent_id=b.id, agent_default=True)
    j = Journal(tmp_path / "a", native="same").open()
    j.write(j.say("msg:m1", "private"))
    await to_end(source(j, mine))
    k = Journal(tmp_path / "b", native="same").open()
    k.write(k.say("msg:x", "other"))
    await to_end(source(k, theirs))
    assert [e["event"]["text"] for e in await entries(mine, shadow.shadow_session)] == ["private"]
    assert [e["event"]["text"] for e in await entries(theirs, shadow.shadow_session)] == ["other"]


async def test_what_the_operator_does_to_the_chat_reaches_the_shadow(tmp_path, shadow_mode):
    chat_id = await shadow_chat()
    j = Journal(tmp_path).open()
    j.write(j.say("msg:m1", "old"))
    await to_end(source(j, chat_id))
    async with _db() as s:
        await chat_record.clear_chat(s, await s.get(Chat, chat_id))
        await s.commit()
    later = (utcnow() + timedelta(seconds=5)).isoformat()
    j.write(j.say("msg:m2", "new", ts=later))
    await to_end(source(j, chat_id))
    assert [e["event"]["text"] for e in await entries(chat_id, shadow.shadow_session)] == ["new"]
    async with shadow.shadow_session() as s:
        chat = (await s.exec(select(Chat).where(Chat.id == chat_id))).one()
        assert chat.reset_rev > 0, "a reader of the shadow loads again too"
