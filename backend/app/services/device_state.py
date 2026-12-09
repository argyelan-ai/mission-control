"""Device desired/actual reconciliation and status light (device control, 01.09.2026).

Why a service of its own instead of inline in the router: the status light
is needed in two places (the set endpoint's response and the read endpoint
for the UI) and this is the only place where desired and actual state are
compared. As a pure function without DB/HTTP it is also directly testable —
without "passing it through" an endpoint.

Principle from the contract: **no field = no opinion**. A desired state
contains only the fields the operator really sets; the agent leaves
everything else untouched, so it must not pull the status light to yellow
either.
"""
from datetime import datetime
from typing import Any

from app.utils import ensure_aware, utcnow

# Values hard-wired (contract, section "GPU modes"). Fail-closed: anything
# outside this list is rejected, never passed through — the agent would
# build a near-root nvidia-smi call from it.
GPU_MODES = ("boost", "normal", "eco", "eco+")

# Plausibility limits. They are deliberately wide, but should catch typos
# that do real damage on the device: a min_free_kbytes of 100 GB makes the
# box unusable, an MTU of 70 kills the network.
# Review M5 (02.09.2026): tightened. A 64 GB reserve would be half the
# machine on a 128 GB box, 16 GB is enough for every sensible setting
# (in the field: 5 GB). An MTU below 1500 has no benefit, only a quiet
# performance drop in the cluster. IDENTICAL to scripts/node-agent/mc-node-agent.py
# (MIN_FREE_KBYTES_MIN/MAX, MTU_MIN/MAX) and to the wrappers in scripts/device/.
MIN_FREE_KBYTES_RANGE = (65_536, 16_777_216)   # 64 MB … 16 GB, in KB
MTU_RANGE = (1_500, 9_000)                      # Ethernet standard … jumbo frames

# When an actual-state report counts as "no longer fresh". The agent checks
# in every 15 s (nodes.HEARTBEAT_INTERVAL_S); 120 s therefore lets eight
# rounds drop out before the status light complains — short network hiccups
# stay quiet.
STALE_AFTER_S = 120

# Allowlist for running engines (ADR-096 §3.2, multi-box runtimes): MC sends
# `watch` = [{kind, name}] in the desired state, the node-agent reports
# running/stopped/unknown for exactly these names. IDENTICAL to
# scripts/node-agent/mc-node-agent.py (ANCHOR_KINDS, WATCH_MAX,
# ANCHOR_NAME_MAX, ANCHOR_NAME_CHARS) — parity test in
# tests/test_node_anchor_api.py.
ANCHOR_KINDS = ("container", "process")
WATCH_MAX = 16
ANCHOR_NAME_MAX = 64
ANCHOR_NAME_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
# Names that run on EVERY box — as anchors they would mean "running" forever.
ANCHOR_NAME_DENY = frozenset((
    "sh", "bash", "dash", "zsh", "ash", "fish", "python", "node", "perl", "ruby", "java",
    "env", "sudo", "su", "uv", "uvx", "tmux", "screen", "init", "systemd", "cron",
    "docker", "dockerd", "containerd", "containerd-shim",
    "runc", "ssh", "sshd", "tailscaled", "nvidia-smi", "containerd-shim-runc-v2",
))
ANCHOR_RUNNING = "running"
ANCHOR_STOPPED = "stopped"
ANCHOR_UNKNOWN = "unknown"

# Status light colours. English codes, so the UI can use them as keys for
# its i18n texts without translation.
STATUS_GREEN = "green"
STATUS_YELLOW = "yellow"
STATUS_RED = "red"
STATUS_GREY = "grey"


def desired_state_diff(
    desired: dict[str, Any] | None, current: dict[str, Any] | None
) -> list[str]:
    """Names of the desired fields that the actual state does not (yet) meet.

    Only fields that are in the desired state are checked. An actual state
    without the field counts as a deviation — the agent has not reported it
    yet and so has not applied it yet either.
    """
    if not desired:
        return []
    current = current or {}
    diff: list[str] = []

    for key in ("gpu_mode", "min_free_kbytes", "latency_tune"):
        if key in desired and current.get(key) != desired[key]:
            diff.append(key)

    # oom_guard is a switch (bool) in the desired state and a state in the
    # actual one ("active"|"inactive"|"missing") — depending on the box the
    # agent may report a switched-off guard as "inactive" OR "missing"; both
    # satisfy the wish "off".
    if "oom_guard" in desired:
        ist = current.get("oom_guard")
        erfuellt = (ist == "active") if desired["oom_guard"] else (ist in ("inactive", "missing"))
        if not erfuellt:
            diff.append("oom_guard")

    # mtu is a bare number in the desired state, {"iface": …, "value": …} in
    # the actual one — the agent picks the interface itself, MC does not set it.
    if "mtu" in desired:
        ist_mtu = current.get("mtu")
        ist_wert = ist_mtu.get("value") if isinstance(ist_mtu, dict) else ist_mtu
        if ist_wert != desired["mtu"]:
            diff.append("mtu")

    return diff


def compute_status(
    *,
    is_agent_host: bool,
    desired: dict[str, Any] | None,
    current: dict[str, Any] | None,
    reported_at: datetime | None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Status light for a device — the UI should only have to paint a colour.

    The order is intentional: "no agent" beats everything (grey, there is
    nothing to control at all), then the hard errors (red), then the waiting
    (yellow). Green deliberately stays the narrowest case: the actual state
    covers the desired state and the report is fresh.

    Within yellow, "stale" comes BEFORE "pending" (review M4, 02.09.2026):
    an agent that has reported nothing for minutes will not apply the desired
    state either. "pending" would mean "it is working on it" — that would be
    a lie. The deviation is passed along anyway (diff), so the UI can show
    both.
    """
    now = now or utcnow()

    if not is_agent_host:
        return {"status": STATUS_GREY, "reason": "no_agent", "diff": []}

    last_error = (current or {}).get("last_error")
    if last_error:
        return {"status": STATUS_RED, "reason": "last_error", "diff": [], "last_error": last_error}
    if not current:
        # Never hardened: the agent has not reported an actual state yet, so
        # the traps from the contract (no clock cap, no OOM guard) run
        # unchecked — that is an alarm, not "waiting".
        return {"status": STATUS_RED, "reason": "no_device_state", "diff": []}

    age_s = None
    if reported_at is not None:
        age_s = (now - ensure_aware(reported_at)).total_seconds()

    diff = desired_state_diff(desired, current)
    if age_s is None or age_s > STALE_AFTER_S:
        return {"status": STATUS_YELLOW, "reason": "stale", "diff": diff, "age_s": age_s}
    if diff:
        return {"status": STATUS_YELLOW, "reason": "pending", "diff": diff, "age_s": age_s}

    return {"status": STATUS_GREEN, "reason": "in_sync", "diff": [], "age_s": age_s}


def valid_anchor_name(name: object) -> bool:
    """Name of an anchor: 1..ANCHOR_NAME_MAX characters from ANCHOR_NAME_CHARS,
    first character a letter/digit, not in ANCHOR_NAME_DENY. Same rule as in
    the node-agent."""
    if not isinstance(name, str) or not (1 <= len(name) <= ANCHOR_NAME_MAX):
        return False
    if name[0] in "_.-":
        return False
    if not all(ch in ANCHOR_NAME_CHARS for ch in name):
        return False
    # Ignoring case and version suffix: `Python3.12` is `python`.
    lowered = name.lower()
    return lowered not in ANCHOR_NAME_DENY and lowered.rstrip("0123456789.") not in ANCHOR_NAME_DENY


def anchor_status(
    current: dict[str, Any] | None,
    reported_at: datetime | None,
    kind: str,
    name: str,
    now: datetime | None = None,
) -> str:
    """Is this anchor running? ``running`` / ``stopped`` / ``unknown``.

    Principle (ADR-096 §3.2): **never a false "running"**. ``unknown`` when
    the box has reported nothing, the report is older than STALE_AFTER_S,
    the anchor is not in the report (old agent, no ``watch`` yet) or the
    agent itself says "unknown" (e.g. no Docker read permission). The reader
    (runtime status, PR 3) builds ``degraded`` on top of this.
    """
    now = now or utcnow()
    if not current or reported_at is None:
        return ANCHOR_UNKNOWN
    if (now - ensure_aware(reported_at)).total_seconds() > STALE_AFTER_S:
        return ANCHOR_UNKNOWN
    anchors = current.get("anchors")
    if not isinstance(anchors, list):
        return ANCHOR_UNKNOWN
    for entry in anchors:
        if isinstance(entry, dict) and entry.get("kind") == kind and entry.get("name") == name:
            state = entry.get("state")
            return state if state in (ANCHOR_RUNNING, ANCHOR_STOPPED) else ANCHOR_UNKNOWN
    return ANCHOR_UNKNOWN


def handle_watch_entries(handles: list[str]) -> list[dict[str, str]]:
    """Allowlist for generic handles: every name as a container AND as a
    process.

    MC's handle contract (``runtime_manager._ssh_handle_names`` /
    ``anchor_running``): ``process_name`` carries a process OR a container
    name, and every name is checked both ways. Whoever builds `watch` from
    runtime handles (PR 6) uses this function — otherwise a container handle
    reads as a process "stopped" forever.
    """
    out: list[dict[str, str]] = []
    seen: set[str] = set()
    for raw in handles:
        name = (raw or "").strip()
        if not name or name in seen:
            continue
        seen.add(name)
        out.append({"kind": "container", "name": name})
        out.append({"kind": "process", "name": name})
    return out


def handle_status(
    current: dict[str, Any] | None,
    reported_at: datetime | None,
    names: list[str],
    now: datetime | None = None,
) -> str:
    """Is a runtime engine running according to the node-agent? The same OR
    rule as ``runtime_manager.anchor_running``: every handle is looked up as a
    container AND as a process, one hit is enough.

    - ``running``: any lookup says running (fresh report).
    - ``stopped``: ALL lookups (both kinds, all handles) say stopped.
    - otherwise ``unknown`` — also when one kind is missing (the writer put
      only one kind into `watch`): "stopped" would then be a guess.

    Limit: an anchor means "a container/process of this name is running", NOT
    "this runtime is running" — several recipes share names. Readers combine
    this with the identity the head reports.
    """
    lookups: list[str] = []
    for raw in names:
        name = (raw or "").strip()
        if not name:
            continue
        for kind in ANCHOR_KINDS:
            lookups.append(anchor_status(current, reported_at, kind, name, now=now))
    if not lookups:
        return ANCHOR_UNKNOWN
    if ANCHOR_RUNNING in lookups:
        return ANCHOR_RUNNING
    if all(state == ANCHOR_STOPPED for state in lookups):
        return ANCHOR_STOPPED
    return ANCHOR_UNKNOWN
