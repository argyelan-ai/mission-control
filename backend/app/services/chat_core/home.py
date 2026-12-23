"""Where the entries of a chat are written: the record or the shadow.

``CHAT_CORE_MODE=on`` is no switch for all chats at once. A chat that was
handed over (``chats.core_since``) is written into the record; every other one
goes on in the shadow, where it is compared until it is handed over too. With
``shadow`` all of them are there. With ``off`` nothing is written; what there is
is still found where it was.
"""
from __future__ import annotations

import uuid

from sqlalchemy import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import Chat
from app.services.chat_core import shadow

_chats = Chat.__table__


async def in_record(db: AsyncSession, chat_id: uuid.UUID) -> bool:
    """``db``: a session on the record."""
    if settings.chat_core_mode == "shadow":
        return False
    if db.bind is not None and db.bind.dialect.name != "postgresql":
        return True  # the test lane without a second schema
    return (await db.execute(select(_chats.c.core_since).where(_chats.c.id == chat_id))).scalar_one_or_none() is not None


def session(record: bool) -> AsyncSession:
    return database.async_session_maker() if record else shadow.shadow_session()


async def session_of(chat_id: uuid.UUID) -> AsyncSession:
    """A session that finds the chat's entries as the core wrote them."""
    async with database.async_session_maker() as db:
        record = await in_record(db, chat_id)
    return session(record)
