"""One tap on Stop is one stop, however often its request arrives (ADR-117
§8). A browser repeats a request by itself when the connection drops; without
an id the second one ends whatever began after the first.

The id is on disk before the chat's program is asked, the answer after it.
The same id again waits for that answer or finds it, and never reaches the
program. When there is none, because this process died in between or the
program did not answer, nobody knows, and that is what it says.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from sqlalchemy import delete, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.models.chat_record import ChatStop
from app.services import chat_messages
from app.services.chat_place import Refused
from app.utils import utcnow

logger = logging.getLogger(__name__)

#: How long a stop can be under way; so long a repeat waits for its answer.
UNDER_WAY = timedelta(seconds=20)
LOOK_S = 0.2
#: A repeat comes within seconds.
KEPT = timedelta(days=1)

_stops = ChatStop.__table__


async def once(chat_id: uuid.UUID, stop_id: uuid.UUID, stop: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
    """The answer of ``stop``, which runs for the first request with this id
    only. It raises ``HTTPException``; below 500 that is an answer too, and
    so is one with texts. ``not_stored`` only as long as nobody was asked."""
    try:
        first = await _begin(chat_id, stop_id)
    except chat_messages.DATABASE_GONE as exc:
        logger.exception("stop %s of chat %s is not stored", stop_id, chat_id)
        raise Refused("not_stored") from exc  # nothing went to the agent
    try:
        if not first:
            return await _answer_of_the_first(chat_id, stop_id)
        said = await stop()
    except HTTPException as exc:
        texts = isinstance(exc.detail, dict) and exc.detail.get("withdrawn")
        if first and (exc.status_code < 500 or texts):
            await _keep(chat_id, stop_id, {"status": exc.status_code, "detail": exc.detail})
        raise
    except chat_messages.DATABASE_GONE as exc:
        logger.exception("stop %s of chat %s: its outcome is not known", stop_id, chat_id)
        raise Refused("stop_unknown") from exc
    # The texts stand in the messages. One without an id has no other place.
    await _keep(chat_id, stop_id, {**said, "withdrawn": [
        {"messageId": m["messageId"]} if await _stored(chat_id, m["messageId"]) else m for m in said["withdrawn"]]})
    return said


async def _begin(chat_id: uuid.UUID, stop_id: uuid.UUID) -> bool:
    async with database.async_session_maker() as db:
        dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
        made = await db.execute(
            (pg_insert if dialect == "postgresql" else sqlite_insert)(_stops)
            .values(chat_id=chat_id, stop_id=stop_id, at=utcnow())
            .on_conflict_do_nothing().returning(_stops.c.stop_id))
        first = made.first() is not None
        await db.commit()
        return first


async def _keep(chat_id: uuid.UUID, stop_id: uuid.UUID, answer: dict[str, Any]) -> None:
    """Best effort: the stop is done. Without it a repeat hears ``stop_unknown``."""
    try:
        async with database.async_session_maker() as db:
            await db.execute(update(_stops).where(
                _stops.c.chat_id == chat_id, _stops.c.stop_id == stop_id).values(answer=answer))
            await db.commit()
    except Exception:  # noqa: BLE001
        logger.warning("the answer to stop %s of chat %s is not kept", stop_id, chat_id, exc_info=True)


async def _stored(chat_id: uuid.UUID, message_id: str | None) -> bool:
    if message_id is None:
        return False
    try:
        async with database.async_session_maker() as db:
            return await chat_messages.find(db, chat_id, message_id) is not None
    except Exception:  # noqa: BLE001 — then its text is kept here
        return False


async def _answer_of_the_first(chat_id: uuid.UUID, stop_id: uuid.UUID) -> dict[str, Any]:
    while True:
        async with database.async_session_maker() as db:
            row = (await db.exec(select(ChatStop).where(
                ChatStop.chat_id == chat_id, ChatStop.stop_id == stop_id))).first()
        if row is None:
            raise Refused("stop_unknown")
        if row.answer is not None:
            break
        at = row.at if row.at.tzinfo else row.at.replace(tzinfo=timezone.utc)
        if datetime.now(timezone.utc) - at >= UNDER_WAY:
            raise Refused("stop_unknown")
        await asyncio.sleep(LOOK_S)
    if "status" in row.answer:
        raise HTTPException(row.answer["status"], detail=row.answer["detail"])
    out = []
    for one in row.answer["withdrawn"]:
        if "text" in one:
            out.append(one)
            continue
        async with database.async_session_maker() as db:
            message = await chat_messages.find(db, chat_id, one["messageId"])
        if message is not None:  # else it was cleared away since
            out.append(chat_messages.given_back(message))
    return {**row.answer, "withdrawn": out}


async def forget(session: AsyncSession, *, before: datetime) -> int:
    """Stops from before ``before``. Commits."""
    gone = await session.execute(delete(_stops).where(_stops.c.at < before))
    await session.commit()
    return gone.rowcount
