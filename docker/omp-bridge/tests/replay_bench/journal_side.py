"""The new side: the chat journal (ADR-117 §6), driven the way the daemon
drives it, read back the way docs/specs/chat-journal.md tells a reader to.

  ops -> JournalMapper -> ChatJournal (a real file) -> entries by (ts, n)
      -> today's transcript lines -> read_history -> normalised ReaderView

The way back through today's line format is there for the comparison only:
both sides then go through the same reader, so a difference is one of
content and order, never of rendering.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Optional

from .model import Op, ReaderView, Scenario
from .sink_side import SESSION_ID, TodaySide

import acp_chat  # noqa: E402  (sink_side put the bridge on the path)
import acp_chat_events  # noqa: E402
import acp_journal_mapper  # noqa: E402
import chat_journal  # noqa: E402

_T0 = 1_797_940_000_000
_REASONS = {"end_turn": "completed", "cancelled": "cancelled"}
#: The turn's end as today's last line says it.
_STOP = {"completed": "stop", "cancelled": "aborted", "error": "error", "interrupted": "aborted"}


class JournalSide:
    name = "journal"
    #: Not "dedups": the wire delivers once and gives a chunk no number, so
    #: "ha" twice is "haha". A repeated LINE of the journal is the reader's
    #: to skip (`n`), a repeated step is the same key.
    claims = frozenset({"survives_restart", "last_state_counts", "keeps_every_text"})

    def __init__(self, workdir: Path, scenario: Scenario):
        self._root = Path(workdir) / "omp-sessions" / "--workspace--"
        self._root.mkdir(parents=True, exist_ok=True)
        self._folder = chat_journal.journal_dir(self._root)
        self._now = _T0
        self._held: list[Op] = []
        self._runs: set = set()
        self._once: set = set()
        self._over: set = set()
        self._requests: dict[Any, str] = {}
        # Prompts sent while the turn before them still gets its end in the
        # recording; in the others that end was cut out of the recording.
        kinds = [op.kind for op in scenario.ops]
        self._overlaps = {op.op_id for i, op in enumerate(scenario.ops) if op.kind == "user"
                          and sum(k.startswith("turn_e") for k in kinds[i:]) > kinds[i:].count("user")}
        self._start()
        self._map.opened(via="none", copy=None)

    def _start(self) -> None:
        journal = chat_journal.ChatJournal(self._folder, SESSION_ID, clock=lambda: self._now)
        self._map = acp_journal_mapper.JournalMapper(
            journal, media=lambda name, data: True, open_interval_ms=0)

    def restart(self) -> None:
        """Memory gone, files stay. The daemon would close the open turn here
        (tests/test_acp_chat_journal.py); the bench goes on delivering, which
        needs the same reading back."""
        self._start()
        self._map.restore()
        if not self._map.busy():
            # The reports of a process end with it; the bench goes on with
            # those of a turn that is over.
            self._over |= self._runs

    def apply(self, op: Op) -> None:
        self._now += 5
        m, p = self._map, op.payload
        if op.kind in ("user", "turn_end", "turn_error", "process_gone"):
            # Never twice in the daemon: a prompt with a known id is not run
            # again (acp_chat_delivery), an answer is taken from the wire
            # once (acp_client pops its request).
            if op.op_id in self._once:
                return
            self._once.add(op.op_id)
        if op.kind == "user":
            if m.prompt is not None and op.op_id in self._overlaps:
                self._held.append(op)  # the daemon's queue: one prompt at a time
            else:
                m.turn_started(p.get("text"))
        elif op.kind == "update":
            m.update(p)
        elif op.kind == "report":
            self._runs.add(p.get("run"))
            if p.get("role") == "custom":
                self._over.discard(p.get("run"))  # it goes on with something new
            if p.get("run") in self._over:
                return
            m.report({**p, "session": SESSION_ID if p.get("session") == "chat" else "sub-agent"})
        elif op.kind == "permission":
            self._requests[(p.get("toolCall") or {}).get("toolCallId")] = m.permission_opened(p, auto=False)
        elif op.kind == "permission_outcome":
            call = (p["params"].get("toolCall") or {}).get("toolCallId")
            m.request_closed(self._requests.get(call, ""), "answered", answer=p["choice"])
        elif op.kind == "elicitation":
            schema = acp_chat.clean_schema(p.get("schema")) if p.get("mode", "form") == "form" else None
            if schema is not None:
                message = str(p.get("message") or "").strip()
                m.question_opened(p["id"], message, schema, acp_chat.is_plan_approval(message, schema))
        elif op.kind == "elicitation_result":
            m.request_closed(p["id"], p["status"], answer=p.get("content"))
        elif op.kind == "process_gone":
            self.restart()
            self._map.interrupt("next_start")
            self._map.error(acp_chat.TURN_INTERRUPTED, acp_chat._TURN_INTERRUPTED_NEUTRAL_TEXT, "turn unknown")
        elif op.kind in ("turn_end", "turn_error"):
            m.prompt_answered()
            m.reply_done()
            if op.kind == "turn_error":
                m.error("rpc_error", p.get("message", ""), p.get("message", ""))
                m.turn_ended("error", code="rpc_error")
            else:
                stop = str(p.get("stopReason") or "")
                m.turn_ended(_REASONS.get(stop, "error"), stop_reason=stop, usage=p.get("usage"))
            if self._held:
                held = self._held.pop(0)
                self._once.discard(held.op_id)
                self.apply(held)

    def end(self) -> None:
        self._map.interrupt("adapter")

    def lines(self) -> list[dict]:
        return list(chat_journal.read_lines(self._map.journal.path))

    def view(self) -> ReaderView:
        lines = self.lines()
        assert [line["n"] for line in lines] == list(range(1, len(lines) + 1)), "n has a hole"
        open_turns = {line["turn"] for line in lines if line["type"] == "turn_started"} \
            - {line["turn"] for line in lines if line["type"] == "turn_ended"}
        ended = any(line["type"] == "turn_ended" for line in lines)
        path = self._root / f"view_{SESSION_ID}.jsonl"
        path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in as_transcript(lines)),
                        encoding="utf-8")
        today = TodaySide.__new__(TodaySide)
        today._root, today._path = self._root, path
        entries = today.view().entries
        return ReaderView(entries, "working" if open_turns or not ended else "idle")

    def close(self) -> None:
        self._map.journal.close()


def as_transcript(lines: list[dict]) -> list[dict]:
    """The journal as today's transcript would tell it. The reading rules:
    the last line of a key counts, its place is the ``ts`` of the first, and
    the order is ``(ts, n)``."""
    items: dict[str, dict] = {}
    for line in lines:
        if line["type"] in ("entry", "request_opened", "request_closed", "turn_ended"):
            key = line.get("key") or f"turn:{line['turn']}"
            if line["type"] == "request_closed":
                key += ":closed"
            first = items.get(key, line)
            items[key] = {**line, "ts": first["ts"], "n": first["n"]}
    out: list[dict] = [{"type": "session", "version": 3, "id": SESSION_ID, "bridge": "acp",
                        "timestamp": chat_journal.iso(_T0), "cwd": ""}]
    opened = {i["key"]: i["data"] for i in items.values() if i["type"] == "request_opened"}
    for item in sorted(items.values(), key=lambda i: (i["ts"], i["n"])):
        for body in _rows(item, opened):
            out.append({"id": f"j{len(out):06d}", "parentId": None, "timestamp": item["ts"], **body})
    return out


def _message(content: list, **more: Any) -> dict:
    return {"type": "message", "message": {"role": "assistant", "content": content, "model": None, **more}}


def _card(custom: str, text: str, data: Optional[dict] = None) -> dict:
    return {"type": "custom_message", "customType": custom, "content": text, "display": True,
            "attribution": "agent", **({"data": data} if data is not None else {})}


def _rows(item: dict, opened: dict) -> list[dict]:
    data = item.get("data") or {}
    if item["type"] == "turn_ended":
        usage, window = item.get("usage") or {}, item.get("context") or {}
        if not usage and not window:
            return []
        block = {"input": usage.get("input", 0), "cacheRead": usage.get("cache_read", 0),
                 "cacheWrite": usage.get("cache_write", 0), "output": usage.get("output", 0),
                 "contextWindow": window.get("size"), "usedTokens": window.get("used")}
        if item.get("cost"):
            block["sessionCost"] = item["cost"]
        return [_message([], stopReason=_STOP[item["reason"]], usage=block)]
    if item["type"] == "request_opened":
        if item["request"] == "question":
            return [_card("acp-elicitation", data["message"] or "?", {
                "elicitationId": item["key"][4:], "message": data["message"], "schema": data["schema"],
                "planApproval": data["plan_approval"], **({"planCut": True} if data.get("plan_cut") else {})})]
        names = [str(c.get("name") or c.get("id") or "") for c in data["choices"]]
        return [_card("acp-permission", f"Freigabe-Anfrage ({data['tool_kind'] or 'tool'}): "
                      f"{data['title']} [{' | '.join(n for n in names if n)}]")]
    if item["type"] == "request_closed":
        request = opened[item["key"]]
        if "schema" in request:
            return [{"type": "custom", "customType": "acp-elicitation-result", "data": {
                "elicitationId": item["key"][4:], "status": item["status"],
                **({"content": item["answer"]} if item["answer"] else {})}}]
        said = item["answer"] if item["status"] == "answered" else item["status"]
        return [_card("acp-permission-decision", f"Freigabe entschieden: {said} — {request['title']}")]
    kind = item["kind"]
    if kind == "message" and data["role"] == "user":
        return [{"type": "message", "message": {
            "role": "user", "content": [{"type": "text", "text": data["text"]}], "attribution": "user"}}]
    if kind == "message":
        return [_message([{"type": "text", "text": data["text"]}])]
    if kind == "thinking":
        return [_message([{"type": "thinking", "thinking": acp_chat_events._keep_thought(data["text"]),
                           **({"durationMs": data["duration_ms"]} if "duration_ms" in data else {})}])]
    if kind == "plan":
        return [{"type": "custom", "customType": "acp-plan", "data": {"entries": data["items"]}}]
    if kind in ("error", "notice"):
        return [_card(f"chat_{kind}", data["text"], {"code": data["code"], **data["data"]})]
    assert kind == "tool", kind
    block = {"type": "toolCall", "id": data["call"], "name": data["name"],
             "arguments": {"i": data["title"], **data["input"]},
             **({"locations": data["locations"]} if data["locations"] else {})}
    rows = [_message([block])]
    if data["status"] != "running":
        text = data["result"] or ""
        rows.append({"type": "message", "message": {
            "role": "toolResult", "toolCallId": data["call"], "toolName": data["name"],
            "content": [{"type": "text", "text": acp_chat_events._trunc(text)}],
            "isError": data["status"] == "failed",
            "details": {"title": data["title"], "status": data["status"],
                        **{k: data[k] for k in ("diffs", "locations") if data.get(k)}}}})
    return rows
