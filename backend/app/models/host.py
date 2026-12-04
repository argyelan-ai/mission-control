"""Host model — generic multi-host registry (ADR-048, Host Registry Welle 1).

Replaces the "new box = new runtime_type + copy-paste control code" pattern
(flask_wol ADR-042, hermes, omp). A Host describes a machine the
control-plane can reach (SSH box, flask_wol sleeper, or the local MC host);
runtimes bind to it via runtimes.host_id. Legacy per-runtime fields
(host / control_url / wol_mac_address / power_managed) stay as fallback —
see host_resolver.resolve_host_for_runtime() for the back-compat chain.

Fresh installs without any GPU box run with 0 hosts: cloud runtimes never
need one.
"""
import uuid
from datetime import datetime
from app.utils import utcnow
from typing import Any

from sqlalchemy import Boolean, DateTime, Text, text
from sqlalchemy import JSON
from sqlmodel import Column, Field, SQLModel


#: Device role (recipe switcher P2) — the ONE rule for every path that
#: creates a box (form, pairing code, password onboarding).
HOST_ROLES = ("head", "worker")


def normalise_role(value: str | None) -> str | None:
    """Trims, lower-cases, empty → None; any other value is a typo
    (ValueError with a sentence — pydantic turns it into a 422)."""
    if value is None:
        return None
    value = value.strip().lower()
    if value == "":
        return None
    if value not in HOST_ROLES:
        raise ValueError("role muss 'head' oder 'worker' sein — oder leer, wenn die Box keine feste Rolle hat")
    return value


class Host(SQLModel, table=True):
    __tablename__ = "hosts"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    slug: str = Field(index=True, unique=True, max_length=64)  # e.g. dgx-spark, workstation
    display_name: str = Field(max_length=128)

    # How the control-plane talks to this box:
    #   ssh       — always-on box reached via SSH (nvidia-smi, docker, tmux)
    #   flask_wol — sleeping box woken via WoL + driven over its Flask control server
    #   local     — the MC host itself (no remote control channel)
    #   agent     — self-registered via routers/nodes.py; no inbound channel at
    #               all, the box pushes telemetry to us (fleet & recipes v2, phase 1)
    kind: str = Field(max_length=32)  # ssh | flask_wol | local | agent

    # ssh kind (nullable for flask_wol/local)
    ssh_host: str | None = Field(default=None, max_length=128)  # IP/hostname
    ssh_user: str | None = Field(default=None, max_length=64)
    ssh_key_path: str | None = Field(default=None, max_length=512)  # path inside backend container/host

    # Vault-backed SSH key (fleet & recipes v2, phase 2 — Auto-Onboarding).
    # Points at a Credential(credential_type='ssh_key') holding the Fernet-
    # encrypted {private_key_pem, public_key, username} MC generated for
    # itself during onboarding (services/host_onboarding.py). ssh_key_path
    # stays the fallback for hosts set up before this existed — see
    # runtime_manager._ssh_run's resolution order (credential → path →
    # settings). ON DELETE SET NULL: a deleted credential must not take the
    # host down with it, only its auto-access (same reasoning as
    # host_pairing_codes.host_id, migration 0187).
    ssh_credential_id: uuid.UUID | None = Field(
        default=None, foreign_key="credentials.id", ondelete="SET NULL", index=True
    )

    # SSH host key, trust on first use (services/ssh_host_keys.py, migration
    # 0216). The first connection stores the box's public host key here;
    # every later connection must present the same key or is refused.
    # ssh_host_key_rejected holds the DIFFERENT key a box presented the last
    # time it was refused — the operator accepts exactly that key via
    # POST /hosts/{id}/ssh-host-key/trust, never "whatever comes next".
    ssh_host_key: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    ssh_host_key_learned_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    ssh_host_key_rejected: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    ssh_host_key_rejected_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Tailscale address for this box, when it has one (100.64.0.0/10 or a
    # *.ts.net MagicDNS name — see services/address_classify). Optional and
    # separate from ssh_host on purpose: SSH from the backend container often
    # tolerates the LAN IP just fine, but a runtime endpoint consumed by a
    # HOST agent (launchd/tmux on the Mac) can silently fail against the same
    # LAN IP when a Tailscale route hijacks it there. When set, endpoint
    # construction (runtime_manager._host_ip) prefers this over ssh_host.
    tailscale_host: str | None = Field(default=None, max_length=128)

    # flask_wol kind (nullable for ssh/local)
    control_url: str | None = Field(default=None, max_length=512)  # e.g. http://192.0.2.1:5555
    wol_mac_address: str | None = Field(default=None, max_length=32)
    power_managed: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # GPU profile, quirks, ops notes — free text for humans
    notes: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    enabled: bool = Field(default=True, sa_column=Column(Boolean, server_default=text("true"), nullable=False))
    ui_order: int = Field(default=0)

    # ── Recipe switcher P2 (contract 02.09.2026) ─────────────────────────────
    #
    # role: `head` | `worker` | NULL — ONLY a default for the two-box case
    # (which box is head in a duo by default). One-box recipes ignore it, and
    # it locks nothing anywhere: the role is a preset, not a rule. Values are
    # checked by routers/hosts.py.
    role: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    # fabric_ip: the address under which the boxes reach EACH OTHER
    # (cluster cable). Separate from ssh_host (MC → box) and tailscale_host
    # (endpoint for host agents), because it is a third network. P3 writes it
    # as HEAD_IP/WORKER_IP into the recipe's .env; NULL = ssh_host.
    fabric_ip: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # ── Recipe switcher P3: autostart per box (draft 04.09.2026) ─────────────
    #
    # The ONE switch for whether MC starts anything on this box on its own.
    # OFF (default) means: no revival, whatever fails — exactly what a hand
    # test on the box needs. ON means: if the recipe last started through the
    # switcher fails, MC starts it again — only that one, never any other
    # runtime on the box.
    # Replaces the old trick of flipping `runtimes.enabled` for this
    # (services/runtime_watcher._maybe_auto_recover).
    autostart_enabled: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )
    # The recipe last started through the switcher (head view). Set on EVERY
    # recipe start, also for solo and also when the switch is off — the switch
    # only decides whether it is started again.
    autostart_recipe_slug: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    # What happened on the last attempt — for the tile, as one sentence.
    # Separate columns instead of JSON, because the UI shows exactly two
    # things: when, and how it ended.
    autostart_last_attempt_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    autostart_last_result: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # ── kind=agent (fleet & recipes v2, phase 1) ─────────────────────────────
    #
    # A self-registered box that pushes telemetry over HTTPS instead of being
    # pulled over SSH — see routers/nodes.py. `agent_token_hash` is a sha256
    # hex digest, never the token itself (the token only ever exists on the
    # device and in the one pairing response). `agent_telemetry` holds only
    # the LAST heartbeat's snapshot (not a history — that would grow forever).
    agent_token_hash: str | None = Field(default=None, max_length=64)
    agent_last_seen_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    agent_telemetry: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    agent_version: str | None = Field(default=None, max_length=32)

    # Model-weights inventory (addendum 30.08.2026, for phase 2 — "already on
    # the device, no new download"). Sent only when it changed (agent
    # hashes its own scan result and skips the field otherwise), so this is
    # also "the last snapshot", updated independently of agent_telemetry.
    agent_inventory: list[Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    agent_inventory_updated_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # ── Device control (desired state instead of remote command, 01.09.2026) ─
    #
    # MC cannot call the node-agent — it only talks outward. So MC stores
    # here how the device SHOULD look (GPU clock cap, OOM watcher,
    # min_free_kbytes, latency-tune, MTU); the agent picks it up with every
    # heartbeat and reconciles. If a field is missing from desired_state, MC
    # has no opinion on it and the agent leaves it alone.
    agent_desired_state: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    # The ACTUAL state reported by the device — last snapshot, like
    # agent_telemetry. Kept separate, because it only comes from agents of the
    # control version onwards: an old agent leaves the field out, and then
    # nothing may be overwritten here.
    agent_device_state: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    # When the actual state was last reported. Own column instead of
    # agent_last_seen_at, because an old agent does heartbeat (last_seen
    # fresh) but never reports an actual state — the status light must tell
    # the two apart.
    agent_device_state_updated_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()"), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            server_default=text("NOW()"),
            onupdate=utcnow,
            nullable=False,
        ),
    )
