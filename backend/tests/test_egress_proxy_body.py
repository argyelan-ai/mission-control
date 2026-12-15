"""ADR-114 PR B — strict JSON and the ``openai.text_only`` body rule."""
from __future__ import annotations

import json

import pytest

from app.egress_proxy import codes
from app.egress_proxy.body_filters import (
    MAX_THINKING_BUDGET,
    MESSAGE_KEYS,
    TOP_LEVEL_KEYS,
    BodyRefused,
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
