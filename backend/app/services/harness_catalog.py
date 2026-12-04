"""Harness catalog — the adapter-contract generalization pattern for
"what models/levels does this CLI actually support", replacing hardcoded
alias/window maps with dynamic, observed, cached discovery.

Two independent Redis-backed layers:

1. MODEL CATALOG (``discover_model_catalog``): the ``/model`` picker's own
   rows (command token + label), discovered from a THROWAWAY tmux window —
   NEVER the agent's own live session (see ``agent_chat_input``'s and
   ``pane_state``'s module docstrings for why a working session must never
   be disturbed; the same rule applies here even though this is a read-only
   discovery, not a switch — opening `/model` in a REAL session would leave
   a picker open in front of the operator/agent). The throwaway window
   also works in ``_DISCOVERY_CWD``, so its own session file does not land
   in the agent's project folder and hide the real conversation there.
   Cached in Redis keyed by ``(harness,
   cli_version, slug, model)`` so a CLI upgrade OR a model change
   invalidates the old entry automatically, instead of silently serving
   stale rows (and a stale effort statement).
   ``app.config.settings.model_aliases`` is the FALLBACK ONLY — served when
   the catalog is empty (cold cache, discovery not finished yet, or
   discovery genuinely failed) — never the primary source once a catalog
   exists.
2. OBSERVED WINDOW MAP (``observe_model_window`` /
   ``get_observed_model_windows``): every FRESH statusline-state read
   already tells us ``(model.id, context_window_size)`` for whatever model
   actually served that turn — persisted to one shared Redis hash, newest
   write wins (plain HSET, no versioning). This becomes the MIDDLE tier of
   ``transcript_chat.resolve_context_window``'s precedence chain:
   current-session statusline (stamped separately, per-event, by
   ``transcript_chat._stamp_usage_source``) > this observed map > the
   static config seed (``settings.context_windows``) > ``None``.
   ``transcript_chat.py`` does NOT import this module for the read side —
   callers (the router, the tailer) fetch the observed map themselves and
   pass it into ``resolve_context_window``/``read_history`` as a plain
   dict, keeping the parser's pure-function chain free of a Redis
   dependency and avoiding a circular import (the tailer, which writes
   observations, lives inside ``transcript_chat.py``).

Docker/cli-bridge only (v1) — ``harness_for`` returns ``None`` for every
other runtime, the same boundary ``agent_chat_input``'s capability
functions already enforce (no pane/tmux to discover from).

**Two harnesses, one mechanism (2026-08-19).** ``openclaude`` is a
Claude Code fork: transcript, input and state probe carry over unchanged,
the capabilities layer does not. Four differences, all observed live and
documented in the constants below:

1. Different binary AND different version source — the transcript field
   ``version`` says ``"unknown"`` for openclaude, ``openclaude --version``
   says ``0.7.0 (OpenClaude)``.
2. Scroll markers ``↑``/``↓`` in the cursor column (``_MODEL_ROW_RE``).
3. The list is longer than the picker viewport — it must be SCROLLED,
   otherwise a single ``capture-pane`` yields a silent partial catalog
   (``_PICKER_MORE_RE`` provides the target count).
4. The picker OPENS after ONE Enter, not two — a second Enter already
   selects, and the choice persists.

And a fifth, which goes beyond this fork: **effort depends on the MODEL,
not on the harness.** ``parse_effort_line`` reads the statement from the
same picker pane the catalog comes from — a second probe run would be a
second throwaway window for information that was already on screen. So
``discover_harness_capabilities`` returns both, and
``discover_model_catalog``/``discover_effort_support`` are just the two
views of it.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import time
from typing import Any

from app.redis_client import RedisKeys, get_redis

logger = logging.getLogger("mc.harness_catalog")

_CATALOG_TTL_SECONDS = 24 * 3600  # 24h — see module docstring
_DISCOVERY_LOCK_TTL_SECONDS = 60  # generous vs. the few seconds discovery takes
_DISCOVERY_WINDOW_NAME = "mc-catalog-discovery"
_DISCOVERY_READY_TIMEOUT_SECONDS = 8
_DISCOVERY_POLL_INTERVAL_SECONDS = 0.3
_VERSION_RE = re.compile(r"\d+\.\d+\.\d+")

# Which binary belongs to which harness. A harness without an entry is
# NEVER touched — better no catalog than ``claude --version`` at random
# in a kimi/omp container (the gate of 2026-08-18, now as a table).
# ``openclaude --version`` -> ``0.7.0 (OpenClaude)`` (live 2026-08-19); the
# transcript field ``version`` says ``"unknown"`` for openclaude and is
# therefore NOT usable as a cache key.
_HARNESS_BINARIES = {"claude": "claude", "openclaude": "openclaude"}

# How many Enters it takes for the ``/model`` picker to OPEN can NOT be
# hardwired per harness — and the fixed number was the most expensive
# mistake of this round. It assumed the first Enter only accepts the
# autocomplete. Disproved live (throwaway window, 2026-08-19):
# after ONE Enter the picker is open, and its footer reads
# literally ``Enter to set as default · s to use this session only · Esc to
# cancel`` — so a second Enter SETS the highlighted model as the default.
# It went unnoticed because the picker sits on the ACTIVE model and the
# "choice" mostly hit the same one again; 41 session files across 8 agents
# still carry "Set model to … and saved as your default".
#
# So now: send one Enter, LOOK, and send another only if the picker is
# not open yet (``_open_picker``). This also holds if the CLI changes its
# behaviour again — a number per harness holds exactly until the next CLI
# update. The upper bound is a pure emergency brake: if nothing opens after
# that many tries, we do not keep typing endlessly into an input that
# apparently does not understand us.
_PICKER_OPEN_MAX_ENTERS = 2
# How long to wait for the picker after an Enter, BEFORE sending another.
# Generous on purpose: an Enter sent too early IS the damage this round
# fixes — better to wait a second longer than to set a model.
_PICKER_OPEN_CONFIRM_SECONDS = 2.0
# How the open picker is recognised — its header line, identical for claude
# and openclaude (both fixtures in test_openclaude_capabilities.py).
_PICKER_OPEN_MARKER = "Select model"

# Working directory of the throwaway window. NOT ``/home/agent``: the CLI puts
# its session file in the project folder of its cwd, and ``/home/agent`` is
# exactly the folder ``transcript_chat.resolve_transcript_dir`` reads the
# agent's session from. Every discovery run pushed a fresh, empty file to the
# top there — the chat then showed the probe instead of the real
# conversation (operator finding 2026-08-19: researcher 10 lines / 0
# answers instead of 218 / 65).
#
# ``/workspace`` is the work zone of every agent container: EVERY service in
# docker-compose.agents.yml mounts ``~/.mc/workspaces/<slug>`` there, so the
# directory always exists (hence no existence check — an extra docker-exec
# per discovery would cost more than the case it covers). And both
# entrypoints (mc-agent-base, mc-claude-agent) confirm the trust dialog
# for it IN ADVANCE — without that the CLI hangs silently in "Is this a
# project you trust?" and the window never becomes ready (see skill
# mc-container-lifecycle). Verified live on 2026-08-20: all 10
# claude/openclaude containers carry
# ``projects["/workspace"].hasTrustDialogAccepted = true`` and have the
# directory.
_DISCOVERY_CWD = "/workspace"

# The picker shows a FIXED viewport of ~10 rows — even in a 200x60 window
# (verified live). Scrolling uses Down; the list wraps around at the end
# (from row 7, 9x Down led to 16, another 9x to 9), so ONE direction is
# enough. Step size just under the window height, so the viewports
# overlap.
_PICKER_PAGE_STEP = 9
_PICKER_MAX_PAGE_ROUNDS = 8

# A /model picker row: an optional pointer/scroll marker, a number + period,
# then the label (the CURRENTLY active one carries a trailing "✔"), then the
# CLI's own column separator (2+ spaces, mirrored from
# pane_state._LABEL_SPLIT_RE) and a description we don't need here.
#
# ⚠️ The marker class is NOT cosmetic: openclaude puts ``↑``/``↓`` in the
# same column as the cursor ``❯`` once the list is longer than the
# viewport — i.e. on the first and last visible row of EVERY capture.
# The old pattern (only ``❯``) silently discarded exactly those.
_MODEL_ROW_RE = re.compile(
    r"^\s*(?:[❯↑↓>]\s*)*(?P<index>\d+)\.\s+(?P<label>\S.*?)(?:\s{2,}\S.*)?$"
)

# Footer of the picker: the number of NOT visible rows. ``total =
# visible + N`` — the only honest target count, by which the collector
# knows whether it is done (recomputed live: 10 visible + ``and 6 more…`` = 16,
# and the top viewport showed the same 6).
_PICKER_MORE_RE = re.compile(r"\band\s+(\d+)\s+more")

# The effort line BELOW the list. It describes the HIGHLIGHTED row —
# on opening that is the agent's active model. Both forms seen live
# (openclaude 0.7.0):
#   ``○ Effort not supported for qwen38-27b-unsloth-nvfp4``
#   ``◐ Medium effort (default) ← → to adjust``
# Claude Code schreibt die zweite als ``● High effort (default) ←/→ to adjust``.
_EFFORT_UNSUPPORTED_RE = re.compile(
    r"Effort not supported for\s+(?P<model>.+?)\s*$", re.MULTILINE
)
_EFFORT_LEVEL_RE = re.compile(r"(?P<level>[A-Za-z]+)\s+effort\b.*?to adjust")

# Known alias labels (lowercased) -> their /model command token. A row whose
# label does NOT match one of these (a local/custom model, e.g.
# "Qwen/Qwen3.6-35B-A3B-FP8") uses its own raw label as the command token
# verbatim — that IS the valid --model argument for those, live-verified
# together with the alias tokens below (Phase-0 discovery, 2026-08-18:
# `/model opus` as a direct argument persisted `"model":"opus"` into
# settings.json — the short alias token, not a full model id).
_KNOWN_ALIAS_COMMANDS = {
    "default": "default",
    "default (recommended)": "default",
    "sonnet": "sonnet",
    "opus": "opus",
    "haiku": "haiku",
    # Live 2026-09-03: ``/model fable`` valid, persists "fable".
    "fable": "fable",
}

# openclaude labels its rows differently ("Opus 4.1", "Sonnet (1M
# context)"), and a wrong token is no cosmetic flaw here: the CLI
# VALIDATES (``/model zzz-not-a-model`` -> ``Model 'zzz-not-a-model' not
# found``), but whatever it accepts is persisted at once into the agent's
# settings.json — so a guessed token switches a real agent to a
# model nobody wanted.
#
# So EVERY token here was verified live, in a throwaway window
# with its OWN ``CLAUDE_CONFIG_DIR`` (the agent's real settings.json was
# demonstrably untouched, md5 before==after):
#   ``default``  -> "Set model to … (default)", the ``model`` key
#                   disappears from the file — exactly the meaning of the row
#   ``opus``     -> the ``✔`` lands on row 14 "Opus 4.1"
#   ``haiku``    -> the ``✔`` lands on row 15 "Haiku"
#   ``sonnet``   -> valid and persisted
#
# ⚠️ ONE uncertainty remains on purpose: ``sonnet`` then shows up as
# "16. sonnet ✔  Custom model", NOT as row 12 "Sonnet". So the token is a
# real, working Sonnet — but unproven whether it means the same
# variant as the row. Because it is neither dangerous for validation nor
# for operation (valid model), it stays in.
# ``Sonnet (1M context)`` on the other hand has NO proven token (``sonnet (1m
# context)`` and ``sonnet-1m`` -> "not found"; ``sonnet[1m]`` is accepted
# but also shows up as "Custom model") — so the row drops out
# below and is logged, not guessed.
_OPENCLAUDE_ALIAS_COMMANDS = {
    "default": "default",
    "default (recommended)": "default",
    "sonnet": "sonnet",
    "opus": "opus",
    "opus 4.1": "opus",
    "haiku": "haiku",
}

_HARNESS_ALIAS_COMMANDS = {
    "claude": _KNOWN_ALIAS_COMMANDS,
    "openclaude": _OPENCLAUDE_ALIAS_COMMANDS,
}

# What passes as a bare model id and therefore IS its own token.
# Proven on the agent's own row: "qwen38-27b-unsloth-nvfp4" appears
# verbatim as ``model`` in its settings.json. Anything with spaces
# or parentheses is a DISPLAY label, not an argument.
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\\@+-]*$")


def harness_for(agent) -> str | None:
    """Which harness catalog applies to this agent, or ``None`` if none
    does. v1: docker/cli-bridge only — same boundary
    ``agent_chat_input.effort_capabilities``/``slash_command_capabilities``
    already enforce (no pane/tmux to discover from for any other runtime).

    Critical addition (2026-08-18, critical test pass): ONLY for
    harnesses with a known binary (see ``_HARNESS_BINARIES``). Before, EVERY
    cli-bridge agent counted as Claude — Kimi (kimi CLI) and the omp agent
    would have received a /model picker probe in a foreign TUI and
    reported canSwitchEffort=true, after which a click would have typed /effort
    commands into a CLI that does not know them. A foreign CLI is not a
    broken Claude, but a different device.

    Since 2026-08-19 ``openclaude`` is included — a Claude Code fork with
    the same transcript format, but its OWN catalog, its own level list
    and its own row format (hence its own harness name, not an alias
    for "claude")."""
    runtime = getattr(agent, "agent_runtime", None)
    slug = getattr(agent, "slug", None)
    harness = getattr(agent, "harness", None)
    if runtime == "cli-bridge" and slug and harness in _HARNESS_BINARIES:
        return harness
    return None


def _parse_picker_page(
    pane_text: str, harness: str = "claude", dropped: list[str] | None = None
) -> tuple[dict[int, dict[str, str]], int | None, set[int]]:
    """A SINGLE picker capture -> ``({row_number: {"command","label"}},
    hidden_rows, seen_row_numbers)``.

    The row number is the key because it is stable across captures:
    when scrolling, the viewports overlap, and only the
    index reliably tells whether two rows are the same.

    ``hidden_rows`` is ``None`` if the list fits entirely in the viewport
    (no ``and N more…`` footer) — then there is nothing to
    scroll.

    ``seen_row_numbers`` ALSO counts the rows whose command token
    is unproven and which therefore drop out of ``rows``. Only that way the
    completeness calculation ``total = visible + hidden`` holds: counting only
    the usable rows underestimates the total and stops scrolling
    too early."""
    aliases = _HARNESS_ALIAS_COMMANDS.get(harness, _KNOWN_ALIAS_COMMANDS)
    rows: dict[int, dict[str, str]] = {}
    seen: set[int] = set()
    for line in pane_text.splitlines():
        m = _MODEL_ROW_RE.match(line)
        if m is None:
            continue
        seen.add(int(m.group("index")))
        raw_label = m.group("label").strip()
        label = raw_label.replace("✔", "").strip()
        label = re.sub(r"\s*\(recommended\)\s*$", "", label, flags=re.IGNORECASE).strip()
        command = aliases.get(label.lower())
        if command is None:
            # No known alias — only a bare model id is its
            # own token. A display label ("Sonnet (1M
            # context)") would be guessed, and guessing switches real
            # agents here: the row drops out (the caller
            # logs it).
            candidate = raw_label.replace("✔", "").strip()
            if not _MODEL_ID_RE.match(candidate):
                if dropped is not None and label not in dropped:
                    dropped.append(label)
                continue
            command = candidate
        rows[int(m.group("index"))] = {"command": command, "label": label}

    more = _PICKER_MORE_RE.search(pane_text)
    return rows, (int(more.group(1)) if more else None), seen


def parse_model_picker(pane_text: str, harness: str = "claude") -> list[dict[str, str]]:
    """Pure parser: a captured ``/model`` picker pane -> ``[{"command":str,
    "label":str}, ...]``, one entry per numbered row (in row order), skipping
    the header/footer/effort-row lines that don't match the row shape at all.
    See ``_KNOWN_ALIAS_COMMANDS``/``_OPENCLAUDE_ALIAS_COMMANDS`` for the
    label->command derivation; the ``✔`` "currently active" marker and any
    trailing ``(recommended)`` suffix are stripped from the label used for
    BOTH the command lookup and the display label itself.

    Only ONE viewport. For the full catalog,
    ``_discover_via_throwaway_window`` scrolls and merges the viewports."""
    rows, _, _ = _parse_picker_page(pane_text, harness)
    return [rows[i] for i in sorted(rows)]


def parse_effort_line(pane_text: str) -> dict[str, object]:
    """The effort line of the ``/model`` picker -> ``{"supported": bool|None,
    "model": str|None, "level": str|None}``.

    **Effort depends on the MODEL, not on the harness** — the most expensive
    finding of this round. The same openclaude agent reports for its Spark model
    ``○ Effort not supported for qwen38-27b-unsloth-nvfp4`` and one
    cursor row further for ``gpt-5.2-codex`` ``◐ Medium effort (default)
    ← → to adjust``.

    ``supported=None`` honestly means "not stated" (adapter contract:
    ``unknown`` is a first-class state) — never "not possible"."""
    unsupported = _EFFORT_UNSUPPORTED_RE.search(pane_text)
    if unsupported:
        return {"supported": False, "model": unsupported.group("model").strip(), "level": None}
    level = _EFFORT_LEVEL_RE.search(pane_text)
    if level:
        return {"supported": True, "model": None, "level": level.group("level").lower()}
    return {"supported": None, "model": None, "level": None}


_UNKNOWN_EFFORT: dict[str, object] = {"supported": None, "model": None, "level": None}


async def resolve_cli_version(agent) -> str | None:
    """CLI version for cache-keying — ``docker exec -u agent
    mc-agent-{slug} <binary> --version``, parsed for a ``N.N.N`` pattern
    (real output: ``"2.1.234 (Claude Code)"`` / ``"0.7.0 (OpenClaude)"``).
    The binary comes from ``_HARNESS_BINARIES``; a harness without an entry
    runs NOTHING. Docker/cli-bridge only; ``None`` on any failure
    (container gone, unexpected output) — the caller treats a missing
    version the same as a cache miss it can't key, forcing fresh discovery
    rather than risking a wrong cache hit."""
    slug = getattr(agent, "slug", None)
    runtime = getattr(agent, "agent_runtime", None)
    binary = _HARNESS_BINARIES.get(getattr(agent, "harness", None))
    if runtime != "cli-bridge" or not slug or binary is None:
        return None

    argv = ["docker", "exec", "-u", "agent", f"mc-agent-{slug}", binary, "--version"]
    try:
        result = await asyncio.to_thread(
            subprocess.run, argv, capture_output=True, text=True, timeout=5
        )
    except Exception:
        logger.warning("harness_catalog: version check failed for slug=%s", slug, exc_info=True)
        return None

    if result.returncode != 0:
        return None
    m = _VERSION_RE.search(result.stdout or "")
    return m.group(0) if m else None


async def discover_harness_capabilities(agent, model: str | None = None) -> dict[str, object]:
    """The ONE throwaway run that answers both questions:
    ``{"models": [{"command","label"}, ...], "effort": {"supported","model",
    "level"}}``.

    Why together: on opening, the ``/model`` picker sits on the agent's active
    model AND writes underneath whether exactly this model supports
    effort. The effort answer thus comes for free — a second
    ``/effort`` probe run would be a second window for information
    that was already on screen.

    Redis-cached by ``(harness, cli_version, slug, model)``, freshly discovered
    (throwaway window, never the agent's own session) on a cache miss.

    ``model`` is the agent's currently set model, as the
    caller knows it (``agent_chat_input._persisted_model``). It belongs in
    the key because the effort statement in the entry DEPENDS ON THE MODEL: without
    it, after a model change the cache would report the old model's
    answer for up to 24h — sometimes "no levels" for a model that
    has some, sometimes an active control for one that ignores the level.
    ``None`` (unknown) is its own, valid key value.
    Returns empty models and ``supported=None`` when: the runtime has no
    harness (boss/host), the CLI version cannot be determined, another
    request is currently discovering (lock) or discovery fails.
    Never raises."""
    empty: dict[str, object] = {"models": [], "effort": dict(_UNKNOWN_EFFORT)}

    harness = harness_for(agent)
    if harness is None:
        return empty
    slug = agent.slug

    cli_version = await resolve_cli_version(agent)
    if cli_version is None:
        return empty

    redis = await get_redis()
    cache_key = RedisKeys.model_catalog(harness, cli_version, slug, model)
    try:
        cached = await redis.get(cache_key)
    except Exception:
        cached = None
    if cached:
        try:
            return _normalize_cached(json.loads(cached))
        except (json.JSONDecodeError, ValueError):
            pass  # fall through to a fresh discovery — corrupt cache entry

    lock_key = RedisKeys.model_catalog_discovery_lock(harness, cli_version, slug, model)
    try:
        acquired = await redis.set(lock_key, "1", nx=True, ex=_DISCOVERY_LOCK_TTL_SECONDS)
    except Exception:
        acquired = False
    if not acquired:
        # Another request is already discovering this exact (harness,
        # version, slug, model) tuple — don't pile on a second throwaway window;
        # the caller falls back to the static alias list for this one
        # request.
        return empty

    try:
        discovered = await _discover_via_throwaway_window(agent)
    except Exception:
        logger.warning(
            "harness_catalog: discovery failed for slug=%s version=%s",
            getattr(agent, "slug", None), cli_version, exc_info=True,
        )
        return empty

    if discovered["models"]:
        try:
            await redis.set(cache_key, json.dumps(discovered), ex=_CATALOG_TTL_SECONDS)
        except Exception:
            logger.warning("harness_catalog: cache write failed for %s", cache_key, exc_info=True)
    return discovered


def _normalize_cached(cached) -> dict[str, object]:
    """Cache entries from before this round are a BARE list.
    A deploy must not break on that — such an entry just has
    no effort statement (``supported=None``), and the next
    discovery after the TTL expires adds it."""
    if isinstance(cached, list):
        return {"models": cached, "effort": dict(_UNKNOWN_EFFORT)}
    if isinstance(cached, dict):
        return {
            "models": cached.get("models") or [],
            "effort": cached.get("effort") or dict(_UNKNOWN_EFFORT),
        }
    return {"models": [], "effort": dict(_UNKNOWN_EFFORT)}


async def discover_model_catalog(agent, model: str | None = None) -> list[dict[str, str]]:
    """Only the model part of ``discover_harness_capabilities`` — the shape
    ``agent_chat_input.model_options_capabilities`` depends on."""
    return (await discover_harness_capabilities(agent, model))["models"]  # type: ignore[return-value]


async def discover_effort_support(agent, model: str | None = None) -> dict[str, object]:
    """Only the effort part: ``{"supported": bool|None, "model", "level"}``.
    Shares cache and throwaway run with ``discover_model_catalog`` — whoever needs
    both in one request still pays only once. ``model``
    must be the same value as there, otherwise it pays twice."""
    return (await discover_harness_capabilities(agent, model))["effort"]  # type: ignore[return-value]


async def _discover_via_throwaway_window(agent) -> dict[str, object]:
    """Opens a throwaway tmux window running a fresh session of this agent's
    OWN CLI, drives it through ``/model`` to capture the picker, pages
    through the whole list, then tears the window down — regardless of
    success or failure (``finally``). NEVER touches the agent's own window 0
    or any other real session.

    **No Enter once the picker is open.** Enter SELECTS there, and
    the choice persists as the DEFAULT ("Enter to set as default", footer
    of the open picker) — a read probe must not switch a real agent.
    ``_open_picker`` therefore sends Enter only until the picker is
    open, and none afterwards. Cancelled with Escape; verified live
    that this changes nothing even after scrolling
    (``⎿ Kept model as qwen38-27b-unsloth-nvfp4``, settings.json md5
    before==after).

    The window also starts in ``_DISCOVERY_CWD``, not in the
    home directory — otherwise the probe's session file lands in the
    project folder the chat reads the agent's real conversation from."""
    slug = agent.slug
    harness = getattr(agent, "harness", None) or "claude"
    binary = _HARNESS_BINARIES.get(harness, "claude")
    window = _DISCOVERY_WINDOW_NAME

    await _tmux(slug, ["new-window", "-t", slug, "-n", window, "-c", _DISCOVERY_CWD,
                       f"{binary} --dangerously-skip-permissions"])
    try:
        if not await _wait_for_ready(slug, window):
            logger.warning(
                "harness_catalog: throwaway window did not become ready for slug=%s "
                "(working directory %s) — no catalog, no effort finding.",
                slug, _DISCOVERY_CWD,
            )
            return {"models": [], "effort": dict(_UNKNOWN_EFFORT)}

        await _send_literal(slug, window, "/model")
        pane_text = await _open_picker(slug, window)
        if pane_text is None:
            await _send_key(slug, window, "Escape")
            return {"models": [], "effort": dict(_UNKNOWN_EFFORT)}

        # The effort line of the FIRST capture belongs to the agent's active model
        # — exactly the question effort_capabilities asks. After
        # scrolling it shows another model and would be the wrong answer.
        effort = parse_effort_line(pane_text)

        dropped: list[str] = []
        rows, hidden, seen = _parse_picker_page(pane_text, harness, dropped)
        total = (len(seen) + hidden) if hidden is not None else None
        rounds = 0
        while total is not None and len(seen) < total and rounds < _PICKER_MAX_PAGE_ROUNDS:
            await _tmux(slug, ["send-keys", "-t", f"{slug}:{window}",
                               "-N", str(_PICKER_PAGE_STEP), "Down"])
            await asyncio.sleep(_DISCOVERY_POLL_INTERVAL_SECONDS)
            page = await _capture(slug, window)
            rounds += 1
            if page is None:
                continue
            more_rows, _, more_seen = _parse_picker_page(page, harness, dropped)
            rows.update(more_rows)
            seen |= more_seen

        await _send_key(slug, window, "Escape")  # cancel — no selection change

        if total is not None and len(seen) < total:
            # No silent truncation: what is missing gets said. The catalog
            # goes out anyway — honestly incomplete is better than
            # no choice at all.
            logger.warning(
                "harness_catalog: /model catalog incomplete for slug=%s harness=%s "
                "— read %d of %d rows (%d scroll rounds). Missing "
                "models are missing in the dropdown; the terminal path remains.",
                slug, harness, len(seen), total, rounds,
            )
        if dropped:
            # Likewise no silent truncation: these rows ARE in the picker,
            # but their /model argument is unproven (e.g. "Sonnet (1M
            # context)"). Guessing would switch the agent to a foreign model
            # — so they are missing in the dropdown and are listed
            # here instead.
            logger.warning(
                "harness_catalog: %d /model row(s) without a proven command token "
                "skipped for slug=%s harness=%s: %s. Switching there works "
                "only via the terminal until the token is verified live.",
                len(dropped), slug, harness, ", ".join(dropped),
            )
        return {"models": [rows[i] for i in sorted(rows)], "effort": effort}
    finally:
        await _tmux(slug, ["kill-window", "-t", f"{slug}:{window}"])


async def _wait_for_ready(slug: str, window: str) -> bool:
    """Polls capture-pane for the CLI's own ready-signal glyphs (mirrored
    from ``docker_agent_sync._wait_for_window_ready`` — the same vocabulary
    ``pane_state`` already builds on) up to
    ``_DISCOVERY_READY_TIMEOUT_SECONDS``."""
    deadline = time.time() + _DISCOVERY_READY_TIMEOUT_SECONDS
    while time.time() < deadline:
        pane = await _capture(slug, window)
        if pane and any(sig in pane for sig in ("╭─", "❯", "> ", "$ ")):
            return True
        await asyncio.sleep(_DISCOVERY_POLL_INTERVAL_SECONDS)
    return False


async def _wait_for_picker(slug: str, window: str, budget_seconds: float) -> str | None:
    """Polls for ``budget_seconds`` for the header line of the open picker.
    Types NOTHING itself — that is the whole point of the separation from
    ``_open_picker``."""
    deadline = time.time() + budget_seconds
    while True:
        pane = await _capture(slug, window)
        if pane and _PICKER_OPEN_MARKER in pane:
            return pane
        if time.time() >= deadline:
            return None
        await asyncio.sleep(_DISCOVERY_POLL_INTERVAL_SECONDS)


async def _open_picker(slug: str, window: str) -> str | None:
    """Opens the ``/model`` picker and returns the first capture —
    or ``None`` if it could not be opened.

    The contract everything hangs on: **no Enter is sent after
    opening**. Before each Enter the pane is inspected; if the
    picker is already open, the function returns immediately. A fixed Enter count
    per harness (the earlier version) set real models as the
    default for exactly this reason — the footer of the open picker reads ``Enter to set as
    default``. See ``_PICKER_OPEN_MAX_ENTERS``."""
    deadline = time.time() + _DISCOVERY_READY_TIMEOUT_SECONDS
    for _ in range(_PICKER_OPEN_MAX_ENTERS):
        pane = await _capture(slug, window)
        if pane and _PICKER_OPEN_MARKER in pane:
            return pane  # already open -> NEVER another Enter
        await _send_enter(slug, window)
        budget = min(_PICKER_OPEN_CONFIRM_SECONDS, max(deadline - time.time(), 0.0))
        pane = await _wait_for_picker(slug, window, budget)
        if pane is not None:
            return pane
        if time.time() >= deadline:
            break
    return None


async def _tmux(slug: str, tmux_args: list[str]) -> None:
    argv = ["docker", "exec", "-u", "agent", f"mc-agent-{slug}", "tmux", *tmux_args]
    await asyncio.to_thread(subprocess.run, argv, capture_output=True, timeout=10)


async def _send_literal(slug: str, window: str, text: str) -> None:
    await _tmux(slug, ["send-keys", "-t", f"{slug}:{window}", "-l", "--", text])


async def _send_key(slug: str, window: str, key: str) -> None:
    await _tmux(slug, ["send-keys", "-t", f"{slug}:{window}", key])


async def _send_enter(slug: str, window: str) -> None:
    await _send_key(slug, window, "Enter")


async def _capture(slug: str, window: str) -> str | None:
    argv = [
        "docker", "exec", "-e", "LANG=C.UTF-8", "-u", "agent", f"mc-agent-{slug}",
        "tmux", "capture-pane", "-p", "-t", f"{slug}:{window}",
    ]
    try:
        result = await asyncio.to_thread(
            subprocess.run, argv, capture_output=True, text=True, timeout=5
        )
    except Exception:
        return None
    if result.returncode != 0:
        return None
    return result.stdout


async def observe_model_window(model: str, window: int) -> None:
    """Persists one ``(model, context_window_size)`` observation from a
    FRESH statusline-state read to the shared Redis hash — fail-silent
    (a Redis hiccup must never break the usage-event stamping it rides
    along with). Newest write always wins (plain HSET)."""
    try:
        redis = await get_redis()
        await redis.hset(RedisKeys.model_window_observations(), model, window)
    except Exception:
        logger.warning("harness_catalog: observe_model_window failed for %s", model, exc_info=True)


async def get_observed_model_windows() -> dict[str, int]:
    """Reads the whole observed-window hash. Fail-silent -> ``{}`` (the
    caller's precedence chain falls through to the static config seed)."""
    try:
        redis = await get_redis()
        raw = await redis.hgetall(RedisKeys.model_window_observations())
    except Exception:
        logger.warning("harness_catalog: get_observed_model_windows failed", exc_info=True)
        return {}
    out: dict[str, int] = {}
    for model, value in (raw or {}).items():
        try:
            out[model] = int(value)
        except (TypeError, ValueError):
            continue
    return out
