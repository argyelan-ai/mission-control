"""The state of a chat: what works, what waits, what is known (ADR-117 §4).

Derived from the lines of the chat's journals and nothing else: no terminal
screen, no file time, no question to the engine. Three steps:

* :func:`fold` keeps the *facts* of one session, line by line
  (``chat_sessions.journal_state``);
* :func:`merge` puts the chat's sessions together (``chats.state``), written
  in the transaction of the entries;
* :func:`document` is what a client gets, made when it is read, because one
  thing changes without any line: that nothing has been heard for too long.

**Unknown is an answer.** ``"unknown"`` or ``null`` is said wherever the
journal does not settle it; no field here is a guess. The shape is described
in ``docs/specs/chat-entries.md``.
"""
from __future__ import annotations

import copy
from datetime import datetime, timedelta, timezone
from typing import Any

from app.services.chat_core import values
from app.services.chat_core.journal import (
    FILE_REPLACED,
    FILE_SHORTENED,
    Gap,
    parse_ts,
)

#: While something is open the journal says at least every 30 s that it lives.
#: Three times that without a word: nobody knows any more.
STALE_AFTER = timedelta(seconds=100)
#: A waiting message's text, for the bubble on other devices.
TEXT_CHARS = 4000
#: Files one message can carry.
MAX_ATTACHMENTS = 20
_MAX = 100
_ENDED_KEPT = 30


def empty() -> dict[str, Any]:
    return {
        "heard": None, "opened": None, "closed": None, "version": None, "n": 0,
        "turns": {}, "ended": [], "helpers": {}, "unsure": False, "queue": [], "requests": {},
        "settings": {}, "context": None, "lastStop": None, "notOpen": None,
    }


def _text(value: Any, limit: int = 200) -> str | None:
    """A name or an id: only a text is one."""
    return value[:limit] if isinstance(value, str) and value else None


def _label(value: Any) -> str | None:
    """A name that is shown (``values.shown``)."""
    text = _text(value)
    return values.shown(text) if text else None


def _began(line: dict[str, Any]) -> str | None:
    return values.when(line.get("began")) or values.when(line.get("ts"))


def _count(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def fold(facts: dict[str, Any] | None, items: list[dict[str, Any] | Gap]) -> dict[str, Any]:
    """The facts after ``items`` (``journal.read_piece``). Returns a new dict."""
    out = copy.deepcopy(facts) if facts else empty()
    for item in items:
        if isinstance(item, Gap):
            if item.reason in (FILE_SHORTENED, FILE_REPLACED):
                out = empty()  # it is read again from its first line
            continue
        out["n"] = item["n"]
        at = item.get("at")
        if parse_ts(at) and (out["heard"] is None or at > out["heard"]):
            out["heard"] = at
        handler = _LINES.get(item["type"])
        if handler is not None:
            handler(out, item)
    return out


# ── One line ─────────────────────────────────────────────────────────────


def _opened(f: dict[str, Any], line: dict[str, Any]) -> None:
    # A session has one process: with a new one, what a Stop could not confirm
    # is over. The helpers of the last one have had their lines.
    f.update(opened=values.when(line.get("at")), closed=None, unsure=False, notOpen=None)
    harness = line.get("harness")
    f["version"] = _text(harness.get("version"), 80) if isinstance(harness, dict) else None


def _closed(f: dict[str, Any], line: dict[str, Any]) -> None:
    f["closed"] = _text(line.get("reason"), 40) or "unknown"


def _message(f: dict[str, Any], line: dict[str, Any]) -> None:
    mid, status = _text(line.get("id")), line.get("status")
    if mid is None:
        return
    held = next((m for m in f["queue"] if m["messageId"] == mid), None)
    if status == "lost" and held is not None:
        held["state"] = "lost"
        if (reason := values.code(line.get("reason"))) is not None:
            held["reason"] = reason
        return
    f["queue"] = [m for m in f["queue"] if m["messageId"] != mid]
    if status != "accepted" or len(f["queue"]) >= _MAX:
        return
    said = line.get("text") if isinstance(line.get("text"), str) else ""
    origin = line.get("origin")
    f["queue"].append({
        "messageId": mid, "state": "queued" if line.get("queued") is True else "starting",
        "attempt": _count(line.get("attempt")) or 1,
        "origin": origin if isinstance(origin, str) and origin in ("operator", "task", "nudge", "handoff") else None,
        # Accepted once more because the program did not start: it keeps its place.
        "at": held["at"] if held is not None and held["attempt"] == (_count(line.get("attempt")) or 1) else values.when(line.get("at")),
        "text": said[:TEXT_CHARS],
        **({"chars": len(said)} if len(said) > TEXT_CHARS else {}),
        # It waited when MC began to keep the words (``ingest._store``).
        **({"before": True} if held is not None and held.get("before") else {}),
    })


def _turn(f: dict[str, Any], line: dict[str, Any]) -> str | None:
    return _text(line.get("turn"), 80)


def _still_open(f: dict[str, Any], line: dict[str, Any]) -> None:
    """A line of a turn whose beginning was lost: it is open all the same,
    because nothing of a turn comes after its end."""
    turn = _turn(f, line)
    if turn and turn not in f["turns"] and turn not in f["ended"] and len(f["turns"]) < _MAX:
        f["turns"][turn] = {"trigger": None, "message": None, "at": None}


def _turn_started(f: dict[str, Any], line: dict[str, Any]) -> None:
    turn = _turn(f, line)
    if turn is None or len(f["turns"]) >= _MAX:
        return
    mid = _text(line.get("message"))
    trigger = values.TURN["trigger"](line.get("trigger"))
    f["turns"][turn] = {
        "trigger": trigger, "message": mid, "at": _began(line),
    }
    f["queue"] = [m for m in f["queue"] if m["messageId"] != mid]
    if trigger == "message":
        f["lastStop"] = None


def _turn_ended(f: dict[str, Any], line: dict[str, Any]) -> None:
    turn = _turn(f, line)
    if turn is None:
        return
    f["turns"].pop(turn, None)
    f["ended"] = [*f["ended"], turn][-_ENDED_KEPT:]
    f["requests"] = {k: r for k, r in f["requests"].items() if r["turn"] != turn}
    context = line.get("context")
    if isinstance(context, dict) and _count(context.get("used")) is not None:
        f["context"] = {"used": context["used"], "size": _count(context.get("size")), "at": values.when(line.get("ts"))}


def _entry(f: dict[str, Any], line: dict[str, Any]) -> None:
    _still_open(f, line)
    data = line.get("data")
    if line.get("kind") != "tool" or not isinstance(data, dict):
        return
    for helper in values.listed(values.helper)(data.get("helpers")):
        name = _text(helper.get("id"))
        if name is None:
            continue
        _word(f, name, helper.get("status"), _text(line.get("key"), 300))


def _word(f: dict[str, Any], name: str, status: Any, step: str | None) -> None:
    """The newest word about a helper counts: ``running`` = it works."""
    if status == "running" and (name in f["helpers"] or len(f["helpers"]) < _MAX):
        f["helpers"][name] = {"step": step or f["helpers"].get(name, {}).get("step")}
    else:
        f["helpers"].pop(name, None)


def _helper(f: dict[str, Any], line: dict[str, Any]) -> None:
    name = _text(line.get("id"))
    if name:
        _word(f, name, line.get("status"), _text(line.get("step"), 300))


def _stopped(f: dict[str, Any], line: dict[str, Any]) -> None:
    outcome = "stopped" if line.get("confirmed") is True else "incomplete" if line.get("confirmed") is False else "unknown"
    f["unsure"] = outcome == "incomplete"
    f["lastStop"] = {"turn": _turn(f, line), "outcome": outcome, "at": values.when(line.get("at"))}


def _request_opened(f: dict[str, Any], line: dict[str, Any]) -> None:
    _still_open(f, line)
    key = _text(line.get("key"), 300)
    if key and line.get("request") in ("question", "permission") and len(f["requests"]) < _MAX:
        f["requests"][key] = {"type": line["request"], "turn": _turn(f, line), "at": _began(line)}


def _request_closed(f: dict[str, Any], line: dict[str, Any]) -> None:
    f["requests"].pop(_text(line.get("key"), 300) or "", None)


def _state(f: dict[str, Any], line: dict[str, Any]) -> None:
    held = f["settings"]
    for name in ("model", "effort", "mode", "title"):
        if name in line:
            held[name] = _label(line[name]) if name == "title" else _text(line[name])
    if "title" in line:
        held["titleAt"] = values.when(line.get("at"))
    if isinstance(line.get("options"), list):
        held["options"] = _settings_of(line["options"])
    if "not_open" in line:
        f["notOpen"] = not_open(line["not_open"], "next_try")


def not_open(said: Any, next_try: str = "nextTry") -> dict[str, Any] | None:
    """The chat's program does not start: since when, a code for why, and when
    it is tried again. ``nextTry: null``: nobody tries it until somebody
    writes."""
    if not isinstance(said, dict):
        return None
    return {"since": values.when(said.get("since")), "reason": values.code(said.get("code")) or "process_exit",
            "nextTry": values.when(said.get(next_try))}


def _settings_of(options: list[Any]) -> list[dict[str, Any]]:
    out = []
    for option in options[:20]:
        if not isinstance(option, dict) or _text(option.get("id")) is None:
            continue
        choices = [
            {"value": c["value"][:200], "name": _label(c.get("name")) or values.shown(c["value"][:200])}
            for c in (option.get("options") if isinstance(option.get("options"), list) else [])[:200]
            if isinstance(c, dict) and _text(c.get("value"))
        ]
        out.append({
            "id": option["id"][:200], "name": _label(option.get("name")), "category": _text(option.get("category"), 40),
            "value": _text(option.get("currentValue")), "choices": choices,
        })
    return out


def reports_settings(facts: dict[str, Any] | None) -> bool:
    """Has the chat's own program said what it is set to?"""
    return any(k in (facts or {}).get("settings", {}) for k in ("model", "effort", "mode", "options"))


def settings_from(options: list[Any], *, current: bool) -> dict[str, Any]:
    """The settings of a program's own list of them. ``current``: also what
    each is set to; else only what there is to choose from."""
    rows = _settings_of(options)
    if not current:
        rows = [{**o, "value": None} for o in rows]
    value = {o["category"]: o["value"] for o in reversed(rows)}
    return {"options": rows, "model": value.get("model"), "effort": value.get("thought_level"), "mode": value.get("mode")}


_LINES = {
    "opened": _opened, "closed": _closed, "message": _message, "alive": _still_open,
    "turn_started": _turn_started, "turn_ended": _turn_ended, "entry": _entry, "helper": _helper, "stopped": _stopped,
    "request_opened": _request_opened, "request_closed": _request_closed, "state": _state,
}


# ── The chat ─────────────────────────────────────────────────────────────


def merge(sessions: list[tuple[str, dict[str, Any]]]) -> dict[str, Any] | None:
    """One chat from ``(native session id, facts)`` of its sessions. What is
    open counts in each of them; settings and the like are the newest one's."""
    known = [(name, f) for name, f in sessions if f]
    if not known:
        return None
    native, newest = max(known, key=lambda s: (s[1]["opened"] or "", s[1]["heard"] or ""))
    out: dict[str, Any] = {k: newest[k] for k in ("closed", "version", "settings", "context", "lastStop", "heard", "n")}
    out["session"] = native
    out["notOpen"] = newest.get("notOpen")
    out["turns"] = sorted((
        {"id": i, **{k: t[k] for k in ("trigger", "message", "at")}, "heard": f["heard"]}
        for _, f in known for i, t in f["turns"].items()
    ), key=lambda t: t["at"] or "")
    out["helpers"] = [{"id": i, "step": h["step"], "heard": f["heard"]} for _, f in known for i, h in f["helpers"].items()]
    out["requests"] = [{"key": k, **r} for _, f in known for k, r in f["requests"].items()]
    # A message that goes on in the next session is accepted there again.
    queue = {m["messageId"]: m for _, f in sorted(known, key=lambda s: s[1]["opened"] or "") for m in f["queue"]}
    out["queue"] = sorted(queue.values(), key=lambda m: m["at"] or "")
    out["unsure"] = any(f["unsure"] for _, f in known)
    return out


def forget_before(held: dict[str, Any], point: datetime) -> dict[str, Any]:
    """Without the words from before ``point``, which are to go for good: the
    messages that waited, and the program's title for the chat, because it is
    made of what was said."""
    def later(at: Any) -> bool:
        ts = parse_ts(at)
        return ts is not None and ts > point
    said = held["settings"]
    if not later(said.get("titleAt")):
        said = {k: v for k, v in said.items() if k not in ("title", "titleAt")}
    return {**held, "queue": [m for m in held["queue"] if later(m.get("at"))], "settings": said}


def same(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """Has nothing changed but the time something was heard?"""
    return _without_time(a) == _without_time(b)


def _without_time(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_time(v) for k, v in value.items() if k not in ("heard", "n")}
    if isinstance(value, list):
        return [_without_time(v) for v in value]
    return value


# ── What a client gets ───────────────────────────────────────────────────


def document(
    state: dict[str, Any] | None, *, rev: int | None, now: datetime, harness: str | None,
    requested_model: str | None, complete: bool, capabilities: dict[str, Any] | None = None,
    begins_with: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """The state document; ``None`` = nothing is known about this chat.
    ``begins_with``: the settings its agent gives a new chat
    (:func:`settings_from`), for one that has reported none itself."""
    if state is None:
        return None

    def heard_lately(at: Any) -> bool:
        ts = parse_ts(at)
        return ts is not None and now - ts <= STALE_AFTER

    turns, helpers, requests = state["turns"], state["helpers"], state["requests"]
    if not turns:
        turn = "idle"
    elif not any(heard_lately(t["heard"]) for t in turns):
        turn = "stale"
    else:
        turn = "waiting" if requests else "running"
    if any(heard_lately(x["heard"]) for x in [*turns, *helpers]):
        working = "yes"
    else:
        working = "unknown" if turns or helpers or state["unsure"] else "no"
    settings, context = state["settings"], state["context"]
    own = reports_settings(state)
    if not own and begins_with:
        settings = {**settings, **begins_with}
    size = context.get("size") if context else None
    options = settings.get("options") or []
    mode = next((o for o in options if o["category"] == "mode"), None)
    if state["closed"] is not None:
        alive = "no"
    else:
        alive = "yes" if heard_lately(state["heard"]) else "unknown"
    return {
        "rev": rev or 0,
        "title": settings.get("title"),
        "harness": harness,
        "working": working,
        "canStop": working,
        "turn": {
            "status": turn,
            "turns": [{"id": t["id"], "trigger": t["trigger"], "messageId": t["message"], "startedAt": t["at"]}
                      for t in turns],
        },
        "background": {
            "running": len(helpers), "steps": sorted({h["step"] for h in helpers if h["step"]}),
        },
        "queue": state["queue"],
        # A message at work is the proof that it opens.
        "notOpen": None if any(t["trigger"] == "message" for t in turns) else state.get("notOpen"),
        "requests": requests,
        "lastStop": state["lastStop"],
        "model": {"confirmed": settings.get("model"), "requested": requested_model},
        "effort": {"confirmed": settings.get("effort"), "requested": None},
        "mode": {"value": settings.get("mode") or (mode or {}).get("value"),
                 "options": (mode or {}).get("choices") or []} if mode or settings.get("mode") else None,
        "options": options,
        "settingsFrom": "chat" if own else "agent" if begins_with else None,
        "context": {**context, "usedPct": round(100 * context["used"] / size, 1) if size else None} if context else None,
        "adapter": {"alive": alive, "heardAt": state["heard"], "version": state["version"]},
        "record": {"complete": complete},
        "capabilities": capabilities,
    }


def unknown_document(queue: list[dict[str, Any]], *, not_open: dict[str, Any] | None = None, **known: Any) -> dict[str, Any]:
    """MC holds a message of the chat and no journal was read yet: what waits
    is known, everything else is not, and that is no "idle"."""
    doc = document(empty() | {"turns": [], "helpers": [], "requests": [], "queue": queue, "notOpen": not_open}, rev=0, **known)
    doc |= {"working": "unknown", "canStop": "unknown", "turn": {"status": "unknown", "turns": []}, "background": None}
    doc["adapter"]["alive"] = "unknown"
    return doc


def now_utc() -> datetime:
    return datetime.now(timezone.utc)

