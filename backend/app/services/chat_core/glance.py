"""What each chat of a person does right now, in one look (``GET
/api/v1/chat-record/chats/live``), for the chat list.

Same sources as the step chain inside a chat, and nothing else: the state
document says whether a chat works or waits (``state.document``), the running
part in the session's open file (``live.read``) says which step. A step that
is not known is ``None``, never a guess; a chat of which nothing is known is
not listed at all.

Only a kind and, for a step on a file, the last part of its name leave here:
no command, no pattern, no address, no path. The view masks the name once more
with the same function the chat uses.
"""
from __future__ import annotations

import asyncio
import logging
import re
import uuid
from typing import Any

from sqlalchemy import func, or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.models.chat_record import Chat, ChatEvent
from app.services import chat_journals, chat_record
from app.services.chat_core import live, state, values

logger = logging.getLogger(__name__)

#: At most so many chats are looked at.
MAX_CHATS = 500
#: An open file larger than this says nothing here: the list is asked every
#: couple of seconds, the chat itself reads the whole file.
FILE_BYTES = 512 * 1024
#: A file name is cut after so many characters.
NAME_CHARS = 80
#: How many open files are read at the same time.
_AT_ONCE = 8

#: The command that has the program summarise the chat (the view's ``isCompactCommand``).
_COMPACT = re.compile(r"/compact(?:\s|$)")

#: The steps on a file say its name.
_FILE_KINDS = ("read", "edit", "delete", "move")


def _name_of(value: Any) -> str | None:
    """The last part of a path, cut with an ellipsis; ``None`` unless it is one."""
    if not isinstance(value, str):
        return None
    last = value.replace("\\", "/").rstrip("/").rsplit("/", 1)[-1].strip()
    if not last:
        return None
    return last if len(last) <= NAME_CHARS else last[: NAME_CHARS - 1] + "…"


def _tool_step(event: dict[str, Any]) -> dict[str, Any]:
    if event.get("status") == "writing":
        # Its input is still being written: the chain calls it a tool as well.
        return {"kind": "other", "target": None}
    helpers = event.get("helpers")
    if isinstance(helpers, list) and any(isinstance(h, dict) and h.get("status") == "running" for h in helpers):
        return {"kind": "agent", "target": None}
    kind = event.get("tool_kind")
    # A tool of the sort "think" is a tool in the chain, not its thinking.
    kind = kind if kind in values.TOOL_KINDS and kind != "think" else "other"
    target = None
    if kind in _FILE_KINDS:
        given = event.get("input") if isinstance(event.get("input"), dict) else {}
        places = event.get("locations") if isinstance(event.get("locations"), list) else []
        first = places[0] if places else None
        # The same order as the step chain's own line (``objectOf``).
        target = _name_of(given.get("path") or first) if kind == "read" else _name_of(first or given.get("path"))
    return {"kind": kind, "target": target}


def step_of(parts: list[dict[str, Any]], open_turns: set[str]) -> dict[str, Any] | None:
    """The step that runs now: that of the newest part of an open turn. A part
    that is finished says nothing about now, so with it the newest, nothing is
    known."""
    for part in reversed(parts):
        if part.get("turn") not in open_turns:
            continue
        event = part["event"]
        kind = event.get("kind")
        if kind == "tool":
            return _tool_step(event) if event.get("status") in ("running", "writing") else None
        if kind == "thinking":
            return {"kind": "think", "target": None}
        if kind == "message" and event.get("role") == "assistant":
            return {"kind": "say", "target": None}
        return None
    return None


async def _step(file: live.OpenFile, open_turns: set[str], gate: asyncio.Semaphore) -> dict[str, Any] | None:
    async with gate:
        found = await asyncio.to_thread(live.read, file, FILE_BYTES)
    return step_of(found.parts, open_turns) if found is not None else None


async def _compacting(session: AsyncSession, asked: list[tuple[uuid.UUID, str, str]]) -> set[uuid.UUID]:
    """The chats that are being summarised, of ``asked`` (chat, turn, the
    message that began the turn): the message is the command, and the turn has
    no summary yet."""
    if not asked:
        return set()
    rows = (await session.exec(
        select(ChatEvent.chat_id, ChatEvent.source_key, ChatEvent.payload)
        .where(ChatEvent.chat_id.in_({c for c, _t, _m in asked}))
        .where(ChatEvent.source_key.in_({f"msg:{m}" for _c, _t, m in asked}))
    )).all()
    said = {(chat, key) for chat, key, payload in rows
            if isinstance(payload, dict) and _COMPACT.match(str(payload.get("text") or ""))}
    open_ = {(c, t) for c, t, m in asked if (c, f"msg:{m}") in said}
    if not open_:
        return set()
    done = set((await session.exec(
        select(ChatEvent.chat_id, ChatEvent.turn_id)
        .where(ChatEvent.chat_id.in_({c for c, _t in open_}))
        .where(ChatEvent.turn_id.in_({t for _c, t in open_}))
        .where(ChatEvent.kind == "compaction")
    )).all())
    return {c for c, t in open_ if (c, t) not in done}


def _since(doc: dict[str, Any]) -> str | None:
    times = [r.get("at") for r in doc.get("requests") or [] if isinstance(r, dict) and r.get("at")]
    return min(times) if times else None


async def overview(session: AsyncSession, user: Any) -> list[dict[str, Any]]:
    """The chats of ``user`` that work or wait, each with its step. Empty
    unless the chat core is on."""
    if not chat_record.enabled() or settings.chat_core_mode != "on":
        return []
    # A chat without an open turn and without a helper can neither work nor
    # wait (``state.document``): the database leaves it out, so the state of
    # up to MAX_CHATS quiet chats is not loaded every couple of seconds. The
    # two lists are compared as text ("[]"), which both databases give for
    # an element of a JSON column.
    quiet = "[]"
    q = (
        select(Chat.id, Chat.legacy_agent_id, Chat.agent_default, Chat.state, Chat.place_id)
        .where(Chat.archived_at.is_(None))
        .where(Chat.state.is_not(None))
        .where(or_(
            func.coalesce(Chat.state["turns"].as_string(), quiet) != quiet,
            func.coalesce(Chat.state["helpers"].as_string(), quiet) != quiet,
        ))
        .order_by(Chat.last_activity_at.desc().nulls_last(), Chat.created_at.desc())
        .limit(MAX_CHATS)
    )
    visible = chat_record.visible_to(user)
    if visible is not True:
        q = q.where(visible)
    now = state.now_utc()
    listed: list[dict[str, Any]] = []
    asked: list[tuple[dict[str, Any], set[str], str]] = []
    begun: list[tuple[uuid.UUID, str, str]] = []
    places: dict[uuid.UUID, uuid.UUID | None] = {}
    for chat_id, agent_id, main, held, place_id in (await session.exec(q)).all():
        places[chat_id] = place_id
        if not isinstance(held, dict):
            continue
        try:
            doc = state.document(held, rev=0, now=now, harness=None, requested_model=None, complete=True)
        except Exception:  # noqa: BLE001 — one odd state hides no other chat
            logger.warning("chat %s: its state could not be read for the list", chat_id, exc_info=True)
            continue
        waiting = doc["turn"]["status"] == "waiting"
        if doc["working"] != "yes" and not waiting:
            continue
        row = {"chatId": str(chat_id), "agentId": str(agent_id) if agent_id else None, "main": bool(main),
               "working": doc["working"] == "yes", "waiting": waiting, "step": None,
               # Since when it waits: the oldest open question's time (None = it works).
               "waitingSince": _since(doc) if waiting else None}
        listed.append(row)
        turns = {t["id"] for t in doc["turn"]["turns"]}
        native = held.get("session")
        if not waiting:
            begun += [(chat_id, t["id"], t["messageId"]) for t in doc["turn"]["turns"] if t["messageId"]]
        # "Waiting for you" says no step, so the file is not even opened.
        if not waiting and turns and (agent_id or place_id) and isinstance(native, str):
            asked.append((row, turns, native))
    if asked:
        files = await chat_journals.open_files_for(
            session, [(uuid.UUID(r["chatId"]), uuid.UUID(r["agentId"]) if r["agentId"] else None, native,
                       places.get(uuid.UUID(r["chatId"])))
                      for r, _t, native in asked])
        jobs = [(row, turns, files[uuid.UUID(row["chatId"])]) for row, turns, _n in asked if uuid.UUID(row["chatId"]) in files]
        gate = asyncio.Semaphore(_AT_ONCE)
        steps = await asyncio.gather(*[_step(file, turns, gate) for _r, turns, file in jobs], return_exceptions=True)
        for (row, _t, _f), step in zip(jobs, steps):
            if isinstance(step, BaseException):
                # One chat that cannot be read says "works" and nothing more.
                logger.info("chat %s: no live step", row["chatId"], exc_info=step)
            else:
                row["step"] = step
    compacting = await _compacting(session, begun)
    for row in listed:
        if uuid.UUID(row["chatId"]) in compacting:
            row["step"] = {"kind": "compact", "target": None}
    return listed
