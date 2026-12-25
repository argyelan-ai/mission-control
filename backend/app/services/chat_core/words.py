"""Whose words an entry has (ADR-117 §5.1).

What the operator said or answered is what MC wrote down when it was sent
(``chat_sent_messages``, ``chat_sent_answers``). The journal only says *when*
its turn began. So no place can claim that the operator said something, and
what is settled no later line changes.

``record`` on such an entry says it:

* ``mc``     — MC's own words. ``differs``: the journal had others;
* ``place``  — a wake-up, a task or a handoff that the place's own program put
  in, under that name and never as the operator;
* ``before`` — it lay in a journal when MC began to keep the words;
* ``none``   — MC has no record of it. Storing can have failed, or it came
  another way: nobody knows, and nobody is accused. A message becomes a
  notice then. :func:`settle` puts it right when the record comes late.

``withdrawn``: the operator took the message back, and the journal shows that
it ran all the same.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from sqlalchemy import func
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app import database
from app.config import settings
from app.models.chat_record import ChatSentAnswer, ChatSentMessage, ChatWordsKept
from app.services.chat_core import values
from app.services.chat_core.journal import Entry, OldPart, sums_of, whole_bytes
from app.services.neutralise import neutralise, seal_event
from app.utils import utcnow

logger = logging.getLogger(__name__)

MC, PLACE, BEFORE, NONE = "mc", "place", "before", "none"
NO_RECORD = "no_record"


# ── Since when MC keeps the words ────────────────────────────────────────


def keeping() -> bool:
    return settings.chat_core_mode != "off" and settings.chat_record_enabled


async def since(db: AsyncSession) -> datetime | None:
    """Since when it does so now; ``None`` = it does not. Whoever reads
    journals waits then: a worker of before the switching off can still run,
    and only the process that sends knows whether the words are kept."""
    began = (await db.exec(select(ChatWordsKept.since).where(
        ChatWordsKept.ended_at.is_(None)).order_by(ChatWordsKept.id.desc()).limit(1))).first()
    return None if began is None else _aware(began)


async def _begin(db: AsyncSession) -> None:
    """It does so from now on, and what stands in the journals is old; a time
    that goes on stays. Only for :func:`mark_start`. Does not commit."""
    if await since(db) is None:
        last = (await db.exec(select(func.max(ChatWordsKept.id)))).one()
        there = await _journals()
        dialect = db.bind.dialect.name if db.bind is not None else "postgresql"
        await db.execute((pg_insert if dialect == "postgresql" else sqlite_insert)(ChatWordsKept.__table__)
                         .values(id=(last or 0) + 1, since=utcnow(), journals=there).on_conflict_do_nothing())


#: Seconds between the looks at a journal that cannot be read at that moment.
LOOK_AGAIN_S = (0.5, 1.0, 2.0)


async def _journals() -> dict[str, dict[str, Any] | None]:
    """Every journal as it is now. Only for a few seconds it is tried again:
    later nobody could tell what was written since. Then it says ``None``."""
    from app.services import chat_journals

    for wait in (*LOOK_AGAIN_S, None):
        found, unseen = await chat_journals.look()
        out = await asyncio.to_thread(_measured, found) | {name: None for name in unseen}
        if wait is None or None not in out.values():
            break
        await asyncio.sleep(wait)
    if missing := [name for name, value in out.items() if value is None]:
        logger.warning("chat core: what is old in %d journals is not known: %s", len(missing), missing[:20])
    return out


def _measured(found: list[Any]) -> dict[str, dict[str, Any] | None]:
    out: dict[str, dict[str, Any] | None] = {}
    for source in found:
        try:
            whole = whole_bytes(source.path, root=source.root)
            out[source.name] = {"bytes": whole, "sums": sums_of(source.path, whole, root=source.root)}
        except FileNotFoundError:
            pass  # gone since: if one of its name comes, it is new
        except OSError:
            out[source.name] = None
    return out


def _of(there: dict[str, Any], name: str) -> Any:
    """What is noted of a journal; ``None`` = nobody could look, and
    :data:`_NOT_THERE` = there was none."""
    return there.get(name, None if f"{name.split(':')[0]}:*" in there else _NOT_THERE)


_NOT_THERE = object()


async def periods(db: AsyncSession) -> list[ChatWordsKept]:
    return list((await db.exec(select(ChatWordsKept).order_by(ChatWordsKept.id))).all())


async def old_parts(db: AsyncSession, name: str) -> list[OldPart]:
    """What was written into a journal before MC kept the words, and in the
    times between. A file that MC sees later is new, whatever the times in it
    say: the place writes those. What could not be read then is not old."""
    out: list[OldPart] = []
    before: list[Any] = []  # what was noted of it so far, in order
    for period in await periods(db):
        now = _of(period.journals, name)
        if isinstance(now, dict):
            if all(b is _NOT_THERE for b in before):
                start = 0  # all of it was written while nobody kept the words
            else:
                start = before[-1]["bytes"] if isinstance(before[-1], dict) else None
            if start is not None and start < now["bytes"]:
                out.append(OldPart(now["bytes"], now["sums"], start))
        before += [now, _of(period.ended or {}, name)]
    return out


async def mark_start() -> None:
    """At the start of the API process, which is the one that sends: a start
    without the core ends the time that goes on, a restart does not. The
    time stays: what had no record in it must not become old."""
    async with database.async_session_maker() as db:
        if keeping():
            await _begin(db)
        else:
            row = (await db.exec(select(ChatWordsKept).where(ChatWordsKept.ended_at.is_(None)))).first()
            if row is not None:
                there = await _journals()
                row.ended_at, row.ended = utcnow(), {k: v and {"bytes": v["bytes"]} for k, v in there.items()}
                db.add(row)
        await db.commit()


async def mark_start_surely(every: float = 10.0) -> None:
    """Until it is done: nobody reads a journal before."""
    while True:
        try:
            return await mark_start()
        except Exception:  # noqa: BLE001 — the database can be away for a while
            logger.error("chat core: not marked since when the words are kept, trying again", exc_info=True)
            await asyncio.sleep(every)


def _aware(value: datetime) -> datetime:
    from app.services.chat_record import _aware as aware

    return aware(value)


# ── Entries ──────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Old:
    """What MC knows about the time before."""

    #: These lines were there already.
    lines: bool = False
    #: Messages that waited then, with their words (``None`` = MC has only
    #: the beginning). Their turn can begin much later.
    waited: dict[str, str | None] = field(default_factory=dict)


def _message_id(key: str) -> str | None:
    return key.removeprefix("msg:") if key.startswith("msg:") else None


def _is_said(payload: dict[str, Any]) -> bool:
    return payload.get("kind") == "message" and payload.get("role") == "user"


def _concerns(key: str, payload: dict[str, Any], held: dict[str, Any]) -> bool:
    """Whatever a line makes of an entry that was the operator's, MC decides."""
    return key.startswith("msg:") or payload.get("kind") == "request" or _is_said(payload) \
        or payload.get("record") == NONE or "record" in held


async def put_in(
    db: AsyncSession, chat_id: uuid.UUID, entries: dict[str, Entry], stored: dict[str, dict[str, Any]], *, old: Old = Old(),
) -> None:
    """Gives ``entries`` the words that count. ``stored``: their payloads
    before these lines."""
    asked = {k: e for k, e in entries.items() if _concerns(k, e.payload, stored.get(k) or {})}
    if not asked:
        return
    messages = await _messages(db, chat_id, filter(None, map(_message_id, asked)))
    answers = await _answers(db, chat_id, [k for k in asked if k.startswith("req:")])
    for key, entry in asked.items():
        held, payload = stored.get(key) or {}, entry.payload
        if payload.get("kind") == "request" or held.get("kind") == "request":
            entry.payload = _printed(_request(payload, held, answers.get(key, []), old))
        else:
            entry.payload = _message(payload, held, messages.get(_message_id(key) or ""), old, _message_id(key))


# -- what was said ---------------------------------------------------------


def _message(
    payload: dict[str, Any], held: dict[str, Any], row: ChatSentMessage | None, old: Old, message_id: str | None,
) -> dict[str, Any]:
    # A line's own words, not what MC made of the ones before it.
    fresh = "record" not in payload
    back = {"withdrawn": True} if row is not None and row.state == "withdrawn" else {}
    if row is not None and (row.text or row.attachments):
        heard = None if not (fresh or payload["record"] == NONE) or payload.get("replaced") else payload.get("text") or ""
        other = fresh and not _is_said(payload) and not payload.get("replaced")
        differs = held.get("differs") or other or heard is not None and not _is_with_files(heard, row)
        return {
            "kind": "message", "role": "user", "text": row.text, "origin": row.origin, "message": row.message_id,
            **{k: payload[k] for k in ("ts", "began", "incomplete") if k in payload}, "record": MC, **back,
            **({"attachments": row.attachments} if row.attachments else {}), **({"differs": True} if differs else {}),
        }
    if held.get("record") in (MC, BEFORE):
        return held  # its words are settled; the journal cannot change them
    if not fresh or not _is_said(payload):
        return {**payload, **back} if payload.get("record") == NONE else payload
    if payload.get("origin") in values.OWN_ORIGINS:  # the place's own program may put these in
        return {**payload, "record": PLACE}
    waited = old.waited.get(message_id or "")
    if old.lines or waited is not None and _words(waited) == _words(payload.get("text") or "") and _words(waited):
        return {**payload, "record": BEFORE}
    kept = {k: v for k, v in payload.items() if k in ("text", "chars", "ts", "began", "cut", "incomplete")}
    return {"kind": "notice", "code": NO_RECORD, "data": {}, **kept, "record": NONE, **back}


def _words(text: str) -> str:
    return " ".join(text.split())


def alike(heard: str, said: str) -> bool:
    """The journal of a sealed place is defused before it is stored."""
    return _words(heard) in (_words(said), _words(neutralise(said)))


#: The line MC adds for a file: ``[Attachment: …]`` (ADR-119), and before it ``[Anhang: …]``.
_FILE_LINE = re.compile(r"^\[(?:Attachment|Anhang): .+\]$")


def _is_with_files(heard: str, row: ChatSentMessage) -> bool:
    """MC's words, and behind them what it added for the files: one line each."""
    count = len(row.attachments or [])
    lines = heard.rstrip().splitlines()
    said, files = lines[:len(lines) - count], lines[len(lines) - count:]
    return alike("\n".join(said), row.text) and all(_FILE_LINE.match(line) for line in files)


# -- what was answered -----------------------------------------------------

_ENDS = {"accept": "answered", "decline": "declined", "cancel": "cancelled"}


def asked_of(payload: dict[str, Any]) -> dict[str, Any]:
    """The question itself, without what became of it. Which step asks a
    question is no part of it, nor what MC knows about its heading."""
    fields = values.ASKED.get(payload.get("type")) or {}
    beside = ("call", "counted") if payload.get("type") == "question" else ()
    return {k: payload[k] for k in ("type", *fields) if k in payload and k not in beside}


#: What MC says about an answer.
_MARKS = ("record", "differs", "undelivered", "question_unproven", "question_unchecked")


def fingerprint(question: dict[str, Any]) -> str:
    """What a view sends back with an answer: this question with these choices."""
    return hashlib.sha256(json.dumps(question, ensure_ascii=False, sort_keys=True).encode()).hexdigest()[:32]


def _printed(payload: dict[str, Any]) -> dict[str, Any]:
    if payload.get("kind") != "request":
        return payload
    return {**payload, "fingerprint": fingerprint(asked_of(payload))}


def _claim(payload: dict[str, Any]) -> tuple[Any, Any]:
    status = payload.get("status")
    return status, payload.get("answer") if status == "answered" else None


def _request(payload: dict[str, Any], held: dict[str, Any], rows: list[ChatSentAnswer], old: Old) -> dict[str, Any]:
    if payload == held and held.get("record") != NONE:
        if held.get("undelivered") and any(r.taken for r in rows):
            # The journal was faster than the note that it had arrived.
            return _of_mc({k: v for k, v in held.items() if k not in _MARKS}, rows)
        return payload
    if held.get("record") == BEFORE and payload.get("status") != "open":
        return held
    if held.get("record") == MC:
        other = payload.get("kind") != "request" or asked_of(payload) != asked_of(held) \
            or payload.get("status") != "open" and not _agree(_claim(payload), _claim(held))
        return {**held, "differs": True} if other else held
    if payload.get("kind") != "request":
        return held
    said = {k: v for k, v in payload.items() if k not in _MARKS}
    if said["status"] == "open":
        # Answered, and then another question under the same key?
        other = any(r.asked and r.asked != asked_of(said) for r in rows)
        return _of_mc(said, rows) if other else said
    if said["status"] != "answered":
        said["answer"] = None
    if rows:
        return _of_mc(said, rows)
    if said["status"] not in ("answered", "declined"):
        return said  # it can end without anybody
    return {**said, "record": BEFORE if old.lines and payload.get("record") != NONE else NONE}


def _of_mc(said: dict[str, Any], rows: list[ChatSentAnswer]) -> dict[str, Any]:
    """Of several answers the one the journal has, else the one the agent
    took, else the last."""
    def ends(row: ChatSentAnswer) -> tuple[Any, Any]:
        return _ENDS[row.action], values.free(row.content) if row.action == "accept" else None

    status = said["status"]
    same = [r for r in rows if _agree(_claim(said), ends(r))]
    row = (same or [r for r in rows if r.taken] or rows)[-1]
    now, answer = ends(row)
    question = row.asked or asked_of(said)
    # MC had no entry of the question yet: the journal's word alone.
    more = {"question_unproven": True} if not row.asked else {} if row.checked else {"question_unchecked": True}
    if not same and not row.taken and status in ("expired", "cancelled"):
        # The agent could not be reached, and then the question ended.
        return {**said, **question, "answer": None, "record": MC, "undelivered": True, **more}
    differs = not same or question != asked_of(said)
    bare = {k: v for k, v in said.items() if k not in asked_of(said)}
    return {**bare, **question, "status": now, "answer": answer, "record": MC, **more, **({"differs": True} if differs else {})}


def _agree(heard: tuple[Any, Any], said: tuple[Any, Any]) -> bool:
    return heard[0] == said[0] and heard[1] in (said[1], seal_event(True, said[1]))


async def _messages(db: AsyncSession, chat_id: uuid.UUID, ids: Iterable[str]) -> dict[str, ChatSentMessage]:
    ids = sorted(ids)
    if not ids:
        return {}
    rows = (await db.exec(select(ChatSentMessage).where(
        ChatSentMessage.chat_id == chat_id, ChatSentMessage.message_id.in_(ids)))).all()
    return {r.message_id: r for r in rows}


async def _answers(db: AsyncSession, chat_id: uuid.UUID, keys: list[str]) -> dict[str, list[ChatSentAnswer]]:
    if not keys:
        return {}
    out: dict[str, list[ChatSentAnswer]] = {}
    for row in (await db.exec(select(ChatSentAnswer).where(
            ChatSentAnswer.chat_id == chat_id, ChatSentAnswer.request_key.in_(sorted(keys))).order_by(ChatSentAnswer.at))).all():
        out.setdefault(row.request_key, []).append(row)
    return out


async def settle(chat_id: uuid.UUID, key: str) -> None:
    """The record came after the entry. ``key``: a message id or ``req:…``."""
    from app.services.chat_core import ingest

    await ingest.reword(chat_id, key if key.startswith("req:") else f"msg:{key}")
