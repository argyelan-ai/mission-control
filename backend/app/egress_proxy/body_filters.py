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

``openai.text_and_images`` shares that parser and additionally accepts
``image_url`` parts in ``user`` and ``tool`` messages. A picture is embedded
data only (``data:image/(png|jpeg|webp|gif);base64,…``): the bytes are decoded
once, checked against the signature of the named type, bounded in size and
count, and rebuilt as the checked text. An address (http, https, file, another
data type or parameters) is refused, so the model server never fetches an
address for the workload.

The key list was fixed against what the omp harness's OpenAI-completions
provider sends (sampling scalars, tools, the thinking switches for Qwen-style
templates) plus the one key MC's own omp model config adds
(``thinking_budget``, through ``compat.extraBody``); provider-routing and cloud-only keys (``provider``,
``service_tier``, ``thinking``, ``reasoning``) are not in it. A harness
update that sends a new key gets a visible 400 and needs a reviewed change
here (ADR-114, Consequences).
"""
from __future__ import annotations

import base64
import re
import struct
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
# Embedded pictures: at most 8 MiB decoded for one picture. A request carries
# the whole conversation, so the count is a wide bound (a tight one would stop
# a chat for good at its next picture); what bounds the size is the profile's
# max_request_body (16 MiB). No regular expression runs over base64 text.
MAX_IMAGE_BYTES = 8 * 1024 * 1024
# A small compressed picture can declare enormous dimensions; a shared model
# server that decodes it allocates width × height × channels. 50 M pixels is
# far above a normal picture and bounds that allocation, and 16,384 per side
# stops an extreme aspect ratio from slipping under the pixel product.
MAX_IMAGE_PIXELS = 50_000_000
MAX_IMAGE_SIDE = 16_384
MAX_IMAGES = 100
# All pictures of one request together, or a hundred small files of the size
# above would still add up. Forty phone photos fit (a chat resends its history).
MAX_REQUEST_PIXELS = 500_000_000
IMAGE_ROLES = frozenset({"user", "tool"})
IMAGE_DETAILS = frozenset({"auto", "low", "high"})
_IMAGE_DATA_HEADERS = {
    "data:image/png;base64": "png",
    "data:image/jpeg;base64": "jpeg",
    "data:image/webp;base64": "webp",
    "data:image/gif;base64": "gif",
}
_MAX_IMAGE_B64 = ((MAX_IMAGE_BYTES + 2) // 3) * 4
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


@dataclass
class _ContentRules:
    allow_images: bool
    images: int = 0
    pixels: int = 0


def _image_signature_ok(kind: str, data: bytes) -> bool:
    if kind == "png":
        return data.startswith(b"\x89PNG\r\n\x1a\n")
    if kind == "jpeg":
        return data.startswith(b"\xff\xd8\xff")
    if kind == "gif":
        return data[:6] in (b"GIF87a", b"GIF89a")
    return len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP"


def _gif_size(data: bytes) -> tuple[int, int] | None:
    """The logical screen, and only when every frame lies inside it: a decoder
    enlarges the picture for a frame that does not. Anything between the blocks
    is refused, as a decoder skips it and finds the frame behind it."""
    n = len(data)
    if n < 13 or data[:6] not in (b"GIF87a", b"GIF89a"):
        return None
    width, height, flags = struct.unpack_from("<HHB", data, 6)
    i = 13 + (3 << ((flags & 7) + 1) if flags & 0x80 else 0)
    frames = 0
    while i < n and data[i] != 0x3B:
        if data[i] == 0x21:  # an extension: its label, then its blocks
            i += 2
        elif data[i] == 0x2C and i + 10 <= n:
            left, top, w, h, local = struct.unpack_from("<HHHHB", data, i + 1)
            if left + w > width or top + h > height:
                return None
            frames += 1
            i += 11 + (3 << ((local & 7) + 1) if local & 0x80 else 0)  # with the code size
        else:
            return None
        while i < n and data[i]:
            i += data[i] + 1
        i += 1
    return (width, height) if frames else None


def _webp_size(data: bytes) -> tuple[int, int] | None:
    if len(data) < 16 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return None
    fourcc = data[12:16]
    if fourcc == b"VP8 ":
        if len(data) < 30 or data[23:26] != b"\x9d\x01\x2a":
            return None
        width, height = struct.unpack_from("<HH", data, 26)
        return width & 0x3FFF, height & 0x3FFF
    if fourcc == b"VP8L":
        if len(data) < 25 or data[20] != 0x2F:
            return None
        bits = struct.unpack_from("<I", data, 21)[0]
        return (bits & 0x3FFF) + 1, ((bits >> 14) & 0x3FFF) + 1
    if fourcc == b"VP8X":
        if len(data) < 30:
            return None
        return (int.from_bytes(data[24:27], "little") + 1,
                int.from_bytes(data[27:30], "little") + 1)
    return None


def _jpeg_size(data: bytes) -> tuple[int, int] | None:
    n = len(data)
    if n < 4 or data[:2] != b"\xff\xd8":
        return None
    i = 2
    while i < n:
        if data[i] != 0xFF:
            return None
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            return None
        marker = data[i]
        i += 1
        if marker in (0xD8, 0xD9, 0xDA):
            return None
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            return None
        length = struct.unpack_from(">H", data, i)[0]
        if length < 2:
            return None
        end = i + length
        if end > n:
            return None
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if length < 7:
                return None
            height = struct.unpack_from(">H", data, i + 3)[0]
            width = struct.unpack_from(">H", data, i + 5)[0]
            return width, height
        i = end
    return None


def _image_size(kind: str, data: bytes) -> tuple[int, int] | None:
    if kind == "png":
        if len(data) < 24 or data[:8] != b"\x89PNG\r\n\x1a\n":
            return None
        if data[12:16] != b"IHDR" or struct.unpack_from(">I", data, 8)[0] != 13:
            return None
        width, height = struct.unpack_from(">II", data, 16)
    elif kind == "gif":
        size = _gif_size(data)
        if size is None:
            return None
        width, height = size
    elif kind == "webp":
        size = _webp_size(data)
        if size is None:
            return None
        width, height = size
    elif kind == "jpeg":
        size = _jpeg_size(data)
        if size is None:
            return None
        width, height = size
    else:
        return None
    if width <= 0 or height <= 0:
        return None
    return width, height


def _check_image_url(url: str) -> tuple[str, int]:
    """The address as it came, and the picture's pixels."""
    header, comma, payload = url.partition(",")
    kind = _IMAGE_DATA_HEADERS.get(header) if comma else None
    if kind is None or not payload or len(payload) > _MAX_IMAGE_B64:
        raise BodyRefused(codes.BODY_CONTENT_REFUSED)
    try:
        data = base64.b64decode(payload, validate=True)
    except ValueError:
        raise BodyRefused(codes.BODY_CONTENT_REFUSED) from None
    if not data or len(data) > MAX_IMAGE_BYTES or not _image_signature_ok(kind, data):
        raise BodyRefused(codes.BODY_CONTENT_REFUSED)
    size = _image_size(kind, data)
    if size is None:
        raise BodyRefused(codes.BODY_CONTENT_REFUSED)
    width, height = size
    if width > MAX_IMAGE_SIDE or height > MAX_IMAGE_SIDE or width * height > MAX_IMAGE_PIXELS:
        raise BodyRefused(codes.BODY_CONTENT_REFUSED)
    return url, width * height


def _image_part(part: dict, *, role: str, rules: _ContentRules) -> dict:
    if role not in IMAGE_ROLES:
        raise BodyRefused(codes.BODY_CONTENT_REFUSED)
    rules.images += 1
    if rules.images > MAX_IMAGES:
        raise BodyRefused(codes.BODY_CONTENT_REFUSED)
    _only_keys(part, {"type", "image_url"})
    image = _object(part.get("image_url"))
    _only_keys(image, {"url", "detail"})
    url, pixels = _check_image_url(_string(image.get("url")))
    rules.pixels += pixels
    if rules.pixels > MAX_REQUEST_PIXELS:
        raise BodyRefused(codes.BODY_CONTENT_REFUSED)
    out_image: dict[str, Any] = {"url": url}
    if "detail" in image:
        detail = image["detail"]
        if not isinstance(detail, str) or detail not in IMAGE_DETAILS:
            raise _invalid()
        out_image["detail"] = detail
    return {"type": "image_url", "image_url": out_image}


def _content(v: Any, *, role: str, rules: _ContentRules) -> Any:
    if v is None or isinstance(v, str):
        return v
    parts = _list(v, MAX_PARTS)
    out = []
    for part in parts:
        part = _object(part)
        kind = part.get("type")
        if kind == "text":
            _only_keys(part, {"type", "text"})
            out.append({"type": "text", "text": _string(part.get("text"))})
        elif kind == "image_url" and rules.allow_images:
            out.append(_image_part(part, role=role, rules=rules))
        else:
            raise BodyRefused(codes.BODY_CONTENT_REFUSED)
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


def _message(v: Any, rules: _ContentRules) -> dict:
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
            out[key] = _content(value, role=role, rules=rules)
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


def _value(key: str, value: Any, rules: _ContentRules) -> Any:
    if key == "messages":
        items = _list(value, MAX_MESSAGES)
        if not items:
            raise _invalid()
        return [_message(m, rules) for m in items]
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
    return _openai_chat(body, model=model, allow_images=False)


def openai_text_and_images(body: bytes, *, model: str) -> bytes:
    """Client bytes → the re-serialised body the guard forwards."""
    return _openai_text_and_images(body, model=model).body


def _openai_text_and_images(body: bytes, *, model: str) -> FilteredBody:
    return _openai_chat(body, model=model, allow_images=True)


def _openai_chat(body: bytes, *, model: str, allow_images: bool) -> FilteredBody:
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
    rules = _ContentRules(allow_images=allow_images)
    out: dict[str, Any] = {"model": model}
    for key, value in doc.items():
        if key == "model":
            continue
        if key not in TOP_LEVEL_KEYS:
            raise BodyRefused(codes.BODY_UNKNOWN_KEY)
        out[key] = _value(key, value, rules)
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
    "openai.text_and_images": _openai_text_and_images,
    "mc.heartbeat": _mc_heartbeat,
    "mc.native_session": _mc_native_session,
    "mc.switch_result": _mc_switch_result,
    "mc.request": _mc_request,
    "mc.place_install": _mc_place_install,
}
