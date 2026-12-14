"""One sealed workload's binding: its identity, its upstream targets, its
credentials.

The backend renders one binding per workload into the bindings file
(ADR-114 §2). The file carries no secret: a credential is named by the
environment variable the guard reads it from. ``build_workload()`` turns a
binding into the ``WorkloadPolicy`` a listener is created with — identity is
fixed there and nothing in a request can change it (§3).

Validated here (guard side): shape, slug, target form, profile id and hash,
credential presence. Validated by the backend at render time, not here: that
the model target classifies as LAN or tailnet, and that two slugs do not map
to one variable name (§2).
"""
from __future__ import annotations

import hmac
import ipaddress
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Callable

from app.egress_proxy.profile import UPSTREAMS, Profile, ProfileError, load_profile

# A fixed placeholder for tools that insist on sending a token (the OpenAI
# client and mc-mcp always send ``Authorization``). The sealed container gets
# this value; the guard drops it and attaches the real credential. Any other
# client ``Authorization`` is refused (ADR-114 §5).
PLACEHOLDER_TOKEN = "mc-sealed-placeholder"

BINDING_INVALID = "binding_invalid"
BINDING_PROFILE_UNKNOWN = "binding_profile_unknown"
BINDING_PROFILE_HASH_MISMATCH = "binding_profile_hash_mismatch"
BINDING_CREDENTIAL_MISSING = "binding_credential_missing"
BINDING_CREDENTIAL_INVALID = "binding_credential_invalid"

WORKLOAD_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
# A credential variable carries its upstream in its name, so a binding cannot
# point the guard at an unrelated variable of its own environment (PATH, …).
ENV_NAME_RE = {
    "mc": re.compile(r"MC_TOKEN_[A-Z0-9_]{1,100}"),
    "model": re.compile(r"MC_MODEL_KEY_[A-Z0-9_]{1,100}"),
}
HASH_RE = re.compile(r"[0-9a-f]{64}")
TARGET_RE = re.compile(
    r"http://(?P<host>[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?|\[[0-9a-f:.]{2,45}\])"
    r"(?::(?P<port>[0-9]{1,5}))?"
)
MODEL_ID_RE = re.compile(r"[\x21-\x7e]{1,256}")
CREDENTIAL_RE = re.compile(r"[\x21-\x7e]{1,4096}")


class BindingError(ValueError):
    """A binding the guard will not open a socket for. ``code`` is fixed;
    the message never contains binding values or credentials."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class Credential:
    """A secret header value. Its repr is redacted, it cannot be pickled or
    JSON-encoded; ``reveal()`` is the one way to the value."""

    __slots__ = ("_value",)

    def __init__(self, value: str) -> None:
        self._value = value

    def reveal(self) -> str:
        return self._value

    def __repr__(self) -> str:
        return "Credential(<redacted>)"

    __str__ = __repr__

    def __format__(self, _spec: str) -> str:
        return repr(self)

    def __reduce__(self):  # pickle, copy
        raise TypeError("a Credential cannot be serialised")

    def __eq__(self, other: object) -> bool:
        return isinstance(other, Credential) and hmac.compare_digest(self._value, other._value)

    __hash__ = None  # type: ignore[assignment]


class AuthHeader:
    """The header the guard adds for an upstream. ``value()`` is called only
    when the upstream request is written; it is never logged."""

    __slots__ = ("_credential",)
    name = "authorization"

    def __init__(self, credential: Credential) -> None:
        self._credential = credential

    def value(self) -> str:
        return self._credential.reveal()

    def __repr__(self) -> str:
        return "AuthHeader(authorization=<redacted>)"

    __str__ = __repr__

    def __reduce__(self):
        raise TypeError("an AuthHeader cannot be serialised")


@dataclass(frozen=True)
class UpstreamBinding:
    target: str  # origin only: http://host[:port]
    host_header: str
    credential_env: str | None
    model: str | None


@dataclass(frozen=True)
class Binding:
    workload: str
    profile: str
    profile_hash: str
    upstreams: dict[str, UpstreamBinding]


@dataclass(frozen=True)
class WorkloadPolicy:
    """What one listener serves: fixed at listener creation."""

    workload: str
    binding: Binding
    profile: Profile
    credentials: dict[str, Credential | None]


def _obj(value: Any, required: set[str], optional: set[str]) -> dict:
    if not isinstance(value, dict):
        raise BindingError(BINDING_INVALID)
    keys = set(value)
    if not required <= keys or not keys <= required | optional:
        raise BindingError(BINDING_INVALID)
    return value


def _str(value: Any, pattern: re.Pattern[str]) -> str:
    if not isinstance(value, str) or not pattern.fullmatch(value):
        raise BindingError(BINDING_INVALID)
    return value


def _target(value: Any) -> tuple[str, str]:
    if not isinstance(value, str):
        raise BindingError(BINDING_INVALID)
    m = TARGET_RE.fullmatch(value)
    if not m:
        raise BindingError(BINDING_INVALID)
    port = m.group("port")
    if port is not None and not 1 <= int(port) <= 65535:
        raise BindingError(BINDING_INVALID)
    literal = m.group("host").strip("[]")
    try:
        ip = ipaddress.ip_address(literal)
    except ValueError:
        ip = None  # a service name; the backend validated it at render time
    if ip is not None and (ip.is_loopback or ip.is_link_local or ip.is_multicast
                           or ip.is_unspecified or ip.is_reserved):
        # Defence in depth next to the render-time check (ADR-114 §2): the
        # guard never dials its own loopback or a metadata address.
        raise BindingError(BINDING_INVALID)
    host = m.group("host") + (f":{port}" if port else "")
    return value, host


def parse_binding(obj: Any) -> Binding:
    doc = _obj(obj, {"workload", "profile", "profile_hash", "upstreams"}, set())
    ups = _obj(doc["upstreams"], set(UPSTREAMS), set())
    mc = _obj(ups["mc"], {"target", "credential_env"}, set())
    if mc["credential_env"] is None:
        raise BindingError(BINDING_INVALID)  # MC is never called without a credential
    model = _obj(ups["model"], {"target", "model"}, {"credential_env"})
    upstreams: dict[str, UpstreamBinding] = {}
    for name, entry in (("mc", mc), ("model", model)):
        target, host = _target(entry["target"])
        env = entry.get("credential_env")
        upstreams[name] = UpstreamBinding(
            target=target,
            host_header=host,
            credential_env=None if env is None else _str(env, ENV_NAME_RE[name]),
            model=_str(entry["model"], MODEL_ID_RE) if name == "model" else None,
        )
    envs = [u.credential_env for u in upstreams.values() if u.credential_env is not None]
    if len(envs) != len(set(envs)):
        raise BindingError(BINDING_INVALID)  # one credential per upstream, never shared
    return Binding(
        workload=_str(doc["workload"], WORKLOAD_RE),
        profile=_str(doc["profile"], re.compile(r"[a-z0-9_.]{1,64}")),
        profile_hash=_str(doc["profile_hash"], HASH_RE),
        upstreams=upstreams,
    )


def build_workload(
    obj: Any,
    env: Mapping[str, str],
    *,
    profile_loader: Callable[[str], Profile] = load_profile,
) -> WorkloadPolicy:
    """Binding + profile + credentials → the policy one listener serves.

    Raises ``BindingError``; the guard then does not open that workload's
    socket and the others run (ADR-114 §7).
    """
    binding = parse_binding(obj)
    try:
        profile = profile_loader(binding.profile)
    except ProfileError:
        raise BindingError(BINDING_PROFILE_UNKNOWN) from None
    if not hmac.compare_digest(profile.hash, binding.profile_hash):
        raise BindingError(BINDING_PROFILE_HASH_MISMATCH)
    credentials: dict[str, Credential | None] = {}
    for name, up in binding.upstreams.items():
        if up.credential_env is None:
            credentials[name] = None
            continue
        value = env.get(up.credential_env)
        if not value:
            raise BindingError(BINDING_CREDENTIAL_MISSING)
        if not CREDENTIAL_RE.fullmatch(value):
            raise BindingError(BINDING_CREDENTIAL_INVALID)
        credentials[name] = Credential(f"Bearer {value}")
    return WorkloadPolicy(workload=binding.workload, binding=binding, profile=profile, credentials=credentials)
