"""The one live stream of a chat (``GET /chat-record/chats/{id}/events``).

Frames, by event name:

* ``entry`` — an entry that is new or changed; the frame's id is its rev;
* ``caught_up`` — everything up to this rev has been sent (once, after the
  catch-up; only now may a client say "nothing missed"); id = that rev;
* ``reload`` — the client's rev is no use any more: load the history again
  and open a new stream from there. The stream ends. No id on purpose: a
  client that reconnects before it has reloaded is told again;
* ``gone`` — the chat may not be read any more (deleted, other owner). Ends;
* ``state`` — the chat's state document (``state``): at the start and whenever
  it changes. No id: a client that reconnects gets it again;
* ``live`` — the half-written answer of a chat with a journal (``live``), whole
  each time, before the first ``caught_up`` too. Not stored, no id. An empty
  list ends it;
* ``chat_event`` — the same for a chat without a journal: the events today's
  chat streams carry;
* ``ping``.

Entries always come from the database. A bus message only says "look now", and
the stream looks by itself at every ping interval, so a lost one costs time,
never an entry. Every look checks access again. No database connection is
held between two looks or while a frame waits for a slow client.
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any

from app import database
from app.config import settings
from app.redis_client import RedisKeys
from app.services import chat_card_signal, chat_record, sse
from app.services.chat_core import live, read

logger = logging.getLogger(__name__)

#: Entries per database read while catching up.
BATCH = 200
#: How often the half-written answer is looked at while a turn is open.
LIVE_S = 0.25
#: How often it looks at a chat that has messages and no journal yet: why its
#: program does not start stands in a file, and nothing wakes the stream for it.
UNHEARD_S = 3.0
#: So long it waits for an entry that is on its way.
WAIT_FOR_ENTRY_S = 2.0
#: What passes from today's live channels; everything else on them is either
#: an entry already or belongs to the old view.
_VOLATILE = frozenset({"preview", "tool_output"})


def _frame(event: str, data: dict[str, Any], rev: int | None = None) -> dict[str, str]:
    frame = {"event": event, "data": json.dumps(data)}
    if rev is not None:
        frame["id"] = str(rev)
    return frame


async def _watch(place_id: uuid.UUID) -> None:
    """Renews the lease at every look (``settings.sse_ping_interval``, well
    inside ``places.WATCH_S``). Never waits for the place's lock: a stream
    must not stand still behind a start, and a look missed is renewed at the
    next one. The lease ends by itself when the stream ends."""
    from app.services import places

    if settings.places_per_chat:
        await places.manager().watch(place_id, wait=False)


class _LiveSource:
    """Keeps what feeds the chat running while the stream is open: the reader
    of its growing text (today's per-chat and per-agent readers, shared with
    today's streams) and the follower that brings its lines into the record."""

    def __init__(self, chat_id: uuid.UUID) -> None:
        self._chat_id = chat_id
        self._release = None
        self._closed = False
        #: ``keep`` may still run when the client is gone: ``close`` waits for
        #: it, so nothing is acquired after the release.
        self._lock = asyncio.Lock()

    async def keep(self, user: Any) -> None:
        """At open and at every ping interval. Never raises: without a source
        the stream still delivers the entries."""
        try:
            async with self._lock:
                if not self._closed:
                    await self._keep(user)
        except Exception:  # noqa: BLE001
            logger.warning("chat stream: no live source for chat %s", self._chat_id, exc_info=True)

    async def _keep(self, user: Any) -> None:
        from app.models.agent import Agent
        from app.services import sealed_chat_mirror
        from app.services.acp_chat_chats import follow_viewed_chat
        from app.services.chat_live import LIVE
        from app.services.chat_record_import import agent_snapshot

        async with database.async_session_maker() as db:
            chat = await chat_record.get_chat(db, user, self._chat_id)
            if chat is None or chat.archived_at is not None:
                return  # an archived chat holds no place and feeds nothing
            place_id = chat.place_id
            if place_id is None and chat.legacy_agent_id is None:
                return
            agent = await db.get(Agent, chat.legacy_agent_id) if place_id is None else None
        if place_id is not None:
            # A chat with a place: its journal holds all of it, the half-written
            # answer too; today's readers know no place (ADR-121). The open
            # stream holds the place's watch lease instead: it is not paused or
            # turned off while somebody looks, and looking wakes nothing.
            await _watch(place_id)
            return
        if agent is None:
            return
        # A sealed place is copied before anything reads its files (a docker
        # call: not while a connection is out).
        await sealed_chat_mirror.refresh(agent)
        if chat.state is not None:
            return  # its journal has all of it, the half-written answer too
        if not chat.agent_default:
            async with database.async_session_maker() as db:
                await follow_viewed_chat(db, chat)
            if self._release is None:
                key = str(chat.id)
                await LIVE.acquire(key, agent_snapshot(agent), chat.owner_user_id)
                self._release = lambda: LIVE.release(key)
        elif self._release is None:
            await self._acquire_agent_tailer(agent)

    async def _acquire_agent_tailer(self, agent: Any) -> None:
        from app.routers.agent_chat import _resolve_transcript_path
        from app.services.transcript_chat import tailer_manager

        async with database.async_session_maker() as db:
            resolved = await _resolve_transcript_path(agent.id, db)
        if not isinstance(resolved, tuple):
            return  # no session file yet: tried again at the next interval
        agent, path, _adapter = resolved
        key = str(agent.id)
        await tailer_manager.acquire(key, path, agent)
        self._release = lambda: tailer_manager.release(key)

    async def close(self) -> None:
        self._closed = True
        async with self._lock:
            if self._release is not None:
                release, self._release = self._release, None
                await release()


@dataclass(frozen=True)
class _Seen:
    changes: read.Changes
    state: dict[str, Any] | None
    #: The session whose journal is written now, and how far it is read.
    session: str | None
    n: int


async def _look(user: Any, chat_id: uuid.UUID, rev: int | None) -> _Seen | None:
    """One look into the database; ``None`` = the chat may not be read."""
    async with database.async_session_maker() as db:
        chat = await chat_record.get_chat(db, user, chat_id)
        if chat is None:
            return None
        held = chat.state or {}
        return _Seen(
            await read.changes_after(db, chat, rev, limit=BATCH), await read.state_of(db, chat, user),
            held.get("session"), held.get("n") or 0,
        )


class _Growing:
    """The half-written answer for one client: sent when the client comes and
    when it changes, while a turn is open."""

    def __init__(self, chat_id: uuid.UUID) -> None:
        self._chat_id = chat_id
        self._session: str | None = None
        self._file: live.OpenFile | None = None
        self._stamp: tuple[int, int, int] | None = None
        self._found_at = float("-inf")
        self._waiting: tuple[live.Snapshot, float] | None = None
        self._sent: list[dict[str, Any]] = []
        self._next_at = 0.0

    async def frame(self, seen: _Seen) -> dict[str, str] | None:
        """What is new, or ``None``. Never raises."""
        try:
            return await self._frame(seen)
        except Exception:  # noqa: BLE001 — the entries come all the same
            logger.warning("chat stream: no growing text for chat %s", self._chat_id, exc_info=True)
            return None

    async def _frame(self, seen: _Seen) -> dict[str, str] | None:
        now = time.monotonic()
        if not growing(seen.state):
            self._waiting = None
            return self._send([], now) if self._sent else None
        if now < self._next_at:
            return None
        if self._session != seen.session or self._file is None and now - self._found_at > 2:
            from app.services.chat_journals import open_file_of

            self._session, self._found_at, self._stamp = seen.session, now, None
            self._file = await sse.undisturbed(open_file_of(self._chat_id, seen.session or ""))
        if self._file is None:
            return None
        stamp = await asyncio.to_thread(live.stamp, self._file)
        if stamp is not None and stamp != self._stamp:
            self._stamp = stamp
            found = await asyncio.to_thread(live.read, self._file)
            if found is not None:
                self._waiting = (found, self._waiting[1] if self._waiting else now)
        if self._waiting is None:
            return None
        found, since = self._waiting
        if found.n > seen.n and now - since < WAIT_FOR_ENTRY_S:
            # What it no longer holds is an entry by now, but not here yet:
            # the text would vanish for a moment.
            return None
        self._waiting = None
        return self._send(found.parts, now) if found.parts != self._sent else None

    def _send(self, parts: list[dict[str, Any]], now: float) -> dict[str, str]:
        self._sent = parts
        frame = _frame("live", {"parts": parts})
        self._next_at = now + (1.0 if len(frame["data"]) > 64 * 1024 else 0.0)
        return frame


def _from_journal(state: dict[str, Any] | None) -> bool:
    return state is not None and state["turn"]["status"] != "unknown"


def growing(state: dict[str, Any] | None) -> bool:
    return state is not None and bool(state["turn"]["turns"])


def unheard(state: dict[str, Any] | None) -> bool:
    return state is not None and not _from_journal(state) and bool(state["queue"])


async def frames(user: Any, chat: Any, rev: int | None) -> AsyncGenerator[dict[str, str], None]:
    """The stream of ``chat`` for a client that holds ``rev``. ``chat`` is
    only asked for its id and its channel."""
    chat_id = chat.id
    changed = RedisKeys.chat_changed_channel(str(chat_id))
    volatile = chat_card_signal.signal_channel(chat)
    caught_up = False
    source, growth = _LiveSource(chat_id), _Growing(chat_id)
    state: dict[str, Any] | None = None
    # Subscribed before the first look: what is committed after that look
    # has a wake-up waiting.
    async with sse.subscription(changed, volatile) as pubsub:
        try:
            while True:
                more = True
                while more:
                    found = await sse.undisturbed(_look(user, chat_id, rev))
                    if found is None:
                        yield _frame("gone", {})
                        return
                    if found.changes.reload:
                        yield _frame("reload", {})
                        return
                    for entry in found.changes.entries:
                        yield _frame("entry", read.entry_out(entry), entry.rev)
                    rev, more = found.changes.rev, found.changes.has_more
                if found.state != state:
                    state = found.state
                    yield _frame("state", state)
                if not caught_up:
                    # What is half written belongs to "everything is here".
                    if (frame := await growth.frame(found)) is not None:
                        yield frame
                    caught_up = True
                    yield _frame("caught_up", {"rev": rev}, rev)
                    await sse.undisturbed(source.keep(user))
                    look_at = time.monotonic() + settings.sse_ping_interval
                again_at = time.monotonic() + UNHEARD_S if unheard(state) else float("inf")
                while True:
                    if (frame := await growth.frame(found)) is not None:
                        yield frame
                    now = time.monotonic()
                    if now >= again_at and now < look_at:
                        break
                    left = min(look_at, again_at) - now
                    if left <= 0:
                        yield _frame("ping", {})
                        await sse.undisturbed(source.keep(user))
                        look_at = time.monotonic() + settings.sse_ping_interval
                        break
                    message = await pubsub.get_message(timeout=min(left, LIVE_S) if growing(state) else left)
                    if message is None:
                        continue
                    if message.get("channel") == changed:
                        # The wake-up, or the confirmation of the (re-)
                        # subscription: before it a wake-up could get lost.
                        break
                    # A chat with a journal has its growing text from there.
                    event = _volatile_event(message) if not _from_journal(state) else None
                    if event is not None:
                        yield _frame("chat_event", event)
        finally:
            await sse.undisturbed(source.close())


def _volatile_event(message: dict[str, Any]) -> dict[str, Any] | None:
    if message.get("type") != "message":
        return None
    try:
        payload = json.loads(message["data"])
    except (TypeError, ValueError):
        return None
    data = payload.get("data")
    if payload.get("event") != "chat_event" or not isinstance(data, dict) or data.get("kind") not in _VOLATILE:
        return None
    return data
