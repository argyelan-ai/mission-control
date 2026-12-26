"""MC's own chat record (ADR-103) — the write and read side.

The record stores the events ``services/transcript_chat.py`` already produces
(message, tool, thinking, command, todo, usage, plus the omp extras) in
``chat_events``, one row per event, grouped into ``chat_sessions`` (one per
native harness session) under a ``chats`` row. Two writers feed it:

* the importer (``chat_record_import``) reads whole session files through
  ``read_history`` — the same reader the history page uses;
* the live tailer (``ChatTailerManager``) hands every event it publishes to
  a :class:`LiveRecorder`, which writes it in the background.

Both derive the SAME dedupe key for the same event (:class:`KeyCounter`), so
an overlap, a re-run or a tailer restart never doubles a row: the write is an
upsert on ``(chat_id, source_key)``. A tool card that gets its result later
is the same key with a fuller payload — the upsert replaces it.

Volatile events (``tool_output``, previews, pane state) are never stored, as
in the history page. Nothing here runs unless ``settings.chat_record_enabled``.
"""
from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import logging
import time
import uuid
from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import and_, delete, exists, false, func, or_, text, update
from sqlalchemy import select as sa_select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_record import (
    Chat,
    ChatEvent,
    ChatMove,
    ChatSentAnswer,
    ChatSentMessage,
    ChatSession,
    ChatSetAside,
    ChatStop,
)
from app.services.chat_core import read as core_read
from app.services.chat_core import write as core_write
from app.services.chat_core.read import after_point
from app.services.chat_core.signal import mark_changed
from app.utils import utcnow

logger = logging.getLogger(__name__)

#: Events that are live-only by contract — never part of the record.
VOLATILE_KINDS = frozenset(
    {"tool_output", "preview", "state", "session_changed", "_tool_result", "_command_result"}
)

#: Cap for a tool's ``result`` text inside the record (ADR-103 §record rules);
#: the full text stays in the native file.
MAX_RESULT_CHARS = 32 * 1024
#: Cap for message / thinking text — far above a normal turn, only a pasted
#: log or a runaway answer reaches it.
MAX_TEXT_CHARS = 128 * 1024
#: How much text of one event goes into the search column.
MAX_SEARCH_CHARS = 8 * 1024

#: ``source_key`` prefixes of the rows MC itself writes into a chat — rows
#: that come from no transcript and that no re-import can bring back. The
#: one list: every MC writer builds its key from one of these, and code that
#: replaces a session's imported rows (the omp bridge move) keeps them
#: (``test_chat_record_mc_rows.py`` ratchets both). Transcript keys never
#: carry them (``KeyCounter``: ``tool:<id>`` / ``<entry id>:<kind>:<n>``).
MC_KEY_SWITCH = "switch:"
MC_KEY_INSTALL_REQUEST = "install-request:"
#: Reserved for chat cards (concept "chat cards", not written yet).
MC_KEY_CARD = "card:"
#: A sealed place's failed seal check (ADR-110 PR 5, ``sealed_places``).
MC_KEY_SEAL = "seal:"
MC_KEY_PREFIXES: tuple[str, ...] = (MC_KEY_SWITCH, MC_KEY_INSTALL_REQUEST, MC_KEY_CARD, MC_KEY_SEAL)


def is_mc_key(key: str | None) -> bool:
    """True for the ``source_key`` of a row MC wrote itself."""
    return bool(key) and key.startswith(MC_KEY_PREFIXES)


def transcript_rows(column: Any) -> Any:
    """SQL condition on a ``source_key`` column: only rows that came from a
    transcript (import or live tailer), never a row MC wrote itself.
    Compares the prefix as a substring, not with ``LIKE``: SQLite's ``LIKE``
    ignores case, so it would disagree with :func:`is_mc_key`."""
    return and_(*(func.substr(column, 1, len(p)) != p for p in MC_KEY_PREFIXES))


def enabled() -> bool:
    return bool(getattr(settings, "chat_record_enabled", False))


# ── Keys, caps, search text ──────────────────────────────────────────────


class KeyCounter:
    """Hands out the dedupe key of each event, in reading order.

    * a tool call with an id: ``tool:<toolUseId>`` — stable, and the same
      key when the tailer republishes the card with its result;
    * a command: ``<uuid>:command:0`` — the tailer republishes it with its
      output under the same key;
    * everything else: ``<uuid>:<kind>:<n>`` — the n-th event of that kind
      inside one transcript entry. One entry is always parsed as a whole
      (both readers dedupe on the entry id), so n is the same for the
      importer and for the live tailer.
    """

    def __init__(self) -> None:
        self._counts: dict[tuple[str, str], int] = defaultdict(int)

    def key(self, ev: dict[str, Any]) -> str | None:
        uid = ev.get("uuid")
        kind = ev.get("kind")
        if not kind:
            return None
        if kind == "tool" and ev.get("toolUseId"):
            return f"tool:{ev['toolUseId']}"[:300]
        if not uid:
            return None
        if kind == "command":
            return f"{uid}:command:0"[:300]
        n = self._counts[(uid, kind)]
        self._counts[(uid, kind)] = n + 1
        return f"{uid}:{kind}:{n}"[:300]

    @staticmethod
    def update_key(ev: dict[str, Any]) -> str | None:
        """Key of a card that is REPUBLISHED (tool with result, command with
        output) — never advances a counter."""
        if ev.get("kind") == "tool" and ev.get("toolUseId"):
            return f"tool:{ev['toolUseId']}"[:300]
        if ev.get("kind") == "command" and ev.get("uuid"):
            return f"{ev['uuid']}:command:0"[:300]
        return None


def is_recordable(ev: dict[str, Any]) -> bool:
    kind = ev.get("kind")
    if not kind or kind in VOLATILE_KINDS:
        return False
    return bool(ev.get("uuid") or (kind == "tool" and ev.get("toolUseId")))


def capped_payload(ev: dict[str, Any]) -> dict[str, Any]:
    """A copy of ``ev`` with oversized texts cut and flagged."""
    payload = dict(ev)
    result = payload.get("result")
    if isinstance(result, str) and len(result) > MAX_RESULT_CHARS:
        payload["result"] = result[:MAX_RESULT_CHARS]
        payload["resultTruncated"] = True
    text = payload.get("text")
    if isinstance(text, str) and len(text) > MAX_TEXT_CHARS:
        payload["text"] = text[:MAX_TEXT_CHARS]
        payload["textTruncated"] = True
    return payload


def _strip_nul(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("\x00", "") if "\x00" in value else value
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_strip_nul(v) for v in value]
    return value


def search_text_of(ev: dict[str, Any]) -> str | None:
    kind = ev.get("kind")
    parts: list[str] = []
    if kind in ("message", "thinking"):
        parts.append(str(ev.get("text") or ""))
    elif kind == "tool":
        parts.append(str(ev.get("title") or ev.get("name") or ""))
    elif kind == "command":
        parts.append(str(ev.get("command") or ""))
        if isinstance(ev.get("result"), str):
            parts.append(ev["result"])
    elif kind == "todo":
        parts.extend(str(i.get("content") or "") for i in ev.get("items") or [] if isinstance(i, dict))
    else:
        text = ev.get("text") or ev.get("message")
        if isinstance(text, str):
            parts.append(text)
    joined = "\n".join(p for p in parts if p).strip()
    return joined[:MAX_SEARCH_CHARS] or None


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


# ── Chats and sessions ───────────────────────────────────────────────────


def _insert_for(session: AsyncSession):
    dialect = session.bind.dialect.name if session.bind is not None else "postgresql"
    return pg_insert if dialect == "postgresql" else sqlite_insert


def _default_q(agent_id: uuid.UUID):
    return select(Chat).where(Chat.legacy_agent_id == agent_id, Chat.agent_default.is_(True))


async def ensure_agent_chat(session: AsyncSession, agent: Any) -> Chat:
    """The DEFAULT chat of an existing agent (one per agent): it takes every
    native session that no other chat of the agent pinned."""
    existing = (await session.exec(_default_q(agent.id))).first()
    if existing is not None:
        return existing
    insert = _insert_for(session)
    stmt = (
        insert(Chat.__table__)
        .values(
            id=uuid.uuid4(),
            title=(getattr(agent, "name", None) or getattr(agent, "slug", None) or "Chat")[:200],
            harness=getattr(agent, "harness", None),
            runtime_id=getattr(agent, "runtime_id", None),
            # NULL = follows the runtime (see follow_models).
            model=None,
            workspace_path=getattr(agent, "workspace_path", None),
            legacy_agent_id=agent.id,
            agent_default=True,
            next_seq=1,
            pinned=False,
            created_at=utcnow(),
        )
        .on_conflict_do_nothing(
            index_elements=["legacy_agent_id"],
            index_where=text("agent_default"),
        )
    )
    await session.execute(stmt)
    return (await session.exec(_default_q(agent.id))).one()


async def chat_for_native(session: AsyncSession, agent: Any, native_session_id: str) -> Chat:
    """The chat a native session of ``agent`` belongs to: the chat that
    pinned it (S2) or recorded it before a switch moved it on (ADR-105),
    otherwise the agent's default chat."""
    owner = await pinned_chat_id(session, agent.id, native_session_id)
    if owner is not None:
        chat = await session.get(Chat, owner)
        if chat is not None:
            return chat
    return await ensure_agent_chat(session, agent)


async def ensure_session(
    session: AsyncSession,
    chat: Chat,
    *,
    native_session_id: str,
    harness: str | None,
    runtime_id: uuid.UUID | None,
    model: str | None,
    place: str | None,
    transcript_path: str | None,
    cwd: str | None = None,
    started_at: datetime | None = None,
) -> ChatSession:
    def _q():
        return select(ChatSession).where(
            ChatSession.chat_id == chat.id,
            ChatSession.native_session_id == native_session_id[:200],
        )

    row = (await session.exec(_q())).first()
    if row is not None:
        return row
    # A new session row: the chat row first, as everywhere (chat_core.write).
    await core_write.lock_chat(session, chat.id)
    insert = _insert_for(session)
    stmt = (
        insert(ChatSession.__table__)
        .values(
            id=uuid.uuid4(),
            chat_id=chat.id,
            harness=harness,
            runtime_id=runtime_id,
            model=model,
            place=place,
            native_session_id=native_session_id[:200],
            transcript_path=transcript_path,
            cwd=cwd,
            imported_bytes=0,
            started_at=started_at,
            created_at=utcnow(),
        )
        .on_conflict_do_nothing(index_elements=["chat_id", "native_session_id"])
    )
    await session.execute(stmt)
    return (await session.exec(_q())).one()


def _dedupe(items: Iterable[tuple[str, dict[str, Any]]]) -> list[tuple[str, dict[str, Any]]]:
    """One item per key, at the place the key first showed up.

    A long or compacted Claude Code session repeats a ``tool_use`` id under a
    new entry uuid (10 of 832 real files, critic 2026-11-18). Both become
    ``tool:<id>``; Postgres refuses two rows with the same conflict key in
    one ``INSERT .. ON CONFLICT DO UPDATE``. The later payload wins, unless
    it would drop a tool result the earlier one already had."""
    order: list[str] = []
    chosen: dict[str, dict[str, Any]] = {}
    for key, ev in items:
        prev = chosen.get(key)
        if prev is None:
            order.append(key)
            chosen[key] = ev
        elif core_write.has_result(ev) or not core_write.has_result(prev):
            chosen[key] = ev
    return [(key, chosen[key]) for key in order]


async def upsert_events(
    session: AsyncSession,
    chat_id: uuid.UUID,
    session_row_id: uuid.UUID,
    items: Iterable[tuple[str, dict[str, Any]]],
) -> int:
    """Writes ``(source_key, event)`` pairs of one session of a chat.

    Prepares the rows (caps, search text, hash) and hands them to
    ``chat_core.write.put_entries``, which decides under the chat's row lock
    what is new, changed or unchanged. Returns the number of rows written
    (inserted or changed). Does not commit."""
    return await put_prepared(session, chat_id, session_row_id, prepared_rows(items))


def prepared_rows(items: Iterable[tuple[str, dict[str, Any]]]) -> list[dict[str, Any]]:
    return [prepared_row(key, ev) for key, ev in _dedupe(items)]


async def put_prepared(
    session: AsyncSession, chat_id: uuid.UUID, session_row_id: uuid.UUID, rows: list[dict[str, Any]],
) -> int:
    """The second half of :func:`upsert_events`."""
    if not rows:
        return 0
    # Locked only now: preparing a whole session file takes a while.
    chat = await core_write.lock_chat(session, chat_id)
    if await core_write.writer_of(session, chat, session_row_id) == core_write.CORE:
        # The session's entries come from its journal; only MC's own rows are
        # still written here, and they go behind everything the chat shows:
        # a journal's ``ts`` can be ahead of the clock (docs/specs/chat-journal.md).
        rows = [r for r in rows if is_mc_key(r["source_key"])]
        last = _aware(await core_write.last_ts(session, chat_id))
        for r in rows:
            r["ts"] = _aware(r["ts"]) or utcnow()
            if last is not None and r["ts"] <= last:
                r["ts"] = last + timedelta(milliseconds=1)
            last = r["ts"]
    rows = kept_by_clear(chat.cleared_at, rows)
    if not rows:
        return 0
    written = await core_write.put_entries(session, chat, session_row_id, rows)
    await touch_activity(session, chat_id, rows)
    return written


def prepared_row(key: str, ev: dict[str, Any]) -> dict[str, Any]:
    """The columns of one event that follow from its content: size caps,
    search text, hash."""
    payload = capped_payload(ev)
    # U+0000 shows up in real tool output; Postgres text and JSONB refuse
    # it (measurement run 2026-11-18). Dropped from the JSON escape form.
    encoded = json.dumps(_strip_nul(payload), ensure_ascii=False, default=str, sort_keys=True)
    return {
        "source_key": key,
        "ts": parse_ts(ev.get("ts")),
        "kind": str(ev.get("kind"))[:40],
        "role": (ev.get("role") or None) and str(ev.get("role"))[:20],
        "payload": json.loads(encoded),
        "search_text": (search_text_of(ev) or "").replace("\x00", "") or None,
        "payload_bytes": len(encoded.encode("utf-8")),
        "payload_hash": hashlib.sha256(encoded.encode("utf-8")).hexdigest(),
    }


def kept_by_clear(cleared_at: datetime | None, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The rows a cleared chat still takes.

    Inside the undo window an event from before the clear point is stored
    (hidden on read): a line written just before the clear and imported
    during the undo toast must come back with the undo (critic F2). Once
    the window is over (undo answers 410, the purge has run or will) it is
    never written again: a re-import after the purge (dedupe keys gone) or
    a replayed live line must not bring the cleared history back."""
    cleared = _aware(cleared_at)
    if cleared is None or cleared >= utcnow() - timedelta(days=PURGE_AFTER_DAYS):
        return rows
    return [r for r in rows if r["ts"] is None or _aware(r["ts"]) > cleared]


async def touch_activity(session: AsyncSession, chat_id: uuid.UUID, rows: list[dict[str, Any]]) -> None:
    """Moves the chat's last activity up to the newest of ``rows``."""
    last_ts = max((r["ts"] for r in rows if r["ts"] is not None), default=None)
    if last_ts is None:
        return
    await session.execute(
        update(Chat.__table__)
        .where(Chat.__table__.c.id == chat_id)
        .where(
            or_(
                Chat.__table__.c.last_activity_at.is_(None),
                Chat.__table__.c.last_activity_at < last_ts,
            )
        )
        .values(last_activity_at=last_ts)
    )


# ── Live sink ────────────────────────────────────────────────────────────


def place_of(agent: Any) -> str:
    return "host" if getattr(agent, "agent_runtime", None) == "host" else "container"


class LiveRecorder:
    """Background writer for one tailer. ``record`` never blocks the tailer:
    it snapshots the event and queues it; one worker task writes in order.

    On start the worker first backfills EVERY session file of the agent
    (the tailer joins at the END of its file, and sessions that rolled over
    while nobody watched — a model or runtime switch — would otherwise be
    missing until the next scheduled sweep). Each later file the tailer
    moves to is backfilled the first time an event of it arrives. The
    backfill is the importer, so its keys match the live ones and an
    unchanged file costs one ``stat``.

    omp under ACP: events of omp's own file are not written while the
    bridge's copy of the same session exists; when the tailer moves to the
    bridge file, its backfill replaces the rows of omp's file (independent
    entry ids — keeping both would show every turn twice).
    """

    def __init__(
        self,
        agent: Any,
        adapter: Any,
        initial_path: Path | None,
        session_factory: Callable[[], AsyncSession] | None = None,
    ) -> None:
        from app.services.chat_record_import import agent_snapshot

        self._agent = agent_snapshot(agent)
        self._adapter = adapter
        self._factory = session_factory
        self._queue: asyncio.Queue = asyncio.Queue()
        self._counters: dict[str, KeyCounter] = {}
        self._session_rows: dict[str, tuple[uuid.UUID, uuid.UUID, bool]] = {}
        #: chat id -> (delete generation, monotonic time, deleted?) of the
        #: last look at a further chat's ``deleted_at`` (see _chat_deleted).
        self._deleted_seen: dict[uuid.UUID, tuple[int, float, bool]] = {}
        self._initial_path = initial_path
        #: Paths whose backfill ran: ``True`` = write its events, ``False`` =
        #: skip them (gate, or omp's own file shadowed by the bridge's).
        self._settled: dict[str, bool] = {}
        #: Set once the start-up backfill is done (tests wait on it).
        self.backfilled = asyncio.Event()
        self._task = asyncio.create_task(self._worker())
        self.written = 0
        self.errors = 0

    def _new_session(self) -> AsyncSession:
        if self._factory is not None:
            return self._factory()
        from app.database import async_session_maker

        return async_session_maker()

    def record(self, path: Path, ev: dict[str, Any], *, republish: bool = False) -> None:
        if not is_recordable(ev):
            return
        if republish:
            key = KeyCounter.update_key(ev)
        else:
            key = self._counters.setdefault(str(path), KeyCounter()).key(ev)
        if key is None:
            return
        self._queue.put_nowait((path, key, copy.deepcopy(ev)))

    def close(self) -> None:
        """Ends the worker after it has written everything queued so far."""
        self._queue.put_nowait(None)

    async def wait_idle(self) -> None:
        """Tests: wait until everything queued is written."""
        await self._queue.join()

    async def _chat_deleted(self, db: AsyncSession, chat_id: uuid.UUID) -> bool:
        """Is this further chat deleted? Asked for every live event, so the
        answer is kept: a delete or restore in this process (the backend
        runs one worker) bumps :data:`_DELETE_GENERATION` and is seen at
        once; anything else is looked up again after
        :data:`DELETED_CHECK_SECONDS`."""
        seen = self._deleted_seen.get(chat_id)
        now = time.monotonic()
        if seen is not None and seen[0] == _DELETE_GENERATION and now - seen[1] < DELETED_CHECK_SECONDS:
            return seen[2]
        gen = _DELETE_GENERATION
        deleted = await _is_deleted(db, chat_id)
        self._deleted_seen[chat_id] = (gen, now, deleted)
        return deleted

    async def _session_row(self, db: AsyncSession, path: Path) -> tuple[uuid.UUID, uuid.UUID] | None:
        """The (chat, session row) a live event of ``path`` goes into, or
        ``None`` when its chat was deleted in the list — a deleted chat gets
        no new events, and they must not fall back to the default chat."""
        native = self._adapter.session_id_for(path) if hasattr(self._adapter, "session_id_for") else path.stem
        cached = self._session_rows.get(str(path))
        if cached is not None and not cached[2] and await self._chat_deleted(db, cached[0]):
            return None
        if cached is not None:
            chat_id, row_id, is_default = cached
            if not is_default:
                # A pinned chat keeps its native session for good.
                return chat_id, row_id
            # A pin (S2) can take this native session away from the default
            # chat while the tailer runs. Route by native id, not by the
            # cached row: the row may have moved, or be a stray the race
            # created in the default chat.
            if await pinned_chat_id(db, self._agent.id, native) is None:
                return chat_id, row_id
            self._session_rows.pop(str(path), None)
        chat = await chat_for_native(db, self._agent, native)
        self._deleted_seen[chat.id] = (_DELETE_GENERATION, time.monotonic(), chat.deleted_at is not None)
        if chat.deleted_at is not None:
            return None
        await _leave_to_core(db, chat, native)
        row = await ensure_session(
            db,
            chat,
            native_session_id=native,
            harness=getattr(self._agent, "harness", None),
            runtime_id=getattr(self._agent, "runtime_id", None),
            model=getattr(self._agent, "model", None),
            place=place_of(self._agent),
            transcript_path=str(path),
        )
        if not chat.agent_default:
            await merge_strays(db, chat)
            # merge_strays may have adopted an older row as the chat's own.
            row = (
                await db.exec(
                    select(ChatSession).where(
                        ChatSession.chat_id == chat.id, ChatSession.native_session_id == native[:200]
                    )
                )
            ).one()
        self._session_rows[str(path)] = (chat.id, row.id, bool(chat.agent_default))
        return chat.id, row.id

    async def _backfill_file(self, path: Path) -> bool:
        """Imports ``path`` once (idempotent); ``False`` = do not write its
        live events."""
        from app.services import chat_record_import as imp

        result = None
        async with self._new_session() as db:
            try:
                result = await imp.import_session_file(db, self._agent, self._adapter, path)
                await db.commit()
            except Exception as exc:
                await db.rollback()
                self.errors += 1
                logger.warning("chat record: backfill of %s failed", path.name, exc_info=True)
                await imp.mark_failed(db, self._agent, self._adapter, path, exc)
        ok = result not in (imp.SKIPPED_GATE, imp.SKIPPED_SHADOW, imp.SKIPPED_DELETED)
        self._settled[str(path)] = ok
        return ok

    async def _backfill_all(self) -> None:
        from app.services import chat_record_import as imp

        async with self._new_session() as db:
            stats = imp.ImportStats()
            await imp.import_agent(db, self._agent, stats, adapter=self._adapter)
            self.errors += len(stats.errors)
        if self._initial_path is not None:
            await self._backfill_file(self._initial_path)

    async def _worker(self) -> None:
        try:
            await self._backfill_all()
        except Exception:
            self.errors += 1
            logger.warning("chat record: backfill failed", exc_info=True)
        self.backfilled.set()
        while True:
            item = await self._queue.get()
            try:
                if item is None:
                    return
                path, key, ev = item
                ok = self._settled.get(str(path))
                if ok is None:
                    ok = await self._backfill_file(path)
                if not ok:
                    continue
                async with self._new_session() as db:
                    target = await self._session_row(db, path)
                    if target is None:
                        continue
                    chat_id, session_row_id = target
                    self.written += await upsert_events(db, chat_id, session_row_id, [(key, ev)])
                    await db.commit()
            except asyncio.CancelledError:
                raise
            except Exception:
                # The record must never take the chat down: count, log, go on.
                self.errors += 1
                logger.warning("chat record: live write failed", exc_info=True)
            finally:
                self._queue.task_done()


def live_recorder_for(agent: Any, adapter: Any, initial_path: Path | None) -> LiveRecorder | None:
    """The tailer's sink, or ``None`` (flag off, or no agent row)."""
    if not enabled() or agent is None or getattr(agent, "id", None) is None:
        return None
    return LiveRecorder(agent, adapter, initial_path)


# ── Many chats per harness (S2) ──────────────────────────────────────────

#: How a harness continues one exact native session, per harness name of
#: ``transcript_adapters``. ``cli``: Claude Code, ``--session-id <id>`` on
#: the first start and ``--resume <id>`` later (both flags in
#: ``claude --help``). ``acp``: omp over ACP, ``session/new`` and then
#: ``session/load <id>`` (``docker/omp-bridge/acp_chat.py``). A harness not
#: listed cannot hold a second chat yet.
RESUME_STYLE: dict[str, str] = {"claude": "cli", "omp": "acp"}

#: A native session id travels into a CLI flag and an ACP call: a plain
#: token, never a path or anything a shell could split.
NATIVE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,199}$"


class ChatRecordError(Exception):
    status = 400

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ChatRecordInvalid(ChatRecordError):
    status = 422


class ChatRecordConflict(ChatRecordError):
    status = 409


def harness_name(agent: Any) -> str:
    from app.services.transcript_adapters import adapter_for

    harness = getattr(agent, "harness", None)
    # adapter_for falls back to Claude for an unknown harness; a chat must
    # not — an unknown harness has no session to pin.
    if harness and harness not in RESUME_STYLE:
        return harness
    return adapter_for(agent).name


async def _leave_to_core(session: AsyncSession, chat: Chat, native: str) -> None:
    from app.services import chat_journals

    await chat_journals.leave_to_core(session, chat, native)


async def create_chat(session: AsyncSession, user: Any, agent: Any, *, title: str | None = None, core: bool = False,
                      chat_id: uuid.UUID | None = None, place: bool = False) -> Chat:
    """A further chat on ``agent``'s harness, owned by ``user``. Claude Code
    gets its native session id now (MC starts the CLI with it); omp gets it
    from ``session/new`` later (:func:`pin_native_session`). ``core``: it is
    the chat core's from the start; the caller has made sure that the agent's
    program writes a journal (``chat_journals.writes_one``). ``place`` (with
    ``core``, ADR-121): the chat gets a place of its own, made in the same
    transaction (``places.no_place_for`` said yes); its program is then the
    place's, never the agent's, and its folder the place's. Does not commit."""
    harness = harness_name(agent)
    style = RESUME_STYLE.get(harness)
    if style is None:
        raise ChatRecordInvalid("harness_cannot_pin_sessions")
    # The default chat first, so routing always has a home for the
    # sessions nobody pinned.
    await ensure_agent_chat(session, agent)
    owner = getattr(user, "id", None)
    if owner is not None:
        from app.models.user import User

        # LOCAL_AUTH_TOKEN's synthetic admin has no users row (FK).
        if await session.get(User, owner) is None:
            owner = None
    now = utcnow()
    chat = Chat(
        id=chat_id or uuid.uuid4(),
        # A place chat outlives its agent: a name only MC knows it wrote ("Chat").
        title=((title or "").strip() or (None if place else getattr(agent, "name", None)) or "Chat")[:200],
        owner_user_id=owner,
        harness=harness,
        runtime_id=getattr(agent, "runtime_id", None),
        # NULL = follows the runtime: copying the agent's model of today
        # froze it (live 16.12.2026, see follow_models).
        model=None,
        workspace_path=None if place else getattr(agent, "workspace_path", None),
        legacy_agent_id=agent.id,
        agent_default=False,
        native_session_id=str(uuid.uuid4()) if style == "cli" else None,
        next_seq=1,
        pinned=False,
        created_at=now,
        core_since=now if core else None,
    )
    if place:
        if not core:
            raise ValueError("only a chat of the core has a place of its own")
        from app.models.chat_place import ChatPlace

        row = ChatPlace()
        session.add(row)
        await session.flush()
        chat.place_id = row.id
    session.add(chat)
    await session.flush()
    return chat


async def _move_session(session: AsyncSession, row: ChatSession, target: Chat) -> int:
    """Moves one session row and its events into ``target``. Returns the
    events moved."""
    from app.services.chat_core import ingest
    from app.services.chat_core import shadow as core_shadow

    moved = await core_write.move_entries(session, row.id, target.id, row.id)
    await session.execute(
        update(ChatSession.__table__)
        .where(ChatSession.__table__.c.id == row.id)
        .values(chat_id=target.id, imported_bytes=0)
    )
    if row.writer == core_write.CORE:
        if target.core_since is None and not core_shadow.is_shadow(session):
            # It only looked like one of a moved chat. Nobody has moved this
            # one, so today's writers and the shadow begin it anew.
            from app.services.chat_core import handover

            await handover.give_back_session(session, row, target)
            return moved
        # What is open there goes with it.
        for chat_id in (row.chat_id, target.id):
            await core_write.refresh_state(session, chat_id)
        await ingest.ask_again(session, target.id, row.id)
    row.chat_id = target.id
    row.imported_bytes = 0
    return moved


async def _rows_of(session: AsyncSession, chat: Chat, native: str) -> tuple[ChatSession | None, list[ChatSession]]:
    """The chat's own row of a native session, and those of the agent's other
    chats, as the database has them now."""
    await session.flush()
    rows = (
        await session.exec(
            select(ChatSession)
            .join(Chat, Chat.id == ChatSession.chat_id)
            .where(Chat.legacy_agent_id == chat.legacy_agent_id, ChatSession.native_session_id == native,
                   # Neither way between an agent's chats and a chat's own place (ADR-121).
                   Chat.place_id.is_(None) if chat.place_id is None else Chat.place_id == chat.place_id)
            .order_by(ChatSession.created_at.asc())
            .execution_options(populate_existing=True)
        )
    ).all()
    return next((r for r in rows if r.chat_id == chat.id), None), [r for r in rows if r.chat_id != chat.id]


async def merge_strays(session: AsyncSession, chat: Chat) -> tuple[int, int]:
    """Makes a pinned chat the ONLY home of its native session, by native id
    and not by row: every ``chat_sessions`` row of the agent with that
    native id in another chat is moved in (or merged into the chat's own
    row and deleted), and events of the chat's own row that a writer put
    into another chat come over too. Covers the pin race in both shapes —
    a writer that cached the row before the pin moved it, and a writer that
    resolved the default chat before the pin and created a NEW row there.
    Only pinned chats; the default chat has nothing to collect. Returns
    ``(events moved, rows or events repaired)``. Does not commit."""
    native = chat.native_session_id
    if chat.agent_default or not native or chat.legacy_agent_id is None:
        return 0, 0
    own, strays = await _rows_of(session, chat, native)
    moved = touched = 0
    table = ChatEvent.__table__
    if strays and own is None and chat.core_since is not None:
        # What today's writers read of it stays outside.
        await _leave_to_core(session, chat, native)
    if strays:
        # The receiving chat first, then the ones that give (chat_core.write),
        # and all of them before a session row is touched: a writer that has
        # its chat's lock waits for the row, and would wait for ever.
        await core_write.lock_chat(session, chat.id)
        for chat_id in sorted({row.chat_id for row in strays}):
            await core_write.lock_chat(session, chat_id)
        # Looked at again, now that nobody else can: a binding and an import
        # come at the same moment, and the second one would take the row that
        # the first has brought here for a stray.
        await session.refresh(chat, ["core_since"])
        own, strays = await _rows_of(session, chat, native)
    # What was open there goes along: that chat is no longer at work on it.
    left = sorted({row.chat_id for row in strays if row.writer == core_write.CORE} - {chat.id})
    for row in strays:
        if own is None:
            touched += 1
            moved += await _move_session(session, row, chat)
            own = row
            continue
        if own.writer == core_write.CORE and row.writer != core_write.CORE:
            # The core has it under its own keys, except what is older than
            # its journal.
            from app.services.chat_core import handover

            moved += await handover.take_late_rows(session, chat, row.id, own.id, native)
        elif row.transcript_path and own.transcript_path and row.transcript_path != own.transcript_path:
            # Another file of the same session (omp's own file vs the
            # bridge's copy): its entry ids differ, merging would double
            # every turn. Drop the copy's transcript rows, re-read the
            # chat's own file; the rows MC wrote itself are in no file and
            # move over below.
            await core_write.remove_entries(
                session, table.c.session_id == row.id, transcript_rows(table.c.source_key), core_write.not_core()
            )
        touched += 1
        moved += await core_write.move_entries(session, row.id, chat.id, own.id)
        # Anything left under the stray row is a key the chat already has.
        await core_write.remove_entries(session, table.c.session_id == row.id)
        if row.writer is not None and own.writer is None:
            # The place in the journal goes with the rows.
            for column in ("writer", "journal_offset", "journal_n", "journal_tail", "journal_state",
                           "words_from", "words_since", "last_error", "last_error_at"):
                setattr(own, column, getattr(row, column))
        elif row.writer is not None and row.last_error:
            own.last_error, own.last_error_at = row.last_error, row.last_error_at
        await session.execute(delete(ChatSession.__table__).where(ChatSession.__table__.c.id == row.id))
        own.imported_bytes = 0
        session.add(own)
    if own is not None:
        # A writer that cached the row before a pin moved it.
        if own.writer == core_write.CORE:
            from app.services.chat_core import handover

            here = select(func.count()).select_from(table).where(table.c.session_id == own.id, table.c.chat_id != chat.id)
            late = (await session.execute(here)).scalar_one()
            if late:
                moved += await handover.take_late_rows(session, chat, own.id, own.id, native)
                touched += late
        else:
            own_strays = await core_write.move_entries(session, own.id, chat.id, own.id)
            moved += own_strays
            touched += own_strays
    if touched:
        await session.flush()
        for chat_id in left:
            await core_write.refresh_state(session, chat_id)
        if own is not None and own.writer == core_write.CORE:
            from app.services.chat_core import ingest

            await core_write.refresh_state(session, chat.id)
            await ingest.ask_again(session, chat.id, own.id)
    return moved, touched


async def pin_native_session(session: AsyncSession, chat: Chat, native_session_id: str) -> int:
    """Binds ``chat`` to one native session of its agent (omp: the id ACP
    ``session/new`` returned). Idempotent for the same id. Every row of that
    session another chat of the agent already recorded (the sweep was
    faster, or a writer raced the pin) moves over with its events
    (:func:`merge_strays`). Returns the events moved. Does not commit."""
    import re

    native = native_session_id or ""
    if not re.match(NATIVE_ID_PATTERN, native):
        raise ChatRecordInvalid("bad_native_session_id")
    if chat.agent_default or chat.legacy_agent_id is None and chat.place_id is None:
        raise ChatRecordConflict("default_chat")
    if chat.native_session_id == native:
        return 0
    if chat.native_session_id is not None:
        # A switch (ADR-105) re-pins through its result route, only once
        # the new session answered; a pin before that would move the chat
        # off its old session early (F2). Say so instead of already_pinned.
        pending = (
            await session.exec(
                select(ChatEvent.payload).where(ChatEvent.chat_id == chat.id, ChatEvent.kind == "switch")
            )
        ).all()
        if _has_pending_switch(pending):
            raise ChatRecordConflict("switch_pending")
        raise ChatRecordConflict("already_pinned")
    # A chat with a place of its own whose agent is gone: no other chat can
    # name a session of its place (ADR-121).
    owner = await pinned_chat_id(session, chat.legacy_agent_id, native) if chat.legacy_agent_id else None
    if owner is not None and owner != chat.id:
        raise ChatRecordConflict("pinned_by_other_chat")
    chat.native_session_id = native
    session.add(chat)
    await session.flush()
    moved, touched = await merge_strays(session, chat)
    if touched:
        await session.execute(
            update(Chat.__table__)
            .where(Chat.__table__.c.id == chat.id)
            .values(last_activity_at=func.coalesce(Chat.__table__.c.last_activity_at, utcnow()))
        )
    return moved


async def pinned_chat_id(session: AsyncSession, agent_id: uuid.UUID, native_session_id: str) -> uuid.UUID | None:
    """The chat that owns this native session of the agent, or ``None``
    (= the default chat). Owner = the chat that pins it now (one lookup on
    ``uq_chats_agent_native``), else a non-default chat that recorded it
    and switched away from it (ADR-105): a switch re-pins the chat to the
    new session, and without this the old one would fall back to the
    default chat and be imported a second time there.
    A chat with a place of its own (ADR-121) is never one of the agent's: what
    the agent's files name cannot reach it, whatever they say."""
    native = native_session_id[:200]
    chats = Chat.__table__
    pinned = (
        await session.execute(
            sa_select(chats.c.id).where(chats.c.legacy_agent_id == agent_id, chats.c.place_id.is_(None),
                                        chats.c.native_session_id == native)
        )
    ).scalar_one_or_none()
    if pinned is not None:
        return pinned
    sessions = ChatSession.__table__
    return (
        await session.execute(
            sa_select(sessions.c.chat_id)
            .join(chats, chats.c.id == sessions.c.chat_id)
            .where(
                chats.c.legacy_agent_id == agent_id,
                chats.c.place_id.is_(None),
                chats.c.agent_default.is_(False),
                sessions.c.native_session_id == native,
            )
            .order_by(sessions.c.created_at.asc())
            .limit(1)
        )
    ).scalar_one_or_none()


def _has_pending_switch(payloads: Iterable[Any]) -> bool:
    return any(isinstance(p, dict) and p.get("status") == "pending" for p in payloads)


def _owned_default(chat: Chat) -> bool:
    """The default chat of an agent that still exists. Without its agent
    (the column is NULL after the agent's deletion) nothing routes into it."""
    return bool(chat.agent_default and chat.legacy_agent_id is not None)


async def update_chat(
    session: AsyncSession,
    chat: Chat,
    *,
    title: str | None = None,
    archived: bool | None = None,
    pinned: bool | None = None,
) -> Chat:
    """Rename, archive / unarchive, pin a chat. The default chat of an agent
    cannot be archived: the importer would keep writing into a hidden chat.
    A default chat whose agent is gone has no importer and may be archived.
    Does not commit."""
    before = (chat.title, chat.archived_at)
    if title is not None:
        clean = title.strip()
        if not clean:
            raise ChatRecordInvalid("empty_title")
        chat.title = clean[:200]
    if archived is not None:
        if archived and _owned_default(chat):
            raise ChatRecordConflict("default_chat")
        chat.archived_at = utcnow() if archived else None
    if pinned is not None:
        chat.pinned = bool(pinned)
    session.add(chat)
    await session.flush()
    if (chat.title, chat.archived_at) != before:
        await core_write.say_again(session, chat.id)
        await session.refresh(chat)
    return chat


# ── Delete from the chat list (soft delete, undo, purge) ─────────────────

#: Bumped by every delete / restore in this process: the live sink's cached
#: "is this chat deleted?" answers (LiveRecorder._chat_deleted) go stale.
_DELETE_GENERATION = 0
#: How long the live sink trusts a cached answer without a bump (a delete
#: from another process, which the single-worker backend does not have).
DELETED_CHECK_SECONDS = 5.0


def _bump_delete_generation() -> None:
    global _DELETE_GENERATION
    _DELETE_GENERATION += 1


def _bump_now_and_after_commit(session: AsyncSession) -> None:
    """Bumps at the flush and once more when the caller commits: a live
    event read between the two saw the old row and must look again."""
    from sqlalchemy import event as sa_event

    _bump_delete_generation()
    sync = getattr(session, "sync_session", None)
    if sync is not None:
        sa_event.listen(sync, "after_commit", lambda _s: _bump_delete_generation(), once=True)


#: Days a deleted chat can still be restored before the purge removes its
#: record. The list's undo toast offers it for seconds; the API for this long.
PURGE_AFTER_DAYS = 30


async def _is_deleted(session: AsyncSession, chat_id: uuid.UUID) -> bool:
    chats = Chat.__table__
    deleted = (
        await session.execute(sa_select(chats.c.deleted_at).where(chats.c.id == chat_id))
    ).scalar_one_or_none()
    return deleted is not None


async def delete_chat(session: AsyncSession, chat: Chat) -> Chat:
    """Soft-deletes a chat: hidden from the list, search and history until
    :func:`restore_chat` or the purge. Archived in the same instant, so every
    guard that keeps an archived chat quiet (follower, runners) holds; a chat
    archived before keeps its own ``archived_at``. The agent's default chat
    cannot be deleted (the importer and the live sink route every session
    nobody pinned into it). Once its agent is gone the default chat is an
    ordinary one. The native transcript files are not touched.
    Does not commit."""
    if _owned_default(chat):
        raise ChatRecordConflict("default_chat")
    if chat.deleted_at is not None:
        return chat
    now = utcnow()
    chat.deleted_at = now
    if chat.archived_at is None:
        chat.archived_at = now
    session.add(chat)
    await session.flush()
    mark_changed(session, chat.id)  # open streams end now
    _bump_now_and_after_commit(session)
    return chat


async def delete_chats_of_agent(session: AsyncSession, agent_id: uuid.UUID) -> int:
    """The agent is being deleted: every chat of it, the default one too,
    goes into the normal soft delete (restorable until the purge) instead of
    staying behind without an owner. Returns how many were deleted. Does not
    commit. A chat with a place of its own is not the agent's: it was only
    begun on it, and it stays and works without it (its link becomes NULL,
    ADR-121)."""
    chats = (
        await session.exec(
            select(Chat).where(Chat.legacy_agent_id == agent_id, Chat.deleted_at.is_(None), Chat.place_id.is_(None))
        )
    ).all()
    now = utcnow()
    for chat in chats:
        chat.deleted_at = now
        if chat.archived_at is None:
            chat.archived_at = now
        session.add(chat)
    if chats:
        await session.flush()
        for chat in chats:
            mark_changed(session, chat.id)
        _bump_now_and_after_commit(session)
    return len(chats)


class ChatRecordGone(ChatRecordError):
    status = 410


async def _held(session: AsyncSession, chat: Chat) -> Chat | None:
    """The chat's row locked and read again: a restore and a purge of one
    chat never both go through on what they read before."""
    return (await session.exec(select(Chat).where(Chat.id == chat.id).with_for_update()
                               .execution_options(populate_existing=True))).first()


async def restore_chat(session: AsyncSession, chat: Chat) -> Chat:
    """Undo of :func:`delete_chat` until the purge. Unarchives only what the
    delete archived. Does not commit."""
    if await _held(session, chat) is None:
        raise ChatRecordGone("purged")
    if chat.purged_at is not None:
        raise ChatRecordGone("purged")
    if chat.deleted_at is None:
        raise ChatRecordConflict("not_deleted")
    if chat.archived_at is not None and chat.archived_at == chat.deleted_at:
        chat.archived_at = None
    chat.deleted_at = None
    session.add(chat)
    await session.flush()
    _bump_now_and_after_commit(session)
    return chat


async def purge_chat(session: AsyncSession, chat: Chat) -> None:
    """Removes a soft-deleted chat's record: its events go. A chat that
    never had a native session is dropped entirely; any other stays as a
    tombstone (no title, no events, its session rows without paths) so its
    native sessions stay routed to it and are never re-imported into the
    agent's default chat. Does not commit; ``reference_cleanup.remove_files``
    after it takes the chat's files from the disk."""
    if await _held(session, chat) is None:
        return
    if chat.deleted_at is None:
        raise ChatRecordConflict("not_deleted")
    if chat.purged_at is not None:
        return
    from app.services import chat_attachments
    from app.services.chat_core import shadow as core_shadow

    await core_write.forget_chat(session, chat.id)
    async with core_shadow.also(session, chat.id) as there:
        if there:
            await core_write.forget_chat(session, chat.id)
    files = await chat_attachments.named_by(session, ChatSentMessage.chat_id == chat.id)
    await session.execute(delete(ChatSentMessage).where(ChatSentMessage.chat_id == chat.id))
    await chat_attachments.let_go(session, files)
    await session.execute(delete(ChatSentAnswer).where(ChatSentAnswer.chat_id == chat.id))
    await session.execute(delete(ChatStop).where(ChatStop.chat_id == chat.id))
    # What a move set aside is the chat's as well: deleted is gone.
    await session.execute(delete(ChatSetAside).where(ChatSetAside.chat_id == chat.id))
    await session.execute(delete(ChatMove).where(ChatMove.chat_id == chat.id))
    sessions = ChatSession.__table__
    has_sessions = (
        await session.execute(sa_select(func.count()).select_from(sessions).where(sessions.c.chat_id == chat.id))
    ).scalar_one()
    if not has_sessions and not chat.native_session_id:
        await session.delete(chat)
        await session.flush()
        return
    # A moved one stays the core's: what its journals still have is thrown
    # away, and no import writes it. It holds no older version back.
    await session.refresh(chat)


#: So long the rows that a move of a chat took out of sight are kept.
SET_ASIDE_KEPT = timedelta(days=30)


#: In place of the hash: what this row said is forgotten.
ONLY_THE_KEY = "-"


async def forget_set_aside(session: AsyncSession, *, before: datetime) -> int:
    """Moves from before ``before``, with what they set aside, except the
    moves of a chat that is moved since it last came back. Commits. Of a
    message whose words MC still has, the bare key stays: it alone says that
    the agent has begun it, and without it the message would wait again."""
    rows, sent = ChatSetAside.__table__, ChatSentMessage.__table__
    old = sa_select(ChatMove.__table__.c.id).where(ChatMove.__table__.c.at < before)
    begun = exists().where(sent.c.chat_id == rows.c.chat_id, rows.c.source_key == "msg:" + sent.c.message_id)
    await session.execute(delete(rows).where(rows.c.move_id.in_(old), ~begun))
    await session.execute(update(rows).where(rows.c.move_id.in_(old), rows.c.payload_hash.is_distinct_from(ONLY_THE_KEY)).values(
        payload={}, search_text=None, native_ref=None, payload_bytes=0, payload_hash=ONLY_THE_KEY))
    left = sa_select(rows.c.move_id)
    # A chat that is moved keeps its moves since it last came back: they say
    # what today's copy looked like then (``ChatMove.copies``), and without
    # that the way back takes a copy with other ids for the same one.
    moves, later = ChatMove.__table__.alias("m"), ChatMove.__table__.alias("later")
    standing = sa_select(moves.c.id).where(moves.c.direction != "back", ~exists().where(
        later.c.chat_id == moves.c.chat_id, later.c.direction == "back", later.c.at > moves.c.at))
    gone = await session.execute(delete(ChatMove).where(
        ChatMove.at < before, ChatMove.id.not_in(left), ChatMove.id.not_in(standing)))
    await session.commit()
    return gone.rowcount


async def _settle_picture_marks(session: AsyncSession, now: datetime | None) -> None:
    """Before the purge: a picture folder is marked as deleted exactly when its
    agent, or the chat's own place (ADR-121), no longer exists
    (chat_media.settle_marks)."""
    from app.models.agent import Agent
    from app.models.chat_place import ChatPlace
    from app.services import chat_media

    keys = await asyncio.to_thread(chat_media.agent_keys)
    if not keys:
        return
    ids = [uuid.UUID(k) for k in keys]
    alive = [*(await session.execute(sa_select(Agent.__table__.c.id).where(Agent.__table__.c.id.in_(ids)))).scalars().all(),
             *(await session.execute(sa_select(ChatPlace.__table__.c.id).where(ChatPlace.__table__.c.id.in_(ids)))).scalars().all()]
    # The work on the folders can take long: no connection is held for it.
    await session.commit()
    await asyncio.to_thread(chat_media.settle_marks, keys, {str(a) for a in alive}, now=now)


async def purge_expired(session: AsyncSession, *, now: datetime | None = None, days: int = PURGE_AFTER_DAYS) -> int:
    """Purges every chat deleted more than ``days`` ago. Commits; returns
    the chats purged."""
    from app.services import reference_cleanup

    cutoff = (now or utcnow()) - timedelta(days=days)
    rows = (
        await session.exec(
            select(Chat).where(
                Chat.deleted_at.isnot(None), Chat.deleted_at < cutoff, Chat.purged_at.is_(None)
            )
        )
    ).all()
    purged = 0
    for chat in rows:
        # One commit per chat: never hold the locks of several chats. Asked
        # again under its lock: one restored meanwhile keeps all of it, its
        # place too.
        fresh = await _held(session, chat)
        deleted = _aware(fresh.deleted_at) if fresh is not None else None
        if fresh is None or fresh.purged_at is not None or deleted is None or deleted >= cutoff:
            await session.commit()
            continue
        purged += 1
        place_id = chat.place_id
        await purge_chat(session, chat)
        await session.commit()
        await reference_cleanup.remove_files(session)
        if place_id is not None:
            from app.services import chat_messages

            await chat_messages.delete_place(place_id)  # one that breaks off: MC's round
    # The pictures of a deleted agent leave when its chats can no longer come
    # back (marked on the agent's delete). Never blocks the purge.
    try:
        from app.services import chat_media

        await _settle_picture_marks(session, now)
        await asyncio.to_thread(chat_media.purge_marked, days=days, now=now)
    except Exception:  # noqa: BLE001
        logger.warning("Pictures of deleted agents could not be purged", exc_info=True)
    return purged


# ── Clear the history (an agent's main chat, "Verlauf leeren") ────────────


def _aware(value: datetime | None) -> datetime | None:
    """SQLite (test lane) hands timestamps back without a zone; they are UTC."""
    if value is None or value.tzinfo is not None:
        return value
    return value.replace(tzinfo=timezone.utc)


def after_clear():
    """SQL filter for a query that joins ``Chat``: only events after the
    chat's clear point (all of them when it was never cleared)."""
    return or_(Chat.cleared_at.is_(None), after_point(Chat.cleared_at))


async def clear_chat(session: AsyncSession, chat: Chat) -> datetime | None:
    """Clears a chat's history: list, history and search show only what
    comes after now. Nothing is deleted yet (undo: :func:`unclear_chat`);
    the purge removes the hidden events after :data:`PURGE_AFTER_DAYS`. The
    agent's own transcript files, its memory and its process are not
    touched. Returns the previous clear point (the undo's way back). Does
    not commit."""
    if chat.deleted_at is not None:
        raise ChatRecordConflict("deleted")
    previous = _aware(chat.cleared_at)
    chat.cleared_at = utcnow()
    session.add(chat)
    await session.flush()
    await core_write.mark_reset(session, chat.id)
    return previous


async def unclear_chat(
    session: AsyncSession, chat: Chat, previous: datetime | None, *, expected: datetime | None = None
) -> Chat:
    """Undo of :func:`clear_chat`: the clear point goes back to ``previous``
    (``None`` = never cleared; a second clear's undo returns to the first).
    ``expected`` is the clear point this undo belongs to (the clear's own
    ``clearedAt``): when a later clear has replaced it (a second device),
    409 ``superseded`` and nothing changes — the first undo must not undo
    the second clear too. 409 ``not_cleared``; 422 ``bad_previous`` for a
    point that is not before the current one; 410 ``purged`` once the purge
    window has passed (the events before the clear point may be gone). Does
    not commit."""
    current = _aware(chat.cleared_at)
    if current is None:
        raise ChatRecordConflict("not_cleared")
    expected = _aware(expected)
    if expected is not None and abs(current - expected) > timedelta(milliseconds=1):
        raise ChatRecordConflict("superseded")
    if current < utcnow() - timedelta(days=PURGE_AFTER_DAYS):
        raise ChatRecordGone("purged")
    previous = _aware(previous)
    if previous is not None and previous >= current:
        raise ChatRecordInvalid("bad_previous")
    chat.cleared_at = previous
    session.add(chat)
    await session.flush()
    await core_write.mark_reset(session, chat.id)
    return chat


async def purge_cleared(session: AsyncSession, *, now: datetime | None = None, days: int = PURGE_AFTER_DAYS) -> int:
    """Deletes the events before every clear point older than ``days``.
    Idempotent (a later run finds nothing: an event from before the clear
    point is never written again). Commits; returns the events deleted."""
    from app.services import chat_attachments, reference_cleanup
    from app.services.chat_core import shadow as core_shadow
    from app.services.chat_messages import has_entry

    cutoff = (now or utcnow()) - timedelta(days=days)
    rows = (
        await session.execute(
            sa_select(Chat.__table__.c.id, Chat.__table__.c.cleared_at).where(
                Chat.__table__.c.cleared_at.isnot(None), Chat.__table__.c.cleared_at < cutoff
            )
        )
    ).all()
    deleted = 0
    for chat_id, point in rows:
        deleted += await core_write.forget_before(session, chat_id, point)
        async with core_shadow.also(session, chat_id) as there:
            if there:
                await core_write.forget_before(session, chat_id, point)
        aside = ChatSetAside.__table__
        await session.execute(delete(aside).where(
            aside.c.chat_id == chat_id, or_(aside.c.ts <= point, and_(aside.c.ts.is_(None), aside.c.created_at <= point))))
        # The words MC sent go with their entries. One that was sent before
        # the clear and whose turn began after it keeps both.
        sent = ChatSentMessage.__table__
        gone = (sent.c.chat_id == chat_id, sent.c.accepted_at <= point, ~has_entry(session, after=point))
        files = await chat_attachments.named_by(session, *gone)
        await session.execute(delete(sent).where(*gone))
        await session.execute(delete(ChatSentAnswer).where(ChatSentAnswer.chat_id == chat_id, ChatSentAnswer.at <= point))
        await chat_attachments.let_go(session, files)
        # One commit per chat: never hold the locks of several chats.
        await session.commit()
        await reference_cleanup.remove_files(session)
    return deleted


async def main_clear_point(session: AsyncSession, agent_id: uuid.UUID) -> datetime | None:
    """The clear point of an agent's own (default) chat, or ``None`` (never
    cleared, or the record is off)."""
    if not enabled():
        return None
    chats = Chat.__table__
    value = (
        await session.execute(
            sa_select(chats.c.cleared_at).where(chats.c.legacy_agent_id == agent_id, chats.c.agent_default)
        )
    ).scalar_one_or_none()
    return _aware(value)


def cleared_history_page(history: dict[str, Any], cleared_at: datetime | None) -> dict[str, Any]:
    """The agent's own chat view reads the native transcript, not the record
    (``/agents/{id}/chat/history``): after a clear it starts after the clear
    point too. Every event at or before the point goes (an event without a
    time with the timed one before it); once one went there is nothing
    older to page back to, and the todo list from before is dropped. The session
    id carries the clear point, so an open view sees a new session, drops
    what it holds and re-seeds — and again on undo."""
    cut = _aware(cleared_at)
    if cut is None:
        return history
    events = list(history.get("events") or [])
    # Each event on its own (critic F1): transcripts step back in time, so a
    # positional cut at the last old line would hide newer messages before
    # it. A line without a time goes with the timed line before it (the
    # first timed line on the page for the ones that lead it).
    old: list[bool | None] = []
    for ev in events:
        ts = parse_ts(ev.get("ts")) if isinstance(ev, dict) else None
        old.append(None if ts is None else _aware(ts) <= cut)
    first = next((o for o in old if o is not None), False)
    kept: list[Any] = []
    current = first
    for ev, is_old in zip(events, old):
        if is_old is not None:
            current = is_old
        if not current:
            kept.append(ev)
    out = dict(history)
    out["events"] = kept
    if any(old):
        out["hasMore"] = False
    todos = out.get("todos")
    if isinstance(todos, dict):
        tts = parse_ts(todos.get("ts"))
        if tts is None or _aware(tts) <= cut:
            out["todos"] = None
    session_info = dict(out.get("session") or {})
    session_info["sessionId"] = f"{session_info.get('sessionId') or ''}~cleared-{int(cut.timestamp())}"
    out["session"] = session_info
    return out


async def resume_plan(session: AsyncSession, chat: Chat) -> dict[str, Any]:
    """What the harness side must do to put this chat's own session in
    front of the model: ``start`` a new one or ``resume`` the pinned one.
    Only data — nothing is started here."""
    style = RESUME_STYLE.get(chat.harness or "")
    native = chat.native_session_id
    started = False
    if native:
        started = (
            await session.exec(
                select(ChatSession.id).where(
                    ChatSession.chat_id == chat.id,
                    ChatSession.native_session_id == native,
                )
            )
        ).first() is not None
    plan: dict[str, Any] = {
        "chatId": str(chat.id),
        "harness": chat.harness,
        "style": style,
        "nativeSessionId": native,
        "agentDefault": chat.agent_default,
        "action": "resume" if started or (style == "acp" and native) else "start",
    }
    if chat.agent_default:
        # The default chat follows the agent's process as today (newest file).
        plan["action"] = "follow_agent"
    elif style == "cli" and native:
        plan["claudeArgs"] = ["--resume", native] if started else ["--session-id", native]
    elif style == "acp":
        plan["acp"] = {"method": "session/load", "sessionId": native} if native else {"method": "session/new"}
    return plan


def model_pinned(chat: Chat) -> bool:
    """``chats.model`` set = someone picked this model for the chat (a chat
    switch); NULL = the chat follows its runtime."""
    return bool((chat.model or "").strip())


async def follow_models(session: AsyncSession, chats: list[Chat]) -> dict[uuid.UUID, str | None]:
    """The model each chat runs as MC knows it, by chat id.

    A pick (:func:`model_pinned`) wins. Otherwise the chat follows its
    runtime: the runtime's current model (a recipe switch updates the row),
    else — only on the agent's own runtime — the agent's model (runtimes that
    name no model, e.g. Claude), else None: unknown is shown as unknown,
    never as a name from before a switch (live 16.12.2026: a chat created on
    the 12th said GLM after the runtime moved to DeepSeek on the 15th)."""
    from app.models.agent import Agent
    from app.models.runtime import Runtime

    follow = [c for c in chats if not model_pinned(c)]
    runtime_ids = {c.runtime_id for c in follow if c.runtime_id is not None}
    agent_ids = {c.legacy_agent_id for c in follow if c.legacy_agent_id is not None}
    runtime_model: dict[uuid.UUID, str | None] = {}
    if runtime_ids:
        for rid, model in (await session.exec(
            select(Runtime.id, Runtime.model_identifier).where(Runtime.id.in_(runtime_ids))
        )).all():
            runtime_model[rid] = model
    agent_pair: dict[uuid.UUID, tuple[uuid.UUID | None, str | None]] = {}
    if agent_ids:
        for aid, rid, model in (await session.exec(
            select(Agent.id, Agent.runtime_id, Agent.model).where(Agent.id.in_(agent_ids))
        )).all():
            agent_pair[aid] = (rid, model)
    out: dict[uuid.UUID, str | None] = {}
    for chat in chats:
        if model_pinned(chat):
            out[chat.id] = chat.model
            continue
        model = (runtime_model.get(chat.runtime_id) or "").strip() if chat.runtime_id else ""
        if not model:
            agent_rt, agent_model = agent_pair.get(chat.legacy_agent_id, (None, None))
            if agent_rt == chat.runtime_id:
                model = (agent_model or "").strip()
        out[chat.id] = model or None
    return out


async def chat_view(session: AsyncSession, chat: Chat) -> dict[str, Any]:
    """:func:`chat_out` with the model the chat runs now (:func:`follow_models`)
    and the title the chat is called by (:func:`shown_titles`)."""
    return chat_out(chat, model=(await follow_models(session, [chat])).get(chat.id), title=(await shown_titles(session, [chat]))[chat.id])


async def box_names(session: AsyncSession, chats: Iterable[Chat]) -> dict[uuid.UUID, str | None]:
    """The box each chat's runtime runs on, by runtime id, as the composer
    names it (head, then the workers: "Box A + Box B"); None when the runtime
    has no host (cloud). Stored rows only, never a probe; two queries for the
    whole list."""
    from app.models.host import Host
    from app.models.runtime import Runtime
    from app.models.runtime_host import RuntimeHost

    ids = {c.runtime_id for c in chats if c.runtime_id is not None}
    if not ids:
        return {}
    names: dict[uuid.UUID, list[str]] = {}
    heads: dict[uuid.UUID, uuid.UUID | None] = {}
    for rid, hid, name in (await session.exec(
        select(Runtime.id, Runtime.host_id, Host.display_name)
        .outerjoin(Host, Host.id == Runtime.host_id)
        .where(Runtime.id.in_(ids))
    )).all():
        heads[rid] = hid
        if name:
            names[rid] = [name]
    for rid, hid, role, name in (await session.exec(
        select(RuntimeHost.runtime_id, RuntimeHost.host_id, RuntimeHost.role, Host.display_name)
        .join(Host, Host.id == RuntimeHost.host_id)
        .where(RuntimeHost.runtime_id.in_(ids))
        .order_by(RuntimeHost.node_rank)
    )).all():
        if rid in names and hid != heads.get(rid) and role == "worker" and name and name not in names[rid]:
            names[rid].append(name)
    return {rid: " + ".join(n) for rid, n in names.items()}


async def shown_titles(session: AsyncSession, chats: Iterable[Chat]) -> dict[uuid.UUID, str]:
    """What each chat is called wherever it is shown (list, header, search):
    ``chat_core/title.py``, and where that finds nothing the title the row
    holds (the agent's name, which a client numbers: "Alpha · chat 3")."""
    from app.services.chat_core.title import titles_of

    chats = list(chats)
    named = await titles_of(session, chats)
    return {c.id: named.get(c.id) or c.title for c in chats}


def _paused(chat: Chat) -> bool:
    from app.services.chat_core import home

    return home.paused(chat)


def chat_out(chat: Chat, *, model: str | None = None, title: str | None = None) -> dict[str, Any]:
    """``model``: what :func:`follow_models` says — callers that have no
    session at hand get the pick only (None for a following chat). ``title``:
    what :func:`shown_titles` says; without it the row's own."""
    pinned = model_pinned(chat)
    return {
        "id": str(chat.id),
        "title": title or chat.title,
        "harness": chat.harness,
        "model": chat.model if pinned else model,
        "modelPinned": pinned,
        "runtimeId": str(chat.runtime_id) if chat.runtime_id else None,
        "legacyAgentId": str(chat.legacy_agent_id) if chat.legacy_agent_id else None,
        "agentDefault": bool(chat.agent_default),
        "nativeSessionId": chat.native_session_id,
        "ownerUserId": str(chat.owner_user_id) if chat.owner_user_id else None,
        "pinned": chat.pinned,
        "archived": chat.archived_at is not None,
        "deleted": chat.deleted_at is not None,
        "core": chat.core_since is not None,
        "paused": _paused(chat),
        "clearedAt": chat.cleared_at.isoformat() if chat.cleared_at else None,
        "lastActivityAt": chat.last_activity_at.isoformat() if chat.last_activity_at else None,
        # Stable order of an agent's chats (the chat list numbers them by it;
        # the list itself is sorted by activity).
        "createdAt": chat.created_at.isoformat() if chat.created_at else None,
    }


# ── Read side ────────────────────────────────────────────────────────────


def _visible(user: Any, *, include_deleted: bool = False):
    """Chats without an owner (imported from agents) are visible to every
    signed-in user, like the agent chats today; owned chats to their owner
    and admins. A chat deleted in the list is visible to nobody (list,
    search, history) — only the restore and purge routes ask for it."""
    live = True if include_deleted else Chat.deleted_at.is_(None)
    if getattr(user, "role", None) == "admin":
        return live
    owned = or_(Chat.owner_user_id.is_(None), Chat.owner_user_id == getattr(user, "id", None))
    return owned if live is True else and_(live, owned)


def visible_to(user: Any):
    """The same rule as the chat list: the clause for the chats ``user`` may
    see (``True`` = no limit)."""
    return _visible(user)


async def list_chats(
    session: AsyncSession, user: Any, *, limit: int = 100, agent_id: uuid.UUID | None = None
) -> list[dict[str, Any]]:
    counts = (
        select(
            ChatEvent.chat_id.label("chat_id"),
            func.count().label("events"),
        )
        .join(Chat, Chat.id == ChatEvent.chat_id)
        .where(after_clear())
        .group_by(ChatEvent.chat_id)
        .subquery()
    )
    sessions = (
        select(
            ChatSession.chat_id.label("chat_id"),
            func.count().label("sessions"),
            func.count(ChatSession.last_error).label("failed"),
        )
        .group_by(ChatSession.chat_id)
        .subquery()
    )
    q = (
        select(Chat, counts.c.events, sessions.c.sessions, sessions.c.failed)
        .outerjoin(counts, counts.c.chat_id == Chat.id)
        .outerjoin(sessions, sessions.c.chat_id == Chat.id)
        .where(Chat.archived_at.is_(None))
        .order_by(Chat.last_activity_at.desc().nulls_last(), Chat.created_at.desc())
        .limit(limit)
    )
    if agent_id is not None:
        q = q.where(Chat.legacy_agent_id == agent_id)
    visible = _visible(user)
    if visible is not True:
        q = q.where(visible)
    rows = (await session.exec(q)).all()
    from app.services import chat_turn_state

    # busy / idle / stale from each chat's current session file — read, not
    # stored, so a chat nobody has open shows its state too.
    states = await chat_turn_state.turn_states(session, [r[0] for r in rows])
    models = await follow_models(session, [r[0] for r in rows])
    titles = await shown_titles(session, [r[0] for r in rows])
    boxes = await box_names(session, [r[0] for r in rows])
    # The catalogue's own names for the models (no probe, nothing made up).
    from app.services import model_catalog

    labels = await model_catalog.known_display_names()
    from app.services.harness_compat import HARNESS_LABELS

    out = []
    for chat, events, n_sessions, failed in rows:
        base = chat_out(chat, model=models.get(chat.id), title=titles[chat.id])
        out.append(
            {
                **chat_turn_state.with_state(base, states.get(chat.id)),
                "events": int(events or 0),
                "sessions": int(n_sessions or 0),
                # Sessions whose last import failed — "record incomplete".
                "failedSessions": int(failed or 0),
                # What runs the chat, for the list's second line: the
                # program's display name and the box (no probe).
                "harnessLabel": HARNESS_LABELS.get(chat.harness or "", chat.harness or None),
                "boxName": boxes.get(chat.runtime_id) if chat.runtime_id else None,
                "modelLabel": labels.get(base.get("model") or ""),
            }
        )
    return out


async def get_chat(
    session: AsyncSession, user: Any, chat_id: uuid.UUID, *, include_deleted: bool = False
) -> Chat | None:
    q = select(Chat).where(Chat.id == chat_id)
    visible = _visible(user, include_deleted=include_deleted)
    if visible is not True:
        q = q.where(visible)
    return (await session.exec(q)).first()


def _event_out(ev: ChatEvent) -> dict[str, Any]:
    return {
        "id": str(ev.id),
        "seq": ev.seq,
        "sessionId": str(ev.session_id),
        "event": ev.payload,
    }


async def chat_history(
    session: AsyncSession,
    chat_id: uuid.UUID,
    *,
    limit: int = 200,
    before: uuid.UUID | None = None,
    kinds: Iterable[str] | None = None,
    session_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """The newest ``limit`` events of a chat (oldest first), or the page
    right before event ``before`` — order is (ts, seq) across all sessions.
    ``kinds`` = only events of these kinds (the switch cards of a long chat
    sit far behind its newest page); paging works the same inside them.
    ``session_id`` = only the events of that session of the chat (an earlier
    lead session read on its own, ADR-106); the caller checks it belongs to
    the chat."""
    cleared = (
        await session.execute(sa_select(Chat.__table__.c.cleared_at).where(Chat.__table__.c.id == chat_id))
    ).scalar_one_or_none()
    rows, has_more = await core_read.page(
        session, chat_id, cleared, limit=limit, before=before, kinds=kinds or (), session_id=session_id
    )
    sessions = (await session.exec(
        select(ChatSession)
        .where(ChatSession.chat_id == chat_id)
        .order_by(ChatSession.started_at.asc().nulls_last())
    )).all()
    return {
        "events": [_event_out(r) for r in rows],
        "hasMore": has_more,
        "sessions": [
            {
                "id": str(s.id),
                "harness": s.harness,
                "model": s.model,
                "place": s.place,
                "nativeSessionId": s.native_session_id,
                "startedAt": s.started_at.isoformat() if s.started_at else None,
                "error": s.last_error,
                "errorAt": s.last_error_at.isoformat() if s.last_error_at else None,
            }
            for s in sessions
        ],
    }


#: The first user line of a session is cut to this many characters.
FIRST_LINE_MAX = 120


def first_line_of(text: str | None, max_len: int = FIRST_LINE_MAX) -> str | None:
    """The first non-empty line, whitespace joined, cut at a word boundary
    with "…" when longer than ``max_len``. ``None`` for empty text."""
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if not line:
            continue
        if len(line) <= max_len:
            return line
        cut = line[: max_len - 1]
        space = cut.rfind(" ")
        if space >= max_len // 2:
            cut = cut[:space]
        return cut.rstrip() + "…"
    return None


async def session_summaries(session: AsyncSession, chat: Chat, *, limit: int = 100) -> list[dict[str, Any]]:
    """One row per session of ``chat``, newest start first (ADR-106: the
    lead's earlier sessions as a view over existing rows, no new chats).
    Each row: start (``started_at``, else its first visible event), last
    activity and number of events after the chat's clear point, the first
    real user line (no subagent prompt) shortened, and ``current`` — the
    session the chat drives now (its pinned native session, else the newest).
    A session whose events all lie before the clear point, and that did not
    start after it, is hidden like its events. ``chat_sessions.ended_at`` is
    never written, so the end is the last event's time."""
    visible = [ChatEvent.chat_id == chat.id]
    if chat.cleared_at is not None:
        visible.append(after_point(chat.cleared_at))
    stats = (await session.exec(
        select(
            ChatEvent.session_id,
            func.count(),
            func.min(ChatEvent.ts),
            func.max(ChatEvent.ts),
        )
        .where(*visible)
        .group_by(ChatEvent.session_id)
    )).all()
    by_session = {sid: (int(n), first, last) for sid, n, first, last in stats}
    rows = (await session.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).all()
    cleared = _aware(chat.cleared_at)
    out: list[dict[str, Any]] = []
    for s in rows:
        n, first_ts, last_ts = by_session.get(s.id, (0, None, None))
        started = _aware(s.started_at) or _aware(first_ts)
        if cleared is not None and n == 0 and (started is None or started <= cleared):
            continue
        out.append({"_row": s, "events": n, "startedAt": started, "lastActivityAt": _aware(last_ts)})
    out.sort(key=lambda r: (r["startedAt"] or datetime.min.replace(tzinfo=timezone.utc)), reverse=True)
    out = out[:limit]
    current_native = chat.native_session_id
    if current_native is None or not any(r["_row"].native_session_id == current_native for r in out):
        current_native = out[0]["_row"].native_session_id if out else None
    result = []
    for r in out:
        s = r.pop("_row")
        line = None
        if r["events"]:
            sidechain = func.coalesce(ChatEvent.payload["sidechain"].as_boolean(), false())
            first_user = (await session.exec(
                select(ChatEvent.search_text)
                .where(
                    *visible,
                    ChatEvent.session_id == s.id,
                    ChatEvent.kind == "message",
                    ChatEvent.role == "user",
                    sidechain == false(),
                )
                .order_by(ChatEvent.ts.asc().nulls_last(), ChatEvent.seq.asc())
                .limit(5)
            )).all()
            for text in first_user:
                line = first_line_of(text)
                if line:
                    break
        result.append({
            "id": str(s.id),
            "harness": s.harness,
            "model": s.model,
            "place": s.place,
            "nativeSessionId": s.native_session_id,
            "startedAt": r["startedAt"].isoformat() if r["startedAt"] else None,
            "lastActivityAt": r["lastActivityAt"].isoformat() if r["lastActivityAt"] else None,
            "events": r["events"],
            "firstUserLine": line,
            "current": s.native_session_id == current_native,
            "error": s.last_error,
        })
    return result


async def search(session: AsyncSession, user: Any, query: str, *, limit: int = 50) -> list[dict[str, Any]]:
    """Search across every visible chat. Postgres: full-text (``simple``
    configuration, GIN index from migration 0227); SQLite (tests): a plain
    case-insensitive substring match."""
    query = (query or "").strip()
    if not query:
        return []
    dialect = session.bind.dialect.name if session.bind is not None else "postgresql"
    q = (
        select(ChatEvent, Chat.title)
        .join(Chat, Chat.id == ChatEvent.chat_id)
        .where(Chat.archived_at.is_(None), after_clear())
    )
    if dialect == "postgresql":
        doc = func.to_tsvector("simple", func.coalesce(ChatEvent.search_text, ""))
        tsq = func.plainto_tsquery("simple", query)
        q = q.where(doc.op("@@")(tsq)).order_by(func.ts_rank(doc, tsq).desc(), ChatEvent.ts.desc())
    else:
        q = q.where(ChatEvent.search_text.ilike(f"%{query}%")).order_by(ChatEvent.ts.desc())
    visible = _visible(user)
    if visible is not True:
        q = q.where(visible)
    q = q.limit(limit)
    out = []
    found = (await session.exec(q)).all()
    chats = (await session.exec(select(Chat).where(Chat.id.in_({ev.chat_id for ev, _ in found})))).all() if found else []
    titles = await shown_titles(session, chats)
    for ev, title in found:
        title = titles.get(ev.chat_id, title)
        text = ev.search_text or ""
        idx = text.lower().find(query.lower().split()[0]) if query.split() else -1
        start = max(0, idx - 60) if idx >= 0 else 0
        out.append(
            {
                "chatId": str(ev.chat_id),
                "chatTitle": title,
                "eventId": str(ev.id),
                "kind": ev.kind,
                "ts": ev.ts.isoformat() if ev.ts else None,
                "snippet": text[start : start + 200],
            }
        )
    return out
