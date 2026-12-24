"""What a chat is called: worked out when it is read, stored nowhere.

1. the name a person gave it,
2. the title its program gave it,
3. the beginning of the first message the operator wrote,
4. nothing: a client says "new chat" in its own language.

An agent's own chat is called like the agent. What somebody else said (a task,
the voice, a request, a message nobody has a record of) never names a chat.
"""
from __future__ import annotations

import re
from typing import Any, Iterable

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.chat_record import Chat, ChatEvent
from app.services.chat_core import values, words

#: So many characters of the first message.
CHARS = 60
#: Among so many first messages the operator's is looked for.
_LOOK = 30
#: Of a message, however long it is.
_HEAD = 4000

_COMMAND = re.compile(r"/[A-Za-z][\w:-]*(\s|$)")
_FILE = re.compile(r"\[(?:Attachment|Anhang): [^\n]*\]\s*$")
_LINE = re.compile(r"^\s*(?:(?:#{1,6}|>|[-*+]|\d{1,3}[.)])\s+)+(?:\[[ xX]\]\s+)?")
_RULE = re.compile(r"^\s*(?:`{3,}.*|~{3,}.*|[-*_=]{3,}|\|?[\s:|-]+\|?)\s*$")
_LINK = re.compile(r"!?\[([^\[\]\n]*)\]\([^()\s]*(?:\s\"[^\"\n]*\")?\)")
_MARKS = re.compile(r"(\*{1,3}|~~|`+)(?=\S)(.+?)(?<=\S)\1")


def beginning(text: str) -> str:
    """The first words of a message, without its markdown. Empty for a
    command and for one that has no words."""
    text = text.strip()[:_HEAD]
    if _COMMAND.match(text):
        return ""
    kept = []
    for line in text.splitlines():
        if _FILE.match(line) or _RULE.match(line):
            continue
        line = _LINK.sub(r"\1", _LINE.sub("", line))
        kept.append(_MARKS.sub(r"\2", line))
    said = values.shown(" ".join(" ".join(kept).split()))
    if len(said) <= CHARS:
        return said
    head = said[:CHARS + 1]
    cut = head.rfind(" ")
    return (head[:cut] if cut >= CHARS // 2 else said[:CHARS]).rstrip(" ,;:.-–") + "…"


def _of(message: dict[str, Any]) -> str:
    """What this message would call the chat."""
    if message.get("origin") != "operator" or message.get("withdrawn") or message.get("record") not in (words.MC, words.BEFORE):
        return ""
    if named := beginning(str(message.get("text") or "")):
        return named
    if str(message.get("text") or "").strip():
        return ""  # a command
    files = message.get("attachments")
    first = files[0] if isinstance(files, list) and files and isinstance(files[0], dict) else {}
    return values.shown(str(first.get("name") or ""))[:CHARS]


async def _given(session: AsyncSession, chat: Chat) -> str | None:
    """The name a person gave it. MC writes the agent's name into a new chat,
    and notes nowhere whose name it is."""
    if chat.agent_default or not chat.title or chat.legacy_agent_id is None:
        return chat.title or None
    agent = await session.get(Agent, chat.legacy_agent_id)
    first = (await session.exec(select(Chat.title).where(
        Chat.legacy_agent_id == chat.legacy_agent_id, Chat.agent_default.is_(True)).limit(1))).first()
    # An agent that was renamed: its own chat still has the old name.
    made = {"Chat", first, *((agent.name, agent.slug) if agent is not None else ())}
    return None if chat.title in {str(n)[:200] for n in made if n} else chat.title


async def name_of(session: AsyncSession, chat: Chat) -> str | None:
    """:func:`title_of` for whoever has only the chat: the same name as in
    its state document."""
    from app.services import chat_messages

    held = chat.state or {}
    queue = await chat_messages.waiting(session, chat.id, held.get("queue") or [])
    return await title_of(session, chat, (held.get("settings") or {}).get("title"), queue)


async def title_of(session: AsyncSession, chat: Chat, program: str | None, queue: Iterable[dict[str, Any]]) -> str | None:
    """``program``: the title the program gave. ``queue``: what waits, for a
    chat whose first message is no entry yet."""
    from app.services.chat_core.read import after_point

    if named := await _given(session, chat):
        return named
    if program:
        return program
    q = select(ChatEvent.payload).where(ChatEvent.chat_id == chat.id, ChatEvent.kind == "message", ChatEvent.role == "user")
    if chat.cleared_at is not None:
        q = q.where(after_point(chat.cleared_at))
    said = (await session.exec(q.order_by(ChatEvent.ts, ChatEvent.seq).limit(_LOOK))).all()
    return next((name for m in [*said, *queue] if (name := _of(m))), None)
