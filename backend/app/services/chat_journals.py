"""Where the chat journals lie, and whose they are (ADR-117 §6).

The chat core knows sessions and chats, never an agent; this module is the
one place between the two. Which agents have journals says their harness's
entry in the adapter registry (``TranscriptAdapter.journal_files``), which
chat a session belongs to says MC's own binding: the chat that pinned it, else
the agent's default chat. What a journal claims about its chat is a hint and
is not used.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import uuid
from pathlib import Path
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.services import chat_media, chat_record
from app.services.chat_core.ingest import Source
from app.services.chat_core.live import OpenFile
from app.services.chat_record_import import agent_snapshot
from app.services.neutralise import seal_event
from app.services.transcript_adapters import adapter_for

logger = logging.getLogger(__name__)

#: The fields of a line that name something and are never shown as text.
#: Everything else a sealed place wrote is neutralised, also a field that is
#: new or odd (a model's name can be a link too).
_NAMES = frozenset({"n", "at", "ts", "began", "type", "turn", "key", "keys", "step", "native_ref"})


async def _bound_chat(db: AsyncSession, agent_id: uuid.UUID, native: str) -> uuid.UUID | None:
    """MC's binding, read only: a chat is never made here."""
    from app.models.chat_record import Chat

    pinned = await chat_record.pinned_chat_id(db, agent_id, native)
    if pinned is not None:
        return pinned
    return (
        await db.exec(select(Chat.id).where(Chat.legacy_agent_id == agent_id, Chat.agent_default.is_(True)))
    ).first()


def _source(agent: Any, path: Path) -> Source:
    # Raises for a place whose seal is not known, like every emit point.
    seal_event(agent.sealed, {})
    media = chat_media.context_for(agent, path.parent)

    async def bind(db: AsyncSession) -> uuid.UUID | None:
        return await _bound_chat(db, agent.id, path.stem)

    def prepare(line: dict[str, Any]) -> dict[str, Any]:
        line = {k: v if k in _NAMES else seal_event(agent.sealed, v) for k, v in line.items()}
        data = line.get("data")
        if line.get("type") == "entry" and isinstance(data, dict) and data.get("images"):
            line["data"] = {**data, "images": _keep_pictures(media, data["images"])}
        return line

    return Source(path=path, native_session_id=path.stem, bind=bind, prepare=prepare, name=f"{agent.id}:{path.stem}")


def _keep_pictures(media: chat_media.MediaContext | None, images: Any) -> list[dict[str, Any]]:
    """Copies the pictures into MC's store now: the folder beside the journal
    keeps only the newest ones. One that is not there says ``missing``."""
    images = [i for i in images if isinstance(i, dict)] if isinstance(images, list) else []
    kept = {
        ref["id"] for ref in (media.from_refs(
            [{"sha256": i.get("sha256"), "mimeType": i.get("mime")} for i in images]) if media else [])
    }
    images = [{k: v for k, v in i.items() if k != "missing"} for i in images]
    return [i if i.get("sha256") in kept else {**i, "missing": True} for i in images]


def _journals_of(agent: Any) -> list[Source]:
    adapter = adapter_for(agent)
    if adapter.journal_files is None:
        return []
    root = adapter.resolve_transcript_dir(agent)
    if root is None:
        return []
    return [
        _source(agent, path)
        for path in adapter.journal_files(root)
        if re.fullmatch(chat_record.NATIVE_ID_PATTERN, path.stem) and adapter.transcript_allowed(agent, path)
    ]


async def open_file_of(chat_id: uuid.UUID, native_session_id: str) -> OpenFile | None:
    """Where the half-written answer of a chat's session lies."""
    from app.models.agent import Agent
    from app.models.chat_record import Chat

    async with database.async_session_maker() as db:
        chat = await db.get(Chat, chat_id)
        row = await db.get(Agent, chat.legacy_agent_id) if chat is not None and chat.legacy_agent_id else None
        if row is None:
            return None
        agent = agent_snapshot(row)
    for source in await asyncio.to_thread(_journals_of, agent):
        if source.native_session_id == native_session_id:
            return OpenFile(source.path.with_name(f"{native_session_id}.open.json"), source.prepare)
    return None


async def sources() -> list[Source]:
    """Every journal of every agent that has some."""
    return (await look())[0]


async def look() -> tuple[list[Source], list[str]]:
    """The same, and what could not be looked at: ``<agent id>:*``."""
    from app.models.agent import Agent

    async with database.async_session_maker() as db:
        agents = [agent_snapshot(a) for a in (await db.exec(select(Agent))).all()]

    def every() -> tuple[list[Source], list[str]]:
        found: list[Source] = []
        unseen: list[str] = []
        for agent in agents:
            try:
                found += _journals_of(agent)
                if not _can_look(agent):
                    unseen.append(f"{agent.id}:*")
            except Exception:  # noqa: BLE001 — one agent never hides the others
                logger.warning("chat journals of %s: not found", agent.slug, exc_info=True)
                unseen.append(f"{agent.id}:*")
        return found, unseen

    return await asyncio.to_thread(every)


def _can_look(agent: Any) -> bool:
    """A folder that may not be read looks like an empty one."""
    adapter = adapter_for(agent)
    root = adapter.resolve_transcript_dir(agent) if adapter.journal_files is not None else None
    if root is None or not root.exists():
        return True  # it never wrote one
    folders = [root, *(p for d in ("*", "*/.mc", "*/.mc/journal") for p in root.glob(d) if p.is_dir())]
    return all(os.access(p, os.R_OK | os.X_OK) for p in folders)
