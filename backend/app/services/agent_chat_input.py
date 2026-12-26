"""Chat input delivery (A5) — types text/keys into an agent's live session.

Third adapter building block per the chat-CLI-adapter contract (see
``mc-chat-cli-adapter`` skill): session-resolution (A2) and the parser (A1/A3)
read a session; this module is the write side.

Two delivery channels, mirroring the two PTY-bridge paths already used by the
live terminal (``routers/cli_terminal.py``):

- **cli-bridge (Docker) agents**: one-shot ``docker exec ... tmux send-keys``
  calls against the agent's own tmux window (``{slug}:0``). The ``-u agent``
  user and ``-e LANG=C.UTF-8`` env mirror the docker-exec construction in
  ``cli_terminal.py`` (agent_terminal_ws) — without the correct UTF-8 locale
  tmux mangles multi-byte characters typed through it. No ``-it`` flags here:
  unlike the persistent PTY attach, a single send-keys invocation needs no
  controlling terminal of its own. Every ``-l`` call is followed by a ``--``
  separator *before* the literal text/key (``-l -- <text>``, never ``-- -l``
  — order matters): tmux scans the full argv for flags even after ``-l``, so
  text starting with ``-`` (``-h``, ``- bullet point``) would otherwise be
  parsed as a tmux flag and silently swallowed (fix round 1, reproduced live
  on tmux 3.6a).
- **Boss (host, slug ``boss``/``boss-host``)**: a short-lived WebSocket
  connection to the host-pty-bridge in ``?mode=keys`` — the bridge runs the
  same ``tmux send-keys`` calls against Boss's own tmux session (no docker,
  the session lives on the host) and answers with an ack; ``send_text`` only
  returns once that ack said ok (``BossDeliveryError`` -> 502 otherwise).
  Until 05.09.2026 this path wrote raw bytes into a throwaway pty in which
  ``tmux attach`` was still starting and closed right after the last byte —
  bytes arriving in the attach handshake or just before the client was
  terminated were lost, and the bridge still logged "wrote N bytes".

- **Headless agents (ACP)**: an agent with the ACP driver has no usable
  TUI at all any more — the sessions chat is its only surface
  (docs/specs/chat-over-acp.md). Instead of keystrokes EVERYTHING (prompt,
  stop, thinking level, model) goes over the control channel in
  ``acp_chat_transport.py``: ``acp-docker`` = CLI shim in the container,
  ``acp-http`` = hermes-bridge on the host. And everything the composer
  SHOWS comes from ``acp-chat-state.json`` there instead of from a pane probe.

Every other host-runtime agent (Hermes without the ACP driver, Jarvis, ...) has
no input channel at all — ``InputNotSupportedError`` for the router to turn into 409
``{"reason": "input_not_supported"}``, mirroring A2's hard privacy/capability
rule that only cli-bridge agents and Boss get a live session surface.

``send_text`` additionally touches the cli-bridge agent-recycler's idle
marker (``/home/agent/.claude/last-task.marker``) — the fleet's recycler
kills idle claude sessions every ~5-8 minutes based on that file's mtime, and
chat activity was otherwise invisible to it, killing chat conversations with
idle agents mid-conversation (live-gate finding, fix round 3). It ALSO gates
on pane readiness before typing anything (docker path only) — live
measurement found a send landing in a session file created 27s after a
recycler respawn, and an earlier ping lost entirely into a still-booting
CLI. ``_wait_for_send_readiness`` polls fresh ``capture_pane`` reads for up
to ~20s; a pane that never becomes readable raises ``AgentStartingError``
(-> router 409 ``{"reason":"agent_starting"}``) WITHOUT ever typing. The
recycler-marker touch runs BEFORE this gate, not after — a ~20s poll must
not let the recycler kill the very session it's waiting to become ready.

``set_effort`` (effort-level switch, v1 docker-only) sends ``/effort
<level>`` as a direct CLI argument rather than driving the ``/model``
picker's Left/Right/``s`` sequence — Phase-0 discovery (empirically, on a
throwaway tmux window, Claude Code 2.1.233) found BOTH paths persist the new
effort level to the agent's ``settings.json`` (``effortLevel``) identically
for the four LOWER levels; the picker's "s = session only" option genuinely
scopes the MODEL choice to the session but does NOT extend that scoping to
effort, despite its own label. Since the picker buys no session-only
guarantee it appeared to promise, the direct-argument form is strictly
simpler and equally side-effecting — see the Phase-0 discovery notes in the
A5 report for the full empirical trail (settings.json mtime/content diffs
before/after each path).

``ALLOWED_EFFORT_LEVELS`` (single source of truth, also driving the
``GET /chat/history`` capabilities payload via ``effort_capabilities``) is
the 6 levels discovered via the CLI's OWN validation error (feeding it an
invalid argument, zero persistence risk): ``low, medium, high, xhigh, max,
ultracode`` — plus a 7th CLI-accepted value, ``auto``, deliberately
EXCLUDED: it clears the persisted override entirely rather than setting one
("Effort level set to auto", no "(saved.../this session only)" suffix, no
stable displayed state for a chip to show as "current"), so it doesn't fit
this endpoint's "pick one of N levels" contract. Also discovered: ``max``
and ``ultracode`` are session-only BY CLI DESIGN ("this session only" in
their own confirmation text, ``settings.json`` genuinely untouched) — unlike
the other 4, which persist. Because of this split, verification does NOT
rely on the compact status-line badge (``"<level> · /effort"``) that only
renders for a PERSISTED level — it polls for the CLI's own inline
confirmation line instead (``"effort level to <level>"``, present in both
the persisting and session-only phrasings alike), which is a strictly more
reliable, level-independent signal.

``set_effort`` refuses to touch a busy pane at all — a preflight via
``pane_state.parse_pane_state`` 409s with ``AgentBusyError``
(``{"reason": "agent_busy"}``) if the agent is mid-turn or showing an open
permission prompt, since ``Escape`` is this app's INTERRUPT key, not a
neutral cleanup keystroke (wave-review finding I-1: sending ``/effort`` into
a working turn only queues it, and an Escape "cleanup" on a busy pane
silently aborts real work or dismisses a live permission prompt). Past the
preflight, it verifies the switch actually landed by polling
``pane_state.capture_pane`` for that confirmation line before returning
success; on a verification timeout it re-checks busy-ness on a FRESH capture
and only sends ``Escape`` as a cleanup safety net if that fresh check is
clear, before raising ``EffortSwitchFailedError`` for the router to turn
into 409 ``{"reason": "effort_switch_failed"}``.

**openclaude (19.08.2026).** A Claude Code fork — the input channel carries
over unchanged, the capabilities do not. Three places had to open up, and
each for its own reason, gathered live:

- ``_EFFORT_LEVELS_BY_HARNESS``: openclaude does NOT know ``ultracode``
  (``/effort zzz`` -> "Valid options are: low, medium, high, max, xhigh,
  auto"). Passing the Claude list on would have built a slider with a
  level this CLI rejects.
- ``effort_capabilities``: **effort depends on the MODEL**, not on the harness.
  The same agent reports "Effort not supported" for its Spark model, for
  ``gpt-5.2-codex`` "Medium effort (default)". Mechanically ``/effort
  low`` WOULD still take effect (live-checked: the level landed in the
  settings.json) — only the model ignores it. Hence no slider, but instead
  an ``effortReason`` the UI can read out.
- ``_wait_for_send_readiness``: the pane markers are identical (cross-checked on
  the real pane of an openclaude agent, read-only) — so the gate applies here
  too, instead of being missing for exactly the harness that can satisfy it.

``slash_command_capabilities`` (composer command palette) merges a static
built-in list PER HARNESS (Claude Code: ``model``, ``effort``, ``clear``,
``compact``, ``context``, ``status``, ``help``, ``resume``; openclaude: its
own, much larger list, paged through live in the command
picker) with this agent's installed skills, each
one becoming a slash-command entry (Claude Code invokes a skill the same
way a command is invoked — ``/<skill-name>``). Skills are discovered by
scanning ``<claude-config>/skills/*/SKILL.md`` (the SAME per-agent directory
``plugin_manager.sync_agent_skills_to_disk`` populates for BOTH plain custom
skills and resolved plugin-provided skill symlinks — one scan covers both
sources), reusing ``plugin_manager.list_skills_in_dir``'s frontmatter
parsing rather than re-implementing it. Docker/cli-bridge only (no
``claude-config`` mount to scan for any other runtime — builtins-only
there); fail-silent (a broken/missing skills dir never breaks the response,
just yields builtins alone) and cached ~60s per agent slug (real file I/O).
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

import websockets as ws_client

from app.config import settings
from app.redis_client import RedisKeys, get_redis
from app.services.acp_chat_transport import (
    headless_chat_kind,
    read_acp_chat_state,
    read_further_chat_state,
    transport_for,
)
from app.services.chat_reset_audit import (
    HANDLED_BY_HARNESS,
    HANDLED_BY_TERMINAL,
    ChatReset,
    bounded_id,
)
from app.services.harness_catalog import (
    discover_effort_support,
    discover_model_catalog,
    get_observed_model_windows,
    resolve_cli_version,
)
from app.services.pane_state import capture_pane, parse_pane_state
from app.services import claude_chat_runner
from app.services.plugin_manager import list_skills_in_dir
from app.services.token_harvester import _host_home
from app.services.transcript_chat import resolve_context_window

logger = logging.getLogger("mc.agent_chat_input")

# Named keys tmux recognizes by name via send-keys (no -l needed) — the
# byte sequences below are for the Boss WS path, which writes straight into
# a pty and has no tmux key-name translation of its own.
ALLOWED_KEYS: dict[str, str] = {
    "Escape": "\x1b",
    "Enter": "\r",
    "Up": "\x1b[A",
    "Down": "\x1b[B",
    # Ctrl+U clears the input line. Needed to withdraw a
    # queued message: "Up" pulls the CLI's queue back into the
    # input (Claude Code: "Press up to edit queued messages"),
    # Ctrl+U throws the text away. Live-checked 03.09.2026 (2.1.259).
    "C-u": "\x15",
    "1": "1", "2": "2", "3": "3", "4": "4", "5": "5",
    "6": "6", "7": "7", "8": "8", "9": "9",
    "y": "y", "n": "n",
}

_TMUX_NAMED_KEYS = frozenset({"Escape", "Enter", "Up", "Down", "C-u"})

# Host-runtime slugs that resolve to the Boss's own tmux/pty session — every
# other host agent has no input channel (Hermes, Jarvis, ...).
_BOSS_SLUGS = ("boss", "boss-host")

# ``?mode=keys``: the bridge types via ``tmux send-keys`` and confirms with
# an ack (05.09.2026). The old mode (raw bytes into a fresh pty
# in which ``tmux attach`` is only just starting, then close right away)
# lost the text or the Enter depending on load — "wrote 57 bytes" in the
# bridge log, nothing at the model. The operator's message of 05.09. 10:38 never
# arrived this way; typed by hand via tmux send-keys, Boss answered immediately.
_BOSS_WS_URL = "ws://host.docker.internal:7682/?mode=keys"
_BOSS_ACK_TIMEOUT_SECONDS = 10

# Bounded retry for a transient delivery failure (bridge unreachable, or the
# bridge answering "no server running on .tmux.sock" because boss-host's
# tmux server is between `kill-server` and the fresh `new-session` a restart
# does — live incident 16.09.2026: a message landed in exactly that window,
# was rejected once, and never tried again). Bounded in BOTH count and total
# time per the task guardrail — an unbounded queue would just move the
# problem, not fix it. 4 attempts * 3s = worst case ~12s of extra wait on
# top of the per-attempt ack timeout above; long enough to ride out the
# trailing edge of a restart once cli_terminal._wait_for_host_window_ready
# (see that module) already withholds "restart done" until the CLI is
# actually ready, short enough that a message never appears to hang.
_BOSS_KEY_DELIVERY_ATTEMPTS = 4
_BOSS_KEY_DELIVERY_RETRY_DELAY_SECONDS = 3.0

_BRACKETED_PASTE_START = "\x1b[200~"
_BRACKETED_PASTE_END = "\x1b[201~"

# agent-recycler idle-detection marker (services/agent_recycler.py) — touched
# on every send_text() to a cli-bridge agent so chat activity counts as
# activity, not just task dispatch.
_RECYCLER_MARKER_PATH = "/home/agent/.claude/last-task.marker"

# Effort switching (v1, docker-only). The levels that the argument validator
# of each CLI itself accepts — gathered with the persistence-free
# trick from the adapter skill (feed an invalid argument and read the
# error message; it lists the valid values without writing
# anything).
#
# claude (2.1.234): low, medium, high, xhigh, max, ultracode
# openclaude (0.7.0): ``/effort zzz`` -> "Invalid argument: zzz. Valid
#   options are: low, medium, high, max, xhigh, auto" (live 19.08.2026) —
#   so WITHOUT ``ultracode``. Whoever passes the Claude list on builds a
#   slider with a level this CLI rejects.
#
# ``auto`` is missing from both lists on purpose: it CLEARS the override instead
# of setting a level (see module docstring) — it does not fit the
# "pick one of N" contract of this endpoint.
#
# ⚠️ The ORDER is a ladder (frugal -> thorough), not a copy of the
# error message: openclaude lists "max, xhigh" there, which semantically should not
# be a ranking (Claude Code, which openclaude forks from,
# documents xhigh below max). The slider shows order — so the Claude order
# is deliberately adopted here. That is the one ASSUMPTION in
# this table; everything else is measured.
_EFFORT_LEVELS_BY_HARNESS: dict[str, tuple[str, ...]] = {
    "claude": ("low", "medium", "high", "xhigh", "max", "ultracode"),
    "openclaude": ("low", "medium", "high", "xhigh", "max"),
}

# Backward-compatible name (Claude Code) — existing callers/tests.
ALLOWED_EFFORT_LEVELS = _EFFORT_LEVELS_BY_HARNESS["claude"]

# omp (since 02.09.2026): the effort counterpart is called "thinking level" there and
# is NOT set via a slash command — the TUI knows no
# ``/thinking`` (live-checked on an agent's omp pane, omp v16.4.6: the text went as a
# normal message to the model). The only channel without a restart is
# Shift+Tab (tmux ``BTab``, "Cycle thinking level"), which cycles the ring
#   off -> auto -> minimal -> low -> medium -> high -> xhigh -> off
# — the status line shows the level immediately (``omp_chat.
# status_line_thinking_level``). ``auto`` is deliberately NOT on the ladder:
# it is not a level but omp's classifier that picks per turn itself —
# on the slider it would be a value without rank. ``max`` is missing because the
# fleet model (GLM-5.3-Flash) does not offer it; the ring skips it.
# Deliberately a table of its OWN instead of an entry in ``_EFFORT_LEVELS_BY_HARNESS``:
# that one serves ``model_catalog`` as the "knows Claude aliases" gate, and ``/model
# sonnet`` is gibberish in omp.
_OMP_THINKING_LEVELS: tuple[str, ...] = ("off", "minimal", "low", "medium", "high", "xhigh")
# A full ring has 7 stations (incl. auto); after 8 presses without a hit
# the TUI is not reacting (model without reasoning, pane frozen) — stop.
_OMP_THINKING_RING_MAX_PRESSES = 8
# omp's settings file in the container (agentDir with OMP_PROFILE=mc-agent). Only
# reachable via docker exec — on the host only omp-sessions are mounted.
_OMP_SETTINGS_PATH = "/home/agent/.omp/profiles/mc-agent/agent/settings.json"


def effort_levels_for(harness: str | None) -> tuple[str, ...]:
    """The level ladder of THIS harness — empty for every CLI that has no
    effort counterpart (kimi). Empty means: offer nothing, type nothing."""
    if harness == "omp":
        return _OMP_THINKING_LEVELS
    return _EFFORT_LEVELS_BY_HARNESS.get(harness or "", ())


# Polling budget for _verify_effort_applied: a docker-exec capture-pane round
# trip is fast (<100ms typically) but not instant, and the CLI needs a brief
# moment to render its confirmation line after processing the /effort command.
# 12 x 0.5s = 6s budget (Boss transcript path: x2 = 12s). The first version
# (5 x 0.2s = 1s!) regularly gave up BEFORE the CLI had rendered its confirmation
# — operator finding 19.08.2026 on the tester: switch applied
# (pane showed "Set effort level to medium"), the toast still reported "Not
# confirmed" — and on top the timeout path typed a cleanup
# Escape into a perfectly healthy TUI. A pane capture is cheap; better
# to poll patiently for 6s than to report a successful switch as a failure.
_EFFORT_VERIFY_ATTEMPTS = 12
_EFFORT_VERIFY_DELAY_SECONDS = 0.5


class InputNotSupportedError(Exception):
    """Raised when the agent's runtime has no live input channel."""


class ChatPausedError(InputNotSupportedError):
    """The chat belongs to the chat core and the core is not ``on``
    (``chat_core/home.py``): nothing was sent. The routers turn it into 409
    ``{"reason": "chat_paused"}``."""


class SessionCommandBlockedError(InputNotSupportedError):
    """A further Claude chat (chats slice S3) got a command that would move
    its claude off the chat's pinned session — ``/clear`` and its aliases,
    ``/resume``, ``/branch``, ``/login`` … (the list and why:
    ``claude_chat_runner.SESSION_SWITCH_COMMANDS``). Nothing is typed, the
    chat's process is not even opened. The router turns this into 409
    ``{"reason": "session_command_blocked", "command": str}``. A subclass of
    ``InputNotSupportedError``: a caller that only knows that one still
    refuses it."""

    def __init__(self, command: str) -> None:
        super().__init__(command)
        self.command = command


class EffortSwitchFailedError(Exception):
    """Raised when the effort level could not be verified as applied (a
    verification timeout — no explicit rejection or confirmation seen)."""


class EffortSwitchRejectedError(Exception):
    """Raised when the CLI EXPLICITLY declined the switch (its own inline
    message says so) rather than the verification just timing out.

    Root cause investigated live on a throwaway window on mc-agent-alpha
    (2026-08-18): a real operator's `/effort low` was answered "Kept effort
    level as auto" instead of "Set effort level to low" — the switch
    genuinely did not apply. Reproducing the exact same command sequence
    (fresh throwaway session starting from the same unset/"auto" baseline,
    same CLI version 2.1.234, same model) worked correctly every time;
    repeating the SAME already-current level also always said "Set effort
    level to X", never "Kept". No reproducible root cause was found despite
    genuine attempts (checked: duplicate/racing commands — none; same-value
    no-op — ruled out; model/provider mismatch — none, same Sonnet 5 both
    times) — this may be a transient CLI-side race specific to a real,
    longer-lived session's exact internal state at that moment. Given no
    fix was reproducible, this is the documented fallback the wave-review
    itself specified: detect the CLI's own rejection wording and surface it
    honestly instead of the switch silently failing or a generic timeout."""

    def __init__(self, cli_message: str):
        super().__init__(cli_message)
        self.cli_message = cli_message


class AgentBusyError(Exception):
    """Raised when the pane shows a working turn or an open permission
    prompt — an effort switch preflight refuses to touch a busy session."""


class BossDeliveryError(Exception):
    """Raised when the host-pty-bridge did not confirm a Boss keystroke
    batch: bridge unreachable, no ack within the timeout, or an ack with
    ``ok=false`` (tmux error). The router turns it into 502 so the chat
    withdraws its echo — a 204 for a message that never reached the CLI
    was the bug this replaces."""


class InstallCommandBlockedError(Exception):
    """Operator rule (12.10.2026): installing plugins/skills/MCP servers from
    the phone/chat only via an approval card — that card flow does not exist
    yet. Until it does, ``send_text`` refuses any message whose first slash
    command is an install/modify verb for plugins, marketplaces, MCP servers
    or skills, across every harness and every runtime (docker TUI, Boss,
    headless ACP all funnel through this one function). The router turns
    this into 409 ``{"reason": "install_blocked", "command": str}``.

    Read-only variants (list, search, help, discover, installed, status, a
    bare ``/mcp``/``/marketplace``/.../) are NOT blocked — see
    ``_blocked_install_command``'s verb tables, derived live from omp's ACP
    builtins and Claude Code's own CLI strings (not guessed).

    This does NOT stop an agent from running e.g. ``omp plugin install`` in
    its own shell once a message reaches it — that is a separate permission-
    mode gap, out of scope here (see the PR this class shipped with)."""

    def __init__(self, command: str):
        super().__init__(command)
        self.command = command


# Verbs that change what is installed/enabled — blocked. Everything else for
# the same command name (list, search, help, discover, installed, status, a
# bare command with no verb at all) stays allowed: it cannot install or
# modify anything, so the approval-card gap this guard exists for does not
# apply to it.
#
# Source (live, not guessed — 12.10.2026):
# - omp (oh-my-pi) ACP builtins: ``packages/coding-agent/src/slash-commands/
#   builtin-marketplace.ts`` (``/marketplace``'s own add/remove/rm/install/
#   uninstall/upgrade subcommands; ``/plugins``, aliased ``/plugin``,
#   enable/disable) and ``builtin-session.ts`` (``/mcp``'s add/remove/enable/
#   disable) — ``update``/``test``/``reconnect``/``reload``/``resources``/
#   ``prompts``/``notifications``/``smithery-*``/``help`` stay allowed.
# - omp skillshare: ``builtin-skills.ts`` (``/skills``'s install/update;
#   search/installed/help stay allowed). Note: ``/skills`` has no ACP
#   ``handle`` (TUI-only in omp today), so this entry is forward-looking —
#   it costs nothing to block now and saves a second incident if omp ever
#   wires it to ACP chat.
# - Claude Code's own CLI (``strings`` on the 2.1.295 binary): ``/plugin
#   install|enable|disable``, ``/plugin marketplace add|remove`` (Claude Code
#   nests marketplace management one level under ``/plugin`` rather than as
#   its own top-level command like omp). ``/plugin marketplace update``,
#   ``/plugin list``, ``/plugin directory``, ``/plugin validate``, ``/plugin
#   tag`` are not installs and stay allowed. Claude Code's own ``/mcp`` has
#   no slash-form add/remove at all (``Usage: /mcp [reconnect|enable|disable
#   [<server>|all]]`` — add/remove is ``claude mcp add`` on the host shell,
#   outside chat text entirely); its enable/disable still toggles an MCP
#   server's active set, so it is blocked here too.
_BLOCKED_INSTALL_VERBS: dict[str, frozenset[str]] = {
    "marketplace": frozenset({"add", "remove", "rm", "install", "uninstall", "upgrade"}),
    "plugin": frozenset({"install", "enable", "disable"}),
    "plugins": frozenset({"enable", "disable"}),
    "mcp": frozenset({"add", "remove", "enable", "disable"}),
    "skills": frozenset({"install", "update"}),
}

# ``/plugin marketplace <verb>`` — same blocked verbs as top-level
# ``/marketplace`` (see table above), just nested one token deeper the way
# Claude Code's own CLI structures it.
_PLUGIN_MARKETPLACE_BLOCKED_VERBS = _BLOCKED_INSTALL_VERBS["marketplace"]

# Bare ``/install`` is not a real builtin in any onboarded harness today, but
# it is an obvious phrasing an operator-mobile message could use — refused
# outright rather than silently forwarded as a prompt no harness recognizes.
_BARE_BLOCKED_COMMANDS = frozenset({"install"})


def _blocked_install_command(text: str) -> str | None:
    """Returns the exact command text to refuse (e.g. ``"/marketplace
    install"``), or ``None`` when ``text`` is not a blocked install/modify
    slash command.

    Only the message's FIRST token is ever a command to any harness's own
    parser — a slash command mentioned later in a longer message, or on a
    later line, is plain prose as far as every onboarded CLI is concerned,
    so it is not inspected here."""
    stripped = text.strip()
    if not stripped.startswith("/"):
        return None
    tokens = stripped.split()
    head = tokens[0][1:].lower()
    if head in _BARE_BLOCKED_COMMANDS:
        return f"/{head}"
    if head == "plugin" and len(tokens) >= 2 and tokens[1].lower() == "marketplace":
        verb = tokens[2].lower() if len(tokens) >= 3 else ""
        if verb in _PLUGIN_MARKETPLACE_BLOCKED_VERBS:
            return f"/{head} marketplace {verb}"
        return None
    blocked_verbs = _BLOCKED_INSTALL_VERBS.get(head)
    if blocked_verbs is None:
        return None
    verb = tokens[1].lower() if len(tokens) >= 2 else ""
    if verb in blocked_verbs:
        return f"/{head} {verb}"
    return None


class AcpChatRefusedError(Exception):
    """A headless agent's chat daemon refused WITHOUT writing the refusal
    into the chat as a card itself (e.g. ``bad_mode``). So it must
    become visible here — swallowed as a 204 the message would be lost
    without a trace (review #777)."""

    def __init__(self, code: str, answer: dict | None = None):
        super().__init__(code)
        self.code = code
        #: What the daemon said beside it (``chats_busy``: ``limit``, ``chats``).
        self.answer = answer or {}


#: Refusals the daemon writes into the transcript ITSELF as a ``chat_error`` card
#: — no second error message on top here.
_ACP_REFUSALS_WITH_CARD = frozenset({"queue_full"})


def _raise_for_acp_refusal(error: str | None, slug: str, answer: dict | None = None) -> None:
    """Translates a daemon refusal into the exception the router knows.
    Only returns if the chat already shows the refusal as a card."""
    if error == "busy":
        raise AgentBusyError()
    if error == "not_started":
        # Daemon running, session not open yet: the same wait as a
        # booting TUI — the composer retries once by itself.
        raise AgentStartingError()
    if error == "unknown_op":
        # Agent image older than the op: refuse honestly. For /new, passing it on
        # as a prompt would again mean: the model PLAYS "session cleared".
        logger.warning(
            "acp chat: daemon does not know the op (slug=%s) — rebuild the agent image",
            slug,
        )
        raise InputNotSupportedError()
    if error in _ACP_REFUSALS_WITH_CARD:
        logger.info("acp chat: refusal %s (slug=%s), shown as a card in the chat", error, slug)
        return
    raise AcpChatRefusedError(str(error or "unknown"), answer)


class AgentStartingError(Exception):
    """Raised when send_text's readiness gate never saw the pane become
    ready within its poll budget — the CLI is still booting/loading plugins,
    or a recycler respawn is mid-flight. See ``_wait_for_send_readiness``."""


# Pane states an effort switch must never touch (see set_effort's preflight
# and its verify-timeout cleanup — wave-review finding I-1).
_BUSY_PANE_STATUSES = frozenset({"working", "permission_prompt"})

# send_text's readiness gate (docker path): live measurement (wave-review)
# found a send landing in a session file created 27s AFTER a recycler
# respawn's previous write, and an earlier ping lost entirely into a
# still-booting CLI. ~20s at 1s steps mirrors the fleet's own boot/respawn
# timing (docker_agent_sync's own window-ready wait is in the same range).
# Harnesses with a pane probe of their own (``transcript_adapters``). Only for
# them may the readiness gate below run — a harness without a probe returns
# ``unknown`` for EVERY pane and would therefore refuse every message.

_SEND_READINESS_POLL_ATTEMPTS = 20
_SEND_READINESS_POLL_INTERVAL_SECONDS = 1.0

# The CLI's own explicit-rejection wording (live-verified, a container agent
# 2026-08-18: "Kept effort level as auto") — distinct from its
# apply-confirmation wording ("Set effort level to <level>"). Captures the
# CLI's whole response line so the operator sees exactly what it said.
_EFFORT_REJECTED_RE = re.compile(r"Kept effort level as \S+")
# Confirmation dialog for sessions with a cached history (see _verify_effort_applied).
_EFFORT_CONFIRM_DIALOG_MARKER = "Change effort level?"


def _docker_argv(slug: str, *tail: str, target: str | None = None) -> list[str]:
    """``target``: a further chat's window (``claude_chat_runner.chat_target``);
    None = the agent's own window 0, as always."""
    return [
        "docker", "exec", "-e", "LANG=C.UTF-8", "-u", "agent",
        f"mc-agent-{slug}",
        "tmux", "send-keys", "-t", target or f"{slug}:0",
        *tail,
    ]


async def _run_docker_exec(argv: list[str]) -> None:
    """Runs a docker-exec argv list off the event loop. Never raises —
    delivery failures (agent container gone, tmux window missing) are logged
    and swallowed, matching the fire-and-forget nature of typing into a
    live terminal (there is no request/response to fail). ``timeout=5``
    mirrors ``pane_state.capture_pane`` — without it a wedged ``docker exec``
    (daemon stall, container in uninterruptible state) pins a thread from
    the default executor forever, and ``send_keys`` can fire up to 16 of
    these per request against the same shared pool the tailer's own
    ``to_thread`` calls use (review finding I-2)."""
    try:
        result = await asyncio.to_thread(
            subprocess.run, argv, capture_output=True, timeout=5
        )
    except subprocess.TimeoutExpired:
        logger.warning("chat input: docker exec timed out: %s", argv)
        return
    if result.returncode != 0:
        logger.warning(
            "chat input: docker exec failed (rc=%s): %s",
            result.returncode, result.stderr.decode(errors="replace"),
        )


async def _touch_recycler_marker(slug: str) -> None:
    """Refreshes the agent-recycler's idle-detection marker for a cli-bridge
    agent. The recycler kills idle claude sessions every ~5-8 minutes based
    on this file's mtime; chat activity was otherwise invisible to it, so an
    idle agent could get recycled mid chat-conversation (live-gate finding).
    Fire-and-forget via ``_run_docker_exec`` — a failed touch (agent
    container gone, path missing) must never block the actual keystroke."""
    await _run_docker_exec(
        ["docker", "exec", "-u", "agent", f"mc-agent-{slug}", "touch", _RECYCLER_MARKER_PATH]
    )


async def _send_boss_keys_once(keys: list[dict]) -> None:
    """Single delivery attempt — see ``_send_boss_keys`` for the retry
    wrapper callers actually use. Raises ``BossDeliveryError`` unless the
    bridge answered ``ok=true`` — unlike the old raw-pty write this never
    reports success it cannot vouch for."""
    frame = json.dumps({"type": "send_keys", "keys": keys})
    try:
        async with ws_client.connect(
            _BOSS_WS_URL, open_timeout=5, ping_interval=None,
        ) as ws:
            await ws.send(frame)
            raw = await asyncio.wait_for(ws.recv(), _BOSS_ACK_TIMEOUT_SECONDS)
    except Exception as e:
        logger.warning("chat input: boss bridge unreachable or silent", exc_info=True)
        raise BossDeliveryError(f"bridge: {e}") from e
    try:
        ack = json.loads(raw)
    except (TypeError, ValueError) as e:
        raise BossDeliveryError(f"bridge sent no ack: {raw!r}") from e
    if not isinstance(ack, dict) or ack.get("type") != "ack" or not ack.get("ok"):
        error = ack.get("error") if isinstance(ack, dict) else raw
        logger.warning("chat input: boss bridge rejected keys: %s", error)
        raise BossDeliveryError(str(error))


async def _send_boss_keys(keys: list[dict]) -> None:
    """Delivers one ``send_keys`` batch to the host-pty-bridge (``?mode=keys``),
    retrying a bounded number of times on failure before giving up.

    Every failure of ``_send_boss_keys_once`` — bridge unreachable, no ack,
    or an explicit rejection such as "no server running on .tmux.sock" — is
    treated as retry-worthy here: all three are observed symptoms of the same
    narrow restart window (see the module comment on
    ``_BOSS_KEY_DELIVERY_ATTEMPTS``), and retrying a handful of times costs
    nothing when the bridge is simply down for good, since the final attempt
    still raises. Only the LAST attempt's ``BossDeliveryError`` propagates —
    callers see one honest failure, not a confusing chain. Never fails
    silently: a message either gets an ``ok`` ack within the bounded retry
    window, or the caller gets a 502 with the real reason attached
    (``routers/agent_chat.py::_boss_delivery_failed``).
    """
    last_error: BossDeliveryError | None = None
    for attempt in range(1, _BOSS_KEY_DELIVERY_ATTEMPTS + 1):
        try:
            await _send_boss_keys_once(keys)
            return
        except BossDeliveryError as e:
            last_error = e
            if attempt < _BOSS_KEY_DELIVERY_ATTEMPTS:
                logger.info(
                    "chat input: boss key delivery attempt %d/%d failed (%s), retrying",
                    attempt, _BOSS_KEY_DELIVERY_ATTEMPTS, e,
                )
                await asyncio.sleep(_BOSS_KEY_DELIVERY_RETRY_DELAY_SECONDS)
    assert last_error is not None  # loop always raises or returns before falling through
    raise last_error


def _boss_key_item(key: str) -> dict:
    """``ALLOWED_KEYS`` name -> send_keys item: named tmux key or literal
    character (digits / y / n)."""
    if key in _TMUX_NAMED_KEYS:
        return {"named": key}
    return {"literal": ALLOWED_KEYS[key]}


def _target_kind(agent) -> str:
    """Classifies the agent into a delivery channel, or raises
    ``InputNotSupportedError`` if it has none. Duck-typed on ``agent.slug`` /
    ``agent.agent_runtime`` like ``transcript_chat.resolve_transcript_dir``,
    so tests can pass a plain stub.

    ``acp-docker`` / ``acp-http`` come BEFORE the TUI channels: an agent with
    the ACP driver has no usable TUI any more, and a keystroke into its
    window 0 would go nowhere (docs/specs/chat-over-acp.md). The rule itself
    lives in ``acp_chat_transport.headless_chat_kind`` — the same function
    ``Agent.headless_chat`` derives from, so the UI and the send path can never
    drift apart."""
    acp_kind = headless_chat_kind(agent)
    if acp_kind is not None:
        return acp_kind

    runtime = getattr(agent, "agent_runtime", None)
    slug = getattr(agent, "slug", None)

    if runtime == "cli-bridge" and slug:
        return "docker"
    if runtime == "host" and slug in _BOSS_SLUGS:
        return "boss"
    raise InputNotSupportedError()


#: The two headless channels (ACP). Grouped because they behave the same in
#: EVERY send function — the difference lies solely in the
#: transport, not in the operating logic.
_ACP_KINDS = ("acp-docker", "acp-http")


#: What MC does ITSELF for a headless agent as long as its harness
#: does not offer it over ACP. omp reports 45 commands, ``new`` and ``clear``
#: are not among them — as text they went to the MODEL, which answered "session cleared"
#: while session and context stayed the same (operator finding
#: 09.10.2026). Instead the chat daemon opens a real new
#: ACP session (``new_session``); the old transcript file stays where it is.
#: Name -> description for the slash palette.
_ACP_SESSION_RESET_COMMANDS: dict[str, str] = {
    "new": "Start a new session",
    "clear": "Clear the conversation (starts a new session)",
}


def _acp_advertised_commands(state: dict | None) -> list[dict]:
    """The commands the agent itself reports over ACP (mirrored by the daemon into the
    state file), as ``{"name", "description"}``."""
    return [
        {"name": c["name"], "description": c.get("description") or None}
        for c in (state or {}).get("commands") or []
        if isinstance(c, dict) and c.get("name")
    ]


def _session_clearing_word(text: str) -> str | None:
    """``"new"``/``"clear"`` when ``text`` is exactly one of these commands
    (case and surrounding space aside), else None. ``/clear the cache`` is an
    ordinary message. The same rule for every agent: what MC turns into a
    new ACP session, and what it records as a reset sent to a terminal
    (incident 21.10.2026)."""
    word = text.strip().lower()
    if not word.startswith("/") or word[1:] not in _ACP_SESSION_RESET_COMMANDS:
        return None
    return word[1:]


async def _acp_session_reset_command(agent, text: str) -> tuple[str, dict | None, bool] | None:
    """``("new"|"clear", state, own command)`` when ``text`` is exactly one
    of these commands. ``own command``: the agent offers it itself —
    then it goes as text to the harness (which keeps its own); otherwise
    MC handles it (the state read names the session it replaces). ``None``
    for any other text: ``/clear the cache`` is an ordinary
    message."""
    word = _session_clearing_word(text)
    if word is None:
        return None
    state = await asyncio.to_thread(read_acp_chat_state, agent)
    own = any(c["name"].lower() == word for c in _acp_advertised_commands(state))
    return word, state, own


async def resets_the_session(agent, text: str) -> bool:
    """Would ``send_text`` turn this into a new session of the same chat?"""
    found = await _acp_session_reset_command(agent, text)
    return found is not None and not found[2]


def _acp_config_option(state: dict | None, option_id: str) -> tuple[list[dict], str | None]:
    """``(options, current value)`` of a ``configOptions`` row from the
    chat daemon's state file. Empty/``None`` if the daemon has not reported this
    setting (yet) — then there is nothing to offer for it
    and nothing to switch."""
    for option in (state or {}).get("configOptions") or []:
        if not isinstance(option, dict) or option.get("id") != option_id:
            continue
        values = [
            o for o in option.get("options") or []
            if isinstance(o, dict) and o.get("value")
        ]
        return values, option.get("currentValue")
    return [], None


#: The thinking level of a headless agent: omp reports it as id
#: ``thinking``, Hermes (since the upstream PR "reasoning effort as an ACP
#: session config option") as ``reasoning_effort`` — both with the
#: ACP standard category ``thought_level`` (SessionConfigOption.category).
#: Twin of ``docker/omp-bridge/acp_chat.py::_thinking_option_id``.
_ACP_THINKING_OPTION_ID = "thinking"
_ACP_THOUGHT_LEVEL_CATEGORY = "thought_level"


def _acp_thinking_option(state: dict | None) -> tuple[str | None, list[dict], str | None]:
    """``(id, options, current value)`` of the thinking level, harness-neutral.

    First the id ``thinking`` is looked for (omp, exactly as until 22.10.2026),
    otherwise the first row with category ``thought_level`` (Hermes, and every
    harness that speaks the ACP standard). The REAL id found is the one
    ``_set_effort_acp`` sends back — reading and writing name
    the same row, a hard-coded ``thinking`` means nothing for Hermes.
    ``(None, [], None)`` if the agent offers no thinking level."""
    rows = [o for o in (state or {}).get("configOptions") or [] if isinstance(o, dict)]
    match = next((o for o in rows if o.get("id") == _ACP_THINKING_OPTION_ID), None)
    if match is None:
        match = next(
            (o for o in rows
             if o.get("category") == _ACP_THOUGHT_LEVEL_CATEGORY and isinstance(o.get("id"), str)),
            None,
        )
    if match is None:
        return None, [], None
    option_id = match["id"]
    options, current = _acp_config_option(state, option_id)
    return option_id, options, current


#: Provider prefix of the models MC renders into an agent's own config
#: (``mc-openai`` from render-omp-config.sh / host_provisioning / mc-head).
_MC_MODEL_PROVIDER_PREFIX = "mc-"
#: The name every MC-rendered model carried until 19.10.2026. Old containers
#: still report it until their config is rendered again.
_LEGACY_MODEL_PLACEHOLDER_NAME = "MC model"


def _model_provider(value: str) -> str:
    return value.split("/", 1)[0] if "/" in value else ""


def _model_tail(value: str) -> str:
    """``mc-openai/Model-X`` -> ``Model-X`` (twin of the omp bridge's
    ``acp_model.display_name``)."""
    return value.split("/", 1)[1] if "/" in value else value


def runs_model(reported: str | None, wanted: str | None) -> bool:
    """Is what a program reports the model MC has in mind? MC often holds the
    bare name; then the provider must be one MC rendered, because another one
    can have a model of the same name."""
    if not reported or not wanted:
        return False
    if _model_provider(wanted):
        return reported == wanted
    return _model_tail(reported) == wanted and _model_provider(reported).startswith(_MC_MODEL_PROVIDER_PREFIX)


def _acp_model_offer(state: dict | None) -> tuple[list[dict], str | None]:
    """``([{"value", "label"}, ...], current)`` — the models a headless
    agent may switch to, with an operator-facing label. One source for the
    composer's picker AND ``set_model``, so a model the picker hides can not
    be switched to by hand either.

    Generic over runtimes, two rules:

    * **Label.** For a model MC rendered itself (provider ``mc-*``) the label
      is the model id without the provider — whatever name the config
      carries (old containers say "MC model"). Any other model keeps the name
      the agent reports; without one (or with the old placeholder) it falls
      back to the part after the provider.
    * **Offer.** When the agent offers MC models, only those are offered:
      omp also lists its built-in cloud catalogue (``openai/*``), which runs
      against the vendor with a placeholder key and fails with 401 (live
      19.10.2026). The model currently running always stays in the list, so
      the chip keeps its label and the MC model stays the way back. An agent
      without MC models (another harness, other providers) is not filtered.
    """
    options, current = _acp_config_option(state, "model")
    mc_values = {
        o["value"] for o in options
        if _model_provider(o["value"]).startswith(_MC_MODEL_PROVIDER_PREFIX)
    }
    offer = []
    for o in options:
        value = o["value"]
        if mc_values and value not in mc_values and value != current:
            continue
        name = o.get("name")
        if value in mc_values or not name or name == _LEGACY_MODEL_PLACEHOLDER_NAME:
            label = _model_tail(value)
        else:
            label = name
        offer.append({"value": value, "label": label})
    return offer, current


def can_receive_input(agent) -> bool:
    """Can this agent receive chat text at all? Public,
    exception-free form of ``_target_kind`` — the attachment endpoint asks this
    up front, because a file for an agent that never gets a message
    only costs disk space and is an empty promise."""
    try:
        _target_kind(agent)
        return True
    except InputNotSupportedError:
        return False


async def _wait_for_send_readiness(agent, chat_id: str | None = None) -> None:
    """Readiness gate before typing into a docker agent's pane. Live
    measurement (wave-review) found a real send landing in a session file
    created 27s AFTER a recycler respawn's previous write — the message was
    typed into a pane that was mid-boot, not the running session it looked
    like from the outside. An earlier ping was lost entirely the same way.

    Polls ``capture_pane`` fresh (never cached — this is exactly the kind
    of transient state a cache would hide) up to
    ``_SEND_READINESS_POLL_ATTEMPTS`` times, ``_SEND_READINESS_POLL_INTERVAL_SECONDS``
    apart: returns immediately once ``parse_pane_state`` recognizes ANYTHING
    in the pane — ``"working"`` (queueing a message into a busy turn is
    legit, this gate does NOT block on it — see the queued-draft-prompt fix
    above for why a mid-steer pane still classifies correctly), ``"idle"``,
    or ``"permission_prompt"`` all mean the CLI is responsive and rendering
    something recognizable, i.e. NOT booting. Only ``"unknown"`` (or no pane
    captured at all — container/window not even up yet) blocks: that shape
    is what a booting CLI, a loading-plugins splash, or a tmux window
    mid-respawn all share, and there's no cheap way to tell those apart
    from pane text alone — so this gate treats them identically and keeps
    waiting. Raises ``AgentStartingError`` if the pane never becomes
    readable within the poll budget — the caller must NOT type anything
    into a pane this gate never confirmed as ready.

    ``transcript_active=False`` is passed to ``parse_pane_state`` for the
    same reason ``_pane_is_busy`` uses it (see that function's docstring):
    it only affects whether an ambiguous bare-prompt/queued-draft line
    resolves to ``"working"`` vs ``"idle"`` — and this gate treats both
    identically anyway, so the choice is moot here beyond staying
    consistent with the rest of the module."""
    from app.services.transcript_adapters import adapter_for

    # The pane rules of the respective harness — Claude glyphs do not recognise the
    # omp TUI (and vice versa).
    read_state = adapter_for(agent).parse_pane_state

    for _ in range(_SEND_READINESS_POLL_ATTEMPTS):
        if chat_id:
            # A further Claude chat: its own window (claude_chat_runner).
            pane = await claude_chat_runner.capture_chat_pane(agent.slug, chat_id)
        else:
            pane = await capture_pane(agent)
        if pane is not None:
            status = read_state(pane, False)["status"]
            if status != "unknown":
                return
        await asyncio.sleep(_SEND_READINESS_POLL_INTERVAL_SECONDS)
    raise AgentStartingError()


def _require_further_claude_chat(agent) -> None:
    """A further chat outside the chat daemon runs only as a Claude
    container agent's own window (``claude_chat_runner``), and only while
    the record flag is on. Anything else refuses the chat id
    (``InputNotSupportedError``) instead of acting on the agent's own
    chat."""
    if (
        not getattr(settings, "chat_record_enabled", False)
        or _target_kind(agent) != "docker"
        or (getattr(agent, "harness", None) or "claude") != "claude"
    ):
        raise InputNotSupportedError()


@dataclass(frozen=True)
class MessageDelivery:
    """What the chat daemon says about a message sent with an id
    (ADR-117 §5.2)."""

    message_id: str
    #: The id was known: this call delivered nothing.
    duplicate: bool
    #: ``{"state", "attempt", "reason"?}`` — or None from a daemon that does
    #: not know ids (older image): then a repeat WOULD be delivered again.
    delivery: dict | None


async def send_text(agent, text: str, *, origin: str | None = None,
                    context: str | None = None, chat_id: str | None = None,
                    message_id: str | None = None,
                    stored: bool = False, again: bool = False,
                    written_by: str | None = None) -> ChatReset | MessageDelivery | None:
    """Types ``text`` into the agent's live session.

    ``stored``: the caller has the message in ``chat_sent_messages`` already.
    ``written_by``: who wrote it, for that record only, where ``origin`` (what
    the agent hears) does not say it.

    ``message_id`` (headless/ACP agents only): the sender's id of this
    message. The chat daemon delivers one id once; the call then returns a
    ``MessageDelivery``. Every other path has nothing that could keep the
    promise and returns what it always did. Not used for ``/new``/``/clear``.

    ``chat_id`` (headless omp agents, record flag on — chats slice S2,
    ``acp_chat_chats.resolve_chat``): a further chat of the agent; the
    daemon runs the text in that chat's own session. Claude container
    agents (chats slice S3 item A, ``CHAT_RECORD_ENABLED`` on): the text
    goes into that chat's own window and claude process
    (``claude_chat_runner``), which is opened or resumed first when it is
    not running. None = the agent's own chat, as before. Any other kind of
    agent, and a Claude agent while the record flag is off, refuses it
    (``InputNotSupportedError``).

    ``context`` (headless/ACP agents only, ``chat_run_context``): a block the
    chat daemon puts in front of ``text`` for the model only — what the
    agent's own task run is doing, so the chat answers instead of doing the
    task a second time (round-1 user test t1, MUST-1). Ignored on every other
    path and for ``/new``/``/clear``.

    ``origin`` (headless/ACP agents only): who wrote the text —
    ``ORIGIN_OPERATOR`` for the composer (the router). The chat daemon
    offers "Send again" on a card only for the operator's own text; any
    other caller (Jarvis' voice relay) leaves it unset = unknown = no button. Returns a ``ChatReset``
    when ``text`` was exactly ``/new`` or ``/clear`` — MC turned it into a new
    chat session (headless agents), or passed it on to the agent's own
    command or its terminal — and the caller records who sent it
    (``chat_reset_audit.chat_input_event``); ``None`` otherwise.

    Single-line text is sent as one literal ``tmux send-keys -l`` call; multi-line text is wrapped in
    a bracketed-paste sequence (so the target CLI treats it as one paste
    instead of one line per Enter-triggered send-keys call). BOTH cases are
    followed by a separate ``Enter`` call to submit — a literal ``-l`` send
    only types the text into the TUI's input box, it never submits on its
    own (fix round 4: the single-line path was missing this Enter entirely,
    root cause of messages sitting unsubmitted; the multi-line path already
    had it).

    Docker path, in order: (1) refreshes the agent-recycler's idle marker
    FIRST — see ``_touch_recycler_marker`` — deliberately BEFORE the
    readiness gate below, not after typing like the fire-and-forget keys
    themselves: a gate poll can run for up to ~20s, and without an early
    marker touch the recycler could decide the session is idle and kill it
    WHILE this function is still waiting for it to finish booting, racing
    the very gate meant to protect the send. (2) the readiness gate itself
    (``_wait_for_send_readiness``, raises ``AgentStartingError`` on
    timeout — the router turns that into 409
    ``{"reason":"agent_starting"}``) — never type into a half-booted TUI or
    a plain shell prompt left behind by a mid-respawn container. (3) only
    then the actual keystrokes."""
    blocked = _blocked_install_command(text)
    if blocked is not None:
        # Checked before ANY harness-specific dispatch (ACP/docker/Boss) —
        # the one property that makes this guard harness-neutral: nothing
        # below this line has run yet, so no pane was touched, no recycler
        # marker refreshed, no ACP prompt sent.
        raise InstallCommandBlockedError(blocked)
    if not stored:
        from app.services import chat_messages

        await chat_messages.refuse_paused(agent, chat_id)

    kind = _target_kind(agent)
    if getattr(agent, "place_id", None) is not None and kind not in _ACP_KINDS:
        # A place runs only its chat daemon: no pane, no container of an
        # agent, nothing below but the headless branch may reach it (ADR-121).
        raise InputNotSupportedError()
    slug = agent.slug
    chat_target: str | None = None
    if chat_id and kind not in _ACP_KINDS:
        _require_further_claude_chat(agent)
        switch = claude_chat_runner.session_switch_command(text)
        if switch:
            # Typed into the chat's claude, ``/clear`` (and ``/reset``,
            # ``/resume``, ``/branch`` …) would move it to another session;
            # the chat's pin would still name the old file and the next
            # restart would resume that one — everything after the switch
            # silently lost. The one gate for it: refused with a clear
            # answer until MC turns it into a new chat (as the omp path does).
            raise SessionCommandBlockedError(switch)
        # Opens (or resumes) the chat's own claude before anything is typed;
        # its errors (``ClaudeChatRunnerError``: chat not found, start failed)
        # reach the caller.
        chat_target = await claude_chat_runner.open_chat(agent, chat_id)

    if kind in _ACP_KINDS:
        # Headless: no window, no readiness gate, no recycler marker
        # (the chat daemon IS the session — it does not get cleaned up). The
        # turn keeps running asynchronously in the daemon; ``ok:true`` only means
        # "accepted", just like the Enter sent on the TUI path.
        #
        # ``mode="queue"``: if a turn is running, the daemon holds the
        # message back and delivers it as soon as the turn ends — a
        # follow-up message, as the composer shows it as "queued".
        # Before, it refused ("a turn is already running"), and the message shown as
        # queued was gone (operator finding 09.10.2026).
        # Steering MID-turn does not exist over ACP: a second
        # ``session/prompt`` aborts the running turn in omp.
        # The one-argument call when no further chat is named: the wire and
        # every caller stay as before the chats slice.
        transport = transport_for(agent, chat_id=chat_id) if chat_id else transport_for(agent)
        reset_command = await _acp_session_reset_command(agent, text)
        if reset_command and not reset_command[2]:
            word, state, _own = reset_command
            # Names this request in the daemon's card and its ``resets``
            # record; the audit completes the activity event by it
            # (chat_reset_audit). A reset without it is "not sent by MC".
            request_id = uuid.uuid4().hex
            answer = await transport.new_session(mode="queue", request_id=request_id)
            if not answer.get("ok"):
                # Refused (``queue_full`` already shows as a card): nothing
                # was reset, nothing to record.
                _raise_for_acp_refusal(answer.get("error"), slug, answer)
                return None
            previous = bounded_id(answer.get("previousSessionId")) \
                or bounded_id((state or {}).get("sessionId"))
            reset = ChatReset(
                command=f"/{word}",
                previous_session_id=previous,
                queued=bool(answer.get("queued")),
                request_id=request_id,
                queue_id=bounded_id(answer.get("queueId")),
            )
            # A log line too: the activity event is written by the caller
            # (the router knows who sent it).
            logger.info("acp chat: reset %s accepted (slug=%s, previous=%s, queued=%s, "
                        "request=%s)", reset.command, slug, reset.previous_session_id,
                        reset.queued, request_id)
            return reset
        # ``context`` only when set: a transport (or test double) without the
        # parameter keeps working, and the wire stays byte-identical.
        extra = {"context": context} if context else {}
        kept = None
        if not stored:
            from app.services import chat_messages

            kept = await chat_messages.keep_for_agent(
                agent, chat_id, text, origin=written_by or origin, message_id=message_id)
        if message_id or kept:
            extra["message_id"] = message_id or kept.message_id
        if again:
            extra["again"] = True
        answer = await transport.prompt(text, mode="queue", origin=origin, **extra)
        if kept and answer.get("error") == "not_recorded" and not message_id:
            # Its book of ids cannot be written, so nothing was done, for
            # certain. The id was MC's idea, not the sender's: without it the
            # message goes out as it does with the chat core off.
            extra.pop("message_id")
            await chat_messages.goes_without_id(kept)
            answer = await transport.prompt(text, mode="queue", origin=origin, **extra)
            if not answer.get("ok"):
                await chat_messages.refused_without_id(kept)
        elif kept:
            await chat_messages.noted_for_agent(kept, answer)
        if not answer.get("ok"):
            # The only thing that comes back here is a refusal the daemon already shows
            # as a card (``queue_full``); every other one becomes an exception.
            _raise_for_acp_refusal(answer.get("error"), slug, answer)
            return None
        duplicate = answer.get("duplicate") is True
        if not duplicate and getattr(agent, "place_id", None) is None:
            # Keyed by agent: a chat's own place (whose stand-in carries the id
            # of the agent it was begun on) is never that agent's anchor (ADR-121).
            note_sent(str(getattr(agent, "id", "") or slug), text)
        if reset_command and not duplicate:
            # The agent's OWN ``/new``/``/clear``: it runs it, MC records who
            # sent it (the daemon's ``resets`` names no session change then).
            return ChatReset(command=f"/{reset_command[0]}", previous_session_id=None,
                             queued=False, handled_by=HANDLED_BY_HARNESS)
        if message_id:
            delivery = answer.get("delivery")
            return MessageDelivery(message_id, duplicate,
                                   delivery if isinstance(delivery, dict) else None)
        return None

    if kind == "docker":
        from app.services.transcript_adapters import PANE_PROBED_HARNESSES

        if not chat_target:
            # The recycler watches window 0 only: a further chat's traffic
            # must not keep the agent's own session from being recycled.
            await _touch_recycler_marker(slug)
        if getattr(agent, "harness", None) in PANE_PROBED_HARNESSES:
            # The gate reads the pane with the rules of THIS harness. As long as there
            # were only Claude rules, a foreign TUI never satisfied them — the omp agent
            # was thereby permanently unreachable (every send: 409
            # agent_starting; operator finding 19.08.2026).
            #
            # Who gets the gate is NOT decided here but falls out of the
            # adapter registration: a harness with an adapter has a probe,
            # so the gate can make a statement. Two rounds had each
            # independently built a list of their own for this (one derived from the
            # effort levels — a DIFFERENT question, one hand-maintained);
            # when merged they promptly drifted apart.
            #
            # openclaude demonstrably satisfies the Claude markers: cross-checked on the REAL
            # pane of an openclaude agent (read only, nothing
            # typed) — ``parse_pane_state`` returns ``idle`` there, the footer
            # shows ``esc to interrupt`` like in Claude Code.
            #
            # Harnesses WITHOUT an adapter (kimi) stay out: no statement
            # about readiness is better than a false refusal.
            if chat_target:
                await _wait_for_send_readiness(agent, chat_id)
            else:
                # The agent's own window: the call as before the chats slice.
                await _wait_for_send_readiness(agent)
        if "\n" in text:
            pasted = f"{_BRACKETED_PASTE_START}{text}{_BRACKETED_PASTE_END}"
            await _run_docker_exec(_docker_argv(slug, "-l", "--", pasted, target=chat_target))
        else:
            await _run_docker_exec(_docker_argv(slug, "-l", "--", text, target=chat_target))
        await _run_docker_exec(_docker_argv(slug, "Enter", target=chat_target))
        if not chat_target:
            # The live-preview anchor of the agent's DEFAULT chat (keyed by
            # agent): a further chat's text is not its anchor.
            note_sent(str(getattr(agent, "id", "") or slug), text)
        return _terminal_reset(text)

    # kind == "boss" — same shape as the docker path (literal text, multi-line
    # as one bracketed paste, then a named Enter), delivered by the bridge via
    # tmux send-keys and acknowledged (see _send_boss_keys).
    if "\n" in text:
        typed = f"{_BRACKETED_PASTE_START}{text}{_BRACKETED_PASTE_END}"
    else:
        typed = text
    await _send_boss_keys([{"literal": typed}, {"named": "Enter"}])
    note_sent(str(getattr(agent, "id", "") or slug), text)
    return _terminal_reset(text)


def _terminal_reset(text: str) -> ChatReset | None:
    """A ``/new``/``/clear`` typed into a TUI agent's terminal: its CLI runs
    it (the chat follows the new transcript as a rollover). MC cannot tell
    the new session, but it records who sent it (incident 21.10.2026)."""
    word = _session_clearing_word(text)
    if word is None:
        return None
    return ChatReset(command=f"/{word}", previous_session_id=None, queued=False,
                     handled_by=HANDLED_BY_TERMINAL)


# What was last typed per agent — for the sessions chat's live preview.
# It only shows what is on the screen AFTER the job; until the job
# shows up in the transcript (for omp only at the end of the
# turn), the typed text is the only anchor. In-process is enough: the
# backend runs with one worker, send router and tailer share the
# process. Live 03.09.2026: without an anchor the preview showed 2.5 KB of old
# history including the echo of the job.
_LAST_SENT: dict[str, str] = {}


def note_sent(agent_id: str, text: str) -> None:
    _LAST_SENT[agent_id] = text


def pop_last_sent(agent_id: str) -> str | None:
    return _LAST_SENT.pop(agent_id, None)


def _control_transport(agent, chat_id: str | None):
    """The control channel for one chat: ``chat_id`` = a further chat of the
    agent (resolved by ``acp_chat_chats.resolve_chat``), None = the agent's
    own chat — the one-argument call, exactly as before the chats slice."""
    return transport_for(agent, chat_id=chat_id) if chat_id else transport_for(agent)


def _further_claude_chat_target(agent, chat_id: str) -> str:
    """The tmux window of a further Claude chat (``claude_chat_runner``),
    behind the same gate as ``send_text``."""
    _require_further_claude_chat(agent)
    return claude_chat_runner.chat_target(agent.slug, chat_id)


async def clear_queue(agent, *, chat_id: str | None = None) -> list[str]:
    """Fetches back the held follow-up messages of a headless agent
    (daemon op ``queue_clear``) and returns their texts, oldest
    first — the composer puts them back into the input field (withdraw,
    edit, stop). The list comes from the DAEMON, not from the browser's
    echo: what has already started as a turn does not come back twice.

    ``InputNotSupportedError`` for TUI agents (there ``Up`` fetches the
    CLI's queue back, ``send_keys``) and for a daemon that
    does not know the op yet.

    ``chat_id``: a further chat (its own held messages); None = the agent's
    own chat."""
    if _target_kind(agent) not in _ACP_KINDS:
        raise InputNotSupportedError()
    answer = await _control_transport(agent, chat_id).queue_clear()
    if not answer.get("ok"):
        if answer.get("error") == "unknown_op":
            raise InputNotSupportedError()
        logger.warning(
            "acp chat: queue_clear refused (slug=%s): %s",
            getattr(agent, "slug", None), answer.get("error"),
        )
        return []
    from app.services import chat_messages

    chat_messages.note_queue_cleared(agent, chat_id, answer.get("dropped") or [])
    texts: list[str] = []
    for job in answer.get("dropped") or []:
        if not isinstance(job, dict):
            continue
        if job.get("kind") == "new_session":
            texts.append("/new")
        elif job.get("text"):
            texts.append(str(job["text"]))
    return texts


async def send_keys(agent, keys: list[str], *, chat_id: str | None = None) -> None:
    """Sends a sequence of allowlisted control keys. Validates every key
    against ``ALLOWED_KEYS`` before delivering any of them (raises
    ``ValueError`` on the first non-allowlisted key) — a partially-applied
    keystroke sequence would be worse than rejecting the whole request.

    ``chat_id``: a further chat — headless: that chat's ``cancel``; a
    further Claude chat: its own window. None = the agent's own chat."""
    for key in keys:
        if key not in ALLOWED_KEYS:
            raise ValueError(f"key not allowlisted: {key!r}")

    kind = _target_kind(agent)
    slug = agent.slug

    if kind in _ACP_KINDS:
        # The composer's stop button sends exactly ``["Escape"]`` — over ACP that is
        # a ``cancel``. Every other key (Enter, digits, y/n)
        # belongs to a TUI that does not exist here: an honest 409 instead of
        # a keystroke into nothing.
        if keys == ["Escape"]:
            await _control_transport(agent, chat_id).cancel()
            return
        raise InputNotSupportedError()

    target = _further_claude_chat_target(agent, chat_id) if chat_id else None

    if kind == "docker":
        for key in keys:
            if key in _TMUX_NAMED_KEYS:
                await _run_docker_exec(_docker_argv(slug, key, target=target))
            else:
                await _run_docker_exec(
                    _docker_argv(slug, "-l", "--", ALLOWED_KEYS[key], target=target)
                )
        return

    # kind == "boss" — one acknowledged send_keys batch (see _send_boss_keys).
    await _send_boss_keys([_boss_key_item(key) for key in keys])


async def set_effort(agent, level: str, *, chat_id: str | None = None) -> None:
    """Switches a cli-bridge agent's effort level via ``/effort <level>``
    (direct CLI argument — see module docstring for why the ``/model``
    picker's Left/Right/``s`` sequence was NOT used despite that being
    Phase-0's assumed path). Docker/cli-bridge only in v1: Boss and every
    other host agent raise ``InputNotSupportedError`` (no pane probe exists
    for them — mirrors ``pane_state.capture_pane``'s own v1 scope).

    Validates ``level`` against ``ALLOWED_EFFORT_LEVELS`` before doing
    anything (raises ``ValueError``, matching ``send_keys``'s allowlist-first
    convention), then BOTH gates mirrored from ``effort_capabilities`` —
    does the harness know ``/effort``, and does the agent's MODEL know levels?
    Both times ``InputNotSupportedError`` (409), so a direct
    POST cannot type what the UI does not even offer. Then a
    PREFLIGHT: refuses to send anything at all into a
    pane that's mid-turn (``working``) or showing an open
    ``permission_prompt`` — raises ``AgentBusyError`` untouched (wave-review
    I-1). ``Escape`` is this app's INTERRUPT key, not a neutral cleanup
    keystroke: sending ``/effort`` into a working turn only queues it (it
    fires later as a garbage prompt once the turn finishes), and an Escape
    "cleanup" against a working pane would silently abort real work in
    progress or dismiss a live permission prompt instead of tidying up a
    stray autocomplete.

    Once past the preflight, sends the command as one literal ``-l --`` call
    plus a separate submitting ``Enter`` (same two-call shape as
    ``send_text``'s single-line path). Unlike ``send_text``/``send_keys``,
    delivery here is NOT fire-and-forget: the command is polled for its own
    inline confirmation before this returns success. Two distinct failure
    modes:
    - The CLI EXPLICITLY declined the switch (``"Kept effort level as
      <X>"``, live-verified on a container agent — see ``EffortSwitchRejectedError``'s
      docstring for the investigation) -> that error, immediately, carrying
      the CLI's own message. No Escape cleanup — the CLI already answered
      and left the pane in a normal ready state.
    - Verification simply times out (no confirmation, no explicit
      rejection, seen) -> a FRESH pane capture decides whether ``Escape``
      cleanup is safe — sent only if that fresh capture is NOT
      ``working``/``permission_prompt`` (same I-1 reasoning: the pane may
      have started a real turn in the gap since the preflight passed) —
      before raising ``EffortSwitchFailedError``. When no pane can be
      captured at all (container/window gone), Escape is sent regardless —
      there's no live process left to interrupt, matching
      ``_run_docker_exec``'s own fail-silent contract for a target that no
      longer exists.

    ``chat_id``: a further chat — only headless agents switch one (its own
    session's ``config``); every typing path refuses it
    (``InputNotSupportedError``) instead of switching the agent's own
    chat."""
    if getattr(agent, "sealed", False) is True:
        # A sealed place thinks as its row says (``sealed_thinking``, set by
        # the admin, rendered at provision); a level from the chat would send
        # omp's ``reasoning_effort`` the guard's body rule does not allow.
        raise InputNotSupportedError()
    if headless_chat_kind(agent) is not None:
        # Headless: the level ladder comes from the state of THIS agent
        # (thinking-level row of ``configOptions``), not from a harness table —
        # the same source the chip in the composer is built from.
        await _set_effort_acp(agent, level, chat_id=chat_id)
        return
    if chat_id:
        raise InputNotSupportedError()

    harness = getattr(agent, "harness", None)
    # Against the ladder of THIS harness, not blanket against the one of Claude
    # Code: ``ultracode`` does not exist in openclaude, and the CLI would reject it
    # with "Invalid argument" — so we do not even type it
    # into its input. For an unknown harness the broadest known
    # list stays, so a nonsensical value still stands out as a BAD
    # REQUEST (422) and does not first hang at the harness gate (409) —
    # the order is the previous one.
    if level not in (effort_levels_for(harness) or ALLOWED_EFFORT_LEVELS):
        raise ValueError(f"effort level not allowlisted: {level!r}")

    kind = _target_kind(agent)
    if not effort_levels_for(harness):
        # Mirror of the capabilities gate: even if a client hits the endpoint
        # directly, we type no /effort into a foreign CLI.
        raise InputNotSupportedError()

    if kind == "boss":
        await _set_effort_boss(agent, level)
        return

    if harness == "omp":
        await _set_effort_omp(agent, level)
        return

    slug = agent.slug

    # Second mirror, since 20.08.2026: the MODEL gate from
    # ``effort_capabilities``. Without it the docstring claim "mirror
    # of the capabilities gate" was only half true — a direct POST
    # /chat/effort {"level":"high"} for an agent on a model
    # without effort levels got through both previous checks and typed
    # ``/effort high`` into the live pane. The level then lands in the
    # settings.json and the model ignores it — exactly the lying
    # display the gate was built against. Same source, same
    # cache key (model included) as in the capabilities path, so
    # no additional throwaway window.
    #
    # ``supported is None`` (cold cache, lock, probe failed) stays
    # DELIBERATELY allowed — identical to the capabilities gate: "not yet
    # determined" is no reason to refuse a working switch.
    model = await asyncio.to_thread(_persisted_model, slug)
    support = await discover_effort_support(agent, model)
    if support.get("supported") is False:
        raise InputNotSupportedError()

    if await _pane_is_busy(agent):
        raise AgentBusyError()

    await _run_docker_exec(_docker_argv(slug, "-l", "--", f"/effort {level}"))
    await _run_docker_exec(_docker_argv(slug, "Enter"))

    if not await _verify_effort_applied(agent, level):
        if not await _pane_is_busy(agent):
            await _run_docker_exec(_docker_argv(slug, "Escape"))
        raise EffortSwitchFailedError()


async def _acp_state(agent, chat_id: str | None = None) -> dict | None:
    """The daemon state of one chat: ``chat_id`` = that further chat's own
    file, None = the agent's own chat (exactly the read it always was)."""
    if chat_id:
        return await asyncio.to_thread(read_further_chat_state, agent, chat_id)
    return await asyncio.to_thread(read_acp_chat_state, agent)


async def _set_effort_acp(agent, level: str, chat_id: str | None = None) -> None:
    """Thinking level of a headless agent: ``config id=<thinking-level row>``
    (omp ``thinking``, Hermes ``reasoning_effort`` — ``_acp_thinking_option``).

    No typing, no reading back from the pane, no cleanup Escape — the daemon
    ANSWERS whether the setting arrived (``ok:true`` with the new
    ``configOptions``). So the whole verification machinery of the
    TUI paths drops away, and with it ``EffortSwitchFailedError``: here there is only
    accepted or refused.

    Two gates before it, both mirrors of the capabilities:
    - no state file / no thinking-level options -> the chip is not
      there at all, so a direct POST must not switch anything either
      (``InputNotSupportedError`` -> 409).
    - a level this agent does not offer -> ``ValueError`` (422),
      the same convention as the allowlist of the TUI paths.

    ``chat_id``: both gates read THAT chat's state — a further chat may run
    another model with other levels than the agent's own chat."""
    state = await _acp_state(agent, chat_id)
    option_id, options, _current = _acp_thinking_option(state)
    levels = [o["value"] for o in options]
    if option_id is None or not levels:
        raise InputNotSupportedError()
    if level not in levels:
        raise ValueError(f"effort level not allowlisted: {level!r}")

    answer = await _control_transport(agent, chat_id).config(option_id, level)
    if not answer.get("ok"):
        raise EffortSwitchRejectedError(
            str(answer.get("detail") or answer.get("error") or "rejected")
        )


async def set_model(agent, name: str) -> None:
    """Model switch of a headless agent: ``config id=model``.

    The composer sends a model switch as text today (``/model X``) —
    that works unchanged over ACP, omp runs slash commands in
    ``session/prompt``. This function is the CLEAN way next to it: it
    sets the option directly, without the detour via a turn, and is the
    docking point for a later ``/chat/model`` endpoint (today there is
    none — the composer stays with the text).

    A refused switch (``ok:false``, e.g. unknown model) does NOT raise
    here: the daemon writes a ``chat_error`` line for it, which appears in the
    chat as a red card with a code (specification, probe 5). A
    second error message without a code would only be noise."""
    if headless_chat_kind(agent) is None or getattr(agent, "sealed", False) is True:
        raise InputNotSupportedError()

    state = await asyncio.to_thread(read_acp_chat_state, agent)
    options, _current = _acp_model_offer(state)
    values = [o["value"] for o in options]
    if values and name not in values:
        raise ValueError(f"model not offered by this agent: {name!r}")

    answer = await transport_for(agent).config("model", name)
    if not answer.get("ok"):
        logger.warning(
            "acp chat: model switch refused (slug=%s, model=%s): %s",
            getattr(agent, "slug", None), name, answer.get("error"),
        )


class QuestionOpenError(Exception):
    """P3: the mode cannot change while a question card is open — the open
    request would never be answered and the turn would hang (live
    13.10.2026)."""


class ElicitationNotPendingError(Exception):
    """P3: the question is no longer open — already answered (another
    tab, double tap), its turn is over (omp gave up, stop) or the
    chat daemon was restarted. A clear refusal, not an error."""


#: The three answers omp understands on ``elicitation/create``.
ELICITATION_ACTIONS = ("accept", "decline", "cancel")


#: What an open request of a chat can be called: a question, or a permission
#: (its turn and call, or a number of its own).
REQUEST_ID = r"el-[0-9a-f]{12}|perm[:-][A-Za-z0-9_.:-]{1,195}"


def is_permission(request_id: str) -> bool:
    return request_id.startswith("perm")


async def answer_elicitation(
    agent, elicitation_id: str, action: str, content: dict | None = None,
    *, chat_id: str | None = None, seen: str | None = None, if_known: bool = False,
) -> dict:
    """The operator's answer to a question card (P3) -> ``answer`` op
    of the chat daemon -> JSON-RPC answer to omp. Returns the status
    (``answered`` / ``declined`` / ``cancelled``).

    Only headless agents (ACP) have such cards. ``ValueError`` (422) for
    an answer that does not fit the question — the daemon checks it against the
    schema before omp sees it. ``ElicitationNotPendingError`` (409) when
    the card is no longer open. Returns ``{"status", "stopped"}`` —
    ``stopped`` is true when ``cancel`` on the plan approval stopped the
    turn. ``chat_id``: the further chat the card belongs to (its own
    session holds the question); None = the agent's own chat. A further
    chat whose session is not open (``chat_not_open``) holds no open card
    either — the same ``ElicitationNotPendingError``. ``seen``: which
    question was shown (``chat_messages.keep_answer``, its refusals, and
    ``if_known``)."""
    if headless_chat_kind(agent) is None:
        raise InputNotSupportedError()
    if action not in ELICITATION_ACTIONS:
        raise ValueError(f"unknown action: {action!r}")
    if action == "accept" and not isinstance(content, dict):
        raise ValueError("accept needs content")

    from app.services import chat_messages

    if is_permission(elicitation_id) and action == "accept" and seen is None:
        # Whichever way it comes: nobody allows what he may not have seen.
        raise chat_messages.Refused("question_changed")
    kept = await chat_messages.keep_answer(agent, chat_id, f"req:{elicitation_id}", action, content, seen=seen, if_known=if_known)
    try:
        answer = await _control_transport(agent, chat_id).answer(
            elicitation_id, action, content if action == "accept" else None
        )
    except Exception:  # noqa: BLE001 — it may have arrived
        await chat_messages.answer_went_out(kept, taken=False)
        raise
    if not answer.get("ok"):
        await chat_messages.forget_answer(kept)
    else:
        await chat_messages.answer_went_out(kept, taken=True)
        return {
            "status": str(answer.get("status") or "answered"),
            "stopped": bool(answer.get("stopped")),
        }
    error = answer.get("error")
    if error in ("not_pending", "chat_not_open"):
        raise ElicitationNotPendingError()
    if error in ("bad_content", "bad_action"):
        raise ValueError(str(answer.get("detail") or error))
    _raise_for_acp_refusal(error, getattr(agent, "slug", ""))
    raise AcpChatRefusedError(str(error or "unknown"))  # _raise_for_acp_refusal only returns for card refusals


async def open_now(agent, *, chat_id: str | None = None) -> None:
    """The next try to start the chat's program comes now (``open``).
    :class:`AcpChatRefusedError` ``nothing_to_open`` when none is waited for."""
    if headless_chat_kind(agent) is None:
        raise InputNotSupportedError()
    answer = await _control_transport(agent, chat_id).open_now()
    if answer.get("ok"):
        return
    _raise_for_acp_refusal(answer.get("error"), getattr(agent, "slug", ""), answer)
    raise AcpChatRefusedError(str(answer.get("error") or "unknown"), answer)


#: The mode without plan. Going back to it is never refused here: a chat
#: whose agent offers no modes any more would keep every message out
#: (docs/specs/chat-over-acp.md, "What the operator chose holds").
RESTING_MODE = "default"


async def set_mode(agent, mode: str, *, chat_id: str | None = None) -> None:
    """Plan mode on/off (P3): ``config id=mode``. Only values the agent
    reports itself in ``configOptions[id=mode]`` (omp: ``default`` and — when
    plan mode is on in its settings — ``plan``). Without a reported
    mode there is no switch -> ``InputNotSupportedError`` (409)."""
    if headless_chat_kind(agent) is None:
        raise InputNotSupportedError()
    # A further chat's own offer; the agent's chat's while it has none yet.
    state = await _acp_state(agent, chat_id) if chat_id else None
    options, _current = _acp_config_option(state or await _acp_state(agent), "mode")
    values = [o["value"] for o in options]
    if len(values) < 2 and mode != RESTING_MODE:
        raise InputNotSupportedError()
    if mode not in values and mode != RESTING_MODE:
        raise ValueError(f"mode not offered by this agent: {mode!r}")
    answer = await _control_transport(agent, chat_id).config("mode", mode)
    if not answer.get("ok"):
        error = answer.get("error")
        # Mid-turn or with an open question the daemon refuses —
        # also for a direct API call, not only at the chip.
        if error == "question_open":
            raise QuestionOpenError()
        if error == "busy":
            raise AgentBusyError()
        # Otherwise the daemon shows the refusal itself as a ``chat_error`` card;
        # the composer still has to know that the chip did not flip.
        raise AcpChatRefusedError(str(error or "rejected"), answer)


async def mode_capabilities(agent) -> dict[str, object]:
    """``{"modeOptions": [{"value", "name"}], "mode": str|None}`` for the
    mode chip in the composer. Empty for every agent without an ACP chat and for
    one that reports fewer than two modes — a switch with one
    position would be useless (K3). Never raises."""
    if headless_chat_kind(agent) is None:
        return {"modeOptions": [], "mode": None}
    state = await asyncio.to_thread(read_acp_chat_state, agent)
    options, current = _acp_config_option(state, "mode")
    if len(options) < 2:
        return {"modeOptions": [], "mode": None}
    return {
        "modeOptions": [
            {"value": o["value"], "name": o.get("name") or o["value"]} for o in options
        ],
        "mode": current,
    }


async def _set_effort_omp(agent, level: str) -> None:
    """omp variant of ``set_effort`` (02.09.2026): presses Shift+Tab
    (``BTab``) until the status line shows the wanted level.

    - ONE capture for preflight AND current level: ``⟦esc⟧`` in the pane means
      a working turn -> ``AgentBusyError`` (Shift+Tab during a turn
      would change the level, but we do not want to send keys into a
      working pane — same I-1 rule as for Claude).
    - No pane / no status line -> ``InputNotSupportedError`` (the TUI
      is booting or the window is missing; without a display nothing can be verified).
    - Already there -> no keystroke.
    - Otherwise per press: ``BTab``, wait briefly, capture, read the status line.
      Hit -> done. After ``_OMP_THINKING_RING_MAX_PRESSES`` without a hit
      -> ``EffortSwitchFailedError``. NO Escape cleanup: there is no
      half command in the input field, Escape would be omp's INTERRUPT here.
    - Persistence: the switch via Shift+Tab only applies to the running
      session — every task relaunch (bridge.py respawns the window) starts
      again with ``defaultThinkingLevel`` from omp's settings.json. So
      the level is also written there (also for "already there": the
      status line says nothing about the file). Exception ``off``: omp's
      own settings enum does not know it as a default (the CLI never persists
      it itself) — session-only like max/ultracode for Claude.
    """
    from app.services.omp_chat import status_line_thinking_level

    slug = agent.slug
    pane = await capture_pane(agent)
    if pane is not None and _omp_pane_busy(agent, pane):
        raise AgentBusyError()
    current = status_line_thinking_level(pane)
    if current is None:
        raise InputNotSupportedError()

    if current != level:
        for _ in range(_OMP_THINKING_RING_MAX_PRESSES):
            await _run_docker_exec(_docker_argv(slug, "BTab"))
            await asyncio.sleep(_EFFORT_VERIFY_DELAY_SECONDS)
            current = status_line_thinking_level(await capture_pane(agent))
            if current == level:
                break
        else:
            raise EffortSwitchFailedError()

    if level != "off":
        await _persist_omp_thinking_level(slug, level)


def _omp_pane_busy(agent, pane: str) -> bool:
    from app.services.transcript_adapters import adapter_for

    return adapter_for(agent).parse_pane_state(pane, False)["status"] in _BUSY_PANE_STATUSES


async def _persist_omp_thinking_level(slug: str, level: str) -> None:
    """Writes ``defaultThinkingLevel`` into omp's settings.json IN the container
    (JSON merge, other keys stay). Fail-silent like
    ``_run_docker_exec``: the session switch already happened and is
    verified; a missing persistence only costs the default on the
    next relaunch, not a false success."""
    script = (
        "import json, os, pathlib\n"
        f"p = pathlib.Path({_OMP_SETTINGS_PATH!r})\n"
        "p.parent.mkdir(parents=True, exist_ok=True)\n"
        "try:\n"
        "    data = json.loads(p.read_text())\n"
        "except Exception:\n"
        "    data = {}\n"
        f"data['defaultThinkingLevel'] = {level!r}\n"
        "tmp = p.with_suffix('.tmp')\n"
        "tmp.write_text(json.dumps(data, indent=2) + '\\n')\n"
        "os.replace(tmp, p)\n"
    )
    argv = [
        "docker", "exec", "-u", "agent", f"mc-agent-{slug}",
        "python3", "-c", script,
    ]
    try:
        result = await asyncio.to_thread(subprocess.run, argv, capture_output=True, timeout=5)
        if result.returncode != 0:
            logger.warning(
                "omp thinking level persist failed for %s: %s",
                slug, result.stderr.decode(errors="replace").strip()[:200],
            )
    except Exception as exc:  # noqa: BLE001 — fail-silent, see docstring
        logger.warning("omp thinking level persist failed for %s: %s", slug, exc)


def _read_since(path: Path, offset: int | None) -> tuple[int, str]:
    """Reads the GROWTH of a transcript file from ``offset`` and returns
    ``(new_offset, text)``. Blocking — the caller wraps it in
    ``asyncio.to_thread``.

    ``offset is None`` means "this file seen for the first time, and we
    do not know how big it was when the command was sent". Then the
    CURRENT state is taken as the zero point and nothing is read: everything before
    could stem from an earlier switch, and reading an old
    "Set effort level to <X>" or "Kept effort level as <X>" line as
    our own result is the more expensive mistake (false 204 or
    false rejection) than a missed confirmation — that falls back to
    409, i.e. to the honest side. Concerns exactly two cases:
    rollover in the middle of the switch and the stat race on the baseline read.
    """
    size = path.stat().st_size
    if offset is None or offset > size:  # None = first sighting; > = file truncated
        return size, ""
    if size == offset:
        return offset, ""
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    return offset + len(data), data.decode("utf-8", errors="replace")


async def _set_effort_boss(agent, level: str) -> None:
    """Boss variant of ``set_effort`` (19.08.2026, operator: chip without
    function for Boss). No pane channel — hence:

    - PREFLIGHT via the transcript instead of the pane: mtime fresh AND the turn
      is still running (last content line is not a plain answer) -> busy.
      Typed into a working TUI, /effort would only queue as a garbage prompt
      — exactly the Docker preflight reasoning.
    - TYPING via the WS bridge (same frame separation as send_text).
    - VERIFY via the TRANSCRIPT: /effort writes its confirmation as a
      local-command-stdout line into the session file (R12b, same CLI).
      Only what is added after the file size noted beforehand is read —
      the same stale-line lesson as for the pane verify (18.08.).
    - NO Escape on timeout: without a pane "safe to Escape" cannot be
      determined, and an Escape into the operator's working Boss would abort real
      work. A possibly queued /effort is the lesser evil.
    """
    from app.services.transcript_chat import (  # lazy: avoid an import cycle
        ChatTailerManager, find_active_session, resolve_transcript_dir,
    )

    tdir = resolve_transcript_dir(agent)
    if tdir is None:
        raise InputNotSupportedError()
    active = await asyncio.to_thread(find_active_session, tdir)
    baseline_path: Path | None = None
    # None means "size unknown", NOT 0 (review 20.08.2026): before, the
    # OSError branch only set the size to 0 and left the path in place —
    # the verify loop then read the file from byte 0 and took a
    # "Set effort level to <X>" line from an hour ago for its own
    # confirmation (204 without effect); conversely an old "Kept effort
    # level as <X>" triggered a rejection for a switch that had worked.
    baseline_size: int | None = None
    if active is not None:
        baseline_path = active[0]
        try:
            stat = await asyncio.to_thread(baseline_path.stat)
            baseline_size = stat.st_size
            fresh = (time.time() - stat.st_mtime) < 20
            ended = await asyncio.to_thread(
                ChatTailerManager._transcript_suggests_turn_ended, baseline_path
            )
            if fresh and not ended:
                raise AgentBusyError()
        except OSError:
            baseline_size = None

    await _send_boss_keys([{"literal": f"/effort {level}"}, {"named": "Enter"}])

    marker = f"effort level to {level}"
    confirmed_dialog = False
    # Per file the byte position up to which it has already been read. Only
    # the GROWTH is read and it is accumulated — never the whole
    # file (review 20.08.2026): Boss's real transcript directory has 53
    # files / 981 MB, the largest 124.9 MB. Without a known baseline path
    # EVERY one of the 24 rounds used to do a full read_text, i.e. ~3 GB
    # of reading and 24 consecutive ~125 MB allocations in ONE
    # POST /chat/effort — on a Docker VM with a 5 GB cap.
    # Accumulated instead of checked per round, so the confirmation line is
    # also found when it was cut between two polls.
    offsets: dict[Path, int] = {}
    if baseline_path is not None and baseline_size is not None:
        offsets[baseline_path] = baseline_size
    fresh_parts: list[str] = []
    for attempt in range(_EFFORT_VERIFY_ATTEMPTS * 2):  # the transcript is slower than the pane
        await asyncio.sleep(_EFFORT_VERIFY_DELAY_SECONDS)
        if attempt == 2 and not confirmed_dialog:
            # Without a pane the confirmation dialog (see _verify_effort_applied)
            # is not visible — after ~1.5s without a transcript confirmation it is
            # answered blindly ONCE with Enter (option "Yes" is preselected).
            # If there is no dialog, the Enter on an empty input field is a
            # no-op. Residual risk, documented: a draft half typed in the terminal
            # would be sent — accepted, because the operator has just triggered the
            # switch themselves and the input field has to be free for it
            # anyway.
            confirmed_dialog = True
            await _send_boss_keys([{"named": "Enter"}])
            continue
        try:
            current = await asyncio.to_thread(find_active_session, tdir)
        except OSError:
            continue
        if current is None:
            continue
        path = current[0]
        try:
            offsets[path], zuwachs = await asyncio.to_thread(
                _read_since, path, offsets.get(path)
            )
        except OSError:
            continue
        if zuwachs:
            fresh_parts.append(zuwachs)
        fresh_text = "".join(fresh_parts)
        if marker in fresh_text:
            return
        rejected = _EFFORT_REJECTED_RE.search(fresh_text)
        if rejected is not None:
            raise EffortSwitchRejectedError(rejected.group(0))
    raise EffortSwitchFailedError()


async def _pane_is_busy(agent) -> bool:
    """True if the agent's pane shows a working turn or an open permission
    prompt.

    ``transcript_active=False`` is passed deliberately, NOT as a "trust the
    pane" shortcut but because it's the choice that keeps the check honest:
    ``parse_pane_state``'s spinner rule (``"esc to interrupt"`` anywhere in
    the pane -> ``working``) is the reliable working-detector for a docker
    agent — it fires independently of ``transcript_active`` and is checked
    BEFORE the ambiguous rule this parameter affects. That ambiguous rule
    (a plain input-prompt marker with NO spinner) only gets reached when the
    spinner rule already didn't match, i.e. there is no visible sign of an
    active turn — the CLI shows ``esc to interrupt`` whenever it's actually
    working. Forcing ``transcript_active=True`` here would make that
    fallback rule always resolve to ``"working"``, since a genuinely idle
    Claude Code pane's input line is ALSO just a plain ``❯ `` prompt with no
    spinner — that would make this check permanently reject idle agents too,
    defeating its own purpose. Returns ``False`` when no pane can be
    captured at all — nothing to protect from interrupting if there's no
    reachable pane."""
    pane = await capture_pane(agent)
    if pane is None:
        return False
    return parse_pane_state(pane, transcript_active=False)["status"] in _BUSY_PANE_STATUSES


async def _verify_effort_applied(agent, level: str) -> bool:
    """Polls the pane for the CLI's own inline confirmation line — it always
    echoes ``"Set effort level to <level> (...)"`` into the transcript pane
    right after ``/effort`` applies, live-verified across all 6 allowed
    levels. This is deliberately NOT the compact status-line badge
    (``"<level> · /effort"``) the earlier implementation polled for: that
    badge only renders for a level that becomes the PERSISTED default
    (low/medium/high/xhigh) — ``max``/``ultracode`` are session-only by CLI
    design and never show it at all, which would make verification always
    time out for them. The confirmation-line substring
    (``"effort level to <level>"``) is present in both the persisting
    ("saved as your default for new sessions") and session-only ("this
    session only") phrasings alike, so one check covers every allowed level.
    Fire-and-forget delivery (``_run_docker_exec``) gives no confirmation on
    its own that the command actually landed; this is the one call site in
    the module that needs a real success/failure signal instead of the
    usual "log a warning and move on" contract."""
    marker = f"effort level to {level}"
    command_echo = f"/effort {level}"
    confirmed_dialog = False
    for _ in range(_EFFORT_VERIFY_ATTEMPTS):
        await asyncio.sleep(_EFFORT_VERIFY_DELAY_SECONDS)
        pane = await capture_pane(agent)
        if not pane:
            continue
        # Sessions WITH a cached history ask back ("Change effort
        # level? … 1. Yes, switch … 2. No, go back", option 1 preselected) —
        # on fresh throwaway sessions the dialog never appeared, which is why the
        # R12b reproduction failed and "Kept effort level as X" stayed a
        # mystery: that IS the CLI's answer when the dialog is declined
        # (found 19.08.2026 on Boss). The operator already decided the switch
        # on the slider — the dialog is confirmed ONCE, then
        # verification continues normally.
        # Read ONLY behind the echo of THIS command (operator live bug
        # 18.08.2026 evening): the pane shows history. A "Kept effort
        # level as <X>" line of an EARLIER attempt stayed visible and
        # ended every new attempt immediately as rejected — every
        # "Try again" click failed identically until the line
        # happened to scroll out of the window. rfind takes the LAST echo:
        # that is ours, even if an older attempt at the same level
        # is further up. As long as the echo is not rendered yet,
        # there is nothing to evaluate -> keep polling.
        #
        # Since the review of 20.08.2026 the cut is BEFORE the dialog branch,
        # no longer after it: that one searched the WHOLE pane and so fell for
        # exactly the same old scrollback. On the second switch
        # within one scrollback it fired on the FIRST poll at the
        # "Change effort level?" line of the previous switch — a stray Enter
        # into the agent's LIVE window (sends whatever the operator is typing right now),
        # ``confirmed_dialog`` used up, the REAL dialog never
        # answered, 409 after the budget ran out.
        echo_idx = pane.rfind(command_echo)
        if echo_idx < 0:
            continue
        tail = pane[echo_idx + len(command_echo):]
        if marker in tail:
            return True
        if not confirmed_dialog and _EFFORT_CONFIRM_DIALOG_MARKER in tail:
            confirmed_dialog = True
            await _run_docker_exec(_docker_argv(agent.slug, "Enter"))
            continue
        rejected = _EFFORT_REJECTED_RE.search(tail)
        if rejected is not None:
            # The CLI answered definitively (just not with what was asked
            # for) — stop polling immediately rather than burning the rest
            # of the attempt budget waiting for a confirmation that will
            # never come. See EffortSwitchRejectedError's docstring for the
            # live investigation behind this (a container agent, 2026-08-18).
            raise EffortSwitchRejectedError(rejected.group(0))
    return False


# ALLOWED_EFFORT_LEVELS was empirically verified (Phase-0 discovery +
# fix-round live reproduction attempts on a container agent) against this exact CLI
# build. Deliberately NOT auto-re-probed on a version mismatch: /effort
# argument commands persist to the agent's settings.json (see the module
# docstring), so an unattended reprobe on every new CLI version would
# silently change a real agent's default effort level — far worse than a
# possibly-stale level list. A drift just gets logged, once per cli_version
# fleet-wide (Redis SET NX EX dedup, same TTL as the model catalog), as a
# signal that a manual Phase-0 re-verification pass is due.
_EFFORT_LEVELS_VERIFIED_CLI_VERSION = {"claude": "2.1.234", "openclaude": "0.7.0", "omp": "16.4.6"}
_EFFORT_DRIFT_LOG_DEDUP_TTL_SECONDS = 24 * 3600  # matches the model catalog's own TTL


async def _check_effort_levels_version_drift(agent) -> None:
    """Fire-and-forget observability check — see
    ``_EFFORT_LEVELS_VERIFIED_CLI_VERSION`` above for why this only logs,
    never reprobes. Never raises; a Redis hiccup logs anyway (better a
    possible duplicate log line than a check that silently does nothing)."""
    try:
        cli_version = await resolve_cli_version(agent)
    except Exception:
        return
    harness = getattr(agent, "harness", None) or ""
    verified = _EFFORT_LEVELS_VERIFIED_CLI_VERSION.get(harness)
    if not cli_version or verified is None or cli_version == verified:
        return

    try:
        redis = await get_redis()
        claimed = await redis.set(
            RedisKeys.effort_levels_drift_logged(cli_version),
            "1", nx=True, ex=_EFFORT_DRIFT_LOG_DEDUP_TTL_SECONDS,
        )
    except Exception:
        claimed = True

    if not claimed:
        return
    logger.warning(
        "agent_chat_input: the effort levels for harness=%s were checked against %s, "
        "but slug=%s runs %s — list/confirmation text may be "
        "outdated and need a manual phase-0 follow-up "
        "(never re-probed automatically: /effort persists into the "
        "agent's settings.json).",
        harness, verified, getattr(agent, "slug", None), cli_version,
    )


async def effort_capabilities(agent, chat_id: str | None = None) -> dict[str, object]:
    """Effort-switching capability for the composer chip: ``{"effortLevels":
    [...], "canSwitchEffort": bool, "effortReason": str|None}`` — consumed by
    ``routers/agent_chat.get_chat_history`` to let the frontend build the
    chip dynamically from what the agent's actual harness supports, instead
    of hardcoding a level list. Docker/cli-bridge agents get the level ladder
    of THEIR harness (``effort_levels_for`` — the same one ``set_effort``
    validates against) and trigger the version drift check above;
    every other runtime (Boss, other host agents) gets an empty
    list and ``canSwitchEffort=False`` — there is no pane probe there,
    the same v1 boundary ``set_effort`` itself draws via
    ``InputNotSupportedError`` zieht.

    TWO conditions, since 19.08.2026: the harness must know ``/effort``
    AND the agent's MODEL must have levels. The second one is new and was
    the actual finding of this round — it comes from the ``/model`` picker
    itself (``harness_catalog.discover_effort_support``), not from a
    table. If either fails, the WHY is in ``effortReason``
    (codes see ``_no_effort``): the UI explains it at the chip instead of
    letting the control disappear without a word.

    Headless agents (``acp-docker``/``acp-http``) answer both questions
    from ONE source: the thinking-level row of ``configOptions`` in the
    chat daemon's state file (id ``thinking`` or category
    ``thought_level``, ``_acp_thinking_option``). If the file is missing, the
    answer is empty with reason ``acp_state_missing``; if it is there but without
    a thinking level, with ``harness_no_effort`` — never an exception.

    ``chat_id``: a further chat (chats slice S2). A headless agent answers
    from that chat's own state file (``read_further_chat_state``), the same
    shape as for its own chat; a chat whose daemon has not written one yet
    is ``acp_state_missing`` (no levels guessed from the agent's chat). Any
    other agent cannot switch a further chat's level (``set_effort``
    refuses it): no levels, no reason — the composer then shows no chip, as
    before.

    Never raises: an unsupported runtime is a normal, expected answer here
    (unlike ``set_effort``, where it's a request the caller made in error),
    so it's handled as data, not an exception."""
    if getattr(agent, "sealed", False) is True:
        # Read-only chip with its reason (ADR-110 7a): see ``set_effort``.
        return _no_effort("sealed_place")
    try:
        kind = _target_kind(agent)
    except InputNotSupportedError:
        kind = None

    if chat_id and kind not in _ACP_KINDS:
        return _no_effort(None)

    if kind in _ACP_KINDS:
        # The source is the chat daemon's state file, not the pane: there is
        # no pane here. If the file is missing (daemon still starting, has
        # never written), the honest answer is "nothing known yet" —
        # with a reason, so the UI can explain it instead of letting the chip
        # disappear without a word.
        state = await _acp_state(agent, chat_id)
        if state is None:
            return _no_effort("acp_state_missing")
        _option_id, options, current = _acp_thinking_option(state)
        if not options:
            # The file is there, the harness just offers no thinking level
            # (Hermes before the upstream PR: ``configOptions: []``). That is
            # something else than "nothing reported yet" — the reason names the
            # harness, so the UI can call it by name.
            caps = _no_effort("harness_no_effort")
            caps["effortHarness"] = getattr(agent, "harness", None)
            return caps
        levels = [o["value"] for o in options]
        return {
            "effortLevels": levels,
            "canSwitchEffort": True,
            "effort": current if current in levels else None,
            "effortShared": False,
            "effortReason": None,
            # The daemon rewrites the file after EVERY change — so it is
            # newer than any usage event, same reasoning as
            # for the omp status line.
            "effortLive": True,
            # An ACP config option belongs to the session: ``_set_effort_acp``
            # writes nothing into the agent's settings (the daemon only
            # carries them over a /new). So the slider must not promise
            # "becomes default" — for any level.
            "effortScope": "session",
        }

    harness = getattr(agent, "harness", None)
    levels = effort_levels_for(harness)

    if kind == "docker" and not levels:
        # Foreign CLI in the container (kimi): /effort is a Claude command.
        # Claim neither a ladder nor the right to switch — otherwise a click types
        # gibberish into a TUI that does not understand it (critical
        # test pass 18.08.2026).
        return _no_effort("foreign_harness")

    if kind == "docker" and harness == "omp":
        # The source is the pane, not a file: the status line shows the
        # level of the RUNNING session (Shift+Tab switches never land in
        # settings.json). Without a status line (TUI booting, window gone) there is
        # nothing to switch — and nothing a switch could be checked against.
        from app.services.omp_chat import status_line_thinking_level

        await _check_effort_levels_version_drift(agent)
        current = status_line_thinking_level(await capture_pane(agent))
        if current is None:
            caps = _no_effort("no_pane")
            caps["effortLevels"] = list(levels)
            return caps
        return {
            "effortLevels": list(levels),
            "canSwitchEffort": True,
            # ``auto`` is not a level of the ladder -> None: the chip then
            # honestly shows "no fixed level" instead of a false fill.
            "effort": current if current in levels else None,
            "effortShared": False,
            "effortReason": None,
            # The status line is NEWER than any usage event: a
            # Shift+Tab switch shows there immediately, while the last usage
            # still carries the level of the previous turn (live finding 03.09.2026:
            # chip showed "high" after a reload, pane said "low"). So the
            # frontend lets this value win over ``usage.effort`` when ``effortLive`` is set
            # — for Claude Code it stays with the
            # settings.json default, which only applies to NEW sessions.
            "effortLive": True,
        }

    if kind == "docker":
        await _check_effort_levels_version_drift(agent)
        slug = getattr(agent, "slug", None) or ""
        effort = (
            await asyncio.to_thread(_persisted_effort_level, slug, levels) if slug else None
        )
        # Effort depends on the MODEL, not only on the harness (finding 19.08.2026):
        # the same openclaude agent reports for its Spark model
        # "Effort not supported for qwen38-27b-unsloth-nvfp4", for
        # gpt-5.2-codex however "Medium effort (default)". The honest
        # source is the picker itself — it falls out of the catalog run,
        # without a second throwaway window.
        #
        # The configured model goes INTO the cache key: the
        # answer only applies to this model, and without it the
        # 24h cache kept serving the old model's statement after a switch
        # (details in ``RedisKeys.model_catalog``).
        model = await asyncio.to_thread(_persisted_model, slug) if slug else None
        support = await discover_effort_support(agent, model)
        if support.get("supported") is False:
            # Mechanically ``/effort low`` WOULD even take effect here (live
            # checked: the level landed in the settings.json although the
            # picker says "not supported") — but the model ignores it.
            # A slider that writes a setting that does nothing
            # is a lying display. Instead: no slider, but a
            # REASON the UI can read out.
            return {
                "effortLevels": list(levels),
                "canSwitchEffort": False,
                # Return NO level, even though one is in the settings.json:
                # the frontend fills the chip's bar from it, and
                # a filled bar for a level this model
                # ignores is exactly the lying display the gate was
                # built against (an agent with "xhigh" in the file showed 100%).
                # Empty here honestly means "no effective level".
                "effort": None,
                "effortShared": False,
                "effortReason": "model_no_effort",
                # The model the CLI made this statement about —
                # from the picker line itself. The UI puts it into the
                # explanation text instead of taking the model currently shown:
                # only that way can the sentence not talk about a different model
                # than the measurement.
                "effortModel": support.get("model"),
            }
        return {
            "effortLevels": list(levels),
            "canSwitchEffort": True,
            # Start value for the chip as long as the session has not written a usage event
            # yet. A later usage always wins (it also knows the
            # session-only levels max/ultracode that never land in the file).
            "effort": effort,
            # Container agents have their OWN settings.json — a
            # persisting switch stays with the agent.
            "effortShared": False,
            # ``supported is None`` (cold cache, lock, probe failed)
            # deliberately stays switchable: that was the state before this round
            # for the whole fleet, and "not determined yet" is no
            # reason to take away a working control.
            "effortReason": None,
        }

    # Host agents with the Claude Code harness (Boss): SWITCHABLE since 19.08.2026
    # (operator: "I click it, nothing happens"). Channel: the WS bridge types,
    # verification runs via the TRANSCRIPT instead of the pane (which does not
    # exist here) — /effort writes its confirmation as a local-command-
    # stdout line into the session file (R12b finding, same CLI).
    #
    # effortShared=True carries the IMPORTANT peculiarity of this setup: Boss
    # unsets CLAUDE_CONFIG_DIR and uses the operator's own ~/.claude/settings.json.
    # A persisting level (low..xhigh) thus also changes the default
    # of the operator's OWN Claude sessions — the UI must say so at the value,
    # not hide it.
    # Both conditions together — each on its own has a real gap:
    #
    # ``kind == "boss"`` instead of just ``harness == "claude"`` (review
    # 20.08.2026): ``_target_kind`` returns "boss" only for host + a slug
    # from _BOSS_SLUGS, everything else raises InputNotSupportedError -> kind None.
    # Migration 0163 however sets harness='claude' on EVERY host agent with
    # an Anthropic runtime. On the harness alone such an agent would have
    # reported canSwitchEffort=true, read the operator's PERSONAL ~/.claude/settings.json
    # for the chip — and every move of the slider would have
    # given 409 input_not_supported: exactly the "I click it, nothing
    # happens" bug this round was meant to fix.
    #
    # ``levels`` additionally (openclaude round): the level ladder depends on the
    # harness. Without levels there is no slider one could offer —
    # and ``list(levels)`` below would be empty, i.e. a chip without content.
    if kind == "boss" and levels:
        effort = await asyncio.to_thread(_persisted_effort_level_at,
                                         _host_home() / ".claude" / "settings.json",
                                         levels)
        return {
            "effortLevels": list(levels),
            "canSwitchEffort": True,
            "effort": effort,
            "effortShared": True,
            "effortReason": None,
        }
    return _no_effort("no_pane" if kind is None else "foreign_harness")


def _no_effort(reason: str | None) -> dict[str, object]:
    """The "no effort" answer WITH a reason. The reason is the whole
    difference between "the control is missing" and "the control is
    missing, BECAUSE …" — the UI can explain it instead of just hiding it.

    Codes (machine-readable, the text belongs in the frontend):
    - ``foreign_harness``: this CLI has no effort counterpart (kimi).
    - ``no_pane``: the runtime has no controllable channel (Hermes, Jarvis).
    - ``model_no_effort``: the harness can do it, the agent's MODEL cannot.
    - ``acp_state_missing``: headless agent, its chat daemon has not written
      a state file (yet) — the settings are unknown.
    - ``sealed_place``: a sealed place (ADR-110 7a) — its thinking is a
      setting of the place, not of the chat.
    - ``harness_no_effort``: headless agent, the state file is there, but its
      harness offers no thinking level. Additionally carries
      ``effortHarness`` (the harness key, e.g. ``hermes``).

    ``effortModel`` is always ``None`` here: only in the model-related case
    did the CLI name a model at all. The field is still in
    EVERY answer with a reason, so the frontend has a fixed shape."""
    return {
        "effortLevels": [], "canSwitchEffort": False, "effort": None,
        "effortShared": False, "effortReason": reason, "effortModel": None,
    }


# Built-in slash commands — static, not discovered (no CLI-side enumeration
# API exists). "model"/"effort" descriptions are live-verified (Phase-0
# discovery, exact CLI autocomplete text); the rest are Claude Code's
# well-known standard commands, described generically since they weren't
# individually probed live.
_BUILTIN_SLASH_COMMANDS: tuple[dict[str, str | None], ...] = (
    {"name": "model", "description": "Set the AI model for Claude Code"},
    {"name": "effort", "description": "Set effort level for model usage"},
    {"name": "clear", "description": "Clear the conversation history"},
    # Alias of /clear in Claude Code's own command table (``aliases:
    # ["reset","new"]``, read from the 2.1.x CLI on 21.11.2026). Listed so the
    # "/" menu can put /new on top for Claude chats too; typed into the
    # terminal it is recorded as a reset like /clear (``_terminal_reset``).
    # Mirror: frontend-v2/src/components/chat/__fixtures__/claudeSlashCommands.json
    {"name": "new", "description": "Start a new session with empty context (same as /clear)"},
    {"name": "compact", "description": "Compact the conversation to free up context"},
    {"name": "context", "description": "Show context window usage"},
    {"name": "status", "description": "Show session status"},
    {"name": "help", "description": "Show available commands"},
    {"name": "resume", "description": "Resume a previous session"},
)

# openclaude brings its OWN, much larger builtin list — paged through live
# in the command picker (19.08.2026). The picker mixes
# builtins and installed skills; ONLY the builtins are here, because the
# skills already come via ``_discover_skill_commands`` (otherwise we would claim
# skills this agent has not even installed).
#
# Descriptions: deliberately ``None``, except where the picker showed them
# verbatim (``/effort``, own capture). Invented one-liners would be
# exactly the kind of plausible false statement nobody checks
# later — an empty field is more honest.
_OPENCLAUDE_BUILTIN_SLASH_COMMANDS: tuple[dict[str, str | None], ...] = tuple(
    {"name": name, "description": "Set effort level for model usage" if name == "effort" else None}
    for name in (
        "add-dir", "agents", "branch", "btw", "buddy", "cache-probe", "cache-stats",
        "clear", "color", "compact", "config", "context", "copy", "cost", "debug",
        "diff", "doctor", "effort", "exit", "export", "feedback", "help", "hooks",
        "ide", "init", "insights", "knowledge", "loop", "mcp", "memory", "mobile",
        "model", "onboard-github", "permissions", "plan", "plugin", "pr-comments",
        "provider", "release-notes", "reload-plugins", "rename", "resume", "review",
        "rewind", "security-review", "skills", "stats", "status", "statusline",
        "stickers", "summarize", "tasks", "terminal-setup", "theme", "usage", "vim",
        "wiki",
    )
)

# omp (oh-my-pi) also has its own builtin list — paged through live in the
# command picker (first omp v18.1.10, 06.09.2026; captured
# again on omp v18.10.1, 12.10.2026, throwaway container without network,
# 90 entries). No /help, no /thinking. omp has had its own
# /effort since 18.5.0; MC still switches the thinking level via Shift+Tab
# (see ``_OMP_THINKING_LEVELS``) — that works in both versions.
# 18.2.1 renamed /drop to /delete.
#
# Descriptions verbatim from the picker. Lines of the form "Plan: off",
# "Model: <current model>", "Compact: context 1% used" are
# state snapshots there, not a description -> deliberately ``None``, otherwise
# the palette claims a state that has long stopped being true.
_OMP_BUILTIN_SLASH_COMMANDS: tuple[dict[str, str | None], ...] = (
    {"name": "security", "description": 'Plan, run, inspect, import, and compare OMP-native security scans'},
    {"name": "settings", "description": 'Open settings menu'},
    {"name": "setup", "description": 'Open provider setup'},
    {"name": "plan", "description": None},
    {"name": "plan-review", "description": None},
    {"name": "vibe", "description": None},
    {"name": "goal", "description": None},
    {"name": "guided-goal", "description": 'Have the agent interview you in chat, then set up goal mode'},
    {"name": "loop", "description": None},
    {"name": "queue", "description": 'Queue a message for after the agent yields'},
    {"name": "model", "description": None},
    {"name": "switch", "description": None},
    {"name": "fast", "description": None},
    {"name": "slow", "description": None},
    {"name": "skillful", "description": None},
    {"name": "extended-context", "description": None},
    {"name": "computer", "description": None},
    {"name": "ratchet", "description": 'Build (or reuse) an eval for an LLM flow, then hillclimb it unattended'},
    {"name": "prewalk", "description": 'Arm, restart, or cancel a one-shot model handoff'},
    {"name": "modelpreset", "description": None},
    {"name": "effort", "description": None},
    {"name": "advisor", "description": None},
    {"name": "export", "description": 'Export session to HTML file'},
    {"name": "trace", "description": "Open this session's trace in the stats dashboard"},
    {"name": "dump", "description": 'Copy session transcript to clipboard (and write LLM request JSON to tmp)'},
    {"name": "share", "description": 'Share session via an encrypted link (share server or secret gist)'},
    {"name": "collab", "description": None},
    {"name": "join", "description": 'Join a shared collab session'},
    {"name": "leave", "description": None},
    {"name": "browser", "description": None},
    {"name": "copy", "description": 'Pick text or code from the conversation to copy'},
    {"name": "open", "description": 'Open the last link from the conversation in your browser (or pick one with /copy)'},
    {"name": "todo", "description": None},
    {"name": "session", "description": 'Session management commands'},
    {"name": "jobs", "description": None},
    {"name": "usage", "description": 'Show provider usage and limits'},
    {"name": "stats", "description": 'Launch the local stats dashboard'},
    {"name": "changelog", "description": 'Show changelog entries'},
    {"name": "hotkeys", "description": 'Show all keyboard shortcuts'},
    {"name": "tools", "description": None},
    {"name": "context", "description": None},
    {"name": "extensions", "description": 'Open Extension Control Center dashboard'},
    {"name": "agents", "description": 'Open the agents hub (per-agent model, prewalk, and advisor)'},
    {"name": "git", "description": 'Open the git UI (split diff viewer, staging, commit composer)'},
    {"name": "hub", "description": 'Open the live Agent Hub'},
    {"name": "branch", "description": 'Rewind to a previous message, keeping the old path as a branch'},
    {"name": "fork", "description": 'Fork this session, or open it in a multiplexer pane or window'},
    {"name": "tree", "description": 'Navigate session tree (switch branches)'},
    {"name": "login", "description": None},
    {"name": "logout", "description": 'Logout from OAuth provider'},
    {"name": "mcp", "description": 'Manage MCP servers (add, list, remove, test)'},
    {"name": "ssh", "description": 'Manage SSH hosts (add, list, remove)'},
    {"name": "new", "description": 'Start a new session'},
    {"name": "fresh", "description": None},
    {"name": "clear", "description": None},
    {"name": "delete", "description": 'Delete the current session and start a new one'},
    {"name": "compact", "description": None},
    {"name": "shake", "description": 'Drop heavy content from context (tool results, large blocks)'},
    {"name": "handoff", "description": 'Summarize the session into a handoff document and compact in place'},
    {"name": "resume", "description": 'Resume a different session'},
    {"name": "pin", "description": 'Pin or unpin a session at the top of the resume list'},
    {"name": "btw", "description": "Ask a side question, or browse this session's BTW history"},
    {"name": "tan", "description": 'Run a full background agent on tangential work'},
    {"name": "omfg", "description": 'Forge a TTSR rule from a complaint to stop a recurring behavior'},
    {"name": "cleanse", "description": 'Detect and fix project diagnostics with weighted parallel subagents'},
    {"name": "retry", "description": 'Retry the last failed agent turn'},
    {"name": "debug", "description": 'Open debug tools selector'},
    {"name": "memory", "description": 'Inspect and operate memory maintenance'},
    {"name": "rename", "description": 'Rename the current session (omit title to generate)'},
    {"name": "move", "description": 'Move the current session to a different directory'},
    {"name": "wt", "description": 'Move this session into a new worktree, changes included'},
    {"name": "add-dir", "description": 'Add a workspace directory to this session (multi-root)'},
    {"name": "remove-dir", "description": 'Remove a workspace directory from this session'},
    {"name": "dirs", "description": "List this session's workspace directories"},
    {"name": "exit", "description": 'Exit the application'},
    {"name": "restart", "description": 'Restart omp with the same launch flags, resuming this session'},
    {"name": "marketplace", "description": 'Manage marketplace plugin sources and installed plugins'},
    {"name": "plugins", "description": 'View and manage installed plugins'},
    {"name": "reload-plugins", "description": 'Reload all plugins (skills, commands, hooks, tools, agents, MCP)'},
    {"name": "skills", "description": 'Search, install, and update skills from the skills.omp.sh registry'},
    {"name": "force", "description": None},
    {"name": "live", "description": 'Start Codex-backed realtime voice mode'},
    {"name": "record", "description": 'Start or stop recording this screen to a replayable file (omp play)'},
    {"name": "pause", "description": 'Freeze all agents (main, subagents, advisor) until resumed'},
    {"name": "quit", "description": 'Quit the application'},
    {"name": "autoresearch", "description": 'Toggle builtin autoresearch mode, or pass off / clear, or a goal message.'},
    {"name": "green", "description": 'Generate a prompt to iterate on CI failures until the branch is green (bundled)'},
    {"name": "review", "description": 'Launch interactive code review (bundled)'},
    {"name": "annotate", "description": 'Annotate a diff or text from a file, prompt, latest reply, or session (bundled)'},
    {"name": "init", "description": 'Generate AGENTS.md for current codebase'},
)

_BUILTIN_SLASH_COMMANDS_BY_HARNESS: dict[str, tuple[dict[str, str | None], ...]] = {
    "claude": _BUILTIN_SLASH_COMMANDS,
    "openclaude": _OPENCLAUDE_BUILTIN_SLASH_COMMANDS,
    "omp": _OMP_BUILTIN_SLASH_COMMANDS,
}

# Only these harnesses read ``claude-config/skills`` — omp has its own
# skill folders, the Claude skills would be a false promise there.
_HARNESSES_WITH_CLAUDE_CONFIG_SKILLS = frozenset({"claude", "openclaude"})

_SLASH_COMMANDS_CACHE_TTL_SECONDS = 60
_slash_commands_cache: dict[str, tuple[float, list[dict[str, str | None]]]] = {}


def _persisted_effort_level_at(
    path: Path, levels: tuple[str, ...] = ALLOWED_EFFORT_LEVELS
) -> str | None:
    """Like ``_persisted_effort_level``, but for an explicit path —
    Boss's effective config is ~/.claude/settings.json (shared with the
    operator), not the mc agent pattern. Fail-silent -> None."""
    try:
        with open(path) as f:
            level = json.load(f).get("effortLevel")
    except Exception:
        return None
    return level if level in levels else None


def _persisted_effort_level(
    slug: str, levels: tuple[str, ...] = ALLOWED_EFFORT_LEVELS
) -> str | None:
    """The effort level stored in the agent's ``settings.json`` — the
    default EVERY new session starts with.

    Why this is needed here (operator finding 18.08.2026): the effort chip
    in the composer hung solely on the ``usage`` event from the transcript. A freshly
    started session has none yet — so the control was missing completely,
    and effort simply could not be switched until the agent happened to have
    worked once. The file is the honest second source: what is in it
    applies until a session overrides it (``max``/``ultracode`` only do that
    for themselves and so are correctly NOT in the file).

    ``levels`` is the ladder of the respective harness: an ``ultracode`` in the
    file of an openclaude agent is not a valid value for ITS CLI
    and must not be passed through as the current level.

    Fail-silent: a missing file, broken JSON or an unknown value give
    ``None`` — the UI then shows ``auto`` instead of claiming something."""
    try:
        path = _host_home() / ".mc" / "agents" / slug / "claude-config" / "settings.json"
        with open(path) as f:
            level = json.load(f).get("effortLevel")
    except Exception:
        return None
    return level if level in levels else None


def _persisted_model_at(path: Path) -> str | None:
    """Like ``_persisted_model``, but for an explicit path — Boss's
    effective config is ~/.claude/settings.json (shared with the operator).
    Fail-silent -> None."""
    try:
        with open(path) as f:
            model = json.load(f).get("model")
    except Exception:
        return None
    return model if isinstance(model, str) and model.strip() else None


def _persisted_model(slug: str) -> str | None:
    """The model stored in the agent's ``settings.json`` — the default
    every new session starts with. Same role as
    ``_persisted_effort_level`` (operator finding 18.08.2026 evening): the
    model label in the composer hung solely on the usage event, a fresh
    session therefore showed "—" instead of the model actually configured.

    The value comes in TWO shapes, both really observed in the fleet:
    as a short alias ("sonnet", written by ``/model sonnet``) or as a full
    model id ("claude-sonnet-5", from the config renderer). Both are passed
    through verbatim — the mapping to the dropdown entry is done by the frontend
    (alias == command; do NOT resolve a full id via settings.model_aliases
    here, otherwise we claim a mapping the renderer never
    made). Fail-silent: missing/broken/empty -> None."""
    try:
        path = _host_home() / ".mc" / "agents" / slug / "claude-config" / "settings.json"
        with open(path) as f:
            model = json.load(f).get("model")
    except Exception:
        return None
    return model if isinstance(model, str) and model.strip() else None


def _agent_skills_dir(slug: str) -> Path:
    return _host_home() / ".mc" / "agents" / slug / "claude-config" / "skills"


async def _discover_skill_commands(slug: str) -> list[dict[str, str | None]]:
    """Skills portion of ``slash_command_capabilities``, cached ~60s per
    slug (the actual disk scan) — see the module docstring for the
    directory/reuse rationale. Fail-silent: any exception during discovery
    (permission error, race on a symlink resolving mid-scan, ...) logs and
    yields an empty list rather than breaking the whole capabilities
    response over one broken skill."""
    now = time.time()
    cached = _slash_commands_cache.get(slug)
    if cached is not None and (now - cached[0]) < _SLASH_COMMANDS_CACHE_TTL_SECONDS:
        return cached[1]

    try:
        skills = await asyncio.to_thread(list_skills_in_dir, _agent_skills_dir(slug))
    except Exception:
        logger.warning(
            "slash commands: skill discovery failed for slug=%s", slug, exc_info=True
        )
        return []

    discovered: list[dict[str, str | None]] = [
        {"name": s.name, "description": s.description or None} for s in skills
    ]
    _slash_commands_cache[slug] = (now, discovered)
    return discovered


# Command names hidden from the slash picker: only commands whose EVERY use
# installs or modifies something (bare ``/install``). Commands with read-only
# subcommands (``/skills``, ``/mcp``, ``/marketplace list``, ``/plugin list``)
# stay in the picker — the picker only knows the command name, and hiding
# them would also hide the harmless listing. The install/modify forms are
# refused by ``send_text``'s guard (``InstallCommandBlockedError``) until the
# approval-card flow exists.
_PICKER_HIDDEN_COMMAND_NAMES: frozenset[str] = frozenset(_BARE_BLOCKED_COMMANDS)


def _hide_install_capable_commands(
    commands: list[dict[str, str | None]],
) -> list[dict[str, str | None]]:
    return [c for c in commands if c.get("name", "").lower() not in _PICKER_HIDDEN_COMMAND_NAMES]


async def slash_command_capabilities(agent) -> dict[str, object]:
    """``{"slashCommands": [{"name": str, "description": str|None}, ...]}``
    — builtins merged with this agent's installed skills. Docker/cli-bridge
    only: every other runtime gets builtins alone (no ``claude-config``
    mount to scan for skills). Install-only commands (bare ``/install``)
    are filtered out of this list by ``_hide_install_capable_commands`` — see its
    docstring; they are still refused if typed by hand, by ``send_text``'s
    own guard."""
    if headless_chat_kind(agent) is not None:
        # Headless: the list comes from the agent itself
        # (``available_commands_update`` over ACP, mirrored by the daemon into the
        # state file). No maintained builtin table any more —
        # and no skill search in the container: what the agent can do, it says.
        #
        # On top come ``/new`` and ``/clear`` if the agent does not report them
        # itself: MC handles those (``send_text`` -> ``new_session``).
        state = await asyncio.to_thread(read_acp_chat_state, agent)
        commands = _acp_advertised_commands(state)
        offered = {c["name"].lower() for c in commands}
        commands += [
            {"name": name, "description": description}
            for name, description in _ACP_SESSION_RESET_COMMANDS.items()
            if name not in offered
        ]
        return {"slashCommands": _hide_install_capable_commands(commands)}

    # The builtins are CLI vocabulary and differ per harness. For a
    # foreign CLI without a captured list (kimi) they would be false
    # promises — there the list stays empty until its picker has been
    # paged through live once (claude/openclaude/omp are captured).
    harness = getattr(agent, "harness", None) or ""
    builtins = _BUILTIN_SLASH_COMMANDS_BY_HARNESS.get(harness)
    if builtins is None:
        return {"slashCommands": []}

    commands: list[dict[str, str | None]] = list(builtins)

    slug = getattr(agent, "slug", None)
    runtime = getattr(agent, "agent_runtime", None)
    if runtime == "cli-bridge" and slug and harness in _HARNESSES_WITH_CLAUDE_CONFIG_SKILLS:
        commands = commands + await _discover_skill_commands(slug)

    return {"slashCommands": _hide_install_capable_commands(commands)}


# Aliases Claude Code accepts but HIDES in the /model picker until they
# have been chosen once. Live 03.09.2026 (2.1.259, OAuth token in the container):
# the picker listed Default/Sonnet/Opus/Haiku; ``/model fable`` was still
# accepted, persisted ``"model": "fable"``, the status line showed
# "Fable 5.1" — and only after that was the row in the picker. The catalog mirrors
# the picker and therefore hid Fable from every Claude agent (operator finding).
# Only for harness "claude": openclaude also persists a wrong token.
_PICKER_HIDDEN_CLAUDE_ALIASES = ("fable",)


async def model_options_capabilities(agent) -> dict[str, object]:
    """``{"modelOptions": [{"command": str, "label": str,
    "contextWindow": int|None}, ...]}`` — the composer's model-switcher
    dropdown.

    PRIMARY source (harness-catalog round): ``harness_catalog
    .discover_model_catalog(agent)`` — the agent's OWN ``/model`` picker
    rows, discovered live from a throwaway session and Redis-cached by
    ``(harness, cli_version)``. FALLBACK, used only when that catalog is
    empty (cold cache, discovery not finished yet, or genuinely no harness
    for this runtime): ``settings.model_aliases`` (config-driven —
    ``"default"`` is just another alias there, not special-cased). Either
    way, ``contextWindow`` comes from ``transcript_chat
    .resolve_context_window`` using the observed-map + config-seed tiers
    (no current-session statusline tier here — this isn't a specific
    session's usage event) — same resolution chain usage events use, so the
    frontend never needs its own hardcoded model/window map.

    Not gated by agent runtime in the sense of returning nothing for a host
    agent — ``discover_model_catalog`` already returns ``[]`` for those (no
    harness), which falls straight through to the SAME static
    ``model_aliases`` fallback every agent gets when its catalog is
    unavailable. Never raises — catalog discovery is fully fail-silent on
    its own (see ``harness_catalog``)."""
    if getattr(agent, "sealed", False) is True:
        # One model, rendered with the seal (ADR-110 §12): named, never offered.
        state = await asyncio.to_thread(read_acp_chat_state, agent)
        _options, current = _acp_model_offer(state)
        return {"modelOptions": [], "model": current}
    if headless_chat_kind(agent) is not None:
        # The daemon's ``configOptions[id=model]``. ``command`` is the BARE
        # value: the composer sends the choice as ``/model <command>`` —
        # a prepended "/model " would give ``/model /model x``.
        # ``label`` and the offer: see ``_acp_model_offer``.
        state = await asyncio.to_thread(read_acp_chat_state, agent)
        options, current = _acp_model_offer(state)
        observed = await get_observed_model_windows()
        return {
            "modelOptions": [
                {
                    "command": o["value"],
                    "label": o["label"],
                    "contextWindow": resolve_context_window(o["value"], observed),
                }
                for o in options
            ],
            "model": current,
        }

    harness = getattr(agent, "harness", None)
    if harness not in _EFFORT_LEVELS_BY_HARNESS:
        # Claude aliases ("/model sonnet") in a foreign CLI are
        # gibberish — better to offer no choice at all. The persisted
        # model is still only read below for docker + a known harness.
        return {"modelOptions": [], "model": None}

    # Read the persisted model ONLY for docker/cli-bridge: only there IS
    # ~/.mc/agents/<slug>/claude-config the effective config. Boss (host)
    # unsets CLAUDE_CONFIG_DIR and reads ~/.claude/ — its old
    # ~/.mc/agents/boss folder has lain fallow since April and on the
    # first live test promptly delivered a ghost model ("glm-5.1:cloud") that Boss
    # never runs. Better an honest None than a false claim.
    #
    # Comes BEFORE the catalog call, because the model belongs in its cache key
    # — and because it must be the same value as in
    # ``effort_capabilities``, otherwise one request pays for two discovery runs.
    try:
        kind = _target_kind(agent)
    except InputNotSupportedError:
        kind = None
    slug = getattr(agent, "slug", None) or ""
    if kind == "docker" and slug:
        model = await asyncio.to_thread(_persisted_model, slug)
    elif kind == "boss":
        # Boss reads ~/.claude/settings.json (CLAUDE_CONFIG_DIR unset) — NOT
        # the mc agent pattern a ghost model used to come from.
        # Without this branch a "—" stood in the composer after /clear until the
        # first message produced a usage event (operator finding
        # 19.08.2026, screenshot).
        model = await asyncio.to_thread(
            _persisted_model_at, _host_home() / ".claude" / "settings.json"
        )
    else:
        model = None

    catalog = await discover_model_catalog(agent, model if kind == "docker" else None)
    observed = await get_observed_model_windows()

    if catalog:
        rows = catalog
    elif harness == "claude":
        rows = [
            {"command": command, "label": command.capitalize()}
            for command in settings.model_aliases
        ]
    else:
        # ``settings.model_aliases`` is Claude Code vocabulary from the
        # configuration. For openclaude it would be guessed — and openclaude
        # VALIDATES (``Model 'x' not found``), but sets immediately and permanently
        # what it accepts. An empty dropdown until the catalog is there is
        # cheaper than a click that switches a real agent.
        rows = []

    if harness == "claude":
        known = {row["command"] for row in rows}
        rows = list(rows) + [
            {"command": alias, "label": alias.capitalize()}
            for alias in _PICKER_HIDDEN_CLAUDE_ALIASES
            if alias not in known and alias in settings.model_aliases
        ]

    alias_to_model_id = settings.model_aliases
    options = []
    for row in rows:
        command = row["command"]
        model_id = alias_to_model_id.get(command, command)
        options.append({
            "command": command,
            "label": row["label"],
            "contextWindow": resolve_context_window(model_id, observed),
        })
    # Start value for the model label as long as the session has not written a usage event
    # yet — a later usage always wins (it knows the model
    # of the running turn, not only the persisted default).
    return {"modelOptions": options, "model": model}
