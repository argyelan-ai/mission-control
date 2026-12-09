"""Channel-neutral inbound routing: chat message -> MC thread (ADR-072).

The channel keeps what only it can do — authenticate the sender's chat, parse
its payload (text, voice, attachments), send its own replies. What every
channel shares is the routing decision, and it lives here:

  * message came from a room     -> ``adapter.resolve_thread_for_room``
      - known room               -> that thread
      - unknown room             -> DON'T GUESS, ask back (the operator may
                                    have created the room by hand)
  * message came without a room  -> the general chat = DM thread with Boss
      - unless the text names an agent (``@rex``) -> that agent's DM thread
      - no Boss agent            -> say so, don't drop it silently

── Who is meant ──────────────────────────────────────────────────────────
Every route above ends in exactly ONE thread, and that is the whole
addressing rule: a message is delivered to one conversation, never fanned out
to the fleet. Without it a plain "hallo" in the channel would reach ten agents
and produce ten answers.

``@name`` is parsed out of the TEXT (``resolve_addressed_agent``), not read
from a channel's mention payload. The agents are not users of any chat
channel — MC's bot merely speaks under their names — so there is no real
mention to read and no autocomplete to rely on. Matching is therefore
deliberately tolerant (case, ``@`` or not, ``-`` vs ``_``) and, without a
leading ``@``, restricted to the first word so that "I asked rex about it"
does not silently re-route.

Plus the loop-protection contract for the write: an inbound message is stored
as ``sender_type="user"`` with the outbound mirror suppressed, otherwise the
outbound pipeline would bounce it straight back into the channel. The channel
performs the write itself (its own session/monkeypatch surface), but it must
use ``INBOUND_MESSAGE_KWARGS`` so the rule exists exactly once.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.thread import Thread
from app.services.chat_adapter import ChatAdapter, ChatRoomRef

logger = logging.getLogger("mc.chat_inbound")

# The general chat is the DM thread operator <-> Boss. Boss carries the stable
# slug "boss" (fleet convention, cf. agent_lifecycle._SINGLETON_BRIDGE_SLUGS).
BOSS_SLUG = "boss"

UNKNOWN_ROOM_REPLY = (
    "Zu welcher Aufgabe gehört dieses Thema? Ich kann es keiner laufenden Aufgabe "
    "zuordnen — sag mir kurz die Aufgabe, dann verknüpfe ich es."
)
NO_BOSS_REPLY = (
    "Ich kann den Allgemein-Chat gerade niemandem zuordnen (kein Boss-Agent gefunden)."
)

# How an inbound message is written — loop protection included.
# A channel must not phrase this rule itself; it passes it through.
INBOUND_MESSAGE_KWARGS = {
    "sender_type": "user",
    "message_type": "message",
    "mirror_to_telegram": False,  # historical parameter name, meant channel-neutral
}


@dataclass(frozen=True)
class InboundRoute:
    """Where does this inbound message belong?

    Exactly one is set: ``thread`` (write there) or ``notice``
    (answer the operator in the same room, write nothing).

    ``mentions`` carries the addressees recognised in the text — they move into
    ``Message.mentions``, so the thread shows who was meant.
    ``addressed_agent`` is the agent the routing actually depends on
    (None = nobody addressed by name).
    """

    thread: Thread | None = None
    notice: str | None = None
    mentions: list[str] = field(default_factory=list)
    addressed_agent: Agent | None = None


# ── @name from the text ───────────────────────────────────────────────────
#
# A handle is anything that looks like an agent name. Deliberately broad
# (dots/dashes/underscores allowed) and only normalised when
# COMPARING — "@free-code", "@Free_Code" and "FreeCode:" are the same agent.
_HANDLE_ANYWHERE = re.compile(r"@([A-Za-z][A-Za-z0-9._-]{0,63})")
_LEADING_HANDLE = re.compile(r"^\s*([A-Za-z][A-Za-z0-9._-]{0,63})\s*[:,]?\s")


def _fold(handle: str) -> str:
    """Comparison form of a name: only letters+digits, lower case.

    This drops upper/lower case, ``-`` vs ``_`` and a trailing
    punctuation mark from the comparison — exactly the variants a human
    types when no autocomplete helps.
    """
    return re.sub(r"[^a-z0-9]", "", (handle or "").lower())


def parse_handles(text: str) -> tuple[list[str], list[str]]:
    """(explicit ``@handles``, candidates in check order).

    With ``@`` every occurrence counts, wherever in the sentence — that is a clear
    intent and is therefore ALWAYS recorded as a mention. Without ``@`` only
    the first word counts ("Rex: please check"); that word is merely a
    candidate and only becomes a mention if an agent really has that
    name — otherwise every message would list its first word as a mention.
    """
    explicit = _HANDLE_ANYWHERE.findall(text or "")
    if explicit:
        return explicit, explicit
    leading = _LEADING_HANDLE.match(text or "")
    return [], ([leading.group(1)] if leading else [])


async def resolve_addressed_agent(
    session: AsyncSession, text: str | None
) -> tuple[Agent | None, list[str]]:
    """(addressed agent, mentions) — without side effects.

    Compared against name AND slug, and only non-ARCHIVED agents
    count: an archived agent is not running and could not answer —
    the message then lands with Boss instead of in a dead DM thread. An
    ``@handle`` with no matching agent falls through just as silently: it
    stays as a mention (so the intent is visible in the thread),
    but does not change the routing.
    """
    explicit, candidates = parse_handles(text or "")
    if not candidates:
        return None, []

    agents = (
        await session.exec(select(Agent).where(Agent.archived_at.is_(None)))
    ).all()
    by_key: dict[str, Agent] = {}
    for agent in agents:
        for key in (_fold(agent.slug or ""), _fold(agent.name or "")):
            if key:
                by_key.setdefault(key, agent)

    for handle in candidates:
        match = by_key.get(_fold(handle))
        if match is not None:
            mentions = explicit or [handle]
            return match, mentions
    return None, explicit


async def route_inbound(
    session: AsyncSession,
    adapter: ChatAdapter,
    room: ChatRoomRef | None,
    *,
    text: str | None = None,
    anchor: ChatRoomRef | None = None,
) -> InboundRoute:
    """The routing decision — channel-neutral, without side effects.

    ``text`` is optional: a channel that supports ``@name`` passes it
    through. Without ``text`` the behaviour is byte for byte the previous one (that is
    how Telegram still calls it) — no channel changes because another one
    is added.

    ``anchor`` is the thread-anchor fix (2026-08-05): if the channel can natively
    make the operator's root message the conversation thread (Slack:
    its ``ts``), it passes it through here. The message then opens its
    own conversation (``kind="chat"``), bound to the anchor — every answer
    appears as a real thread reply UNDER the message instead of as a new
    channel message from the one Boss DM thread. Without ``anchor`` the
    behaviour stays unchanged (Telegram passes none).
    """
    if room is None:
        addressed, handles = await resolve_addressed_agent(session, text)
        target = addressed
        if target is None:
            target = (
                await session.exec(select(Agent).where(Agent.slug == BOSS_SLUG))
            ).first()
            if target is None:
                logger.warning(
                    "General chat: Boss agent not found — message dropped"
                )
                return InboundRoute(notice=NO_BOSS_REPLY, mentions=handles)

        thread = None
        if anchor is not None:
            thread = await _anchored_chat_thread(session, adapter, target, anchor, text)
        if thread is None:
            from app.services.messaging import ensure_dm_thread

            thread = await ensure_dm_thread(session, target)
            logger.info(
                "inbound: %s -> DM thread %s",
                f"@{target.name} addressed" if addressed else "general chat",
                thread.id,
            )
        return InboundRoute(
            thread=thread, mentions=handles, addressed_agent=addressed
        )

    thread = await adapter.resolve_thread_for_room(session, room)
    if thread is None:
        logger.info("inbound: unknown room %s — asking back instead of guessing", room)
        return InboundRoute(notice=UNKNOWN_ROOM_REPLY)
    # In a task room the responsible agent is meant — without anyone having to
    # address it. An ``@name`` is only recorded here, not routed:
    # switching the thread because someone mentions a name would be guessing.
    _, handles = await resolve_addressed_agent(session, text)
    return InboundRoute(thread=thread, mentions=handles)


async def _anchored_chat_thread(
    session: AsyncSession,
    adapter: ChatAdapter,
    agent: Agent,
    anchor: ChatRoomRef,
    text: str | None,
) -> Thread | None:
    """The conversation for this anchor — an existing one is reused (Slack
    delivers events more than once), otherwise created and bound.

    None only if the channel cannot bind the anchor and no
    conversation exists for it either — the caller then falls back to the DM path,
    no message is ever lost.
    """
    from app.services.messaging import create_chat_thread

    existing = await adapter.resolve_thread_for_room(session, anchor)
    if existing is not None:
        return existing

    title = (text or "").strip().splitlines()[0][:80] if text else None
    thread = await create_chat_thread(session, agent, title=title or None)
    if await adapter.bind_room(session, thread, anchor):
        logger.info(
            "inbound: root message -> chat thread %s (anchor %s, %s)",
            thread.id, anchor, agent.name,
        )
        return thread

    # Bind lost (race: the same anchor was bound in parallel) — the
    # winner has the conversation, the fresh thread stays behind empty.
    winner = await adapter.resolve_thread_for_room(session, anchor)
    if winner is not None:
        return winner
    return None


async def general_chat_thread(session: AsyncSession) -> Thread | None:
    """The general chat = DM thread with Boss. None if no Boss exists."""
    from app.services.messaging import ensure_dm_thread

    boss = (await session.exec(select(Agent).where(Agent.slug == BOSS_SLUG))).first()
    if boss is None:
        return None
    return await ensure_dm_thread(session, boss)
