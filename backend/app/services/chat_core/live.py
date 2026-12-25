"""The half-written answer: what a turn that is still running has so far.

The writer keeps it beside the journal, in ``<session>.open.json``
(``docs/specs/chat-journal.md``, "The open state"), and replaces it as a whole.
It goes to the clients as it is and is never stored: every part has the key its
entry will have, and gives way to that entry.
"""
from __future__ import annotations

import json
import os
import re
import stat
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.services import chat_record
from app.services.chat_core.journal import _clean, _key_ok, _said, parse_ts
from app.services.open_below import open_below

MAX_BYTES = 16 * 1024 * 1024
_TURN = re.compile(r"\A(?:e|tool):([^:]+):.+\Z", re.S)


@dataclass(frozen=True)
class OpenFile:
    """Where one session's open state lies, and what makes its words fit to be
    shown (``ingest.Source.prepare``)."""

    path: Path
    prepare: Callable[[dict[str, Any]], dict[str, Any]]
    root: Path | None = None


@dataclass(frozen=True)
class Snapshot:
    #: The journal's last line when this was written: with an ingester that has
    #: read less, an entry can be on its way that this no longer holds.
    n: int
    parts: list[dict[str, Any]]


def stamp(source: OpenFile) -> tuple[int, int, int] | None:
    """Changes with every new open state; ``None`` = there is none."""
    try:
        st = os.lstat(source.path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return st.st_ino, st.st_size, st.st_mtime_ns


def read(source: OpenFile, max_bytes: int = MAX_BYTES) -> Snapshot | None:
    """The open turns' texts and running steps, oldest first. ``max_bytes``:
    a file larger than that is read as nothing."""
    try:
        with open_below(source.root or source.path.parent, source.path) as fh:
            st = os.fstat(fh.fileno())
            if st.st_size > max_bytes:
                return None
            found = _clean(json.loads(fh.read(max_bytes)))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(found, dict) or found.get("format") != 1:
        return None
    parts: list[dict[str, Any]] = []
    for name in ("prompt", "own"):
        turn = found.get(name)
        if not isinstance(turn, dict):
            continue
        _add(parts, source, "message", turn.get("text"), {"role": "assistant"})
        _add(parts, source, "thinking", turn.get("thought"), {})
        _add_writing(parts, source, turn.get("writing"))
        for step in (turn.get("tools") if isinstance(turn.get("tools"), dict) else {}).values():
            _add(parts, source, "tool", step, None)
    n = found.get("n")
    parts.sort(key=lambda p: p["ts"])
    return Snapshot(n if isinstance(n, int) else 0, parts)


def _add(parts: list[dict[str, Any]], source: OpenFile, kind: str, part: Any, more: dict[str, Any] | None) -> None:
    if not isinstance(part, dict) or not _key_ok("entry", part.get("key")):
        return
    data = part.get("data") if more is None else {**more, "text": part.get("text")}
    if not isinstance(data, dict) or more is not None and not data["text"]:
        return
    ts, turn = _time(part.get("ts")), _TURN.match(part["key"])
    line = source.prepare({"type": "entry", "key": part["key"], "kind": kind, "data": data})
    event = chat_record.capped_payload(_said(kind, line["data"]))
    parts.append({"key": part["key"], "turn": turn.group(1) if turn else None, "ts": ts, "event": {**event, "ts": ts}})


#: So much of a path every frame carries.
_PATH = 1000


def _add_writing(parts: list[dict[str, Any]], source: OpenFile, part: Any) -> None:
    """A step whose input the model is still writing: how much there is, never
    what. ``writing`` is a word of this frame only, no entry has it."""
    if not isinstance(part, dict) or not _key_ok("entry", part.get("key")):
        return
    chars, path = part.get("chars"), part.get("path")
    if not isinstance(chars, int) or isinstance(chars, bool) or not 0 <= chars < 10 ** 9:
        return
    ts, turn = _time(part.get("ts")), _TURN.match(part["key"])
    line = source.prepare({"type": "entry", "key": part["key"], "kind": "tool", "data": {
        "status": "running", "name": part.get("tool"), "input": {"path": path[:_PATH]} if isinstance(path, str) and path else None}})
    said = _said("tool", line["data"])
    parts.append({"key": part["key"], "turn": turn.group(1) if turn else None, "ts": ts, "event": {
        "kind": "tool", "status": "writing", "name": said.get("name"), "input": said.get("input"), "chars": chars, "ts": ts}})


def _time(value: Any) -> str:
    """The writer keeps places as milliseconds or as text."""
    if isinstance(value, int) and not isinstance(value, bool) and 0 < value < 10**14:
        return datetime.fromtimestamp(value / 1000, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    return value if parse_ts(value) else ""
