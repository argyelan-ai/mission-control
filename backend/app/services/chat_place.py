"""Where a chat's harness is (ADR-117 §8): the one place that turns a chat
into an agent. A command names a chat; nothing else of the core takes an
agent id. ADR-117 §12 replaces the inside of :func:`place_of`, not its
callers.
"""
from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat
from app.services import chat_record


#: Every "no" of a command and its status: the table of
#: ``docs/specs/chat-commands.md``, held to it by a test. 503 is no "no":
#: nobody knows whether it was done.
REFUSALS: dict[str, int] = {
    "chat_gone": 404, "chat_record_disabled": 404, "message_unknown": 404,
    "chat_archived": 409, "unsupported": 409, "agent_refused": 409, "agent_busy": 409, "nothing_running": 409,
    "conflict": 409, "already_running": 409, "message_id_conflict": 409, "message_withdrawn": 409, "queue_full": 409,
    "too_large": 413, "unsupported_file": 415,
    "bad_request": 422, "bad_answer": 422, "empty_file": 422, "empty": 422, "bad_text": 422, "too_long": 422,
    "attachment_unknown": 422, "install_blocked": 422, "session_command_blocked": 422,
    "agent_unreachable": 503, "not_stored": 503,
}


class Refused(Exception):
    """The command was not carried out; ``reason``: a key of :data:`REFUSALS`."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = REFUSALS[reason], reason


@dataclass(frozen=True)
class Place:
    chat: Chat
    agent: Any
    #: The chat's id when it is one of several in its place, ``None`` for the
    #: place's own chat: what the services below call ``chat_id``.
    further: str | None

    @property
    def chat_kw(self) -> dict[str, str]:
        return {"chat_id": self.further} if self.further else {}


async def place_of(session: AsyncSession, user: Any, chat_id: uuid.UUID) -> Place:
    """The place of a chat that ``user`` may see and act on (the read path's
    own check), or :class:`Refused`."""
    from app.models.agent import Agent
    from app.services import acp_chat_chats

    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise Refused("chat_gone")
    if chat.archived_at is not None:
        raise Refused("chat_archived")
    agent = await session.get(Agent, chat.legacy_agent_id) if chat.legacy_agent_id else None
    if agent is None:
        raise Refused("unsupported")
    try:
        further = await acp_chat_chats.resolve_chat(session, user, agent, chat.id)
    except acp_chat_chats.ChatHarnessUnsupportedError as exc:
        raise Refused("unsupported") from exc
    except (acp_chat_chats.ChatNotFoundError, acp_chat_chats.ChatRecordDisabledError) as exc:
        raise Refused("chat_gone") from exc  # it changed since the look above
    return Place(chat, agent, further)
