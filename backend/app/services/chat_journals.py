"""Where the chat journals lie, and whose they are (ADR-117 §6).

The chat core knows sessions and chats, never an agent; this module is the
one place between the two. Which agents have journals says their harness's
entry in the adapter registry (``TranscriptAdapter.journal_files``), which
chat a session belongs to says MC's own binding: the chat that pinned it, else
the agent's default chat. What a journal claims about its chat never binds it;
it only says that a binding is still to come (:func:`whose`).
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
import stat
import tempfile
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.services import chat_media, chat_record
from app.services.acp_chat_transport import AcpChatUnreachableError, transport_for
from app.services.chat_core.ingest import Source
from app.services.chat_core.journal import Cut, CutUnknown, _parse, parse_ts
from app.services.chat_core.live import OpenFile
from app.services.chat_record_import import agent_snapshot, imported_items, is_own_file
from app.services.neutralise import seal_event
from app.services.open_below import linked_below, open_below
from app.services.transcript_adapters import adapter_for
from app.utils import utcnow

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


#: How long MC waits for the agent to say that a session is a chat's, from the
#: moment the journal began. It says so right after it began the session, and
#: once more before each message.
BINDING_COMES_S = 600.0
#: What a journal said that MC waits for: it can go away meanwhile.
_awaited: dict[tuple[uuid.UUID, str], "_FirstLine"] = {}
_told: set[tuple[uuid.UUID, str]] = set()


@dataclass(frozen=True)
class _FirstLine:
    chat: uuid.UUID | None = None
    #: By its own words, and never after the file's last change. In the
    #: future, when a clock was wrong: nobody waits for that to come.
    began: datetime | None = None
    whole: bool = True


@dataclass(frozen=True)
class Whose:
    """``chat``: the one MC has bound the session to; with ``waits`` the
    agent's own, where nothing of it may be read yet. ``why``: what is odd
    about it, in words."""

    chat: uuid.UUID | None
    waits: bool = False
    why: str | None = None


async def whose(db: AsyncSession, agent_id: uuid.UUID, path: Path, *, root: Path | None = None) -> Whose:
    """The chat of a journal. One that names a further chat which MC has not
    bound yet is nobody's for now: in the agent's own chat its beginning would
    stay for good. A name MC cannot expect a binding for counts for nothing.
    How long it waits is told by the files and the database alone, so every
    process says the same, also after it was started anew."""
    from app.models.chat_record import Chat

    native, key = path.stem, (agent_id, path.stem)
    pinned = await chat_record.pinned_chat_id(db, agent_id, native)
    if pinned is not None:
        _awaited.pop(key, None)
        return Whose(pinned)
    own = await _bound_chat(db, agent_id, native)
    first = await asyncio.to_thread(_first_line, path, root)
    if first is None or not first.whole:
        if (first := _awaited.get(key, first)) is None:
            return Whose(own)  # whoever reads it says that it is gone
        if not first.whole:
            return Whose(own, waits=True, why="Its journal has no whole first line yet.")
    named = first.chat
    if named is None or named == own:
        _awaited.pop(key, None)
        return Whose(own)
    chat = (await db.execute(select(Chat.native_session_id).where(
        # A chat with a place of its own is never an agent's (ADR-121).
        Chat.id == named, Chat.legacy_agent_id == agent_id, Chat.place_id.is_(None)))).first()
    if chat is None:
        return Whose(own, why=f"Its journal names the chat {named}, and this agent has none of that name.")
    waits = True
    if await _is_changing(db, named):
        why = f"The chat {named} is changing to it."
    elif chat.native_session_id is not None:
        waits, why = False, f"Its journal names the chat {named}, and that one has another session."
    elif first.began is not None and abs((utcnow() - first.began).total_seconds()) < BINDING_COMES_S:
        why = f"Its journal names the chat {named}, and the agent has not told MC yet."
    else:
        waits, why = False, f"Its journal names the chat {named}, and the agent has never told MC."
    if waits and not await _is_read(db, agent_id, native):
        _awaited[key] = first
        return Whose(own, waits=True, why=why)
    _awaited.pop(key, None)
    if (pinned := await chat_record.pinned_chat_id(db, agent_id, native)) is not None:
        # The binding came between the first look and the ones after it: the
        # other session of the chat, or the end of its change, is this one.
        return Whose(pinned)
    if key not in _told:
        _told.add(key)
        logger.warning("session %s is read as the agent's own chat: %s", native, why)
    return Whose(own, why=why)


def _first_line(path: Path, root: Path | None = None) -> _FirstLine | None:
    """Which chat it names, and when it began. ``None``: there is no file."""
    try:
        with open_below(root or path.parent, path) as fh:
            raw = fh.readline(1024 * 1024)
            changed = datetime.fromtimestamp(os.fstat(fh.fileno()).st_mtime, timezone.utc)
    except OSError:
        return None
    if not raw.endswith(b"\n") and len(raw) < 1024 * 1024:
        return _FirstLine(whole=False)
    first = _parse(raw) or {}
    if first.get("type") != "opened" or not isinstance(first.get("chat"), str):
        return _FirstLine()
    try:
        return _FirstLine(uuid.UUID(first["chat"]), min(filter(None, (parse_ts(first.get("at")), changed))))
    except ValueError:
        return _FirstLine()


async def _is_changing(db: AsyncSession, chat_id: uuid.UUID) -> bool:
    """A change of the chat to another session runs. One that MC has given up
    does not, and one of the model alone keeps the session."""
    from app.models.chat_record import ChatEvent
    from app.services.chat_switch import ORPHAN_AFTER

    def runs(p: dict[str, Any]) -> bool:
        began = parse_ts(p.get("ts"))
        return p.get("status") == "pending" and p.get("path") != "model_only" and (
            began is not None and utcnow() - began < ORPHAN_AFTER)

    rows = (await db.execute(select(ChatEvent.payload).where(
        ChatEvent.chat_id == chat_id, ChatEvent.kind == "switch"))).scalars()
    return any(runs(p) for p in rows if isinstance(p, dict))


async def _is_read(db: AsyncSession, agent_id: uuid.UUID, native: str) -> bool:
    """The core has lines of it already: the waiting was over once."""
    from app.models.chat_record import Chat, ChatSession
    from app.services.chat_core import home

    read = select(ChatSession.id).join(Chat, Chat.id == ChatSession.chat_id).where(
        Chat.legacy_agent_id == agent_id, ChatSession.native_session_id == native, ChatSession.journal_offset > 0)
    if (await db.execute(read)).first() is not None:
        return True
    async with home.session(False) as shadow:
        return (await shadow.execute(read)).first() is not None


class NoJournal(Exception):
    """``reason``: ``no_journal``, or ``agent_unreachable``: nobody could ask."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


async def writes_one(agent: Any) -> None:
    """Does the program that runs NOW write a journal of its chats? Asked
    before a chat begins in the core: one without a journal would stay empty.
    An agent's image can be older than what its harness is declared to do."""
    from app.services.agent_chat_input import InputNotSupportedError

    if adapter_for(agent).journal_files is None:
        raise NoJournal("no_journal")
    try:
        said = await transport_for(agent).state()
    except InputNotSupportedError as exc:
        raise NoJournal("no_journal") from exc
    except AcpChatUnreachableError as exc:
        raise NoJournal("agent_unreachable") from exc
    if not said.get("ok"):
        raise NoJournal("agent_unreachable")
    # One that is broken now is broken in the agent's own chat, not in the new one.
    if said.get("messageIds") is not True or not isinstance(said.get("journal"), dict):
        raise NoJournal("no_journal")


async def leave_to_core(db: AsyncSession, chat: Any, native: str) -> None:
    """For today's writers, before they write the first row of a session: in
    a chat of the core a session with a journal is the core's from its first
    line. Without a journal nobody else would write it, so it stays theirs.
    So it does when asking goes wrong: a fault here must not stop them."""
    from app.models.agent import Agent
    from app.models.chat_record import ChatSession
    from app.services.chat_core import handover

    if chat.core_since is None or getattr(chat, "place_id", None) is not None or chat.legacy_agent_id is None:
        return  # a place chat's sessions are the core's, and today's writers never reach it
    if (await db.exec(select(ChatSession.id).where(
            ChatSession.chat_id == chat.id, ChatSession.native_session_id == native[:200]))).first() is not None:
        return
    row = await db.get(Agent, chat.legacy_agent_id)
    if row is None:
        return
    try:
        async with db.begin_nested():  # what fails in the database is undone up to here, and they can go on
            for source in await asyncio.to_thread(_journals_of, agent_snapshot(row)):
                if source.native_session_id == native:
                    await handover.take_over_session(db, chat.id, native, source.cut)
    except Exception:  # noqa: BLE001
        logger.exception("session %s of chat %s stays with today's writers for now", native, chat.id)


def _filed(agent: Any) -> str:
    """The front part of a journal's name. No colon in it: whoever takes a
    name apart does so at the first one (``words._of``)."""
    place_id = getattr(agent, "place_id", None)
    return str(agent.id) if place_id is None else f"place-{place_id}"


def _source(agent: Any, path: Path) -> Source:
    # Raises for a place whose seal is not known, like every emit point.
    seal_event(agent.sealed, {})
    media = chat_media.context_for(agent, path.parent)
    adapter = adapter_for(agent)
    root = adapter.resolve_transcript_dir(agent)
    place_chat = getattr(agent, "place_chat_id", None)

    async def bind(db: AsyncSession) -> uuid.UUID | None:
        if place_chat is not None:
            # A place holds one chat: every journal in it is that chat's, and
            # what a journal says about its chat binds nothing (ADR-121).
            return place_chat
        found = await whose(db, agent.id, path, root=root)
        return None if found.waits else found.chat

    def prepare(line: dict[str, Any]) -> dict[str, Any]:
        line = {k: v if k in _NAMES else seal_event(agent.sealed, v) for k, v in line.items()}
        data = line.get("data")
        if line.get("type") == "entry" and isinstance(data, dict) and data.get("images"):
            line["data"] = {**data, "images": _keep_pictures(media, data["images"])}
        return line

    if place_chat is not None:
        # Nothing of today's copies: a place's chat is the core's from its first line.
        return Source(path=path, native_session_id=path.stem, bind=bind, prepare=prepare,
                      name=f"{_filed(agent)}:{path.stem}", root=root)
    return Source(path=path, native_session_id=path.stem, bind=bind, prepare=prepare, name=f"{_filed(agent)}:{path.stem}",
                  cut=lambda: _cut(agent, path, root), root=root)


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
        if not linked_below(root, path)
        and re.fullmatch(chat_record.NATIVE_ID_PATTERN, path.stem)
        and adapter.transcript_allowed(agent, path)
    ]


async def open_file_of(chat_id: uuid.UUID, native_session_id: str) -> OpenFile | None:
    """Where the half-written answer of a chat's session lies."""
    from app.models.chat_record import Chat

    from app.services.chat_place import program_of

    async with database.async_session_maker() as db:
        chat = await db.get(Chat, chat_id)
        row = await program_of(db, chat) if chat is not None else None  # a place chat: also without its agent
        if row is None:
            return None
        agent = agent_snapshot(row)
    for source in await asyncio.to_thread(_journals_of, agent):
        if source.native_session_id == native_session_id:
            return OpenFile(source.path.with_name(f"{native_session_id}.open.json"), source.prepare, root=source.root)
    return None


async def sources() -> list[Source]:
    """Every journal of every agent that has some."""
    return (await look())[0]


async def look() -> tuple[list[Source], list[str]]:
    """The same, and what could not be looked at: ``<agent id>:*`` (a
    chat's own place: ``place-<place id>:*``)."""
    from app.models.agent import Agent
    from app.models.chat_record import Chat
    from app.services.chat_place import program_for

    async with database.async_session_maker() as db:
        agents = [agent_snapshot(a) for a in (await db.exec(select(Agent))).all()]
        # Every chat's own place (ADR-121), as long as its record is there:
        # also while places are switched off, those chats stay readable.
        agents += [agent_snapshot(program_for(c)) for c in (await db.exec(
            select(Chat).where(Chat.place_id.is_not(None), Chat.purged_at.is_(None)))).all()]

    def every() -> tuple[list[Source], list[str]]:
        found: list[Source] = []
        unseen: list[str] = []
        for agent in agents:
            try:
                found += _journals_of(agent)
                if not _can_look(agent):
                    unseen.append(f"{_filed(agent)}:*")
            except Exception:  # noqa: BLE001 — one agent never hides the others
                logger.warning("chat journals of %s: not found", agent.slug, exc_info=True)
                unseen.append(f"{_filed(agent)}:*")
        return found, unseen

    return await asyncio.to_thread(every)


def _can_look(agent: Any) -> bool:
    """A folder that may not be read looks like an empty one."""
    adapter = adapter_for(agent)
    root = adapter.resolve_transcript_dir(agent) if adapter.journal_files is not None else None
    if root is None or not root.exists():
        return True  # it never wrote one
    folders = [root, *(p for d in ("*", "*/.mc", "*/.mc/journal") for p in root.glob(d)
                     if not p.is_symlink() and p.is_dir())]
    return all(os.access(p, os.R_OK | os.X_OK) for p in folders)


# ── Today's copy of the same sessions (``chat_core/handover.py``) ────────


class OldCopies(dict[str, Path]):
    """Native session id -> today's copy, and who reads it."""

    adapter: Any = None
    root: Path | None = None


async def old_copies(agent: Any) -> OldCopies:
    from app.services import sealed_chat_mirror
    from app.services.chat_record_import import session_files

    agent = agent_snapshot(agent)
    await sealed_chat_mirror.refresh(agent)
    adapter = adapter_for(agent)

    def look() -> OldCopies:
        root = adapter.resolve_transcript_dir(agent)
        found = OldCopies({
            adapter.session_id_for(p): p for p in session_files(adapter, root)
            if not linked_below(root, p) and adapter.transcript_allowed(agent, p)
        } if root is not None else {})
        found.adapter = adapter
        found.root = root
        return found

    return await asyncio.to_thread(look)


async def read_to_end(agent_id: uuid.UUID, chat_id: uuid.UUID) -> None:
    """Takes over what the journals of a chat hold now, without waiting for
    the ingester. Both may read at once: whoever is second writes nothing."""
    from app.models.agent import Agent
    from app.services.chat_core import ingest

    async with database.async_session_maker() as db:
        agent = agent_snapshot(await db.get(Agent, agent_id))
    for source in await asyncio.to_thread(_journals_of, agent):
        async with database.async_session_maker() as db:
            if await source.bind(db) != chat_id:
                continue
        try:
            while await ingest.ingest(source):
                pass
        except (ingest.NotNow, FileNotFoundError):
            pass  # the comparison says that it is not read


async def cut_of(agent_id: uuid.UUID, native: str) -> Cut:
    from app.models.agent import Agent

    async with database.async_session_maker() as db:
        agent = agent_snapshot(await db.get(Agent, agent_id))
    for source in await asyncio.to_thread(_journals_of, agent):
        if source.native_session_id == native:
            return await source.cut()
    raise CutUnknown("its journal is not there")


async def _cut(agent: Any, journal: Path, root: Path | None = None) -> Cut:
    """What today's copy held when the journal began. The journal's first line
    says how long it was; the events up to there have the keys today's
    writers gave them, because a key only depends on what stands before it."""
    copies = await old_copies(agent)
    copy = copies.get(journal.stem)
    copy_root = copies.root or (copy.parent if copy is not None else None)

    def look() -> Cut:
        try:
            with open_below(root or journal.parent, journal) as fh:
                first = _parse(fh.readline(1024 * 1024)) or {}
        except OSError as exc:
            raise CutUnknown(f"its journal cannot be read ({type(exc).__name__})") from exc
        if first.get("type") != "opened" or "copy" not in first:
            raise CutUnknown("its journal does not begin with its first line")
        if copy is None:
            return Cut()
        size = first["copy"].get("bytes") if isinstance(first["copy"], dict) else None
        named = first["copy"].get("file") if isinstance(first["copy"], dict) else None
        # The agent's own file stands for a copy that is gone, or a new copy
        # was begun: its entries have other ids, or other places.
        same = not (isinstance(named, str) and named != copy.name or is_own_file(copies.adapter, copy))
        if first["copy"] is not None and (not isinstance(size, int) or isinstance(size, bool)):
            raise CutUnknown("its journal does not say how long today's copy was")
        try:
            if size is None:
                raise CutUnknown("its journal says that today's copy was not there, and it is")
            st = os.lstat(copy)
            if not stat.S_ISREG(st.st_mode):
                raise CutUnknown("today's copy is not a regular file")
            if st.st_size < size:
                raise CutUnknown("today's copy is shorter than it was when the journal began")
            now = st.st_size
            return Cut(_keys_of(agent, copy, size, copy_root), _keys_of(agent, copy, now, copy_root),
                       parse_ts(first.get("at")), now, same)
        except OSError as exc:
            raise CutUnknown(f"today's copy cannot be read ({type(exc).__name__})") from exc

    return await asyncio.to_thread(look)


def _keys_of(agent: Any, copy: Path, size: int | None = None, root: Path | None = None) -> frozenset[str]:
    """The keys the import gives the events of the copy, or of its beginning."""
    if size is None:
        return frozenset(k for k, _ in imported_items(agent, adapter_for(agent), copy, root=root)[0])
    with tempfile.TemporaryDirectory(prefix="chat-cut-") as folder:
        part = Path(folder) / copy.name
        with open_below(root or copy.parent, copy) as src, open(part, "wb") as dst:
            dst.write(src.read(size))
        return _keys_of(agent, part)


async def open_files_for(db: AsyncSession, wanted: list[tuple[uuid.UUID, uuid.UUID, str]]) -> dict[uuid.UUID, OpenFile]:
    """The open files of many chats at once: ``(chat id, agent id, native
    session id[, place id])`` in, ``chat id`` -> file out. An agent's journals are listed
    once, however many of its chats are asked for; a chat whose file cannot be
    found is left out, and one agent that cannot be looked at never hides the
    others."""
    from app.models.agent import Agent
    from app.models.chat_record import Chat
    from app.services.chat_place import program_for

    by_agent: dict[Any, list[tuple[uuid.UUID, str]]] = {}
    in_places: dict[uuid.UUID, str] = {}
    for chat_id, agent_id, native, *place in wanted:
        if place and place[0] is not None:
            in_places[chat_id] = native  # its own place's files, never its agent's (ADR-121)
        else:
            by_agent.setdefault(agent_id, []).append((chat_id, native))
    if not by_agent and not in_places:
        return {}
    agents: dict[Any, Any] = {a.id: agent_snapshot(a) for a in (await db.exec(
        select(Agent).where(Agent.id.in_(list(by_agent))))).all()} if by_agent else {}
    if in_places:
        for chat in (await db.exec(select(Chat).where(Chat.id.in_(list(in_places)), Chat.place_id.is_not(None)))).all():
            key = ("place", chat.place_id)
            agents[key] = agent_snapshot(program_for(chat))
            by_agent[key] = [(chat.id, in_places[chat.id])]

    def look() -> dict[uuid.UUID, OpenFile]:
        found: dict[uuid.UUID, OpenFile] = {}
        for agent_id, chats in by_agent.items():
            if agent_id not in agents:
                continue
            try:
                agent = agents[agent_id]
                adapter = adapter_for(agent)
                root = adapter.resolve_transcript_dir(agent) if adapter.journal_file is not None else None
                if root is None:
                    continue
            except Exception:  # noqa: BLE001 — one agent never hides the others
                logger.warning("open files of agent %s: not found", agent_id, exc_info=True)
                continue
            for chat_id, native in chats:
                try:
                    if not re.fullmatch(chat_record.NATIVE_ID_PATTERN, native):
                        continue
                    path = adapter.journal_file(root, native)
                    if path is None or linked_below(root, path) or not adapter.transcript_allowed(agent, path):
                        continue
                    found[chat_id] = OpenFile(path.with_name(f"{native}.open.json"), _source(agent, path).prepare, root=root)
                except Exception:  # noqa: BLE001 — one chat never hides the others
                    logger.warning("open file of chat %s: not found", chat_id, exc_info=True)
        return found

    return await asyncio.to_thread(look)
