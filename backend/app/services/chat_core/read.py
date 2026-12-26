"""Reading a chat's entries: pages of its history, and what changed since.

The two orders never mix: a chat is shown and paged by ``(ts, seq)``, and
caught up by ``rev``. The contract behind :func:`changes_after` is written in
``write``. Callers check access first (``chat_record.get_chat``) and pass the
chat row they got, freshly loaded: its counters and its clear point come from
one statement and are older than the entries read here. That order matters:

* no entry newer than the counters is handed out as caught up, so a reader's
  rev never runs past a ``reset_rev`` it has not seen;
* what changes in between has a higher rev and comes with the next read.
"""
from __future__ import annotations

import asyncio
import logging
import re
import time
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import and_, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent, ChatSentMessage, ChatSession
from app.services.chat_core import home, state
from app.services.harness_compat import capabilities_for
from app.services.reference_ingest import MAX_BYTES

logger = logging.getLogger(__name__)

_REV = re.compile(r"[0-9]{1,18}")


def parse_rev(value: str | None) -> int | None:
    """The rev a client says it holds; ``None`` for anything that is none."""
    return int(value) if value is not None and _REV.fullmatch(value) else None


def current_rev(chat: Chat) -> int:
    """The rev of the chat's last change (0 = nothing written yet)."""
    return chat.next_rev - 1


def after_point(point: Any):
    """Events after ``point`` (a datetime or the ``chats.cleared_at``
    column). An event without its own time is placed by when it was stored."""
    return or_(
        ChatEvent.ts > point,
        and_(ChatEvent.ts.is_(None), ChatEvent.created_at > point),
    )


def entry_out(ev: ChatEvent) -> dict[str, Any]:
    """One entry on the wire. ``ts`` has a fixed width in UTC, so clients can
    sort by ``(ts, seq)`` as text; without a ``ts`` an entry sorts last."""
    ts = ev.ts
    if ts is not None:
        ts = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
    return {
        "id": str(ev.id),
        # The producer's name for it. A request is answered by it, and text
        # that is still growing carries the key its entry will have.
        "key": ev.source_key,
        "rev": ev.rev,
        "seq": ev.seq,
        "ts": _ts_text(ts),
        "sessionId": str(ev.session_id),
        "turn": ev.turn_id,
        "nativeRef": ev.native_ref,
        "event": ev.payload,
    }


def _ts_text(ts: datetime | None) -> str | None:
    return ts.isoformat(timespec="microseconds") if ts is not None else None


async def page(
    session: AsyncSession,
    chat_id: uuid.UUID,
    cleared_at: datetime | None,
    *,
    limit: int,
    before: uuid.UUID | None = None,
    kinds: Iterable[str] = (),
    session_id: uuid.UUID | None = None,
) -> tuple[list[ChatEvent], bool]:
    """The newest ``limit`` visible entries (oldest first), or the page right
    before entry ``before``, by ``(ts, seq)`` across all sessions; and whether
    older ones exist. An unknown ``before`` gives an empty page."""
    q = select(ChatEvent).where(ChatEvent.chat_id == chat_id)
    if session_id is not None:
        q = q.where(ChatEvent.session_id == session_id)
    if cleared_at is not None:
        q = q.where(after_point(cleared_at))
    kind_list = sorted(set(kinds))
    if kind_list:
        q = q.where(ChatEvent.kind.in_(kind_list))
    if before is not None:
        anchor = (
            await session.exec(select(ChatEvent).where(ChatEvent.chat_id == chat_id, ChatEvent.id == before))
        ).first()
        if anchor is None:
            return [], False
        if anchor.ts is None:
            q = q.where(and_(ChatEvent.ts.is_(None), ChatEvent.seq < anchor.seq) | ChatEvent.ts.isnot(None))
        else:
            q = q.where(
                or_(ChatEvent.ts < anchor.ts, and_(ChatEvent.ts == anchor.ts, ChatEvent.seq < anchor.seq))
            )
    q = q.order_by(ChatEvent.ts.desc().nulls_first(), ChatEvent.seq.desc()).limit(limit + 1)
    rows = list((await session.exec(q)).all())
    return list(reversed(rows[:limit])), len(rows) > limit


async def _can(session: AsyncSession, chat: Chat, *, place: bool = False) -> dict[str, Any] | None:
    """What the chat's program can do. A chat with a place of its own, or one
    that will get one (``place``), takes no picture: its way out takes none yet
    (``chat_messages._send_to_place``), so the view says so before an upload."""
    from app.services.chat_place import shows

    can = capabilities_for(chat.harness).chat
    if can is None:
        return None
    says = await shows(session, chat)
    in_a_place = place or chat.place_id is not None
    return {
        "cancel": can.cancel, "queue": can.queue, "messageIds": can.message_ids and "messageIds" in says, "open": "opensNow" in says,
        "attachments": [a for a in can.attachments if not (in_a_place and a == "image")],
        "attachmentLimits": {"bytes": MAX_BYTES, "count": state.MAX_ATTACHMENTS},
    }


async def _begins_with(
    session: AsyncSession, chat: Chat, *, place: bool = False,
) -> tuple[dict[str, Any] | None, str | None]:
    """The settings of a chat whose program has not started, and its model as
    MC knows it. A chat's program starts with its first message; what it will
    begin with is what this agent's last new chat began with, as long as that
    ran the same model: an agent can have got another one since. Otherwise only
    what there is to choose from is said. ``place``: the chat to be gets a
    place of its own, whose program has begun no chat: only the choices."""
    from app.services.acp_chat_transport import headless_chat_kind, read_acp_chat_state
    from app.services.agent_chat_input import runs_model
    from app.services.chat_place import program_of
    from app.services.chat_record import follow_models

    agent = await program_of(session, chat)
    if agent is None or headless_chat_kind(agent) is None:
        return None, None
    model = (await follow_models(session, [chat])).get(chat.id)
    said = await asyncio.to_thread(read_acp_chat_state, agent) or {}
    # The agent's own chat has a program, and that one says so itself; so
    # has a chat's own place, whose chat is its daemon's own session (ADR-121).
    last = said.get("configOptions" if chat.agent_default or chat.place_id is not None else "newChat")
    last = last if isinstance(last, list) and not place else []
    if last:
        begun = state.settings_from(last, current=True)
        if runs_model(begun["model"], model):
            return begun, model
    offered = last or said.get("configOptions") or (said.get("newChat") if place else None)
    return state.settings_from(offered, current=False) if isinstance(offered, list) and offered else None, model


async def _not_open(session: AsyncSession, chat: Chat) -> dict[str, Any] | None:
    """Why a chat that has never opened does not: it has no journal to say it
    in, so its agent's program says it in the file with its state."""
    from app.services.acp_chat_transport import headless_chat_kind, read_acp_chat_state
    from app.services.chat_place import program_of

    agent = await program_of(session, chat)
    if agent is None or headless_chat_kind(agent) is None:
        return None
    said = (await asyncio.to_thread(read_acp_chat_state, agent) or {}).get("chatsNotOpen")
    return state.not_open(said.get(str(chat.id))) if isinstance(said, dict) else None


async def _still_open(session: AsyncSession, chat_id: uuid.UUID, requests: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A journal can open a request once more that MC has settled. Its entry
    stays what it is, so nobody could answer it, and nobody is asked to."""
    if not requests:
        return requests
    rows = await session.exec(select(ChatEvent.source_key, ChatEvent.payload).where(
        ChatEvent.chat_id == chat_id, ChatEvent.source_key.in_([r["key"] for r in requests])))
    settled = {key for key, payload in rows.all() if payload.get("status") not in (None, "open")}
    return [r for r in requests if r["key"] not in settled]


async def state_of(session: AsyncSession, chat: Chat, user: Any = None) -> dict[str, Any]:
    """The chat's state document as of now (``state.document``), also for a
    chat of which nothing is known yet: what it can do is. ``user``: whose
    ``canSend`` it says."""
    from app.services import chat_messages
    from app.services.chat_core.title import title_of
    from app.services.chat_place import may_command, place_view

    facts = chat.state and {**chat.state, "requests": await _still_open(session, chat.id, chat.state["requests"])}
    queue = await chat_messages.waiting(session, chat.id, chat.state["queue"] if chat.state else [])
    broken = (
        await session.exec(
            select(ChatSession.id).where(ChatSession.chat_id == chat.id, ChatSession.last_error.isnot(None)).limit(1)
        )
    ).first()
    begins_with, follows = None, None
    if not state.reports_settings(chat.state):
        begins_with, follows = await _begins_with(session, chat)
    known = {
        "now": state.now_utc(), "harness": chat.harness, "complete": broken is None, "capabilities": await _can(session, chat),
        # MC's own knowledge, not the journal's: the pick, else nothing.
        "requested_model": (chat.model or "").strip() or follows, "begins_with": begins_with,
    }
    shut = await _not_open(session, chat) if queue and facts is None else None
    await _ask_after(session, chat, user, queue, given_up=shut is not None and shut["reason"] == "chat_open_failed")
    if facts is None:
        if shut is not None and shut["reason"] == "chat_open_failed":
            # The program has given them up. Sent again, each is a new try.
            queue = [{**m, "state": "lost"} for m in queue]
        doc = state.unknown_document(queue, not_open=shut, **known)
    else:
        doc = state.document({**facts, "queue": queue}, rev=chat.state_rev, **known)
    # ``canSend`` is about this person, ``paused`` about the chat.
    doc = doc | {"title": await title_of(session, chat, doc["title"], queue),
                 "canSend": await may_command(session, user, chat), "paused": home.paused(chat)}
    if chat.place_id is not None:  # a chat with a place of its own (ADR-121): only then
        doc["place"] = await place_view(session, chat)
    return doc


def chat_to_be(agent: Any) -> Chat:
    """A chat of ``agent`` that does not exist yet and never will as this row:
    only for asking what the first message of a new chat would meet (settings,
    capabilities, folder). Its id is the same for the same agent, so what is
    cached by chat id does not grow with every look. Never added to a session."""
    from app.services.chat_record import harness_name

    return Chat(
        id=uuid.uuid5(uuid.NAMESPACE_URL, f"new-chat:{agent.id}"),
        title=None,
        harness=harness_name(agent),
        # As :func:`chat_record.create_chat` will make it: it follows its
        # runtime (the model), so what is shown is what it will run with.
        runtime_id=getattr(agent, "runtime_id", None),
        model=None,
        workspace_path=getattr(agent, "workspace_path", None),
        legacy_agent_id=agent.id,
        agent_default=False,
        next_seq=1,
    )


async def state_of_new(session: AsyncSession, agent: Any, user: Any = None, *, place: bool = False) -> dict[str, Any]:
    """The state document of a chat that does not exist yet: what it will begin
    with (``settingsFrom: "agent"``), what the harness can do. It works with
    nothing, and nobody is waiting for it, so it is idle, not unknown.
    ``place``: it will get a place of its own (``chat_new.gets_a_place``)."""
    chat = chat_to_be(agent)
    begins_with, follows = await _begins_with(session, chat, place=place)
    doc = state.unknown_document([], **{
        "now": state.now_utc(), "harness": chat.harness, "complete": True,
        "capabilities": await _can(session, chat, place=place),
        "requested_model": follows, "begins_with": begins_with,
    })
    doc |= {"working": "no", "canStop": "no", "turn": {"status": "idle", "turns": []}}
    doc |= {"title": None, "canSend": user is not None, "paused": False}
    if place:
        from app.services.chat_place import NEW_PLACE

        doc["place"] = dict(NEW_PLACE)
    return doc


#: A message MC has handed over, and nothing has a trace of it for this long:
#: its program is asked what became of it (``chat_messages.look_up``), and
#: that word is written down. The clock says only when to ask, never what.
UNTRACED_S = 20.0
#: After that first time, it is asked again at most this often.
ASK_AGAIN_S = 60.0
#: When each attempt was last asked after, so that a chat read every few
#: seconds asks once a while: ``(chat, message, attempt, given up)`` -> monotonic time.
_asked: dict[tuple[uuid.UUID, str, int, bool], float] = {}
_ASKED_KEPT = 2000
_WAITS = ("accepted", "queued", "starting")


async def _ask_after(
    session: AsyncSession, chat: Chat, user: Any, queue: list[dict[str, Any]], *, given_up: bool,
) -> None:
    """What a message waits for that MC still says waits, also one that the
    journal's queue shows: a program that died knows it no more. ``given_up``:
    the program has just said it gave up the messages of a chat that did not
    open, in a note that is gone once the chat opens: they are asked after
    at once, while somebody can still tell, and their word stays in MC's
    record. Otherwise first after ``UNTRACED_S``, then every ``ASK_AGAIN_S``,
    to catch what nobody said."""
    from app.services.chat_core import words

    ids = [m["messageId"] for m in queue if m.get("record") == words.MC and m.get("state") in _WAITS]
    if user is None or not ids:
        return
    rows = (await session.exec(select(ChatSentMessage.message_id, ChatSentMessage.attempt, ChatSentMessage.asked_at).where(
        ChatSentMessage.chat_id == chat.id, ChatSentMessage.message_id.in_(ids)))).all()
    now, quiet_since = time.monotonic(), datetime.now(timezone.utc) - timedelta(seconds=UNTRACED_S)
    due = []
    for message_id, attempt, asked in rows:
        # The note is news: what was asked while it was tried is asked again.
        key = (chat.id, message_id, attempt, given_up)
        if now - _asked.get(key, -ASK_AGAIN_S) < ASK_AGAIN_S:
            continue
        if not given_up and (asked if asked.tzinfo else asked.replace(tzinfo=timezone.utc)) > quiet_since:
            continue
        _asked[key] = now
        due.append(message_id)
    if len(_asked) > _ASKED_KEPT:
        for key in [k for k, at in _asked.items() if now - at > ASK_AGAIN_S]:
            del _asked[key]
    if due:
        from app.services import chat_messages

        chat_messages._in_background(_ask(user, chat.id, due))


async def _ask(user: Any, chat_id: uuid.UUID, message_ids: list[str]) -> None:
    from app import database
    from app.services.chat_place import place_of

    try:
        async with database.async_session_maker() as db:
            place = await place_of(db, user, chat_id)
    except Exception:  # noqa: BLE001 — the next read asks again
        logger.info("chat %s: its waiting messages were not asked after", chat_id, exc_info=True)
        return
    from app.services import chat_messages

    for message_id in message_ids:
        try:
            await chat_messages.look_up(place, message_id)
        except Exception:  # noqa: BLE001 — the program or the database is away: asked again later
            logger.info("message %s of chat %s: not asked after", message_id, chat_id, exc_info=True)


@dataclass(frozen=True)
class Changes:
    #: The reader cannot catch up from its rev: load the history again.
    reload: bool
    #: What the reader holds once it has taken ``entries``.
    rev: int
    entries: list[ChatEvent] = field(default_factory=list)
    #: More changes wait after ``rev``.
    has_more: bool = False


async def changes_after(session: AsyncSession, chat: Chat, rev: int | None, *, limit: int) -> Changes:
    """The visible entries changed after ``rev``, in ``rev`` order."""
    current = current_rev(chat)
    if rev is None or rev < chat.reset_rev or rev > current:
        return Changes(reload=True, rev=current)
    if rev == current:
        return Changes(reload=False, rev=current)
    q = select(ChatEvent).where(
        ChatEvent.chat_id == chat.id, ChatEvent.rev > rev, ChatEvent.rev <= current
    )
    if chat.cleared_at is not None:
        q = q.where(after_point(chat.cleared_at))
    rows = list((await session.exec(q.order_by(ChatEvent.rev).limit(limit + 1))).all())
    if len(rows) > limit:
        rows = rows[:limit]
        return Changes(reload=False, rev=rows[-1].rev, entries=rows, has_more=True)
    return Changes(reload=False, rev=current, entries=rows)
