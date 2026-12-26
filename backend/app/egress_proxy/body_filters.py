"""Body rules: parse, validate, rebuild, re-serialise (ADR-114 §5).

A body rule never inspects and passes on. It parses the client's bytes
strictly, builds a **new** object from the checked parts and returns its
canonical serialisation; the socket proxy forwards only that.

``openai.text_only`` — an OpenAI-style chat completion request that carries
text and tool calls only:

- top-level keys are an allow-list (``TOP_LEVEL_KEYS``), each with a typed
  value; an unknown key is refused, so ``chat_template``, ``documents``,
  ``response_format``, ``extra_body`` and other runtime extras never arrive;
- ``model`` is set from the binding, whatever the request says;
- every message has only known keys (``MESSAGE_KEYS``) with per-role rules;
  ``content`` is a string, ``null``, absent, or a list of ``text`` parts.
  ``image_url``, ``input_audio``, ``file`` and every other part type are
  refused, so the runtime never fetches an address for the workload.

The key list was fixed against what the omp harness's OpenAI-completions
provider sends (sampling scalars, tools, the thinking switches for Qwen-style
templates) plus the one key MC's own omp model config adds
(``thinking_budget``, through ``compat.extraBody``); provider-routing and cloud-only keys (``provider``,
``service_tier``, ``thinking``, ``reasoning``) are not in it. A harness
update that sends a new key gets a visible 400 and needs a reviewed change
here (ADR-114, Consequences).
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from typing import Any, Callable

from app.egress_proxy import codes
from app.egress_proxy.strict_json import StrictJsonError, dumps_canonical, loads_strict

MAX_DEPTH = 64
MAX_MESSAGES = 4096
MAX_TOOLS = 256
MAX_TOOL_CALLS = 128
MAX_PARTS = 256
MAX_STOP = 4
MAX_STOP_LENGTH = 256
MAX_SCHEMA_DEPTH = 32
MAX_SCHEMA_NODES = 2000
# JSON-schema keywords that point at another document. Only document-local
# pointers ("#" or "#/...") pass; a remote one would make a runtime that
# resolves schemas fetch an address on the workload's behalf.
SCHEMA_REF_KEYWORDS = frozenset({"$ref", "$id", "$schema", "$dynamicRef", "$recursiveRef"})

ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})
REASONING_EFFORTS = frozenset({"none", "minimal", "low", "medium", "high", "xhigh"})
TOOL_NAME_RE = re.compile(r"[A-Za-z0-9_.:-]{1,128}")
ID_RE = re.compile(r"[\x21-\x7e]{1,256}")

_BOOL_KEYS = ("stream", "parallel_tool_calls", "store", "tool_stream", "enable_thinking", "preserve_thinking")
_NUMBER_KEYS = ("temperature", "top_p", "top_k", "min_p", "presence_penalty", "frequency_penalty",
                "repetition_penalty")
_POSITIVE_INT_KEYS = ("max_tokens", "max_completion_tokens")
# MC's own omp model config adds ``thinking_budget`` through
# ``compat.extraBody`` whenever OMP_THINKING_BUDGET > 0
# (docker/omp-bridge/render-omp-config.sh, backend/app/routers/internal.py
# ``omp_thinking_budget``). A positive integer with a ceiling: the cap is half
# of an answer budget, and no runtime MC drives has a 1M-token answer budget.
MAX_THINKING_BUDGET = 1_048_576
_BOUNDED_INT_KEYS = {"thinking_budget": MAX_THINKING_BUDGET}

TOP_LEVEL_KEYS = frozenset({
    "model", "messages", "tools", "tool_choice", "stop", "seed", "stream_options",
    "reasoning_effort", "chat_template_kwargs",
    *_BOOL_KEYS, *_NUMBER_KEYS, *_POSITIVE_INT_KEYS, *_BOUNDED_INT_KEYS,
})
MESSAGE_KEYS = frozenset({
    "role", "content", "name", "tool_calls", "tool_call_id",
    "reasoning_content", "reasoning", "reasoning_text",
})
_REASONING_KEYS = ("reasoning_content", "reasoning", "reasoning_text")
CHAT_TEMPLATE_KWARGS = frozenset({"enable_thinking", "preserve_thinking"})


@dataclass(frozen=True)
class FilteredBody:
    body: bytes  # the re-serialised object: the only bytes forwarded
    stream: bool  # the request asks for a streamed answer


class BodyRefused(ValueError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _invalid() -> BodyRefused:
    return BodyRefused(codes.BODY_INVALID)


def _only_keys(obj: dict, allowed: frozenset[str] | set[str]) -> None:
    for key in obj:
        if key not in allowed:
            raise BodyRefused(codes.BODY_UNKNOWN_KEY)


def _is_bool(v: Any) -> bool:
    return isinstance(v, bool)


def _is_int(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_number(v: Any) -> bool:
    return (isinstance(v, (int, float))) and not isinstance(v, bool)


def _string(v: Any) -> str:
    if not isinstance(v, str):
        raise _invalid()
    return v


def _object(v: Any) -> dict:
    if not isinstance(v, dict):
        raise _invalid()
    return v


def _list(v: Any, limit: int) -> list:
    if not isinstance(v, list) or len(v) > limit:
        raise _invalid()
    return v


def _content(v: Any) -> Any:
    if v is None or isinstance(v, str):
        return v
    parts = _list(v, MAX_PARTS)
    out = []
    for part in parts:
        part = _object(part)
        if part.get("type") != "text":
            raise BodyRefused(codes.BODY_CONTENT_REFUSED)
        _only_keys(part, {"type", "text"})
        out.append({"type": "text", "text": _string(part.get("text"))})
    return out


def _tool_call(v: Any) -> dict:
    call = _object(v)
    _only_keys(call, {"id", "type", "function"})
    if call.get("type") != "function":
        raise _invalid()
    fn = _object(call.get("function"))
    _only_keys(fn, {"name", "arguments"})
    name = _string(fn.get("name"))
    if not TOOL_NAME_RE.fullmatch(name):
        raise _invalid()
    call_id = _string(call.get("id"))
    if not ID_RE.fullmatch(call_id):
        raise _invalid()
    return {"id": call_id, "type": "function", "function": {"name": name, "arguments": _string(fn.get("arguments"))}}


def _message(v: Any) -> dict:
    msg = _object(v)
    _only_keys(msg, MESSAGE_KEYS)
    role = msg.get("role")
    if not isinstance(role, str) or role not in ROLES:
        raise _invalid()
    out: dict[str, Any] = {}
    for key, value in msg.items():
        if key == "role":
            out[key] = role
        elif key == "content":
            out[key] = _content(value)
        elif key == "name":
            if not TOOL_NAME_RE.fullmatch(_string(value)):
                raise _invalid()
            out[key] = value
        elif key == "tool_calls":
            if role != "assistant":
                raise _invalid()
            out[key] = [_tool_call(c) for c in _list(value, MAX_TOOL_CALLS)]
        elif key == "tool_call_id":
            if role != "tool" or not ID_RE.fullmatch(_string(value)):
                raise _invalid()
            out[key] = value
        else:  # reasoning_content / reasoning / reasoning_text
            if role != "assistant":
                raise _invalid()
            out[key] = _string(value)
    if role == "tool" and "tool_call_id" not in out:
        raise _invalid()
    return out


def _local_pointer(value: Any) -> bool:
    if not isinstance(value, str) or not (value == "#" or value.startswith("#/")):
        return False
    return ".." not in value.split("/")


def _schema(schema: dict) -> dict:
    """A tool's parameter schema is text for the model. It may point only
    inside itself; size and depth are bounded. Walks iteratively.

    Inside ``properties``/``patternProperties``/``$defs``/``definitions`` the
    keys are names, not keywords, so a property named ``$ref`` is data.
    """
    nodes = 0
    stack: list[tuple[Any, int, bool]] = [(schema, 1, False)]  # (value, depth, keys_are_names)
    while stack:
        value, depth, keys_are_names = stack.pop()
        nodes += 1
        if nodes > MAX_SCHEMA_NODES or depth > MAX_SCHEMA_DEPTH:
            raise BodyRefused(codes.BODY_SCHEMA_REFUSED)
        if isinstance(value, dict):
            for key, item in value.items():
                if not keys_are_names and key in SCHEMA_REF_KEYWORDS and not _local_pointer(item):
                    raise BodyRefused(codes.BODY_SCHEMA_REFUSED)
                names_below = not keys_are_names and key in ("properties", "patternProperties", "$defs", "definitions")
                stack.append((item, depth + 1, names_below))
        elif isinstance(value, list):
            for item in value:
                stack.append((item, depth + 1, False))
    return schema


def _tool(v: Any) -> dict:
    tool = _object(v)
    _only_keys(tool, {"type", "function"})
    if tool.get("type") != "function":
        raise _invalid()
    fn = _object(tool.get("function"))
    _only_keys(fn, {"name", "description", "parameters", "strict"})
    name = _string(fn.get("name"))
    if not TOOL_NAME_RE.fullmatch(name):
        raise _invalid()
    out_fn: dict[str, Any] = {}
    for key, value in fn.items():
        if key == "name":
            out_fn[key] = name
        elif key == "description":
            out_fn[key] = _string(value)
        elif key == "parameters":
            out_fn[key] = _schema(_object(value))
        else:
            if not _is_bool(value):
                raise _invalid()
            out_fn[key] = value
    return {"type": "function", "function": out_fn}


def _tool_choice(v: Any) -> Any:
    if isinstance(v, str):
        if v not in ("none", "auto", "required"):
            raise _invalid()
        return v
    choice = _object(v)
    _only_keys(choice, {"type", "function"})
    if choice.get("type") != "function":
        raise _invalid()
    fn = _object(choice.get("function"))
    _only_keys(fn, {"name"})
    name = _string(fn.get("name"))
    if not TOOL_NAME_RE.fullmatch(name):
        raise _invalid()
    return {"type": "function", "function": {"name": name}}


def _stop_string(v: Any) -> str:
    s = _string(v)
    if len(s) > MAX_STOP_LENGTH:
        raise _invalid()
    return s


def _stop(v: Any) -> Any:
    if isinstance(v, str):
        return _stop_string(v)
    items = _list(v, MAX_STOP)
    return [_stop_string(s) for s in items]


def _value(key: str, value: Any) -> Any:
    if key == "messages":
        items = _list(value, MAX_MESSAGES)
        if not items:
            raise _invalid()
        return [_message(m) for m in items]
    if key == "tools":
        return [_tool(t) for t in _list(value, MAX_TOOLS)]
    if key == "tool_choice":
        return _tool_choice(value)
    if key == "stop":
        return _stop(value)
    if key == "stream_options":
        opts = _object(value)
        _only_keys(opts, {"include_usage"})
        if "include_usage" in opts and not _is_bool(opts["include_usage"]):
            raise _invalid()
        return dict(opts)
    if key == "chat_template_kwargs":
        kwargs = _object(value)
        _only_keys(kwargs, CHAT_TEMPLATE_KWARGS)
        if not all(_is_bool(x) for x in kwargs.values()):
            raise _invalid()
        return dict(kwargs)
    if key == "reasoning_effort":
        if not isinstance(value, str) or value not in REASONING_EFFORTS:
            raise _invalid()
        return value
    if key == "seed":
        if not _is_int(value):
            raise _invalid()
        return value
    if key in _BOOL_KEYS:
        if not _is_bool(value):
            raise _invalid()
        return value
    if key in _NUMBER_KEYS:
        if not _is_number(value):
            raise _invalid()
        return value
    if key in _POSITIVE_INT_KEYS:
        if not _is_int(value) or value < 1:
            raise _invalid()
        return value
    if key in _BOUNDED_INT_KEYS:
        if not _is_int(value) or not 1 <= value <= _BOUNDED_INT_KEYS[key]:
            raise _invalid()
        return value
    # Unreachable: every key of TOP_LEVEL_KEYS has a branch above, and the
    # caller refuses keys outside it (the one allow-list check).
    raise AssertionError("TOP_LEVEL_KEYS and the validators disagree")


def openai_text_only(body: bytes, *, model: str) -> bytes:
    """Client bytes → the re-serialised body the guard forwards."""
    return _openai_text_only(body, model=model).body


def _openai_text_only(body: bytes, *, model: str) -> FilteredBody:
    try:
        doc = loads_strict(body, max_depth=MAX_DEPTH)
    except StrictJsonError as exc:
        raise BodyRefused(exc.code) from None
    if not isinstance(doc, dict):
        raise _invalid()
    if "model" in doc and not isinstance(doc["model"], str):
        raise _invalid()
    if "messages" not in doc:
        raise _invalid()
    out: dict[str, Any] = {"model": model}
    for key, value in doc.items():
        if key == "model":
            continue
        if key not in TOP_LEVEL_KEYS:
            raise BodyRefused(codes.BODY_UNKNOWN_KEY)
        out[key] = _value(key, value)
    return FilteredBody(body=dumps_canonical(out), stream=out.get("stream") is True)


# ── MC write routes of a sealed place (ADR-110 §5, write routes 1–3) ─────────
#
# A sealed container calls three MC write routes itself: the heartbeat (its
# bridge) and the two own-chat routes of the omp chat daemon. Each body is
# rebuilt from a closed schema — the backend's own models are the ceiling, the
# rule is narrower where the backend would accept more (the heartbeat's free
# ``task_id`` / ``attempt_id`` / ``context_pct`` never leave a sealed place).
# ``model`` is the binding's model id; MC bodies ignore it.

#: ``routers/agents.py`` SEALED_HEARTBEAT_STATUSES — the two-value enum.
HEARTBEAT_STATUSES = frozenset({"idle", "working"})
#: ``services/chat_record.py`` NATIVE_ID_PATTERN.
NATIVE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,199}")
SWITCH_STATUSES = frozenset({"done", "failed"})
#: ``services/chat_switch.py`` REPORTABLE_CODES — an enum, never free text
#: (a test holds the two equal). The bridge's free ``detail`` is dropped.
SWITCH_ERROR_CODES = frozenset({"process_start_failed", "new_session_failed", "model_unreachable",
                                "provider_error"})
MAX_REAL_TOKENS = 1 << 40
MC_BODY_MAX_DEPTH = 4


def _mc_doc(body: bytes) -> dict:
    try:
        doc = loads_strict(body, max_depth=MC_BODY_MAX_DEPTH)
    except StrictJsonError as exc:
        raise BodyRefused(exc.code) from None
    if not isinstance(doc, dict):
        raise _invalid()
    return doc


def _native_id(v: Any) -> str:
    if not isinstance(v, str) or not NATIVE_ID_RE.fullmatch(v):
        raise _invalid()
    return v


def _mc_heartbeat(body: bytes, *, model: str = "") -> FilteredBody:
    """``POST /api/v1/agent/me/heartbeat``: ``{"status": "idle"|"working"}``
    and nothing else."""
    doc = _mc_doc(body)
    _only_keys(doc, {"status"})
    if doc.get("status") not in HEARTBEAT_STATUSES:
        raise _invalid()
    return FilteredBody(body=dumps_canonical({"status": doc["status"]}), stream=False)


def _mc_native_session(body: bytes, *, model: str = "") -> FilteredBody:
    """``PUT …/chats/{chat_id}/native-session``: ``{"nativeSessionId": id}``."""
    doc = _mc_doc(body)
    _only_keys(doc, {"nativeSessionId"})
    if "nativeSessionId" not in doc:
        raise _invalid()
    return FilteredBody(body=dumps_canonical({"nativeSessionId": _native_id(doc["nativeSessionId"])}),
                        stream=False)


def _mc_switch_result(body: bytes, *, model: str = "") -> FilteredBody:
    """``PUT …/chats/{chat_id}/switch/{event_id}/result``: ``status``, and
    optionally ``nativeSessionId``, ``nativeResume``, ``realTokens`` and
    ``error: {code, detail?}`` — the fields of the backend's
    ``SwitchResultBody``, each re-checked; ``error.code`` is one of
    ``SWITCH_ERROR_CODES`` and ``error.detail`` is dropped."""
    doc = _mc_doc(body)
    _only_keys(doc, {"status", "nativeSessionId", "nativeResume", "realTokens", "error"})
    if doc.get("status") not in SWITCH_STATUSES:
        raise _invalid()
    out: dict[str, Any] = {"status": doc["status"]}
    if doc.get("nativeSessionId") is not None:
        out["nativeSessionId"] = _native_id(doc["nativeSessionId"])
    if "nativeResume" in doc:
        if not _is_bool(doc["nativeResume"]):
            raise _invalid()
        out["nativeResume"] = doc["nativeResume"]
    if doc.get("realTokens") is not None:
        tokens = doc["realTokens"]
        if not _is_int(tokens) or not 0 <= tokens <= MAX_REAL_TOKENS:
            raise _invalid()
        out["realTokens"] = tokens
    if doc.get("error") is not None:
        err = _object(doc["error"])
        _only_keys(err, {"code", "detail"})
        code = err.get("code")
        if not isinstance(code, str) or code not in SWITCH_ERROR_CODES:
            raise _invalid()
        # ``detail`` is the bridge's free text: it never leaves the place.
        out["error"] = {"code": code}
    return FilteredBody(body=dumps_canonical(out), stream=False)


# ── write route 4 (ADR-110 §5/§8, PR 3b) ─────────────────────────────────────
#
# ``POST /api/v1/agent/boards/{board_id}/approvals`` from a sealed place:
# ``{"action_type": <registered kind>, "payload": {...}}`` and nothing else —
# the server sets every other field (agent, board, task, confidence, expiry,
# description), so the rule never forwards one. Each kind's payload is a
# closed schema, a copy of ``services/request_kinds/right_hand.py`` (the guard
# imports nothing from the backend; ``tests/test_request_kinds_route4.py``
# holds the two equal). The profile line that lets a sealed container reach
# the route lands with its caller, ``mc_request`` (ADR-110 §5, PR 7b).

#: right_hand.MAX_TEXT / COMMAND_PREFIXES / _CONTROL / _HIDDEN_CATEGORIES
REQUEST_MAX_TEXT = 800
REQUEST_COMMAND_PREFIXES = ("/", "!")
_REQUEST_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_REQUEST_HIDDEN_CATEGORIES = frozenset({"Cf", "Zl", "Zp", "Cs", "Co"})
_UUID_RE = re.compile(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}")
#: kind → (id field, carries text)
REQUEST_KINDS: dict[str, tuple[str, bool]] = {
    "chat_send": ("chat_id", True),
    "chat_new": ("agent_id", True),
    "host_wake": ("host_id", False),
}


def _request_text(v: Any) -> str:
    if (not isinstance(v, str) or not v.strip() or len(v) > REQUEST_MAX_TEXT
            or _REQUEST_CONTROL.search(v)
            or any(unicodedata.category(ch) in _REQUEST_HIDDEN_CATEGORIES for ch in v)
            or unicodedata.normalize("NFKC", v.lstrip())[:1] in REQUEST_COMMAND_PREFIXES):
        raise _invalid()
    return v


def _mc_request(body: bytes, *, model: str = "") -> FilteredBody:
    """``POST /api/v1/agent/boards/{board_id}/approvals``: a registered
    request kind and its closed payload; every other key is refused."""
    doc = _mc_doc(body)
    _only_keys(doc, {"action_type", "payload"})
    kind = doc.get("action_type")
    if not isinstance(kind, str) or kind not in REQUEST_KINDS:
        raise _invalid()
    id_field, with_text = REQUEST_KINDS[kind]
    payload = _object(doc.get("payload"))
    _only_keys(payload, {id_field, "text"} if with_text else {id_field})
    target = payload.get(id_field)
    if not isinstance(target, str) or not _UUID_RE.fullmatch(target):
        raise _invalid()
    out_payload: dict[str, Any] = {id_field: target.lower()}
    if with_text:
        out_payload["text"] = _request_text(payload.get("text"))
    return FilteredBody(body=dumps_canonical({"action_type": kind, "payload": out_payload}), stream=False)


#: ``place_install.PACKAGE_RE`` (the guard imports nothing from the backend;
#: tests/test_place_install.py holds the two equal).
PACKAGE_RE = re.compile(r"[a-z0-9][a-z0-9+.-]{0,61}[a-z0-9+.](?:=[A-Za-z0-9.+~:-]{1,64})?")
MAX_PACKAGES = 20


def _mc_place_install(body: bytes, *, model: str = "") -> FilteredBody:
    """``POST …/agent/me/place/install``: ``{"packages": [name, …]}``, 1 to
    20 Debian names, each ``name`` or ``name=version``; nothing else."""
    doc = _mc_doc(body)
    _only_keys(doc, {"packages"})
    names = doc.get("packages")
    if (not isinstance(names, list) or not 1 <= len(names) <= MAX_PACKAGES
            or not all(isinstance(n, str) and PACKAGE_RE.fullmatch(n) for n in names)):
        raise _invalid()
    return FilteredBody(body=dumps_canonical({"packages": names}), stream=False)


BodyFilter = Callable[..., FilteredBody]

BODY_FILTERS: dict[str, BodyFilter] = {
    "openai.text_only": _openai_text_only,
    "mc.heartbeat": _mc_heartbeat,
    "mc.native_session": _mc_native_session,
    "mc.switch_result": _mc_switch_result,
    "mc.request": _mc_request,
    "mc.place_install": _mc_place_install,
}
