#!/usr/bin/env python3
"""Recorded ACP conversations -> chats as the new read path sends them.

    python3 scripts/chat-dev/record.py ../docker/omp-bridge

Plays every recording through the replay bench's `TodaySide` (the chat daemon's
own event sink and the backend's own history reader, so the payloads are real)
and writes down after every op what changed, as the frames of
`GET /chat-record/chats/{id}/events`. What no backend sends yet is added the way
ADR-117 describes it: the turn entries, `turnId`, the operator's message id and
the "running" status of an open step. Needs the replay bench
(`docker/omp-bridge/tests/replay_bench`) and the backend's Python packages.

Output: `src/lib/chatCore/__fixtures__/recorded/<name>.json` = {"name",
"frames": [...]}, one frame per line: {"entry": {...}} or {"volatile": {...}}. Times are made up, one second per op.
"""
from __future__ import annotations

import json
import sys
import tempfile
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

BRIDGE = Path(sys.argv[1]).resolve()
OUT = Path(__file__).resolve().parents[2] / "src/lib/chatCore/__fixtures__/recorded"
sys.path.insert(0, str(BRIDGE / "tests"))

from replay_bench.expected import last_state_per_tool  # noqa: E402
from replay_bench.recording import discover, load_recording  # noqa: E402
from replay_bench.sink_side import TodaySide  # noqa: E402
import acp_chat_events  # noqa: E402
from app.services.transcript_chat import preview_event  # noqa: E402

START = datetime(2026, 1, 5, 9, 0, tzinfo=timezone.utc)
END_REASON = {"end_turn": "completed", "cancelled": "cancelled"}


def volatile_event(line: dict, ts: str) -> dict:
    """As the backend's preview reader does it (`transcript_chat`)."""
    data = line.get("data") if isinstance(line.get("data"), dict) else {}
    if line["customType"] == acp_chat_events.TOOL_OUTPUT_CUSTOM_TYPE:
        return {"kind": "tool_output", "uuid": None, "ts": ts, "toolUseId": data["toolCallId"], "text": line["content"]}
    # The clock of this run says nothing about the recording.
    return preview_event(line["content"], ts, {k: v for k, v in data.items() if k != "startedAt"})


def convert(path: Path) -> dict:
    scenario = load_recording(path)
    side = TodaySide(Path(tempfile.mkdtemp()), scenario)
    frames: list[dict] = []
    held: dict[str, dict] = {}
    volatile: list[dict] = []
    rev = turns = 0
    turn: dict | None = None

    # The live channel never reaches the transcript: read it where it is made.
    real = side._mapper.map_update

    def tapped(params, **kw):
        out = real(params, **kw)
        volatile.extend(e for e in out if acp_chat_events.is_volatile(e))
        return out

    side._mapper.map_update = tapped

    def put(key: str, ts: str, event: dict) -> None:
        nonlocal rev
        old = held.get(key)
        if old and old["event"] == event:
            return
        rev += 1
        entry = {
            "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{scenario.name}/{key}")),
            "rev": rev,
            "seq": old["seq"] if old else len(held) + 1,
            "ts": old["ts"] if old else ts,
            "sessionId": "recorded",
            "turnId": old["turnId"] if old else turn and turn["turnId"],
            "event": event,
        }
        held[key] = entry
        frames.append({"entry": entry})

    def changes(ts: str, ops: list) -> None:
        wire = last_state_per_tool(ops)
        for n, ev in enumerate(side.view().entries):
            key = f"{n}"
            if ev["kind"] == "message" and ev.get("role") == "user" and not ev.get("source"):
                continue  # stored under its message id before the turn began
            # Today's sink keeps the first "done"; the last state counts (ADR-117 §6.1).
            if ev["kind"] == "tool" and wire.get(ev.get("toolUseId")) in ("running", "ended"):
                ev = {**ev, "status": "running"}
            put(key, ts, {**ev, "ts": held[key]["event"]["ts"] if key in held else ts})

    for i, op in enumerate(scenario.ops):
        ts = (START + timedelta(seconds=i)).isoformat(timespec="microseconds")
        if op.kind == "user":
            if turn:
                put(f"turn:{turn['turnId']}", ts, {**turn, "status": "ended", "endedAt": ts, "reason": "interrupted"})
            turns += 1
            turn = {"kind": "turn", "turnId": f"t{turns}", "status": "running", "startedAt": ts,
                    "messageId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{scenario.name}/message/{turns}"))}
            if op.payload.get("text"):
                held_turn, turn = turn, None
                put(f"msg:{held_turn['messageId']}", ts, {"kind": "message", "role": "user", "text": op.payload["text"], "ts": ts,
                                                          "model": None, "sidechain": False, "messageId": held_turn["messageId"],
                                                          "delivery": {"state": "handed_over", "attempt": 1}})
                turn = held_turn
            put(f"turn:{turn['turnId']}", ts, turn)
        volatile.clear()
        side.apply(op)
        frames.extend({"volatile": volatile_event(v, ts)} for v in volatile)
        changes(ts, scenario.ops[: i + 1])
        if op.kind in ("turn_end", "turn_error") and turn:
            reason = "error" if op.kind == "turn_error" else END_REASON.get(op.payload.get("stopReason"), "completed")
            put(f"turn:{turn['turnId']}", ts, {**turn, "status": "ended", "endedAt": ts, "reason": reason,
                                              "detail": op.payload.get("message")})
            turn = None
    side.close()
    return {"name": scenario.name, "frames": frames}


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for path in discover(BRIDGE / "rpc"):
        chat = convert(path)
        if not chat["frames"]:
            continue
        lines = ",\n".join(json.dumps(f, ensure_ascii=False) for f in chat["frames"])
        text = f'{{"name": {json.dumps(chat["name"])}, "frames": [\n{lines}\n]}}\n'
        (OUT / f"{path.stem}.json").write_text(text, encoding="utf-8")
        print(path.stem, len(chat["frames"]))


if __name__ == "__main__":
    main()
