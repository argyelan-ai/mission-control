"""The shadow: the chat tables a second time, in the schema ``chat_shadow``.

A session of :func:`shadow_session` finds ``chats``, ``chat_sessions`` and
``chat_events`` there and every other table where it always is: the search
path of each of its transactions says so. So the shadow is written by the
SAME code as the record, counters and lock included; there is no second write
path to compare with. Postgres only, like the schema (migration 0236).

A shadow chat has the id of its real one. What the operator does to a chat
(delete, clear) happens in the record only; :func:`open_chat` brings it over
before each write.
"""
from __future__ import annotations

import uuid

from sqlalchemy import event, text
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_record
from app.services.chat_core import signal, write

SCHEMA = "chat_shadow"


def shadow_session() -> AsyncSession:
    session = database.async_session_maker()
    # Nobody reads the shadow live, and its chats have the ids of real ones.
    session.info[signal.QUIET] = True
    event.listen(session.sync_session, "after_begin", _enter)
    return session


def _enter(_session, _transaction, connection) -> None:
    # LOCAL: gone with the transaction, so the pool gets a clean connection back.
    connection.exec_driver_sql(f"SET LOCAL search_path TO {SCHEMA}, public")


async def open_chat(db: AsyncSession, chat_id: uuid.UUID) -> bool:
    """The shadow of a real chat, made or brought up to date. ``False``: the
    real one is gone."""
    real = (
        await db.execute(
            text(
                "SELECT title, harness, legacy_agent_id, agent_default, deleted_at, purged_at, cleared_at "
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
                "INSERT INTO chats (id, title, harness, legacy_agent_id, agent_default) "
                "VALUES (:id, :title, :harness, :legacy_agent_id, false) ON CONFLICT DO NOTHING"
            ),
            {"id": chat_id, "title": real["title"], "harness": real["harness"],
             "legacy_agent_id": real["legacy_agent_id"]},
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
                # Another agent's session of the same name is another session.
                Chat.legacy_agent_id.is_not_distinct_from(chat.legacy_agent_id),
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
