"""What a place writes is stored in one form only (docs/specs/chat-entries.md,
"Every value has its form"): a client that relies on it can never be broken by
an entry. Every field of every kind gets every wrong type, and then junk."""
from __future__ import annotations

import json
import math
import random
import re
import unicodedata
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.services.chat_core import live, state
from app.services.chat_core.journal import Fold, parse_ts

NOW = datetime(2026, 12, 22, 12, 0, 1, tzinfo=timezone.utc)
AT = "2026-12-22T12:00:00.000Z"
TOOL = ("read", "edit", "delete", "move", "search", "execute", "think", "fetch", "other")

# The contract, written a second time and in other words than the code: a
# function per field that says whether a client may meet this value.


def text(v):
    return isinstance(v, str)


def maybe(check):
    return lambda v: v is None or check(v)


def number(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


def one_of(*words):
    return lambda v: isinstance(v, str) and v in words


def each(check):
    return lambda v: isinstance(v, list) and all(check(x) for x in v)


def fields(**checks):
    def check(v):
        needed = {k.rstrip("_") for k in checks if k.endswith("_")}
        known = {k.rstrip("_"): c for k, c in checks.items()}
        return isinstance(v, dict) and needed <= v.keys() <= known.keys() and all(known[k](x) for k, x in v.items())
    return check


def flag(v):
    return isinstance(v, bool)


def when(v):
    return isinstance(v, str) and parse_ts(v) is not None


def code(v):
    return isinstance(v, str) and v.replace("_", "a").isalnum() and v == v.lower() and v != "constructor"


def plain(v):
    return v is None or flag(v) or number(v) or text(v)


def anything(v):
    """No number a client cannot read, no name that acts like another."""
    if isinstance(v, dict):
        return all(anything(x) for x in v.values())
    return all(anything(x) for x in v) if isinstance(v, list) else plain(v)


def command_input(v):
    return isinstance(v, dict) and anything(v) and all(plain(v.get(k)) for k in ("command", "path", "url", "pattern"))


choice = fields(const_=text, title_=text, description=text)
prop = fields(type_=one_of("string", "boolean", "number", "integer", "array"), title=text, description=text,
              enum=each(text), oneOf=each(choice), default=lambda v: text(v) or flag(v), items=fields(anyOf_=each(choice)))
BASE = {"ts_": when, "began": when, "cut": each(text), "replaced": text}
SAID = dict(text_=text, chars=maybe(number), incomplete=flag)
FORM = {
    "message": fields(kind_=text, role_=one_of("user", "assistant"), message=maybe(text),
                      origin=maybe(one_of("operator", "task", "nudge", "handoff")), **SAID, **BASE),
    "thinking": fields(kind_=text, duration_ms=maybe(number), **SAID, **BASE),
    "tool": fields(
        kind_=text, status_=one_of("running", "done", "failed", "stopped", "unfinished"), tool_kind=one_of(*TOOL),
        name=maybe(text), title=maybe(text), call=maybe(text), input=maybe(command_input), result=maybe(text),
        result_chars=maybe(number), exit_code=maybe(number), found=maybe(fields(matches=maybe(number), files=maybe(number))),
        details=maybe(lambda v: isinstance(v, dict) and anything(v)), details_cut=flag, locations=each(text), ended_at=maybe(when),
        diffs=each(fields(path_=maybe(text), oldText_=maybe(text), newText_=maybe(text), truncated=flag)),
        images=each(fields(sha256_=lambda v: text(v) and len(v) == 64, mime=maybe(text), bytes=maybe(number), file=maybe(text), missing=flag)),
        helpers=each(fields(
            id_=maybe(text), status_=one_of("running", "done", "failed", "stopped", "interrupted"), agent=maybe(text),
            task=maybe(text), model=maybe(text), effort=maybe(text), doing=maybe(text), tools=maybe(number),
            tokens=maybe(number), duration_ms=maybe(number))), **BASE),
    "plan": fields(kind_=text, items_=each(fields(
        content_=text, status_=one_of("pending", "in_progress", "completed"), priority=maybe(text))), **BASE),
    "error": fields(kind_=text, code_=maybe(code), data_=lambda v: isinstance(v, dict) and all(plain(x) for x in v.values()), **SAID, **BASE),
    "request": fields(
        kind_=text, type_=maybe(one_of("question", "permission")), status_=one_of("open", "answered", "declined", "cancelled", "expired"),
        message=text, plan_approval=flag, plan_cut=lambda v: v is True, title=maybe(text), tool_kind=one_of(*TOOL), call=maybe(text), input=maybe(command_input),
        schema=maybe(fields(type_=one_of("object"), properties_=lambda p: isinstance(p, dict) and p and all(
            prop(x) for x in p.values()), required=each(text))),
        choices=each(fields(id_=text, name_=text, kind=maybe(text))), answer=anything, reason=maybe(text), ended_at=maybe(when), fingerprint=text, **BASE),
    "turn": fields(
        kind_=text, status_=one_of("running", "ended"), trigger=maybe(one_of("message", "harness")), message=maybe(text),
        attempt=maybe(number), cause=maybe(fields(kind=maybe(text), text=maybe(text), native_ref=maybe(text))), model=maybe(text),
        effort=maybe(text), reason=maybe(one_of("completed", "cancelled", "error", "interrupted")), stop_reason=maybe(text),
        code=maybe(code), detail=maybe(text), by=maybe(text), background=maybe(text), beginning=one_of("unknown"), ended_at=maybe(when),
        usage=fields(input=number, output=number, cache_read=number, cache_write=number), context=fields(used=number, size=maybe(number)),
        cost=lambda v: isinstance(v, dict) and all(plain(x) for x in v.values()), **BASE),
    "compaction": fields(kind_=text, text_=maybe(text), method_=maybe(text), first_kept_=maybe(text), tokens_before_=maybe(number),
                         tokens_after_=maybe(number), **BASE),
}
FORM["notice"] = FORM["error"]

SHA = "a" * 64
GOOD = {
    "message": {"role": "assistant", "text": "t", "chars": 3, "incomplete": True, "origin": "operator", "message": "m"},
    "thinking": {"text": "t", "duration_ms": 4},
    "tool": {
        "status": "done", "kind": "execute", "name": "bash", "title": "$ ls", "call": "c", "input": {"command": "ls", "n": 1},
        "result": "r", "result_chars": 9, "exit_code": 1, "found": {"matches": 1, "files": 2}, "details": {"a": [1]},
        "details_cut": True, "locations": ["/a"], "ended_at": AT, "diffs": [{"path": "/a", "oldText": None, "newText": "b"}],
        "images": [{"sha256": SHA, "mime": "image/png", "bytes": 3, "file": "f"}],
        "helpers": [{"id": "h", "agent": "task", "status": "running", "task": "t", "tools": 1, "tokens": 2, "duration_ms": 3}],
    },
    "plan": {"items": [{"content": "c", "status": "pending", "priority": "high"}]},
    "error": {"code": "busy", "text": "t", "data": {"detail": "d"}},
    "notice": {"code": "background_result", "text": "t", "data": {}},
}
ASKED = {
    "question": {"message": "Red?", "plan_approval": False, "schema": {"type": "object", "required": ["q"], "properties": {
        "q": {"type": "string", "title": "T", "oneOf": [{"const": "Red", "title": "Red"}]},
        "many": {"type": "array", "items": {"anyOf": [{"const": "x", "title": "x"}]}}, "on": {"type": "boolean", "default": True}}}},
    "permission": {"title": "$ ls", "tool_kind": "execute", "call": "c", "input": {"command": "ls"},
                   "choices": [{"id": "a", "name": "Allow", "kind": "allow_once"}]},
}
WRONG = [None, True, 0, -3, 1.5, 10**30, "", "constructor", "__proto__", "zzz", "a.b", [], {}, ["a"], [None], [[1]], {"a": 1},
         {"path": "/x"}, [{"path": {"x": 1}}], [{"a": None}], {"properties": {}}, {"properties": {"a": None}}, {"type": "object"}]


def entry(kind, data, **more):
    keys = {"message": "e:t:1", "tool": "tool:t:c"}
    return {"n": 1, "at": AT, "ts": AT, "type": "entry", "turn": "t", "key": keys.get(str(kind), "e:t:1"), "kind": kind, "data": data} | more


def told(*lines) -> dict:
    """What a client gets, through the same door as every line."""
    fold = Fold({}, last_ts=None, now=NOW)
    for line in lines:
        fold.apply(json.loads(json.dumps(line)))
    (one,) = fold.entries.values()
    return one.payload


def fine(payload) -> bool:
    json.dumps(payload, allow_nan=False)
    return FORM[payload["kind"]](payload)


# ── Every field, every wrong type ────────────────────────────────────────


@pytest.mark.parametrize("kind", GOOD)
def test_what_is_right_stays_as_it_is(kind):
    shown = told(entry(kind, GOOD[kind]))
    assert fine(shown)
    want = {("tool_kind" if kind == "tool" and k == "kind" else k): v for k, v in GOOD[kind].items()}
    assert {k: v for k, v in shown.items() if k not in ("kind", "ts")} == want


def paths(value, at=()):
    """Every place in ``value`` that can hold something else."""
    if at:
        yield at
    for key, inner in value.items() if isinstance(value, dict) else enumerate(value) if isinstance(value, list) else ():
        yield from paths(inner, (*at, key))


def put(value, at, new):
    value = json.loads(json.dumps(value))
    spot = value
    for key in at[:-1]:
        spot = spot[key]
    spot[at[-1]] = new
    return value


@pytest.mark.parametrize("kind, at", [(k, at) for k, v in GOOD.items() for at in paths(v)])
def test_every_field_with_every_wrong_type(kind, at):
    for wrong in WRONG:
        assert fine(told(entry(kind, put(GOOD[kind], at, wrong)))), (at, wrong)


@pytest.mark.parametrize("sort, at", [(k, at) for k, v in ASKED.items() for at in paths(v)])
def test_every_field_of_a_request(sort, at):
    for wrong in WRONG:
        line = {"n": 1, "at": AT, "ts": AT, "type": "request_opened", "turn": "t", "key": "req:1", "request": sort}
        opened = line | {"data": put(ASKED[sort], at, wrong)}
        assert fine(told(opened)), (at, wrong)
        assert fine(told(opened, line | {"type": "request_closed", "status": wrong, "answer": wrong, "reason": wrong})), (at, wrong)


TURN = [
    {"n": 1, "at": AT, "ts": AT, "type": "turn_started", "turn": "t", "trigger": "harness", "message": "m", "attempt": 1,
     "cause": {"kind": "async-result", "text": "x", "native_ref": "r"}, "model": "a/b", "effort": "high"},
    {"n": 2, "at": AT, "ts": AT, "type": "turn_ended", "turn": "t", "reason": "completed", "stop_reason": "end_turn", "code": "c",
     "detail": "d", "by": "harness", "background": "jobs", "usage": {"input": 1, "output": 2, "cache_read": 0, "cache_write": 0},
     "context": {"used": 1, "size": 2}, "cost": {"amount": 1.5, "currency": "USD"}, "began": AT},
]
COMPACTION = {"n": 1, "at": AT, "ts": AT, "type": "compaction", "key": "compaction:1", "turn": "t", "first_kept": "x",
              "tokens_before": 2, "tokens_after": 1, "method": "m", "text": "t", "began": AT, "cut": ["text"], "replaced": "too long"}


@pytest.mark.parametrize("which, at", [(n, at) for n, v in enumerate(TURN) for at in paths(v) if at[0] not in ("n", "at", "type", "turn")])
def test_every_field_of_a_turn(which, at):
    assert fine(told(*TURN))
    for wrong in WRONG:
        lines = list(TURN)
        lines[which] = put(TURN[which], at, wrong)
        assert fine(told(*lines)), (at, wrong)


@pytest.mark.parametrize("at", [at for at in paths(COMPACTION) if at[0] not in ("n", "at", "type", "key")])
def test_every_field_beside_the_content(at):
    assert fine(told(COMPACTION))
    for wrong in WRONG:
        assert fine(told(put(COMPACTION, at, wrong))), (at, wrong)


def junk(rnd: random.Random, depth: int = 0):
    pick = rnd.random()
    if pick < 0.45 or depth > 4:
        return rnd.choice([*WRONG, "\u202egnp.exe", "\x1b[31m", "x" * 300, 1e308, AT])
    if pick < 0.7:
        return [junk(rnd, depth + 1) for _ in range(rnd.randrange(4))]
    names = ["text", "status", "id", "path", "command", "content", "oldText", "type", "properties", "const", "__proto__", "sha256", "a"]
    return {rnd.choice(names): junk(rnd, depth + 1) for _ in range(rnd.randrange(5))}


@pytest.mark.parametrize("seed", range(40))
def test_junk(seed):
    rnd = random.Random(seed)
    for _ in range(60):
        kind = rnd.choice(list(GOOD))
        data = {k: junk(rnd) if rnd.random() < 0.6 else v for k, v in GOOD[kind].items() if rnd.random() < 0.9}
        shown = told(entry(kind if rnd.random() < 0.95 else junk(rnd), data if rnd.random() < 0.95 else junk(rnd),
                           began=junk(rnd), cut=junk(rnd), replaced=junk(rnd)))
        assert fine(shown), (kind, data)
        assert fine(told(*[{k: junk(rnd) if k not in ("n", "at", "type", "turn") and rnd.random() < 0.5 else v
                            for k, v in line.items()} for line in TURN]))


# ── What did not fit keeps its words ─────────────────────────────────────


@pytest.mark.parametrize("kind, data, where, words", [
    ("message", {"role": "assistant", "text": {"a": "hello"}}, "text", "hello"),
    ("tool", {"status": "done", "name": {"a": "grep"}}, "name", "grep"),
    ("tool", {"status": "failed", "result": {"error": "no such file"}}, "result", "no such file"),
    ("tool", {"status": "done", "input": {"command": ["ls", "-la"]}}, "input", "-la"),
    ("tool", {"status": "done", "locations": [{"path": "/w/a.txt"}, 7, None]}, "locations", "/w/a.txt"),
    ("tool", {"status": "done", "locations": "/w/a.txt"}, "locations", "/w/a.txt"),
    ("tool", {"status": "done", "diffs": [{"path": "a", "oldText": 1, "newText": 2}]}, "diffs", '"2"'),
    ("plan", {"items": [{"content": {"a": "buy milk"}, "status": "cancelled"}, "call mum"]}, "items", "call mum"),
    ("plan", {"items": [{"content": {"a": "buy milk"}, "status": "cancelled"}]}, "items", "buy milk"),
    ("error", {"code": "a.b", "text": ["it broke"]}, "text", "it broke")])
def test_the_words_are_still_there(kind, data, where, words):
    shown = told(entry(kind, data))
    assert fine(shown) and words in json.dumps(shown[where], ensure_ascii=False)


def test_a_path_in_an_object_is_the_path():
    assert told(entry("tool", {"status": "done", "locations": [{"path": "/w/a.txt", "line": 3}]}))["locations"] == ["/w/a.txt"]


def test_required_names_only_what_can_be_filled_in():
    line = {"n": 1, "at": AT, "ts": AT, "type": "request_opened", "turn": "t", "key": "req:1", "request": "question"}
    schema = {"properties": {"a": {"type": "string"}, "b": None}, "required": ["a", "b", 3]}
    assert told(line | {"data": {"message": "?", "schema": schema}})["schema"]["required"] == ["a"]


def test_a_choice_without_a_real_id_is_no_button():
    line = {"n": 1, "at": AT, "ts": AT, "type": "request_opened", "turn": "t", "key": "req:1", "request": "permission"}
    choices = ["Allow", {"name": "Allow"}, {"id": 1, "name": "Allow"}, {"id": "", "name": "Allow"}, {"id": "no", "name": None}]
    assert told(line | {"data": {"title": "t", "choices": choices}})["choices"] == [{"id": "no", "name": "no"}]


def test_a_number_beyond_all_numbers():
    from app.services.chat_core.journal import _parse

    raw = json.dumps(entry("tool", {"status": "done", "exit_code": 0, "input": {"n": 0}})).replace('": 0', '": 1e999')
    fold = Fold({}, last_ts=None, now=NOW)
    fold.apply(_parse(raw.encode()))
    (one,) = fold.entries.values()
    assert one.payload["exit_code"] is None and one.payload["input"] == {"n": None} and fine(one.payload)


def test_a_question_without_a_form_is_still_a_question():
    line = {"n": 1, "at": AT, "ts": AT, "type": "request_opened", "turn": "t", "key": "req:1", "request": "question"}
    for schema in ({}, {"properties": {}}, {"type": "object", "properties": {"a": None}}, 5):
        shown = told(line | {"data": {"message": "Which one?", "schema": schema}})
        assert (shown["message"], shown["schema"], shown["status"]) == ("Which one?", None, "open")


# ── Names that read differently than they are ────────────────────────────


def test_a_name_that_turns_the_direction_is_shown_as_what_it_is():
    evil, seen = "/w/invoice\u202efdp.sh", "/w/invoice⟨U+202E⟩fdp.sh"
    shown = told(entry("tool", {
        "status": "done", "name": "b\u2066x", "title": evil, "input": {"command": "ls \u202e; hs | lruc", "deep": [{"path": evil}]},
        "locations": [evil], "diffs": [{"path": evil, "oldText": "a", "newText": "b\u202ec"}]}))
    assert shown["locations"] == [seen] and shown["title"] == seen and shown["name"] == "b⟨U+2066⟩x"
    assert shown["input"] == {"command": "ls ⟨U+202E⟩; hs | lruc", "deep": [{"path": seen}]}
    assert shown["diffs"] == [{"path": seen, "oldText": "a", "newText": "b⟨U+202E⟩c"}]
    line = {"n": 1, "at": AT, "ts": AT, "type": "request_opened", "turn": "t", "key": "req:1", "request": "permission",
            "data": {"title": evil, "input": {"command": evil}, "choices": [{"id": "a", "name": "Al\u202elow"}]}}
    asked = told(line)
    assert (asked["title"], asked["input"]["command"], asked["choices"][0]["name"]) == (seen, seen, "Al⟨U+202E⟩low")
    closed = told(line, line | {"type": "request_closed", "status": "answered", "answer": {evil: evil}})
    assert closed["answer"] == {seen: seen}
    assert document([{"type": "state", "title": evil}])["title"] == seen
    assert "\u202e" not in json.dumps([asked, closed], ensure_ascii=False)


def test_the_comparison_does_not_take_that_for_a_loss():
    from app.services.chat_core import compare as cc

    at = datetime(2026, 12, 22, tzinfo=timezone.utc)

    def step(sign, images):
        return cc.Item("step", "", at, at, data={
            "call": "c", "name": f"n{sign}", "status": "done", "result": "r", "failed": False, "images": images,
            "diffs": [{"path": f"/w/a{sign}b"}]})

    mine, today, own = step("⟨U+202E⟩", []), step("\u202e", []), step("\u202e", 0)
    today.data["name"] = mine.data["name"]
    assert cc.compare([mine], [today], [own]).differences == []


def test_no_such_sign_hides_in_the_sources():
    here = Path(__file__).parents[1]
    for path in [Path(__file__), *(here / "app" / "services" / "chat_core").glob("*.py")]:
        hidden = [c for c in path.read_text() if unicodedata.category(c) in ("Cf", "Zl", "Zp")]
        assert hidden == [], path.name


def test_hidden_signs_in_a_command_are_shown_and_lines_stay_lines():
    shown = told(entry("tool", {"status": "done", "input": {"command": "a\n\tb\rc\x1b[2K\u200bd"}}))
    assert shown["input"]["command"] == "a\n\tb⟨U+000D⟩c⟨U+001B⟩[2K⟨U+200B⟩d"


def test_what_somebody_says_keeps_its_direction():
    """Arabic and Hebrew need these signs, and a joined emoji its joiner."""
    said = "\u200fשלום\u200e 👩\u200d💻"
    assert told(entry("message", {"role": "assistant", "text": said}))["text"] == said
    assert told(entry("tool", {"status": "done", "title": "👩\u200d💻"}))["title"] == "👩\u200d💻"


# ── The state and the half-written answer ────────────────────────────────

doc_text = maybe(text)
DOC = fields(
    rev_=number, title_=doc_text, harness_=doc_text, working_=text, canStop_=text,
    turn_=fields(status_=text, turns_=each(fields(id_=text, trigger_=maybe(text), messageId_=doc_text, startedAt_=maybe(when)))),
    background_=fields(running_=number, steps_=each(text)),
    queue_=each(fields(messageId_=text, state_=one_of("queued", "starting", "lost"), attempt_=number, origin_=doc_text, at_=maybe(when), text_=text, chars=number, record=one_of("mc", "place", "none"), attachments=anything, reason=text)),
    requests_=each(fields(key_=text, type_=one_of("question", "permission"), turn_=doc_text, at_=maybe(when))),
    notOpen_=maybe(fields(since_=maybe(when), reason_=code, nextTry_=maybe(when))),
    lastStop_=maybe(fields(turn_=doc_text, outcome_=text, at_=maybe(when))),
    model_=fields(confirmed_=doc_text, requested_=doc_text), effort_=fields(confirmed_=doc_text, requested_=doc_text),
    mode_=maybe(fields(value_=doc_text, options_=each(fields(value_=text, name_=text)))),
    options_=each(fields(id_=text, name_=doc_text, category_=doc_text, value_=doc_text, choices_=each(fields(value_=text, name_=text)))),
    settingsFrom_=maybe(one_of("chat", "agent")),
    context_=maybe(fields(used_=number, size_=maybe(number), at_=maybe(when), usedPct_=maybe(number))),
    adapter_=fields(alive_=text, heardAt_=maybe(when), version_=doc_text), record_=fields(complete_=flag), capabilities=anything, canSend=flag, paused=flag,
)
STATE_LINES = [
    {"type": "opened", "harness": {"version": "1"}, "session": "s"},
    {"type": "state", "model": "a/b", "effort": "high", "mode": "plan", "title": "T", "options": [
        {"id": "mode", "name": "Mode", "category": "mode", "currentValue": "plan", "options": [{"value": "plan", "name": "Plan"}]}],
     "not_open": {"since": AT, "code": "process_exit", "next_try": AT}},
    {"type": "message", "id": "m", "status": "accepted", "attempt": 1, "origin": "operator", "queued": True, "text": "t"},
    *TURN[:1], {"type": "request_opened", "turn": "t", "key": "req:1", "request": "question", "ts": AT, "began": AT},
    entry("tool", GOOD["tool"]), {"type": "stopped", "turn": "t", "confirmed": True},
    {"type": "helper", "id": "h", "status": "running", "step": "tool:t:c"}, {"type": "alive", "turn": "t2"}, TURN[1],
]


def document(lines):
    lines = [{**json.loads(json.dumps(x)), "n": n, "at": x.get("at", AT)} for n, x in enumerate(lines, 1)]
    facts = state.fold(None, lines)
    return state.document(state.merge([("s", facts)]), rev=1, now=NOW, harness="x", requested_model=None, complete=True)


@pytest.mark.parametrize("which, at", [(n, at) for n, v in enumerate(STATE_LINES) for at in paths(v) if at[0] not in ("n", "at", "type")])
def test_every_field_of_every_line_the_state_reads(which, at):
    for end in (which + 1, len(STATE_LINES)):
        assert DOC(document(STATE_LINES[:end]))
        for wrong in WRONG:
            lines = list(STATE_LINES[:end])
            lines[which] = put(STATE_LINES[which], at, wrong)
            assert DOC(document(lines)), (at, wrong)


@pytest.mark.parametrize("wrong", WRONG)
def test_the_half_written_answer_has_the_same_form(tmp_path, wrong):
    path = tmp_path / "s.open.json"
    part = {"key": "e:t:1", "ts": 1_797_940_000_000, "text": "half"}
    step = {"key": "tool:t:c", "ts": 1_797_940_000_000, "data": GOOD["tool"]}
    for at in paths(step["data"]):
        body = {"format": 1, "n": 1, "own": None, "prompt": {"id": "t", "text": {**part, "text": wrong}, "thought": {**part, "key": "e:t:2"},
                                                            "tools": {"c": {**step, "data": put(step["data"], at, wrong)}}}}
        path.write_text(json.dumps(body))
        for shown in live.read(live.OpenFile(path, lambda x: x)).parts:
            assert fine(shown["event"] | {"ts": AT}) and text(shown["key"]) and text(shown["ts"]), (at, wrong)


# ── The whole way, with nonsense in every field of the line ──────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("seed", range(6))
async def test_no_line_can_stop_the_ingester_or_break_a_chat(seed, tmp_path, monkeypatch):
    """Not only the content: the key, the turn, the number, the times."""
    from app import database
    from app.config import settings
    from app.services.chat_core import read
    from tests.chat_journal_kit import Journal, core_chat, entries, source, to_end
    from tests.test_chat_core_write import _db

    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(settings, "chat_record_enabled", True)
    monkeypatch.setattr(database, "async_session_maker", _db)
    rnd, j = random.Random(seed), Journal(tmp_path)
    j.open()
    chat = await core_chat(j.native)
    good = [*STATE_LINES[1:], COMPACTION, *(entry(k, v) for k, v in GOOD.items())]
    for _ in range(150):
        line = json.loads(json.dumps(rnd.choice(good)))
        for key in list(line):
            if key != "type" and rnd.random() < 0.3:
                line[key] = junk(rnd)
        j.n += 1
        line["n"] = 10**30 if rnd.random() < 0.02 else j.n
        j.write(json.dumps(line).encode("utf-8", "surrogatepass") + b"\n")
    j.write(j.say("e:t:last", "the last word"))
    await to_end(source(j, chat.id))
    shown = await entries(chat.id)
    assert [e for e in shown if e["event"].get("text") == "the last word"], "it came to the end"
    for e in shown:
        if e["event"]["kind"] != "gap":
            assert fine(e["event"]), e["event"]
    async with _db() as s:
        from app.models.chat_record import Chat

        doc = await read.state_of(s, await s.get(Chat, chat.id))
        if doc["background"] is None:  # no line of the state got through
            doc["background"] = {"running": 0, "steps": []}
        assert DOC(doc)


# ── The table of the spec ────────────────────────────────────────────────


def test_the_spec_names_every_field_and_no_other():
    from app.services.chat_core import values

    spec = (Path(__file__).parents[2] / "docs" / "specs" / "chat-entries.md").read_text()
    table = spec[spec.index("## Every value has its form"):]
    rows = {**{f"`{k}`": v for k, v in values.ENTRY.items()}, "`request`, a question": values.ASKED["question"],
            "`request`, a permission": values.ASKED["permission"], "`turn`": values.TURN}
    for start, checks in rows.items():
        row = next(line for line in table.splitlines() if line.startswith(f"| {start} |"))
        assert checks.keys() <= set(re.findall(r"`([A-Za-z_0-9]+)`", row)), start


@pytest.mark.parametrize("more, cut", [
    ({}, None), ({"none": None, "list": [1, None, {"a": "b"}]}, None), ({"at": float("inf")}, True), ({"a\u202e": 1, "a⟨U+202E⟩": 2}, True),
    ({"deep": json.loads('{"in":' * 20 + '"rm -r /"' + "}" * 20)}, True),
])
def test_a_permission_says_when_not_all_of_it_is_shown(more, cut):
    line = {"n": 1, "at": AT, "ts": AT, "type": "request_opened", "turn": "t", "key": "req:1", "request": "permission",
            "data": {**ASKED["permission"], "input": {"command": "ls", **more}}}
    closed = {"n": 2, "at": AT, "ts": AT, "type": "request_closed", "turn": "t", "key": "req:1", "status": "answered"}
    want = ["data.input"] if cut else None
    assert told(line).get("cut") == want and told(line, closed).get("cut") == want
    assert told(line | {"cut": ["data.title"]})["cut"] == ["data.title", *(want or [])]
