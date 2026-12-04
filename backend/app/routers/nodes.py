"""
Nodes API — self-registration + push telemetry for mc-node-agent
(fleet & recipes v2, phase 1; see docs/plans/2026-08-30-node-agent-telemetry-phase1.md).

Decision (operator, 30.08.2026): SSH pull telemetry only works with pre-wired
keys — a new user without SSH access never sees metrics. This router turns
the model around: a device registers itself with a pairing code and then
pushes its telemetry over HTTPS every 15 s.

Endpoints, by auth level:
- POST /pairing-codes  — admin-only (like hosts.py writes): mints a
  short-lived code that the operator carries to the target device.
- GET  /agent-script    — UNAUTHENTICATED: serves this running instance's
  mc-node-agent.py (the install one-liner curls from here).
- POST /pair            — UNAUTHENTICATED (the code IS the auth, single use
  and valid for 15 minutes): trades the code for a node_token.
- POST /heartbeat        — Bearer node_token, compared in constant time
  against the stored hash (never the plain-text token in the DB).
- GET  /{host_id}/inventory — like hosts.py reads: last reported weights
  inventory (addendum, for phase 2).
- GET  /{host_id}/device-state — like hosts.py reads: desired state, actual
  state and the fully computed status light for the device tile (device
  control 01.09.2026).
- PUT  /{host_id}/device-state — admin-only: set the desired state. What
  lands here the agent runs on the device as root.

Phase 1 scope is pure monitoring: `commands` in the heartbeat response is
deliberately always an empty list (placeholder for phase 3 — command execution).
"""
import hashlib
import hmac
import os
import secrets
import socket
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit, urlunsplit

from fastapi import APIRouter, Depends, HTTPException, Security, status
from fastapi.responses import PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role, require_user
from app.config import node_agent_base_url, node_agent_base_urls, settings
from app.database import get_session
from app.models.host import Host, normalise_role
from app.models.host_pairing_code import HostPairingCode
from app.services import address_classify
from app.services import device_state as device_state_service
from app.utils import ensure_aware, slugify, utcnow

router = APIRouter(prefix="/api/v1/nodes", tags=["nodes"])

_bearer_scheme = HTTPBearer(auto_error=False)

PAIRING_CODE_TTL_MINUTES = 15
HEARTBEAT_INTERVAL_S = 15
_HEARTBEAT_MIN_INTERVAL_S = 5  # rate guard — see heartbeat()

# No 0/O/1/I — a code that gets read aloud off a terminal must not be
# ambiguous between digit and letter.
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
_CODE_LENGTH = 8

# Where the docker-compose mount of the agent DIRECTORY
# (./scripts/node-agent -> /app/scripts/node-agent:ro) lands in the backend
# container — the same "soft, feature-gated" convention as jarvis_core.
#
# Why a directory and no longer the single file (P2, 02.09.2026): a
# single-file bind mount hangs on the file's inode. `git checkout` in the
# deploy worktree writes the file ANEW (different inode) — the mount then
# pointed into the void and GET /agent-script returned 404 although the file
# was on disk (confirmed 01.09.2026). A directory mount resolves the name
# again on every access and survives that. See get_agent_script().
_AGENT_SCRIPT_DIR = Path("/app/scripts/node-agent")
_AGENT_SCRIPT_NAME = "mc-node-agent.py"

_AGENT_INSTALL_PATH = "/usr/local/bin/mc-node-agent.py"


def _generate_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def _build_install_command(code: str, base_url: str | None = None) -> str:
    """Downloads to a real path first (not `curl | python3 -`): --install's
    systemd unit needs a stable ExecStart path, which a stdin-piped script
    can never have (no __file__ to point at).

    Review finding #10 (30.08.2026): this used to curl a GitHub raw URL
    pinned to `main`, which drifts from whatever version THIS backend
    actually understands (heartbeat schema, endpoint paths) — a fork, a
    self-host on a different branch, or just this repo's own next release
    would hand out an agent that doesn't match the API it's talking to.
    Serving the running instance's own copy (GET /agent-script) makes the
    two inseparable by construction.

    ``base_url`` = one of the addresses from :func:`install_base_urls`;
    without it, the previous single address (backwards compatibility).
    """
    base_url = (base_url or node_agent_base_url()).rstrip("/")
    return (
        f"sudo curl -fsSL {base_url}/api/v1/nodes/agent-script -o {_AGENT_INSTALL_PATH} && "
        f"sudo python3 {_AGENT_INSTALL_PATH} --mc-url {base_url} --pair {code} --install"
    )


# ── Install command with address choice (P2, contract 02.09.2026) ────────────
#
# A box on the LAN does not reach MC under the Tailscale address (and vice
# versa). Instead of guessing, the UI gets ONE line per address under which
# this MC is reachable, with a label — the operator picks the one that fits
# their box.
#
# Where the addresses come from (order = trust):
#   1. MC_NODE_AGENT_BASE_URL — since P2 also a comma-separated list.
#   2. MC_BASE_URL (except localhost — that reaches no other box).
#   3. PUBLIC_HOST (like phone_test_url: bare host, http:// in front).
#   4. Network interfaces of the backend process — ONLY outside Docker.
#      In the container these are bridge addresses (172.x) under which no
#      box reaches MC; the container does not know the Mac's LAN address.
#      Scheme + port then come from MC_BASE_URL ("the way MC is otherwise
#      reached, only a different address").
# Labels via address_classify (see _LABELS below): Tailscale network, private
# IP (LAN), public IP, DNS name. Sorted Tailscale → LAN → DNS name → public,
# duplicate addresses are dropped. The public and DNS-name labels are still
# German: NodePairingDialog.tsx maps exactly these strings to i18n keys —
# change both sides together.

_LABELS = {
    address_classify.CLASS_TAILSCALE: "Tailscale",
    address_classify.CLASS_LAN: "LAN",
    address_classify.CLASS_PUBLIC: "Öffentlich",
    address_classify.CLASS_UNKNOWN: "Adresse",
}
_LABEL_RANK = {"Tailscale": 0, "LAN": 1, "Adresse": 2, "Öffentlich": 3}
_LOCALHOST_NAMES = {"localhost", "127.0.0.1", "::1", "0.0.0.0", ""}


def _running_in_container() -> bool:
    return os.path.exists("/.dockerenv")


def _interface_addresses() -> list[str]:
    """Private IPv4 addresses of the own interfaces — best effort, never an
    exception. Empty in the container (see the block comment above)."""
    if _running_in_container():
        return []
    found: list[str] = []
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            if addr not in found and address_classify.is_lan(addr):
                found.append(addr)
    except (socket.gaierror, OSError):
        return []
    return found


def _with_host(reference_url: str, host: str) -> str:
    """Scheme + port of the reference URL, but with a different address."""
    parts = urlsplit(reference_url if "://" in reference_url else f"http://{reference_url}")
    port = f":{parts.port}" if parts.port else ""
    return urlunsplit((parts.scheme or "http", f"{host}{port}", "", "", ""))


def install_base_urls() -> list[dict[str, str]]:
    """All addresses under which a box can reach this MC —
    ``[{"label": "Tailscale", "url": "https://…"}, {"label": "LAN", …}]``.

    Always at least one entry: if all configuration is missing, it stays the
    previous single address (node_agent_base_url), so ``install_command``
    is never empty.
    """
    raw: list[str] = list(node_agent_base_urls())
    if settings.mc_base_url:
        raw.append(settings.mc_base_url)
    if settings.public_host:
        raw.append(f"http://{settings.public_host}")
    reference = raw[0] if raw else node_agent_base_url()
    raw.extend(_with_host(reference, addr) for addr in _interface_addresses())

    # Duplicates by ADDRESS, not by URL: if the Tailscale name is already in
    # the list as https://, PUBLIC_HOST must not add it again as http:// —
    # on an https-only instance that line would be dead.
    # The source named first (more trustworthy) wins.
    seen_hosts: set[str] = set()
    entries: list[dict[str, str]] = []
    for url in raw:
        url = (url or "").strip().rstrip("/")
        if not url:
            continue
        host = address_classify.extract_host(url).lower()
        if host in _LOCALHOST_NAMES or host in seen_hosts:
            continue
        seen_hosts.add(host)
        entries.append({"label": _LABELS[address_classify.classify_address(url)], "url": url})
    if not entries:
        entries.append({"label": "Adresse", "url": node_agent_base_url().rstrip("/")})

    entries.sort(key=lambda e: _LABEL_RANK[e["label"]])
    # Two LAN addresses → "LAN", "LAN 2": the label stays unambiguous.
    counts: dict[str, int] = {}
    for entry in entries:
        counts[entry["label"]] = counts.get(entry["label"], 0) + 1
        if counts[entry["label"]] > 1:
            entry["label"] = f"{entry['label']} {counts[entry['label']]}"
    return entries


def build_install_commands(code: str) -> list[dict[str, str]]:
    """One line per address — ``[{"label", "url", "cmd"}]``. The first one is
    also the old ``install_command`` field."""
    return [
        {"label": e["label"], "url": e["url"], "cmd": _build_install_command(code, e["url"])}
        for e in install_base_urls()
    ]


async def _unique_slug(session: AsyncSession, hostname: str) -> str:
    """Same dedup shape as group_service's doc_slug — base name, then -2, -3, …"""
    base = slugify(hostname, max_length=56) or "agent"
    slug = base
    i = 2
    while (await session.exec(select(Host).where(Host.slug == slug))).first() is not None:
        slug = f"{base}-{i}"
        i += 1
    return slug


async def _resolve_host(session: AsyncSession, host_id: str) -> Host | None:
    """Slug-or-UUID lookup — mirrors hosts.py's _get_host so /nodes/{host_id}/…
    accepts the same identifiers as /hosts/{host_id}/…."""
    host = (await session.exec(select(Host).where(Host.slug == host_id))).first()
    if not host:
        try:
            host_uuid = uuid.UUID(host_id)
        except ValueError:
            host_uuid = None
        if host_uuid is not None:
            host = await session.get(Host, host_uuid)
    return host


async def _authenticate_node(
    session: AsyncSession,
    credentials: HTTPAuthorizationCredentials | None,
) -> Host:
    """Bearer node_token → Host, hash-compared in constant time.

    Iterates the (small — one fleet's worth of GPU boxes) set of hosts that
    have ever paired, rather than a DB WHERE agent_token_hash = :hash — an
    indexed equality lookup only avoids table-scan cost, not the hmac
    requirement itself, and the fleet size here is never large enough for
    the scan to matter.
    """
    if not credentials or not credentials.credentials:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Node token missing")
    presented_hash = _hash_token(credentials.credentials)
    candidates = (
        await session.exec(select(Host).where(Host.agent_token_hash.is_not(None)))
    ).all()
    for host in candidates:
        if hmac.compare_digest(host.agent_token_hash, presented_hash):
            return host
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid node token")


# ── Pydantic bodies ──────────────────────────────────────────────────────────


class PairingCodeCreate(BaseModel):
    host_id: str | None = None
    display_name_hint: str | None = Field(default=None, max_length=128)
    # P2: role + SSH address from the operator — stored on the code and
    # transferred to the host on redemption (lead decision 02.09.2026).
    role: str | None = Field(default=None, max_length=16)
    ssh_host: str | None = Field(default=None, max_length=128)

    @field_validator("role")
    @classmethod
    def _role(cls, v: str | None) -> str | None:
        return normalise_role(v)


class InstallCommand(BaseModel):
    label: str  # one of the _LABELS values (+ a number for duplicates)
    url: str
    cmd: str


class PairingCodeResponse(BaseModel):
    code: str
    expires_at: datetime
    host_id: str | None
    # Backwards compatible: the first line of install_commands.
    install_command: str
    # P2: one line per address under which this MC is reachable.
    install_commands: list[InstallCommand]


class PairRequest(BaseModel):
    code: str = Field(min_length=1, max_length=12)
    hostname: str = Field(min_length=1, max_length=128)
    os: str | None = Field(default=None, max_length=64)
    arch: str | None = Field(default=None, max_length=32)
    agent_version: str | None = Field(default=None, max_length=32)
    # Stays in the schema only for compatibility and is NOT applied
    # (review 03.09.2026): /pair is unauthenticated — whoever has the code may
    # register, but not decide where MC later connects with its SSH key and
    # sends commands. The SSH address comes exclusively from the operator
    # (pairing code, form, PATCH).
    ssh_host: str | None = Field(default=None, max_length=128)


class PairResponse(BaseModel):
    node_token: str
    host_id: str
    heartbeat_interval_s: int = HEARTBEAT_INTERVAL_S


class NodeTelemetry(BaseModel):
    """Everything optional except ``ts`` — a box mid-boot or without a GPU
    still sends a valid heartbeat with most fields null (GB10/unified memory
    boxes null out the vram_* fields the same way TelemetryColumn already
    tolerates for SSH hosts)."""

    ts: datetime
    cpu_pct: float | None = None
    load1: float | None = None
    mem_used_mb: int | None = None
    mem_total_mb: int | None = None
    mem_available_mb: int | None = None
    swap_used_mb: int | None = None
    disk_used_gb: float | None = None
    disk_total_gb: float | None = None
    gpu_util_pct: int | None = None
    gpu_temp_c: int | None = None
    vram_used_mb: int | None = None
    vram_total_mb: int | None = None


class InventoryEntry(BaseModel):
    """One scanned model directory (scripts/node-agent/mc-node-agent.py's
    scan_model_inventory). ``hf_repo_id`` is only set for HF-cache-style
    entries (models--Org--Name); local models-local dirs leave it null and
    rely on name/size matching in Phase 2 instead."""

    name: str
    total_bytes: int
    file_count: int
    mtime_max: float | None = None
    hf_repo_id: str | None = None
    model_type: str | None = None


class DeviceMtu(BaseModel):
    """MTU as the device reports it — including the interface, because only
    the agent knows which one that is (MC never sets it)."""

    iface: str | None = Field(default=None, max_length=64)
    value: int | None = None


class AnchorReport(BaseModel):
    """One anchor from the allowlist, as the node-agent reports it
    (ADR-096 §3.2). Lenient like the rest of the actual state, but bounded —
    only what fits into a heartbeat is stored."""

    kind: str = Field(max_length=16)
    name: str = Field(max_length=device_state_service.ANCHOR_NAME_MAX)
    state: str = Field(max_length=16)
    reason: str | None = Field(default=None, max_length=64)


class DeviceState(BaseModel):
    """ACTUAL state as the node-agent reports it (contract 01.09.2026).

    Everything optional: a box without a GPU, with a missing OOM guard or
    with an agent that cannot read a field (yet) must still be able to send
    a valid heartbeat — exactly like NodeTelemetry.

    ``gpu_mode`` additionally allows ``unknown`` here: the device may admit
    that it could not determine the cap. The DESIRED side (DesiredState) is
    forbidden from that — MC must never command "unknown".
    """

    gpu_mode: str | None = Field(default=None, max_length=16)
    gpu_clock_mhz: int | None = None
    gpu_power_w: float | None = None
    gpu_temp_c: int | None = None
    min_free_kbytes: int | None = None
    oom_guard: str | None = Field(default=None, max_length=16)
    latency_tune: bool | None = None
    mtu: DeviceMtu | None = None
    applied_at: datetime | None = None
    last_error: str | None = Field(default=None, max_length=2048)
    # ADR-096 §3.2: running engines from the `watch` allowlist. Only agents
    # from 0.2.0 on send this; if it is missing, every anchor counts as
    # "unknown". `docker`: ok | no_access | unavailable — only for container
    # anchors.
    docker: str | None = Field(default=None, max_length=32)
    anchors: list[AnchorReport] | None = Field(
        default=None, max_length=2 * device_state_service.WATCH_MAX
    )


class HeartbeatRequest(BaseModel):
    telemetry: NodeTelemetry
    agent_version: str | None = Field(default=None, max_length=32)
    # Addendum 30.08.2026: the agent only attaches this every ~40th
    # heartbeat AND only when its own hash of the scan changed — omitted
    # (None) on every other heartbeat, which must leave the last stored
    # inventory untouched rather than wiping it (see heartbeat()).
    inventory: list[InventoryEntry] | None = None
    # Device control 01.09.2026: ONLY new agents send this. None means
    # "reported nothing" and must NOT clear the last stored actual state —
    # the same rule as for inventory above.
    device_state: DeviceState | None = None


class HeartbeatResponse(BaseModel):
    ok: bool = True
    heartbeat_interval_s: int = HEARTBEAT_INTERVAL_S
    # Phase 3 placeholder (command execution) — phase 1 never populates this.
    commands: list = Field(default_factory=list)
    # Desired state (device control, 01.09.2026). Backwards compatible: the
    # field is ONLY added, all existing fields stay unchanged, and if no
    # desired state is set it drops out of the response entirely thanks to
    # response_model_exclude_none — an old agent sees exactly the same
    # response as before.
    desired_state: dict | None = None


class InventoryResponse(BaseModel):
    host_id: str
    agent_inventory: list[dict] | None
    agent_inventory_updated_at: datetime | None


# ── Endpoints ────────────────────────────────────────────────────────────────


async def mint_pairing_code(
    session: AsyncSession,
    *,
    host_id: uuid.UUID | None = None,
    display_name_hint: str | None = None,
    role: str | None = None,
    ssh_host: str | None = None,
) -> HostPairingCode:
    """Core of POST /pairing-codes, factored out so services/host_onboarding.py
    (Phase 2 — the auto-onboarding job mints one internally to install the
    node-agent over the same SSH session it already has, no HTTP round-trip
    to itself) can call it directly instead of duplicating the code-gen +
    collision-safety-net logic. The router below is now a thin HTTP wrapper.
    """
    code = _generate_code()
    for _ in range(5):  # collision safety net — practically never hit at 32^8 codes
        if not (await session.exec(select(HostPairingCode).where(HostPairingCode.code == code))).first():
            break
        code = _generate_code()

    expires_at = utcnow() + timedelta(minutes=PAIRING_CODE_TTL_MINUTES)
    pairing = HostPairingCode(
        code=code,
        host_id=host_id,
        display_name_hint=display_name_hint,
        role=role,
        ssh_host=(ssh_host or "").strip() or None,
        expires_at=expires_at,
    )
    session.add(pairing)
    await session.commit()
    return pairing


def read_agent_script_or_none(script_dir: Path | None = None) -> str | None:
    """This instance's own scripts/node-agent/mc-node-agent.py, or None when
    the docker-compose mount (_AGENT_SCRIPT_DIR) is missing. Used by
    GET /agent-script and services/host_onboarding.py (which writes the file
    directly over the SSH session it already has — no HTTP detour).

    Reads fresh from the directory on EVERY call (no cache): after a deploy
    the new file is there, and exactly that one should go out.
    """
    path = (script_dir or _AGENT_SCRIPT_DIR) / _AGENT_SCRIPT_NAME
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


@router.post("/pairing-codes", response_model=PairingCodeResponse)
async def create_pairing_code(
    body: PairingCodeCreate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Mints a one-shot, 15-minute pairing code + the ready-to-paste install
    command. Admin-only — same rationale as host writes (hosts.py): this
    provisions a new device that will later push data into the registry."""
    host_uuid: uuid.UUID | None = None
    if body.host_id:
        try:
            host_uuid = uuid.UUID(body.host_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="host_id is not a valid UUID")
        host = await session.get(Host, host_uuid)
        if not host:
            raise HTTPException(status_code=404, detail=f"Host '{body.host_id}' not found")

    pairing = await mint_pairing_code(
        session,
        host_id=host_uuid,
        display_name_hint=body.display_name_hint,
        role=body.role,
        ssh_host=body.ssh_host,
    )

    commands = build_install_commands(pairing.code)
    return PairingCodeResponse(
        code=pairing.code,
        expires_at=pairing.expires_at,
        host_id=str(host_uuid) if host_uuid else None,
        install_command=commands[0]["cmd"],
        install_commands=[InstallCommand(**c) for c in commands],
    )


@router.get("/agent-script", response_class=PlainTextResponse)
async def get_agent_script():
    """Serves THIS instance's own scripts/node-agent/mc-node-agent.py (review finding
    #10, 30.08.2026) — see _build_install_command's docstring for why that
    matters. UNAUTHENTICATED on purpose: mission-control is a public repo
    (PUBLIC-UPSTREAM since 03.07.2026), this file carries no secrets, and an
    unpaired device by definition has no credential to authenticate with
    yet — that's the whole point of the pairing flow this file kicks off.

    Requires the docker-compose bind mount (jarvis_core's convention, see
    _AGENT_SCRIPT_DIR) — a plain image run without it is a clean 404, not
    a crash, same as jarvis_core's "feature stays off" fallback.
    """
    script = read_agent_script_or_none()
    if script is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "mc-node-agent.py is not available on this instance — "
                "is the docker-compose mount ./scripts/node-agent:/app/scripts/node-agent:ro missing?"
            ),
        )
    return PlainTextResponse(script)


@router.post("/pair", response_model=PairResponse)
async def pair(body: PairRequest, session: AsyncSession = Depends(get_session)):
    """Trades a pairing code for a node_token. UNAUTHENTICATED — the code
    itself is the credential (single-use, short-lived, see mint above).

    Review finding #3 (30.08.2026): this endpoint is unauthenticated, so a
    code racing against ITSELF (replayed/leaked, or just a flaky client
    retrying) is the actual threat model — without a row lock, two
    concurrent requests can both read used_at=None and both redeem it.
    ``with_for_update()`` closes that (Postgres only — SQLite, used only in
    tests, has no concurrent writers in-process anyway; see messaging.py's
    _next_seq for the same pattern). A second, independent race lives in
    _unique_slug: two different codes for the same hostname can both pass
    the "not taken" check before either inserts — the DB's unique index on
    hosts.slug is the actual referee, so IntegrityError there also becomes
    a 409 (with a retry hint) instead of a raw 500.
    """
    stmt = select(HostPairingCode).where(HostPairingCode.code == body.code)
    if session.bind.dialect.name == "postgresql":
        stmt = stmt.with_for_update()
    pairing = (await session.exec(stmt)).first()
    if not pairing:
        raise HTTPException(status_code=404, detail="Unknown pairing code")
    if pairing.used_at is not None:
        raise HTTPException(status_code=409, detail="Pairing code has already been redeemed")
    if ensure_aware(pairing.expires_at) < utcnow():
        raise HTTPException(status_code=410, detail="Pairing code has expired (15-minute limit)")

    if pairing.host_id:
        host = await session.get(Host, pairing.host_id)
        if not host:
            raise HTTPException(
                status_code=404,
                detail="The host for this pairing code has since been deleted",
            )
    else:
        slug = await _unique_slug(session, body.hostname)
        host = Host(
            slug=slug,
            display_name=pairing.display_name_hint or body.hostname,
            kind="agent",
        )
        session.add(host)
        try:
            await session.flush()  # host.id needed below, same transaction as used_at
        except IntegrityError:
            await session.rollback()
            raise HTTPException(
                status_code=409,
                detail="Ein Host mit diesem Namen wurde gerade gleichzeitig angelegt — bitte erneut versuchen.",
            )

    token = secrets.token_urlsafe(32)
    host.agent_token_hash = _hash_token(token)
    if body.agent_version is not None:
        host.agent_version = body.agent_version
    # P2: role + SSH address ONLY from the pairing code (operator at mint
    # time). Precedence: what is already on the host (form/settings) stays,
    # otherwise the code. ``body.ssh_host`` (device report) is deliberately
    # ignored — this endpoint is unauthenticated, and the address decides
    # where MC later sends commands over SSH (review 03.09.).
    if pairing.role is not None and host.role is None:
        host.role = pairing.role
    if pairing.ssh_host and not (host.ssh_host or "").strip():
        host.ssh_host = pairing.ssh_host
    session.add(host)

    pairing.used_at = utcnow()
    session.add(pairing)

    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise HTTPException(
            status_code=409,
            detail="Pairing code was just redeemed concurrently — please try again.",
        )
    await session.refresh(host)

    return PairResponse(node_token=token, host_id=str(host.id))


@router.post("/heartbeat", response_model=HeartbeatResponse, response_model_exclude_none=True)
async def heartbeat(
    body: HeartbeatRequest,
    session: AsyncSession = Depends(get_session),
    credentials: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
):
    """Push telemetry — only the LAST snapshot is kept (hosts.agent_telemetry).

    Rate guard: a host that heartbeats faster than every 5s gets 429 instead
    of hammering the row with writes — 15s is the agent's own interval, 5s
    just tolerates a client that misbehaves or double-fires."""
    host = await _authenticate_node(session, credentials)

    now = utcnow()
    if host.agent_last_seen_at is not None:
        age_s = (now - ensure_aware(host.agent_last_seen_at)).total_seconds()
        if age_s < _HEARTBEAT_MIN_INTERVAL_S:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=f"Heartbeat too frequent — minimum {_HEARTBEAT_MIN_INTERVAL_S}s interval",
            )

    host.agent_telemetry = body.telemetry.model_dump(mode="json")
    host.agent_last_seen_at = now
    if body.agent_version is not None:
        host.agent_version = body.agent_version
    if body.inventory is not None:
        host.agent_inventory = [entry.model_dump(mode="json") for entry in body.inventory]
        host.agent_inventory_updated_at = now
    if body.device_state is not None and (
        device_dump := body.device_state.model_dump(mode="json", exclude_none=True)
    ):
        # exclude_none: the agent only reports what it could read — a field it
        # leaves out should also be missing from the stored actual state (and
        # so count as a deviation) instead of appearing as a hard null.
        # Review M8 (02.09.2026): an EMPTY device_state ({} or only null
        # fields) carries no information and must not overwrite the last
        # good actual state — otherwise the status light jumps to red
        # ("never hardened") although only one report was empty.
        host.agent_device_state = device_dump
        host.agent_device_state_updated_at = now
    session.add(host)
    await session.commit()

    return HeartbeatResponse(desired_state=host.agent_desired_state or None)


@router.get("/{host_id}/inventory", response_model=InventoryResponse)
async def get_inventory(
    host_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Last reported model-weights inventory (addendum 30.08.2026) — phase 2
    reads this to skip re-downloading a recipe's model when it's already on
    the box. Slug-or-UUID lookup, same as GET /hosts/{host_id}/metrics."""
    host = await _resolve_host(session, host_id)
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' nicht gefunden")
    return InventoryResponse(
        host_id=str(host.id),
        agent_inventory=host.agent_inventory,
        agent_inventory_updated_at=host.agent_inventory_updated_at,
    )


# ── Device control (desired state, 01.09.2026) ───────────────────────────────


class WatchAnchor(BaseModel):
    """One allowlist entry (ADR-096 §3.2): which container or process on this
    box belongs to a runtime. Strict like the rest of the desired state — the
    name leaves MC towards the box."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["container", "process"]
    name: str

    @field_validator("name")
    @classmethod
    def _check_name(cls, v: str) -> str:
        if not device_state_service.valid_anchor_name(v):
            raise ValueError(
                f"name: 1..{device_state_service.ANCHOR_NAME_MAX} Zeichen aus "
                "[A-Za-z0-9_.-], erstes Zeichen Buchstabe oder Ziffer, kein "
                "Allerwelts-Name (bash, python3, dockerd …)"
            )
        return v


class DesiredState(BaseModel):
    """DESIRED state, as the UI sets it.

    Strict, because every field here triggers a near-root action on the device:

    - ``extra="forbid"`` — an unknown key is a typo or an injection attempt,
      never a harmless extra. 422 instead of silently accepting it
      (fail-closed, contract rule 8).
    - ``gpu_mode`` only from the fixed list — the agent builds an nvidia-smi
      call from it; "unknown" (allowed in the ACTUAL state) is meaningless as
      a COMMAND.
    - Numbers with plausibility limits (services/device_state.py) — a mistyped
      min_free_kbytes or an MTU of 70 breaks the box.

    All fields optional: **no field = no opinion**, the agent leaves what was
    not said untouched. An empty body ``{}`` therefore clears the complete
    desired state ("MC no longer controls this device").
    """

    model_config = ConfigDict(extra="forbid")

    gpu_mode: str | None = None
    min_free_kbytes: int | None = None
    oom_guard: bool | None = None
    latency_tune: bool | None = None
    mtu: int | None = None
    # Read-only: the agent reports whether these containers/processes run.
    # Not a control field — never creates a command on the device.
    watch: list[WatchAnchor] | None = Field(default=None, max_length=device_state_service.WATCH_MAX)

    @field_validator("gpu_mode")
    @classmethod
    def _check_gpu_mode(cls, v: str | None) -> str | None:
        if v is not None and v not in device_state_service.GPU_MODES:
            raise ValueError(
                f"gpu_mode muss einer von {'|'.join(device_state_service.GPU_MODES)} sein"
            )
        return v

    @field_validator("min_free_kbytes")
    @classmethod
    def _check_min_free(cls, v: int | None) -> int | None:
        lo, hi = device_state_service.MIN_FREE_KBYTES_RANGE
        if v is not None and not (lo <= v <= hi):
            raise ValueError(f"min_free_kbytes muss zwischen {lo} und {hi} liegen")
        return v

    @field_validator("mtu")
    @classmethod
    def _check_mtu(cls, v: int | None) -> int | None:
        lo, hi = device_state_service.MTU_RANGE
        if v is not None and not (lo <= v <= hi):
            raise ValueError(f"mtu muss zwischen {lo} und {hi} liegen")
        return v


class DeviceStateResponse(BaseModel):
    """Everything the device tile needs — including the fully computed status
    light, so the UI does not have to rebuild the desired/actual logic (and
    the two cannot drift apart)."""

    host_id: str
    slug: str
    # Display name included (request from work package C, 01.09.2026):
    # otherwise the UI would have to join every row against the host list
    # just to paint a heading — two sources that can drift apart.
    display_name: str
    has_agent: bool
    desired_state: dict | None
    device_state: dict | None
    device_state_updated_at: datetime | None
    agent_last_seen_at: datetime | None
    status: str
    reason: str
    diff: list[str]
    last_error: str | None = None
    age_s: float | None = None


def _device_state_response(host: Host) -> DeviceStateResponse:
    # "Has a node-agent" = has ever paired (a token hash exists). Not
    # host.kind == "agent": a host created over SSH and paired later is just
    # as controllable — the token is the hard proof.
    has_agent = host.agent_token_hash is not None
    ampel = device_state_service.compute_status(
        is_agent_host=has_agent,
        desired=host.agent_desired_state,
        current=host.agent_device_state,
        reported_at=host.agent_device_state_updated_at,
    )
    return DeviceStateResponse(
        host_id=str(host.id),
        slug=host.slug,
        display_name=host.display_name,
        has_agent=has_agent,
        desired_state=host.agent_desired_state,
        device_state=host.agent_device_state,
        device_state_updated_at=host.agent_device_state_updated_at,
        agent_last_seen_at=host.agent_last_seen_at,
        status=ampel["status"],
        reason=ampel["reason"],
        diff=ampel["diff"],
        last_error=ampel.get("last_error"),
        age_s=ampel.get("age_s"),
    )


@router.get("/devices", response_model=list[DeviceStateResponse])
async def list_devices(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """All devices at once — desired state, actual state and status light per row.

    Sits BEFORE /{host_id}/device-state, otherwise FastAPI would read
    "devices" as a host_id (the first matching route wins). So the devices
    page does not have to make N+1 calls.

    Filtered to hosts that have ever paired — a cloud setup without a GPU box
    gets an empty list instead of a row of grey tiles.
    """
    hosts = (
        await session.exec(
            select(Host).where(Host.agent_token_hash.is_not(None)).order_by(Host.ui_order, Host.slug)
        )
    ).all()
    return [_device_state_response(h) for h in hosts]


@router.get("/{host_id}/device-state", response_model=DeviceStateResponse)
async def get_device_state(
    host_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Desired state, actual state and status light of one device. Read access
    like GET /{host_id}/inventory (require_user), slug or UUID in the path."""
    host = await _resolve_host(session, host_id)
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' nicht gefunden")
    return _device_state_response(host)


@router.put("/{host_id}/device-state", response_model=DeviceStateResponse)
async def set_desired_state(
    host_id: str,
    body: DesiredState,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Sets the desired state. **Admin-only** — the strictest level the
    project has for devices (hosts.py: create/change/delete/bootstrap are all
    require_role(Role.ADMIN)), and mandatory here: what lands here the agent
    runs on the device as root.

    PUT instead of PATCH, because the body REPLACES the desired state
    COMPLETELY — whatever is not in it is no longer a setting afterwards.
    ``{}`` therefore clears everything (MC has no opinion on this device any
    more) and from then on the agent leaves everything alone.

    A device without a node-agent is not rejected: the desired state may be
    set before pairing (the agent picks it up on its first heartbeat). The
    response says so via ``has_agent=false`` and the grey status light.
    """
    host = await _resolve_host(session, host_id)
    if not host:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' nicht gefunden")

    # exclude_none: a field left out OR explicitly set to null both mean
    # "no opinion on this" — exactly the contract's semantics.
    desired = body.model_dump(exclude_none=True)
    # An empty allowlist = no opinion, like a missing field.
    if not desired.get("watch", True):
        desired.pop("watch")
    host.agent_desired_state = desired or None
    host.updated_at = datetime.now(timezone.utc)
    session.add(host)
    await session.commit()
    await session.refresh(host)
    return _device_state_response(host)
