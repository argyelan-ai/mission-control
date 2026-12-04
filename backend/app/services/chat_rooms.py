"""Channel-neutral room lifecycle fan-out (ADR-072).

Two events in MC touch every channel's conversation rooms, and both used to
call Telegram directly from neutral code:

  * a task reaches ``done``  -> the channel marks its room done
    (Telegram: rename to ``✓ …`` + close the thread),
  * the daily janitor tick   -> long-finished rooms are removed
    (operator's rule: 30 days).

Both fan out over the ACTIVE channels here, so ``task_lifecycle``, ``tasks``,
``agent_task_status`` and ``main``'s purge loop no longer know a channel by
name. Neither entry point ever raises: a chat problem must not fail a task
completion or kill a periodic job.

Note the gate: these paths use ``enabled_chat_adapters()`` (switched on), NOT
``sendable_chat_adapters()`` (switched on + credentials). That is the gate the
Telegram implementation always had — its room bookkeeping runs on the feature
flag alone and degrades inside the adapter when the transport is unavailable.
"""
from __future__ import annotations

import logging

from sqlmodel.ext.asyncio.session import AsyncSession

from app.services.chat_adapter import enabled_chat_adapters

logger = logging.getLogger("mc.chat_rooms")


async def handle_task_done(session: AsyncSession, task) -> None:
    """A task is ``done`` — every active channel cleans up its room."""
    try:
        adapters = enabled_chat_adapters()
    except Exception as e:  # noqa: BLE001 — never break the task completion
        logger.warning("chat_rooms.handle_task_done: channel selection failed: %s", e)
        return
    for adapter in adapters:
        try:
            await adapter.handle_task_done(session, task)
        except Exception as e:  # noqa: BLE001 — never break the task completion
            logger.warning(
                "chat_rooms.handle_task_done via %s failed: %s", adapter.key, e
            )


async def purge_rooms_tick(older_than_days: int = 30) -> int:
    """One purge run of the daily job over all active channels.

    Returns the total number of removed rooms; swallows every error — the
    job must never die, and no active channel is simply 0."""
    try:
        adapters = enabled_chat_adapters()
    except Exception as e:  # noqa: BLE001 — the periodic job must never die
        logger.warning("chat_rooms.purge_rooms_tick: channel selection failed: %s", e)
        return 0
    purged = 0
    for adapter in adapters:
        try:
            purged += await adapter.purge_rooms(older_than_days)
        except Exception as e:  # noqa: BLE001
            logger.warning("chat_rooms.purge_rooms via %s failed: %s", adapter.key, e)
    return purged
