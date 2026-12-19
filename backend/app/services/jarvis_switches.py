"""Jarvis's per-area switches, stored per user (ADR-115 §3, build step PR 2).

Six areas of MC, each with a "read" switch (the "act" switch comes with the
action registry, PR 7). They decide which read tools a Jarvis call is
offered, and the executor checks them again on every tool call (fail closed,
``routers/voice_live.py``).

Stored in ``UserSettings`` under ONE key, :data:`SETTING_KEY`. That key is
locked in the generic store (``PUT /api/v1/settings/{key}`` refuses it): the
only writer is ``PUT /api/v1/voice/live/jarvis/switches``, which no voice
tool can reach. Jarvis can never widen its own switches (ADR-115 §3,
class "never").

Defaults (ADR-115 §3): read on for every area except chat text. Chat text is
its own read switch inside "Agents and chats" (``chat_text``): the agent list
is harmless, the words of the operator's chats are not, so they start off.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.user import UserSettings
from app.utils import utcnow

#: The one ``UserSettings`` key; locked in the generic settings store.
SETTING_KEY = "jarvis.switches"
#: Keys the generic ``PUT /api/v1/settings/{key}`` refuses to write.
LOCKED_SETTING_KEYS: frozenset[str] = frozenset({SETTING_KEY})

#: The six areas, in the order the settings page lists them.
AREAS: tuple[str, ...] = (
    "tasks",
    "agents_chats",
    "models_devices",
    "approvals",
    "notes_knowledge",
    "schedules_loops",
)
#: A read switch inside an area: the text of chats (needs ``agents_chats``).
CHAT_TEXT = "chat_text"
#: Every read switch a user can flip.
READ_SWITCHES: tuple[str, ...] = (*AREAS, CHAT_TEXT)

DEFAULT_READ: dict[str, bool] = {**{a: True for a in AREAS}, CHAT_TEXT: False}


def normalise(read: dict[str, Any] | None) -> dict[str, bool]:
    """Every switch present, only booleans, unknown keys dropped; chat text
    off while its area is off (a stored value never outranks that)."""
    out = dict(DEFAULT_READ)
    for key, value in (read or {}).items():
        if key in out and isinstance(value, bool):
            out[key] = value
    if not out["agents_chats"]:
        out[CHAT_TEXT] = False
    return out


async def load_read(session: AsyncSession, user_id: uuid.UUID) -> dict[str, bool]:
    """The user's read switches now. Nothing stored = the defaults."""
    row = (
        await session.exec(
            select(UserSettings).where(UserSettings.user_id == user_id, UserSettings.key == SETTING_KEY)
        )
    ).first()
    stored = row.value.get("read") if row is not None and isinstance(row.value, dict) else None
    return normalise(stored if isinstance(stored, dict) else None)


async def save_read(session: AsyncSession, user_id: uuid.UUID, changes: dict[str, bool]) -> dict[str, bool]:
    """Applies ``changes`` on top of the stored switches. Switching an area
    off switches its sub-switch off; switching chat text on switches its area
    on (the same rule PR 7 applies to "act implies read")."""
    current = await load_read(session, user_id)
    current.update({k: v for k, v in changes.items() if k in DEFAULT_READ})
    if changes.get(CHAT_TEXT) is True:
        current["agents_chats"] = True
    read = normalise(current)
    row = (
        await session.exec(
            select(UserSettings).where(UserSettings.user_id == user_id, UserSettings.key == SETTING_KEY)
        )
    ).first()
    value = {"v": 1, "read": read}
    if row is None:
        row = UserSettings(user_id=user_id, key=SETTING_KEY, value=value)
    else:
        row.value = value
        row.updated_at = utcnow()
    session.add(row)
    await session.commit()
    return read


def granted(read: dict[str, bool]) -> frozenset[str]:
    """The switches that are on — what a call may read."""
    return frozenset(k for k, v in normalise(read).items() if v)
