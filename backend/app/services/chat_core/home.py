"""Where the entries of a chat are written: the record or the shadow.

``CHAT_CORE_MODE=on`` is no switch for all chats at once. A chat that was
handed over (``chats.core_since``) is written into the record; every other one
goes on in the shadow, where it is compared until it is handed over too. With
``shadow`` all of them are there. With ``off`` nothing is written; what there is
is still found where it was.
"""
from __future__ import annotations

import logging
import uuid
from typing import Any

from sqlalchemy import func, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import Chat
from app.services.chat_core import shadow

logger = logging.getLogger(__name__)

_chats = Chat.__table__


async def in_record(db: AsyncSession, chat_id: uuid.UUID) -> bool:
    """``db``: a session on the record."""
    if settings.chat_core_mode == "shadow":
        return False
    if db.bind is not None and db.bind.dialect.name != "postgresql":
        return True  # the test lane without a second schema
    return await handed_over(db, chat_id)


async def handed_over(db: AsyncSession, chat_id: uuid.UUID) -> bool:
    return (await db.execute(select(_chats.c.core_since).where(_chats.c.id == chat_id))).scalar_one_or_none() is not None


def began_there(chat: Any) -> bool:
    """The core has written it from its first word: today's writers never had
    it. ``create_chat`` writes both times from one look at the clock; a chat
    that moved is older than its move."""
    return chat.core_since is not None and chat.core_since == chat.created_at


async def began_there_count(db: AsyncSession) -> int:
    return (await db.execute(select(func.count()).select_from(_chats).where(
        _chats.c.core_since == _chats.c.created_at, _chats.c.deleted_at.is_(None)))).scalar_one()


def session(record: bool) -> AsyncSession:
    return database.async_session_maker() if record else shadow.shadow_session()


async def session_of(chat_id: uuid.UUID) -> AsyncSession:
    """A session that finds the chat's entries as the core wrote them."""
    async with database.async_session_maker() as db:
        record = await in_record(db, chat_id)
    return session(record)


# ── A moved chat while the core is not ``on`` ────────────────────────────


def core_rests() -> bool:
    return settings.chat_record_enabled and settings.chat_core_mode != "on"


def paused(chat: Any) -> bool:
    """The core is the only writer of a moved chat. While it is not ``on``
    nothing that is said there would show up, so nothing is sent there."""
    return chat.core_since is not None and core_rests()


async def paused_chats(db: AsyncSession) -> list[tuple[uuid.UUID, str]]:
    """``(id, title)`` of each, also of the archived ones."""
    if not core_rests():
        return []
    rows = await db.execute(select(_chats.c.id, _chats.c.title).where(
        _chats.c.core_since.is_not(None), _chats.c.deleted_at.is_(None)).order_by(_chats.c.created_at))
    return [(r.id, r.title) for r in rows]


async def say_paused() -> None:
    """At the start of the backend, so that nobody overlooks it."""
    async with database.async_session_maker() as db:
        found = await paused_chats(db)
    if found:
        logger.error(
            "CHATS ARE PAUSED: %d chats belong to the chat core, and CHAT_CORE_MODE is %r. Nothing can be sent there. Set it "
            "to 'on', or move them back: python -m app.services.chat_core.handover back all (docs/setup/chat-core.md). %s",
            len(found), settings.chat_core_mode, ", ".join(str(i) for i, _ in found))
