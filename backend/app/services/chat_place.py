"""Where a chat's harness is (ADR-117 §8): the one place that turns a chat
into an agent. A command names a chat; nothing else of the core takes an
agent id. ADR-117 §12 replaces the inside of :func:`place_of`, not its
callers.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, has_role
from app.models.chat_record import Chat
from app.services import chat_record


#: Every "no" of a command and its status: the table of
#: ``docs/specs/chat-commands.md``, held to it by a test. 503 is no "no":
#: nobody knows whether it was done.
REFUSALS: dict[str, int] = {
    "chat_gone": 404, "chat_record_disabled": 404, "message_unknown": 404, "no_workspace": 404,
    "chat_archived": 409, "unsupported": 409, "agent_refused": 409, "agent_busy": 409, "chats_busy": 409, "nothing_running": 409, "turn_over": 409, "turn_not_alone": 409,
    "nothing_to_open": 409,
    "conflict": 409, "attachments_unsupported": 409, "attachment_not_delivered": 409, "already_running": 409, "too_early": 409, "outcome_unknown": 409, "message_id_conflict": 409, "message_withdrawn": 409, "queue_full": 409, "question_changed": 409, "question_gone": 409, "chat_paused": 409,
    "too_large": 413, "unsupported_file": 415,
    "bad_request": 422, "bad_answer": 422, "empty_file": 422, "empty": 422, "bad_text": 422, "too_long": 422,
    "attachment_unknown": 422, "install_blocked": 422, "session_command_blocked": 422,
    "agent_unreachable": 503, "not_stored": 503, "stop_unknown": 503,
}


class Refused(Exception):
    """The command was not carried out; ``reason``: a key of :data:`REFUSALS`.
    ``more``: what the client gets beside it."""

    def __init__(self, reason: str, **more: Any) -> None:
        super().__init__(reason)
        self.status, self.reason, self.more = REFUSALS[reason], reason, more


@dataclass(frozen=True)
class Place:
    chat: Chat
    #: ``None`` only where the caller asked for it (``program=False``).
    agent: Any
    #: The chat's id when it is one of several in its place, ``None`` for the
    #: place's own chat: what the services below call ``chat_id``.
    further: str | None

    @property
    def chat_kw(self) -> dict[str, str]:
        return {"chat_id": self.further} if self.further else {}


#: How long the word of an agent's program about itself is good enough to show.
_SAID_FOR_S = 5.0
_said: dict[uuid.UUID, tuple[float, frozenset[str]]] = {}


async def confirms_ids(agent: Any) -> bool:
    """Does the program that runs *now* confirm a message by its id? An
    agent's image can be older than what its harness is declared to do."""
    return "messageIds" in await _says(agent)


async def _says(agent: Any) -> frozenset[str]:
    """What the program that runs now says it can."""
    from app.services import acp_chat_transport

    if agent is None or acp_chat_transport.headless_chat_kind(agent) is None:
        return frozenset()
    state = await asyncio.to_thread(acp_chat_transport.read_acp_chat_state, agent)
    return frozenset(w for w in ("messageIds", "opensNow") if isinstance(state, dict) and state.get(w) is True)


async def shows(session: AsyncSession, chat: Chat) -> frozenset[str]:
    """The same for the state document, which every open view asks for."""
    at, known = _said.get(chat.id, (float("-inf"), frozenset()))
    if time.monotonic() - at >= _SAID_FOR_S:
        known = await _says(await _agent_of(session, chat))
        _said[chat.id] = (time.monotonic(), known)
    return known


async def may_command(session: AsyncSession, user: Any, chat: Chat) -> bool:
    """Whether a view offers this user to send here. The commands themselves
    decide on their own (:func:`place_of`, and the role in front of them)."""
    return (user is not None and has_role(user, Role.ADMIN) and chat.archived_at is None
            and await _agent_of(session, chat) is not None)


async def _agent_of(session: AsyncSession, chat: Chat) -> Any:
    from app.models.agent import Agent

    return await session.get(Agent, chat.legacy_agent_id) if chat.legacy_agent_id else None


async def place_of(
    session: AsyncSession, user: Any, chat_id: uuid.UUID, *, program: bool = True,
) -> Place:
    """The place of a chat that ``user`` may see and act on (the read path's
    own check), or :class:`Refused`. ``program=False``: also when no program
    can run it any more (``agent`` is ``None`` then): what MC itself has can
    still be given back."""
    from app.services import acp_chat_chats

    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise Refused("chat_gone")
    if chat.archived_at is not None:
        raise Refused("chat_archived")
    agent = await _agent_of(session, chat)
    if agent is None:
        if not program:
            return Place(chat, None, None)
        raise Refused("unsupported")
    try:
        further = await acp_chat_chats.resolve_chat(session, user, agent, chat.id)
    except acp_chat_chats.ChatHarnessUnsupportedError as exc:
        if not program:
            return Place(chat, None, None)
        raise Refused("unsupported") from exc
    except (acp_chat_chats.ChatNotFoundError, acp_chat_chats.ChatRecordDisabledError) as exc:
        raise Refused("chat_gone") from exc  # it changed since the look above
    return Place(chat, agent, further)
