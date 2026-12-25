"""Reading a chat journal: file -> lines -> entries. No database here.

Built against ``docs/specs/chat-journal.md``. Two halves:

* :func:`read_piece` takes the complete lines behind a :class:`Position` and
  names everything that makes the record of the session incomplete;
* :class:`Fold` applies them to the entries as they are stored: a key is one
  entry, its last line has the content, its first line the place.

What the entries look like: ``docs/specs/chat-entries.md``.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
from collections.abc import Iterable
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.services.chat_core import values
from app.services.open_below import open_below

logger = logging.getLogger(__name__)

FORMAT = 1
#: One read. A line has at most 1 MiB, so a piece always holds whole lines.
PIECE_BYTES = 4 * 1024 * 1024
#: Lines per transaction.
PIECE_LINES = 500
_TAIL_BYTES = 256

#: Reasons of a ``gap`` entry this side adds to the writer's own.
LINE_MISSING = "line_missing"
LINE_UNREADABLE = "line_unreadable"
FILE_SHORTENED = "file_shortened"
FILE_REPLACED = "file_replaced"
FILE_GONE = "file_gone"
BEGINNING_MISSING = "beginning_missing"


class UnknownFormat(Exception):
    """The journal says it follows rules this code does not know."""


@dataclass(frozen=True)
class Position:
    """How far a journal has been read: the byte behind the last line, that
    line's ``n``, and a hash of the bytes before that place."""

    offset: int = 0
    n: int = 0
    tail: str | None = None


@dataclass(frozen=True)
class Gap:
    """Something of the session is missing here. ``key`` is made from the
    place in the journal, so reading it again adds nothing."""

    key: str
    reason: str
    lost: int | None = None
    since: str | None = None
    at: str | None = None


@dataclass(frozen=True)
class Piece:
    start: Position
    end: Position
    #: Lines (dicts) and gaps, in the order of the file.
    items: list[dict[str, Any] | Gap] = field(default_factory=list)
    #: More complete lines wait behind ``end``.
    more: bool = False
    #: The lines lie in the old part, and it is what it was (:class:`OldPart`).
    old: bool = False


#: The old part is fingerprinted in blocks of so many bytes.
CHUNK = 256 * 1024


@dataclass(frozen=True)
class OldPart:
    """A part of a journal that was written while MC did not keep the
    operator's words: up to the byte ``bytes``, from ``start``. With a
    fingerprint of each block from the file's beginning, because the file is
    the place's and it can rewrite it. ``sums`` ``None``: not checked."""

    bytes: int
    sums: list[str] | None
    start: int = 0

    def holds(self, path: Path, start: int, data: bytes, *, root: Path | None = None) -> bool:
        """Is ``data``, read at ``start``, what stood there then? The blocks
        it lies in are read once more, and have to say the same."""
        end = start + len(data)
        if start < self.start or end > self.bytes:
            return False
        if self.sums is None:
            return True
        first, last = start // CHUNK, -(-end // CHUNK)
        with _open(path, root) as fh:
            fh.seek(first * CHUNK)
            block = fh.read(min(last * CHUNK, self.bytes) - first * CHUNK)
        at = start - first * CHUNK
        return block[at : at + len(data)] == data and _sums(block) == self.sums[first:last]


#: A number no journal reaches; above it the database and a client's language
#: count wrong.
MAX_N = 2**53


def _tail(data: bytes) -> str:
    return hashlib.sha256(data[-_TAIL_BYTES:]).hexdigest()


def _no_constant(name: str) -> None:
    raise ValueError(f"{name} is no JSON")


def _clean(value: Any) -> Any:
    """Without what a database text cannot hold: U+0000, lone surrogates."""
    if isinstance(value, str):
        return value.replace("\x00", "").encode("utf-8", "replace").decode("utf-8")
    if isinstance(value, dict):
        return {_clean(k): _clean(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_clean(v) for v in value]
    return value


def _parse(raw: bytes) -> dict[str, Any] | None:
    try:
        line = _clean(json.loads(raw.decode("utf-8"), parse_constant=_no_constant))
    except (ValueError, RecursionError):
        return None
    if not isinstance(line, dict) or not isinstance(line.get("type"), str):
        return None
    n = line.get("n")
    return line if isinstance(n, int) and not isinstance(n, bool) and 0 < n < MAX_N else None


def _sums(data: bytes) -> list[str]:
    return [hashlib.sha256(data[i : i + CHUNK]).hexdigest()[:32] for i in range(0, len(data), CHUNK)]


def _open(path: Path, root: Path | None = None) -> Any:
    """The file lies in the place's folder: no link on the way, no pipe that blocks."""
    return open_below(root or path.parent, path)


def sums_of(path: Path, size: int, *, root: Path | None = None) -> list[str]:
    """The fingerprints of the first ``size`` bytes (:class:`OldPart`)."""
    out: list[str] = []
    with _open(path, root) as fh:
        while size > 0 and (data := fh.read(min(CHUNK, size))):
            out += _sums(data)
            size -= len(data)
    return out


def whole_bytes(path: Path, *, root: Path | None = None) -> int:
    """How far the finished lines of ``path`` reach."""
    with _open(path, root) as fh:
        end = fh.seek(0, os.SEEK_END)
        while end > 0:
            begin = max(0, end - PIECE_BYTES)
            fh.seek(begin)
            at = fh.read(end - begin).rfind(b"\n")
            if at >= 0:
                return begin + at + 1
            end = begin
    return 0


def read_piece(
    path: Path, start: Position, *, session: str, lines: int = PIECE_LINES, old: Sequence[OldPart] = (),
    root: Path | None = None,
) -> Piece | None:
    """The next complete lines of ``path``; ``None`` = nothing new. ``session``
    only names the gaps. Bytes behind the last newline are no line yet and stay
    where they are. A piece lies in one of the ``old`` parts or beside them,
    never both. Raises ``OSError`` when the file cannot be read."""
    with _open(path, root) as fh:
        info = os.fstat(fh.fileno())
        items: list[dict[str, Any] | Gap] = []
        pos, lost_place = start, None
        base = max(0, pos.offset - _TAIL_BYTES)
        fh.seek(base)
        before = fh.read(pos.offset - base)
        if info.st_size < pos.offset:
            lost_place = FILE_SHORTENED
        elif pos.offset and _tail(before) != pos.tail:
            lost_place = FILE_REPLACED
        if lost_place:
            # From the start again: numbers behind the cut are given out a
            # second time, so an old ``n`` proves nothing any more. What is
            # stored already is recognised by its key.
            items.append(Gap(f"gap:{session}:{start.n}@{start.offset}", lost_place))
            pos, before = Position(), b""
            fh.seek(0)
        data = fh.read(PIECE_BYTES)
        edges = [] if lost_place else [e for o in old for e in (o.start, o.bytes) if pos.offset < e < pos.offset + len(data)]
        if edges and b"\n" in (part := data[: min(edges) - pos.offset]):
            data = part  # else the file was rewritten, and the edge lies in a line
    if b"\n" not in data:
        if len(data) < PIECE_BYTES:
            return Piece(start, pos, items) if items else None
        # Longer than any line may be: skip it, in steps of a piece.
        items.append(Gap(f"gap:{session}:b{pos.offset}", LINE_UNREADABLE))
        return Piece(start, Position(pos.offset + len(data), pos.n, _tail(data)), items, more=True)

    offset, n, used, taken = pos.offset, pos.n, 0, 0
    whole = data[: data.rindex(b"\n") + 1]
    for raw in whole.split(b"\n")[:-1]:
        if taken == lines:
            break
        taken += 1
        at, used = offset + used, used + len(raw) + 1
        line = _parse(raw)
        if line is None:
            # It was a line, so it had a number: the next one is no jump.
            items.append(Gap(f"gap:{session}:b{at}", LINE_UNREADABLE))
            n += 1
            continue
        if line["n"] <= n:
            continue
        if line["type"] == "opened" and line.get("format", FORMAT) != FORMAT:
            raise UnknownFormat(f"format {line.get('format')!r}")
        if at == 0 and line["type"] != "opened":
            items.append(Gap(f"gap:{session}:head", BEGINNING_MISSING, at=line.get("at")))
        elif line["n"] > n + 1:
            items.append(Gap(f"gap:{session}:{n}-{line['n']}", LINE_MISSING, lost=line["n"] - n - 1, at=line.get("at")))
        n = line["n"]
        if line["type"] == "gap":
            lost, since = line.get("lost"), line.get("since")
            items.append(Gap(
                f"gap:{session}:{n}", values.code(line.get("reason")) or "error",
                lost=lost if isinstance(lost, int) and not isinstance(lost, bool) and 0 <= lost < MAX_N else None,
                since=values.when(since), at=line.get("at"),
            ))
        elif not _has_its_key(line):
            # It can be read and says nothing that can be kept.
            logger.warning("chat journal: line %s refused, key %.60r", n, line.get("key", line.get("turn")))
            items.append(Gap(f"gap:{session}:b{at}", LINE_UNREADABLE, at=line.get("at")))
        else:
            items.append(line)
    end = Position(offset + used, n, _tail(before + data[:used]))
    was_there = not lost_place and any(o.holds(path, offset, data[:used], root=root) for o in old)
    return Piece(start, end, _in_their_place(items), more=bool(edges) or used < len(whole) or len(data) == PIECE_BYTES, old=was_there)


def _in_their_place(items: list[dict[str, Any] | Gap]) -> list[dict[str, Any] | Gap]:
    """A line nobody can read has no time: it takes that of the line before it,
    else of the one behind it. With the time of reading, an old journal had its
    gap at the end of the chat."""
    def filled(row: Iterable[dict[str, Any] | Gap]) -> list[dict[str, Any] | Gap]:
        out, at = [], None
        for item in row:
            if isinstance(item, Gap):
                item = replace(item, at=at) if item.at is None and at else item
            else:
                at = item.get("at") or at
            out.append(item)
        return out

    return filled(filled(items)[::-1])[::-1]


# ── Lines -> entries ─────────────────────────────────────────────────────


@dataclass
class Entry:
    ts: datetime | None
    payload: dict[str, Any]
    turn: str | None = None
    native_ref: str | None = None
    changed: bool = False


class CutUnknown(Exception):
    """Where a journal began in today's copy cannot be said. That is never
    "there was nothing before": nothing may be taken out of sight for it."""


@dataclass(frozen=True)
class Cut:
    """The keys of what today's copy of a session held when its journal began,
    and of all it holds. Both empty: there is no copy."""

    before: frozenset[str] = frozenset()
    all: frozenset[str] = frozenset()
    #: When the journal began.
    at: datetime | None = None
    #: How long today's copy was when ``all`` was read; ``None`` = no copy.
    bytes: int | None = None
    #: It is the copy the journal began beside. Another file is what today's
    #: chat shows now; of what it showed before it can say nothing.
    same: bool = True

    def knows_what_was_shown(self) -> bool:
        return self.bytes is not None and self.same

    def fingerprint(self) -> dict[str, Any] | None:
        """What a later look can hold against today's copy: whether its
        beginning, as long as it was, still has these keys."""
        if self.bytes is None:
            return None
        return {"bytes": self.bytes, "keys": keys_digest(self.all)}

    def is_later(self, ts: datetime | None) -> bool:
        """It cannot have been there before the journal."""
        return ts is not None and self.at is not None and ts > self.at


def keys_digest(keys: Iterable[str]) -> str:
    return hashlib.sha256("\n".join(sorted(keys)).encode()).hexdigest()


#: What a journal can say under a key ``card:``. MC's own rows with such a key
#: have a kind no journal can write.
CARD_KINDS = ("error", "notice", "message", "thinking", "tool", "plan")

#: Entry keys a journal may use. Everything else is refused: the content of a
#: session folder comes from the place, and a key like ``switch:…`` would let
#: it rewrite a row of MC's own.
_KEYS = {"entry": ("msg:", "e:", "tool:", "card:"), "compaction": ("compaction:",), "request": ("req:",)}
_MAX_KEY = 300
#: What every key of the core begins with. Of today's writers' keys only those
#: of a step begin like one (``tool:<call>``, here ``tool:<turn>:<call>``).
CORE_KEYS = (*(k for kinds in _KEYS.values() for k in kinds), "turn:", "gap:")


_CLOSED = ("answered", "declined", "cancelled", "expired")

#: Codes of the notice that stands for something this code does not take as
#: what it says it is.
UNKNOWN_KIND = "unknown_kind"
UNKNOWN_ROLE = "unknown_role"
UNKNOWN_REQUEST = "unknown_request"


#: The files a harness read along with a message: names and numbers of lines.
FILE_MENTION = "file_mention"


def _notice(code: str, was: Any, data: Any) -> dict[str, Any]:
    """Not refused, because nothing the harness says is dropped; not taken at
    its word either. Its text stays readable."""
    said = data if isinstance(data, dict) else {}
    text = next((t for k in ("text", "message", "title") if (t := values.said(said.get(k)))), "")
    return {"kind": "notice", "code": code, "text": text, "data": {"kind": values.shown(str(was))[:40]}}


def _said(kind: Any, data: Any) -> dict[str, Any]:
    """The payload of an ``entry`` line: only the fields its kind has, each in
    its one form (``values``). The words come from the place, and a client
    takes some kinds and fields for MC's or the operator's own — a card,
    ``source``, an ``answer``; those are not in the table."""
    if not isinstance(kind, str) or kind not in values.ENTRY:
        return _notice(UNKNOWN_KIND, kind, data)
    out = values.entry(kind, data)
    if kind == "message":
        if out["role"] is None:
            return _notice(UNKNOWN_ROLE, data.get("role") if isinstance(data, dict) else None, data)
        if out.get("origin") is None:
            out.pop("origin", None)
            if out["role"] == "user":
                out["origin"] = None  # unknown
    elif kind == "tool" and "kind" in out:
        out["tool_kind"] = out.pop("kind")
    elif kind in ("error", "notice"):
        # Values for the sentence of a card, nothing that acts: a client sends
        # the turn's message again by its id, not a text that stands here.
        out["data"].pop("retryText", None)
        if out.get("code") == FILE_MENTION:
            out["text"] = values.shown(out["text"] or "")  # names, not what somebody says
    out["kind"] = kind
    return out


def _kind_of(line: dict[str, Any]) -> str | None:
    kind = line["type"]
    if kind in ("request_opened", "request_closed"):
        return "request"
    return kind if kind in _KEYS else None


def _turn_key(line: dict[str, Any]) -> str | None:
    turn = line.get("turn")
    return f"turn:{turn}" if isinstance(turn, str) and 0 < len(turn) <= 80 else None


def _key_ok(kind: str, key: Any) -> bool:
    return isinstance(key, str) and len(key) <= _MAX_KEY and key.startswith(_KEYS[kind])


def _has_its_key(line: dict[str, Any]) -> bool:
    if line["type"] in ("turn_started", "turn_ended"):
        return _turn_key(line) is not None
    kind = _kind_of(line)
    return kind is None or _key_ok(kind, line.get("key"))


def keys_of(items: Iterable[dict[str, Any] | Gap]) -> set[str]:
    """The entries these lines touch: what a :class:`Fold` must be given."""
    keys: list[Any] = []
    for item in items:
        if isinstance(item, Gap):
            keys.append(item.key)
        elif item["type"] in ("turn_started", "turn_ended"):
            keys.append(_turn_key(item))
        elif _kind_of(item):
            keys += [item.get("key"), _refused_key(item)]
        elif item["type"] == "ref":
            keys += _ref_keys(item)
        elif item["type"] == "helper":
            keys.append(item.get("step"))
    return {k for k in keys if isinstance(k, str) and 0 < len(k) <= _MAX_KEY}


def begun_in(lines: Iterable[dict[str, Any]]) -> dict[str, datetime | None]:
    """Everything a journal puts into the chat, with its place: what must
    stand there when it is read to its end."""
    out: dict[str, datetime | None] = {}
    for line in lines:
        if not isinstance(line.get("type"), str):
            continue
        key = _turn_key(line) if line["type"] == "turn_started" else line.get("key") if (
            kind := _kind_of(line)) is not None and _key_ok(kind, line.get("key")) else None
        if key is not None:
            out.setdefault(key, parse_ts(line.get("ts")) or parse_ts(line.get("at")))
    return out


def _refused_key(item: dict[str, Any]) -> str:
    return f"gap:{item.get('key')}:{item['n']}"


def _ref_keys(item: dict[str, Any]) -> list[str]:
    keys = item.get("keys")
    return [k for k in keys if isinstance(k, str)] if isinstance(keys, list) else []


def parse_ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        ts = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=timezone.utc)


def _ended_at(item: dict[str, Any]) -> str | None:
    return values.when(item.get("began")) or values.when(item.get("ts"))


_TURN_START = ("trigger", "message", "attempt", "cause", "model", "effort")
_TURN_END = ("reason", "stop_reason", "code", "detail", "by", "background", "usage", "context", "cost")


class Fold:
    """Applies lines to entries. ``stored``: what the database has for
    :func:`keys_of` the lines. ``last_ts``: the chat's last place, for the
    gaps, which are rows of MC's own. ``now``: the clock."""

    def __init__(self, stored: dict[str, Entry], *, last_ts: datetime | None, now: datetime) -> None:
        self.entries = dict(stored)
        self._last = last_ts
        self._now = now
        #: A turn ended that never began here, or a line had to be left out
        #: for what the chat holds.
        self.missing = False

    def changed(self) -> dict[str, Entry]:
        return {k: e for k, e in self.entries.items() if e.changed}

    def apply(self, item: dict[str, Any] | Gap) -> None:
        if isinstance(item, Gap):
            self._gap(item)
            return
        kind = _kind_of(item)
        if kind is not None:
            if not _key_ok(kind, item.get("key")):
                logger.warning("chat journal: line %s refused, key %.60r", item["n"], item.get("key"))
                return
            stored = self.entries.get(item["key"])
            if stored is not None and stored.payload.get("kind") == "card":
                logger.warning("chat journal: line %s refused, %s is a card of MC", item["n"], item["key"])
                self.missing = True
                self._gap(Gap(_refused_key(item), LINE_UNREADABLE, at=item.get("at")))
                return
        handler = getattr(self, f"_{item['type']}", None)
        if handler is not None:  # a line type this code does not know is ignored
            handler(item)

    # -- one entry ---------------------------------------------------------

    def _put(self, key: str, item: dict[str, Any], payload: dict[str, Any]) -> Entry:
        entry = self.entries.get(key)
        if entry is None:
            ts = parse_ts(item.get("ts")) or parse_ts(item.get("at")) or self._now
            entry = self.entries[key] = Entry(ts=ts, payload={})
            if self._last is None or ts > self._last:
                self._last = ts
        # ``began`` is the time a person is shown. A line about the end has
        # its own (see ``_ended_at``), the beginning keeps the first.
        began = entry.payload.get("began") or (
            item.get("began") if entry.payload == {} or item["type"] in ("entry", "compaction") else None)
        beside = values.shaped(values.BESIDE, {"began": began, "cut": item.get("cut"), "replaced": item.get("replaced")})
        payload |= {k: v for k, v in beside.items() if v}
        # The place never changes, so neither does the time written beside it.
        payload["ts"] = _iso(entry.ts)
        entry.payload = payload
        if isinstance(item.get("turn"), str) and len(item["turn"]) <= 80:
            entry.turn = item["turn"]
        self._ref_on(entry, item.get("native_ref"))
        entry.changed = True
        return entry

    @staticmethod
    def _ref_on(entry: Entry, native_ref: Any) -> None:
        # No id means "not known yet", never "none any more".
        if isinstance(native_ref, str) and 0 < len(native_ref) <= 200 and entry.native_ref != native_ref:
            entry.native_ref, entry.changed = native_ref, True

    def _entry(self, item: dict[str, Any]) -> None:
        stored = self.entries.get(item["key"])
        kind, data = item.get("kind"), item.get("data")
        if item.get("replaced") and stored is not None:
            # The writer lost this content: what is known already stays.
            known = {k: v for k, v in stored.payload.items() if k not in ("kind", "tool_kind")}
            if "tool_kind" in stored.payload:
                known["kind"] = stored.payload["tool_kind"]
            kind = kind or stored.payload.get("kind")
            data = {**known, **(data if isinstance(data, dict) else {})}
        if item.get("replaced") and not isinstance(data, dict):
            data = {}
        if item.get("replaced") and kind == "message" and "role" not in data:
            # The key still says who spoke (the table of the spec).
            data = {**data, "role": "user" if item["key"].startswith("msg:") else "assistant"}
        self._put(item["key"], item, _said(kind, data))

    def _compaction(self, item: dict[str, Any]) -> None:
        said = values.shaped(values.COMPACTION, item, tuple(values.COMPACTION))
        self._put(item["key"], item, {"kind": "compaction", **said})

    # -- turns ---------------------------------------------------------------

    def _turn_started(self, item: dict[str, Any]) -> None:
        key = _turn_key(item)
        if key:
            begun = values.shaped({k: values.TURN[k] for k in _TURN_START}, item, _TURN_START)
            self._put(key, item, {"kind": "turn", "status": "running", **begun})

    def _turn_ended(self, item: dict[str, Any]) -> None:
        key = _turn_key(item)
        if not key:
            return
        stored = self.entries.get(key)
        self.missing = self.missing or stored is None
        begun = dict(stored.payload) if stored else {"kind": "turn", "beginning": "unknown"}
        self._put(key, item, {
            **begun, "status": "ended", "ended_at": _ended_at(item),
            **{k: v for k in _TURN_END if (v := values.TURN[k](item.get(k))) is not None},
        })

    # -- requests --------------------------------------------------------------

    def _request_opened(self, item: dict[str, Any]) -> None:
        sort, data = item.get("request"), item.get("data")
        if not isinstance(sort, str) or sort not in values.ASKED:
            self._put(item["key"], item, _notice(UNKNOWN_REQUEST, sort, data))
            return
        asked = values.question(data) if sort == "question" else values.shaped(values.ASKED[sort], data, ("choices",))
        entry = self._put(item["key"], item, {**asked, "kind": "request", "type": sort, "status": "open"})
        if sort == "permission" and isinstance(data, dict) and data.get("input") is not None \
                and not values.tells_all(data["input"], asked.get("input")):
            # Whoever allows it must have seen all of it.
            entry.payload["cut"] = [*entry.payload.get("cut", []), "data.input"]

    def _request_closed(self, item: dict[str, Any]) -> None:
        stored = self.entries.get(item["key"])
        if stored is not None and stored.payload.get("kind") != "request":
            return  # it was never one here
        asked = dict(stored.payload) if stored else {"kind": "request", "type": None}
        status = item.get("status")
        self._put(item["key"], item, {
            **asked, "status": status if isinstance(status, str) and status in _CLOSED else "cancelled",
            "answer": values.free(item.get("answer")), "reason": values.name(item.get("reason")), "ended_at": _ended_at(item),
        })

    # -- what is said about an entry later -----------------------------------

    def _ref(self, item: dict[str, Any]) -> None:
        if item.get("role") == "toolResult":
            return  # the step keeps the id of the message that called it
        for key in _ref_keys(item):
            entry = self.entries.get(key)
            if entry is None:
                logger.warning("chat journal: line %s names %.80r, which is no entry yet", item["n"], key)
            else:
                self._ref_on(entry, item.get("native_ref"))

    def _helper(self, item: dict[str, Any]) -> None:
        step = item.get("step")
        entry = self.entries.get(step) if isinstance(step, str) else None
        if entry is None or entry.payload.get("kind") != "tool":
            logger.warning("chat journal: helper %.60r ended, its step is not known", item.get("id"))
            return
        news = {k: v for k, v in (values.helper(item) or {}).items() if k in ("id", "status", "duration_ms") and v is not None}
        helpers = [h for h in entry.payload.get("helpers") or [] if isinstance(h, dict)]
        if any(h.get("id") == item.get("id") for h in helpers):
            helpers = [{**h, **news} if h.get("id") == item.get("id") else h for h in helpers]
        else:
            helpers.append(news)
        entry.payload = {**entry.payload, "helpers": helpers}
        entry.changed = True

    def _gap(self, gap: Gap) -> None:
        if gap.key in self.entries:
            return
        ts = parse_ts(gap.at) or self._now
        if self._last is not None and ts <= self._last:
            ts = self._last + timedelta(milliseconds=1)
        self._last = ts
        self.entries[gap.key] = Entry(
            ts=ts,
            payload={"kind": "gap", "ts": _iso(ts), "reason": gap.reason, "lost": gap.lost, "since": gap.since},
            changed=True,
        )


def _iso(ts: datetime | None) -> str | None:
    if ts is None:
        return None
    ts = ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)
    return ts.isoformat(timespec="milliseconds").replace("+00:00", "Z")
