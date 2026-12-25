"""The comparison before the switch to the chat core (ADR-117, etappe 1,
PR 9): today's record, the core's and the harness's own file, for every
session that changed. By hand: ``GET /api/v1/chat-record/core/compare`` or
``python -m app.services.chat_compare``; it reads and writes nothing. Once a
night by itself: ``chat_compare_nights``.

What is compared and how is ``chat_core.compare``; this module finds the
three sides and says the result in words. It goes 30 days after the switch,
with ``CHAT_CORE_MODE`` (ADR-117 §10).
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import stat
import uuid
from collections import Counter
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_journals, chat_turn_state, sealed_chat_mirror
from app.services.acp_chat_transport import headless_chat_kind
from app.services.chat_core import compare as cc
from app.services.chat_core import home, read, words, write
from app.services.chat_core.journal import Entry, begun_in, parse_ts
from app.services.chat_record_import import _read_events, agent_snapshot, session_files
from app.services.neutralise import seal_event
from app.services.open_below import linked_below, open_below
from app.services.transcript_adapters import adapter_for

logger = logging.getLogger(__name__)

SAME, EXPLAINED, NOT_EXPLAINED = "same", "different, explained", "different, NOT explained"
#: Not a verdict about the record: there is none yet. The switch waits for these too.
LATER, NOT_CHECKED = "not finished yet", "could not be checked"
LOOKED = (SAME, EXPLAINED, NOT_EXPLAINED)
#: How long the ingester may need before "not read yet" is a finding.
_PATIENCE = timedelta(minutes=2)
_ONE_AT_A_TIME = asyncio.Lock()


class Busy(Exception):
    """A comparison is running already."""


@dataclass
class ChatReport:
    title: str
    verdict: str
    chat_id: str | None = None
    session: str | None = None
    why: str | None = None
    differences: list[cc.Difference] = field(default_factory=list)
    counts: dict[str, dict[str, int]] = field(default_factory=dict)
    before: int = 0
    delays: list[float] = field(default_factory=list)
    #: The version of the agent's program.
    version: str | None = None
    #: The chat has no other record.
    alone: bool = False
    #: A sign the core has left says so, whoever writes meanwhile.
    marked: bool = False


@dataclass
class Report:
    made_at: datetime
    since: datetime
    mode: str
    chats: list[ChatReport] = field(default_factory=list)
    unchanged: int = 0
    deleted: int = 0
    #: Agents that could write a journal and have none: nothing to compare.
    without_journal: list[str] = field(default_factory=list)
    #: Agents (by slug) that are meant to write journals (:func:`_covered`),
    #: have worked since MC keeps the words, and have none that can be read:
    #: nobody knows what they said.
    unheard: list[str] = field(default_factory=list)
    #: Those that worked and are not meant to: their chats do not move.
    not_covered: list[str] = field(default_factory=list)
    #: Sealed places that could not be asked now: compared up to the last copy.
    last_copy: list[str] = field(default_factory=list)
    #: Since when MC keeps the operator's words, how many journals it could
    #: measure then, and the ones it could not (``chat_core/words.py``).
    words: dict[str, Any] | None = None
    #: Moved chats that stand still, because the core is not ``on``.
    paused: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    #: Chats that began in the core: there is no other record to compare with.
    core_alone: int = 0

    @property
    def ready(self) -> bool:
        """Nothing speaks against the switch. An empty report proves nothing."""
        return bool(self.chats) and all(c.verdict in (SAME, EXPLAINED) for c in self.chats)


@dataclass
class _Files:
    native: str
    journal: Path | None
    today: Path | None
    changed: datetime
    root: Path | None = None


# ── Finding the sessions ─────────────────────────────────────────────────


def _changed_at(path: Path | None) -> datetime | None:
    try:
        if path is None:
            return None
        st = os.lstat(path)
        if not stat.S_ISREG(st.st_mode):
            return None
        return datetime.fromtimestamp(st.st_mtime, timezone.utc)
    except OSError:
        return None


def _sessions_of(adapter: Any, agent: Any, root: Path) -> list[_Files]:
    journals = {p.stem: p for p in adapter.journal_files(root)
                if not linked_below(root, p) and adapter.transcript_allowed(agent, p)}
    if not journals:
        return []
    today = {adapter.session_id_for(p): p for p in session_files(adapter, root) if adapter.transcript_allowed(agent, p)}
    # A chat from before the journal was switched on has none; one that
    # changed since then must have one.
    began = min(filter(None, (parse_ts((_lines(p, 1, root=root) or [{}])[0].get("at")) for p in journals.values())), default=None)
    out = []
    for native in journals.keys() | today.keys():
        times = [t for t in (_changed_at(journals.get(native)), _changed_at(today.get(native))) if t]
        if times and (native in journals or began is not None and max(times) > began + _PATIENCE):
            out.append(_Files(native, journals.get(native), today.get(native), max(times), root))
    return out


def _covered(agent: Any, adapter: Any) -> bool:
    """Is this agent meant to write journals? Its harness can, and its chat
    runs on the service that writes them. That the journal is switched on goes
    with ``CHAT_CORE_MODE``: without it there is nothing to compare."""
    return None not in (adapter.journal_files, adapter.own_record, adapter.todays_state) and headless_chat_kind(agent) is not None


def _unreadable(root: Path) -> bool:
    """Is there a folder nobody can look into? The adapters pass over it."""
    failed: list[OSError] = []
    for folder, below, _files in os.walk(root, onerror=failed.append):
        if len(Path(folder).relative_to(root).parts) >= 4:
            below.clear()
    return bool(failed)


async def _has_worked(agent: Any, since: datetime | None) -> bool:
    """By today's record: MC got something from it since then."""
    query = select(ChatEvent.id).join(Chat, Chat.id == ChatEvent.chat_id).where(Chat.legacy_agent_id == agent.id)
    if since is not None:
        query = query.where(ChatEvent.created_at > since)
    async with database.async_session_maker() as db:
        return (await db.exec(query.limit(1))).first() is not None


def _file_since(adapter: Any, root: Path, since: datetime | None) -> bool:
    return any(at is not None and (since is None or at > since) for at in map(_changed_at, session_files(adapter, root)))


def _lines(path: Path, limit: int | None = None, *, upto: int | None = None, root: Path | None = None) -> list[dict[str, Any]]:
    """``upto``: only those that end before this byte."""
    out, at = [], 0
    with open_below(root or path.parent, path) as fh:
        for raw in fh:
            at += len(raw)
            if not raw.endswith(b"\n") or limit is not None and len(out) >= limit or upto is not None and at > upto:
                break
            try:
                line = json.loads(raw)
            except ValueError:
                continue  # the ingester makes a gap of it, and that is a finding
            if isinstance(line, dict):
                out.append(line)
    return out


def _utc(ts: datetime | None) -> datetime | None:
    return ts.replace(tzinfo=timezone.utc) if ts is not None and ts.tzinfo is None else ts


def _whole(path: Path, root: Path | None = None) -> int:
    """The bytes of a journal's finished lines. What a killed writer left
    behind the last newline is no line, and nobody will ever read it."""
    with open_below(root or path.parent, path) as fh:
        data = fh.read()
    return data.rfind(b"\n") + 1


# ── One session ──────────────────────────────────────────────────────────


async def _core_side(chat_id: uuid.UUID, native: str) -> tuple[ChatSession, list[ChatEvent], list[ChatEvent]] | None:
    """The session, its entries, and the operator's messages that stand in
    another session of the chat (a message sent again stays where it was)."""
    async with await home.session_of(chat_id) as db:
        row = (
            await db.exec(select(ChatSession).where(
                ChatSession.chat_id == chat_id, ChatSession.native_session_id == native,
                ChatSession.writer == write.CORE,
            ))
        ).first()
        if row is None:
            return None
        mine = list((await db.exec(select(ChatEvent).where(ChatEvent.session_id == row.id))).all())
        others = list((await db.exec(select(ChatEvent).where(
            ChatEvent.chat_id == chat_id, ChatEvent.session_id != row.id, ChatEvent.source_key.startswith("msg:"),
        ))).all())
        return row, mine, others


async def _without_files(agent: Any, found: set[str]) -> list[ChatReport]:
    """What the core has of this agent and no file is there for any more."""
    async with database.async_session_maker() as db:
        chats = (await db.exec(select(Chat).where(
            Chat.legacy_agent_id == agent.id, Chat.deleted_at.is_(None), Chat.purged_at.is_(None)))).all()
    out = []
    for chat in chats:
        async with await home.session_of(chat.id) as db:
            natives = (await db.exec(select(ChatSession.native_session_id).where(
                ChatSession.chat_id == chat.id, ChatSession.writer == write.CORE))).all()
        out += [ChatReport(chat.title or agent.name or agent.slug, NOT_CHECKED, str(chat.id), n, JOURNAL_GONE if home.began_there(chat) else "Its files are gone. MC still has it.")
                for n in natives if n not in found]
    return out


#: Of a chat of the core alone: there is no other record that could say it.
JOURNAL_GONE = "Its journal is gone. MC has what it had read of it; whether that was all, nobody can say."
#: Why a session with a turn that has not ended cannot be compared yet.
TURN_OPEN = "An answer is still being written, or was never closed."
#: :func:`_one` of a session of another chat than the one asked for.
_NOT_ASKED = object()


@dataclass(frozen=True)
class _CoreAlone:
    """The same of a chat that has no other record."""

    chat: uuid.UUID


async def _one(
    agent: Any, adapter: Any, root: Path, files: _Files, *, only: uuid.UUID | None = None,
) -> Any:
    """``None``: the chat was deleted, or its record is meant to be gone.
    ``_NOT_ASKED``: it is not the ``only`` one asked for. ``_CoreAlone``:
    there is nothing to compare it with, and nothing is wrong with it.
    Else its report."""
    one = await _looked_at(agent, adapter, root, files, only=only)
    if isinstance(one, ChatReport) and one.marked:
        one.verdict = NOT_EXPLAINED  # also while somebody writes: that does not go away
    elif isinstance(one, ChatReport) and one.verdict == NOT_EXPLAINED and await asyncio.to_thread(_went_on, files):
        # The files were listed before, one was read after the other, and the
        # core reads on: what differs is the time between two looks.
        if one.alone:
            return _CoreAlone(uuid.UUID(one.chat_id))
        one.verdict, one.why = LATER, WENT_ON
    return one


async def _looked_at(
    agent: Any, adapter: Any, root: Path, files: _Files, *, only: uuid.UUID | None = None,
) -> Any:
    native = files.native
    async with database.async_session_maker() as db:
        found = await chat_journals.whose(db, agent.id, files.journal) if files.journal is not None else (
            chat_journals.Whose(await chat_journals._bound_chat(db, agent.id, native)))
        chat_id = found.chat
        chat = await db.get(Chat, chat_id) if chat_id else None
    if only is not None and chat_id != only:
        return _NOT_ASKED
    if chat is None:
        return ChatReport("(no chat)", NOT_CHECKED, session=native, why="MC has no chat for this session.")
    if chat.deleted_at is not None or chat.purged_at is not None:
        return None
    out = ChatReport(chat.title or agent.name or agent.slug, NOT_CHECKED, str(chat.id), native)
    if home.began_there(chat):
        return await _alone(chat, files, out)
    if found.waits:
        out.verdict, out.why = LATER, found.why
        return out
    out.why = found.why
    if files.journal is None:
        out.verdict, out.why = NOT_EXPLAINED, "This session went on without a journal: the new record has nothing of it."
        return out
    if files.today is None:
        out.why = "Today's copy of this session is not there."
        return out
    size = await asyncio.to_thread(_whole, files.journal)
    core = await _core_side(chat.id, native)
    fresh = datetime.now(timezone.utc) - files.changed < _PATIENCE
    if core is not None and core[0].last_error:
        out.differences.append(_noted(core[0].last_error))
        out.marked = True
    if (behind := _not_read_so_far(core, size)) is not None:
        out.verdict = LATER if fresh else NOT_EXPLAINED
        out.why = behind
        return out
    row, rows, others = core
    out.version = (row.journal_state or {}).get("version")
    if (row.journal_state or {}).get("turns"):
        out.verdict, out.why = LATER, TURN_OPEN
        return out

    def look() -> tuple[cc.Result, int, list[float]] | None:
        lines = _lines(files.journal, root=files.root)
        own = adapter.own_record(root, native)
        if own is None:
            return None
        start = min(filter(None, (parse_ts(x.get("at")) for x in lines)), default=None)
        today = cc.today_items(_read_events(agent, adapter, files.today)[0])
        items = cc.own_items(seal_event(agent.sealed, own))
        kept = [[i for i in side if start is None or i.at is None or i.at >= start] for side in (today, items)]
        first, last = cc.last_words(lines)
        entries = {r.source_key: Entry(_utc(r.ts), r.payload, r.turn_id, r.native_ref) for r in rows}
        began = _utc(row.created_at)
        delays = [
            (_utc(r.created_at) - first[r.source_key]).total_seconds() for r in rows
            if r.source_key in first and first[r.source_key] >= began
        ]
        here = cc.core_items(entries, last)
        here += [
            cc.Item("operator", r.payload.get("text") or "", None, None, r.native_ref, None, {"elsewhere": True})
            for r in others if r.source_key in first
        ]
        return cc.compare(here, *kept, silences=cc.silences_of(lines)), len(today) - len(kept[0]), delays

    seen = await asyncio.to_thread(look)
    if seen is None:
        out.why = "The agent's own file of this session is not there, so nobody can tell whether both records lost something."
        return out
    if await asyncio.to_thread(_whole, files.journal) != size:
        out.verdict, out.why = LATER, WENT_ON
        return out
    result, out.before, out.delays = seen
    out.differences += result.differences
    out.counts = result.counts
    out.differences += await _state(agent, adapter, root, chat, native)
    out.verdict = SAME if not out.differences else (
        EXPLAINED if all(d.reason for d in out.differences) else NOT_EXPLAINED)
    return out


WENT_ON = "It went on while it was being compared."


def _went_on(files: _Files) -> bool:
    """Has somebody written since the files were listed? That can be minutes
    ago, and a chat that had rested for long is no exception."""
    return any(at is not None and at > files.changed for at in map(_changed_at, (files.journal, files.today)))


def _not_read_so_far(core: Any, size: int) -> str | None:
    if core is None:
        return "The new record has read nothing of it so far."
    if core[0].journal_offset < size:
        return "The new record has read only a part of it so far."
    # The reader marks that too, but not before it has looked.
    return None if core[0].journal_offset == size else "Its journal is shorter than what the new record has read of it."


def _noted(error: str) -> cc.Difference:
    from app.services.chat_core.handover import LATE_ROWS_ASIDE

    what = "could not be read, so nobody can say what of today's record is older than it; that is set aside" \
        if error == LATE_ROWS_ASIDE else "is damaged or has a hole"
    return cc.Difference("journal", what, None, error)


async def _alone(chat: Chat, files: _Files, out: ChatReport) -> ChatReport | _CoreAlone:
    """A session with nothing to hold it against. Its journal says by itself
    whether it is whole, and the core whether it has read all of it."""
    out.alone = True
    core = await _core_side(chat.id, files.native)
    if core is not None and core[0].last_error:
        out.differences.append(_noted(core[0].last_error))
        out.marked = True
        out.verdict = NOT_EXPLAINED
        return out
    if files.journal is None and core is not None:
        out.why = JOURNAL_GONE
        return out
    if files.journal is None or home.core_rests():
        return _CoreAlone(chat.id)
    if core is not None:
        # Read past it is not the same as having it. Only as far as the core
        # has read: whoever writes now changes nothing about that.
        here = {r.source_key for side in core[1:] for r in side}
        begun = begun_in(await asyncio.to_thread(_lines, files.journal, upto=core[0].journal_offset))
        gone = [k for k, ts in begun.items() if k not in here and not (chat.cleared_at and ts and ts <= _utc(chat.cleared_at))]
        if gone:
            out.differences.append(cc.Difference("journal", "has something that is not in the chat", None, f"{len(gone)}, the first is {gone[0][:80]}"))
            out.verdict, out.marked = NOT_EXPLAINED, True
            return out
    if datetime.now(timezone.utc) - files.changed < _PATIENCE:
        return _CoreAlone(chat.id)
    out.why = _not_read_so_far(core, await asyncio.to_thread(_whole, files.journal))
    if out.why is not None:
        out.verdict = NOT_EXPLAINED
        return out
    return _CoreAlone(chat.id)


async def _chat_of(agent: Any, native: str) -> str | None:
    """For a report of a failure; ``None`` = that cannot be told either."""
    try:
        async with database.async_session_maker() as db:
            found = await chat_journals._bound_chat(db, agent.id, native)
        return str(found) if found else None
    except Exception:  # noqa: BLE001
        return None


async def _state(agent: Any, adapter: Any, root: Path, chat: Chat, native: str) -> list[cc.Difference]:
    """The state is the chat's, so only its newest session is asked."""
    further = None if chat.agent_default else str(chat.id)
    before = await asyncio.to_thread(adapter.todays_state, root, further)
    if before is None or before["session"] != native:
        return []
    async with await home.session_of(chat.id) as db:
        mine = await db.get(Chat, chat.id)
        doc = await read.state_of(db, mine) if mine is not None else None
    async with database.async_session_maker() as db:
        listed = (await chat_turn_state.turn_states(db, [chat])).get(chat.id)
    if await asyncio.to_thread(adapter.todays_state, root, further) != before:
        return []  # it moved meanwhile: two moments are no comparison
    if doc is None or doc["turn"]["status"] == "unknown":
        return [cc.Difference("state", "is not known in the new record")]
    # The file is the place's; the document was sealed when it was read.
    return cc.compare_state(doc, seal_event(agent.sealed, before), (listed or {}).get("state"))


# ── All of them ──────────────────────────────────────────────────────────


async def compare_all(*, since: datetime, chat_id: uuid.UUID | None = None, also: Collection[str] = ()) -> Report:
    """Every session that changed after ``since``, one after the other, and
    those named in ``also``."""
    if _ONE_AT_A_TIME.locked():
        raise Busy
    async with _ONE_AT_A_TIME:
        return await _all(since, chat_id, also)


def _measured(periods: list[Any], slugs: dict[str, str]) -> dict[str, Any] | None:
    """What MC noted of the journals when it began to keep the words."""
    if not periods or periods[-1].ended_at is not None:
        return None
    now = periods[-1]

    def told(name: str) -> str:
        agent, _, native = name.partition(":")
        return f"{slugs.get(agent, agent)}, " + ("its folder" if native == "*" else f"journal {native}")

    # Between two times as well: how long a journal was at the end of the one
    # before says where the time without MC's words began.
    ends = [n for a, b in zip(periods, periods[1:]) for n, v in (a.ended or {}).items()
            if v is None and (n.endswith(":*") or isinstance(b.journals.get(n), dict))]
    return {
        "since": _utc(now.since).isoformat(timespec="seconds"), "times": len(periods),
        "measured": sum(v is not None for v in now.journals.values()),
        "unknown": sorted(told(name) for name, v in now.journals.items() if v is None),
        "unknownEnd": sorted(told(name) for name in set(ends)),
    }


async def _all(since: datetime, chat_id: uuid.UUID | None, also: Collection[str] = ()) -> Report:
    from app.models.agent import Agent

    report = Report(datetime.now(timezone.utc), since, settings.chat_core_mode)
    alone: set[uuid.UUID] = set()
    async with database.async_session_maker() as db:
        agents = [agent_snapshot(a) for a in (await db.exec(select(Agent).order_by(Agent.slug))).all()]
        report.paused = await home.paused_chats(db)
        periods = await words.periods(db)
        report.words = _measured(periods, {str(a.id): a.slug for a in agents})
        kept = _utc(periods[-1].since) if report.words else None
    for agent in agents:
        adapter = adapter_for(agent)
        if not _covered(agent, adapter):
            if await _has_worked(agent, kept):
                report.not_covered.append(agent.slug)
            continue
        if await sealed_chat_mirror.refresh(agent, max_age=0) is None and agent.sealed:
            report.last_copy.append(agent.slug)
        root = adapter.resolve_transcript_dir(agent)
        if root is None or not root.is_dir():
            if await _has_worked(agent, kept):
                report.unheard.append(agent.slug)
            continue
        sessions = await asyncio.to_thread(_sessions_of, adapter, agent, root)
        if not sessions:
            report.without_journal.append(agent.name or agent.slug)
        if await asyncio.to_thread(_unreadable, root) or not sessions and (
                await asyncio.to_thread(_file_since, adapter, root, kept) or await _has_worked(agent, kept)):
            report.unheard.append(agent.slug)
        for files in sorted(sessions, key=lambda f: f.changed, reverse=True):
            if files.changed < since and files.native not in also:
                report.unchanged += 1
                continue
            try:
                one = await _one(agent, adapter, root, files, only=chat_id)
            except Exception as exc:  # noqa: BLE001 — said in the report, never passed over
                logger.exception("chat comparison: session %s", files.native)
                one = ChatReport(agent.name or agent.slug, NOT_CHECKED, session=files.native,
                                 why=f"The comparison itself failed ({type(exc).__name__}).")
                one.chat_id = await _chat_of(agent, files.native) or (str(chat_id) if chat_id else None)
            if isinstance(one, _CoreAlone):
                alone.add(one.chat)
                report.core_alone = len(alone)
            if one is _NOT_ASKED or isinstance(one, _CoreAlone):
                continue
            if one is None:
                report.deleted += 1
            elif chat_id is None or one.chat_id == str(chat_id):
                report.chats.append(one)
        report.chats += [c for c in await _without_files(agent, {f.native for f in sessions}) if chat_id is None or c.chat_id == str(chat_id)]
    return report


# ── In words ─────────────────────────────────────────────────────────────

_NAMES = {
    "operator": "a message to the agent", "agent": "an answer", "thought": "a thought", "step": "a step",
    "plan": "a task list", "question": "a question", "permission": "a request for permission",
    "card": "an error or notice", "compaction": "a summary of the older part", "reading": "the usage figures",
    "turn": "the beginning and end of a turn", "gap": "a gap", "picture": "a picture",
    "file change": "a file change", "mode": "a change of mode", "report": "a report to the agent",
    "left out": "a note for the model",
    "other": "something", "state": "the state", "journal": "the journal", "notification": "the end of a helper",
}


def _grouped(differences: Sequence[cc.Difference]) -> list[dict[str, Any]]:
    """One line per kind of difference and reason, the open ones first."""
    counted = Counter((d.kind, d.what, d.reason) for d in differences)
    rows = [{
        "count": n, "what": f"{_NAMES.get(kind, kind)} {what}", "kind": kind, "explained": reason is not None,
        "reason": reason,
        "examples": [d.example for d in differences if (d.kind, d.what, d.reason) == (kind, what, reason) and d.example][:3],
    } for (kind, what, reason), n in counted.items()]
    return sorted(rows, key=lambda r: (r["explained"], -r["count"]))


def _delay(report: Report) -> dict[str, Any] | None:
    all_ = sorted(d for c in report.chats for d in c.delays)
    if not all_:
        return None
    return {"entries": len(all_), "median": round(all_[len(all_) // 2], 2),
            "p95": round(all_[int(len(all_) * 0.95)], 2), "max": round(all_[-1], 2)}


def as_dict(report: Report) -> dict[str, Any]:
    return {
        "ready": report.ready, "madeAt": report.made_at, "since": report.since, "mode": report.mode,
        "verdicts": dict(Counter(c.verdict for c in report.chats)), "notChanged": report.unchanged,
        "deleted": report.deleted, "coreAlone": report.core_alone, "withoutJournal": report.without_journal, "delaySeconds": _delay(report),
        "words": report.words, "paused": [{"chatId": str(i), "title": title} for i, title in report.paused],
        "chats": [{
            "title": c.title, "chatId": c.chat_id, "session": c.session, "verdict": c.verdict, "why": c.why,
            "olderNotCompared": c.before, "counts": c.counts, "differences": _grouped(c.differences),
        } for c in report.chats],
    }


def as_text(report: Report) -> str:
    said, when = as_dict(report), "%Y-%m-%d %H:%M UTC"
    bad = [c for c in report.chats if c.verdict == NOT_EXPLAINED]
    waiting = [c for c in report.chats if c.verdict in (LATER, NOT_CHECKED)]
    out = [f"Chat comparison, {report.made_at.strftime(when)}",
           f"All conversations that changed since {report.since.strftime(when)}: today's record, the new record, and "
           "what the agent itself wrote down.", ""]
    if report.paused:
        out += [f"! {len(report.paused)} CHATS ARE PAUSED: they belong to the new record, and it is not switched on "
                f"(CHAT_CORE_MODE={report.mode}). Nothing can be sent there. Switch it on, or move them back "
                "(docs/setup/chat-core.md):", *[f"!   {title} ({i})" for i, title in report.paused], ""]
    if not report.chats:
        out.append("RESULT: NOTHING TO COMPARE. This proves nothing. "
                   + ("The new record is switched off." if report.mode == "off" else "No conversation with a journal changed."))
    elif bad:
        out.append(f"RESULT: DO NOT SWITCH. {len(bad)} of {len(report.chats)} have a difference that nobody can explain.")
    elif waiting:
        out.append(f"RESULT: NOT YET. {len(waiting)} of {len(report.chats)} could not be compared. Run it again.")
    else:
        out.append(f"RESULT: GOOD. {len(report.chats)} compared, no difference without an explanation.")
    out.append("")
    for n, chat in enumerate(said["chats"], 1):
        out.append(f"{n}. {chat['title']} — {chat['verdict']}")
        if chat["why"]:
            out.append(f"     {chat['why']}")
        for row in chat["differences"]:
            out.append(f"   {' ' if row['explained'] else '!'} {row['count']} x {row['what']}")
            if row["explained"]:
                out.append(f"         Why this is fine: {row['reason']}")
            else:
                out += [f"         For example: {e}" for e in row["examples"]]
        if chat["olderNotCompared"]:
            out.append(f"     {chat['olderNotCompared']} older entries from before the new record began were not compared.")
    out.append("")
    if (d := said["delaySeconds"]) is not None:
        out.append(f"How long until the new record has an entry: usually {d['median']} s, 95 of 100 within {d['p95']} s, "
                   f"the slowest {d['max']} s ({d['entries']} entries).")
    out.append(f"Not looked at: {report.unchanged} that did not change, {report.deleted} deleted.")
    if report.core_alone:
        n = report.core_alone
        out.append(f"{n} {'lives' if n == 1 else 'live'} in the new record alone: begun there, so there is nothing to compare.")
    if (w := said["words"]) is None:
        out.append("MC does not keep the operator's words yet: start the backend with the new record switched on.")
    else:
        out.append(f"MC has kept the operator's words since {w['since']}; {w['measured']} journals were there and could be read.")
        out += [f"! {name}: could not be read then. MC cannot say what in it is from before, so nothing in it counts as that."
                for name in w["unknown"]]
        out += [f"! {name}: could not be read when the new record was switched off. MC cannot say what was written until it was "
                "on again, so nothing of that time counts as from before." for name in w["unknownEnd"]]
    if report.without_journal:
        out.append(f"Agents without any journal (nothing to compare): {', '.join(report.without_journal)}.")
    return "\n".join(out) + "\n"


async def _main(asked: argparse.Namespace) -> int:
    from app.services import chat_compare_nights as nights

    if asked.leave_out or asked.count_again:
        if asked.leave_out and not (asked.reason or "").strip():
            print("Say why with --reason: the reason is kept and shown.")
            return 2
        try:
            await nights.leave_out(uuid.UUID(asked.leave_out or asked.count_again), asked.reason.strip() if asked.leave_out else None)
        except ValueError as exc:
            print(exc)
            return 2
        return 0
    if asked.days:
        print(await nights.as_text(asked.days), end="")
        return 0
    return await _compare_now(asked.hours)


async def _compare_now(hours: float) -> int:  # pragma: no cover — the command line
    report = await compare_all(since=datetime.now(timezone.utc) - timedelta(hours=hours))
    print(as_text(report))
    return 0 if report.ready else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Compare the chat core's record with today's.")
    parser.add_argument("--hours", type=float, default=48, help="compare now what changed since then")
    parser.add_argument("--days", type=int, help="show the results of the last nights instead")
    parser.add_argument("--leave-out", metavar="CHAT", help="the differences of this chat do not count any more (a test chat)")
    parser.add_argument("--reason", help="why, for --leave-out")
    parser.add_argument("--count-again", metavar="CHAT", help="takes --leave-out back")
    return parser


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(asyncio.run(_main(_parser().parse_args())))
