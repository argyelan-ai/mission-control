"""One form for every value a place writes (ADR-117 §6; the table is in
``docs/specs/chat-entries.md``, "Every value has its form").

The words come from the place, and a client draws them as they are: a list
where it expects a text, or a word that is also the name of something in its
language, and the whole chat cannot be opened any more. So each field has one
check here, and what does not fit becomes the nearest harmless form **with its
words kept**. Nothing raw goes through, and nothing is dropped that somebody
could have read.

The checks are also the allowlist: a field that is not here is not stored.
"""
from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from datetime import datetime, timezone
from typing import Any

Check = Callable[[Any], Any]

TOOL_KINDS = ("read", "edit", "delete", "move", "search", "execute", "think", "fetch", "other")
#: What MC itself writes into a chat: a task, a reminder, the package of a
#: handoff. The chat daemon has the same list (``_MC_ORIGINS``); a test
#: compares the two.
OWN_ORIGINS = ("task", "nudge", "handoff")
#: Who can have written a message, as far as the chat's program can say.
ORIGINS = ("operator", *OWN_ORIGINS)

_NAME, _TITLE = 300, 4000
_MANY = 2000
_DEPTH = 12

# ── Signs that make a name read differently than it is ───────────────────

#: Direction changers, and signs nobody sees. The joiners (U+200C/D) stay:
#: scripts and emoji need them. So do tab and line feed. Beside the control and
#: direction signs: the tag signs (a whole sentence can be written in them), the
#: variation selectors, the fillers that stand for a letter and are none, the
#: grapheme joiner, Mongolian and Khmer signs without a shape, the braille blank,
#: annotation anchors and musical formatting. The view has the same list
#: (``frontend-v2/src/lib/chatCore/steps.ts``): ``docs/specs/hidden-signs.json``
#: holds both, and both tests read it.
_HIDDEN = re.compile(
    "[\x00-\x08\x0b-\x1f\x7f-\x9f\u00ad\u034f\u061c\u115f\u1160\u17b4\u17b5\u180b-\u180f\u200b\u200e\u200f"
    "\u2028-\u202e\u2060-\u206f\u2800\u3164\ufe00-\ufe0d\ufeff\uffa0\ufff9-\ufffc"
    "\U0001d173-\U0001d17a\U000e0000-\U000e007f\U000e0100-\U000e01ef]"
    # The two that make an emoji (or a text sign) stay after what takes them.
    "|(?<![#*0-9\u00a9\u00ae\u203c\u2049\u2122\u2139\u2194-\u2199\u21a9\u21aa\u231a\u231b\u2328\u23cf"
    "\u23e9-\u23f3\u23f8-\u23fa\u24c2\u25aa\u25ab\u25b6\u25c0\u25fb-\u25fe\u2600-\u27bf\u2934\u2935"
    "\u2b05-\u2b07\u2b1b\u2b1c\u2b50\u2b55\u3030\u303d\u3297\u3299\U0001f000-\U0001faff])[\ufe0e\ufe0f]"
)


def shown(text: str) -> str:
    """For names, paths, titles, commands and file contents: such a sign is
    written out (``⟨U+202E⟩``), so that ``invoice⟨U+202E⟩fdp.sh`` cannot pose
    as a document. What somebody *says* keeps its signs: Arabic and Hebrew
    need them."""
    return _HIDDEN.sub(lambda m: f"⟨U+{ord(m.group()):04X}⟩", text)


# ── Checks ───────────────────────────────────────────────────────────────


def said(value: Any) -> str | None:
    """Free text. ``None`` stays ``None``; anything else is written out."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, (list, dict)) and not value:
        return None
    return json.dumps(value, ensure_ascii=False, default=str)


def _name(limit: int) -> Check:
    def check(value: Any) -> str | None:
        text = said(value)
        return None if text is None else shown(text)[:limit]
    return check


name, title = _name(_NAME), _name(_TITLE)


def _title_decided_by(value: Any) -> str | None:
    """Of a permission: nobody allows what was cut without a sign."""
    text = said(value)
    if text is None or len(text := shown(text)) <= _TITLE:
        return text
    return text[:_TITLE - 1] + "…"


#: File contents and commands are not cut: a cut command is another command.
source = _name(10**9)


def needed(check: Check) -> Check:
    """A client reads it without asking: it is always a text."""
    return lambda value: check(value) or ""


def number(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        return value if math.isfinite(value) else None
    except OverflowError:  # an int beyond every float
        return None


def flag(value: Any) -> bool:
    return value is True


def one_of(*words: str, other: str | None) -> Check:
    return lambda value: value if isinstance(value, str) and value in words else other


def code(value: Any) -> str | None:
    """A word a client looks up in its own table. ``constructor`` is one that
    every such table seems to know."""
    fits = isinstance(value, str) and re.fullmatch(r"[a-z][a-z0-9_]{0,60}", value) and value != "constructor"
    return value if fits else None


def when(value: Any) -> str | None:
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        at = datetime.fromisoformat(value.replace("Z", "+00:00"))
        at.astimezone(timezone.utc)
    except (ValueError, OverflowError):
        return None
    return value


def path(value: Any) -> str | None:
    """A path, also one that comes as ``{"path": …}``."""
    if isinstance(value, dict) and isinstance(value.get("path"), str):
        value = value["path"]
    return title(value)


def listed(check: Check) -> Check:
    """A list; a single thing is a list of one. What is nothing goes."""
    def checked(value: Any) -> list[Any]:
        many = value if isinstance(value, list) else [] if value is None else [value]
        return [x for x in (check(v) for v in many[:_MANY]) if x is not None]
    return checked


def record(always: tuple[str, ...] = (), /, plain: str | None = None, **checks: Check) -> Check:
    """An object with these fields and no other; ``always``: also when the
    place left them out. ``plain``: the field that takes a value that is no
    object. ``None`` when nothing is left."""
    def checked(value: Any) -> dict[str, Any] | None:
        if not isinstance(value, dict):
            if plain is None or value is None:
                return None
            value = {plain: value}
        return {k: check(value.get(k)) for k, check in checks.items() if k in value or k in always} or None
    return checked


def _with(must: tuple[str, ...], check: Check) -> Check:
    """Without one of ``must`` it is none."""
    def checked(value: Any) -> Any:
        out = check(value)
        return out if out and all(out.get(k) is not None for k in must) else None
    return checked


def _numbers(value: Any) -> dict[str, Any] | None:
    known = {k: number(value.get(k)) for k in ("input", "output", "cache_read", "cache_write")} if isinstance(value, dict) else {}
    return {k: v for k, v in known.items() if v is not None} or None


def scalars(value: Any) -> dict[str, Any]:
    """Values for a sentence: texts, numbers and yes/no."""
    if not isinstance(value, dict):
        return {}
    return {name(k): v if isinstance(v, bool) else shown(v) if isinstance(v, str) else number(v)
            for k, v in list(value.items())[:50] if isinstance(v, (str, bool)) or number(v) is not None}


def free(value: Any, depth: int = 0) -> Any:
    """What is only shown in a detail view, whatever it is."""
    if depth > _DEPTH:
        return None
    if isinstance(value, dict):
        return {shown(str(k)): free(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [free(v, depth + 1) for v in value]
    return value if isinstance(value, bool) else shown(value) if isinstance(value, str) else number(value)


def details(value: Any) -> dict[str, Any] | None:
    return free(value) if isinstance(value, dict) else None if value is None else {"value": free(value)}


#: What a surface puts into one line of its own.
_ONE_LINE = frozenset({
    "command", "cmd", "path", "file", "file_path", "cwd", "url", "pattern", "query", "content", "description", "name",
})


def given(value: Any) -> dict[str, Any] | None:
    """What a step was given: its own fields, but a command is a text."""
    if value is None:
        return None
    if not isinstance(value, dict):
        return {"value": source(value)}
    return {shown(str(k)): source(v) if k in _ONE_LINE and isinstance(v, (list, dict)) else free(v) for k, v in value.items()}


def _sha256(value: Any) -> str | None:
    return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) else None


# ── A question's form ────────────────────────────────────────────────────

_PROPERTY = ("string", "boolean", "number", "integer", "array")


def _texts(value: Any) -> list[str]:
    return [shown(v)[:_NAME] for v in value if isinstance(v, str)][:50] if isinstance(value, list) else []


def _choices(value: Any) -> list[dict[str, str]]:
    out = []
    for one in (value if isinstance(value, list) else [])[:50]:
        if isinstance(one, dict) and isinstance(one.get("const"), str):
            # ``const`` goes back to the agent as it came.
            out.append({"const": one["const"], "title": name(one.get("title")) or shown(one["const"])[:_NAME],
                        **({"description": title(one["description"])} if isinstance(one.get("description"), str) else {}),
                        # A choice of the program itself, known by its words: a view can say it in its own.
                        **({"code": known} if (known := code(one.get("code"))) is not None else {})})
    return out


def _property(value: Any) -> dict[str, Any] | None:
    if not isinstance(value, dict) or value.get("type") not in _PROPERTY:
        return None
    out: dict[str, Any] = {"type": value["type"]}
    out |= {k: title(value[k]) for k in ("title", "description") if isinstance(value.get(k), str)}
    if isinstance(value.get("enum"), list):
        out["enum"] = [v for v in value["enum"] if isinstance(v, str)][:50]
    if value.get("oneOf") is not None:
        out["oneOf"] = _choices(value["oneOf"])
    if isinstance(value.get("default"), (str, bool)):
        out["default"] = value["default"]
    if value["type"] == "array":
        items = value.get("items") if isinstance(value.get("items"), dict) else {}
        out["items"] = {"anyOf": _choices(items.get("anyOf") or items.get("oneOf"))}
    return out


def schema(value: Any) -> dict[str, Any] | None:
    """The form of a question (as ``acp_chat.clean_schema`` writes it), or
    ``None``: a question without one is shown and cannot be filled in."""
    found = value.get("properties") if isinstance(value, dict) else None
    fields = {k: p for k, v in found.items() if (p := _property(v)) is not None} if isinstance(found, dict) else {}
    if not fields:
        return None
    required = value.get("required") if isinstance(value.get("required"), list) else []
    needed_ = [r for r in required if isinstance(r, str) and r in fields]
    return {"type": "object", "properties": fields, **({"required": needed_} if needed_ else {})}


def without_approval(form: dict[str, Any] | None, *, said: bool, refines: tuple[str, ...] = ()) -> dict[str, Any] | None:
    """The form of a plan that is not all here, without the choice that
    approves it. ``said``: the program said so itself and has taken that
    choice away. Else only a choice stays that is known not to approve, by its
    ``code`` or its words (``refines``)."""
    def stays(one: Any) -> bool:
        kind = one.get("code") if isinstance(one, dict) else None
        if said:
            return kind != "plan_approve"
        return kind == "plan_refine" or kind is None and (one.get("const") if isinstance(one, dict) else one) in refines

    if form is None:
        return None
    return {**form, "properties": {k: {**f, **{w: [c for c in f[w] if stays(c)] for w in ("oneOf", "enum") if isinstance(f.get(w), list)}}
                                   if isinstance(f, dict) else f for k, f in form["properties"].items()}}


def _covers(value: dict[str, Any]) -> dict[str, Any]:
    return {"tool": name(value.get("tool")), "until": "session" if value.get("until") == "session" else None}


def _buttons(value: Any) -> list[dict[str, Any]]:
    """What a permission can be answered with. The ``id`` goes back to the
    agent, so one without a real id is no button: better none than one that
    does something else."""
    return [
        {"id": one["id"], "name": name(one.get("name")) or shown(one["id"])[:_NAME],
         **({"kind": name(one["kind"])} if one.get("kind") is not None else {}),
         # It allows, or refuses, more than this one time, whatever its name says.
         **({"lasts": True} if str(one.get("kind")).endswith("_always") else {}),
         # What an "always" goes for. Only the program that keeps it knows.
         **({"covers": _covers(one["covers"])} if isinstance(one.get("covers"), dict) else {})}
        for one in (value if isinstance(value, list) else [])[:50]
        if isinstance(one, dict) and isinstance(one.get("id"), str) and one["id"]
    ]


# ── The table ────────────────────────────────────────────────────────────

_SAID = {"text": needed(said), "chars": number, "incomplete": flag}
helper = record(
    ("id", "status"), plain="id", id=name, agent=name, task=said, model=name, effort=name, doing=said,
    status=one_of("running", "done", "failed", "stopped", "interrupted", other="interrupted"),
    tools=number, tokens=number, duration_ms=number,
)
_CARD = {"code": code, "data": scalars, **_SAID}

#: An ``entry`` line's ``data``, by kind.
ENTRY: dict[str, dict[str, Check]] = {
    "message": {
        "role": one_of("user", "assistant", other=None), "message": name,
        "origin": one_of(*ORIGINS, other=None), **_SAID,
    },
    "thinking": {"duration_ms": number, **_SAID},
    "tool": {
        "status": one_of("running", "done", "failed", "stopped", "unfinished", other="unfinished"),
        "kind": one_of(*TOOL_KINDS, other="other"), "name": name, "title": title, "call": name, "input": given,
        "result": said, "result_chars": number, "exit_code": number, "found": record(matches=number, files=number),
        "details": details, "details_cut": flag, "locations": listed(path), "ended_at": when,
        "diffs": listed(record(("path", "oldText", "newText"), plain="path", path=path, oldText=source, newText=source, truncated=flag)),
        "images": listed(_with(("sha256",), record(sha256=_sha256, mime=name, bytes=number, file=name, missing=flag))),
        "helpers": listed(helper),
    },
    "plan": {"items": listed(record(
        ("content", "status"), plain="content", content=needed(said), priority=name,
        status=one_of("pending", "in_progress", "completed", other="pending")))},
    "error": _CARD,
    "notice": _CARD,
}
def whole(raw: Any, made: Any) -> bool:
    """Has :func:`given` kept all of it? What lies too deep, is no real number
    or has the name of its neighbour goes, and a ``None`` does not say so."""
    if isinstance(raw, dict) and isinstance(made, dict):
        return len(raw) == len(made) and all(map(whole, raw.values(), made.values()))
    if isinstance(raw, list) and isinstance(made, list):
        return len(raw) == len(made) and all(map(whole, raw, made))
    return made is not None or raw is None


def tells_all(raw: Any, made: Any) -> bool:
    """Can somebody decide by ``made``? Not when something is missing, and
    not when nothing stands in it: ``{"command": ""}`` says no more than no
    input, and looks like all of it."""
    return _has_content(raw) and whole(raw if isinstance(raw, dict) else {"value": raw}, made)


def _has_content(value: Any) -> bool:
    if isinstance(value, (dict, list)):
        return any(map(_has_content, value.values() if isinstance(value, dict) else value))
    return value is not None and not (isinstance(value, str) and not value.strip())


#: Fields a client reads without asking.
_ALWAYS = {
    "message": ("role", "text"), "thinking": ("text",), "tool": ("status",), "plan": ("items",),
    "error": ("code", "text", "data"), "notice": ("code", "text", "data"),
}
#: A ``request_opened`` line's ``data``, by what it asks.
ASKED: dict[str, dict[str, Check]] = {
    "question": {"message": needed(said), "schema": schema, "plan_approval": flag,
                 "plan_cut": lambda v: True if v is True else None, "plan_title": name, "call": name,
                 "counted": lambda v: True if v is True else None},
    "permission": {
        "title": _title_decided_by, "tool_kind": one_of(*TOOL_KINDS, other="other"), "call": name, "input": given,
        "choices": _buttons,
    },
}
_CAUSE = record(kind=name, text=said, native_ref=name)
#: The fields of a turn, of both its lines.
TURN: dict[str, Check] = {
    "trigger": one_of("message", "harness", other=None), "message": name, "attempt": number, "cause": _CAUSE,
    "model": name, "effort": name,
    "reason": one_of("completed", "cancelled", "error", "interrupted", other=None), "stop_reason": name, "code": code,
    "detail": said, "by": name, "background": name, "usage": _numbers,
    "context": _with(("used",), record(("size",), used=number, size=number)), "cost": lambda v: scalars(v) or None,
}
COMPACTION: dict[str, Check] = {
    "text": said, "method": name, "first_kept": name, "tokens_before": number, "tokens_after": number,
}
#: Beside the content of any line.
BESIDE: dict[str, Check] = {"began": when, "cut": listed(name), "replaced": name}


def shaped(table: dict[str, Check], data: Any, always: tuple[str, ...] = ()) -> dict[str, Any]:
    data = data if isinstance(data, dict) else {}
    return {k: check(data.get(k)) for k, check in table.items() if k in data or k in always}


def entry(kind: str, data: Any) -> dict[str, Any]:
    return shaped(ENTRY[kind], data, _ALWAYS[kind])


def question(data: Any) -> dict[str, Any]:
    """What a question asks, as the chat core keeps it."""
    asked = shaped(ASKED["question"], data, ("message", "schema"))
    if asked.get("plan_approval") and (asked.get("plan_cut") or not isinstance(data, dict) or data.get("plan_whole") is not True):
        # Only what is said to be whole can be approved.
        asked = {**asked, "plan_cut": True, "schema": without_approval(asked["schema"], said=asked.get("plan_cut") is True)}
    return asked
