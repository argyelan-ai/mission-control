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

import logging
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import delete, func, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatSentMessage
from app.models.reference_file import ReferenceFile
from app.services import agent_chat_input as chat_input
from app.services.acp_chat_transport import ORIGIN_OPERATOR, AcpChatUnreachableError, headless_chat_kind, transport_for
from app.services.chat_core.signal import mark_changed
from app.services.chat_core.state import MAX_ATTACHMENTS
from app.services.chat_place import Place, Refused
from app.services.reference_cleanup import CHAT_DRAFT, CHAT_FILE
from app.services.reference_ingest import serialize_reference
from app.utils import utcnow

logger = logging.getLogger(__name__)

MAX_TEXT = 20_000
#: C0 control characters except tab and newline, as on the way by agent.
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f]")
#: As long as a request to the daemon can still be on its way. Before that
#: "the daemon does not know it" does not mean that it will not get it.
ON_ITS_WAY = timedelta(seconds=60)

# ``chat_sent_messages.state``: ``None`` = stored, nobody has said anything
# yet; ``TAKEN`` = the agent took it and knows no ids; else the word of the
# contract. A client is told ``accepted`` for the first two.
ACCEPTED, TAKEN, WITHDRAWN = "accepted", "taken", "withdrawn"
_WORDS = frozenset({"queued", "starting", "handed_over", "ended", "lost", WITHDRAWN})
#: Ends after which the message is done: asked for once more, it is a
#: duplicate. Every other end is a turn that broke off.
_DONE = frozenset({"answered", "cancelled", "empty_turn", "stop_incomplete"})

_rows = ChatSentMessage.__table__


@dataclass(frozen=True)
class Sent:
    delivery: dict[str, Any]
    duplicate: bool = False
    #: ``/new`` and ``/clear``: the chat that was opened instead.
    new_chat: dict[str, Any] | None = None
    command: str | None = None


def delivery_of(row: ChatSentMessage) -> dict[str, Any]:
    state = row.state if row.state in _WORDS else ACCEPTED
    return {"state": state, "attempt": row.attempt, **({"reason": row.reason} if row.reason else {})}


def given_back(row: ChatSentMessage) -> dict[str, Any]:
    return {"messageId": row.message_id, "text": row.text, "attachments": row.attachments}


# ── The row ──────────────────────────────────────────────────────────────


async def find(session: AsyncSession, chat_id: uuid.UUID, message_id: str) -> ChatSentMessage | None:
    return (
        await session.exec(
            select(ChatSentMessage).where(ChatSentMessage.chat_id == chat_id, ChatSentMessage.message_id == message_id)
            .execution_options(populate_existing=True)
        )
    ).first()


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


async def _write(chat_id: uuid.UUID, message_id: str, values: dict[str, Any]) -> bool:
    """``False``: it is withdrawn already, and that is for good."""
    async with database.async_session_maker() as db:
        done = await db.execute(
            update(_rows).where(_rows.c.chat_id == chat_id, _rows.c.message_id == message_id,
                                func.coalesce(_rows.c.state, "") != WITHDRAWN)
            .values(**values).returning(_rows.c.id))
        changed = done.first() is not None
        mark_changed(db, chat_id)
        await db.commit()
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


async def _forget(chat_id: uuid.UUID, message_id: str) -> None:
    """The agent refused it for certain: it was never accepted."""
    try:
        async with database.async_session_maker() as db:
            await db.execute(delete(_rows).where(
                _rows.c.chat_id == chat_id, _rows.c.message_id == message_id, _rows.c.state.is_(None)))
            mark_changed(db, chat_id)
            await db.commit()
    except Exception:  # noqa: BLE001 — it stays "stored"; asked for, the daemon does not know it: lost
        logger.warning("refused message %s of chat %s is still stored", message_id, chat_id, exc_info=True)


# ── Send ─────────────────────────────────────────────────────────────────


async def _files(session: AsyncSession, agent: Any, ids: list[uuid.UUID]) -> list[ReferenceFile]:
    """The named files, in their order, of this place only. From now on they
    belong to a message (``reference_cleanup.delete_unsent_chat_files``)."""
    rows = {
        r.id: r for r in (await session.exec(select(ReferenceFile).where(
            ReferenceFile.id.in_(ids), ReferenceFile.agent_id == agent.id).with_for_update())).all()
    } if ids else {}
    if set(ids) - rows.keys():
        raise Refused("attachment_unknown")
    for row in rows.values():
        if row.uploaded_by == CHAT_DRAFT:
            row.uploaded_by = CHAT_FILE
            session.add(row)
    return [rows[i] for i in ids]


def _wire_text(text: str, files: list[ReferenceFile]) -> str:
    """What the agent gets: the words, and one line per file as the composer
    writes it (``frontend-v2/src/components/chat/attachments.ts``)."""
    lines = [f"[Anhang: {serialize_reference(f)['abs_path']}]" for f in files]
    return "\n".join([*([text.strip()] if text.strip() else []), *lines])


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
    chat_id, agent = place.chat.id, place.agent
    async with database.async_session_maker() as db:
        files = await _files(db, agent, attachments)
        shown = [{"id": str(f.id), "name": f.original_name, "size": f.size, "mime": f.mime} for f in files]
        created = await _store(db, chat_id, message_id, text=text, attachments=shown, origin=ORIGIN_OPERATOR,
                               user_id=getattr(user, "id", None))
        row = await find(db, chat_id, message_id)
        if not created:
            if row.state != WITHDRAWN and (row.text != text or row.attachments != shown):
                raise Refused("message_id_conflict")
            known = await _known(db, row)
            if known is not None:
                return known
            row.asked_at = utcnow()
            db.add(row)
        opened = await _new_chat(db, user, agent, row, text) if not files else None
        # Nothing leaves before this is on disk.
        await db.commit()
        if opened is not None:
            return opened
    return await _hand_over(place, message_id, _wire_text(text, files), created=created)


async def again(place: Place, message_id: str) -> Sent:
    """The same message once more, in MC's words."""
    async with database.async_session_maker() as db:
        row = await find(db, place.chat.id, message_id)
        if row is None:
            raise Refused("message_unknown")
        known = await _known(db, row)
        if known is not None:
            return known
        files = await _files(db, place.agent, [uuid.UUID(a["id"]) for a in row.attachments])
        text, row.asked_at = _wire_text(row.text, files), utcnow()
        db.add(row)
        await db.commit()
    return await _hand_over(place, message_id, text, created=False)


async def _known(db: AsyncSession, row: ChatSentMessage) -> Sent | None:
    """The answer to an id MC knows, ``None`` = hand it over (again): the
    daemon decides whether that is a new attempt."""
    if row.state == WITHDRAWN:
        raise Refused("message_withdrawn")
    if row.new_chat_id is not None:
        from app.services import chat_record

        chat = await db.get(Chat, row.new_chat_id)
        return Sent(delivery_of(row), True, await chat_record.chat_view(db, chat), row.text.strip())
    # Where the agent knows no ids nobody but MC can tell a repeat.
    done = row.state == TAKEN or row.state == "ended" and row.reason in _DONE
    return Sent(delivery_of(row), True) if done else None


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
    """What the agent's own task run is doing, as on the way by agent."""
    if headless_chat_kind(agent) != "acp-docker":
        return None
    from app.services import chat_run_context

    try:
        async with database.async_session_maker() as db:
            return await chat_run_context.run_context(db, agent)
    except Exception:  # noqa: BLE001 — the message must still go out
        logger.warning("chat run context failed for %s", agent.slug, exc_info=True)
        return None


async def _hand_over(place: Place, message_id: str, text: str, *, created: bool) -> Sent:
    chat_id, agent, headless = place.chat.id, place.agent, headless_chat_kind(place.agent) is not None
    try:
        said = await chat_input.send_text(
            agent, text, origin=ORIGIN_OPERATOR, context=await _run_context(agent),
            **place.chat_kw, **({"message_id": message_id} if headless else {}), stored=True,
        )
        if said is None and headless:
            raise Refused("queue_full")  # the one refusal it does not raise
    except (Refused, chat_input.InputNotSupportedError, chat_input.AgentStartingError, chat_input.AgentBusyError,
            chat_input.AcpChatRefusedError, chat_input.InstallCommandBlockedError) as exc:
        if headless and not_open(exc):
            raise Refused("agent_unreachable") from exc  # nobody knows: the message stays stored
        if created:
            await _forget(chat_id, message_id)
        if isinstance(exc, chat_input.AcpChatRefusedError) and exc.code in ("message_id_conflict", "message_withdrawn"):
            raise Refused(exc.code) from exc
        raise
    delivery = said.delivery if isinstance(said, chat_input.MessageDelivery) else None
    await _note(chat_id, message_id, delivery)
    told = _said(delivery)
    return Sent(
        {"state": told["state"] if told["state"] in _WORDS else ACCEPTED, "attempt": told.get("attempt", 1),
         **({"reason": told["reason"]} if told["reason"] else {})},
        isinstance(said, chat_input.MessageDelivery) and said.duplicate)


# ── What waits ───────────────────────────────────────────────────────────


async def waiting(session: AsyncSession, chat_id: uuid.UUID, known: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The queue of the state document: what the journal knows (``known``),
    in MC's words, and before it what MC has taken and the journal does not
    know yet. So a message is in the queue from the moment it is accepted
    until it is an entry."""
    from app.models.chat_record import ChatEvent

    ids = [q["messageId"] for q in known]
    entry = select(ChatEvent.id).where(
        ChatEvent.chat_id == chat_id, ChatEvent.source_key == "msg:" + ChatSentMessage.message_id).exists()
    rows = (await session.exec(
        select(ChatSentMessage).where(
            ChatSentMessage.chat_id == chat_id,
            ChatSentMessage.message_id.in_(ids) | (
                ~entry & ChatSentMessage.new_chat_id.is_(None)
                & (ChatSentMessage.state.is_(None)
                   | ChatSentMessage.state.in_(("queued", "starting", "handed_over", "lost")))),
        ).order_by(ChatSentMessage.accepted_at).limit(100)
    )).all()
    mine = {r.message_id: r for r in rows}
    out = [{**q, **_words(mine[q["messageId"]])} if q["messageId"] in mine else q for q in known]
    for row in rows:
        if row.message_id in ids:
            continue
        word = delivery_of(row)["state"]
        out.append({
            "messageId": row.message_id, "attempt": row.attempt, "origin": row.origin,
            # The agent has it, and its entry is a moment away.
            "state": "starting" if word == "handed_over" else word,
            "at": row.accepted_at.replace(tzinfo=row.accepted_at.tzinfo or timezone.utc).isoformat(), **_words(row),
        })
    return out


def _words(row: ChatSentMessage) -> dict[str, Any]:
    from app.services.chat_core.state import TEXT_CHARS

    cut = {"chars": len(row.text)} if len(row.text) > TEXT_CHARS else {}
    return {"text": row.text[:TEXT_CHARS], "attachments": row.attachments, **cut}


# ── Ask for one, take back ───────────────────────────────────────────────


def _may_still_arrive(row: ChatSentMessage) -> bool:
    asked = row.asked_at if row.asked_at.tzinfo else row.asked_at.replace(tzinfo=timezone.utc)
    return datetime.now(timezone.utc) - asked < ON_ITS_WAY


async def look_up(place: Place, message_id: str) -> dict[str, Any]:
    """What became of a message. ``message_unknown``: MC never took it."""
    async with database.async_session_maker() as db:
        row = await find(db, place.chat.id, message_id)
    if row is None:
        raise Refused("message_unknown")
    final = row.state in (WITHDRAWN, TAKEN) or row.state == "ended" and row.reason in _DONE
    if final or headless_chat_kind(place.agent) is None:
        return delivery_of(row)
    said = await transport_for(place.agent, **place.chat_kw).delivery(message_id)
    if said.get("ok"):
        known = said.get("delivery")
    elif said.get("error") == "message_unknown" and said.get("certain") is True and row.state is None \
            and not _may_still_arrive(row):
        # MC stopped, or the daemon did, before it was handed over.
        known = {"state": "lost", "attempt": row.attempt, "reason": "not_handed_over"}
    else:
        return delivery_of(row)  # nobody knows more
    await _note(place.chat.id, message_id, known)
    row.state, row.reason, row.attempt = (lambda v: (v["state"], v["reason"], v.get("attempt", row.attempt)))(_said(known))
    return delivery_of(row)


async def take_back(place: Place, message_id: str) -> dict[str, Any]:
    """Out of the queue, for good, and the whole text back. The same call
    again gives the same answer. An id MC does not know is remembered as
    withdrawn, so a request that arrives late cannot surprise anybody."""
    chat_id = place.chat.id
    async with database.async_session_maker() as db:
        await _store(db, chat_id, message_id, text="", attachments=[], state=WITHDRAWN)
        row = await find(db, chat_id, message_id)
        await db.commit()
    if row.state == WITHDRAWN:
        return given_back(row)
    if headless_chat_kind(place.agent) is None or row.state == TAKEN or row.new_chat_id is not None:
        raise Refused("unsupported")
    said = await transport_for(place.agent, **place.chat_kw).withdraw(message_id)
    error = said.get("error")
    if said.get("ok"):
        await _write(chat_id, message_id, {"state": WITHDRAWN, "reason": None})
        return given_back(row)
    if error in ("already_running", "not_waiting"):
        await _note(chat_id, message_id, said.get("delivery"))
        raise Refused("already_running")
    if error == "unknown_op":
        raise Refused("unsupported")
    if error == "not_recorded":
        raise Refused("agent_refused")  # it still waits
    raise Refused("agent_unreachable")


async def _waiting_rows(session: AsyncSession, chat_id: uuid.UUID, *states: str) -> list[ChatSentMessage]:
    return list((await session.exec(select(ChatSentMessage).where(
        ChatSentMessage.chat_id == chat_id, ChatSentMessage.state.is_(None) | ChatSentMessage.state.in_(states),
    ).order_by(ChatSentMessage.accepted_at))).all())


async def stop_and_take_back(place: Place) -> tuple[list[dict[str, Any]], list[str]]:
    """Stop first, and in the same step of the daemon nothing that waits can
    begin. Then what MC has taken and the daemon has not seen yet: it refuses
    it when it arrives. Of two callers one gets the texts.

    Returns what was taken back, and the ids of what still waits all the same."""
    transport = transport_for(place.agent, **place.chat_kw)
    said = await transport.cancel(take_back=True)
    if not isinstance(said.get("withdrawn"), list):
        # An image from before that: it has stopped, and that is all.
        async with database.async_session_maker() as db:
            return [], [r.message_id for r in await _waiting_rows(db, place.chat.id, "queued", "starting")]
    out, kept = [], [str(i) for i in said.get("kept") or []]
    for one in said["withdrawn"]:
        async with database.async_session_maker() as db:
            row = await find(db, place.chat.id, one["messageId"]) if one.get("messageId") else None
        if row is None:  # sent by agent, before MC kept the words
            out.append({"messageId": one.get("messageId"), "text": str(one.get("text") or ""), "attachments": []})
            continue
        out.append(given_back(row))
        await _note(place.chat.id, row.message_id, {"state": WITHDRAWN})
    async with database.async_session_maker() as db:
        late = await _waiting_rows(db, place.chat.id)
    for row in late:
        try:
            gone = (await transport.withdraw(row.message_id)).get("ok") is True
        except AcpChatUnreachableError:
            gone = False  # the stop is done all the same
        if not gone:
            kept.append(row.message_id)
        elif await _write(place.chat.id, row.message_id, {"state": WITHDRAWN, "reason": None}):
            out.append(given_back(row))
    return out, list(dict.fromkeys(kept))


async def anything_waits(session: AsyncSession, chat_id: uuid.UUID) -> bool:
    return (await session.exec(select(ChatSentMessage.id).where(
        ChatSentMessage.chat_id == chat_id,
        ChatSentMessage.state.is_(None) | ChatSentMessage.state.in_(("queued", "starting"))).limit(1))).first() is not None


# ── The ways by agent ────────────────────────────────────────────────────


async def keep_for_agent(agent: Any, chat_id: str | None, text: str, *, origin: str | None,
                         message_id: str | None) -> tuple[uuid.UUID, str] | None:
    """For a text that comes by agent (the old view, the voice, an approved
    request): the same row, so that the core knows the words are MC's. Only
    while the core is in use; ``None`` = send it as ever. Never raises: the
    old ways must not fail over the new record."""
    if settings.chat_core_mode == "off" or not getattr(settings, "chat_record_enabled", False):
        return None
    message_id = message_id or str(uuid.uuid4())
    try:
        async with database.async_session_maker() as db:
            chat = uuid.UUID(chat_id) if chat_id else (await db.exec(select(Chat.id).where(
                Chat.legacy_agent_id == agent.id, Chat.agent_default.is_(True)))).first()
            if chat is None:
                return None
            known = {"operator", "task", "nudge", "handoff"}
            await _store(db, chat, message_id, text=text, attachments=[],
                         origin=origin if origin in known else None)
            await db.commit()
            return chat, message_id
    except Exception:  # noqa: BLE001
        logger.warning("a message to %s goes out unrecorded", getattr(agent, "slug", None), exc_info=True)
        return None


async def noted_for_agent(kept: tuple[uuid.UUID, str], answer: dict[str, Any]) -> None:
    if answer.get("ok"):
        await _note(*kept, answer.get("delivery"))
    else:
        await _forget(*kept)
