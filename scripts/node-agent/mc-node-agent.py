#!/usr/bin/env python3
"""mc-node-agent — self-registering push-telemetry agent for Mission Control
(Fleet & Recipes v2, Phase 1 — docs/plans/2026-08-30-node-agent-telemetry-phase1.md).

ONE FILE, STANDARD LIBRARY ONLY, Python >= 3.9. Design constraints (operator,
30.08.2026 — "the agent must NEVER crash the serving model"):

- No third-party dependencies — nothing to `pip install` on a box that is
  busy serving an LLM. Only stdlib, and a deliberately narrow slice of it —
  see the "memory diet" note below.
- Outbound-only HTTP(S) poll, no listening socket — this agent is never
  something to attack from the network side.
- `--install` wraps the process in a systemd straightjacket (MemoryHigh/
  MemoryMax, CPUQuota=10%, Nice=10, IOSchedulingClass=idle) so a runaway
  heartbeat loop can only ever starve itself, never the GPU workload
  sharing the box.
- Every collection step and every network call is wrapped in try/except — a
  stack trace killing the background process is worse than one missed
  heartbeat. Failures go to stderr (the systemd journal), backoff
  exponentially (15s -> 120s cap), and the loop NEVER exits on its own once
  it has started.

Memory diet (operator, 30.08.2026 — GB10 has UNIFIED memory: every MB this
agent holds is a MB the LLM's context window doesn't get; measured live on
a real box, not estimated):

    Peak RSS (VmHWM) before: 26.7 MB  ->  after: see git log for the exact
    before/after ru_maxrss/VmHWM measurement this round's commits carry.

- No `urllib.request`/`http.client` (+9.1 MB) — see `_http_post_json` below,
  a raw-socket HTTP/1.1 client. `ssl` is imported lazily, only inside the
  https:// branch, so an http:// deployment never pays for it.
- No `hashlib` (+3.8 MB) — `inventory_hash()` compares canonical
  `json.dumps(..., sort_keys=True)` strings directly instead of hashing
  them; two of these are only ever compared for equality, never stored or
  transmitted, so string equality does the job with zero collision risk.
- No `logging` (+1.6 MB) — see the tiny `_Log`/`log` below; same call
  shape (`log.info(...)`, `log.warning(...)`, `log.error(...)`), writes to
  stderr, which systemd's journal captures exactly like it would logging's.
- No `argparse` (+1.1 MB) — see `parse_args()`, a ~40-line manual
  `sys.argv` parser for the 4 flags this agent actually has.
- `nvidia-smi` is polled only every GPU_POLL_EVERY_N_HEARTBEATS-th
  heartbeat (~1 min at the 15s interval), not every single one — see
  run_loop(). On GB10 (unified memory) nvidia-smi never reports
  memory.used/memory.total anyway (those come from /proc/meminfo above);
  it only supplies util/temp, which can update a little less often.

Usage — first run, mint a pairing code via
POST /api/v1/nodes/pairing-codes (admin, from the MC UI/API), then on the
target box:

    sudo python3 mc-node-agent.py --mc-url https://mc.tailnet-name.ts.net \\
        --pair ABCD1234 --install

This trades the code for a token (saved to /etc/mc-node-agent/token,
chmod 600, chowned to the invoking user), writes + enables the systemd
service, and from then on the service runs the heartbeat loop unattended.

Manual run (token already paired, e.g. for testing without installing a
service):

    MC_NODE_TOKEN=... python3 mc-node-agent.py --mc-url https://mc.tailnet-name.ts.net

`--install` needs sudo/root (it writes a unit under /etc/systemd/system and
calls systemctl) — running it as a normal user prints an error and exits
instead of silently doing nothing.

Unlocking control — `--allow-control` (permissions addendum 2026-09-01,
after the live test on a real box: "RTNETLINK answers: Operation not permitted"):

The service deliberately runs as the invoking user, not as root
(principle of least privilege, see UNIT_TEMPLATE further down). That way
the agent can REPORT the device state, but SET nothing — MTU, sysctl,
systemctl and the GPU mode all need root. Making the agent root
would be the convenient answer and the wrong one: it talks to the network.

Instead it calls the five control actions through `sudo -n`, and
`--allow-control` writes the matching rule to
/etc/sudoers.d/mc-node-agent:

    sudo python3 mc-node-agent.py --mc-url https://mc… --install --allow-control

EXACTLY these five are allowed, each with an absolute path and fixed arguments:

  1. /usr/local/sbin/mc-gpu-mode.sh boost|normal|eco|eco+   GPU clock cap
  2. /usr/local/sbin/mc-set-min-free.sh <number>            memory reserve
  3. systemctl enable|disable|start|stop earlyoom            OOM guard
  4. /usr/local/sbin/latency-tune.sh                         latency tuning
  5. /usr/local/sbin/mc-set-mtu.sh <interface> <number>      MTU

Why exactly these: they are one-to-one the five fields of the
`desired_state` from the device contract (docs/plans/2026-09-01-geraete-
steuerung-vertrag.md) — MC cannot request more, so nothing more may be
allowed. The systemctl path comes from the same control_binary()
resolution as the real call, so that rule and call
cannot drift apart.

Why wrapper scripts instead of `sysctl -w vm.min_free_kbytes=*` and
`ip link set * mtu *` (review finding H1, 2026-09-02): a `*` in sudoers
matches ACROSS word boundaries according to `man sudoers`. The old sysctl rule thus let
`sysctl -w vm.min_free_kbytes=65536 kernel.core_pattern=|/tmp/x`
through, the old ip rule `ip link set eth0 down mtu 1500` — both root.
Since 1.9.10 sudo can seal this with regular expressions, but
not every box has such a new sudo. The two wrappers
(scripts/device/mc-set-min-free.sh, mc-set-mtu.sh) therefore check THEMSELVES:
exactly N arguments, only digits or only a valid interface name,
only within the allowed range — and reject everything else with exit 2 BEFORE they
run anything. The sudoers rule for the wrappers still contains
a `*` (the number cannot be enumerated), but everything passed beyond
the word pattern bounces off the wrapper.
`sysctl` and `ip` themselves no longer appear in the rule at all.

Deliberately NOT in the rule: `tee`, `sh`, `sed`, `bash`, `sysctl`, `ip` or
any command with a free path — each of them would be full
root by a detour. All scripts are called DIRECTLY (shebang), never via `bash
<script>` — otherwise the rule text would be bound to an interpreter.

The control scripts live in the repo under scripts/device/ and are
additionally embedded here as text (CONTROL_FILES, the drift test in
backend/tests/test_node_agent_parsers.py keeps both versions byte-identical).
Why embedded and not loaded via a second endpoint: this agent is
ONE file that reaches the box via `curl` from GET /api/v1/nodes/agent-script or via the
SSH setup — a second download would mean a second
endpoint, a second Docker mount, a second error path, and the scripts
could differ from the agent that calls them. So `--install
--allow-control` brings everything itself and copies it root-owned (0755, not
writable by the service user — otherwise an entry in sudoers
would be equivalent to root) to /usr/local/sbin/. Before every set, the
agent checks that the scripts are there and owned by root; otherwise `last_error`
says clearly what to do.

`--allow-control` also loosens the systemd straightjacket in exactly two
places, because controlling is impossible otherwise — not out of carelessness:
`NoNewPrivileges` must be `no` (the flag forbids every setuid program and
thus sudo — proven live on a real box, 2026-09-01), and the memory limit rises
from 64 MB to 96 MB, because sudo and its child process count in the same cgroup
and the first `systemctl` call would otherwise trigger the OOM killer instead of
working. Everything else (Nice, IOSchedulingClass, CPUQuota) stays unchanged;
which further hardening flags would break the control path is documented at
render_unit().

WITHOUT `--allow-control` nothing changes: the agent keeps reporting, sets
nothing, and the straightjacket stays as strict as before. Control is a deliberate decision of the operator, not a
side effect of an installation. If the rule is missing, every set action fails
with an understandable message in `device_state.last_error` instead of with
a raw exit code — the agent never crashes.

Reporting running engines (since 0.2.0, ADR-096 §3.2 multi-box runtimes):

In the desired state MC sends a positive list `watch` ([{kind, name}], kind =
container|process). The agent reports in `device_state.anchors` ONLY for these
names running/stopped/unknown, never a list of everything on the box. Read-only,
even without `--allow-control`: containers via a `GET
/containers/json` on the Docker socket, processes via /proc.

Permissions: for container anchors the service user must be allowed to read the
Docker socket (group `docker`, check with `id -nG <user>`). Note, honestly:
membership in the docker group means root power on the box — the agent uses only
the one read call of it. If the permission is missing, the agent reports `docker:
no_access` and every container anchor is "unknown" — never "running".
Process anchors keep working (fallback without Docker permission).
Process match: the command line IS the program (also behind
interpreter options, `python -m`, setproctitle, `uv run`) or the
kernel name matches exactly (rule of `pgrep -x`). /proc is read once per
round. Names that run on every box (bash, python3, dockerd …) are rejected by
the agent.
Exception: /proc with `hidepid` hides foreign processes; then a
process anchor appears "stopped".
"""
from __future__ import annotations

import json
import os
import pwd
import shutil
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

AGENT_VERSION = "0.2.0"
HEARTBEAT_INTERVAL_S = 15
MAX_BACKOFF_S = 120
HTTP_TIMEOUT_S = 10
NVIDIA_SMI_TIMEOUT_S = 3
CPU_SAMPLE_GAP_S = 0.2
# Addendum 2026-08-30: model-inventory scan cadence — every 40th heartbeat
# at the 15s interval is ~10 minutes, plus once unconditionally at startup.
INVENTORY_SCAN_EVERY_N_HEARTBEATS = 40
# memory diet 2026-08-30, point 5: nvidia-smi is a fork+exec on every call
# and (on GB10) never reports memory anyway — repoll only every 4th
# heartbeat (~1 min at the 15s interval), reuse the cached reading between.
GPU_POLL_EVERY_N_HEARTBEATS = 4

# ── Device control (docs/plans/2026-09-01-geraete-steuerung-vertrag.md) ──────
#
# Why a fixed list instead of "whatever the server sends": remote-controlling a device
# means triggering near-root actions. The agent therefore knows ONLY these
# actions, builds every call itself as an argument list (never shell=True, never
# server data interpolated into a command line) and rejects everything that does not
# fit the allowed values exactly (fail-closed).
GPU_MODES = ("boost", "normal", "eco", "eco+")
GPU_MODE_FILE = Path("/etc/mc-gpu-mode")
CONTROL_SCRIPT_DIR = "/usr/local/sbin"
GPU_MODE_SCRIPT = f"{CONTROL_SCRIPT_DIR}/mc-gpu-mode.sh"
LATENCY_TUNE_SCRIPT = f"{CONTROL_SCRIPT_DIR}/latency-tune.sh"
# The two wrappers with strict argument checking (review finding H1, see
# module docstring): they replace `sysctl -w …=*` and `ip link set * mtu *` in sudoers.
MIN_FREE_SCRIPT = f"{CONTROL_SCRIPT_DIR}/mc-set-min-free.sh"
MTU_SCRIPT = f"{CONTROL_SCRIPT_DIR}/mc-set-mtu.sh"
CLOCK_CAP_UNIT_PATH = Path("/etc/systemd/system/gb10-clock-cap.service")
CONTROL_SCRIPTS_MISSING_HINT = (
    "Steuer-Skripte fehlen — `sudo python3 mc-node-agent.py --mc-url … "
    "--install --allow-control` wiederholen"
)
# The holder process that latency-tune.sh starts: it keeps /dev/cpu_dma_latency
# open. If it dies, the setting silently falls back — exactly why we check
# it and not only the ASPM file.
LATENCY_TUNE_HOLDER = "cpu_dma_holder"
ASPM_POLICY_FILE = Path("/sys/module/pcie_aspm/parameters/policy")
MIN_FREE_KBYTES_FILE = Path("/proc/sys/vm/min_free_kbytes")
OOM_GUARD_UNIT = "earlyoom"
NET_ROUTE_FILE = Path("/proc/net/route")
SYS_CLASS_NET = Path("/sys/class/net")

# ── Reporting running engines (ADR-096 §3.2, multi-box runtimes) ─────────────
#
# In the desired state MC sends a POSITIVE LIST `watch`: which containers or
# processes on this box belong to a runtime. The agent reports ONLY for
# these names "running" / "stopped" / "unknown" — never a list of everything
# that runs on the box (foreign containers are none of MC's business).
# Read-only: a `GET /containers/json` on the Docker socket, /proc for processes.
# Limits IDENTICAL to backend/app/services/device_state.py (parity test in
# backend/tests/test_node_anchor_api.py).
ANCHOR_KINDS = ("container", "process")
WATCH_MAX = 16
ANCHOR_NAME_MAX = 64
# Docker names allow exactly these characters; the first character only a letter
# or digit. No space, no `/`, no `;` — a name never ends up
# in a shell, but a strict list makes every later use safe.
ANCHOR_NAME_CHARS = "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-"
# Names that run on EVERY box (shells, interpreters, services). An anchor with
# such a name would mean "running" forever — exactly the false "running" that
# ADR-096 forbids. Comparison is case-insensitive and ignores version suffixes
# (`Python3.12` → `python`). IDENTICAL to the backend (parity test).
ANCHOR_NAME_DENY = frozenset((
    "sh", "bash", "dash", "zsh", "ash", "fish", "python", "node", "perl", "ruby", "java",
    "env", "sudo", "su", "uv", "uvx", "tmux", "screen", "init", "systemd", "cron",
    "docker", "dockerd", "containerd", "containerd-shim",
    "runc", "ssh", "sshd", "tailscaled", "nvidia-smi", "containerd-shim-runc-v2",
))
DOCKER_SOCKET = "/var/run/docker.sock"
DOCKER_TIMEOUT_S = 3
PROC_ROOT = "/proc"
# Plausibility limits. A value outside is not a configuration but
# an error — reject instead of making the device unusable (min_free of
# 100 GB makes the box unusable, an MTU of 70 kills the network).
# Deliberately IDENTICAL to backend/app/services/device_state.py
# (MIN_FREE_KBYTES_RANGE / MTU_RANGE): the agent is the last
# line of defence and must never be looser than the backend — otherwise
# a value range arises that only one of the two sides knows.
MIN_FREE_KBYTES_MIN = 65_536        # 64 MB
# Review M5 (2026-09-02): 64 GB was too wide — on a 128 GB box half
# of the memory would be reserve. 16 GB is enough for any sensible setting
# (in the field: 5 GB) and caps the damage of a wrong input.
MIN_FREE_KBYTES_MAX = 16_777_216    # 16 GB
# Review M5: 1280 (IPv6 minimum) was too low — below 1500 there is no
# sensible operation, but a quiet performance drop in the cluster.
MTU_MIN = 1_500                     # Ethernet standard
MTU_MAX = 9_000                     # jumbo frames
# Set commands may hang (systemctl waits for the service) — cap hard,
# so that the heartbeat loop never stalls.
SET_CMD_TIMEOUT_S = 20
# Review M1 (2026-09-02): "set" (exit 0) does not mean "effective". If the
# actual state after this many set attempts with exit 0 still does not follow the
# target, the field is suspended for PAUSE rounds and reported as last_error.
# Otherwise the same root command would run every 15 s (latency-tune.sh
# would start a new holder process every time, nvidia-smi every round
# instead of every fourth).
SET_ATTEMPTS_BEFORE_PAUSE = 3
SET_PAUSE_ROUNDS = 20               # 20 x 15 s = 5 minutes
# Review N3: cap for the size of an HTTP response. A heartbeat response
# is a few hundred bytes; anything beyond 1 MB is not MC,
# but an error or an attack — and would blow the MemoryMax limit of the
# systemd unit (32/96 MB) before json.loads even starts.
HTTP_MAX_BODY_BYTES = 1_048_576

# Permissions addendum 2026-09-01 (live test on a real box: "RTNETLINK answers:
# Operation not permitted"). The service runs as a normal user — reporting
# works, setting does not. Instead of making the agent root, it calls the
# five actions through `sudo -n`; they are allowed one by one in
# /etc/sudoers.d/mc-node-agent (only with --allow-control, see module docstring).
SUDOERS_PATH = Path("/etc/sudoers.d/mc-node-agent")
# Absolute paths, deterministic from a fixed candidate list — deliberately
# WITHOUT $PATH: the sudoers rule applies to the resolved path, and sudo resolves
# via secure_path, not via the service's PATH. Both sides must mean the
# same path, otherwise the rule does not match and nobody sees why.
CONTROL_BINARY_CANDIDATES = {
    # Only systemctl left (review H1, 2026-09-02): sysctl and ip now run
    # exclusively behind the wrapper scripts, bash not at all anymore —
    # scripts are called directly via their shebang.
    "systemctl": ("/usr/bin/systemctl", "/bin/systemctl"),
}
# These text fragments are written by sudo itself when it refuses. They are the
# difference between "rule missing" and "command itself failed" —
# and thus between an understandable and a useless message.
_SUDO_REFUSAL_MARKERS = (
    "password is required",
    "a terminal is required",
    "not allowed to execute",
    "may not run",
    "no tty present",
    "is not in the sudoers file",
    "sudo: unable to",
)
SUDO_MISSING_RULE_HINT = (
    "keine Berechtigung: sudoers-Regel fehlt — Installation mit "
    "`sudo python3 mc-node-agent.py --mc-url … --install --allow-control` wiederholen"
)

SYSTEM_TOKEN_PATH = Path("/etc/mc-node-agent/token")
USER_TOKEN_PATH = Path.home() / ".config" / "mc-node-agent" / "token"
SYSTEMD_UNIT_PATH = Path("/etc/systemd/system/mc-node-agent.service")


# ── Logging (stderr only — no `logging` module; systemd's journal captures
#    a service's stderr exactly the same way it would logging's output, see
#    memory diet note above) ────────────────────────────────────────────


class _Log:
    """Drop-in replacement for a `logging.Logger` restricted to the three
    levels this file actually uses — same call shape (`log.info("x=%s", x)`)
    so every existing call site needed zero changes."""

    @staticmethod
    def _emit(level: str, msg: str, *args: object) -> None:
        if args:
            msg = msg % args
        ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
        print(f"{ts} mc-node-agent {level} {msg}", file=sys.stderr, flush=True)

    def info(self, msg: str, *args: object) -> None:
        self._emit("INFO", msg, *args)

    def warning(self, msg: str, *args: object) -> None:
        self._emit("WARNING", msg, *args)

    def error(self, msg: str, *args: object) -> None:
        self._emit("ERROR", msg, *args)


log = _Log()


# ── Pure parsers — no network/subprocess side effects, unit-tested directly
#    (see backend/tests/test_node_agent_parsers.py) ──────────────────────────


def _parse_cpu_line(line: str) -> list[int] | None:
    """Parses one '/proc/stat' cpu-aggregate line into its jiffy counters."""
    parts = line.split()
    if len(parts) < 2 or parts[0] != "cpu":
        return None
    try:
        return [int(x) for x in parts[1:]]
    except ValueError:
        return None


def read_proc_stat_cpu_pct(sample_a: str, sample_b: str) -> float | None:
    """CPU% from two raw '/proc/stat' first-line samples taken apart in time.

    Standard jiffy-delta formula: busy% = 1 - idle_delta/total_delta, where
    idle = idle + iowait (iowait is "idle, waiting on disk" — still not CPU
    work). Returns None for any malformed/too-short sample rather than
    raising, so one glitchy read never kills the heartbeat.
    """
    a = _parse_cpu_line(sample_a.strip())
    b = _parse_cpu_line(sample_b.strip())
    if not a or not b or len(a) < 4 or len(b) < 4:
        return None
    idle_a = a[3] + (a[4] if len(a) > 4 else 0)
    idle_b = b[3] + (b[4] if len(b) > 4 else 0)
    total_delta = sum(b) - sum(a)
    idle_delta = idle_b - idle_a
    if total_delta <= 0:
        return None
    return round((1 - idle_delta / total_delta) * 100, 1)


def read_meminfo(text: str) -> dict:
    """Parses '/proc/meminfo' text into the memory subset of the telemetry
    schema. Missing/malformed lines simply leave the field None — a box
    without swap, for instance, has no SwapTotal/SwapFree lines at all."""
    values: dict[str, int] = {}
    for line in text.splitlines():
        if ":" not in line:
            continue
        key, _, rest = line.partition(":")
        rest = rest.strip()
        if rest.endswith("kB"):
            try:
                values[key.strip()] = int(rest[:-2].strip())
            except ValueError:
                continue

    result: dict[str, int | None] = {
        "mem_total_mb": None,
        "mem_used_mb": None,
        "mem_available_mb": None,
        "swap_used_mb": None,
    }
    mem_total_kb = values.get("MemTotal")
    mem_available_kb = values.get("MemAvailable")
    if mem_total_kb is not None:
        result["mem_total_mb"] = round(mem_total_kb / 1024)
        if mem_available_kb is not None:
            result["mem_used_mb"] = round((mem_total_kb - mem_available_kb) / 1024)
            result["mem_available_mb"] = round(mem_available_kb / 1024)

    swap_total_kb = values.get("SwapTotal")
    swap_free_kb = values.get("SwapFree")
    if swap_total_kb is not None and swap_free_kb is not None:
        result["swap_used_mb"] = round((swap_total_kb - swap_free_kb) / 1024)
    return result


def read_loadavg(text: str) -> float | None:
    """Parses '/proc/loadavg' text -> load1 (the first of the three fields)."""
    try:
        return float(text.strip().split()[0])
    except (ValueError, IndexError):
        return None


def _int_or_none(raw: str) -> int | None:
    """nvidia-smi prints '[N/A]' for fields a unified-memory device (GB10)
    doesn't have — same tolerance as the backend's _parse_spark_metrics."""
    s = raw.strip().strip("[]")
    if not s or s.upper() == "N/A":
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def parse_nvidia_smi(stdout: str) -> dict:
    """Parses `nvidia-smi --query-gpu=utilization.gpu,memory.used,memory.total,
    temperature.gpu --format=csv,noheader,nounits` output.

    Multi-GPU boxes print one line per GPU — Phase 1 only reports the first
    (single-accelerator scope; a later phase can sum/list them). Empty input
    (binary missing, or the caller couldn't run it) -> all fields None.
    """
    result: dict[str, int | None] = {
        "gpu_util_pct": None,
        "vram_used_mb": None,
        "vram_total_mb": None,
        "gpu_temp_c": None,
    }
    if not stdout or not stdout.strip():
        return result
    first_line = stdout.strip().splitlines()[0]
    parts = [p.strip() for p in first_line.split(",")]
    if len(parts) < 4:
        return result
    result["gpu_util_pct"] = _int_or_none(parts[0])
    result["vram_used_mb"] = _int_or_none(parts[1])
    result["vram_total_mb"] = _int_or_none(parts[2])
    result["gpu_temp_c"] = _int_or_none(parts[3])
    return result


def _float_or_none(raw: str) -> float | None:
    """Like _int_or_none, but for power.draw — watts come with decimals."""
    s = raw.strip().strip("[]")
    if not s or s.upper() == "N/A":
        return None
    try:
        return round(float(s), 1)
    except ValueError:
        return None


def parse_nvidia_smi_device(stdout: str) -> dict:
    """Extracts clock/watts/temperature from the SAME nvidia-smi line that
    parse_nvidia_smi reads (fields 5 and 6 of the extended query in
    _run_nvidia_smi).

    Deliberately no second nvidia-smi call: every call is a fork+exec with a
    ~21 MB peak on GB10 (memory diet, see module docstring). One call, two
    evaluations. An old/short line (fewer fields) yields None instead of
    an error.
    """
    result: dict[str, float | int | None] = {
        "gpu_clock_mhz": None,
        "gpu_power_w": None,
        "gpu_temp_c": None,
    }
    if not stdout or not stdout.strip():
        return result
    parts = [p.strip() for p in stdout.strip().splitlines()[0].split(",")]
    if len(parts) >= 4:
        result["gpu_temp_c"] = _int_or_none(parts[3])
    if len(parts) >= 5:
        result["gpu_clock_mhz"] = _int_or_none(parts[4])
    if len(parts) >= 6:
        result["gpu_power_w"] = _float_or_none(parts[5])
    return result


def parse_gpu_mode(text: str) -> str:
    """Content of /etc/mc-gpu-mode -> one of GPU_MODES, else 'unknown'.

    Fail-closed: whatever is not exactly one of the four known modes is not
    guessed. 'unknown' simply means "target ≠ actual" to the UI.
    """
    value = (text or "").strip().lower()
    return value if value in GPU_MODES else "unknown"


def parse_min_free_kbytes(text: str) -> int | None:
    try:
        return int((text or "").strip())
    except ValueError:
        return None


def parse_oom_guard(is_enabled_out: str, is_active_out: str) -> str:
    """The two systemctl outputs -> 'active' | 'inactive' | 'missing'.

    'not-found' (unit not installed at all) is the most important case: on
    the operator's second box earlyoom was missing entirely, which there meant freezes instead of
    controlled kills — that must look visibly different from
    "installed, but off".
    """
    enabled = (is_enabled_out or "").strip().splitlines()
    enabled_state = enabled[0].strip() if enabled else ""
    if not enabled_state or enabled_state in ("not-found", "not-found."):
        return "missing"
    active = (is_active_out or "").strip().splitlines()
    return "active" if active and active[0].strip() == "active" else "inactive"


def parse_aspm_policy_performance(text: str) -> bool:
    """/sys/module/pcie_aspm/parameters/policy lists all values, the active one
    is in square brackets: 'default performance [powersave] ...'."""
    return "[performance]" in (text or "")


def parse_default_iface(proc_net_route: str) -> str | None:
    """Interface of the default route from /proc/net/route.

    The interface is not named the same everywhere (e.g. eth0 or enp1s0 depending on the board)
    — so look it up instead of hard-wiring. Destination 00000000 = default route;
    if there are several, the one with the smallest metric wins (field 7), as in the kernel.
    """
    best: tuple[int, str] | None = None
    for line in (proc_net_route or "").splitlines()[1:]:
        fields = line.split()
        if len(fields) < 8 or fields[1] != "00000000":
            continue
        try:
            metric = int(fields[6])
        except ValueError:
            metric = 0
        if best is None or metric < best[0]:
            best = (metric, fields[0])
    return best[1] if best else None


# ── Model-weights inventory (Nachtrag 30.08.2026 — Phase 2's "already on the
#    box, skip the download" check) ──────────────────────────────────────────
#
# scan_model_inventory() and everything it calls only ever reads directory
# metadata (os.scandir/stat) and small config.json files — never a model's
# weight bytes. Every per-directory step tolerates its own failure (missing
# path, permission denied, broken symlink) so one bad mount can't take the
# whole scan down.


def _decode_hf_repo_id(dirname: str) -> str | None:
    """'models--Org--Name' -> 'Org/Name' (huggingface_hub's cache-dir naming:
    the repo id's single '/' becomes '--'). None if it doesn't match."""
    prefix = "models--"
    if not dirname.startswith(prefix):
        return None
    rest = dirname[len(prefix):]
    org, sep, name = rest.partition("--")
    if not sep or not org or not name:
        return None
    return f"{org}/{name}"


def _walk_dir_stats(root: Path, follow_file_symlinks: bool) -> tuple[int, int, float | None]:
    """Sums file sizes + finds the newest mtime under `root`.

    Dedupes by real path when following file symlinks — the HF cache's
    snapshots/ directories are almost entirely symlinks into a shared
    blobs/ store, and two revisions pointing at the same blob must only
    count its bytes once. Any unreadable entry (permission error, dangling
    symlink) is skipped, not fatal.

    Iterative (explicit stack), not recursive — memory diet round, review
    finding #7 (30.08.2026): this eliminates the whole RecursionError
    failure class outright, rather than just guarding against it. Directory
    symlinks are still never followed (`is_dir(follow_symlinks=False)`,
    unconditionally) — that alone already prevented a symlink CYCLE from
    ever recursing (RecursionError isn't an OSError, so the try/except
    below couldn't have caught it anyway), but an explicit stack has no
    depth limit at all, so even a pathologically deep real tree can't
    exhaust it either. Only file symlinks are followed (needed for the HF
    cache's snapshots/ -> blobs/ layout); a symlinked directory is simply
    skipped rather than descended into.
    """
    seen: set[str] = set()
    total_bytes = 0
    file_count = 0
    mtime_max: float | None = None

    stack: list[str] = [str(root)]
    while stack:
        path = stack.pop()
        try:
            entries = list(os.scandir(path))
        except OSError:
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(entry.path)
                elif entry.is_file(follow_symlinks=follow_file_symlinks):
                    key = os.path.realpath(entry.path) if follow_file_symlinks else entry.path
                    if key in seen:
                        continue
                    seen.add(key)
                    st = entry.stat(follow_symlinks=follow_file_symlinks)
                    total_bytes += st.st_size
                    file_count += 1
                    if mtime_max is None or st.st_mtime > mtime_max:
                        mtime_max = st.st_mtime
            except OSError:
                continue

    return total_bytes, file_count, mtime_max


def _read_model_type(config_path: Path) -> str | None:
    try:
        with open(config_path, encoding="utf-8") as f:
            return json.load(f).get("model_type")
    except (OSError, ValueError):
        return None


def _scan_local_model_dir(path: Path) -> dict:
    """models-local style: the whole subtree is one model; config.json (if
    present) directly under it names the model_type."""
    total_bytes, file_count, mtime_max = _walk_dir_stats(path, follow_file_symlinks=True)
    config_path = path / "config.json"
    model_type = _read_model_type(config_path) if config_path.is_file() else None
    return {
        "name": path.name,
        "total_bytes": total_bytes,
        "file_count": file_count,
        "mtime_max": mtime_max,
        "hf_repo_id": None,
        "model_type": model_type,
    }


def _scan_hf_cache_dir(path: Path) -> dict:
    """HF-cache style ('models--Org--Name'): size is computed over snapshots/
    (the blobs/ store is shared + deduped there via _walk_dir_stats), repo id
    decoded from the directory name, model_type from whichever snapshot
    revision has a config.json (usually just one — 'main')."""
    snapshots_dir = path / "snapshots"
    total_bytes, file_count, mtime_max = _walk_dir_stats(snapshots_dir, follow_file_symlinks=True)
    model_type = None
    if snapshots_dir.is_dir():
        try:
            for rev_dir in snapshots_dir.iterdir():
                config_path = rev_dir / "config.json"
                if config_path.is_file():
                    model_type = _read_model_type(config_path)
                    if model_type is not None:
                        break
        except OSError:
            pass
    return {
        "name": path.name,
        "total_bytes": total_bytes,
        "file_count": file_count,
        "mtime_max": mtime_max,
        "hf_repo_id": _decode_hf_repo_id(path.name),
        "model_type": model_type,
    }


def scan_model_inventory(paths: list) -> list[dict]:
    """Inventories model-weight directories under each root in `paths`
    (production: ~/models-local and ~/.cache/huggingface/hub). Each
    immediate subdirectory is classified by name: 'models--…' is HF-cache
    style, everything else is models-local style. A root that doesn't exist
    or isn't readable is skipped rather than failing the whole scan — most
    boxes will only ever have one of the two.

    Returns entries sorted by name (deterministic — inventory_hash() below
    depends on it).
    """
    entries: list[dict] = []
    for root in paths:
        root = Path(root)
        try:
            children = list(root.iterdir())
        except OSError as e:
            log.info("Inventory scan: %s not readable (%s) — skipped", root, e)
            continue
        for child in children:
            try:
                if not child.is_dir():
                    continue
                if child.name.startswith("models--"):
                    entries.append(_scan_hf_cache_dir(child))
                else:
                    entries.append(_scan_local_model_dir(child))
            except OSError as e:
                log.warning("Inventory scan: %s skipped (%s)", child, e)
                continue
    entries.sort(key=lambda e: e["name"])
    return entries


def inventory_hash(entries: list[dict]) -> str:
    """Canonical fingerprint of a scan result — the agent compares this
    against the fingerprint it last SENT (kept in memory, see run_loop) to
    decide whether this scan cycle's inventory is worth attaching to the
    heartbeat.

    Despite the name (kept for compatibility with existing call sites/
    tests), this is the canonical JSON string itself, not a hash —
    memory diet round, review point #2 (30.08.2026): hashlib costs
    +3.8 MB RSS on GB10 for zero benefit here, since two of these are only
    ever compared for equality, never stored, transmitted or indexed.
    String equality does that exactly as well as hash equality, with no
    collision risk at all.
    """
    return json.dumps(entries, sort_keys=True)


# ── Collection (subprocess/filesystem side effects — kept thin around the
#    pure parsers above) ─────────────────────────────────────────────────────


def _run_nvidia_smi() -> str:
    """Returns nvidia-smi's stdout, or '' on any failure (missing binary,
    timeout, non-zero exit) — parse_nvidia_smi treats '' as "no GPU data".

    Device control 2026-09-01: the query additionally carries clocks.gr and
    power.draw. They are appended at the END so that parse_nvidia_smi (fields 1-4)
    keeps reading unchanged — one call now serves telemetry AND
    device_state, instead of a second fork+exec (~21 MB peak) being added.
    """
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=utilization.gpu,memory.used,memory.total,"
                "temperature.gpu,clocks.gr,power.draw",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=NVIDIA_SMI_TIMEOUT_S,
        )
        return proc.stdout if proc.returncode == 0 else ""
    except FileNotFoundError:
        return ""  # no NVIDIA GPU on this box — not an error
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("nvidia-smi fehlgeschlagen: %s", e)
        return ""


def collect_telemetry(gpu_fields: dict | None = None) -> dict:
    """One telemetry snapshot — every source is independently guarded, so a
    single failing collector (e.g. no /proc on a non-Linux test box) still
    lets the rest of the heartbeat go out.

    `gpu_fields`, if given, is used verbatim instead of polling nvidia-smi
    fresh — see run_loop's GPU_POLL_EVERY_N_HEARTBEATS gating (memory diet
    round, point #5, 30.08.2026): nvidia-smi is a fork+exec on every call,
    and on GB10 (unified memory) it never reports memory.used/total anyway
    (those come from /proc/meminfo above) — polling it every 15s bought
    nothing but four forks a minute. Passing None (the default) polls fresh,
    which keeps this function's own behaviour/tests unchanged.
    """
    telemetry: dict = {"ts": datetime.now(timezone.utc).isoformat()}

    try:
        with open("/proc/stat", encoding="utf-8") as f:
            sample_a = f.readline()
        time.sleep(CPU_SAMPLE_GAP_S)
        with open("/proc/stat", encoding="utf-8") as f:
            sample_b = f.readline()
        telemetry["cpu_pct"] = read_proc_stat_cpu_pct(sample_a, sample_b)
    except OSError as e:
        log.warning("CPU-Messung fehlgeschlagen: %s", e)
        telemetry["cpu_pct"] = None

    try:
        with open("/proc/loadavg", encoding="utf-8") as f:
            telemetry["load1"] = read_loadavg(f.read())
    except OSError:
        telemetry["load1"] = None

    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            telemetry.update(read_meminfo(f.read()))
    except OSError:
        telemetry.update(
            {"mem_total_mb": None, "mem_used_mb": None, "mem_available_mb": None, "swap_used_mb": None}
        )

    try:
        usage = shutil.disk_usage("/")
        telemetry["disk_used_gb"] = round((usage.total - usage.free) / 1024**3, 1)
        telemetry["disk_total_gb"] = round(usage.total / 1024**3, 1)
    except OSError:
        telemetry["disk_used_gb"] = None
        telemetry["disk_total_gb"] = None

    telemetry.update(gpu_fields if gpu_fields is not None else parse_nvidia_smi(_run_nvidia_smi()))
    return telemetry


# ── Reading the device state (actual) ────────────────────────────────────────


def _read_text(path: Path) -> str | None:
    """Read a small system file; missing/unreadable -> None. Every
    single source may be missing without tipping the whole state."""
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except OSError:
        return None


def read_oom_guard() -> str:
    """'active' | 'inactive' | 'missing' — two systemctl calls.

    Most expensive part of the actual state (two fork+exec), so run_loop
    calls it only on the same beat as nvidia-smi and passes the result on to
    collect_device_state.
    """
    try:
        enabled = subprocess.run(
            ["systemctl", "is-enabled", OOM_GUARD_UNIT],
            capture_output=True, text=True, timeout=NVIDIA_SMI_TIMEOUT_S,
        )
        active = subprocess.run(
            ["systemctl", "is-active", OOM_GUARD_UNIT],
            capture_output=True, text=True, timeout=NVIDIA_SMI_TIMEOUT_S,
        )
    except FileNotFoundError:
        return "missing"  # no systemd on this box — not an error
    except (subprocess.TimeoutExpired, OSError) as e:
        log.warning("systemctl query for %s failed: %s", OOM_GUARD_UNIT, e)
        return "missing"
    return parse_oom_guard(enabled.stdout or enabled.stderr, active.stdout)


def _holder_process_running(name: str) -> bool:
    """Is there a process whose command line contains `name`?

    Deliberately via /proc instead of `pgrep` — pgrep would be a fork+exec per heartbeat,
    /proc costs only a few very small reads. The own process
    is skipped so that an agent that happens to have this name does not
    find itself.
    """
    self_pid = str(os.getpid())
    try:
        pids = os.listdir("/proc")
    except OSError:
        return False
    for pid in pids:
        if not pid.isdigit() or pid == self_pid:
            continue
        try:
            with open(f"/proc/{pid}/cmdline", "rb") as f:
                cmdline = f.read(4096)
        except OSError:
            continue  # process is gone by now or belongs to someone else
        if name.encode() in cmdline:
            return True
    return False


def read_latency_tune() -> bool:
    """latency-tune counts as active only if BOTH hold: ASPM on
    performance AND the holder process is alive. After a restart both are
    gone — exactly the silent fallback the contract wants to make visible."""
    policy = _read_text(ASPM_POLICY_FILE)
    if policy is None or not parse_aspm_policy_performance(policy):
        return False
    return _holder_process_running(LATENCY_TUNE_HOLDER)


def read_mtu() -> dict | None:
    """{'iface': ..., 'value': ...} of the default route, or None."""
    route = _read_text(NET_ROUTE_FILE)
    if route is None:
        return None
    iface = parse_default_iface(route)
    if not iface or not _iface_exists(iface):
        return None
    raw = _read_text(SYS_CLASS_NET / iface / "mtu")
    value = _int_or_none(raw) if raw is not None else None
    return {"iface": iface, "value": value}


def _iface_exists(iface: str) -> bool:
    """Check the interface name against /sys/class/net — prevents a
    crooked name (path separator, '..') from reaching a command at all."""
    if not iface or "/" in iface or iface in (".", "..") or len(iface) > 32:
        return False
    return (SYS_CLASS_NET / iface).exists()


def collect_device_state(
    gpu_fields: dict | None = None,
    oom_guard: str | None = None,
    apply_status: dict | None = None,
) -> dict:
    """One actual-state snapshot according to the data contract.

    `gpu_fields`/`oom_guard` let run_loop cache the two expensive sources
    (nvidia-smi, systemctl) — same pattern as
    collect_telemetry(gpu_fields=...). `apply_status` carries the time and
    error of the last set round; without a set attempt both stay None.
    """
    gpu = gpu_fields if gpu_fields is not None else parse_nvidia_smi_device(_run_nvidia_smi())
    status = apply_status or {}
    state: dict = {
        "gpu_mode": parse_gpu_mode(_read_text(GPU_MODE_FILE) or ""),
        "gpu_clock_mhz": gpu.get("gpu_clock_mhz"),
        "gpu_power_w": gpu.get("gpu_power_w"),
        "gpu_temp_c": gpu.get("gpu_temp_c"),
        "min_free_kbytes": None,
        "oom_guard": oom_guard if oom_guard is not None else read_oom_guard(),
        "latency_tune": False,
        "mtu": None,
        "applied_at": status.get("applied_at"),
        "last_error": status.get("last_error"),
    }
    raw_min_free = _read_text(MIN_FREE_KBYTES_FILE)
    if raw_min_free is not None:
        state["min_free_kbytes"] = parse_min_free_kbytes(raw_min_free)
    try:
        state["latency_tune"] = read_latency_tune()
    except OSError:
        state["latency_tune"] = False
    try:
        state["mtu"] = read_mtu()
    except OSError:
        state["mtu"] = None
    return state


# ── Reporting running engines: positive list from the target (ADR-096 §3.2) ───
#
# Three rules:
#  1. Only what is in `desired_state.watch` is reported. Whatever else Docker
#     returns is discarded before it leaves the agent.
#  2. Read only. Exactly one `GET /containers/json` on the Docker socket; no
#     start, stop, exec or log reading. For processes only /proc.
#  3. Never a false "running". If the service user cannot read Docker
#     (not in group `docker`) or no Docker is running, a
#     container anchor is "unknown" with a reason — never "running" and not
#     "stopped" either (that would be just as guessed). Process anchors need no
#     Docker and keep working: that is the fallback.
#
# Why the Docker socket directly and not `docker ps`: no fork+exec per
# heartbeat, no dependency on the Docker CLI, and the same small HTTP reader
# as for MC (_read_http_response) — see memory diet above.


def valid_anchor_name(name: object) -> bool:
    """Name of an anchor: 1..ANCHOR_NAME_MAX characters from ANCHOR_NAME_CHARS,
    first character letter/digit, not in ANCHOR_NAME_DENY. Without `re`
    (memory diet)."""
    if not isinstance(name, str) or not (1 <= len(name) <= ANCHOR_NAME_MAX):
        return False
    if name[0] in "_.-":
        return False
    if not all(ch in ANCHOR_NAME_CHARS for ch in name):
        return False
    lowered = name.lower()
    return lowered not in ANCHOR_NAME_DENY and lowered.rstrip("0123456789.") not in ANCHOR_NAME_DENY


def parse_watch(desired: object) -> tuple[list[dict], list[str]]:
    """The positive list from the desired state, strictly checked.

    Returns: (valid anchors, error list). If `watch` is missing there is nothing to
    report. Invalid entries are dropped (fail-closed) and logged.
    """
    if not isinstance(desired, dict) or "watch" not in desired:
        return [], []
    raw = desired["watch"]
    if not isinstance(raw, list):
        return [], ["watch ist keine Liste — ignoriert"]
    watch: list[dict] = []
    errors: list[str] = []
    seen: set = set()
    for entry in raw:
        if not isinstance(entry, dict):
            errors.append(f"watch-Eintrag {entry!r:.80} abgelehnt (Objekt erwartet)")
            continue
        kind, name = entry.get("kind"), entry.get("name")
        if kind not in ANCHOR_KINDS:
            errors.append(f"watch-Eintrag kind={kind!r:.40} abgelehnt (erlaubt: {', '.join(ANCHOR_KINDS)})")
            continue
        if not valid_anchor_name(name):
            errors.append(f"watch-Eintrag name={name!r:.80} abgelehnt")
            continue
        if (kind, name) in seen:
            continue
        if len(watch) >= WATCH_MAX:
            errors.append(f"watch hat mehr als {WATCH_MAX} Einträge — Rest ignoriert")
            break
        seen.add((kind, name))
        watch.append({"kind": kind, "name": name})
    return watch, errors


_URL_SAFE = frozenset(b"abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-~")


def _percent_encode(text: str) -> str:
    """Minimal URL encoder (no urllib.parse, memory diet)."""
    return "".join(chr(b) if b in _URL_SAFE else f"%{b:02X}" for b in text.encode("utf-8"))


def parse_docker_running(body: bytes) -> set[str]:
    """Names of running containers from a `/containers/json` response.

    Docker writes names with a leading `/`. Only `State == "running"` counts
    — a paused or just-exited container serves nothing."""
    data = json.loads(body.decode("utf-8")) if body else []
    names: set[str] = set()
    if not isinstance(data, list):
        raise ValueError("Docker response is not a list")
    for item in data:
        if not isinstance(item, dict) or item.get("State", "running") != "running":
            continue
        for raw in item.get("Names") or []:
            if isinstance(raw, str):
                names.add(raw[1:] if raw.startswith("/") else raw)
    return names


def read_docker_running(
    names: list[str], socket_path: str = DOCKER_SOCKET, timeout: float = DOCKER_TIMEOUT_S
) -> tuple[str, set[str]]:
    """Asks the Docker socket for running containers — read-only.

    Returns: (status, running names). status is
        "ok"          Docker read
        "no_access"   socket present, but the service user is not allowed (EACCES)
        "unavailable" no socket, no Docker, timeout, broken response
    For everything except "ok" the set is empty — the caller turns that into
    "unknown", never "running".

    The name filter goes to Docker as `filters` so that the response stays
    small. Docker compares fuzzily there (substring/regex), so
    collect_anchors() checks once more exactly afterwards.
    """
    query = _percent_encode(json.dumps({"name": sorted(set(names))}, separators=(",", ":")))
    request = (
        f"GET /containers/json?filters={query} HTTP/1.1\r\n"
        "Host: docker\r\nAccept: application/json\r\nConnection: close\r\n\r\n"
    ).encode("ascii")
    try:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    except (OSError, AttributeError):
        return "unavailable", set()
    try:
        sock.settimeout(timeout)
        try:
            sock.connect(socket_path)
        except PermissionError:
            return "no_access", set()
        sock.sendall(request)
        response = _read_http_response(sock, timeout)
    except PermissionError:
        return "no_access", set()
    except (OSError, ValueError) as e:
        log.warning("Docker not readable (%s)", e)
        return "unavailable", set()
    finally:
        sock.close()
    if response.status != 200:
        log.warning("Docker response HTTP %s — container anchors stay unknown", response.status)
        return "unavailable", set()
    try:
        return "ok", parse_docker_running(response.body)
    except (ValueError, UnicodeDecodeError) as e:
        log.warning("Docker response not readable (%s)", e)
        return "unavailable", set()


def _is_python(argv0: str) -> bool:
    base = os.path.basename(argv0)
    return base == "python" or base.startswith("python3") or base.startswith("python2")


# Options of `uv run` / `uvx` that take a value (`--with vllm` does
# NOT mean that vllm is running). Unknown options count as switches without a value.
_UV_OPTS_WITH_VALUE = frozenset((
    "--with", "-w", "--with-editable", "--with-requirements", "--python", "-p",
    "--project", "--directory", "--env-file", "--extra", "--group", "--package",
    "--index", "--index-url", "--extra-index-url", "--from", "--script",
))
# Process names in the kernel (/proc/<pid>/comm) are truncated to 15 characters.
COMM_MAX = 15


def _python_target(args: list[str]) -> tuple[str, str] | None:
    """What does `python3 <args>` start? ("script", path) / ("module", name) / None.

    Skips interpreter options (`-u`, `-O`, `-B`, `-X utf8`, `-Xutf8`,
    `-W ignore`, bundles like `-uB`). `-c` is code, not a program → None.
    """
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return ("script", args[i + 1]) if i + 1 < len(args) else None
        if arg == "-":
            return None  # Programm von stdin
        if not arg.startswith("-"):
            return ("script", arg)
        if arg.startswith("--"):
            i += 2 if arg == "--check-hash-based-pycs" else 1
            continue
        flags = arg[1:]
        for j, flag in enumerate(flags):
            if flag in "XW":
                if j + 1 == len(flags):
                    i += 1  # value is in the next argument
                break
            if flag == "c":
                return None
            if flag == "m":
                rest = flags[j + 1:]
                if rest:
                    return ("module", rest)
                return ("module", args[i + 1]) if i + 1 < len(args) else None
        i += 1
    return None


def _uv_command(args: list[str]) -> list[str]:
    """The program behind `uv run …` / `uvx …` (without uv options)."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--":
            return args[i + 1:]
        if not arg.startswith("-"):
            return args[i:]
        i += 2 if arg in _UV_OPTS_WITH_VALUE else 1
    return []


def _argv_matches(argv: list[str], name: str, _depth: int = 0) -> bool:
    """Is this THIS program — not just a process that carries the name as an
    argument (`grep vllm`, `docker logs vllm`, `tail -f …/vllm`)?

    Match only for:
        - program name (argv[0], without path) == name. If argv[0] has spaces
            (setproctitle: `vllm serve /model` as ONE string), the first word counts.
        - Python entry script: `python3 [-u|-X utf8|…] /…/vllm serve`
        - Python module: `python3 [options] -m sglang.launch_server`
        - Launcher `uv run [options] <program>` / `uvx <program>`: the program
            behind it is checked with the same rules.
    """
    if not argv or _depth > 2:
        return False
    head = argv[0].split()[0] if argv[0].strip() else ""
    base = os.path.basename(head)
    if base == name:
        return True
    if _is_python(head):
        target = _python_target(argv[1:])
        if target is None:
            return False
        kind, value = target
        return value == name if kind == "module" else os.path.basename(value) == name
    if base == "uv" and len(argv) > 1 and argv[1] == "run":
        return _argv_matches(_uv_command(argv[2:]), name, _depth + 1)
    if base == "uvx":
        return _argv_matches(_uv_command(argv[1:]), name, _depth + 1)
    return False


def processes_running(names: list[str], proc_root: str = PROC_ROOT) -> set[str] | None:
    """Which of these program names are running? ONE pass through /proc per round,
    no matter how many process anchors (the service runs with CPUQuota/MemoryHigh).

    Match if
        - the command line IS the program (_argv_matches), or
        - the kernel name /proc/<pid>/comm == name exactly — the same rule
            as `pgrep -x` in MC's lifecycle (runtime_manager). As there, this counts
            only for names up to 15 characters: comm is truncated, a longer name
            via comm would be prefix guessing.

    Processes in containers are visible from the box in /proc — so
    a process anchor also works without Docker read permission. The own
    process is skipped. None = /proc not readable (then "unknown",
    not "stopped")."""
    wanted = set(names)
    if not wanted:
        return set()
    short = {n for n in wanted if len(n) <= COMM_MAX}
    self_pid = str(os.getpid())
    try:
        pids = os.listdir(proc_root)
    except OSError:
        return None
    found: set[str] = set()
    for pid in pids:
        if not pid.isdigit() or pid == self_pid:
            continue
        pid_dir = os.path.join(proc_root, pid)
        if short - found:
            try:
                with open(os.path.join(pid_dir, "comm"), "rb") as f:
                    comm = f.read(64).decode("utf-8", "replace").rstrip("\n")
            except OSError:
                comm = ""
            if comm in short:
                found.add(comm)
        open_names = wanted - found
        if not open_names:
            break
        try:
            with open(os.path.join(pid_dir, "cmdline"), "rb") as f:
                raw = f.read(4096)
        except OSError:
            continue  # process is gone or belongs to someone else
        argv = [a.decode("utf-8", "replace") for a in raw.split(b"\0") if a]
        for name in open_names:
            if _argv_matches(argv, name):
                found.add(name)
    return found


def process_running(name: str, proc_root: str = PROC_ROOT) -> bool | None:
    """Ein einzelner Name — siehe processes_running()."""
    found = processes_running([name], proc_root=proc_root)
    return None if found is None else name in found


def collect_anchors(
    watch: list[dict], socket_path: str = DOCKER_SOCKET, proc_root: str = PROC_ROOT
) -> dict:
    """State of every anchor of the positive list, for device_state.

    Returns: {} without a positive list (then nothing changes in the heartbeat),
    otherwise {"anchors": [...]} and — only if container anchors are present —
    {"docker": "ok"|"no_access"|"unavailable"}. Each anchor:
    {"kind", "name", "state": "running"|"stopped"|"unknown"[, "reason"]}.
    """
    if not watch:
        return {}
    out: dict = {}
    container_names = [a["name"] for a in watch if a["kind"] == "container"]
    docker_status, running = "ok", set()
    if container_names:
        docker_status, running = read_docker_running(container_names, socket_path=socket_path)
        out["docker"] = docker_status
    process_names = [a["name"] for a in watch if a["kind"] == "process"]
    alive_procs = processes_running(process_names, proc_root=proc_root) if process_names else set()
    anchors: list[dict] = []
    for anchor in watch:
        kind, name = anchor["kind"], anchor["name"]
        entry: dict = {"kind": kind, "name": name}
        if kind == "container":
            if docker_status == "ok":
                # Exact comparison: Docker's filter is fuzzy.
                entry["state"] = "running" if name in running else "stopped"
            else:
                entry["state"] = "unknown"
                entry["reason"] = f"docker_{docker_status}"
        else:
            if alive_procs is None:
                entry["state"] = "unknown"
                entry["reason"] = "proc_unavailable"
            else:
                entry["state"] = "running" if name in alive_procs else "stopped"
        anchors.append(entry)
    out["anchors"] = anchors
    return out


# ── Applying the desired state ───────────────────────────────────────────────
#
# Safety rules of this section (contract, hard rule 8):
#  - ONLY the five hard-coded actions below, never a command from
#    the server response.
#  - Every call as an argument list, NEVER shell=True — server data thus
#    never lands in a command line that a shell takes apart.
#  - Every value is strictly checked (type + allowed set/limits). Whatever does not
#    fit is ignored and reported as last_error (fail-closed).
#  - Idempotent: what is already right is not touched.


def control_binary(name: str, exists=None) -> str:
    """Absolute path to a system command from CONTROL_BINARY_CANDIDATES.

    First existing candidate wins; if none exists, the first one is
    returned so that the error message names a concrete path instead of
    a bare name. The same function supplies the runtime call AND
    the sudoers file — so they cannot drift apart.
    """
    candidates = CONTROL_BINARY_CANDIDATES[name]
    check = exists if exists is not None else os.path.exists
    for path in candidates:
        if check(path):
            return path
    return candidates[0]


def _privileged(argv: list[str]) -> list[str]:
    """Prefixes `sudo -n` unless we are already root.

    `-n` means: never ask for a password. A service has no
    terminal — without `-n` it would hang instead of failing.
    """
    if os.geteuid() == 0:
        return argv
    return ["sudo", "-n"] + argv


def _run_set_cmd(argv: list[str]) -> str | None:
    """Runs one of the hard-wired actions. Returns: None on
    success, otherwise a short error description for last_error.

    The most important case is the missing sudoers rule: `sudo -n` then returns
    exit 1 with "a password is required" — useless for the operator.
    This turns it into a sentence that says what to do.
    """
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, timeout=SET_CMD_TIMEOUT_S
        )
    except FileNotFoundError:
        if argv[0] == "sudo":
            return "sudo nicht vorhanden — Steuerung braucht sudo oder einen Dienst als root"
        return f"{argv[0]} nicht vorhanden"
    except (subprocess.TimeoutExpired, OSError) as e:
        return f"{argv[0]} fehlgeschlagen: {e}"
    if proc.returncode == 0:
        return None
    detail = (proc.stderr or proc.stdout or "").strip().replace("\n", " ")
    if argv[0] == "sudo" and any(m in detail.lower() for m in _SUDO_REFUSAL_MARKERS):
        return SUDO_MISSING_RULE_HINT
    # Even without a sudo layer (service runs as root) "not permitted"
    # remains possible — e.g. when the kernel rejects the change. Pass it through
    # raw, that is then the most honest information.
    return f"{argv[-1] if argv[0] == 'sudo' else argv[0]} -> Exit {proc.returncode}: {detail[:200]}"


def _valid_int(value: object, low: int, high: int) -> int | None:
    """int in the range [low, high] — bool is rejected (bool is an
    int subtype in Python, `True` would otherwise slip through as 1)."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value if low <= value <= high else None


def control_script_problem(path: str) -> str | None:
    """May this control script run as root via sudo? None = yes.

    Two checks, both for the same reason: a script that is in sudoers
    IS root. If it is missing, nothing can be set (clear hint
    instead of a raw exit code). If it is not owned by root or group/others may
    write to it, the service user (or anyone) could
    run their own content as root — then better not to set at all.
    """
    try:
        st = os.stat(path)
    except OSError:
        return CONTROL_SCRIPTS_MISSING_HINT
    if st.st_uid != 0:
        return f"{path} gehört nicht root — aus Sicherheitsgründen nicht ausgeführt"
    if st.st_mode & 0o022:
        return f"{path} ist für Gruppe/Andere schreibbar — aus Sicherheitsgründen nicht ausgeführt"
    return None


class _ApplyTracker:
    """Remembers per field how often a set command ran through with exit 0
    without the actual state following the target afterwards (review M1).

    Why: `changed` depends on the exit code, not on the state. A script that
    returns 0 but achieves nothing (ASPM file missing, nvidia-smi
    silent) would otherwise run again every 15 s — with latency-tune.sh with
    a new holder process each time, and nvidia-smi every round instead of
    every fourth. After SET_ATTEMPTS_BEFORE_PAUSE ineffective attempts
    the field pauses for SET_PAUSE_ROUNDS rounds and stays in last_error for that long with
    "gesetzt, aber Ist folgt nicht". Then a new attempt
    — perhaps the operator has fixed something in the meantime.
    """

    __slots__ = ("round", "attempts", "paused_until", "targets")

    def __init__(self) -> None:
        self.round = 0
        self.attempts: dict[str, int] = {}
        self.paused_until: dict[str, int] = {}
        # Which command (field -> signature) was counted last? If MC changes
        # the target (eco -> boost), a new series of attempts begins — otherwise
        # quick back and forth would count as "does not work".
        self.targets: dict[str, str] = {}

    def begin_round(self, still_pending: dict[str, str]) -> None:
        """At the start of a round with the FRESH actual state: which fields still
        deviate (field -> command signature)? Everything else is fulfilled and is
        forgotten; a field with a NEW target starts from zero."""
        self.round += 1
        for field in list(self.attempts):
            if still_pending.get(field) != self.targets.get(field):
                self.attempts.pop(field, None)
                self.paused_until.pop(field, None)
                self.targets.pop(field, None)
        for field, n in list(self.attempts.items()):
            if n >= SET_ATTEMPTS_BEFORE_PAUSE and field not in self.paused_until:
                self.paused_until[field] = self.round + SET_PAUSE_ROUNDS
        for field, until in list(self.paused_until.items()):
            if self.round >= until:
                # Pause over: counter back, a new attempt is allowed.
                self.paused_until.pop(field, None)
                self.attempts[field] = 0

    def is_paused(self, field: str) -> bool:
        return self.round < self.paused_until.get(field, 0)

    def pause_message(self, field: str) -> str:
        n = self.attempts.get(field, 0)
        remaining_s = (self.paused_until.get(field, self.round) - self.round) * HEARTBEAT_INTERVAL_S
        return (
            f"{field}: gesetzt, aber Ist folgt nicht ({n} Versuche mit Exit 0) — "
            f"Pause, nächster Versuch in ~{remaining_s} s"
        )

    def record_success(self, field: str, signature: str) -> None:
        if self.targets.get(field) != signature:
            self.attempts[field] = 0
            self.targets[field] = signature
        self.attempts[field] = self.attempts.get(field, 0) + 1

    def reset(self) -> None:
        """MC has deleted the target — nothing left to track."""
        self.attempts.clear()
        self.paused_until.clear()
        self.targets.clear()


def plan_desired_state(desired: dict, current: dict) -> tuple[list[tuple[str, list[str]]], list[str]]:
    """Which commands bring `current` to `desired`? Pure function, executes
    nothing.

    Returns: (list of (field name, argv), error list). Only deviating
    fields yield a command; fields missing in `desired` stay
    untouched ("no field = no opinion"). Every value is checked strictly
    — whatever does not fit becomes an error, never a command.
    """
    errors: list[str] = []
    plans: list[tuple[str, list[str]]] = []
    if not isinstance(desired, dict):
        return [], ["desired_state ist kein Objekt — ignoriert"]

    if "gpu_mode" in desired:
        mode = desired["gpu_mode"]
        if not isinstance(mode, str) or mode not in GPU_MODES:
            errors.append(f"gpu_mode {mode!r} abgelehnt (erlaubt: {', '.join(GPU_MODES)})")
        elif mode != current.get("gpu_mode"):
            plans.append(("gpu_mode", [GPU_MODE_SCRIPT, mode]))

    if "min_free_kbytes" in desired:
        value = _valid_int(desired["min_free_kbytes"], MIN_FREE_KBYTES_MIN, MIN_FREE_KBYTES_MAX)
        if value is None:
            errors.append(
                f"min_free_kbytes {desired['min_free_kbytes']!r} abgelehnt "
                f"(ganze Zahl {MIN_FREE_KBYTES_MIN}..{MIN_FREE_KBYTES_MAX} erwartet)"
            )
        elif value != current.get("min_free_kbytes"):
            plans.append(("min_free_kbytes", [MIN_FREE_SCRIPT, str(value)]))

    if "oom_guard" in desired:
        want = desired["oom_guard"]
        if not isinstance(want, bool):
            errors.append(f"oom_guard {want!r} abgelehnt (true/false erwartet)")
        else:
            is_active = current.get("oom_guard") == "active"
            if want != is_active:
                verb = "enable" if want else "disable"
                plans.append(("oom_guard", [control_binary("systemctl"), verb, "--now", OOM_GUARD_UNIT]))

    if "latency_tune" in desired:
        want = desired["latency_tune"]
        if not isinstance(want, bool):
            errors.append(f"latency_tune {want!r} abgelehnt (true/false erwartet)")
        elif want and not current.get("latency_tune"):
            plans.append(("latency_tune", [LATENCY_TUNE_SCRIPT]))
        elif not want and current.get("latency_tune"):
            # There is (as of 2026-09-01) no way-back script. Report honestly
            # instead of inventing a switch-off command — a restart cleans it up
            # anyway.
            errors.append("latency_tune=false: kein Ausschalt-Skript vorhanden — bitte neu starten")

    if "mtu" in desired:
        value = _valid_int(desired["mtu"], MTU_MIN, MTU_MAX)
        current_mtu = current.get("mtu") or {}
        iface = current_mtu.get("iface")
        if value is None:
            errors.append(
                f"mtu {desired['mtu']!r} abgelehnt (ganze Zahl {MTU_MIN}..{MTU_MAX} erwartet)"
            )
        elif not iface or not _iface_exists(iface):
            errors.append("mtu: keine Standard-Route-Schnittstelle gefunden")
        elif value != current_mtu.get("value"):
            plans.append(("mtu", [MTU_SCRIPT, iface, str(value)]))

    return plans, errors


def _plan_label(field: str, argv: list[str]) -> str:
    """Short prefix for error messages: 'gpu_mode=eco', 'mtu=9000 auf eth0'."""
    if field == "mtu":
        return f"mtu={argv[2]} auf {argv[1]}"
    if field == "oom_guard":
        return f"oom_guard={'True' if argv[1] == 'enable' else 'False'}"
    if field == "latency_tune":
        return "latency_tune"
    return f"{field}={argv[-1]}"


def apply_desired_state(
    desired: dict, current: dict, tracker: "_ApplyTracker | None" = None
) -> tuple[bool, list[str]]:
    """Aligns `current` with `desired` — only the deviating fields.

    Returns: (anything set?, error list). Never raises: every error is
    collected and lands in the next heartbeat as last_error.

    Before every script call it is checked that the script is there and owned by
    root (control_script_problem) — otherwise a clear hint instead of a
    raw sudo error. `tracker` (optional, run_loop) suspends fields that
    do not take effect despite exit 0 (review M1).
    """
    plans, errors = plan_desired_state(desired, current)
    changed = False
    for field, argv in plans:
        label = _plan_label(field, argv)
        if tracker is not None and tracker.is_paused(field):
            errors.append(tracker.pause_message(field))
            continue
        if argv[0].startswith(CONTROL_SCRIPT_DIR + "/"):
            problem = control_script_problem(argv[0])
            if problem:
                errors.append(f"{label}: {problem}")
                continue
        err = _run_set_cmd(_privileged(argv))
        if err:
            errors.append(f"{label}: {err}")
        else:
            changed = True
            if tracker is not None:
                tracker.record_success(field, " ".join(argv))
    return changed, errors


# ── HTTP (raw socket — no urllib.request/http.client; see memory diet note
#    at the top of this file) ─────────────────────────────────────────────────


class _HTTPError(Exception):
    """A non-2xx HTTP response. `.status` + `.body` — deliberately not
    trying to mimic urllib.error.HTTPError's `.code`/`.read()` shape, since
    both the raise site and the only two catch sites live in this same file."""

    def __init__(self, status: int, body: bytes):
        self.status = status
        self.body = body
        super().__init__(f"HTTP {status}")


class _SocketReader:
    """Thin buffered reader over a raw socket — socket.makefile() would work
    too, but drags in io.BufferedReader/io.TextIOWrapper machinery this file
    doesn't otherwise need for parsing a status line, a few headers, and a
    JSON body."""

    def __init__(self, sock: socket.socket):
        self._sock = sock
        self._buf = b""

    def read_until(self, delimiter: bytes, limit: int = 65536) -> bytes:
        while delimiter not in self._buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise ConnectionError(
                    "Connection closed before the response was complete"
                )
            self._buf += chunk
            if len(self._buf) > limit:
                raise ValueError("HTTP response too large (header/line limit exceeded)")
        before, _, after = self._buf.partition(delimiter)
        self._buf = after
        return before

    def read_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self._sock.recv(max(4096, n - len(self._buf)))
            if not chunk:
                raise ConnectionError(
                    "Connection closed before the response body was complete"
                )
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data


class _HTTPResponse:
    __slots__ = ("status", "headers", "body")

    def __init__(self, status: int, headers: dict, body: bytes):
        self.status = status
        self.headers = headers
        self.body = body


def _split_url(url: str) -> tuple[str, str, int, str]:
    """Minimal http(s)://host[:port][/path] splitter — no urllib.parse (kept
    out of this file's own import list on purpose; see memory diet note)."""
    scheme, sep, rest = url.partition("://")
    if not sep or scheme not in ("http", "https"):
        raise ValueError(f"Unsupported or missing URL scheme (expected http(s)://...): {url!r}")
    host_port, _, path = rest.partition("/")
    path = "/" + path
    if not host_port:
        raise ValueError(f"URL ohne Host: {url!r}")
    if ":" in host_port:
        host, _, port_s = host_port.partition(":")
        try:
            port = int(port_s)
        except ValueError:
            raise ValueError(f"Invalid port in URL: {url!r}") from None
    else:
        host = host_port
        port = 443 if scheme == "https" else 80
    return scheme, host, port, path


def _read_chunked_body(reader: _SocketReader) -> bytes:
    """Reads a `Transfer-Encoding: chunked` body per RFC 7230 §4.1 — each
    chunk is `<hex-size>\\r\\n<data>\\r\\n`, terminated by a zero-size chunk
    followed by zero or more trailer header lines and a final blank line."""
    parts: list[bytes] = []
    total = 0
    while True:
        size_line = reader.read_until(b"\r\n")
        size_str = size_line.split(b";", 1)[0].strip()
        try:
            size = int(size_str, 16)
        except ValueError:
            raise ValueError(f"Invalid chunked size in response: {size_line!r}") from None
        if size == 0:
            while reader.read_until(b"\r\n"):
                pass  # drain optional trailer headers up to the final blank line
            break
        # Review N3: the same cap as for Content-Length, summed over all
        # chunks — chunked must not be the detour around the limit.
        total += size
        if total > HTTP_MAX_BODY_BYTES:
            raise ValueError(f"HTTP-Antwort zu gross (chunked > {HTTP_MAX_BODY_BYTES} Byte)")
        parts.append(reader.read_exact(size))
        reader.read_until(b"\r\n")  # each chunk's data is followed by a bare CRLF
    return b"".join(parts)


def _read_http_response(sock: socket.socket, timeout: float) -> _HTTPResponse:
    sock.settimeout(timeout)
    reader = _SocketReader(sock)
    header_blob = reader.read_until(b"\r\n\r\n")
    lines = header_blob.split(b"\r\n")
    status_line = lines[0].decode("ascii", errors="replace")
    parts = status_line.split(" ", 2)
    if len(parts) < 2:
        raise ValueError(f"Invalid HTTP status line: {status_line!r}")
    try:
        status = int(parts[1])
    except ValueError:
        raise ValueError(f"Invalid status code in response: {status_line!r}") from None

    headers: dict[str, str] = {}
    for line in lines[1:]:
        if not line:
            continue
        name, _, value = line.decode("ascii", errors="replace").partition(":")
        if name:
            headers[name.strip().lower()] = value.strip()

    if headers.get("transfer-encoding", "").lower() == "chunked":
        body = _read_chunked_body(reader)
    else:
        content_length = int(headers.get("content-length") or 0)
        # Review N3: cap BEFORE reading — otherwise a malicious or
        # broken peer with "Content-Length: 4000000000" would let the agent
        # run into the unit's MemoryMax limit (OOM kill instead of
        # an error message). Negative lengths are equally nonsense.
        if content_length < 0 or content_length > HTTP_MAX_BODY_BYTES:
            raise ValueError(
                f"HTTP-Antwort zu gross ({content_length} Byte, Deckel {HTTP_MAX_BODY_BYTES})"
            )
        body = reader.read_exact(content_length)

    return _HTTPResponse(status, headers, body)


def _http_post_json(url: str, payload: dict, token: str | None, timeout: float) -> dict:
    """HTTP/1.1 POST over a raw socket — see the memory diet note at the
    top of this file for why (`urllib.request` alone costs +9.1 MB RSS on
    GB10 via its http.client/email/ssl import chain).

    Deliberately NOT a general HTTP client: no redirects are followed — a
    3xx here means MC's own URL is misconfigured, so it is surfaced as an
    _HTTPError like any other non-2xx status, exactly like every 4xx/5xx.
    The request body is always sent in one shot with Content-Length (we
    build it ourselves, it's a small JSON object); the RESPONSE body may
    legitimately be chunked or Content-Length-delimited — that's the
    server's choice, both are handled in _read_http_response.
    """
    scheme, host, port, path = _split_url(url)
    body = json.dumps(payload).encode("utf-8")
    header_lines = [
        f"POST {path} HTTP/1.1",
        f"Host: {host}",
        "Content-Type: application/json",
        f"Content-Length: {len(body)}",
        "Connection: close",
    ]
    if token:
        header_lines.append(f"Authorization: Bearer {token}")
    request = ("\r\n".join(header_lines) + "\r\n\r\n").encode("ascii") + body

    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        if scheme == "https":
            import ssl  # lazy — only paid for by an https:// deployment (~4 MB)

            ctx = ssl.create_default_context()
            sock = ctx.wrap_socket(sock, server_hostname=host)
        sock.settimeout(timeout)
        sock.sendall(request)
        response = _read_http_response(sock, timeout)
    finally:
        sock.close()

    if response.status >= 300:
        raise _HTTPError(response.status, response.body)
    return json.loads(response.body.decode("utf-8")) if response.body else {}


def pair(mc_url: str, code: str) -> str:
    """Trades a pairing code for a node_token via POST /api/v1/nodes/pair
    (unauthenticated — the code itself is the credential)."""
    uname = os.uname()
    payload = {
        "code": code,
        "hostname": socket.gethostname(),
        "os": uname.sysname.lower(),
        "arch": uname.machine,
        "agent_version": AGENT_VERSION,
    }
    try:
        result = _http_post_json(f"{mc_url}/api/v1/nodes/pair", payload, token=None, timeout=HTTP_TIMEOUT_S)
    except _HTTPError as e:
        detail = e.body.decode("utf-8", errors="replace")
        raise RuntimeError(f"HTTP {e.status} von {mc_url}/api/v1/nodes/pair: {detail}") from e
    except OSError as e:
        raise RuntimeError(f"{mc_url} unreachable: {e}") from e
    token = result.get("node_token")
    if not token:
        raise RuntimeError(f"Antwort ohne node_token: {result}")
    return token


def send_heartbeat(
    mc_url: str,
    token: str,
    telemetry: dict,
    inventory: list[dict] | None = None,
    device_state: dict | None = None,
) -> dict:
    """Sends the heartbeat and returns the response. `device_state` is
    optional — a backend without device control ignores the field, and an
    agent on a box without a readable state simply omits it."""
    payload = {"telemetry": telemetry, "agent_version": AGENT_VERSION}
    if inventory is not None:
        payload["inventory"] = inventory
    if device_state is not None:
        payload["device_state"] = device_state
    return _http_post_json(f"{mc_url}/api/v1/nodes/heartbeat", payload, token=token, timeout=HTTP_TIMEOUT_S)


def default_inventory_paths() -> list[Path]:
    home = Path.home()
    return [home / "models-local", home / ".cache" / "huggingface" / "hub"]


# ── Token storage ─────────────────────────────────────────────────────────────


def _token_path() -> Path:
    return SYSTEM_TOKEN_PATH if os.geteuid() == 0 else USER_TOKEN_PATH


def save_token(token: str) -> Path:
    path = _token_path()
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(token + "\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def load_token() -> str | None:
    env_token = os.environ.get("MC_NODE_TOKEN")
    if env_token:
        return env_token.strip()
    for path in (SYSTEM_TOKEN_PATH, USER_TOKEN_PATH):
        try:
            return path.read_text(encoding="utf-8").strip()
        except OSError:
            continue
    return None


def _chown_to_user(path: Path, user: str) -> None:
    """Best-effort chown so a non-root systemd User= can still read a token
    that --install (running as root via sudo) just wrote."""
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        log.warning("Unbekannter User '%s' — Token-Datei bleibt root-eigen (systemd-Dienst braucht ggf. User=root).", user)
        return
    try:
        os.chown(path, pw.pw_uid, pw.pw_gid)
    except OSError as e:
        log.warning("chown auf %s fehlgeschlagen: %s", path, e)


# ── systemd install ───────────────────────────────────────────────────────────

UNIT_TEMPLATE = """[Unit]
Description=Mission Control Node Agent (push telemetry, Fleet & Rezepte v2 Phase 1)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Environment=MALLOC_ARENA_MAX=1
ExecStart={python} -S -E -I {script} --mc-url {mc_url}
Restart=always
RestartSec=30

# Straightjacket (operator, 2026-08-30, tightened in the memory diet round
# vom selben Tag): this agent must never be able to starve the model-serving
# process sharing this box. A runaway loop can only ever hurt itself.
# MemoryHigh is the SOFT limit — it makes the kernel actively reclaim/trim
# this process's memory under pressure, which is exactly what we want long
# before MemoryMax (the HARD limit) would ever have to OOM-kill it.
Nice=10
IOSchedulingClass=idle
MemoryHigh={memory_high}
MemoryMax={memory_max}
TasksMax={tasks_max}
CPUQuota=10%
{no_new_privileges}
[Install]
WantedBy=multi-user.target
"""

# Exactly the lines that differ between report and control mode.
# Everything else about the straightjacket stays the same in BOTH cases.
_UNIT_REPORT_ONLY = {
    # Review M6 (2026-09-02), MEASURED LIVE instead of estimated: `systemctl show
    # mc-node-agent -p MemoryPeak` on a GB10 box after 24 h of operation =
    # 49.3 MB peak (30.7 MB running) — the peak comes from the nvidia-smi
    # fork, which counts in the same cgroup. The old hard cap of 32 MB was
    # BELOW this peak: the report unit would have been shot by the cgroup OOM killer
    # without a message in last_error. 64 MB = peak plus
    # reserve; MemoryHigh just above it so the kernel does not start trimming
    # on every nvidia-smi call. The memory diet in the module docstring
    # stays right — only the number was too tight.
    "memory_high": "56M",
    "memory_max": "64M",
    "tasks_max": "8",
    "no_new_privileges": (
        "# Privilege lock: the process must never gain privileges. Applies in\n"
        "# plain report mode (default) — it needs none.\n"
        "NoNewPrivileges=true\n"
    ),
}
_UNIT_WITH_CONTROL = {
    # sudo + child process (systemctl/ip/bash) run IN THE SAME cgroup and
    # count against the same memory limit. The agent peaks at ~49 MB
    # (measured 2026-09-02, see _UNIT_REPORT_ONLY) — with a hard 64 MB
    # the first `systemctl enable` would trigger the cgroup OOM killer,
    # and without an error message in last_error. That would be exactly the
    # silent failure we hunt everywhere else. The cap therefore rises
    # only in control mode, and only far enough for a short-lived helper
    # to fit — the straightjacket stays a straightjacket.
    "memory_high": "48M",
    "memory_max": "96M",
    # sudo + child = two additional tasks, systemctl brings its own threads.
    "tasks_max": "16",
    "no_new_privileges": (
        "# Privilege lock OFF — a deliberate trade-off, not carelessness:\n"
        "# NoNewPrivileges forbids the process in principle from gaining\n"
        "# privileges, and thus blocks every setuid program — so\n"
        "# sudo too (proven live on a real box, 2026-09-01: \'The \"no new\n"
        "# privileges\" flag is set, which prevents sudo from running as\n"
        "# root\'). With --allow-control the agent SHALL be able to trigger exactly five actions\n"
        "# as root; the boundary is then drawn by the sudoers rule\n"
        "# (/etc/sudoers.d/mc-node-agent), no longer by this flag. Without\n"
        "# --allow-control it stays true.\n"
        "NoNewPrivileges=no\n"
    ),
}


def render_unit(mc_url: str, user: str, python: str, script: str, allow_control: bool = False) -> str:
    """The content of the systemd unit. Pure function, so that the difference
    between report and control mode can be checked directly.

    Hardening flags that WOULD break the control path if someone
    adds them later — recorded here so that nobody has to find out
    individually in the field (as of 2026-09-01 none of them is in this unit):

        NoNewPrivileges=true   blocks sudo completely  -> made conditional here
        RestrictSUIDSGID=yes   blocks sudo (setuid)    -> do not set
        ProtectKernelTunables=yes  makes /proc/sys read-only -> sysctl -w fails
        ProtectSystem=strict   /etc + /usr read-only   -> sudoers/scripts readable,
                                                      but sysctl write paths sealed -> do not set
        PrivateDevices=yes     hides /dev              -> latency-tune needs
                                                      /dev/cpu_dma_latency
        CapabilityBoundingSet= empty would remove CAP_NET_ADMIN -> ip link fails

    Not affected (they only slow down, do not block): Nice, IOSchedulingClass,
    CPUQuota. A set command may become slower because of them, SET_CMD_TIMEOUT_S
    (20 s) is generously sized for that.
    """
    values = _UNIT_WITH_CONTROL if allow_control else _UNIT_REPORT_ONLY
    return UNIT_TEMPLATE.format(user=user, python=python, script=script, mc_url=mc_url, **values)


def _default_install_user() -> str:
    """The account that ran `sudo ... --install` — SUDO_USER when invoked
    via sudo (the common case), the running uid's own name otherwise."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        return sudo_user
    return pwd.getpwuid(os.getuid()).pw_name


def _user_token_path_for(user: str) -> Path:
    """USER_TOKEN_PATH is computed from Path.home() at import time — under
    sudo that's root's home, not the invoking user's. This resolves the
    SAME ~/.config/mc-node-agent/token layout for an arbitrary user, so
    --install can find a token a plain (non-sudo) `--pair` run saved
    earlier under the operator's own home (review finding #9, 30.08.2026)."""
    try:
        home = Path(pwd.getpwnam(user).pw_dir)
    except KeyError:
        return USER_TOKEN_PATH
    return home / ".config" / "mc-node-agent" / "token"


SUDOERS_HEADER = """# Mission Control node-agent — device control (--allow-control)
#
# Generated by mc-node-agent.py. DO NOT edit by hand: the file is overwritten
# at the next installation.
#
# Why this file exists: the service runs as a normal user (principle
# of least privilege). Reporting works, setting does not — MTU, sysctl,
# systemctl and the GPU mode all need root. Instead of making the whole agent
# root, EXACTLY the five actions MC can control are allowed here,
# each with a fixed path and fixed arguments.
#
# Deliberately NOT allowed: tee, sh, sed, bash, sysctl, ip or any command
# with a free path. Each of them would be full root by a detour. Numeric arguments
# (memory reserve, MTU) go through wrapper scripts that check their arguments
# THEMSELVES strictly — a `*` in sudoers matches across word boundaries
# and would be no boundary on its own.
"""


def render_sudoers(user: str, exists=None) -> str:
    """The content of /etc/sudoers.d/mc-node-agent for `user`.

    Pure function (no writing), so that it can be checked directly.
    The systemctl path comes from the same control_binary() resolution as
    the real call — the rule therefore cannot miss the path that is
    actually executed. The script paths are constants that
    call and rule share.
    """
    systemctl = control_binary("systemctl", exists=exists)

    cmds: list[str] = []
    # 1. GPU mode: the four modes individually, no placeholder — a `*` would
    #    allow any argument the script could ever receive
    #    (also `restore`/`status`, which belong only to systemd/root).
    cmds += [f"{GPU_MODE_SCRIPT} {mode}" for mode in GPU_MODES]
    # 2. Memory reserve: wrapper with exactly ONE numeric argument. The `*`
    #    is necessary (the number cannot be enumerated), but matches according to
    #    `man sudoers` across word boundaries — the wrapper draws the boundary:
    #    argc != 1 or non-digits -> exit 2, nothing executed.
    cmds.append(f"{MIN_FREE_SCRIPT} *")
    # 3. OOM guard: only that one unit. `--now` is included because the
    #    agent calls exactly that way — a rule that the real call does not
    #    hit would be worthless.
    for verb in ("enable", "disable", "start", "stop"):
        cmds.append(f"{systemctl} {verb} {OOM_GUARD_UNIT}")
    # `--now` only for enable/disable — only those know the switch, and that is exactly
    # how the agent calls (enable AND start in one step).
    for verb in ("enable", "disable"):
        cmds.append(f"{systemctl} {verb} --now {OOM_GUARD_UNIT}")
    # 4. Latency tuning: the script directly, WITHOUT arguments. The empty
    #    argument pattern in sudoers means "exactly this, nothing after it".
    cmds.append(f'{LATENCY_TUNE_SCRIPT} ""')
    # 5. MTU: wrapper with exactly TWO arguments (interface, value) — here too
    #    the wrapper checks argc, character set and range, not sudo.
    cmds.append(f"{MTU_SCRIPT} *")

    lines = [SUDOERS_HEADER]
    lines += [f"{user} ALL=(root) NOPASSWD: {cmd}" for cmd in cmds]
    return "\n".join(lines) + "\n"


def _visudo_check(path: Path) -> str | None:
    """Checks a sudoers file with `visudo -c -f`. None = fine."""
    try:
        proc = subprocess.run(
            ["visudo", "-c", "-f", str(path)],
            capture_output=True, text=True, timeout=SET_CMD_TIMEOUT_S,
        )
    except FileNotFoundError:
        return "visudo not found — nothing is installed without a syntax check"
    except (subprocess.TimeoutExpired, OSError) as e:
        return f"visudo check failed: {e}"
    if proc.returncode == 0:
        return None
    return (proc.stderr or proc.stdout or "").strip()[:500]


def _sudoers_staging_path() -> Path:
    """The staging file lies INSIDE /etc/sudoers.d/ (review H2).

    Why there and not under /etc/mc-node-agent/: that directory belongs
    to the service user. Between the visudo check and the move they could
    swap the file or plant a symlink beforehand — and so get
    their own rule installed as root. /etc/sudoers.d/ belongs to root.
    The dot in the name is intentional: by definition sudo ignores every file
    in sudoers.d whose name contains a `.` or ends in `~` — so the
    staging file is never a valid rule, not even briefly.
    """
    return SUDOERS_PATH.parent / (SUDOERS_PATH.name + ".tmp")


def _write_new_file_nofollow(path: Path, content: str, mode: int) -> None:
    """Create the file NEW: O_EXCL (if it already exists, an error instead of
    overwriting) + O_NOFOLLOW (a planted symlink is not
    followed). Together they close the time window in which someone
    else could occupy the path."""
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    os.chmod(path, mode)


def install_sudoers(run_as_user: str) -> None:
    """Writes /etc/sudoers.d/mc-node-agent — only with --allow-control.

    Order is deliberate: first write to the staging file `mc-node-agent.tmp`
    IN the root-owned sudoers.d (sudo ignores it because of the
    dot in the name), check it there with `visudo -c`, and only then put it
    on the real name with an atomic os.replace. A broken
    file in sudoers.d cripples EVERY sudo on the box — the user could
    lock themselves out. This way that time window does not exist at all.
    After the rename it is checked once more and, if in doubt, deleted
    immediately.
    """
    if os.geteuid() != 0:
        log.error("--allow-control needs root (writes %s). Please run with sudo.", SUDOERS_PATH)
        raise SystemExit(1)

    content = render_sudoers(run_as_user)
    SUDOERS_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
    staging = _sudoers_staging_path()
    # Leftovers of an aborted run (or a planted symlink)
    # are removed, not followed: unlink deletes the link itself, never
    # the target. After that O_EXCL guarantees the file is created fresh.
    if staging.is_symlink() or staging.exists():
        staging.unlink()
    try:
        _write_new_file_nofollow(staging, content, 0o440)
    except OSError as e:
        log.error("Staging file %s could not be created: %s", staging, e)
        raise SystemExit(1)

    problem = _visudo_check(staging)
    if problem:
        staging.unlink(missing_ok=True)
        log.error("sudoers rule rejected, nothing installed: %s", problem)
        raise SystemExit(1)

    os.replace(staging, SUDOERS_PATH)
    os.chmod(SUDOERS_PATH, 0o440)
    try:
        os.chown(SUDOERS_PATH, 0, 0)
    except OSError as e:
        log.warning("chown root:root on %s failed: %s", SUDOERS_PATH, e)

    problem = _visudo_check(SUDOERS_PATH)
    if problem:
        # Safety net: if the file at the real location is objected to after all
        # (e.g. because of a collision with another rule), get rid of it
        # immediately — better no control than a broken sudo.
        SUDOERS_PATH.unlink(missing_ok=True)
        log.error("sudoers rule objected to after installation, removed again: %s", problem)
        raise SystemExit(1)

    log.info(
        "Control unlocked: %s allows %s exactly the five MC actions (nothing else).",
        SUDOERS_PATH, run_as_user,
    )


def remove_sudoers() -> bool:
    """Way back for --allow-control (review M3): `--install` WITHOUT the flag
    takes control away again. True if a file was removed.

    A leftover staging file is also disposed of. The control scripts
    in /usr/local/sbin stay on purpose: root-owned and without a sudoers rule
    they are harmless, and gb10-clock-cap.service still needs mc-gpu-mode.sh
    at system start.
    """
    removed = False
    for path in (SUDOERS_PATH, _sudoers_staging_path()):
        try:
            if path.is_symlink() or path.exists():
                path.unlink()
                removed = removed or path == SUDOERS_PATH
        except OSError as e:
            log.warning("%s could not be removed: %s", path, e)
    if removed:
        log.info("Control withdrawn: %s removed — the agent only reports now.", SUDOERS_PATH)
    return removed


# ── Control scripts (embedded; source and drift test: scripts/device/) ──────
#
# Why as text in the agent: see module docstring ("Why embedded and not via a
# second endpoint"). The files under scripts/device/ are the readable,
# checkable version; backend/tests/test_node_agent_parsers.py ensures
# that both are byte-identical. So ALWAYS make changes there and follow up here
# (the test turns red otherwise).

# >>> CONTROL_FILES (generated by scripts/device/sync-into-agent.py — do NOT edit by hand)
CONTROL_FILES: dict[str, tuple[str, int, str]] = {
    # Zielpfad -> (Dateiname unter scripts/device/, Rechte, Inhalt)
    f"{CONTROL_SCRIPT_DIR}/mc-gpu-mode.sh": ("mc-gpu-mode.sh", 0o755, r"""#!/bin/bash
# mc-gpu-mode.sh {boost|normal|eco|eco+|restore|status} — GPU clock cap (GB10).
#
# Why this exists: GB10 shuts down HARD under sustained load — no kernel
# panic, no log. The embedded controller cuts the power before the system
# can write anything. A clock cap fixes that. Generation depends on
# the memory bandwidth, NOT on the clock — throttling therefore costs almost
# nothing and saves a lot of power (own sweep 16.08.2026, 27B model,
# ONE box):
#
#   Level    Clock    Generation  Prefill    Watt avg °C max
#   boost    free     20.3 tok/s   36.5 s     59.5      87    (throttling occurs)
#   normal   2200     19.6         37.8       39.9      81
#   eco      2000     20.4         39.2       32.5      74    <- best operating point
#   eco+     1800     19.8         40.7       27.1      69
#
# The level is stored in /etc/mc-gpu-mode; gb10-clock-cap.service calls
# `restore` at boot so the cap survives a restart.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). The sudoers rule allows the agent
# ONLY the four levels — `restore` and `status` are only called by root/systemd.
set -u
STATE=/etc/mc-gpu-mode
MODE="${1:-status}"
NVSMI=/usr/bin/nvidia-smi

if [ "$#" -gt 1 ]; then
  echo "rejected: at most one argument expected" >&2
  exit 2
fi
# Check the argument first, then the environment: an unknown mode is
# always exit 2, whether or not nvidia-smi is there.
case "$MODE" in
  boost|normal|eco|eco+|restore|status) ;;
  *) echo "Aufruf: $0 {boost|normal|eco|eco+|restore|status}" >&2; exit 2 ;;
esac
[ -x "$NVSMI" ] || { echo "nvidia-smi fehlt unter $NVSMI" >&2; exit 1; }

# If nvidia-smi fails, the level is NOT stored and the call
# ends with exit 1 — the agent then reports it as last_error, instead of
# /etc/mc-gpu-mode claiming something the GPU is not actually running.
apply() {
  if ! "$NVSMI" -lgc "0,$1" >/dev/null 2>&1; then
    echo "nvidia-smi -lgc 0,$1 failed" >&2
    return 1
  fi
}
release() {
  if ! "$NVSMI" -rgc >/dev/null 2>&1; then
    echo "nvidia-smi -rgc failed" >&2
    return 1
  fi
}

case "$MODE" in
  boost)  release       && echo boost  > "$STATE" || exit 1 ;;
  normal) apply 2200    && echo normal > "$STATE" || exit 1 ;;
  eco)    apply 2000    && echo eco    > "$STATE" || exit 1 ;;
  eco+)   apply 1800    && echo "eco+" > "$STATE" || exit 1 ;;
  restore)                                     # at boot: apply the stored level
          M=$(cat "$STATE" 2>/dev/null || echo eco)
          case "$M" in boost|normal|eco|eco+) ;; *) M=eco ;; esac
          exec "$0" "$M" ;;
  status) ;;
esac

GESPEICHERT=$(cat "$STATE" 2>/dev/null || echo "-")
IST=$("$NVSMI" --query-gpu=clocks.gr --format=csv,noheader 2>/dev/null)
WATT=$("$NVSMI" --query-gpu=power.draw --format=csv,noheader 2>/dev/null)
TEMP=$("$NVSMI" --query-gpu=temperature.gpu --format=csv,noheader 2>/dev/null)
echo "Modus: ${GESPEICHERT} | Takt: ${IST} | ${WATT} | ${TEMP} °C"
"""),
    f"{CONTROL_SCRIPT_DIR}/latency-tune.sh": ("latency-tune.sh", 0o755, r"""#!/bin/bash
# latency-tune.sh — latency tuning for the TP cluster over the network:
# set PCIe ASPM to "performance" and block CPU deep sleep (deep C-states).
#
# The second part needs a HOLDER PROCESS: as long as someone
# keeps /dev/cpu_dma_latency open with the value 0, the CPU stays awake. If
# the process dies (or the box restarts), the setting falls back SILENTLY —
# that is why the agent checks the process (tag "cpu_dma_holder" in the
# command line) and not only the ASPM file.
#
# Idempotent: if both are already active, NOTHING is started again (exit 0).
# Otherwise every call would create another holder. If one
# of the two steps fails, the script ends with exit 1 and a message — the
# agent shows it as last_error.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). No undo script: a restart
# clears both.
set -u
ASPM=/sys/module/pcie_aspm/parameters/policy
DMA=/dev/cpu_dma_latency
HOLDER_TAG=cpu_dma_holder

if [ "$#" -ne 0 ]; then
  echo "rejected: no arguments expected" >&2
  exit 2
fi

holder_running() {
  # Pattern with a bracket so the pgrep call itself never matches itself.
  pgrep -f "cpu_dma_holde[r]" >/dev/null 2>&1
}

aspm_ok=0
if [ -w "$ASPM" ]; then
  if grep -q '\[performance\]' "$ASPM" 2>/dev/null; then
    aspm_ok=1
  elif echo performance > "$ASPM" 2>/dev/null; then
    aspm_ok=1
  fi
fi
if [ "$aspm_ok" -ne 1 ]; then
  echo "ASPM policy could not be set to performance ($ASPM)" >&2
  exit 1
fi

if ! holder_running; then
  if [ ! -w "$DMA" ]; then
    echo "$DMA not writable — C-state lock impossible" >&2
    exit 1
  fi
  # Holder: own session (setsid), no terminal, survives the end of this
  # script. The line "# cpu_dma_holder" in the Python code is the tag
  # that the agent and pgrep look for.
  setsid nohup python3 -c "
import struct, time
f = open('$DMA', 'wb', buffering=0)
f.write(struct.pack('i', 0))
# $HOLDER_TAG
while True: time.sleep(3600)
" > /dev/null 2>&1 < /dev/null &
  sleep 1
  if ! holder_running; then
    echo "Holder process ($HOLDER_TAG) did not start" >&2
    exit 1
  fi
fi

echo "ASPM: $(cat "$ASPM") | holder running"
"""),
    f"{CONTROL_SCRIPT_DIR}/mc-set-min-free.sh": ("mc-set-min-free.sh", 0o755, r"""#!/bin/bash
# mc-set-min-free.sh <kbytes> — set the memory reserve (vm.min_free_kbytes).
#
# Why a wrapper instead of `sysctl -w vm.min_free_kbytes=*` directly in sudoers:
# a `*` in a sudoers rule also matches ACROSS
# word boundaries according to `man sudoers`. The rule would therefore also let through
#     sysctl -w vm.min_free_kbytes=65536 kernel.core_pattern=|/tmp/x
# — and that would be root. This wrapper is therefore the real
# argument boundary: EXACTLY one argument, digits only, only in the allowed range.
# Anything else ends with exit 2 before anything is executed.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). The limits are deliberately IDENTICAL
# to MIN_FREE_KBYTES_MIN/MAX in the agent and MIN_FREE_KBYTES_RANGE in the backend.
set -u

MIN=65536       # 64 MB — below that the kernel does nothing sensible any more
MAX=16777216    # 16 GB — more reserve makes the box unusable

if [ "$#" -ne 1 ]; then
  echo "rejected: exactly one argument expected (kbytes), got: $#" >&2
  exit 2
fi
VALUE="$1"
# Digits only, 5-8 places (65536 has 5, 16777216 has 8). No sign,
# no space, no equals sign, no second key.
case "$VALUE" in
  ''|*[!0-9]*) echo "rejected: '$VALUE' is not an integer" >&2; exit 2 ;;
esac
if [ "${#VALUE}" -gt 8 ] || [ "$VALUE" -lt "$MIN" ] || [ "$VALUE" -gt "$MAX" ]; then
  echo "rejected: $VALUE outside $MIN..$MAX" >&2
  exit 2
fi

SYSCTL=/usr/sbin/sysctl
[ -x "$SYSCTL" ] || SYSCTL=/sbin/sysctl

# Only for tests without root (sudo resets the environment, env_reset — in
# real operation this variable never arrives here).
if [ "${MC_DEVICE_DRY_RUN:-}" = "1" ]; then
  echo "DRY-RUN: $SYSCTL -w vm.min_free_kbytes=$VALUE"
  exit 0
fi
exec "$SYSCTL" -w "vm.min_free_kbytes=$VALUE"
"""),
    f"{CONTROL_SCRIPT_DIR}/mc-set-mtu.sh": ("mc-set-mtu.sh", 0o755, r"""#!/bin/bash
# mc-set-mtu.sh <interface> <mtu> — set the MTU of a network interface.
#
# Why a wrapper instead of `ip link set * mtu *` directly in sudoers: the two
# `*` match across word boundaries according to `man sudoers`, so the rule would also let through
#     ip link set eth0 down mtu 1500      (interface off)
#     ip link set eth0 netns 1 mtu 1500   (interface into another namespace)
# This wrapper is therefore the real argument boundary: EXACTLY
# two arguments, the interface only from the allowed character set AND present in
# /sys/class/net, the MTU only digits in the allowed range. Anything
# else ends with exit 2 before anything is executed.
#
# Installed by mc-node-agent.py (root:root 0755 in /usr/local/sbin,
# only with --install --allow-control). The limits are deliberately IDENTICAL
# to MTU_MIN/MAX in the agent and MTU_RANGE in the backend.
set -u

MIN=1500   # Ethernet standard — smaller only slows things down and breaks cluster traffic
MAX=9000   # jumbo frames

if [ "$#" -ne 2 ]; then
  echo "rejected: exactly two arguments expected (interface mtu), got: $#" >&2
  exit 2
fi
IFACE="$1"
MTU="$2"

# Interface name: Linux allows at most 15 characters (IFNAMSIZ-1). Allowed
# are only letters, digits, '-', '_' and '.' — no '/', no space,
# no option dash at the start (otherwise "-h" or similar would be read as an option).
case "$IFACE" in
  ''|-*|*[!A-Za-z0-9._-]*) echo "rejected: invalid interface name '$IFACE'" >&2; exit 2 ;;
esac
if [ "${#IFACE}" -gt 15 ] || [ "$IFACE" = "." ] || [ "$IFACE" = ".." ]; then
  echo "rejected: invalid interface name '$IFACE'" >&2
  exit 2
fi
if [ ! -e "/sys/class/net/$IFACE" ] && [ "${MC_DEVICE_DRY_RUN:-}" != "1" ]; then
  echo "rejected: interface '$IFACE' does not exist" >&2
  exit 2
fi

case "$MTU" in
  ''|*[!0-9]*) echo "rejected: '$MTU' is not an integer" >&2; exit 2 ;;
esac
if [ "${#MTU}" -gt 4 ] || [ "$MTU" -lt "$MIN" ] || [ "$MTU" -gt "$MAX" ]; then
  echo "rejected: MTU $MTU outside $MIN..$MAX" >&2
  exit 2
fi

IP=/usr/sbin/ip
[ -x "$IP" ] || IP=/sbin/ip
[ -x "$IP" ] || IP=/usr/bin/ip

# Only for tests without root (sudo resets the environment, env_reset — in
# real operation this variable never arrives here).
if [ "${MC_DEVICE_DRY_RUN:-}" = "1" ]; then
  echo "DRY-RUN: $IP link set dev $IFACE mtu $MTU"
  exit 0
fi
# `dev` explicit: so the name can never be read as a keyword (up/down/netns…)
# even if an interface were called that.
exec "$IP" link set dev "$IFACE" mtu "$MTU"
"""),
    str(CLOCK_CAP_UNIT_PATH): ("gb10-clock-cap.service", 0o644, r"""[Unit]
Description=GB10 GPU-Modus (gespeicherte Stufe setzen: boost/normal/eco/eco+)
After=nvidia-persistenced.service
Wants=nvidia-persistenced.service

[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/sbin/mc-gpu-mode.sh restore
ExecStop=/usr/bin/nvidia-smi -rgc

[Install]
WantedBy=multi-user.target
"""),
}
# <<< CONTROL_FILES


def install_control_scripts() -> None:
    """Copies the embedded control scripts root-owned to
    /usr/local/sbin (0755) and the clock-cap unit to /etc/systemd/system
    — only with --install --allow-control (review H3).

    Why root-owned and not writable by the service user: the
    scripts are in sudoers. Whoever can change them is root. Writing
    happens via a `.tmp` file in the same (root-owned) directory with
    O_EXCL|O_NOFOLLOW and is then renamed atomically — a half-written
    script can thus never run as root even briefly.

    The unit is only enabled (`enable`), not started: a clock change
    is a decision of the operator via MC, not a side effect of an
    installation. At the next system start it restores the saved
    level again.
    """
    if os.geteuid() != 0:
        log.error("Steuer-Skripte installieren braucht root.")
        raise SystemExit(1)
    unit_written = False
    for target, (name, mode, content) in CONTROL_FILES.items():
        path = Path(target)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        tmp = path.with_name(path.name + ".tmp")
        try:
            if tmp.is_symlink() or tmp.exists():
                tmp.unlink()
            _write_new_file_nofollow(tmp, content, mode)
            os.chown(tmp, 0, 0)
            os.replace(tmp, path)
        except OSError as e:
            tmp.unlink(missing_ok=True)
            log.error("Control script %s could not be installed: %s", path, e)
            raise SystemExit(1)
        if path == CLOCK_CAP_UNIT_PATH:
            unit_written = True
    log.info("Steuer-Skripte installiert (root:root): %s", ", ".join(CONTROL_FILES))
    if unit_written:
        try:
            subprocess.run(["systemctl", "daemon-reload"], check=True, timeout=SET_CMD_TIMEOUT_S)
            subprocess.run(
                ["systemctl", "enable", CLOCK_CAP_UNIT_PATH.name],
                check=True, timeout=SET_CMD_TIMEOUT_S,
            )
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
            # No abort: the scripts are there, only the boot restore
            # is missing — that is a hint, no reason to refuse control.
            log.warning("%s could not be enabled: %s", CLOCK_CAP_UNIT_PATH.name, e)


def install_systemd_unit(mc_url: str, run_as_user: str, allow_control: bool = False) -> None:
    if os.geteuid() != 0:
        log.error(
            "--install needs root (writes %s + calls systemctl). "
            "Please run again with sudo.",
            SYSTEMD_UNIT_PATH,
        )
        raise SystemExit(1)

    if not SYSTEM_TOKEN_PATH.exists():
        # A common two-step flow: `python3 mc-node-agent.py --pair CODE`
        # WITHOUT sudo first (saves to the user's own home), THEN
        # `sudo python3 mc-node-agent.py --install` to set up the service.
        # Without this, --install would only ever look under /etc and fail
        # even though a perfectly good token already exists.
        legacy_path = _user_token_path_for(run_as_user)
        if legacy_path.exists():
            log.info("Adopting token from %s to %s.", legacy_path, SYSTEM_TOKEN_PATH)
            SYSTEM_TOKEN_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            SYSTEM_TOKEN_PATH.write_text(legacy_path.read_text(encoding="utf-8"), encoding="utf-8")
            os.chmod(SYSTEM_TOKEN_PATH, 0o600)
        else:
            log.error(
                "No token under %s or %s — run --pair CODE first (or together with --install).",
                SYSTEM_TOKEN_PATH, legacy_path,
            )
            raise SystemExit(1)

    _chown_to_user(SYSTEM_TOKEN_PATH, run_as_user)
    _chown_to_user(SYSTEM_TOKEN_PATH.parent, run_as_user)

    script_path = Path(__file__).resolve()
    unit = render_unit(
        mc_url=mc_url,
        user=run_as_user,
        python=sys.executable,
        script=str(script_path),
        allow_control=allow_control,
    )
    SYSTEMD_UNIT_PATH.write_text(unit, encoding="utf-8")
    os.chmod(SYSTEMD_UNIT_PATH, 0o644)
    log.info("systemd-Unit geschrieben: %s", SYSTEMD_UNIT_PATH)

    subprocess.run(["systemctl", "daemon-reload"], check=True)
    subprocess.run(["systemctl", "enable", "mc-node-agent.service"], check=True)
    # `restart` instead of `enable --now`: if the service is already running (repeated
    # installation, e.g. to switch --allow-control on or off), `--now`
    # would NOT restart it — the changed unit (NoNewPrivileges,
    # memory limit) would stay ineffective until the next restart. restart
    # starts a stopped service just like `start`.
    subprocess.run(["systemctl", "restart", "mc-node-agent.service"], check=True)
    log.info("mc-node-agent.service aktiviert + (neu) gestartet (User=%s).", run_as_user)


# ── Heartbeat loop ────────────────────────────────────────────────────────────


def run_loop(mc_url: str, token: str) -> None:
    """Runs forever. Every exception is caught here — a missed heartbeat is
    always preferable to a dead process (systemd's Restart=always is only a
    second line of defense, not the plan).

    Model-inventory scan (Nachtrag 30.08.2026, hardened per review finding
    #7): runs at startup and then every INVENTORY_SCAN_EVERY_N_HEARTBEATS-th
    successful heartbeat (~10min at the 15s interval). Only attached to the
    heartbeat body when its fingerprint changed since the last time it was
    actually SENT SUCCESSFULLY — `last_sent_fingerprint` is only updated
    after send_heartbeat returns without raising, never before. `cached_scan`
    holds the current scan window's result across retries: if a send fails
    (network hiccup), the next attempt reuses the same scan instead of
    re-walking the filesystem, and only clears once that window's heartbeat
    actually went through.

    GPU polling (memory diet round, point #5, 30.08.2026) follows the
    exact same "cache across retries, only advance on success" shape: a
    fresh nvidia-smi read is due at startup and then every
    GPU_POLL_EVERY_N_HEARTBEATS-th successful heartbeat; a failed send
    reuses the same cached GPU reading on retry rather than forking a new
    nvidia-smi process for nothing.

    Device control (2026-09-01, docs/plans/2026-09-01-geraete-steuerung-
    vertrag.md): every round puts the actual state into the heartbeat and then applies
    the `desired_state` from the response — only what deviates. The
    reconciliation runs on EVERY round, so a setting also survives
    a restart of the box by itself. A response without `desired_state`
    (old backend) simply means: do nothing. After a successful
    set, the cached measurements are invalidated immediately,
    so that the next round reports the real new state and
    does not issue the same command again.
    """
    backoff = HEARTBEAT_INTERVAL_S
    inventory_paths = default_inventory_paths()
    heartbeat_count = 0
    last_sent_fingerprint: str | None = None
    cached_scan: tuple[str, list[dict]] | None = None
    scan_due = True  # scan once, unconditionally, at startup
    cached_gpu: dict | None = None
    cached_gpu_device: dict | None = None
    cached_oom_guard: str | None = None
    gpu_poll_due = True  # poll once, unconditionally, at startup
    apply_status: dict = {"applied_at": None, "last_error": None}
    tracker = _ApplyTracker()
    # Positive list from the last target (ADR-096 §3.2). Applies from the NEXT
    # round: the target only arrives with the response to this heartbeat.
    watch: list[dict] = []
    watch_errors_logged: list[str] = []

    while True:
        try:
            if gpu_poll_due:
                smi_stdout = _run_nvidia_smi()
                cached_gpu = parse_nvidia_smi(smi_stdout)
                cached_gpu_device = parse_nvidia_smi_device(smi_stdout)
                cached_oom_guard = read_oom_guard()
                gpu_poll_due = False

            telemetry = collect_telemetry(gpu_fields=cached_gpu)

            try:
                device_state = collect_device_state(
                    gpu_fields=cached_gpu_device,
                    oom_guard=cached_oom_guard,
                    apply_status=apply_status,
                )
            except Exception as e:  # noqa: BLE001 — a broken actual state
                # must never drag the heartbeat down (see module docstring).
                log.warning("Device state not readable (%s) — heartbeat goes out without it", e)
                device_state = None

            if device_state is not None and watch:
                try:
                    device_state.update(collect_anchors(watch))
                except Exception as e:  # noqa: BLE001 — anchors are an extra;
                    # without them the heartbeat still goes out, MC shows "unknown".
                    log.warning("Anchors not readable (%s) — heartbeat goes out without them", e)

            if scan_due and cached_scan is None:
                try:
                    entries = scan_model_inventory(inventory_paths)
                    cached_scan = (inventory_hash(entries), entries)
                except Exception as e:  # noqa: BLE001 — a broken scan must
                    # never take the heartbeat with it.
                    log.warning("Inventory scan failed (%s) — heartbeat goes out without inventory", e)
                    cached_scan = (last_sent_fingerprint, [])  # treat as "unchanged", still resolves this window

            inventory_to_send: list[dict] | None = None
            if cached_scan is not None and cached_scan[0] != last_sent_fingerprint:
                inventory_to_send = cached_scan[1]

            response = send_heartbeat(
                mc_url, token, telemetry,
                inventory=inventory_to_send,
                device_state=device_state,
            )

            new_watch, watch_errors = parse_watch((response or {}).get("desired_state"))
            if watch_errors != watch_errors_logged:
                # Log only on change — otherwise the same line sits in the journal every 15 s.
                for err in watch_errors:
                    log.warning("Desired state: %s", err)
                watch_errors_logged = watch_errors
            watch = new_watch

            if device_state is not None:
                desired = (response or {}).get("desired_state")
                if isinstance(desired, dict) and desired:
                    try:
                        # Start of round with the FRESH actual state: which fields
                        # still deviate? From that the tracker learns whether a
                        # set command of the last round took effect (M1).
                        pending = {
                            field: " ".join(argv)
                            for field, argv in plan_desired_state(desired, device_state)[0]
                        }
                        tracker.begin_round(pending)
                        changed, errors = apply_desired_state(desired, device_state, tracker)
                    except Exception as e:  # noqa: BLE001 — NIE crashen
                        changed, errors = False, [f"Setzen abgebrochen: {e}"]
                    if errors:
                        for err in errors:
                            log.warning("Desired state: %s", err)
                        apply_status["last_error"] = "; ".join(errors)[:500]
                    else:
                        apply_status["last_error"] = None
                    if changed:
                        apply_status["applied_at"] = datetime.now(timezone.utc).isoformat()
                        # Discard the cache: otherwise the
                        # next round would compare against the old actual state and
                        # set the same value again.
                        gpu_poll_due = True
                else:
                    # Review M2: MC has deleted the target (or never set it)
                    # — an old error must then not stay stuck as a red light.
                    # There is nothing left that could fail.
                    if apply_status["last_error"] is not None:
                        log.info("No desired state anymore — last error reset.")
                    apply_status["last_error"] = None
                    tracker.reset()

            if cached_scan is not None:
                last_sent_fingerprint = cached_scan[0]
                cached_scan = None
                scan_due = False

            heartbeat_count += 1
            if heartbeat_count % INVENTORY_SCAN_EVERY_N_HEARTBEATS == 0:
                scan_due = True
            if heartbeat_count % GPU_POLL_EVERY_N_HEARTBEATS == 0:
                gpu_poll_due = True

            backoff = HEARTBEAT_INTERVAL_S
            time.sleep(HEARTBEAT_INTERVAL_S)
        except KeyboardInterrupt:
            log.info("Beendet (Ctrl+C).")
            return
        except Exception as e:  # noqa: BLE001 — intentional: NEVER crash (see module docstring)
            log.warning("Heartbeat failed (%s) — next attempt in %ss", e, backoff)
            time.sleep(backoff)
            backoff = min(backoff * 2, MAX_BACKOFF_S)


# ── CLI (manual sys.argv parsing — no argparse, see memory diet note) ──────

_USAGE = """usage: mc-node-agent.py [-h] [--mc-url URL] [--pair CODE] [--install]
                        [--allow-control] [--user USER]

Mission Control Node Agent — push telemetry (Fleet & Recipes v2, Phase 1).

    --mc-url URL   Mission Control base URL, e.g. https://mc.tailnet-name.ts.net
                 (oder Env MC_URL)
    --pair CODE    Redeem pairing code (from POST /api/v1/nodes/pairing-codes)
                                  and save the token
    --install      Install as a systemd service — needs sudo/root.
                                  Without --allow-control it withdraws an earlier unlock
                                  (deletes /etc/sudoers.d/mc-node-agent).
  --allow-control
                                  Unlock control: copies the control scripts root-owned
                                  to /usr/local/sbin and writes /etc/sudoers.d/mc-node-agent
                                  with EXACTLY the five MC actions (GPU mode, min_free_kbytes,
                                  earlyoom, latency-tune, MTU) and nothing else. Without this
                                  switch the agent only reports and never sets anything.
                                  Needs sudo/root.
    --user USER    systemd User= for --install (default: $SUDO_USER, otherwise the
                                  current user)
    -h, --help     Show this help
"""


class _Args:
    __slots__ = ("mc_url", "pair", "install", "allow_control", "user")

    def __init__(self) -> None:
        self.mc_url: str | None = os.environ.get("MC_URL")
        self.pair: str | None = None
        self.install: bool = False
        # Default is OFF: control is a deliberate decision of the
        # operator, not a side effect of an installation.
        self.allow_control: bool = False
        self.user: str | None = None


def _arg_error(msg: str) -> "None":
    print(f"mc-node-agent.py: error: {msg}", file=sys.stderr)
    print(_USAGE, file=sys.stderr)
    raise SystemExit(2)


def parse_args(argv: list[str] | None = None) -> _Args:
    """Manual parser for this agent's 5 flags — only the space-separated
    `--flag value` form is supported (matches every call site in this repo;
    `--flag=value` is not implemented, kept out on purpose for simplicity)."""
    argv = sys.argv[1:] if argv is None else argv
    args = _Args()
    i = 0
    while i < len(argv):
        arg = argv[i]
        if arg in ("-h", "--help"):
            print(_USAGE)
            raise SystemExit(0)
        elif arg == "--mc-url":
            i += 1
            if i >= len(argv):
                _arg_error("--mc-url braucht einen Wert")
            args.mc_url = argv[i]
        elif arg == "--pair":
            i += 1
            if i >= len(argv):
                _arg_error("--pair braucht einen Wert (den Code)")
            args.pair = argv[i]
        elif arg == "--install":
            args.install = True
        elif arg == "--allow-control":
            args.allow_control = True
        elif arg == "--user":
            i += 1
            if i >= len(argv):
                _arg_error("--user braucht einen Wert")
            args.user = argv[i]
        else:
            _arg_error(f"Unbekannte Option: {arg}")
        i += 1
    return args


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)

    if not args.mc_url:
        log.error("--mc-url fehlt (oder Env MC_URL setzen).")
        return 1
    mc_url = args.mc_url.rstrip("/")

    if args.pair:
        try:
            token = pair(mc_url, args.pair)
        except Exception as e:
            log.error("Pairing fehlgeschlagen: %s", e)
            return 1
        saved_path = save_token(token)
        log.info("Pairing erfolgreich — Token gespeichert unter %s", saved_path)
    else:
        token = load_token()

    if args.install or args.allow_control:
        run_as_user = args.user or _default_install_user()
        if args.install:
            try:
                install_systemd_unit(mc_url, run_as_user, allow_control=args.allow_control)
            except subprocess.CalledProcessError as e:
                log.error("systemctl call failed: %s", e)
                return 1
        # Deliberately AFTER the service: if the sudoers rule fails, the
        # agent still runs and keeps reporting — it just cannot set anything.
        # The other way round a failed rule would be a total outage.
        if args.allow_control:
            try:
                # First the scripts (root-owned), then the rule that allows
                # them — a rule for a still-missing script would be
                # harmless, but the agent would report errors until then.
                install_control_scripts()
                install_sudoers(run_as_user)
            except SystemExit:
                # Review M3: control could not be unlocked.
                # The unit is already on "control mode"
                # (NoNewPrivileges=no, 96 MB). That loosening without the
                # sudoers rule would be loosening without benefit — so back
                # to the strict report unit, and honestly end with exit 1.
                remove_sudoers()
                if args.install:
                    log.error(
                        "Control NOT unlocked — service is reset to plain "
                        "report mode."
                    )
                    try:
                        install_systemd_unit(mc_url, run_as_user, allow_control=False)
                    except subprocess.CalledProcessError as e:
                        log.error("systemctl call failed during reset: %s", e)
                return 1
        else:
            # Review M3: the way back. `--install` without the flag takes back an
            # earlier unlock — otherwise there would be no
            # way back except manual work in /etc/sudoers.d.
            if args.install:
                remove_sudoers()
            log.info(
                "Control NOT unlocked (default). The agent reports the "
                "device state but sets nothing. To unlock: run again with "
                "--install --allow-control."
            )
        return 0

    if not token:
        log.error("No token — either give --pair CODE, set MC_NODE_TOKEN, or pair beforehand.")
        return 1

    log.info("mc-node-agent v%s starting, target=%s", AGENT_VERSION, mc_url)
    run_loop(mc_url, token)
    return 0


if __name__ == "__main__":
    sys.exit(main())
