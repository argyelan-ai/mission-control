"""What omp itself wrote down about a session: the third count of the chat
comparison (``chat_core.compare``).

Deliberately a second, dumb reader of omp's file and not
``omp_chat.OmpLineParser``: today's record and the chat core both get their
lines from the ACP receiver, and what is lost there is missing on both sides.
Only a count that shares no code with either can see it. So this one knows
nothing about display; what it does not know it says (``other``) instead of
passing over it.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

#: Lines about the session, not of the conversation.
_NOT_SAID = frozenset({
    "session", "title", "title_change", "model_change", "thinking_level_change", "service_tier_change",
})
#: Notes to the model and bookkeeping: decided not to be shown in a chat, so
#: they are counted and never passed over in silence.
_LEFT_OUT = frozenset({"model_usage", "ttsr_injection", "custom"})
#: Messages omp puts in for the model only.
_HIDDEN_ROLES = frozenset({"developer", "custom"})
_SPOKEN = {"text": "text", "thinking": "thinking"}


def own_session_file(root: Path, native: str) -> Path | None:
    """omp's own file of the session, never MC's copy in ``.mc/``."""
    if not re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", native):
        return None
    found = [p for p in root.glob("*/*.jsonl") if p.stem.endswith(f"_{native}") and p.is_file() and not p.is_symlink()]
    return max(found, key=lambda p: p.stat().st_size, default=None)


def own_record(root: Path, native: str) -> list[dict[str, Any]] | None:
    """Everything said and done, in omp's order: ``{kind, id, at, …}`` with
    ``kind`` = ``operator`` · ``agent`` · ``thought`` · ``step`` ·
    ``compaction`` · ``report`` (words omp put in by itself) · ``failed`` (a
    try of the model that brought nothing) · ``left out`` (``what``: a line
    that a chat does not show, by decision) · ``other`` (``what``: a sort of
    line this reader does not know, or one that is no JSON). ``None``: there
    is no such file."""
    path = own_session_file(root, native)
    if path is None:
        return None
    out: list[dict[str, Any]] = []
    steps: dict[str, dict[str, Any]] = {}
    with open(path, "rb") as fh:
        for raw in fh:
            if not raw.endswith(b"\n"):
                break  # omp is still writing it
            try:
                line = json.loads(raw)
            except ValueError:
                line = None
            if not isinstance(line, dict):
                out.append({"kind": "other", "id": None, "at": None, "what": "damaged line"})
            else:
                _line(line, out, steps)
    return out


def _line(line: dict[str, Any], out: list[dict[str, Any]], steps: dict[str, dict[str, Any]]) -> None:
    kind, base = line.get("type"), {"id": line.get("id"), "at": line.get("timestamp")}
    if kind == "message" and isinstance(line.get("message"), dict):
        _message(line["message"], base, out, steps)
    elif kind == "custom_message":
        hidden = line.get("display") is False
        if not hidden and line.get("attribution") == "user":
            base["by_operator"] = True  # a skill he called stands where his message would be
        out.append({**base, "kind": "left out", "what": "hidden message"} if hidden else
                   {**base, "kind": "report", "what": str(line.get("customType")), "text": _text(line.get("content"))})
    elif kind == "branch_summary" and isinstance(line.get("summary"), str) and line["summary"].strip():
        out.append({**base, "kind": "report", "what": kind, "text": line["summary"]})
    elif kind == "branch_summary" or kind in _LEFT_OUT:
        out.append({**base, "kind": "left out", "what": kind})
    elif kind == "compaction":
        out.append({**base, "kind": "compaction", "text": ""})
    elif kind not in _NOT_SAID:
        out.append({**base, "kind": "other", "what": str(kind)[:40]})


def _message(said: dict[str, Any], base: dict[str, Any], out: list, steps: dict[str, dict[str, Any]]) -> None:
    role, content = said.get("role"), said.get("content")
    if role in _HIDDEN_ROLES:
        out.append({**base, "kind": "left out", "what": f"{role} message"})
        return
    if role == "fileMention":
        # Name and length only: what is in the file is nobody's words.
        files = [f for f in said.get("files") or [] if isinstance(f, dict)]
        out.append({**base, "kind": "report", "what": role, "text": "\n".join(
            str(f.get("path")).rsplit("/", 1)[-1] + (f" ({f['lineCount']})" if isinstance(f.get("lineCount"), int) else "")
            for f in files)})
        return
    if role == "user":
        out.append({**base, "kind": "operator", "text": _text(content)})
    elif role == "toolResult":
        step = steps.get(said.get("toolCallId"))
        if step is None:
            out.append({**base, "kind": "other", "what": "result without a step"})
        else:
            blocks = content if isinstance(content, list) else []
            step.update(result=_text(content), failed=said.get("isError") is True, ended_at=base["at"],
                        images=sum(isinstance(b, dict) and b.get("type") == "image" for b in blocks))
    elif role == "assistant":
        before = len(out)
        for block in content if isinstance(content, list) else [{"type": "text", "text": content}]:
            _block(block if isinstance(block, dict) else {}, base, out, steps)
        if len(out) == before:
            out.append({**base, "kind": "failed", "what": str(said.get("stopReason"))[:40]})
    else:
        out.append({**base, "kind": "other", "what": str(role)[:40]})


def _block(block: dict[str, Any], base: dict[str, Any], out: list, steps: dict[str, dict[str, Any]]) -> None:
    kind = block.get("type")
    if kind in _SPOKEN:
        text = block.get(_SPOKEN[kind])
        if isinstance(text, str) and text.strip():
            out.append({**base, "kind": "agent" if kind == "text" else "thought", "text": text})
    elif kind == "toolCall":
        step = {**base, "kind": "step", "call": str(block.get("id")), "name": block.get("name"),
                "input": block.get("arguments"), "result": None, "failed": None, "images": 0, "ended_at": None}
        steps[step["call"]] = step
        out.append(step)
    elif kind != "redactedThinking":
        out.append({**base, "kind": "other", "what": f"block {kind}"[:40]})


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    blocks = content if isinstance(content, list) else []
    return "\n".join(b["text"] for b in blocks if isinstance(b, dict) and isinstance(b.get("text"), str))


def todays_state(root: Path, chat_id: str | None) -> dict[str, Any] | None:
    """What today's surfaces take a chat's state from, in neutral words: the
    chat daemon's state file. ``chat_id``: a further chat, ``None`` = the
    agent's own."""
    from app.services import omp_chat

    path = omp_chat.further_chat_state_file(root, chat_id) if chat_id else omp_chat.chat_state_file(root)
    try:
        said = json.loads(path.read_text(encoding="utf-8")) if path else None
    except (OSError, ValueError):
        return None
    if not isinstance(said, dict):
        return None
    options = {
        o.get("category"): o.get("currentValue")
        for o in said.get("configOptions") or [] if isinstance(o, dict)
    }
    context, stop = said.get("context") or {}, said.get("lastStop") or {}
    return {
        "session": said.get("sessionId"), "busy": said.get("busy") is True,
        "queue": len(said.get("queue") or []), "questions": len(said.get("elicitations") or []),
        "model": options.get("model"), "effort": options.get("thought_level"), "mode": options.get("mode"),
        "used": context.get("used"), "size": context.get("size"), "lastStop": stop.get("outcome"),
    }
