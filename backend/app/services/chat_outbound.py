"""Channel-neutral outbound pipeline: thread message -> chat channel (ADR-072).

Everything here used to live in ``telegram_outbound`` and is unchanged in
behaviour — only its home moved, so a second channel inherits the rules instead
of copying them:

  * WHAT is mirrored at all (loop protection, internal briefings, migration
    seeds),
  * WHO is speaking (``ChatSender`` — resolved once, rendered by the channel),
  * HOW LOUD it arrives (ping rule + operator night quiet hours),
  * WHICH room it goes to (delegated to the adapter, skipped for roomless
    channels).

The only channel-specific step left is the last one: ``adapter.send``.

Loop protection (unchanged, see ADR/`telegram_outbound` history): a message
that came FROM a chat channel is stored with ``sender_type="user"`` AND with
``post_message(..., mirror_to_telegram=False)``. Belt and braces — the first is
semantic, the second explicit.
"""
from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.thread import Message, Thread
from app.services.chat_adapter import ChatAdapter, ChatSender, OutboundChatMessage

logger = logging.getLogger("mc.chat_outbound")

# Night quiet hours: 23:00–06:59 operator local time, no sound (except priority=critical).
#
# ⚠️ NICHT datetime.now() verwenden. Der Kommentar hier behauptete frueher, der
# Mac Mini laufe in CH-Zeit — das stimmt fuer den HOST, aber post_message laeuft
# im Backend-CONTAINER, und der steht auf UTC (live geprueft 27.07.: Container
# 19:56 waehrend es in Zuerich 21:56 war). Mit naiver Ortszeit-Annahme waere die
# Nacht-Grenze um 1–2h verschoben: ein lauter Approval-Ping um 08:00 CEST faellt
# in UTC-06:00 und damit unter NIGHT_END_HOUR — er kaeme STUMM an und bliebe
# liegen. Genau der Schaden, den die Regel verhindern soll.
# ZoneInfo erledigt zugleich die Sommerzeit.
OPERATOR_TZ = ZoneInfo("Europe/Zurich")
NIGHT_START_HOUR = 23
NIGHT_END_HOUR = 7

# question_meta["category"]-Werte, deren Nachricht laut zugestellt wird. Approval
# und Review tauchen erst als Thread-Nachricht auf, wenn ihre in-Thread-Wiring
# gebaut ist (nicht Teil von P2.3) — dies ist der dokumentierte Slot, an dem
# ihre Lautstaerke haengt.
_LOUD_CATEGORIES = ("approval", "review")


def _is_night(now: datetime) -> bool:
    """Night in the operator's time zone.

    A timezone-aware ``now`` is converted; a naive one is treated as
    already local (that is how the tests pass it).
    """
    local = now.astimezone(OPERATOR_TZ) if now.tzinfo is not None else now
    return local.hour >= NIGHT_START_HOUR or local.hour < NIGHT_END_HOUR


def _mentions_mark(mentions) -> bool:
    for m in mentions or []:
        if str(m).lstrip("@").strip().lower() == "mark":
            return True
    return False


def _ping_is_loud(message: Message) -> bool:
    """The four sound triggers from the original design:
      (a) the operator in mentions, (b) message_type == "question" (also covers
      approval follow-up questions to the operator that come as a question),
      (c) approval, (d) review — via question_meta["category"].
    Everything else is silent.
    """
    if _mentions_mark(message.mentions):
        return True
    if message.message_type == "question":
        return True
    if (message.question_meta or {}).get("category") in _LOUD_CATEGORIES:
        return True
    return False


def _should_disable_notification(message: Message, now: datetime) -> bool:
    """True = send silently. Night quiet hours take precedence: 23–07 everything is silent,
    except a question marked `critical`. During the day the ping rule applies."""
    if _is_night(now):
        critical = (message.question_meta or {}).get("priority") == "critical"
        return not critical
    return not _ping_is_loud(message)


def _skip_reason(message: Message) -> str | None:
    """Reason NOT to mirror this message — or None (= mirror)."""
    from app.services.dispatch_delivery import _BRIEFING_MARKER_PREFIX
    from app.services.messaging import BACKFILL_SEED_BODY

    if message.sender_type == "user":
        return "user-message"          # the operator wrote it (loop protection, see above)
    body = message.body or ""
    if _BRIEFING_MARKER_PREFIX in body:
        return "dispatch-briefing"     # internal 8k briefing, does not belong in the chat
    if body == BACKFILL_SEED_BODY:
        return "backfill-seed"         # migration artefact
    return None


async def resolve_sender(session: AsyncSession, message: Message) -> ChatSender:
    """Who is speaking? Resolved channel-neutrally, so every channel gets the same
    identity and decides itself how to show it (Slack: own
    sender name/avatar; Telegram: prefix, because everything comes from the same bot)."""
    if message.sender_type == "system":
        return ChatSender(kind="system", display_name="System")

    display = None
    if message.sender_type == "agent" and message.sender_id is not None:
        agent = (
            await session.exec(select(Agent).where(Agent.id == message.sender_id))
        ).one_or_none()
        display = agent.name if agent is not None else None
    return ChatSender(
        kind=message.sender_type,
        display_name=display or "Agent",
        agent_id=message.sender_id,
    )


async def mirror_message(
    session: AsyncSession,
    message: Message,
    adapter: ChatAdapter,
    *,
    now: datetime | None = None,
    attachment=None,
) -> bool:
    """Mirror a thread message into its thread's room on ``adapter``.

    Returns True if a send attempt ran, otherwise False (skipped
    or channel not ready). NEVER raises — every error is logged, so the
    caller (`post_message`) and the agent work never break.

    ``attachment`` (ChatAttachment) only reaches channels with
    ``capabilities.files`` — for all others it is stripped HERE, not
    in the adapter. It still stays visibly degraded: the message body names
    the file (the endpoint appends the 📎 line BEFORE saving).
    """
    try:
        reason = _skip_reason(message)
        if reason is not None:
            logger.debug("mirror skip (%s) msg=%s", reason, message.id)
            return False

        thread = (
            await session.exec(select(Thread).where(Thread.id == message.thread_id))
        ).one_or_none()
        if thread is None:
            logger.warning("mirror: thread %s not found", message.thread_id)
            return False

        room = None
        if adapter.capabilities.rooms:
            room = await adapter.ensure_room(session, thread)
            if room is None:
                logger.info(
                    "%s not ready (thread %s unmapped) — msg %s not mirrored",
                    adapter.label, thread.id, message.id,
                )
                return False

        sender = await resolve_sender(session, message)
        silent = _should_disable_notification(
            message, now or datetime.now(tz=OPERATOR_TZ)
        )
        carried = attachment if getattr(adapter.capabilities, "files", False) else None
        return await adapter.send(
            room,
            OutboundChatMessage(
                body=message.body, sender=sender, silent=silent, attachment=carried
            ),
        )
    except Exception as e:  # noqa: BLE001 — the mirror must never break post_message
        logger.warning("mirror_message (%s) failed: %s", adapter.key, e)
        return False


async def mirror_message_to_all(
    session: AsyncSession,
    message: Message,
    *,
    now: datetime | None = None,
    attachment=None,
) -> int:
    """Mirror into EVERY active channel (the operator may run several at once).
    Returns the number of send attempts made. No active
    channel = 0, silent, no error."""
    from app.models.thread import Thread
    from app.services.chat_adapter import sendable_chat_adapters

    # Session-to-session conversations (ADR-100) never reach the operator's
    # chat channels: a foreign agent's text must not look like the operator's
    # own conversation, whatever path posted it.
    thread = await session.get(Thread, message.thread_id)
    if thread is not None and thread.kind == "session":
        return 0

    sent = 0
    for adapter in sendable_chat_adapters():
        try:
            if await adapter.mirror_message(
                session, message, now=now, attachment=attachment
            ):
                sent += 1
        except Exception as e:  # noqa: BLE001 — one channel must not break the others
            logger.warning("chat mirror via %s failed: %s", adapter.key, e)
    return sent
