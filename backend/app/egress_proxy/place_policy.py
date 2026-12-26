"""Profile ``place``: the pure rules of the place guard (ADR-121 §4).

A place is a chat's container with no network. Its one way out is a socket
to the place guard, which serves three kinds of request:

- ``/mc/…`` and ``/model/…`` (origin-form) — the sealed core's ``decide()``
  with the profile below, fixed in code: the three routes of a place token
  and the two inference calls. The guard adds the place's MC token and the
  model key.
- ``CONNECT host:443`` — a tunnel to the internet.
- ``http://host[:80]/…`` (absolute-form) — a plain request to the internet.

For the internet a name is resolved once, **every** address it resolves to
must be public, and the guard dials exactly a checked address. Everything
private, the tailnet, the host, link-local, multicast, reserved and
documentation ranges, IPv4 inside IPv6, numeric host forms and the stack's
own names are refused. Nothing here is a setting: a home-network switch needs
its own ADR.

Pure functions, no I/O.
"""
from __future__ import annotations

import ipaddress
import re
import uuid
from dataclasses import dataclass

from app.egress_proxy.binding import (
    CREDENTIAL_RE,
    MODEL_ID_RE,
    Binding,
    BindingError,
    Credential,
    UpstreamBinding,
    WorkloadPolicy,
    _target,
)
from app.egress_proxy.profile import parse_profile
from app.egress_proxy.strict_json import StrictJsonError, loads_strict
from app.services.address_classify import CLASS_PUBLIC, classify_address

# The profile, as data in code (the files in ``profiles/`` are the sealed
# guard's). ``mc``: the routes of a place token (sealed_routes
# PLACE_TOKEN_ROUTES), ``model``: the inference calls omp makes. ``mc install``
# starts and then asks (two short requests), so the 30 s limit holds.
PLACE_PROFILE_RAW = b"""{
  "id": "place",
  "v": 1,
  "upstreams": {
    "mc": {
      "rules": [
        {"method": "GET", "path": "/api/v1/chat-record/agent/me/chats/{chat_id}/resume"},
        {"method": "PUT", "path": "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session", "body": "mc.native_session"},
        {"method": "PUT", "path": "/api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result", "body": "mc.switch_result"},
        {"method": "POST", "path": "/api/v1/chat-record/agent/me/place/install", "body": "mc.place_install"},
        {"method": "GET", "path": "/api/v1/chat-record/agent/me/place/install"},
        {"method": "GET", "path": "/api/v1/chat-record/agent/me/place/settings"}
      ],
      "limits": {"concurrent": 8, "max_request_body": 8192, "max_response_body": 8388608,
                 "idle_timeout_s": 30, "total_timeout_s": 30}
    },
    "model": {
      "rules": [
        {"method": "POST", "path": "/v1/chat/completions", "stream": true, "body": "openai.text_and_images"},
        {"method": "GET", "path": "/v1/models"}
      ],
      "limits": {"concurrent": 4, "max_request_body": 16777216, "max_response_body": null,
                 "idle_timeout_s": 3600, "total_timeout_s": 3600}
    }
  }
}"""
PLACE_PROFILE = parse_profile(PLACE_PROFILE_RAW)
MC_ORIGIN = "http://backend:8000"

TUNNEL_PORT = 443
PLAIN_PORT = 80
HEALTH_PATH = "/health/live"

# -- codes of the place guard (answer bodies and audit lines) ----------------
PORT_REFUSED = "place_port_refused"
NAME_REFUSED = "place_name_refused"
ADDRESS_REFUSED = "place_address_refused"
AUTHORITY_INVALID = "place_authority_invalid"
HOST_MISMATCH = "place_host_mismatch"
RESOLVE_FAILED = "place_resolve_failed"
CONNECT_FAILED = "place_connect_failed"
TOTAL_LIMIT = "place_total_limit"
TUNNEL_IDLE = "place_tunnel_idle"
PLACE_REMOVED = "place_removed"
MODEL_STREAM_TORN = "model_stream_torn"

PLACE_STATUS: dict[str, int] = {
    PORT_REFUSED: 403,
    NAME_REFUSED: 403,
    ADDRESS_REFUSED: 403,
    AUTHORITY_INVALID: 400,
    HOST_MISMATCH: 400,
    RESOLVE_FAILED: 502,
    CONNECT_FAILED: 502,
    TOTAL_LIMIT: 429,
}
PLACE_CODES = frozenset({*PLACE_STATUS, TUNNEL_IDLE, PLACE_REMOVED, MODEL_STREAM_TORN})


class Refused(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


# -- the authority: CONNECT target, absolute URL, Host header -----------------

# Names that belong to the stack or the Docker host; with single labels and
# the suffixes below nothing of the stack resolves through the guard.
STACK_NAMES = frozenset({"backend", "db", "redis", "localhost", "host.docker.internal",
                         "gateway.docker.internal"})
STACK_SUFFIXES = (".internal", ".local", ".localhost")
LABEL_RE = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
TLD_RE = re.compile(r"[a-z]{2,63}|xn--[a-z0-9-]{1,59}")
DOTTED_QUAD_RE = re.compile(r"(?:(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])\.){3}"
                            r"(?:25[0-5]|2[0-4][0-9]|1[0-9]{2}|[1-9]?[0-9])")
PORT_RE = re.compile(r"[1-9][0-9]{0,4}")
AUTHORITY_CHARS_RE = re.compile(r"[A-Za-z0-9.:\[\]-]{1,260}")


@dataclass(frozen=True)
class Authority:
    host: str  # lower case; an IP literal without brackets
    port: int
    ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None  # set for a literal

    def __str__(self) -> str:
        host = f"[{self.host}]" if self.ip is not None and self.ip.version == 6 else self.host
        return f"{host}:{self.port}"


def parse_authority(value: str, default_port: int | None) -> Authority:
    """``host[:port]`` or ``[v6]:port`` → ``Authority``. No userinfo, no
    zone, no percent sign, no trailing dot, no numeric host but a plain
    dotted quad. The name rules are checked here too."""
    if not isinstance(value, str) or not AUTHORITY_CHARS_RE.fullmatch(value):
        raise Refused(AUTHORITY_INVALID)  # '@', '%', spaces and the like
    if value.startswith("["):
        end = value.find("]")
        if end < 0:
            raise Refused(AUTHORITY_INVALID)
        literal, rest = value[1:end], value[end + 1:]
        try:
            ip: ipaddress.IPv4Address | ipaddress.IPv6Address | None = ipaddress.IPv6Address(literal)
        except ValueError:
            raise Refused(AUTHORITY_INVALID) from None
        host = str(ip)
    else:
        host, sep, port_part = value.partition(":")
        rest = sep + port_part
        host = host.lower()
        ip = ipaddress.IPv4Address(host) if DOTTED_QUAD_RE.fullmatch(host) else None
        if ip is None:
            check_name(host)
    if rest:
        if not rest.startswith(":") or not PORT_RE.fullmatch(rest[1:]) or int(rest[1:]) > 65535:
            raise Refused(AUTHORITY_INVALID)
        port = int(rest[1:])
    elif default_port is not None:
        port = default_port
    else:
        raise Refused(AUTHORITY_INVALID)
    return Authority(host=host, port=port, ip=ip)


def check_name(name: str) -> None:
    """A DNS name the guard may resolve, or ``Refused``."""
    if not name or len(name) > 253 or name.endswith("."):
        raise Refused(NAME_REFUSED)
    labels = name.split(".")
    if len(labels) < 2 or name in STACK_NAMES or name.endswith(STACK_SUFFIXES):
        raise Refused(NAME_REFUSED)
    if not all(LABEL_RE.fullmatch(label) for label in labels):
        raise Refused(NAME_REFUSED)
    if not TLD_RE.fullmatch(labels[-1]):
        raise Refused(NAME_REFUSED)  # numeric host forms: 2130706433, 0x7f.1, 127.1


# -- addresses ------------------------------------------------------------------



def public_address(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Only an IPv4 address on the public internet. ``address_classify``
    decides private, LAN and tailnet; the rest is refused here as well, so no
    special range can pass as "not private".

    Never IPv6: a device at home can have a public one, so no rule on the
    address could keep a place out of the home network."""
    return (ip.version == 4 and classify_address(str(ip)) == CLASS_PUBLIC and ip.is_global
            and not (ip.is_multicast or ip.is_reserved or ip.is_unspecified or ip.is_loopback
                     or ip.is_link_local or ip.is_private))


def dial_order(addresses: list[str]) -> list[str]:
    """The IPv4 addresses, in the resolver's order. Each must be public (one
    bad answer refuses the name). IPv6 answers are never dialled; a name with
    nothing else is refused."""
    if not addresses:
        raise Refused(RESOLVE_FAILED)
    found: list[str] = []
    for raw in addresses:
        try:
            ip = ipaddress.ip_address(raw)
        except ValueError:
            raise Refused(ADDRESS_REFUSED) from None  # a zone, or no address at all
        if ip.version == 6:
            continue
        if not public_address(ip):
            raise Refused(ADDRESS_REFUSED)
        if str(ip) not in found:
            found.append(str(ip))
    if not found:
        raise Refused(ADDRESS_REFUSED)
    return found


# -- the control list ------------------------------------------------------------

MAX_PLACES = 64
PLACE_KEYS = {"id", "mc_token", "model"}
MODEL_KEYS = {"origin", "id", "key"}
LIST_INVALID = "place_list_invalid"


@dataclass(frozen=True)
class PlaceSpec:
    id: str
    policy: WorkloadPolicy


def _place_id(value: object) -> str:
    if not isinstance(value, str):
        raise Refused(LIST_INVALID)
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        raise Refused(LIST_INVALID) from None
    if str(parsed) != value:
        raise Refused(LIST_INVALID)  # canonical lower-case form only
    return value


def _secret(value: object) -> Credential:
    if not isinstance(value, str) or not CREDENTIAL_RE.fullmatch(value):
        raise Refused(LIST_INVALID)
    return Credential(f"Bearer {value}")


def place_policy(place_id: str, mc_token: Credential, origin: str, model_id: str,
                 model_key: Credential | None) -> WorkloadPolicy:
    try:
        model_target, model_host = _target(origin)
    except BindingError:
        raise Refused(LIST_INVALID) from None
    mc_target, mc_host = _target(MC_ORIGIN)
    binding = Binding(workload=place_id, profile=PLACE_PROFILE.id, profile_hash=PLACE_PROFILE.hash, upstreams={
        "mc": UpstreamBinding(target=mc_target, host_header=mc_host, credential_env=None, model=None),
        "model": UpstreamBinding(target=model_target, host_header=model_host, credential_env=None, model=model_id),
    })
    return WorkloadPolicy(workload=place_id, binding=binding, profile=PLACE_PROFILE,
                          credentials={"mc": mc_token, "model": model_key})


def parse_place_list(raw: bytes) -> dict[str, PlaceSpec]:
    """The whole desired list, or ``Refused(place_list_invalid)``: one bad
    entry refuses the list. The code never names the entry or a value."""
    try:
        doc = loads_strict(raw)
    except StrictJsonError:
        raise Refused(LIST_INVALID) from None
    if not isinstance(doc, dict) or set(doc) != {"places"} or not isinstance(doc["places"], list):
        raise Refused(LIST_INVALID)
    if len(doc["places"]) > MAX_PLACES:
        raise Refused(LIST_INVALID)
    out: dict[str, PlaceSpec] = {}
    tokens: set[str] = set()
    for entry in doc["places"]:
        if not isinstance(entry, dict) or set(entry) != PLACE_KEYS:
            raise Refused(LIST_INVALID)
        model = entry["model"]
        if not isinstance(model, dict) or set(model) != MODEL_KEYS:
            raise Refused(LIST_INVALID)
        place_id = _place_id(entry["id"])
        token = _secret(entry["mc_token"])
        if place_id in out or entry["mc_token"] in tokens:
            raise Refused(LIST_INVALID)  # one token per place, one entry per id
        tokens.add(entry["mc_token"])
        if not isinstance(model["origin"], str) or not isinstance(model["id"], str) \
                or not MODEL_ID_RE.fullmatch(model["id"]):
            raise Refused(LIST_INVALID)
        key = None if model["key"] is None else _secret(model["key"])
        out[place_id] = PlaceSpec(id=place_id, policy=place_policy(place_id, token, model["origin"],
                                                                   model["id"], key))
    return out
