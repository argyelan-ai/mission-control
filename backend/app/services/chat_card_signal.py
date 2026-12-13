"""The card signal of one chat (ADR-113 §4, PR C): push is a signal, the
record is the truth.

When a card row lands in a chat (``chat_events`` kind ``card``, written by
``write_card()`` from PR W on), MC publishes a **content-free** signal:

    {"type": "card_added", "chat_id": "<chat>", "event_id": "<row>"}

- **Per chat.** The agent's own chat (``agent_default``) signals on the agent
  channel (``RedisKeys.agent_chat_channel``), a further chat on its own
  channel (``RedisKeys.chat_live_channel``) — the two streams the chat views
  already open. A signal never lands on a channel of another chat.
- **No content.** Three keys, nothing else: no title, no text, no ref. A
  listener re-reads the record (and, from PR W, ``/cards/resolve``) with the
  viewer's own rights. A missed signal is found by the next read.
- **Own SSE event name** (``chat_card``), not ``chat_event``: the chat
  reducers ignore what they do not know, so the signal changes nothing for
  them until a reader asks for it.

:func:`signal_filter` is the one way a stream hands a signal on: it drops
every other event of the channel (the agent channel also carries the chat's
text) and rebuilds the payload from the three keys, so even a malformed
publisher cannot push content through it.

The live call's compact bar uses this to show "N cards" (:func:`count_cards`).
Nothing writes card rows before PR W, so the count is 0 today.
"""
from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent
from app.redis_client import RedisKeys

#: SSE event name of the signal (``event:`` line of the stream).
CARD_SIGNAL_EVENT = "chat_card"
#: The one signal type so far.
CARD_ADDED = "card_added"
#: The record's event kind of a card row (ADR-113 §3).
CARD_KIND = "card"
#: Every key a signal may carry — nothing else, ever.
SIGNAL_KEYS = frozenset({"type", "chat_id", "event_id"})


def card_signal(chat_id: uuid.UUID | str, event_id: uuid.UUID | str) -> dict[str, str]:
    """The signal's body: ids only."""
    return {"type": CARD_ADDED, "chat_id": str(chat_id), "event_id": str(event_id)}


def signal_channel(chat: Chat) -> str:
    """Where ``chat``'s signal goes: the agent channel for an agent's own
    chat, the chat's own channel for every other chat."""
    if chat.agent_default and chat.legacy_agent_id is not None:
        return RedisKeys.agent_chat_channel(str(chat.legacy_agent_id))
    return RedisKeys.chat_live_channel(str(chat.id))


async def publish_card_signal(chat: Chat, event_id: uuid.UUID | str) -> None:
    """Tell the views of ``chat`` that a card row ``event_id`` is there."""
    from app.services import sse

    await sse.broadcast(signal_channel(chat), CARD_SIGNAL_EVENT, card_signal(chat.id, event_id))


def signal_filter(chat_id: uuid.UUID | str):
    """A ``services.sse`` transform for a stream of ``chat_id``'s signals:
    passes only ``chat_card`` events of this very chat, rebuilt from the
    three signal keys; drops everything else on the channel."""
    want = str(chat_id)

    def _keep(_channel: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        if payload.get("event") != CARD_SIGNAL_EVENT:
            return None
        data = payload.get("data")
        if not isinstance(data, dict) or data.get("chat_id") != want or data.get("type") != CARD_ADDED:
            return None
        event_id = data.get("event_id")
        if not isinstance(event_id, str):
            return None
        return {"event": CARD_SIGNAL_EVENT, "data": card_signal(want, event_id)}

    return _keep


async def count_cards(session: AsyncSession, chat: Chat) -> int:
    """Card rows of ``chat`` after its clear point (what the chat shows)."""
    from app.services.chat_record import after_clear

    q = (
        select(func.count())
        .select_from(ChatEvent)
        .join(Chat, Chat.id == ChatEvent.chat_id)
        .where(ChatEvent.chat_id == chat.id, ChatEvent.kind == CARD_KIND, after_clear())
    )
    return int((await session.exec(q)).one())
