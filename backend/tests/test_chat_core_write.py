"""``chat_core.write``: every change to a chat's entries gets a ``rev``.

The Postgres tests prove what SQLite cannot: two writers at once, old code
against the new schema, the lock order. CI runs them in the Postgres lane.
"""
from __future__ import annotations

import asyncio
import json
import random
import uuid
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import event as sa_event
from sqlalchemy import func, text, update
from sqlalchemy import select as sa_select
from sqlalchemy.exc import DBAPIError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_record, chat_switch
from app.services.chat_core import write
from app.utils import utcnow
from tests.conftest import test_engine

pytestmark = pytest.mark.asyncio


def _db() -> AsyncSession:
    return AsyncSession(test_engine, expire_on_commit=False)


async def _chat(**kw) -> SimpleNamespace:
    async with _db() as s:
        chat = Chat(title="t", **kw)
        s.add(chat)
        await s.flush()
        row = ChatSession(chat_id=chat.id, native_session_id=f"n-{uuid.uuid4()}")
        s.add(row)
        await s.commit()
        return SimpleNamespace(id=chat.id, session=row.id, native=row.native_session_id)


def _msg(body: str, ts=None) -> dict:
    return {"kind": "message", "role": "user", "text": body, "ts": (ts or utcnow()).isoformat()}


def _tool(result: str | None = None) -> dict:
    return {"kind": "tool", "toolUseId": "t1", "name": "Bash", "result": result}


async def _put(chat, *items) -> int:
    async with _db() as s:
        n = await chat_record.upsert_events(s, chat.id, chat.session, items)
        await s.commit()
        return n


async def _rows(chat_id) -> dict[str, ChatEvent]:
    async with _db() as s:
        return {e.source_key: e for e in (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat_id))).all()}


async def _counters(chat_id) -> tuple[int, int]:
    async with _db() as s:
        chat = (await s.exec(select(Chat).where(Chat.id == chat_id))).one()
        return chat.next_rev, chat.reset_rev


class Reader:
    """A second device: follows a chat only by the contract in
    ``chat_core/write.py`` (counters first, then ``rev > N``)."""

    def __init__(self, chat_id):
        self.chat_id = chat_id
        self.rev = -1
        self.seen: dict[uuid.UUID, dict] = {}
        self.reloads = 0

    async def poll(self) -> None:
        async with _db() as s:
            next_rev, reset_rev, cleared = (
                await s.execute(
                    sa_select(Chat.next_rev, Chat.reset_rev, Chat.cleared_at).where(Chat.id == self.chat_id)
                )
            ).one()
            q = select(ChatEvent).where(ChatEvent.chat_id == self.chat_id)
            if cleared is not None:
                q = q.where(chat_record._after_point(cleared))
            if self.rev < reset_rev or self.rev >= next_rev:
                self.seen = {}
                self.reloads += 1
            else:
                q = q.where(ChatEvent.rev > self.rev)
            rows = (await s.exec(q)).all()
        self.seen.update({r.id: r.payload for r in rows})
        self.rev = max([next_rev - 1, *(r.rev for r in rows)])


async def _shown(chat_id) -> dict[uuid.UUID, dict]:
    async with _db() as s:
        page = await chat_record.chat_history(s, chat_id, limit=10_000)
    return {uuid.UUID(e["id"]): e["event"] for e in page["events"]}


# ── One writer ───────────────────────────────────────────────────────────


async def test_a_tool_result_keeps_the_seq_and_takes_a_new_rev():
    chat = await _chat()
    await _put(chat, ("tool:t1", _tool()), ("m1", _msg("a")))
    before = await _rows(chat.id)
    assert [(before[k].seq, before[k].rev) for k in ("tool:t1", "m1")] == [(1, 1), (2, 2)]

    assert await _put(chat, ("tool:t1", _tool("ok")), ("m2", _msg("b"))) == 2
    after = await _rows(chat.id)
    assert (after["tool:t1"].seq, after["tool:t1"].rev) == (1, 3)
    assert after["tool:t1"].payload["result"] == "ok"
    assert (after["m2"].seq, after["m2"].rev) == (3, 4)
    assert (after["m1"].seq, after["m1"].rev) == (2, 2)
    assert await _counters(chat.id) == (5, 0)


async def test_an_unchanged_entry_takes_no_rev():
    chat = await _chat()
    items = [("tool:t1", _tool("ok")), ("m1", _msg("a"))]
    await _put(chat, *items)
    before = await _counters(chat.id)
    assert await _put(chat, *items) == 0
    # A card that has its result is not replaced by one without.
    assert await _put(chat, ("tool:t1", _tool())) == 0
    assert await _counters(chat.id) == before


async def test_settling_a_switch_writes_its_row_once(session):
    """``_set_payload`` used to leave the loaded row dirty: the ORM wrote the
    payload a second time at flush, past the write function."""
    chat = await _chat()
    key = f"{chat_record.MC_KEY_SWITCH}1"
    await _put(chat, (key, {"kind": "switch", "status": "pending"}))
    updates: list[str] = []

    def spy(_conn, _cursor, statement, *_):
        if statement.lstrip().upper().startswith("UPDATE CHAT_EVENTS"):
            updates.append(statement)

    sa_event.listen(test_engine.sync_engine, "before_cursor_execute", spy)
    try:
        async with _db() as s:
            row = (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat.id))).one()
            await chat_switch._set_payload(s, row, status="done")
            assert row.payload["status"] == "done"
            await s.commit()
    finally:
        sa_event.remove(test_engine.sync_engine, "before_cursor_execute", spy)
    assert len(updates) == 1
    assert (await _rows(chat.id))[key].rev == 2


# ── Changes that leave no row ────────────────────────────────────────────


async def test_clear_and_its_undo_make_a_reader_load_again():
    chat = await _chat()
    await _put(chat, ("m1", _msg("old", utcnow() - timedelta(minutes=5))))
    reader = Reader(chat.id)
    await reader.poll()
    assert len(reader.seen) == 1
    async with _db() as s:
        row = await s.get(Chat, chat.id)
        previous = await chat_record.clear_chat(s, row)
        await s.commit()
    await reader.poll()
    assert reader.seen == {}
    # Written before the clear, imported after it: stored, not shown.
    await _put(chat, ("m2", _msg("late", utcnow() - timedelta(minutes=4))))
    await reader.poll()
    assert reader.seen == {}
    async with _db() as s:
        await chat_record.unclear_chat(s, await s.get(Chat, chat.id), previous)
        await s.commit()
    await reader.poll()
    assert sorted(p["text"] for p in reader.seen.values()) == ["late", "old"]


async def test_moving_entries_numbers_them_in_the_target_and_resets_the_source(make_agent):
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp")
    source = await _chat(legacy_agent_id=agent.id, agent_default=True)
    target = await _chat(legacy_agent_id=agent.id)
    await _put(source, ("m1", _msg("a")), ("m2", _msg("b")))
    await _put(target, ("x", _msg("own")))
    left, joined = Reader(source.id), Reader(target.id)
    await left.poll()
    await joined.poll()

    async with _db() as s:
        await chat_record.pin_native_session(s, await s.get(Chat, target.id), source.native)
        await s.commit()
    await left.poll()
    await joined.poll()
    assert left.seen == {} and await _rows(source.id) == {}
    assert sorted(p["text"] for p in joined.seen.values()) == ["a", "b", "own"]
    assert joined.reloads == 1, "the target only gained entries: no reload"
    assert sorted(r.rev for r in (await _rows(target.id)).values()) == [1, 2, 3]


async def test_the_purge_of_cleared_entries_resets_only_when_something_went():
    chat = await _chat()
    await _put(chat, ("m1", _msg("old", utcnow() - timedelta(days=50))), ("m2", _msg("new")))
    async with _db() as s:
        await s.execute(
            update(Chat.__table__).where(Chat.__table__.c.id == chat.id)
            .values(cleared_at=utcnow() - timedelta(days=40))
        )
        await s.commit()
    async with _db() as s:
        assert await chat_record.purge_cleared(s) == 1
    after = await _counters(chat.id)
    assert after == (4, 3)
    async with _db() as s:
        assert await chat_record.purge_cleared(s) == 0
    assert await _counters(chat.id) == after


@pytest.mark.parametrize("seed", range(12))
async def test_a_reader_that_looks_in_at_random_ends_with_the_same_chat(seed):
    """Random changes of every kind; the reader polls now and then. After its
    last poll it shows exactly what a fresh load shows."""
    rnd = random.Random(seed)
    chat = await _chat()
    reader = Reader(chat.id)
    previous, cleared, n = None, False, 0
    for step in range(60):
        op = rnd.choice(["new", "new", "change", "change", "same", "remove", "clear", "unclear"])
        key = f"m{rnd.randint(0, max(n - 1, 0))}"
        if op == "new":
            await _put(chat, *[(f"m{n + i}", _msg(f"{step}-{i}")) for i in range(2)])
            n += 2
        elif op == "change" and n:
            await _put(chat, (key, _msg(f"changed {step}")))
        elif op == "same" and key in (rows := await _rows(chat.id)):
            await _put(chat, (key, rows[key].payload))
        elif op == "remove":
            async with _db() as s:
                await write.remove_entries(
                    s, ChatEvent.__table__.c.chat_id == chat.id, ChatEvent.__table__.c.source_key == key
                )
                await s.commit()
        elif op == "clear" and not cleared:
            async with _db() as s:
                previous = await chat_record.clear_chat(s, await s.get(Chat, chat.id))
                await s.commit()
            cleared = True
        elif op == "unclear" and cleared:
            async with _db() as s:
                await chat_record.unclear_chat(s, await s.get(Chat, chat.id), previous)
                await s.commit()
            cleared = False
        if rnd.random() < 0.3:
            await reader.poll()
            assert reader.seen == await _shown(chat.id), f"step {step} ({op})"
    await reader.poll()
    assert reader.seen == await _shown(chat.id)


# ── Postgres: two writers, old code, locks ───────────────────────────────


@pytest.mark.postgres
async def test_revs_are_committed_in_rising_order_under_two_writers():
    """Two connections write new and changed entries into one chat and commit
    after a random pause; a reader follows all the time. It never misses one."""
    chat = await _chat()
    reader = Reader(chat.id)
    done = asyncio.Event()

    async def writer(name: str) -> None:
        rnd = random.Random(name)
        for i in range(40):
            async with _db() as s:
                await chat_record.upsert_events(
                    s, chat.id, chat.session,
                    [(f"{name}{i}", _msg(f"{name}{i}")), (f"shared{i % 5}", _msg(f"{name} {i}"))],
                )
                await asyncio.sleep(rnd.random() / 200)
                await s.commit()

    async def follow() -> None:
        while not done.is_set():
            await reader.poll()

    following = asyncio.create_task(follow())
    await asyncio.gather(writer("a"), writer("b"))
    done.set()
    await following
    await reader.poll()
    assert reader.reloads == 1
    assert reader.seen == await _shown(chat.id)
    revs = [r.rev for r in (await _rows(chat.id)).values()]
    assert len(revs) == 85 and len(set(revs)) == 85


@pytest.mark.postgres
async def test_a_second_writer_waits_for_the_chat_and_then_sees_the_first_ones_rows():
    chat = await _chat()
    async with _db() as first, _db() as second:
        await chat_record.upsert_events(first, chat.id, chat.session, [("m1", _msg("one"))])
        late = asyncio.create_task(
            chat_record.upsert_events(second, chat.id, chat.session, [("m1", _msg("two"))])
        )
        await asyncio.sleep(0.2)
        assert not late.done()
        await first.commit()
        assert await late == 1
        await second.commit()
    row = (await _rows(chat.id))["m1"]
    assert (row.payload["text"], row.seq, row.rev) == ("two", 1, 2)


@pytest.mark.postgres
async def test_two_writers_that_change_the_same_entries_in_opposite_order_do_not_deadlock():
    chat = await _chat()
    keys = [f"k{i}" for i in range(30)]
    await _put(chat, *[(k, _msg("start")) for k in keys])

    async def change(name: str, order: list[str]) -> None:
        for i in range(15):
            await _put(chat, *[(k, _msg(f"{name}{i}")) for k in order])

    await asyncio.gather(change("a", keys), change("b", keys[::-1]))


@pytest.mark.postgres
async def test_a_row_written_by_the_code_before_this_change_still_gets_a_rev():
    """The statements the previous release sends (worker during a deploy, any
    process after a rollback of the code): no ``rev`` in them."""
    chat = await _chat()
    await _put(chat, ("m1", _msg("new code")))
    reader = Reader(chat.id)
    await reader.poll()
    async with test_engine.begin() as conn:
        await conn.execute(text("UPDATE chats SET next_seq = next_seq + 2 WHERE id = :c"), {"c": chat.id})
        for i in (2, 3):
            await conn.execute(
                text(
                    "INSERT INTO chat_events (id, chat_id, session_id, seq, source_key, kind, payload, payload_bytes) "
                    "VALUES (:id, :c, :s, :seq, :key, 'message', CAST(:p AS jsonb), 0) "
                    "ON CONFLICT (chat_id, source_key) DO UPDATE SET payload = excluded.payload"
                ),
                {"id": uuid.uuid4(), "c": chat.id, "s": chat.session, "seq": i, "key": f"m{i}",
                 "p": json.dumps({"text": f"old code {i}"})},
            )
        await conn.execute(
            text("UPDATE chat_events SET payload = CAST(:p AS jsonb) WHERE chat_id = :c AND source_key = 'm1'"),
            {"p": json.dumps({"text": "changed by old code"}), "c": chat.id},
        )
    await _put(chat, ("m4", _msg("new code again")))
    rows = await _rows(chat.id)
    assert [rows[f"m{i}"].rev for i in (2, 3, 1, 4)] == [2, 3, 4, 5]
    await reader.poll()
    assert reader.reloads == 1 and reader.seen == await _shown(chat.id)
    async with _db() as s:
        # Old code creates chats without the new columns too.
        await s.execute(text("INSERT INTO chats (id, title) VALUES (:i, 'old')"), {"i": uuid.uuid4()})
        assert (await s.execute(sa_select(func.min(Chat.next_rev)))).scalar_one() == 1


@pytest.mark.postgres
async def test_the_triggers_leave_the_current_code_alone():
    """Revs run without a gap: the trigger took none on top."""
    chat = await _chat()
    await _put(chat, *[(f"m{i}", _msg("a")) for i in range(3)])
    await _put(chat, *[(f"m{i}", _msg("b")) for i in range(3)])
    assert await _counters(chat.id) == (7, 0)


@pytest.mark.postgres
async def test_the_database_refuses_a_rev_given_twice():
    chat = await _chat()
    await _put(chat, ("m1", _msg("a")), ("m2", _msg("b")))
    with pytest.raises(DBAPIError):
        async with test_engine.begin() as conn:
            await conn.execute(
                text("UPDATE chat_events SET rev = 1 WHERE chat_id = :c AND source_key = 'm2'"), {"c": chat.id}
            )
