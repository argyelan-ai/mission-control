"""ADR-114 PR B — profiles are reviewed data with a content hash.

- the loader refuses anything that is not plain method + exact path (+ a
  ``{name}`` segment), so a wildcard, a prefix or a regular expression
  cannot be written into a profile;
- ``sealed.reader`` is pinned route by route: MC is GET-only without the
  heartbeat, the model side is chat completions (text rule) and the model
  list;
- parity: every MC route of the profile is in the sealed route allowlist
  (``app/sealed_routes.py``, ADR-110 §5) and exists as a GET route of the
  backend.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
from pathlib import Path

import pytest

from app.egress_proxy.profile import (
    FORBIDDEN_QUERY_PARAMS,
    PROFILES_DIR,
    ProfileError,
    available_profiles,
    load_profile,
    parse_profile,
    profile_hash,
)

BACKEND = Path(__file__).resolve().parents[1]
RAW = (PROFILES_DIR / "sealed.reader.json").read_bytes()
BASE = json.loads(RAW)


def _with(mutate) -> bytes:
    doc = copy.deepcopy(BASE)
    mutate(doc)
    return json.dumps(doc).encode()


def _mc_rules(doc):
    return doc["upstreams"]["mc"]["rules"]


# ── hash ───────────────────────────────────────────────────────────────


def test_hash_is_sha256_of_the_file_bytes():
    profile = load_profile("sealed.reader")
    assert profile.hash == hashlib.sha256(RAW).hexdigest() == profile_hash(RAW)


def test_one_changed_byte_changes_the_hash():
    assert profile_hash(RAW + b" ") != profile_hash(RAW)


def test_profile_id_must_match_the_file_name(tmp_path, monkeypatch):
    import app.egress_proxy.profile as prof

    (tmp_path / "other.json").write_bytes(RAW)
    monkeypatch.setattr(prof, "PROFILES_DIR", tmp_path)
    with pytest.raises(ProfileError):
        prof.load_profile("other")


@pytest.mark.parametrize("bad_id", ["../sealed.reader", "sealed/reader", "", "Sealed.Reader", "x" * 65])
def test_unknown_or_odd_profile_ids_refused(bad_id):
    with pytest.raises(ProfileError):
        load_profile(bad_id)


def test_available_profiles_is_exactly_sealed_reader():
    assert available_profiles() == ["sealed.reader"]


# ── sealed.reader pinned ───────────────────────────────────────────────


def test_sealed_reader_routes_are_exactly_the_reviewed_ones():
    profile = load_profile("sealed.reader")
    got = {
        upstream: [(r.method, r.path, sorted(r.query), r.stream, r.body) for r in pol.rules]
        for upstream, pol in profile.upstreams.items()
    }
    assert got == {
        "mc": [
            ("GET", "/health", [], False, None),
            ("GET", "/api/v1/agent/me", [], False, None),
            ("GET", "/api/v1/agent/boards/{board_id}/tasks", ["assignee", "id_prefix", "limit", "project_id", "since", "status"], False, None),
            ("GET", "/api/v1/agent/boards/{board_id}/task-counts", ["assignee", "project_id", "since"], False, None),
            ("GET", "/api/v1/agent/boards/{board_id}/projects", [], False, None),
            ("GET", "/api/v1/agent/boards/{board_id}/agents", [], False, None),
            ("GET", "/api/v1/agent/boards/{board_id}/tasks/{task_id}/checklist", [], False, None),
            ("GET", "/api/v1/agent/boards/{board_id}/tasks/{task_id}/deliverables", [], False, None),
            ("GET", "/api/v1/agent/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/text", [], False, None),
            ("GET", "/api/v1/agent/projects/{project_id}", [], False, None),
            ("GET", "/api/v1/agent/boxes/status", [], False, None),
            ("GET", "/api/v1/agent/install-requests", [], False, None),
            ("GET", "/api/v1/agent/install-requests/{request_id}", [], False, None),
            ("GET", "/api/v1/chat-record/agent/me/chats/{chat_id}/resume", [], False, None),
            ("POST", "/api/v1/agent/me/heartbeat", [], False, "mc.heartbeat"),
            ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session", [], False, "mc.native_session"),
            ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result", [], False,
             "mc.switch_result"),
        ],
        "model": [
            ("POST", "/v1/chat/completions", [], True, "openai.text_only"),
            ("GET", "/v1/models", [], False, None),
        ],
    }


def test_sealed_reader_mc_writes_are_exactly_write_routes_1_to_3_each_with_a_body_rule():
    """ADR-110 §5 (PR 5): the sealed container calls write routes 1–3 itself
    (its bridge's heartbeat, the chat daemon's two own-chat PUTs). Each has a
    body rule that rebuilds the body; every other MC rule stays a GET
    without a body."""
    profile = load_profile("sealed.reader")
    writes = {(r.method, r.path): r.body for r in profile.upstreams["mc"].rules if r.method != "GET"}
    assert writes == {
        ("POST", "/api/v1/agent/me/heartbeat"): "mc.heartbeat",
        ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session"): "mc.native_session",
        ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result"): "mc.switch_result",
    }
    for rule in profile.upstreams["mc"].rules:
        if rule.method == "GET":
            assert rule.body is None and not rule.stream
    assert profile.upstreams["mc"].limits.max_request_body == 8192


def test_sealed_reader_limits():
    profile = load_profile("sealed.reader")
    mc, model = profile.upstreams["mc"].limits, profile.upstreams["model"].limits
    assert (mc.concurrent, mc.max_request_body, mc.max_response_body, mc.idle_timeout_s, mc.total_timeout_s) == (
        8, 8192, 8 * 1024 * 1024, 30, 30)
    assert (model.concurrent, model.max_request_body, model.max_response_body) == (2, 16 * 1024 * 1024, None)


def test_model_idle_timeout_equals_the_harness_stream_idle_limit():
    """ADR-114 §5: a shorter guard timeout would cut long prompts the harness
    still waits for. Read from harness_compat's source text (no import: the
    guard must not depend on it, and this keeps the test light)."""
    src = (BACKEND / "app" / "services" / "harness_compat.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    value = None
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            for k, v in zip(node.keys, node.values):
                if isinstance(k, ast.Constant) and k.value == "PI_STREAM_IDLE_TIMEOUT_MS":
                    value = v.value
    assert value is not None
    assert load_profile("sealed.reader").upstreams["model"].limits.idle_timeout_s * 1000 == int(value)


# ── the loader refuses what is not plain data ─────────────────────────


@pytest.mark.parametrize("path", [
    "*", "/api/*", "/api/v1/agent/**", "/api/v1/agent/.*", "/api/v1/agent/(me|boards)",
    "/api/v1/agent/me/", "api/v1/agent/me", "/api//me", "/api/../me", "/api/./me",
    "/api/%2e%2e/me", "/api/v1/agent/me?x=1", "/api/{}", "/api/{id", "/api/{a b}",
    "/api/{id}{x}", "/api/x{id}", "/api/v1/agent/me#x", "/",
])
def test_wildcards_patterns_and_prefixes_refused(path):
    raw = _with(lambda d: _mc_rules(d).append({"method": "GET", "path": path}))
    with pytest.raises(ProfileError):
        parse_profile(raw)


@pytest.mark.parametrize("param", sorted(FORBIDDEN_QUERY_PARAMS))
def test_credential_query_params_cannot_be_allowed(param):
    raw = _with(lambda d: _mc_rules(d)[1].update({"query": [param]}))
    with pytest.raises(ProfileError):
        parse_profile(raw)


def test_forbidden_query_params_include_token_and_ticket():
    assert {"token", "ticket"} <= FORBIDDEN_QUERY_PARAMS


@pytest.mark.parametrize("mutate", [
    lambda d: d.update({"extra": 1}),
    lambda d: d.update({"v": 2}),
    lambda d: d.update({"v": True}),
    lambda d: d["upstreams"].update({"web": d["upstreams"]["mc"]}),
    lambda d: d["upstreams"].pop("mc"),
    lambda d: _mc_rules(d).append({"method": "CONNECT", "path": "/x"}),
    lambda d: _mc_rules(d).append({"method": "get", "path": "/x"}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/health"}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/api/v1/agent/{x}"}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/x", "body": "nope"}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/x", "extra": 1}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/x", "query": ["a", "a"]}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/x", "query": ["a-b"]}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/x", "query": "status"}),
    lambda d: _mc_rules(d).append({"method": "GET", "path": "/x", "stream": "yes"}),
    lambda d: d["upstreams"]["mc"]["limits"].pop("concurrent"),
    lambda d: d["upstreams"]["mc"]["limits"].update({"requests_per_minute": 10}),
    lambda d: d["upstreams"]["mc"]["limits"].update({"concurrent": 0}),
    lambda d: d["upstreams"]["mc"]["limits"].update({"max_request_body": -1}),
    lambda d: d["upstreams"]["mc"]["limits"].update({"idle_timeout_s": True}),
    lambda d: d["upstreams"]["mc"].update({"host": "203.0.113.9"}),
])
def test_malformed_profiles_refused(mutate):
    with pytest.raises(ProfileError):
        parse_profile(_with(mutate))


def test_profile_with_duplicate_keys_refused():
    raw = RAW.replace(b'"v": 1,', b'"v": 1, "v": 1,', 1)
    assert raw != RAW
    with pytest.raises(ProfileError):
        parse_profile(raw)


def test_profile_error_carries_no_profile_text():
    raw = _with(lambda d: _mc_rules(d).append({"method": "GET", "path": "/secret-looking-path*"}))
    with pytest.raises(ProfileError) as exc:
        parse_profile(raw)
    assert "secret-looking-path" not in str(exc.value)


# ── parity with the sealed route allowlist and the backend ─────────────

# ADR-110 §5: the checked-in sealed route allowlist is the truth; the guard
# profile is what a sealed container can reach and must be a subset of it
# (ADR-114 §5: the MC rule list is not a second truth). The allowlist itself
# is held equal to what a sealed token reaches by tests/test_sealed_route_probe.py.
from app.sealed_routes import SEALED_ROUTE_ALLOWLIST  # noqa: E402


def _norm(path: str) -> str:
    return "/".join("{}" if s.startswith("{") else s for s in path.split("/"))


def test_profile_mc_routes_are_within_the_sealed_route_allowlist():
    allowed = {(m, _norm(p)) for m, p in SEALED_ROUTE_ALLOWLIST}
    for rule in load_profile("sealed.reader").upstreams["mc"].rules:
        assert (rule.method, _norm(rule.path)) in allowed, rule.rule_id


def _backend_routes() -> set[tuple[str, str]]:
    """Every ``@router.<method>(...)`` path joined with its router prefix, as
    ``(METHOD, path)``, read from the router sources (no app import: no
    database needed)."""
    routes: set[tuple[str, str]] = set()
    for path in sorted((BACKEND / "app" / "routers").glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        prefix = ""
        for node in ast.walk(tree):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Call)
                    and getattr(node.value.func, "id", None) == "APIRouter"
                    and any(getattr(t, "id", None) == "router" for t in node.targets)):
                for kw in node.value.keywords:
                    if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                        prefix = kw.value.value
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                for dec in node.decorator_list:
                    if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute)
                            and dec.func.attr in ("get", "post", "put", "patch", "delete")
                            and getattr(dec.func.value, "id", None) == "router"
                            and dec.args and isinstance(dec.args[0], ast.Constant)):
                        routes.add((dec.func.attr.upper(), _norm(prefix + dec.args[0].value)))
    return routes


def _backend_get_routes() -> set[str]:
    return {path for method, path in _backend_routes() if method == "GET"}


def test_profile_mc_routes_exist_as_backend_routes_of_the_same_method():
    routes = _backend_routes()
    assert ("GET", "/api/v1/agent/me") in routes  # the scan itself works
    for rule in load_profile("sealed.reader").upstreams["mc"].rules:
        assert (rule.method, _norm(rule.path)) in routes, rule.rule_id


# A ``{name}`` segment matches any literal, so a parameter rule can also
# reach a backend route that has a literal where the rule has the parameter
# (``/install-requests/{request_id}`` matches ``/install-requests/search``).
# Each such extra route is reviewed here, with why it is harmless.
REVIEWED_SHADOWED_ROUTES = {
    # needs ?q=; the rule allows no query parameter, so it can only answer 422
    ("GET /api/v1/agent/install-requests/{request_id}", "/api/v1/agent/install-requests/search"),
}


def _could_match(rule_path: str, route: str) -> bool:
    a, b = rule_path.split("/"), route.split("/")
    return len(a) == len(b) and all(x.startswith("{") or y == "{}" or x == y for x, y in zip(a, b))


def test_parameter_rules_reach_no_unreviewed_backend_route():
    routes = _backend_routes()
    extra = set()
    for rule in load_profile("sealed.reader").upstreams["mc"].rules:
        for method, route in routes:
            if method == rule.method and route != _norm(rule.path) and _could_match(rule.path, route):
                extra.add((rule.rule_id, route))
    assert extra == REVIEWED_SHADOWED_ROUTES
