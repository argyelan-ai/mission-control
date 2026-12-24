"""The only code that changes rows of ``chat_events``.

Every change to a chat's entries takes the next number of that chat's change
counter (``chats.next_rev``), handed out by one function (:func:`_take`):

* a new entry and a changed entry carry it as ``chat_events.rev``;
* a change that leaves no row behind (entries deleted, moved to another chat,
  hidden or shown again by a clear) carries it as ``chats.reset_rev``.

``seq`` stays what it was: the import order. The place of an entry in the
chat is ``(ts, seq)``; ``rev`` only answers "what changed since".

**Lock order: the chat row first**, then ``chat_sessions``, then
``chat_events``. :func:`lock_chat` is taken before the stored rows are
compared, and Postgres holds it until commit. So two writers of one chat (the
API and the worker process) run one after the other, revs are committed in
rising order, and a reader that has seen rev N can never meet a smaller one
later. Work on two chats locks the chat that receives entries first, then the
ones that give them.

**Contract for a reader that holds rev N** (``rev > N`` alone is not enough):

* read ``next_rev`` / ``reset_rev`` BEFORE the entries (or in one statement);
* ``N < reset_rev`` or ``N >= next_rev``: load the history again (entries
  went or came back without a new rev; or the counter is not the one N came
  from, e.g. after a restored backup);
* otherwise the entries with ``N < rev < next_rev`` are everything that
  changed, and the reader now holds ``next_rev - 1``. Never more, even if it
  saw a newer entry: a reset between the two reads would be skipped.

``read.changes_after`` implements it.

Nothing here commits.
"""
from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from sqlalchemy import Uuid, and_, delete, exists, func, insert, literal, or_, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent, ChatSession, ChatSetAside
from app.services.chat_core import state
from app.services.chat_core.signal import mark_changed
from app.utils import utcnow

_CHUNK = 500

_chats = Chat.__table__
_sessions = ChatSession.__table__
_entries = ChatEvent.__table__
_aside = ChatSetAside.__table__


@dataclass(frozen=True)
class LockedChat:
    """Proof that this transaction holds the chat's row lock."""

    id: uuid.UUID
    cleared_at: datetime | None
    deleted_at: datetime | None
    purged_at: datetime | None


async def lock_chat(session: AsyncSession, chat_id: uuid.UUID) -> LockedChat:
    """Locks the chat row until commit (SQLite, the test lane, has one writer
    anyway). ``FOR NO KEY UPDATE``: the lock any UPDATE of the row takes; it
    does not block foreign-key checks from other tables."""
    row = (
        await session.execute(
            select(_chats.c.id, _chats.c.cleared_at, _chats.c.deleted_at, _chats.c.purged_at)
            .where(_chats.c.id == chat_id)
            .with_for_update(key_share=True)
        )
    ).one()
    return LockedChat(
        id=row.id, cleared_at=row.cleared_at, deleted_at=row.deleted_at, purged_at=row.purged_at
    )


#: ``chat_sessions.writer`` of a session whose entries come from its journal.
CORE = "core"


async def writer_of(session: AsyncSession, chat: LockedChat, session_row_id: uuid.UUID) -> str | None:
    """Who writes this session's entries. Asked under the chat's lock, before
    every write: the owner changes under the same lock."""
    return (
        await session.execute(select(_sessions.c.writer).where(_sessions.c.id == session_row_id))
    ).scalar_one_or_none()


def not_core() -> Any:
    """Condition on ``chat_events``: the row's session is not the core's. For
    code that throws away a session's rows to read its file again."""
    return ~exists().where(_sessions.c.id == _entries.c.session_id, _sessions.c.writer == CORE)


async def last_ts(session: AsyncSession, chat_id: uuid.UUID) -> datetime | None:
    """The chat's last place."""
    return (
        await session.execute(select(func.max(_entries.c.ts)).where(_entries.c.chat_id == chat_id))
    ).scalar_one()


async def _take(session: AsyncSession, chat_id: uuid.UUID, *, revs: int, seqs: int = 0) -> tuple[int, int]:
    """Hands out ``revs`` change numbers and ``seqs`` sequence numbers of the
    chat; returns the first of each. The one place either counter moves, and
    so the one that wakes the chat's live readers."""
    mark_changed(session, chat_id)
    row = (
        await session.execute(
            update(_chats)
            .where(_chats.c.id == chat_id)
            .values(next_rev=_chats.c.next_rev + revs, next_seq=_chats.c.next_seq + seqs)
            .returning(_chats.c.next_rev, _chats.c.next_seq)
        )
    ).one()
    return int(row.next_rev) - revs, int(row.next_seq) - seqs


async def mark_reset(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """Entries of the chat went away or came back without a rev of their own:
    whoever read the chat before this must load it again."""
    rev, _ = await _take(session, chat_id, revs=1)
    await session.execute(update(_chats).where(_chats.c.id == chat_id).values(reset_rev=rev))


async def refresh_state(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """The chat's state (``state.merge``) from what its journals say, under its
    lock. It takes a number of the counter, and wakes the live readers, when
    more has changed than the time something was heard."""
    rows = (
        await session.execute(
            select(_sessions.c.native_session_id, _sessions.c.journal_state)
            .where(_sessions.c.chat_id == chat_id, _sessions.c.writer == CORE)
        )
    ).all()
    new = state.merge([(r.native_session_id, r.journal_state) for r in rows])
    old = (await session.execute(select(_chats.c.state).where(_chats.c.id == chat_id))).scalar_one()
    if new == old:
        return
    values: dict[str, Any] = {"state": new}
    if not state.same(old, new):
        values["state_rev"], _ = await _take(session, chat_id, revs=1)
    await session.execute(update(_chats).where(_chats.c.id == chat_id).values(**values))


async def say_again(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """Something of the state document changed that no journal says (its name,
    whether it is archived): it takes a number, and open pages get it."""
    await lock_chat(session, chat_id)
    rev, _ = await _take(session, chat_id, revs=1)
    await session.execute(update(_chats).where(_chats.c.id == chat_id).values(state_rev=rev))


async def forget_chat(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """No word of the chat stays: its entries, its name, its state, and where
    its files are."""
    await lock_chat(session, chat_id)
    await remove_entries(session, _entries.c.chat_id == chat_id)
    await session.execute(update(_sessions).where(_sessions.c.chat_id == chat_id).values(
        transcript_path=None, cwd=None, last_error=None, journal_state=None))
    await session.execute(update(_chats).where(_chats.c.id == chat_id).values(title="", state=None, purged_at=utcnow()))


async def forget_before(session: AsyncSession, chat_id: uuid.UUID, point: datetime) -> int:
    """No word from before ``point`` stays. Returns the entries deleted."""
    gone = await remove_entries(
        session, _entries.c.chat_id == chat_id,
        or_(_entries.c.ts <= point, and_(_entries.c.ts.is_(None), _entries.c.created_at <= point)))
    await lock_chat(session, chat_id)
    rows = (await session.execute(select(_sessions.c.id, _sessions.c.journal_state).where(
        _sessions.c.chat_id == chat_id))).all()
    for row in rows:
        left = row.journal_state and state.forget_before(row.journal_state, point)
        if left != row.journal_state:
            await session.execute(update(_sessions).where(_sessions.c.id == row.id).values(journal_state=left))
    await refresh_state(session, chat_id)
    return gone


def has_result(payload: Any) -> bool:
    return isinstance(payload, dict) and payload.get("result") is not None


async def put_entries(
    session: AsyncSession,
    chat: LockedChat,
    session_row_id: uuid.UUID,
    rows: list[dict[str, Any]],
    *,
    last_state_counts: bool = False,
) -> int:
    """Stores prepared rows (column values without id, chat, session, seq and
    rev; one per ``source_key``). A new key becomes a new row; a known key
    gets the newer payload, keeps its seq and takes a new rev. An unchanged
    payload is not written. The caller has asked :func:`writer_of` first.

    ``last_state_counts``: the rows of a journal, where a step can run again
    after it said "done". Without it (the writers that read a harness's own
    file, in any order) a tool card that has its result is never replaced by
    one without. Returns the rows written."""
    written = 0
    for start in range(0, len(rows), _CHUNK):
        chunk = rows[start : start + _CHUNK]
        stored = {
            key: digest
            for key, digest in (
                await session.execute(
                    select(_entries.c.source_key, _entries.c.payload_hash).where(
                        _entries.c.chat_id == chat.id,
                        _entries.c.source_key.in_([r["source_key"] for r in chunk]),
                    )
                )
            ).all()
        }
        todo = [
            r for r in chunk
            if r["source_key"] not in stored or stored[r["source_key"]] != r["payload_hash"]
        ]
        # A card that already carries its result keeps it.
        bare_tools = [
            r["source_key"] for r in todo
            if not last_state_counts
            and r["source_key"] in stored and r["kind"] == "tool" and not has_result(r["payload"])
        ]
        if bare_tools:
            kept = {
                key
                for key, payload in (
                    await session.execute(
                        select(_entries.c.source_key, _entries.c.payload).where(
                            _entries.c.chat_id == chat.id, _entries.c.source_key.in_(bare_tools)
                        )
                    )
                ).all()
                if has_result(payload)
            }
            todo = [r for r in todo if r["source_key"] not in kept]
        if not todo:
            continue
        n_new = sum(r["source_key"] not in stored for r in todo)
        rev, seq = await _take(session, chat.id, revs=len(todo), seqs=n_new)
        now = utcnow()
        fresh: list[dict[str, Any]] = []
        for r in todo:
            if r["source_key"] in stored:
                await session.execute(
                    update(_entries)
                    .where(_entries.c.chat_id == chat.id, _entries.c.source_key == r["source_key"])
                    .values(
                        payload=r["payload"],
                        search_text=r["search_text"],
                        payload_bytes=r["payload_bytes"],
                        payload_hash=r["payload_hash"],
                        rev=rev,
                        # Only a journal knows these two.
                        **{k: r[k] for k in ("turn_id", "native_ref") if k in r},
                    )
                )
            else:
                fresh.append(
                    {
                        "id": uuid.uuid4(),
                        "chat_id": chat.id,
                        "session_id": session_row_id,
                        "seq": seq,
                        "rev": rev,
                        "created_at": now,
                        **r,
                    }
                )
                seq += 1
            rev += 1
        if fresh:
            # No ON CONFLICT: every writer holds the chat lock, so no key can
            # appear between the SELECT above and this INSERT.
            await session.execute(insert(_entries).values(fresh))
        written += len(todo)
    return written


async def copy_entries(
    session: AsyncSession, chat: LockedChat, source: Any, from_session_id: uuid.UUID, to_session_id: uuid.UUID
) -> int:
    """Copies the entries of a session row in ``source`` (the same table in
    another schema) into ``chat``, under a session row of its own, with fresh
    numbers in the order of the chat. Returns the entries copied."""
    mine = source.c.session_id == from_session_id
    count = (await session.execute(select(func.count()).select_from(source).where(mine))).scalar_one()
    if not count:
        return 0
    rev, seq = await _take(session, chat.id, revs=count, seqs=count)
    place = func.row_number().over(order_by=(source.c.ts.asc().nulls_first(), source.c.seq.asc())) - 1
    given = {
        "chat_id": literal(chat.id, Uuid()), "session_id": literal(to_session_id, Uuid()),
        "seq": seq + place, "rev": rev + place,
    }
    names = [c.name for c in _entries.c]
    await session.execute(
        insert(_entries).from_select(names, select(*[given.get(n, source.c[n]) for n in names]).where(mine)))
    return count


async def move_entries(
    session: AsyncSession, from_session_id: uuid.UUID, target_id: uuid.UUID, to_session_id: uuid.UUID
) -> int:
    """Moves the entries of session row ``from_session_id`` that sit outside
    chat ``target_id`` into it, under session row ``to_session_id``, with
    fresh numbers of the target chat. A key the target already holds wins,
    the copy goes. The chats they leave are marked reset. Returns the entries
    moved."""
    outside = (_entries.c.session_id == from_session_id, _entries.c.chat_id != target_id)
    sources = (await session.execute(select(_entries.c.chat_id).where(*outside).distinct())).scalars().all()
    if not sources:
        return 0
    await lock_chat(session, target_id)
    for chat_id in sorted(sources):
        await lock_chat(session, chat_id)
    events = (
        await session.execute(
            select(_entries.c.id, _entries.c.source_key)
            .where(_entries.c.session_id == from_session_id, _entries.c.chat_id.in_(sources))
            .order_by(_entries.c.ts.asc().nulls_first(), _entries.c.seq.asc())
        )
    ).all()
    if not events:
        return 0
    taken = set(
        (
            await session.execute(
                select(_entries.c.source_key).where(
                    _entries.c.chat_id == target_id,
                    _entries.c.source_key.in_([e.source_key for e in events]),
                )
            )
        ).scalars()
    )
    stale = [e.id for e in events if e.source_key in taken]
    if stale:
        await session.execute(delete(_entries).where(_entries.c.id.in_(stale)))
    movers = [e for e in events if e.source_key not in taken]
    if movers:
        rev, seq = await _take(session, target_id, revs=len(movers), seqs=len(movers))
        for i, ev in enumerate(movers):
            await session.execute(
                update(_entries)
                .where(_entries.c.id == ev.id)
                .values(chat_id=target_id, session_id=to_session_id, seq=seq + i, rev=rev + i)
            )
    for chat_id in sorted(sources):
        await mark_reset(session, chat_id)
    return len(movers)


async def set_aside(
    session: AsyncSession, chat: LockedChat, move_id: uuid.UUID, *where: Any,
    out_of: uuid.UUID | None = None, of_session: uuid.UUID | None = None,
) -> int:
    """Takes the entries of the chat matching ``where`` out of sight, and
    keeps them as they are (``ChatSetAside``). Returns how many. ``out_of``:
    they stand in this other chat, locked too, and are kept for ``chat``, under
    its session row ``of_session``: the one they had goes."""
    names, there = [c.name for c in _entries.c], out_of or chat.id
    given = {"chat_id": literal(chat.id, Uuid())} | ({"session_id": literal(of_session, Uuid())} if of_session else {})
    kept = (await session.execute(insert(_aside).from_select(
        ["move_id", *names],
        select(literal(move_id, Uuid()), *[
            given.get(c.name, c) for c in _entries.c
        ]).where(_entries.c.chat_id == there, *where)))).rowcount
    gone = await remove_entries(session, _entries.c.chat_id == there, *where)
    if kept != gone:
        raise RuntimeError(f"{kept} entries were set aside and {gone} taken away")
    return gone


async def lay_ready(
    session: AsyncSession, chat_id: uuid.UUID, move_id: uuid.UUID, session_row_id: uuid.UUID, rows: list[dict[str, Any]],
) -> None:
    """Prepared rows that :func:`put_back` will show, written before the chat
    is locked: thousands of them take seconds."""
    now = utcnow()
    for start in range(0, len(rows), _CHUNK):
        await session.execute(insert(_aside), [
            {"turn_id": None, "native_ref": None, **r, "move_id": move_id, "id": uuid.uuid4(), "chat_id": chat_id,
             "session_id": session_row_id, "seq": start + i, "rev": 0, "created_at": now}
            for i, r in enumerate(rows[start : start + _CHUNK])])


async def only_the_newest_copy(session: AsyncSession, chat_id: uuid.UUID, move_id: uuid.UUID) -> int:
    """A chat that moves again and again sets the same aside each time: the
    move at hand has it now, so the ones before need no copy of their own.
    Needs no lock on the chat. Matched here and not in SQL: right after a move
    the database has no figures of these rows, and took minutes."""
    rows = (await session.execute(select(
        _aside.c.move_id, _aside.c.id, _aside.c.session_id, _aside.c.source_key, _aside.c.payload_hash,
    ).where(_aside.c.chat_id == chat_id, _aside.c.payload_hash.is_not(None)))).all()
    new = {(r.session_id, r.source_key, r.payload_hash) for r in rows if r.move_id == move_id}
    old: dict[uuid.UUID, list[uuid.UUID]] = {}
    for r in rows:
        if r.move_id != move_id and (r.session_id, r.source_key, r.payload_hash) in new:
            old.setdefault(r.move_id, []).append(r.id)
    for of, ids in old.items():
        for start in range(0, len(ids), 5000):
            await session.execute(delete(_aside).where(_aside.c.move_id == of, _aside.c.id.in_(ids[start : start + 5000])))
    return sum(map(len, old.values()))


async def put_back(session: AsyncSession, chat: LockedChat, move_id: uuid.UUID, *where: Any) -> int:
    """Shows entries of a move that were set aside again, with fresh numbers.
    The caller has made sure that their keys are free and their sessions
    there."""
    names, mine = [c.name for c in _entries.c], (_aside.c.move_id == move_id, *where)
    count = (await session.execute(select(func.count()).select_from(_aside).where(*mine))).scalar_one()
    if not count:
        return 0
    rev, seq = await _take(session, chat.id, revs=count, seqs=count)
    place = func.row_number().over(order_by=(_aside.c.ts.asc().nulls_first(), _aside.c.seq.asc())) - 1
    given = {"seq": seq + place, "rev": rev + place}
    await session.execute(insert(_entries).from_select(
        names, select(*[given.get(n, _aside.c[n]) for n in names]).where(*mine)))
    await session.execute(delete(_aside).where(*mine))
    return count


async def remove_entries(session: AsyncSession, *where: Any) -> int:
    """Deletes the entries matching ``where`` (conditions on
    ``ChatEvent.__table__``) and marks their chats reset. Returns the entries
    deleted."""
    chat_ids: Iterable[uuid.UUID] = (
        await session.execute(select(_entries.c.chat_id).where(*where).distinct())
    ).scalars().all()
    removed = 0
    for chat_id in sorted(chat_ids):
        await lock_chat(session, chat_id)
        gone = (await session.execute(delete(_entries).where(_entries.c.chat_id == chat_id, *where))).rowcount
        if gone:
            removed += gone
            await mark_reset(session, chat_id)
    return removed
