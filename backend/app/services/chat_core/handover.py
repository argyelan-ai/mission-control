"""A chat moves from today's record into the chat core's, and back (ADR-117 §10).

Until then the core has written it into the shadow, and the comparison has
looked at exactly those rows. So they are what moves: into the record, in
place of the rows today's writers made of the same part of the session, with
the place in the journal. All of it is one transaction under the locks of
both chats: either the chat has moved, or nothing has happened.

**A move never deletes a row.** What has to go out of sight is set aside in
the same transaction (``ChatSetAside``), can be looked at and shown again, and
goes after 30 days, or at once when a person clears or deletes the chat.

**"I do not know" is never "there was nothing".** Every session has to be
accounted for, and a row that only the database has stays in sight, unless the
core says the same. Every move says its numbers, and compares them with what
should have come. If they do not add up, it does not happen.

**A healthy chat always gets through.** Every refusal names a way out that
works (:data:`WAY_OUT`); a chat that cannot move is as bad as a lost one.

**The cut.** A journal's first line says how long today's copy of the session
was then. What the copy has up to there only today's writers have: it stays.

**The way back** reads today's copy again from its start. That copy was
written all the time, but it can have holes, so it is compared first. The
shadow goes on where it was, so the chat can move once more. Who is who is
told by the keys alone, never by the words: a copy with other ids than the
chat showed is refused, and taken as it is when asked all the same.

What MC itself wrote into the chat (a switch, an install request) is nobody
else's and stays both times.
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import functools
import json
import logging
import os
import stat
import time
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Iterable, Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, column, func, or_, select, table, true, update
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatMove, ChatSession, ChatSetAside
from app.services import chat_record
from app.services.chat_core import compare, shadow, write
from app.services.chat_core.journal import CARD_KINDS, CORE_KEYS, Cut, CutUnknown, Entry, keys_digest
from app.services.chat_record_import import agent_snapshot
from app.utils import utcnow

logger = logging.getLogger(__name__)

_entries = ChatEvent.__table__
_sessions = ChatSession.__table__


def _shadowed(of: Any) -> Any:
    return table(of.name, *[column(c.name, c.type) for c in of.c], schema=shadow.SCHEMA)


_shadow_chats, _shadow_sessions, _shadow_entries = map(_shadowed, (Chat.__table__, _sessions, _entries))
#: What of a session row goes with its entries.
_PLACE = (
    "journal_offset", "journal_n", "journal_tail", "journal_state", "words_from", "words_since", "last_error", "last_error_at",
)


class CannotMove(Exception):
    """Nothing was done. ``reason`` for a client, ``why`` for a person."""

    def __init__(self, reason: str, why: list[str] | None = None, *, and_differ: bool = False) -> None:
        super().__init__(reason, why)
        #: ``and_differ``: beside the reason the records differ too, and
        #: ``why`` says how. ``--all-the-same`` is asked once, for both.
        self.reason, self.why, self.and_differ = reason, why or [], and_differ
        #: What ``--all-the-same`` would do now: the numbers of the move, made
        #: and undone (:func:`foretell`). ``None``: not known.
        self.then: dict[str, Any] | None = None


def foretell(counts: dict[str, Any]) -> str:
    """Before the deed, in one sentence: what ``--all-the-same`` sets aside."""
    return (f"With --all-the-same, {counts['set_aside']} of the {counts['before']} entries the chat holds now (a clear only "
            f"hides them) are set aside and {counts['taken_over']} come in their place ({counts['after']} then); 'restore' "
            "shows the set-aside ones again.")


_AGAIN = "Run the command again with --all-the-same."
#: For a person: what helps.
WAY_OUT = {
    "core_is_not_on": "Set CHAT_CORE_MODE=on, and make backend and worker anew.",
    "chat_gone": "Check the id. A chat whose record was emptied for good (the purge after a delete) has nothing left to move.",
    "chat_deleted": "A deleted chat need not move: it stays as it is until it goes for good. To keep it, restore it first "
                    "(Undo right after the delete, or POST /api/v1/chat-record/chats/<id>/restore), then run the command again.",
    "no_agent": "Only a chat that began with an agent has anything of the chat core's. This one stays with today's writers "
                "and works as before.",
    "chat_archived": "Take the chat out of the archive first.",
    "in_a_place": "A chat with a computer of its own is the chat core's from its first line, and has no copy of today's "
                  "writers to go back to. It stays as it is.",
    "agent_busy": "Wait until the agent's turn has ended, answer its question, or press Stop. Then run the command again.",
    "turn_open": "An answer of the agent began and has no end. If the agent still works, wait for its end, or press Stop. "
                 "If it ended without one (its program stopped or crashed), the program's next start closes it: start the "
                 "agent again, or send it a message. Then run the command again.",
    "message_waits": "A message waits to be sent. Take it back ('Take back' under it), or wait until the agent has "
                     "answered it. Then run the command again. A message the agent did not get does not hold it.",
    "went_on": "Something came in while it moved, and nothing was changed. Run the command again when the chat rests.",
    "compare_running": "Another comparison is under way. Run the command again in a few minutes.",
    "compare_not_clean": f"The two records differ. {_AGAIN} The chat then shows what the chat core has, and today's "
                         "entries are set aside; 'restore' shows them again.",
    "session_not_known": f"{_AGAIN} These older sessions then stay in the chat as they are, and only the others move.",
    "current_session_not_known": "It is the conversation the chat goes on with. Send /new in it, then a message. If /new begins a "
                                 "new conversation in this same chat, run the command again with --all-the-same. If it opens "
                                 "another chat (the new view, or CHAT_RECORD_NEW_AS_CHAT), go on in that one: it can move. This "
                                 "one stays with today's writers and works as before.",
    "nothing_to_move": "The chat core has nothing of this chat yet. Send a message in it, and run the command again.",
    "old_copy_incomplete": f"{_AGAIN} What is missing is then set aside; 'restore' shows it again. A session whose copy is gone "
                           "altogether keeps its entries.",
    "copy_ids_changed": f"Nobody can tell which of its entries the chat showed already. {_AGAIN} The chat then shows today's "
                        "copy as it is, and everything else of the session is set aside; 'restore' shows it again.",
    "numbers_do_not_add_up": "This is a fault in MC, not in the chat, and the chat is as it was. Please report it with the numbers.",
    "move_unknown": "'aside <chat id>' or 'aside all' lists the moves with their ids.",
}


#: Where the command shows what it does (:func:`_main`), at once and not when
#: it is done: some of it is for a person who decides.
SAY: Callable[[str], None] | None = None


def _step(what: str) -> None:
    """A long chat takes a while: whoever waits is told what for."""
    logger.info("%s", what)
    _show([what])


@contextlib.contextmanager
def _quiet() -> Iterator[None]:
    """A move that is made only to be undone says nothing on the way."""
    global SAY
    said, SAY = SAY, None
    try:
        yield
    finally:
        SAY = said


def _show(lines: Iterable[str]) -> None:
    """What the chat says is for whoever runs the command, not for the log."""
    for line in lines:
        if SAY is not None:
            SAY(f"  … {line}")


# ── Rows ─────────────────────────────────────────────────────────────────


def _mcs_own() -> Any:
    """Condition on entries: a row MC wrote itself, not the core for a
    journal. Both use ``card:``; the kind tells them apart, because a journal
    can say none of MC's (``chat_core/values.py``)."""
    key = _entries.c.source_key
    return ~chat_record.transcript_rows(key) & ~and_(
        func.substr(key, 1, len(chat_record.MC_KEY_CARD)) == chat_record.MC_KEY_CARD, _entries.c.kind.in_(CARD_KINDS))


def _cores(t: Any) -> Any:
    """Condition on the rows of ``t``: the core's, for a journal. Never one of
    MC's own, although both use ``card:`` (:func:`_mcs_own`). A step has the
    key ``tool:`` on both sides; its turn only a journal knows."""
    def begins(k: str) -> Any:
        here = func.substr(t.c.source_key, 1, len(k)) == k
        return and_(here, t.c.turn_id.is_not(None)) if k == "tool:" else here
    return or_(*map(begins, CORE_KEYS))


def _parts(keys: list[str]) -> Iterable[list[str]]:
    """Keys a few thousand at a time: one statement has room for so many."""
    for i in range(0, len(keys), 5000):
        yield keys[i : i + 5000]


async def _in_parts(db: AsyncSession, chat: write.LockedChat, move_id: uuid.UUID, row_id: uuid.UUID, keys: list[str]) -> int:
    return sum([await write.set_aside(db, chat, move_id, _entries.c.session_id == row_id, _entries.c.source_key.in_(part))
                for part in _parts(keys)])


async def _put_back(db: AsyncSession, chat: write.LockedChat, move_id: uuid.UUID, keys: list[str]) -> int:
    return sum([await write.put_back(db, chat, move_id, ChatSetAside.__table__.c.source_key.in_(part)) for part in _parts(keys)])


async def _set_old_aside(
    db: AsyncSession, chat: write.LockedChat, move_id: uuid.UUID, row_id: uuid.UUID, cut: Cut, shadow_row: uuid.UUID | None,
) -> tuple[int, int]:
    """What today's writers have of the session behind the cut, and what a
    :func:`restore` has shown of the core's. Returns how many went, and how
    many rows stay in sight, because only the database has them: they are not
    in today's copy (any more), and the core does not say the same.
    ``shadow_row``: the core's own session; ``None`` = it has read nothing of
    it yet, so nobody can say (:class:`_NotInCopy`)."""
    ours = await write.set_aside(db, chat, move_id, _entries.c.session_id == row_id, _cores(_entries), ~_mcs_own())
    rows = (await db.execute(select(_entries.c.source_key, _entries.c.ts).where(
        _entries.c.session_id == row_id, chat_record.transcript_rows(_entries.c.source_key)))).all()
    # A copy that somebody has changed can have later lines where the older
    # ones stood: their time says so, and the core decides.
    late = {r.source_key for r in rows if r.source_key in cut.before and cut.is_later(chat_record._aware(r.ts))}
    gone = {r.source_key for r in rows if r.source_key not in cut.before} | late
    stay: set[str] = set()
    if strange := sorted(gone - cut.all | late):
        held = (await db.execute(select(_entries.c.source_key, _entries.c.kind, _entries.c.payload).where(
            _entries.c.session_id == row_id, _entries.c.source_key.in_(strange)))).all()
        said = {r.source_key: what for r in held if (what := _said(r)) is not None}
        if said and shadow_row is None:
            raise _NotInCopy(len(said))
        if said:
            stay = await _only_here(db, row_id, shadow_row, gone - set(strange), said)
    return ours + await _in_parts(db, chat, move_id, row_id, sorted(gone - stay)), len(stay)


async def _older_lists(db: AsyncSession, row_id: uuid.UUID, cut: Cut) -> list[str]:
    """What only the database has and the core cannot say: the task lists
    before the newest (today's live writer stored each, its copy names only
    that one), and an answer to a question."""
    rows = (await db.execute(select(_entries.c.source_key, _entries.c.kind, _entries.c.payload).where(
        _entries.c.session_id == row_id, _entries.c.kind.in_(_SEEN)).order_by(_entries.c.ts, _entries.c.seq))).all()

    def what(r: Any) -> str:
        if r.kind == "todo":
            return "an earlier task list: " + ", ".join(
                " ".join(str(i.get("content") or "").split()) for i in r.payload.get("items") or [] if isinstance(i, dict))
        return "an answer to a question: " + json.dumps(r.payload.get("content") or r.payload.get("status"), ensure_ascii=False)
    return [what(r)[:120] for r in rows if r.source_key not in cut.all]


#: What a person sees and :func:`_said` has no words for.
_SEEN = ("todo", "elicitation_result")


async def _only_here(
    db: AsyncSession, row_id: uuid.UUID, shadow_row: uuid.UUID, in_copy: set[str], said: dict[str, tuple[str, str]],
) -> set[str]:
    """Of the rows ``said`` those the core does not say too, beside the ones
    that today's copy has."""
    core = Counter(map(_said, (await db.execute(select(_shadow_entries.c.kind, _shadow_entries.c.payload).where(
        _shadow_entries.c.session_id == shadow_row))).all()))
    for row in (await db.execute(select(_entries.c.source_key, _entries.c.kind, _entries.c.payload).where(
            _entries.c.session_id == row_id))).all():
        if row.source_key in in_copy:
            core[_said(row)] -= 1
    out = set()
    for key, what in said.items():
        if core[what] > 0:
            core[what] -= 1
        else:
            out.add(key)
    return out


class _NotInCopy(Exception):
    """Words of the record that today's copy does not have (yet)."""


async def _count(db: AsyncSession, chat_id: uuid.UUID) -> int:
    return (await db.execute(select(func.count()).select_from(_entries).where(_entries.c.chat_id == chat_id))).scalar_one()


async def _begin_move(db: AsyncSession, chat_id: uuid.UUID, direction: str) -> ChatMove:
    move = ChatMove(chat_id=chat_id, direction=direction, at=utcnow())
    db.add(move)
    await db.flush()
    return move


async def _add_up(db: AsyncSession, move: ChatMove, *, before: int, set_aside: int, taken_over: int, **more: Any) -> dict[str, Any]:
    """The numbers of a move, or :class:`CannotMove`. ``taken_over`` is how
    many SHOULD have come, counted where they come from: what is really there
    now is counted here."""
    counts = {"before": before, "taken_over": taken_over, "set_aside": set_aside,
              "after": await _count(db, move.chat_id), **more}
    if counts["after"] != before - set_aside + taken_over:
        raise CannotMove("numbers_do_not_add_up", [
            f"before {before}, set aside {set_aside}, {taken_over} should have come, and there are {counts['after']}"])
    move.counts = counts
    db.add(move)
    return counts


async def _tidy(chat_id: uuid.UUID, move_id: uuid.UUID) -> None:
    """After the move, in its own time: it has happened, whatever this does."""
    try:
        async with database.async_session_maker() as db:
            await write.only_the_newest_copy(db, chat_id, move_id)
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("chat %s: what older moves set aside twice stays for now", chat_id, exc_info=True)


async def _own_session(db: AsyncSession, chat: Chat, native: str) -> uuid.UUID:
    """The record's row of the session: today's writers have made it, or
    nobody has. They say where their copy is; the journal is not that."""
    row = await chat_record.ensure_session(
        db, chat, native_session_id=native, harness=chat.harness, runtime_id=None, model=None, place=None,
        transcript_path=None)
    return row.id


# ── Into the core ────────────────────────────────────────────────────────


async def _seen(db: AsyncSession, chat_id: uuid.UUID, *, lock: bool = False) -> tuple[Any, dict[str, int]]:
    """How far the shadow of the chat is: its counter, and each journal."""
    query = select(_shadow_chats.c.next_rev).where(_shadow_chats.c.id == chat_id)
    rev = (await db.execute(query.with_for_update(key_share=True) if lock else query)).scalar_one_or_none()
    rows = await db.execute(select(_shadow_sessions.c.native_session_id, _shadow_sessions.c.journal_offset).where(
        _shadow_sessions.c.chat_id == chat_id))
    return rev, dict(rows.all())


def _works(state: dict[str, Any] | None) -> bool:
    return any((state or {}).get(k) for k in ("turns", "helpers", "requests"))


def _waits(state: dict[str, Any] | None) -> bool:
    """A message the agent did not get waits for nobody: it only stands there
    to be sent again or discarded."""
    return any(m.get("state") != "lost" for m in (state or {}).get("queue") or [])


#: A chat that works a lot rests only for moments. The first comparison reads
#: all its sessions, every further one only what has changed since and what
#: was not clean; so it is soon shorter than such a moment.
ROUNDS, BETWEEN_S = 8, 0.5
#: How far a file's time may be behind the clock.
_CLOCK = timedelta(seconds=5)


async def hand_over(chat_id: uuid.UUID, *, all_the_same: bool = False) -> dict[str, Any] | None:
    """The chat is the core's from now on; returns the numbers, ``None`` = it
    was already. :class:`CannotMove`: nothing was done. ``all_the_same``: also
    with differences, and without the older sessions of which nobody can say
    what the core has; those stay as they are.

    Each round: read the journals to their end, compare, and then, under the
    locks of both chats, move exactly what was compared. If something came
    in between, once more. No lock is held while files are read."""
    from app.services import chat_compare, chat_journals

    if settings.chat_core_mode != "on":
        raise CannotMove("core_is_not_on")
    clean = (chat_compare.SAME, chat_compare.EXPLAINED)
    verdicts: dict[str, Any] = {}
    since = datetime.min.replace(tzinfo=timezone.utc)
    refused = CannotMove("went_on")
    for turn in range(ROUNDS):
        if turn:
            await asyncio.sleep(BETWEEN_S)
        async with database.async_session_maker() as db:
            chat = await db.get(Chat, chat_id)
            if chat is None or chat.purged_at is not None:
                raise CannotMove("chat_gone")
            if chat.deleted_at is not None:
                raise CannotMove("chat_deleted")
            if chat.legacy_agent_id is None and chat.place_id is None:  # a place chat outlives its agent
                raise CannotMove("no_agent")
            if chat.core_since is not None:
                return None
            if chat.place_id is not None:
                raise CannotMove("in_a_place")
            if chat.archived_at is not None:
                raise CannotMove("chat_archived")
            agent_id = chat.legacy_agent_id
        began = datetime.now(timezone.utc)
        _step("reads the journals to their end")
        await chat_journals.read_to_end(agent_id, chat_id)
        async with database.async_session_maker() as db:
            seen = await _seen(db, chat_id)
            # What today's writers write from now on has a higher number.
            came_since = (await db.execute(select(Chat.__table__.c.next_rev).where(Chat.__table__.c.id == chat_id))).scalar_one()
        # Made now, not looked up: an older one says nothing about what came
        # since.
        _step("compares the two records")
        try:
            report = await chat_compare.compare_all(
                since=since, chat_id=chat_id, also={n for n, c in verdicts.items() if c.verdict not in clean})
        except chat_compare.Busy:
            raise CannotMove("compare_running") from None
        verdicts |= {c.session: c for c in report.chats}
        since = began - _CLOCK
        if not seen[1]:
            refused = CannotMove("nothing_to_move")
            continue
        cuts: dict[str, Cut] = {}
        unknown: dict[str, str] = {}
        for native in sorted(seen[1]):
            found = verdicts.get(native)
            if found is None or found.verdict not in chat_compare.LOOKED:
                unknown[native] = "its files are not there to compare" if found is None else str(found.why or found.verdict)
                continue
            try:
                cuts[native] = await chat_journals.cut_of(agent_id, native)
            except CutUnknown as exc:
                unknown[native] = f"what was there before the chat core is not known: {exc}"
        unlike = [c for c in verdicts.values() if c.verdict not in clean and c.verdict in chat_compare.LOOKED
                  and c.session not in unknown]
        differ = [f"{c.session}: {line}" for c in unlike
                  for line in [c.verdict + (f" ({c.why})" if c.why else ""), *compare.told_before(c.differences)]]
        if unknown:
            told = [f"{n}: {why}" for n, why in unknown.items()]
            current = await _goes_on_with(chat_id)
            if unknown.get(current) == chat_compare.TURN_OPEN:
                refused = CannotMove("turn_open", told + differ, and_differ=bool(differ))
                continue
            if current in unknown or not cuts:
                refused = CannotMove("current_session_not_known", told + differ, and_differ=bool(differ))
                continue
            if not all_the_same:
                refused = CannotMove("session_not_known", told + differ, and_differ=bool(differ))
        elif differ and not all_the_same:
            refused = CannotMove("compare_not_clean", differ)
        if not all_the_same and (unknown or differ):
            if turn == ROUNDS - 1:
                refused.then = await _rehearsed(chat_id, seen, cuts, came_since=came_since, differ=len(unlike),
                                                left_alone=len(unknown))
            continue
        _show(differ)  # who gives the order at once has not been told yet
        _step("moves the chat")
        try:
            if (counts := await _move(chat_id, seen, cuts, came_since=came_since, differ=len(unlike),
                                      left_alone=len(unknown))) is not None:
                return counts
            refused = CannotMove("went_on")
        except CannotMove as no:
            if no.reason not in ("agent_busy", "message_waits"):
                raise
            refused = no
    raise refused


async def _rehearsed(*args: Any, **more: int) -> dict[str, Any] | None:
    """The numbers of :func:`_move` with ``--all-the-same``, now: made and
    undone. ``None``: it would not go now either."""
    try:
        with _quiet():
            return await _move(*args, rehearse=True, **more)
    except Exception:  # noqa: BLE001 — a refusal is said all the same, only without the numbers
        logger.warning("the numbers of --all-the-same could not be counted", exc_info=True)
        return None


async def _goes_on_with(chat_id: uuid.UUID) -> str | None:
    """The session the chat is in now: the one whose journal spoke last."""
    async with database.async_session_maker() as db:
        rows = (await db.execute(select(_shadow_sessions.c.native_session_id, _shadow_sessions.c.journal_state).where(
            _shadow_sessions.c.chat_id == chat_id))).all()
    return max(rows, key=lambda r: ((r.journal_state or {}).get("opened") or "", (r.journal_state or {}).get("heard") or "")).native_session_id


async def _move(
    chat_id: uuid.UUID, compared: tuple[Any, dict[str, int]], cuts: dict[str, Cut], *, came_since: int,
    rehearse: bool = False, **more: int,
) -> dict[str, Any] | None:
    """The sessions of ``cuts``. ``None``: it is not what was compared any
    more. ``came_since``: the chat's ``next_rev`` before the cuts were read.
    ``rehearse``: only its numbers; nothing stays."""
    async with database.async_session_maker() as db:
        locked = await write.lock_chat(db, chat_id)
        chat = await db.get(Chat, chat_id, populate_existing=True)
        if chat.deleted_at is not None or chat.archived_at is not None or chat.core_since is not None:
            return None  # the next round says which
        if await _seen(db, chat_id, lock=True) != compared:
            return None
        state = (await db.execute(select(_shadow_chats.c.state).where(_shadow_chats.c.id == chat_id))).scalar_one()
        if _works(state):
            raise CannotMove("agent_busy")
        if _waits(state):
            raise CannotMove("message_waits")
        rows = [r for r in (await db.execute(select(_shadow_sessions).where(
            _shadow_sessions.c.chat_id == chat_id))).mappings().all() if r["native_session_id"] in cuts]
        # Somebody wrote into the chat after the cuts were read (today's import,
        # its live writer, MC itself): what came is in no cut, and the core
        # may not have it yet. The next round reads it all again.
        if (await db.execute(select(Chat.__table__.c.next_rev).where(Chat.__table__.c.id == chat_id))).scalar_one() != came_since:
            return None
        move, before = await _begin_move(db, chat_id, "there"), await _count(db, chat_id)
        move.copies = {n: fp for r in rows if (fp := cuts[n := r["native_session_id"]].fingerprint()) is not None}
        aside = came = only_here = lists = 0
        for row in rows:
            own = await _own_session(db, chat, row["native_session_id"])
            older = await _older_lists(db, own, cuts[row["native_session_id"]])
            _show([f"{row['native_session_id']}: sets aside {what}" for what in older])
            lists += len(older)
            went, stay = await _set_old_aside(db, locked, move.id, own, cuts[row["native_session_id"]], row["id"])
            aside, only_here = aside + went, only_here + stay
            await db.execute(update(_sessions).where(_sessions.c.id == own).values(
                writer=write.CORE, **{k: row[k] for k in _PLACE}))
            came += await write.copy_entries(db, locked, _shadow_entries, row["id"], own)
        chat.core_since = utcnow()
        db.add(chat)
        await db.flush()
        await write.refresh_state(db, chat_id)
        counts = await _add_up(db, move, before=before, set_aside=aside, taken_over=came, only_here=only_here, lists=lists, **more)
        if rehearse:
            await db.rollback()
            return counts
        await db.commit()
    await _tidy(chat_id, move.id)
    logger.info("chat %s is the chat core's now (%d sessions): %s", chat_id, len(rows), counts)
    return counts


async def take_over_session(
    db: AsyncSession, chat_id: uuid.UUID, native: str, cut: Callable[[], Awaitable[Cut]],
) -> uuid.UUID | None:
    """A session that began after its chat had moved: the core reads it from
    its beginning, and what one of today's writers was quicker with is set
    aside. ``None``: not now; the chat has gone back meanwhile, or nobody can
    say what was there before the journal. Does not commit."""
    chat = await db.get(Chat, chat_id)
    if chat is None:
        return None
    try:
        known = await cut()
    except CutUnknown as exc:
        logger.error("session %s of moved chat %s stays with today's writers: %s", native, chat_id, exc)
        return None
    locked = await write.lock_chat(db, chat_id)
    await db.refresh(chat)
    if chat.core_since is None:
        return None
    # Asked only now: whoever waited here may be the second one, and the first
    # has read the beginning already. That is no older version of anything.
    if (theirs := (await db.execute(select(_sessions.c.id).where(
            _sessions.c.chat_id == chat_id, _sessions.c.native_session_id == native[:200],
            _sessions.c.writer == write.CORE))).scalar_one_or_none()) is not None:
        return theirs
    own = await _own_session(db, chat, native)
    move, before = await _begin_move(db, chat_id, "session"), await _count(db, chat_id)
    move.copies = {native: fp} if (fp := known.fingerprint()) is not None else {}
    try:
        aside, _ = await _set_old_aside(db, locked, move.id, own, known, None)
    except _NotInCopy as exc:
        logger.warning("session %s of moved chat %s: %d rows are not in today's copy yet", native, chat_id, exc.args[0])
        await db.rollback()
        return None
    await _add_up(db, move, before=before, set_aside=aside, taken_over=0)
    # What today's reader noted of its copy says nothing about the journal.
    await db.execute(update(_sessions).where(_sessions.c.id == own).values(
        writer=write.CORE, last_error=None, last_error_at=None, failed_bytes=0,
        started_at=func.coalesce(_sessions.c.started_at, known.at)))
    return own


async def take_late_rows(db: AsyncSession, chat: Chat, from_id: uuid.UUID, own_id: uuid.UUID, native: str) -> int:
    """What of the core's session ``own_id`` stands in another chat of the
    agent, under the session row ``from_id``: a writer was quicker than the
    binding. All of it comes along. What today's writers have from behind the
    cut the core says itself, so that is set aside, not deleted: whatever the
    journal should lack is still there, and the way back shows it. When nobody
    can say where the journal began all of theirs is set aside, the session
    says so (``LATE_ROWS_ASIDE``), and :func:`settle_late_rows` asks again: in
    the chat it would stand twice, and where it was it is in a foreign one.
    Returns how many came and stand. Does not commit."""
    from app.services import chat_journals

    outside = (_entries.c.session_id == from_id, _entries.c.chat_id != chat.id)
    if (await db.execute(select(_entries.c.id).where(*outside).limit(1))).first() is None:
        return 0
    theirs = (*outside, chat_record.transcript_rows(_entries.c.source_key), ~_cores(_entries))
    known: Cut | None = Cut()
    if (await db.execute(select(_entries.c.id).where(*theirs).limit(1))).first() is not None:
        try:
            known = await chat_journals.cut_of(chat.legacy_agent_id, native)
        except CutUnknown as exc:
            logger.warning("late rows of session %s are set aside, all of them: %s", native, exc)
            known = None
        if known is not None and not known.knows_what_was_shown():
            known = None  # they came from a copy, and it is gone: nobody can say what it held
    locked = await write.lock_chat(db, chat.id)
    for chat_id in sorted((await db.execute(select(_entries.c.chat_id).where(*outside).distinct())).scalars()):
        await write.lock_chat(db, chat_id)
    if await write.writer_of(db, locked, own_id) != write.CORE:
        return await write.move_entries(db, from_id, chat.id, own_id)  # it has gone back meanwhile
    rows = (await db.execute(select(
        _entries.c.id, _entries.c.chat_id, _entries.c.source_key, _entries.c.ts, _entries.c.payload_hash).where(*theirs))).all()
    stands = dict((await db.execute(select(_entries.c.source_key, _entries.c.payload_hash).where(
        _entries.c.chat_id == chat.id))).all()) if rows else {}
    # One whose key the chat has stays there. Does it say something else, that is kept too.
    other = [r for r in rows if r.source_key in stands and stands[r.source_key] != r.payload_hash]
    behind = [r.id for r in rows if r.source_key not in stands and (known is None or not _is_before(known, r))]
    if not behind and not other:
        return await write.move_entries(db, from_id, chat.id, own_id)
    move = await _begin_move(db, chat.id, "session" if known is not None else LATE)
    for chat_id in {r.chat_id for r in other}:
        await write.set_aside(db, locked, move.id, _entries.c.id.in_([r.id for r in other if r.chat_id == chat_id]),
                              out_of=chat_id, of_session=own_id)
    moved = await write.move_entries(db, from_id, chat.id, own_id)
    before = await _count(db, chat.id)
    if known is None:
        await db.execute(update(_sessions).where(_sessions.c.id == own_id, _sessions.c.last_error.is_(None)).values(
            last_error=LATE_ROWS_ASIDE, last_error_at=utcnow()))
    aside = sum([await write.set_aside(db, locked, move.id, _entries.c.id.in_(behind[i:i + 5000]))
                 for i in range(0, len(behind), 5000)])
    await _add_up(db, move, before=before, set_aside=aside, taken_over=0, other_words=len(other))
    return moved - aside


#: ``ChatMove.direction`` of late rows nobody could judge, and what their
#: session says in ``last_error`` until somebody can.
LATE, LATE_ROWS_ASIDE = "late", "late_rows_aside"


def _is_before(known: Cut, row: Any) -> bool:
    return row.source_key in known.before and not known.is_later(chat_record._aware(row.ts))


async def settle_late_rows(db: AsyncSession, chat: Chat, own_id: uuid.UUID, native: str) -> bool:
    """Once more, now that the journal may be there again: what is older than
    it comes into sight. ``False``: still nobody can say. Does not commit."""
    from app.services import chat_journals

    try:
        known = await chat_journals.cut_of(chat.legacy_agent_id, native)
    except CutUnknown:
        return False
    if not known.knows_what_was_shown():
        return False
    aside = ChatSetAside.__table__
    locked = await write.lock_chat(db, chat.id)
    if await write.writer_of(db, locked, own_id) != write.CORE:
        return False  # it has gone back meanwhile, and that has shown what was to be shown
    if (await db.execute(select(_sessions.c.chat_id).where(_sessions.c.id == own_id))).scalar_one() != chat.id:
        return False  # it is another chat's now
    standing = set((await db.execute(select(_entries.c.source_key).where(_entries.c.chat_id == chat.id))).scalars())
    for move in (await db.execute(select(ChatMove).where(ChatMove.chat_id == chat.id, ChatMove.direction == LATE))).scalars().all():
        rows = (await db.execute(select(aside.c.source_key, aside.c.ts).where(
            aside.c.move_id == move.id, aside.c.session_id == own_id))).all()
        keys = [r.source_key for r in rows if _is_before(known, r) and r.source_key not in standing]
        standing |= set(keys)
        if rows:
            before = await _count(db, chat.id)
            back = await _put_back(db, locked, move.id, keys)
            await _add_up(db, move, before=before, set_aside=0, taken_over=len(keys), came_back=back)
            move.direction = "session"
    await db.execute(update(_sessions).where(_sessions.c.id == own_id, _sessions.c.last_error == LATE_ROWS_ASIDE).values(
        last_error=None, last_error_at=None))
    return True


async def give_back_session(db: AsyncSession, row: ChatSession, target: Chat) -> None:
    """A session of the core that MC has bound to a chat nobody has moved
    (``row`` stands in ``target`` already): its rows are set aside, today's
    import reads its copy from the start, and the shadow its journal. Does
    not commit."""
    from app.models.agent import Agent
    from app.services import chat_journals
    from app.services.chat_record_import import imported_items

    locked = await write.lock_chat(db, target.id)
    move, before = await _begin_move(db, target.id, "session"), await _count(db, target.id)
    aside = await write.set_aside(db, locked, move.id, _entries.c.session_id == row.id, _cores(_entries), ~_mcs_own())
    await _to_todays_writers(db, [row.id])
    left, rows = row.chat_id, []
    agent = await db.get(Agent, target.legacy_agent_id) if target.legacy_agent_id else None
    if agent is not None:
        # At once, so that the chat is not empty until the next import.
        agent = agent_snapshot(agent)
        files = await chat_journals.old_copies(agent)
        if (path := files.get(row.native_session_id)) is not None:
            rows = [chat_record.prepared_row(k, ev)
                    for k, ev in chat_record._dedupe(await asyncio.to_thread(
                        lambda: imported_items(agent, files.adapter, path, root=files.root)[0]))]
    # Counted where they come from: the copy's rows whose key does not stand.
    standing = set((await db.execute(select(_entries.c.source_key).where(_entries.c.chat_id == target.id))).scalars())
    should = sum(r["source_key"] not in standing for r in rows)
    if rows:
        await write.put_entries(db, locked, row.id, rows)
    await _add_up(db, move, before=before, set_aside=aside, taken_over=should)
    await db.refresh(row)
    for chat_id in {left, target.id}:
        await write.refresh_state(db, chat_id)


async def _to_todays_writers(db: AsyncSession, rows: list[uuid.UUID]) -> None:
    await db.execute(update(_sessions).where(_sessions.c.id.in_(rows)).values(
        writer=None, journal_offset=0, journal_n=0, journal_tail=None, journal_state=None, words_from=None,
        words_since=None, last_error=None, last_error_at=None, imported_bytes=0, failed_bytes=0))


# ── And back ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class _Copy:
    """Today's copy of one session, read before anything is locked."""

    row_id: uuid.UUID
    native: str
    #: ``False``: there is none, so the entries that are there stay.
    there: bool = True
    size: int = 0
    rows: list[dict[str, Any]] = field(default_factory=list)
    lacks: compare.Lacks = field(default_factory=compare.Lacks)
    #: Why the copy no longer has the ids it had when the chat moved;
    #: ``None`` = it has them.
    anew: str | None = None


@dataclass
class _Plan:
    """What of one session stands in the chat after the way back."""

    #: Rows of today's copy.
    ready: list[dict[str, Any]] = field(default_factory=list)
    #: What moves there had set aside and today's copy does not have: move -> keys.
    again: dict[uuid.UUID, list[str]] = field(default_factory=dict)
    #: Rows that stand in the chat and go out of sight: the copy has other ids.
    aside: list[str] = field(default_factory=list)
    #: How many of the session's rows stood when this was planned: one more
    #: under the lock (a restore meanwhile) may have the key of a ready row.
    standing: int = 0


def _standing(session_row_id: uuid.UUID, *what: Any) -> Any:
    """The rows of a session that today's writers wrote and that stand."""
    return select(*what).where(
        _entries.c.session_id == session_row_id, chat_record.transcript_rows(_entries.c.source_key), ~_cores(_entries))


async def _planned(db: AsyncSession, chat_id: uuid.UUID, copy: _Copy, cleared: datetime | None, since: datetime | None) -> _Plan:
    """Who is who is told by the keys alone, never by the words: today's copy
    gives the keys, and they are the ones the chat showed before it moved
    (:func:`_read_copy` checks that). ``since``: the last way back; what moves
    before it set aside, that way back has dealt with."""
    if not copy.there:
        return _Plan()  # its entries stay as they are
    # Whatever stands, cleared or not, keeps its key: one more with it is refused.
    standing = set((await db.execute(_standing(copy.row_id, _entries.c.source_key))).scalars())
    stood = len(standing)
    in_copy = {r["source_key"] for r in copy.rows}
    rows = chat_record.kept_by_clear(cleared, copy.rows)
    if copy.anew is not None:
        # Asked for all the same: the copy as it is, and nothing beside it.
        return _Plan(ready=[r for r in rows if r["source_key"] not in standing], aside=sorted(standing - in_copy), standing=stood)
    aside = ChatSetAside.__table__
    moved = select(ChatMove.id).where(ChatMove.chat_id == chat_id, ChatMove.direction != "back")
    if since is not None:
        moved = moved.where(ChatMove.at > since)
    gone = (await db.execute(select(aside.c.move_id, aside.c.source_key, aside.c.ts).where(
        aside.c.session_id == copy.row_id, aside.c.move_id.in_(moved), ~_cores(aside),
        aside.c.payload_hash.is_distinct_from(chat_record.ONLY_THE_KEY)))).all()
    out = _Plan(ready=[r for r in rows if r["source_key"] not in standing], standing=stood)
    for row in gone:
        # Not in the copy, with the copy's ids: only the database had it.
        if row.source_key not in standing and row.source_key not in in_copy and (
                cleared is None or row.ts is None or chat_record._aware(row.ts) > chat_record._aware(cleared)):
            out.again.setdefault(row.move_id, []).append(row.source_key)
            standing.add(row.source_key)
    return out


async def take_back(chat_id: uuid.UUID, *, all_the_same: bool = False) -> dict[str, Any] | None:
    """The chat is today's writers' again, with all that was said meanwhile:
    today's copy has it. Returns the numbers, ``None`` = it was already.
    Possible at any time, also while the agent works, and for a deleted chat.

    :class:`CannotMove`: nothing was done; ``old_copy_incomplete`` names what
    would go out of sight, ``copy_ids_changed`` the sessions whose copy has
    other ids now. ``all_the_same``: then too, always: the chat shows today's
    copy as it is, and everything else is set aside. A session without any
    copy keeps its entries."""
    from app.models.agent import Agent
    from app.services import chat_journals

    async with database.async_session_maker() as db:
        chat = await db.get(Chat, chat_id)
        if chat is None or chat.purged_at is not None:
            raise CannotMove("chat_gone")
        if chat.place_id is not None:
            # Its journal is all there is of it; today's copies are its agent's (ADR-121).
            raise CannotMove("in_a_place")
        # ``writer`` says who writes, so it counts, whatever the chat says.
        rows = (await db.execute(select(_sessions.c.id, _sessions.c.native_session_id).where(
            _sessions.c.chat_id == chat_id, _sessions.c.writer == write.CORE))).all()
        if chat.core_since is None and not rows:
            return None
        agent = await db.get(Agent, chat.legacy_agent_id) if chat.legacy_agent_id else None
        agent = agent_snapshot(agent) if agent is not None else None
        cleared = chat.cleared_at
        since, then = await _since_the_last_way_back(db, chat_id)
    refused: CannotMove | None = None
    if agent is None:
        # Nobody writes this chat any more, and nobody has files of it.
        copies = [_Copy(r.id, r.native_session_id, there=False) for r in rows]
    else:
        _step("reads today's copy, and compares it")
        files = await chat_journals.old_copies(agent)
        copies = [await _read_copy(agent, files, r.id, r.native_session_id, then.get(r.native_session_id)) for r in rows]
        missing = [f"{c.native}: {m}" for c in copies for m in c.lacks.missing]
        anew = [f"{c.native}: {c.anew}" for c in copies if c.anew is not None]
        if not all_the_same and missing:
            refused = CannotMove("old_copy_incomplete", missing)
        elif not all_the_same and anew:
            refused = CannotMove("copy_ids_changed", anew)
        else:
            # Not refused for: they may still come. But a person sees them go.
            _show(f"{c.native}: sets aside, its turn is not over: {what}" for c in copies for what in c.lacks.unfinished)
    if refused is None:
        return await _taken_back(chat_id, copies, cleared, since)
    # What --all-the-same would do, made and undone: the refusal says it.
    try:
        with _quiet():
            refused.then = await _taken_back(chat_id, copies, cleared, since, rehearse=True)
    except Exception:  # noqa: BLE001 — a refusal is said all the same, only without the numbers
        logger.warning("the numbers of --all-the-same could not be counted", exc_info=True)
    raise refused


async def _taken_back(
    chat_id: uuid.UUID, copies: list[_Copy], cleared: datetime | None, since: datetime | None, *, rehearse: bool = False,
) -> dict[str, Any]:
    """:func:`take_back` under the lock. ``rehearse``: only its numbers;
    nothing stays."""

    async with database.async_session_maker() as db:
        # Before the lock, because it takes the longest: what today's copy
        # says is laid ready. It is seen by nobody until the end.
        _step("writes down what today's copy says")
        move, should = await _begin_move(db, chat_id, "back"), 0
        plans = [await _planned(db, chat_id, copy, cleared, since) for copy in copies]
        # One id is one entry in the whole chat. A session the harness copied
        # or branched has the ids of another one: what another session keeps,
        # or another copy brings first, is shown once, as today's chat does.
        moving = [c.row_id for c in copies if c.there]
        taken = set((await db.execute(select(_entries.c.source_key).where(
            _entries.c.chat_id == chat_id,
            ~and_(_entries.c.session_id.in_(moving), _cores(_entries), ~_mcs_own()) if moving else true()))).scalars())
        shared = 0
        for plan in plans:
            kept = [r for r in plan.ready if r["source_key"] not in taken]
            shared, plan.ready = shared + len(plan.ready) - len(kept), kept
            taken |= {r["source_key"] for r in kept}
            plan.again = {of: kept_keys for of, keys in plan.again.items()
                          if (kept_keys := [k for k in keys if k not in taken])}
            taken |= {k for keys in plan.again.values() for k in keys}
        for copy, plan in zip(copies, plans):
            should += len(plan.ready)
            await write.lay_ready(db, chat_id, move.id, copy.row_id, plan.ready)
        _step("moves the chat")
        locked = await write.lock_chat(db, chat_id)
        if locked.purged_at is not None:
            raise CannotMove("chat_gone")
        now = set((await db.execute(select(_sessions.c.id).where(
            _sessions.c.chat_id == chat_id, _sessions.c.writer == write.CORE))).scalars())
        if now != {c.row_id for c in copies} or locked.cleared_at != cleared:
            raise CannotMove("went_on")
        for copy, plan in zip(copies, plans):
            if copy.there and (await db.execute(_standing(copy.row_id, func.count()))).scalar_one() != plan.standing:
                raise CannotMove("went_on")  # somebody has restored some of it meanwhile
        before, aside = await _count(db, chat_id), 0
        for copy in copies:
            if copy.there:
                aside += await write.set_aside(
                    db, locked, move.id, _entries.c.session_id == copy.row_id, _cores(_entries), ~_mcs_own())
        await _to_todays_writers(db, [c.row_id for c in copies])
        await db.execute(update(Chat.__table__).where(Chat.__table__.c.id == chat_id).values(core_since=None))
        await write.refresh_state(db, chat_id)
        await write.put_back(db, locked, move.id, ~_cores(ChatSetAside.__table__))
        # After what was laid ready is shown: those it would show again.
        for copy, plan in zip(copies, plans):
            aside += await _in_parts(db, locked, move.id, copy.row_id, plan.aside)
        again = 0
        for plan in plans:
            for of, keys in plan.again.items():
                again += await _put_back(db, locked, of, keys)
        if again != sum(len(keys) for plan in plans for keys in plan.again.values()):
            raise CannotMove("went_on")  # somebody has restored some of it meanwhile
        for copy in copies:
            await db.execute(update(_sessions).where(_sessions.c.id == copy.row_id).values(imported_bytes=copy.size))
        lacks = [c.lacks for c in copies]
        counts = await _add_up(
            db, move, before=before, set_aside=aside, taken_over=should + again, by_itself=sum(x.by_itself for x in lacks),
            broken_off=sum(x.broken_off for x in lacks), unfinished=sum(len(x.unfinished) for x in lacks),
            missing=sum(len(x.missing) for x in lacks), again=again, anew=sum(c.anew is not None for c in copies), shared=shared,
            without_copy=sum(not c.there for c in copies))
        if rehearse:
            await db.rollback()
            return counts
        await db.commit()
    await _tidy(chat_id, move.id)
    logger.info("chat %s is today's record's again (%d sessions): %s", chat_id, len(copies), counts)
    return counts


async def _since_the_last_way_back(db: AsyncSession, chat_id: uuid.UUID) -> tuple[datetime | None, dict[str, Any]]:
    """When the chat last came back, and what today's copy of each session
    looked like when it moved since (``Cut.fingerprint``)."""
    since, then = None, {}
    for m in (await db.execute(select(ChatMove.direction, ChatMove.at, ChatMove.copies).where(
            ChatMove.chat_id == chat_id).order_by(ChatMove.at))).all():
        if m.direction == "back":
            since, then = m.at, {}
        else:
            then |= m.copies or {}
    return since, then


async def _read_copy(agent: Any, files: Any, row_id: uuid.UUID, native: str, then: dict[str, Any] | None) -> _Copy:
    """``then``: the copy's fingerprint when the session moved; ``None`` =
    there was no copy, so it cannot have other ids."""
    from app.services import chat_journals
    from app.services.chat_record_import import imported_items, is_machine_text, is_own_file

    def lost(why: str, there: bool) -> _Copy:
        return _Copy(row_id, native, there=there, lacks=compare.Lacks(missing=[why]))

    path = files.get(native)
    if path is None:
        return lost("today's copy of this session is not there", False)

    own_file = is_own_file(files.adapter, path)

    def read() -> tuple[int, list[tuple[str, dict[str, Any]]], str | None]:
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"{path.name} is no regular file")
        size = st.st_size  # before: what comes meanwhile the next import takes
        items = imported_items(agent, files.adapter, path, root=files.root)[0]
        anew = None
        if then is not None and (size < then["bytes"] or keys_digest(chat_journals._keys_of(agent, path, then["bytes"])) != then["keys"]):
            anew = ("today's copy is gone, and the agent's own file, with other ids, stands for it" if own_file
                    else "today's copy is shorter than when the chat moved" if size < then["bytes"]
                    else "today's copy was written anew: its entries have other ids than the chat showed")
        return size, [(k, ev) for k, ev in items if not (own_file and is_machine_text(ev))], anew

    try:
        size, items, anew = await asyncio.to_thread(read)
    except OSError as exc:
        return lost(f"today's copy cannot be read ({type(exc).__name__})", False)
    try:
        cut = await chat_journals.cut_of(agent.id, native)
    except CutUnknown:
        cut = Cut()
    async with database.async_session_maker() as db:
        rows = (await db.execute(select(ChatEvent).where(
            ChatEvent.session_id == row_id, _cores(_entries), ~_mcs_own()))).scalars().all()
        entries = {r.source_key: Entry(chat_record._aware(r.ts), r.payload, r.turn_id, r.native_ref) for r in rows}

    def compared() -> _Copy:
        # What was there before the journal the core never said.
        lacks = compare.missing_today(entries, [
            ev for key, ev in items if key not in cut.before or cut.is_later(chat_record.parse_ts(ev.get("ts")))])
        return _Copy(row_id, native, True, size, [chat_record.prepared_row(k, ev) for k, ev in chat_record._dedupe(items)], lacks, anew)

    return await asyncio.to_thread(compared)


# ── What was set aside ───────────────────────────────────────────────────


async def moves(chat_id: uuid.UUID | None = None) -> list[dict[str, Any]]:
    """Every move that is kept, the newest first, and what of it is still set
    aside."""
    aside = ChatSetAside.__table__
    async with database.async_session_maker() as db:
        left = dict((await db.execute(select(aside.c.move_id, func.count()).group_by(aside.c.move_id))).all())
        query = select(ChatMove).order_by(ChatMove.at.desc())
        found = (await db.execute(query if chat_id is None else query.where(ChatMove.chat_id == chat_id))).scalars().all()
        return [{"move": str(m.id), "chat": str(m.chat_id), "direction": m.direction, "at": m.at.isoformat(timespec="seconds"),
                 **m.counts, "still_set_aside": left.get(m.id, 0)} for m in found]


async def restore(move_id: uuid.UUID, *, everything: bool = False) -> int:
    """Shows again what a move set aside, as far as the chat does not have it:
    the same thing said by the other writer has another key, so it is looked
    for by its words. ``everything``: also what is there. Returns how many."""
    async with database.async_session_maker() as db:
        move = await db.get(ChatMove, move_id)
        if move is None:
            raise CannotMove("move_unknown")
        chat_id = move.chat_id
        locked = await write.lock_chat(db, chat_id)
        if locked.purged_at is not None:
            raise CannotMove("chat_gone")
        rows = (await db.execute(select(ChatSetAside).where(
            ChatSetAside.move_id == move_id, ChatSetAside.payload_hash.is_distinct_from(chat_record.ONLY_THE_KEY)).order_by(ChatSetAside.seq))).scalars().all()
        there = (await db.execute(select(ChatEvent).where(ChatEvent.chat_id == chat_id))).scalars().all()
        sessions = set((await db.execute(select(_sessions.c.id).where(_sessions.c.chat_id == chat_id))).scalars())
        keys, said = {r.source_key for r in there}, Counter(map(_said, there))
        back = []
        for row in rows:
            if row.source_key in keys or row.session_id not in sessions:
                continue
            what = _said(row)
            if not everything and what is not None and said[what] > 0:
                said[what] -= 1
                continue
            if everything or what is not None:
                back.append(row.source_key)
        done = await _put_back(db, locked, move_id, back)
        await db.commit()
        return done


def _said(row: Any) -> tuple[str, str] | None:
    """What an entry says, whoever wrote it down; ``None`` = nothing that a
    person would miss (the end of a turn, figures)."""
    payload = row.payload or {}
    if row.kind == "tool":
        return "tool", str(payload.get("call") or payload.get("toolUseId"))
    if row.kind in ("request", "elicitation"):
        return "question", " ".join(str(payload.get("message") or payload.get("title") or "").split())
    if row.kind in ("message", "thinking", "error", "notice"):
        if row.kind == "message":
            # A card of the chat's program is a message of it in today's record.
            card = (payload.get("source") or {}).get("kind") in ("error", "notice") if isinstance(payload.get("source"), dict) else False
            who = "card" if card else payload.get("role")
        elif row.kind == "thinking":
            who = "thinking"
        else:
            who = "user" if payload.get("record") == "none" else "card"
        return str(who), " ".join(str(payload.get("text") or "").split())
    return None


# ── By hand ──────────────────────────────────────────────────────────────


async def _moved() -> list[uuid.UUID]:
    chats = Chat.__table__
    core = select(_sessions.c.chat_id).where(_sessions.c.writer == write.CORE)
    async with database.async_session_maker() as db:
        return list((await db.execute(select(chats.c.id).where(
            chats.c.core_since.is_not(None) | chats.c.id.in_(core), chats.c.purged_at.is_(None),
        ).order_by(chats.c.created_at))).scalars())


def _told(counts: dict[str, Any] | None) -> list[str]:
    if counts is None:
        return ["it was there already"]
    out = [f"before {counts['before']} · taken over {counts['taken_over']} · set aside {counts['set_aside']} · after {counts['after']}"]
    for name, text in _TOLD.items():
        if n := counts.get(name):
            out.append(f"{n} {text}")
    return out


_TOLD = {
    "only_here": "entries stand neither in today's copy nor in the chat core: they stay in the chat",
    "differ": "sessions differ between the two records: today's entries are set aside",
    "lists": "earlier task lists and answers to questions, which only the database has, are set aside: 'back' shows them again, "
             "for 30 days",
    "again": "entries that today's copy does not have are shown again",
    "anew": "sessions show today's copy as it is: it has other ids than the chat showed, so all else of them is set aside; "
            "'restore' shows it again",
    "left_alone": "older sessions stay as they are, because nobody can say what the chat core has of them",
    "by_itself": "entries are not shown any more: the agent went on by itself, and today's chat never shows that",
    "broken_off": "answers that a restart cut off are not shown any more: today's chat never had their first half",
    "unfinished": "entries of a turn that is not over are set aside: today's copy does not have them yet",
    "missing": "entries are not in today's copy: they are only set aside now",
    "shared": "entries have the id of one in another session (a copied session): the chat shows each once",
    "without_copy": "sessions have no copy of today's: their entries stay as they are",
}


async def _patiently(what: Awaitable[Any]) -> Any:
    """Says every few seconds that it is still at it."""
    work, began = asyncio.ensure_future(what), time.monotonic()
    while not (await asyncio.wait({work}, timeout=SIGN_S))[0]:
        print(f"  … still at it, {time.monotonic() - began:.0f} s", flush=True)
    return work.result()


SIGN_S = 5.0


async def _main(what: str, which: str, all_the_same: bool = False) -> int:
    """For the time when no page of MC can do it (docs/setup/chat-core.md).
    Needs only the database and the agents' files: neither the worker nor the
    core has to run. One chat that cannot move never stops the others."""
    if what == "aside":
        for move in await moves(None if which == "all" else uuid.UUID(which)):
            print(" · ".join(f"{k} {v}" for k, v in move.items()))
        return 0
    global SAY
    SAY = functools.partial(print, flush=True)
    targets = await _moved() if which == "all" else [uuid.UUID(which)]
    failed = 0
    for target in targets:
        try:
            if what == "restore":
                told = [f"{await restore(target, everything=all_the_same)} entries are shown again"]
            else:
                print(f"{target}: a long chat takes a moment; it can be used meanwhile", flush=True)
                told = _told(await _patiently((hand_over if what == "there" else take_back)(target, all_the_same=all_the_same)))
            print(f"{target}: done")
        except Exception as no:  # noqa: BLE001 — said, and the next one is tried
            failed += 1
            refused = isinstance(no, CannotMove)
            print(f"{target}: NOT DONE, nothing was changed: {no.reason if refused else type(no).__name__}")
            told = [str(no)[:300]]
            if refused:
                ways = [no.reason, *(["compare_not_clean"] if no.and_differ else [])]
                told = [*no.why, *(f"What helps: {WAY_OUT[way]}" for way in ways if way in WAY_OUT),
                        *([foretell(no.then)] if no.then is not None else [])]
        for line in told:
            print(f"  {line}")
    print(f"{len(targets) - failed} of {len(targets)} done.")
    return 1 if failed else 0


if __name__ == "__main__":  # pragma: no cover — the command line
    parser = argparse.ArgumentParser(description="Move a chat into the chat core's record, or back. No move deletes anything.")
    parser.add_argument("what", choices=("there", "back", "aside", "restore"))
    parser.add_argument("which", help="there, back, aside: the chat's id; back and aside: also 'all'. restore: the move's id (see aside)")
    parser.add_argument("--all-the-same", action="store_true", help="there: also with differences, and without older sessions that cannot be compared. "
                        "back: also when today's copy misses something. restore: also what is there")
    given = parser.parse_args()
    if given.which == "all" and given.what not in ("back", "aside"):
        parser.error("one by one")
    raise SystemExit(asyncio.run(_main(given.what, given.which, given.all_the_same)))
