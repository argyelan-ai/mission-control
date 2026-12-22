#!/usr/bin/env python3
"""hermes-bridge.py — host-side bridge for Hermes Worker (Phase 24).

Pattern source: scripts/free-code-bridge.py
Diverges in: binds 127.0.0.1 only (per Phase 24 L-C decision); spawns long-lived
tmux 'hermes-worker' session running the Hermes binary in a watchdog loop via
entrypoint.sh.

Endpoints:
  GET  /health      -> {"status","session","tmux_running","agent_env_present",
                        "driver","chat_daemon_running"}
  POST /start       -> spawn tmux session (or the ACP chat daemon) if not running
  POST /chat/<op>   -> prompt|cancel|config|state|new_session|queue_clear|
                       withdraw|delivery against the ACP chat daemon
                       (HERMES_DRIVER=acp only; see scripts/hermes_acp_chat.py)

Auto-loaded by ~/Library/LaunchAgents/com.mc.hermes-bridge.plist at login.
"""
from __future__ import annotations

import http.server
import json
import logging
import os
import re
import shutil
import signal
import subprocess as _sp
import sys
import threading
import time
from pathlib import Path

# CTX-01 follow-up part 2 (2026-08-10): scripts/context_detect.py lives in the
# same directory as this script. Python only adds the running
# script's directory to sys.path automatically if this script runs directly
# as __main__ (launchd, see docker/hermes/com.mc.hermes-bridge.plist)
# — NOT if it is loaded via importlib.util.spec_from_file_location
# (backend/tests/test_hermes_bridge*.py do exactly that). Prepending it explicitly
# makes the import robust in BOTH cases.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import context_detect  # noqa: E402
import hermes_acp_chat  # noqa: E402
import harness_rules  # noqa: E402

# Ports: 18792 = free-code-bridge, 18793 = bridge-WS, 18794 = hermes-bridge
PORT = 18794
HOST = "127.0.0.1"  # L-C: localhost only, no public bind
HOME_DIR = Path(os.environ.get("HOME_HOST", str(Path.home())))
HERMES_BIN = str(HOME_DIR / ".local/bin/hermes")
WORKSPACE = HOME_DIR / ".mc/agents/hermes"
ENV_FILE = WORKSPACE / "agent.env"
SESSION = "hermes-worker"
ENTRYPOINT = WORKSPACE / "entrypoint.sh"
# Where sync-config renders this agent's CARD.md / SOUL.md
# (``<workspace_path>/claude-config``, workspace_path = ~/.mc/workspaces/hermes,
# agent_bootstrap.bootstrap_hermes_agent). hermes never reads that folder:
# refresh_rules_file() copies the card into the cwd hermes runs in.
RULES_DIR = Path(
    os.environ.get("HERMES_RULES_DIR")
    or str(HOME_DIR / ".mc/workspaces/hermes/claude-config")
)
# W5 (2026-09-13): per-agent context file instead of the shared /tmp/mc-context.env.
# Hermes writes the context via its own `mc` CLI (ack/recover write
# TASK_ID/BOARD_ID/X_DISPATCH_ATTEMPT_ID, mc_cli/commands.py) — without its own
# path they landed in the SHARED /tmp file and "last writer wins" bled
# onto foreign cards (evidence 2026-09-13: Hermes' TASK_ID=4c9bb492 on
# foreign cards). The CLI reads MC_CONTEXT_ENV_PATH (mc_cli/config.py:
# context_env_path); without the variable the legacy /tmp path applies.
# load_env_from_file injects the default into EVERY subprocess env
# (entrypoint spawn, tmux commands), an explicitly set variable wins.
MC_CONTEXT_ENV_PATH = os.environ.get("MC_CONTEXT_ENV_PATH") or str(WORKSPACE / "mc-context.env")

TMUX_BIN = shutil.which("tmux") or "/opt/homebrew/bin/tmux"
# entrypoint.sh's own stdout/stderr — including the hermes-config-patch.py
# WARN line on a failed config.yaml sync — used to be sent to DEVNULL, so a
# silently-failing sync was invisible until someone stumbled on the stale
# model live (Task #25, 2026-08-08/09). Append into the SAME file launchd
# already points the bridge's own StandardErrorPath at (see
# com.mc.hermes-bridge.plist), so there is exactly one place to check.
ENTRYPOINT_LOG = WORKSPACE / "logs" / "launchd.err"

# Phase 25-06: Dispatch poll loop — pulls active tasks from MC backend and
# delivers them as prompts into the Hermes tmux session. See plan 25-06.
DISPATCH_POLL_INTERVAL = int(os.environ.get("HERMES_DISPATCH_POLL_INTERVAL", "5"))
_last_dispatched_task_id: str | None = None  # Idempotency cache (module-scoped)
# Bug fix (W2 bridge parity, 2026-07): dedup MUST key on (task_id, attempt_id),
# not task_id alone — mirrors grok-bridge.py's _last_dispatched_attempt_id and
# poll.sh's attempt-id dedup guard. Every re-dispatch of the SAME task_id (e.g.
# a review_rejection redispatch, "auch bei new_task" per poll.sh) carries a
# fresh dispatch_attempt_id; task_id-only dedup silently swallowed that
# redispatch forever because _last_dispatched_task_id is only cleared on
# idle/cancelled/stopped, not on same-task revision.
_last_dispatched_attempt_id: str | None = None

# Bauplan Lauf 2 Nacharbeit H2 (21.09.2026, Pruefbericht scratchpad/run2/
# 07-pruefbericht.md): the task_id of the turn CURRENTLY in flight, distinct
# from _last_dispatched_task_id above. _last_dispatched_task_id is only
# assigned AFTER deliver_prompt(prompt, wait=True) returns — but that call
# blocks for the whole turn, so while a turn is running it still names the
# PREVIOUS task (or None, right after a restart). The heartbeat's task_id
# field is what agents.py Fix 3b uses to verify a turn is genuinely running
# for THIS task (sabotage guard); the wrong (previous) task_id there could
# hold a foreign/stale card's status hostage. Set right before
# daemon.prompt()/deliver_prompt(wait=True) is called for a task, cleared as
# soon as that call returns (dispatch_poll_loop) AND self-healed in
# _heartbeat_body() whenever busy() itself says False — belt and suspenders
# against the dispatch thread crashing between prompt() returning and its
# own clear.
_turn_task_id: str | None = None

# Shutdown coordination (13.09.2026 incident): the dispatcher thread must stop
# offering NEW dispatches before the process actually exits. Without this, a
# SIGTERM arriving while dispatch_poll_loop() is asleep (or mid-poll) races
# the interpreter's teardown of daemon threads — the old process dispatched a
# task 9ms after logging "received SIGTERM" because nothing ever told the
# thread to stop. `_shutdown_event` is checked at the top of every loop tick,
# used to interrupt the poll-interval sleep instantly, and re-checked right
# before the dispatch call (the actual race window: after a poll response
# already offered a task, before it gets pasted in). `_dispatcher_thread` lets
# the SIGTERM handler join it with a bound — see DISPATCHER_SHUTDOWN_TIMEOUT.
# Scope, deliberately: this gate only covers the task-dispatch paste. The same
# loop tick's `deliver_prompt(comments_prompt)` and `deliver_messages(...)`
# calls stay ungated — comments are already ACK'd server-side at poll time
# regardless of delivery, and messages are only ACK'd after a successful
# pane-quiet verify, so neither can produce the redeliverable/duplicate state
# a bare task-dispatch race would.
_shutdown_event = threading.Event()
_dispatcher_thread: "threading.Thread | None" = None
# Upper bound for how long SIGTERM waits for the dispatcher thread to stop.
# Sized to comfortably cover the poll loop's own network timeout (urlopen
# timeout=10s below) plus margin — NOT to cover an already-in-flight
# deliver_prompt(wait=True), which can legitimately block for up to
# DISPATCH_TURN_TIMEOUT (3600s) waiting out a running turn. That turn was
# dispatched BEFORE the shutdown signal, so it is not the race this guards
# against; forcing SIGTERM to wait minutes for it would trade one incident
# for a slow-shutdown one. If the thread is still alive after this timeout,
# the handler logs a warning and exits anyway — the daemon thread dies with
# the process, same as today's behavior for any thread still busy at exit.
DISPATCHER_SHUTDOWN_TIMEOUT = float(os.environ.get("HERMES_DISPATCHER_SHUTDOWN_TIMEOUT", "15"))

# ── Interaction Model 2.0 (comm_v2): Turn-Grenzen-Gate fuer Thread-Messages ──
# Twin of docker/shared/poll.sh's build_acked_seq_param/queue_or_deliver/
# msg_gate_open/flush_msg_queue/_record_ack/deliver_messages. Backend is
# UNCHANGED — /me/poll only returns `new_messages` for comm_v2=true agents;
# the key being absent means byte-identical legacy behavior (no new codepath
# is ever entered for non-pilot agents).
MSG_QUIET_SECONDS = float(os.environ.get("HERMES_MSG_QUIET_SECONDS", "10"))
MSG_QUEUE_DIR = WORKSPACE / "logs" / "msg-queue"
MSG_ACK_DIR = WORKSPACE / "logs" / "msg-acked"

# W2.1 nudge+pull (ADR-071, port of poll.sh's deliver_messages_nudge /
# grok-bridge.py): in nudge mode the bridge pastes only a short 📬 wake-up
# line at the turn gate; the agent pulls content itself via `mc inbox` and
# the SERVER-side ack from that call advances the cursor — the bridge never
# acks locally. Default stays "paste" (byte-identical behavior) until the
# per-agent live gate has passed.
MSG_DELIVERY_MODE = (os.environ.get("MSG_DELIVERY_MODE", "paste").strip() or "paste")
NUDGE_REMIND_SECONDS = float(os.environ.get("NUDGE_REMIND_SECONDS", "600"))
NUDGE_STATE_FILE = WORKSPACE / "logs" / "msg-nudge-state"
# Pane-diff state for the quiet-heuristic gate (hermes HAS a tmux pane, unlike
# a hypothetical headless bridge — so we reuse the grok-bridge pane-quiet
# pattern here rather than falling back to the weaker dispatch-only gate the
# spec allows when no pane is capturable).
_msg_pane_state: dict = {"pane": None, "last_change_ts": 0.0}

# Review fix (2026-07-21, live-confirmed): the TUI can render VOLATILE status
# text (a ticking timer, token/context counter, spinner frame) that changes
# every second even while the agent is genuinely idle between tasks. Compared
# raw, that made the pane look "changed" on every poll — the quiet clock
# never reached MSG_QUIET_SECONDS, the gate never opened, and comm_v2
# messages hung forever (not just delayed past the 600s reminder — the
# reminder paste ALSO requires the gate open). Concrete trigger: hermes'
# Qwen3.6-27B-FP8 status line, e.g.
#   "⚕ Qwen3.6-27B-FP8 │ 31.1K/262.1K │ … │ 5h │ ⏲ 18m 58s │ ✓ 2h 10m │ ⚠ YOLO"
# Fix: strip known-volatile SUBSTRINGS (not whole lines — a line staying
# structurally identical while only its timer ticks must still compare equal,
# but genuine new content in that same line must still be seen) before the
# quiet-clock comparison. Extendable via MSG_QUIET_VOLATILE_PATTERNS (newline-
# separated extra regexes, appended to the defaults below).
_VOLATILE_PATTERN_SOURCES = [
    r"\d+h(?:\s*\d+m)?",                # 5h, 5h 30m
    r"\d+m\s*\d+s",                     # 18m 58s
    r"\d+(?:\.\d+)?K/\d+(?:\.\d+)?K",   # 31.1K/262.1K (token/context counter)
    r"\d+%",                            # 42% (progress display)
    r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏]",                    # braille spinner frames
    r"[✻✽·✢]",                          # asterisk-rotation spinner frames
    r"[⏲⏳]",                            # timer/hourglass icons
]
_extra_volatile = os.environ.get("MSG_QUIET_VOLATILE_PATTERNS", "")
if _extra_volatile.strip():
    _VOLATILE_PATTERN_SOURCES.extend(
        p for p in _extra_volatile.splitlines() if p.strip()
    )
_VOLATILE_RE = re.compile("|".join(f"(?:{p})" for p in _VOLATILE_PATTERN_SOURCES))


def _normalize_volatile(pane: str) -> str:
    """Replace volatile substrings (timers, token counters, spinner frames,
    percentages) with a fixed placeholder so a status line that only ticks
    those values compares equal to itself across polls. Genuine new content
    elsewhere in the line/pane still differs and still resets the clock."""
    return _VOLATILE_RE.sub("•", pane)

# Session-reset on GENUINE task switch (ADR-068 addendum, twin of grok-bridge).
# Dispatch semantics (dispatch.py:8-18) promise a fresh context per NEW task —
# without a reset the paste model accumulates every task into one conversation
# (observed live 2026-07-12: 30% context fill from prior tasks). hermes-agent
# gates bare /new behind a destructive-command confirm modal; the inline skip
# token `now` (cli.py _split_destructive_skip) bypasses it non-interactively.
RESET_COMMAND = os.environ.get("HERMES_RESET_COMMAND", "/new now")
# Last dispatched task id, persisted to DISK so a bridge restart cannot erase
# switch detection (_last_dispatched_task_id above resets on restart).
LAST_TASK_FILE = WORKSPACE / "logs" / "last-task-id"
# How long the TUI needs to rotate sessions before the next paste is safe.
RESET_SETTLE_SECONDS = float(os.environ.get("HERMES_RESET_SETTLE_SECONDS", "3"))

# ── Chat over ACP (HERMES_DRIVER=acp, docs/specs/chat-over-acp.md) ───────────
# Under this driver the bridge holds ONE long-lived `hermes acp` session
# instead of a tmux TUI: the Sessions chat becomes Hermes' only interface, and
# task dispatch travels the SAME session so the operator sees the work. With
# the variable unset every path below is the untouched native one.
#
# How long a dispatched turn may run before the loop stops waiting for it. The
# wait is what keeps one task per turn; on timeout the next poll simply finds
# the daemon busy and re-offers the task.
DISPATCH_TURN_TIMEOUT = float(os.environ.get("HERMES_DISPATCH_TURN_TIMEOUT", "3600"))
_chat_daemon_instance: "hermes_acp_chat.ChatDaemon | None" = None
_chat_daemon_lock = threading.Lock()

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("hermes-bridge")


def load_env_from_file(env_path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines from agent.env, strip quotes, skip comments/blanks.

    Returns os.environ.copy() merged with file contents and HOME forced to HOME_DIR.

    W5 (2026-09-13): MC_CONTEXT_ENV_PATH defaults to this agent's own context
    file, set BEFORE agent.env is merged — an explicit value from the bridge
    env or an agent.env assignment below wins over the default.
    """
    env = os.environ.copy()
    env["HOME"] = str(HOME_DIR)
    env.setdefault("MC_CONTEXT_ENV_PATH", MC_CONTEXT_ENV_PATH)
    if not env_path.exists():
        return env
    with env_path.open() as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = _unquote_env_value(v)
    return env


def _unquote_env_value(raw: str) -> str:
    """Exact inverse of the backend's _format_env_file single-quote escaping.

    A naive .strip("'") leaves '"'"' sequences intact; kept in sync with
    backend/app/services/agent_bootstrap._unquote_env_value so a token that was
    written escaped is read back byte-identical (see the 13 KB token bug).
    entrypoint.sh re-sources agent.env anyway, but this keeps the pass-through
    env correct on its own.
    """
    raw = raw.strip()
    if len(raw) >= 2 and raw[0] == "'" and raw[-1] == "'":
        return raw[1:-1].replace("'\"'\"'", "'")
    return raw.strip("'\"")


def driver_is_acp() -> bool:
    """True when this bridge drives Hermes over ACP instead of the tmux TUI."""
    return hermes_acp_chat.is_acp()


def chat_daemon() -> "hermes_acp_chat.ChatDaemon":
    """The process-wide ACP chat daemon (built lazily, never started here).

    The session factory re-reads agent.env on every start, so a restart picks
    up a rotated MC_AGENT_TOKEN — the same reason entrypoint.sh re-sources the
    file inside its watchdog loop (live incident 2026-07-12).
    """
    global _chat_daemon_instance
    with _chat_daemon_lock:
        if _chat_daemon_instance is None:
            _chat_daemon_instance = hermes_acp_chat.ChatDaemon(_build_chat_session)
        return _chat_daemon_instance


# ── ~/.hermes/config.yaml sync (runtime model + window) ─────────────────────
# Hermes takes its model AND its context window from config.yaml, never from
# OPENAI_MODEL (deliberately ignored by Hermes). scripts/hermes-config-patch.py
# copies MC's runtime binding from agent.env into it — but only entrypoint.sh
# ran it, and the ACP driver never runs entrypoint.sh (start_hermes_session
# returns chat_daemon().start() first). Live 22.10.2026: config.yaml still
# said GLM a day after the runtime switched to DeepSeek, Hermes guessed GLM's
# 202,752-token window, and its chat ring showed 9 % instead of 2 %.
# So the ACP path patches before EVERY daemon start (boot, /start, /restart —
# all go through the session factory below). The native path keeps its patch
# in entrypoint.sh, which runs before tmux starts Hermes.
CONFIG_PATCH_SCRIPT = Path(__file__).resolve().parent / "hermes-config-patch.py"
CONFIG_PATCH_TIMEOUT = float(os.environ.get("HERMES_CONFIG_PATCH_TIMEOUT", "30"))


def _config_patch_python() -> str:
    """Same interpreter rule as entrypoint.sh: the backend venv (known to have
    PyYAML/ruamel), else whatever runs this bridge. launchd starts the bridge
    with /usr/bin/python3, which usually has neither."""
    repo = Path(os.environ.get("MC_REPO_PATH") or CONFIG_PATCH_SCRIPT.parent.parent)
    venv = repo / "backend" / ".venv" / "bin" / "python3"
    return str(venv) if venv.is_file() and os.access(venv, os.X_OK) else sys.executable


def sync_hermes_config(env: dict[str, str]) -> bool:
    """Run hermes-config-patch.py with agent.env's values. Never raises.

    ``env`` is the agent.env-merged environment (``load_env_from_file``):
    OPENAI_BASE_URL / OPENAI_MODEL / MC_CONTEXT_WINDOW in it become
    model.base_url / model.default / model.context_length.

    A failure is LOUD (log.error with rc + the patcher's own output) but
    never stops the chat: a Hermes on yesterday's config still answers,
    a Hermes that never starts does not. Returns True when the patch ran
    clean.
    """
    if not CONFIG_PATCH_SCRIPT.is_file():
        log.error(
            "hermes config sync SKIPPED: %s missing — ~/.hermes/config.yaml keeps "
            "its old model/window", CONFIG_PATCH_SCRIPT,
        )
        return False
    python = _config_patch_python()
    try:
        result = _sp.run(
            [python, str(CONFIG_PATCH_SCRIPT)],
            env=env,
            capture_output=True,
            text=True,
            timeout=CONFIG_PATCH_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 — must not stop the chat
        log.error(
            "hermes config sync FAILED (%s: %s, interpreter %s) — Hermes starts "
            "on its old model/window", type(exc).__name__, exc, python,
        )
        return False
    output = " | ".join(
        line.strip() for line in f"{result.stdout}\n{result.stderr}".splitlines() if line.strip()
    )[-2000:]
    if result.returncode != 0:
        log.error(
            "hermes config sync FAILED rc=%s (interpreter %s): %s — Hermes starts "
            "on its old model/window", result.returncode, python, output or "(no output)",
        )
        return False
    log.info("hermes config sync ok: %s", output or "(no output)")
    return True


def _build_chat_session():
    env = load_env_from_file(ENV_FILE)
    # BEFORE the `hermes acp` child exists: Hermes reads config.yaml once at
    # agent init. Every start AND restart builds its session here, so a
    # runtime switch (agent.env rewritten -> bridge reload) lands too.
    # NOTE: ChatDaemon calls this factory while holding its _lock, so the
    # patch delays the chat start AND blocks state()/busy readers for as
    # long as it runs. Normally well under a second (one small YAML file);
    # CONFIG_PATCH_TIMEOUT (30 s) caps the worst case — keep it short.
    sync_hermes_config(env)
    return hermes_acp_chat.build_session(
        workspace=WORKSPACE,
        hermes_bin=HERMES_BIN,
        env=env,
        cwd=str(hermes_cwd()),
        root=hermes_acp_chat.repo_root(__file__),
        prepare=refresh_rules_file,
    )


def hermes_cwd() -> Path:
    """The working directory of every hermes process (native TUI and ACP):
    the browsable task workspace. hermes discovers its context file here."""
    return Path(hermes_acp_chat.default_cwd(HOME_DIR))


_rules_scanner_cache: list = []


def _rules_scanner():
    if not _rules_scanner_cache:
        _rules_scanner_cache.append(harness_rules.hermes_context_scanner(HERMES_BIN))
    return _rules_scanner_cache[0]


def refresh_rules_file() -> str:
    """Put MC's rules (CARD.md, else SOUL.md) where hermes loads them.

    hermes has no system-prompt flag; it loads the first of `.hermes.md` /
    `AGENTS.md` / `CLAUDE.md` / `.cursorrules` from its cwd into the system
    prompt (`.hermes.md` first). The file is MC-managed (marker line) and
    never written over a file MC did not write; `$HERMES_HOME/SOUL.md` (the
    operator's hermes persona) is never touched. A text hermes' own context
    scan would block is not written (see harness_rules.hermes_context_scanner).

    Called before every process start (native entrypoint, ACP client spawn)
    and before every task dispatch — the native `/new now` rebuilds the
    system prompt on the next turn, so a task switch picks up a fresh card.
    Never raises: a missing card must not stop hermes.
    """
    try:
        status = harness_rules.write_managed_rules(
            hermes_cwd(), RULES_DIR, scan=_rules_scanner(),
        )
    except Exception as e:  # noqa: BLE001
        log.warning("refresh_rules_file failed: %s", e)
        return f"error: {e}"
    log.info("hermes rules file (%s): %s", harness_rules.HERMES_RULES_NAME, status)
    return status


def is_session_running() -> bool:
    r = _sp.run([TMUX_BIN, "has-session", "-t", SESSION], capture_output=True)
    return r.returncode == 0


def capture_pane() -> str:
    """Return the visible pane text of the hermes tmux session (empty on failure).

    Used by the comm_v2 message-gate (pane-quiet heuristic) and its verify step.
    """
    r = _sp.run([TMUX_BIN, "capture-pane", "-p", "-t", SESSION], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def agent_running() -> bool:
    """Is there anything to talk TO? tmux session on the native path, the ACP
    chat daemon under HERMES_DRIVER=acp — the gates below care about that
    question, not about tmux specifically."""
    if driver_is_acp():
        return chat_daemon().running
    return is_session_running()


def deliver_prompt(text: str, *, wait: bool = False) -> bool:
    """Put ONE piece of text in front of Hermes and answer honestly whether it
    arrived.

    Native: blind `send-keys` (no ack exists — callers verify via the pane).
    ACP: the daemon's own answer IS the ack; `busy` means the turn is taken and
    the caller must retry, never that the text was delivered. `wait` blocks
    until the turn ends, so the dispatch loop offers exactly one task per turn.

    A running turn is never knocked on: every refused `prompt` lands as a red
    `busy` card in the operator's chat (the daemon reports it there, by
    design — that is what the composer needs). Live 13.09.2026 the poll loop
    produced six of them during ONE chat reply. So: busy + `wait` → wait for
    the turn to end first; busy without `wait` (or still busy after the wait)
    → not delivered, the caller retries next poll.
    """
    if not driver_is_acp():
        _send_to_tmux(text)
        return True
    daemon = chat_daemon()
    if daemon.busy():
        if not wait:
            log.info("deliver_prompt: a turn is running — not offering now")
            return False
        # Bounded twice over: this wait, and the daemon's own prompt timeout
        # (acp_chat prompt_timeout) after which the turn ends with an error
        # card and the idle flag opens — a hung child cannot hold this
        # forever. A timeout here is loud on purpose: silence would turn
        # "noisy" into "stuck", which is the worse failure.
        if not daemon.wait_idle(DISPATCH_TURN_TIMEOUT):
            log.warning(
                "deliver_prompt: turn still running after %ss — task stays on "
                "the board, retry next poll",
                DISPATCH_TURN_TIMEOUT,
            )
            return False
    answer = daemon.prompt(text)
    if not answer.get("ok"):
        log.info("deliver_prompt: chat daemon refused (%s)", answer.get("error"))
        return False
    if wait and not daemon.wait_idle(DISPATCH_TURN_TIMEOUT):
        log.warning(
            "deliver_prompt: turn still running after %ss — not waiting longer",
            DISPATCH_TURN_TIMEOUT,
        )
    return True


def _deliver_and_verify(text: str, verify) -> bool:
    """Deliver one operator-visible line, then prove it was SUBMITTED.

    The proof differs per driver and that is the whole point: the native path
    has to grep the pane for its own paste (see _anchor_was_submitted), the ACP
    path gets a real ok/busy answer from the daemon.
    """
    if driver_is_acp():
        return deliver_prompt(text, wait=True)
    _send_to_tmux(text)
    return verify()


def start_hermes_session() -> dict:
    if not ENV_FILE.exists():
        raise FileNotFoundError(f"agent.env missing at {ENV_FILE} — provision first")
    env = load_env_from_file(ENV_FILE)
    if driver_is_acp():
        # NO tmux TUI under this driver: chat and tasks share one ACP session,
        # a second console would be a second brain dispatching the same work.
        return chat_daemon().start()
    if is_session_running():
        return {"status": "already_running", "session": SESSION}
    # hermes reads its context file from its cwd: write the rules there and
    # start the TUI in that folder (entrypoint.sh: `tmux new-session -c`; the
    # Popen cwd covers an older installed entrypoint without -c, since tmux
    # starts a new session in the client's cwd).
    cwd = hermes_cwd()
    cwd.mkdir(parents=True, exist_ok=True)
    refresh_rules_file()
    # entrypoint.sh manages the watchdog loop + Hermes invocation. Invoke it
    # DIRECTLY as a detached background process — NOT wrapped in `tmux new-session`.
    # entrypoint.sh internally runs `tmux kill-session` then `tmux new-session -d`;
    # if we wrap it in tmux, the kill-session kills the wrapping session and the
    # script dies via SIGHUP before the new session is spawned (race).
    # Detaching with start_new_session keeps it alive after bridge HTTP returns.
    if ENTRYPOINT.exists():
        # Append (not truncate) — this Popen call fires on every bridge boot
        # AND every /restart, and must never erase prior diagnostics.
        ENTRYPOINT_LOG.parent.mkdir(parents=True, exist_ok=True)
        entrypoint_log_fh = ENTRYPOINT_LOG.open("a")
        _sp.Popen(
            [str(ENTRYPOINT)],
            env=env,
            stdout=entrypoint_log_fh,
            stderr=entrypoint_log_fh,
            start_new_session=True,
            cwd=str(cwd),
        )
        # The child inherits its own dup'd fd at spawn time, so closing our
        # copy here does not affect its writes.
        entrypoint_log_fh.close()
        # Wait briefly for entrypoint to spawn the tmux session before returning,
        # so the immediate /health check after /start sees tmux_running=true.
        import time as _t
        for _ in range(20):  # up to 2 seconds
            if is_session_running():
                break
            _t.sleep(0.1)
    else:
        # Fallback: spawn empty tmux + send hermes binary path
        _sp.run(
            [TMUX_BIN, "new-session", "-d", "-s", SESSION, "-x", "220", "-y", "50",
             "-c", str(cwd)],
            check=True, env=env,
        )
        _sp.run(
            [TMUX_BIN, "send-keys", "-t", SESSION, HERMES_BIN, "Enter"],
            check=True, env=env,
        )
    log.info("started tmux session %s with Hermes binary", SESSION)
    return {"status": "started", "session": SESSION}


def _build_dispatch_prompt(task: dict) -> str:
    """Build the dispatch prompt that gets pasted into the Hermes tmux session.

    SECURITY: This function MUST NEVER materialize the literal MC_AGENT_TOKEN
    value. Only the variable reference `$MC_AGENT_TOKEN` is allowed. Hermes
    resolves it from its own tmux env when executing the curl command.

    Accepts the `task` dict from `GET /api/v1/agent/me/poll` (state=new_task)
    response. Required keys: id, board_id. Optional: title, description,
    prompt, dispatch_attempt_id.
    Missing/None fields are rendered as empty strings (no crash).

    The dispatch_attempt_id is surfaced in the header (Phase B requirement:
    every PATCH/POST against the task needs `X-Dispatch-Attempt-Id`; without
    it the backend returns 409 + emits `task.missing_dispatch_attempt_id`).
    Previously Hermes learned the ID from the first 409 — that produced
    Discord noise on every dispatch. Now it lands in the prompt directly.
    """
    task_id = str(task.get("id") or "")
    board_id = str(task.get("board_id") or "")
    attempt_id = str(task.get("dispatch_attempt_id") or "")
    title = str(task.get("title") or "")
    # `description` slot — when called from the live poll loop we feed the
    # backend-built `prompt` (which contains full MC dispatch context); unit
    # tests pass a plain `description` field. Either is rendered verbatim.
    body = str(task.get("description") or task.get("prompt") or "")

    return (
        f"[MC DISPATCH] task_id={task_id} board_id={board_id} attempt_id={attempt_id}\n"
        f"Title: {title}\n"
        f"\n"
        f"{body}\n"
        f"\n"
        f"PROTOCOL — extract task_id, board_id and attempt_id from the header\n"
        f"above and pass as explicit args (env vars are NOT propagated through\n"
        f"Hermes' LLM context — do not assume $MC_TASK_ID exists in subshells).\n"
        f"Every PATCH/POST against this task MUST carry the header\n"
        f'`X-Dispatch-Attempt-Id: {attempt_id}` — without it the server returns 409.\n'
        f'mc_patch_task sends it when you pass attempt_id="{attempt_id}" (as below).\n'
        f'  ACK NOW: mc_patch_task(task_id="{task_id}", board_id="{board_id}", attempt_id="{attempt_id}", status="in_progress")\n'
        f'  Checklist FIRST: mc_checklist_add(task_id="{task_id}", board_id="{board_id}", '
        f'items=["step 1", "step 2", ...]) — it is the single source of truth for progress '
        f'and shows in the task detail panel. Tick items off: mc_checklist_done(task_id="{task_id}", '
        f'board_id="{board_id}", item_id="<id>"). Use the mc_checklist* tools, NOT a shell `mc checklist`.\n'
        f"  Comment format: 3 lines exactly — Update / Evidence / Next.\n"
        f'  Comment via: mc_patch_task(task_id="{task_id}", board_id="{board_id}", comment="Update: ...\\nEvidence: ...\\nNext: ...")\n'
        f'  Hand off: mc_patch_task(task_id="{task_id}", board_id="{board_id}", attempt_id="{attempt_id}", status="review") when done.\n'
        f"  Skill: ~/.hermes/skills/mission-control/SKILL.md\n"
        f"  Workspace: cd ~/.mc/workspaces/hermes  # task workspace (browsable in Files)\n"
    )


def _send_to_tmux(prompt: str) -> None:
    """Paste prompt into the Hermes tmux session via two send-keys calls.

    Uses `-l` (literal) so prompt content is NOT interpreted as tmux key-names
    (e.g. embedded "Enter" text would otherwise submit prematurely). Errors
    are swallowed (check=False) — caller logs separately if needed.
    """
    _sp.run([TMUX_BIN, "send-keys", "-t", SESSION, "-l", prompt], check=False, env=os.environ)
    _sp.run([TMUX_BIN, "send-keys", "-t", SESSION, "Enter"], check=False, env=os.environ)


def load_last_task_id() -> str | None:
    """Read the persisted last-dispatched task id (None if never dispatched)."""
    try:
        value = LAST_TASK_FILE.read_text(encoding="utf-8").strip()
        return value or None
    except FileNotFoundError:
        return None
    except OSError as e:  # unreadable state file → treat as unknown, never crash
        log.warning("load_last_task_id: %s — treating as no prior task", e)
        return None


def save_last_task_id(task_id: str) -> None:
    """Persist the last-dispatched task id for switch detection across restarts."""
    try:
        LAST_TASK_FILE.parent.mkdir(parents=True, exist_ok=True)
        LAST_TASK_FILE.write_text(f"{task_id}\n", encoding="utf-8")
    except OSError as e:
        log.warning("save_last_task_id: %s — switch detection may miss one restart", e)


def should_reset_session(new_task_id: str, last_task_id: str | None) -> bool:
    """Reset ONLY on a genuine task switch (dispatch.py:8-18 semantics).

    - different task than the last dispatched one → True (fresh context)
    - same task (revision / request_changes / restart redelivery) → False
    - no known prior task → False (nothing to clear)
    """
    return bool(last_task_id) and new_task_id != last_task_id


def reset_tui_session() -> None:
    """Submit RESET_COMMAND (/new now) into the hermes TUI and let it settle.

    Reuses the proven _send_to_tmux mechanic (literal keys + Enter — the
    hermes prompt_toolkit TUI submits on LF, unlike raw-mode ptys). The `now`
    token bypasses the destructive-command confirm modal, so no second
    keystroke is needed. A short settle sleep keeps the subsequent task paste
    out of the session rotation window.
    """
    log.info("task switch — resetting hermes TUI session (%s)", RESET_COMMAND)
    _send_to_tmux(RESET_COMMAND)
    time.sleep(RESET_SETTLE_SECONDS)


def _build_comments_prompt(comments: list) -> str:
    """Build a paste-ready prompt for a batch of new_comments from /me/poll.

    Bug 11 fix (2026-05-14): hermes-bridge.py used to ignore the `new_comments`
    array in the /me/poll response. Host-agents (Boss, kuenftige Host-Worker)
    therefore never saw User-/handoff-comments while idle. Mirrors the pattern
    used by docker/shared/poll.sh:deliver_comments — separates user vs system
    source, formats with task header + content, ends with an action hint.

    Backend already filters out the agent's own comments via author_type, so
    no client-side dedup needed.
    """
    user_c = [c for c in comments if c.get("source") == "user"]
    sys_c = [c for c in comments if c.get("source") == "system"]

    lines: list[str] = []
    if user_c:
        lines += [
            "[MC COMMENT] Neue User-Kommentare auf deinen aktiven Tasks",
            "",
            "Der Operator hat kommentiert. Lies, antworte im Task-Thread, arbeite am Task weiter.",
            "",
        ]
        for c in user_c:
            lines.append(f"## Task: {c.get('task_title', '?')}  (id: {c.get('task_id', '?')})")
            lines.append(f"- Zeit: {c.get('created_at', '?')}")
            lines.append("- Inhalt:")
            for line in (c.get("content") or "").splitlines():
                lines.append(f"  > {line}")
            lines.append("")

    if sys_c:
        if user_c:
            lines += ["---", ""]
        lines += [
            "[MC EVENT] System-Events auf deinen aktiven Tasks",
            "",
            "Automatische Events (kein User-Input). Reagiere faktenbasiert:",
            "- subtask_completed: Subtask ist fertig. Pruefe Deliverables, entscheide ob Parent-Task auf review kann.",
            "- resolution: Agent hat Task abgeschlossen.",
            "- blocker: Task blockiert. Pruefe Impact + Entscheidung.",
            "",
        ]
        for c in sys_c:
            ct = c.get("comment_type", "system")
            lines.append(f"## [{ct}] {c.get('task_title', '?')}  (id: {c.get('task_id', '?')})")
            lines.append(f"- Zeit: {c.get('created_at', '?')}")
            lines.append("- Inhalt:")
            for line in (c.get("content") or "").splitlines():
                lines.append(f"  > {line}")
            lines.append("")

    if not lines:
        return ""

    lines.append(
        "**Aktion:** Reagiere im Task-Thread per "
        "mc_patch_task(task_id=..., board_id=..., comment=\"Update: ...\\nEvidence: ...\\nNext: ...\")."
    )
    return "\n".join(lines)


def build_acked_seq_param() -> str:
    """Twin of poll.sh:build_acked_seq_param — urlencoded JSON {thread_id: seq}
    of the highest actually-delivered seq per thread, read from MSG_ACK_DIR.

    Empty string when no ack files exist yet (no acked_seq query param sent —
    identical to a non-pilot agent's poll call).
    """
    if not MSG_ACK_DIR.exists():
        return ""
    import urllib.parse

    acked: dict[str, int] = {}
    for f in MSG_ACK_DIR.iterdir():
        if not f.is_file():
            continue
        try:
            seq = int(f.read_text(encoding="utf-8").strip())
        except (ValueError, OSError):
            continue
        acked[f.name] = seq
    if not acked:
        return ""
    return urllib.parse.quote(json.dumps(acked))


def queue_or_deliver(payload: dict) -> int:
    """Twin of poll.sh:queue_or_deliver — persist every `new_messages` entry as
    a seq-named file in MSG_QUEUE_DIR BEFORE any paste attempt (crash-safe).

    Idempotent: redelivery of the same seq/thread overwrites the same file
    with identical content. Returns the number of messages queued.
    """
    msgs = (payload or {}).get("new_messages") or []
    if not msgs:
        return 0
    MSG_QUEUE_DIR.mkdir(parents=True, exist_ok=True)
    n = 0
    for m in msgs:
        seq = int(m["seq"])
        tid = str(m["thread_id"])
        sender = m.get("sender", "?")
        mtype = m.get("message_type", "?")
        body = m.get("body") or ""
        # Format taken verbatim from poll.sh:queue_or_deliver's footer line —
        # this exact anchor is what flush_msg_queue's verify step greps for.
        lines = [
            "# Neue Nachricht (Interaction 2.0)",
            "",
            body,
            "",
            f"[thread {tid} · seq {seq} · von {sender} · typ {mtype}]",
        ]
        fname = f"{seq:08d}__{tid}.msg"
        (MSG_QUEUE_DIR / fname).write_text("\n".join(lines), encoding="utf-8")
        n += 1
    return n


def msg_queue_files() -> list[str]:
    """Twin of poll.sh:msg_queue_files — queued message basenames, sorted by
    leading seq (numeric, not lexical — zero-padded so both orders agree)."""
    if not MSG_QUEUE_DIR.exists():
        return []
    names = [p.name for p in MSG_QUEUE_DIR.glob("*.msg")]
    return sorted(names, key=lambda n: int(n.split("__", 1)[0]))


def _pane_quiet_seconds(now: float, pane: str) -> float:
    """Track pane-diff state; return seconds since the pane content last
    changed. Pane change = progress → resets the quiet clock to 0.

    Pure w.r.t. tmux (caller supplies now/pane) — mirrors grok-bridge's
    _watchdog_tick pane-diff idea, reused here to drive the message gate.

    `pane` is normalized (volatile substrings stripped) BEFORE the compare —
    see _normalize_volatile. This only affects the message-gate quiet clock,
    NOT any watchdog/no-progress pane-diff (there isn't one in this module —
    hermes has no separate watchdog pane tracker to disturb).
    """
    pane = _normalize_volatile(pane)
    if pane != _msg_pane_state["pane"]:
        _msg_pane_state["pane"] = pane
        _msg_pane_state["last_change_ts"] = now
        return 0.0
    return now - _msg_pane_state["last_change_ts"]


def msg_gate_open(*, dispatch_in_flight: bool = False) -> bool:
    """Twin of poll.sh:msg_gate_open — pane-quiet heuristic (spec Bridge C):
    the tmux pane must be unchanged for >= MSG_QUIET_SECONDS, no task dispatch
    just happened in this poll iteration, AND no task is currently active.

    hermes DOES have a capturable tmux pane (unlike a hypothetical headless
    bridge) — that's why we implement the full Pane-Quiet gate + Verify below
    instead of the spec's weaker fallback ("kein Dispatch in flight" only,
    Ack after send-keys returncode with no Verify).

    Review fix (2026-07): pane-quiet alone is NOT a turn boundary. poll.sh's
    real msg_gate_open checks `detect_turn_state == idle` — a genuine "claude
    is not working" signal. hermes has no such signal; a long silent tool call
    or a thinking pause INSIDE an active turn also holds the pane still for
    >= MSG_QUIET_SECONDS, which would previously have opened the gate and
    pasted a message mid-turn. We close that gap by additionally requiring
    "no active task" — using _last_dispatched_task_id (the same state that's
    only cleared on idle/cancelled/stopped, see dispatch_poll_loop) as the
    honest proxy for "hermes is between tasks, not mid-turn". This is more
    conservative than poll.sh (messages only flush between tasks, not at
    every turn boundary within a task) but hermes has no per-turn signal to
    do better — flushing mid-turn on a false pane-quiet read would be worse.
    """
    if dispatch_in_flight:
        return False
    if _last_dispatched_task_id is not None:
        return False
    if not agent_running():
        return False
    if driver_is_acp():
        # No pane to watch — and none needed: the chat daemon knows whether a
        # turn is running. That is the honest turn boundary the pane-quiet
        # heuristic below only approximates.
        return not chat_daemon().busy()
    quiet = _pane_quiet_seconds(time.monotonic(), capture_pane())
    return quiet >= MSG_QUIET_SECONDS


def _record_ack(tid: str, seq: int) -> None:
    """Twin of poll.sh:_record_ack — one file per thread_id holding the
    highest seq actually delivered (high-water mark for the next poll's
    acked_seq param). Never regresses on out-of-order calls."""
    MSG_ACK_DIR.mkdir(parents=True, exist_ok=True)
    f = MSG_ACK_DIR / tid
    cur = 0
    try:
        cur = int(f.read_text(encoding="utf-8").strip() or "0")
    except (FileNotFoundError, ValueError, OSError):
        cur = 0
    if seq > cur:
        f.write_text(f"{seq}\n", encoding="utf-8")


def _anchor_was_submitted(pane: str, anchor: str) -> bool:
    """True only if `anchor` is visible AND has scrolled OUT of the input
    line — i.e. it is genuinely part of the submitted transcript, not still
    sitting un-sent in the edit buffer.

    Review fix (2026-07): grepping the whole pane for the anchor is a
    false-positive trap. `_send_to_tmux` is send-keys -l (paste text) + a
    SEPARATE send-keys Enter — exactly the swallowed-end-marker failure mode
    poll.sh's own paste_and_submit comments call out ("a TUI occasionally
    swallows the end marker, which would leave a subsequent bare Enter
    interpreted as a newline INSIDE the paste"). If that happens here, the
    footer anchor is still visible — just un-submitted, sitting on the
    pane's trailing input line — and a naive `anchor in pane` check would
    ack a message that was never actually delivered.

    We don't know hermes' prompt_toolkit glyphs precisely (no live TUI
    access from this bridge's test/dev environment), so we use the most
    robust invariant available from a bare pane capture: a submitted paste
    scrolls into the transcript and something else (an empty/reset input
    row) renders below it; an un-submitted paste is still the LAST thing
    visible in the pane. Requiring "anchor present AND not on the trailing
    non-blank line" holds regardless of the exact prompt rendering.
    """
    if anchor not in pane:
        return False
    lines = [ln for ln in pane.splitlines() if ln.strip()]
    if not lines:
        return False
    return anchor not in lines[-1]


def _verify_msg_delivered(tid: str, seq: int, timeout: float = 2.0) -> bool:
    """Verify a paste was actually SUBMITTED (not just visible, possibly
    stuck un-sent in the input line — see _anchor_was_submitted) by looking
    for its footer anchor (`[thread <tid> · seq <seq> ·`) having scrolled
    into the pane's transcript area.

    hermes' delivery mechanism (_send_to_tmux) is a blind send-keys -l with no
    built-in ack signal — unlike poll.sh's paste_and_submit --no-fail-open,
    which detects a closed gate mid-paste via its own return code. Capturing
    the pane after the send and checking the anchor's position is the closest
    equivalent verify we have for this delivery mechanism.
    """
    anchor = f"[thread {tid} · seq {seq} ·"
    deadline = time.monotonic() + timeout
    while True:
        if _anchor_was_submitted(capture_pane(), anchor):
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.2)


def flush_msg_queue() -> None:
    """Twin of poll.sh:flush_msg_queue — paste all queued messages in seq
    order. Re-checks the gate before EVERY message (stronger than poll.sh,
    which only detects a closed gate via paste_and_submit's return code) —
    since _send_to_tmux has no built-in gate-awareness, we check explicitly.
    Verify-fail or gate-closed mid-flush → stop, remaining files stay queued,
    NO ack (at-least-once; backend redelivers seq > last_acked_seq).
    """
    for fname in msg_queue_files():
        if not msg_gate_open():
            log.info(
                "flush_msg_queue: gate closed (pane not quiet for %ss) — %s stays queued, no ack.",
                MSG_QUIET_SECONDS, fname,
            )
            return
        path = MSG_QUEUE_DIR / fname
        if not path.exists():
            continue
        seq_str, rest = fname.split("__", 1)
        tid = rest[: -len(".msg")]
        seq = int(seq_str)  # filename is zero-padded; the footer anchor is not
        body = path.read_text(encoding="utf-8")
        if _deliver_and_verify(body, lambda: _verify_msg_delivered(tid, seq)):
            _record_ack(tid, seq)
            path.unlink(missing_ok=True)
            log.info(
                "flush_msg_queue: seq %s (thread %s) zugestellt, ack bis seq %s",
                seq, tid, seq,
            )
        else:
            log.warning(
                "flush_msg_queue: Paste fuer seq %s (thread %s) FEHLGESCHLAGEN (Verify) — "
                "Flush gestoppt, Rest bleibt gequeued, kein Ack.",
                seq, tid,
            )
            return


# ── nudge+pull delivery (MSG_DELIVERY_MODE=nudge) ───────────────────────────────


def _nudge_thread_seqs(messages: list) -> dict[str, int]:
    """Per-thread max seq from a new_messages payload (seq is only unique
    WITHIN a thread — a global max would dedup across threads incorrectly,
    the exact poll.sh Phase-B review MAJOR)."""
    per: dict[str, int] = {}
    for m in messages or []:
        try:
            tid = str(m["thread_id"])
            seq = int(m["seq"])
        except (KeyError, TypeError, ValueError):
            continue
        if seq > per.get(tid, 0):
            per[tid] = seq
    return per


def _nudge_state_read() -> dict[str, tuple[int, float]]:
    """NUDGE_STATE_FILE → {thread_id: (last_nudged_seq, epoch)}. Malformed
    lines are skipped (a corrupt state file must degrade to re-nudging, never
    to crashing the poll loop)."""
    state: dict[str, tuple[int, float]] = {}
    try:
        text = NUDGE_STATE_FILE.read_text(encoding="utf-8")
    except OSError:
        return state
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 3:
            continue
        try:
            state[parts[0]] = (int(parts[1]), float(parts[2]))
        except ValueError:
            continue
    return state


def _nudge_state_write(seqs: dict[str, int], now: float) -> None:
    """Overwrite NUDGE_STATE_FILE with the high-water for every currently
    pending thread — one nudge covers ALL of them (the agent reads everything
    via `mc inbox`)."""
    NUDGE_STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    NUDGE_STATE_FILE.write_text(
        "".join(f"{tid} {seq} {int(now)}\n" for tid, seq in seqs.items()),
        encoding="utf-8",
    )


def build_nudge_text(global_max: int, epoch: int) -> str:
    """Single-line wake-up. The `(bis seq N, EPOCH)` token doubles as the
    unique verify signal (same contract as poll.sh/grok-bridge). Instruction
    tail differs from the shell bridges: Hermes reaches MC exclusively through
    the mc-mcp tools (no `mc` CLI in its PATH) — live Messlauf 2026-07-23
    showed it correctly ignoring the shell wording and finding no tool."""
    return (
        f"📬 Neue Nachrichten (bis seq {global_max}, {epoch}) — "
        f"lies sie jetzt mit dem Tool mc_inbox"
    )


def _nudge_token_visible(pane: str, token: str) -> bool:
    """True iff the unique nudge token has scrolled into the submitted
    transcript. hermes has no composer-box border pattern like grok's `│` —
    reuse _anchor_was_submitted's scroll-off-the-trailing-line check, the
    same discrimination this bridge already relies on for the paste-mode
    verify, since the token is unique per nudge (seq+epoch) and its bare
    presence off the input line is sufficient proof of a genuine submit."""
    return _anchor_was_submitted(pane, token)


def _clear_stale_queue_files() -> None:
    """Paste-mode leftovers are dead weight in nudge mode — their bodies are
    never pasted, and the server keeps redelivering anything unacked until the
    agent pulls it via `mc inbox`. Deleting them loses nothing."""
    stale = msg_queue_files()
    if stale:
        for fname in stale:
            (MSG_QUEUE_DIR / fname).unlink(missing_ok=True)
        log.info(
            "nudge: %d stale paste-mode queue file(s) entfernt (Inhalt kommt via mc inbox).",
            len(stale),
        )


def deliver_messages_nudge(messages: list, *, dispatch_in_flight: bool = False) -> None:
    """Nudge-mode delivery (port of grok-bridge.py's deliver_messages_nudge,
    itself a port of poll.sh): decide per thread whether a wake-up is due
    (new higher seq → immediately; no progress after NUDGE_REMIND_SECONDS →
    remind), paste ONE short line at the turn gate, verify via the unique
    seq+epoch token, then record the nudged high-water for every pending
    thread. NEVER acks — the server-side cursor only advances through the
    agent's own `mc inbox` call, and the backend redelivers `new_messages`
    until then (at-least-once)."""
    _clear_stale_queue_files()
    seqs = _nudge_thread_seqs(messages)
    if not seqs:
        # Everything fetched+acked by the agent — reset so the next message
        # nudges immediately again.
        NUDGE_STATE_FILE.unlink(missing_ok=True)
        return

    now = time.time()
    state = _nudge_state_read()
    do_nudge = False
    for tid, mseq in seqs.items():
        last_seq, last_ts = state.get(tid, (0, 0.0))
        if mseq > last_seq:
            do_nudge = True   # new, higher seq in THIS thread → wake up now
        elif (now - last_ts) >= NUDGE_REMIND_SECONDS:
            do_nudge = True   # remind: still unacked after the grace window
    if not do_nudge:
        return

    global_max = max(seqs.values())
    if not msg_gate_open(dispatch_in_flight=dispatch_in_flight):
        log.info(
            "deliver_messages_nudge: Gate zu (Pane nicht ruhig / Dispatch in flight / "
            "Task aktiv) — Nudge aufgeschoben (bis seq=%s).", global_max,
        )
        return

    epoch = int(now)
    text = build_nudge_text(global_max, epoch)
    token = f"(bis seq {global_max}, {epoch})"

    def _verify_nudge() -> bool:
        time.sleep(0.5)
        deadline = time.monotonic() + 5.0
        while True:
            if _nudge_token_visible(capture_pane(), token):
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.2)

    delivered = _deliver_and_verify(text, _verify_nudge)

    if delivered:
        _nudge_state_write(seqs, now)
        log.info(
            "Nudge gepastet (bis seq %s) — Agent holt Inhalt via 'mc inbox'.", global_max
        )
    else:
        log.warning(
            "Nudge-Verify fehlgeschlagen (bis seq %s) — Retry beim naechsten Poll "
            "(State unveraendert).", global_max,
        )


def deliver_messages(payload: dict, *, dispatch_in_flight: bool = False) -> None:
    """Twin of poll.sh:deliver_messages — entry point from the poll loop
    (comm_v2 path). nudge mode: short wake-up only, content via `mc inbox`
    (see deliver_messages_nudge). paste mode (default): queues new messages,
    then flushes only at the turn gate.
    """
    if MSG_DELIVERY_MODE == "nudge":
        messages = payload.get("new_messages")
        if messages is None:
            return
        deliver_messages_nudge(messages, dispatch_in_flight=dispatch_in_flight)
        return
    queue_or_deliver(payload)
    pending = msg_queue_files()
    if not pending:
        return
    if not agent_running():
        log.warning(
            "deliver_messages: %d message(s) queued but the agent is not running "
            "(tmux / chat daemon) — skipping flush",
            len(pending),
        )
        return
    if msg_gate_open(dispatch_in_flight=dispatch_in_flight):
        flush_msg_queue()
    else:
        log.info(
            "deliver_messages: Gate zu (Pane nicht %ss ruhig / Dispatch in flight) — "
            "%d Message(s) bleiben gequeued, kein Ack.",
            MSG_QUIET_SECONDS, len(pending),
        )


def _task_is_dispatchable_for_me(task: dict, payload: dict) -> bool:
    """Guard 1 (client-side twin of the backend's Guard 2 — erledigte/fremde
    Karte incident, 14.09.2026): last-ditch check right before pasting a
    dispatch into the pane. The backend (agents.py `_task_still_dispatchable`)
    is the guard that's actually supposed to prevent a done/foreign card from
    ever reaching state=new_task — this is defense in depth for whatever slips
    past it (a future regression, a backend on an older revision, ...).

    Missing fields (older backend without assigned_agent_id/my_agent_id) fail
    OPEN — this must never become the reason a legitimate dispatch is dropped.
    """
    status = task.get("status")
    if status in ("done", "failed"):
        return False
    my_agent_id = payload.get("my_agent_id")
    assigned_agent_id = task.get("assigned_agent_id")
    if my_agent_id and assigned_agent_id and assigned_agent_id != my_agent_id:
        return False
    return True


def dispatch_poll_loop() -> None:
    """Poll MC for the agent's active task; tmux-dispatch new ones + new comments.

    Idempotent via _last_dispatched_task_id module cache. Network/JSON errors
    are logged and swallowed; the loop never crashes the bridge HTTP server.

    Endpoint: GET /api/v1/agent/me/poll
      - state=new_task → claim the task + return {task: {id, board_id, title, prompt, ...}}
      - state=working|idle|cancelled|stopped → no task dispatch needed
      - `new_comments` (any state) → batch of User-/System-Comments since last poll
    Note: /me/poll only sets dispatched_at on inbox tasks — status stays
    "inbox" and ack_at stays NULL until the agent's own PATCH
    status:in_progress lands (that PATCH is the actual ACK, see
    agents.py:3230). The MC-built `task.prompt` already contains the full
    dispatch context — we wrap it with a Hermes-specific header for the pane.

    Bug 11 fix (2026-05-14): also delivers `new_comments` to the tmux session
    (previously ignored — Host-Agents missed User-Comments while idle).

    W2 bridge parity (2026-07): also consumes `new_messages` via the comm_v2
    Turn-Grenzen-Gate (deliver_messages) — a no-op unless the backend sends
    the key (comm_v2 pilot agents only). Also fixes a dedup bug: redispatch
    of the SAME task_id with a NEW dispatch_attempt_id (e.g. review_rejection
    redispatch) used to be silently swallowed because the in-memory cache
    only cleared on idle/cancelled/stopped, never on same-task revision.
    """
    global _last_dispatched_task_id, _last_dispatched_attempt_id, _turn_task_id
    try:
        env = load_env_from_file(ENV_FILE)
        base_url = env.get("MC_BASE_URL")
        token = env.get("MC_AGENT_TOKEN")
        if not base_url or not token:
            log.error(
                "dispatch_poll_loop: MC_BASE_URL / MC_AGENT_TOKEN missing in %s — loop exits",
                ENV_FILE,
            )
            return
        url = f"{base_url.rstrip('/')}/api/v1/agent/me/poll"
        headers = {"Authorization": f"Bearer {token}"}
        log.info("dispatch_poll_loop: polling %s every %ss", url, DISPATCH_POLL_INTERVAL)

        import urllib.error
        import urllib.request

        while True:
            if _shutdown_event.is_set():
                log.info("dispatch_poll_loop: shutdown requested — stopping poll loop")
                break
            try:
                # comm_v2: attach acked_seq=<urlencoded JSON {thread_id: seq}>
                # so the backend knows what's already been delivered. Empty
                # when nothing's been acked yet — no param appended, identical
                # to a non-pilot agent's poll call (byte-identical parity).
                acked_param = build_acked_seq_param()
                poll_url = f"{url}?acked_seq={acked_param}" if acked_param else url
                req = urllib.request.Request(poll_url, headers=headers)
                with urllib.request.urlopen(req, timeout=10) as resp:
                    body = resp.read().decode("utf-8")
                payload = json.loads(body) if body.strip() else None
                task = None
                if payload:
                    state = payload.get("state")
                    if state == "new_task":
                        task = payload.get("task")
                        if task and not _task_is_dispatchable_for_me(task, payload):
                            log.error(
                                "dispatch_poll_loop: Guard 1 — poll returned "
                                "state=new_task for a done/foreign card "
                                "(task=%s status=%s assigned_agent_id=%s "
                                "my_agent_id=%s) — refusing to paste it",
                                task.get("id"), task.get("status"),
                                task.get("assigned_agent_id"),
                                payload.get("my_agent_id"),
                            )
                            task = None
                    elif state in ("idle", "cancelled", "stopped"):
                        # Agent has no active task — clear dedup cache so any
                        # re-opened or freshly assigned task can dispatch freely.
                        if _last_dispatched_task_id is not None:
                            log.info(
                                "dispatch_poll_loop: agent %s, clearing dispatch cache (was %s)",
                                state,
                                _last_dispatched_task_id[:8],
                            )
                            _last_dispatched_task_id = None
                            _last_dispatched_attempt_id = None
                # Dedup key is (task_id, attempt_id) — NOT task_id alone. A
                # redispatch of the same task_id with a fresh attempt_id (the
                # review_rejection flow poll.sh explicitly redelivers, "auch
                # bei new_task") must still fire; a redundant poll of the
                # SAME (task_id, attempt_id) before it's acked must not.
                task_attempt_id = str(task.get("dispatch_attempt_id") or "") if task else ""
                should_dispatch = bool(
                    task
                    and task.get("id")
                    and (
                        task["id"] != _last_dispatched_task_id
                        or task_attempt_id != (_last_dispatched_attempt_id or "")
                    )
                )
                # 13.09.2026 race: the poll above already claimed the task
                # (state=new_task sets dispatched_at server-side; status
                # stays "inbox", ack_at stays NULL) BEFORE we decide whether
                # to paste it. If SIGTERM arrived while that request was in
                # flight, do NOT paste it now — it stays undelivered, still
                # "inbox". Skipping here is deliberate, not accidental.
                # Redelivery does not come from the claim itself — it comes
                # from two independent paths: (1) the next poll of the
                # freshly restarted process finds an empty
                # _last_dispatched_task_id cache and dispatches again; (2) if
                # the process is slow to come back, the watchdog's
                # _check_dispatch_ack (task_runner.py:567, filters on
                # status == "inbox") fires the ACK-timeout ladder at
                # ack_timeout/2 and rotates dispatch_attempt_id, forcing a
                # fresh delivery.
                if should_dispatch and _shutdown_event.is_set():
                    log.info(
                        "dispatch_poll_loop: shutdown in flight — skipping dispatch of "
                        "task %s (stays undelivered/in_progress, redeliverable)",
                        task["id"],
                    )
                    should_dispatch = False
                # Also gates comm_v2 message delivery below: never interleave a
                # task-dispatch paste with a message-queue flush in the same
                # iteration ("turn gate ... AND no dispatch running right now").
                dispatch_happened_this_tick = False
                if should_dispatch:
                    if not agent_running():
                        log.warning(
                            "dispatch_poll_loop: task %s available but the agent is not "
                            "running — calling /start",
                            task["id"],
                        )
                        try:
                            start_hermes_session()
                        except Exception as e:
                            log.error(
                                "dispatch_poll_loop: auto-start failed: %s — skipping dispatch",
                                e,
                            )
                            time.sleep(DISPATCH_POLL_INTERVAL)
                            continue
                    # MC rules file fresh before the task (native: `/new now`
                    # below rebuilds the system prompt from it next turn).
                    refresh_rules_file()
                    # Fresh context per NEW task (dispatch.py:8-18); same-task
                    # redeliveries (revision / restart) keep the context.
                    # NOT under the ACP driver: there the one loaded session IS
                    # the chat history the operator reads, and `/new` would
                    # throw it away on every task switch.
                    if not driver_is_acp() and should_reset_session(
                        str(task["id"]), load_last_task_id()
                    ):
                        reset_tui_session()
                    prompt = _build_dispatch_prompt(task)
                    # ACP: through the chat session (the operator SEES the work)
                    # and wait for the turn to end before polling again.
                    #
                    # Nacharbeit H2 (21.09.2026): _turn_task_id names the
                    # in-flight turn's card for the WHOLE duration of the
                    # (possibly minutes-long, wait=True) deliver_prompt call
                    # below — cleared in `finally` the instant it returns
                    # (turn ended, delivery failed, or busy without wait),
                    # so a concurrent heartbeat_loop tick never sees a stale
                    # value beyond that window.
                    _turn_task_id = task["id"]
                    try:
                        _delivered = deliver_prompt(prompt, wait=True)
                    finally:
                        _turn_task_id = None
                    if _delivered:
                        save_last_task_id(str(task["id"]))
                        _last_dispatched_task_id = task["id"]
                        _last_dispatched_attempt_id = task_attempt_id
                        dispatch_happened_this_tick = True
                        log.info(
                            "dispatch_poll_loop: dispatched task %s (%s)",
                            task["id"],
                            str(task.get("title") or "?")[:60],
                        )
                    else:
                        # Not delivered = not dispatched: leaving the dedup
                        # cache untouched is what re-offers the task next poll.
                        log.warning(
                            "dispatch_poll_loop: task %s NOT delivered (chat daemon "
                            "busy/down) — retrying on the next poll",
                            task["id"],
                        )

                # Bug 11 fix (2026-05-14): deliver new_comments regardless of state.
                # Backend already filtered out the agent's own comments — no dedup
                # needed here. Skip silently if tmux isn't running (comments are
                # ephemeral; no auto-start to avoid spam during boot).
                new_comments = (payload or {}).get("new_comments") or []
                if new_comments:
                    if not agent_running():
                        log.warning(
                            "dispatch_poll_loop: %d new comment(s) but the agent is not "
                            "running — skipping",
                            len(new_comments),
                        )
                    else:
                        comments_prompt = _build_comments_prompt(new_comments)
                        if comments_prompt:
                            deliver_prompt(comments_prompt)
                            log.info(
                                "dispatch_poll_loop: delivered %d comment(s)",
                                len(new_comments),
                            )

                # comm_v2-Pilot: `new_messages` via Turn-Grenzen-Gate. Only when
                # the backend sends the key (non-pilot agents unchanged — byte-
                # identical to legacy behavior). Call even on an empty list, so a
                # previously-queued-but-not-yet-flushed message gets another
                # chance to flush once the pane goes quiet.
                if payload is not None and "new_messages" in payload:
                    deliver_messages(payload, dispatch_in_flight=dispatch_happened_this_tick)
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    pass  # no active task — normal
                else:
                    log.warning("dispatch_poll_loop: HTTP %s — %s", e.code, e.reason)
            except Exception as e:
                log.warning("dispatch_poll_loop: poll error: %s", type(e).__name__)
            # Event.wait() is time.sleep() that returns EARLY (True) the
            # instant _shutdown_event is set, instead of finishing out the
            # full interval — so a SIGTERM during the idle gap between polls
            # is noticed immediately, not up to DISPATCH_POLL_INTERVAL late.
            if _shutdown_event.wait(DISPATCH_POLL_INTERVAL):
                log.info("dispatch_poll_loop: shutdown requested — stopping poll loop")
                break
    except Exception as e:
        log.exception("[fatal] dispatch_poll_loop crashed: %s", e)
        raise


# Heartbeat interval — must stay well under the backend's 90s liveness window
# (cli_terminal.list_host_session_agents: session_running = last_seen < 90s).
HEARTBEAT_INTERVAL = int(os.environ.get("HERMES_HEARTBEAT_INTERVAL", "30"))


def _heartbeat_body() -> bytes:
    """CTX-01 follow-up part 2 (2026-08-10): best-effort context_pct body for
    the Hermes heartbeat, scraped from the Hermes status line
    (Python twin of `docker/mc-agent-base/lib/context-detect.sh`, see
    scripts/context_detect.py). Its own function (instead of inline in the loop) so that
    it can be tested directly WITHOUT threading/urllib mocking — analogous to the
    capture_pane monkeypatch pattern that the remaining tests of this file
    already use.

    A scrape error must NEVER tear down the heartbeat — swallowed, falls back to
    the old empty body. `context_pct` is OMITTED (not sent as
    0) if scrape_context_pct() finds no value.

    Blueprint run 2 part 1 (2026-09-21): under ACP the body additionally carries
    `status` ("working"/"idle"), derived from chat_daemon().busy() — the
    turn signal that makes guard 3 (dispatch.py) visible for host agents in the
    first place. On the native path (M3b, review report) there is no turn concept
    and no ACP daemon — `status` is deliberately omitted so that the
    server default ("idle") applies; that is unchanged compared to today,
    no follow-up item for this path. A busy() error must likewise never
    tear down the heartbeat — then `status` is omitted (not
    guessed), `context_pct` still comes along if scrapable.

    Follow-up H2 (2026-09-21, review report): `task_id` comes from
    `_turn_task_id` (the card of the turn running RIGHT NOW), no longer from
    `_last_dispatched_task_id` (which is only set after the turn ends and
    would thus report the PREVIOUS card while `wait=True` blocks). As soon as
    busy() reports False, `_turn_task_id` is healed (cleared) here itself —
    regardless of whether the dispatch thread has already done so.
    """
    global _turn_task_id
    body: dict = {}
    try:
        pct = context_detect.scrape_context_pct(capture_pane(), harness="hermes")
        if pct is not None:
            body["context_pct"] = float(pct)
    except Exception:  # noqa: BLE001 — scrape darf heartbeat nie reissen
        pass
    if "context_pct" not in body:
        # Under ACP there is no pane to scrape: report the fill the chat
        # daemon got from the agent (the chat ring's figure, round-2 user
        # test 23.10.2026). Own try — it must never cost the status below.
        try:
            if driver_is_acp():
                acp_pct = chat_daemon().context_pct()
                if acp_pct is not None:
                    body["context_pct"] = float(acp_pct)
        except Exception:  # noqa: BLE001 — never breaks the heartbeat
            pass
    try:
        if driver_is_acp():
            is_busy = chat_daemon().busy()
            body["status"] = "working" if is_busy else "idle"
            if is_busy and _turn_task_id is not None:
                body["task_id"] = _turn_task_id
            elif not is_busy and _turn_task_id is not None:
                _turn_task_id = None
    except Exception:  # noqa: BLE001 — busy() darf heartbeat nie reissen
        pass
    return json.dumps(body).encode()


def heartbeat_loop() -> None:
    """Keep Hermes' last_seen_at fresh so it stays visible on the Sessions page.

    Unlike Docker agents (poll.sh POSTs /heartbeat every loop), the Hermes
    native-TUI runtime has no poll window — its only heartbeats came from a
    per-turn hook, so an IDLE Hermes went stale after 90s and dropped off the
    Sessions page even though hermes-worker was alive. This daemon POSTs an
    empty /agent/me/heartbeat every HEARTBEAT_INTERVAL while the tmux session
    is running, mirroring Boss's steady cadence. /heartbeat only refreshes
    last_seen (events fire on status transitions only), so this is not noisy.
    """
    import urllib.error
    import urllib.request

    try:
        env = load_env_from_file(ENV_FILE)
        base_url = env.get("MC_BASE_URL")
        token = env.get("MC_AGENT_TOKEN")
        if not base_url or not token:
            log.error("heartbeat_loop: MC_BASE_URL / MC_AGENT_TOKEN missing — loop exits")
            return
        url = f"{base_url.rstrip('/')}/api/v1/agent/me/heartbeat"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        log.info("heartbeat_loop: POST %s every %ss", url, HEARTBEAT_INTERVAL)
        while True:
            try:
                if agent_running():
                    req = urllib.request.Request(
                        url, data=_heartbeat_body(), headers=headers, method="POST"
                    )
                    with urllib.request.urlopen(req, timeout=10):
                        pass
            except urllib.error.HTTPError as e:
                log.warning("heartbeat_loop: HTTP %s — %s", e.code, e.reason)
            except Exception as e:
                log.warning("heartbeat_loop: error: %s", type(e).__name__)
            time.sleep(HEARTBEAT_INTERVAL)
    except Exception as e:
        log.exception("[fatal] heartbeat_loop crashed: %s", e)
        raise


class Handler(http.server.BaseHTTPRequestHandler):
    def _send_json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict | None:
        """Request body as a dict. ``None`` = malformed (answered with 400);
        an EMPTY body is a valid no-argument op (`cancel`, `state`)."""
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except (TypeError, ValueError):
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return None
        return parsed if isinstance(parsed, dict) else None

    def do_GET(self) -> None:  # noqa: N802
        if self.path.startswith("/health"):
            self._send_json(200, {
                "status": "ok",
                "session": SESSION,
                "tmux_running": is_session_running(),
                "agent_env_present": ENV_FILE.exists(),
                # Chat over ACP: which brain is driving, and is it up?
                "driver": hermes_acp_chat.driver(),
                "chat_daemon_running": chat_daemon().running,
            })
            return
        self._send_json(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.startswith("/chat/"):
            self._handle_chat(self.path[len("/chat/"):].split("?", 1)[0])
            return
        if self.path == "/start":
            try:
                result = start_hermes_session()
                self._send_json(200, result)
            except FileNotFoundError as e:
                self._send_json(412, {"error": str(e)})
            except _sp.CalledProcessError as e:
                self._send_json(500, {"error": f"tmux failed: {e}"})
            return
        if self.path == "/restart":
            try:
                if driver_is_acp():
                    # Restart the DAEMON, not a TUI that must not exist here.
                    # The ACP session itself survives (session/load on start).
                    self._send_json(200, {"ok": True, "restart": chat_daemon().restart()})
                    return
                _sp.run([TMUX_BIN, "kill-session", "-t", SESSION],
                        check=False, capture_output=True)
                result = start_hermes_session()
                self._send_json(200, {"ok": True, "restart": result})
            except FileNotFoundError as e:
                self._send_json(412, {"error": str(e)})
            except _sp.CalledProcessError as e:
                self._send_json(500, {"error": f"tmux failed: {e}"})
            return
        if self.path == "/stop":
            try:
                if driver_is_acp():
                    self._send_json(200, {"ok": True, **chat_daemon().stop()})
                    return
                _sp.run([TMUX_BIN, "kill-session", "-t", SESSION],
                        check=False, capture_output=True)
                self._send_json(200, {"ok": True, "stopped": SESSION})
            except _sp.CalledProcessError as e:
                self._send_json(500, {"error": f"tmux failed: {e}"})
            return
        self._send_json(404, {"error": "not found"})

    def _handle_chat(self, op: str) -> None:
        """``POST /chat/<op>`` — the HTTP twin of the container's
        acp_chat_ctl.py, and the only thing the backend's HttpCtlTransport
        talks to. Status codes carry the meaning: 200 = the daemon answered
        (``ok`` or a refusal like ``rpc_error``), 409 = busy, 502 = nobody
        there.
        """
        if op not in hermes_acp_chat.ChatDaemon.OPS:
            self._send_json(404, {"ok": False, "error": "unknown_op", "detail": op})
            return
        if not driver_is_acp():
            # An honest "nobody there" — on the native path this agent has no
            # ACP session at all, and pretending otherwise would swallow the
            # operator's message.
            self._send_json(502, {
                "ok": False, "error": "unreachable",
                "detail": f"HERMES_DRIVER={hermes_acp_chat.driver()} — no ACP chat daemon",
            })
            return
        payload = self._read_json_body()
        if payload is None:
            self._send_json(400, {"ok": False, "error": "bad_request",
                                  "detail": "body must be a JSON object"})
            return
        status, body = chat_daemon().request(op, payload)
        self._send_json(status, body)

    def log_message(self, fmt, *args):  # noqa: A003
        log.info("%s - %s", self.address_string(), fmt % args)


def _boot_chat_daemon() -> None:
    """Start the ACP chat daemon on bridge boot. Any failure stays a LOG line
    plus /health telling the truth — never a dead bridge, because /chat and
    /start are exactly what the operator needs to recover."""
    try:
        start_hermes_session()
    except FileNotFoundError as e:
        log.warning("Hermes chat daemon not started: %s", e)
    except Exception as e:  # noqa: BLE001 — a missing binary must not kill HTTP
        log.error("Hermes chat daemon not started: %s: %s", type(e).__name__, e)


def _handle_sigterm(signum, frame):  # noqa: ARG001
    """Stop the dispatcher thread FIRST, then exit — in that order.

    13.09.2026 incident: the old handler exited immediately, and the
    hermes-dispatcher daemon thread (asleep or mid-poll) got to run one more
    tick before the interpreter actually tore it down, dispatching a task
    9ms after this log line. Setting _shutdown_event and joining the thread
    (bounded — see DISPATCHER_SHUTDOWN_TIMEOUT) closes that window: the
    thread either stops on its own before the join times out, or — if it's
    genuinely mid-turn on a dispatch that already happened before this
    signal — we stop waiting after the bound and exit anyway, exactly as
    before for any thread still busy at process exit.
    """
    log.info("[shutdown] received SIGTERM, stopping dispatcher before exit")
    _shutdown_event.set()
    if _dispatcher_thread is not None and _dispatcher_thread.is_alive():
        _dispatcher_thread.join(timeout=DISPATCHER_SHUTDOWN_TIMEOUT)
        if _dispatcher_thread.is_alive():
            log.warning(
                "[shutdown] dispatcher thread still running after %ss (likely "
                "waiting out a turn dispatched before SIGTERM) — exiting anyway",
                DISPATCHER_SHUTDOWN_TIMEOUT,
            )
    log.info("[shutdown] dispatcher stopped, exiting cleanly")
    sys.exit(0)


def main() -> None:
    global _dispatcher_thread
    try:
        # Phase 26 / Plan 26-05: SIGTERM handler — distinguishes graceful exit
        # from crash so launchd KeepAlive:true doesn't restart on user-initiated
        # shutdowns. Crash path takes the except branch below.
        signal.signal(signal.SIGTERM, _handle_sigterm)

        # Try start on bridge boot — non-fatal if env missing (provisioning may run later)
        if driver_is_acp():
            # The ACP handshake spawns `hermes acp` and waits for
            # initialize + session/load — seconds at best, a stuck model at
            # worst. Off the critical path: the HTTP server must come up even
            # when the child does not (then /health says so and /start retries).
            threading.Thread(
                target=_boot_chat_daemon, name="hermes-chat-boot", daemon=True
            ).start()
        else:
            try:
                start_hermes_session()
            except FileNotFoundError as e:
                log.warning("Hermes session not started: %s", e)
        # Phase 25-06: background dispatcher thread (daemon → dies with HTTP server)
        t = threading.Thread(target=dispatch_poll_loop, name="hermes-dispatcher", daemon=True)
        _dispatcher_thread = t
        t.start()
        log.info("hermes-dispatcher thread started (poll every %ss)", DISPATCH_POLL_INTERVAL)
        # Steady liveness heartbeat so Hermes stays on the Sessions page while idle.
        hb = threading.Thread(target=heartbeat_loop, name="hermes-heartbeat", daemon=True)
        hb.start()
        log.info("hermes-heartbeat thread started (POST every %ss)", HEARTBEAT_INTERVAL)
        server = http.server.HTTPServer((HOST, PORT), Handler)
        log.info("hermes-bridge listening on %s:%d", HOST, PORT)
        server.serve_forever()
        log.info("[shutdown] hermes-bridge main loop exited normally")
    except SystemExit:
        # Clean exit path (SIGTERM handler) — re-raise without [fatal] log.
        raise
    except Exception as e:
        log.exception("[fatal] hermes-bridge main crashed: %s", e)
        log.error("[fatal] bridge exiting due to %s", type(e).__name__)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
