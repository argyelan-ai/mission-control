"""The shadow: the chat tables a second time, in the schema ``chat_shadow``.

A session of :func:`shadow_session` finds ``chats``, ``chat_sessions`` and
``chat_events`` there and every other table where it always is: the search
path of each of its transactions says so. So the shadow is written by the
SAME code as the record, counters and lock included; there is no second write
path to compare with. Postgres only, like the schema (migration 0236).

A shadow chat has the id of its real one. What the operator does to a chat
(delete, clear) happens in the record; :func:`open_chat` brings it over before
each write. Only what is deleted for good is deleted here at the same moment
(:func:`also`): the worker may never look at that chat again.
"""
from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import event, text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_record
from app.services.chat_core import signal, write

logger = logging.getLogger(__name__)

SCHEMA = "chat_shadow"


def shadow_session() -> AsyncSession:
    session = database.async_session_maker()
    # Nobody reads the shadow live, and its chats have the ids of real ones.
    session.info[signal.QUIET] = True
    event.listen(session.sync_session, "after_begin", _enter)
    return session


def is_shadow(session: AsyncSession) -> bool:
    return session.info.get(signal.QUIET) is True


def _enter(_session, _transaction, connection) -> None:
    # LOCAL: gone with the transaction, so the pool gets a clean connection back.
    connection.exec_driver_sql(f"SET LOCAL search_path TO {SCHEMA}, public")


async def _alone(db: AsyncSession, chat_id: uuid.UUID) -> None:
    """Until commit: either the worker brings a chat's marks over, or its
    words are deleted. In between it would write by marks that are not true
    any more, and what was deleted for good would come back."""
    await db.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:id, 117))"), {"id": f"chat-shadow:{chat_id}"})


@asynccontextmanager
async def also(db: AsyncSession, chat_id: uuid.UUID) -> AsyncIterator[bool]:
    """Inside, a transaction of the RECORD works on the shadow of this chat,
    whatever the switches say: words from an earlier time stand there too.
    ``False``: there is none. No loaded objects in here, only statements."""
    if db.get_bind().dialect.name != "postgresql":
        yield False
        return
    await _alone(db, chat_id)
    before = (await db.execute(text("SHOW search_path"))).scalar_one()
    await db.execute(text(f"SET LOCAL search_path TO {SCHEMA}, public"))
    yield (await db.execute(text("SELECT 1 FROM chats WHERE id = :id"), {"id": chat_id})).first() is not None
    # After an error the transaction is over, and the path with it.
    await db.execute(text("SELECT set_config('search_path', :path, true)"), {"path": before})


async def open_chat(db: AsyncSession, chat_id: uuid.UUID) -> bool:
    """The shadow of a real chat, made or brought up to date. ``False``: the
    real one is gone."""
    await _alone(db, chat_id)
    real = (
        await db.execute(
            text(
                "SELECT title, harness, legacy_agent_id, place_id, agent_default, deleted_at, purged_at, cleared_at "
                "FROM public.chats WHERE id = :id"
            ),
            {"id": chat_id},
        )
    ).mappings().first()
    if real is None:
        return False
    chat = (await db.exec(select(Chat).where(Chat.id == chat_id))).first()
    if chat is None:
        await db.execute(
            text(
                "INSERT INTO chats (id, title, harness, legacy_agent_id, place_id, agent_default) "
                "VALUES (:id, :title, :harness, :legacy_agent_id, :place_id, false) ON CONFLICT DO NOTHING"
            ),
            {"id": chat_id, "title": real["title"], "harness": real["harness"],
             "legacy_agent_id": real["legacy_agent_id"], "place_id": real["place_id"]},
        )
        chat = (await db.exec(select(Chat).where(Chat.id == chat_id))).one()
    marks = {k: real[k] for k in ("deleted_at", "purged_at", "cleared_at")}
    if any(getattr(chat, k) != v for k, v in marks.items()):
        await write.lock_chat(db, chat_id)
        cleared = chat.cleared_at != marks["cleared_at"]
        for name, value in marks.items():
            setattr(chat, name, value)
        db.add(chat)
        await db.flush()
        if cleared:
            await write.mark_reset(db, chat_id)
        if marks["purged_at"] is not None:
            await write.remove_entries(db, ChatEvent.__table__.c.chat_id == chat_id)
    return True


async def goes_along(chat_id: uuid.UUID, native_session_id: str, path: str) -> None:
    """The core begins to read a session in the record. Had it begun it in
    the shadow of another chat, because MC heard too late whose it is, that
    goes to the shadow of this one: else it stands in the other's for good,
    which could then never be moved. Never raises: the record goes on."""
    elsewhere = text(
        "SELECT 1 FROM chat_sessions s JOIN chats c ON c.id = s.chat_id WHERE s.native_session_id = :native "
        "AND s.chat_id <> :id AND c.legacy_agent_id = (SELECT legacy_agent_id FROM public.chats WHERE id = :id) "
        # Neither way between an agent's chats and a chat's own place (ADR-121).
        "AND c.place_id IS NOT DISTINCT FROM (SELECT place_id FROM public.chats WHERE id = :id) LIMIT 1")
    try:
        async with shadow_session() as db:
            if (await db.execute(elsewhere, {"native": native_session_id, "id": chat_id})).first() is not None \
                    and await open_session(db, chat_id, native_session_id, path):
                await db.commit()
    except Exception:  # noqa: BLE001
        logger.exception("session %s stays in the shadow of another chat", native_session_id)


async def open_session(db: AsyncSession, chat_id: uuid.UUID, native_session_id: str, path: str) -> uuid.UUID | None:
    """The shadow's row for one native session of ``chat_id``, owned by the
    core. If MC has bound the session to another chat since (a pin that came
    after the first lines), it moves there with its entries."""
    if not await open_chat(db, chat_id):
        return None
    chat = (await db.exec(select(Chat).where(Chat.id == chat_id))).one()
    row = (
        await db.exec(
            select(ChatSession)
            .join(Chat, Chat.id == ChatSession.chat_id)
            .where(
                ChatSession.native_session_id == native_session_id,
                # Another agent's session of the same name is another session,
                # and so is one of a chat's own place (ADR-121).
                Chat.legacy_agent_id.is_not_distinct_from(chat.legacy_agent_id),
                Chat.place_id.is_not_distinct_from(chat.place_id),
            )
        )
    ).first()
    if row is None:
        row = await chat_record.ensure_session(
            db, chat, native_session_id=native_session_id, harness=chat.harness, runtime_id=None,
            model=None, place=None, transcript_path=path,
        )
        row.writer = write.CORE
        db.add(row)
        await db.flush()
    elif row.chat_id != chat_id:
        await write.lock_chat(db, chat_id)
        await chat_record._move_session(db, row, chat)
    return row.id
