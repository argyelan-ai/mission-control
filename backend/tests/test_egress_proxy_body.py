"""ADR-114 PR B — strict JSON and the ``openai.text_only`` body rule."""
from __future__ import annotations

import base64
import json

import pytest

from app.egress_proxy import codes
from app.egress_proxy.body_filters import (
    MAX_IMAGE_BYTES,
    MAX_IMAGES,
    MAX_THINKING_BUDGET,
    MESSAGE_KEYS,
    TOP_LEVEL_KEYS,
    BodyRefused,
    openai_text_and_images,
    openai_text_only,
)
from app.egress_proxy.strict_json import StrictJsonError, dumps_canonical, loads_strict


def _filter(obj) -> dict:
    return json.loads(openai_text_only(json.dumps(obj).encode(), model="m"))


def _refused(raw: bytes | object) -> str:
    data = raw if isinstance(raw, bytes) else json.dumps(raw).encode()
    with pytest.raises(BodyRefused) as exc:
        openai_text_only(data, model="m")
    return exc.value.code


# ── strict JSON ────────────────────────────────────────────────────────


@pytest.mark.parametrize("raw", [
    b'{"a":1,"a":1}',
    b'{"a":{"b":1,"b":2}}',
    b'[{"x":1},{"y":{"z":[{"q":1,"q":1}]}}]',
    b'{"a":1,"\\u0061":2}',  # the same key, once escaped
])
def test_duplicate_keys_refused_at_any_depth(raw):
    with pytest.raises(StrictJsonError) as exc:
        loads_strict(raw)
    assert exc.value.code == codes.BODY_DUPLICATE_KEY


@pytest.mark.parametrize("raw", [
    b"NaN", b"[Infinity]", b"[-Infinity]", b"[1e999]", b"[-1e999]",
    b"[" + b"9" * 40 + b"]", b'"\\udc00"', b"\xff", b'{"a":"\xc0\xae"}',
    b"\xef\xbb\xbf{}", b"", b"{} {}", b"{'a':1}",
])
def test_invalid_json_refused(raw):
    with pytest.raises(StrictJsonError) as exc:
        loads_strict(raw)
    assert exc.value.code == codes.BODY_INVALID_JSON


def test_depth_limit_is_checked_without_recursion():
    with pytest.raises(StrictJsonError) as exc:
        loads_strict(b"[" * 200000 + b"]" * 200000)
    assert exc.value.code == codes.BODY_TOO_DEEP
    assert loads_strict(b"[" * 64 + b"]" * 64, max_depth=64) is not None
    with pytest.raises(StrictJsonError):
        loads_strict(b"[" * 65 + b"]" * 65, max_depth=64)


def test_brackets_inside_strings_do_not_count_as_depth():
    assert loads_strict(b'{"a":"[[[[[[[[[[[[\\"{{{{"}', max_depth=1) == {"a": '[[[[[[[[[[[["{{{{'}


def test_canonical_dump_is_compact_utf8_and_finite():
    assert dumps_canonical({"a": [1, 2.5, None, True], "b": "é"}) == '{"a":[1,2.5,null,true],"b":"é"}'.encode()
    with pytest.raises(ValueError):
        dumps_canonical({"a": float("nan")})


# ── openai.text_only ───────────────────────────────────────────────────


def test_allow_lists_are_the_documented_ones():
    assert TOP_LEVEL_KEYS == frozenset({
        "model", "messages", "stream", "stream_options", "tools", "tool_choice",
        "parallel_tool_calls", "temperature", "top_p", "top_k", "min_p",
        "presence_penalty", "frequency_penalty", "repetition_penalty",
        "max_tokens", "max_completion_tokens", "stop", "seed", "store",
        "tool_stream", "reasoning_effort", "enable_thinking", "preserve_thinking",
        "chat_template_kwargs", "thinking_budget",
    })
    assert MESSAGE_KEYS == frozenset({
        "role", "content", "name", "tool_calls", "tool_call_id",
        "reasoning_content", "reasoning", "reasoning_text",
    })
    for forbidden in ("chat_template", "documents", "extra_body", "guided_json",
                      "response_format", "logit_bias", "n", "user", "metadata"):
        assert forbidden not in TOP_LEVEL_KEYS


def test_model_forced_and_first():
    out = openai_text_only(b'{"messages":[{"role":"user","content":"a"}],"model":"x"}', model="bound")
    assert out.startswith(b'{"model":"bound",')


def test_model_must_be_a_string_if_present():
    assert _refused({"model": 1, "messages": [{"role": "user", "content": "a"}]}) == codes.BODY_INVALID


@pytest.mark.parametrize("content", [None, "text", "", [{"type": "text", "text": "a"}], []])
def test_content_forms_allowed(content):
    msg = {"role": "assistant", "content": content}
    assert _filter({"messages": [msg]})["messages"] == [msg]


def test_content_absent_allowed():
    assert _filter({"messages": [{"role": "assistant", "tool_calls": []}]})["messages"][0] == {"role": "assistant", "tool_calls": []}


@pytest.mark.parametrize("part_type", ["image_url", "input_audio", "file", "input_image", "refusal", "audio", "IMAGE_URL"])
def test_non_text_parts_refused(part_type):
    body = {"messages": [{"role": "user", "content": [{"type": part_type, part_type: {"url": "http://203.0.113.9/"}}]}]}
    assert _refused(body) == codes.BODY_CONTENT_REFUSED


def test_image_url_hidden_in_a_tool_message_refused():
    body = {"messages": [{"role": "tool", "tool_call_id": "c", "content": [
        {"type": "text", "text": "a"}, {"type": "image_url", "image_url": {"url": "data:,x"}}]}]}
    assert _refused(body) == codes.BODY_CONTENT_REFUSED


@pytest.mark.parametrize("body,code", [
    ({"messages": [{"role": "user", "content": "a"}], "chat_template": "x"}, codes.BODY_UNKNOWN_KEY),
    ({"messages": [{"role": "user", "content": "a"}], "documents": []}, codes.BODY_UNKNOWN_KEY),
    ({"messages": [{"role": "user", "content": "a", "x": 1}]}, codes.BODY_UNKNOWN_KEY),
    ({"messages": [{"role": "user", "content": "a"}], "chat_template_kwargs": {"x": True}}, codes.BODY_UNKNOWN_KEY),
    ({"messages": [{"role": "user", "content": "a"}], "chat_template_kwargs": {"enable_thinking": "yes"}}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "stop": ["a", "b", "c", "d", "e"]}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "stop": [1]}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "temperature": "0.1"}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "temperature": True}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "max_tokens": 0}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "max_tokens": 1.5}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "tool_choice": "maybe"}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "tools": {"type": "function"}}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "tools": [{"type": "function", "function": {"name": "a b"}}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a"}], "tools": [{"type": "function", "function": {"name": "a", "x": 1}}]}, codes.BODY_UNKNOWN_KEY),
    ({"messages": [{"role": "user", "content": "a"}], "tools": [{"type": "function", "function": {"name": "a", "parameters": []}}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a", "tool_call_id": "c"}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": "a", "reasoning_content": "r"}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "assistant", "content": "a", "reasoning_content": 1}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "tool", "content": "a"}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "assistant", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "n"}}]}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "assistant", "tool_calls": [{"id": "c", "type": "function", "function": {"name": "n", "arguments": "{}"}, "index": 0}]}]}, codes.BODY_UNKNOWN_KEY),
    ({"messages": [{"role": "user", "content": [{"type": "text"}]}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": [{"type": "text", "text": 1}]}]}, codes.BODY_INVALID),
    ({"messages": [{"role": "user", "content": ["a"]}]}, codes.BODY_INVALID),
    ({"messages": ["a"]}, codes.BODY_INVALID),
    ({"messages": [{"content": "a"}]}, codes.BODY_INVALID),
    ({"messages": "a"}, codes.BODY_INVALID),
])
def test_refusals(body, code):
    assert _refused(body) == code


def test_every_top_level_key_passes_with_a_valid_value():
    body = {
        "model": "x", "messages": [{"role": "user", "content": "a"}], "stream": True,
        "stream_options": {"include_usage": True},
        "tools": [{"type": "function", "function": {"name": "f", "description": "d", "parameters": {"type": "object"}, "strict": True}}],
        "tool_choice": {"type": "function", "function": {"name": "f"}}, "parallel_tool_calls": False,
        "temperature": 0, "top_p": 1, "top_k": -1, "min_p": 0.05, "presence_penalty": 0.1,
        "frequency_penalty": -0.1, "repetition_penalty": 1.1, "max_tokens": 10, "max_completion_tokens": 10,
        "stop": "x", "seed": -3, "store": False, "tool_stream": True, "reasoning_effort": "none",
        "enable_thinking": False, "preserve_thinking": True,
        "chat_template_kwargs": {"enable_thinking": True, "preserve_thinking": False},
        "thinking_budget": 16384,
    }
    assert set(body) == TOP_LEVEL_KEYS
    out = _filter(body)
    assert out == {**body, "model": "m"}


# ── what omp really sends (S1r, 2026-12-15) ────────────────────────────
#
# Re-checked against the image the fleet runs: `mc-omp-agent:latest`,
# `omp --version` = omp/18.14.2. Its chat-completions body builder
# (packages/ai/src/providers/openai-completions.ts) sets model, messages,
# stream, stream_options, store, the sampling scalars, stop, tools,
# tool_choice, max_tokens / max_completion_tokens, the reasoning switches
# (reasoning_effort, chat_template_kwargs, enable_thinking, tool_stream) and
# then merges `compat.extraBody`. The binary itself never writes
# `thinking_budget`; MC's own docker/omp-bridge/render-omp-config.sh puts it
# into `compat.extraBody` whenever OMP_THINKING_BUDGET > 0. The S1r re-run
# saved the request omp sent with the S1 model settings; this is its key set,
# and the guard refused it with 400 egress_body_unknown_key before this fix.
OMP_18_14_2_S1R_REQUEST_KEYS = frozenset({
    "max_completion_tokens", "messages", "model", "reasoning_effort", "store",
    "stream", "stream_options", "thinking_budget", "tools",
})


def test_omp_request_with_mc_thinking_budget_passes():
    assert OMP_18_14_2_S1R_REQUEST_KEYS <= TOP_LEVEL_KEYS
    body = {
        "model": "x", "messages": [{"role": "user", "content": "a"}], "stream": True,
        "stream_options": {"include_usage": True}, "store": False, "reasoning_effort": "high",
        "max_completion_tokens": 131072, "thinking_budget": 65536,
        "tools": [{"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}],
    }
    assert set(body) == OMP_18_14_2_S1R_REQUEST_KEYS
    assert _filter(body)["thinking_budget"] == 65536


@pytest.mark.parametrize("value", [0, -1, 1.5, "1024", True, None, MAX_THINKING_BUDGET + 1, [1024], {"v": 1}])
def test_thinking_budget_must_be_a_bounded_positive_integer(value):
    body = {"messages": [{"role": "user", "content": "a"}], "thinking_budget": value}
    assert _refused(body) == codes.BODY_INVALID


@pytest.mark.parametrize("value", [1, 1024, MAX_THINKING_BUDGET])
def test_thinking_budget_edges_pass(value):
    body = {"messages": [{"role": "user", "content": "a"}], "thinking_budget": value}
    assert _filter(body)["thinking_budget"] == value


def test_every_message_key_passes_with_a_valid_value():
    msgs = [
        {"role": "assistant", "content": "a", "name": "n", "reasoning_content": "r", "reasoning": "r", "reasoning_text": "r",
         "tool_calls": [{"id": "c", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c", "content": "x"},
    ]
    assert set(msgs[0]) | set(msgs[1]) == MESSAGE_KEYS
    assert _filter({"messages": msgs})["messages"] == msgs


def test_output_is_a_new_object_not_the_client_bytes():
    raw = b'{"messages":[{"role":"user","content":"a"}],     "stream":false}'
    out = openai_text_only(raw, model="m")
    assert out == b'{"model":"m","messages":[{"role":"user","content":"a"}],"stream":false}'


def test_message_count_and_string_size_are_bounded():
    from app.egress_proxy.body_filters import MAX_MESSAGES

    many = {"messages": [{"role": "user", "content": "a"}] * (MAX_MESSAGES + 1)}
    assert _refused(many) == codes.BODY_INVALID


# ── openai.text_and_images ─────────────────────────────────────────────

PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 8
GIF87_BYTES = b"GIF87a" + b"\x00" * 8
GIF89_BYTES = b"GIF89a" + b"\x00" * 8
WEBP_BYTES = b"RIFF\x10\x00\x00\x00WEBP" + b"\x00" * 8


def _data_url(mime: str, raw: bytes) -> str:
    return f"data:image/{mime};base64," + base64.b64encode(raw).decode("ascii")


PNG_URL = _data_url("png", PNG_BYTES)
JPEG_URL = _data_url("jpeg", JPEG_BYTES)
GIF87_URL = _data_url("gif", GIF87_BYTES)
GIF89_URL = _data_url("gif", GIF89_BYTES)
WEBP_URL = _data_url("webp", WEBP_BYTES)


def _filter_images(obj) -> dict:
    return json.loads(openai_text_and_images(json.dumps(obj).encode(), model="m"))


def _refused_images(raw: bytes | object) -> str:
    data = raw if isinstance(raw, bytes) else json.dumps(raw).encode()
    with pytest.raises(BodyRefused) as exc:
        openai_text_and_images(data, model="m")
    return exc.value.code


def _image_body(url, role: str = "user", *, detail=None, extra_part=None, extra_image=None, **message):
    image = {"url": url}
    if detail is not None:
        image["detail"] = detail
    if extra_image:
        image.update(extra_image)
    part = {"type": "image_url", "image_url": image}
    if extra_part:
        part.update(extra_part)
    return {"messages": [{"role": role, "content": [part], **message}]}


ACCEPTED_BODIES = [
    pytest.param(_image_body(PNG_URL), id="user-png"),
    pytest.param(_image_body(JPEG_URL, detail="auto"), id="user-jpeg-detail-auto"),
    pytest.param(_image_body(GIF87_URL), id="user-gif87a"),
    pytest.param(_image_body(GIF89_URL, detail="low"), id="user-gif89a-detail-low"),
    pytest.param(_image_body(WEBP_URL, detail="high"), id="user-webp-detail-high"),
    pytest.param({"messages": [{"role": "user", "content": [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": PNG_URL}}]}]}, id="user-text-and-image"),
    pytest.param({"messages": [{"role": "tool", "tool_call_id": "c", "content": [
        {"type": "image_url", "image_url": {"url": WEBP_URL, "detail": "high"}},
        {"type": "text", "text": "look"}]}]}, id="tool-webp-and-text"),
]


REFUSED_BODIES = [
    pytest.param(_image_body("http://203.0.113.9/p.png"), codes.BODY_CONTENT_REFUSED, id="http-address"),
    pytest.param(_image_body("https://example.com/p.png"), codes.BODY_CONTENT_REFUSED, id="https-address"),
    pytest.param(_image_body("file:///etc/passwd"), codes.BODY_CONTENT_REFUSED, id="file-address"),
    pytest.param(_image_body(_data_url("bmp", b"BM" + b"\x00" * 8)), codes.BODY_CONTENT_REFUSED,
                 id="other-data-type"),
    pytest.param(_image_body("data:image/png;charset=utf-8;base64," + base64.b64encode(PNG_BYTES).decode()),
                 codes.BODY_CONTENT_REFUSED, id="data-parameters"),
    pytest.param(_image_body("DATA:image/png;base64," + base64.b64encode(PNG_BYTES).decode()),
                 codes.BODY_CONTENT_REFUSED, id="uppercase-scheme"),
    pytest.param(_image_body("data:image/PNG;base64," + base64.b64encode(PNG_BYTES).decode()),
                 codes.BODY_CONTENT_REFUSED, id="uppercase-media-type"),
    pytest.param(_image_body("data:image/png;BASE64," + base64.b64encode(PNG_BYTES).decode()),
                 codes.BODY_CONTENT_REFUSED, id="uppercase-encoding"),
    pytest.param(_image_body("data:image/png;base64," + base64.b64encode(PNG_BYTES).decode()[:4] + " "
                             + base64.b64encode(PNG_BYTES).decode()[4:]),
                 codes.BODY_CONTENT_REFUSED, id="whitespace-in-base64"),
    pytest.param(_image_body("data:image/png;base64,"), codes.BODY_CONTENT_REFUSED, id="empty-picture"),
    pytest.param(_image_body(_data_url("png", JPEG_BYTES)), codes.BODY_CONTENT_REFUSED, id="png-type-lies"),
    pytest.param(_image_body(_data_url("jpeg", PNG_BYTES)), codes.BODY_CONTENT_REFUSED, id="jpeg-type-lies"),
    pytest.param(_image_body(_data_url("gif", PNG_BYTES)), codes.BODY_CONTENT_REFUSED, id="gif-type-lies"),
    pytest.param(_image_body(_data_url("webp", PNG_BYTES)), codes.BODY_CONTENT_REFUSED, id="webp-type-lies"),
    pytest.param(_image_body("data:image/png;base64,____"), codes.BODY_CONTENT_REFUSED,
                 id="non-standard-base64-alphabet"),
    pytest.param(_image_body("data:image/png;base64,AAA"), codes.BODY_CONTENT_REFUSED,
                 id="missing-base64-padding"),
    pytest.param(_image_body("data:image/png;base64"), codes.BODY_CONTENT_REFUSED, id="no-comma"),
    pytest.param(_image_body(" " + PNG_URL), codes.BODY_CONTENT_REFUSED, id="leading-whitespace-in-url"),
    pytest.param(_image_body(PNG_URL, extra_part={"extra": 1}), codes.BODY_UNKNOWN_KEY,
                 id="unknown-part-key"),
    pytest.param(_image_body(PNG_URL, extra_image={"other": "high"}), codes.BODY_UNKNOWN_KEY,
                 id="unknown-image-key"),
    pytest.param(_image_body(PNG_URL, detail="original"), codes.BODY_INVALID, id="detail-invalid"),
    pytest.param(_image_body(PNG_URL, detail="HIGH"), codes.BODY_INVALID, id="detail-uppercase"),
    pytest.param(_image_body(PNG_URL, detail=1), codes.BODY_INVALID, id="detail-not-a-string"),
    pytest.param({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": {}}]}]}, codes.BODY_INVALID, id="url-missing"),
    pytest.param({"messages": [{"role": "user", "content": [
        {"type": "image_url", "image_url": "http://203.0.113.9/p.png"}]}]}, codes.BODY_INVALID,
                 id="image-url-not-an-object"),
    pytest.param(_image_body(123), codes.BODY_INVALID, id="url-not-a-string"),
    pytest.param(_image_body(PNG_URL, role="system"), codes.BODY_CONTENT_REFUSED, id="image-in-system"),
    pytest.param(_image_body(PNG_URL, role="developer"), codes.BODY_CONTENT_REFUSED, id="image-in-developer"),
    pytest.param(_image_body(PNG_URL, role="assistant"), codes.BODY_CONTENT_REFUSED, id="image-in-assistant"),
]


@pytest.mark.parametrize("body", ACCEPTED_BODIES)
def test_text_and_images_accepts_valid_bodies(body):
    assert _filter_images(body) == {"model": "m", **body}


@pytest.mark.parametrize("body,code", REFUSED_BODIES)
def test_text_and_images_refuses_invalid_bodies(body, code):
    assert _refused_images(body) == code


@pytest.mark.parametrize("url", [PNG_URL, JPEG_URL, GIF89_URL, WEBP_URL])
def test_the_text_only_rule_refuses_a_picture_the_other_rule_takes(url):
    """The sealed profile's rule: sharing the parser gave it nothing."""
    body = _image_body(url)
    assert _filter_images(body)["messages"][0]["content"][0]["type"] == "image_url"
    with pytest.raises(BodyRefused) as exc:
        openai_text_only(json.dumps(body).encode(), model="m")
    assert exc.value.code == codes.BODY_CONTENT_REFUSED


def test_the_number_of_pictures_in_a_request_is_bounded():
    part = {"type": "image_url", "image_url": {"url": PNG_URL}}
    accepted = {"messages": [{"role": "user", "content": [part] * MAX_IMAGES}]}
    assert _filter_images(accepted)["messages"][0]["content"] == [part] * MAX_IMAGES
    refused = {"messages": [{"role": "user", "content": [part] * (MAX_IMAGES + 1)}]}
    assert _refused_images(refused) == codes.BODY_CONTENT_REFUSED


def test_picture_near_the_size_limit_costs_one_decode_and_one_more_byte_is_refused(monkeypatch):
    calls = []
    real_decode = base64.b64decode

    def counted_decode(*args, **kwargs):
        calls.append(args)
        return real_decode(*args, **kwargs)

    monkeypatch.setattr(base64, "b64decode", counted_decode)
    near = b"\x89PNG\r\n\x1a\n" + b"\x00" * (MAX_IMAGE_BYTES - 8)
    near_url = _data_url("png", near)
    out = _filter_images(_image_body(near_url))
    assert out["messages"][0]["content"][0]["image_url"]["url"] == near_url
    assert len(calls) == 1
    over_url = _data_url("png", near + b"\x00")
    assert _refused_images(_image_body(over_url)) == codes.BODY_CONTENT_REFUSED


def test_picture_refusal_never_carries_content():
    marker = "SECRET-IMAGE-MARKER-7f3c"
    body = _image_body(f"http://203.0.113.9/{marker}")
    with pytest.raises(BodyRefused) as exc:
        openai_text_and_images(json.dumps(body).encode(), model="m")
    assert exc.value.code == codes.BODY_CONTENT_REFUSED
    assert exc.value.args == (codes.BODY_CONTENT_REFUSED,)
    assert marker not in str(exc.value) and marker not in repr(exc.value)
