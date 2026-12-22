"""Two reader views -> differences -> explained / unexplained."""
from __future__ import annotations

import difflib
import json
from typing import Any, Iterable

from .model import Difference, KnownDifference, ReaderView


def _canon(entry: dict[str, Any]) -> str:
    return json.dumps(entry, sort_keys=True, ensure_ascii=False)


def _kind(entry: dict[str, Any]) -> str:
    return str(entry.get("kind") or "?")


def _short(value: Any, limit: int = 90) -> str:
    text = json.dumps(value, ensure_ascii=False, sort_keys=True) if not isinstance(value, str) else value
    return text if len(text) <= limit else text[: limit - 1] + "..."


def diff_views(a: ReaderView, b: ReaderView) -> list[Difference]:
    """Entry by entry, in order. Entries are aligned by content first, so one
    missing step does not turn every later step into a difference."""
    out: list[Difference] = []
    ca, cb = [_canon(e) for e in a.entries], [_canon(e) for e in b.entries]
    matcher = difflib.SequenceMatcher(a=ca, b=cb, autojunk=False)
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            continue
        left, right = a.entries[i1:i2], b.entries[j1:j2]
        paired = min(len(left), len(right))
        for n in range(paired):
            ea, eb = left[n], right[n]
            if _kind(ea) != _kind(eb):
                out.append(Difference(f"{_kind(ea)}->{_kind(eb)}:kind",
                                      f"{_short(ea)} != {_short(eb)}", i1 + n))
                continue
            for key in sorted(set(ea) | set(eb)):
                if ea.get(key) != eb.get(key):
                    out.append(Difference(
                        f"{_kind(ea)}:{key}",
                        f"{_short(ea.get(key))} != {_short(eb.get(key))}", i1 + n))
        for e in left[paired:]:
            out.append(Difference(f"{_kind(e)}:missing", f"only in a: {_short(e)}", i1 + paired))
        for e in right[paired:]:
            out.append(Difference(f"{_kind(e)}:extra", f"only in b: {_short(e)}", j1 + paired))
    if a.turn_state != b.turn_state:
        out.append(Difference("turn_state", f"{a.turn_state} != {b.turn_state}"))
    return out


def explain(
    diffs: Iterable[Difference], recording: str, known: Iterable[KnownDifference]
) -> tuple[list[tuple[Difference, KnownDifference]], list[Difference]]:
    """Split into (explained, unexplained). A difference is explained only by
    a KnownDifference with its exact signature (and recording, when limited)."""
    explained, unexplained = [], []
    known = list(known)
    for d in diffs:
        hit = next((k for k in known if k.signature == d.signature
                    and (k.recordings is None or recording in k.recordings)), None)
        if hit is None:
            unexplained.append(d)
        else:
            explained.append((d, hit))
    return explained, unexplained
