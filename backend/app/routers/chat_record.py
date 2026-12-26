"""Endpoints of MC's chat record (ADR-103) and its chats (S2).

Reads: signed-in users (role viewer or higher). Writes (S2 — a further chat
on an agent's harness, rename/archive, pin the native session, the resume
plan, delete / restore, clear / unclear): admins, the same role the agent chat's input routes need. The
harness side (omp bridge after ACP ``session/new``, the Claude start
script) holds an agent token, not a user JWT: ``/agent/me/chats/…`` are the
pin and resume twins for it, scope ``chat:write`` for the pin, and only the
calling agent's own chats exist there. A chat's place (ADR-121 §5) calls
them with a place token, which reaches only its own chat and no other route.
The privacy gate of the transcript adapters (``transcript_allowed``) runs when an event is WRITTEN
(importer, live sink); what is in the record stays readable here. While ``CHAT_RECORD_ENABLED`` is off every route
answers 404 ``{"reason": "chat_record_disabled"}`` — the record does not exist
for the product until the flag is on. The two lists (``GET /chats``,
``GET /search``) are the exception: they answer 200, empty, with
``enabled: false``, because the chat list asks on every page.
"""
from __future__ import annotations

import logging
import re
import uuid
from datetime import datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role
from app.config import settings
from app.models.chat_record import Chat
from app.database import get_session, release_session
from app.scopes import Scope, require_agent_or_place, require_place
from app.services import (
    chat_journals,
    chat_record,
    chat_record_search,
    chat_switch,
    chat_turn_state,
    reference_cleanup,
)
from app.services.chat_core import read as core_read
from app.services.chat_record_import import agent_snapshot
from app.utils import utcnow

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/chat-record", tags=["chat-record"])

#: An event kind as the record stores it (``chat_events.kind``, 40 chars).
_KIND_RE = re.compile(r"[a-z][a-z_]{0,39}")
_MAX_KINDS = 10


def _require_enabled() -> None:
    if not chat_record.enabled():
        raise HTTPException(status_code=404, detail={"reason": "chat_record_disabled"})


def _raise(exc: chat_record.ChatRecordError) -> None:
    raise HTTPException(status_code=exc.status, detail={"reason": exc.reason}) from exc


class CreateChatBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    agent_id: uuid.UUID = Field(alias="agentId")
    title: str | None = Field(default=None, max_length=200)
    #: The chat belongs to the chat core from its first message (ADR-117).
    core: bool = False
    #: An id the client made itself. Asking again with it (the answer was lost)
    #: gives the chat that exists, never a second one.
    id: uuid.UUID | None = None


class UpdateChatBody(BaseModel):
    title: str | None = Field(default=None, max_length=200)
    archived: bool | None = None
    pinned: bool | None = None


class PinBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    native_session_id: str = Field(alias="nativeSessionId", pattern=chat_record.NATIVE_ID_PATTERN)


@router.get("/chats")
async def list_record_chats(
    limit: int = Query(100, ge=1, le=500),
    agent_id: uuid.UUID | None = Query(None, alias="agentId"),
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """The chat list from the record, newest activity first; ``agentId``
    = only the chats on that agent's harness. Flag off: 200, an empty list
    and ``enabled: false`` — the list sits on every page, and "off" is a
    state, not a missing page (a 404 here was a red console line per load)."""
    from app.services.acp_chat_chats import further_chat_harnesses

    if not chat_record.enabled():
        return {"chats": [], "enabled": False, "furtherChatHarnesses": [], "coreOn": False}
    chats = await chat_record.list_chats(session, current_user, limit=limit, agent_id=agent_id)
    # The harnesses whose further chats the list shows (ADR-106) — from the
    # registry, so the client keeps no harness constant of its own.
    # ``coreOn``: a chat can begin in the chat core (``core`` in the POST).
    return {"chats": chats, "enabled": True, "furtherChatHarnesses": further_chat_harnesses(),
            "coreOn": settings.chat_core_mode == "on"}


@router.get("/chats/live")
async def list_live_chats(
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """What each chat of the signed-in person does right now, for the chat
    list: only the chats that work or wait, each with its step (``kind`` and,
    for a step on a file, the last part of its name) or ``null`` when no step
    is known. Same visibility as ``GET /chats``. Read only. Without the chat
    core, or with the record off, an empty list (200). This route stands
    before the ones with a chat id."""
    from app.services.chat_core import glance

    return {"chats": await glance.overview(session, current_user)}


@router.post("/chats", status_code=201)
async def create_record_chat(
    body: CreateChatBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """A further chat on the harness of an existing agent (S2). It gets its
    own native session; ``GET …/resume`` says how the harness starts it.

    ``core``: it belongs to the chat core from the start. Refused before
    there is a chat: 409 ``core_is_not_on``, 409 ``no_journal`` (the agent's
    program writes none, so the chat would stay empty), 503
    ``agent_unreachable`` (nobody could ask it).

    With places on (ADR-121), a chat of the core on a harness that runs in
    a place, with a runtime the guard can reach, gets a place of its own in
    the same transaction, and the agent's program is not asked. Every other
    chat is made as before, and ``place`` says why it has none."""
    _require_enabled()
    from app.models.agent import Agent

    # Read now: a rollback below expires every loaded row, these two included.
    owner_id = getattr(current_user, "id", None)
    agent = await session.get(Agent, body.agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail={"reason": "agent_not_found"})
    if body.id is not None:
        again = await _chat_made_with(session, owner_id, body.agent_id, body.id)
        if again is not None:
            return await _made_before(session, again, body)
    why_not = await _why_no_place(session, agent, body)
    if body.core and why_not is not None:
        if settings.chat_core_mode != "on":
            raise HTTPException(status_code=409, detail={"reason": "core_is_not_on"})
        asked = agent_snapshot(agent)
        # The program can take seconds to answer: no connection is held.
        await release_session(session, route="/chat-record/chats")
        try:
            await chat_journals.writes_one(asked)
        except chat_journals.NoJournal as exc:
            raise HTTPException(status_code=409 if exc.reason == "no_journal" else 503, detail={"reason": exc.reason}) from exc
        agent = await session.get(Agent, body.agent_id)
        if agent is None:
            raise HTTPException(status_code=404, detail={"reason": "agent_not_found"})
    try:
        chat = await chat_record.create_chat(session, current_user, agent, title=body.title, core=body.core, chat_id=body.id,
                                             place=why_not is None)
        await session.commit()
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    except IntegrityError:
        # Two asks with the same id at once: the other one made it. Its place
        # row goes with this transaction: never half a place.
        await session.rollback()
        again = await _chat_made_with(session, owner_id, body.agent_id, body.id) if body.id else None
        if again is None:
            raise
        return await _made_before(session, again, body)
    return _with_place(await chat_record.chat_view(session, chat), body, why_not is None, why_not)


async def _why_no_place(session: AsyncSession, agent: Any, body: CreateChatBody) -> str | None:
    """Why the chat ``body`` asks for gets no place of its own (``None``: it
    gets one). ``not_asked``: places or the core are off, or it is no chat
    of the core."""
    if not (body.core and settings.places_per_chat and settings.chat_core_mode == "on"):
        return "not_asked"
    from app.services.places import no_place_for

    return await no_place_for(session, agent)


async def _made_before(session: AsyncSession, chat: Any, body: CreateChatBody) -> dict:
    """The answer for a chat made by an earlier ask with the same id (a
    repeat, or the other side of a race): the same as that ask heard, the
    reason it has no place included. MC does not keep the reason, so it is
    asked again: the same, unless the agent changed in between."""
    from app.models.agent import Agent

    own, why_not = chat.place_id is not None, None
    if not own:
        # Read again: after the rollback of a lost race every loaded row is expired.
        agent = await session.get(Agent, body.agent_id)
        why_not = await _why_no_place(session, agent, body) if agent is not None else None
    return _with_place(await chat_record.chat_view(session, chat), body, own, None if own else why_not)


def _with_place(view: dict, body: CreateChatBody, own: bool, why_not: str | None = None) -> dict:
    """Beside a new chat of the core while places are on: whether it has a
    place of its own, and if not, why. With places off the answer is the
    one of before, field for field."""
    if not (body.core and settings.places_per_chat):
        return view
    return {**view, "place": {"own": own, **({"why": why_not} if not own and why_not else {})}}


async def _chat_made_with(session: AsyncSession, owner_id: uuid.UUID | None, agent_id: uuid.UUID, chat_id: uuid.UUID):
    """The chat this person made earlier with this id for this agent; ``None``
    when there is none. An id that is another's: 409 ``id_taken``."""
    existing = await session.get(Chat, chat_id)
    if existing is None:
        return None
    if existing.legacy_agent_id != agent_id or existing.deleted_at is not None or (existing.owner_user_id not in (None, owner_id)):
        raise HTTPException(status_code=409, detail={"reason": "id_taken"})
    return existing


@router.get("/search")
async def search_record(
    q: str = Query(..., min_length=2, max_length=200),
    limit: int = Query(50, ge=1, le=200),
    agent_id: uuid.UUID | None = Query(None, alias="agentId"),
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """Search the user's and the assistant's messages in every chat the user
    can see: every word matches a word start, one best hit per chat (event to
    jump to + snippet), exact before word start before inside a word, then
    newest. ``limit`` counts chats; ``agentId`` narrows to one agent.
    ``highlight`` is in UTF-16 units (JS string indices); ``truncated: true``
    means the candidate cap was hit and older hits may be missing.
    Flag off: 200, no hits, ``enabled: false`` (same rule as the list)."""
    if not chat_record.enabled():
        return {"hits": [], "enabled": False}
    res = await chat_record_search.search(
        session, current_user, q, limit=limit, agent_id=agent_id, with_meta=True
    )
    return {**res, "enabled": True}


@router.get("/chats/{chat_id}/history")
async def get_record_history(
    chat_id: uuid.UUID,
    limit: int = Query(200, ge=1, le=1000),
    before: uuid.UUID | None = Query(None),
    kind: list[str] | None = Query(None),
    session_id: uuid.UUID | None = Query(None, alias="sessionId"),
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """One page of a chat's record across all its sessions, oldest first;
    ``before`` = an event id for backward paging; ``kind`` (repeatable) =
    only events of these kinds, e.g. ``kind=switch`` for every switch card
    of the chat, however old; ``sessionId`` = only that session of the chat
    (an earlier lead session, read-only, ADR-106) — 404 ``session_not_found``
    when it is not one of this chat's sessions."""
    _require_enabled()
    kinds = kind or []
    if len(kinds) > _MAX_KINDS or any(not _KIND_RE.fullmatch(k) for k in kinds):
        raise HTTPException(status_code=422, detail={"reason": "bad_kind"})
    chat = await chat_record.get_chat(session, current_user, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    if session_id is not None:
        from app.models.chat_record import ChatSession

        row = await session.get(ChatSession, session_id)
        if row is None or row.chat_id != chat.id:
            raise HTTPException(status_code=404, detail={"reason": "session_not_found"})
    if before is None and not kinds and session_id is None:
        if chat.legacy_agent_id is not None and chat.place_id is None:
            # A sealed place's sessions live in its own volume: copy them
            # over before the follow reads them (ADR-110 7a).
            from app.models.agent import Agent
            from app.services import sealed_chat_mirror

            await sealed_chat_mirror.refresh(await session.get(Agent, chat.legacy_agent_id))
        # The view of a further chat polls this page: keep the chat live in
        # the record while it is looked at (a restart or a quiet stretch
        # ends the follow a send started).
        from app.services.acp_chat_chats import follow_viewed_chat

        await follow_viewed_chat(session, chat)
    history = await chat_record.chat_history(
        session, chat.id, limit=limit, before=before, kinds=kinds, session_id=session_id
    )
    view = await chat_record.chat_view(session, chat)
    history["chat"] = {
        "id": str(chat.id),
        "title": view["title"],
        "harness": chat.harness,
        # The pick, else the runtime's current model (follow_models).
        "model": view["model"],
        "modelPinned": view["modelPinned"],
        "paused": view["paused"],
    }
    states = await chat_turn_state.turn_states(session, [chat])
    chat_turn_state.with_state(history["chat"], states.get(chat.id))
    return history


@router.get("/chats/{chat_id}/stream")
async def stream_record_chat(
    chat_id: uuid.UUID,
    request: Request,
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """SSE of a FURTHER chat's live answer (``chat_live``): the volatile
    ``preview`` / ``tool_output`` events the agent's own chat gets from its
    tailer, read from this chat's own session with the same reader. The
    permanent rows stay on ``/history``. 404 for a chat that is not there,
    archived, or the agent's own chat (that one streams on the agent's
    ``/chat/stream``)."""
    _require_enabled()
    chat = await chat_record.get_chat(session, current_user, chat_id)
    # A chat with a place of its own streams on the core's stream only (its journal, ADR-121).
    if (chat is None or chat.archived_at is not None or chat.agent_default or chat.legacy_agent_id is None
            or chat.place_id is not None):
        raise HTTPException(status_code=404, detail="Chat not found")
    from app.models.agent import Agent

    agent = await session.get(Agent, chat.legacy_agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    from app.services.chat_record_import import agent_snapshot

    snap = agent_snapshot(agent)
    from app.services import sealed_chat_mirror

    if sealed_chat_mirror.is_sealed_place(agent):
        sealed_chat_mirror.touch(agent.slug)  # copied often while it is watched
    # Same rule as the agent's stream: no DB connection held for the
    # stream's lifetime (pool exhaustion incident 2026-09-14).
    await release_session(session, route=request.url.path)

    from app.redis_client import RedisKeys
    from app.services.chat_live import LIVE
    from app.services.sse import _sse_generator, sse_response

    key = str(chat.id)
    owner = chat.owner_user_id
    channel = RedisKeys.chat_live_channel(key)

    async def _generator():
        await LIVE.acquire(key, snap, owner)
        try:
            async for frame in _sse_generator([channel]):
                yield frame
        finally:
            await LIVE.release(key)

    return sse_response(_generator())


@router.get("/chats/{chat_id}/entries")
async def get_chat_entries(
    chat_id: uuid.UUID,
    after_rev: str | None = Query(None, max_length=40),
    before: uuid.UUID | None = Query(None),
    limit: int = Query(200, ge=1, le=1000),
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """The chat's entries, two ways (ADR-117 §7):

    * without ``after_rev``: the newest page, or the page right before entry
      ``before``, oldest first by ``(ts, seq)``. ``hasMore`` = older ones
      exist;
    * with ``after_rev``: what changed since that rev, in ``rev`` order.
      ``hasMore`` = ask again with the returned ``rev``. ``reload: true`` =
      that rev cannot be caught up from (entries were cleared, removed or
      moved, or the rev is unknown here): drop everything and load the
      newest page.

    ``rev`` is what the client holds afterwards, for the next ``after_rev``
    or for ``…/events``. An older page does not change what the client holds:
    it keeps its own rev, and reloads when ``resetRev`` is above it. A client
    takes over a ``rev`` only together with the entries that came with it: a
    load that broke off leaves it with nothing. The same entry may arrive
    twice; the one with the higher ``rev`` wins. A changed entry older than
    the oldest one loaded can be left out while ``hasMore``: it comes with
    its page. Same access as ``…/history``."""
    _require_enabled()
    if after_rev is not None and before is not None:
        raise HTTPException(status_code=422, detail={"reason": "after_rev_or_before"})
    chat = await _open_chat(session, current_user, chat_id)
    if after_rev is not None:
        found = await core_read.changes_after(session, chat, core_read.parse_rev(after_rev), limit=limit)
        rows, has_more, rev, reload = found.entries, found.has_more, found.rev, found.reload
    else:
        rows, has_more = await core_read.page(session, chat.id, chat.cleared_at, limit=limit, before=before)
        rev, reload = core_read.current_rev(chat), False
    state = await core_read.state_of(session, chat, current_user)
    return {
        "entries": [core_read.entry_out(e) for e in rows],
        "rev": rev,
        "resetRev": chat.reset_rev,
        "hasMore": has_more,
        "reload": reload,
        "state": state,
    }


#: What a browser shows by itself without running anything in it. Everything
#: else (svg and html above all) is only ever a download.
_SHOWN = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


@router.get("/chats/{chat_id}/attachments/{attachment_id}")
async def get_chat_attachment(
    chat_id: uuid.UUID,
    attachment_id: uuid.UUID,
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """A file of one of this chat's messages. Same access as ``…/entries``;
    404 ``attachment_unknown`` for every other file, known or not."""
    from app.services import chat_attachments

    _require_enabled()
    chat = await _open_chat(session, current_user, chat_id)
    found = await chat_attachments.file_of(session, chat, attachment_id)
    if found is None:
        raise HTTPException(status_code=404, detail={"reason": "attachment_unknown"})
    path, ref = found
    shown = ref.mime in _SHOWN
    return FileResponse(
        path,
        media_type=ref.mime if shown else "application/octet-stream",
        filename=ref.original_name,
        content_disposition_type="inline" if shown else "attachment",
        headers={
            "Cache-Control": "private, no-store",
            "X-Content-Type-Options": "nosniff",
            "Content-Security-Policy": "default-src 'none'; sandbox",
        },
    )


@router.get("/chats/{chat_id}/events")
async def stream_chat_events(
    chat_id: uuid.UUID,
    request: Request,
    after_rev: str | None = Query(None, max_length=40),
    last_event_id: str | None = Header(None, alias="Last-Event-ID"),
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """The one live stream of a chat (SSE; frames: ``chat_core/stream.py``).
    It starts after the rev the client holds: ``Last-Event-ID`` (a browser
    sends it by itself when it reconnects), else ``after_rev`` from
    ``…/entries``. Neither, or one this chat never gave out: one ``reload``
    frame. Works for every chat, the agent's own one too. Same access as
    ``…/history``, checked again at every look into the database."""
    _require_enabled()
    chat = await _open_chat(session, current_user, chat_id)
    # No DB connection held for the stream's lifetime (pool exhaustion
    # incident 2026-09-14); the stream opens its own for each look.
    await release_session(session, route=request.url.path)

    from app.services.chat_core import stream
    from app.services.sse import sse_response

    rev = core_read.parse_rev(last_event_id if last_event_id is not None else after_rev)
    return sse_response(stream.frames(current_user, chat, rev))


@router.get("/core/compare")
async def compare_chat_core(
    hours: float = Query(48, gt=0, le=24 * 31),
    chat_id: uuid.UUID | None = Query(None, alias="chatId"),
    format: str = Query("json", pattern="^(json|text)$"),
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Is the chat core's record as good as today's? (ADR-117, for the switch
    of ``CHAT_CORE_MODE``.) Compares every session that changed in the last
    ``hours``; ``format=text`` is the report for reading. Reads files and
    both records, writes nothing; one at a time, else 409. Admins only: it
    quotes from every chat."""
    _require_enabled()
    await release_session(session)  # it can take a while
    from app.services import chat_compare

    try:
        report = await chat_compare.compare_all(since=utcnow() - timedelta(hours=hours), chat_id=chat_id)
    except chat_compare.Busy as exc:
        raise HTTPException(status_code=409, detail={"reason": "comparison_running"}) from exc
    if format == "text":
        return PlainTextResponse(chat_compare.as_text(report))
    return chat_compare.as_dict(report)


@router.get("/chats/{chat_id}/sessions")
async def get_record_chat_sessions(
    chat_id: uuid.UUID,
    limit: int = Query(100, ge=1, le=500),
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """The sessions of a chat, newest start first — read only (ADR-106: the
    lead's earlier sessions are a view over the rows its main chat already
    has, not chats of their own). Per session: start, last activity, events
    after the clear point, the first user line shortened, ``current``.
    Open one with ``GET …/history?sessionId=``."""
    _require_enabled()
    chat = await chat_record.get_chat(session, current_user, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    sessions = await chat_record.session_summaries(session, chat, limit=limit)
    return {
        "chat": {"id": str(chat.id), "title": chat.title, "agentDefault": chat.agent_default},
        "sessions": sessions,
    }


async def _open_chat(session: AsyncSession, user, chat_id: uuid.UUID):
    """The same for the clients of the chat core: their 404 has a code
    (``docs/specs/chat-commands.md``)."""
    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail={"reason": "chat_gone"})
    return chat


async def _visible_chat(session: AsyncSession, user, chat_id: uuid.UUID):
    chat = await chat_record.get_chat(session, user, chat_id)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return chat


@router.patch("/chats/{chat_id}")
async def update_record_chat(
    chat_id: uuid.UUID,
    body: UpdateChatBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Rename, archive / unarchive or pin a chat. An agent's default chat
    cannot be archived (409 ``default_chat``)."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    try:
        await chat_record.update_chat(
            session, chat, title=body.title, archived=body.archived, pinned=body.pinned
        )
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    await session.commit()
    return await chat_record.chat_view(session, chat)


@router.delete("/chats/{chat_id}")
async def delete_record_chat(
    chat_id: uuid.UUID,
    purge: bool = Query(False),
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Deletes a chat from the chat list: soft delete (hidden from list,
    search and history; ``POST …/restore`` undoes it until the purge, 30
    days later). ``purge=true`` on a chat already deleted removes its record
    at once (not offered in the UI); on a chat not deleted it is 409
    ``not_deleted``. The agent's default chat: 409 ``default_chat``. The
    harness's own transcript files are never touched. A chat with a place of
    its own (ADR-121): the delete turns its place off, files and folders stay
    for a restore; the purge takes the place with its token, files and
    pictures (MC's round finishes either when it broke off)."""
    _require_enabled()
    chat = await chat_record.get_chat(session, current_user, chat_id, include_deleted=True)
    if chat is None or chat.purged_at is not None:
        raise HTTPException(status_code=404, detail="Chat not found")
    try:
        if purge:
            place_id = chat.place_id
            await chat_record.purge_chat(session, chat)
            await session.commit()
            await reference_cleanup.remove_files(session)
            if place_id is not None:
                from app.services import chat_messages

                # After the commit: one that breaks off is finished by MC's round.
                await chat_messages.delete_place(place_id)
            return {"id": str(chat_id), "purged": True}
        ending = chat.deleted_at is None and chat.place_id is not None
        if chat.deleted_at is None and not chat.agent_default and chat.place_id is None:
            await _stop_chat_process(session, chat)
        await chat_record.delete_chat(session, chat)
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    await session.commit()
    if ending:
        from app.services import chat_messages

        # After the commit: it asks under the place's lock whether the chat is
        # still deleted, and one that breaks off is finished by MC's round.
        await chat_messages.end_place_of_deleted(chat)
    return await chat_record.chat_view(session, chat)


async def _close_claude_chat(agent, chat) -> None:
    from app.services import claude_chat_runner

    await claude_chat_runner.close_chat(agent.slug, str(chat.id))


async def _stop_omp_chat(agent, chat) -> None:
    from app.services import acp_chat_transport

    transport = acp_chat_transport.transport_for(agent, chat_id=str(chat.id))
    await transport.queue_clear()
    await transport.cancel()


def _chat_stoppers() -> dict:
    """Per chat harness: (can this agent run such a chat?, how to stop it).
    The same per-harness rule ``acp_chat_chats`` routes a message by — a
    lookup, not a harness-name comparison (PRINCIPLES §3.4)."""
    from app.services import acp_chat_chats

    return {
        "claude": (acp_chat_chats.claude_chats_supported, _close_claude_chat),
        "omp": (acp_chat_chats.further_chats_supported, _stop_omp_chat),
    }


async def _stop_chat_process(session: AsyncSession, chat) -> None:
    """A deleted chat must not keep working where nobody can see it: a
    Claude chat's window closes (its turn ends and it frees its slot of
    ``MAX_WORKING_CHATS``), an omp chat's queue is cleared and its running
    prompt cancelled on the agent's chat daemon. The session files stay, so
    a restore resumes the chat. Best effort: a container that cannot be
    reached runs nothing, so the delete goes through either way. A chat
    with a place of its own is not stopped here: its place goes off after
    the delete's commit (:func:`chat_messages.end_place_of_deleted`)."""
    from app.services.chat_place import program_of

    supported, stop = _chat_stoppers().get(chat.harness or "", (None, None))
    if stop is None or not chat.legacy_agent_id:
        return
    agent = await program_of(session, chat)
    if agent is None or not getattr(agent, "slug", None) or not supported(agent):
        return
    try:
        await stop(agent, chat)
    except Exception:  # noqa: BLE001 — never blocks the delete (see above)
        logger.warning("chat record: could not stop chat %s before its delete", chat.id, exc_info=True)


@router.post("/chats/{chat_id}/restore")
async def restore_record_chat(
    chat_id: uuid.UUID,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Undo of a delete, until the purge. 409 ``not_deleted`` on a chat that
    is not deleted, 410 ``purged`` once its record is gone."""
    _require_enabled()
    chat = await chat_record.get_chat(session, current_user, chat_id, include_deleted=True)
    if chat is None:
        raise HTTPException(status_code=404, detail="Chat not found")
    try:
        await chat_record.restore_chat(session, chat)
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    await session.commit()
    return await chat_record.chat_view(session, chat)


class UnclearBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    #: The clear point before this clear (the clear's ``previousClearedAt``);
    #: ``None`` = the chat was never cleared before.
    previous_cleared_at: datetime | None = Field(default=None, alias="previousClearedAt")
    #: The clear point this undo belongs to (the clear's own ``clearedAt``).
    #: When a later clear has replaced it: 409 ``superseded``, nothing changes.
    #: Optional for older clients (then the undo applies to whatever is current).
    cleared_at: datetime | None = Field(default=None, alias="clearedAt")


@router.post("/chats/{chat_id}/clear")
async def clear_record_chat(
    chat_id: uuid.UUID,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Clears a chat's history ("Verlauf leeren" — an agent's main chat
    cannot be deleted): the chat stays in the list, list / history / search
    show only what comes after now. ``POST …/unclear`` with the returned
    ``previousClearedAt`` undoes it; the purge removes the hidden events 30
    days later. Does not touch the agent: no transcript file, no memory, no
    restart. A chat that is working right now: 409 ``busy``."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    states = await chat_turn_state.turn_states(session, [chat])
    if (states.get(chat.id) or {}).get("state") == chat_turn_state.TURN_BUSY:
        raise HTTPException(status_code=409, detail={"reason": "busy"})
    try:
        previous = await chat_record.clear_chat(session, chat)
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    await session.commit()
    return {**await chat_record.chat_view(session, chat), "previousClearedAt": previous.isoformat() if previous else None}


@router.post("/chats/{chat_id}/unclear")
async def unclear_record_chat(
    chat_id: uuid.UUID,
    body: UnclearBody | None = None,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Undo of a clear: the clear point goes back to ``previousClearedAt``.
    With ``clearedAt`` (the clear this undo belongs to) a clear that a later
    one replaced is refused: 409 ``superseded``. 409 ``not_cleared``, 422
    ``bad_previous``, 410 ``purged`` after the purge window."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    try:
        await chat_record.unclear_chat(
            session,
            chat,
            body.previous_cleared_at if body else None,
            expected=body.cleared_at if body else None,
        )
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    await session.commit()
    return await chat_record.chat_view(session, chat)


@router.put("/chats/{chat_id}/native-session")
async def pin_record_chat_session(
    chat_id: uuid.UUID,
    body: PinBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Binds the chat to its native session (omp: the id ACP ``session/new``
    returned). Same id again = no-op; another id = 409 ``already_pinned``;
    an id another chat of the agent holds = 409 ``pinned_by_other_chat``."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    try:
        moved = await chat_record.pin_native_session(session, chat, body.native_session_id)
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    await session.commit()
    return {**await chat_record.chat_view(session, chat), "movedEvents": moved}


class SwitchBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    harness: str = Field(max_length=40)
    runtime_id: uuid.UUID | None = Field(default=None, alias="runtimeId")
    #: The service's rule (no whitespace or control characters); empty = keep.
    model: str | None = Field(default=None, max_length=200, pattern="^$|" + chat_switch.MODEL_PATTERN)
    #: Only needed while a turn runs (409 ``turn_running`` lists the options).
    mode: str | None = Field(default=None, max_length=40)


class SwitchBackBody(BaseModel):
    mode: str | None = Field(default=None, max_length=40)


class SwitchErrorBody(BaseModel):
    code: str = Field(max_length=40)
    detail: str | None = Field(default=None, max_length=2000)


class SwitchResultBody(BaseModel):
    model_config = ConfigDict(populate_by_name=True)

    status: str = Field(pattern=r"^(done|failed)$")
    native_session_id: str | None = Field(
        default=None, alias="nativeSessionId", pattern=chat_record.NATIVE_ID_PATTERN
    )
    #: The harness resumed the session natively (omp ``session/load``) and
    #: did not need the package.
    native_resume: bool = Field(default=False, alias="nativeResume")
    real_tokens: int | None = Field(default=None, alias="realTokens", ge=0)
    error: SwitchErrorBody | None = None


def _raise_switch(exc: chat_switch.SwitchError) -> None:
    raise HTTPException(status_code=exc.status, detail=exc.detail()) from exc


@router.post("/chats/{chat_id}/switch")
async def switch_record_chat(
    chat_id: uuid.UUID,
    body: SwitchBody,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Moves the chat to another pair (ADR-105). Model only: the running
    session changes model, the pair is written when the next answer comes
    from it. Other runtime or harness: the switch row is written first, then
    the harness side starts the new session with the handoff package and
    reports back. Refusals: 400 ``pair_incompatible`` / ``no_change``, 409
    ``turn_running`` (with ``options``) / ``switch_pending`` /
    ``default_chat_follows_agent``, 423 ``box_locked``."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    try:
        return await chat_switch.request_switch(
            session, current_user, chat,
            harness=body.harness, runtime_id=body.runtime_id, model=body.model, mode=body.mode,
        )
    except chat_switch.SwitchError as exc:
        _raise_switch(exc)


@router.post("/chats/{chat_id}/switch-back")
async def switch_back_record_chat(
    chat_id: uuid.UUID,
    body: SwitchBackBody | None = None,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """Back to the pair before the last switch, resuming that session."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    try:
        return await chat_switch.switch_back(session, current_user, chat, mode=body.mode if body else None)
    except chat_switch.SwitchError as exc:
        _raise_switch(exc)


@router.get("/chats/{chat_id}/switch/{event_id}")
async def get_record_chat_switch(
    chat_id: uuid.UUID,
    event_id: uuid.UUID,
    current_user=Depends(require_role(Role.VIEWER)),
    session: AsyncSession = Depends(get_session),
):
    """One switch with its state and package text (the switch card)."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    try:
        return await chat_switch.get_switch(session, chat, event_id)
    except chat_switch.SwitchError as exc:
        _raise_switch(exc)


@router.get("/chats/{chat_id}/resume")
async def get_record_chat_resume(
    chat_id: uuid.UUID,
    current_user=Depends(require_role(Role.ADMIN)),
    session: AsyncSession = Depends(get_session),
):
    """How the harness puts this chat's own session in front of the model:
    ``start`` (Claude ``--session-id``, ACP ``session/new``) or ``resume``
    (Claude ``--resume``, ACP ``session/load``). Data only; starts nothing."""
    _require_enabled()
    chat = await _visible_chat(session, current_user, chat_id)
    return await chat_record.resume_plan(session, chat)


# ── Harness side (agent token) ───────────────────────────────────────────


async def _own_chat(session: AsyncSession, caller, chat_id: uuid.UUID):
    """A chat on the calling agent's harness — any other chat is 404, so an
    agent cannot probe or move another agent's record. A place token
    (ADR-121 §5) owns only the one chat whose ``place_id`` is its place,
    whatever the path says; the agent rule does not apply to it, and no agent
    owns a chat that has a place, even the one it was begun on. Deleted
    chats are gone for both, archived ones stay, as for agents before."""
    from app.models.chat_place import ChatPlace
    from app.models.chat_record import Chat

    chat = await session.get(Chat, chat_id)
    if isinstance(caller, ChatPlace):
        owner_ok = chat is not None and chat.place_id == caller.id
    else:
        # A chat with a place of its own is its place's, never its agent's.
        owner_ok = chat is not None and chat.legacy_agent_id == caller.id and chat.place_id is None
    if not owner_ok or chat.deleted_at is not None:
        raise HTTPException(status_code=404, detail="Chat not found")
    return chat


@router.put("/agent/me/chats/{chat_id}/native-session")
async def agent_pin_chat_session(
    chat_id: uuid.UUID,
    body: PinBody,
    agent=Depends(require_agent_or_place(Scope.CHAT_WRITE, Scope.CHAT_SESSION)),
    session: AsyncSession = Depends(get_session),
):
    """The harness reports the native session it opened for this chat (omp:
    the id ACP ``session/new`` returned). Same rules as the admin route."""
    _require_enabled()
    chat = await _own_chat(session, agent, chat_id)
    try:
        moved = await chat_record.pin_native_session(session, chat, body.native_session_id)
    except chat_record.ChatRecordError as exc:
        _raise(exc)
    await session.commit()
    return {**await chat_record.chat_view(session, chat), "movedEvents": moved}


@router.get("/agent/me/chats/{chat_id}/resume")
async def agent_chat_resume(
    chat_id: uuid.UUID,
    agent=Depends(require_agent_or_place()),
    session: AsyncSession = Depends(get_session),
):
    """How the harness puts this chat's own session in front of the model
    (same plan as the admin route). Data only; starts nothing."""
    _require_enabled()
    chat = await _own_chat(session, agent, chat_id)
    return await chat_record.resume_plan(session, chat)


@router.put("/agent/me/chats/{chat_id}/switch/{event_id}/result")
async def agent_report_switch_result(
    chat_id: uuid.UUID,
    event_id: uuid.UUID,
    body: SwitchResultBody,
    agent=Depends(require_agent_or_place(Scope.CHAT_WRITE, Scope.CHAT_SESSION)),
    session: AsyncSession = Depends(get_session),
):
    """The harness side reports how a restart ended: ``done`` once the new
    session answered (with its native id), or ``failed`` with a code. Only
    ``done`` changes the chat's pair and session."""
    _require_enabled()
    chat = await _own_chat(session, agent, chat_id)
    try:
        return await chat_switch.report_result(
            session, chat, event_id,
            status=body.status,
            native_session_id=body.native_session_id,
            native_resume=body.native_resume,
            error=body.error.model_dump() if body.error else None,
            real_tokens=body.real_tokens,
        )
    except chat_switch.SwitchError as exc:
        _raise_switch(exc)


# ── a place's own programs (ADR-121 §8, `mc install`) ────────────────────────


class InstallBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    packages: list[str] = Field(min_length=1, max_length=20)


def _places_on() -> None:
    if not settings.places_per_chat:
        raise HTTPException(status_code=409, detail={"code": "places_off"})


@router.post("/agent/me/place/install", status_code=202)
async def place_install_start(body: InstallBody, place=Depends(require_place())):
    """Install Debian packages in the calling place, as root, by MC. Answers
    at once; ``GET`` the same path for the result (an install takes minutes,
    longer than the guard gives one request)."""
    from app.services import place_install, places

    _places_on()
    try:
        return await places.manager().installs.start(place.id, body.packages)
    except place_install.InstallRefused as exc:
        status = 422 if exc.code in ("bad_name", "too_many", "none") else 409
        raise HTTPException(status_code=status, detail={"code": exc.code}) from None


@router.get("/agent/me/place/settings")
async def place_settings(place=Depends(require_place()), session: AsyncSession = Depends(get_session)):
    """What the calling place runs with, asked by its entrypoint at every
    start (ADR-121, P6 step 4): ``model`` (the chat's, else its runtime's),
    ``contextWindow``, ``maxTokens``, ``thinkingBudget`` (``null``: not set),
    ``modelInput`` (``text`` or ``text,image``: the model sees pictures).
    404 ``no_runtime`` when its chat has none. Also with places off: a start
    then never comes."""
    from app.services import places

    found = await places.settings_of(session, place.id)
    if found is None:
        raise HTTPException(status_code=404, detail={"code": "no_runtime"})
    # Kept: MC's round compares it with what the place should run with.
    await places.manager().told(place.id, found)
    return found


@router.get("/agent/me/place/install")
async def place_install_status(place=Depends(require_place())):
    """The calling place's last install: ``running``, ``done``, ``failed``,
    ``time_limit`` or ``ended`` (with ``reason``), its packages, duration and
    the end of apt's output."""
    from app.services import places

    _places_on()
    status = await places.manager().installs.status(place.id)
    if status is None:
        raise HTTPException(status_code=404, detail={"code": "no_install"})
    return status
