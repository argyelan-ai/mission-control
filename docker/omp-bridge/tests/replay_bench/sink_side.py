"""TODAY's side: the chat daemon's own event sink, driven the way the daemon
drives it (acp_chat `_run_turn`, `_on_update`, `_on_permission`,
`_on_elicitation`), read back through the backend's real history reader.

  ops -> ACPEventMapper -> ChatEventSink (a real transcript file)
      -> read_history (the reader the chat view uses) -> normalised ReaderView

Not covered, on purpose: the live preview channel (growing text snapshots,
live tool output). It is a separate file that never enters the transcript and
a reader that comes later never sees it; the new journal sends such states as
events without a number, a different thing to compare.
"""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Optional
from unittest import mock

HERE = Path(__file__).resolve().parent
BRIDGE = HERE.parent.parent
BACKEND = BRIDGE.parent.parent / "backend"
for _p in (str(BRIDGE), str(BACKEND)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import acp_chat  # noqa: E402
import acp_chat_events  # noqa: E402
from app.services import omp_chat, transcript_adapters  # noqa: E402
from app.services.transcript_chat import read_history  # noqa: E402

from .model import Op, ReaderView, Scenario  # noqa: E402

SESSION_ID = "replay-bench-session"
#: Keys that differ run to run and say nothing about what a reader sees.
_VOLATILE = {"uuid", "ts", "timestamp", "durationMs", "id"}


def _strip(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _strip(v) for k, v in value.items() if k not in _VOLATILE}
    if isinstance(value, list):
        return [_strip(v) for v in value]
    return value


class TodaySide:
    name = "today"
    #: Promises nothing: an update delivered twice is mapped twice, a restart
    #: forgets the open text, and the first "done" of a step is final.
    claims: frozenset = frozenset()

    def __init__(self, workdir: Path, scenario: Scenario):
        self._root = Path(workdir) / "omp-sessions" / "--workspace--"
        self._root.mkdir(parents=True, exist_ok=True)
        self._tool_names = dict(scenario.tool_names)
        self._sink = acp_chat_events.ChatEventSink(self._root, SESSION_ID)
        self._path: Optional[Path] = self._sink.path
        self._starts = 0
        self._new_process_state()

    # ---- the daemon's in-memory state; lost on restart --------------------
    def _new_process_state(self) -> None:
        self._mapper = acp_chat_events.ACPEventMapper()
        # As the daemon: a new process never gives out an entry id again (the
        # reader drops a second line with the same id).
        self._mapper.seq = self._starts << 20
        self._starts += 1
        self._mapper.tool_name_resolver = self._tool_names.get
        self._mapper.set_session_id(SESSION_ID)
        self._full_text: list[str] = []

    def restart(self) -> None:
        self._new_process_state()
        if self._path is not None:
            self._sink = acp_chat_events.ChatEventSink.appending(self._path, SESSION_ID)

    # ---- ops --------------------------------------------------------------
    def _emit(self, entries: list[dict]) -> None:
        if entries:
            self._sink.write(acp_chat_events.ACPEventMapper.dump(
                entries, media_writer=self._sink.write_media))

    def apply(self, op: Op) -> None:
        m, p = self._mapper, op.payload
        if op.kind == "user":
            m.begin_turn()
            self._full_text = []
            if p.get("text") is not None:
                self._emit(m.map_user_prompt(p["text"]))
        elif op.kind == "update":
            update = p.get("update") or {}
            if update.get("sessionUpdate") == "agent_message_chunk":
                content = update.get("content") or {}
                if content.get("type") == "text":
                    self._full_text.append(content.get("text") or "")
            for entry in m.map_update(p, stream=True):
                # Previews and live tool output go to the preview channel,
                # never into the transcript (see the module docstring).
                if not acp_chat_events.is_volatile(entry):
                    self._emit([entry])
        elif op.kind == "permission":
            self._emit(m.map_permission_request(p, auto_approved=False))
        elif op.kind == "permission_outcome":
            self._emit(m.map_permission_outcome(p["params"], p["choice"], auto_approved=False))
        elif op.kind == "elicitation":
            schema = acp_chat.clean_schema(p.get("schema")) if p.get("mode", "form") == "form" else None
            if schema is not None:
                message = str(p.get("message") or "").strip()
                self._emit(m.map_elicitation(
                    p["id"], message, schema,
                    plan_approval=acp_chat.is_plan_approval(message, schema)))
        elif op.kind == "elicitation_result":
            self._emit(m.map_elicitation_result(p["id"], p["status"], p.get("content")))
        elif op.kind == "turn_end":
            m.set_prompt_usage(p.get("usage"))
            self._emit(m.map_final_assistant_message(
                "".join(self._full_text),
                stop_reason=acp_chat._turn_end_reason(str(p.get("stopReason") or ""))))
        elif op.kind == "turn_error":
            self._emit(m.flush_on_abort())
            self._emit(m.map_final_assistant_message("", stop_reason="error"))
            self._emit(m.map_chat_error("rpc_error", p.get("message", "")))
        elif op.kind == "process_gone":
            # The next daemon's card (acp_chat `_report_interrupted_turn`).
            self.restart()
            self._emit(self._mapper.map_chat_error(
                acp_chat.TURN_INTERRUPTED, "turn unknown", acp_chat._TURN_INTERRUPTED_NEUTRAL_TEXT))
        # "report": today's side never learns of it. "cancel": the wire request has no line of its own; the turn_end
        # that follows ("cancelled") is what the transcript records.

    # ---- the reader -------------------------------------------------------
    def view(self) -> ReaderView:
        if self._path is None:
            return ReaderView(entries=[], turn_state="idle")
        agent = type("Agent", (), {})()
        agent.slug, agent.agent_runtime, agent.harness, agent.sealed = "bench", "cli-bridge", "omp", False
        adapter = transcript_adapters.adapter_for(agent)
        with mock.patch.object(omp_chat, "resolve_transcript_dir", lambda a: self._root.parent):
            history = read_history(self._path, adapter, limit=100_000)
        entries = [self._reader_state(_strip(ev)) for ev in history["events"]]
        ended = omp_chat.transcript_suggests_turn_ended(self._path)
        return ReaderView(entries=entries, turn_state="idle" if ended else "working")

    @staticmethod
    def _reader_state(entry: dict[str, Any]) -> dict[str, Any]:
        """The chat view shows a step as running while it has no result
        (frontend-v2 `helpers.ts`: `ev.result === null` is "working"); the
        history event itself says "done" from the start. The reader's picture
        is what counts."""
        if entry.get("kind") == "tool":
            if entry.get("result") is None:
                entry["status"] = "running"
            elif entry.get("status") in ("failed", "error"):
                entry["status"] = "error"
            else:
                entry["status"] = "done"
        return entry

    def close(self) -> None:
        pass
