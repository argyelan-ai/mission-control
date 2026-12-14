"""Egress profiles: reviewed data in the repository, loaded strictly.

One JSON file per profile under ``profiles/``; the file name is the profile
id. A profile changes only through a pull request. Its hash is the SHA-256
of the file bytes, so one changed byte without a re-render is visible: the
guard compares it with the hash rendered into the binding and does not open
that workload's socket on a mismatch (ADR-114 §5).

The format is deliberately poor (ADR-114 §5):
- upstreams are exactly ``mc`` and ``model``, fixed in code;
- a rule is method + exact path; ``{name}`` matches one path segment of
  ``[A-Za-z0-9_-]{1,64}``; no regular expressions, wildcards or prefixes;
- query parameters are an allow-list per rule (default none), and a
  parameter that carries a credential can never be allowed;
- limits per upstream: concurrency, body sizes, idle and total timeout.

JSON, not YAML: the profile is parsed by the same duplicate-key-refusing
parser as request bodies, and the guard needs no YAML dependency.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from app.egress_proxy.body_filters import BODY_FILTERS
from app.egress_proxy.strict_json import StrictJsonError, loads_strict

PROFILES_DIR = Path(__file__).resolve().parent / "profiles"

UPSTREAMS: tuple[str, ...] = ("mc", "model")
RULE_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})

# Query parameters that carry a credential somewhere in MC, a runtime or a
# common auth flow (``?token=`` and ``?ticket=``: backend/app/auth.py). A
# profile that allows one of them is refused at load, whatever the rule says.
# Compared case-insensitively.
FORBIDDEN_QUERY_PARAMS = frozenset({
    "token", "ticket", "access_token", "id_token", "refresh_token", "api_key",
    "apikey", "key", "code", "sig", "signature", "auth", "authorization",
    "bearer", "password", "secret", "session", "jwt", "credential", "credentials",
})


def is_forbidden_query_name(name: str) -> bool:
    return name.lower() in FORBIDDEN_QUERY_PARAMS

PROFILE_ID_RE = re.compile(r"[a-z][a-z0-9_]{0,30}(\.[a-z][a-z0-9_]{0,30})?")
LITERAL_SEGMENT_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
PARAM_SEGMENT_RE = re.compile(r"\{([a-z][a-z0-9_]{0,31})\}")
PARAM_VALUE_RE = re.compile(r"[A-Za-z0-9_-]{1,64}")
QUERY_NAME_RE = re.compile(r"[a-z][a-z0-9_]{0,63}")
MAX_RULES_PER_UPSTREAM = 64


class ProfileError(ValueError):
    """A profile that cannot be loaded. The message is a fixed description,
    never profile text."""


@dataclass(frozen=True)
class Rule:
    method: str
    path: str
    segments: tuple[str, ...]  # literal, or "{name}" for one parameter segment
    query: frozenset[str]
    stream: bool
    body: str | None

    @property
    def rule_id(self) -> str:
        return f"{self.method} {self.path}"

    def matches_path(self, segments: tuple[str, ...]) -> bool:
        if len(segments) != len(self.segments):
            return False
        for want, got in zip(self.segments, segments):
            if want.startswith("{"):
                if not PARAM_VALUE_RE.fullmatch(got):
                    return False
            elif want != got:
                return False
        return True


@dataclass(frozen=True)
class Limits:
    concurrent: int
    max_request_body: int
    max_response_body: int | None
    idle_timeout_s: int
    total_timeout_s: int


@dataclass(frozen=True)
class UpstreamPolicy:
    rules: tuple[Rule, ...]
    limits: Limits


@dataclass(frozen=True)
class Profile:
    id: str
    version: int
    upstreams: dict[str, UpstreamPolicy]
    hash: str


def profile_hash(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _keys(obj: Any, required: set[str], optional: set[str], what: str) -> dict:
    if not isinstance(obj, dict):
        raise ProfileError(f"{what} must be an object")
    keys = set(obj)
    if not required <= keys or not keys <= required | optional:
        raise ProfileError(f"{what} has missing or unknown keys")
    return obj


def _int(value: Any, what: str, *, minimum: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        raise ProfileError(f"{what} must be an integer >= {minimum}")
    return value


def _parse_path(path: Any) -> tuple[str, ...]:
    if not isinstance(path, str) or not path.startswith("/") or len(path) > 512:
        raise ProfileError("rule path must be an absolute path")
    segments = tuple(path[1:].split("/"))
    for seg in segments:
        if PARAM_SEGMENT_RE.fullmatch(seg):
            continue
        if not LITERAL_SEGMENT_RE.fullmatch(seg):
            raise ProfileError("rule path segment is not a literal or a {name} parameter")
    return segments


def _parse_rule(obj: Any) -> Rule:
    _keys(obj, {"method", "path"}, {"query", "stream", "body"}, "rule")
    method = obj["method"]
    if not isinstance(method, str) or method not in RULE_METHODS:
        raise ProfileError("rule method is not allowed")
    segments = _parse_path(obj["path"])
    query = obj.get("query", [])
    if not isinstance(query, list) or not all(isinstance(q, str) and QUERY_NAME_RE.fullmatch(q) for q in query):
        raise ProfileError("rule query must be a list of parameter names")
    if len(set(query)) != len(query):
        raise ProfileError("rule query lists a parameter twice")
    if any(is_forbidden_query_name(q) for q in query):
        raise ProfileError("rule query allows a credential parameter")
    stream = obj.get("stream", False)
    if not isinstance(stream, bool):
        raise ProfileError("rule stream must be a boolean")
    body = obj.get("body")
    if body is not None:
        if not isinstance(body, str) or body not in BODY_FILTERS:
            raise ProfileError("rule names an unknown body rule")
    return Rule(method=method, path=obj["path"], segments=segments,
                query=frozenset(query), stream=stream, body=body)


def _overlap(a: Rule, b: Rule) -> bool:
    """Two rules of one method that could match the same path."""
    if a.method != b.method or len(a.segments) != len(b.segments):
        return False
    for x, y in zip(a.segments, b.segments):
        if x.startswith("{") or y.startswith("{"):
            continue
        if x != y:
            return False
    return True


def _parse_limits(obj: Any) -> Limits:
    _keys(obj, {"concurrent", "max_request_body", "idle_timeout_s", "total_timeout_s"},
          {"max_response_body"}, "limits")
    max_response = obj.get("max_response_body")
    return Limits(
        concurrent=_int(obj["concurrent"], "concurrent", minimum=1),
        max_request_body=_int(obj["max_request_body"], "max_request_body", minimum=0),
        max_response_body=None if max_response is None else _int(max_response, "max_response_body", minimum=1),
        idle_timeout_s=_int(obj["idle_timeout_s"], "idle_timeout_s", minimum=1),
        total_timeout_s=_int(obj["total_timeout_s"], "total_timeout_s", minimum=1),
    )


def parse_profile(raw: bytes) -> Profile:
    """Strictly parse a profile. Any malformed shape is a ``ProfileError``."""
    try:
        return _parse_profile(raw)
    except ProfileError:
        raise
    except (TypeError, KeyError, AttributeError, ValueError):
        raise ProfileError("profile has a malformed shape") from None


def _parse_profile(raw: bytes) -> Profile:
    try:
        doc = loads_strict(raw)
    except StrictJsonError:
        raise ProfileError("profile is not strict JSON") from None
    _keys(doc, {"id", "v", "upstreams"}, set(), "profile")
    if not isinstance(doc["id"], str) or not PROFILE_ID_RE.fullmatch(doc["id"]):
        raise ProfileError("profile id is invalid")
    if type(doc["v"]) is not int or doc["v"] != 1:
        raise ProfileError("profile version is not supported")
    ups = _keys(doc["upstreams"], set(UPSTREAMS), set(), "upstreams")
    upstreams: dict[str, UpstreamPolicy] = {}
    for name in UPSTREAMS:
        entry = _keys(ups[name], {"rules", "limits"}, set(), "upstream")
        if not isinstance(entry["rules"], list) or len(entry["rules"]) > MAX_RULES_PER_UPSTREAM:
            raise ProfileError("upstream rules must be a list")
        rules = tuple(_parse_rule(r) for r in entry["rules"])
        for i, a in enumerate(rules):
            for b in rules[i + 1:]:
                if _overlap(a, b):
                    raise ProfileError("two rules can match the same request")
        upstreams[name] = UpstreamPolicy(rules=rules, limits=_parse_limits(entry["limits"]))
    return Profile(id=doc["id"], version=1, upstreams=upstreams, hash=profile_hash(raw))


def available_profiles() -> list[str]:
    return sorted(p.stem for p in PROFILES_DIR.glob("*.json"))


def load_profile(profile_id: str) -> Profile:
    """Load ``profiles/<profile_id>.json``; the id inside must match."""
    if not isinstance(profile_id, str) or not PROFILE_ID_RE.fullmatch(profile_id):
        raise ProfileError("profile id is invalid")
    path = PROFILES_DIR / f"{profile_id}.json"
    if not path.is_file():
        raise ProfileError("profile is unknown")
    profile = parse_profile(path.read_bytes())
    if profile.id != profile_id:
        raise ProfileError("profile id does not match its file name")
    return profile
