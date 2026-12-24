"""The comparison before the switch (``chat_compare``), once a night by
itself, so that "three clean days" is shown and not remembered (ADR-117 §10).

The record sweep asks after each round (:func:`run_if_due`). **Every night
compares every conversation that has a journal**: a window would forget a
difference as soon as its chat rests. The result is one activity event per night: figures, and of the chats that differ their ids and
the kinds of difference. **No words and no titles**: a title is made of what
was said. A chat can be left out by its id, with the reason kept (a test chat
that provokes differences on purpose); it is compared all the same and named
apart. Read it with ``python -m app.services.chat_compare --days 7``.

It goes with ``chat_compare``, 30 days after the switch.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import time
import uuid
from collections import Counter
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from sqlmodel import select

from app import database
from app.config import settings
from app.models.activity import ActivityEvent
from app.models.chat_record import Chat
from app.services import chat_compare as compare

logger = logging.getLogger(__name__)

NIGHT, LEFT_OUT = "chat.core.compared", "chat.core.compare_left_out"
#: A night begins at this hour (UTC); the first sweep after it compares.
HOUR = 3
#: A night with nothing open but conversations somebody is writing in is
#: looked at again with the next rounds, so often and so long after it began.
AGAIN, AGAIN_UNTIL = 8, timedelta(hours=2)
_waited: Counter[str] = Counter()
#: So long a run may take. Longer is "not finished", never clean.
LIMIT_S = 300.0
_ALL = datetime.min.replace(tzinfo=timezone.utc)

CLEAN, DIFFERS, EMPTY = "clean", "differs", "nothing compared"
NOT_CHECKED, NOT_FINISHED, MISSING = "not all could be checked", "not finished", "no result"
#: Two results for one night (two workers, a clock that was set): the worst.
_WORST = (DIFFERS, NOT_FINISHED, NOT_CHECKED, EMPTY, CLEAN)


def night_of(now: datetime) -> date:
    """The night ``now`` belongs to, by the day it begins on."""
    return (now - timedelta(hours=HOUR)).date()


async def _nights() -> dict[str, dict[str, Any]]:
    """Night -> its result."""
    async with database.async_session_maker() as db:
        rows = (await db.exec(select(ActivityEvent.detail).where(ActivityEvent.event_type == NIGHT))).all()
    out: dict[str, dict[str, Any]] = {}
    for said in rows:
        if not said or said.get("void"):
            continue
        night = str(said.get("night"))
        out[night] = min(said, out.get(night, said), key=lambda n: _WORST.index(verdict_of(n)))
    return out


async def _void_what_was_said_in_advance(tonight: str) -> None:
    """The clock was ahead: such a night has not been yet."""
    async with database.async_session_maker() as db:
        for row in (await db.exec(select(ActivityEvent).where(ActivityEvent.event_type == NIGHT))).all():
            if row.detail and str(row.detail.get("night")) > tonight and not row.detail.get("void"):
                row.detail = {**row.detail, "void": True}
                db.add(row)
        await db.commit()


async def left_out() -> dict[str, str]:
    """Chat id -> why its differences do not count. The last word counts."""
    async with database.async_session_maker() as db:
        said = {one["chatId"]: one.get("reason") for one in await _words_in_order(db)}
    return {chat: reason for chat, reason in said.items() if reason}


async def _words_in_order(db: Any) -> list[dict[str, Any]]:
    """What :func:`leave_out` wrote, the last word last. By a number of its
    own: a clock can be set back, and the id of a row is chance."""
    rows = (await db.exec(select(ActivityEvent).where(ActivityEvent.event_type == LEFT_OUT).order_by(
        ActivityEvent.created_at))).all()
    return sorted((r.detail for r in rows if r.detail), key=lambda d: d.get("nth", 0))


async def leave_out(chat_id: uuid.UUID, reason: str | None) -> None:
    """``reason``: why; ``None`` = it counts again. What nights before said
    stays as it was."""
    async with database.async_session_maker() as db:
        if await db.get(Chat, chat_id) is None:
            raise ValueError("MC has no chat with this id.")
        title = "A chat is left out of the nightly comparison" if reason else "A chat counts in the nightly comparison again"
        nth = max((d.get("nth", 0) for d in await _words_in_order(db)), default=0) + 1
        db.add(ActivityEvent(event_type=LEFT_OUT, title=title, detail={"chatId": str(chat_id), "reason": reason, "nth": nth}))
        await db.commit()


def _code() -> str:
    """Changes with the code that makes and compares the record. Only shown:
    whether the days before still count is for a person to say."""
    here = Path(__file__).parent
    found = hashlib.sha256()
    for path in sorted([*(here / "chat_core").glob("*.py"), here / "chat_compare.py", here / "omp_own_record.py"]):
        found.update(path.read_bytes())
    return found.hexdigest()[:10]


def _told(report: compare.Report, apart: dict[str, str]) -> dict[str, Any]:
    counted = [c for c in report.chats if c.chat_id not in apart]
    return {
        "compared": len(counted), "verdicts": dict(Counter(c.verdict for c in counted)),
        "chats": [{
            "chatId": c.chat_id, "session": c.session, "verdict": c.verdict,
            "differences": [{"count": n, "kind": kind, "what": what} for (kind, what), n in Counter(
                (d.kind, d.what) for d in c.differences if d.reason is None).items()],
        } for c in counted if c.verdict not in (compare.SAME, compare.EXPLAINED)],
        "deleted": report.deleted, "coreAlone": report.core_alone, "unheard": sorted(report.unheard), "notCovered": sorted(report.not_covered),
        "lastCopy": sorted(report.last_copy),
        "leftOut": [{"chatId": c.chat_id, "verdict": c.verdict, "reason": apart[c.chat_id]} for c in report.chats if c.chat_id in apart],
        # A place can write anything there.
        "programs": sorted({c.version if re.fullmatch(r"[0-9A-Za-z.-]{1,20}", c.version) else "unknown" for c in report.chats if c.version}),
    }


async def run_if_due(now: datetime | None = None) -> dict[str, Any] | None:
    """Compares when this night has no result yet; ``None`` = nothing to do."""
    now = now or datetime.now(timezone.utc)
    if settings.chat_core_mode == "off":
        return None
    night = str(night_of(now))
    await _void_what_was_said_in_advance(night)
    if night in await _nights():
        return None
    began, _waited[night] = time.monotonic(), _waited[night] + 1
    said: dict[str, Any] = {"night": night, "finished": False, "mode": settings.chat_core_mode, "code": await asyncio.to_thread(_code)}
    try:
        report = await asyncio.wait_for(compare.compare_all(since=_ALL), LIMIT_S)
        said |= {"finished": True, **_told(report, await left_out())}
    except compare.Busy:
        return None  # somebody compares by hand: with the next round
    except Exception as exc:  # noqa: BLE001 — a night without a result says why
        logger.warning("the nightly chat comparison did not finish", exc_info=True)
        said["why"] = f"longer than {LIMIT_S:g} s" if isinstance(exc, TimeoutError) else type(exc).__name__
    said["seconds"] = round(time.monotonic() - began, 1)
    result = verdict_of(said)
    if _only_unfinished(said):
        over = datetime.combine(night_of(now), datetime.min.time(), timezone.utc) + timedelta(hours=HOUR) + AGAIN_UNTIL
        if _waited[night] < AGAIN and now < over:
            return None
        said["why"] = f"looked at {_waited[night]} times, and conversations were still going on or were never closed"
    async with database.async_session_maker() as db:
        db.add(ActivityEvent(event_type=NIGHT, title=f"Nightly chat comparison: {result}", detail=said,
                             severity="info" if result in (CLEAN, EMPTY) else "warning"))
        await db.commit()
    return said


def _only_unfinished(night: dict[str, Any]) -> bool:
    """Is there nothing against this night but what was not finished yet? One
    open difference is written down at once: no later round washes it off."""
    open_ = {v for v, n in (night.get("verdicts") or {}).items() if n and v not in (compare.SAME, compare.EXPLAINED)}
    return bool(night.get("finished")) and open_ == {compare.LATER} and not night.get("unheard")


def verdict_of(night: dict[str, Any] | None) -> str:
    """Only what was compared and has no open difference is clean."""
    if night is None:
        return MISSING
    if not night.get("finished"):
        return NOT_FINISHED
    verdicts = night.get("verdicts") or {}
    if verdicts.get(compare.NOT_EXPLAINED):
        return DIFFERS
    if night.get("unheard") or any(n for v, n in verdicts.items() if v not in (compare.SAME, compare.EXPLAINED)):
        return NOT_CHECKED  # also a verdict this code does not know
    return CLEAN if night.get("compared") else EMPTY


async def as_text(days: int, now: datetime | None = None) -> str:
    """One line per night, the newest first, and the chats that differ."""
    today = night_of(now or datetime.now(timezone.utc))
    known = await _nights()
    out, codes = [], set()
    for back in range(days):
        night = str(today - timedelta(days=back))
        said = known.get(night)
        line = f"{night}  {verdict_of(said)}"
        if said is None:
            out.append(line)
            continue
        codes.add(said.get("code"))
        counted = ", ".join(f"{n} {word}" for word, n in sorted((said.get("verdicts") or {}).items()))
        out.append(f"{line}  ({said.get('compared', 0)} compared{': ' + counted if counted else ''}; {said['seconds']} s; "
                   f"code {said.get('code')}{', omp ' + ', '.join(said['programs']) if said.get('programs') else ''})")
        if said.get("coreAlone"):
            out.append(f"    {said['coreAlone']} in the new record alone: begun there, nothing to compare")
        if said.get("why"):
            out.append(f"    Why: {said['why']}")
        for chat in said.get("chats") or []:
            out.append(f"    {chat['chatId']} (session {chat['session']}): {chat['verdict']}")
            out += [f"        {d['count']} x {d['kind']}: {d['what']}" for d in chat["differences"]]
        out += [f"    agent {slug}: it worked, and there is no journal of it that can be read" for slug in said.get("unheard") or []]
        out += [f"    sealed place {slug}: it could not be reached, compared up to its last copy" for slug in said.get("lastCopy") or []]
        if said.get("notCovered"):
            out.append(f"    not covered, they write no journal and their chats do not move: {', '.join(said['notCovered'])}")
        out += [f"    left out: {c['chatId']} ({c['verdict']}), because: {c['reason']}" for c in said.get("leftOut") or []]
    if len(codes) > 1:
        out.append("The code of the chat changed in this time. Whether the nights before that still count is yours to say.")
    return "\n".join(out) + "\n"
