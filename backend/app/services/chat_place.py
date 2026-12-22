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


class Refused(Exception):
    """The command was not carried out, for certain. ``reason``: a code of
    ``docs/specs/chat-commands.md``."""

    def __init__(self, status: int, reason: str) -> None:
        super().__init__(reason)
        self.status, self.reason = status, reason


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
        raise Refused(404, "chat_not_found")
    if chat.archived_at is not None:
        raise Refused(409, "chat_archived")
    agent = await session.get(Agent, chat.legacy_agent_id) if chat.legacy_agent_id else None
    if agent is None:
        raise Refused(409, "unsupported")
    try:
        further = await acp_chat_chats.resolve_chat(session, user, agent, chat.id)
    except acp_chat_chats.ChatHarnessUnsupportedError as exc:
        raise Refused(409, "unsupported") from exc
    except (acp_chat_chats.ChatNotFoundError, acp_chat_chats.ChatRecordDisabledError) as exc:
        raise Refused(404, "chat_not_found") from exc  # it changed since the look above
    return Place(chat, agent, further)
