"""The ingester: the one reader of the chat journals (ADR-117 §6).

It follows every journal and turns its lines into entries, whether somebody
looks at the chat or not. It runs in the worker process, off by default
(``CHAT_CORE_MODE``):

* ``shadow`` — into the second schema (``shadow``), nobody sees it;
* ``on`` — a chat that was handed over into the record, every other one into
  the shadow still (``home``, ``handover``).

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
import stat
import time
import uuid
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from sqlalchemy.exc import DBAPIError, NoResultFound, StatementError
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import ChatEvent, ChatSession
from app.services import chat_record
from app.services.chat_core import home, shadow, state, words, write
from app.services.chat_core.journal import (
    Cut,
    FILE_GONE,
    FILE_REPLACED,
    FILE_SHORTENED,
    LINE_UNREADABLE,
    PIECE_LINES,
    Entry,
    Fold,
    Gap,
    OldPart,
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
#: The same while nobody has said yet whose the journal is: the agent says it
#: a moment after it began the session, and somebody is waiting for an answer.
WHOSE_AGAIN_S = 1.0
#: ``chat_sessions.last_error`` of a session with something missing.
INCOMPLETE = "journal_incomplete"

_sessions = ChatSession.__table__
_entries = ChatEvent.__table__


async def _nothing() -> Cut:
    return Cut()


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
    #: What tells it from every other journal, of every place.
    name: str = ""
    #: What only today's writers have of the session: what its copy held
    #: before the journal began (``handover``). May raise ``CutUnknown``.
    cut: Callable[[], Awaitable[Cut]] = _nothing
    #: The agent's own folder the journal lies below (chosen by MC, never
    #: read from the journal). ``None``: only the file's folder is the root.
    root: Path | None = None

    def __post_init__(self) -> None:
        if not self.name:
            object.__setattr__(self, "name", self.native_session_id)


class NotNow(Exception):
    """The chat takes nothing at the moment; the journal waits where it is."""


NO_CHAT = "no chat"
NOBODY_KEEPS = "the backend does not keep the operator's words"


# ── One piece ────────────────────────────────────────────────────────────


async def _open(db: AsyncSession, source: Source, chat_id: uuid.UUID, record: bool) -> uuid.UUID | None:
    if not record:
        return await shadow.open_session(db, chat_id, source.native_session_id, str(source.path))
    own = (
        await db.execute(
            select(_sessions.c.id).where(
                _sessions.c.chat_id == chat_id,
                _sessions.c.native_session_id == source.native_session_id,
                _sessions.c.writer == write.CORE,
            )
        )
    ).scalar_one_or_none()
    if own is not None or not await home.handed_over(db, chat_id):
        return own
    from app.services.chat_core import handover

    return await handover.take_over_session(db, chat_id, source.native_session_id, source.cut)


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
        record = chat_id is not None and await home.in_record(db, chat_id)
    if chat_id is None:
        raise NotNow(NO_CHAT)
    async with home.session(record) as db:
        row_id = await _open(db, source, chat_id, record)
        if row_id is None:
            raise NotNow("not the core's session")
        start = await _place(db, row_id)
        if start.offset and not await _has_facts(db, row_id):
            # Read before there was a state: once more from the start. What is
            # stored is recognised by its key.
            await write.lock_chat(db, chat_id)
            # Only if that is still so: another reader can have been here.
            if not await _has_facts(db, row_id):
                await db.execute(update(_sessions).where(_sessions.c.id == row_id).values(
                    journal_offset=0, journal_n=0, journal_tail=None, journal_state=state.empty()))
            start = await _place(db, row_id)
        first = record and not start.offset
        began = await words.since(db)
        if began is None:
            raise NotNow(NOBODY_KEEPS)
        old = await _old_parts(db, source, row_id, start, began)
        await db.commit()
    if first:
        await shadow.goes_along(chat_id, source.native_session_id, str(source.path))
    elif not start.offset:
        # Begun in the shadow. Was it bound to another chat since the first
        # look, that one may have begun it already, and found nothing to take.
        async with database.async_session_maker() as db:
            now = await source.bind(db)
        if now not in (None, chat_id):
            await shadow.goes_along(now, source.native_session_id, str(source.path))
            raise NotNow("bound to another chat meanwhile")

    piece = await asyncio.to_thread(_read, source, start, lines, old)
    if piece is None:
        return False
    if skip_bad:
        piece = Piece(piece.start, piece.end, [
            Gap(f"gap:{source.native_session_id}:b{start.offset}", LINE_UNREADABLE)], piece.more, piece.old)

    async with home.session(record) as db:
        if await words.since(db) != began:
            raise NotNow(NOBODY_KEEPS)  # the lines may be from after its end
        done = await _store(db, chat_id, row_id, piece)
        await db.commit()
    return piece.more or not done


async def _old_parts(db: AsyncSession, source: Source, row_id: uuid.UUID, start: Position, began: datetime) -> list[OldPart]:
    """What was written into the journal while MC did not keep the operator's
    words; nothing when all of it is behind us."""
    held = (await db.execute(select(_sessions.c.words_from, _sessions.c.words_since).where(_sessions.c.id == row_id))).one()
    known = held.words_from is not None and chat_record._aware(held.words_since) == began
    if known and start.offset >= held.words_from:
        return []
    old = await words.old_parts(db, source.name)
    if not known:
        await db.execute(update(_sessions).where(_sessions.c.id == row_id).values(
            words_from=max((o.bytes for o in old), default=0), words_since=began))
    return old


def _read(source: Source, start: Position, lines: int, old: Sequence[OldPart] = ()) -> Piece | None:
    piece = read_piece(source.path, start, session=source.native_session_id, lines=lines, old=old, root=source.root)
    if piece is None:
        return None
    items = [i if isinstance(i, Gap) else source.prepare(i) for i in piece.items]
    return Piece(piece.start, piece.end, items, piece.more, piece.old)


async def _store(db: AsyncSession, chat_id: uuid.UUID, row_id: uuid.UUID, piece: Piece) -> bool:
    """Entries and place in one transaction, under the chat's lock. ``False``:
    somebody else was faster, nothing was written."""
    chat = await write.lock_chat(db, chat_id)
    if await write.writer_of(db, chat, row_id) != write.CORE:
        raise NotNow("not the core's session")
    if (await db.execute(select(_sessions.c.chat_id).where(_sessions.c.id == row_id))).scalar_one() != chat_id:
        raise NotNow("bound to another chat meanwhile")
    if await _place(db, row_id) != piece.start:
        return False
    if chat.deleted_at is not None and chat.purged_at is None:
        # It may be restored: the journal keeps what comes meanwhile.
        raise NotNow("deleted")
    place = {
        "journal_offset": piece.end.offset, "journal_n": piece.end.n, "journal_tail": piece.end.tail,
    }
    if any(isinstance(i, Gap) and i.reason in (FILE_SHORTENED, FILE_REPLACED) for i in piece.items):
        # Another file under the old name: nothing in it is old.
        place["words_from"] = 0
    held = (await db.execute(select(_sessions.c.journal_state).where(_sessions.c.id == row_id))).scalar_one()
    missing = False
    if chat.purged_at is None:
        waited = {m["messageId"]: None if "chars" in m else m["text"] for m in (held or {}).get("queue", []) if m.get("before")}
        missing = await _store_entries(db, chat, row_id, piece, words.Old(piece.old, waited))
    if missing or any(isinstance(i, Gap) for i in piece.items):
        place |= {"last_error": INCOMPLETE, "last_error_at": utcnow()}
    if chat.purged_at is None:
        place["journal_state"] = facts = state.fold(held, piece.items)
        if piece.old:
            # Only what these lines put into the queue: the others are known.
            came = {i.get("id") for i in piece.items if isinstance(i, dict) and i["type"] == "message"}
            facts["queue"] = [{**m, "before": True} if m["messageId"] in came else m for m in facts["queue"]]
    await db.execute(update(_sessions).where(_sessions.c.id == row_id).values(**place))
    if chat.purged_at is None:
        await write.refresh_state(db, chat.id)
    return True


async def _store_entries(
    db: AsyncSession, chat: write.LockedChat, row_id: uuid.UUID, piece: Piece, old: words.Old,
) -> bool:
    """Returns whether something is missing that the lines alone do not say:
    a turn ended here whose beginning is not in the chat, or a line was
    refused by what the chat holds."""
    keys = keys_of(piece.items)
    if not keys:
        return False
    stored = await _stored(db, chat.id, keys)
    held = {k: e.payload for k, e in stored.items()}
    fold = Fold(stored, last_ts=chat_record._aware(await write.last_ts(db, chat.id)), now=utcnow())
    for item in piece.items:
        fold.apply(item)
    changed = fold.changed()
    await words.put_in(db, chat.id, changed, held, old=old)
    rows = chat_record.kept_by_clear(chat.cleared_at, _rows_of(changed))
    if rows:
        await write.put_entries(db, chat, row_id, rows, last_state_counts=True)
        await chat_record.touch_activity(db, chat.id, rows)
    return fold.missing


async def reword(chat_id: uuid.UUID, key: str) -> None:
    """MC's record came after the entry (``words.settle``)."""
    async with await home.session_of(chat_id) as db:
        row_id = (await db.execute(select(_entries.c.session_id).where(
            _entries.c.chat_id == chat_id, _entries.c.source_key == key))).scalar_one_or_none()
        if row_id is not None and await _ask_again(db, chat_id, row_id, {key}):
            await db.commit()


async def ask_again(db: AsyncSession, chat_id: uuid.UUID, row_id: uuid.UUID) -> None:
    """The session has come to this chat: what MC had no record of in the
    other one it may have in this. Does not commit."""
    rows = (await db.execute(select(_entries.c.source_key, _entries.c.payload).where(
        _entries.c.session_id == row_id, _entries.c.kind.in_(("notice", "request"))))).all()
    keys = {r.source_key for r in rows if r.payload.get("record") == words.NONE}
    if keys:
        await _ask_again(db, chat_id, row_id, keys)


async def _ask_again(db: AsyncSession, chat_id: uuid.UUID, row_id: uuid.UUID, keys: set[str]) -> bool:
    chat = await write.lock_chat(db, chat_id)
    if chat.deleted_at is not None or await write.writer_of(db, chat, row_id) != write.CORE:
        return False
    stored = await _stored(db, chat_id, keys)
    await words.put_in(db, chat_id, stored, {k: e.payload for k, e in stored.items()})
    await write.put_entries(db, chat, row_id, _rows_of(stored), last_state_counts=True)
    return True


async def question_in(db: AsyncSession, chat_id: uuid.UUID, key: str) -> tuple[dict[str, Any] | None, bool]:
    """The question as it stands in the chat now, and nobody changes it until
    ``db`` (``home.session_of``) commits. ``None``: the core has none. And
    whether it is closed."""
    try:
        await write.lock_chat(db, chat_id)
    except NoResultFound:
        return None, False  # nothing of this chat was read yet
    payload = (await db.execute(select(_entries.c.payload).where(
        _entries.c.chat_id == chat_id, _entries.c.source_key == key))).scalar_one_or_none()
    if payload is None or payload.get("kind") != "request":
        return None, False
    return words.asked_of(payload), payload.get("status") != "open"


async def _stored(db: AsyncSession, chat_id: uuid.UUID, keys: set[str]) -> dict[str, Entry]:
    return {
        r.source_key: Entry(chat_record._aware(r.ts), r.payload, r.turn_id, r.native_ref)
        for r in (
            await db.execute(
                select(_entries.c.source_key, _entries.c.ts, _entries.c.payload,
                       _entries.c.turn_id, _entries.c.native_ref)
                .where(_entries.c.chat_id == chat_id, _entries.c.source_key.in_(sorted(keys)))
            )
        ).all()
    }


def _rows_of(changed: dict[str, Entry]) -> list[dict[str, Any]]:
    rows = []
    for key, entry in changed.items():
        row = chat_record.prepared_row(key, entry.payload)
        said = f"{row['payload_hash']}|{entry.turn}|{entry.native_ref}"
        rows.append({
            **row, "ts": entry.ts, "turn_id": entry.turn, "native_ref": entry.native_ref,
            "payload_hash": hashlib.sha256(said.encode()).hexdigest(),
        })
    return rows


async def report_gone(source: Source) -> None:
    """The journal was there and is not any more: what it still held is lost."""
    async with database.async_session_maker() as db:
        chat_id = await source.bind(db)
        record = chat_id is not None and await home.in_record(db, chat_id)
    if chat_id is None:
        return
    async with home.session(record) as db:
        row_id = await _open(db, source, chat_id, record)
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
        self._said_waiting = False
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
            if follow.seen is not None and path.parent.is_dir() and not _regular(path):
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
            self._said_waiting = False
            follow.singles, follow.failures = max(0, follow.singles - 1), 0
        follow.seen = stat

    async def _guarded(self, follow: _Follow, work: Awaitable[None]) -> None:
        name = follow.source.path.name
        try:
            await work
        except NotNow as exc:
            if exc.args == (NOBODY_KEEPS,) and not self._said_waiting:
                self._said_waiting = True
                logger.warning("chat journals are not read: %s (is it on there?)", NOBODY_KEEPS)
            follow.wait_until = time.monotonic() + (WHOSE_AGAIN_S if exc.args == (NO_CHAT,) else ASK_AGAIN_S)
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


def _regular(path: Path) -> bool:
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False


def _stats(paths: list[Path]) -> list[tuple[int, int] | None]:
    out: list[tuple[int, int] | None] = []
    for path in paths:
        try:
            st = os.lstat(path)
            out.append((st.st_size, st.st_mtime_ns) if stat.S_ISREG(st.st_mode) else None)
        except OSError:
            out.append(None)
    return out


journal_ingester = JournalIngester()
