"""Sealed workloads: rendering and the outside check (ADR-114 PR D).

A sealed workload is a container with **no network interface**. Its only way
out is one Unix socket (on its own named volume) to the egress guard. This
module renders, from one declaration per workload:

- the **sealed container profile** (``sealed_service()``, §1): ``network_mode:
  none``, ``cap_drop: [ALL]``, ``no-new-privileges``, read-only root, tmpfs,
  a non-root user, ``ipc: private``, limits; only named volumes (its egress
  volume read-only); no ``env_file``; no credential in the environment;
- the **guard service** (``guard_service()``, §2): the backend image (as the
  main compose file names it, ``backend_image_ref()``) with its own entrypoint (``python -m app.egress_proxy``), uid 0 without
  capabilities, ``no-new-privileges``, read-only root, one volume per
  workload, the audit volume, the bindings directory read-only;
- the **bindings file** (``render_bindings()``, §2): no secret, credentials
  named by variable;
- the **compose section** (``apply_sealed_section()``): both of the above as a
  marked, generated block inside the operator's fleet file.

Nothing calls this with a non-empty set yet: the fleet file changes only
when a caller passes ``sealed_workloads`` to the compose renderer (the
right-hand build, ADR-110). With no declaration the fleet file stays
byte-identical.

Checks, as data in → list of fixed violation codes out:

- ``check_compose_config()`` — on the merged ``docker compose config``
  (YAML anchors add ``env_file`` and volumes silently, §1);
- ``check_sealed_inspect()`` — the outside check (§8 b) on ``docker
  inspect``: ``keys(NetworkSettings.Networks) == {"none"}`` (``NetworkMode``
  keeps saying ``none`` after ``disconnect none`` + ``connect``), the
  capability, read-only, IPC and security options, no bind mount;

``python -m app.services.sealed_workloads inspect <slug>`` reads ``docker
inspect`` JSON on stdin and exits 0 (sealed) or 1 (violations, one code per
line); ``... config`` does the same for ``docker compose config --format
json``. The CI job uses both. The drift rule of §2 (recreate the guard when
its image differs from the backend's) is ``scripts/egress-guard-sync.sh``,
run by ``scripts/start-all.sh`` after the fleet file is applied.

Import rule: settings-free and database-free (the CI job runs it without a
backend configuration).
"""
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import posixpath
import re
import subprocess
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from app.egress_proxy.binding import PLACEHOLDER_TOKEN, WORKLOAD_RE
from app.egress_proxy.profile import load_profile
from app.services.address_classify import CLASS_LAN, CLASS_TAILSCALE, classify_address, extract_host

# ── fixed names (ADR-114 §2, §3, §4) ─────────────────────────────────────────

PROFILE_ID = "sealed.reader"  # the first and only profile (§5)
GUARD_SERVICE = "egress-guard"
GUARD_CONTAINER = "mc-egress-guard"
MAIN_COMPOSE_BACKEND_SERVICE = "backend"  # the guard runs from this service's image (§2)
SEALED_PREFIX = "mc-sealed-"  # service and container name prefix
EGRESS_VOLUME_PREFIX = "mc-egress-"  # one volume per workload: mc-egress-<slug>
AUDIT_VOLUME = "mc-egress-audit"
RESERVED_SLUGS = frozenset({"audit"})  # mc-egress-audit is the guard's own volume

# Inside the guard
GUARD_SOCKET_ROOT = "/run/mc-egress"  # tmpfs; the workload volumes mount below it
GUARD_BINDINGS_DIR = "/etc/mc-egress"
GUARD_BINDINGS_FILE = f"{GUARD_BINDINGS_DIR}/bindings.json"
GUARD_AUDIT_DIR = "/var/log/mc-egress"
GUARD_AUDIT_FILE = f"{GUARD_AUDIT_DIR}/audit.jsonl"

# On the host: next to the fleet file, never committed (``.gitignore``).
# The default bind source is relative to the compose project directory (the
# repository root: every compose caller passes ``-f docker-compose.yml``
# first). That is right only while the backend's ``MC_REPO_PATH`` is the host
# path of the checkout the stack runs from; ``MC_REPO_HOST_PATH`` makes the
# source absolute otherwise (``bindings_host_dir``).
BINDINGS_DIRNAME = "egress"
BINDINGS_FILENAME = "bindings.json"
BINDINGS_HOST_DIR = f"./docker/{BINDINGS_DIRNAME}"
# The guard is uid 0 *without* CAP_DAC_OVERRIDE: it can read only what
# "other" may read. The file carries no secret (§2), so 0644 is correct.
BINDINGS_FILE_MODE = 0o644
BINDINGS_DIR_MODE = 0o755

# Inside a sealed container (must equal the image manifest, docker/mc-sealed)
WORKLOAD_SOCKET_DIR = "/run/mc-egress"
FORWARDER_PORT = 18080
FORWARDER_BASE = f"http://127.0.0.1:{FORWARDER_PORT}"
SEAL_LABEL = "mc.seal"
GUARD_LABEL = "mc.egress.guard"

DEFAULT_MC_TARGET = "http://backend:8000"
DEFAULT_MC_NETWORK = "mission-control_default"
DEFAULT_TMPFS = ("/tmp", "/work")
TMPFS_OPTIONS = "rw,nosuid,nodev,size=256m"
DEFAULT_PIDS_LIMIT = 512
DEFAULT_MEM_LIMIT = "4g"
GUARD_PIDS_LIMIT = 128
GUARD_MEM_LIMIT = "256m"

BEGIN_SERVICES = "  # >>> mc-sealed services (generated, ADR-114) — do not edit >>>"
END_SERVICES = "  # <<< mc-sealed services <<<"
BEGIN_VOLUMES = "  # >>> mc-sealed volumes (generated, ADR-114) — do not edit >>>"
END_VOLUMES = "  # <<< mc-sealed volumes <<<"

# Environment names that would carry a credential into a sealed container.
# Precise, not a substring search (S1r 2026-12-15: ``TOKEN`` anywhere in the
# name refused ``OMP_MAX_TOKENS``, a token *count*, so a sealed omp place could
# not set its output limit):
# - the guard's reserved prefixes ``MC_TOKEN_`` / ``MC_MODEL_KEY_`` (and
#   ``MC_TOKEN`` itself);
# - known secret names that do not follow the word rule below;
# - a credential word as a whole ``_``-separated part of the name: ``TOKEN``
#   (``GH_TOKEN``, ``CLAUDE_CODE_OAUTH_TOKEN``), ``SECRET``, ``PASSWORD``,
#   ``APIKEY``/``API_KEY``, ``ACCESS_KEY``, ``PRIVATE_KEY``, ``CREDENTIAL``,
#   ``OAUTH``, ``AUTHORIZATION``, ``COOKIE``, ... ``TOKENS`` (a count, as in
#   ``OMP_MAX_TOKENS``) is not ``TOKEN``. Image-own names such as a base
#   image's ``GPG_KEY`` (a public signing key id) do not match.
_RESERVED_CREDENTIAL_PREFIXES = ("MC_TOKEN_", "MC_MODEL_KEY_")
_KNOWN_CREDENTIAL_NAMES = frozenset({
    "MC_TOKEN", "MC_MODEL_KEY", "MC_AGENT_TOKEN", "MC_AGENT_ENV_FILE", "MC_COMMS_SESSION_FILE",
    "CLI_BRIDGE_TOKEN", "CLI_BRIDGE_TOKEN_FILE", "LOCAL_AUTH_TOKEN",
    "JWT_SECRET_KEY", "SECRETS_ENCRYPTION_KEY", "INTERNAL_BOOTSTRAP_SECRET",
    "DB_PASSWORD", "DATABASE_URL", "REDIS_URL", "DOCKER_HOST", "SSH_AUTH_SOCK",
    "GH_TOKEN", "GITHUB_TOKEN", "HF_TOKEN", "HUGGING_FACE_HUB_TOKEN",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN",
    "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN", "NPM_TOKEN", "PYPI_TOKEN",
})
_CREDENTIAL_WORD_RE = re.compile(
    r"(?:^|_)(?:TOKEN|SECRETS?|PASSWORDS?|PASSWD|PASSPHRASE|APIKEYS?|API_KEYS?|ACCESS_KEYS?|ACCESSKEY"
    r"|PRIVATE_KEY|SECRET_KEY|CREDENTIALS?|OAUTH|AUTHORIZATION|COOKIES?|BEARER|PAT)(?:_|$)",
    re.I,
)


def is_credential_name(name: str) -> bool:
    """True when an environment variable name carries a credential."""
    upper = name.upper()
    return (
        upper.startswith(_RESERVED_CREDENTIAL_PREFIXES)
        or upper in _KNOWN_CREDENTIAL_NAMES
        or _CREDENTIAL_WORD_RE.search(upper) is not None
    )

_ENV_NAME_RE = re.compile(r"[A-Z][A-Z0-9_]{0,63}")
_IMAGE_RE = re.compile(r"[a-z0-9][a-z0-9._/:@${}+-]{0,254}", re.I)
_USER_RE = re.compile(r"(?P<uid>[0-9]{1,10})(?::(?P<gid>[0-9]{1,10}))?")
_ABS_PATH_RE = re.compile(r"/[A-Za-z0-9._/-]{1,200}")
_VOLUME_NAME_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,40}")
_MODEL_ID_RE = re.compile(r"[\x21-\x7e]{1,256}")
_ORIGIN_RE = re.compile(r"http://[^/?#\s]+")


class SealedRenderError(ValueError):
    """A declaration that is never rendered. ``code`` is fixed."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class SealedWorkload:
    """What a caller (the right-hand build) declares for one sealed place.

    ``model_target`` comes from the runtime registry and must classify as
    LAN or tailnet (§2); a cloud runtime on a sealed place is refused.
    ``volumes`` are the harness's own session volumes: ``(name, target)``,
    rendered as the named volume ``mc-sealed-<slug>-<name>``.
    """

    slug: str
    image: str
    user: str
    model_target: str
    model_id: str
    model_needs_key: bool = False
    volumes: tuple[tuple[str, str], ...] = ()
    tmpfs: tuple[str, ...] = DEFAULT_TMPFS
    environment: Mapping[str, str] = field(default_factory=dict)
    command: tuple[str, ...] | None = None
    pids_limit: int = DEFAULT_PIDS_LIMIT
    mem_limit: str = DEFAULT_MEM_LIMIT


# ── names ────────────────────────────────────────────────────────────────────


def env_suffix(slug: str) -> str:
    """The one slug → variable-name mapping (same as the agent token's)."""
    return slug.upper().replace("-", "_")


def mc_token_env(slug: str) -> str:
    return f"MC_TOKEN_{env_suffix(slug)}"


def model_key_env(slug: str) -> str:
    return f"MC_MODEL_KEY_{env_suffix(slug)}"


def egress_volume(slug: str) -> str:
    return f"{EGRESS_VOLUME_PREFIX}{slug}"


def sealed_service_name(slug: str) -> str:
    return f"{SEALED_PREFIX}{slug}"


def session_volume(slug: str, name: str) -> str:
    return f"{SEALED_PREFIX}{slug}-{name}"


# ── validation (render time, §2) ─────────────────────────────────────────────


#: Private ranges a model target may not sit in although they classify as
#: LAN: Docker's default address pools (the bridge gateway ``172.17.0.1`` and
#: every compose network ``172.18–31.0.0/16`` reach the host's own ports or
#: other containers). ``MC_SEALED_MODEL_DENY_CIDRS`` (comma-separated) replaces
#: the list — e.g. to add a Docker Desktop VM network, or to clear it for a
#: model server that really sits in 172.16.0.0/12.
DEFAULT_MODEL_DENY_CIDRS = "172.16.0.0/12"


def model_deny_networks() -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
    raw = os.environ.get("MC_SEALED_MODEL_DENY_CIDRS", DEFAULT_MODEL_DENY_CIDRS)
    out = []
    for part in raw.split(","):
        if part.strip():
            try:
                out.append(ipaddress.ip_network(part.strip(), strict=False))
            except ValueError:
                raise SealedRenderError("model_deny_list_invalid") from None
    return out


def validate_model_target(target: str) -> str:
    """Origin only, LAN or tailnet, never loopback/link-local/metadata, never
    a Docker network (``model_deny_networks``)."""
    if not isinstance(target, str) or not _ORIGIN_RE.fullmatch(target):
        raise SealedRenderError("model_target_invalid")
    host = extract_host(target)
    if classify_address(host) not in (CLASS_LAN, CLASS_TAILSCALE):
        raise SealedRenderError("model_target_not_private")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None  # a *.ts.net name
    if ip is not None and (ip.is_loopback or ip.is_link_local or ip.is_multicast
                           or ip.is_unspecified or ip.is_reserved):
        raise SealedRenderError("model_target_not_private")
    if ip is not None and any(ip in net for net in model_deny_networks()):
        raise SealedRenderError("model_target_docker_network")
    return target


def _validate(w: SealedWorkload) -> None:
    if not isinstance(w.slug, str) or not WORKLOAD_RE.fullmatch(w.slug) or w.slug in RESERVED_SLUGS:
        raise SealedRenderError("slug_invalid")
    if not isinstance(w.image, str) or not _IMAGE_RE.fullmatch(w.image):
        raise SealedRenderError("image_invalid")
    m = _USER_RE.fullmatch(w.user or "")
    if not m or int(m.group("uid")) == 0 or (m.group("gid") is not None and int(m.group("gid")) == 0):
        raise SealedRenderError("user_must_be_non_root")
    validate_model_target(w.model_target)
    if not isinstance(w.model_id, str) or not _MODEL_ID_RE.fullmatch(w.model_id):
        raise SealedRenderError("model_id_invalid")
    targets = [t for t in w.tmpfs] + [t for _, t in w.volumes] + [WORKLOAD_SOCKET_DIR]
    for t in targets:
        if not _ABS_PATH_RE.fullmatch(t) or ".." in t.split("/"):
            raise SealedRenderError("mount_target_invalid")
    if len(set(targets)) != len(targets):
        raise SealedRenderError("mount_target_duplicate")
    for name, _ in w.volumes:
        if not _VOLUME_NAME_RE.fullmatch(name):
            raise SealedRenderError("volume_name_invalid")
    for key, value in w.environment.items():
        if not _ENV_NAME_RE.fullmatch(key) or not isinstance(value, str) or "\n" in value:
            raise SealedRenderError("environment_invalid")
        if key in _fixed_environment(w.slug, "0" * 64) or is_credential_name(key):
            raise SealedRenderError("environment_credential_refused")
        if "${" in value or "$" in value:
            raise SealedRenderError("environment_interpolation_refused")
    if not isinstance(w.pids_limit, int) or not 16 <= w.pids_limit <= 65536:
        raise SealedRenderError("limits_invalid")
    if not re.fullmatch(r"[1-9][0-9]{0,5}[kmg]", w.mem_limit or ""):
        raise SealedRenderError("limits_invalid")
    if w.command is not None and not all(isinstance(c, str) and "\n" not in c for c in w.command):
        raise SealedRenderError("command_invalid")


def validate_workloads(workloads: Sequence[SealedWorkload]) -> None:
    """Every declaration valid; no two slugs, no two variable names alike
    (``a-b`` and ``a_b`` both map to ``MC_TOKEN_A_B``, §2)."""
    seen_slugs: set[str] = set()
    seen_env: set[str] = set()
    for w in workloads:
        _validate(w)
        if w.slug in seen_slugs:
            raise SealedRenderError("slug_duplicate")
        seen_slugs.add(w.slug)
        suffix = env_suffix(w.slug)
        if suffix in seen_env:
            raise SealedRenderError("slug_env_name_collision")
        seen_env.add(suffix)


# ── rendering ────────────────────────────────────────────────────────────────


def _fixed_environment(slug: str, profile_hash: str) -> dict[str, str]:
    return {
        # The upstream is the first path segment (§4); tools extend the base.
        "MC_API_URL": f"{FORWARDER_BASE}/mc",
        "OPENAI_BASE_URL": f"{FORWARDER_BASE}/model/v1",
        # Tools that insist on a token get the placeholder; the guard drops it
        # and attaches the real credential (§5).
        "MC_TOKEN": PLACEHOLDER_TOKEN,
        # mc-mcp's agent mode reads MC_AGENT_TOKEN (scripts/mc-mcp.py); without
        # it the tools would not run as an agent at all (S1r).
        "MC_AGENT_TOKEN": PLACEHOLDER_TOKEN,
        "OPENAI_API_KEY": PLACEHOLDER_TOKEN,
        "MC_SEAL_WORKLOAD": slug,
        "MC_SEAL_PROFILE": PROFILE_ID,
        "MC_SEAL_PROFILE_HASH": profile_hash,
    }


def render_bindings(workloads: Sequence[SealedWorkload], *, mc_target: str = DEFAULT_MC_TARGET) -> bytes:
    """The bindings file: ``{"v":1,"bindings":[...]}``, no secret."""
    validate_workloads(workloads)
    profile_hash = load_profile(PROFILE_ID).hash
    bindings = []
    for w in workloads:
        model: dict[str, Any] = {"target": w.model_target, "model": w.model_id}
        if w.model_needs_key:
            model["credential_env"] = model_key_env(w.slug)
        bindings.append({
            "workload": w.slug,
            "profile": PROFILE_ID,
            "profile_hash": profile_hash,
            "upstreams": {
                "mc": {"target": mc_target, "credential_env": mc_token_env(w.slug)},
                "model": model,
            },
        })
    return (json.dumps({"v": 1, "bindings": bindings}, indent=1, sort_keys=False) + "\n").encode("ascii")


def bindings_sha256(workloads: Sequence[SealedWorkload], *, mc_target: str = DEFAULT_MC_TARGET) -> str:
    """The sha256 of the bindings file ``write_bindings_file`` writes."""
    return hashlib.sha256(render_bindings(workloads, mc_target=mc_target)).hexdigest()


def sealed_service(w: SealedWorkload, *, profile_hash: str | None = None) -> dict[str, Any]:
    """The sealed container profile (§1) — the one function every sealed
    service is rendered from."""
    _validate(w)
    profile_hash = profile_hash or load_profile(PROFILE_ID).hash
    env = dict(sorted(w.environment.items()))
    env.update(_fixed_environment(w.slug, profile_hash))
    volumes = [f"{egress_volume(w.slug)}:{WORKLOAD_SOCKET_DIR}:ro"]
    volumes += [f"{session_volume(w.slug, name)}:{target}:rw" for name, target in w.volumes]
    svc: dict[str, Any] = {
        "image": w.image,
        "container_name": sealed_service_name(w.slug),
        "network_mode": "none",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "ipc": "private",
        "user": w.user,
        "tmpfs": [f"{t}:{TMPFS_OPTIONS}" for t in w.tmpfs],
        "pids_limit": w.pids_limit,
        "mem_limit": w.mem_limit,
        "volumes": volumes,
        "environment": env,
        "labels": {SEAL_LABEL: "1", "mc.seal.workload": w.slug},
        "restart": "unless-stopped",
        "stop_grace_period": "20s",
    }
    if w.command is not None:
        svc["command"] = list(w.command)
    return svc


# Characters a host path may not carry into a compose short-syntax bind
# (``:`` and ``,`` split it, ``$`` is interpolated) or into one YAML line.
_HOST_PATH_FORBIDDEN = re.compile(r"[:,$\x00-\x1f\x7f\"'\\]")


def bindings_host_dir(repo_host_path: str = "") -> str:
    """The bind source of the guard's bindings folder (``/etc/mc-egress``).

    ``repo_host_path`` is ``MC_REPO_HOST_PATH``: the absolute host path of
    the checkout whose ``docker/`` folder the backend writes to (mounted at
    ``MC_REPO_PATH/docker``). Empty → ``./docker/egress``, resolved by the
    docker daemon against the compose project directory — the same folder
    as long as ``MC_REPO_PATH`` *is* that host path. Set → the absolute
    ``<repo_host_path>/docker/egress``: the backend's compose calls (project
    directory ``MC_REPO_PATH``) and the host's (``scripts/start-all.sh``,
    ``scripts/egress-guard-sync.sh``, run from the checkout) read this one
    string from the same fleet file, so both name the same source and compose
    does not recreate the guard back and forth.
    """
    raw = repo_host_path.strip()
    if not raw:
        return BINDINGS_HOST_DIR
    if not raw.startswith("/") or _HOST_PATH_FORBIDDEN.search(raw) or ".." in raw.split("/"):
        raise SealedRenderError("repo_host_path_invalid")
    root = posixpath.normpath(raw)
    return posixpath.join(root, "docker", BINDINGS_DIRNAME)


def guard_service(workloads: Sequence[SealedWorkload], *, network: str = DEFAULT_MC_NETWORK,
                  image: str, mc_target: str = DEFAULT_MC_TARGET,
                  bindings_dir: str = BINDINGS_HOST_DIR) -> dict[str, Any]:
    """The egress guard (§2): uid 0 with nothing attached."""
    env: dict[str, str] = {
        "MC_EGRESS_BINDINGS": GUARD_BINDINGS_FILE,
        # The hash of the bindings file rendered with this service: any
        # binding change changes the service, so compose recreates the guard
        # (it reads its bindings only at start), and the guard refuses a file
        # with another hash — a checkout other than the one MC rendered.
        # ``mc_target`` must be the one the bindings file is written with.
        "MC_EGRESS_BINDINGS_SHA256": bindings_sha256(workloads, mc_target=mc_target),
        "MC_EGRESS_SOCKET_ROOT": GUARD_SOCKET_ROOT,
        "MC_EGRESS_AUDIT_FILE": GUARD_AUDIT_FILE,
        "PYTHONDONTWRITEBYTECODE": "1",
    }
    for w in workloads:
        env[mc_token_env(w.slug)] = "${%s:-}" % mc_token_env(w.slug)
        if w.model_needs_key:
            env[model_key_env(w.slug)] = "${%s:-}" % model_key_env(w.slug)
    volumes = [f"{bindings_dir}:{GUARD_BINDINGS_DIR}:ro", f"{AUDIT_VOLUME}:{GUARD_AUDIT_DIR}:rw"]
    volumes += [f"{egress_volume(w.slug)}:{GUARD_SOCKET_ROOT}/{w.slug}:rw" for w in workloads]
    return {
        "image": image,
        "container_name": GUARD_CONTAINER,
        "entrypoint": ["python", "-m", "app.egress_proxy"],
        "command": [],
        "init": True,
        "user": "0",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "read_only": True,
        "ipc": "private",
        # The socket root is a small tmpfs so the guard can hold its lock
        # file there; each workload's volume mounts below it.
        "tmpfs": [f"{GUARD_SOCKET_ROOT}:rw,nosuid,nodev,noexec,mode=0755,size=1m"],
        "pids_limit": GUARD_PIDS_LIMIT,
        "mem_limit": GUARD_MEM_LIMIT,
        "networks": [network],
        "volumes": volumes,
        "environment": env,
        "labels": {GUARD_LABEL: "1"},
        "restart": "unless-stopped",
        "stop_grace_period": "10s",
    }


def backend_image_ref(main_compose: Path) -> str:
    """The backend's image reference exactly as the main compose file names
    it (tag interpolation included), so the guard runs the same image the
    backend runs (§2)."""
    try:
        doc = yaml.safe_load(main_compose.read_text(encoding="utf-8"))
        image = doc["services"][MAIN_COMPOSE_BACKEND_SERVICE]["image"]
    except (OSError, yaml.YAMLError, KeyError, TypeError):
        raise SealedRenderError("guard_image_unknown") from None
    if not isinstance(image, str) or not _IMAGE_RE.fullmatch(image):
        raise SealedRenderError("guard_image_unknown")
    return image


def volume_declarations(workloads: Sequence[SealedWorkload]) -> dict[str, dict[str, Any]]:
    names = [AUDIT_VOLUME] + [egress_volume(w.slug) for w in workloads]
    names += [session_volume(w.slug, n) for w in workloads for n, _ in w.volumes]
    # Fixed names: the guard and the workload must see the same volume,
    # whatever the compose project is called.
    return {n: {"name": n, "labels": {"mc.egress": "1"}} for n in names}


def render_services(workloads: Sequence[SealedWorkload], *, network: str = DEFAULT_MC_NETWORK,
                    guard_image: str | None = None,
                    mc_target: str = DEFAULT_MC_TARGET,
                    bindings_dir: str = BINDINGS_HOST_DIR) -> dict[str, dict[str, Any]]:
    validate_workloads(workloads)
    if not workloads:
        return {}
    profile_hash = load_profile(PROFILE_ID).hash
    if not guard_image or not _IMAGE_RE.fullmatch(guard_image):
        raise SealedRenderError("guard_image_unknown")
    services = {GUARD_SERVICE: guard_service(workloads, network=network, image=guard_image,
                                             mc_target=mc_target, bindings_dir=bindings_dir)}
    for w in workloads:
        services[sealed_service_name(w.slug)] = sealed_service(w, profile_hash=profile_hash)
    return services


def _yaml_block(mapping: Mapping[str, Any], indent: int) -> list[str]:
    text = yaml.safe_dump(dict(mapping), sort_keys=False, default_flow_style=False, width=4096)
    pad = " " * indent
    return [pad + line if line else line for line in text.rstrip("\n").split("\n")]


def _strip_block(lines: list[str], begin: str, end: str) -> tuple[list[str], int | None]:
    """Remove a generated block (markers included). Returns the lines and
    the index the block started at (``None`` when there was none)."""
    try:
        start = lines.index(begin)
    except ValueError:
        return lines, None
    try:
        stop = lines.index(end, start)
    except ValueError:
        raise SealedRenderError("generated_block_unterminated") from None
    return lines[:start] + lines[stop + 1:], start


def _top_level_key_index(lines: list[str], key: str) -> int | None:
    for i, line in enumerate(lines):
        if re.match(rf"^{key}:\s*(\{{\s*\}})?\s*$", line):
            return i
    return None


def apply_sealed_section(content: str, workloads: Sequence[SealedWorkload] | None, *,
                         network: str = DEFAULT_MC_NETWORK, guard_image: str | None = None,
                         mc_target: str = DEFAULT_MC_TARGET,
                         bindings_dir: str = BINDINGS_HOST_DIR) -> str:
    """Put the generated sealed block into the fleet file text.

    ``None`` → the text is returned unchanged (today's callers). A list is
    authoritative: the previous block is replaced; an empty list removes it,
    so the guard disappears with the last sealed workload (ADR-114
    "Changing it later").
    """
    if workloads is None:
        return content
    workloads = list(workloads)
    validate_workloads(workloads)
    had_newline = content.endswith("\n")
    lines = content.split("\n")
    if had_newline:
        lines = lines[:-1]
    lines, _ = _strip_block(lines, BEGIN_SERVICES, END_SERVICES)
    lines, _ = _strip_block(lines, BEGIN_VOLUMES, END_VOLUMES)
    if not workloads:
        text = "\n".join(lines) + ("\n" if had_newline else "")
        return _restore_empty_map(text, "services")

    services = render_services(workloads, network=network, guard_image=guard_image, mc_target=mc_target,
                               bindings_dir=bindings_dir)
    svc_block = [BEGIN_SERVICES] + _yaml_block(services, 2) + [END_SERVICES]
    idx = _top_level_key_index(lines, "services")
    if idx is None:
        lines += ["", "services:"]
        idx = len(lines) - 1
    lines[idx] = "services:"
    lines[idx + 1:idx + 1] = svc_block

    vol_block = [BEGIN_VOLUMES] + _yaml_block(volume_declarations(workloads), 2) + [END_VOLUMES]
    vidx = _top_level_key_index(lines, "volumes")
    if vidx is None:
        lines += ["", "volumes:"]
        vidx = len(lines) - 1
    lines[vidx] = "volumes:"
    lines[vidx + 1:vidx + 1] = vol_block
    return "\n".join(lines) + "\n"


def _restore_empty_map(content: str, key: str) -> str:
    """``services:`` with no entry left becomes ``services: {}`` again."""
    lines = content.split("\n")
    idx = _top_level_key_index(lines, key)
    if idx is None:
        return content
    for line in lines[idx + 1:]:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if not line[0].isspace():
            break
        return content
    lines[idx] = f"{key}: {{}}"
    return "\n".join(lines)


def sealed_service_names(content_services: Iterable[str]) -> set[str]:
    """Services the sealed block owns (may disappear on a render)."""
    return {s for s in content_services if s == GUARD_SERVICE or s.startswith(SEALED_PREFIX)}


def write_bindings_file(directory: Path, workloads: Sequence[SealedWorkload], *,
                        mc_target: str = DEFAULT_MC_TARGET) -> Path | None:
    """Write ``<directory>/bindings.json`` atomically (0644, no secret).

    An empty set removes the file. Returns the path written, or ``None``."""
    target = directory / BINDINGS_FILENAME
    if not workloads:
        try:
            target.unlink()
        except FileNotFoundError:
            pass
        return None
    data = render_bindings(workloads, mc_target=mc_target)
    directory.mkdir(mode=BINDINGS_DIR_MODE, parents=True, exist_ok=True)
    directory.chmod(BINDINGS_DIR_MODE)
    tmp = directory / (BINDINGS_FILENAME + ".tmp")
    tmp.write_bytes(data)
    tmp.chmod(BINDINGS_FILE_MODE)
    tmp.replace(target)
    return target


# ── checks: merged compose config (§1) ───────────────────────────────────────

# Keys a sealed service may carry after ``docker compose config``. Anything
# else (``env_file``, ``networks``, ``devices``, ``pid``, ``privileged``,
# ``extra_hosts``, ``dns``, ``cap_add``, ``volumes_from``, …) is a violation.
SEALED_SERVICE_KEYS = frozenset({
    "image", "container_name", "network_mode", "cap_drop", "security_opt", "read_only",
    "ipc", "user", "tmpfs", "pids_limit", "mem_limit", "volumes", "environment", "labels",
    "restart", "stop_grace_period", "command", "entrypoint", "working_dir", "logging",
})
GUARD_SERVICE_KEYS = SEALED_SERVICE_KEYS | {"networks", "init"}


def _volume_entries(svc: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Short (``src:dst:mode``) and long (``docker compose config``) forms."""
    out: list[dict[str, Any]] = []
    for v in svc.get("volumes") or []:
        if isinstance(v, str):
            parts = v.split(":")
            src, dst = parts[0], parts[1] if len(parts) > 1 else parts[0]
            mode = parts[2] if len(parts) > 2 else "rw"
            kind = "bind" if src.startswith((".", "/", "~", "$")) else "volume"
            out.append({"type": kind, "source": src, "target": dst, "read_only": "ro" in mode.split(",")})
        elif isinstance(v, dict):
            out.append({"type": v.get("type"), "source": v.get("source"), "target": v.get("target"),
                        "read_only": bool(v.get("read_only"))})
        else:
            out.append({"type": "unknown"})
    return out


def _env_dict(svc: Mapping[str, Any]) -> dict[str, str]:
    env = svc.get("environment") or {}
    if isinstance(env, list):
        return dict((e.split("=", 1) + [""])[:2] for e in env)
    return {k: "" if v is None else str(v) for k, v in env.items()}


def _security_opts_ok(opts: Sequence[str]) -> bool:
    return list(opts) in (["no-new-privileges:true"], ["no-new-privileges=true"], ["no-new-privileges"])


def check_sealed_service_config(name: str, svc: Mapping[str, Any]) -> list[str]:
    v: list[str] = []
    for key in sorted(set(svc) - SEALED_SERVICE_KEYS):
        if key == "networks" and not svc[key]:
            continue  # compose config may print an empty map
        v.append(f"{name}: key_not_allowed:{key}")
    if svc.get("network_mode") != "none":
        v.append(f"{name}: network_mode_not_none")
    if list(svc.get("cap_drop") or []) != ["ALL"]:
        v.append(f"{name}: cap_drop_not_all")
    if not _security_opts_ok(svc.get("security_opt") or []):
        v.append(f"{name}: security_opt_not_exactly_no_new_privileges")
    if svc.get("read_only") is not True:
        v.append(f"{name}: root_not_read_only")
    if svc.get("ipc") != "private":
        v.append(f"{name}: ipc_not_private")
    m = _USER_RE.fullmatch(str(svc.get("user") or ""))
    if not m or int(m.group("uid")) == 0:
        v.append(f"{name}: user_not_non_root")
    if not svc.get("pids_limit"):
        v.append(f"{name}: pids_limit_missing")
    if not svc.get("mem_limit"):
        v.append(f"{name}: mem_limit_missing")
    tmpfs = svc.get("tmpfs") or []
    for t in ([tmpfs] if isinstance(tmpfs, str) else tmpfs):
        opts = t.split(":", 1)[1].split(",") if ":" in t else []
        if "nosuid" not in opts or "nodev" not in opts:
            v.append(f"{name}: tmpfs_without_nosuid_nodev")
    slug = name[len(SEALED_PREFIX):]
    egress = [e for e in _volume_entries(svc) if e["target"] == WORKLOAD_SOCKET_DIR]
    if len(egress) != 1 or egress[0]["source"] != egress_volume(slug) or not egress[0]["read_only"]:
        v.append(f"{name}: egress_volume_not_own_read_only")
    for e in _volume_entries(svc):
        if e["type"] != "volume":
            v.append(f"{name}: mount_not_named_volume")
        elif e["source"].startswith(EGRESS_VOLUME_PREFIX) and e["source"] != egress_volume(slug):
            v.append(f"{name}: foreign_egress_volume")
    for key, value in _env_dict(svc).items():
        if is_credential_name(key) and value != PLACEHOLDER_TOKEN:
            v.append(f"{name}: credential_in_environment:{key}")
    labels = svc.get("labels") or {}
    if isinstance(labels, list):
        labels = dict((label.split("=", 1) + [""])[:2] for label in labels)
    if labels.get(SEAL_LABEL) != "1":
        v.append(f"{name}: seal_label_missing")
    return v


def check_guard_service_config(svc: Mapping[str, Any]) -> list[str]:
    name = GUARD_SERVICE
    v: list[str] = []
    for key in sorted(set(svc) - GUARD_SERVICE_KEYS):
        v.append(f"{name}: key_not_allowed:{key}")
    if str(svc.get("user")) != "0":
        v.append(f"{name}: user_not_0")
    if list(svc.get("cap_drop") or []) != ["ALL"]:
        v.append(f"{name}: cap_drop_not_all")
    if not _security_opts_ok(svc.get("security_opt") or []):
        v.append(f"{name}: security_opt_not_exactly_no_new_privileges")
    if svc.get("read_only") is not True:
        v.append(f"{name}: root_not_read_only")
    if svc.get("ipc") != "private":
        v.append(f"{name}: ipc_not_private")
    for e in _volume_entries(svc):
        if e["type"] == "bind" and not (e["target"] == GUARD_BINDINGS_DIR and e["read_only"]):
            v.append(f"{name}: bind_not_allowed")
        if "docker.sock" in str(e.get("source")):
            v.append(f"{name}: docker_socket_mounted")
    for key in _env_dict(svc):
        if not (key.startswith(("MC_EGRESS_", "MC_TOKEN_", "MC_MODEL_KEY_")) or key == "PYTHONDONTWRITEBYTECODE"):
            v.append(f"{name}: environment_not_allowed:{key}")
    return v


def check_compose_config(config: Mapping[str, Any]) -> list[str]:
    """All violations of the sealed services in a merged compose config."""
    services = config.get("services") or {}
    violations: list[str] = []
    sealed = [n for n in services if n.startswith(SEALED_PREFIX)]
    for n in sealed:
        violations += check_sealed_service_config(n, services[n])
    if sealed:
        if GUARD_SERVICE not in services:
            violations.append("guard_service_missing")
        else:
            violations += check_guard_service_config(services[GUARD_SERVICE])
    return violations


# ── checks: docker inspect, from outside (§8 b) ──────────────────────────────


def check_sealed_inspect(inspect: Mapping[str, Any], slug: str) -> list[str]:
    """The outside check of one sealed container. Empty list = sealed."""
    v: list[str] = []
    networks = (inspect.get("NetworkSettings") or {}).get("Networks") or {}
    if set(networks) != {"none"}:
        v.append("networks_not_exactly_none")
    host = inspect.get("HostConfig") or {}
    if host.get("NetworkMode") != "none":
        v.append("network_mode_not_none")
    cap_drop = [c.upper().removeprefix("CAP_") for c in (host.get("CapDrop") or [])]
    if "ALL" not in cap_drop:
        v.append("cap_drop_not_all")
    if host.get("CapAdd"):
        v.append("cap_add_present")
    if host.get("Privileged"):
        v.append("privileged")
    if host.get("ReadonlyRootfs") is not True:
        v.append("root_not_read_only")
    if host.get("IpcMode") != "private":
        v.append("ipc_not_private")
    if host.get("PidMode"):
        v.append("pid_mode_set")
    if host.get("UsernsMode"):
        v.append("userns_mode_set")
    if host.get("Devices"):
        v.append("devices_present")
    if host.get("ExtraHosts"):
        v.append("extra_hosts_present")
    opts = host.get("SecurityOpt") or []
    if not any(o.replace("=", ":") in ("no-new-privileges:true", "no-new-privileges") for o in opts):
        v.append("no_new_privileges_missing")
    if any("unconfined" in o or o.startswith("label=disable") or o.startswith("label:disable") for o in opts):
        v.append("security_profile_unconfined")
    for b in host.get("Binds") or []:
        if b.split(":", 1)[0].startswith(("/", ".", "~")):  # named volumes are listed here too
            v.append("bind_mount_present")
    mounts = inspect.get("Mounts") or []
    egress = [m for m in mounts if m.get("Destination") == WORKLOAD_SOCKET_DIR]
    for m in mounts:
        if m.get("Type") != "volume":
            v.append("mount_not_named_volume")
        elif str(m.get("Name", "")).startswith(EGRESS_VOLUME_PREFIX) and m.get("Name") != egress_volume(slug):
            v.append("foreign_egress_volume")
    if len(egress) != 1 or egress[0].get("Name") != egress_volume(slug) or egress[0].get("RW") is not False:
        v.append("egress_volume_not_own_read_only")
    config = inspect.get("Config") or {}
    m = _USER_RE.fullmatch(str(config.get("User") or ""))
    if not m or int(m.group("uid")) == 0:
        v.append("user_not_non_root")
    if (config.get("Labels") or {}).get(SEAL_LABEL) != "1":
        v.append("seal_label_missing")
    for entry in config.get("Env") or []:
        key, _, value = entry.partition("=")
        if is_credential_name(key) and value != PLACEHOLDER_TOKEN:
            v.append(f"credential_in_environment:{key}")
    return sorted(set(v))


Runner = Callable[[list[str]], "subprocess.CompletedProcess[str]"]


def _docker(args: list[str]) -> "subprocess.CompletedProcess[str]":
    # Through the drain guard (ADR-094 decision 7); imported here so the
    # module itself stays settings-free for the CI job.
    from app.services import docker_gateway

    return docker_gateway.run(args, capture_output=True, text=True, timeout=15)


def enforce_sealed_container(slug: str, *, run: Runner = _docker) -> list[str]:
    """The outside check as the backend runs it (§8 b): ``docker inspect``
    through the socket proxy; on any violation the container is stopped.

    Returns the violations (empty = sealed). A container that cannot be
    inspected is reported (``inspect_failed``) and stopped too — fail closed.
    Called after every start and on the health cycle by the code that owns
    sealed places (the right-hand build, ADR-110); nothing calls it while no
    sealed workload exists.
    """
    name = sealed_service_name(slug)
    proc = run(["container", "inspect", name])
    try:
        items = json.loads(proc.stdout) if proc.returncode == 0 else None
        doc = items[0] if isinstance(items, list) and len(items) == 1 else None
    except ValueError:
        doc = None
    violations = ["inspect_failed"] if not isinstance(doc, dict) else check_sealed_inspect(doc, slug)
    if violations:
        run(["stop", "-t", "5", name])
    return violations


def _main(argv: Sequence[str]) -> int:
    if len(argv) == 2 and argv[0] == "inspect":
        try:
            doc = json.loads(sys.stdin.read())
        except ValueError:
            print("inspect_json_invalid")
            return 2
        items = doc if isinstance(doc, list) else [doc]
        if len(items) != 1 or not isinstance(items[0], dict):
            print("inspect_json_invalid")
            return 2
        violations = check_sealed_inspect(items[0], argv[1])
    elif len(argv) == 1 and argv[0] == "config":
        try:
            doc = json.loads(sys.stdin.read())
        except ValueError:
            print("config_json_invalid")
            return 2
        violations = check_compose_config(doc)
        if not any(n.startswith(SEALED_PREFIX) for n in (doc.get("services") or {})):
            violations.append("no_sealed_service")
    else:
        print("usage: python -m app.services.sealed_workloads inspect <slug> | config  (JSON on stdin)")
        return 2
    for line in violations:
        print(line)
    return 1 if violations else 0


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
