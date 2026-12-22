"""The ingester: the one reader of the chat journals (ADR-117 §6).

It follows every journal and turns its lines into entries, whether somebody
looks at the chat or not. It runs in the worker process, off by default
(``CHAT_CORE_MODE``):

* ``shadow`` — into the second schema (``shadow``), nobody sees it;
* ``on`` — into the record, for sessions that are the core's
  (``chat_sessions.writer``). Nothing hands a session over yet.

**Nothing is lost or doubled** by a restart, or by a second ingester started
by mistake: how far a journal is read stands in the session's row and is
written in the transaction of the entries. A piece of the file is read first,
then the chat is locked, and if somebody else has moved the place meanwhile
the piece is thrown away and read again.

**What is missing is said**: a hole in the numbers, a gap the writer reports,
a line that is no JSON, a file that was shortened, replaced or is gone put a
``gap`` entry into the chat (so every client hears of it the way it hears of
anything) and are noted on the session row, like a failed import today.

This module knows sessions and chats, never an agent: where the journals lie
and which chat MC has bound a session to comes in with each :class:`Source`
(``services/chat_journals.py``).
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError, StatementError
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import ChatEvent, ChatSession
from app.services import chat_record
from app.services.chat_core import shadow, state, write
from app.services.chat_core.journal import (
    FILE_GONE,
    LINE_UNREADABLE,
    PIECE_LINES,
    Entry,
    Fold,
    Gap,
    Piece,
    Position,
    UnknownFormat,
    keys_of,
    read_piece,
)
from app.utils import utcnow

logger = logging.getLogger(__name__)

#: How often every known journal is looked at (one ``stat`` each).
TICK_S = 0.25
#: How often new journals are looked for.
DISCOVER_S = 2.0
#: Journals read at the same time.
PARALLEL = 4
#: After a failure a journal waits this long, doubled each time up to the max.
RETRY_S, RETRY_MAX_S = 1.0, 60.0
#: A chat that takes nothing now (deleted, not handed over) is asked again.
ASK_AGAIN_S = 10.0
#: ``chat_sessions.last_error`` of a session with something missing.
INCOMPLETE = "journal_incomplete"

_sessions = ChatSession.__table__
_entries = ChatEvent.__table__


@dataclass(frozen=True)
class Source:
    """One journal and what the core must not know itself."""

    path: Path
    native_session_id: str
    #: The chat MC has bound the session to, ``None`` = none (yet).
    bind: Callable[[AsyncSession], Awaitable[uuid.UUID | None]]
    #: Makes a line fit to be stored (a sealed place's links and pictures) and
    #: keeps the pictures it names. Runs in a thread, before the transaction.
    prepare: Callable[[dict[str, Any]], dict[str, Any]] = lambda line: line


class NotNow(Exception):
    """The chat takes nothing at the moment; the journal waits where it is."""


# ── One piece ────────────────────────────────────────────────────────────


async def _open(db: AsyncSession, source: Source, chat_id: uuid.UUID) -> uuid.UUID | None:
    if settings.chat_core_mode == "shadow":
        return await shadow.open_session(db, chat_id, source.native_session_id, str(source.path))
    return (
        await db.execute(
            select(_sessions.c.id).where(
                _sessions.c.chat_id == chat_id,
                _sessions.c.native_session_id == source.native_session_id,
                _sessions.c.writer == write.CORE,
            )
        )
    ).scalar_one_or_none()


def _new_session() -> AsyncSession:
    return shadow.shadow_session() if settings.chat_core_mode == "shadow" else database.async_session_maker()


async def _place(db: AsyncSession, row_id: uuid.UUID) -> Position:
    row = (
        await db.execute(
            select(_sessions.c.journal_offset, _sessions.c.journal_n, _sessions.c.journal_tail)
            .where(_sessions.c.id == row_id)
        )
    ).one()
    return Position(row.journal_offset, row.journal_n, row.journal_tail)


async def _has_facts(db: AsyncSession, row_id: uuid.UUID) -> bool:
    return (
        await db.execute(select(_sessions.c.journal_state).where(_sessions.c.id == row_id))
    ).scalar_one() is not None


async def ingest(source: Source, *, lines: int = PIECE_LINES, skip_bad: bool = False) -> bool:
    """Takes over the next piece of one journal. Returns whether more waits.
    ``skip_bad``: the one line of this piece cannot be stored: say so in the
    chat and go on behind it."""
    async with database.async_session_maker() as db:
        chat_id = await source.bind(db)
    if chat_id is None:
        raise NotNow("no chat")
    async with _new_session() as db:
        row_id = await _open(db, source, chat_id)
        if row_id is None:
            raise NotNow("not the core's session")
        start = await _place(db, row_id)
        if start.offset and not await _has_facts(db, row_id):
            # Read before there was a state: once more from the start. What is
            # stored is recognised by its key.
            await write.lock_chat(db, chat_id)
            await db.execute(update(_sessions).where(_sessions.c.id == row_id).values(
                journal_offset=0, journal_n=0, journal_tail=None, journal_state=state.empty()))
            start = Position()
        await db.commit()

    piece = await asyncio.to_thread(_read, source, start, lines)
    if piece is None:
        return False
    if skip_bad:
        piece = Piece(piece.start, piece.end, [
            Gap(f"gap:{source.native_session_id}:b{start.offset}", LINE_UNREADABLE)], piece.more)

    async with _new_session() as db:
        done = await _store(db, chat_id, row_id, piece)
        await db.commit()
    return piece.more or not done


def _read(source: Source, start: Position, lines: int) -> Piece | None:
    piece = read_piece(source.path, start, session=source.native_session_id, lines=lines)
    if piece is None:
        return None
    items = [i if isinstance(i, Gap) else source.prepare(i) for i in piece.items]
    return Piece(piece.start, piece.end, items, piece.more)


async def _store(db: AsyncSession, chat_id: uuid.UUID, row_id: uuid.UUID, piece: Piece) -> bool:
    """Entries and place in one transaction, under the chat's lock. ``False``:
    somebody else was faster, nothing was written."""
    chat = await write.lock_chat(db, chat_id)
    if await write.writer_of(db, chat, row_id) != write.CORE:
        raise NotNow("not the core's session")
    if await _place(db, row_id) != piece.start:
        return False
    if chat.deleted_at is not None and chat.purged_at is None:
        # It may be restored: the journal keeps what comes meanwhile.
        raise NotNow("deleted")
    if chat.purged_at is None:
        await _store_entries(db, chat, row_id, piece)
    place = {
        "journal_offset": piece.end.offset, "journal_n": piece.end.n, "journal_tail": piece.end.tail,
    }
    if any(isinstance(i, Gap) for i in piece.items):
        place |= {"last_error": INCOMPLETE, "last_error_at": utcnow()}
    if chat.purged_at is None:
        held = (await db.execute(select(_sessions.c.journal_state).where(_sessions.c.id == row_id))).scalar_one()
        place["journal_state"] = state.fold(held, piece.items)
    await db.execute(update(_sessions).where(_sessions.c.id == row_id).values(**place))
    if chat.purged_at is None:
        await write.refresh_state(db, chat.id)
    return True


async def _store_entries(db: AsyncSession, chat: write.LockedChat, row_id: uuid.UUID, piece: Piece) -> None:
    keys = keys_of(piece.items)
    if not keys:
        return
    stored = {
        r.source_key: Entry(chat_record._aware(r.ts), r.payload, r.turn_id, r.native_ref)
        for r in (
            await db.execute(
                select(_entries.c.source_key, _entries.c.ts, _entries.c.payload,
                       _entries.c.turn_id, _entries.c.native_ref)
                .where(_entries.c.chat_id == chat.id, _entries.c.source_key.in_(sorted(keys)))
            )
        ).all()
    }
    fold = Fold(stored, last_ts=chat_record._aware(await write.last_ts(db, chat.id)), now=utcnow())
    for item in piece.items:
        fold.apply(item)
    rows = []
    for key, entry in fold.changed().items():
        row = chat_record.prepared_row(key, entry.payload)
        said = f"{row['payload_hash']}|{entry.turn}|{entry.native_ref}"
        rows.append({
            **row, "ts": entry.ts, "turn_id": entry.turn, "native_ref": entry.native_ref,
            "payload_hash": hashlib.sha256(said.encode()).hexdigest(),
        })
    rows = chat_record.kept_by_clear(chat.cleared_at, rows)
    if rows:
        await write.put_entries(db, chat, row_id, rows, last_state_counts=True)
        await chat_record.touch_activity(db, chat.id, rows)


async def report_gone(source: Source) -> None:
    """The journal was there and is not any more: what it still held is lost."""
    async with database.async_session_maker() as db:
        chat_id = await source.bind(db)
    if chat_id is None:
        return
    async with _new_session() as db:
        row_id = await _open(db, source, chat_id)
        if row_id is None:
            return
        place = await _place(db, row_id)
        gap = Gap(f"gap:{source.native_session_id}:gone@{place.offset}", FILE_GONE)
        await _store(db, chat_id, row_id, Piece(place, place, [gap]))
        await db.commit()


# ── The loop ─────────────────────────────────────────────────────────────


@dataclass
class _Follow:
    source: Source
    #: ``(size, mtime_ns)`` when it was last read to its end.
    seen: tuple[int, int] | None = None
    wait_until: float = 0.0
    failures: int = 0
    #: So many lines are still taken one by one: among them is one the
    #: database refuses.
    singles: int = 0


def _is_bad_content(exc: BaseException) -> bool:
    """Would the same lines fail again? (Not: no connection, no disk, a lock.)"""
    if isinstance(exc, DBAPIError):
        state = str(getattr(getattr(exc, "orig", None), "sqlstate", "") or "")
        return state[:2] in ("22", "23") or state == "54000"
    return isinstance(exc, (StatementError, ValueError, TypeError, KeyError, AttributeError, RecursionError))


class JournalIngester:
    """The background service."""

    def __init__(self, discover: Callable[[], Awaitable[list[Source]]] | None = None) -> None:
        self._discover = discover
        self._follows: dict[Path, _Follow] = {}
        self._task: asyncio.Task | None = None
        self.pieces = 0
        self.errors = 0

    async def start(self) -> None:
        if self._task is not None or settings.chat_core_mode == "off" or not chat_record.enabled():
            return
        self._task = asyncio.create_task(self._loop(), name="chat_journal_ingester")
        logger.info("chat journal ingester started (mode=%s)", settings.chat_core_mode)

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        looked = float("-inf")
        while True:
            try:
                if time.monotonic() - looked >= DISCOVER_S:
                    await self.discover()
                    looked = time.monotonic()
                await self.tick()
            except Exception:  # noqa: BLE001 — never kill the loop
                self.errors += 1
                logger.exception("chat journal ingester: tick failed")
            await asyncio.sleep(TICK_S)

    async def discover(self) -> None:
        found = self._discover
        if found is None:
            from app.services.chat_journals import sources as found
        listed = {s.path: s for s in await found()}
        for path, source in listed.items():
            follow = self._follows.setdefault(path, _Follow(source))
            follow.source = source
        for path in [p for p in self._follows if p not in listed]:
            follow = self._follows.pop(path)
            if follow.seen is not None and path.parent.is_dir() and not path.exists():
                # Its folder is still there: the file itself was taken away.
                await self._guarded(follow, report_gone(follow.source))

    async def tick(self) -> None:
        """One look at every journal; the ones that grew are read to their end."""
        now = time.monotonic()
        due = [f for f in self._follows.values() if f.wait_until <= now]
        stats = await asyncio.to_thread(_stats, [f.source.path for f in due])
        grown = [(f, s) for f, s in zip(due, stats) if s is not None and s != f.seen]
        gate = asyncio.Semaphore(PARALLEL)

        async def one(follow: _Follow, stat: tuple[int, int]) -> None:
            async with gate:
                await self._guarded(follow, self._read_to_end(follow, stat))

        await asyncio.gather(*(one(f, s) for f, s in grown))

    async def _read_to_end(self, follow: _Follow, stat: tuple[int, int]) -> None:
        more = True
        while more:
            more = await ingest(follow.source, lines=1 if follow.singles else PIECE_LINES)
            self.pieces += 1
            follow.singles, follow.failures = max(0, follow.singles - 1), 0
        follow.seen = stat

    async def _guarded(self, follow: _Follow, work: Awaitable[None]) -> None:
        name = follow.source.path.name
        try:
            await work
        except NotNow:
            follow.wait_until = time.monotonic() + ASK_AGAIN_S
        except FileNotFoundError:
            pass  # the next discovery sees it
        except UnknownFormat as exc:
            follow.wait_until = time.monotonic() + RETRY_MAX_S
            self.errors += 1
            logger.error("chat journal %s: %s is not known here, nothing is read", name, exc)
        except Exception as exc:  # noqa: BLE001 — one journal never stops the others
            self.errors += 1
            if _is_bad_content(exc):
                if not follow.singles:
                    follow.singles = PIECE_LINES
                    logger.warning("chat journal %s: a piece was refused, line by line now", name, exc_info=True)
                    return
                logger.error("chat journal %s: a line cannot be stored, skipped", name, exc_info=True)
                try:
                    await ingest(follow.source, lines=1, skip_bad=True)
                    return
                except Exception:  # noqa: BLE001
                    logger.warning("chat journal %s: could not skip the line", name, exc_info=True)
            follow.failures += 1
            follow.wait_until = time.monotonic() + min(RETRY_S * 2 ** (follow.failures - 1), RETRY_MAX_S)
            logger.warning("chat journal %s: not read, trying again", name, exc_info=True)


def _stats(paths: list[Path]) -> list[tuple[int, int] | None]:
    out: list[tuple[int, int] | None] = []
    for path in paths:
        try:
            st = os.lstat(path)
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return out


journal_ingester = JournalIngester()
