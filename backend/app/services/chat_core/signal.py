"""The wake-up of the chat core: "this chat changed", and nothing else.

``write`` marks the chat inside its transaction; once that transaction is
committed, one empty message goes to the chat's channel. Whoever reads the
chat live (``stream``) then looks into the database. The message holds no
data, so a lost, late or doubled one is harmless: a stream also looks by
itself at every ping interval.

Redis, because the writers run in two processes (the API and the worker) and
the streams in one of them.
"""
from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlmodel.ext.asyncio.session import AsyncSession

from app.redis_client import RedisKeys

logger = logging.getLogger(__name__)

EVENT = "chat_changed"
_KEY = "chat_core_changed"
#: ``session.info`` key of a session that wakes nobody (the shadow schema).
QUIET = "chat_core_quiet"
_tasks: set[asyncio.Task] = set()


def mark_changed(session: AsyncSession, chat_id: uuid.UUID) -> None:
    """Send the wake-up for ``chat_id`` when this transaction commits."""
    session.info.setdefault(_KEY, set()).add(chat_id)


@event.listens_for(Session, "after_commit")
def _after_commit(session: Session) -> None:
    # A released savepoint fires this too; nobody else can see its rows yet.
    if session.in_nested_transaction():
        return
    chat_ids = session.info.pop(_KEY, None)
    if not chat_ids or session.info.get(QUIET):
        return
    try:
        task = asyncio.get_running_loop().create_task(_publish(chat_ids))
    except RuntimeError:  # no event loop (a script): the streams look by themselves
        return
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)


@event.listens_for(Session, "after_rollback")
def _after_rollback(session: Session) -> None:
    session.info.pop(_KEY, None)


async def wake_now(chat_ids: set[uuid.UUID]) -> None:
    """The wake-up for what changed outside the database (an install of a
    chat's place began or ended): sent at once. Never raises."""
    await _publish(set(chat_ids))


async def _publish(chat_ids: set[uuid.UUID]) -> None:
    from app.services import sse

    for chat_id in chat_ids:
        try:
            await sse.broadcast(RedisKeys.chat_changed_channel(str(chat_id)), EVENT, {})
        except Exception:  # noqa: BLE001 — a write never fails over its wake-up
            logger.warning("chat core: no wake-up for chat %s", chat_id, exc_info=True)
