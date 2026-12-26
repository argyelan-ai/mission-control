"""The files of a chat's messages (ADR-117 §5.1): which ones there are says
``chat_sent_messages`` alone, never a path in a text."""
from __future__ import annotations

import os
import uuid
from collections.abc import Iterable

from sqlalchemy import Text, cast
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent, ChatSentMessage
from app.models.reference_file import ReferenceFile
from app.services.reference_cleanup import CHAT_DRAFT, CHAT_SENT, delete_reference_rows
from app.services.reference_ingest import references_root


def _naming(file_id: uuid.UUID):
    """The cheap first filter only: the JSON holds the file names too, so a
    file NAMED like the id matches. :func:`names` decides."""
    return cast(ChatSentMessage.attachments, Text).contains(str(file_id))


async def names(session: AsyncSession, file_id: uuid.UUID, *which) -> bool:
    """Does a message of ``which`` name ``file_id`` as one of its files: by an
    entry's ``id``, never by a name that holds it."""
    want = str(file_id)
    rows = await session.exec(select(ChatSentMessage.attachments).where(_naming(file_id), *which))
    return any(isinstance(one, dict) and one.get("id") == want for files in rows for one in files or [])


async def file_of(session: AsyncSession, chat: Chat, file_id: uuid.UUID) -> tuple[str, ReferenceFile] | None:
    """Path and row of a file that a message of this chat names, unless the
    message was cleared away."""
    from app.services.chat_messages import has_entry

    which = [ChatSentMessage.chat_id == chat.id]
    if chat.cleared_at is not None:
        # The same rows: the message that names it must be one not cleared.
        which.append(~has_entry(session) | has_entry(session, after=chat.cleared_at))
    if not await names(session, file_id, *which):
        return None
    ref = await session.get(ReferenceFile, file_id)
    if ref is None:
        return None
    root = os.path.realpath(references_root())
    path = os.path.realpath(os.path.join(root, ref.rel_path))
    return (path, ref) if path.startswith(root + os.sep) and os.path.isfile(path) else None


async def named_by(session: AsyncSession, *which) -> set[uuid.UUID]:
    """The files that these messages name."""
    rows = (await session.exec(select(ChatSentMessage.attachments).where(*which))).all()
    return {uuid.UUID(one["id"]) for files in rows for one in files or []}


async def _needed(session: AsyncSession, ref: ReferenceFile) -> bool:
    """Does a message still name it, by its id or, as today's view does, by
    its path in the text? The name on disk begins with a digest of the
    content, and a copy in the agent's folder (ADR-119) has the id in its
    path: both are looked for."""
    name = os.path.basename(ref.rel_path).split("-", 1)[0]
    if await names(session, ref.id):
        return True
    sent = select(ChatSentMessage.id).where(ChatSentMessage.text.contains(name))
    if (await session.exec(sent.limit(1))).first() is not None:
        return True
    if ref.place_id is not None:
        whose = Chat.place_id == ref.place_id  # its place's chat (ADR-121)
    elif ref.agent_id is not None:
        whose = Chat.legacy_agent_id == ref.agent_id
    else:
        return False  # nobody's: never "every chat of nobody"
    shown = select(ChatEvent.id).join(Chat, Chat.id == ChatEvent.chat_id).where(
        whose, ChatEvent.kind == "message",
        cast(ChatEvent.payload, Text).contains(name) | cast(ChatEvent.payload, Text).contains(str(ref.id)))
    return (await session.exec(shown.limit(1))).first() is not None


async def _sent_by_chat(session: AsyncSession, files: Iterable[uuid.UUID]) -> list[ReferenceFile]:
    """Of these files the ones uploaded by chat that no message needs any
    more, each locked first: a send that names one meanwhile holds that lock."""
    out = []
    for file_id in sorted(files):
        ref = (await session.exec(select(ReferenceFile).where(
            ReferenceFile.id == file_id, ReferenceFile.uploaded_by == CHAT_SENT).with_for_update())).first()
        if ref is not None and not await _needed(session, ref):
            out.append(ref)
    return out


async def let_go(session: AsyncSession, files: Iterable[uuid.UUID]) -> None:
    """Their messages are gone, so they go too. Does not commit."""
    await delete_reference_rows(session, await _sent_by_chat(session, files))


async def _program_of_file(session: AsyncSession, ref: ReferenceFile):
    """Whose shelf has a copy of it: its place's chat, or its agent."""
    from app.models.agent import Agent
    from app.services.chat_place import program_for

    if ref.place_id is not None:
        chat = (await session.exec(select(Chat).where(Chat.place_id == ref.place_id))).first()
        return program_for(chat) if chat is not None else None
    return await session.get(Agent, ref.agent_id) if ref.agent_id else None


async def back_to_draft(session: AsyncSession, files: Iterable[uuid.UUID]) -> None:
    """Their message was refused: like a file that no message has named yet,
    so its copy leaves the agent's working folder too (ADR-119)."""
    from app.services import chat_attachment_shelf

    for ref in await _sent_by_chat(session, files):
        ref.uploaded_by = CHAT_DRAFT
        session.add(ref)
        agent = await _program_of_file(session, ref)
        if agent is not None:
            chat_attachment_shelf.take_away(agent, [ref.id])
