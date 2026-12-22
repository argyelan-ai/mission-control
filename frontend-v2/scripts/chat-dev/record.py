#!/usr/bin/env python3
"""Recorded ACP conversations -> chats as a client gets them.

    python3 scripts/chat-dev/record.py          (from frontend-v2/)

Plays every recording of the replay bench through the real way: the journal
writer (`JournalSide`: ACP -> journal file) and the ingester's reader and fold
(`chat_core/journal.py`: journal lines -> entries, `docs/specs/chat-entries.md`).
After every step it writes down what changed: `{"entry": …}`, and
`{"live": {"parts": […]}}` for the half-written answer, from the journal's open
state. Needs the backend's Python packages; no database, no network.

Output: `src/lib/chatCore/__fixtures__/recorded/<name>.json` =
{"name", "frames": [...]}, one frame per line. Ids are made from the keys, times
come from the bench's clock, so a second run changes nothing.
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[3]
BRIDGE = ROOT / "docker/omp-bridge"
OUT = Path(__file__).resolve().parents[2] / "src/lib/chatCore/__fixtures__/recorded"
sys.path[:0] = [str(BRIDGE / "tests"), str(ROOT / "backend")]

from replay_bench.journal_side import JournalSide  # noqa: E402
from replay_bench.recording import discover, load_recording  # noqa: E402
import acp_journal_mapper  # noqa: E402
from app.services.chat_core.journal import Entry, Fold, Position, _said, keys_of, read_piece  # noqa: E402


def _steady_ids(name: str) -> None:
    count = iter(range(1, 10_000))
    acp_journal_mapper.uuid = SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=uuid.uuid5(uuid.NAMESPACE_URL, f"{name}-{next(count)}").hex))


def _parts(path: Path) -> list[dict]:
    """The open state as `live` parts (`docs/specs/chat-entries.md`)."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except OSError:
        return []
    parts = []
    for name in ("prompt", "own"):
        turn = found.get(name) or {}
        for kind, part, more in (("message", turn.get("text"), {"role": "assistant"}), ("thinking", turn.get("thought"), {})):
            if part and part.get("text"):
                parts.append((part, _said(kind, {**more, "text": part["text"]})))
        parts += [(step, _said("tool", step["data"])) for step in (turn.get("tools") or {}).values()]
    return [
        {"key": part["key"], "turn": re.match(r"(?:e|tool):([^:]+):", part["key"]).group(1), "ts": datetime.fromtimestamp(part["ts"] / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"), "event": event}
        for part, event in parts
    ]


def convert(path: Path) -> dict:
    scenario = load_recording(path)
    _steady_ids(scenario.name)
    side = JournalSide(Path(tempfile.mkdtemp()), scenario)
    journal = side._map.journal.path
    stored: dict[str, Entry] = {}
    seqs: dict[str, int] = {}
    frames: list[dict] = []
    place, sent = Position(), []

    def look() -> None:
        nonlocal place, sent
        while (piece := read_piece(journal, place, session="recorded")) is not None:
            place = piece.end
            last = max((e.ts for e in stored.values()), default=None)
            fold = Fold({k: stored[k] for k in sorted(keys_of(piece.items)) if k in stored}, last_ts=last,
                        now=datetime(2026, 1, 5, tzinfo=timezone.utc))
            for item in piece.items:
                fold.apply(item)
            for key, entry in fold.changed().items():
                entry.changed = False
                stored[key] = entry
                frames.append({"entry": {
                    "id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{scenario.name}/{key}")), "key": key,
                    "rev": sum("entry" in f for f in frames) + 1, "seq": seqs.setdefault(key, len(seqs) + 1),
                    "ts": entry.ts.isoformat(timespec="microseconds"), "sessionId": "recorded",
                    "turn": entry.turn, "nativeRef": entry.native_ref, "event": entry.payload,
                }})
            if not piece.more:
                break
        parts = _parts(journal.with_name(journal.stem + ".open.json"))
        if parts != sent:
            sent = parts
            frames.append({"live": {"parts": parts}})

    for op in scenario.ops:
        side.apply(op)
        look()
    side.end()
    look()
    side.close()
    return {"name": scenario.name, "frames": frames}


#: A long answer grows in hundreds of steps, each with its whole text.
MAX_LIVE = 25


def _thinned(frames: list[dict]) -> list[dict]:
    live = [i for i, f in enumerate(frames) if "live" in f]
    if len(live) <= MAX_LIVE:
        return frames
    keep = {live[round(n * (len(live) - 1) / (MAX_LIVE - 1))] for n in range(MAX_LIVE)}
    return [f for i, f in enumerate(frames) if "entry" in f or i in keep or not f["live"]["parts"]]


def main() -> None:
    OUT.mkdir(parents=True, exist_ok=True)
    for old in OUT.glob("*.json"):
        old.unlink()
    for path in discover(BRIDGE / "rpc"):
        chat = convert(path)
        if not chat["frames"]:
            continue
        lines = ",\n".join(json.dumps(f, ensure_ascii=False) for f in _thinned(chat["frames"]))
        (OUT / f"{path.stem}.json").write_text(
            f'{{"name": {json.dumps(chat["name"])}, "frames": [\n{lines}\n]}}\n', encoding="utf-8")
        print(path.stem, len(chat["frames"]))


if __name__ == "__main__":
    main()
