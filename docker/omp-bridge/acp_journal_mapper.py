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

import json
import uuid
from collections import OrderedDict
from typing import Any, Callable, Optional

import acp_chat_events as wire
import chat_journal

#: Texts longer than this are cut in the middle; ``chars`` then says how long
#: the whole one was.
MAX_TEXT_CHARS = 128 * 1024
MAX_RESULT_CHARS = 64 * 1024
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
UNFINISHED = "unfinished"
_TOOL_ENDS = {"completed": "done", "failed": "failed", "error": "failed", "cancelled": "stopped"}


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
        if isinstance(row, dict):
            out.append({name: (row[key][:500] if isinstance(row[key], str) else row[key])
                        for name, key in fields
                        if isinstance(row.get(key), (str, int, float)) and row[key] != ""})
    return out or None


class _Turn(dict):
    """An open turn. A dict, so the open-state file is just its dump:
    ``id``, ``k`` (entries begun), ``text`` / ``thought`` (the open segments),
    ``tools`` (call id -> step), ``said`` (assistant messages of the wire
    waiting for their entry id), ``reports`` (reports waiting for the wire),
    ``ids`` (native ids already reported), ``answered`` (the prompt has its result, the turn is being finished)."""

    @classmethod
    def new(cls, turn_id: str, message: Optional[str] = None) -> "_Turn":
        return cls(id=turn_id, message=message, k=0, text=None, thought=None, tools={},
                   said=[], reports=[], ids=[], reported=False, answered=False,
                   usage={})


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
        self._ended: Optional[_Turn] = None  # the last one, for a late report
        self._own_end: Optional[tuple] = None
        self._own_failed: Optional[tuple] = None  # (error text, when it is final)
        self._holding_own_end = False
        self._runs: "OrderedDict[str, str]" = OrderedDict()
        self._requests: dict[str, dict] = {}
        self._state: dict[str, Any] = {}
        self._usage_window: Optional[dict] = None
        self._cost: Optional[dict] = None

    # -- the session -------------------------------------------------------

    def opened(self, **facts: Any) -> None:
        self.journal.write({"type": "opened", "format": chat_journal.FORMAT,
                            "session": self.journal.session_id, **facts}, sync=True)

    def closed(self, reason: str, **facts: Any) -> None:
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

    def busy(self) -> bool:
        return bool(self._turns() or self.accepted)

    def gap(self, reason: str) -> None:
        self.journal.write({"type": "gap", "reason": reason}, sync=True)

    def alive(self) -> None:
        for turn in self._turns():
            self.journal.write({"type": "alive", "turn": turn["id"]})

    # -- messages of the operator (or of MC) -------------------------------

    def message_accepted(self, message_id: str, text: str, *, attempt: int = 1,
                         origin: Optional[str] = None, queued: bool = False) -> None:
        facts = {"attempt": attempt, "origin": origin, "queued": queued, "text": text}
        self.accepted[message_id] = facts
        self.journal.write({"type": "message", "id": message_id, "status": "accepted", **facts},
                           sync=True)
        self._touch(True)

    def message_dropped(self, message_id: str, status: str) -> None:
        """``withdrawn`` · ``lost`` · ``moved`` (goes on in the next session)."""
        if self.accepted.pop(message_id, None) is not None:
            self.journal.write({"type": "message", "id": message_id, "status": status}, sync=True)
            self._touch(True)

    # -- turns ---------------------------------------------------------------

    def turn_started(self, text: Optional[str], *, message_id: Optional[str] = None,
                     attempt: int = 1, origin: Optional[str] = None,
                     model: Optional[str] = None, effort: Optional[str] = None) -> str:
        if self.prompt is not None:
            # The daemon runs one prompt at a time; a turn that was never
            # ended must not swallow the next one's steps.
            self.turn_ended(INTERRUPTED, code="not_ended")
        message_id = message_id or f"local-{self._new_id()}"
        turn = self.prompt = _Turn.new(f"t-{self._new_id()}", message_id)
        self.accepted.pop(message_id, None)
        self.journal.write({"type": "turn_started", "turn": turn["id"], "trigger": "message",
                            "message": message_id, "attempt": attempt,
                            "model": model, "effort": effort,
                            "ts": chat_journal.iso(self.journal.tick())}, sync=True)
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
            self.prompt["answered"] = True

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
        self._end(turn, reason, stop_reason=stop_reason, code=code, detail=detail,
                  usage=usage, by=by, background=background, copy_bytes=copy_bytes)

    def _end(self, turn: _Turn, reason: str, *, usage: Optional[dict] = None,
             incomplete: bool = False, **facts: Any) -> None:
        self._ended = turn
        self._end_segments(turn, incomplete=incomplete)
        for step in turn["tools"].values():
            if step["data"]["status"] == "running":
                step["data"].update(status=UNFINISHED, ended_at=chat_journal.iso(self.journal.tick()))
                self._write_tool(turn, step)
        self._settle_reports(turn, last=True)
        for request_id, request in list(self._requests.items()):
            if request.get("turn") == turn["id"]:
                self.request_closed(request_id, "expired", reason="turn_ended")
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
        turns = self._turns()
        self.prompt = self.own = self._own_end = self._own_failed = None
        self._holding_own_end = False
        for turn in turns:
            self._end(turn, INTERRUPTED, by=by, code=code, incomplete=True)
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
                    # The harness talks outside every turn (a tool server that
                    # failed to start): nobody else would show it.
                    self.notice("harness_message", text)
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
            said.append({"wire": wire_id, "text": "", "thought": "", "keys": []})
        said[-1][mine] += text
        if segment["key"] not in said[-1]["keys"]:
            said[-1]["keys"].append(segment["key"])
        self._touch(False)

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

    def _tool_begins(self, turn: _Turn, update: dict) -> None:
        call = update.get("toolCallId")
        if not isinstance(call, str) or not call:
            return
        kind = str(update.get("kind") or "tool")
        name = update.get("name")
        if not isinstance(name, str) or not wire._TOOL_NAME_RE.match(name):
            name = wire._KIND_TO_NAME.get(kind, kind)
        raw = update.get("rawInput")
        self._begin_step(turn, call, name, raw if isinstance(raw, dict) else {},
                         title=wire.ACPEventMapper._tool_title_of(update),
                         locations=wire._clean_locations(update.get("locations")))

    def _begin_step(self, turn: _Turn, call: str, name: str, given: dict, *,
                    title: Optional[str] = None, locations: Optional[list] = None,
                    native_ref: Optional[str] = None) -> None:
        ts = self.journal.tick()
        # The key names the turn too: some engines count their call ids from
        # zero in every request.
        step = turn["tools"][call] = {
            "key": f"tool:{turn['id']}:{call}"[:200], "ts": ts, "native_ref": native_ref,
            "data": {"status": "running", "name": name, "title": title, "call": call,
                     "input": given, "result": None, "locations": locations or []}}
        self._write_tool(turn, step)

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
        end = _TOOL_ENDS.get(str(update.get("status") or "").lower())
        if end is None:
            data["status"] = "running"
            data.pop("ended_at", None)
            if before != "running":
                self._write_tool(turn, step)  # it said "done" too early
            else:
                self._touch(False)
            return
        data.update(status=end, ended_at=chat_journal.iso(self.journal.tick()))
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

    def permission_opened(self, params: dict, *, auto: bool) -> str:
        """``auto``: a rule answers, nobody is asked."""
        tool = params.get("toolCall") or {}
        options = [{"id": o.get("optionId"), "name": o.get("name"), "kind": o.get("kind")}
                   for o in params.get("options") or [] if isinstance(o, dict)]
        # One question per call: asked again, it is the same request.
        turn, call = self.prompt or self.own, tool.get("toolCallId")
        request_id = f"perm:{turn['id']}:{call}"[:200] if turn and call else f"perm-{self._new_id()}"
        return self._request_opened(request_id, "permission", {
            "title": wire.ACPEventMapper._tool_title_of(tool), "tool_kind": tool.get("kind"),
            "call": tool.get("toolCallId"), "input": tool.get("rawInput"),
            "choices": options, "auto": auto})

    def question_opened(self, request_id: str, message: str, schema: dict,
                        plan_approval: bool = False) -> str:
        return self._request_opened(request_id, "question", {
            "message": message, "schema": schema, "plan_approval": bool(plan_approval)})

    def _request_opened(self, request_id: str, request: str, data: dict) -> str:
        turn = self.prompt or self.own
        if turn is not None:
            self._end_segment(turn, "text")
        self._requests[request_id] = {"turn": turn["id"] if turn else None}
        self.journal.write({"type": "request_opened", "key": f"req:{request_id}",
                            "turn": turn["id"] if turn else None, "request": request,
                            "ts": chat_journal.iso(self.journal.tick()), "data": data}, sync=True)
        self._touch(True)
        return request_id

    def request_closed(self, request_id: str, status: str, *, answer: Any = None,
                       reason: Optional[str] = None) -> None:
        """``answered`` · ``declined`` · ``cancelled`` · ``expired``."""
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

    def _card(self, kind: str, code: str, text: str, data: dict) -> None:
        turn = self.prompt or self.own
        if turn is not None:
            self._end_segments(turn)
        key = self._key(turn) if turn else f"card:{self._new_id()}"
        self._entry(turn, key, kind, {"code": code, **self._text(text),
                                      "data": {k: v for k, v in data.items() if v is not None}})

    # -- reports of the chat extension -----------------------------------------

    def report(self, report: dict) -> None:
        """A message is in the harness's session under ``report["id"]``."""
        run, native = report.get("run"), report.get("id")
        if report.get("session") != self.journal.session_id or not isinstance(native, str):
            return  # a sub-agent's session, or nothing we could name
        self.state(native_ids="ok")
        turn = self._turn_of(run)
        if turn is None and run in self._runs:
            # Its turn has ended; the id still belongs to it.
            ended = self._ended if self._ended and self._ended["id"] == self._runs[run] else None
            keys = self._keys_of(ended, report) if ended else None
            self._ref(self._runs[run], keys or [], report)
            return
        if turn is None:
            # A new run: of our prompt while that is out, else its own.
            turn = self.prompt if self.prompt and not self.prompt["answered"] else self.own
            begins = turn is None
            if turn is not None and turn is self.prompt:
                # One run at a time: the harness is done with its own.
                self.interrupt_own("no_end_seen")
            if begins:
                turn = self._own_begins(report)
            self._run_belongs(run, turn)
            if begins and report.get("role") == "custom":
                turn["ids"].append(native)
                self._touch(True)
                return  # the turn's `cause` says it
        turn["reported"] = True
        if native in turn["ids"]:
            return
        turn["ids"].append(native)
        if turn is self.own:
            self._own_message(turn, report)
        else:
            turn["reports"].append(report)
            self._settle_reports(turn)
        self._touch(True)

    def missing_reports(self) -> int:
        """How many messages of the open turn nobody has reported yet."""
        return len(self.prompt["said"]) if self.prompt else 0

    def native_ids_missing(self, reason: str) -> None:
        if reason == "no_report" and self.prompt and self.prompt["reported"]:
            return  # one message without an id is no broken extension
        self.state(native_ids="missing", native_ids_reason=reason)

    def _turn_of(self, run: Any) -> Optional[_Turn]:
        return next((t for t in self._turns() if t["id"] == self._runs.get(run)), None)

    def _run_belongs(self, run: Any, turn: _Turn) -> None:
        if isinstance(run, str):
            self._runs[run] = turn["id"]
            while len(self._runs) > _MAX_RUNS:
                self._runs.popitem(last=False)

    def _settle_reports(self, turn: _Turn, last: bool = False) -> None:
        """Join reports and wire. The two come through different pipes, so a
        report can be earlier than the words it is about: it waits."""
        waiting = []
        for report in turn["reports"]:
            keys = self._keys_of(turn, report)
            if keys is None and not last:
                waiting.append(report)
            else:
                self._ref(turn["id"], keys or [], report)
        if len(waiting) != len(turn["reports"]):
            turn["reports"] = waiting
            self._touch(True)

    def _keys_of(self, turn: _Turn, report: dict) -> Optional[list]:
        """The entries a report is about; None: not (all) seen yet. A segment
        it completes is written at once, with the id in it."""
        role = report.get("role")
        if role == "user":
            return [f"msg:{turn['message']}"] if turn["message"] else []
        if role == "toolResult":
            step = turn["tools"].get(report.get("call"))
            return [step["key"]] if step else None
        if role != "assistant":
            return []
        native, keys = report["id"], []
        steps = [turn["tools"].get(c.get("id")) for c in report.get("calls") or []]
        if None in steps:
            return None
        text, thought = _squeeze(report.get("text")), _squeeze(report.get("thought"))
        if text or thought:
            said = next((s for s in turn["said"] if
                         (_squeeze(s["text"]) == text if text
                          else _squeeze(s["thought"]) == thought)), None)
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

    def _ref(self, turn_id: str, keys: list, report: dict) -> None:
        self.journal.write({"type": "ref", "turn": turn_id, "keys": keys,
                            "native_ref": report["id"], "native_parent": report.get("parent"),
                            "role": report.get("role")})

    # -- a turn the harness began by itself ---------------------------------------

    def _own_begins(self, report: dict) -> _Turn:
        self.own = _Turn.new(f"t-{self._new_id()}")
        cause = None
        if report.get("role") == "custom":
            cause = {"kind": report.get("custom"), "native_ref": report["id"],
                     **self._text(str(report.get("text") or ""), 8000)}
        self.journal.write({"type": "turn_started", "turn": self.own["id"], "trigger": "harness",
                            "message": None, "cause": cause,
                            "model": self._state.get("model"), "effort": self._state.get("effort"),
                            "ts": chat_journal.iso(self.journal.tick())}, sync=True)
        return self.own

    def _own_message(self, turn: _Turn, report: dict) -> None:
        """The wire is silent, so the report is the message."""
        role, native = report.get("role"), report["id"]
        self._own_failed = None
        if role == "toolResult":
            step = turn["tools"].get(report.get("call"))
            if step is not None:
                step["data"].update(status="failed" if report.get("failed") else "done",
                                    ended_at=chat_journal.iso(self.journal.tick()))
                self._result(step["data"], wire.strip_ansi(str(report.get("text") or "")))
                self._write_tool(turn, step)
                self._ref(turn["id"], [step["key"]], report)
            return
        if role != "assistant":
            text = str(report.get("text") or "")
            if text.strip():
                self._entry(turn, self._key(turn), "notice",
                            {"code": "harness_message", **self._text(text, 8000), "data": {}},
                            native_ref=native)
            return
        for name, kind in (("thought", "thinking"), ("text", "message")):
            text = str(report.get(name) or "")
            if text.strip():
                self._entry(turn, self._key(turn), kind,
                            {**({"role": "assistant"} if kind == "message" else {}),
                             **self._text(text)}, native_ref=native)
        for call in report.get("calls") or []:
            if isinstance(call, dict) and isinstance(call.get("id"), str):
                given = call.get("input")
                given, name = given if isinstance(given, dict) else {}, str(call.get("name") or "tool")
                self._begin_step(turn, call["id"], name, given, native_ref=native,
                                 title=wire.ACPEventMapper._tool_title_of(
                                     {"rawInput": given, "kind": name}))
        for key, value in (report.get("usage") or {}).items():
            if isinstance(value, int) and not isinstance(value, bool):
                turn["usage"][key] = turn["usage"].get(key, 0) + value
        stop = report.get("stop")
        if stop == "toolUse":
            return
        if stop == "error":
            self._own_failed = (str(report.get("error") or "error"),
                                self.journal._clock() + OWN_RETRY_MS)
            return
        self._own_end = ({"aborted": CANCELLED}.get(stop, COMPLETED), stop)
        if not self._holding_own_end:
            self._finish_own()

    def settle_own(self) -> None:
        """Called by the clock: a failure nobody tried to repair is the end."""
        if self.own is not None and self._own_failed is not None \
                and self.journal._clock() >= self._own_failed[1]:
            self.error("harness_error", self._own_failed[0])
            self._own_end = (ERROR, "error")
            self._finish_own()

    def _finish_own(self, **facts: Any) -> None:
        if self.own is not None and self._own_end is not None:
            turn, self.own, self._own_failed = self.own, None, None
            (reason, stop), self._own_end = self._own_end, None
            self._end(turn, facts.pop("reason", reason), stop_reason=stop, by="harness", **facts)

    def stop_begins(self) -> None:
        """Stop was pressed: a turn the harness began itself is over only
        when its helpers are too."""
        self._holding_own_end = True

    def stop_settled(self, confirmed: bool, background: Optional[str] = None) -> None:
        if not self._holding_own_end:
            return
        self._holding_own_end = False
        if self.own is not None:
            self._own_end = self._own_end or (CANCELLED, None)
            self._finish_own(background=background,
                             **({} if confirmed else {"reason": ERROR, "code": "stop_incomplete"}))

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
            "chat": self.chat, "prompt": self.prompt, "own": self.own, "own_end": self._own_end,
            "runs": dict(self._runs), "requests": self._requests,
            "usage_window": self._usage_window, "cost": self._cost,
        } if turns or self._requests or self.accepted else None)

    def restore(self) -> None:
        """Take over what the last process left: its open-state file, and the
        journal itself where that file is missing or older."""
        self.journal.load()
        left, state = self.journal.left_open, self.journal.read_open()
        for name in ("prompt", "own"):
            turn = state.get(name)
            if isinstance(turn, dict) and turn.get("id") in left.turns:
                turn = _Turn({**_Turn.new(turn["id"]), **turn})
                for part in ("text", "thought"):
                    if turn[part] and turn[part]["key"] in left.keys:
                        turn[part] = None  # it made it into the journal
                for step in turn["tools"].values():
                    if step["key"] in left.keys and step["key"] not in left.tools \
                            and step["data"]["status"] == "running":
                        step["data"]["status"] = "done"
                setattr(self, name, turn)
        known = {t["id"] for t in self._turns()}
        for turn_id, line in left.turns.items():
            if turn_id in known:
                continue
            turn = _Turn.new(turn_id, line.get("message"))
            for tool in left.tools.values():
                if tool.get("turn") == turn_id:
                    turn["tools"][tool["data"]["call"]] = {
                        "key": tool["key"], "ts": chat_journal._ms_of(tool["ts"]),
                        "native_ref": tool.get("native_ref"), "data": tool["data"]}
            while f"e:{turn_id}:{turn['k'] + 1}" in left.keys:
                turn["k"] += 1
            setattr(self, "own" if line.get("trigger") == "harness" else "prompt", turn)
        if self.own is not None and isinstance(state.get("own_end"), list):
            self._own_end = tuple(state["own_end"])
        if isinstance(state.get("runs"), dict):
            self._runs = OrderedDict(state["runs"])
        self._requests = {key[4:]: {"turn": line.get("turn")}
                          for key, line in left.requests.items()}
        self.accepted = {m: {k: line.get(k) for k in ("attempt", "origin", "queued", "text")}
                         for m, line in left.messages.items()}
        self._usage_window = state.get("usage_window") or left.last_end.get("context")
        self._cost = state.get("cost") or left.last_end.get("cost")
