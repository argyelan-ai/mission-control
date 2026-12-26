"""Sending to a chat: MC takes the message first (ADR-117 §5, §8).

The order is the promise. **1** the row is committed, **2** the message goes
to the agent, **3** what the agent's chat daemon says is noted. So whatever
dies in between, MC knows the words, and one question to the daemon
(:func:`look_up`) says what became of them. Nothing is ever sent again on its
own; "try again" goes by the id, with the words MC has, and the daemon
delivers one id once.

The contract, with what a crash leaves step by step:
``docs/specs/chat-commands.md``.
"""
from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from collections.abc import Awaitable, Callable, Coroutine, Iterable
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, column, delete, exists, func, or_, table, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatSentAnswer, ChatSentMessage, ChatSetAside
from app.models.reference_file import ReferenceFile
from app.services import agent_chat_input as chat_input
from app.services import chat_attachment_shelf as shelves
from app.services import chat_attachments
from app.services.acp_chat_transport import ORIGIN_OPERATOR, AcpChatUnreachableError, headless_chat_kind, transport_for
from app.services.chat_core import home, shadow, values, words
from app.services.chat_core.journal import parse_ts
from app.services.chat_core.signal import mark_changed
from app.services.chat_core.state import MAX_ATTACHMENTS
from app.services.chat_place import (
    Place, Refused, confirms_ids, outcome_said, program_for, reaching, ready, waited_too_long,
)
from app.services.chat_record_import import agent_snapshot
from app.services.reference_cleanup import CHAT_DRAFT, CHAT_SENT
from app.services.reference_ingest import serialize_reference
from app.utils import utcnow

logger = logging.getLogger(__name__)

MAX_TEXT = 20_000
#: C0 control characters except tab and newline, as on the way by agent.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f]")
#: As long as a request to the daemon can still be on its way. Before that
#: "the daemon does not know it" does not mean that it will not get it.
ON_ITS_WAY = timedelta(seconds=60)
#: How far the clocks of MC and of an agent's program may be apart.
_CLOCKS = timedelta(seconds=10)

# ``chat_sent_messages.state``: ``None`` = stored, nobody has said anything
# yet; ``TAKEN`` = the agent took it and knows no ids; else the word of the
# contract. A client is told ``accepted`` for the first two.
ACCEPTED, TAKEN, WITHDRAWN = "accepted", "taken", "withdrawn"
#: Nobody will ever know whether the agent had it, and the operator has seen
#: that (:func:`dismiss`). MC's word, never the daemon's.
DISMISSED = "dismissed"
#: It was to be taken back, and the program not knowing it proves nothing. MC
#: remembers that: the program has been told to refuse the id and calls it
#: ``withdrawn`` from then on. A client is told ``accepted``.
UNPROVEN = "unproven"
_WORDS = frozenset({"queued", "starting", "handed_over", "ended", "lost", WITHDRAWN})
#: Ends after which the message is done: asked for once more, it is a
#: duplicate. Every other end is a turn that broke off.
_DONE = frozenset({"answered", "cancelled", "empty_turn", "stop_incomplete"})

#: What a database that is away raises.
DATABASE_GONE = (SQLAlchemyError, OSError, TimeoutError)

_rows = ChatSentMessage.__table__
_answers = ChatSentAnswer.__table__


@dataclass(frozen=True)
class Sent:
    delivery: dict[str, Any]
    duplicate: bool = False
    #: ``/new`` and ``/clear``: the chat that was opened instead.
    new_chat: dict[str, Any] | None = None
    command: str | None = None
    #: A chat's own place that was not ready (ADR-121): ``{"status",
    #: "reason"?, "working"?}``. The message stays with MC and goes out by
    #: itself (:func:`hand_over_waiting`), or, after ``failed``, it is ``lost``
    #: and can be sent again.
    place: dict[str, Any] | None = None


def delivery_of(row: ChatSentMessage) -> dict[str, Any]:
    state = row.state if row.state in _WORDS or row.state == DISMISSED else ACCEPTED
    return {"state": state, "attempt": row.attempt, **({"reason": row.reason} if row.reason else {})}


def given_back(row: ChatSentMessage) -> dict[str, Any]:
    return {"messageId": row.message_id, "text": row.text, "attachments": row.attachments, "origin": row.origin}


async def _in_journal(db: AsyncSession, chat_id: uuid.UUID, message_id: str) -> dict[str, Any] | None:
    """The message as it stands in the journal's queue."""
    state = (await db.exec(select(Chat.state).where(Chat.id == chat_id))).first()
    return next((q for q in (state or {}).get("queue") or [] if q["messageId"] == message_id), None)


async def _whole_or_cut(db: AsyncSession, row: ChatSentMessage) -> dict[str, Any]:
    """:func:`given_back`. ``chars``: MC never had more than the beginning,
    from the journal, and so long was the whole text."""
    seen = await _in_journal(db, row.chat_id, row.message_id)
    cut = seen is not None and "chars" in seen and seen["text"] == row.text
    return {**given_back(row), **({"chars": seen["chars"]} if cut else {})}


_events = ChatEvent.__table__
#: By their full names, so that they mean the same in any session: the
#: record's table, and the shadow's (``chat_core/shadow.py``).
_both_events = [
    table(_events.name, *[column(c.name, c.type) for c in _events.c], schema=schema) for schema in ("public", shadow.SCHEMA)
]


#: What a move of the chat took out of sight has begun all the same.
_set_aside = ChatSetAside.__table__


def has_entry(session: AsyncSession, *, after: datetime | None = None):
    """Whether the message's turn has begun: its entry is in the chat. For a
    query over ``ChatSentMessage``, in any session. The core writes a chat
    into the shadow until it is handed over (``chat_core/home.py``), so both
    are asked: begun is begun. ``after``: only an entry that a clear at that
    moment leaves."""
    postgres = session.bind is None or session.bind.dialect.name == "postgresql"

    def in_(t: Any) -> Any:
        left = () if after is None else (
            (t.c.ts > after) | (t.c.ts.is_(None) & (t.c.created_at > after)),)
        return exists().where(t.c.chat_id == _rows.c.chat_id, t.c.source_key == "msg:" + _rows.c.message_id, *left)

    return or_(*map(in_, [*(_both_events if postgres else [_events]), _set_aside]))


def _turn_of(session: AsyncSession, *, earlier: bool):
    """Whether the journal has a turn of this message: of an earlier attempt
    than the row's (``earlier``), else of this attempt or a later one."""
    postgres = session.bind is None or session.bind.dialect.name == "postgresql"

    def in_(t: Any) -> Any:
        attempt = t.c.payload["attempt"].as_integer()
        return exists().where(
            t.c.chat_id == _rows.c.chat_id, t.c.kind == "turn", t.c.payload["message"].as_string() == _rows.c.message_id,
            attempt < _rows.c.attempt if earlier else attempt >= _rows.c.attempt)

    return or_(*map(in_, _both_events if postgres else [_events]))


def _waits_beside_an_older_entry(session: AsyncSession):
    """The entry ``msg:<id>`` is the same for every attempt, so after a Try
    again it says only that an earlier one began. A turn says which attempt it
    is: the second attempt waits until one of its own has begun. That means
    something only where turns are written at all, which is the case when an
    earlier attempt has one; else (an agent without a journal) the entry
    decides, as it always did."""
    return (ChatSentMessage.attempt > 1) & _turn_of(session, earlier=True) & ~_turn_of(session, earlier=False)


def _no_entry_yet(session: AsyncSession):
    """The words of the daemon are the last thing MC heard, not what is true
    now: it answers ``queued`` to every message, and nobody notes that its
    turn began. The entry says that. Only a new attempt waits beside one."""
    return ~has_entry(session) | (ChatSentMessage.attempt > 1) & ChatSentMessage.state.is_(None) | _waits_beside_an_older_entry(session)


# ── The row ──────────────────────────────────────────────────────────────


async def find(
    session: AsyncSession, chat_id: uuid.UUID, message_id: str, *, lock: bool = False,
) -> ChatSentMessage | None:
    query = select(ChatSentMessage).where(
        ChatSentMessage.chat_id == chat_id, ChatSentMessage.message_id == message_id)
    return (await session.exec(
        (query.with_for_update() if lock else query).execution_options(populate_existing=True))).first()


async def _store(session: AsyncSession, chat_id: uuid.UUID, message_id: str, **values: Any) -> bool:
    """``False``: the id is there already. Does not commit."""
    dialect = session.bind.dialect.name if session.bind is not None else "postgresql"
    now = utcnow()
    done = await session.execute(
        (pg_insert if dialect == "postgresql" else sqlite_insert)(_rows)
        .values(id=uuid.uuid4(), chat_id=chat_id, message_id=message_id, attempt=1,
                accepted_at=now, asked_at=now, **values)
        .on_conflict_do_nothing(index_elements=["chat_id", "message_id"])
        .returning(_rows.c.id)
    )
    mark_changed(session, chat_id)
    return done.first() is not None


def _said(delivery: Any) -> dict[str, Any]:
    """The daemon's word about a message, as columns."""
    state = delivery.get("state") if isinstance(delivery, dict) else None
    if state not in _WORDS:
        return {"state": TAKEN, "reason": None}
    reason, attempt = str(delivery.get("reason") or "")[:40] or None, delivery.get("attempt")
    if state == "ended" and reason == WITHDRAWN:
        state, reason = WITHDRAWN, None
    return {"state": state, "reason": reason, **({"attempt": attempt} if isinstance(attempt, int) and attempt > 0 else {})}


async def _write(chat_id: uuid.UUID, message_id: str, values: dict[str, Any], *, as_seen: ChatSentMessage | None = None) -> bool:
    """``False``: it is withdrawn already, and that is for good, or it is not
    ``as_seen`` any more. ``dismissed`` gives way only to ``withdrawn``: the
    program is back, and certain."""
    final = (WITHDRAWN,) if values.get("state") == WITHDRAWN else (WITHDRAWN, DISMISSED)
    still: tuple[Any, ...] = () if as_seen is None else (_rows.c.state == as_seen.state, _rows.c.attempt == as_seen.attempt)
    if values.get("state") in ("queued", "starting"):
        # Said before a Stop ended it, heard after.
        still += (or_(_rows.c.state.is_distinct_from("lost"), _rows.c.reason.is_distinct_from("cancelled"),
                      _rows.c.attempt < values.get("attempt", 0)),)
    async with database.async_session_maker() as db:
        done = await db.execute(
            update(_rows).where(_rows.c.chat_id == chat_id, _rows.c.message_id == message_id,
                                func.coalesce(_rows.c.state, "").not_in(final), *still)
            .values(**values).returning(_rows.c.id))
        changed = done.first() is not None
        mark_changed(db, chat_id)
        ran = changed and values.get("state") == WITHDRAWN and (await db.exec(select(ChatSentMessage.id).where(
            ChatSentMessage.chat_id == chat_id, ChatSentMessage.message_id == message_id, has_entry(db)))).first()
        await db.commit()
    if ran:
        try:
            await words.settle(chat_id, message_id)  # the chat shows that it ran
        except Exception:  # noqa: BLE001
            logger.warning("message %s was taken back, its entry does not say so", message_id, exc_info=True)
    return changed


async def _note(chat_id: uuid.UUID, message_id: str, delivery: Any) -> None:
    """Best effort: the message is on its way whether or not this can be
    written, and :func:`look_up` asks again."""
    try:
        await _write(chat_id, message_id, _said(delivery))
    except Exception:  # noqa: BLE001
        logger.warning("message %s of chat %s: its state is not noted", message_id, chat_id, exc_info=True)


def not_open(exc: Exception) -> bool:
    """The chat daemon is starting or closing: what it was asked may be done
    by the one before or after it, so its "no" is none."""
    return isinstance(exc, chat_input.AgentStartingError) or (
        isinstance(exc, chat_input.AcpChatRefusedError) and exc.code in ("not_started", "chat_opening"))


async def _forget(chat_id: uuid.UUID, message_id: str, *, state: str | None = None) -> None:
    """The agent refused the first attempt for certain, so it was never
    accepted. Only the request that made the row may take it away: when the
    same id was sent once more meanwhile, that one was told "MC has it", and
    the message is ``lost`` instead."""
    mine = (_rows.c.chat_id == chat_id, _rows.c.message_id == message_id, _rows.c.state.is_not_distinct_from(state))
    try:
        async with database.async_session_maker() as db:
            gone = await db.execute(
                delete(_rows).where(*mine, _rows.c.asked_at == _rows.c.accepted_at).returning(_rows.c.attachments))
            files = gone.scalars().first()
            if files is not None:
                await chat_attachments.back_to_draft(db, {uuid.UUID(f["id"]) for f in files})
            else:
                await db.execute(update(_rows).where(*mine).values(state="lost", reason="refused"))
            mark_changed(db, chat_id)
            await db.commit()
    except Exception:  # noqa: BLE001 — it stays "stored"; asked for, the daemon does not know it: lost
        logger.warning("refused message %s of chat %s is still stored", message_id, chat_id, exc_info=True)


async def _put_back(chat_id: uuid.UUID, message_id: str, before: dict[str, Any]) -> None:
    """A new attempt was refused for certain: nothing has changed."""
    try:
        async with database.async_session_maker() as db:
            await db.execute(update(_rows).where(
                _rows.c.chat_id == chat_id, _rows.c.message_id == message_id, _rows.c.state.is_(None)).values(**before))
            mark_changed(db, chat_id)
            await db.commit()
    except Exception:  # noqa: BLE001 — "accepted"; asked for, the daemon says what is true
        logger.warning("message %s of chat %s: not put back", message_id, chat_id, exc_info=True)


# ── Send ─────────────────────────────────────────────────────────────────


def _owner(program: Any) -> Any:
    """Whose files a program may name: its place's, or its agent's; ``None``
    when it has no owner at all."""
    if (place := getattr(program, "place_id", None)) is not None:
        return ReferenceFile.place_id == place
    if getattr(program, "id", None) is not None:
        return ReferenceFile.agent_id == program.id
    return None


async def _files(session: AsyncSession, agent: Any, ids: list[uuid.UUID]) -> list[ReferenceFile]:
    """The named files, in their order, of this place only. From now on they
    belong to a message (``reference_cleanup.delete_unsent_chat_files``).
    A chat with a place of its own: the place's files (ADR-121), never its
    agent's. Never by a NULL owner: ``== NULL`` would be every file of nobody."""
    owner = _owner(agent)
    if ids and owner is None:
        raise Refused("attachment_unknown")
    rows = {
        r.id: r for r in (await session.exec(select(ReferenceFile).where(
            ReferenceFile.id.in_(ids), owner,
        ).order_by(ReferenceFile.id).with_for_update())).all()  # one order for all who lock files
    } if ids else {}
    if set(ids) - rows.keys():
        raise Refused("attachment_unknown")
    for row in rows.values():
        if row.uploaded_by == CHAT_DRAFT:
            row.uploaded_by = CHAT_SENT
            session.add(row)
    return [rows[i] for i in ids]


def _wire_text(text: str, files: list[ReferenceFile], shelf: shelves.Shelf | None = None) -> str:
    """What the agent gets: the words exactly as MC has them, so that the same
    message is the same bytes every time, and one line per file: where it
    lies in the agent's working folder, its name, type and size (ADR-119)."""
    lines = [shelves.line(shelf, f) for f in files] if shelf is not None else []
    return "\n".join([*([text] if text.strip() else []), *lines])


@dataclass(frozen=True)
class _Shelved:
    shelf: shelves.Shelf | None = None
    made: tuple[uuid.UUID, ...] = ()

    def take_back(self) -> None:
        if self.shelf is not None and self.made:
            shelves.take_back(self.shelf, self.made)


async def _shelve(agent: Any, files: list[ReferenceFile]) -> _Shelved:
    """The files where the agent reads them, before anything leaves. A file
    that cannot be put there is refused, so the person sees it."""
    if not files:
        return _Shelved()
    shelf = shelves.shelf_of(agent)
    if shelf is None:
        raise Refused("attachments_unsupported")
    try:
        made = await shelves.put(shelf, files)
    except shelves.Missing as exc:
        raise Refused("attachment_unknown") from exc
    except shelves.NotDelivered as exc:
        raise Refused("attachment_not_delivered") from exc
    return _Shelved(shelf, tuple(made))


async def _commit_shelved(db: AsyncSession, shelved: _Shelved) -> None:
    """A message MC does not keep leaves no copy behind."""
    try:
        await db.commit()
    except BaseException:
        shelved.take_back()
        raise


async def send(place: Place, user: Any, message_id: str, text: str, attachments: list[uuid.UUID]) -> Sent:
    """Takes a message and hands it to the chat's agent. :class:`Refused` and
    the refusals of ``send_text``: nothing was done."""
    if not text.strip() and not attachments:
        raise Refused("empty")
    if len(text) > MAX_TEXT:
        raise Refused("too_long")
    if _CONTROL.search(text):
        raise Refused("bad_text")
    if len(attachments) > MAX_ATTACHMENTS:
        raise Refused("bad_request")
    if place.place_id is not None:
        return await _send_to_place(place, user, message_id, text, attachments)
    chat_id, agent = place.chat.id, place.agent
    confirmed = await confirms_ids(agent)
    async with database.async_session_maker() as db:
        files = await _files(db, agent, attachments)
        shown = [{"id": str(f.id), "name": f.original_name, "size": f.size, "mime": f.mime} for f in files]
        created = await _store(db, chat_id, message_id, text=text, attachments=shown, origin=ORIGIN_OPERATOR,
                               user_id=getattr(user, "id", None), ids_confirmed=confirmed)
        row = await find(db, chat_id, message_id, lock=True)
        if row is None:  # another request with this id has just been refused
            raise Refused("not_stored")
        if created and home.paused(place.chat):
            raise Refused("chat_paused")  # and the row goes with the transaction
        if not created:
            if row.state != WITHDRAWN and (row.text != text or row.attachments != shown):
                raise Refused("message_id_conflict")
            known = await _known(db, row)
            # Somebody was told that MC has it (:func:`_forget`). Nothing is
            # given to the agent now, so the time stays: it is the proof.
            row.asked_at += timedelta(microseconds=1)
            db.add(row)
            await db.commit()
            return known
        shelved = await _shelve(agent, files)  # refused: the row goes with the transaction
        opened = await _new_chat(db, user, agent, row, text) if not files else None
        # Nothing leaves before this is on disk.
        await _commit_shelved(db, shelved)
        if opened is not None:
            return opened
    return await _hand_over(place, message_id, _wire_text(text, files, shelved.shelf), before=None)


async def again(place: Place, message_id: str) -> Sent:
    """The same message once more, in MC's words. The only way to a new
    attempt, and only when it is **known** that the last one never reached
    the agent or that its turn broke off."""
    async with database.async_session_maker() as db:
        row = await find(db, place.chat.id, message_id)
        if row is None:
            raise Refused("message_unknown")
        known = await _known(db, row)
    if row.new_chat_id is not None or not _broke_off(row.state, row.reason):
        # What MC has noted can be old: the program is asked first.
        said = await look_up(place, message_id)
        if not _broke_off(said["state"], said.get("reason")):
            return replace(known, delivery=said)
    if home.paused(place.chat):
        raise Refused("chat_paused")
    if place.place_id is not None:
        return await _again_in_place(place, message_id)
    confirmed = await confirms_ids(place.agent)
    async with database.async_session_maker() as db:
        row = await find(db, place.chat.id, message_id, lock=True)
        if row is None:  # the chat was cleared or purged meanwhile
            raise Refused("message_unknown")
        if row.state == WITHDRAWN:
            raise Refused("message_withdrawn")
        if not _broke_off(row.state, row.reason):  # another device was faster
            return Sent(delivery_of(row), True)
        files = await _files(db, place.agent, [uuid.UUID(a["id"]) for a in row.attachments])
        shelved = await _shelve(place.agent, files)
        before = {"state": row.state, "reason": row.reason, "attempt": row.attempt}
        text = _wire_text(row.text, files, shelved.shelf)
        row.state, row.reason, row.attempt, row.asked_at = None, None, row.attempt + 1, utcnow()
        row.ids_confirmed = confirmed
        db.add(row)
        await _commit_shelved(db, shelved)
    return await _hand_over(place, message_id, text, before=before)


def _broke_off(state: str | None, reason: str | None) -> bool:
    return state == "lost" or state == "ended" and reason not in _DONE


#: Why MC gives up a message of a chat's own place without its daemon's word
#: (:func:`_lose`): the place is off, does not start or does not answer, or a
#: file of it cannot go any more. Every other ``lost`` is the daemon's word,
#: or a certain "no".
_GIVEN_UP = frozenset({"place_off", "place_failed", "place_silent", "attachment_unknown",
                       "attachment_not_delivered", "attachments_unsupported", "images_unsupported"})


def _surely_never_ran(row: ChatSentMessage) -> bool:
    """``lost``, and certainly never begun. One that MC began to hand over to
    a chat's own place (``handed_at``) and then gave up by itself may have
    run while MC's note of the answer was lost: it can be sent again (its
    daemon keeps ids, a repeat is a duplicate), but never taken back for
    certain."""
    return row.state == "lost" and (row.handed_at is None or row.reason not in _GIVEN_UP)


async def _known(db: AsyncSession, row: ChatSentMessage) -> Sent:
    """The answer to an id MC has: a duplicate, whatever became of it. A
    request that is repeated because its answer was lost never starts a new
    attempt; ``again`` does."""
    if row.state == WITHDRAWN:
        raise Refused("message_withdrawn")
    if row.new_chat_id is not None:
        from app.services import chat_record

        chat = await db.get(Chat, row.new_chat_id)
        return Sent(delivery_of(row), True, await chat_record.chat_view(db, chat), row.text.strip())
    return Sent(delivery_of(row), True)


async def _new_chat(db: AsyncSession, user: Any, agent: Any, row: ChatSentMessage, text: str) -> Sent | None:
    """``/new`` and ``/clear`` open a further chat (ADR-106); this
    conversation stays as it is. In one transaction with the row: the same id
    again never opens a second one."""
    from app.services import acp_chat_chats

    made = await acp_chat_chats.new_chat_for_reset(db, user, agent, text, always=True, commit=False)
    if made is None:
        if headless_chat_kind(agent) is not None and await chat_input.resets_the_session(agent, text):
            raise Refused("unsupported")  # never end this conversation instead
        return None
    row.new_chat_id, row.state, row.reason = uuid.UUID(made[0]["id"]), "ended", "answered"
    db.add(row)
    return Sent(delivery_of(row), False, made[0], made[1])


async def _run_context(agent: Any) -> str | None:
    """What the agent's own task run is doing, as on the way by agent. A
    chat's own place runs no task of its agent (ADR-121)."""
    if headless_chat_kind(agent) != "acp-docker" or getattr(agent, "place_id", None) is not None:
        return None
    from app.services import chat_run_context

    try:
        async with database.async_session_maker() as db:
            return await chat_run_context.run_context(db, agent)
    except Exception:  # noqa: BLE001 — the message must still go out
        logger.warning("chat run context failed for %s", agent.slug, exc_info=True)
        return None


async def who_is_busy(place: Place, answer: dict[str, Any]) -> dict[str, Any]:
    """Beside ``chats_busy``: how many chats of this place can work at once,
    and which ones do. The program names ids; only chats of its own agent
    count, and the titles are MC's."""
    from app.services.chat_core.title import name_of

    ids = []
    for one in answer.get("chats") if isinstance(answer.get("chats"), list) else []:
        with contextlib.suppress(ValueError):
            ids.append(uuid.UUID(str(one)))
    async with database.async_session_maker() as db:
        rows = (await db.exec(select(Chat).where(
            Chat.id.in_(ids), Chat.legacy_agent_id == place.agent.id, Chat.deleted_at.is_(None)))).all()
        named = [{"chatId": str(c.id), "title": await name_of(db, c)} for c in sorted(rows, key=lambda c: ids.index(c.id))]
    limit = answer.get("limit")
    return {"limit": limit if isinstance(limit, int) and not isinstance(limit, bool) else None,
            "chats": named}


async def _hand_over(place: Place, message_id: str, text: str, *, before: dict[str, Any] | None,
                     again: bool | None = None) -> Sent:
    """``before``: what the row said before this attempt, ``None`` = it is
    the first one. ``again``: whether it is a new attempt, when that is not
    what ``before`` says (a place hands over what waited, :func:`_deliver`)."""
    from app.services.claude_chat_runner import ClaudeChatRunnerError

    chat_id, agent, headless = place.chat.id, place.agent, headless_chat_kind(place.agent) is not None
    try:
        said = await chat_input.send_text(
            agent, text, origin=ORIGIN_OPERATOR, context=await _run_context(agent),
            **place.chat_kw, **({"message_id": message_id} if headless else {}), stored=True,
            **({"again": True} if headless and (before is not None if again is None else again) else {}),
        )
        if said is None and headless:
            raise Refused("queue_full")  # the one refusal it does not raise
    except (Refused, chat_input.InputNotSupportedError, chat_input.AgentStartingError, chat_input.AgentBusyError,
            chat_input.AcpChatRefusedError, chat_input.InstallCommandBlockedError) as exc:
        if headless and not_open(exc):
            raise Refused("agent_unreachable") from exc  # nobody knows: the message stays stored
        code = exc.code if isinstance(exc, chat_input.AcpChatRefusedError) else None
        if code == "message_withdrawn":
            # Taken back meanwhile: whoever did that gets the words from the row.
            await _note(chat_id, message_id, {"state": WITHDRAWN})
        elif before is None:
            await _forget(chat_id, message_id)
        else:
            await _put_back(chat_id, message_id, before)
        if code in ("message_id_conflict", "message_withdrawn"):
            raise Refused(code) from exc
        raise
    except ClaudeChatRunnerError as exc:
        if exc.code == "chats_busy":  # before anything was typed
            await (_forget(chat_id, message_id) if before is None else _put_back(chat_id, message_id, before))
        raise
    delivery = said.delivery if isinstance(said, chat_input.MessageDelivery) else None
    await _note(chat_id, message_id, delivery)
    told = _said(delivery)
    return Sent(
        {"state": told["state"] if told["state"] in _WORDS else ACCEPTED, "attempt": told.get("attempt", 1),
         **({"reason": told["reason"]} if told["reason"] else {})},
        isinstance(said, chat_input.MessageDelivery) and said.duplicate)


# ── A chat's own place (ADR-121, P6) ─────────────────────────────────────
#
# MC takes the message first, as for every chat. Then the place is reached
# (``chat_place.reaching``): started or woken when it must be, its lock held
# for the hand over and never for the answer. Only then does MC ask its
# daemon whether it keeps ids, and put the files on its shelf, which is
# there only once the place has been made. Under the lock everything MC has
# and the place has not goes out, oldest first: whoever holds the lock sends
# what waited before it, so a message never overtakes an earlier one. A
# place that is not ready leaves the messages with MC, and the worker hands
# them over (:func:`hand_over_waiting`) by the same function. The daemon
# delivers one id once, so a backend that dies between hand over and note
# leaves a message that is sent once more and answered as a duplicate.


async def _is_image(file: ReferenceFile) -> bool:
    """A picture, by its stored type or by its bytes, as the upload decides
    (``chat_commands._a_picture``): a picture filed under another type is a
    picture all the same."""
    from app.services.chat_media import sniff_mime

    if (file.mime or "").lower().startswith("image/"):
        return True
    return sniff_mime(await asyncio.to_thread(shelves.first_bytes, file)) is not None


async def _send_to_place(place: Place, user: Any, message_id: str, text: str, attachments: list[uuid.UUID]) -> Sent:
    chat_id, program = place.chat.id, place.agent
    if not settings.places_per_chat:
        async with database.async_session_maker() as db:
            row = await find(db, chat_id, message_id)
            if row is None:
                raise Refused("place_off")  # nothing is stored: it could never go out
            # A repeat after a lost answer hears what it heard the first time.
            if row.state != WITHDRAWN and (row.text != text or [a["id"] for a in row.attachments] != [
                    str(i) for i in attachments]):
                raise Refused("message_id_conflict")
            return await _known(db, row)
    async with database.async_session_maker() as db:
        await _take_over_drafts(db, place, attachments)
        files = await _files(db, program, attachments)
        if any([await _is_image(f) for f in files]):
            # Before anything is stored: the place's way out takes no picture yet.
            raise Refused("images_unsupported")
        shown = [{"id": str(f.id), "name": f.original_name, "size": f.size, "mime": f.mime} for f in files]
        created = await _store(db, chat_id, message_id, text=text, attachments=shown, origin=ORIGIN_OPERATOR,
                               user_id=getattr(user, "id", None), ids_confirmed=False)
        row = await find(db, chat_id, message_id, lock=True)
        if row is None:
            raise Refused("not_stored")
        if created and home.paused(place.chat):
            raise Refused("chat_paused")
        if not created:
            if row.state != WITHDRAWN and (row.text != text or row.attachments != shown):
                raise Refused("message_id_conflict")
            known = await _known(db, row)
            row.asked_at += timedelta(microseconds=1)
            db.add(row)
            await db.commit()
            return known
        opened = await _new_place_chat(db, user, place, row, text) if not files else None
        await db.commit()
        if opened is not None:
            return opened
    return await _deliver_now(place, message_id)


async def _take_over_drafts(db: AsyncSession, place: Place, ids: list[uuid.UUID]) -> None:
    """The first message of a chat with a place of its own takes over the
    files it names that were uploaded before the chat was made: the New chat
    view files them by the agent (``chat_new.attach``). Only a file that is a
    draft (``CHAT_DRAFT``), filed by the agent this chat was begun on, and
    named by no message of that agent's chats: a draft that a refused message
    still names stays where it is. In the transaction that stores the
    message: a refusal before it is stored leaves the file to the agent, and
    the next try takes it again; once stored, a "no" makes it a draft of the
    place. Each file is locked first, in the order every file lock takes, and
    asked again once it is held: of two chats naming one draft at once, one
    gets it, and the other finds it nobody's draft (``attachment_unknown``).
    Does not commit."""
    agent_id = place.chat.legacy_agent_id
    if not ids or agent_id is None:
        return  # never by a NULL owner: ``== None`` would be every file of nobody
    if (await db.exec(select(ChatSentMessage.message_id).where(ChatSentMessage.chat_id == place.chat.id).limit(1))).first():
        return  # not the first message: what it names is the place's already, or nobody's
    from app.services.reference_ingest import hold_place

    if not await hold_place(db, place.place_id):
        raise Refused("chat_gone")  # its place is being deleted: nothing is taken over
    agents_chats = select(Chat.id).where(Chat.legacy_agent_id == agent_id)
    for file_id in sorted(set(ids)):
        ref = await _draft_of(db, agent_id, file_id)
        if ref is None:
            continue
        if await chat_attachments.names(db, file_id, ChatSentMessage.chat_id.in_(agents_chats)):
            continue
        ref.agent_id, ref.place_id = None, place.place_id
        db.add(ref)
    await db.flush()


async def _draft_of(db: AsyncSession, agent_id: uuid.UUID, file_id: uuid.UUID) -> ReferenceFile | None:
    """The agent's draft ``file_id``, locked. Postgres asks again once the
    lock is held: a draft another chat took meanwhile is not one any more."""
    return (await db.exec(select(ReferenceFile).where(
        ReferenceFile.id == file_id, ReferenceFile.agent_id == agent_id, ReferenceFile.uploaded_by == CHAT_DRAFT,
    ).with_for_update())).first()


async def _new_place_chat(db: AsyncSession, user: Any, place: Place, row: ChatSentMessage, text: str) -> Sent | None:
    """``/new`` and ``/clear`` in a chat with a place of its own: a new chat,
    begun on the same agent, with a place of its own when the agent can
    still have one; this one stays as it is, files and all. Its place is
    never reached for it."""
    from app.models.agent import Agent
    from app.services import chat_record, places
    from app.services.agent_chat_input import _acp_session_reset_command

    reset = await _acp_session_reset_command(place.agent, text)
    if reset is None or reset[2]:
        return None  # an ordinary message, or the harness's own command
    from app.services.acp_chat_chats import further_chats_supported

    agent = await db.get(Agent, place.chat.legacy_agent_id) if place.chat.legacy_agent_id else None
    if agent is None:
        raise Refused("unsupported")  # never end this conversation instead
    if await places.no_place_for(db, agent) is None:
        chat = await chat_record.create_chat(db, user, agent, core=True, place=True)
    elif further_chats_supported(agent):
        # The agent can have no place now (sealed since, say): the new chat
        # is made as a ``/new`` makes it in an agent's chat.
        chat = await chat_record.create_chat(db, user, agent)
    else:
        raise Refused("unsupported")
    row.new_chat_id, row.state, row.reason = chat.id, "ended", "answered"
    db.add(row)
    return Sent(delivery_of(row), False, await chat_record.chat_view(db, chat), f"/{reset[0]}")


async def _again_in_place(place: Place, message_id: str) -> Sent:
    """:func:`again` for a chat's own place: the row first, then the place."""
    async with database.async_session_maker() as db:
        row = await find(db, place.chat.id, message_id, lock=True)
        if row is None:
            raise Refused("message_unknown")
        if row.state == WITHDRAWN:
            raise Refused("message_withdrawn")
        if not _broke_off(row.state, row.reason):
            return Sent(delivery_of(row), True)
        before = {"state": row.state, "reason": row.reason, "attempt": row.attempt}
        row.state, row.reason, row.attempt, row.asked_at = None, None, row.attempt + 1, utcnow()
        row.ids_confirmed, row.handed_at = False, None  # the new attempt is not tried yet
        db.add(row)
        mark_changed(db, place.chat.id)
        await db.commit()
    return await _deliver_now(place, message_id, before=before)


async def _deliver_now(place: Place, mine: str, *, before: dict[str, Any] | None = None) -> Sent:
    from app.services.places import Outcome

    async with reaching(place, wake=True) as outcome:
        if ready(outcome):
            try:
                return await _deliver(place, mine, before=before)
            except _Behind as exc:
                # An earlier message's hand over has no known end: this one
                # waits with MC behind it, and goes out after it by itself.
                outcome = Outcome("deferred", exc.reason)
            except AcpChatUnreachableError:
                outcome = Outcome("deferred", "daemon_unreachable")
            except Refused as exc:
                if exc.reason != "agent_unreachable":
                    raise
                # Its daemon does not answer: the message stays with MC, as for
                # a place that cannot start now, and goes out by itself.
                outcome = Outcome("deferred", "daemon_unreachable")
        elif outcome.status in ("failed", "disabled"):
            # It does not come up: what waits is lost, and can be sent again.
            # Under its lock, so that nobody who comes next hears "accepted"
            # of a message that is lost the next moment.
            await _lose_waiting(place.chat.id, "place_failed" if outcome.status == "failed" else "place_off")
        elif outcome.status == "gone":
            # A 404 says that nothing was done: the message is not kept for
            # a place that is not there (an attempt of ``again`` goes back).
            await (_forget(place.chat.id, mine) if before is None else _put_back(place.chat.id, mine, before))
    if outcome.status == "gone":
        raise Refused("chat_gone")
    async with database.async_session_maker() as db:
        row = await find(db, place.chat.id, mine)
    if row is None:
        raise Refused("not_stored")
    return Sent(delivery_of(row), place=outcome_said(outcome))


class _Behind(Exception):
    """The request's own message stays with MC: an earlier one stands before
    it whose hand over nobody can say anything about."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def _deliver(place: Place, mine: str | None, *, before: dict[str, Any] | None = None) -> Sent | None:
    """Under the hold: every message of the chat that MC has and the place
    has not, oldest first. ``mine``: the request's own message, whose "no"
    is the request's; ``None``: the worker, which hands over only to a
    daemon that keeps ids (else it cannot promise "once").

    A message never overtakes an earlier one. An earlier one that is not
    handed over for a reason nobody knows (no answer, an error) ends the
    round there: the rest waits for the next one, the request's own message
    too (:class:`_Behind`). Only a certain "no" lets the next one go: it is
    ``lost`` (:func:`_waited`). A daemon that keeps no ids gets nothing but
    the request's own message, and only when nothing earlier waits: an
    earlier one may have reached it before MC stopped, and would run twice."""
    chat_id = place.chat.id
    confirmed = await confirms_ids(place.agent)
    if mine is None and not confirmed:
        logger.warning("chat %s: its place keeps no ids, nothing is handed over by itself", chat_id)
        return None
    async with database.async_session_maker() as db:
        rows = [r for r in await _waiting_rows(db, chat_id) if r.new_chat_id is None]
    if not confirmed:
        ahead = next((n for n, r in enumerate(rows) if r.message_id == mine), None)
        if ahead:
            # Nothing can say whether they reached it: nothing goes out.
            await (_forget(chat_id, mine) if before is None else _put_back(chat_id, mine, before))
            raise Refused("earlier_unproven")
        rows = rows[:1] if ahead == 0 else []
    mine_sent: Sent | None = None
    for row in rows:
        own = row.message_id == mine
        try:
            text = await _ready_to_go(place, row, confirmed)
        except Refused as exc:
            if own:
                await (_forget(chat_id, row.message_id) if before is None else _put_back(chat_id, row.message_id, before))
                raise
            await _lose(chat_id, row.message_id, exc.reason)
            continue
        try:
            sent = await _hand_over(
                place, row.message_id, text, before=before if own else _waited(row), again=row.attempt > 1)
        except Exception as exc:
            if own:
                raise
            if not await _still_waits(chat_id, row.message_id):
                continue  # a certain "no": it is lost, and the next one may go
            logger.warning("message %s of chat %s: not handed over to its place, the round ends here",
                           row.message_id, chat_id, exc_info=True)
            if isinstance(exc, AcpChatUnreachableError) or isinstance(exc, Refused) and exc.reason == "agent_unreachable":
                raise
            if mine is None:
                return None
            raise _Behind("earlier_waiting") from exc
        if own:
            mine_sent = sent
    if mine is None or mine_sent is not None:
        return mine_sent
    async with database.async_session_maker() as db:
        row = await find(db, chat_id, mine)  # handed over before this request had the lock
    if row is None:
        raise Refused("not_stored")
    return Sent(delivery_of(row))


async def _still_waits(chat_id: uuid.UUID, message_id: str) -> bool:
    """Nobody has said anything of it yet: its hand over has no known end."""
    async with database.async_session_maker() as db:
        row = await find(db, chat_id, message_id)
    return row is not None and row.state is None


def _waited(row: ChatSentMessage) -> dict[str, Any]:
    """What a waiting message is when its place says no for certain: lost,
    so that it can be sent again. Never forgotten: somebody was told that MC
    has it."""
    return {"state": "lost", "reason": "refused", "attempt": max(row.attempt - 1, 1)}


async def _ready_to_go(place: Place, row: ChatSentMessage, confirmed: bool) -> str:
    """The files of one message on the place's shelf, and its words for the
    daemon. :class:`Refused` when a file cannot be put there."""
    async with database.async_session_maker() as db:
        files = await _files(db, place.agent, [uuid.UUID(a["id"]) for a in row.attachments])
        if place.place_id is not None and any([await _is_image(f) for f in files]):
            # Also at the hand over: the way out of a place takes no picture
            # yet, whatever came in before (``again``, a file sent elsewhere).
            raise Refused("images_unsupported")
        shelved = await _shelve(place.agent, files)
        # Tried from now on, whatever comes back: a place may run it and sleep
        # before MC notes anything (``_take_back_asleep``, ``stop_asleep``).
        await db.execute(update(_rows).where(_rows.c.id == row.id).values(ids_confirmed=confirmed, handed_at=utcnow()))
        await _commit_shelved(db, shelved)
    return _wire_text(row.text, files, shelved.shelf)


async def _lose(chat_id: uuid.UUID, message_id: str, reason: str) -> None:
    async with database.async_session_maker() as db:
        await db.execute(update(_rows).where(_rows.c.chat_id == chat_id, _rows.c.message_id == message_id,
                                             _rows.c.state.is_(None)).values(state="lost", reason=reason[:40]))
        mark_changed(db, chat_id)
        await db.commit()


async def _lose_waiting(chat_id: uuid.UUID, reason: str, *, until: datetime | None = None) -> None:
    """``until``: only what MC took by then (a deleted chat's, not what it
    took after a restore)."""
    async with database.async_session_maker() as db:
        ids = [r.message_id for r in await _waiting_rows(db, chat_id)
               if r.new_chat_id is None and (until is None or _utc(r.accepted_at) <= _utc(until))]
    for message_id in ids:
        await _lose(chat_id, message_id, reason)


async def waiting_count(session: AsyncSession, chat_id: uuid.UUID) -> int:
    """How many messages MC holds for the chat and has not handed over (the
    rows of :func:`waiting_with_mc`)."""
    return len([r for r in await _waiting_rows(session, chat_id) if r.new_chat_id is None])


async def waiting_with_mc(place_id: uuid.UUID) -> dict[str, str]:
    """What waits with MC for the chat of ``place_id``, never taken by its
    daemon: ``"<row id>:<attempt>"`` -> message id. A message sent again is
    the same row with the next attempt, so it is a new try."""
    async with database.async_session_maker() as db:
        chat = (await db.exec(select(Chat).where(Chat.place_id == place_id))).first()
        if chat is None:
            return {}
        return {f"{r.id}:{r.attempt}": r.message_id for r in await _waiting_rows(db, chat.id) if r.new_chat_id is None}


async def lose_to_silence(place_id: uuid.UUID, message_ids: list[str]) -> None:
    """Its place was silent twice while these waited (``PlaceManager._silenced``):
    lost (``place_silent``), they can be sent again."""
    if not message_ids:
        return
    async with database.async_session_maker() as db:
        chat = (await db.exec(select(Chat).where(Chat.place_id == place_id))).first()
    if chat is None:
        return
    for message_id in message_ids:
        await _lose(chat.id, message_id, "place_silent")
    logger.warning("chat %s: %d message(s) lost to a place that does not answer", chat.id, len(message_ids))


async def hand_over_waiting(*, on: bool = True) -> None:
    """The worker's round (``PlaceManager.hand_over_waiting``): every chat
    with a place of its own whose messages MC has and its place has not. A
    place that another holds is left for the next round; one that does not
    come up, or is gone, loses them (they can be sent again). ``on=False``:
    places are switched off, and what waits never goes out: it is lost
    (``place_off``), so that it can be taken back or sent again later."""
    from app.services import places

    async with database.async_session_maker() as db:
        chats = (await db.exec(select(Chat).where(
            Chat.place_id.is_not(None), Chat.deleted_at.is_(None), Chat.archived_at.is_(None),
            exists().where(_rows.c.chat_id == Chat.id, _rows.c.state.is_(None), _rows.c.new_chat_id.is_(None)),
        ))).all()
    for chat in chats:
        place = Place(chat, program_for(chat), None, chat.place_id)
        try:
            if not on:
                # Under its lock: a hand over begun before the switch ends first.
                async with places.manager().settling(chat.place_id) as got:
                    if got:
                        await _lose_waiting(chat.id, "place_off")
                continue
            if home.paused(chat):
                continue
            async with reaching(place, wake=True, wait=False) as outcome:
                if ready(outcome):
                    await _deliver(place, None)
                elif outcome.status in ("failed", "gone"):
                    await _lose_waiting(chat.id, "place_failed")
        except Exception:  # noqa: BLE001 — one chat never keeps the others waiting
            logger.warning("chat %s: what waits was not handed over to its place", chat.id, exc_info=True)


async def _deleted_at(chat_id: uuid.UUID) -> datetime | None:
    async with database.async_session_maker() as db:
        return (await db.exec(select(Chat.deleted_at).where(Chat.id == chat_id))).first()


async def end_place_of_deleted(chat: Chat) -> bool:
    """A deleted chat must not keep working where nobody can see it: its
    turn is stopped, what waits with MC is ``lost`` (``place_off``: one that
    was tried may have run, :func:`_surely_never_ran`), and its place is
    turned off. Files, folders and the chat stay, so a restore goes on from
    there; the next message starts it again. Under the place's lock, never
    waited for: ``False`` when another holds it or the place does not go off
    yet (a turn still ends), and MC's round tries again
    (:func:`settle_places_of_deleted`). Asked again under that lock whether
    the chat is still deleted (the round's list, or the delete's commit, is
    older): one restored meanwhile is left alone, and of what waits only
    what MC took before the delete is lost. Never raises."""
    from app.services import places

    place = Place(chat, program_for(chat), None, chat.place_id)
    manager = places.manager()

    async def restored() -> bool:
        return await _deleted_at(chat.id) is None

    try:
        async with reaching(place, wake=False, wait=False) as outcome:
            if outcome.status == "refused":
                return False  # another holds it right now
            if outcome.status == "disabled":
                async with manager.settling(chat.place_id) as got:
                    if not got:
                        return False
                    if (at := await _deleted_at(chat.id)) is None:
                        return True  # restored meanwhile: nothing of it ends
                    await _lose_waiting(chat.id, "place_off", until=at)
            else:
                if (at := await _deleted_at(chat.id)) is None:
                    return True
                if ready(outcome):
                    transport = transport_for(place.agent, **place.chat_kw)
                    with contextlib.suppress(AcpChatUnreachableError):
                        await transport.queue_clear()
                        await transport.cancel()
                await _lose_waiting(chat.id, "place_off", until=at)
        done = await manager.turn_off(chat.place_id, operator=True, wait=False, unless=restored)
    except Exception:  # noqa: BLE001 — never blocks the delete; the round tries again
        logger.warning("chat %s: its place was not turned off after its delete", chat.id, exc_info=True)
        return False
    return done.status in ("done", "gone") or done.reason == "kept"


async def settle_places_of_deleted() -> None:
    """MC's round: what a delete or a purge of a chat with a place of its own
    did not finish. A deleted chat's place that still holds memory is turned
    off (:func:`end_place_of_deleted`); a place whose chat is purged, or that
    no chat names any more, goes with everything of it
    (``PlaceManager.delete``)."""
    from app.models.chat_place import ChatPlace
    from app.services import places

    async with database.async_session_maker() as db:
        deleted = (await db.exec(select(Chat).join(ChatPlace, ChatPlace.id == Chat.place_id).where(
            Chat.deleted_at.is_not(None), Chat.purged_at.is_(None),
            ChatPlace.state.in_((*places.HOLDS, "failed"))))).all()
        purged = (await db.exec(select(ChatPlace.id).where(or_(
            ChatPlace.id.in_(select(Chat.place_id).where(Chat.purged_at.is_not(None))),
            ~exists().where(Chat.place_id == ChatPlace.id))))).all()
    for chat in deleted:
        await end_place_of_deleted(chat)
    for place_id in purged:
        await delete_place(place_id, orphan_after=ORPHAN_AFTER)


#: So long a place that no chat names is left alone by MC's round. A create
#: writes its place and its chat in one commit, so it is never seen without
#: it; this holds also for whatever comes later and does not.
ORPHAN_AFTER = timedelta(hours=1)


def _still_needed(orphan_after: timedelta | None):
    """``PlaceManager.delete(keep=…)``, asked under the place's lock with its
    row held: a chat that is not purged names it (a restore, or an older
    read), or no chat names it yet and it is younger than ``orphan_after``."""
    from app.models.chat_place import ChatPlace

    async def needed(db: AsyncSession, place_id: uuid.UUID) -> bool:
        live = await db.exec(select(Chat.id).where(Chat.place_id == place_id, Chat.purged_at.is_(None)).limit(1))
        if live.first() is not None:
            return True
        if orphan_after is None or (await db.exec(select(Chat.id).where(Chat.place_id == place_id).limit(1))).first():
            return False  # its chat is purged
        row = await db.get(ChatPlace, place_id)
        made = row.created_at if row is not None else None
        made = made.replace(tzinfo=timezone.utc) if made is not None and made.tzinfo is None else made
        return made is None or utcnow() - made < orphan_after

    return needed


async def delete_place(place_id: uuid.UUID, *, orphan_after: timedelta | None = None) -> bool:
    """The purge of its chat: the place goes with its row, token, files and
    pictures (``PlaceManager.delete``), unless a chat that is not purged
    names it after all. ``orphan_after``: MC's round, which also takes a
    place that no chat names, once it is that old. ``False`` when it broke
    off (Docker deferred or refused, an error) or stays: MC's round finishes
    it. Never raises."""
    from app.services import places

    try:
        done = await places.manager().delete(place_id, keep=_still_needed(orphan_after))
    except Exception:  # noqa: BLE001
        logger.warning("place %s: not deleted after the purge of its chat", place_id, exc_info=True)
        return False
    if done.status != "done":
        logger.warning("place %s: not deleted after the purge of its chat (%s)", place_id, done.status)
    return done.status == "done"


async def _take_back_asleep(place: Place, message_id: str, row: ChatSentMessage | None, outcome: Any) -> dict[str, Any]:
    """Its place does not run. Under its lock that is certain, and so is
    this: a message that MC has and never tried to hand over (``handed_at``),
    and has not begun, never will without MC. One that was tried may have run
    while MC's note of it was lost: what MC has and knows, and the worker's
    next round asks the place."""
    if outcome.status == "asleep":
        async with database.async_session_maker() as db:
            now = await find(db, place.chat.id, message_id)
            begun = now is not None and await _has_begun(db, now)
        if now is not None and now.state is None and now.handed_at is None and not begun:
            return await _withdrawn(place.chat.id, message_id, now.text, as_seen=now)
        row = now
    return await _take_back_without_program(place, message_id, row)


async def stop_asleep(place: Place, back: bool | list[str], turn: str | None, others: list[str] | None) -> dict[str, Any]:
    """Stop for a place that does not run (under its lock): nothing runs,
    and what MC has and never tried to hand over ends as if the daemon had
    it: taken back as asked, the others ``lost`` to the Stop and can be sent
    again. One that was tried stays (``kept``): it may have run.
    A plain Stop (nothing to take back) touches nothing, as while the place
    runs: nothing runs, so ``nothing_running``."""
    if turn is not None:
        raise Refused("turn_over")
    if back is False:
        raise Refused("nothing_running")
    async with database.async_session_maker() as db:
        rows = [r for r in await _waiting_rows(db, place.chat.id) if r.new_chat_id is None]
    if not rows:
        raise Refused("nothing_running")
    withdrawn, kept, lost = [], [], []
    for row in rows:
        if row.handed_at is not None:
            kept.append(row.message_id)  # tried: it may have run; the worker's next round asks the place
        elif back is True or (isinstance(back, list) and row.message_id in back):
            withdrawn.append(await _withdrawn(place.chat.id, row.message_id, row.text, as_seen=row))
        elif others is None or row.message_id in others:
            await _lose(place.chat.id, row.message_id, "cancelled")
            lost.append(row.message_id)
    return {"withdrawn": withdrawn, "kept": kept, **({"lost": lost} if isinstance(back, list) else {})}


# ── What waits ───────────────────────────────────────────────────────────


async def waiting(session: AsyncSession, chat_id: uuid.UUID, known: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The queue of the state document: what the journal knows (``known``),
    in MC's words, and before it what MC has taken and the journal does not
    know yet. So a message is in the queue from the moment it is accepted
    until it is an entry."""
    return (await waiting_of(session, {chat_id: known}))[chat_id]


async def waiting_of(session: AsyncSession, known_by_chat: dict[uuid.UUID, list[dict[str, Any]]]) -> dict[uuid.UUID, list[dict[str, Any]]]:
    """:func:`waiting` for many chats in one question (a list of chats must
    not ask once per chat). ``known_by_chat``: chat id → what its journal
    knows. The answer has one entry per chat given."""
    ids_of = {chat_id: [q["messageId"] for q in known] for chat_id, known in known_by_chat.items()}
    named = [and_(ChatSentMessage.chat_id == chat_id, ChatSentMessage.message_id.in_(ids)) for chat_id, ids in ids_of.items() if ids]
    rows = (await session.exec(
        select(ChatSentMessage).where(
            ChatSentMessage.chat_id.in_(list(known_by_chat)),
            or_(*named, (
                _no_entry_yet(session) & ChatSentMessage.new_chat_id.is_(None)
                & (ChatSentMessage.state.is_(None)
                   | ChatSentMessage.state.in_(("queued", "starting", "handed_over", "lost", UNPROVEN))))),
        ).order_by(ChatSentMessage.accepted_at).limit(100 * len(known_by_chat))
    )).all()
    out: dict[uuid.UUID, list[dict[str, Any]]] = {}
    for chat_id, known in known_by_chat.items():
        ids = ids_of[chat_id]
        mine = {r.message_id: r for r in rows if r.chat_id == chat_id and r.message_id in ids}
        # MC's word for these two is final, whatever the journal still holds.
        kept = [q for q in known if (row := mine.get(q["messageId"])) is None or row.state not in (WITHDRAWN, DISMISSED)]
        seen = [({k: v for k, v in q.items() if k != "before"}, q.get("before") is True) for q in kept]
        chat_out = [
            {**q, "origin": mine[q["messageId"]].origin, **_words(mine[q["messageId"]]), **_forgotten(q, mine[q["messageId"]])}
            if q["messageId"] in mine
            else {**q, "record": words.BEFORE} if was_there
            else {**q, "origin": None, "record": words.NONE} if q["origin"] in ("operator", None)
            else {**q, "record": words.PLACE} for q, was_there in seen
        ]
        for row in [r for r in rows if r.chat_id == chat_id][:100]:
            if row.message_id in ids:
                continue
            word = delivery_of(row)["state"]
            chat_out.append({
                "messageId": row.message_id, "attempt": row.attempt, "origin": row.origin,
                # The agent has it, and its entry is a moment away.
                "state": "starting" if word == "handed_over" else word,
                "at": row.accepted_at.replace(tzinfo=row.accepted_at.tzinfo or timezone.utc).isoformat(), **_words(row),
            })
        out[chat_id] = chat_out
    return out


def _forgotten(q: dict[str, Any], row: ChatSentMessage) -> dict[str, Any]:
    """The program says it lost the attempt that the journal still shows as
    waiting: its word counts, unless the journal knows a newer attempt."""
    return {"state": "lost"} if row.state == "lost" and row.attempt >= q.get("attempt", 1) else {}


def _words(row: ChatSentMessage) -> dict[str, Any]:
    from app.services.chat_core.state import TEXT_CHARS

    cut = {"chars": len(row.text)} if len(row.text) > TEXT_CHARS else {}
    return {"text": row.text[:TEXT_CHARS], "attachments": row.attachments, "record": words.MC, **cut,
            **({"reason": row.reason} if row.reason else {})}


# ── Ask for one, take back ───────────────────────────────────────────────


def _may_still_arrive(row: ChatSentMessage) -> bool:
    asked = _utc(row.asked_at)
    return datetime.now(timezone.utc) - asked < ON_ITS_WAY


def _never_came(said: dict[str, Any], row: ChatSentMessage) -> bool:
    """The program does not know the id, and that proves something: it was
    handed to one that keeps ids, and none that does not ran here since."""
    since = parse_ts(said.get("since"))
    asked = _utc(row.asked_at)
    return (said.get("certain") is True and row.state in (None, "queued") and row.ids_confirmed
            and "since" in said and (said["since"] is None or since is not None and asked - since > _CLOCKS))


async def look_up(place: Place, message_id: str) -> dict[str, Any]:
    """What became of a message. ``message_unknown``: MC never took it."""
    async with database.async_session_maker() as db:
        row = await find(db, place.chat.id, message_id)
    if row is None:
        raise Refused("message_unknown")
    final = row.state in (WITHDRAWN, TAKEN, DISMISSED) or row.state == "ended" and row.reason in _DONE
    if final or headless_chat_kind(place.agent) is None:
        return delivery_of(row)
    # A look never wakes a place, and never waits for one that is starting.
    async with reaching(place, wake=False, wait=False) as outcome:
        if not ready(outcome):
            return delivery_of(row)  # its program does not run: MC's word is all there is
        return await _asked_about(place, message_id, row)


async def _asked_about(place: Place, message_id: str, row: ChatSentMessage) -> dict[str, Any]:
    """:func:`look_up`, the program asked."""
    said = await transport_for(place.agent, **place.chat_kw).delivery(message_id)
    if said.get("ok"):
        if row.state == UNPROVEN and _is_withdrawn(said):
            return delivery_of(row)  # MC has told it so, and that proves nothing
        known = said.get("delivery")
        if _said(known).get("attempt", row.attempt) < row.attempt and _may_still_arrive(row):
            return delivery_of(row)  # it knows an older attempt only: the newer one is on its way
    elif said.get("error") == "message_unknown" and _never_came(said, row) and not _may_still_arrive(row):
        # MC stopped, or the daemon did, before it was handed over. Unless the
        # chat shows it: then the daemon has forgotten it, not the agent.
        async with database.async_session_maker() as db:
            begun = (await db.exec(select(ChatSentMessage.id).where(
                ChatSentMessage.id == row.id, has_entry(db), ChatSentMessage.attempt == 1))).first()
        known = {"state": "handed_over", "attempt": row.attempt} if begun is not None else {
            "state": "lost", "attempt": row.attempt, "reason": "not_handed_over"}
    else:
        return delivery_of(row)  # nobody knows more
    told = _said(known)
    try:
        if not await _write(place.chat.id, message_id, told, as_seen=row):
            # Somebody took it back meanwhile, and MC's word counts.
            async with database.async_session_maker() as db:
                return delivery_of(await find(db, place.chat.id, message_id) or row)
    except DATABASE_GONE:
        logger.warning("message %s of chat %s: its state is not noted", message_id, place.chat.id, exc_info=True)
    row.state, row.reason, row.attempt = told["state"], told["reason"], told.get("attempt", row.attempt)
    return delivery_of(row)


async def take_back(place: Place, message_id: str) -> dict[str, Any]:
    """Out of the queue, for good, and the whole text back. The same call
    again gives the same answer.

    ``place.agent`` can be ``None``: no program runs this chat any more, and
    MC still gives back what it has."""
    chat_id = place.chat.id
    async with database.async_session_maker() as db:
        row = await find(db, chat_id, message_id)
        if row is not None and row.state == WITHDRAWN:
            return await _whole_or_cut(db, row)
    if row is not None and row.new_chat_id is not None:
        raise Refused("unsupported")
    if place.agent is None or headless_chat_kind(place.agent) is None:
        return await _take_back_without_program(place, message_id, row)
    async with reaching(place, wake=False) as outcome:
        if waited_too_long(outcome):
            raise Refused("agent_unreachable")  # nobody can say: not withdrawn
        if not ready(outcome):
            return await _take_back_asleep(place, message_id, row, outcome)
        return await _take_back_from_program(place, message_id, row)


async def _take_back_from_program(place: Place, message_id: str, row: ChatSentMessage | None) -> dict[str, Any]:
    """:func:`take_back`, the program asked."""
    chat_id = place.chat.id
    try:
        said = await _withdraw(place, message_id, row)
    except AcpChatUnreachableError:
        said = {"error": "unreachable"}
    error = said.get("error")
    if error == NOBODY_KNOWS:
        return await _take_back_without_program(place, message_id, row)
    if said.get("ok"):
        return await _withdrawn(chat_id, message_id, str(said.get("text") or ""))
    if error in ("already_running", "not_waiting"):
        await _note(chat_id, message_id, said.get("delivery"))
        raise Refused("already_running")
    if row is not None and _surely_never_ran(row):
        # The agent never got it, and only MC could send it again: unless
        # another device has just done that.
        return await _withdrawn(chat_id, message_id, "", as_seen=row)
    if error == "unknown_op":
        raise Refused("unsupported")
    if error == "not_recorded":
        raise Refused("agent_refused")  # it still waits
    raise Refused("agent_unreachable")


NOBODY_KNOWS = "nobody_knows"


async def _programs_word(place: Place, message_id: str, row: ChatSentMessage | None) -> dict[str, Any]:
    """What the program says about the message, with ``counts``: whether that
    settles it. Not when it does not know the id and that proves nothing (it
    can have run under one before, which kept no ids), and not when it calls
    it withdrawn only because MC has told it so (:data:`UNPROVEN`)."""
    if row is not None and _surely_never_ran(row):
        return {"counts": True}
    doubted = row is not None and row.state in (UNPROVEN, DISMISSED)
    said = await transport_for(place.agent, **place.chat_kw).delivery(message_id)
    if said.get("error") == "unreachable":
        raise AcpChatUnreachableError("no answer")
    if said.get("error") != "message_unknown":
        return {**said, "counts": not (doubted and _is_withdrawn(said))}
    if row is not None:
        return {**said, "counts": not doubted and _never_came(said, row)}
    async with database.async_session_maker() as db:
        return {**said, "counts": await _in_journal(db, place.chat.id, message_id) is None}


def _is_withdrawn(said: dict[str, Any]) -> bool:
    return said.get("ok") is True and _said(said.get("delivery"))["state"] == WITHDRAWN


async def _withdraw(place: Place, message_id: str, row: ChatSentMessage | None) -> dict[str, Any]:
    """The program's answer, or :data:`NOBODY_KNOWS`. A message that can
    still be on its way is forbidden there in any case, so it cannot begin
    after this. MC notes first that it proves nothing (:data:`UNPROVEN`)."""
    word = await _programs_word(place, message_id, row)
    if not word["counts"]:
        if row is None or row.state == DISMISSED or not _may_still_arrive(row):
            return {"error": NOBODY_KNOWS}  # nothing is on its way
        if row.state != UNPROVEN and not await _write(
                place.chat.id, message_id, {"state": UNPROVEN, "reason": None}, as_seen=row):
            return {"error": "unreachable"}  # it went on while MC asked
    answer = await transport_for(place.agent, **place.chat_kw).withdraw(message_id)
    if not answer.get("ok") or answer.get("text"):
        return answer  # with the text it had the message, and that is certain
    if word["counts"] and not _is_withdrawn(word):
        return answer
    # "Withdrawn", and perhaps only because MC has told it so: also just now,
    # for another device.
    async with database.async_session_maker() as db:
        now = await find(db, place.chat.id, message_id)
    return {"error": NOBODY_KNOWS} if now is not None and now.state in (UNPROVEN, DISMISSED) else answer


async def _take_back_without_program(place: Place, message_id: str, row: ChatSentMessage | None) -> dict[str, Any]:
    """Nobody can be asked, or nobody knows. Only a message that was ``lost``
    for certain before (:func:`_surely_never_ran`), or that MC never heard
    of, certainly never ran; of any other MC gives the words it has and says
    that it does not know."""
    async with database.async_session_maker() as db:
        seen = await _in_journal(db, place.chat.id, message_id) if row is None else None
        if row is not None and not _surely_never_ran(row) and await _has_begun(db, row):
            raise Refused("already_running")
        if row is not None and not _surely_never_ran(row):
            raise Refused("outcome_unknown", **await _whole_or_cut(db, row))
    if seen is not None and seen["state"] != "lost":
        raise Refused("outcome_unknown", **_seen_back(seen))
    return await _withdrawn(place.chat.id, message_id, seen["text"] if seen else "", as_seen=row)


def _seen_back(seen: dict[str, Any]) -> dict[str, Any]:
    """Of the journal alone: a place cannot say that the operator wrote it."""
    return {"messageId": seen["messageId"], "text": seen["text"], "attachments": [],
            "origin": None if seen["origin"] == ORIGIN_OPERATOR else seen["origin"],
            **({"chars": seen["chars"]} if "chars" in seen else {})}


async def _has_begun(db: AsyncSession, row: ChatSentMessage) -> bool:
    return row.state in ("handed_over", "ended") or (await db.exec(
        select(ChatSentMessage.id).where(ChatSentMessage.id == row.id, has_entry(db)))).first() is not None


async def dismiss(place: Place, message_id: str) -> None:
    """The operator has seen ``outcome_unknown`` and has the text: it leaves
    the queue. It never goes to an agent again. If the journal shows one day
    that it ran, its entry is there like any other. Repeatable. Only for what
    nobody can ever tell: else ``unsupported``."""
    chat_id = place.chat.id
    async with database.async_session_maker() as db:
        row = await find(db, chat_id, message_id)
    if row is not None and row.state == DISMISSED:
        return
    sent = row is not None  # else only the journal has it, so it arrived
    runs = place.agent is not None and headless_chat_kind(place.agent) is not None
    if not runs:
        return await _dismiss(place, message_id, row, sent, runs)
    async with reaching(place, wake=False) as outcome:
        if waited_too_long(outcome):
            raise Refused("agent_unreachable")
        return await _dismiss(place, message_id, row, sent, ready(outcome))


async def _dismiss(place: Place, message_id: str, row: ChatSentMessage | None, sent: bool, runs: bool) -> None:
    chat_id = place.chat.id
    if runs:
        try:
            told = (await _programs_word(place, message_id, row))["counts"]
        except AcpChatUnreachableError as exc:
            raise Refused("agent_unreachable") from exc
        if told:
            raise Refused("unsupported" if row is not None else "message_unknown")
    async with database.async_session_maker() as db:
        seen = await _in_journal(db, chat_id, message_id)
        if row is None and seen is not None and seen["state"] != "lost":
            back = _seen_back(seen)
            await _store(db, chat_id, message_id, text=back["text"], attachments=[], origin=back["origin"])
        row = await find(db, chat_id, message_id, lock=True)
        if row is None:
            raise Refused("message_unknown")
        if row.state == DISMISSED:
            return
        if row.state == WITHDRAWN or _surely_never_ran(row):
            raise Refused("unsupported")  # it can be taken back, or was
        if await _has_begun(db, row):
            raise Refused("already_running")
        if runs and sent and _may_still_arrive(row):
            raise Refused("too_early")  # it could begin after it was cleared away
        row.state, row.reason = DISMISSED, None
        db.add(row)
        mark_changed(db, chat_id)
        await db.commit()


async def _withdrawn(
    chat_id: uuid.UUID, message_id: str, text: str, *, as_seen: ChatSentMessage | None = None,
) -> dict[str, Any]:
    """Certain now. An id MC did not know is remembered with ``text``, what
    the daemon had of it; so a request that arrives late surprises nobody.
    ``as_seen``: certain only while the row still says that."""
    async with database.async_session_maker() as db:
        await _store(db, chat_id, message_id, text=text, attachments=[], state=WITHDRAWN)
        await db.commit()
    if not await _write(chat_id, message_id, {"state": WITHDRAWN, "reason": None}, as_seen=as_seen) and as_seen is not None:
        raise Refused("agent_unreachable")  # it is under way once more
    async with database.async_session_maker() as db:
        row = await find(db, chat_id, message_id)
        if row is None:
            raise Refused("message_unknown")
        back = await _whole_or_cut(db, row)
        if "chars" in back and len(text) > len(row.text):
            # MC had only the beginning, and the program the whole.
            row.text = back["text"] = text
            del back["chars"]
            db.add(row)
            await db.commit()
        return back


async def _waiting_rows(session: AsyncSession, chat_id: uuid.UUID, *states: str) -> list[ChatSentMessage]:
    return list((await session.exec(select(ChatSentMessage).where(
        ChatSentMessage.chat_id == chat_id, ChatSentMessage.state.is_(None) | ChatSentMessage.state.in_(states),
        _no_entry_yet(session),
    ).order_by(ChatSentMessage.accepted_at))).all())


def _utc(at: datetime) -> datetime:
    return at if at.tzinfo else at.replace(tzinfo=timezone.utc)


async def stop_and_take_back(
    place: Place, back: bool | list[str] = True, turn: str | None = None, others: list[str] | None = None,
) -> tuple[list[dict[str, Any]], list[str], list[str], str | None]:
    """Stop first, and in the same step of the daemon nothing that waits can
    begin. Then what MC has taken and the daemon has not seen yet: it refuses
    it when it arrives. Of two callers one gets the texts.

    ``back``: the ids of the messages that are to come back. Every other one
    that waits is ``lost`` to the Stop (``cancelled``) and can be sent again.
    ``others``: then only these are lost. **A Stop concerns what was there when
    it was pressed**: one that is in neither list was written later and runs.
    ``turn``: only while that turn runs (``turn_over``). The lists count then
    all the same.

    Returns what was taken back, the ids of what still waits all the same,
    the ids of the lost ones, and why nothing was stopped (``None``: it was). Whatever goes wrong after the stop is ``stop_unknown``, with the
    texts that are at hand: some of them stand nowhere else."""
    pressed = utcnow()
    said = await transport_for(place.agent, **place.chat_kw).cancel(
        take_back=back, **({"turn": turn} if turn is not None else {}), **({"others": others} if others is not None else {}))
    if not said.get("ok") and turn is not None:
        if said.get("error") == "turn_over":
            raise Refused("turn_over")
        if said.get("error") == "turn_not_alone":
            raise Refused("turn_not_alone")
        raise Refused("unsupported")
    if back is False:
        return [], [], [], None
    out: list[dict[str, Any]] = []
    try:
        return *await _after_the_stop(place, said, out, None if back is True else back, pressed), [str(i) for i in said.get("lost") or []], \
            str(said.get("reason") or "turn_over") if said.get("stopped") is False else None
    except DATABASE_GONE as exc:
        logger.exception("chat %s has stopped, and what was taken back is not all known", place.chat.id)
        have = {m["messageId"] for m in out if m["messageId"]}
        rest = said["withdrawn"][len(out):] if isinstance(said.get("withdrawn"), list) else []
        raise Refused("stop_unknown", withdrawn=out + [_of_program(m) for m in rest if m.get("messageId") not in have],
                      kept=[str(i) for i in said.get("kept") or []]) from exc


def _of_program(one: dict[str, Any]) -> dict[str, Any]:
    return {"messageId": one.get("messageId"), "text": str(one.get("text") or ""), "attachments": [], "origin": None}


async def _after_the_stop(
    place: Place, said: dict[str, Any], out: list[dict[str, Any]], mine: list[str] | None, pressed: datetime,
) -> tuple[list[dict[str, Any]], list[str]]:
    """``out`` is filled as it goes, first with ``said["withdrawn"]``."""
    if not isinstance(said.get("withdrawn"), list):
        # An image from before that: it has stopped, and that is all.
        async with database.async_session_maker() as db:
            return [], [r.message_id for r in await _waiting_rows(db, place.chat.id, "queued", "starting")]
    kept = [str(i) for i in said.get("kept") or []]
    for one in said["withdrawn"]:
        async with database.async_session_maker() as db:
            row = await find(db, place.chat.id, one["messageId"]) if one.get("messageId") else None
        if row is None:  # sent by agent, before MC kept the words
            out.append(_of_program(one))
            continue
        out.append(given_back(row))
        await _note(place.chat.id, row.message_id, {"state": WITHDRAWN})
    for lost in said.get("lost") or []:
        await _note(place.chat.id, str(lost), {"state": "lost", "reason": "cancelled"})
    async with database.async_session_maker() as db:
        late = [r for r in await _waiting_rows(db, place.chat.id, UNPROVEN)
                if (_utc(r.asked_at) <= pressed if mine is None else r.message_id in mine)]
    for row in late:
        try:
            answer = await _withdraw(place, row.message_id, row)
        except AcpChatUnreachableError:
            answer = {}  # the stop is done all the same
        if answer.get("error") in ("already_running", "not_waiting"):
            await _note(place.chat.id, row.message_id, answer.get("delivery"))  # it does not wait
        elif not answer.get("ok"):
            kept.append(row.message_id)
        elif await _write(place.chat.id, row.message_id, {"state": WITHDRAWN, "reason": None}):
            out.append(given_back(row))
    return out, list(dict.fromkeys(kept))


async def anything_waits(session: AsyncSession, chat_id: uuid.UUID) -> bool:
    return bool(await _waiting_rows(session, chat_id, "queued", "starting"))


# ── The ways by agent ────────────────────────────────────────────────────


#: Seconds between the attempts to store afterwards what could not be stored.
LATER_S = (2, 5, 15, 30, 60, 120, 300)
#: So long a send or an answer waits for MC's own record, before and after.
KEEP_S = 3.0
LATER: set[asyncio.Task] = set()
#: Who wrote a message. ``voice``: the voice model, in its own words;
#: ``request``: an agent, and the operator approved it. A place cannot say
#: these two (``chat_core/values.py``).
_WRITERS = frozenset({*values.ORIGINS, "voice", "request"})


@dataclass(frozen=True)
class Kept:
    """What came by agent, and whether MC has it."""

    message_id: str
    agent: Any
    chat_id: str | None
    text: str
    origin: str | None
    #: The chat it was stored in; ``None`` = it could not be stored.
    stored: uuid.UUID | None
    ids_confirmed: bool = False
    #: Storing it goes on, the message did not wait for it.
    pending: asyncio.Task | None = None


async def _chat_of(db: AsyncSession, agent: Any, chat_id: str | None) -> uuid.UUID | None:
    if chat_id:
        return uuid.UUID(chat_id)
    if getattr(agent, "place_chat_id", None) is not None:
        return agent.place_chat_id  # its place's own session is its chat, never the agent's (ADR-121)
    return (await db.exec(select(Chat.id).where(
        Chat.legacy_agent_id == agent.id, Chat.agent_default.is_(True)))).first()


#: What the last look said, per agent and chat: a pause that was seen holds
#: while nobody can look again.
_SEEN_PAUSED: dict[tuple[Any, str | None], bool] = {}


async def refuse_paused(agent: Any, chat_id: str | None) -> None:
    """For a text that comes by agent: :class:`ChatPausedError`. If nobody
    can look it goes out as ever, unless the last look saw the chat paused."""
    if not home.core_rests():
        return

    async def look() -> bool:
        async with database.async_session_maker() as db:
            chat = await _chat_of(db, agent, chat_id)
            row = await db.get(Chat, chat) if chat is not None else None
            return row is not None and home.paused(row)

    agent = agent_snapshot(agent)
    seen = (getattr(agent, "id", None), chat_id)
    try:
        there = _SEEN_PAUSED[seen] = await _in_time(look())
    except Exception:  # noqa: BLE001 — the database is away
        logger.warning("nobody could look whether the chat of %s is paused", agent.slug, exc_info=True)
        there = _SEEN_PAUSED.get(seen, False)
    if len(_SEEN_PAUSED) > 1000:
        _SEEN_PAUSED.clear()
    if there:
        raise chat_input.ChatPausedError()


async def _keep(kept: Kept) -> uuid.UUID | None:
    async with database.async_session_maker() as db:
        chat = await _chat_of(db, kept.agent, kept.chat_id)
        if chat is not None:
            origin = kept.origin if kept.origin in _WRITERS else None
            await _store(db, chat, kept.message_id, text=kept.text, attachments=[], origin=origin,
                         ids_confirmed=kept.ids_confirmed)
            await db.commit()
        return chat


async def keep_for_agent(agent: Any, chat_id: str | None, text: str, *, origin: str | None,
                         message_id: str | None) -> Kept | None:
    """For a text that comes by agent (the old view, the voice, an approved
    request): the same row, so that the core knows the words are MC's. Only
    while the core is in use; ``None`` = send it as ever. Never raises: the
    old ways must not fail over the new record. It has an id in any case, so
    what could not be stored now is stored afterwards (:func:`keep_later`)."""
    if not words.keeping():
        return None
    # The request and its database session can be over before this is done.
    kept = Kept(message_id or str(uuid.uuid4()), agent_snapshot(agent), chat_id, text, origin, None)
    try:
        kept = replace(kept, ids_confirmed=await confirms_ids(agent))
        chat = await _in_time(_keep(kept))
    except Exception as exc:  # noqa: BLE001
        logger.warning("a message to %s goes out before it is stored", getattr(agent, "slug", None), exc_info=True)
        return replace(kept, pending=exc.task if isinstance(exc, _TooSlow) else None)
    return replace(kept, stored=chat) if chat is not None else None


async def noted_for_agent(kept: Kept, answer: dict[str, Any]) -> None:
    if kept.stored is None:
        if answer.get("ok"):
            _in_background(keep_later(kept, answer.get("delivery")))
        elif kept.pending is not None:
            _in_background(_undo_when_done(kept.pending, lambda: _forget_late(kept)))
    elif answer.get("ok"):
        await _noted_in_time(_note(kept.stored, kept.message_id, answer.get("delivery")))
    else:
        await _noted_in_time(_forget(kept.stored, kept.message_id))


async def _forget_late(kept: Kept) -> None:
    async with database.async_session_maker() as db:
        chat = await _chat_of(db, kept.agent, kept.chat_id)
    if chat is not None:
        await _forget(chat, kept.message_id)


async def goes_without_id(kept: Kept) -> None:
    """The daemon cannot write its book of ids, so it gets the message
    without one. Noted before it leaves: whatever happens now, no program
    can say later that this message never came."""
    if kept.stored is not None:
        await _noted_in_time(_note(kept.stored, kept.message_id, None))


async def refused_without_id(kept: Kept) -> None:
    if kept.stored is not None:
        await _noted_in_time(_forget(kept.stored, kept.message_id, state=TAKEN))


def _in_background(work: Coroutine[Any, Any, Any]) -> asyncio.Task:
    task = asyncio.create_task(work)
    LATER.add(task)
    task.add_done_callback(LATER.discard)
    return task


class _TooSlow(Exception):
    """The database hangs. ``task`` still tries, and may get through."""

    def __init__(self, task: asyncio.Task) -> None:
        super().__init__(f"not done within {KEEP_S} s")
        self.task = task


async def _in_time(work: Coroutine[Any, Any, Any]) -> Any:
    """Nobody waits for MC's record longer than this. The work is not
    cancelled: a connection that hangs would hang in that too."""
    task = _in_background(work)
    done, _ = await asyncio.wait({task}, timeout=KEEP_S)
    if not done:
        raise _TooSlow(task)
    return task.result()


async def _noted_in_time(work: Coroutine[Any, Any, Any]) -> None:
    try:
        await _in_time(work)
    except _TooSlow:
        logger.warning("the database hangs: a note about a message or an answer is still under way")


async def _undo_when_done(task: asyncio.Task | None, undo: Callable[[], Awaitable[None]]) -> None:
    """What was stored too late to wait for was refused: it goes again."""
    if task is not None:
        await asyncio.wait({task})
    await undo()


def note_queue_cleared(agent: Any, chat_id: str | None, jobs: list[Any]) -> None:
    """Today's view (or the voice) has taken its waiting messages back:
    ``jobs``, what the daemon gave. Nobody waits for this note, a Stop
    follows at once."""
    ids = [j["messageId"] for j in jobs if isinstance(j, dict) and isinstance(j.get("messageId"), str)]
    if ids and words.keeping():
        _in_background(_note_cleared(agent, chat_id, ids))


async def _note_cleared(agent: Any, chat_id: str | None, ids: list[str]) -> None:
    try:
        async with database.async_session_maker() as db:
            chat = await _chat_of(db, agent, chat_id)
        for message_id in ids if chat is not None else ():
            await _note(chat, message_id, {"state": WITHDRAWN})
    except Exception:  # noqa: BLE001
        logger.warning("what today's view took back is not noted", exc_info=True)


async def _until_done(what: str, work: Callable[[], Awaitable[None]], waits: Iterable[float]) -> bool:
    for wait in waits:
        await asyncio.sleep(wait)
        try:
            await work()
            return True
        except Exception:  # noqa: BLE001
            logger.info("%s: not done yet", what, exc_info=True)
    return False


async def _stored_late(what: str, store: Callable[[], Awaitable[uuid.UUID | None]], key: str) -> None:
    """Two steps, each until it is done: a repair that fails is no reason to
    store again."""
    found: list[uuid.UUID | None] = []

    async def storing() -> None:
        found.append(await store())

    if not await _until_done(f"storing {what}", storing, LATER_S):
        logger.error("MC has no record of %s: it was sent, and could not be stored", what)
    elif found[0] is not None:
        chat = found[0]
        if not await _until_done(f"the entry of {what}", lambda: words.settle(chat, key), (0, *LATER_S)):
            logger.error("%s is stored, but its entry in the chat still says no_record", what)


async def keep_later(kept: Kept, delivery: Any) -> None:
    """The database was away while a message went out. Its words are still
    here; if this process ends before it is back, the entry keeps the neutral
    word ``no_record``."""
    async def store() -> uuid.UUID | None:
        chat = await _keep(kept)
        if chat is not None:
            await _note(chat, kept.message_id, delivery)
        return chat

    await _stored_late(f"message {kept.message_id} to {getattr(kept.agent, 'slug', None)}", store, kept.message_id)


# ── Answers ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class KeptAnswer:
    agent: Any
    chat_id: str | None
    row: ChatSentAnswer
    #: ``False`` = the database was away.
    stored: bool
    pending: asyncio.Task | None = None


async def keep_answer(
    agent: Any, chat_id: str | None, key: str, action: str, content: dict | None, *, seen: str | None = None,
    if_known: bool = False,
) -> KeptAnswer | None:
    """What the operator answers, before it goes out. Then
    :func:`answer_went_out` or :func:`forget_answer`. ``seen``: the
    fingerprint of the question that was shown. :class:`Refused`: another one
    stands there now, or nobody could look. Without it this never raises.
    ``if_known``: only a question that is known here and another one refuses;
    when nobody could look, the agent's program decides alone. Never for a
    permission."""
    must = seen is not None and not (if_known and not chat_input.is_permission(key.removeprefix("req:")))
    if seen is None and not words.keeping():
        return None
    agent = agent_snapshot(agent)  # as in ``keep_for_agent``
    row = ChatSentAnswer(request_key=key, action=action, content=content if action == "accept" else None, at=utcnow())
    try:
        await _in_time(_keep_with_question(agent, chat_id, row, seen, must))
    except (Refused, chat_input.ElicitationNotPendingError):
        raise
    except Exception as exc:  # noqa: BLE001
        pending = exc.task if isinstance(exc, _TooSlow) else None
        kept = KeptAnswer(agent, chat_id, row, False, pending)
        if must:
            await forget_answer(kept)  # it is not sent, so it must not be stored later
            raise Refused("not_stored") from exc
        logger.warning("an answer to %s goes out before it is stored", key, exc_info=True)
        return kept
    return KeptAnswer(agent, chat_id, row, True) if words.keeping() else None


async def _keep_with_question(agent: Any, chat_id: str | None, row: ChatSentAnswer, seen: str | None, must: bool = True) -> None:
    """The question is looked at and stored with its answer in one step,
    under the chat's lock: no line of the journal comes in between. ``must``:
    without the comparison nothing goes out."""
    from app.services.chat_core import ingest

    async with database.async_session_maker() as db:
        chat = await _chat_of(db, agent, chat_id)
    if chat is None:
        if seen is not None and must:
            raise Refused("question_gone")
        return
    async with await home.session_of(chat) as db:
        row.asked, over = await ingest.question_in(db, chat, row.request_key)
        if over and row.request_key.startswith("req:perm"):
            raise chat_input.ElicitationNotPendingError()  # the agent's program is not even asked
        known = row.asked is not None
        if seen is not None and must and not known:
            # Its session has moved to another chat, or the chat to another
            # record: nobody has exchanged it.
            raise Refused("question_gone")
        if seen is not None and known and words.fingerprint(row.asked) != seen:
            raise Refused("question_changed")
        row.checked = seen is not None and known
        if words.keeping():
            db.add(ChatSentAnswer(**{**row.model_dump(), "chat_id": chat}))
            await db.commit()


async def answer_went_out(kept: KeptAnswer | None, *, taken: bool) -> None:
    """``taken``: the agent's program said so; else nobody knows. What could
    not be stored before is stored now, never earlier: the agent could still
    have refused it."""
    if kept is None:
        return
    kept.row.taken = taken
    if not kept.stored:
        _in_background(_answer_later(kept.agent, kept.chat_id, kept.row))
    elif taken:
        await _noted_in_time(_note_taken(kept.row))


async def _note_taken(row: ChatSentAnswer) -> None:
    try:
        async with database.async_session_maker() as db:
            chat = (await db.execute(update(_answers).where(_answers.c.id == row.id).values(taken=True)
                                     .returning(_answers.c.chat_id))).scalar_one_or_none()
            await db.commit()
        if chat is not None:
            _in_background(_answer_has_arrived(chat, row.request_key))
    except Exception:  # noqa: BLE001
        logger.warning("not noted that the answer to %s was taken", row.request_key, exc_info=True)


async def _answer_has_arrived(chat_id: uuid.UUID, key: str) -> None:
    """The journal can have been faster, and its entry says otherwise."""
    await _until_done(f"the entry of the answer to {key}", lambda: words.settle(chat_id, key), (0, *LATER_S))


async def _keep_answer(agent: Any, chat_id: str | None, row: ChatSentAnswer) -> uuid.UUID | None:
    async with database.async_session_maker() as db:
        chat = await _chat_of(db, agent, chat_id)
        if chat is not None:
            # A first try that was too slow can have got through all the same.
            await db.merge(ChatSentAnswer(**{**row.model_dump(), "chat_id": chat}))
            await db.commit()
        return chat


async def _answer_later(agent: Any, chat_id: str | None, row: ChatSentAnswer) -> None:
    await _stored_late(f"the answer to {row.request_key}", lambda: _keep_answer(agent, chat_id, row), row.request_key)


async def forget_answer(kept: KeptAnswer | None) -> None:
    """The agent did not take it: it was no answer."""
    if kept is None:
        return
    if kept.stored:
        await _noted_in_time(_delete_answer(kept.row))
    elif kept.pending is not None:
        _in_background(_undo_when_done(kept.pending, lambda: _delete_answer(kept.row)))


async def _delete_answer(row: ChatSentAnswer) -> None:
    try:
        async with database.async_session_maker() as db:
            await db.execute(delete(ChatSentAnswer).where(ChatSentAnswer.id == row.id))
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("a refused answer is still stored", exc_info=True)
