"""Is the chat core's record as good as today's? (ADR-117, etappe 1, PR 9)

One session at a time, by content, from three sides:

* ``core``  — the entries of the chat core;
* ``today`` — what today's reader makes of today's copy of the session;
* ``own``   — what the harness itself wrote down (``TranscriptAdapter.
  own_record``), read by code neither of the others uses.

``own`` is the judge. The first two hang on the same receiver: what is lost
there is missing on both sides, and comparing them would say "same". So

1. everything in ``own`` must be in the core. What is not is a **loss**;
2. where today and the core differ, the harness's own words decide. A
   difference is *explained* only by a fact found in this session, never by a
   list of names; each one is counted under its reason. Everything else is
   NOT explained.

Pure functions, no database, no files.
"""
from __future__ import annotations

import itertools
import json
import re
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from functools import cached_property
from typing import Any

from app.services.chat_core import values, words
from app.services.chat_core.journal import Entry, parse_ts
from app.services.neutralise import neutralise

#: Two clocks reads of the same moment, one in the harness, one in the adapter.
SLACK = timedelta(seconds=2)
#: Shorter pieces of text prove nothing when a text was cut.
_HEAD = 400


@dataclass(eq=False)
class Item:
    """One thing in a chat, whoever says so."""

    kind: str
    text: str = ""
    at: datetime | None = None
    #: The last time something was said about it.
    until: datetime | None = None
    ref: str | None = None
    turn: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    @cached_property
    def words(self) -> str:
        return _words(self.text)

    @cached_property
    def letters(self) -> str:
        return re.sub(r"\s", "", self.text)

    @cached_property
    def result(self) -> str:
        return _words(self.data.get("result"))


@dataclass(frozen=True)
class Difference:
    kind: str
    what: str
    #: Why the core is right all the same. ``None`` = NOT explained.
    reason: str | None = None
    example: str = ""


@dataclass
class Result:
    differences: list[Difference] = field(default_factory=list)
    #: How many of each kind were found on each side.
    counts: dict[str, dict[str, int]] = field(default_factory=dict)

    @property
    def unexplained(self) -> list[Difference]:
        return [d for d in self.differences if d.reason is None]


# ── The three sides as items ─────────────────────────────────────────────

_CORE_TEXT = {"thinking": "thought", "plan": "plan", "compaction": "compaction", "gap": "gap"}


def core_items(entries: dict[str, Entry], last_word: dict[str, datetime]) -> list[Item]:
    """``last_word``: when the journal last said something about a key."""
    out = []
    for key, entry in sorted(entries.items(), key=lambda kv: (kv[1].ts is None, kv[1].ts)):
        p = entry.payload
        kind, text, data = p.get("kind"), p.get("text") or "", dict(p)
        if kind == "message":
            kind = "operator" if p.get("role") == "user" else "agent"
        elif kind == "tool":
            kind, data["call"] = "step", p.get("call")
        elif kind == "plan":
            text = _plan(p.get("items"))
        elif kind == "request":
            data["id"] = key.removeprefix("req:")
            kind, text = ("question", p.get("message")) if p.get("type") == "question" else ("permission", p.get("title"))
        elif kind == "notice" and p.get("code") == words.NO_RECORD:
            kind = "operator"  # said, by whom MC does not know: that is a finding of its own
        elif kind in ("error", "notice"):
            kind = "card"
        kind = _CORE_TEXT.get(kind, kind)
        out.append(Item(kind, text or "", entry.ts, last_word.get(key, entry.ts), entry.native_ref, entry.turn, data))
        if kind == "turn" and (p.get("usage") or p.get("context")):
            usage, context = p.get("usage") or {}, p.get("context") or {}
            ended = parse_ts(p.get("ended_at"))
            out.append(Item("reading", "", ended, ended, None, entry.turn, {
                "output": usage.get("output"), "used": context.get("used"), "size": context.get("size")}))
    return out


def today_items(events: Iterable[dict[str, Any]]) -> list[Item]:
    out: list[Item] = []
    questions: dict[str, Item] = {}
    permissions: list[Item] = []
    for ev in events:
        kind, at, text = ev.get("kind"), parse_ts(ev.get("ts")), ev.get("text") or ""
        item = Item(str(kind), text, at, at, data=dict(ev))
        if kind == "message" and ev.get("role") in ("user", "assistant"):
            item.kind = "operator" if ev["role"] == "user" else "agent"
        elif kind == "message":
            source = ev.get("source") or {}
            who = ev.get("teammate")
            if who == "acp-permission":
                item.kind = "permission"
                permissions.append(item)
            elif who == "acp-permission-decision":
                if permissions:
                    permissions[-1].data["status"] = "answered"
                    permissions[-1].until = at
                continue
            elif source.get("kind") in ("error", "notice"):
                item.kind = "card"
                item.data["code"] = (ev.get("error") or ev.get("notice") or {}).get("code") or source.get("title")
            else:
                item.kind, item.data["what"] = "report", who or source.get("kind")
        elif kind == "thinking":
            item.kind = "thought"
        elif kind == "tool":
            item.kind, item.data["call"] = "step", ev.get("toolUseId")
        elif kind == "todo":
            item.kind, item.text = "plan", _plan(ev.get("items"))
        elif kind == "elicitation":
            item.kind, item.text, item.data["id"] = "question", ev.get("message") or "", ev.get("elicitationId")
            item.data["status"] = "open"
            if str(item.data["id"]).startswith("perm"):
                item.kind = "permission"  # asked with the same card
            questions[ev.get("elicitationId")] = item
        elif kind == "elicitation_result":
            if (asked := questions.get(ev.get("elicitationId"))) is not None:
                asked.data.update(status=ev.get("status"), answer=ev.get("content"))
                asked.until = at
            continue
        elif kind == "usage":
            size = ev.get("contextWindow")
            item.kind = "reading"
            item.data = {"output": ev.get("outputTokens"), "used": ev.get("inputTokens"), "size": size}
        out.append(item)
    return out


def own_items(record: Iterable[dict[str, Any]]) -> list[Item]:
    return [
        Item(r["kind"], r.get("text") or "", parse_ts(r.get("at")), parse_ts(r.get("ended_at") or r.get("at")),
             r.get("id"), None, dict(r))
        for r in record
    ]


def _plan(items: Any) -> str:
    rows = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    return "\n".join(f"[{i.get('status')}] {i.get('content')}" for i in rows)


# ── Content ──────────────────────────────────────────────────────────────


def _words(text: Any) -> str:
    """What was said, without how the spaces fell."""
    if not isinstance(text, str):
        return ""
    return re.sub(r"\s+", " ", text.replace("\x00", "").encode("utf-8", "replace").decode()).strip()


def _was_cut(item: Item) -> bool:
    d = item.data
    return bool(d.get("chars") or d.get("cut") or d.get("textTruncated") or d.get("replaced"))


def same_text(a: Item, b: Item) -> bool:
    x, y = a.words, b.words
    if x == y:
        return True
    return (_was_cut(a) or _was_cut(b)) and len(x) >= _HEAD and len(y) >= _HEAD and x[:_HEAD] == y[:_HEAD]


def _short(text: Any, limit: int = 100) -> str:
    said = _words(text if isinstance(text, str) else json.dumps(text, ensure_ascii=False, default=str))
    return said if len(said) <= limit else said[: limit - 1] + "…"


def _near(item: Item, other: Item) -> float:
    return abs((item.at - other.at).total_seconds()) if item.at and other.at else 1e12


# ── The comparison ───────────────────────────────────────────────────────

#: Reasons. A sentence for the report, for a person who reads no code.
GONE_ON = "The agent went on by itself after its reply. Today's chat never shows that; the new record has it."
OWN_CONFIRMS = "The agent's own file has it too. Today's chat lost it."
GLUED = "The agent said this in several messages. Today's chat glues them into one bubble."
HALF = "A restart cut this answer off. The new record keeps the half that was there and says so."
AFTER_DEATH = ("The chat service had already stopped; the agent wrote this down alone in its last moment. "
               "Neither record could hear it.")
OWN_NAME = "Today's chat guesses the name of the step. The new record has the agent's own word."
LAST_WORD = "The step went on after its first \"done\" (it had started a helper). The new record has its last state."
CUT_OFF = "Its turn ended before the step did (stopped, or a restart). Today's chat shows it as done or running."
SHORTENED = "The text is the same, one side shortened it."
COMMAND = "A command and its answer, not a conversation: the agent carries it out and does not write it down."
NOT_REACHED = "Its turn broke off before the agent had the message."
NO_TEXT = "A turn without an answer still used the model. Today's chat writes no figures for it."
NEW_KIND = "Today's chat has no word for this."
EXPIRED = "A question never outlives its turn. Today's chat leaves it open, or takes a late answer that does nothing."
DRAWN = "Today's chat draws this change from what the step was given. The new record has the same input."
MODE = "The mode belongs to the state of the chat now, which is compared by itself."
HELPER = "The turn is over, but a helper works on. Today's chat takes that for idle."
LIST_GUESSES = "The chat list guesses from the age of a file. The chat service itself agrees with the new record."
SENT_AGAIN = "Sent again after a new conversation had begun. It stays one bubble, at its first place."
FAILED_TRY = "A try of the model that failed or was broken off without a word. There is nothing to show."
BEFORE = "From before MC wrote down what the operator sends. The words are the agent's."
UNCHECKED = "Today's view does not send the question back. MC keeps the one that stood in the chat."
NOT_ARRIVED = "The agent could not be reached when the operator answered, and then the question ended. MC says so in the chat."
FOR_THE_MODEL = "A note of the program to the model, or its own bookkeeping. It was decided that a chat does not show it."
WRITTEN_LATER = ("The agent did something by itself between the sending and its writing the message down. The new record goes by "
                 "the sending.")
OWN_FILE_ONLY = "The result was sent in another form; the agent's own file has what the new record has."


class _Pairs:
    """Who belongs to whom. Every item is given away once. A long chat has
    tens of thousands, so the ones that can belong are looked up, not
    searched for."""

    def __init__(self, items: Sequence[Item]) -> None:
        self._of: dict[str, list[Item]] = {}
        self._by: dict[tuple[str, str, Any], list[Item]] = {}
        for item in items:
            self._of.setdefault(item.kind, []).append(item)
            for name, value in _names(item):
                self._by.setdefault((item.kind, name, value), []).append(item)
        self._lines: dict[tuple, _Line] = {}
        self.taken: set[int] = set()
        self.kinds = self._of.keys()

    def line(self, kind: str, *name: Any) -> _Line:
        if (found := self._lines.get((kind, *name))) is None:
            items = self._by.get((kind, *name), []) if name else self._of.get(kind, [])
            found = self._lines[(kind, *name)] = _Line(items)
        return found

    def left(self, kind: str) -> list[Item]:
        return [i for i in self._of.get(kind, []) if id(i) not in self.taken]

    def named(self, kind: str, name: str, value: Any) -> list[Item]:
        return [i for i in self._by.get((kind, name, value), []) if id(i) not in self.taken]

    def take(self, item: Item) -> Item:
        self.taken.add(id(item))
        return item


def _names(item: Item) -> Iterable[tuple[str, Any]]:
    if item.ref is not None:
        yield "ref", item.ref
    if item.kind == "step":
        yield "call", item.data.get("call")
    elif item.words:
        yield "words", item.words


def _pick(pairs: _Pairs, want: Item, same) -> Item | None:
    """The nearest one that fits: of those with the very same words, else of
    all."""
    for line in _where(pairs, want):
        for item in line.from_the_nearest(want.at):
            if id(item) not in pairs.taken and same(item):
                return pairs.take(item)
    return None


def _where(pairs: _Pairs, want: Item) -> list[_Line]:
    return ([pairs.line(want.kind, "words", want.words)] if want.words else []) + [pairs.line(want.kind)]


#: Written down in the moment it ended.
AT_ONCE = timedelta(milliseconds=250)


def _match(pairs: _Pairs, wants: Iterable[Item], same) -> dict[int, Item]:
    """``id`` of each wanted one -> its item, for all at once: an agent says
    "Done." again and again, and then the words do not tell which one it was.
    ``same(want, item)``. First goes what has the same id, then what fits by
    its time, and only then, of what is left, the nearest: that one has
    another time. So one that is missing leaves no other without its own."""
    of: dict[str, list[Item]] = {}
    for want in wants:
        if want.kind in pairs.kinds:
            of.setdefault(want.kind, []).append(want)
    found: dict[int, Item] = {}
    for group in of.values():
        for want in group:
            if want.ref is not None and (mine := _nearest(
                    pairs, want, [i for i in pairs.named(want.kind, "ref", want.ref) if same(want, i)])) is not None:
                found[id(want)] = mine
        in_time = sorted((w for w in group if w.at and id(w) not in found), key=lambda w: w.at)
        # Whose end it was, in their order. Where the pauses are short and the
        # writing took a moment, that leads to the neighbour, and one is left
        # over; then all of them by the wider measure from the first one on.
        fits = _fitting(pairs, in_time, same, AT_ONCE, SLACK)
        if len(fits) < len(in_time) and len(others := _fitting(pairs, in_time, same, SLACK)) > len(fits):
            fits = others
        found |= {want: pairs.take(mine) for want, mine in fits.items()}
        for want in group:
            if id(want) not in found and (mine := _pick(pairs, want, lambda i, w=want: same(w, i))) is not None:
                found[id(want)] = mine
    return found


def _fitting(pairs: _Pairs, in_time: list[Item], same, *slacks: timedelta) -> dict[int, Item]:
    """In the order of time, each to the one that began first."""
    found: dict[int, Item] = {}
    taken = set(pairs.taken)
    for slack in slacks:
        for want in in_time:
            if id(want) in found:
                continue
            for line in _where(pairs, want):
                here = (i for i in line.around(want.at, slack) if id(i) not in taken and same(want, i))
                if (mine := min(here, key=lambda i: _span(i)[0], default=None)) is not None:
                    break
            if mine is not None:
                found[id(want)] = mine
                taken.add(id(mine))
    return found


def _span(item: Item) -> tuple[datetime, datetime] | None:
    """From when to when the core says a thing was going on."""
    began = parse_ts(item.data.get("began")) or item.at
    return None if began is None else (began, max(item.until or began, began))


class _Line:
    """Items by their time. The one that belongs is nearly always the first
    one looked at, also among thousands that say the same."""

    #: What goes on for longer is looked at each time: it is rare, and one
    #: that never ended would keep all behind it in sight.
    LONG = timedelta(minutes=10)

    def __init__(self, items: list[Item]) -> None:
        self._timed = sorted((i for i in items if i.at), key=lambda i: i.at)
        self._times = [i.at for i in self._timed]
        self._all = items
        self._others = [i for i in items if not i.at]
        spans = [(*span, n) for n, i in enumerate(items) if (span := _span(i))]
        self._spans = sorted((s for s in spans if s[1] - s[0] <= self.LONG), key=lambda s: (s[1], s[0]))
        self._ends = [end for _, end, _ in self._spans]
        self._long = [s for s in spans if s[1] - s[0] > self.LONG]

    def around(self, at: datetime, slack: timedelta) -> Iterable[Item]:
        """Those that were going on then."""
        for begin, end, n in itertools.chain(
                itertools.islice(self._spans, bisect_left(self._ends, at - slack), bisect_right(self._ends, at + slack + self.LONG)),
                self._long):
            if begin - slack <= at <= end + slack:
                yield self._all[n]

    def from_the_nearest(self, at: datetime | None) -> Iterable[Item]:
        if at is None:
            yield from self._all
            return
        right = bisect_left(self._times, at)
        left = right - 1
        while left >= 0 or right < len(self._times):
            if right >= len(self._times) or left >= 0 and at - self._times[left] <= self._times[right] - at:
                yield self._timed[left]
                left -= 1
            else:
                yield self._timed[right]
                right += 1
        yield from self._others


def _nearest(pairs: _Pairs, want: Item, found: list[Item]) -> Item | None:
    return pairs.take(min(found, key=lambda i: _near(i, want))) if found else None


def compare(core: list[Item], today: list[Item], own: list[Item], *,
            silences: Sequence[tuple[datetime, datetime]] = ()) -> Result:
    """``silences``: when no chat service was there to hear anything."""
    out = Result()
    for side, items in (("core", core), ("today", today), ("own", own)):
        for item in items:
            row = out.counts.setdefault(item.kind, {"core": 0, "today": 0, "own": 0})
            row[side] += 1
    turns = {i.turn: i for i in core if i.kind == "turn"}
    _whose_words(out.differences.append, core)
    with_own = _against_own(out, core, own, turns, silences)
    _against_today(out, core, today, turns, with_own)
    return out


#: What a person would miss. The beginning and end of a turn and figures are
#: not: today's chat has no word for them, or counts them in another way.
_MISSED = ("operator", "agent", "thought", "step", "plan", "question", "permission", "card")


@dataclass(frozen=True)
class Lacks:
    """What the core has and today's copy has not."""

    #: In words, for a person.
    missing: list[str] = field(default_factory=list)
    #: The same, of a turn that has no end yet: it may still come.
    unfinished: list[str] = field(default_factory=list)
    #: Today's chat never shows what the agent says by itself after its reply,
    by_itself: int = 0
    #: nor the first half of an answer that a restart cut off.
    broken_off: int = 0


def missing_today(entries: dict[str, Entry], events: Iterable[dict[str, Any]]) -> Lacks:
    core = core_items(entries, {})
    turns = {i.turn: i for i in core if i.kind == "turn"}
    running = {t for t, i in turns.items() if i.data.get("status") == "running"}
    today = today_items(events)

    def lacks(items: list[Item]) -> list[Difference]:
        out = Result()
        _against_today(out, items, today, turns, {})
        return [d for d in out.differences if d.what == ONLY_NEW and d.kind in _MISSED]

    def told(gone: list[Difference]) -> list[str]:
        return [f"{_KINDS.get(d.kind, d.kind)}: {d.example}" for d in gone if d.reason is None]

    gone = lacks([i for i in core if i.turn not in running or i.turn is None])
    open_ = list((Counter(told(lacks(core))) - Counter(told(gone))).elements()) if running else []
    return Lacks(told(gone), open_, sum(d.reason == GONE_ON for d in gone), sum(d.reason == HALF for d in gone))


ONLY_NEW = "is in the new record, not in today's chat"
ONLY_TODAY = "is in today's chat, not in the new record"
_KINDS = {"operator": "a message to the agent", "agent": "an answer", "thought": "a thought", "step": "a step",
          "plan": "a task list", "permission": "a request", "card": "a notice"}


def told_before(differences: Iterable[Difference]) -> list[str]:
    """What a move into the core's record would change, for the person who
    decides: first what goes out of sight."""
    open_ = [d for d in differences if d.reason is None]
    gone = [f"goes out of sight: {_KINDS.get(d.kind, d.kind)}: {d.example}" for d in open_ if d.what == ONLY_TODAY]
    other = [f"{_KINDS.get(d.kind, d.kind)} {d.what}: {d.example}" for d in open_ if d.what != ONLY_TODAY]
    return [line + (f" ({n} times)" if n > 1 else "") for line, n in Counter(gone + other).items()]


def _deaf(at: datetime | None, silences: Sequence[tuple[datetime, datetime]]) -> bool:
    return at is not None and any(a <= at <= b for a, b in silences)


def _broke_off(item: Item, turns: dict[str | None, Item]) -> bool:
    turn = turns.get(item.turn)
    return turn is not None and turn.data.get("reason") in ("interrupted", "cancelled", "error", "failed")


def _by_itself(item: Item, turns: dict[str | None, Item]) -> bool:
    turn = turns.get(item.turn)
    return turn is not None and turn.data.get("trigger") == "harness"


# -- 0. the operator's words are MC's --------------------------------------


def _whose_words(add, core: list[Item]) -> None:
    for item in core:
        example = _short(item.text)
        if item.data.get("differs"):
            add(Difference(item.kind, "has MC's words, and the agent heard others", None, example))
        if item.data.get("question_unproven"):
            add(Difference(item.kind, "was answered before MC had its text", None, example))
        if item.data.get("question_unchecked"):
            add(Difference(item.kind, "was answered in a view that does not say which question it showed", UNCHECKED, example))
        if item.data.get("undelivered"):
            add(Difference(item.kind, "was answered, and the answer did not arrive", NOT_ARRIVED, example))
        if item.data.get("withdrawn"):
            add(Difference(item.kind, "was taken back, and the agent ran it", None, example))
        if item.data.get("record") == words.NONE:
            add(Difference(item.kind, "has no record in MC, and came after MC kept them", None, example))
        elif item.data.get("record") == words.BEFORE:
            add(Difference(item.kind, "has no record in MC", BEFORE, example))


_FILE_LINE = re.compile(r"^\[(?:Attachment|Anhang): .+\]$", re.MULTILINE)


def _same_message(mine: Item, other: Item) -> bool:
    """MC keeps files beside the words; the agent got one line for each."""
    if same_text(mine, other) or mine.kind == "operator" and other.words == _words(neutralise(mine.text)):
        return True  # a sealed place's side is defused
    files = mine.data.get("attachments") if mine.kind == "operator" else None
    if not files or len(_FILE_LINE.findall(other.text)) != len(files):
        return False
    rest = _words(_FILE_LINE.sub("", other.text))
    return rest.endswith(mine.words) or rest.endswith(_words(neutralise(mine.text)))


# -- 1. nothing the harness knows is missing ------------------------------


#: Lines of the harness's file that are looked for in another way.
_OTHERWISE = ("failed", "left out", "other", "report", "step")


def _against_own(out: Result, core: list[Item], own: list[Item], turns: dict, silences: Sequence) -> dict[int, Item]:
    """Fills the losses; core item -> its counterpart in the harness's file."""
    add, pairs, found = out.differences.append, _Pairs(core), {}
    causes = {(t.data.get("cause") or {}).get("native_ref") for t in turns.values()}
    refs = {i.ref for i in core if i.ref}

    def loss(item: Item, what: str) -> None:
        add(Difference(item.kind, what, AFTER_DEATH if _deaf(item.at, silences) else None,
                       _short(item.text or item.data.get("what") or item.data.get("name") or "")))

    order: list[Item] = []
    alone = _unasked(own)

    def says_it(item: Item, i: Item) -> bool:
        if item.kind == "compaction":
            return i.ref == item.ref
        # MC puts context in front of the operator's words; the chat shows the words.
        return _same_message(i, item) or (
            item.kind == "operator" and bool(i.words) and item.words.endswith(i.words))

    pairs_of = _match(pairs, [i for i in own if i.kind not in _OTHERWISE and (i.text.strip() or i.kind == "compaction")], says_it)
    for at, item in enumerate(own):
        if item.kind == "failed":
            add(Difference("agent", "a try without a word", FAILED_TRY, item.data["what"]))
        elif item.kind == "left out":
            add(Difference("left out", "is only in the agent's file", FOR_THE_MODEL, item.data["what"]))
        elif item.kind == "other":
            loss(item, "a sort of line in the agent's file that this comparison does not know")
        elif item.kind == "report":
            mine = next((i for i in core if i.kind == "card" and i.ref is not None and i.ref == item.ref), None)
            if mine is not None:
                found[id(mine)] = item
                if item.data["what"] == "fileMention" and not _same_files(mine.text, item.text):
                    add(Difference("report", "names other files than the agent's file", None, _short(mine.text)))
            elif item.ref not in causes and item.ref not in refs:
                loss(item, "is in the agent's file, not in the new record")
        elif item.kind == "step":
            mine = _nearest(pairs, item, pairs.named("step", "call", item.data["call"]))
            if mine is None:
                loss(item, "is in the agent's file, not in the new record")
                continue
            found[id(mine)] = item
            order.append(mine)
            _step_against_own(add, mine, item, turns, silences)
        elif item.text.strip() or item.kind == "compaction":
            mine = pairs_of.get(id(item))
            if mine is None:
                wrong = _nearest(pairs, item, pairs.named(item.kind, "ref", item.ref))
                if wrong is None:
                    loss(item, "is in the agent's file, not in the new record")
                    continue
                found[id(wrong)] = item
                add(Difference(item.kind, "has other words than in the agent's file", None,
                               f"{_short(wrong.text, 60)} / {_short(item.text, 60)}"))
                continue
            found[id(mine)] = item
            if mine.data.get("elsewhere"):
                add(Difference(item.kind, "stands in an earlier conversation", SENT_AGAIN, _short(item.text)))
                continue
            order.append(mine)
            late = item.kind == "operator" and _was_at_work(own, at, mine.at, alone)
            _time(add, mine, item, "the agent's file", WRITTEN_LATER if late else None)
    for n, (a, b) in enumerate(zip(order, order[1:])):
        if a.at and b.at and a.at > b.at:
            before = [i for i in order[:n + 1] if i.at and i.at > b.at]
            reason = WRITTEN_LATER if b.kind == "operator" and all(id(found[id(i)]) in alone for i in before) else None
            add(Difference(b.kind, "stands at another place than in the agent's file", reason, _short(b.text or b.data.get("title"))))
    commands = {i.turn for i in core if i.kind == "operator" and i.turn and i.text.lstrip().startswith("/")}
    for item in core:
        if item.kind not in ("operator", "agent", "thought", "step") or id(item) in found or item.data.get("elsewhere"):
            continue
        reason = None
        if item.turn in commands and item.kind in ("operator", "agent"):
            reason = COMMAND
        elif item.kind == "operator" and _broke_off(item, turns):
            reason = NOT_REACHED
        elif item.data.get("incomplete") is True:
            reason = HALF
        add(Difference(item.kind, "is in the new record, not in the agent's file", reason,
                       _short(item.text or item.data.get("title"))))
    return found


def _unasked(own: list[Item]) -> set[int]:
    """What the agent did without being asked, by its own file alone: behind
    the report of a helper or a note of the program, when the operator's last
    message has its answer. What stands between a message and its answer
    begins nothing. The new record's word for it is what is tested here."""
    works = {i.ref for i in own if i.kind == "step"}
    out, answered, alone = set(), True, False
    for item in own:
        what = item.data.get("what")
        if item.kind == "operator" or item.data.get("by_operator"):
            answered = alone = False
        elif item.kind == "report" and what != "fileMention" or what == "hidden message":
            alone = alone or answered
        elif alone:
            out.add(id(item))
        elif item.kind == "agent" and item.ref not in works or item.kind == "failed" and what == "aborted":
            answered = True  # its last word, not one before a step
    return out


def _was_at_work(own: list[Item], n: int, sent: datetime | None, alone: set[int]) -> bool:
    """Did only such work go on between the sending of the message ``own[n]``
    and its writing down? With a real model that can take minutes."""
    since = 0
    while n > 0 and sent is not None:
        n -= 1
        if own[n].at is not None and own[n].at <= sent:
            break
        if own[n].kind in ("agent", "thought", "step", "operator"):
            if id(own[n]) not in alone:
                return False
            since += 1
    return since > 0


def _same_files(mine: str, own: str) -> bool:
    """The core has the path inside the chat's folder, the reader the name."""
    here, there = mine.splitlines(), own.splitlines()
    return len(here) == len(there) and all(
        a == values.shown(b) or a.endswith("/" + values.shown(b)) for a, b in zip(here, there))


def _step_against_own(add, mine: Item, own: Item, turns: dict, silences: Sequence) -> None:
    example = _short(mine.data.get("title") or own.data.get("name"))
    if mine.data.get("name") != values.name(own.data.get("name")):
        add(Difference("step", "has another name than in the agent's file", None, example))
    _time(add, mine, own, "the agent's file")
    if own.data["result"] is None:
        return  # it never ended
    status = mine.data.get("status")
    heard = not _deaf(own.until, silences)
    if (status == "failed") != own.data["failed"] and status in ("done", "failed"):
        add(Difference("step", "ended otherwise than in the agent's file", None, example))
    if _result(mine) != _result(own) and not _is_cut_of(mine, own):
        reason = AFTER_DEATH if not heard else LAST_WORD if mine.data.get("helpers") and _result(mine) else (
            CUT_OFF if status in ("stopped", "unfinished") and _broke_off(mine, turns) else None)
        add(Difference("step", "has another result than in the agent's file", reason,
                       f"{_short(mine.data.get('result'), 60)} / {_short(own.data['result'], 60)}"))
    elif status in ("running", "stopped", "unfinished") and not mine.data.get("helpers") and heard:
        add(Difference("step", "ended in the agent's file, not in the new record", None, example))
    pictures = len(mine.data.get("images") or [])
    if pictures != own.data["images"] and heard:
        add(Difference("picture", "is in one of the two only", None, example))
    if any(i.get("missing") for i in mine.data.get("images") or []):
        add(Difference("picture", "could not be kept", None, example))


def _result(item: Item) -> str:
    return item.result


def _is_cut_of(a: Item, b: Item) -> bool:
    x, y = _result(a), _result(b)
    cut = a.data.get("result_chars") or a.data.get("resultTruncated") or b.data.get("resultTruncated")
    return bool(cut) and x[:_HEAD] == y[:_HEAD]


def _time(add, mine: Item, other: Item, whose: str, reason: str | None = None) -> None:
    """The core says when a thing began, the others when it was written down:
    that lies between its beginning and the journal's last word about it."""
    span = _span(mine)
    if other.at is None or span is None:
        add(Difference(mine.kind, f"has no time, or {whose} has none", None, _short(mine.text)))
    elif not (began := span[0]) - SLACK <= other.at <= span[1] + SLACK:
        add(Difference(mine.kind, f"has another time than in {whose}", reason,
                       f"{began.isoformat()} / {other.at.isoformat()} {_short(mine.text, 40)}"))


# -- 2. today's chat -------------------------------------------------------


def _against_today(out: Result, core: list[Item], today: list[Item], turns: dict, with_own: dict[int, Item]) -> None:
    add, pairs = out.differences.append, _Pairs(core)
    lonely: list[Item] = []
    helpers = {h.get("id"): h.get("status") for i in core for h in i.data.get("helpers") or [] if isinstance(h, dict)}
    pairs_of = _match(pairs, [i for i in today if i.kind != "step"], lambda item, i: _same_as_today(i, item))
    for item in today:
        if item.kind == "notification" and helpers.get(item.data.get("taskId")) not in (None, "running"):
            continue  # the end of a helper stands in the step that started it
        if item.kind == "mode":
            add(Difference("mode", "is a line today, not in the new record", MODE, _short(item.data.get("modeId"))))
            continue
        mine = _nearest(pairs, item, pairs.named("step", "call", item.data["call"])) if item.kind == "step" \
            else pairs_of.get(id(item))
        if mine is None:
            lonely.append(item)
        elif item.kind == "step":
            _step_against_today(add, mine, item, turns, with_own.get(id(mine)))
        elif item.kind in ("question", "permission"):
            _request_against_today(add, mine, item)
        elif item.kind in ("operator", "agent", "thought", "card", "plan") and not mine.data.get("elsewhere"):
            _time(add, mine, item, "today's chat")
    for item in lonely:
        parts = _parts_of(item, pairs.left(item.kind)) if item.kind in ("agent", "thought") else []
        for part in parts:
            pairs.take(part)
        confirmed = bool(parts) and all(id(p) in with_own for p in parts)
        add(Difference(item.kind, "is one bubble today, several messages in the new record" if parts
                       else ONLY_TODAY, GLUED if confirmed else None,
                       _short(item.text or item.data.get("title") or item.data.get("code") or item.data)))
    for item in core:
        if id(item) in pairs.taken or item.data.get("elsewhere"):
            continue
        add(Difference(item.kind, ONLY_NEW,
                       _only_in_core(item, core, turns, with_own),
                       _short(item.text or item.data.get("title") or item.data.get("reason") or item.data.get("code") or "")))


def _same_as_today(mine: Item, item: Item) -> bool:
    if item.kind == "step":
        return mine.data.get("call") == item.data["call"]
    if item.kind == "question":
        return mine.data.get("id") == item.data["id"]
    if item.kind == "permission" and item.data.get("id"):
        return mine.data.get("id") == item.data["id"]
    if item.kind == "permission":
        return bool(mine.text) and _words(mine.text) in _words(item.text)
    if item.kind == "card":
        return mine.data.get("code") == item.data["code"] and _words(mine.text)[:_HEAD] == _words(item.text)[:_HEAD]
    if item.kind == "reading":
        # Today's chat writes 0 where nothing was used, the core nothing.
        known = {k: v for k, v in item.data.items() if v}
        if "size" not in known:
            known.pop("used", None)  # the turn's own tokens, not the context
        return all(mine.data.get(k) == v for k, v in known.items())
    return _same_message(mine, item)


def _parts_of(item: Item, left: list[Item]) -> list[Item]:
    """The run of messages that together say what ``item`` says."""
    whole = item.letters
    for start in range(len(left)):
        at, parts = 0, []
        for part in itertools.islice(left, start, None):
            if not whole.startswith(part.letters, at):
                break
            at += len(part.letters)
            parts.append(part)
            if at == len(whole) and len(parts) > 1:
                return parts
    return []


def _only_in_core(item: Item, core: list[Item], turns: dict, with_own: dict[int, Item]) -> str | None:
    if item.kind == "gap":
        return None  # the journal itself says that something is missing
    if item.kind == "turn":
        return NEW_KIND
    if _by_itself(item, turns):
        return GONE_ON
    if item.kind == "reading":
        spoke = any(i.kind == "agent" and i.turn == item.turn for i in core)
        return None if spoke else NO_TEXT
    if id(item) in with_own:
        return OWN_CONFIRMS
    return HALF if item.data.get("incomplete") is True else None


_ENDS = {"done": "done", "error": "failed", "failed": "failed"}


def _step_against_today(add, mine: Item, item: Item, turns: dict, own: Item | None) -> None:
    title = _short(mine.data.get("title") or mine.data.get("name"))
    if mine.data.get("name") != item.data.get("name"):
        agreed = own is not None and values.name(own.data.get("name")) == mine.data.get("name")
        add(Difference("step", "has another name than today", OWN_NAME if agreed else None,
                       f"{mine.data.get('name')} / {item.data.get('name')}"))
    status = mine.data.get("status")
    if _ENDS.get(item.data.get("status")) != status:
        reason = LAST_WORD if mine.data.get("helpers") else CUT_OFF if status in ("stopped", "unfinished") else None
        add(Difference("step", "has another state than today", reason, f"{title}: {status} / {item.data.get('status')}"))
    elif _result(mine) != _result(item) and not _is_cut_of(mine, item):
        reason = LAST_WORD if mine.data.get("helpers") and _result(mine) else None
        if reason is None and _result(item) and _result(mine).startswith(_result(item)):
            reason = SHORTENED
        elif reason is None and own is not None and _result(own) == _result(mine):
            reason = OWN_FILE_ONLY
        add(Difference("step", "has another result than today", reason,
                       f"{_short(mine.data.get('result'), 60)} / {_short(item.data.get('result'), 60)}"))
    _time(add, mine, item, "today's chat")
    here, there = _paths(mine.data.get("diffs")), _paths(item.data.get("diffs"))
    if not there <= here:
        given = mine.data.get("input") if isinstance(mine.data.get("input"), dict) else {}
        drawn = {str(given.get("path"))} if isinstance(given.get("content"), str) else set()
        add(Difference("file change", "is in today's chat, not in the new record",
                       DRAWN if there - here <= drawn else None, ", ".join(sorted(there - here))))
    if len(mine.data.get("images") or []) < len(item.data.get("images") or []):
        add(Difference("picture", "is in today's chat, not in the new record", None, title))


def _paths(diffs: Any) -> set[str]:
    return {values.shown(str(d.get("path"))) for d in diffs if isinstance(d, dict)} if isinstance(diffs, list) else set()


def _request_against_today(add, mine: Item, item: Item) -> None:
    here, there = mine.data.get("status"), item.data.get("status") or "open"
    if here != there:
        late = here == "expired" or (here == "cancelled" and there == "open")
        add(Difference(mine.kind, "has another outcome than today", EXPIRED if late else None,
                       f"{_short(mine.text, 60)}: {here} / {there}"))
    elif mine.kind == "question" and here == "answered" and mine.data.get("answer") != item.data.get("answer"):
        add(Difference(mine.kind, "has another answer than today", None, _short(mine.text)))


# ── What the journal's lines say about time ──────────────────────────────

#: Lines a new process writes for the one before it, just before ``opened``.
_CLOSING = ("turn_ended", "helper", "request_closed", "entry", "gap", "message")


def last_words(lines: Iterable[dict[str, Any]]) -> tuple[dict[str, datetime], dict[str, datetime]]:
    """When the journal first and last said something, per entry key."""
    first: dict[str, datetime] = {}
    last: dict[str, datetime] = {}
    for line in lines:
        at = parse_ts(line.get("at"))
        if at is None:
            continue
        keys = [line.get("key"), line.get("step"), *(line.get("keys") or [])]
        if line.get("type") in ("turn_started", "turn_ended"):
            keys.append(f"turn:{line.get('turn')}")
        for key in keys:
            if isinstance(key, str):
                first.setdefault(key, at)
                last[key] = max(at, last.get(key, at))
    return first, last


def silences_of(lines: Sequence[dict[str, Any]]) -> list[tuple[datetime, datetime]]:
    """From the last line of a chat service that broke off to the next one's
    start. A service that said goodbye left no silence."""
    out = []
    for n, line in enumerate(lines):
        if line.get("type") != "opened" or n == 0:
            continue
        before = n - 1
        # What the new one closed for the old one is no word of the old one.
        if any(x.get("by") == "next_start" for x in lines[max(0, n - 200):n]):
            start = next(i for i in range(max(0, n - 200), n) if lines[i].get("by") == "next_start")
            before = start - 1
            while before > 0 and lines[before]["type"] in _CLOSING and lines[before]["at"] >= lines[start]["at"]:
                before -= 1
        if lines[before].get("type") == "closed":
            continue
        a, b = parse_ts(lines[before].get("at")), parse_ts(line.get("at"))
        if a and b:
            out.append((a, b))
    return out


# ── The state ────────────────────────────────────────────────────────────


def compare_state(doc: dict[str, Any], today: dict[str, Any], listed: str | None) -> list[Difference]:
    """The state document against what today's chat (``today``) and the chat
    list (``listed``) say at the same moment."""
    out: list[Difference] = []

    def differs(what: str, mine: Any, theirs: Any, reason: str | None = None) -> None:
        out.append(Difference("state", what, reason, f"{mine} / {theirs}"))

    turn = doc["turn"]["status"] in ("running", "waiting", "stale")
    if turn != today["busy"]:
        differs("says something else about a running turn", doc["turn"]["status"], "busy" if today["busy"] else "idle")
    elif doc["working"] == "yes" and not turn:
        differs("says that something works", "yes", "idle", HELPER if doc["background"]["running"] else None)
    if listed is not None and (listed != "idle") != turn:
        differs("says something else than the chat list", doc["turn"]["status"], listed,
                LIST_GUESSES if turn == today["busy"] else None)
    waiting = len([m for m in doc["queue"] if m["state"] == "queued"])
    if waiting != today["queue"]:
        differs("has another number of waiting messages", waiting, today["queue"])
    asked = len([r for r in doc["requests"] if r["type"] == "question"])
    if asked != today["questions"]:
        differs("has another number of open questions", asked, today["questions"])
    for name in ("model", "effort"):
        if today[name] is not None and doc[name]["confirmed"] != today[name]:
            differs(f"has another {name}", doc[name]["confirmed"], today[name])
    if today["mode"] is not None and (doc["mode"] or {}).get("value") != today["mode"]:
        differs("has another mode", (doc["mode"] or {}).get("value"), today["mode"])
    context = doc["context"] or {}
    if today["used"] is not None and (context.get("used"), context.get("size")) != (today["used"], today["size"]):
        differs("has another context fill", context.get("used"), today["used"])
    return out
