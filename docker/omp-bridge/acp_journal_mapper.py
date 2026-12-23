#!/usr/bin/env python3
"""
acp_journal_mapper.py — the ACP wire (and the message reports of the chat
extension) as neutral journal events (ADR-117 §6.1).

The other mapper, ``acp_chat_events.ACPEventMapper``, writes lines in omp's
own file format for today's chat view. This one writes facts for the chat
core; it replaces the other one when the old sink goes (ADR-117 §10). The
helpers that clean what a tool sends are shared, so both sides cut and drop
the same things.

Rules that are easy to get wrong, each measured on omp 18.14.2:

* The LAST state of a tool counts. A sub-agent's step says "completed" right
  after its start and "in progress" for seconds after that. Final is its last
  end, at the latest the end of its turn.
* The message id on the wire is new after every load and is never written.
  The harness's own entry id comes from the chat extension (``report``).
* omp can start the model again by itself, when a helper finishes after the
  reply has ended. NOTHING of that travels on the wire. The extension's
  reports are the only sign of it: they carry the number of the agent run,
  and a run that began while no prompt of ours was open is a turn of its own,
  written from the reports.

Not thread-safe by itself: ``acp_chat_journal`` calls it under one lock.
"""
from __future__ import annotations

import difflib
import json
import logging
import re
import uuid
from collections import OrderedDict, deque
from typing import Any, Callable, Optional

import acp_chat_events as wire
import chat_journal
import model_errors

logger = logging.getLogger(__name__)

#: Texts longer than this are cut in the middle; ``chars`` then says how long
#: the whole one was.
MAX_TEXT_CHARS = 128 * 1024
MAX_RESULT_CHARS = 64 * 1024
#: The text of a cause, a background result, a summary.
MAX_CAUSE_CHARS = 8000
#: What a tool says about itself (``details``), as JSON.
MAX_DETAILS_CHARS = 16 * 1024
#: The extension cuts a text here (mc-chat-ext.mjs, LIMIT).
REPORT_CHARS = 128 * 1024
#: No model writes a step with more characters; every frame carries the number.
MAX_WRITTEN = 10 ** 9
#: So much of the end of a message is kept to know it again.
ASKED_CHARS = 500
#: How often the growing part is written to the open-state file.
OPEN_STATE_INTERVAL_MS = 250
#: omp tries again by itself when the model does not answer (measured: 10
#: times, up to 40 s apart), each time as a new run that begins with the next
#: failure. A turn it began itself is over when no try came for this long.
OWN_RETRY_MS = 90_000
#: Agent runs whose turn is remembered, for a report that comes late.
_MAX_RUNS = 64

COMPLETED, CANCELLED, ERROR, INTERRUPTED = "completed", "cancelled", "error", "interrupted"
#: A step without an end of its own when its turn ended.
UNFINISHED, RUNNING, STOPPED = "unfinished", "running", "stopped"
_TOOL_ENDS = {"completed": "done", "failed": "failed", "error": "failed", "cancelled": "stopped"}
_HELPER_ENDS = {**_TOOL_ENDS, "aborted": "stopped"}


def _short_id() -> str:
    return uuid.uuid4().hex[:12]


def _middle_cut(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    tail = limit // 4
    return text[: limit - tail] + "\n…\n" + text[-tail:]


def _squeeze(text: Any) -> str:
    """For comparing the wire's text with the stored one: they may differ in
    blanks at the seams, never in words."""
    return "".join(str(text or "").split())


def _unfinished(turn: Optional[dict]) -> Optional[dict]:
    """An open turn without its finished steps: those are in the journal,
    and with them every write of the open state would grow with the turn."""
    if turn is None:
        return None
    if turn["text"] and "raw-http-request" in turn["text"]["text"]:
        # omp's error line, on its way to be cut off: nobody reads along.
        turn = {**turn, "text": {**turn["text"], "text": model_errors.for_people(turn["text"]["text"])}}
    return {**turn, "tools": {c: s for c, s in turn["tools"].items() if s["data"]["status"] == "running"}}


def _has_content(report: dict) -> bool:
    return bool(_squeeze(report.get("text")) or _squeeze(report.get("thought")) or report.get("calls"))


def _limited(value: Any, chars: int, items: int) -> Any:
    if isinstance(value, str):
        return value if len(value) <= chars else value[:chars] + "…"
    if isinstance(value, list):
        return [_limited(v, chars, items) for v in value[:items]]
    if isinstance(value, dict):
        return {k: _limited(v, chars, items) for k, v in list(value.items())[:items]}
    return value


def _small(details: dict) -> tuple:
    """``details`` within MAX_DETAILS_CHARS, and whether something is gone."""
    small = details
    for chars, items in ((2000, 200), (500, 50), (100, 20), (40, 5)):
        if len(json.dumps(small, ensure_ascii=False)) <= MAX_DETAILS_CHARS:
            return small, small is not details
        small = _limited(details, chars, items)
    return (small, True) if len(json.dumps(small, ensure_ascii=False)) <= MAX_DETAILS_CHARS else ({}, True)


def _helpers(update: dict) -> Optional[list]:
    """What a sub-agent step says about its helpers, without their output."""
    raw = update.get("rawOutput")
    details = raw.get("details") if isinstance(raw, dict) else None
    progress = details.get("progress") if isinstance(details, dict) else None
    if not isinstance(progress, list) or not progress:
        return None
    fields = (("id", "id"), ("agent", "agent"), ("status", "status"), ("task", "assignment"),
              ("model", "resolvedModelIdentity"), ("effort", "resolvedThinkingLevel"),
              ("tools", "toolCount"), ("tokens", "tokens"), ("duration_ms", "durationMs"),
              ("doing", "currentToolIntent"))
    out = []
    for row in progress[:20]:
        if isinstance(row, dict) and isinstance(row.get("id"), str) and row["id"]:
            out.append({name: (row[key][:500] if isinstance(row[key], str) else row[key])
                        for name, key in fields
                        if isinstance(row.get(key), (str, int, float)) and row[key] != ""})
            # One set of words for the end, here and in the `helper` line.
            out[-1]["status"] = _HELPER_ENDS.get(str(row.get("status") or "").lower(), RUNNING)
    return out or None


class _Turn(dict):
    """An open turn. A dict, so the open-state file is just its dump:
    ``id``, ``k`` (entries begun), ``text`` / ``thought`` (the open segments),
    ``tools`` (call id -> step), ``said`` (assistant messages of the wire
    waiting for their entry id), ``reports`` (reports waiting for the wire),
    ``answered`` (the prompt has its result, the turn is being finished),
    ``user_seen`` (the harness has our message), ``replied`` (a reply of a
    turn of its own has ended), ``last`` (the last place given in it),
    ``writing`` (the step whose input the model is still writing)."""

    @classmethod
    def new(cls, turn_id: str, message: Optional[str] = None) -> "_Turn":
        return cls(id=turn_id, message=message, k=0, text=None, thought=None, tools={},
                   said=[], reports=[], reported=False, answered=False,
                   user_seen=False, replied=False, last=0, usage={}, writing=None)


# ── A question and the call that asks it ─────────────────────────────────

_ASK_FIELD = re.compile(r"q\d+(__other)?")
_OTHER = "__other"
_LABEL_CHARS, _MESSAGE_CHARS, _FIELDS, _CHOICES = 500, 4000, 24, 50  # acp_chat.clean_schema


def _is_ask_form(schema: dict) -> bool:
    return all(_ASK_FIELD.fullmatch(key) for key in schema.get("properties") or {"": None})


#: Why a turn broke off, where that is also why its requests end.
_GONE = ("restarted", "process_exit", "session_replaced")


def only_counts(message: str, schema: dict) -> bool:
    """omp heads a form with several questions with nothing but their number
    ("Answer 2 questions", 18.14.2). A page can say that in the language of
    the person who reads it."""
    asked = {key.split("__")[0] for key in schema.get("properties") or {}}
    return len(asked) > 1 and _is_ask_form(schema) and message == f"Answer {len(asked)} questions"


def _said(value: Any) -> str:
    return value.strip()[:_LABEL_CHARS] if isinstance(value, str) else ""


def asks_this(given: Any, message: str, schema: dict) -> bool:
    """Is this form the one omp makes of this call's questions? Everything has
    to fit: the number, each question's words, each choice. The free-text
    field of a question without choices says nothing of its question, and is
    the one thing that is not compared."""
    questions = given.get("questions") if isinstance(given, dict) else None
    if not isinstance(questions, list) or not questions or not all(isinstance(q, dict) for q in questions):
        return False
    title = questions[0].get("question") if len(questions) == 1 else f"Answer {len(questions)} questions"
    if not isinstance(title, str) or title.strip()[:_MESSAGE_CHARS] != message:
        return False
    fields: dict[str, Any] = {}
    for i, q in enumerate(questions):
        options = q.get("options") if isinstance(q.get("options"), list) else []
        if options:
            fields[f"q{i}"] = (_said(q.get("question")),
                               [str(o.get("label"))[:_LABEL_CHARS] if isinstance(o, dict) else None for o in options][:_CHOICES])
        fields[f"q{i}{_OTHER}"] = None

    def shape(key: str, field: dict) -> Any:
        if key.endswith(_OTHER):
            return None
        choices = field.get("oneOf") or (field.get("items") or {}).get("anyOf") or []
        return _said(field.get("title")), [c.get("const") for c in choices]

    return dict(list(fields.items())[:_FIELDS]) == {k: shape(k, v) for k, v in schema["properties"].items()}


def _with_call(data: dict, call: str, given: dict) -> dict:
    """The question with the call that asks it, and with the words omp leaves
    out of its form: those of a question that has no choices."""
    fields = {k: dict(v) for k, v in data["schema"]["properties"].items()}
    for i, q in enumerate(given["questions"]):
        field = fields.get(f"q{i}{_OTHER}")
        if f"q{i}" not in fields and field is not None and _said(q.get("question")):
            field["title"] = _said(q["question"])
            if _said(q.get("header")):
                field["description"] = _said(q["header"])
    return {**data, "schema": {**data["schema"], "properties": fields}, "call": call}


class JournalMapper:
    def __init__(self, journal: chat_journal.ChatJournal, *,
                 media: Optional[Callable[[str, bytes], bool]] = None,
                 chat: Optional[str] = None, new_id: Callable[[], str] = _short_id,
                 open_interval_ms: int = OPEN_STATE_INTERVAL_MS):
        self.journal = journal
        self._media = media
        self.chat = chat  # MC's chat id; None: the agent's own chat
        #: Messages taken but not begun: id -> what was accepted.
        self.accepted: dict[str, dict] = {}
        self._new_id = new_id
        self._interval = open_interval_ms
        self._written_open_at = 0
        self._open_dirty = False
        self.prompt: Optional[_Turn] = None  # the turn of a prompt of ours
        self.own: Optional[_Turn] = None     # one the harness began by itself
        self._ended: Optional[_Turn] = None  # the last of a prompt, for a late report
        self._stored: "deque[str]" = deque(maxlen=300)  # native ids already told
        #: helper -> {"step": key of the step that started it, "status", "told":
        #: a ``helper`` line said it}. The journal alone has all of it.
        self._helpers: dict[str, dict] = {}
        self._stopped_turn: Optional[str] = None  # the one the Stop at hand ended
        self._own_end: Optional[tuple] = None
        self._own_failed: Optional[tuple] = None  # (error text, when it is final)
        self._holding_own_end = False
        self._runs: "OrderedDict[str, str]" = OrderedDict()
        self._notes: list[dict] = []  # what a run began with that says nothing yet about whose it is
        self._loose: Optional[dict] = None  # what the harness says outside every turn
        self._requests: dict[str, dict] = {}
        self._early: dict[str, dict] = {}  # questions that wait for their call
        self._nameless: dict[str, dict] = {}  # those that went without one
        self._asked: dict[str, tuple[str, dict]] = {}  # the last permission asked for a call: its id, and what
        self._given: set[str] = set()  # ids of permissions, never given twice
        self._named: set[str] = set()  # calls that have their question
        self._state: dict[str, Any] = {}
        self._usage_window: Optional[dict] = None
        self._cost: Optional[dict] = None

    # -- the session -------------------------------------------------------

    def opened(self, **facts: Any) -> None:
        self.journal.write({"type": "opened", "format": chat_journal.FORMAT,
                            "session": self.journal.session_id, **facts}, sync=True)

    def closed(self, reason: str, **facts: Any) -> None:
        self.flush_loose()
        self.journal.write({"type": "closed", "reason": reason, **facts}, sync=True)

    def state(self, **fields: Any) -> None:
        """Settings and readings of the session: only what changed is
        written, and a field that is not there is unchanged."""
        changed = {k: v for k, v in fields.items()
                   if k not in self._state or self._state[k] != v}
        if changed:
            # A copy: the daemon changes its option list in place.
            self._state.update(json.loads(json.dumps(changed)))
            self.journal.write({"type": "state", **changed})

    def forget_state(self) -> None:
        """The next readings are written in full."""
        self._state = {}

    def known_state(self, name: str) -> Any:
        return self._state.get(name)

    def open_turns(self) -> dict[str, str]:
        """The open turns: ``prompt`` or ``own``, which the agent began by itself."""
        return {t["id"]: "own" if t is self.own else "prompt" for t in self._turns()}

    def busy(self) -> bool:
        return bool(self._turns() or self.accepted)

    def gap(self, reason: str) -> None:
        self.journal.write({"type": "gap", "reason": reason}, sync=True)

    def alive(self) -> None:
        for turn in self._turns():
            self.journal.write({"type": "alive", "turn": turn["id"]})
        # Without the extension nobody would hear of their end: then nothing is
        # said, and a reader does not know after a while. That is the truth.
        if not self._turns() and self.open_helpers() and self._state.get("native_ids") != "missing":
            self.journal.write({"type": "alive", "turn": None, "helpers": self.open_helpers()})

    # -- messages of the operator (or of MC) -------------------------------

    def message_accepted(self, message_id: str, text: str, *, attempt: int = 1,
                         origin: Optional[str] = None, queued: bool = False) -> None:
        facts = {"attempt": attempt, "origin": origin, "queued": queued, "text": text}
        self.accepted[message_id] = facts
        self.journal.write({"type": "message", "id": message_id, "status": "accepted", **facts},
                           sync=True)
        self._touch(True)

    def message_withdrawn(self, message_id: str) -> None:
        """Taken back, also after it was lost."""
        self.accepted.setdefault(message_id, {})
        self.message_dropped(message_id, "withdrawn")

    def own_ends(self) -> bool:
        """False while a turn the harness began itself is open and its last
        message is not known yet."""
        return self.own is None or self._own_end is not None

    def message_dropped(self, message_id: str, status: str, reason: Optional[str] = None) -> None:
        """``withdrawn`` · ``lost`` · ``moved`` (goes on in the next session)."""
        if self.accepted.pop(message_id, None) is not None:
            self.journal.write({"type": "message", "id": message_id, "status": status,
                                **({"reason": reason} if reason else {})}, sync=True)
            self._touch(True)

    # -- turns ---------------------------------------------------------------

    def turn_started(self, text: Optional[str], *, message_id: Optional[str] = None,
                     attempt: int = 1, origin: Optional[str] = None,
                     model: Optional[str] = None, effort: Optional[str] = None) -> str:
        if self.prompt is not None:
            # The daemon runs one prompt at a time; a turn that was never
            # ended must not swallow the next one's steps.
            self.turn_ended(INTERRUPTED, code="not_ended")
        self.flush_loose()
        message_id = message_id or f"local-{self._new_id()}"
        turn = self.prompt = _Turn.new(f"t-{self._new_id()}", message_id)
        self.accepted.pop(message_id, None)
        turn["last"], turn["asked"] = self.journal.tick(), (text or "").strip()[-ASKED_CHARS:]
        self.journal.write({"type": "turn_started", "turn": turn["id"], "trigger": "message",
                            "message": message_id, "attempt": attempt,
                            "model": model, "effort": effort,
                            "ts": chat_journal.iso(turn["last"])}, sync=True)
        if text is not None and text.strip():
            self._entry(turn, f"msg:{message_id}", "message", {
                "role": "user", "origin": origin, "message": message_id,
                **self._text(text.strip())})
        self._touch(True)
        return turn["id"]

    def prompt_answered(self) -> None:
        """The harness answered the prompt: a run that begins from here on is
        not ours any more, although the turn is still being finished."""
        if self.prompt is not None:
            wrote, self.prompt["answered"], self.prompt["writing"] = self.prompt["writing"], True, None
            if wrote:
                self._touch(True)

    def reply_done(self, cut_forms: Optional[tuple] = None) -> None:
        """The harness said the last word of the turn: what is still open is
        written. ``cut_forms``: the chat's verdict on the end of the text
        (``model_errors.ChatTurnVerdict``)."""
        turn = self.prompt
        if turn is None:
            return
        if cut_forms is not None and turn["text"]:
            turn["text"]["text"] = wire._cut_rest(turn["text"]["text"], cut_forms)
        self._end_segments(turn)
        self._settle_reports(turn, last=True)
        self._touch(True)

    def turn_ended(self, reason: str, *, stop_reason: Optional[str] = None,
                   code: Optional[str] = None, detail: Optional[str] = None,
                   usage: Optional[dict] = None, by: str = "harness",
                   background: Optional[str] = None, copy_bytes: Optional[int] = None) -> None:
        if self.prompt is None:
            return
        turn, self.prompt = self.prompt, None
        if self._holding_own_end:
            self._stopped_turn = turn["id"]
        self._end(turn, reason, stop_reason=stop_reason, code=code, detail=detail,
                  usage=usage, by=by, background=background, copy_bytes=copy_bytes)

    def _end(self, turn: _Turn, reason: str, *, usage: Optional[dict] = None,
             incomplete: bool = False, **facts: Any) -> None:
        if turn["message"] is not None:
            self._ended = turn
        self._end_segments(turn, incomplete=incomplete)
        for request_id in list(self._early):
            self.question_due(request_id)
        self._nameless.clear()
        self._settle_reports(turn, last=True)
        for step in turn["tools"].values():
            if step["data"]["status"] == "running":
                step["data"].update(status=UNFINISHED, ended_at=chat_journal.iso(self.journal._clock()))
                self._write_tool(turn, step)
        for request_id, request in list(self._requests.items()):
            if request.get("turn") == turn["id"]:
                self.request_closed(request_id, "expired", reason=facts.get("code") if reason == INTERRUPTED and facts.get("code") in _GONE else "turn_ended")
        self.journal.write({
            "type": "turn_ended", "turn": turn["id"], "reason": reason,
            "ts": chat_journal.iso(self.journal.tick()),
            "usage": self._usage(usage) if usage else (turn["usage"] or None),
            "context": self._usage_window, "cost": self._cost,
            **{k: v for k, v in facts.items() if v is not None}}, sync=True)
        self._touch(True)

    def interrupt(self, by: str, code: str = "restarted") -> bool:
        """Close whatever is open, because the process that worked on it is
        gone. True when a turn was open."""
        self.flush_loose()
        turns = self._turns()
        self.prompt = self.own = self._own_end = self._own_failed = None
        self._holding_own_end = False
        for turn in turns:
            self._end(turn, INTERRUPTED, by=by, code=code, incomplete=True)
        self.helpers_gone(INTERRUPTED)
        for request_id in list(self._early):
            self.question_due(request_id)
        for request_id in list(self._requests):
            self.request_closed(request_id, "expired", reason=code)
        for message_id in list(self.accepted):
            self.message_dropped(message_id, "lost")
        self._touch(True)
        return bool(turns)

    def interrupt_own(self, code: str, by: str = "adapter") -> None:
        """The turn the harness began itself has no end of its own."""
        turn, self.own, self._own_end, self._own_failed = self.own, None, None, None
        if turn is not None:
            self._end(turn, INTERRUPTED, by=by, code=code, incomplete=True)

    def _turns(self) -> list:
        return [t for t in (self.prompt, self.own) if t is not None]

    # -- the wire ------------------------------------------------------------

    def update(self, params: dict) -> None:
        """One ``session/update`` of a prompt of ours."""
        update = params.get("update") or {}
        kind = update.get("sessionUpdate")
        if kind == "usage_update":
            size, used = update.get("size"), update.get("used")
            if isinstance(size, int) and size > 0 and isinstance(used, int):
                self._usage_window = {"used": used, "size": size}
            self._cost = wire._clean_cost(update.get("cost")) or self._cost
            self._touch(True)
            return
        if kind == "current_mode_update":
            if isinstance(update.get("currentModeId"), str):
                self.state(mode=update["currentModeId"][:64])
            return
        turn = self.prompt
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            if wire._carries_text(update):
                text = update["content"]["text"]
                if turn is not None:
                    self._chunk(turn, kind == "agent_thought_chunk", update.get("messageId"), text)
                elif kind == "agent_message_chunk":
                    self._loose_chunk(update.get("messageId"), text)
        elif turn is None:
            return  # a step of a turn that has ended is final
        elif kind == "tool_call":
            self._end_segments(turn)
            self._tool_begins(turn, update)
        elif kind == "tool_call_update":
            self._tool_goes_on(turn, update)
        elif kind == "plan":
            self._end_segments(turn)
            self._plan(turn, update)
        if turn is not None:
            self._settle_reports(turn)

    def _chunk(self, turn: _Turn, thought: bool, wire_id: Any, text: str) -> None:
        turn["writing"] = None  # it says something else: that step has broken off
        mine, other = ("thought", "text") if thought else ("text", "thought")
        self._end_segment(turn, other)
        segment = turn[mine]
        if segment is not None and segment["wire"] != wire_id:
            self._end_segment(turn, mine)
            segment = None
        if segment is None:
            segment = turn[mine] = {"key": self._key(turn), "ts": self.journal.tick(),
                                    "wire": wire_id, "text": "", "native_ref": None}
        segment["text"] += text
        said = turn["said"]
        if not said or said[-1]["wire"] != wire_id:
            said.append({"wire": wire_id, "text": "", "thought": "", "keys": [], "text_key": None})
        said[-1][mine] += text
        if not thought:
            said[-1]["text_key"] = segment["key"]
        if segment["key"] not in said[-1]["keys"]:
            said[-1]["keys"].append(segment["key"])
        self._touch(False)

    def _loose_chunk(self, wire_id: Any, text: str) -> None:
        """The harness talks outside every turn (a tool server that failed to
        start, words after a time limit): nobody else would show it. One
        message is one notice, however many pieces it comes in."""
        if self._loose is not None and self._loose["wire"] != wire_id:
            self.flush_loose()
        if self._loose is None:
            self._loose = {"wire": wire_id, "text": "", "ts": self.journal.tick()}
        self._loose["text"] += text
        self._loose["at"] = self.journal._clock()

    def flush_loose(self, idle_ms: int = 0) -> None:
        loose = self._loose
        if loose is None or self.journal._clock() - loose["at"] < idle_ms:
            return
        self._loose = None
        if loose["text"].strip():
            self._entry(None, f"card:{self._new_id()}", "notice", {
                "code": "harness_message", **self._text(loose["text"]), "data": {}}, ts=loose["ts"])

    def _end_segments(self, turn: _Turn, incomplete: bool = False) -> None:
        # In the order they began: at most one of the two is ever growing.
        for name in sorted(("text", "thought"), key=lambda n: (turn[n] or {"ts": 0})["ts"]):
            self._end_segment(turn, name, incomplete)

    def _end_segment(self, turn: _Turn, name: str, incomplete: bool = False) -> None:
        segment, turn[name] = turn[name], None
        if segment is None:
            return
        if not segment["text"].strip():
            for said in turn["said"]:
                said["keys"] = [k for k in said["keys"] if k != segment["key"]]
            return
        data = self._text(segment["text"])
        if name == "text":
            data = {"role": "assistant", **data}
        else:
            data["duration_ms"] = max(0, self.journal._clock() - segment["ts"])
        if incomplete:
            data["incomplete"] = True
        self._entry(turn, segment["key"], "message" if name == "text" else "thinking", data,
                    ts=segment["ts"], native_ref=segment["native_ref"])
        self._touch(True)

    def step_being_written(self, report: dict) -> None:
        """The model writes the input of a step that has not begun. Only in the
        open state: the step takes its place, and it is stored nowhere. Never
        raises: it is a comfort, and the journal is none."""
        try:
            self._being_written(report)
        except Exception:  # noqa: BLE001
            logger.warning("a report about a step being written is left out", exc_info=True)

    def _being_written(self, report: dict) -> None:
        run, call, tool, chars = report.get("run"), report.get("call"), report.get("tool"), report.get("chars")
        if report.get("session") != self.journal.session_id or not isinstance(call, str) or not call \
                or not isinstance(tool, str) or not wire._TOOL_NAME_RE.match(tool) \
                or not isinstance(chars, int) or isinstance(chars, bool) or not 0 <= chars < MAX_WRITTEN:
            return
        # The message a run begins with is reported long before a step has been
        # written for a second. A run nobody knows is another turn's, or late.
        turn = next((t for t in self._turns() if t["id"] == self._runs.get(run)), None)
        if turn is None or turn["answered"] or turn["replied"] or call in turn["tools"]:
            return
        key, before = f"tool:{turn['id']}:{call}"[:200], turn["writing"]
        same = before is not None and before["key"] == key
        turn["writing"] = {
            "key": key, "ts": before["ts"] if same else self.journal.tick(), "tool": tool,
            "path": report["path"][:1000] if isinstance(report.get("path"), str) else before["path"] if same else None,
            "chars": max(chars, before["chars"]) if same else chars}
        self._touch(False)

    def nothing_is_written(self) -> None:
        """The model is asked again: what it was writing has broken off."""
        if any(turn["writing"] for turn in self._turns()):
            for turn in self._turns():
                turn["writing"] = None
            self._touch(True)  # it may be long until something else is written

    def _tool_begins(self, turn: _Turn, update: dict) -> None:
        call = update.get("toolCallId")
        if not isinstance(call, str) or not call:
            return
        kind = str(update.get("kind") or "tool")
        name = update.get("name")
        if not isinstance(name, str) or not wire._TOOL_NAME_RE.match(name):
            name = wire._KIND_TO_NAME.get(kind, kind)
        raw = update.get("rawInput")
        given = raw if isinstance(raw, dict) else {}
        self._begin_step(turn, call, name, given, kind=update.get("kind"),
                         title=wire.ACPEventMapper._tool_title_of(update),
                         locations=wire._clean_locations(update.get("locations")))
        self._call_has_come(call, given)

    def _begin_step(self, turn: _Turn, call: str, name: str, given: dict, *,
                    title: Optional[str] = None, locations: Optional[list] = None,
                    kind: Any = None, ts: Optional[int] = None,
                    native_ref: Optional[str] = None) -> dict:
        ts = self.journal.tick() if ts is None else ts
        if turn["writing"] is not None and turn["writing"]["key"] == f"tool:{turn['id']}:{call}"[:200]:
            turn["writing"] = None  # another one can still be written
        # The key names the turn too: some engines count their call ids from
        # zero in every request.
        step = turn["tools"][call] = {
            "key": f"tool:{turn['id']}:{call}"[:200], "ts": ts, "native_ref": native_ref,
            "data": {"status": "running", "kind": kind if isinstance(kind, str) else "other",
                     "name": name, "title": title, "call": call, "input": given, "result": None,
                     "locations": locations or []}}
        self._write_tool(turn, step)
        return step

    def _tool_goes_on(self, turn: _Turn, update: dict) -> None:
        step = turn["tools"].get(update.get("toolCallId"))
        if step is None:
            return  # no start seen: too little to show, as in the old mapper
        data, before = step["data"], step["data"]["status"]
        for path in wire._clean_locations(update.get("locations")):
            if path not in data["locations"] and len(data["locations"]) < wire._MAX_LOCATIONS:
                data["locations"].append(path)
        raw = update.get("rawOutput")
        text = wire._content_text(raw.get("content") if isinstance(raw, dict) else raw)
        text = wire.strip_ansi(text)
        if text.strip() or data["result"] is None:
            self._result(data, text)
        helpers = _helpers(update)
        if helpers is not None:
            data["helpers"] = helpers
            for helper in helpers:
                known = self._helpers.setdefault(helper["id"], {"step": step["key"], "told": False})
                if known["told"]:
                    helper["status"] = known["status"]  # a late word of the step
                known["status"] = helper["status"]
        end = _TOOL_ENDS.get(str(update.get("status") or "").lower())
        if end is None:
            data["status"] = "running"
            data.pop("ended_at", None)
            if before != "running":
                self._write_tool(turn, step)  # it said "done" too early
            else:
                self._touch(False)
            return
        data.update(status=end, ended_at=chat_journal.iso(self.journal._clock()))
        details = raw.get("details") if isinstance(raw, dict) else None
        self._facts(data, details)
        diffs = wire._clean_diffs(update.get("content"))
        if diffs:
            data["diffs"] = diffs
        images = [{"sha256": sha, "mime": mime, "bytes": len(raw),
                   "file": f"media/{sha}.{wire._IMAGE_EXT[mime]}"}
                  for sha, mime, raw in wire._extract_images(update)
                  if self._media and self._media(f"{sha}.{wire._IMAGE_EXT[mime]}", raw)]
        if images:
            data["images"] = images
        self._write_tool(turn, step)
        if isinstance(details, dict):
            self._helper_jobs(turn, details.get("jobs"), None)
        self._helpers_woken(turn, details)

    @staticmethod
    def _facts(data: dict, details: Any) -> None:
        """What the harness says about a step beside its text: as it gave it,
        within limits, and the few facts every harness has under one name."""
        if not isinstance(details, dict):
            return
        rest = {k: v for k, v in details.items() if k != "progress"}  # that is `helpers`
        if rest:
            data["details"], cut = _small(rest)
            if cut:
                data["details_cut"] = True
        code = details.get("exitCode")
        if isinstance(code, int) and not isinstance(code, bool):
            data["exit_code"] = code
        found = {name: details[key] for name, key in (("matches", "matchCount"), ("files", "fileCount"))
                 if isinstance(details.get(key), int) and not isinstance(details.get(key), bool)}
        if found:
            data["found"] = found

    @staticmethod
    def _result(data: dict, text: str) -> None:
        data["result"] = _middle_cut(text, MAX_RESULT_CHARS)
        data.pop("result_chars", None)
        if len(text) > MAX_RESULT_CHARS:
            data["result_chars"] = len(text)

    def _write_tool(self, turn: _Turn, step: dict) -> None:
        self._entry(turn, step["key"], "tool", step["data"], ts=step["ts"],
                    native_ref=step["native_ref"])
        self._touch(True)

    def _plan(self, turn: _Turn, update: dict) -> None:
        if not isinstance(update.get("entries"), list):
            return
        items = []
        for row in update["entries"]:
            if isinstance(row, dict) and isinstance(row.get("content"), str) and row["content"].strip():
                items.append({"content": row["content"].strip()[:2000],
                              **{k: row[k][:32] for k in ("status", "priority")
                                 if isinstance(row.get(k), str) and row[k]}})
        self._entry(turn, self._key(turn), "plan", {"items": items})

    # -- requests --------------------------------------------------------------

    def permission_opened(self, params: dict, *, auto: bool) -> Optional[str]:
        """``auto``: a rule answers and nobody is asked, so there is no
        request (the approvals stage writes what a rule decided)."""
        if auto:
            return None
        call = (params.get("toolCall") or {}).get("toolCallId")
        return self.permission_asked(wire.permission_asked(params, None), call)

    def asked_step(self, tool: str, message: str) -> tuple[Optional[str], Any]:
        """The call a question about ``tool`` is for, and its input; nothing
        when that is not certain. omp announces the step before it asks, so
        it is certain when exactly one step of this tool runs that has not
        asked. A helper's steps are not announced here, and it can ask too:
        while one works, or may have begun to, nothing is certain."""
        running = {call: step["data"] for turn in self._turns() for call, step in turn["tools"].items()
                   if step["data"]["status"] == "running"}
        asks = [call for call, data in running.items() if data["name"] == tool and call not in self._named]
        if len(asks) != 1 or self.open_helpers() \
                or any(data["name"] == wire.HELPERS_TOOL for call, data in running.items() if call != asks[0]) \
                or not wire.is_asked_about(tool, running[asks[0]]["input"], message):
            return None, None
        self._named.add(asks[0])  # a call asks once
        return asks[0], running[asks[0]]["input"]

    def permission_asked(self, asked: dict, call: Optional[str]) -> str:
        turn = self.prompt or self.own
        # The id goes into an address, so it has only signs that may stand there.
        request_id = f"perm:{turn['id']}:{re.sub(r'[^A-Za-z0-9_.:-]', '_', str(call))}"[:180] \
            if turn and call else f"perm-{self._new_id()}"
        # Asked again for the same call it is another request: an answer that
        # is still on its way was for the first one. Only the same line twice,
        # while the first is open, is one.
        last, before = self._asked.get(request_id, (None, None))
        if last in self._requests and before == asked:
            return last
        base, nth = request_id, 1
        while request_id in self._given:  # a call can be named like the second asking of another
            nth += 1
            request_id = f"{base}:{nth}"
        self._given.add(request_id)
        self._asked[base] = request_id, asked
        return self._request_opened(request_id, "permission", asked)

    def question_opened(self, request_id: str, message: str, schema: dict,
                        plan_approval: bool = False, plan_cut: bool = True,
                        plan_title: Optional[str] = None) -> str:
        """omp asks before it says which call asks (18.14.2, both at the same
        moment). The question waits for the call, so that there is only ever
        ONE version of it: what is added later would look like an exchange.
        :meth:`question_due` after a moment writes it as it is."""
        data = {"message": message, "schema": schema, "plan_approval": bool(plan_approval),
                **({"plan_cut" if plan_cut else "plan_whole": True} if plan_approval else {}),
                **({"plan_title": plan_title} if plan_title else {}),
                **({"counted": True} if only_counts(message, schema) else {})}
        if _is_ask_form(schema):
            calls = [(call, step["data"]["input"]) for turn in self._turns() for call, step in turn["tools"].items()
                     if step["data"]["status"] == "running" and call not in self._named
                     and asks_this(step["data"]["input"], message, schema)]
            if not calls:
                turn = self.prompt or self.own
                self._early[request_id] = {"turn": turn["id"] if turn else None, "data": data}
                self._touch(True)
                return request_id
            if len(calls) == 1 and not self._look_alike(calls[0][1]):
                data = self._named_by(data, *calls[0])
        return self._request_opened(request_id, "question", data)

    def _named_by(self, data: dict, call: str, given: dict) -> dict:
        self._named.add(call)  # a call asks once
        return _with_call(data, call, given)

    def _look_alike(self, given: dict) -> list[str]:
        """The questions this call could be asking that have no call: those
        that wait for one, and those that went without."""
        nameless = {k: e["data"] for k, e in self._early.items()} | self._nameless
        return [k for k, d in nameless.items() if asks_this(given, d["message"], d["schema"])]

    def question_due(self, request_id: str) -> None:
        """No call has come for it, or nobody can say which."""
        early = self._early.pop(request_id, None)
        if early is not None:
            if "call" not in early["data"]:
                self._nameless[request_id] = early["data"]
            self._request_opened(request_id, "question", early["data"], of=early["turn"])

    def _call_has_come(self, call: str, given: dict) -> None:
        """Two questions that differ only in words omp leaves out look alike:
        then none of them gets any, because they could be the other's."""
        fits = self._look_alike(given)
        if len(fits) == 1 and fits[0] in self._early:
            early = self._early[fits[0]]
            early["data"] = self._named_by(early["data"], call, given)
        for request_id in fits:
            self.question_due(request_id)

    def _request_opened(self, request_id: str, request: str, data: dict, of: Optional[str] = None) -> str:
        """``of``: the turn it was asked in, when that one is ending."""
        turn = self.prompt or self.own
        if turn is not None:
            self._end_segment(turn, "text")
            of = of or turn["id"]
        self._requests[request_id] = {"turn": of}
        self.journal.write({"type": "request_opened", "key": f"req:{request_id}",
                            "turn": of, "request": request,
                            "ts": chat_journal.iso(self.journal.tick()), "data": data}, sync=True)
        self._touch(True)
        return request_id

    def request_closed(self, request_id: str, status: str, *, answer: Any = None,
                       reason: Optional[str] = None) -> None:
        """``answered`` · ``declined`` · ``cancelled`` · ``expired``."""
        self.question_due(request_id)
        request = self._requests.pop(request_id, None)
        if request is None:
            return
        self.journal.write({"type": "request_closed", "key": f"req:{request_id}",
                            "turn": request["turn"], "status": status, "answer": answer,
                            "reason": reason,
                            "ts": chat_journal.iso(self.journal.tick())}, sync=True)
        self._touch(True)

    # -- cards ---------------------------------------------------------------

    def error(self, code: str, text: str, detail: str = "", data: Optional[dict] = None) -> None:
        self._card("error", code, text, {"detail": detail, **(data or {})})

    def notice(self, code: str, text: str, data: Optional[dict] = None) -> None:
        self._card("notice", code, text, data or {})

    def _card(self, kind: str, code: str, text: str, data: dict,
              turn: Optional[_Turn] = None) -> None:
        turn = turn or self.prompt or self.own
        if turn is not None:
            self._end_segments(turn)
        key = self._key(turn) if turn else f"card:{self._new_id()}"
        self._entry(turn, key, kind, {"code": code, **self._text(text),
                                      "data": {k: v for k, v in data.items() if v is not None}})

    # -- reports of the chat extension -----------------------------------------
    #
    # A report belongs to an agent run, and omp works on one run at a time. A
    # run of our prompt begins with the operator's message, and one that omp
    # begins by itself with what a person may read too (a helper is done). But
    # omp puts notes for the model BEFORE either of them, in the same run: plan
    # mode, a goal, a plan that was approved, tools that came or went, what an
    # image shows (18.14.2, `hidden`). Such a note says nothing about whose run
    # it is, nor that a turn begins: it waits for the next report of its run,
    # unless that turn is open and has had its message.

    def report(self, report: dict) -> None:
        """Something is in the harness's session under ``report["id"]``."""
        native = report.get("id")
        if report.get("session") != self.journal.session_id or not isinstance(native, str) \
                or native in self._stored:
            return  # a sub-agent's session, nothing we could name, or told twice
        self._stored.append(native)
        self.state(native_ids="ok")
        if report.get("type") == "compaction":
            self._compaction(report)
            return
        if report.get("role") == "custom" and report.get("by") == "user" and not report.get("hidden"):
            report = {**report, "role": "user"}  # `/skill:…`: omp stores the skill where the message would be
        run, began = report.get("run"), len(self._runs)
        self._notes = [n for n in self._notes if n.get("run") == run]
        if report.get("hidden") and not self._at_work_in(run):
            self._helpers_ended(None, report)
            self._notes.append(report)
            return
        turn = self._owner(run, report)
        notes, self._notes = self._notes, []
        for note in notes:
            self._ref(turn["id"] if turn else None, [], note)
        if turn is None:
            self._ref(None, self._unplaced(None, report), report)
            return
        if isinstance(run, str):
            self._runs[run] = turn["id"]
            while len(self._runs) > max(began, _MAX_RUNS):
                self._runs.popitem(last=False)
        turn["reported"] = True
        if report.get("role") == "assistant":
            turn["writing"] = None  # that message is complete
        if turn is self.own:
            self._own_message(turn, report)
        elif turn is self.prompt:
            turn["reports"].append(report)
            self._settle_reports(turn)
        else:  # its turn has ended; only the id is late
            keys = self._keys_of(turn, report)
            if keys is None:
                near = self._near(turn, report)
                more = near is None or len(_squeeze(near["text"])) < len(_squeeze(report.get("text")))
                keys = self._unplaced(None, report) if more else near["keys"]
            self._ref(turn["id"], keys, report)
        self._touch(True)

    def _at_work_in(self, run: Any) -> bool:
        """A turn is open, and it is this run's for sure."""
        known, own, prompt = self._runs.get(run), self.own, self.prompt
        if own is not None and own["id"] == known:
            return not own["replied"]
        return prompt is not None and prompt["user_seen"] and not prompt["answered"] and known in (None, prompt["id"])

    def _owner(self, run: Any, report: dict) -> Optional[_Turn]:
        """The turn a report belongs to; begins one where omp did."""
        role, prompt, own, ended = report.get("role"), self.prompt, self.own, self._ended
        asked = prompt is not None and not prompt["answered"]  # our prompt is out
        known = self._runs.get(run)
        if known is not None:
            if own is not None and own["id"] == known:
                if role != "custom" or not own["replied"]:
                    return own
            elif prompt is not None and prompt["id"] == known and (asked or role != "custom"):
                return prompt
            elif role != "custom" and ended is not None and ended["id"] == known \
                    and (self._fits(ended, report) or self._near(ended, report)
                         or not _has_content(report)):
                return ended
            # The run went on after its reply had ended: the next cause, or
            # words nobody asked for.
            return self._own_begins(report)
        if role == "user":
            self._own_is_over("no_end_seen")
            waiting = [t for t in (prompt, ended) if t is not None and not t["user_seen"]]
            # Reported so late that the next message is out: its words tell.
            waiting.sort(key=lambda t: not self._asks(t, report))
            if waiting:
                waiting[0]["user_seen"] = True
            return waiting[0] if waiting else None
        if role == "custom":
            return prompt if asked and prompt["user_seen"] else self._own_begins(report)
        for turn in (prompt, ended):
            if turn is not None and self._fits(turn, report):
                return turn
        if asked and prompt["user_seen"]:
            return prompt
        return own or self._own_begins(report)

    @staticmethod
    def _asks(turn: _Turn, report: dict) -> bool:
        """Are these the words of this turn's message? MC puts context in
        front of them."""
        words = _squeeze(turn.get("asked"))
        return bool(words) and _squeeze(report.get("text")).endswith(words)

    def missing_reports(self) -> int:
        """How many messages of the open turn nobody has reported yet."""
        return len(self.prompt["said"]) if self.prompt else 0

    def native_ids_missing(self, reason: str) -> None:
        if reason == "no_report" and self.prompt and self.prompt["reported"]:
            return  # one message without an id is no broken extension
        self.state(native_ids="missing", native_ids_reason=reason)

    def _settle_reports(self, turn: _Turn, last: bool = False) -> None:
        """Join reports and wire. The two come through different pipes, so a
        report can be earlier than the words it is about: it waits. At the
        end of the turn what is still not found is written from the report."""
        waiting = []
        for report in turn["reports"]:
            keys = self._keys_of(turn, report)
            if keys is None and not last and report.get("role") != "custom":  # never on the wire
                waiting.append(report)
                continue
            if keys is None:
                keys = self._unplaced(turn, report)
            self._ref(turn["id"], keys, report)
        if len(waiting) != len(turn["reports"]):
            turn["reports"] = waiting
            self._touch(True)

    @staticmethod
    def _said(turn: _Turn, report: dict) -> Optional[dict]:
        """The message on the wire that a report is about."""
        name = "text" if _squeeze(report.get("text")) else "thought"
        text = _squeeze(report.get(name))
        cut = len(str(report.get(name) or "")) >= REPORT_CHARS
        return next((s for s in turn["said"] if text and (
            _squeeze(s[name]).startswith(text) if cut else _squeeze(s[name]) == text)), None)

    @staticmethod
    def _near(turn: _Turn, report: dict) -> Optional[dict]:
        """A message on the wire that is the report's up to where it broke
        off, or all but the same."""
        name = "text" if _squeeze(report.get("text")) else "thought"
        text = _squeeze(report.get(name))
        for said in turn["said"]:
            other = _squeeze(said[name])
            if text and other and (text.startswith(other) or other.startswith(text) or difflib.SequenceMatcher(
                    None, text[:4000], other[:4000], autojunk=False).ratio() > 0.6):
                return said
        return None

    def _fits(self, turn: _Turn, report: dict) -> bool:
        if report.get("role") == "toolResult":
            return report.get("call") in turn["tools"]
        calls = [c.get("id") for c in report.get("calls") or []]
        return bool(calls) and all(c in turn["tools"] for c in calls) \
            or self._said(turn, report) is not None

    def _keys_of(self, turn: _Turn, report: dict) -> Optional[list]:
        """The entries a report is about; None: not (all) seen on the wire. A
        text it completes is written at once, with the id in it."""
        role = report.get("role")
        if role == "user":
            return [f"msg:{turn['message']}"] if turn["message"] else []
        if role == "fileMention":
            return self._files_read(turn, report)
        if role == "toolResult":
            step = turn["tools"].get(report.get("call"))
            if step is not None and step.get("told"):
                self._ends_by_report(turn, step, report)  # the wire knows nothing of it
            return [step["key"]] if step else None
        if role != "assistant":
            return None
        native, keys = report["id"], []
        steps = [turn["tools"].get(c.get("id")) for c in report.get("calls") or []]
        if None in steps:
            return None
        if _squeeze(report.get("text")) or _squeeze(report.get("thought")):
            said = self._said(turn, report)
            if said is None:
                return None
            turn["said"].remove(said)
            for name in ("thought", "text"):
                segment = turn[name]
                if segment is not None and segment["key"] in said["keys"]:
                    segment["native_ref"] = native
                    self._end_segment(turn, name)
            keys += said["keys"]
        for step in steps:
            step["native_ref"] = native
            keys.append(step["key"])
        return keys

    def _unplaced(self, turn: Optional[_Turn], report: dict) -> list:
        """The report as entries: nothing it says is on the wire (or not all
        of it). Returns their keys; none for a message without content."""
        role, native = report.get("role"), report["id"]
        text = str(report.get("text") or "")
        if role == "fileMention":
            return self._files_read(turn, report)
        if role == "toolResult":
            if turn is None or not isinstance(report.get("call"), str):
                return self._told(turn, "notice", {"code": "tool_result", **self._text(text, MAX_RESULT_CHARS),
                                                   "data": {"name": report.get("tool")}}, report) \
                    if text.strip() else []
            step = self._begin_step(turn, report["call"], str(report.get("tool") or "tool"), {},
                                    native_ref=native, ts=self._place(turn, report))
            self._ends_by_report(turn, step, report)
            return [step["key"]]
        if role == "assistant":
            keys = []
            near = self._near(turn, report) if turn else None
            if near is not None:
                turn["said"].remove(near)
                if near["text_key"] and len(_squeeze(text)) > len(_squeeze(near["text"])):
                    # The turn ended before the wire had all of it.
                    self._entry(turn, near["text_key"], "message", {"role": "assistant", **self._text(text)},
                                ts=self._place(turn, report), native_ref=native)
                return near["keys"] + [turn["tools"][c["id"]]["key"] for c in report.get("calls") or []
                                       if c.get("id") in turn["tools"]]
            for name, kind in (("thought", "thinking"), ("text", "message")):
                said = str(report.get(name) or "")
                if said.strip():
                    keys += self._told(turn, kind, {**({"role": "assistant"} if kind == "message" else {}),
                                                    **self._text(said)}, report)
            for call in (report.get("calls") or []) if turn else []:
                if isinstance(call, dict) and isinstance(call.get("id"), str) \
                        and call["id"] not in turn["tools"]:
                    given = call.get("input")
                    given, name = given if isinstance(given, dict) else {}, str(call.get("name") or "tool")
                    step = self._begin_step(
                        turn, call["id"], name, given, native_ref=native, kind=call.get("kind"),
                        ts=self._place(turn, report),
                        title=wire.ACPEventMapper._tool_title_of({"rawInput": given, "kind": name}))
                    step["told"] = True
                    keys.append(step["key"])
            return keys
        if not text.strip():
            return []
        if role == "user":
            return self._told(turn, "message", {"role": "user", "origin": None, "message": None,
                                                **self._text(text)}, report)
        self._helpers_ended(turn, report)
        if report.get("hidden"):
            return []
        return self._told(turn, "notice", {"code": "background_result", **self._text(text, MAX_CAUSE_CHARS),
                                           "data": {"kind": report.get("custom")}}, report)

    def _files_read(self, turn: Optional[_Turn], report: dict) -> list:
        """The files the harness read along with a message: a line for each,
        its name and (number of lines). Never what is in them, and no path
        that leads out of the chat's folder."""
        lines, files = [], report.get("files")
        for one in files if isinstance(files, list) else []:
            name = one.get("name") if isinstance(one, dict) else None
            if not isinstance(name, str) or not name.strip():
                continue
            if name.startswith(("/", "~", "..")):
                name = name.rsplit("/", 1)[-1]
            count = one.get("lines")
            known = isinstance(count, int) and not isinstance(count, bool) and count >= 0
            lines.append(" ".join(name.split())[:200] + (f" ({count})" if known else ""))
        return self._told(turn, "notice", {"code": "file_mention", "text": "\n".join(lines),
                                           "data": {"files": len(lines)}}, report) if lines else []

    def _told(self, turn: Optional[_Turn], kind: str, data: dict, report: dict) -> list:
        key = self._key(turn) if turn is not None else f"card:{self._new_id()}"
        self._entry(turn, key, kind, data, ts=self._place(turn, report), native_ref=report["id"])
        return [key]

    def _place(self, turn: Optional[_Turn], report: dict) -> int:
        """When the message began, by the harness's clock (the same machine)."""
        at = report.get("at")
        if not isinstance(at, int) or isinstance(at, bool):
            return self.journal.tick()
        place = self.journal.place(at, turn["last"] if turn is not None else 0)
        if turn is not None:
            turn["last"] = place
        return place

    def _ref(self, turn_id: Optional[str], keys: list, report: dict) -> None:
        """One line per stored message: its id, and what only the harness
        knows about it."""
        facts = {k: report.get(k) for k in ("usage", "model", "duration_ms", "stop")}
        if report.get("error"):
            facts["error"] = model_errors.for_people(report["error"])
        self.journal.write({"type": "ref", "turn": turn_id, "keys": keys,
                            "native_ref": report["id"], "native_parent": report.get("parent"),
                            "role": report.get("role"),
                            **{k: v for k, v in facts.items() if v is not None}})

    def _compaction(self, report: dict) -> None:
        turn = self.own or (self.prompt if self.prompt and not self.prompt["answered"] else None)
        self.journal.write({
            "type": "compaction", "key": f"compaction:{report['id']}", "turn": turn["id"] if turn else None,
            "ts": chat_journal.iso(self._place(None, report)), "native_ref": report["id"],
            "native_parent": report.get("parent"), "first_kept": report.get("first_kept"),
            "tokens_before": report.get("tokens_before"), "tokens_after": report.get("tokens_after"),
            "method": report.get("method"), **self._text(str(report.get("summary") or ""), MAX_CAUSE_CHARS)})

    # -- helpers (sub-agents) -----------------------------------------------------

    def _helpers_ended(self, turn: Optional[_Turn], report: dict) -> None:
        details = report.get("details")
        self._helper_jobs(turn, details.get("jobs") if isinstance(details, dict) else None, report["id"])

    def _helper_jobs(self, turn: Optional[_Turn], jobs: Any, native: Optional[str]) -> None:
        """The end of a helper: known from the notice omp gives the model, or
        from a step that asked for it. Its own step may be over long since."""
        for job in jobs if isinstance(jobs, list) else []:
            if not isinstance(job, dict) or job.get("type") != "task":
                continue
            helper = job.get("agentId") or job.get("jobId") or job.get("id")
            status = _HELPER_ENDS.get(str(job.get("status") or "").lower())
            known = self._helpers.get(helper) if isinstance(helper, str) else None
            if not isinstance(helper, str) or status is None \
                    or known is not None and known["told"] and known["status"] != RUNNING:
                continue
            self._helper(helper, status, turn, duration_ms=job.get("durationMs"), native_ref=native)

    def _helpers_woken(self, turn: Optional[_Turn], details: Any) -> None:
        """A helper that had ended got a message and works again (measured on
        omp 18.14.2: the step that sent it says "woken")."""
        message = details.get("message") if isinstance(details, dict) else None
        for receipt in (message.get("receipts") if isinstance(message, dict) else None) or []:
            if isinstance(receipt, dict) and receipt.get("outcome") == "woken" and isinstance(receipt.get("to"), str):
                self._helper(receipt["to"], RUNNING, turn)

    def _helper(self, helper: str, status: str, turn: Optional[_Turn], **facts: Any) -> None:
        known = self._helpers.setdefault(helper, {"step": None})
        known.update(status=status, told=True)
        for open_turn in self._turns():
            for step in open_turn["tools"].values():
                # Its step is written again at the turn's end at the latest,
                # and must not say something older then.
                for row in step["data"].get("helpers") or []:
                    if row.get("id") == helper:
                        row["status"] = status
        self.journal.write({"type": "helper", "turn": turn["id"] if turn else None, "id": helper,
                            "step": known["step"], "status": status, **facts})
        self._touch(True)

    def open_helpers(self) -> list:
        return [name for name, known in self._helpers.items() if known["status"] == RUNNING]

    def helpers_gone(self, status: str) -> None:
        """All of them have ended without a word of their own: ``stopped`` by
        Stop, ``interrupted`` with the process they ran in."""
        for helper in self.open_helpers():
            self._helper(helper, status, None)

    # -- a turn the harness began by itself ---------------------------------------

    def _own_begins(self, report: dict) -> _Turn:
        self._own_is_over("no_end_seen")
        own = self.own = _Turn.new(f"t-{self._new_id()}")
        cause = None
        why = report if report.get("role") == "custom" else self._notes[-1] if self._notes else None
        if why is not None:
            cause = {"kind": why.get("custom"), "native_ref": why["id"],
                     **self._text(str(why.get("text") or ""), MAX_CAUSE_CHARS)}
        self.journal.write({"type": "turn_started", "turn": own["id"], "trigger": "harness",
                            "message": None, "cause": cause,
                            "model": self._state.get("model"), "effort": self._state.get("effort"),
                            "ts": chat_journal.iso(self._place(own, report))}, sync=True)
        return own

    def _own_message(self, turn: _Turn, report: dict) -> None:
        """The wire is silent, so the report is the message."""
        role = report.get("role")
        self._own_failed = None
        if role == "custom" and turn["k"] == 0 and not turn["tools"]:
            self._helpers_ended(turn, report)
            return  # the turn's `cause`
        step = turn["tools"].get(report.get("call")) if role == "toolResult" else None
        if step is not None:
            self._ends_by_report(turn, step, report)
            self._ref(turn["id"], [step["key"]], report)
            return
        self._ref(turn["id"], self._unplaced(turn, report), report)
        if role != "assistant":
            return
        for key, value in (report.get("usage") or {}).items():
            if isinstance(value, int) and not isinstance(value, bool):
                turn["usage"][key] = turn["usage"].get(key, 0) + value
        stop = report.get("stop")
        if stop == "toolUse":
            return
        turn["replied"] = True
        if stop == "error":
            self._own_failed = (model_errors.for_people(report.get("error")) or "error",
                                self.journal._clock() + OWN_RETRY_MS)
            return
        self._own_end = ({"aborted": CANCELLED}.get(stop, COMPLETED), stop)
        if not self._holding_own_end:
            self._finish_own()

    def _ends_by_report(self, turn: _Turn, step: dict, report: dict) -> None:
        data, at = step["data"], report.get("at")
        data.update(status="failed" if report.get("failed") else "done",
                    ended_at=chat_journal.iso(at if isinstance(at, int) else self.journal._clock()))
        self._result(data, wire.strip_ansi(str(report.get("text") or "")))
        self._facts(data, report.get("details"))
        self._write_tool(turn, step)
        self._helpers_woken(turn, report.get("details"))

    def settle_own(self) -> None:
        """Called by the clock: a failure nobody tried to repair is the end."""
        if self._own_failed is not None and self.journal._clock() >= self._own_failed[1]:
            self._own_is_over("no_end_seen")

    def _own_is_over(self, code: str) -> None:
        """Nothing more can come for the turn the harness began itself."""
        if self.own is None:
            return
        if self._own_failed is not None:
            self._card("error", "harness_error", self._own_failed[0], {}, self.own)
            self._own_end = (ERROR, "error")
        if self._own_end is not None:
            self._finish_own()
        else:
            self.interrupt_own(code)

    def _finish_own(self, **facts: Any) -> None:
        if self.own is not None and self._own_end is not None:
            turn, self.own, self._own_failed = self.own, None, None
            (reason, stop), self._own_end = self._own_end, None
            self._end(turn, facts.pop("reason", reason), stop_reason=stop, by="harness", **facts)

    def stop_begins(self) -> None:
        """Stop was pressed: a turn the harness began itself is over only
        when its helpers are too."""
        self._holding_own_end = True
        self._stopped_turn = None

    def stop_settled(self, confirmed: Optional[bool], background: Optional[str] = None) -> None:
        """What became of a Stop. ``background``: how the work beside the turn
        was ended, None when nobody ended any. ``confirmed`` None: this
        harness has no way to tell."""
        ended = confirmed and background is not None
        if not self._holding_own_end:
            if ended:  # the time limit ends the helpers too, without a Stop
                self.helpers_gone(STOPPED)
            return
        self._holding_own_end = False
        if self.own is not None:
            self._own_end = self._own_end or (CANCELLED, None)
            self._stopped_turn = self.own["id"]
            self._finish_own(background=background,
                             **({} if confirmed is not False else {"reason": ERROR, "code": "stop_incomplete"}))
        if ended:
            self.helpers_gone(STOPPED)
        self.journal.write({"type": "stopped", "turn": self._stopped_turn, "confirmed": confirmed,
                            "background": background}, sync=True)

    # -- small things ------------------------------------------------------------

    def _key(self, turn: _Turn) -> str:
        turn["k"] += 1
        return f"e:{turn['id']}:{turn['k']}"

    @staticmethod
    def _text(text: str, limit: int = MAX_TEXT_CHARS) -> dict:
        kept = _middle_cut(text, limit)
        return {"text": kept} if kept is text else {"text": kept, "chars": len(text)}

    @staticmethod
    def _usage(usage: dict) -> dict:
        """The prompt result's counts, ``input`` without what the cache gave."""
        def count(name: str) -> int:
            value = usage.get(name)
            return value if isinstance(value, int) and not isinstance(value, bool) else 0
        given, out = count("inputTokens"), count("outputTokens")
        read, written = count("cachedReadTokens"), count("cachedWriteTokens")
        if wire._input_includes_cache(given, out, read, written, usage.get("totalTokens")):
            given -= read + written
        return {"input": given, "output": out, "cache_read": read, "cache_write": written}

    def _entry(self, turn: Optional[_Turn], key: str, kind: str, data: dict, *,
               ts: Optional[int] = None, native_ref: Optional[str] = None) -> None:
        self.journal.write({"type": "entry", "turn": turn["id"] if turn else None, "key": key,
                            "kind": kind,
                            "ts": chat_journal.iso(self.journal.tick() if ts is None else ts),
                            "native_ref": native_ref, "data": data})

    # -- what is not finished ------------------------------------------------------

    def _touch(self, now: bool) -> None:
        self._open_dirty = True
        if now or self.journal._clock() - self._written_open_at >= self._interval:
            self.write_open()

    def write_open(self) -> None:
        if not self._open_dirty:
            return
        self._open_dirty = False
        self._written_open_at = self.journal._clock()
        turns = self._turns()
        self.journal.write_open({
            "chat": self.chat, "prompt": _unfinished(self.prompt), "own": _unfinished(self.own),
            "own_end": self._own_end,
            "runs": dict(self._runs), "requests": self._requests, "early": self._early,
            "stored": list(self._stored)[-50:],
            "usage_window": self._usage_window, "cost": self._cost,
        } if turns or self._requests or self._early or self.accepted or self.open_helpers() else None)

    @staticmethod
    def _steps_of(left: chat_journal.OpenWork, turn_id: str) -> dict:
        return {tool["data"].get("call"): {
                    "key": tool["key"], "ts": chat_journal._ms_of(tool["ts"]),
                    "native_ref": tool.get("native_ref"), "data": tool["data"]}
                for tool in left.tools.values()
                if tool.get("turn") == turn_id and isinstance(tool.get("data"), dict)}

    def restore(self) -> None:
        """Take over what the last process left: its open-state file, and the
        journal itself where that file is missing or older."""
        self.journal.load()
        left, state = self.journal.left_open, self.journal.read_open()
        for name in ("prompt", "own"):
            turn = state.get(name)
            if isinstance(turn, dict) and turn.get("id") in left.turns:
                turn = _Turn({**_Turn.new(turn["id"]), **turn, "writing": None})  # nobody writes it any more
                for part in ("text", "thought"):
                    if turn[part] and turn[part]["key"] in left.keys:
                        turn[part] = None  # it made it into the journal
                setattr(self, name, turn)
        for turn in self._turns():
            # A step's last line counts, unless the open state has it running.
            turn["tools"] = {**self._steps_of(left, turn["id"]), **{
                c: s for c, s in turn["tools"].items()
                if (left.tools.get(s["key"]) or s)["data"]["status"] == "running"}}
        known = {t["id"] for t in self._turns()}
        for turn_id, line in left.turns.items():
            if turn_id in known:
                continue
            turn = _Turn.new(turn_id, line.get("message"))
            turn["tools"] = self._steps_of(left, turn_id)
            while f"e:{turn_id}:{turn['k'] + 1}" in left.keys:
                turn["k"] += 1
            setattr(self, "own" if line.get("trigger") == "harness" else "prompt", turn)
        if self.own is not None and isinstance(state.get("own_end"), list):
            self._own_end = tuple(state["own_end"])
        self._stored.extend(state.get("stored") or [])
        self._helpers.update(left.helpers)
        if isinstance(state.get("runs"), dict):
            self._runs = OrderedDict(state["runs"])
        self._requests = {key[4:]: {"turn": line.get("turn")}
                          for key, line in left.requests.items()}
        self._early = state["early"] if isinstance(state.get("early"), dict) else {}
        self._named = {call for line in left.requests.values() if isinstance(call := (line.get("data") or {}).get("call"), str)}
        self.accepted = {m: {k: line.get(k) for k in ("attempt", "origin", "queued", "text")}
                         for m, line in left.messages.items()}
        self._usage_window = state.get("usage_window") or left.last_end.get("context")
        self._cost = state.get("cost") or left.last_end.get("cost")
