#!/usr/bin/env python3
"""
omp-bridge — omp event-stream → MC agent-lifecycle reducer (PROTOTYPE).

This module reads an ``omp -p --mode json`` NDJSON lifecycle stream (from a file
or stdin), reduces it to a single *run outcome*, classifies that outcome, and
maps it to an MC agent-lifecycle action (ack / finish / review / blocker).

It CLOSES the silent-abort gap that sank the tmux screen-scrape harness:
a turn (or the whole run) can end without the task actually being complete, and
today nobody PATCHes a terminal status -> the task hangs `in_progress` forever.
Here, EVERY run resolves into exactly one of {finish, blocker} — there is no
code path that ends a run and leaves the task `in_progress`.

Ground truth for the parser (verified against captured streams in ../rpc/):
  - The outcome of a run is legible from the STREAM, never from the exit code:
    clean finish, model error, and --max-time cutoff all exit 0.
  - Terminal marker of a normal run = exactly one `{"type":"agent_end"}` line.
  - The completion oracle = the FINAL `turn_end` message.stopReason.
  - `message_update` is 88% of lines (pure token deltas) and is DROPPED.

PROTOTYPE SCOPE / STUBS (see README):
  - The MCLifecycle hooks (ack/finish/set_blocker/comment) only LOG the intended
    MC call. They do NOT hit the real backend. Swap `LoggingLifecycle` for a
    real `mc`-CLI-backed implementation in Phase 2.
  - The wall-clock / no-progress watchdog is implemented for the live subprocess
    path (`run_omp_subprocess`) but replay tests exercise the pure reducer.
  - Live Claude sentinel reliability is UNVERIFIED (Qwen-only fixtures) — a hard
    Phase-2 gate (see docs/omp-bridge-design.md §7 #8).
"""
from __future__ import annotations

import argparse
import json
import time
import inspect
import os
import re
import sys
import threading
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Mapping, Callable, Iterable, Iterator, Optional, TextIO

# CTX-01 follow-up part 2 (2026-08-10): context_detect.py sits next to bridge.py
# in the same directory (docker/omp-bridge/context_detect.py, the Docker image
# copies both to /opt/omp-bridge/ — see Dockerfile). Python only adds the
# executing script's directory to sys.path automatically when this
# script runs directly as __main__ — NOT when tests load it via
# sys.path.insert(0, BRIDGE_DIR) + `import bridge` (docker/omp-bridge/
# tests/*.py). Prepending it explicitly makes the import robust in BOTH
# cases.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import context_detect  # noqa: E402
# The "model is not answering" pattern, shared with the chat daemon
# (S1-R6) — model_errors.py lies next to this file too (Dockerfile COPY).
from model_errors import (  # noqa: E402
    MODEL_UNREACHABLE_RE,
    UNREACHABLE_TAIL_CHARS as _UNREACHABLE_TAIL_CHARS,
)

# ---------------------------------------------------------------------------
# Completion contract (mirrors docs/omp-bridge-design.md §3.4)
# ---------------------------------------------------------------------------

SENTINEL = "TASK_COMPLETE"

# The exact 4 German headers `mc finish` hard-requires (mc_cli _validate_reflection).
REFLECTION_HEADERS = (
    "## Was wurde gemacht",
    "## Was hat funktioniert",
    "## Was war unklar",
    "## Lesson für Agent-Memory",  # lang-de-ok
)
MIN_REFLECTION_CHARS = 80

# ===========================================================================
# MIRRORED NORMALIZER — keep in LOCKSTEP with scripts/mc-cli/mc_cli/reflection.py
# ===========================================================================
# The forgiving close-contract logic (sentinel + header tolerance +
# normalization) has ONE canonical source: mc_cli/reflection.py. bridge.py runs
# from /opt/omp-bridge while the mc CLI lives under /home/agent/.mc-cli in the
# omp image — they are NOT on the same sys.path, so bridge.py cannot cleanly
# `import mc_cli`. We therefore DUPLICATE the small normalizer here, and a
# repo-level parity test (tests/test_close_parity.py) feeds a shared case matrix
# through BOTH copies and asserts they agree byte-for-byte. If you touch either
# copy, update the other and keep that test green — any drift fails loudly.
#
# INVARIANT: every tolerance is ADDITIVE — strict canonical input (exact 4
# German `## ` headers, `TASK_COMPLETE` alone as the last line, >=80 chars)
# parses byte-identical to the pre-tolerance behaviour. The backend gate only
# checks reflection existence + length (NOT headers), so nothing accepted here
# could be rejected downstream.

# Canonical German field labels (without the `## ` prefix).
_CANON_FIELDS = tuple(h[len("## "):] for h in REFLECTION_HEADERS)

_ENGLISH_ALIASES = {
    "what was done": "Was wurde gemacht",
    "what worked": "Was hat funktioniert",
    "what was unclear": "Was war unklar",
    "lesson for agent memory": "Lesson für Agent-Memory",  # lang-de-ok
}

_HEADER_RE = re.compile(r"^\s{0,3}#{1,3}\s+(.+?)\s*$")
_TRAILER_RE = re.compile(r"^[-=*_`]{3,}$")


def _fold(s: str) -> str:
    """Normalize a header label for tolerant matching (see reflection.py)."""
    s = s.strip().rstrip(":").strip().lower()
    for a, b in (("ü", "ue"), ("ö", "oe"), ("ä", "ae"), ("ß", "ss")):  # lang-de-ok
        s = s.replace(a, b)
    s = s.replace("-", " ")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


_CANON_BY_FOLD = {}
for _f in _CANON_FIELDS:
    _CANON_BY_FOLD[_fold(_f)] = _f
for _k, _v in _ENGLISH_ALIASES.items():
    _CANON_BY_FOLD[_fold(_k)] = _v


def _match_header(line: str) -> Optional[str]:
    """Canonical German field if `line` is a recognised header, else None."""
    m = _HEADER_RE.match(line)
    if not m:
        return None
    return _CANON_BY_FOLD.get(_fold(m.group(1)))


def _is_sentinel_line(line: str) -> bool:
    """True if `line` is a TASK_COMPLETE sentinel, tolerating case, wrapping
    markdown (`**`/backticks/`__`) and trailing punctuation."""
    s = line.strip()
    if not s:
        return False
    s = s.strip("*`_~ ")
    s = re.sub(r"[.\!:;,\s]+$", "", s)
    return s.upper() == SENTINEL

# Heuristic — the ORIGINAL openclaude failure (transient mid-run network abort).
# The exact shape omp+Claude produces is UNVERIFIED on disk (design §2.1); we
# detect it as a retryable sub-class of the abort family, never assert it as the
# only shape.
# Auth/quota failures the provider returns as a plain message (no stopReason
# error): 401/403 "Incorrect API key", invalid_api_key, insufficient_quota.
PROVIDER_AUTH_ERROR_RE = re.compile(
    r"\b40[13]\b.*(api key|apikey|unauthorized|forbidden)|invalid_api_key|"
    r"incorrect api key|insufficient_quota|authentication_error",
    re.IGNORECASE | re.DOTALL,
)

TRANSIENT_ERROR_RE = re.compile(
    r"fetch failed|connection error|econnreset|socket hang ?up|network|"
    r"etimedout|timed out|\b5\d\d\b|overloaded|upstream|"
    # omp's own wording when the OpenAI-compatible endpoint is unreachable
    # (verified: a dead/cold Qwen vLLM yields exactly this) — the prime
    # transient case (Qwen briefly down / still warming), so retry it.
    r"unable to connect|econnrefused|connection refused",
    re.IGNORECASE,
)

# MODEL_UNREACHABLE_RE (the model's endpoint does not answer at all) and
# _UNREACHABLE_TAIL_CHARS (how much of the turn's END counts) come from
# model_errors.py — one source for the task path and the chat (S1-R6).


def model_unreachable_text(outcome: "RunOutcome") -> Optional[str]:
    """omp's "the model endpoint does not answer" line in this run (error
    message or the END of the turn text), or None. Never when the turn
    carries the completion sentinel: a real finish stays a finish."""
    if sentinel_present(outcome.final_text or ""):
        return None
    for blob in (outcome.error_message or "", (outcome.final_text or "")[-_UNREACHABLE_TAIL_CHARS:]):
        if MODEL_UNREACHABLE_RE.search(blob):
            return " ".join(blob.split())[-240:]
    return None


# Streaming-delta wrapper — 509/578 lines in the real sample. Never lifecycle.
_DROP_TYPES = frozenset({"message_update"})

# Default bounded-retry budget for the abort class (design §3.3, "OMP_MAX_RETRIES
# (e.g. 2)"). The driver decrements this per re-spawn and, once exhausted, ALWAYS
# falls through to a terminal `mc blocked` — never a dangling non-terminal state.
OMP_MAX_RETRIES = 2

# Continue-nudge budget (Fix B, design §4). SEPARATE from OMP_MAX_RETRIES: the
# harmless self-completion aborts (turn ended without / with a malformed sentinel,
# or a trailing tool error) are nudged forward IN THE SAME live session instead of
# escalated. Own counter so a run can burn its crash-retries AND its continues
# independently. Exhausted -> terminal blocker (routed via Fix A to the Lead first).
OMP_MAX_CONTINUES = 2


# ---------------------------------------------------------------------------
# Run outcome + classification
# ---------------------------------------------------------------------------


class Kind(str, Enum):
    """Terminal classification of a single omp run."""

    FINISH = "finish"                          # genuine, contract-satisfying finish
    SILENT_ABORT_NO_SENTINEL = "silent_abort_no_sentinel"  # stop, but no sentinel
    MALFORMED_REFLECTION = "malformed_reflection"          # sentinel, bad reflection
    TRAILING_TOOL_ERROR = "trailing_tool_error"            # finish text but tool failed
    ABORT_TRANSIENT_API = "abort_transient_api"            # the openclaude bug (retryable)
    ABORT_ERROR = "abort_error"                # stopReason==error, non-transient
    ABORT_MAXTIME = "abort_maxtime"            # --max-time cut a tool mid-flight
    ABORT_OUTPUT_CAP = "abort_output_cap"      # ACP stopReason=max_tokens: output cap hit mid-thought
    ABORT_CRASH = "abort_crash"                # no agent_end at process exit
    ABORT_HANG = "abort_hang"                  # watchdog no-progress / wall-clock kill
    ABORT_UNKNOWN = "abort_unknown"            # any other non-stop terminal stopReason
    LAUNCH_PREFLIGHT = "launch_preflight"      # exit 1/2, no json session emitted
    INTERRUPTED = "interrupted"                # heartbeat control-channel stop (Fix 3) — NEVER retried, NEVER escalated


# Which kinds are safe to re-run (omp -p is one-shot + idempotent, design §3.2).
RETRYABLE_KINDS = frozenset(
    {
        Kind.ABORT_TRANSIENT_API,
        Kind.ABORT_ERROR,
        Kind.ABORT_MAXTIME,
        Kind.ABORT_OUTPUT_CAP,
        Kind.ABORT_CRASH,
        Kind.ABORT_HANG,
        Kind.ABORT_UNKNOWN,
    }
)

# Fix 3: an INTERRUPTED run is a deliberate external stop — the serve loop
# returns to idle, the backend poll immediately reports stopped/blocked and
# the waiting messages arrive via the next nudge. No retry, no continue,
# no blocker escalation, no "omp abort (hang)" comment.

# Which kinds heal via a Continue-Nudge (Fix B): the model stopped mid-work or
# just forgot the sentinel/reflection — the least harmful aborts, so instead of
# a Blocker they get a follow-up prompt in the SAME session. These are NOT in
# RETRYABLE_KINDS (a full re-run would relaunch fresh and drop the model's
# context — a continue keeps it).
#
# ABORT_OUTPUT_CAP is BOTH (live 27./28.10.2026): the model hit the output
# token cap while still thinking. A fresh relaunch throws its planning away
# and repeats the same over-long turn, so it continues in the same session
# first; only when the continue budget is spent does the retry (in
# RETRYABLE_KINDS) take over — decide_lifecycle checks continue before retry.
CONTINUEABLE_KINDS = frozenset(
    {
        Kind.SILENT_ABORT_NO_SENTINEL,
        Kind.MALFORMED_REFLECTION,
        Kind.TRAILING_TOOL_ERROR,
        Kind.ABORT_OUTPUT_CAP,
    }
)

# The follow-up prompt per continueable kind (design §4). Kept as the VERY LAST
# instruction the model reads before resuming.
CONTINUE_NUDGE_PROMPTS: dict[Kind, str] = {
    Kind.SILENT_ABORT_NO_SENTINEL: (
        "Your last turn ended without the completion sentinel. Continue the work "
        "and finish with the 4-field reflection + TASK_COMPLETE as the very last line."
    ),
    Kind.MALFORMED_REFLECTION: (
        "Sentinel received, but the 4-field reflection is missing or too short. "
        "Deliver the complete reflection and finish again with TASK_COMPLETE."
    ),
    Kind.TRAILING_TOOL_ERROR: (
        "Your last tool call ended with an error even though you declared the task "
        "finished. Check the result, correct it if necessary, and wrap up cleanly "
        "(reflection + TASK_COMPLETE)."
    ),
    Kind.ABORT_OUTPUT_CAP: (
        "Your last reply hit the output limit while you were still thinking — "
        "nothing was written and no tool ran. Stop planning and act now: write "
        "the file(s) in several smaller write/edit calls (one section per "
        "call), then continue with the task. Keep each reply short."
    ),
}

# Kinds whose repeat nudge (2nd+ within the SAME run, for the SAME Kind) drops
# the explanatory prose for a maximally minimal, copy-paste template. A weak
# model that misread the paragraph once is unlikely to parse it better the
# second time; a fill-in-the-blanks block gives it far less to get wrong.
# TRAILING_TOOL_ERROR is excluded — that nudge asks for a judgement call
# (check/fix the tool result), not just format compliance.
_ESCALATING_NUDGE_KINDS = frozenset({Kind.MALFORMED_REFLECTION, Kind.SILENT_ABORT_NO_SENTINEL})


def _minimal_nudge_template() -> str:
    """Maximally minimal, copy-paste completion template used from the 2nd
    continue-nudge onward for a Kind in _ESCALATING_NUDGE_KINDS. Header names
    are sourced from the canonical REFLECTION_HEADERS list (kept in parity
    with mc_cli/reflection.py), never re-typed as fresh literals."""
    body_lines: list[str] = []
    for header in REFLECTION_HEADERS:
        body_lines.append(header)
        body_lines.append("<...>")
    body = "\n".join(body_lines)
    return (
        f"Format falsch. Kopiere EXAKT diesen Block, fuelle die <...> aus, "
        f"{SENTINEL} als letzte Zeile:\n\n{body}\n{SENTINEL}"
    )


def _nudge_prompt_for(kind: Kind, attempt_index: int) -> str:
    """The continue-nudge text for the `attempt_index`-th (0-based) nudge fired
    for this Kind within the current run. attempt_index==0 is always the
    normal, explanatory prompt (often enough on its own — escalating on the
    FIRST attempt would be premature). attempt_index>=1 for a Kind in
    _ESCALATING_NUDGE_KINDS switches to the minimal copy-paste template."""
    if attempt_index >= 1 and kind in _ESCALATING_NUDGE_KINDS:
        return _minimal_nudge_template()
    return CONTINUE_NUDGE_PROMPTS[kind]


@dataclass
class RunOutcome:
    """Everything the reducer distilled from one NDJSON stream."""

    saw_session: bool = False
    saw_agent_start: bool = False
    saw_agent_end: bool = False
    # ACP path (19.10.2026): the MODEL worked — a thought, a tool call, real
    # streamed text (2+ chunks) or a turn that ended normally with text.
    # Stricter than saw_agent_start: omp reports a dead model endpoint as ONE
    # message chunk ("ECONNREFUSED: Unable to connect…") + stopReason
    # "refusal"; that sets saw_agent_start but is not work.
    model_worked: bool = False
    final_stop_reason: Optional[str] = None
    final_text: str = ""
    error_message: Optional[str] = None
    tool_cancelled: bool = False          # "[Command cancelled]" (--max-time)
    last_turn_had_tool_error: bool = False
    turns: int = 0
    tool_calls: int = 0
    parse_failures: int = 0
    session_id: Optional[str] = None
    # ACP path: usage dict from the session/prompt result (totalTokens etc.).
    usage: Optional[dict] = None
    # ACP continue (output cap / continue-nudge): None = no resume asked,
    # True = the previous session was loaded (`session/load`), False = the
    # load failed and the turn ran in a fresh session with the full prompt.
    resumed: Optional[bool] = None
    resume_error: Optional[str] = None
    watchdog_killed: bool = False         # set by the live supervisor, not the file
    # Why the watchdog fired: "deadline" (per-task wall clock ran out while the
    # model was still producing), "idle" (no progress for idle_timeout), or
    # "child_dead" (TUI process vanished). One generic "kein Stream-Fortschritt"
    # for all three misled the Sparky diagnosis on 03.09.2026 — the run was
    # killed at 1200.5 s with heartbeats every 3 s until the end.
    watchdog_reason: Optional[str] = None
    watchdog_limit: Optional[float] = None
    # Tool the hook reported as still running when the watchdog fired (None if
    # omp was between tools) — tells "wedged inside `bash`" from "model silent".
    watchdog_tool: Optional[str] = None
    # Phase the hook reported as open when the watchdog fired: "model" while a
    # model request was in flight (turn_start → assistant message_end: prefill,
    # hidden reasoning, first token pending), None otherwise. A running tool
    # takes precedence (watchdog_tool set, phase None).
    watchdog_phase: Optional[str] = None

    # Fix 3: set by _run_interrupt_ladder when the heartbeat control channel
    # fired mid-turn. kind: "hard" (operator stop / foreign block) or "soft"
    # (unread blocker/handoff nudge waiting). reason: human-readable.
    interrupted: bool = False
    interrupt_kind: Optional[str] = None
    interrupt_reason: Optional[str] = None

    # Derived completion-contract signals (filled by classify()).
    sentinel_ok: bool = False
    reflection_block: Optional[str] = None
    reflection_valid: bool = False


@dataclass
class Classification:
    kind: Kind
    retryable: bool
    reason: str          # short machine tag
    detail: str          # human-readable, becomes the blocker question


@dataclass
class LifecycleAction:
    """What the driver decided to do about the run."""

    action: str          # "finish" | "blocker" | "retry" | "continue" | "awaiting_model" | "halted_*"
    review: bool = False
    blocker_type: Optional[str] = None
    question: Optional[str] = None
    reflection: Optional[str] = None
    nudge_prompt: Optional[str] = None   # set for action=="continue" (Fix B)
    classification: Optional[Classification] = None


# ---------------------------------------------------------------------------
# Stream parsing
# ---------------------------------------------------------------------------


def iter_events(fileobj: TextIO, outcome: Optional[RunOutcome] = None) -> Iterator[dict]:
    """Yield top-level lifecycle events, dropping message_update + parse failures.

    Malformed lines are counted (outcome.parse_failures) but never raise — a
    partial/truncated stream (crash) must still reduce cleanly.
    """
    for line in fileobj:
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except (json.JSONDecodeError, ValueError):
            if outcome is not None:
                outcome.parse_failures += 1
            continue
        if not isinstance(obj, dict):
            continue
        if obj.get("type") in _DROP_TYPES:
            continue
        yield obj


def _assistant_text(message: dict) -> str:
    """Concatenate only content[].text of type=='text' (never 'thinking')."""
    parts = []
    for c in message.get("content", []) or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(c.get("text", ""))
    return "".join(parts)


def reduce_stream(events: Iterable[dict], outcome: Optional[RunOutcome] = None) -> RunOutcome:
    """Fold the event stream into a RunOutcome (the streaming NDJSON reducer)."""
    o = outcome or RunOutcome()
    last_turn_end: Optional[dict] = None

    for ev in events:
        t = ev.get("type")
        if t == "session":
            o.saw_session = True
            o.session_id = ev.get("id")
        elif t == "agent_start":
            o.saw_agent_start = True
        elif t == "turn_start":
            o.turns += 1
            o.last_turn_had_tool_error = False   # reset per turn
        elif t == "tool_execution_start":
            o.tool_calls += 1
        elif t == "tool_execution_end":
            if ev.get("isError"):
                o.last_turn_had_tool_error = True
                text = _tool_result_text(ev)
                if "[command cancelled]" in text.lower():
                    o.tool_cancelled = True
        elif t == "message_end":
            msg = ev.get("message", {}) or {}
            if msg.get("role") == "assistant" and msg.get("stopReason") == "error":
                o.error_message = msg.get("errorMessage") or o.error_message
        elif t == "turn_end":
            last_turn_end = ev
        elif t == "agent_end":
            o.saw_agent_end = True

    if last_turn_end is not None:
        msg = last_turn_end.get("message", {}) or {}
        o.final_stop_reason = msg.get("stopReason")
        o.final_text = _assistant_text(msg)
        if msg.get("errorMessage"):
            o.error_message = msg.get("errorMessage")
    return o


def _tool_result_text(ev: dict) -> str:
    result = ev.get("result") or {}
    parts = []
    for c in result.get("content", []) or []:
        if isinstance(c, dict) and c.get("type") == "text":
            parts.append(c.get("text", ""))
    return "".join(parts)


# ---------------------------------------------------------------------------
# Completion contract (§3.4)
# ---------------------------------------------------------------------------


def last_nonempty_line(text: str) -> str:
    for line in reversed(text.splitlines()):
        if line.strip():
            return line.strip()
    return ""


def extract_reflection(text: str) -> Optional[str]:
    """Slice the reflection block from the FIRST recognised header (any level
    1-3, case-insensitive, EN alias, umlaut transliteration, trailing colon) to the line before
    the sentinel, with every recognised header normalised to canonical German
    `## ` form. Returns None if no recognised header is present.

    MIRROR of mc_cli.reflection.extract_reflection — keep in lockstep.
    """
    lines = text.splitlines()
    start = -1
    for i, line in enumerate(lines):
        if _match_header(line) is not None:
            start = i
            break
    if start == -1:
        return None
    kept = []
    for line in lines[start:]:
        if _is_sentinel_line(line):
            break
        canon = _match_header(line)
        kept.append(f"## {canon}" if canon is not None else line)
    return "\n".join(kept).strip()


def validate_reflection(block: Optional[str]) -> bool:
    """4 canonical German headers present + >=80 chars. Expects a block already
    run through extract_reflection (headers canonicalised).

    MIRROR of mc_cli.reflection.validate_reflection — keep in lockstep.
    """
    if not block:
        return False
    if len(block) < MIN_REFLECTION_CHARS:
        return False
    return all(h in block for h in REFLECTION_HEADERS)


def _count_present_headers(block: str) -> int:
    """How many of the 4 canonical headers appear in an (already-normalised)
    reflection block. Used for partial-reflection salvage (Fix 2) — a block
    that fails validate_reflection() can still be mostly there."""
    return sum(1 for h in REFLECTION_HEADERS if h in block)


def sentinel_present(text: str) -> bool:
    """Anti-echo: the sentinel counts only as the LAST meaningful line (alone,
    modulo markdown/punctuation), OR the second-to-last when the final line is a
    harmless trailer (`---`/`***`).

    MIRROR of mc_cli.reflection.sentinel_present — keep in lockstep.
    """
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return False
    if _is_sentinel_line(lines[-1]):
        return True
    if len(lines) >= 2 and _TRAILER_RE.match(lines[-1].strip()) and _is_sentinel_line(lines[-2]):
        return True
    return False


# ---------------------------------------------------------------------------
# Classification (§3.3 core table)
# ---------------------------------------------------------------------------


def _watchdog_detail(o: "RunOutcome") -> str:
    """Human-readable reason for a watchdog kill — names the trigger and its
    limit so an operator can tell "the task needed longer" from "the model hung"."""
    lim = f"{o.watchdog_limit:.0f} s" if o.watchdog_limit else "?"
    if o.watchdog_reason == "deadline":
        return (f"Zeitlimit für den Task erreicht ({lim}, OMP_TASK_DEADLINE) — "
                "omp arbeitete noch, wurde vom Wall-Clock-Watchdog beendet.")
    if o.watchdog_reason == "idle":
        if o.watchdog_tool:
            return (f"omp gab {lim} lang kein Lebenszeichen, während das Werkzeug "
                    f"`{o.watchdog_tool}` lief (OMP_TURN_IDLE_TIMEOUT) — vom Watchdog "
                    "beendet. Ein laufendes Werkzeug allein zählt als lebendig; hier "
                    "blieben auch die Herzschläge des Hooks aus.")
        if o.watchdog_phase == "model":
            return (f"omp gab {lim} lang kein Lebenszeichen, während eine Modell-Anfrage "
                    "offen war (Prefill/Reasoning, noch kein Token; OMP_TURN_IDLE_TIMEOUT) "
                    "— vom Watchdog beendet. Eine offene Anfrage allein zählt als "
                    "lebendig; hier blieben auch die Herzschläge des Hooks aus.")
        return (f"omp lieferte {lim} lang kein Fortschritt (OMP_TURN_IDLE_TIMEOUT) — "
                "vom Watchdog beendet.")
    if o.watchdog_reason == "child_dead":
        return "omp-Prozess ist unerwartet verschwunden — vom Watchdog neu gestartet."
    return "omp reagierte nicht mehr (kein Stream-Fortschritt) — vom Wall-Clock-Watchdog beendet."


def classify(outcome: RunOutcome) -> Classification:
    """Map a reduced RunOutcome to exactly one terminal Kind."""
    o = outcome

    # (0) Watchdog killed the subprocess (hang) — set by the live supervisor.
    #     Checked FIRST: a wall-clock/no-progress SIGKILL is a hang regardless of
    #     stream state (design §3.3 "from the outside, regardless of stream state"),
    #     including a wedge before the `session` line ever lands — that is a hung
    #     omp, not a deterministic launch/preflight failure.
    # (0) Fix 3: an external interrupt via the heartbeat control channel.
    # Checked before the watchdog: even when the ladder had to SIGKILL
    # (rung 4), the run is a DELIBERATE stop, never an "omp abort (hang)".
    if o.interrupted:
        return Classification(
            Kind.INTERRUPTED,
            retryable=False,
            reason="interrupted",
            detail=(
                f"Turn aborted via the heartbeat control channel "
                f"(interrupt={o.interrupt_kind}, reason: {o.interrupt_reason or 'n/a'}) "
                f"— external stop, no retry, no blocker escalation."
            ),
        )

    if o.watchdog_killed:
        return Classification(
            Kind.ABORT_HANG,
            retryable=True,
            reason="hang",
            detail=_watchdog_detail(o),
        )

    # (1) Launch / preflight failure: no json session ever emitted.
    if not o.saw_session:
        return Classification(
            Kind.LAUNCH_PREFLIGHT,
            retryable=False,
            reason="launch_preflight",
            detail="omp Launch/Preflight-Fehler (keine json-session emittiert) — "
                   "Konfiguration/Credential pruefen (deterministisch, retry hilft nicht).",
        )

    # (2) Crash: normal run must terminate with agent_end. Its absence = abnormal.
    if not o.saw_agent_end:
        return Classification(
            Kind.ABORT_CRASH,
            retryable=True,
            reason="crash",
            detail="Stream endete ohne agent_end (Crash/SIGKILL/abgeschnitten).",
        )

    sr = o.final_stop_reason

    # (3) Model/provider error surfaces ONLY as stopReason==error (design §2).
    if sr == "error":
        blob = f"{o.error_message or ''} {o.final_text or ''}"
        if TRANSIENT_ERROR_RE.search(blob):
            return Classification(
                Kind.ABORT_TRANSIENT_API,
                retryable=True,
                reason="transient_api_error",
                detail=f"Transienter API/Netzwerk-Fehler (die openclaude-Originalstoerung): "
                       f"{(o.error_message or '').strip()[:200]}",
            )
        return Classification(
            Kind.ABORT_ERROR,
            retryable=True,
            reason="model_error",
            detail=f"Modell/Provider-Fehler (stopReason=error): "
                   f"{(o.error_message or '').strip()[:200]}",
        )

    # (4) --max-time cut a tool mid-flight -> toolUse / [Command cancelled].
    if sr == "toolUse" or o.tool_cancelled:
        return Classification(
            Kind.ABORT_MAXTIME,
            retryable=True,
            reason="maxtime_cutoff",
            detail="Lauf wurde mitten im Tool abgeschnitten (--max-time / [Command cancelled]) "
                   "— Aufgabe unvollstaendig.",
        )

    # (5) stopReason==stop -> apply the completion contract (§3.4).
    if sr == "stop":
        o.sentinel_ok = sentinel_present(o.final_text)
        o.reflection_block = extract_reflection(o.final_text)
        o.reflection_valid = validate_reflection(o.reflection_block)

        if not o.sentinel_ok:
            return Classification(
                Kind.SILENT_ABORT_NO_SENTINEL,
                retryable=False,
                reason="silent_abort_no_sentinel",
                detail="omp turn ended (stopReason=stop) without a valid TASK_COMPLETE sentinel "
                       "as the last line — task possibly not finished; please check/continue.",
            )
        if not o.reflection_valid:
            return Classification(
                Kind.MALFORMED_REFLECTION,
                retryable=False,
                reason="malformed_reflection",
                detail="Sentinel present, but 4-field reflection missing/<80 characters — "
                       "mc finish would be rejected locally; please add the reflection.",
            )
        if o.last_turn_had_tool_error:
            return Classification(
                Kind.TRAILING_TOOL_ERROR,
                retryable=False,
                reason="trailing_tool_error",
                detail="Finale Runde meldete einen Tool-Fehler (isError) trotz stop+Sentinel — "
                       "Ergebnis fraglich; bitte pruefen.",
            )
        return Classification(
            Kind.FINISH,
            retryable=False,
            reason="finish",
            detail="Genuiner Abschluss: agent_end + stopReason=stop + Sentinel + gueltige Reflexion.",
        )

    # (6) Any other terminal stopReason.
    return Classification(
        Kind.ABORT_UNKNOWN,
        retryable=True,
        reason="unknown_stop_reason",
        detail=f"Unerwarteter finaler stopReason={sr!r}.",
    )


def classify_stream(fileobj: TextIO) -> tuple[RunOutcome, Classification]:
    """Convenience: reduce + classify a stream in one call."""
    outcome = RunOutcome()
    reduce_stream(iter_events(fileobj, outcome), outcome)
    return outcome, classify(outcome)


# ---------------------------------------------------------------------------
# Lifecycle mapping (retry-then-blocked policy, §3.3)
# ---------------------------------------------------------------------------


def decide_lifecycle(
    classification: Classification,
    *,
    board_requires_review: bool,
    retries_left: int,
    continues_left: int = 0,
) -> LifecycleAction:
    """Map a classification to a single MC lifecycle action.

    Policy (in order): FINISH -> finish/review. Continueable self-completion
    abort with continues left -> continue (Fix B: a follow-up nudge in the SAME
    session). Retryable abort with retries left -> retry (fresh re-run).
    Everything else (both budgets exhausted, non-continueable/non-retryable)
    -> blocker.
    NEVER `mc failed` (FAILED -> {INBOX} only, auto-unassigns, no auto-redispatch).

    `continues_left` defaults to 0 so callers that don't opt in keep the exact
    old behavior (a continueable kind falls straight through to blocker).
    """
    c = classification
    if c.kind is Kind.FINISH:
        return LifecycleAction(
            action="finish",
            review=board_requires_review,
            classification=c,
        )

    # Fix 3: an externally interrupted run is terminal-but-benign — the
    # operator/backend owns the stop. NO retry, NO continue, NO blocker:
    # the task is already stopped/blocked server-side and the loop returns
    # to idle.
    if c.kind is Kind.INTERRUPTED:
        return LifecycleAction(action="halted_interrupted", classification=c)


    if c.kind in CONTINUEABLE_KINDS and continues_left > 0:
        return LifecycleAction(
            action="continue",
            nudge_prompt=CONTINUE_NUDGE_PROMPTS[c.kind],
            classification=c,
        )

    if c.retryable and retries_left > 0:
        return LifecycleAction(action="retry", classification=c)

    return LifecycleAction(
        action="blocker",
        blocker_type="technical_problem",
        question=c.detail,
        classification=c,
    )


# ---------------------------------------------------------------------------
# Pluggable MC lifecycle hooks (PROTOTYPE STUB — logs only, no backend call)
# ---------------------------------------------------------------------------


class MCLifecycle:
    """Interface the driver calls. Real impl shells out to the `mc` CLI."""

    def ack(self, task_id: str) -> None: ...
    def finish(self, task_id: str, reflection: str, *, review: bool) -> None: ...
    def set_blocker(self, task_id: str, *, blocker_type: str, question: str) -> None: ...
    def comment(self, task_id: str, text: str) -> None: ...

    def task_state(self, task_id: str) -> Optional[dict]:
        """``{"status", "assigned_agent_id"}`` of the task as MC sees it NOW,
        or None when it cannot be read (best-effort, never raises). The
        serve loop's end-of-run check uses it; None = no check."""
        return None

    def own_agent_id(self, task_id: str) -> Optional[str]:
        """This agent's id, or None when unknown (then nothing is compared)."""
        return None

    def task_is_active(self, task_id: str) -> Optional[bool]:
        """Is `task_id` still the agent's live current task?

        True/False when determinable, None when it cannot be determined
        (best-effort, fail-open — callers must treat None exactly like True,
        i.e. keep nudging/retrying as before). Used by `drive_live_run` to
        stop nudging/retrying a task that was already completed or reassigned
        by the operator out-of-band (e.g. a human closed the task manually
        while a long live run was still going — see the 2026-07-12 Bench-
        Studio incident where the bridge kept posting continue-nudges on an
        already-done task for 40 minutes).
        """
        return None


class LoggingLifecycle(MCLifecycle):
    """Prototype hook set — logs the INTENDED mc-CLI call, never hits backend."""

    def __init__(self, sink: Optional[Callable[[str], None]] = None) -> None:
        self._sink = sink or (lambda s: print(s, file=sys.stderr))
        self.calls: list[tuple] = []

    def _log(self, kind: str, msg: str) -> None:
        self.calls.append((kind,))
        self._sink(f"[mc-stub] {msg}")

    def ack(self, task_id: str) -> None:
        self.calls.append(("ack", task_id))
        self._sink(f"[mc-stub] mc ack            (task={task_id})  # inbox -> in_progress, stamp ack_at")

    def finish(self, task_id: str, reflection: str, *, review: bool) -> None:
        target = "review" if review else "done"
        self.calls.append(("finish", task_id, review))
        self._sink(
            f"[mc-stub] mc finish{' --review' if review else ''}  (task={task_id})  "
            f"# in_progress -> {target}, {len(reflection)}-char reflection"
        )

    def set_blocker(self, task_id: str, *, blocker_type: str, question: str) -> None:
        self.calls.append(("blocker", task_id, blocker_type))
        self._sink(
            f"[mc-stub] mc blocked --blocker-type {blocker_type}  (task={task_id})\n"
            f"          --question {question!r}"
        )

    def comment(self, task_id: str, text: str) -> None:
        self.calls.append(("comment", task_id))
        self._sink(f"[mc-stub] mc comment          (task={task_id})  # {text}")

    def task_is_active(self, task_id: str) -> Optional[bool]:
        self.calls.append(("task_is_active", task_id))
        self._sink(f"[mc-stub] mc me               (task={task_id})  # undeterminable in stub, fail-open")
        return None


# ---------------------------------------------------------------------------
# Driver — replay a stream through the lifecycle
# ---------------------------------------------------------------------------


def drive_run(
    fileobj: TextIO,
    lifecycle: MCLifecycle,
    *,
    task_id: str = "TASK",
    board_requires_review: bool = True,
    retries_left: int = 0,
    spawn: Optional[Callable[[], TextIO]] = None,
) -> LifecycleAction:
    """Drive an omp run to a TERMINAL decision: ack on session, then finish or
    blocker on resolution — owning the bounded-retry loop end to end.

    `drive_run` NEVER returns a non-terminal `retry`. On a retryable abort class
    with budget left AND a `spawn` executor (a callable returning a fresh omp
    stream), it re-spawns and re-drives up to `retries_left` times (design §3.3
    "re-run omp -p up to OMP_MAX_RETRIES ... If still in the abort class after all
    retries -> mc blocked"). When the budget is exhausted — or no `spawn`
    executor is wired (pure replay) — a retryable class collapses to a terminal
    `mc blocked`. This closes the retry-path silent-abort gap: there is no path
    where the run ends and the task is left `in_progress`.

    The ack fires exactly once (the first stream that emits `session`); retries
    re-run the same, already-claimed task, so they never re-ack.
    """
    attempts_left = retries_left
    current: TextIO = fileobj
    acked = False

    while True:
        outcome = RunOutcome()

        # Stream and ack as soon as the session line lands (claim the work, once).
        for _ev in reduce_events_streaming(iter_events(current, outcome), outcome):
            if not acked and outcome.saw_session:
                lifecycle.ack(task_id)
                acked = True
        if not acked and outcome.saw_session:
            lifecycle.ack(task_id)
            acked = True

        cls = classify(outcome)
        action = decide_lifecycle(
            cls, board_requires_review=board_requires_review, retries_left=attempts_left
        )

        # Retryable abort WITH a spawn executor and budget -> re-run omp, loop.
        if action.action == "retry" and spawn is not None and attempts_left > 0:
            lifecycle.comment(
                task_id, f"omp abort ({cls.reason}); retrying, {attempts_left} left"
            )
            attempts_left -= 1
            current = spawn()
            continue

        # Terminal from here. A stranded `retry` (budget exhausted or no executor)
        # collapses to a blocker so the run ALWAYS resolves terminally.
        if action.action == "finish":
            if not acked:
                # mc finish requires in_progress; a finishing run had output.
                lifecycle.ack(task_id)
                acked = True
            lifecycle.finish(task_id, outcome.reflection_block or "", review=action.review)
        else:
            if action.action == "retry":
                action = LifecycleAction(
                    action="blocker",
                    blocker_type="technical_problem",
                    question=cls.detail,
                    classification=cls,
                )
            lifecycle.set_blocker(
                task_id,
                blocker_type=action.blocker_type or "technical_problem",
                question=action.question or cls.detail,
            )

        action.reflection = outcome.reflection_block
        return action


def reduce_events_streaming(events: Iterable[dict], outcome: RunOutcome) -> Iterator[dict]:
    """Same fold as reduce_stream, but yields each event so the driver can act
    on `session` mid-stream (for the ack). Populates `outcome` in place."""
    last_turn_end = None
    for ev in events:
        t = ev.get("type")
        if t == "session":
            outcome.saw_session = True
            outcome.session_id = ev.get("id")
        elif t == "agent_start":
            outcome.saw_agent_start = True
        elif t == "turn_start":
            outcome.turns += 1
            outcome.last_turn_had_tool_error = False
        elif t == "tool_execution_start":
            outcome.tool_calls += 1
        elif t == "tool_execution_end":
            if ev.get("isError"):
                outcome.last_turn_had_tool_error = True
                if "[command cancelled]" in _tool_result_text(ev).lower():
                    outcome.tool_cancelled = True
        elif t == "message_end":
            msg = ev.get("message", {}) or {}
            if msg.get("role") == "assistant" and msg.get("stopReason") == "error":
                outcome.error_message = msg.get("errorMessage") or outcome.error_message
        elif t == "turn_end":
            last_turn_end = ev
        elif t == "agent_end":
            outcome.saw_agent_end = True
        yield ev
    if last_turn_end is not None:
        msg = last_turn_end.get("message", {}) or {}
        outcome.final_stop_reason = msg.get("stopReason")
        outcome.final_text = _assistant_text(msg)
        if msg.get("errorMessage"):
            outcome.error_message = msg.get("errorMessage")


# ---------------------------------------------------------------------------
# Live subprocess path + out-of-band wall-clock / no-progress watchdog (§3.3)
# ---------------------------------------------------------------------------


def supervise_stream(
    stream: TextIO,
    outcome: RunOutcome,
    *,
    kill: Callable[[], None],
    deadline: float,
    stream_idle_timeout: float,
    tee: Optional[TextIO] = None,
    now: Callable[[], float] = time.monotonic,
    poll_interval: float = 1.0,
) -> RunOutcome:
    """Reduce `stream` while an INDEPENDENT wall-clock + no-progress watchdog runs
    OUT OF BAND (design §3.3 "closes the hang case").

    Why out of band: a genuine hang (deadlocked provider read / TLS stall) emits
    no NDJSON, so `readline()` blocks forever. If the deadline check lived inside
    the read loop it would never run. So the blocking read happens on a daemon
    reader thread that stamps a REAL last-progress timestamp on every actual line
    read; the main thread drains parsed events on a `poll_interval` timer and
    evaluates BOTH deadlines even while the reader is wedged. On either deadline
    it flips `watchdog_killed`, calls `kill()` (SIGKILLs omp -> EOF unblocks the
    reader), and stops — so a hung omp can never leave the run non-terminal.

    `kill` is injected so this is unit-testable against a fake blocking pipe
    without spawning a real subprocess.
    """
    import threading
    import queue as _queue

    q: "_queue.Queue[object]" = _queue.Queue()
    _EOF = object()
    last_progress = now()
    lock = threading.Lock()

    def _reader() -> None:
        nonlocal last_progress
        try:
            # readline() (not `for line in stream`) — file iteration does read-ahead
            # buffering that can block on a pipe even when whole lines are ready,
            # which would defeat both the progress stamp and the idle watchdog.
            while True:
                raw = stream.readline()
                if raw == "":
                    break  # EOF (process exited / pipe closed by kill()).
                # Progress = ANY byte from the process, tracked before message_update
                # deltas are dropped, so a chatty-but-not-hung stream never trips idle.
                with lock:
                    last_progress = now()
                line = raw.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    outcome.parse_failures += 1
                    continue
                if not isinstance(obj, dict):
                    continue
                if obj.get("type") in _DROP_TYPES:
                    continue
                q.put(obj)
        finally:
            q.put(_EOF)

    reader = threading.Thread(target=_reader, name="omp-reader", daemon=True)
    reader.start()

    def _drain() -> Iterator[dict]:
        while True:
            try:
                item = q.get(timeout=poll_interval)
            except _queue.Empty:
                item = None
            t_now = now()
            with lock:
                idle = t_now - last_progress
            if t_now > deadline or idle > stream_idle_timeout:
                outcome.watchdog_killed = True
                kill()
                return
            if item is _EOF:
                return
            if item is not None:
                ev: dict = item  # type: ignore[assignment]
                if tee is not None:
                    tee.write(json.dumps(ev) + "\n")
                    tee.flush()
                yield ev

    reduce_stream(_drain(), outcome)
    reader.join(timeout=5)
    return outcome


def run_omp_subprocess(
    prompt: str,
    *,
    cwd: str,
    model: str,
    max_time: int = 900,
    stream_idle_timeout: int = 90,
    wall_clock_margin: int = 120,
    tee: Optional[TextIO] = None,
) -> RunOutcome:
    """Spawn `omp -p --mode json ...` and reduce its stdout under the independent
    wall-clock + no-progress watchdog (`supervise_stream`, design §3.3).

    This is the LIVE path. The supervisor is unit-tested via `supervise_stream`
    against a fake blocking pipe; this wrapper only wires the real subprocess.
    """
    import subprocess

    cmd = [
        "omp", "-p",
        "--cwd", cwd,
        "--mode", "json",
        "--model", model,
        "--approval-mode", "yolo",
        "--no-session",
        "--hide-thinking",
        "--max-time", str(max_time),
        prompt,
    ]
    outcome = RunOutcome()
    deadline = time.monotonic() + max_time + wall_clock_margin

    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, bufsize=1, cwd=cwd,
    )
    assert proc.stdout is not None
    try:
        supervise_stream(
            proc.stdout, outcome,
            kill=proc.kill,
            deadline=deadline,
            stream_idle_timeout=stream_idle_timeout,
            tee=tee,
        )
    finally:
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()
    if proc.returncode not in (0, None) and not outcome.saw_session:
        # exit 1/2 with no session -> launch/preflight (handled by classify()).
        outcome.saw_session = False
    return outcome


# ---------------------------------------------------------------------------
# Phase 2 — real mc-CLI lifecycle + persistent --serve poll loop (ADR-045 §4.3/§4.4)
# ---------------------------------------------------------------------------

import os
import re as _re
import shlex
import subprocess
import urllib.parse

# The task-active lock the forked recycler (omp-recycler.sh) gates on: while it
# is present an idle omp gap is NEVER read as a crash / idle-kill candidate.
TASK_LOCK_FILE = os.environ.get("OMP_TASK_LOCK_FILE", "/home/agent/.task-active.lock")

# Prompt-wrapping contract (§3.4). Without this the model ends a run with
# `Done.` and no sentinel -> classify() => SILENT_ABORT_NO_SENTINEL => blocker.
COMPLETION_INSTRUCTIONS = (
    "\n\n---\n"
    "WICHTIG — Abschluss-Protokoll (verbindlich):\n"
    "Wenn die Aufgabe vollstaendig erledigt ist, gib als ALLERLETZTE Ausgabe\n"
    "GENAU diesen Block aus (nichts danach), mit allen 4 Ueberschriften und\n"
    "mindestens 80 Zeichen Inhalt insgesamt:\n\n"
    "## Was wurde gemacht\n<kurz>\n"
    "## Was hat funktioniert\n<kurz>\n"
    "## Was war unklar\n<kurz>\n"
    "## Lesson für Agent-Memory\n<kurz>\n"  # lang-de-ok
    "TASK_COMPLETE\n\n"
    "Die Zeile `TASK_COMPLETE` MUSS die allerletzte nicht-leere Zeile sein.\n"
    "Ohne diesen Block gilt die Aufgabe als NICHT abgeschlossen.\n"
)


def _identity_block(home_dir: Optional[str] = None) -> str:
    """Reads CARD.md — the context-economy Stage 2 opt-in (agent.
    use_operating_card, rendered by docker_agent_sync into the claude-config
    bind mount, i.e. $HOME/.claude/ inside this container) — if present.

    Deliberately CARD-ONLY, no SOUL.md fallback: omp is opt-IN. An omp agent
    without the flag gets nothing here, exactly like before this feature
    existed — bridge.py must never start injecting the ~29KB SOUL.md into
    every dispatched prompt just because SOUL.md happens to sit on disk
    (docker_agent_sync writes it for every agent regardless of runtime). That
    would blow up context for every non-piloted omp agent (Qwen/DeepSeek
    degrade badly on oversized prompts) and would make flipping the flag back
    OFF on the pilot (Sparky) a regression instead of a clean rollback to the
    prior (empty) behaviour.

    Only the NATIVE driver (`omp -p` / the TUI in Window 0) still needs this
    prepend: that path is not started through acp_client.default_command.
    Under OMP_DRIVER=acp every `omp acp` process (task bridge AND chat
    daemon) gets the card as part of its system prompt at process start —
    `--append-system-prompt=$HOME/.claude/CARD.md`, see
    acp_client.card_prompt_args — so chats get it too, and the ACP call
    sites below do NOT prepend it again (it would be there twice).
    """
    home = home_dir or os.environ.get("HOME", "/home/agent")
    card_path = os.path.join(home, ".claude", "CARD.md")
    try:
        with open(card_path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def wrap_prompt(prompt: str, *, home_dir: Optional[str] = None, include_identity: bool = True) -> str:
    """Appends the §3.4 completion contract to the MC-built dispatch prompt,
    prepending the CARD.md identity block (Stage 2 opt-in only) when
    `include_identity` is set.

    `include_identity=False` for continue-nudges (see the `continue_once`
    callback in `run_omp_serve_loop`): a nudge resumes the SAME live omp
    session that already received the card on its first-dispatch prompt —
    re-prepending it on every nudge (up to OMP_MAX_CONTINUES times) would
    just burn context re-stating what the session already has.
    """
    body = (prompt or "").rstrip()
    if include_identity:
        identity = _identity_block(home_dir)
        if identity:
            body = f"{identity}\n\n---\n\n{body}"
    return body + COMPLETION_INSTRUCTIONS


def container_workspace_path(host_path: Optional[str]) -> Optional[str]:
    """Translate a host-side workspace path to the container `/workspace` view.

    Mirrors backend dispatch._container_workspace_path: the agent container
    mounts `~/.mc/workspaces/<slug>` at `/workspace`, so the host path in the
    poll response (`task.workspace_path`) must be rewritten. Returns None for a
    null path (ad-hoc tasks) so the caller can fall back to the mount root.
    """
    if not host_path:
        return None
    m = _re.match(r"^(?:/[^/]+)+?/\.mc/workspaces/([^/]+)(/.*)?$", host_path)
    if m:
        cand = os.path.normpath("/workspace" + (m.group(2) or ""))
        return cand if cand.startswith("/workspace") else "/workspace"
    m = _re.match(r"^(?:/[^/]+)+?/\.openclaw/workspace-([^/]+)(/.*)?$", host_path)
    if m:
        cand = os.path.normpath("/workspace" + (m.group(2) or ""))
        return cand if cand.startswith("/workspace") else "/workspace"
    return host_path


class McCliLifecycle(MCLifecycle):
    """Real lifecycle — shells out to the copied `mc` CLI (`mc ack|finish|blocked`).

    Task/board/attempt context is injected via env (the exact contract
    `mc_cli/config.py:from_env` reads). No new backend endpoint — the same
    lifecycle the whole fleet uses.
    """

    def __init__(
        self,
        *,
        api_url: str,
        token: str,
        task_id: str,
        board_id: Optional[str],
        attempt_id: Optional[str],
        mc_bin: str = "mc",
        agent_id: Optional[str] = None,
    ) -> None:
        self.api_url = api_url
        self.token = token
        self.board_id = board_id or ""
        self.attempt_id = attempt_id or ""
        self.mc_bin = mc_bin
        # The agent's own id — poll hands it over as `my_agent_id`. None:
        # looked up once via `mc me` the first time ownership is checked.
        self.agent_id = agent_id or None
        #: What the last task_state() read saw (for log lines).
        self.last_task_state: Optional[dict] = None

    def _env(self, task_id: str) -> dict:
        env = dict(os.environ)
        env["MC_API_URL"] = self.api_url
        env["MC_AGENT_TOKEN"] = self.token
        env["TASK_ID"] = task_id
        env["BOARD_ID"] = self.board_id
        env["X_DISPATCH_ATTEMPT_ID"] = self.attempt_id
        return env

    # Marker `_preflight_finish` in mc-cli prefixes onto its UsageError message
    # when `mc finish` is rejected purely because checklist items are still
    # open (see mc_cli/commands.py:_preflight_finish). Used to distinguish
    # "work is done except an out-of-role checklist item" from a genuine
    # technical failure (5xx, network, unparseable) — the two used to be
    # indistinguishable to this bridge and both collapsed into `blocked`.
    _CHECKLIST_OPEN_MARKER = "Checklist-Item(s) noch offen"
    # `mc finish` precondition message (mc_cli/commands.py): the task left
    # in_progress on purpose — see finish() below.
    _PARKED_STATUS_RE = re.compile(
        r"Task-Status ist '(waiting|inbox|done|cancelled|aborted|failed)'"
    )

    def _run(
        self, task_id: str, args: list[str], *, best_effort: bool = False,
    ) -> tuple[int, str]:
        """Run an mc-cli subcommand. Returns ``(exit_code, stderr_text)`` —
        ``exit_code`` is ``-1`` if the command could not be launched and
        ``best_effort`` swallowed the error."""
        cmd = [self.mc_bin, *args]
        try:
            proc = subprocess.run(
                cmd, env=self._env(task_id), capture_output=True, text=True, timeout=60,
            )
            stderr_text = (proc.stderr or proc.stdout or "").strip()
            if proc.returncode != 0:
                sys.stderr.write(
                    f"[mc-cli] {args[0]} exit={proc.returncode}: {stderr_text[:400]}\n"
                )
            return proc.returncode, stderr_text
        except Exception as e:  # noqa: BLE001 — lifecycle must never crash the loop
            sys.stderr.write(f"[mc-cli] {args[0]} raised {type(e).__name__}: {e}\n")
            if not best_effort:
                raise
            return -1, str(e)

    def ack(self, task_id: str) -> None:
        self._run(task_id, ["ack", task_id])

    def finish(self, task_id: str, reflection: str, *, review: bool) -> None:
        args = ["finish", task_id, reflection]
        if review:
            args.append("--review")
        # Terminal guarantee: a non-zero `mc finish` (backend rejected the
        # reflection, transient 5xx, ...) must NOT leave the task silently
        # in_progress — that is the exact silent-hang this runtime exists to
        # close. best_effort=True so a hard launch failure returns rc=-1 here
        # instead of raising past the fallback.
        rc, stderr_text = self._run(task_id, args, best_effort=True)
        if rc == 0:
            return

        parked = self._PARKED_STATUS_RE.search(stderr_text or "")
        if parked:
            # The task is no longer in_progress because someone MEANT it:
            # the agent parked it (`mc park` → waiting), the lead/operator
            # requeued it (inbox) or closed it (done/cancelled). Raising a
            # blocker here (incident 09.09.2026: waiting → blocked, approval
            # spam, lead re-dispatch) is wrong — the terminal state already
            # exists. Log and stand down.
            sys.stderr.write(
                f"[mc-cli] finish skipped: task {task_id} is already "
                f"'{parked.group(1)}' — no fallback, state is intentional\n"
            )
            return

        if self._CHECKLIST_OPEN_MARKER in (stderr_text or ""):
            # The agent's work is otherwise done — some checklist items are
            # still open, possibly because they are out of this agent's role
            # (e.g. a live Vercel deploy needing npm/node, which is a
            # Deployer's job). Blanket `blocked`/technical_problem would lie
            # about *why* the task stalled. Route to review instead, with a
            # handoff comment carrying the exact pending items, so the Board
            # Lead/Mark can see what's outstanding and reassign the rest.
            sys.stderr.write(
                f"[mc-cli] finish failed (rc={rc}) due to open checklist items "
                f"-> routing to review with handoff instead of blocked (task {task_id})\n"
            )
            self._run(
                task_id,
                [
                    "comment", "handoff",
                    "omp-bridge: `mc finish` could not close the task "
                    "because checklist items are open (possibly outside this "
                    f"agent's role). Details:\n{stderr_text}",
                ],
                best_effort=True,
            )
            review_rc, review_stderr = self._run(
                task_id, ["review", task_id], best_effort=True,
            )
            if review_rc == 0:
                return
            # The review rescue itself failed (network/5xx/concurrent status
            # change). We must NOT return here — that would leave the task
            # silently in_progress, the exact hang this runtime exists to
            # close. Fall through to the `blocked` fallback below, with a
            # question that makes clear both finish AND review failed.
            sys.stderr.write(
                f"[mc-cli] review rescue failed (rc={review_rc}) after checklist-open "
                f"finish -> falling back to blocked (task {task_id})\n"
            )
            self.set_blocker(
                task_id,
                blocker_type="technical_problem",
                question=(
                    "omp-bridge: `mc finish` failed on open checklist items "
                    f"and the rescue attempt `mc review` failed as well "
                    f"(exit={review_rc}). Blocked automatically instead of silently "
                    "leaving it hanging in in_progress — please check the result, "
                    f"clarify the open items and reassign the task. "
                    f"Details:\n{stderr_text}"
                ),
            )
            return

        # Genuinely unexpected failure (5xx, network, unparseable output,
        # missing `mc` binary, ...) — fall back to `blocked` (reversible,
        # notifies Mark) so every run still reaches a terminal state.
        sys.stderr.write(
            f"[mc-cli] finish failed (rc={rc}) -> falling back to blocked "
            f"to avoid a silent in_progress hang (task {task_id})\n"
        )
        self.set_blocker(
            task_id,
            blocker_type="technical_problem",
            question=(
                "omp-bridge could not move the task to review "
                f"(mc finish exit={rc}). Blocked automatically instead of silently "
                "leaving it hanging in in_progress — please check the result and "
                "reassign the task."
            ),
        )

    def set_blocker(self, task_id: str, *, blocker_type: str, question: str) -> None:
        self._run(
            task_id,
            ["blocked", task_id, "--blocker-type", blocker_type, "--question", question],
        )

    def comment(self, task_id: str, text: str) -> None:
        # Audit-only progress note (best-effort — a failed comment must not
        # abort the retry loop).
        self._run(task_id, ["comment", "progress", text], best_effort=True)

    #: Task statuses in which a run of THIS bridge may still go on: the task
    #: is being worked (in_progress) or the agent parked it itself (waiting).
    _ACTIVE_STATUSES = ("in_progress", "waiting")

    def _query_json(self, task_id: str, args: list[str]) -> Optional[dict]:
        """Run a read-only mc subcommand and parse the JSON object on its
        STDOUT (``_run`` prefers stderr, where a warning would hide the
        payload). None on any failure — never raises."""
        cmd = [self.mc_bin, *args]
        try:
            proc = subprocess.run(
                cmd, env=self._env(task_id), capture_output=True, text=True, timeout=60,
            )
        except Exception as e:  # noqa: BLE001 — a read must never crash the loop
            sys.stderr.write(f"[mc-cli] {args[0]} raised {type(e).__name__}: {e}\n")
            return None
        if proc.returncode != 0:
            sys.stderr.write(
                f"[mc-cli] {args[0]} exit={proc.returncode}: "
                f"{(proc.stderr or proc.stdout or '').strip()[:400]}\n"
            )
            return None
        text = proc.stdout or ""
        try:
            data = json.loads(text[text.index("{"):])
        except (ValueError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None

    def own_agent_id(self, task_id: str) -> Optional[str]:
        if self.agent_id is None:
            me = self._query_json(task_id, ["me"])
            if me and me.get("id"):
                self.agent_id = str(me["id"])
        return self.agent_id

    def task_state(self, task_id: str) -> Optional[dict]:
        """`mc task-get <id>` -> ``{"status", "assigned_agent_id"}``."""
        data = self._query_json(task_id, ["task-get", task_id])
        if not data or not data.get("status"):
            self.last_task_state = None
            return None
        assigned = data.get("assigned_agent_id")
        state = {
            "status": str(data["status"]),
            "assigned_agent_id": str(assigned) if assigned else None,
        }
        self.last_task_state = state
        return state

    def task_is_active(self, task_id: str) -> Optional[bool]:
        """Reads the TASK itself (`mc task-get`): active <=> status
        in_progress/waiting AND assigned to this agent.

        Not `mc me`'s ``current_task`` (incident 19.10.2026): for a worker in
        subagent-dispatch mode MC deliberately leaves ``current_task_id``
        unset, so ``current_task`` is null while the task is very much this
        agent's — the old check stopped the retry loop silently.

        Best-effort by design (fail-open, never raises): any read failure
        returns None, which `drive_live_run` treats exactly like True (keep
        nudging/retrying — the pre-existing behavior). Only a CONFIRMED other
        status or other assignee returns False.
        """
        state = self.task_state(task_id)
        if state is None:
            return None
        if state["status"] not in self._ACTIVE_STATUSES:
            return False
        if state["assigned_agent_id"] is None:
            return False  # unassigned = taken away from this agent
        me = self.own_agent_id(task_id)
        if me is None:
            return True  # status says active; ownership undeterminable -> fail-open
        return state["assigned_agent_id"] == me


def _set_task_lock(active: bool) -> None:
    path = os.environ.get("OMP_TASK_LOCK_FILE", TASK_LOCK_FILE)
    try:
        if active:
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(str(int(time.time())))
        elif os.path.exists(path):
            os.remove(path)
    except OSError as e:  # pragma: no cover — defensive (best-effort recycler gate)
        sys.stderr.write(f"[serve] task-lock {'set' if active else 'clear'} failed: {e}\n")


def _container_boot_epoch() -> Optional[float]:
    """Epoch this container's PID 1 started (review PR #522 B1, round 2).

    `omp-recycler.sh` respawns bridge.py in-place whenever it isn't alive —
    that never touches PID 1. Only a genuine container restart (Docker
    recreate/OOM-kill) gets a fresh PID 1. That makes PID 1's start time the
    one clock that tells "bridge-only respawn" and "real container restart"
    apart — `tui.child_alive()` cannot, because `entrypoint.sh:start_native()`
    always builds Window 0 (with a live shell child) BEFORE Window 1
    (bridge.py) starts, so the pane always looks "alive" on the very first
    serve_loop iteration regardless of which case this is.
    """
    try:
        btime = None
        with open("/proc/stat", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("btime "):
                    btime = int(line.split()[1])
                    break
        if btime is None:
            return None
        with open("/proc/1/stat", "r", encoding="utf-8") as fh:
            # comm (field 2) can contain spaces/parens; split after its
            # closing ")" so the fixed-width fields after it line up.
            rest = fh.read().rsplit(")", 1)[-1].split()
        # Field 22 (starttime, clock ticks since boot) is rest[19] once the
        # leading pid+comm+")" has been split off (fields 3.. become rest[0..]).
        starttime_ticks = int(rest[19])
        hz = os.sysconf("SC_CLK_TCK")
        return btime + (starttime_ticks / hz)
    except (OSError, ValueError, IndexError):  # pragma: no cover — defensive
        return None


def _read_task_lock_epoch(path: str) -> Optional[float]:
    """Parse the epoch `_set_task_lock(True)` wrote into the lock file."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return float(fh.read().strip())
    except (OSError, ValueError):
        return None


def _tmux_window_epoch(session: str, window: str = "0") -> Optional[float]:
    """Epoch the tmux Window 0 was created (#{window_created}), or None.

    The missing discriminator of the boot-epoch heuristic: when the WHOLE
    tmux server dies while the container lives on, entrypoint.sh's PID-1
    watchdog (entrypoint.sh:301-309) recreates the entire session — Window 0
    included — while PID 1 (and thus the boot epoch) never changes. The lock
    was written during this container life, so `lock >= boot` wrongly said
    "a turn is in flight" and startup recovery was skipped forever, leaving
    an orphaned lock and a deaf agent. The turn that wrote the lock ran in
    the OLD window: if the CURRENT Window 0 was created AFTER the lock, that
    turn cannot be alive, whatever the boot clock says.
    """
    try:
        out = subprocess.run(
            ["tmux", "display-message", "-p", "-t", f"{session}:{window}",
             "#{window_created}"],
            capture_output=True, text=True, timeout=5, check=True,
        ).stdout.strip()
        return float(out)
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


class FirstActivityAck:
    """Claim a task (``mc ack``: inbox -> in_progress) only once the model
    shows its first sign of life (2026-10-19, "delivering is not working").

    Before, serve_loop acked up front — 4 s after the poll claim, while the
    DGX Spark behind the slot runtime was switched off and nothing could ever
    answer (live: task 4de17c6a). The card said "in Arbeit" for 20 minutes of
    a dead endpoint. Now the ACP driver calls :meth:`trigger` from its event
    reader on the first text/thought chunk or tool call; until then the card
    stays ``inbox`` with ``dispatched_at`` set — delivered, not yet working.

    The ack itself runs on its own thread so the ACP reader never blocks on
    the ``mc`` subprocess. :meth:`wait` joins it before any terminal lifecycle
    step (``mc finish`` needs the in_progress precondition). Idempotent and
    thread-safe: at most one ``mc ack`` per task attempt.
    """

    def __init__(
        self, lifecycle: "MCLifecycle", task_id: str,
        on_fire: Optional[Callable[[], None]] = None,
    ) -> None:
        self._lifecycle = lifecycle
        self._task_id = task_id
        # Called once, right when the gate fires (the chat's task phase
        # "working"). Best-effort: a failing hook never blocks the claim.
        self._on_fire = on_fire
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._done = threading.Event()

    @property
    def fired(self) -> bool:
        return self._thread is not None

    def trigger(self) -> None:
        with self._lock:
            if self._thread is not None:
                return
            self._thread = threading.Thread(
                target=self._ack, name="ack-on-first-activity", daemon=True,
            )
            self._thread.start()
        if self._on_fire is not None:
            try:
                self._on_fire()
            except Exception:  # noqa: BLE001 — the hook never breaks the claim
                pass

    def _ack(self) -> None:
        try:
            self._lifecycle.ack(self._task_id)
            sys.stderr.write(
                f"[serve] model answered -> task {self._task_id[:8]} claimed (mc ack)\n"
            )
        except Exception as e:  # noqa: BLE001 — a failed claim must never kill the run
            sys.stderr.write(f"[serve] first-activity ack failed: {type(e).__name__}: {e}\n")
        finally:
            self._done.set()

    def wait(self, timeout: float = 90.0) -> bool:
        """Block until the triggered ack finished (True) or the timeout hit."""
        return self._done.wait(timeout)


def drive_live_run(
    lifecycle: MCLifecycle,
    run_once: Callable[[], RunOutcome],
    *,
    task_id: str,
    board_requires_review: bool,
    retries_left: int,
    pre_acked: bool = False,
    continues_left: int = 0,
    continue_once: Optional[Callable[[str], RunOutcome]] = None,
    classify_fn: Optional[Callable[[RunOutcome], "Classification"]] = None,
    ack_gate: Optional[FirstActivityAck] = None,
) -> LifecycleAction:
    """Live-path analogue of drive_run for the omp SUBPROCESS / native-TUI model.

    drive_run consumes a TextIO stream and re-derives the outcome; the live path
    already has a fully-reduced `RunOutcome` from `run_omp_subprocess` (which ran
    the out-of-band wall-clock/no-progress watchdog), so re-serialising it would
    DROP the `watchdog_killed` verdict. This reuses the genuinely reusable cores
    — `classify_fn` (default `classify`) + `decide_lifecycle` — with the same policy:
    ack once, then per outcome: FINISH -> finish; a continueable self-completion
    abort with continue-budget -> continue-nudge (`continue_once`, SAME session);
    a retryable abort with retry-budget -> retry (`run_once`, fresh re-run);
    both budgets spent -> terminal blocker. ALWAYS terminal (finish|blocker),
    never `mc failed`, never left `in_progress`.

    `pre_acked=True` when the caller already stamped `mc ack` (serve_loop acks up
    front so a long omp run cannot trip the 10-min ACK-timeout re-dispatch and so
    `mc finish` sees the required `in_progress` precondition).

    `continues_left` / `continue_once` opt into Fix B. `continue_once(nudge)`
    returns the RunOutcome of the nudged follow-up turn. Both default off so the
    subprocess path (no live session to continue) keeps the old behavior.

    `classify_fn` (Review #464 Blocker 1): the ACP path must classify through
    `classify_acp` (stopReason-based), NOT the native `classify` (stream-based).
    Without injection every ACP outcome fell to ABORT_UNKNOWN — a task could
    never finish and a cancel was retried like an error. Default keeps the
    native behavior byte-identical.

    `ack_gate` (2026-10-19, "delivering is not working"): the claim waits
    for the model. The task is acked only once the gate fired (first model
    chunk / tool call, see FirstActivityAck) or the outcome shows model
    output. Until then every bridge comment is HELD BACK — an agent comment
    on an unclaimed card is itself an implicit ACK in the backend
    (task_lifecycle.apply_ack_handshake: inbox -> in_progress), so a single
    "retrying" note would flip the card to "in Arbeit" with nothing running.
    A run whose model never answered ends as a blocker straight from inbox
    (a valid transition); the held notes and the classification follow the
    blocker. ``None`` keeps the old behavior (ack on ``saw_session``).
    """
    attempts_left = retries_left
    continues = continues_left
    acked = pre_acked
    held_notes: list[str] = []

    def _note(text: str) -> None:
        if acked or ack_gate is None:
            lifecycle.comment(task_id, text)
        else:
            held_notes.append(text)

    def _flush_notes() -> None:
        while held_notes:
            lifecycle.comment(task_id, held_notes.pop(0))

    def _claim_if_live(o: RunOutcome) -> None:
        nonlocal acked
        if acked:
            return
        if ack_gate is None:
            if o.saw_session:
                lifecycle.ack(task_id)
                acked = True
            return
        if ack_gate.fired or o.model_worked:
            ack_gate.trigger()  # no-op when the reader already fired it
            ack_gate.wait()
            acked = True
            _flush_notes()
    # Fix 1: per-Kind nudge count within this run — the 2nd+ nudge for the SAME
    # Kind escalates to the minimal copy-paste template (see _nudge_prompt_for).
    nudge_counts: dict[Kind, int] = {}
    outcome = run_once()
    while True:
        _claim_if_live(outcome)
        cls = classify_fn(outcome) if classify_fn is not None else classify(outcome)
        # The model is not there (ACP, ack gate). Nothing is broken in the
        # task, so: no retry into the dead endpoint (omp already retried for
        # minutes), no continue-nudge, no "missing sentinel" story.
        unreachable = (
            model_unreachable_text(outcome) if ack_gate is not None else None
        )
        if unreachable is not None and not acked:
            # Delivered, never claimed: leave it delivered. No blocker, and
            # no comment either (an agent comment would claim the card).
            # MC's ACK ladder returns it to the inbox with the reason while
            # the model stays away (task_runner, model-wait rule).
            if held_notes:
                sys.stderr.write(
                    f"[drive_live_run] {len(held_notes)} held note(s) dropped (awaiting model)\n"
                )
            sys.stderr.write(
                f"[drive_live_run] task {task_id}: model unreachable, not claimed "
                f"-> awaiting model ({unreachable})\n"
            )
            return LifecycleAction(
                action="awaiting_model", classification=cls,
                reflection=outcome.reflection_block,
            )
        if unreachable is not None:
            # The model worked, then went away (task 43788774): one blocker
            # that names the model as the cause.
            question = (
                "Modell nicht mehr erreichbar — die Arbeit wurde mitten im Lauf "
                f"unterbrochen ({unreachable}). Task fortsetzen, sobald das "
                "Modell wieder läuft."
            )
            lifecycle.comment(task_id, f"omp-bridge Klassifikation: {cls.reason} — {cls.detail}")
            lifecycle.set_blocker(task_id, blocker_type="technical_problem", question=question)
            return LifecycleAction(
                action="blocker", blocker_type="technical_problem",
                question=question, classification=cls,
                reflection=outcome.reflection_block,
            )
        # No continue executor (subprocess path): the continue budget does
        # not exist, so a kind that is both continueable and retryable
        # (ABORT_OUTPUT_CAP) falls through to its retry instead of a
        # stranded "continue" collapsing into a blocker.
        action = decide_lifecycle(
            cls, board_requires_review=board_requires_review,
            retries_left=attempts_left,
            continues_left=continues if continue_once is not None else 0,
        )
        # Continue-Nudge: resume the SAME session with a follow-up prompt (Fix B).
        if action.action == "continue" and continue_once is not None and continues > 0:
            # Stop nudging a task the operator already closed/reassigned out-
            # of-band (2026-07-12 Bench-Studio incident: 40min of continue-
            # nudges + comments on an already-done task). Only a CONFIRMED
            # False stops the loop — True/None (undeterminable) keep the
            # exact old fail-open behavior.
            if _ownership_lost(lifecycle, task_id, acked=acked or ack_gate is None):
                _log_halted_external(lifecycle, task_id)
                return LifecycleAction(
                    action="halted_external", classification=cls,
                    reflection=outcome.reflection_block,
                )
            if cls.kind is Kind.ABORT_OUTPUT_CAP:
                _note(
                    f"omp hit the output limit (max_tokens) while thinking; "
                    f"continued in same session (output cap), {continues} left"
                )
            else:
                _note(f"omp {cls.reason}; continue-nudge, {continues} left")
            continues -= 1
            attempt_index = nudge_counts.get(cls.kind, 0)
            nudge_counts[cls.kind] = attempt_index + 1
            nudge_prompt = _nudge_prompt_for(cls.kind, attempt_index)
            outcome = continue_once(nudge_prompt)
            if getattr(outcome, "resumed", None) is False:
                # Honest trail: the load failed, the turn ran in a fresh
                # session that got the full task prompt plus the nudge.
                _note(
                    "omp session could not be resumed "
                    f"({(outcome.resume_error or 'unknown')[:160]}); "
                    "continued in a fresh session with the task prompt"
                )
            continue
        if action.action == "retry" and attempts_left > 0:
            if _ownership_lost(lifecycle, task_id, acked=acked or ack_gate is None):
                _log_halted_external(lifecycle, task_id)
                return LifecycleAction(
                    action="halted_external", classification=cls,
                    reflection=outcome.reflection_block,
                )
            _note(f"omp abort ({cls.reason}); retrying in a fresh session, {attempts_left} left")
            attempts_left -= 1
            # Fresh session = fresh nudge history: a retry relaunches a BRAND-NEW
            # session that never saw the explanatory first nudge, so escalation
            # (Fix 1) must start over — otherwise the minimal template would fire
            # on a session that never got the normal prompt.
            nudge_counts = {}
            outcome = run_once()
            continue
        if action.action == "finish":
            lifecycle.finish(task_id, outcome.reflection_block or "", review=action.review)
        elif action.action == "halted_interrupted":
            # Fix 3: externally interrupted (heartbeat control channel) —
            # NO mc finish, NO blocker escalation, NO "omp abort (hang)"
            # comment. The backend already owns the stopped/blocked state;
            # the loop falls back to idle and the poll picks it up.
            sys.stderr.write(
                f"[drive_live_run] interrupted ({outcome.interrupt_kind}: "
                f"{outcome.interrupt_reason}) -> halt without escalation\n"
            )
        else:
            # Budget exhausted / no executor wired -> collapse to a terminal blocker.
            if action.action in ("retry", "continue"):
                action = LifecycleAction(
                    action="blocker", blocker_type="technical_problem",
                    question=cls.detail, classification=cls,
                )
            # Fix 2: partial-reflection salvage. A MALFORMED_REFLECTION collapse
            # often hides an almost-complete summary the model actually wrote —
            # today it survives only as a fragment quoted inside the blocker
            # question. If the last output cleared at least half the canonical
            # headers and the length floor, post it as its OWN progress comment
            # BEFORE the blocker lands, so Lead/operator see the agent's real
            # summary. Best-effort: a failed salvage must never break the
            # terminal blocker guarantee.
            if cls.kind is Kind.MALFORMED_REFLECTION:
                block = outcome.reflection_block or ""
                if _count_present_headers(block) >= 2 and len(block) >= MIN_REFLECTION_CHARS:
                    try:
                        _note("Partielle Reflexion (auto-gerettet vor Blocker): " + block)
                    except Exception as e:  # noqa: BLE001 — best-effort, never breaks the fallback
                        sys.stderr.write(
                            f"[drive_live_run] partial-reflection salvage comment failed "
                            f"(task {task_id}): {e}\n"
                        )
            # Blocker quality (Fix B §): post the bridge's OWN classification as a
            # fresh comment BEFORE blocking, so Lead/Operator (via Fix A triage)
            # see the real cause — not a stale reflection quoted from the run-up.
            # Unclaimed card (ack_gate, model never answered): the order flips —
            # blocker first, notes after — and the cause goes into the blocker
            # question itself, which is what the triage reads.
            classification_note = f"omp-bridge Klassifikation: {cls.reason} — {cls.detail}"
            if acked:
                lifecycle.comment(task_id, classification_note)
                lifecycle.set_blocker(
                    task_id,
                    blocker_type=action.blocker_type or "technical_problem",
                    question=action.question or cls.detail,
                )
            else:
                # The model never answered: block straight from inbox (never
                # claimed, never "in Arbeit"), THEN post what was held back —
                # on a blocked card a comment no longer flips the status.
                question = action.question or cls.detail
                if outcome.error_message and outcome.error_message not in question:
                    question = f"{question} — {outcome.error_message}"
                lifecycle.set_blocker(
                    task_id,
                    blocker_type=action.blocker_type or "technical_problem",
                    question=(
                        "The model did not respond — task was delivered, "
                        f"but never started. {question}"
                    ),
                )
                _flush_notes()
                lifecycle.comment(task_id, classification_note)
        if held_notes:
            sys.stderr.write(
                f"[drive_live_run] {len(held_notes)} held note(s) dropped "
                f"(run ended {action.action} without a claim)\n"
            )
        action.reflection = outcome.reflection_block
        return action


def _ownership_lost(lifecycle: MCLifecycle, task_id: str, *, acked: bool) -> bool:
    """Was the task taken away from this run (closed, reassigned)?

    Claimed (or no ack gate): #881's rule — ``task_is_active`` must say a
    CONFIRMED False. Delivered but not claimed yet (ack gate, the model has
    not answered): the card is legitimately still ``inbox``, so ``inbox``
    counts as ours too; only another status or another assignee is a loss.
    Without this, the first retry on an unclaimed card read ``inbox`` as
    "taken away" and the run ended silently (the safety net only looks at
    in_progress cards). Unreadable = not lost (fail-open)."""
    if acked:
        return lifecycle.task_is_active(task_id) is False
    read = getattr(lifecycle, "task_state", None)
    if read is None:
        return False
    try:
        state = read(task_id)
    except Exception:  # noqa: BLE001 — a read never breaks the loop
        return False
    if not state:
        return False
    if state.get("status") not in ("inbox", "in_progress", "waiting"):
        return True
    assigned = state.get("assigned_agent_id")
    if not assigned:
        return True  # unassigned = taken away from this agent
    try:
        me = lifecycle.own_agent_id(task_id)
    except Exception:  # noqa: BLE001
        me = None
    return bool(me and assigned != me)


TASK_STATE_FILENAME = "acp-task-state.json"


class TaskStateFile:
    """What the TASK channel does right now, for the agent's chat (19.10.2026).

    The chat's status came only from the chat daemon's ``busy`` flag, but a
    task runs through this bridge's own ACP client — so while a task ran,
    the chat said "Ready". The serve loop writes its phase here:
    ``delivered`` (picked up, the model has not answered — also after a run
    that ended "awaiting model", for as long as the poll holds that card),
    ``working`` (the model answered) or ``idle``. The file sits at the root of the omp
    sessions tree, which the backend reads through the ``omp-sessions``
    mount (``acp_chat_transport.read_acp_task_phase``). The heartbeater
    re-stamps ``updatedAt`` while a phase is not idle, so a crashed bridge's
    last phase ages out on the reader's side. Atomic (temp file + rename),
    best-effort: a write problem never touches the run."""

    def __init__(self, path: Optional[Path]) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self._phase = "idle"
        self._task_id: Optional[str] = None
        self._since = _now_iso_utc()

    def write(self, phase: str, task_id: Optional[str] = None) -> None:
        with self._lock:
            if phase != self._phase or task_id != self._task_id:
                self._since = _now_iso_utc()
            self._phase = phase
            self._task_id = task_id if phase != "idle" else None
            self._flush()

    def touch(self) -> None:
        with self._lock:
            if self._phase != "idle":
                self._flush()

    def _flush(self) -> None:
        if self.path is None:
            return
        data = {
            "version": 1,
            "phase": self._phase,
            "taskId": self._task_id,
            "since": self._since,
            "updatedAt": _now_iso_utc(),
        }
        tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(data), encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as e:
            sys.stderr.write(f"[serve] task state write failed: {e}\n")
            try:
                tmp.unlink()
            except OSError:
                pass


def _now_iso_utc() -> str:
    import datetime as _dt

    return _dt.datetime.now(_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _task_state_path() -> Optional[Path]:
    """``OMP_TASK_STATE_FILE``, else the root of the omp sessions tree the
    backend reads (``<agent dir>/sessions/``)."""
    explicit = (os.environ.get("OMP_TASK_STATE_FILE") or "").strip()
    if explicit:
        return Path(explicit)
    try:
        import acp_chat_events  # noqa: PLC0415 — sibling script

        directory = acp_chat_events.session_dir()
    except Exception:  # noqa: BLE001
        return None
    return directory.parent / TASK_STATE_FILENAME if directory is not None else None


_TASK_STATE: Optional[TaskStateFile] = None


def _task_state_for_loop() -> TaskStateFile:
    """The serve loop's state file (re-created when its path changes)."""
    global _TASK_STATE
    path = _task_state_path()
    if _TASK_STATE is None or _TASK_STATE.path != path:
        _TASK_STATE = TaskStateFile(path)
    return _TASK_STATE


def _touch_task_state() -> None:
    state = _TASK_STATE
    if state is not None:
        state.touch()


def _log_halted_external(lifecycle: MCLifecycle, task_id: str) -> None:
    """One log line with WHAT the ownership check saw — the old line said
    "done/review/reassigned" for every case, including the wrong one."""
    seen = getattr(lifecycle, "last_task_state", None) or {}
    sys.stderr.write(
        f"[drive_live_run] task {task_id} no longer active "
        f"(status={seen.get('status', '?')}, "
        f"assigned={seen.get('assigned_agent_id') or '-'}) -> stopping without nudge\n"
    )


def ensure_task_not_left_open(
    lifecycle: MCLifecycle, task_id: str, action: Optional["LifecycleAction"],
) -> bool:
    """End-of-run safety net: the bridge never leaves an open task without a
    blocker and a comment (drive_live_run's own promise: "never left
    in_progress"). Re-reads the task; still ``in_progress`` and assigned to
    this agent -> comment + ``technical_problem`` blocker. Returns True when
    it had to step in.

    Skipped for an interrupted run (the backend owns that state: Stop,
    foreign block, soft nudge) and when the task cannot be read (fail-open:
    no guess, no blocker on a hunch)."""
    if action is not None and action.action == "halted_interrupted":
        return False
    read = getattr(lifecycle, "task_state", None)
    if read is None:
        return False
    try:
        state = read(task_id)
    except Exception:  # noqa: BLE001 — best-effort, never breaks the loop
        return False
    if not state or state.get("status") != "in_progress":
        return False
    # Only a CONFIRMED own task gets the blocker — an unreadable identity is
    # no reason to block a card that may belong to someone else.
    try:
        me = lifecycle.own_agent_id(task_id)
    except Exception:  # noqa: BLE001
        me = None
    if not me or state.get("assigned_agent_id") != me:
        return False
    cls = action.classification if action is not None else None
    why = (cls.reason if cls is not None else None) or (action.action if action else "unbekannt")
    question = (
        f"omp-bridge: Lauf beendet ({why}), Task war noch offen — bitte pruefen "
        "und erneut zuweisen."
    )
    sys.stderr.write(f"[serve] task {task_id} still in_progress after the run ({why}) -> blocker\n")
    try:
        lifecycle.comment(task_id, question)
    except Exception:  # noqa: BLE001
        pass
    try:
        lifecycle.set_blocker(task_id, blocker_type="technical_problem", question=question)
    except Exception as e:  # noqa: BLE001
        sys.stderr.write(f"[serve] safety-net blocker failed for {task_id}: {e}\n")
    return True


# ── Turn context for the heartbeat control channel (Fix 3b, 2026-09-08) ────
# serve_loop sets this around every run_once/continue_once turn; the
# heartbeater thread reads it to report WHICH task is actually running.
# Thread-safe: the heartbeater runs on a daemon thread while serve_loop
# mutates from the main thread. After the turn the context is cleared, so
# the bridge stops reporting ids (legacy shape restored).
_TURN_CONTEXT_LOCK = threading.Lock()
_TURN_CONTEXT: Optional[dict] = None


def _set_turn_context(task_id: Optional[str], attempt_id: Optional[str]) -> None:
    """Set (both ids given) or clear (task_id None) the current turn context."""
    global _TURN_CONTEXT
    with _TURN_CONTEXT_LOCK:
        _TURN_CONTEXT = (
            {"task_id": str(task_id), "attempt_id": str(attempt_id or "")}
            if task_id
            else None
        )


def _get_turn_context() -> Optional[dict]:
    with _TURN_CONTEXT_LOCK:
        return dict(_TURN_CONTEXT) if _TURN_CONTEXT else None


# G5 (path-parity audit #521): the ACP path has no TUI pane, so the
# capture_pane scrape in _build_heartbeat_payload reads an empty/foreign tmux
# pane and ACP agents never reported a context%. The adapter stamps the latest
# usage_update-derived percent (omp's own context-window numbers, size/used)
# into this holder; _build_heartbeat_payload reports it through the SAME
# payload field (context_pct) on the SAME endpoint the Claude path uses
# (poll.sh heartbeat -> POST /me/heartbeat; backend receiver
# backend/app/routers/agents.py AgentHeartbeat.context_pct, Field(ge=0,
# le=100)). No second field, no second endpoint — the existing display works
# without frontend changes. The holder is a plain object,
# NOT a module global: the writer (on_event) runs on the acp-reader thread,
# which outlives its run — a module global let a late stamp poison whatever
# ran next (the omp-bridge lane's intermittent red). The holder is owned by
# whoever owns the value's lifetime: serve_loop creates one per loop (reset
# to 0.0 at the session change, #554; survives every turn WITHIN the task,
# #560), run_acp_once receives it explicitly, the heartbeater reads it via
# ``get``.
class ACPContextPct:
    """Thread-safe per-session holder for the last ACP context % (G5)."""

    __slots__ = ("_lock", "_pct")

    def __init__(self, initial: Optional[float] = None) -> None:
        self._lock = threading.Lock()
        self._pct = initial

    def set(self, pct: Optional[float]) -> None:
        with self._lock:
            self._pct = pct

    def get(self) -> Optional[float]:
        with self._lock:
            return self._pct

def _build_heartbeat_payload(
    status: str,
    capture_pane: Optional[Callable[[], str]],
    acp_context_pct: Optional[Callable[[], Optional[float]]] = None,
) -> dict:
    """CTX-01 follow-up part 2 (2026-08-10): merges a best-effort
    context percentage (scraped from the omp/openclaude TUI status line) into
    the heartbeat body. A separate function (instead of inline in
    `_default_send`), so it can be tested directly WITHOUT threading/urllib
    mocking.

    Fix 3b (2026-09-08): during a running turn the payload also carries
    `task_id`/`attempt_id` (set by serve_loop via `_set_turn_context`). That is
    the bridge's truth about WHICH task is running right now — independent of
    the DB status. The backend heartbeat uses it for the control channel
    (making stopped/blocked runs visible). GUARD: the value is ONLY reported
    while the task lock is active (`_turn_context` only exists inside a
    run_once turn) — after the turn ends the bridge sends NO ids any more.
    A scrape/context error must NEVER break the heartbeat.
    """
    payload: dict = {"status": status}
    turn_ctx = _get_turn_context()
    if turn_ctx is not None:
        payload["task_id"] = turn_ctx["task_id"]
        if turn_ctx.get("attempt_id"):
            payload["attempt_id"] = turn_ctx["attempt_id"]
    if capture_pane is not None:
        try:
            pct = context_detect.scrape_context_pct(capture_pane(), harness="openclaude")
            if pct is not None:
                payload["context_pct"] = float(pct)
        except Exception:  # noqa: BLE001 — scrape must never break the heartbeat
            pass
    # G5 (parity audit #521): the ACP path has no TUI pane — on
    # OMP_DRIVER=acp the scrape above reads an empty/foreign pane and yields
    # nothing. Fill the gap from the adapter's usage_update-stamped holder,
    # reporting through the SAME context_pct field on the SAME heartbeat the
    # Claude path uses (poll.sh heartbeat() is the template). A scrape hit
    # still wins, so native/Claude behaviour is byte-identical; the holder is
    # only consulted when the scrape produced nothing.
    if "context_pct" not in payload and acp_context_pct is not None:
        acp_pct = acp_context_pct()
        if acp_pct is not None:
            payload["context_pct"] = float(acp_pct)
    return payload


def start_heartbeater(
    api_url: str,
    token: str,
    *,
    interval: float = 30.0,
    _task_active: Optional[Callable[[], bool]] = None,
    _send: Optional[Callable[[str], None]] = None,
    _stop_event: Optional["threading.Event"] = None,
    _capture_pane: Optional[Callable[[], str]] = None,
    _on_control: Optional[Callable[[str, str], None]] = None,
    _acp_context_pct: Optional[Callable[[], Optional[float]]] = None,
) -> "threading.Event":
    """Daemon thread: POST /me/heartbeat the way poll.sh does it (working/idle).

    serve_loop blocks during drive_live_run — without its own thread
    last_task_activity_at/status freeze during a run: the UI wrongly
    shows the agent offline and the lifecycle watchdog (ADR-046) loses its
    liveness basis. The status source is the task lock (same semantics as
    the omp-recycler). Errors are swallowed — the heartbeat must never
    break the driver.

    `_capture_pane` (CTX-01 follow-up part 2): optional pane-text supplier
    (e.g. `NativeTuiController.capture_pane`) for the best-effort
    context-percentage scrape, see `_build_heartbeat_payload`.

    `_on_control` (Fix 3, omp stop-signal): optional callback for the
    `control` field of the heartbeat response ({"interrupt": "hard"|"soft",
    "reason": str}). Called with (interrupt, reason) as soon as the
    backend sends a control instruction; the bridge turns that into a
    threading.Event that `_observe_native_turn` checks every round.
    A response WITHOUT a control field = old behaviour (no callback call).
    Returns the stop event (for tests/shutdown).
    """
    import threading
    import urllib.request

    stop = _stop_event or threading.Event()
    task_active = _task_active or (lambda: os.path.exists(
        os.environ.get("OMP_TASK_LOCK_FILE", "/home/agent/.task-active.lock")
    ))

    def _default_send(status: str) -> "dict | None":
        """POST one heartbeat; returns the parsed response body (None on any
        transport/parse problem) so the control loop can read `control`."""
        req = urllib.request.Request(
            f"{api_url}/api/v1/agent/me/heartbeat",
            data=json.dumps(
                _build_heartbeat_payload(status, _capture_pane, _acp_context_pct)
            ).encode(),
            headers={
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        body = urllib.request.urlopen(req, timeout=10).read()
        try:
            parsed = json.loads(body.decode("utf-8", "replace"))
            return parsed if isinstance(parsed, dict) else None
        except (json.JSONDecodeError, ValueError):
            return None

    send = _send or _default_send

    def _loop() -> None:
        while not stop.wait(interval):
            _touch_task_state()  # keep the chat's task phase fresh
            try:
                resp = send("working" if task_active() else "idle")
                if _on_control is not None and isinstance(resp, dict):
                    control = resp.get("control")
                    if isinstance(control, dict):
                        interrupt = str(control.get("interrupt") or "")
                        if interrupt in ("hard", "soft"):
                            _on_control(
                                interrupt, str(control.get("reason") or "")
                            )
            except Exception:  # noqa: BLE001 — heartbeat is best-effort
                pass

    threading.Thread(target=_loop, name="omp-heartbeater", daemon=True).start()
    return stop


# Path the `mc` CLI reads task context from (mc_cli/config.py:from_env, file
# wins over stale process env). poll.sh writes this for claude agents; the omp
# bridge replaced poll.sh, so we write it here — see write_task_context_env.
MC_CONTEXT_ENV_PATH = "/tmp/mc-context.env"


def write_task_context_env(task: dict, path: str = MC_CONTEXT_ENV_PATH) -> bool:
    """Write the per-dispatch task context the `mc` CLI needs.

    The model's own `mc ack|deliverable|done` calls read TASK_ID / BOARD_ID /
    X_DISPATCH_ATTEMPT_ID via mc_cli/config.py:from_env, which resolves this
    file FIRST (it wins over the process env that still carries the previous
    dispatch's ids). For claude agents poll.sh writes it on every new_task; the
    native-TUI omp bridge dropped poll.sh, so without this the model has no task
    context — `mc ack` fails with a "TASK_ID … must be set" error and status calls
    are rejected "Missing X-Dispatch-Attempt-Id". Mirrors the exact 3-key
    contract of docker/shared/poll.sh and mc_cli/commands.py:_cmd_recover.

    Best-effort: an unwritable file must never crash the serve loop.
    """
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(f"TASK_ID={task.get('id') or ''}\n")
            f.write(f"BOARD_ID={task.get('board_id') or ''}\n")
            f.write(f"X_DISPATCH_ATTEMPT_ID={task.get('dispatch_attempt_id') or ''}\n")
        return True
    except OSError as e:  # noqa: BLE001 — context file is best-effort
        sys.stderr.write(f"[serve] mc-context.env write failed: {e}\n")
        return False


# ── Interaction Model 2.0: thread-message consumption (comm_v2) ─────────────
# Python port of the docker/shared/poll.sh message path for the native omp TUI.
# The backend only sends `new_messages` (and only understands `?acked_seq=`) for
# agents with agent.comm_v2=true — so for every other agent this key is ABSENT,
# no queue/ack file is ever written, no acked_seq param is appended, and the
# poll URL + delivery behaviour stay byte-identical to the pre-comm_v2 bridge.
#
# Contract (mirrors poll.sh build_acked_seq_param / _record_ack /
# queue_or_deliver / flush_msg_queue / deliver_messages):
#   1. Queue every incoming message crash-safe as <seq>__<thread_id>.msg BEFORE
#      any delivery, so a crash never drops a message and the ack is only ever
#      set for something actually delivered.
#   2. Flush ONLY at a turn boundary with no dispatch/inject in flight.
#   3. Per message: deliver (native inject) → verify (composer submit) → on
#      success write the per-thread ack high-water + delete the queue file. A
#      failed verify stops the flush with NO ack (at-least-once; the backend
#      redelivers seq > last_acked_seq).
#   4. Ack = only what was truly delivered. Never ack at queue time.

MSG_QUEUE_DIR = os.environ.get("OMP_MSG_QUEUE_DIR", "/home/agent/.msg-queue")
MSG_ACK_DIR = os.environ.get("OMP_MSG_ACK_DIR", "/home/agent/.msg-acked")

# W2.1 nudge+pull (ADR-071, port of poll.sh's deliver_messages_nudge / see
# scripts/grok-bridge.py for the reference impl): in nudge mode the bridge
# injects only a short 📬 wake-up line at the turn gate; the agent pulls the
# actual content itself via `mc inbox`, and the SERVER-side ack from that call
# advances the cursor — the bridge itself never acks locally in this mode.
# Default stays "paste" (byte-identical behaviour) until the per-agent live
# gate has passed. NOTE: the omp container is fed MSG_DELIVERY_MODE=nudge by
# the compose renderer as of PR #148 — this path goes live the moment
# comm_v2 is flipped on for the agent, so it must be correct from day one.
MSG_DELIVERY_MODE = (os.environ.get("MSG_DELIVERY_MODE", "paste").strip() or "paste")
NUDGE_REMIND_SECONDS = float(os.environ.get("NUDGE_REMIND_SECONDS", "600"))
# Hard ceiling for ONE message/comment processing turn (incident 09.09.2026:
# a nudge turn silently resumed a withdrawn task for 48 min — invisible to
# MC because no task was in flight). A nudge is "read inbox, react": if the
# model is still going after this long, the gate cancels the turn (Escape)
# and re-opens. 0 disables.
MSG_TURN_DEADLINE_SECONDS = float(os.environ.get("MSG_TURN_DEADLINE_SECONDS", "900"))
MSG_NUDGE_STATE_FILE = os.environ.get("OMP_MSG_NUDGE_STATE_FILE", "/home/agent/.msg-nudge-state")
MSG_NUDGE_MSG_FILE = os.environ.get("OMP_MSG_NUDGE_MSG_FILE", "/home/agent/.msg-nudge.msg")


def build_acked_seq_param(ack_dir: str = MSG_ACK_DIR) -> str:
    """URL-encoded JSON ``{thread_id: high_water_seq}`` for the poll's
    ``?acked_seq=``. Returns "" when nothing has been delivered yet (no ack
    files) — the caller then appends no query param, so the poll URL is
    byte-identical to the pre-comm_v2 one. Mirrors poll.sh build_acked_seq_param.
    """
    if not os.path.isdir(ack_dir):
        return ""
    try:
        names = os.listdir(ack_dir)
    except OSError:
        return ""
    acked: dict[str, int] = {}
    for tid in names:
        f = os.path.join(ack_dir, tid)
        if not os.path.isfile(f):
            continue
        try:
            with open(f, encoding="utf-8") as fh:
                acked[tid] = int(fh.read().strip())
        except (OSError, ValueError):
            continue
    if not acked:
        return ""
    return urllib.parse.quote(
        json.dumps(acked, separators=(",", ":"), sort_keys=True)
    )


def _record_ack(ack_dir: str, tid: str, seq: int) -> None:
    """Advance the per-thread high-water ack (one file per thread). Only ever
    advances, never regresses (mirrors poll.sh _record_ack)."""
    os.makedirs(ack_dir, exist_ok=True)
    f = os.path.join(ack_dir, tid)
    cur = 0
    try:
        with open(f, encoding="utf-8") as fh:
            cur = int(fh.read().strip() or 0)
    except (OSError, ValueError):
        cur = 0
    if seq > cur:
        with open(f, "w", encoding="utf-8") as fh:
            fh.write(str(seq))


def _format_message(m: dict) -> str:
    """Delivery text for one thread-message — same shape as poll.sh
    queue_or_deliver: a header, the raw body, and the ``[thread … seq …]``
    footer anchor the verify/reply flow keys on."""
    tid = str(m.get("thread_id"))
    seq = int(m["seq"])
    body = m.get("body") or ""
    return "\n".join([
        "# Neue Nachricht (Interaction 2.0)",
        "",
        body,
        "",
        f"[thread {tid} · seq {seq} · von {m.get('sender', '?')} "
        f"· typ {m.get('message_type', '?')}]",
    ])


def queue_messages(payload: Optional[dict], queue_dir: str = MSG_QUEUE_DIR) -> int:
    """Persist each ``new_messages`` entry as ``<seq08d>__<thread_id>.msg`` BEFORE
    any delivery (crash-safe). Idempotent: a redelivered message overwrites the
    same file with identical content. Returns the number written.

    The seq is zero-padded to 8 digits so a plain lexical filename sort equals
    poll.sh's ``sort -n`` numeric order (thread_id is a UUID with no ``_`` so the
    ``__`` split is unambiguous). No-op — and no directory created — when the
    payload carries no ``new_messages`` (the comm_v2=false case)."""
    if not payload or not isinstance(payload, dict):
        return 0
    msgs = payload.get("new_messages") or []
    if not msgs:
        return 0
    os.makedirs(queue_dir, exist_ok=True)
    n = 0
    for m in msgs:
        try:
            seq = int(m["seq"])
            tid = str(m["thread_id"])
        except (KeyError, ValueError, TypeError):
            continue
        fname = f"{seq:08d}__{tid}.msg"
        try:
            with open(os.path.join(queue_dir, fname), "w", encoding="utf-8") as fh:
                fh.write(_format_message(m))
            n += 1
        except OSError as e:  # noqa: BLE001 — one bad write must not abort the rest
            sys.stderr.write(f"[serve] queue_messages write failed: {e}\n")
    return n


def msg_queue_files(queue_dir: str = MSG_QUEUE_DIR) -> list[str]:
    """Queued message basenames, seq-ascending (zero-padded prefix → lexical ==
    numeric)."""
    try:
        names = [n for n in os.listdir(queue_dir) if n.endswith(".msg")]
    except OSError:
        return []
    return sorted(names)


# ── nudge+pull delivery (MSG_DELIVERY_MODE=nudge) ────────────────────────────
# Python port of scripts/grok-bridge.py's deliver_messages_nudge for the native
# omp TUI: same per-thread high-water dedup statefile, same immediate-on-
# higher-seq / remind-after-NUDGE_REMIND_SECONDS semantics, same "never ack
# locally" contract. The one omp-specific difference: omp's inject_file already
# has its own verified composer-submit + retry loop (see NativeTuiController.
# inject_file below), so its bool return IS the verify — no extra pane-token
# scraping is layered on top here.


def _nudge_thread_seqs(messages: list) -> dict[str, int]:
    """Per-thread max seq from a new_messages payload (seq is only unique
    WITHIN a thread — a global max would dedup across threads incorrectly)."""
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


def _nudge_state_read(path: str) -> dict[str, tuple[int, float]]:
    """NUDGE_STATE_FILE → {thread_id: (last_nudged_seq, epoch)}. Malformed
    lines are skipped (a corrupt state file must degrade to re-nudging, never
    to crashing the poll loop)."""
    state: dict[str, tuple[int, float]] = {}
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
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


def _nudge_state_write(path: str, seqs: dict[str, int], now: float) -> None:
    """Overwrite the state file with the high-water for every currently
    pending thread — one nudge covers ALL of them (the agent reads everything
    via `mc inbox`)."""
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("".join(f"{tid} {seq} {int(now)}\n" for tid, seq in seqs.items()))


def build_comment_nudge_text(pending: dict, *, chat: bool = False) -> str:
    """One wake-up line per task with new comments — the content itself is
    pulled by the agent (`mc task-get` prints the thread).

    ``chat=True`` (ACP driver): the wake-up lands in the agent's CHAT session,
    not in a run — the gate waits until the run's turn is over. "then keep
    working right away" made that chat do the task itself (round-1 user test
    t1, MUST-1); the server refuses such writes from the chat now
    (chat_session_guard). So: read, tell the operator, do not change it — a
    task that needs more work gets a new run from MC.

    Round-4 user test t1 SHOULD-1: "kein mc comment" flat out kept the chat
    from ever answering in the task thread. A plain reply (``message``) is
    allowed there — the server stores it as the chat's reply, no watchdog
    counts it — so the chat may answer when the operator asks for it; the
    run-state comments stay forbidden. No echo loop: the agent's own comments
    are never delivered back to it (backend ``agents._is_deliverable_for``)."""
    parts = [
        f"Task {tid}: {n} neue(r) Kommentar(e) — lies sie jetzt mit: mc task-get {tid}"
        for tid, n in pending.items()
    ]
    if chat:
        reply_id = next(iter(pending)) if len(pending) == 1 else "<id>"
        return (
            "📬 Neue Kommentare auf deiner Aufgabe (Operator/Lead/System). "
            + " | ".join(parts)
            + " — Die Aufgabe selbst wird nur in ihrem eigenen Lauf bearbeitet, nicht "
            "hier im Chat: lies die Kommentare und sag dem Operator kurz, was drinsteht. "
            "Aendere nichts an der Aufgabe (kein mc comment progress/resolution/evidence/"
            "blocker/reflection, kein mc checklist/deliverable/finish). Bittet der Operator "
            "im Kommentar um eine Antwort, darfst du sie dort geben: "
            f'mc comment message "<Antwort>" --task-id {reply_id}'
            # Round-5 t1 NICE-3: the model announcing "the next entry follows here" — the chat
            # writes only when asked; the run writes its own notes.
            + ". Kündige nichts an, was du nicht selbst tust: kein \"nächster Eintrag "
            "folgt\", kein Update-Versprechen — Notizen schreibt der Lauf selbst."
        )
    return (
        "📬 Neue Kommentare auf deinem aktiven Task (Operator/Lead/System). "
        + " | ".join(parts)
        + " — dann arbeite sofort weiter."
    )


def build_nudge_text(global_max: int, epoch: int) -> str:
    """Single-line wake-up, same shape as poll.sh — plus a tool hint the omp
    TUI needs: in a fresh session (container recreate, no CARD yet) the model
    read "mc inbox" as a tool name and reached for its built-in irc tool
    ("IRC inbox empty", 2026-09-02) — the message was never read."""
    return (
        f"📬 Neue Nachrichten (bis seq {global_max}, {epoch}) — "
        f"lies sie jetzt mit: mc inbox "
        f"(`mc` ist ein Shell-Befehl: im Bash-Tool ausführen, NICHT das irc-Tool)"
    )


def _clear_stale_queue_files(queue_dir: str, log: Callable[[str], None]) -> None:
    """Paste-mode leftovers are dead weight in nudge mode — their bodies are
    never injected, and the server keeps redelivering anything unacked until
    the agent pulls it via `mc inbox`. Deleting them loses nothing."""
    stale = msg_queue_files(queue_dir)
    if not stale:
        return
    for name in stale:
        try:
            os.remove(os.path.join(queue_dir, name))
        except OSError:
            pass
    log(
        f"nudge: {len(stale)} stale paste-mode queue file(s) entfernt "
        f"(Inhalt kommt via mc inbox)."
    )


class _MsgDelivery:
    """comm_v2 thread-message consumer for the native omp TUI.

    Flushes ONE queued message per idle turn boundary through the SAME
    ``inject_file`` + composer-submit verify the task path uses, and writes the
    per-thread ack high-water only after a verified submit. One-at-a-time is
    deliberate: unlike poll.sh (which re-checks a clean-prompt gate per paste),
    the native TUI has no cheap re-checkable idle gate mid-flush — after a
    message is injected the model opens a turn to process it, so the next message
    must wait for THAT turn's terminal ``turn_end`` in the hook signal. We track
    the signal-file byte offset at injection time and hold the gate closed until
    a terminal ``turn_end`` is appended beyond it.

    While a message is being processed we HOLD the recycler's task lock
    (omp-recycler.sh gates every Window-0 relaunch / bridge-respawn on it, see
    ``task_active``): otherwise the recycler would read the idle gap as a dead
    TUI and respawn Window 0 mid-turn, killing the model's response despite the
    ack. The lock is released the moment the processing turn ends.

    The awaiting offset is a byte position into the signal file, so it is
    invalidated whenever a task dispatch truncates the signal to 0 (each
    ``run_native_turn`` calls ``truncate_signal``). Two guards keep that from
    dead-locking the gate: serve_loop calls :meth:`reset_awaiting` when it
    commits to a dispatch, AND :meth:`gate_open` self-heals if it ever sees the
    signal file shorter than the stored offset (it was truncated underneath us)."""

    def __init__(
        self, controller, *, signal_file: str, queue_dir: str, ack_dir: str,
        task_lock_path: str, nudge_state_file: Optional[str] = None,
        nudge_msg_file: Optional[str] = None,
        remind_seconds: float = NUDGE_REMIND_SECONDS,
        log: Optional[Callable[[str], None]] = None,
        acp_prompt: Optional[Callable[[str], bool]] = None,
        acp_busy: Optional[Callable[[], Optional[bool]]] = None,
    ) -> None:
        self.ctrl = controller
        # Under OMP_DRIVER=acp there is no native TUI in Window 0 (fix
        # omp-acp-no-tui-window) — every inject_file() paste would fail
        # forever. serve_loop hands in a sender that prompts the chat daemon
        # (acp_chat.py --serve) instead; None keeps the native paste path.
        self._acp_prompt = acp_prompt
        # Under ACP: "is the chat daemon answering right now?" (its `state`
        # op) — True / False, None = unknown. The task lock says nothing
        # about a reply the operator started in the chat; without this the
        # gate stood open and every poll's wake-up met a running turn
        # (22.10.2026). Only asked when `acp_prompt` is set.
        self._acp_busy = acp_busy
        # Why gate_open() last said no — the callers' log lines name it.
        self._gate_closed_why: str = "omp working / dispatch in flight"
        self.signal_file = signal_file
        self.queue_dir = queue_dir
        self.ack_dir = ack_dir
        self.task_lock_path = task_lock_path
        self.nudge_state_file = nudge_state_file or MSG_NUDGE_STATE_FILE
        self.nudge_msg_file = nudge_msg_file or MSG_NUDGE_MSG_FILE
        self.remind_seconds = remind_seconds
        self.log = log or (lambda m: sys.stderr.write("[serve] " + m + "\n"))
        # Byte offset of the signal file's EOF at the moment of the last
        # injection; None means "no message-processing turn is in flight".
        self._awaiting_offset: Optional[int] = None
        # True only while WE hold the recycler task lock for a message turn, so
        # we never remove a lock a real task dispatch is holding.
        self._holds_lock: bool = False
        # task_id → number of new comments seen since the last wake-up.
        self._pending_comments: dict = {}
        # One-shot notice for the next wake-up: the task the model was
        # working on has been withdrawn (hard interrupt "entzogen") — the
        # next turn must NOT resume that work.
        self._withdrawn_notice: Optional[str] = None
        # Wall-clock start of the message turn we are awaiting (deadline).
        self._awaiting_since: Optional[float] = None
        # A serve start means a fresh omp session that has never seen the
        # CARD.md identity block (task dispatches prepend it themselves, see
        # wrap_prompt). The FIRST nudge carries it once so the model knows
        # what `mc` is; later nudges resume a session that already has it.
        # Native TUI only: under ACP the card is in the system prompt.
        self._card_pending: bool = True
        self.home_dir: Optional[str] = None

    def _signal_size(self) -> int:
        try:
            return os.path.getsize(self.signal_file)
        except OSError:
            return 0

    def _terminal_turn_end_after(self, offset: int) -> bool:
        try:
            with open(self.signal_file, "rb") as fh:
                fh.seek(offset)
                data = fh.read()
        except OSError:
            return False
        for raw in data.split(b"\n"):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except (json.JSONDecodeError, ValueError):
                continue
            if (isinstance(obj, dict) and obj.get("kind") == "turn_end"
                    and obj.get("stopReason") in ("stop", "error", "aborted")):
                return True
        return False

    def _acp_send(self, text: str, what: str) -> bool:
        """ACP delivery of a wake-up text: one `prompt` to the chat daemon.
        The daemon serialises its own turns (`busy` → False → retried on the
        next poll), so unlike the native path we take NO recycler lock and
        set NO awaiting offset — the native turn-end hook signal never fires
        under ACP and would hold the gate shut forever. Never raises."""
        try:
            ok = bool(self._acp_prompt(text))
        except Exception as e:  # noqa: BLE001 — a dead socket must not kill the poll loop
            self.log(f"{what}: ACP delivery failed (swallowed): {type(e).__name__}: {e}")
            return False
        if not ok:
            self.log(f"{what}: ACP delivery failed (busy/unreachable) — retry on the next poll.")
        return ok

    def _acquire_msg_lock(self) -> None:
        """Hold the recycler task lock for the duration of a message turn."""
        try:
            with open(self.task_lock_path, "w", encoding="utf-8") as fh:
                fh.write(str(int(time.time())))
            self._holds_lock = True
        except OSError as e:  # noqa: BLE001 — best-effort recycler gate
            sys.stderr.write(f"[serve] msg task-lock set failed: {e}\n")

    def _release_msg_lock(self) -> None:
        """Release only a lock WE took (never one held by a task dispatch)."""
        if not self._holds_lock:
            return
        try:
            if os.path.exists(self.task_lock_path):
                os.remove(self.task_lock_path)
        except OSError:
            pass
        self._holds_lock = False

    def reset_awaiting(self) -> None:
        """Drop the message-in-flight window (serve_loop calls this when it
        commits to a task dispatch — the dispatch truncates the signal and takes
        over Window 0, so the awaited offset is moot and its lock must not linger
        into the dispatch's own lock management)."""
        self._awaiting_offset = None
        self._awaiting_since = None
        self._release_msg_lock()

    def _message_turn_overdue(self) -> bool:
        if not MSG_TURN_DEADLINE_SECONDS or self._awaiting_since is None:
            return False
        return (time.time() - self._awaiting_since) > MSG_TURN_DEADLINE_SECONDS

    def _cancel_overdue_message_turn(self) -> None:
        """Deadline safety net: a message turn is 'read + react', never a
        48-minute build. Escape the TUI turn (rung 2 of the abort ladder)
        and re-open the gate; the model's next dispatch/nudge is fresh."""
        self.log(
            f"message turn overdue (> {MSG_TURN_DEADLINE_SECONDS:.0f}s) — "
            "cancelling the turn (Escape) and re-opening the gate."
        )
        run = getattr(self.ctrl, "_run", None)
        target = getattr(self.ctrl, "target", None)
        if callable(run) and target:
            try:
                run(["send-keys", "-t", target, "Escape"])
            except Exception as e:  # noqa: BLE001 — best-effort
                self.log(f"overdue cancel failed (swallowed): {type(e).__name__}: {e}")
        self.reset_awaiting()

    def gate_open(self) -> bool:
        # (1) resolve a message-in-flight window FIRST so a completed (or
        #     truncated-away) processing turn releases our lock before the
        #     dispatch-in-flight check below can trip on it.
        if self._awaiting_offset is not None:
            if self._message_turn_overdue():
                self._cancel_overdue_message_turn()
            elif self._signal_size() < self._awaiting_offset:
                # Signal truncated underneath us (a task dispatch) — the awaited
                # turn is gone; stop waiting instead of dead-locking forever.
                self.reset_awaiting()
            elif self._terminal_turn_end_after(self._awaiting_offset):
                self._awaiting_offset = None
                self._release_msg_lock()
            else:
                return False  # model still processing our last message
        # (2) no dispatch / task-run in flight (the recycler's task lock).
        if os.path.exists(self.task_lock_path):
            self._gate_closed_why = "omp working / dispatch in flight"
            return False
        # (3) ACP: the chat daemon runs one turn at a time. A wake-up sent
        #     into a running reply is only refused (`busy`) — ask first and
        #     send nothing while it answers. Unknown (daemon unreachable, an
        #     older daemon) keeps the gate open: the prompt then reports its
        #     own failure and the next poll retries.
        if self._acp_prompt is not None and self._acp_busy is not None:
            try:
                busy = self._acp_busy()
            except Exception as e:  # noqa: BLE001 — a probe hiccup never kills the poll loop
                self.log(f"gate: ACP status not readable (swallowed): {type(e).__name__}: {e}")
                busy = None
            if busy is True:
                self._gate_closed_why = "chat daemon is answering (turn running)"
                return False
        return True

    def flush(self) -> None:
        """Never raises — a queue/tmux hiccup on a real message must not crash
        the poll loop (which would take the whole agent down)."""
        try:
            self._flush()
        except Exception as e:  # noqa: BLE001 — swallow, log, keep polling
            self.log(f"deliver_messages: flush error (swallowed): {type(e).__name__}: {e}")

    def _flush(self) -> None:
        pending = msg_queue_files(self.queue_dir)
        if not pending:
            return
        if not self.gate_open():
            self.log(
                f"deliver_messages: gate closed ({self._gate_closed_why}) — "
                f"{len(pending)} message(s) stay queued, no ack."
            )
            return
        fname = pending[0]
        path = os.path.join(self.queue_dir, fname)
        seq_str, _, rest = fname.partition("__")
        tid = rest[:-4] if rest.endswith(".msg") else rest
        try:
            seq = int(seq_str)
        except ValueError:
            self._safe_remove(path)  # malformed name — never let it wedge the queue
            return
        offset_before = self._signal_size()
        # Take the recycler lock BEFORE injecting so the model's processing turn
        # is protected from a mid-turn respawn even if inject is slow.
        self._acquire_msg_lock()
        if self.ctrl.inject_file(path):
            _record_ack(self.ack_dir, tid, seq)
            self._safe_remove(path)
            # Hold the gate closed (and the lock held) until the turn ends.
            self._awaiting_offset = offset_before
            remaining = len(pending) - 1
            self.log(
                f"deliver_messages: 1 message delivered (thread {tid}, seq {seq}), "
                f"ack up to seq {seq}; {remaining} stay queued."
            )
        else:
            # Nothing was submitted → no processing turn → release the lock now.
            self._release_msg_lock()
            self.log(
                f"deliver_messages: delivery for seq {seq} (thread {tid}) "
                f"FAILED (verify) — flush stopped, stays queued, no ack."
            )

    def _safe_remove(self, path: str) -> None:
        try:
            os.remove(path)
        except OSError:
            pass

    # ── Task-comment nudge (09.09.2026) ────────────────────────────────────
    # `GET /me/poll` carries `new_comments` (operator/lead/system comments on
    # the agent's active tasks) and the backend ACKS them in the same poll —
    # at-most-once. poll.sh pastes them into the claude pane; this bridge
    # dropped them on the floor, so an omp agent NEVER saw "arbeite weiter",
    # review findings or the resume-after-park note (incident 09.09.2026:
    # worker idle for 40 min next to its own in_progress task). We keep the
    # pending per-task counts in memory and inject ONE short wake-up line at
    # the next open turn gate; the agent pulls the content itself via
    # `mc task-get <id>`.
    def note_comments(self, comments: Optional[list]) -> None:
        """Remember new comments from a poll payload (never raises)."""
        if not comments:
            return
        try:
            for c in comments:
                tid = str((c or {}).get("task_id") or "").strip()
                if tid:
                    self._pending_comments[tid] = self._pending_comments.get(tid, 0) + 1
        except Exception as e:  # noqa: BLE001
            self.log(f"comments: note error (swallowed): {type(e).__name__}: {e}")

    def note_withdrawn(self, task_id: str, reason: str = "") -> None:
        """Remember that `task_id` was withdrawn; the next wake-up carries an
        explicit 'do not resume' line (and is sent even without comments)."""
        self._withdrawn_notice = (
            f"⛔ Task {task_id} wurde dir ENTZOGEN ({reason or 'umgehaengt'}) — "
            "NICHT weiterarbeiten, keine Commits/PRs/Kommentare mehr dafuer. "
            "Warte auf den naechsten Dispatch."
        )
        self._pending_comments.pop(str(task_id), None)

    def drop_comments(self, task_id: str) -> None:
        """A dispatch of this task carries its comments as recovery context —
        a separate wake-up would only duplicate it."""
        self._pending_comments.pop(str(task_id), None)

    def nudge_comments(self) -> None:
        """Inject one wake-up for all pending comments (never raises)."""
        if not self._pending_comments and not self._withdrawn_notice:
            return
        try:
            self._nudge_comments()
        except Exception as e:  # noqa: BLE001
            self.log(f"comments: nudge error (swallowed): {type(e).__name__}: {e}")

    def _nudge_comments(self) -> None:
        if not self.gate_open():
            self.log(f"comments: gate closed ({self._gate_closed_why}) — wake-up deferred.")
            return
        # Under ACP the wake-up goes to the chat session, not a run.
        text = build_comment_nudge_text(
            self._pending_comments, chat=self._acp_prompt is not None,
        )
        if self._withdrawn_notice:
            text = self._withdrawn_notice + (("\n" + text) if self._pending_comments else "")
        if self._acp_prompt is not None:
            if self._acp_send(text, "comments"):
                delivered = dict(self._pending_comments)
                self._pending_comments.clear()
                self._withdrawn_notice = None
                self.log(
                    "comments: wake-up delivered via ACP for "
                    + ", ".join(f"{tid[:8]}({n})" for tid, n in delivered.items())
                    + " — agent reads via 'mc task-get'."
                )
            return
        try:
            parent = os.path.dirname(self.nudge_msg_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.nudge_msg_file, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as e:
            self.log(f"comments: writing the nudge file failed (swallowed): {e}")
            return
        offset_before = self._signal_size()
        self._acquire_msg_lock()
        if self.ctrl.inject_file(self.nudge_msg_file):
            delivered = dict(self._pending_comments)
            self._pending_comments.clear()
            self._withdrawn_notice = None
            self._awaiting_offset = offset_before
            self._awaiting_since = time.time()
            self.log(
                "comments: wake-up injected for "
                + ", ".join(f"{tid[:8]}({n})" for tid, n in delivered.items())
                + " — agent reads via 'mc task-get'."
            )
        else:
            self._release_msg_lock()
            self.log("comments: delivery failed (verify) — retry on the next poll.")

    def nudge(self, messages: list) -> None:
        """Never raises — a queue/tmux hiccup on a real message must not
        crash the poll loop (which would take the whole agent down)."""
        try:
            self._nudge(messages)
        except Exception as e:  # noqa: BLE001 — swallow, log, keep polling
            self.log(f"nudge: error (swallowed): {type(e).__name__}: {e}")

    def _nudge(self, messages: list) -> None:
        """Nudge-mode delivery (port of poll.sh's / grok-bridge.py's
        deliver_messages_nudge): decide per thread whether a wake-up is due
        (new higher seq → immediately; no progress after remind_seconds →
        remind), inject ONE short line at the turn gate via the same
        inject_file() the task path uses, then record the nudged high-water
        for every pending thread. NEVER acks — the server-side cursor only
        advances through the agent's own `mc inbox` call, and the backend
        redelivers `new_messages` until then (at-least-once)."""
        _clear_stale_queue_files(self.queue_dir, self.log)
        seqs = _nudge_thread_seqs(messages)
        if not seqs:
            # Everything fetched+acked by the agent — reset so the next
            # message nudges immediately again.
            try:
                os.remove(self.nudge_state_file)
            except OSError:
                pass
            return

        now = time.time()
        state = _nudge_state_read(self.nudge_state_file)
        do_nudge = False
        for tid, mseq in seqs.items():
            last_seq, last_ts = state.get(tid, (0, 0.0))
            if mseq > last_seq:
                do_nudge = True  # new, higher seq in THIS thread → wake up now
            elif (now - last_ts) >= self.remind_seconds:
                do_nudge = True  # remind: still unacked after the grace window
        if not do_nudge:
            return

        global_max = max(seqs.values())
        if not self.gate_open():
            self.log(
                f"nudge: gate closed ({self._gate_closed_why}) — "
                f"nudge deferred (up to seq={global_max})."
            )
            return

        epoch = int(now)
        text = build_nudge_text(global_max, epoch)
        if self._withdrawn_notice:
            text = self._withdrawn_notice + "\n" + text
        # ACP: the chat daemon's omp already has the card in its system
        # prompt (acp_client.card_prompt_args) — only the native TUI needs it.
        if self._card_pending and self._acp_prompt is None:
            identity = _identity_block(self.home_dir)
            if identity:
                text = f"{identity}\n\n---\n\n{text}"
        if self._acp_prompt is not None:
            if self._acp_send(text, "nudge"):
                self._card_pending = False
                _nudge_state_write(self.nudge_state_file, seqs, now)
                self._withdrawn_notice = None
                self.log(
                    f"nudge: delivered via ACP (up to seq {global_max}) — "
                    f"agent fetches the content via 'mc inbox'."
                )
            return
        try:
            parent = os.path.dirname(self.nudge_msg_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(self.nudge_msg_file, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError as e:
            self.log(f"nudge: writing the nudge file failed (swallowed): {e}")
            return

        offset_before = self._signal_size()
        self._acquire_msg_lock()
        if self.ctrl.inject_file(self.nudge_msg_file):
            self._card_pending = False
            _nudge_state_write(self.nudge_state_file, seqs, now)
            self._withdrawn_notice = None
            self._awaiting_since = time.time()
            # Hold the gate closed (and the lock held) until the turn ends —
            # same as a normal queued message: the agent's mc inbox call opens
            # a real processing turn.
            self._awaiting_offset = offset_before
            self.log(
                f"nudge: injected (up to seq {global_max}) — "
                f"agent fetches the content via 'mc inbox'."
            )
        else:
            # Nothing was submitted → no processing turn → release the lock
            # now, and leave the state file untouched so the next poll retries.
            self._release_msg_lock()
            self.log(
                f"nudge: delivery failed (verify, up to seq {global_max}) — "
                f"retry on the next poll (state unchanged)."
            )


_LAST_ON_CONTROL: list = []  # test seam: the live serve_loop control callback


def _make_acp_chat_prompt(
    socket_path: Optional[str] = None, *, timeout: float = 10.0,
) -> Callable[[str], bool]:
    """Wake-up sender for OMP_DRIVER=acp: one ``{"op":"prompt"}`` request to
    the chat daemon's Unix socket (docs/specs/chat-over-acp.md, control
    protocol). Returns True on ``{"ok":true}``; False on ``busy``, a missing /
    dead socket or garbage — never raises (the caller retries next poll).

    ``origin: "nudge"``: Mission Control wrote this text. The chat shows a
    delivered wake-up as an MC event (not as the operator's bubble), and a
    daemon that is busy refuses it WITHOUT a card — the caller keeps it
    pending and retries. Deliberately no ``mode: "queue"``: a held wake-up
    would come back into the operator's composer on Stop / withdraw, and it
    can be stale by the time the reply ends (the next poll sends a fresh one)."""
    import acp_chat  # local sibling module, same as acp_chat_ctl.py

    path = socket_path or acp_chat.default_socket_path()

    def _send(text: str) -> bool:
        try:
            resp = acp_chat.request(
                path, {"op": "prompt", "text": text, "origin": "nudge"}, timeout=timeout,
            )
        except (OSError, ValueError) as e:
            sys.stderr.write(f"[serve] acp nudge: daemon unreachable ({path}): {e}\n")
            return False
        if not isinstance(resp, dict) or not resp.get("ok"):
            err = resp.get("error") if isinstance(resp, dict) else "bad response"
            sys.stderr.write(f"[serve] acp nudge: rejected ({err})\n")
            return False
        return True

    return _send


def _make_acp_chat_busy(
    socket_path: Optional[str] = None, *, timeout: float = 3.0,
) -> Callable[[], Optional[bool]]:
    """Busy probe for OMP_DRIVER=acp: one ``{"op":"state"}`` request to the
    chat daemon. True = a turn is running, False = idle, None = unknown
    (unreachable socket, a refusal, no ``busy`` field) — never raises."""
    import acp_chat  # local sibling module, same as acp_chat_ctl.py

    path = socket_path or acp_chat.default_socket_path()

    def _busy() -> Optional[bool]:
        try:
            resp = acp_chat.request(path, {"op": "state"}, timeout=timeout)
        except (OSError, ValueError):
            return None
        if not isinstance(resp, dict) or not resp.get("ok"):
            return None
        busy = resp.get("busy")
        return busy if isinstance(busy, bool) else None

    return _busy


def serve_loop(
    *,
    poll_interval: float = 5.0,
    max_iterations: Optional[int] = None,
    _poll_fn: Optional[Callable[[], Optional[dict]]] = None,
    _recovery_fn: Optional[Callable[[], Optional[dict]]] = None,
    _lifecycle_factory: Optional[Callable[[dict], MCLifecycle]] = None,
    _run_factory: Optional[Callable[[dict, str], Callable[[], RunOutcome]]] = None,
    _sleep: Callable[[float], None] = time.sleep,
    _context_env_path: str = MC_CONTEXT_ENV_PATH,
    _msg_queue_dir: Optional[str] = None,
    _msg_ack_dir: Optional[str] = None,
    _task_lock_path: Optional[str] = None,
    _nudge_state_file: Optional[str] = None,
    _nudge_msg_file: Optional[str] = None,
    _window_epoch_fn: Optional[Callable[[], Optional[float]]] = None,
    _child_alive_fn: Optional[Callable[[], bool]] = None,
    _boot_epoch_fn: Optional[Callable[[], Optional[float]]] = None,
    _acp_prompt: Optional[Callable[[str], bool]] = None,
    _acp_busy: Optional[Callable[[], Optional[bool]]] = None,
    context_pct: Optional[ACPContextPct] = None,
) -> int:
    """Persistent poll→native-TUI→lifecycle driver (ADR-049, supersedes the
    ADR-045 headless one-shot serve path).

    Ported skeleton of scripts/hermes-bridge.py:dispatch_poll_loop — same
    `GET /me/poll` contract + dispatch-dedup cache — but the delivery step no
    longer spawns `omp -p`. It injects the task into the persistent native omp
    TUI (tmux Window 0) and reads the turn-end hook signal (see
    run_native_turn). The reduced RunOutcome flows through the SAME
    classify()/decide_lifecycle()/drive_live_run() as before, so ack/finish/
    blocked + the finish→blocked fallback are unchanged.

    Window 1 (this loop) prints OMP_BRIDGE_READY once after the first poll — a
    Window-1 liveness log. NOTE: the health-gate now scrapes Window 0 (the TUI),
    whose readiness anchor is the TUI chat glyph, not this sentinel (ADR-049 §5).
    The `_*` params are injection seams for unit tests.
    """
    api_url = os.environ.get("MC_API_URL", "http://backend:8000").rstrip("/")
    token = os.environ.get("MC_AGENT_TOKEN", "")
    require_review = os.environ.get("OMP_REQUIRE_REVIEW", "1") not in ("0", "false", "")
    retries = int(os.environ.get("OMP_MAX_RETRIES", str(OMP_MAX_RETRIES)))
    continues = int(os.environ.get("OMP_MAX_CONTINUES", str(OMP_MAX_CONTINUES)))

    # Native-TUI knobs (all overridable via env).
    session = os.environ.get("AGENT_NAME", "omp-agent")
    tui_window = os.environ.get("OMP_TUI_WINDOW", "0")
    signal_file = os.environ.get(
        "OMP_TURN_SIGNAL_FILE",
        os.path.join(os.environ.get("OMP_HOME", "/home/agent/.omp"), "turn-signal.ndjson"),
    )
    launcher = os.environ.get("OMP_LAUNCHER", "/opt/omp-bridge/launch-omp.sh")
    ready_timeout = float(os.environ.get("OMP_READY_TIMEOUT", "45"))
    turn_deadline = task_deadline_from_env(os.environ)
    idle_timeout = float(os.environ.get("OMP_TURN_IDLE_TIMEOUT", "900"))
    isolation = os.environ.get("OMP_ISOLATION", "relaunch")  # relaunch | slash

    # comm_v2 thread-message state dirs (env-overridable, per-container).
    msg_queue_dir = _msg_queue_dir or MSG_QUEUE_DIR
    msg_ack_dir = _msg_ack_dir or MSG_ACK_DIR
    task_lock_path = _task_lock_path or os.environ.get("OMP_TASK_LOCK_FILE", TASK_LOCK_FILE)
    nudge_state_file = _nudge_state_file or MSG_NUDGE_STATE_FILE
    nudge_msg_file = _nudge_msg_file or MSG_NUDGE_MSG_FILE

    # One controller for the container's lifetime; run_native_turn relaunches +
    # truncates the signal per task, so state never bleeds between tasks.
    tui = NativeTuiController(session=session, signal_file=signal_file, window=tui_window,
                              launcher=launcher)
    child_alive_fn = _child_alive_fn or tui.child_alive
    boot_epoch_fn = _boot_epoch_fn or _container_boot_epoch

    # Orphaned task lock from a previous container life (SIGKILL mid-run, e.g.
    # a Docker restart 2026-09-02): nobody else ever removes it, so gate_open()
    # stayed False forever and the agent went deaf to messages. Originally
    # this removed the lock unconditionally ("nothing can be in flight at
    # serve start"), but that assumption breaks for a bridge-only respawn
    # (review PR #522 B1, round 1): omp-recycler.sh:57-59 respawns THIS
    # process without any task_active gate whenever it's not alive, while
    # Window 0 (the persistent native TUI, and any native turn running in
    # it) is a separate tmux window that survives untouched. In that case
    #
    # Round 1 tried "Window 0's child process alive" as the discriminator —
    # WRONG (review PR #522 B1, round 2): `entrypoint.sh:start_native()`
    # always builds Window 0 (with a live shell, later the TUI) BEFORE
    # Window 1 (bridge.py) starts, so on the very FIRST serve_loop iteration
    # the pane always has a live child — on a bridge-only respawn AND on a
    # genuine container restart alike. That signal can't tell the two cases
    # apart because the entrypoint recreates it identically in both.
    #
    # Round 2 fix: compare the lock's own timestamp (`_set_task_lock(True)`
    # writes `int(time.time())`) against this container's boot time (PID 1's
    # start time — the one clock a bridge-only respawn never touches, only a
    # real container restart does). Lock older than this boot → it was
    # written in a PREVIOUS container life → genuinely orphaned, clear it.
    # Lock at or after this boot → written DURING this very life → a turn
    # may still be running in Window 0 right now, leave it and skip
    # recovery. Mirrors poll.sh's turn_state=working startup skip
    # (docker/shared/poll.sh:1247-1252) on the other side of the same
    # decision, using a signal poll.sh doesn't need because it never shares
    # a process with a respawn script.
    #
    # Round 3 fix (2026-09-18 incident, hole 4): the boot comparison has a
    # blind spot — a FULL tmux server death while the container lives on.
    # entrypoint.sh's PID-1 watchdog (entrypoint.sh:301-309) then recreates
    # the ENTIRE session ("tmux session gone — recreating" → start_native),
    # PID 1 never changes, and the lock (written before the crash) postdates
    # the boot → "turn in flight" → recovery skipped forever, agent deaf.
    # The precise clock is the CURRENT Window 0's creation time
    # (#{window_created}): the turn that wrote the lock ran in the OLD
    # window, so window created AFTER the lock ⇒ that turn cannot be alive.
    # This subsumes the boot check (a fresh container also gets a fresh
    # window) and preserves the bridge-only-respawn case (Window 0 predates
    # the lock ⇒ in flight, leave it). Fall back to the boot comparison when
    # tmux is unreachable, and to the round-1 child-alive signal when neither
    # clock is readable.
    turn_appears_in_flight = False
    if os.path.exists(task_lock_path):
        lock_epoch = _read_task_lock_epoch(task_lock_path)
        boot_epoch = boot_epoch_fn()
        window_epoch = (
            _window_epoch_fn or
            (lambda: _tmux_window_epoch(session))
        )()
        if lock_epoch is not None and window_epoch is not None:
            stale = lock_epoch < window_epoch
        elif lock_epoch is not None and boot_epoch is not None:
            stale = lock_epoch < boot_epoch
        else:
            # Can't read any clock (e.g. non-Linux dev host without
            # /proc) — fall back to the round-1 signal rather than guess.
            stale = not child_alive_fn()
        if stale:
            try:
                os.remove(task_lock_path)
                sys.stderr.write(f"[serve] removed orphaned task lock {task_lock_path}\n")
            except OSError as e:  # pragma: no cover — best-effort
                sys.stderr.write(f"[serve] orphaned task lock removal failed: {e}\n")
        else:
            turn_appears_in_flight = True
            sys.stderr.write(
                "[serve] task lock postdates the current Window 0 (and this "
                "container's boot) — treating as a native turn in flight "
                "(bridge-only respawn), leaving the lock and skipping "
                "startup recovery\n"
            )

    # Comment / thread-message wake-ups: native agents paste into Window 0;
    # ACP agents have no TUI there, so the wake-up goes to the chat daemon.
    # The seam is honoured only under the ACP driver — a native fleet member
    # must keep pasting even if a sender were handed in. (Compared via a local
    # on purpose: test_acp_workspace_parity anchors the task branch below on
    # the literal `_acp_env_driver() == "acp"` call form.)
    acp_prompt: Optional[Callable[[str], bool]] = None
    acp_busy: Optional[Callable[[], Optional[bool]]] = None
    wakeup_driver = _acp_env_driver()
    if wakeup_driver == "acp":
        acp_prompt = _acp_prompt if _acp_prompt is not None else _make_acp_chat_prompt()
        acp_busy = _acp_busy if _acp_busy is not None else _make_acp_chat_busy()
    delivery = _MsgDelivery(
        tui, signal_file=signal_file, queue_dir=msg_queue_dir,
        ack_dir=msg_ack_dir, task_lock_path=task_lock_path,
        nudge_state_file=nudge_state_file, nudge_msg_file=nudge_msg_file,
        acp_prompt=acp_prompt, acp_busy=acp_busy,
    )

    poll_fn = _poll_fn or _make_http_poll(api_url, token, ack_dir=msg_ack_dir)
    # G2 (dispatch-path-parity #521 row 7 / card f5cc4cee point e): recovers a
    # card poll reports `working` for on the very first iteration — see the
    # startup-recovery check below.
    recovery_fn = _recovery_fn or _make_http_recovery(api_url, token)
    # Fix 3: the heartbeat control channel. One InterruptState per serve
    # loop; the heartbeater's `_on_control` sets it mid-run and
    # `_observe_native_turn` (via run_native_turn/continue) consumes it.
    interrupt_state = InterruptState()

    # ACP path (OMP_DRIVER=acp) registers a sink here so the SAME control
    # channel also flips the session/cancel flag (Abbruch-Leiter Stufe 1).
    _acp_control_sink: list = []  # holds ACPCancelState once the ACP branch runs

    # G5 context holder: ONE per serve_loop, stamped by the ACP driver's
    # usage_update handler, read by the heartbeater's payload builder. Reset
    # to 0.0 at every task pickup (the ACP branch below) — the value's
    # lifetime is the pickup, not the process.
    acp_context_pct = context_pct or ACPContextPct()

    withdrawn_notes: list = []  # (task_id, reason) — consumed at the next boundary

    def _on_control(kind: str, reason: str) -> None:
        sys.stderr.write(
            f"[serve] heartbeat control signal: interrupt={kind} ({reason})\n"
        )
        interrupt_state.signal(kind, reason)
        # Withdrawn task (backend guard, 09.09.2026): remember it so the next
        # wake-up tells the model NOT to resume that work.
        if kind == "hard" and "entzogen" in (reason or ""):
            ctx = _get_turn_context()
            if ctx and ctx.get("task_id"):
                withdrawn_notes.append((ctx["task_id"], reason))
        # Review #464 Major 3: BOTH kinds end the current turn — soft only
        # means "no retry, nudge follows at the next boundary", but the ACP
        # session must still be cancelled NOW or the turn keeps running to
        # its own deadline while the ladder already left. `hard` additionally
        # keeps the old semantics below (sink flip is unconditional anyway).
        for sink in _acp_control_sink:
            sink.requested = True

    _LAST_ON_CONTROL[:] = [_on_control]  # test seam
    if _poll_fn is None:
        # Only in real operation (tests inject poll_fn and need
        # no network thread).
        start_heartbeater(
            api_url, token, _capture_pane=tui.capture_pane,
            _on_control=_on_control,
            _acp_context_pct=acp_context_pct.get,
        )
    last_attempt_id: Optional[str] = None
    # A run that ended "awaiting model" (ACP, card delivered, never claimed)
    # leaves its task id here: the phase file stays ``delivered`` until the
    # poll stops holding that card (see the check after the poll below).
    awaiting_model_task: Optional[str] = None
    ready_printed = False
    iterations = 0
    # Review PR #522 W3: `iterations == 1` burns the one-shot startup-recovery
    # check on a poll that never got an answer. Right at container start is
    # exactly when the backend is LEAST likely to be reachable yet —
    # entrypoint.sh budgets up to 6 bootstrap retries for it. A single
    # timeout on iteration 1 used to mean the check would never fire again
    # for the rest of this process's life. Track "have we actually evaluated
    # the startup-recovery condition against a real poll answer yet" instead
    # of "is this the first loop pass" — cleared only once a poll actually
    # returns a payload, however many iterations that takes.
    startup_recovery_pending = True

    while max_iterations is None or iterations < max_iterations:
        iterations += 1
        try:
            payload = poll_fn()
        except Exception as e:  # noqa: BLE001 — never crash the loop on a poll error
            sys.stderr.write(f"[serve] poll error: {type(e).__name__}: {e}\n")
            payload = None

        if not ready_printed:
            # Anchor readiness on the FIRST completed poll round-trip.
            print("OMP_BRIDGE_READY", flush=True)
            ready_printed = True

        state = (payload or {}).get("state")
        task = (payload or {}).get("task") if state == "new_task" else None

        # Startup recovery (G2, dispatch-path-parity #521 row 7 / card
        # f5cc4cee point e): a container restart drops every in-memory bridge
        # state (last_attempt_id, the TUI, this very process) while the
        # backend still shows the card `in_progress` with a live ack. Poll
        # then reports `state: working` WITHOUT a task object forever
        # (agents.py:3167 — `active.ack_at is not None` short-circuits before
        # a task is ever attached), because nothing ever asks for the prompt
        # again; the card only heals once the backend's own orphan-liveness
        # threshold trips. poll.sh closes this gap on its own first poll via
        # `recover_task()` (GET /me/active-task-recovery); serve_loop never
        # had an equivalent call. One-shot on the first poll that actually
        # answers — every later `working` is this bridge's OWN turn in
        # flight and must not re-trigger a redundant recovery fetch. Review
        # PR #522 B1: also skip entirely when `turn_appears_in_flight`
        # (computed above from the task lock's own timestamp vs. this
        # container's boot time) — a bridge-only respawn already has a live
        # native turn running, and re-delivering the prompt here would
        # `controller.relaunch()` (tmux respawn-window -k) it dead mid-work,
        # same class of bug as the missing recovery this block was written
        # to close.
        startup_recovery_check_due = startup_recovery_pending and payload is not None
        if startup_recovery_check_due:
            startup_recovery_pending = False
        if startup_recovery_check_due and state == "working" and task is None and not turn_appears_in_flight:
            try:
                recovery_payload = recovery_fn()
            except Exception as e:  # noqa: BLE001 — recovery must never crash the loop
                sys.stderr.write(
                    f"[serve] startup-recovery error: {type(e).__name__}: {e}\n"
                )
                recovery_payload = None
            if recovery_payload is not None:
                sys.stderr.write(
                    "[serve] startup-recovery: active task found — "
                    "re-delivering prompt (read-only, no status change)\n"
                )
                payload = recovery_payload
                state = payload.get("state")
                task = payload.get("task") if state == "new_task" else None

        if state in ("idle", "cancelled", "stopped"):
            last_attempt_id = None  # clear dedup so a re-opened task dispatches

        # Still waiting for the model (review Z2, 20.10.2026)? The card stays
        # delivered after "awaiting model"; MC returns it for the model (ACK
        # ladder) and the poll gate holds it while the model is away — the
        # poll then says ``runtime_not_ready``. Any task in the answer owns
        # the phase itself (the dedup keeps it, a run rewrites it). Every
        # other answer (card taken away, done, stopped) ends the wait. No
        # answer at all (poll error) says nothing about the card.
        if awaiting_model_task is not None and payload is not None and not task:
            if not (state == "idle" and payload.get("runtime_not_ready")):
                _task_state_for_loop().write("idle")
                awaiting_model_task = None

        # comm_v2 delivery: nudge mode short-circuits the queue entirely — it
        # never persists message bodies, only per-thread high-water seqs (the
        # content comes back to the agent via its own `mc inbox` call). paste
        # mode (default) persists any thread-messages crash-safe BEFORE
        # dispatch (so a crash mid-task can't lose them). Both are no-ops — no
        # dir/state file created — when the payload has no `new_messages`
        # (comm_v2=false → byte-identical). Wrapped so a hiccup on a real
        # message can never crash the poll loop (which would take the whole
        # agent down).
        new_messages = (payload or {}).get("new_messages") if isinstance(payload, dict) else None
        # Task comments are ACKed by the backend in this very poll — remember
        # them now, wake the agent at the next open turn boundary (below).
        delivery.note_comments(
            (payload or {}).get("new_comments") if isinstance(payload, dict) else None
        )
        if MSG_DELIVERY_MODE != "nudge":
            try:
                queue_messages(payload, msg_queue_dir)
            except Exception as e:  # noqa: BLE001 — log + keep polling
                sys.stderr.write(
                    f"[serve] queue_messages error (swallowed): {type(e).__name__}: {e}\n"
                )

        def _deliver_at_boundary() -> None:
            # Review fix (2026-07-23): the nudge must fire at the SAME points
            # where paste-mode flushes — post-dispatch / idle turn boundary —
            # never BEFORE the dispatch branch. A payload carrying new_task
            # AND new_messages would otherwise nudge first, mark the state
            # file as nudged, and then have run_native_turn relaunch Window 0
            # and kill the nudge turn before the agent could run `mc inbox`
            # (no re-nudge until NUDGE_REMIND_SECONDS). Also keeps stale
            # paste-mode queue files from ever being flushed in nudge mode.
            if MSG_DELIVERY_MODE == "nudge":
                if new_messages is not None:
                    delivery.nudge(new_messages)
            else:
                delivery.flush()
            # Comment wake-up (gate re-checked inside; a message turn that
            # just opened above closes it → retried next boundary).
            while withdrawn_notes:
                _tid, _reason = withdrawn_notes.pop(0)
                delivery.note_withdrawn(_tid, _reason)
            delivery.nudge_comments()

        if task and task.get("id"):
            attempt_id = task.get("dispatch_attempt_id") or task["id"]
            if attempt_id == last_attempt_id:
                # Dedup: same dispatch already handled — this is an idle turn
                # boundary, so deliver thread-messages (nudge or flush), then
                # sleep. Do NOT re-run the task.
                _deliver_at_boundary()
                _sleep(poll_interval)
                continue
            last_attempt_id = attempt_id
            # The dispatch prompt carries this task's comments as recovery
            # context — no separate wake-up needed.
            delivery.drop_comments(str(task["id"]))
            # A task is taking over Window 0 (it will truncate the turn signal):
            # drop any pending message-in-flight window so its now-stale byte
            # offset can't dead-lock the gate afterwards.
            delivery.reset_awaiting()

            # Hydrate the task context the model's own `mc` calls read. Must
            # happen BEFORE the run (and its ack) so the very first `mc ack`
            # the model issues already has TASK_ID/BOARD_ID/attempt-id.
            write_task_context_env(task, _context_env_path)

            cwd = container_workspace_path(task.get("workspace_path")) or "/workspace"
            # Under ACP the card is already in omp's system prompt
            # (acp_client.card_prompt_args) — prepending it again would
            # double it. The native driver still needs the prepend.
            prompt = wrap_prompt(task.get("prompt") or task.get("title") or "",
                                 include_identity=_acp_env_driver() != "acp")

            if _lifecycle_factory is not None:
                lifecycle: MCLifecycle = _lifecycle_factory(task)
            else:
                lifecycle = McCliLifecycle(
                    api_url=api_url, token=token, task_id=str(task["id"]),
                    board_id=task.get("board_id"), attempt_id=task.get("dispatch_attempt_id"),
                    agent_id=(payload or {}).get("my_agent_id"),
                )

            # M7 (Rex architecture session 2026-09-12): this used to be a
            # second, control-less factory knob (_continue_factory DI param).
            # The ACP branch below defines continue_once as a thin wrapper
            # around the CONTROLLED factory product (acp_run from
            # _make_acp_run_factory: cancel_state, heartbeat, interrupt_state,
            # sinks), the native branch mirrors run_once via
            # run_native_continue — the knob had NO caller repo-wide and would
            # have bypassed that wiring when ever used. Removed; the only
            # path that still needs the name is the _run_factory test path,
            # which intentionally opts OUT of Fix B (continue -> blocker).
            continue_once: Optional[Callable[[str], RunOutcome]] = None
            # "Delivering is not working" (2026-10-19): on the ACP path the
            # claim (mc ack -> in_progress) waits for the model's first sign
            # of life — see FirstActivityAck. The native TUI and the injected
            # test factory keep the up-front ack (no event stream to hook).
            ack_gate: Optional[FirstActivityAck] = None
            if _run_factory is not None:
                run_once = _run_factory(task, cwd)
            elif _acp_env_driver() == "acp":
                task_phase = _task_state_for_loop()
                _tid = str(task["id"])
                ack_gate = FirstActivityAck(
                    lifecycle, _tid,
                    on_fire=lambda _p=task_phase, _t=_tid: _p.write("working", _t),
                )
                # ACP path (OMP_DRIVER=acp): drive `omp acp` via acp_client.
                # G8 (docs/dispatch-path-parity.md): `cwd` above already
                # carries the backend-prepared, host-to-container translated
                # workspace (same value the native branch below receives via
                # `run_native_turn(cwd=_cwd, ...)`) — it was simply never
                # reaching this branch. Passed into the factory below so
                # `run()` no longer falls back to `os.environ.get("OMP_ACP_CWD")
                # or _acp_cwd_default()` (== os.getcwd(), unprepared).
                # Interrupt ladder Stufe 1: the heartbeat control channel's
                # InterruptState IS the cancel signal — a watcher thread flips
                # it into `session/cancel` mid-turn (Fix 3, ACP flavour).
                # Review #464 Major 4: the cancel flag resets at the START of
                # every turn (a cancel is one turn's decision, not sticky), and
                # `_acp_control_sink` is REPLACED, not appended — the old list
                # append leaked the previous task's ACPCancelState, so a hard
                # interrupt would cancel a session that no longer exists.
                acp_cancel = ACPCancelState()
                _acp_control_sink.clear()
                _acp_control_sink.append(acp_cancel)
                # G5 context-holder reset at the SESSION change (task
                # 1556064c): a new task must not inherit the previous
                # session's context% (#554), but the value must survive every
                # turn WITHIN the task — so the reset fires ONCE per pickup
                # here, NOT at on_session_id: run_acp_once opens a NEW ACP
                # session for every attempt (continue-nudges and retries
                # included), so a reset there is the per-turn reset #560
                # measured as broken (the value is restamped only 2 events
                # before turn end vs a 30 s heartbeater). Stamping 0.0 — not
                # None — makes the heartbeater REPORT the reset (a fresh
                # session has used ~0 of the window); under the receiver's
                # "no context_pct = no news" semantics (agents.py, unchanged)
                # a None reset would keep the previous session's % on display
                # until the new session's first usage_update. Absent still
                # means "no news", so the Claude scrape path keeps its
                # last value on a transient scrape miss instead of
                # flickering empty.
                acp_context_pct.set(0.0)

                # Model selector parity with the native launcher (incident
                # 09.09.2026, first ACP live probe): `omp acp` inherits the
                # bridge env, and OPENAI_API_KEY enables omp's BUILT-IN
                # `openai` provider — without an explicit selector every
                # session started on `openai/gpt-5.5` with the shim key and
                # died with a 401 before the first token. launch-omp.sh always
                # passes `--model $OMP_MODEL_SELECTOR`; the ACP path must too.
                #
                # Read at dispatch time, not at boot (incident 19.10.2026): a
                # runtime switch re-renders omp.env inside the running
                # container, but THIS process keeps its boot env for days —
                # every task was pinned to the old, no longer offered model.
                import acp_model as _acp_model_mod  # noqa: PLC0415 — sibling script

                acp_model = _acp_model_mod.current_selector(required=True)

                # Review #464 Major 7: tool liveness for the ACP path. The
                # native watchdog learns progress from the hook signal file;
                # ACP events never touch it, so we append a `progress` record
                # on every tool_call/tool_call_update — the SAME record shape
                # the hook emits, readable by the SAME drain() loop. A long
                # silent ACP tool run is therefore no longer an idle-kill
                # candidate (#410/#411). Best-effort: a failed stamp must
                # never break the run.
                def _acp_tool_heartbeat() -> None:
                    try:
                        with open(signal_file, "a", encoding="utf-8") as fh:
                            fh.write(json.dumps(
                                {"kind": "progress", "at": "tool_heartbeat",
                                 "ts": int(time.time() * 1000)}) + "\n")
                    except OSError:
                        pass

                # Production-Verdrahtung (2026-09-10): the sinks used to live
                # ONLY inside _make_acp_run_factory, which no production code
                # called — serve_loop drove run_acp_once bare, so sessions
                # chat got neither transcript nor preview. Now the factory is
                # the ONE place that owns sink creation (Review #465 Blocker
                # 1 discipline: one sink object per session, lazy, reused on
                # session_id change) and serve_loop feeds it ITS control
                # wiring: the shared acp_cancel (Stop-Knopf, ladder Stufe 1 —
                # the heartbeater's _on_control flips THIS object via
                # _acp_control_sink) and the tool heartbeat. Per-turn resets
                # (cancel flag, interrupt stamp) stay HERE, on the closures
                # the driver calls.
                acp_run = _make_acp_run_factory(
                    model=acp_model,
                    max_time=int(turn_deadline) if turn_deadline else 900,
                    permission_policy=os.environ.get("OMP_ACP_PERMISSIONS", "ask"),
                    task_id=str(task["id"]),
                    cwd=cwd,
                    interrupt_state=interrupt_state,
                    context_pct=acp_context_pct,
                    cancel_state=acp_cancel,
                    heartbeat_fn=_acp_tool_heartbeat,
                    on_first_activity=ack_gate.trigger,
                )

                # The session id of the latest attempt of THIS task — what a
                # continue resumes. A fresh retry (run_once) replaces it.
                acp_last_session: list = [None]

                def run_once(_p=prompt, _cwd=cwd) -> RunOutcome:
                    acp_cancel.requested = False  # fresh cancel per turn (Major 4)
                    interrupt_state.clear()  # fresh signal per turn
                    # G8: `cwd` is threaded in from serve_loop above (the ACTUAL
                    # fix for the 2026-09-13 incident, where this branch fell
                    # back to os.getcwd()/home/agent and the model's own
                    # `gh repo clone` landed on the wrong GitHub org). The guard
                    # below covers a DIFFERENT, narrower failure — cwd pointing
                    # at a directory that doesn't exist at all — and would NOT
                    # have caught the 09-13 incident by itself (/home/agent
                    # exists, so it passes this check). See the guard's own
                    # docstring for what it does and doesn't cover.
                    _require_prepared_acp_workspace(_cwd)
                    o = acp_run(_p, origin_kind="task")
                    acp_last_session[0] = o.session_id
                    return o

                # Continue-Nudge (Fix B, ACP flavour — Review #464 Major 3):
                # a continueable abort (missing sentinel, output cap, ...)
                # resumes the SAME session with the nudge as the next prompt
                # instead of collapsing to a blocker. Each attempt runs its
                # own `omp acp` child, so "same session" means `session/load`
                # of the previous attempt's id (run_acp_once
                # resume_session_id). Before 28.10.2026 the nudge went into a
                # fresh session that had never seen the task. A failed load
                # falls back to the full task prompt + nudge (fresh_prompt).
                def continue_once(nudge: str, _cwd=cwd, _p=prompt) -> RunOutcome:
                    acp_cancel.requested = False
                    interrupt_state.clear()
                    _require_prepared_acp_workspace(_cwd)
                    if not acp_last_session[0]:
                        o = acp_run(f"{_p}\n\n{nudge}", origin_kind="task")
                    else:
                        o = acp_run(
                            nudge, origin_kind="nudge",
                            resume_session_id=acp_last_session[0],
                            fresh_prompt=f"{_p}\n\n{nudge}",
                        )
                    acp_last_session[0] = o.session_id
                    return o
            else:
                task_file = _task_file_for(str(task["id"]))
                _isolate = isolation != "slash"

                def run_once(_cwd=cwd, _p=prompt, _tf=task_file, _iso=_isolate) -> RunOutcome:
                    interrupt_state.clear()  # fresh signal per turn
                    return run_native_turn(
                        tui, cwd=_cwd, prompt=_p, task_file_path=_tf, isolate=_iso,
                        ready_timeout=ready_timeout, turn_deadline=turn_deadline,
                        idle_timeout=idle_timeout,
                        interrupt_state=interrupt_state,
                    )

                # Continue-Nudge (Fix B): resume the SAME TUI session (no relaunch,
                # so context survives) with the wrapped nudge follow-up.
                # include_identity=False — the session already has the CARD.md
                # identity block from the first-dispatch prompt above; re-
                # prepending it on every nudge (up to OMP_MAX_CONTINUES times)
                # would just re-burn context restating what the live session
                # already carries.
                def continue_once(nudge: str, _cwd=cwd, _tf=task_file) -> RunOutcome:
                    interrupt_state.clear()  # fresh signal per turn
                    return run_native_continue(
                        tui, cwd=_cwd,
                        nudge_prompt=wrap_prompt(nudge, include_identity=False),
                        task_file_path=_tf,
                        turn_deadline=turn_deadline, idle_timeout=idle_timeout,
                        interrupt_state=interrupt_state,
                    )

            _set_task_lock(True)
            # Fix 3b: expose the running task to the heartbeater thread so the
            # heartbeat payload carries task_id/attempt_id WHILE the turn runs.
            # Cleared in finally — after the turn the bridge reports no ids.
            _set_turn_context(str(task["id"]), attempt_id)
            awaiting_model_task = None  # this run owns the phase now
            waits_for_model = False
            try:
                if ack_gate is not None:
                    # The chat says "waiting for the model" until it answers.
                    _task_state_for_loop().write("delivered", str(task["id"]))
                if ack_gate is None:
                    # Native / injected path: claim up front — stamp ack_at
                    # before the (possibly long) omp run so the 10-min
                    # ACK-timeout re-dispatch can't fire and so `mc finish`
                    # sees the in_progress precondition.
                    lifecycle.ack(str(task["id"]))
                # ACP path: the card stays inbox (delivered, dispatched_at set)
                # until the model answers. The ACK-timeout ladder pauses while
                # the heartbeat reports "working" (task_runner, Teil 4), and
                # the heartbeat control channel treats a delivered-unclaimed
                # card as live work (agents._withdrawn_task_reason).
                run_action = drive_live_run(
                    lifecycle, run_once,
                    task_id=str(task["id"]),
                    board_requires_review=require_review,
                    retries_left=retries,
                    pre_acked=ack_gate is None,
                    continues_left=continues,
                    continue_once=continue_once,
                    classify_fn=classify_acp if _acp_env_driver() == "acp" else None,
                    ack_gate=ack_gate,
                )
                waits_for_model = getattr(run_action, "action", None) == "awaiting_model"
                # Fix 3 post-processing: an INTERRUPTED run needs NO retry,
                # NO blocker escalation, NO "omp abort (hang)" comment. The
                # loop falls back to idle -> the next poll reports
                # stopped/blocked; for a soft signal the waiting nudge is
                # delivered right here at the turn boundary and the next
                # dispatch continues the SAME session (continue_once path).
                if (
                    interrupt_state.fired() and interrupt_state.kind == "soft"
                    # An unclaimed card stays unclaimed: an agent comment
                    # would be an implicit ACK (inbox -> in_progress).
                    and (ack_gate is None or ack_gate.fired)
                ):
                    try:
                        lifecycle.comment(
                            str(task["id"]),
                            "omp-bridge: soft interrupt — nudge folgt beim "
                            "naechsten Turn (Session bleibt bestehen).",
                        )
                    except Exception:  # noqa: BLE001 — best-effort comment
                        pass
                # Safety net (incident 19.10.2026): whatever path the run took
                # (halted_external on a wrong ownership read, a finish that did
                # not land, ...), a task still in_progress and mine gets a
                # comment + blocker — never a silent open card.
                ensure_task_not_left_open(lifecycle, str(task["id"]), run_action)
            except Exception as e:  # noqa: BLE001 — resolve terminally, never hang
                sys.stderr.write(f"[serve] run error: {type(e).__name__}: {e}\n")
                try:
                    lifecycle.set_blocker(
                        str(task["id"]),
                        blocker_type="technical_problem",
                        question=f"omp-bridge Laufzeitfehler: {type(e).__name__}: {e}",
                    )
                except Exception:  # pragma: no cover
                    pass
            finally:
                if ack_gate is not None:
                    if waits_for_model:
                        # Delivered, not claimed, the model is away: the chat
                        # keeps saying "Waiting for the model" (the
                        # heartbeater keeps the file fresh) — not "Ready".
                        _task_state_for_loop().write("delivered", str(task["id"]))
                        awaiting_model_task = str(task["id"])
                    else:
                        _task_state_for_loop().write("idle")
                _set_turn_context(None, None)
                _set_task_lock(False)

        # comm_v2: post-dispatch OR no-task idle turn boundary — deliver at
        # most one queued thread-message (paste) or a single nudge (gate
        # re-checked inside). No-op when there is nothing pending
        # (comm_v2=false → byte-identical).
        _deliver_at_boundary()
        _sleep(poll_interval)

    return 0


def _current_omp_env() -> dict:
    """Alias of :func:`acp_model.current_env` (kept for existing callers)."""
    import acp_model as _acp_model_mod  # noqa: PLC0415 — sibling script, lazy

    return _acp_model_mod.current_env()


def _acp_model_selector(env: "Mapping[str, str]") -> str:
    """Alias of :func:`acp_model.require_selector` — the ONE selector rule
    (``acp_model.selector_from``). Never None: a session without a selector
    would fall back to omp's built-in provider catalog."""
    import acp_model as _acp_model_mod  # noqa: PLC0415 — sibling script, lazy

    return _acp_model_mod.require_selector(env)


def _default_model_selector(openai_model: Optional[str]) -> str:
    """Alias of :func:`acp_model.qualify` that fails loud on a missing model
    (ADR-054: no baked-in default, a missing model is a boot error)."""
    import acp_model as _acp_model_mod  # noqa: PLC0415 — sibling script, lazy

    return _acp_model_mod.require_selector({"OPENAI_MODEL": openai_model or ""})


def _make_http_poll(
    api_url: str, token: str, ack_dir: str = MSG_ACK_DIR,
) -> Callable[[], Optional[dict]]:
    import urllib.request

    url = f"{api_url}/api/v1/agent/me/poll"
    headers = {"Authorization": f"Bearer {token}"}

    def _poll() -> Optional[dict]:
        # comm_v2: report the per-thread delivered high-water so the backend
        # only redelivers seq > last_acked_seq. Empty (no acks yet / comm_v2=off)
        # → no query param → byte-identical URL. Recomputed every poll because
        # the ack-store advances as messages are delivered.
        enc = build_acked_seq_param(ack_dir)
        full = f"{url}?acked_seq={enc}" if enc else url
        req = urllib.request.Request(full, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8")
        return json.loads(body) if body.strip() else None

    return _poll


def _make_http_recovery(api_url: str, token: str) -> Callable[[], Optional[dict]]:
    """GET /me/active-task-recovery once at startup (ADR-024) — the bridge's
    counterpart of poll.sh's ``recover_task()``. Read-only: mutates no task
    status, only (best-effort, backend-side) the dispatch_attempt_id. Returns
    a `new_task`-shaped payload — the same shape `/me/poll` would hand
    serve_loop — when an active in_progress/blocked/review card exists, else
    None (nothing to recover)."""
    import urllib.request

    url = f"{api_url}/api/v1/agent/me/active-task-recovery"
    headers = {"Authorization": f"Bearer {token}"}

    def _recover() -> Optional[dict]:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8")
        data = json.loads(body) if body.strip() else {}
        # Review PR #522 N1: `active: true` without a `task` object is not
        # currently reachable (the endpoint always sends both together), but
        # returning a `new_task` payload with `task: None` would leave
        # serve_loop running with `state == "new_task"` and no task to act
        # on. Treat it the same as "nothing to recover" defensively.
        if not data.get("active") or not data.get("task"):
            return None
        return {"state": "new_task", "task": data.get("task")}

    return _recover


# ---------------------------------------------------------------------------
# Native-TUI driver (ADR-049) — inject into the persistent omp TUI + read the
# turn-end hook signal instead of spawning a headless `omp -p` per task.
# ---------------------------------------------------------------------------
#
# The reducer/classifier/lifecycle above stay UNCHANGED — they are the proven
# taxonomy. What changes is HOW a run is produced: rather than spawning
# `omp -p --mode json` and reducing its NDJSON stdout, we drive the long-lived
# native TUI in tmux Window 0:
#   1. relaunch Window 0 with the task's --cwd (per-task isolation + fresh ctx),
#   2. inject the dispatch as an `@/abs/file` mention via `tmux send-keys`
#      (no bracketed-paste of the multi-line body),
#   3. tail the turn-end-hook signal file for THIS task's terminal turn,
#   4. fold the hook events into a RunOutcome and hand it to the SAME
#      classify()/decide_lifecycle()/drive_live_run() as the headless path.
#
# turn_end.stopReason mapping (verified against omp v16.2.13):
#   stop            -> terminal; apply completion contract (finish|silent-abort)
#   error | aborted -> terminal; error family (retry-then-blocker)
#   toolUse | length-> agent continues (tools / auto-compaction) — keep waiting
# Watchdog (non-negotiable): no terminal turn within the per-task deadline, a
# no-progress idle timeout, OR the TUI child dying -> watchdog_killed -> the
# supervisor SIGKILLs+relaunches the TUI and the task ends blocked (ABORT_HANG),
# never left in_progress.


class NativeTuiController:
    """Drive + observe the persistent native omp TUI (tmux Window 0).

    All tmux calls funnel through ``_run`` and all hook events through the
    signal file, both injectable so the driver is unit-testable with neither a
    real tmux server nor a real omp process.
    """

    def __init__(
        self,
        *,
        session: str,
        signal_file: str,
        window: str = "0",
        launcher: str = "/opt/omp-bridge/launch-omp.sh",
        _run: Optional[Callable[[list[str]], tuple[int, str]]] = None,
        _pid_alive: Optional[Callable[[int], bool]] = None,
        _sleep: Optional[Callable[[float], None]] = None,
        key_delay: float = 0.35,
    ) -> None:
        self.session = session
        self.window = window
        self.target = f"{session}:{window}"
        self.signal_file = signal_file
        self.launcher = launcher
        self._run = _run or self._default_run
        self._pid_alive = _pid_alive or _os_pid_alive
        self._sleep = _sleep or time.sleep
        self.key_delay = key_delay
        self._offset = 0

    @staticmethod
    def _default_run(args: list[str]) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                ["tmux", *args], capture_output=True, text=True, timeout=15
            )
            return proc.returncode, (proc.stdout or "")
        except Exception as e:  # noqa: BLE001 — a tmux hiccup must not crash the loop
            sys.stderr.write(f"[native] tmux {args[:2]} failed: {type(e).__name__}: {e}\n")
            return 1, ""

    def capture_pane(self) -> str:
        """Return the visible pane text of Window 0 (empty on failure).

        CTX-01 Nachzug Teil 2: reuses the SAME `_run` channel (and therefore
        the same timeout/error handling) as the paste-verify capture calls —
        no new tmux invocation shape. Used by the heartbeat loop's
        best-effort context-percent scrape.
        """
        rc, captured = self._run(["capture-pane", "-t", self.target, "-p"])
        return captured if rc == 0 else ""

    # -- drive ---------------------------------------------------------------

    def relaunch(self, cwd: str) -> None:
        """Kill + respawn Window 0 with the task cwd (isolation + fresh ctx)."""
        cmd = f"exec {self.launcher} {shlex.quote(cwd)}"
        self._run(["respawn-window", "-k", "-t", self.target, cmd])

    def inject_file(
        self, path: str, *, max_paste_attempts: int = 2,
        verify_attempts: int = 3, verify_wait: float = 1.0,
        retry_backoff: float = 5.0,
    ) -> bool:
        """Inject the dispatch as an `@/abs/path` mention (no body paste).

        Verified in-container (omp v16.2.13 TUI, manual repro 2026-07-12
        12:23 on Sparky): typing `@<existing-path>` opens a file-mention
        AUTOCOMPLETE POPUP that swallows a bare Enter, so a single Enter
        never submits. The robust sequence is:
          1. type `@path`      -> popup appears, text in the input box,
          2. `Escape`          -> dismisses the popup, KEEPS the `@path` text,
          3. `Enter`           -> submits; omp resolves `@path` -> Read(file).
        Escape is a no-op when no popup is showing, so this is safe either
        way. Also empirically confirmed on that same repro: the composer's
        bottom border line (`╰─...─╯`) shows the `@path` fragment BEFORE
        submit and is blank (only border/space) AFTER — see
        `_composer_state()`. Small key delays let the TUI process each event
        in order.

        Bug B (2026-07-12, live incident): the original version fired these
        three `send-keys` calls and returned unconditionally — no return-code
        check, no verification the text actually left the composer. A
        transient `subprocess.run(..., timeout=15)` TimeoutExpired inside
        `_run` (swallowed there, returns rc=1) then silently no-op'd: the
        task stayed `in_progress`, the agent "working", the TUI sitting at
        an empty Welcome screen forever.

        Bug B follow-up (review, same day): the first verification attempt
        scanned the last 400 chars of the WHOLE pane for the literal
        `@path` string — two failure modes: (1) FALSE NEGATIVE — omp echoes
        the submitted user message back into the transcript above the
        composer, so a successful submit could still show `@path` in the
        tail, causing up to `max_paste_attempts` redundant re-submissions of
        the SAME task (duplicate dispatch, worse than the original bug);
        (2) FALSE POSITIVE — a long path wraps across composer lines, so a
        literal full-string match can miss a still-pending mention. Fixed by
        checking ONLY the composer's own bottom-border line via
        `_composer_state()`, matched against a short tail FRAGMENT of the
        path (robust to line-wrapping — the filename tail is what lands on
        the last visual line), and by hard-capping `@path` re-sends at
        `max_paste_attempts` (default 2): the swallowed-Enter fallback
        (bare Enter, no retyping) is cheap and idempotent — Enter on an
        already-empty composer is a no-op — but a re-paste is the actual
        duplicate-dispatch risk, so it only fires on POSITIVE evidence the
        previous paste is still sitting there unsubmitted, never on an
        "unclear" (failed/blank) capture-pane read.

        Returns True once verified submitted, False if it definitively
        failed — the caller MUST treat False as a hard failure (see
        `_native_watchdog_kill` in run_native_turn / run_native_continue,
        which escalates to the existing blocked-task fallback instead of
        waiting out the multi-minute idle watchdog).
        """
        fragment = ("@" + path)[-24:]
        paste_count = 0

        while paste_count < max_paste_attempts:
            rc, _ = self._run(["send-keys", "-t", self.target, "--", f"@{path}"])
            paste_count += 1
            if rc != 0:
                # Live incident 2026-09-02 (Sparky, group synthesis seq 3):
                # THIS send-keys hit the 15 s subprocess timeout (rc=1,
                # nothing typed), Escape+Enter went through, and the composer
                # read as blank -> "submitted" -> acked -> message lost.
                # Blank-because-never-typed is not a submit: never verify a
                # paste that did not happen; retype within the cap instead.
                sys.stderr.write(
                    f"[native] inject_file: typing the mention failed (rc={rc}) "
                    f"on paste {paste_count}/{max_paste_attempts} "
                    f"(target={self.target}) — nothing to verify\n"
                )
                if paste_count < max_paste_attempts:
                    self._sleep(retry_backoff)
                continue
            self._sleep(self.key_delay)
            self._run(["send-keys", "-t", self.target, "Escape"])
            self._sleep(self.key_delay)
            self._run(["send-keys", "-t", self.target, "Enter"])
            self._sleep(self.key_delay)

            state = self._composer_state(fragment, verify_attempts, verify_wait)
            if state == "submitted":
                return True

            if state == "pending":
                # Swallowed-Enter fallback: cheap + idempotent (Enter on an
                # empty composer is a no-op), does NOT count against the
                # paste cap, no retyping.
                self._run(["send-keys", "-t", self.target, "Enter"])
                self._sleep(self.key_delay)
                state = self._composer_state(fragment, verify_attempts, verify_wait)
                if state == "submitted":
                    return True

            if state == "unclear":
                # capture-pane never produced a clean read (TUI redraw) —
                # do NOT re-paste on ambiguity (duplicate-dispatch risk).
                # One more bounded wait-and-check; only a POSITIVE "pending"
                # read earns a re-paste.
                self._sleep(retry_backoff)
                state = self._composer_state(fragment, verify_attempts, verify_wait)
                if state == "submitted":
                    return True
                if state != "pending":
                    break  # still unclear -> give up, do not guess

            if paste_count < max_paste_attempts:
                sys.stderr.write(
                    f"[native] inject_file: composer still shows the pending "
                    f"mention after paste {paste_count}/{max_paste_attempts} "
                    f"(target={self.target}) — re-pasting in {retry_backoff}s\n"
                )
                self._sleep(retry_backoff)

        sys.stderr.write(
            f"[native] inject_file: FAILED after {paste_count} paste attempt(s) "
            f"(target={self.target}) — giving up, caller must escalate\n"
        )
        return False

    _COMPOSER_BOTTOM_PREFIX = "╰─"  # '╰─' — composer bottom-border edge
    _COMPOSER_BORDER_CHARS = "╰╯─│╭╮ "  # ╰╯─│╭╮ + space
    # omp 18.x placeholder hint in an EMPTY composer (verified on 18.10.1,
    # absent in 18.1.10): right-aligned "<key> to change thinking effort"
    # (fresh session) or "<key> to see N running agents" — source
    # packages/tui/src/prompt/composer-hints.ts. capture-pane -p drops its dim
    # styling, so without this it reads as a draft and a submitted paste is
    # re-pasted. Right-aligned = at least two spaces before the key; the key
    # label may itself contain one space ("Left Left"). Same rule as
    # backend/app/services/omp_chat.py::_COMPOSER_HINT_RE.
    _COMPOSER_HINT_RE = re.compile(
        r"^\s{2,}\S+(?: \S+)? to (?:change thinking effort|see \d+ running agents?)\s*$"
    )

    def _composer_state(
        self, fragment: str, verify_attempts: int, verify_wait: float,
    ) -> str:
        """Read the composer's bottom-border line and classify it.

        What is EMPIRICALLY verified (manual repro 2026-07-12 12:23, Sparky
        pane, live repair of a stuck task): the Escape-then-Enter sequence
        submits an `@path` mention out of the file-mention autocomplete
        popup, and the composer's bottom-border line (`╰─...─╯`) visibly
        contains the `@path` text before that submit and is blank
        (border/space only) immediately after. That direct observation is
        exactly the two-way "pending" vs "submitted" split below.

        What is a DEFENSIVE DESIGN CHOICE, not something separately
        observed: the `verify_attempts` capture-retry loop and the
        "unclear" state. A capture-pane call returning empty output DID
        happen live during that same repro (a TUI-redraw timing gap) — but
        whether every blank capture always means "mid-redraw" specifically
        (vs. some other transient tmux hiccup) isn't verified; treating it
        as "unclear" and retrying the capture rather than the paste is the
        conservative choice given that ambiguity, not a confirmed root
        cause.

        Returns "submitted" (border line is blank besides frame chars),
        "pending" (the `fragment` tail of our `@path` is still sitting in
        it, OR the border line holds unrecognized non-blank content — never
        guess "submitted" from an ambiguous read), or "unclear" (capture-pane
        failed/blank for `verify_attempts` tries in a row, or no
        composer-border line was found at all in an otherwise valid
        capture). Retries the CAPTURE (not the injection) up to
        `verify_attempts` times, only while it keeps coming back
        blank/failed.
        """
        out = None
        for _ in range(max(1, verify_attempts)):
            rc, captured = self._run(["capture-pane", "-t", self.target, "-p"])
            if rc == 0 and captured and captured.strip():
                out = captured
                break
            self._sleep(verify_wait)
        if out is None:
            return "unclear"

        composer_line = None
        for line in out.splitlines():
            if line.strip().startswith(self._COMPOSER_BOTTOM_PREFIX):
                composer_line = line
        if composer_line is None:
            return "unclear"

        after_edge = composer_line.strip().removeprefix(self._COMPOSER_BOTTOM_PREFIX)
        if self._COMPOSER_HINT_RE.match(after_edge):
            return "submitted"  # only the empty-composer placeholder is shown
        content = composer_line.strip(self._COMPOSER_BORDER_CHARS).strip()
        if not content:
            return "submitted"
        if fragment in composer_line:
            return "pending"
        # Non-blank border line that doesn't match our fragment — some other
        # state we don't recognize. Never guess "submitted" from this.
        return "pending"

    def reset_conversation(self) -> None:
        """`/new` slash-reset (same process, same cwd). Kept as an alternative
        to relaunch() for same-cwd reuse; relaunch is the default because it
        also rebinds --cwd, which /new cannot."""
        self._run(["send-keys", "-t", self.target, "--", "/new"])
        self._run(["send-keys", "-t", self.target, "Enter"])

    def child_pid(self) -> Optional[int]:
        rc, out = self._run(
            ["list-panes", "-t", self.target, "-F", "#{pane_pid}"]
        )
        if rc == 0:
            for line in (out or "").splitlines():
                line = line.strip()
                if line.isdigit():
                    return int(line)
        return None

    def child_alive(self) -> bool:
        pid = self.child_pid()
        return pid is not None and self._pid_alive(pid)

    # -- observe -------------------------------------------------------------

    def truncate_signal(self) -> None:
        """Clear the hook signal file at the start of a task so the tail only
        sees THIS task's events; reset the read offset."""
        try:
            open(self.signal_file, "w", encoding="utf-8").close()
        except OSError as e:  # pragma: no cover — defensive
            sys.stderr.write(f"[native] signal truncate failed: {e}\n")
        self._offset = 0

    def drain(self) -> list[dict]:
        """Return hook records appended since the last drain (complete lines
        only — a half-written trailing line is left for the next poll)."""
        try:
            with open(self.signal_file, "rb") as fh:
                fh.seek(self._offset)
                data = fh.read()
        except FileNotFoundError:
            return []
        nl = data.rfind(b"\n")
        if nl == -1:
            return []
        chunk, self._offset = data[: nl + 1], self._offset + nl + 1
        recs: list[dict] = []
        for raw in chunk.split(b"\n"):
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw.decode("utf-8", "replace"))
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                recs.append(obj)
        return recs

    def wait_for(
        self,
        kinds: Iterable[str],
        *,
        timeout: float,
        poll_interval: float,
        now: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> Optional[dict]:
        kinds = set(kinds)
        deadline = now() + timeout
        while now() < deadline:
            for rec in self.drain():
                if rec.get("kind") in kinds:
                    return rec
            sleep(poll_interval)
        return None


def _os_pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def _write_task_file(path: str, body: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(body)


DEFAULT_TASK_DEADLINE_S = 3600.0


def task_deadline_from_env(env: Mapping[str, str]) -> float:
    """Per-task wall clock (seconds). OMP_TASK_DEADLINE wins, OMP_MAX_TIME is the
    legacy name. Default one hour: real hangs are the idle watchdog's job; the
    deadline only stops runaway loops. 1200 s killed a working 20-minute audit
    on a local model (03.09.2026) — a cloud harness needed 28 min for it."""
    raw = env.get("OMP_TASK_DEADLINE") or env.get("OMP_MAX_TIME")
    return float(raw) if raw else DEFAULT_TASK_DEADLINE_S


# ── Fix 3: heartbeat control channel → interrupt ladder ────────────────────
# Default grace per ladder rung (Escape -> C-c): how long to wait on the
# hook-signal turn_end (stopReason=aborted) before falling to the next rung.
# Env-overridable; NO pane reading — the HOOK SIGNAL is the only oracle.
OMP_INTERRUPT_GRACE = float(os.environ.get("OMP_INTERRUPT_GRACE", "20"))


class InterruptState:
    """Thread-safe one-shot interrupt flag set by the heartbeater's
    `_on_control` callback, consumed by `_observe_native_turn`.

    `hard` ends the run (Kind.INTERRUPTED, no retry, no blocker); `soft`
    also ends the run but the serve loop delivers the waiting nudge and
    continues the SAME session afterwards. First signal wins; a later
    soft never downgrades an earlier hard.
    """

    def __init__(self) -> None:
        import threading
        self._event = threading.Event()
        self._lock = threading.Lock()
        self.kind: Optional[str] = None    # "hard" | "soft"
        self.reason: Optional[str] = None

    def signal(self, kind: str, reason: str = "") -> None:
        with self._lock:
            if self.kind == "hard":
                return  # hard schlaegt soft — first hard sticks
            self.kind = kind
            self.reason = reason or None
        self._event.set()

    def fired(self) -> bool:
        return self._event.is_set()

    def wait(self, timeout: Optional[float] = None) -> bool:
        return self._event.wait(timeout)

    def clear(self) -> None:
        with self._lock:
            self.kind = None
            self.reason = None
        self._event.clear()


def _run_interrupt_ladder(
    controller: NativeTuiController,
    outcome: RunOutcome,
    state: InterruptState,
    cwd: str,
    *,
    grace: float = OMP_INTERRUPT_GRACE,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> RunOutcome:
    """The abort ladder (Fix 3, Step-0-verified against omp v18.1.10; Escape ->
    hook turn_end stopReason=aborted re-checked live on v18.10.1, 12.10.2026):

      1. Protocol abort — none exists in the TUI (no rpc/abort channel);
         Escape IS the verified protocol abort, so rung 1 = Escape.
      2. `Escape` via tmux, then wait <= grace on the hook-signal
         turn_end (stopReason=aborted / error). NO pane reading.
      3. `C-c` (helps when Escape landed in a popup / composer state),
         same wait.
      4. Existing watchdog kill + relaunch (`_native_watchdog_kill`).

    Every rung consumes the SAME controller.drain() stream (the observe
    loop is paused while the ladder runs). Outcome is flagged interrupted;
    classify() maps it to Kind.INTERRUPTED.
    """

    def _wait_terminal(limit: float) -> bool:
        """Drain the signal for <= limit s; True once a terminal turn_end
        (stopReason aborted/error/stop) or agent_end shows up."""
        deadline = now() + limit
        while now() < deadline:
            for rec in controller.drain():
                kind = rec.get("kind")
                if kind == "turn_end":
                    sr = rec.get("stopReason")
                    if sr in ("aborted", "error", "stop"):
                        outcome.turns += 1
                        outcome.final_stop_reason = sr
                        outcome.error_message = rec.get("errorMessage") or (
                            "omp-Turn abgebrochen (aborted)." if sr == "aborted" else None
                        )
                        outcome.saw_agent_end = True
                        return True
                elif kind == "agent_end":
                    outcome.saw_agent_end = True
                    return True
            sleep(0.2)
        return False

    if _wait_terminal(grace):
        # omp already ended on its own between signal and ladder — done.
        pass
    else:
        # Rung 2: Escape (verified: immediate turn_end stopReason=aborted,
        # process survives, "Interrupted by user").
        controller._run(["send-keys", "-t", controller.target, "Escape"])
        if not _wait_terminal(grace):
            # Rung 3: C-c (Step 0: no effect on a running tool, but harmless
            # and catches composer/other states).
            controller._run(["send-keys", "-t", controller.target, "C-c"])
            if not _wait_terminal(grace):
                # Rung 4: existing watchdog kill + relaunch.
                outcome = _native_watchdog_kill(
                    controller, outcome, cwd, "interrupt_ladder", grace * 2,
                )

    outcome.interrupted = True
    outcome.interrupt_kind = state.kind
    outcome.interrupt_reason = state.reason
    return outcome


def _native_watchdog_kill(
    controller: NativeTuiController, outcome: RunOutcome, cwd: str,
    reason: Optional[str] = None, limit: Optional[float] = None,
    tool: Optional[str] = None, phase: Optional[str] = None,
) -> RunOutcome:
    """SIGKILL + relaunch the TUI (respawn-window -k) so a wedged / dead omp is
    never left in Window 0, and flag the run so classify()->ABORT_HANG
    (retryable; exhausted -> terminal blocker). Never left in_progress."""
    outcome.watchdog_killed = True
    outcome.watchdog_reason = reason
    outcome.watchdog_limit = limit
    outcome.watchdog_tool = tool
    outcome.watchdog_phase = phase
    try:
        controller.relaunch(cwd)
    except Exception as e:  # noqa: BLE001 — recovery must not raise past here
        sys.stderr.write(f"[native] watchdog relaunch failed: {e}\n")
    return outcome


def _observe_native_turn(
    controller: NativeTuiController,
    outcome: RunOutcome,
    *,
    cwd: str,
    turn_deadline: float,
    idle_timeout: float,
    poll_interval: float,
    now: Callable[[], float],
    sleep: Callable[[float], None],
    interrupt_state: Optional[InterruptState] = None,
    interrupt_grace: Optional[float] = None,
) -> RunOutcome:
    """Tail the hook signal for THIS turn's terminal turn_end, folding it into
    `outcome`. Shared by the initial turn (run_native_turn) and a continue-nudge
    (run_native_continue). Owns the out-of-band watchdog: no terminal turn within
    the deadline, a no-progress idle, OR the TUI child dying -> watchdog_killed +
    SIGKILL/relaunch, never a silent in_progress."""
    start = now()
    last_progress = now()
    last_sr: Optional[str] = None
    last_text = ""
    last_err: Optional[str] = None
    last_toolerr = False
    # Tools the hook reports as running (toolCallId -> toolName). A running tool
    # IS forward progress (a 17-minute test suite is one silent bash call —
    # 04.09.2026); the hook keeps stamping heartbeats while this is non-empty,
    # so the idle watchdog still catches a TUI that wedges inside a tool.
    running_tools: dict[str, str] = {}
    # An open model request IS forward progress too (58 s of silence during
    # prefill on a 26k-token prompt, minutes with hidden reasoning — 04.09.2026);
    # the hook heartbeats (model_heartbeat) while this is set, so a TUI that
    # freezes mid-request is still caught by the idle watchdog.
    model_inflight = False

    while True:
        for rec in controller.drain():
            kind = rec.get("kind")
            if kind in ("progress", "session_start", "hook_ready"):
                last_progress = now()
                if kind == "session_start":
                    outcome.saw_session = True
                    running_tools.clear()
                    model_inflight = False
                continue
            if kind in ("model_start", "model_end"):
                last_progress = now()
                model_inflight = kind == "model_start"
                continue
            if kind == "tool_start":
                last_progress = now()
                running_tools[str(rec.get("toolCallId") or len(running_tools))] = (
                    str(rec.get("toolName") or "?")
                )
                continue
            if kind == "tool_end":
                last_progress = now()
                cid = rec.get("toolCallId")
                if cid is not None and str(cid) in running_tools:
                    del running_tools[str(cid)]
                elif running_tools:
                    running_tools.popitem()
                continue
            if kind == "turn_end":
                last_progress = now()
                running_tools.clear()  # tool results are back in the model
                model_inflight = False
                outcome.turns += 1
                sr = rec.get("stopReason")
                last_sr = sr
                last_text = rec.get("text") or ""
                last_err = rec.get("errorMessage")
                last_toolerr = bool(rec.get("toolError"))
                if sr == "stop":
                    outcome.saw_agent_end = True
                    outcome.final_stop_reason = "stop"
                    outcome.final_text = last_text
                    outcome.last_turn_had_tool_error = last_toolerr
                    if last_err:
                        outcome.error_message = last_err
                    return outcome
                if sr in ("error", "aborted"):
                    outcome.saw_agent_end = True
                    outcome.final_stop_reason = "error"
                    outcome.error_message = last_err or (
                        "omp-Turn abgebrochen (aborted)." if sr == "aborted"
                        else "Modell/Provider-Fehler."
                    )
                    # Fix 3: an aborted/error turn_end arriving while the
                    # control channel has fired IS the ladder's protocol
                    # abort (Escape -> stopReason=aborted, Step-0-verified).
                    # Stamp the interrupt and return INTERRUPTED, never the
                    # retryable error family.
                    if interrupt_state is not None and interrupt_state.fired():
                        outcome.interrupted = True
                        outcome.interrupt_kind = interrupt_state.kind
                        outcome.interrupt_reason = interrupt_state.reason
                    return outcome
                # toolUse | length | anything else -> agent continues; wait on.
                continue
            if kind == "agent_end":
                outcome.saw_agent_end = True
                if last_sr == "stop":
                    outcome.final_stop_reason = "stop"
                    outcome.final_text = last_text
                    outcome.last_turn_had_tool_error = last_toolerr
                else:
                    # Response ended without a clean stop (length-truncated /
                    # gave up) -> incomplete -> error family -> blocker.
                    outcome.final_stop_reason = "error"
                    outcome.error_message = last_err or (
                        f"Antwort endete ohne sauberen stop (letzter stopReason={last_sr})."
                    )
                return outcome

        # --- Fix 3: heartbeat control channel — check in EVERY round.
        if interrupt_state is not None and interrupt_state.fired():
            return _run_interrupt_ladder(
                controller, outcome, interrupt_state, cwd,
                grace=interrupt_grace if interrupt_grace is not None else OMP_INTERRUPT_GRACE,
                now=now, sleep=sleep,
            )

        # --- watchdog (out of band vs the model): child-death, wall-clock, idle
        t = now()
        if not controller.child_alive():
            return _native_watchdog_kill(controller, outcome, cwd, "child_dead")
        if t - start > turn_deadline:
            return _native_watchdog_kill(controller, outcome, cwd, "deadline", turn_deadline)
        if idle_timeout and (t - last_progress) > idle_timeout:
            tool = next(iter(running_tools.values()), None) if running_tools else None
            phase = "model" if (model_inflight and tool is None) else None
            return _native_watchdog_kill(
                controller, outcome, cwd, "idle", idle_timeout, tool=tool, phase=phase,
            )
        sleep(poll_interval)


def run_native_turn(
    controller: NativeTuiController,
    *,
    cwd: str,
    prompt: str,
    task_file_path: str,
    isolate: bool = True,
    ready_timeout: float = 45.0,
    turn_deadline: float = DEFAULT_TASK_DEADLINE_S,
    idle_timeout: float = 900.0,
    poll_interval: float = 1.0,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    interrupt_state: Optional[InterruptState] = None,
    interrupt_grace: Optional[float] = None,
) -> RunOutcome:
    """One inject→observe cycle against the native TUI → a RunOutcome.

    Shaped exactly like ``run_omp_subprocess`` so it slots into the UNCHANGED
    ``drive_live_run`` retry-then-blocker policy: a retry simply re-invokes this
    (which relaunches the TUI and re-injects — a clean, isolated redo).
    """
    outcome = RunOutcome()

    # 1. Per-task isolation + correct cwd: a fresh TUI conversation.
    if isolate:
        controller.relaunch(cwd)
    controller.truncate_signal()

    # 2. Wait for the fresh session's hook to load (hook_ready / session_start).
    ready = controller.wait_for(
        ("session_start", "hook_ready"),
        timeout=ready_timeout, poll_interval=poll_interval, now=now, sleep=sleep,
    )
    if ready is None and not controller.child_alive():
        # TUI never came up (relaunch failed / hook never loaded) — a hang the
        # supervisor must recover from, not a silent in_progress.
        return _native_watchdog_kill(controller, outcome, cwd)
    if ready is not None:
        outcome.saw_session = True
        outcome.saw_agent_start = True

    # 3. Inject the wrapped dispatch via an @file mention (no paste of the body).
    _write_task_file(task_file_path, prompt)
    if not controller.inject_file(task_file_path):
        # Bug B: injection definitively failed (retries exhausted) — escalate
        # immediately via the same watchdog-kill path used for a dead/wedged
        # TUI, instead of silently waiting out the multi-minute idle timeout
        # with nothing ever having been typed. Feeds the existing
        # retry-then-blocker policy in drive_live_run.
        return _native_watchdog_kill(controller, outcome, cwd)

    # 4. Tail the hook signal for this task's terminal turn.
    return _observe_native_turn(
        controller, outcome, cwd=cwd, turn_deadline=turn_deadline,
        idle_timeout=idle_timeout, poll_interval=poll_interval, now=now, sleep=sleep,
        interrupt_state=interrupt_state,
        interrupt_grace=interrupt_grace,
    )


def run_native_continue(
    controller: NativeTuiController,
    *,
    cwd: str,
    nudge_prompt: str,
    task_file_path: str,
    turn_deadline: float = DEFAULT_TASK_DEADLINE_S,
    idle_timeout: float = 900.0,
    poll_interval: float = 1.0,
    now: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    interrupt_state: Optional[InterruptState] = None,
    interrupt_grace: Optional[float] = None,
) -> RunOutcome:
    """Continue-Nudge (Fix B): re-inject a follow-up prompt into the ALREADY-LIVE
    native TUI session — NO relaunch, so the model keeps its context (that is the
    whole point vs a full retry, which relaunches fresh). Folds the next terminal
    turn into a RunOutcome via the SAME observe/watchdog core + classify() taxonomy.
    """
    outcome = RunOutcome()

    # The session is known-live from the turn we are continuing; claim it up front
    # so classify() reads the next turn as a real result, not a launch/preflight
    # (no fresh session_start hook fires without a relaunch).
    outcome.saw_session = True
    outcome.saw_agent_start = True
    controller.truncate_signal()

    # The child could have died between turns — recover, don't inject into a corpse.
    if not controller.child_alive():
        return _native_watchdog_kill(controller, outcome, cwd)

    _write_task_file(task_file_path, nudge_prompt)
    if not controller.inject_file(task_file_path):
        # Bug B: same escalation as run_native_turn — a failed nudge
        # injection must not sit silently in_progress either.
        return _native_watchdog_kill(controller, outcome, cwd)

    return _observe_native_turn(
        controller, outcome, cwd=cwd, turn_deadline=turn_deadline,
        idle_timeout=idle_timeout, poll_interval=poll_interval, now=now, sleep=sleep,
        interrupt_state=interrupt_state,
        interrupt_grace=interrupt_grace,
    )


def _task_file_for(task_id: str) -> str:
    base = os.environ.get("OMP_HOME", os.path.expanduser("~/.omp"))
    return os.path.join(base, "tasks", f"task-{task_id}.md")


# ACP driver path (OMP_DRIVER=acp) — Subtask 2/4
# ---------------------------------------------------------------------------


try:
    import acp_client
except ImportError:  # pragma: no cover — native path must run without it
    acp_client = None  # type: ignore[assignment]


# Default stays `native`: without OMP_DRIVER set, serve_loop runs the exact
# pre-existing `omp -p --mode json` subprocess path (sabotage-probe guarantee).
# CARD.md is not here: under ACP the card is part of omp's system prompt
# (acp_client.card_prompt_args, $HOME/.claude/CARD.md) — prefixing a cwd
# copy as well would put it into the conversation a second time.
ACP_CONTEXT_PREFIX_FILES = ("TASK.md",)

# Review #464 Major 6: `yolo` must auto-allow EVERY tool kind. The old list
# ("execute", "edit", "write", "delete") dropped read/fetch/search into the
# ask path — a `yolo` agent still blocked on every file read — and carried
# `write`, which is not an ACP tool kind (ACP kinds: read, edit, execute,
# delete, fetch, search, other).
ACP_YOLO_KINDS = ("read", "edit", "execute", "delete", "fetch", "search", "other")


def _acp_env_driver() -> str:
    return os.environ.get("OMP_DRIVER", "native").strip().lower()


@dataclass
class ACPCancelState:
    """Shared flag between the heartbeat control channel and the ACP driver.

    Stufe 1 of the interrupt ladder: when the operator aborts (heartbeat
    `control` message / task re-open), run_acp_once answers with
    `session/cancel` — the pending prompt() resolves with stopReason
    `cancelled` and the session stays alive for ladder step 2+.
    """

    requested: bool = False


def acp_context_prefix(cwd: str) -> str:
    """Prepend the local task file (cwd/TASK.md) if present.

    The Operating Card is NOT inlined here: an ACP omp process carries it in
    its system prompt from the start (acp_client.card_prompt_args).
    """
    parts: list[str] = []
    for name in ACP_CONTEXT_PREFIX_FILES:
        p = os.path.join(cwd, name)
        if os.path.isfile(p):
            try:
                with open(p, "r", encoding="utf-8", errors="replace") as fh:
                    body = fh.read().strip()
            except OSError:
                continue
            if body:
                parts.append(f"--- {name} ---\n{body}")
    if not parts:
        return ""
    return "\n\n".join(parts) + "\n\n---\n\n"


def _acp_permission_decision(
    params: dict,
    *,
    policy: str,
    task_id: str,
    ask_fn: Optional[Callable[[str, str], str]] = None,
) -> str:
    """Map one `session/request_permission` to a shortcut verb.

    policy `yolo`: bash/edit tool kinds are allowed always; everything else
    falls through to the ask path. Any other policy: ask the operator via
    `mc ask` (injected `ask_fn`, default shells out to the mc CLI) and return
    their answer. Best-effort: if the ask fails, reject once (safe default) —
    a broken operator channel must never hang omp.
    """
    tool = params.get("toolCall") or {}
    kind = str(tool.get("kind") or "")
    raw_input = tool.get("rawInput")
    raw_command = raw_input.get("command") if isinstance(raw_input, dict) else None
    title = str(tool.get("title") or raw_command or kind)
    if policy == "yolo" and kind in ACP_YOLO_KINDS:
        return acp_client.ALLOW_ALWAYS
    if ask_fn is None:
        ask_fn = _mc_ask_blocking
    try:
        answer = ask_fn(task_id, f"Freigabe ({policy}): {title[:200]}")
    except Exception as e:  # noqa: BLE001 — never hang the child on a broken ask
        sys.stderr.write(f"[acp] mc ask failed ({type(e).__name__}: {e}); rejecting once\n")
        return acp_client.REJECT_ONCE
    # Fail-closed (Review #464 Blocker 2): an EMPTY or UNRECOGNIZED answer must
    # REJECT, not allow. The old default (ALLOW_ONCE) let every silently
    # broken ask channel auto-approve — a permission gate that allows on
    # silence is not a gate.
    a = (answer or "").strip().lower()
    if a in ("allow_always", "always", "yes", "y", "allow", "ja"):
        return acp_client.ALLOW_ALWAYS
    if a in ("reject_always", "never"):
        return acp_client.REJECT_ALWAYS
    if a in ("allow_once", "once"):
        return acp_client.ALLOW_ONCE
    return acp_client.REJECT_ONCE


def _mc_ask_blocking(
    task_id: str,
    question: str,
    *,
    poll_interval: float = 2.0,
    timeout: float = 600.0,
) -> str:
    """Ask the operator via the mc CLI and return the ANSWER text.

    Review #464 Blocker 2: the old call used `mc ask --question <q>` — that
    flag does not exist (the question is positional), so argparse exited 2,
    the ask never landed, and the empty answer resolved to ALLOW_ONCE. Fixed:

    1. `mc ask --blocking <question>` posts the question with awaiting
       semantics (task -> waiting for comm_v2 agents).
    2. The answer is fetched by polling `mc thread --json` for the first
       user-side reply AFTER the question's own thread entry (matched by
       seq > question seq). The reply text is the operator's decision.
    3. Any failure (CLI down, timeout, unparseable output) returns "" —
       the caller maps that to REJECT_ONCE (fail-closed).

    `timeout` bounds the TOTAL wait (matching the old 600 s subprocess
    timeout): a permission ask that outlives the turn deadline is useless.
    """
    import json as _json
    import subprocess
    import time as _time

    env = dict(os.environ)
    env.setdefault("TASK_ID", task_id)

    def _mc(*args: str, timeout_s: float = 60.0) -> tuple[int, str, str]:
        proc = subprocess.run(
            ["mc", *args], env=env, capture_output=True, text=True,
            timeout=timeout_s,
        )
        return proc.returncode, (proc.stdout or ""), (proc.stderr or "")

    # 1. Post the question (positional — the `--question` flag never existed).
    rc, out, err = _mc("ask", "--blocking", question)
    if rc != 0:
        sys.stderr.write(f"[acp] mc ask failed rc={rc}: {err.strip()[:200]}\n")
        return ""

    # 2. Find the question's own message id in the thread, then poll for the
    #    first user reply posted AFTER it (reply_to == question id when the
    #    operator uses the UI's reply affordance; a plain next user message
    #    is accepted as the answer otherwise — it IS the operator speaking).
    deadline = _time.monotonic() + timeout
    question_seq = -1
    try:
        rc, out, _ = _mc("thread", "--json", "--limit", "5")
        if rc == 0:
            page = _json.loads(out)
            newest = (page.get("messages") or [])[-1:] or []
            if newest:
                question_seq = int(newest[0].get("seq") or 0)
    except Exception:  # noqa: BLE001 — baseline is best-effort, poll continues
        pass

    # Fail-closed (Review #471 N2): without a readable baseline the
    # `seq <= question_seq` filter is a no-op and any OLDER operator message
    # would be accepted as the answer — fail-open on an approval decision.
    # No baseline -> no poll -> empty answer (mapped to REJECT_ONCE).
    if question_seq < 0:
        sys.stderr.write("[acp] mc ask: thread baseline unreadable; rejecting once\n")
        return ""

    while _time.monotonic() < deadline:
        _time.sleep(poll_interval)
        try:
            rc, out, _ = _mc("thread", "--json", "--limit", "10")
            if rc != 0:
                continue
            page = _json.loads(out)
        except Exception:  # noqa: BLE001 — a bad poll tick retries until deadline
            continue
        for m in page.get("messages") or []:
            try:
                seq = int(m.get("seq") or 0)
            except (TypeError, ValueError):
                continue
            if seq <= question_seq:
                continue
            direction = str(m.get("direction") or "")
            author = str(((m.get("author") or {}).get("kind")) or "")
            # The answer: anything the OPERATOR (user side) posted after the
            # question. Agent/system lines (the backend's resume notices) are
            # not answers.
            if author == "user" or direction == "user_to_agent":
                return (m.get("body") or "").strip()
    sys.stderr.write("[acp] mc ask: no operator answer in time; rejecting once\n")
    return ""


def _acp_permission_decision_transcribed(
    params: dict,
    *,
    mapper: "acp_chat_events.ACPEventMapper",
    emit: Callable[[list[str]], None],
    policy: str,
    task_id: str,
    ask_fn: Optional[Callable[[str, str], str]] = None,
) -> str:
    """Session chat view (Subtask 3/4): record the permission request and the
    decision on the transcript stream, then delegate to the plain decision
    path. The request line lands BEFORE the ask (the operator may sit on the
    mc-ask prompt for minutes — the chat must already show what is waiting),
    the decision line after.
    """
    try:
        emit(mapper.map_permission_request(params))
    except Exception:  # noqa: BLE001 — chat view must never break the ask
        pass
    choice = _acp_permission_decision(params, policy=policy, task_id=task_id, ask_fn=ask_fn)
    try:
        emit(mapper.map_permission_outcome(params, choice))
    except Exception:  # noqa: BLE001 — chat view must never break the ask
        pass
    return choice


#: Header line of an MC dispatch prompt (dispatch_message_builder): a first
#: dispatch says ``New Task``, a re-dispatch after a review change says
#: ``CORRECTION NEEDED``.
_TASK_HEADER_RE = re.compile(
    r"^# (?P<kind>New Task|CORRECTION NEEDED):\s*(?P<title>.+?)\s*$", re.MULTILINE,
)


def task_prompt_origin(prompt: str, kind: Optional[str]) -> dict:
    """Who wrote a task-session prompt, for the chat line's ``origin``.

    ``kind`` comes from the CALL SITE (``"task"`` for a dispatch or retry,
    ``"nudge"`` for a continue). None = old callers: then the header decides,
    both ``# New Task:`` and ``# CORRECTION NEEDED:`` count as a task (the old
    text test knew only the first, so every correction run showed up as an
    untitled nudge)."""
    match = _TASK_HEADER_RE.search(prompt or "")
    if kind is None:
        kind = "task" if match else "nudge"
    if kind != "task":
        return {"kind": str(kind)}
    return {
        "kind": "task",
        "title": match.group("title") if match else None,
        "redispatch": bool(match and match.group("kind") == "CORRECTION NEEDED"),
    }


def run_acp_once(
    prompt: str,
    *,
    cwd: str,
    model: Optional[str] = None,
    max_time: int = 900,
    permission_policy: str = "ask",
    task_id: str = "",
    cancel_state: Optional[ACPCancelState] = None,
    interrupt_state: Optional[InterruptState] = None,
    cancel_poll_interval: float = 1.0,
    client_factory: Optional[Callable[[], "acp_client.ACPClient"]] = None,
    ask_fn: Optional[Callable[[str, str], str]] = None,
    heartbeat_fn: Optional[Callable[[], None]] = None,
    context_pct: Optional[ACPContextPct] = None,
    transcript_sink: Optional[Callable[[list[str]], None]] = None,
    preview_sink: Optional[Callable[[list[str]], None]] = None,
    on_session_id: Optional[Callable[[str], None]] = None,
    media_sink: Optional[Callable[[str, bytes], bool]] = None,
    origin_kind: Optional[str] = None,
    on_first_activity: Optional[Callable[[], None]] = None,
    resume_session_id: Optional[str] = None,
    fresh_prompt: Optional[str] = None,
) -> RunOutcome:
    """One task attempt over ACP: prompt in, terminal RunOutcome out.

    ``resume_session_id`` (continue-nudge / output cap, 28.10.2026): continue
    THAT session instead of opening a new one. Every attempt spawns its own
    ``omp acp`` child (the client is closed at the end of each call), so the
    previous turn's context survives only in omp's session file —
    ``session/load`` (omp advertises ``loadSession``; the chat daemon resumes
    the same way) brings it back. The history omp replays before answering
    the load is muted: it is neither this turn's text (classification) nor
    new chat lines. A failed load falls back to ``session/new`` with
    ``fresh_prompt`` (the full task prompt + nudge) when given — a bare
    nudge in a session that never saw the task would be meaningless.
    ``outcome.resumed`` records which way it went (None = no resume asked).

    ``origin_kind`` (``"task"`` | ``"nudge"``): what the caller sends, for the
    chat line (:func:`task_prompt_origin`). None = guessed from the header.

    Contract parity with the native path:
    - Turn end = the `session/prompt` result (stopReason + usage land on the
      RunOutcome as `stop_reason`/`usage`).
    - The completion contract (sentinel + 4-header reflection) is evaluated by
      classify_acp() from the streamed agent text, same oracle as native.
    - Interrupt (Stufe 1 of the ladder): cancel_state.requested -> session/cancel,
      prompt resolves stopReason=cancelled -> Kind.INTERRUPTED (Fix 3).
    - `interrupt_state` (review follow-up): the serve loop's InterruptState
      is plumbed in so a cancelled turn carries WHAT interrupted it —
      kind/reason are stamped onto the outcome exactly like the native
      path's _observe_native_turn (drive_live_run logged
      "interrupted (None: None)" before). Pure bookkeeping: classification
      and abort behaviour are untouched.

    `heartbeat_fn` (Review #464 Major 7): called on every `tool_call` and
    `tool_call_update`. serve_loop wires it to the SAME liveness stamp the
    native hook's `tool_start`/`tool_heartbeat` feed — without it a long
    silent ACP tool run looks idle to the watchdog (#410/#411). ``None``
    keeps the pure-driver behaviour.

    ``on_first_activity`` (2026-10-19, "delivering is not working"):
    called ONCE when the model demonstrably works — the first
    ``agent_thought_chunk`` or ``tool_call``, the SECOND
    ``agent_message_chunk``, or (short answers) a turn that ended
    ``end_turn``/``max_tokens`` with text. A lone message chunk is not
    enough: with the model endpoint down omp retries for minutes and then
    sends its error as ONE chunk ("ECONNREFUSED: Unable to connect…", live
    task 4de17c6a) and ends the turn with stopReason ``refusal``. A session
    that opens but never produces work never fires it, and
    ``outcome.model_worked`` stays False. serve_loop wires
    FirstActivityAck.trigger here, so the task is claimed when the model
    works, not when omp accepts the prompt. Exceptions are swallowed: it must
    never kill the run.

    ``context_pct`` (G5 holder, replaces the former module global): the
    caller-owned ACPContextPct the usage_update handler stamps. serve_loop
    passes ITS holder (one per loop, reset 0.0 per pickup); ``None`` keeps
    the pure-driver behaviour (no stamping at all).
    Sessions chat view (Review #465, Mark's Option b + Folge-PR): chunks go
    ONLY to the preview channel — a SIBLING preview file the backend tailer
    broadcasts as volatile ``preview`` events (``preview_sink``); they never
    touch ``transcript_sink``. The reply text lands as one assistant line
    per text segment (spec A D7: a tool call, a thought, a plan, a card or
    the turn end closes a segment); the turn's last line carries usage +
    stopReason. Thoughts are their own thinking lines — never glued into the
    reply (F1). No stacked per-chunk bubbles, no 0/0 usage per chunk.
    ``None`` keeps the pure-driver behaviour byte-identical.

    ``media_sink(name, bytes) -> bool`` (chat package P2): stores a tool
    picture next to the transcript; the line then carries only its
    reference. ``None`` -> pictures are dropped (no reference without a
    file).
    """
    import threading

    import acp_chat_events

    mapper = acp_chat_events.ACPEventMapper()

    # Preview-flush throttle state (see on_event): last flushed snapshot
    # length, last flush time, and the newest withheld snapshot.
    _throttle = {"chars": -10**9, "at": time.monotonic(), "pending": None}

    def emit_transcript(entries: list[dict]) -> None:
        if transcript_sink is None or not entries:
            return
        try:
            transcript_sink(acp_chat_events.ACPEventMapper.dump(entries, media_writer=media_sink))
        except Exception:  # noqa: BLE001 — the chat view must never kill the run
            sys.stderr.write("[acp] transcript sink write failed\n")
        # D7: a text segment is on record now — a withheld snapshot of it
        # must never follow it into the preview channel, and the next
        # segment's first snapshot goes out at once.
        if any(acp_chat_events.is_text_line(e) for e in entries):
            _throttle["pending"] = None
            _throttle["chars"] = -10**9

    def emit_preview(entries: list[dict]) -> None:
        if preview_sink is None or not entries:
            return
        try:
            preview_sink(acp_chat_events.ACPEventMapper.dump(entries))
        except Exception:  # noqa: BLE001 — the preview must never kill the run
            sys.stderr.write("[acp] preview sink write failed\n")

    outcome = RunOutcome()
    # full_text: thoughts AND reply text in arrival order — the
    # classification input (sentinel, reflection, auth/unreachable rules),
    # byte-identical to before. reply_text: the reply only — what the chat's
    # final line may show (F1: thoughts are their own lines, never glued in).
    full_text: list[str] = []
    reply_text: list[str] = []

    _first_activity_seen = [False]
    _message_chunks = [0]

    def _first_activity() -> None:
        if _first_activity_seen[0]:
            return
        _first_activity_seen[0] = True
        outcome.model_worked = True
        if on_first_activity is None:
            return
        try:
            on_first_activity()
        except Exception:  # noqa: BLE001 — the claim must never kill the run
            sys.stderr.write("[acp] on_first_activity failed\n")

    # True while `session/load` runs: omp replays the loaded session's
    # history before it answers — history, not this turn's work.
    _replaying = [False]

    def on_event(params: dict) -> None:
        if _replaying[0]:
            return
        upd = params.get("update") or {}
        su = upd.get("sessionUpdate")
        if su in ("agent_thought_chunk", "tool_call"):
            _first_activity()
        elif su == "agent_message_chunk":
            _message_chunks[0] += 1
            if _message_chunks[0] >= 2:
                _first_activity()
        if su in ("agent_message_chunk", "agent_thought_chunk"):
            c = upd.get("content") or {}
            if c.get("type") == "text":
                full_text.append(c.get("text") or "")
                if su == "agent_message_chunk":
                    reply_text.append(c.get("text") or "")
                outcome.saw_agent_start = True
            # G4 (parity audit #521): a streaming token IS forward progress —
            # the same liveness channel the native hook's message_update feeds
            # (turn-end-hook.mjs STREAM_HEARTBEAT_MS). A long pure-reasoning
            # stretch with NO tool call used to produce zero progress records,
            # so the idle watchdog killed a producing run (watchdog_killed ->
            # ABORT_HANG -> blocker). Throttled to at most one stamp per
            # second by _stream_heartbeat.
            _stream_heartbeat()
        elif su == "tool_call":
            tool_count[0] += 1
            outcome.saw_agent_start = True
            # Review #464 Major 7: a running tool IS forward progress —
            # feed the watchdog's liveness channel the same way the native
            # hook's tool_start does, so a long silent tool call is not
            # killed as idle.
            _heartbeat()
            _refresh_live_fill()
        elif su == "tool_call_update":
            if str((upd.get("status") or "")).lower() in ("failed", "error"):
                tool_error_flags[0] = True
            _heartbeat()
            _refresh_live_fill(force=str((upd.get("status") or "")).lower()
                               in ("completed", "failed", "error"))
        elif su == "usage_update":
            # G5 (parity audit #521): omp reports the context window here —
            # size = window in tokens, used = tokens in use (same numbers the
            # chat mapper stamps onto the final assistant line). Stamp the
            # caller's holder so the existing heartbeater reports context_pct;
            # validation mirrors acp_chat_events (ints, size>0) plus the
            # poll.sh sanitize rule (0-100) — garbage never reaches the
            # backend Field(ge=0, le=100). Best-effort: never kills the run.
            size, used = upd.get("size"), upd.get("used")
            if (isinstance(size, int) and size > 0
                    and isinstance(used, int) and 0 <= used <= size):
                if context_pct is not None:
                    context_pct.set(round(used / size * 100.0, 1))        # Sessions chat stream: mapping is deliberately SEPARATE from the
        # classification bookkeeping above. Preview flushes go to their OWN
        # channel (the sibling preview file via emit_preview) — never the
        # transcript JSONL (Folge-PR zu #471: the volatile snapshots are out
        # of the permanent transcript by construction, not filtered by every
        # reader). They stay THROTTLED (Dritt-Review #471 N3): one line per
        # chunk is 0.6 MB per 200 chunks — pointless I/O for a replace-me
        # preview slot. Flush at the shared pace (acp_chat_events.
        # preview_flush_due: a segment's first snapshot at once, then at
        # most one per PREVIEW_INTERVAL_S); non-preview lines (tools, permission,
        # usage) always pass through to the transcript. The FINAL state is
        # flushed unconditionally at the end of the run so the preview never
        # rests on a stale snapshot.
        for entry in mapper.map_update(params, stream=True):
            if not acp_chat_events.is_volatile(entry):
                emit_transcript([entry])
                continue
            if entry.get("customType") == acp_chat_events.TOOL_OUTPUT_CUSTOM_TYPE:
                # Live tool output (P1): volatile like the text preview, but
                # throttled per tool call inside the mapper — not through the
                # text snapshot throttle below, whose state it would corrupt.
                emit_preview([entry])
                continue
            entry_text = entry.get("content") or ""
            if acp_chat_events.preview_flush_due(_throttle, time.monotonic()):
                _throttle["chars"] = len(entry_text)
                _throttle["at"] = time.monotonic()
                _throttle["pending"] = None
                emit_preview([entry])
            else:
                _throttle["pending"] = entry

    tool_count = [0]
    tool_error_flags = [False]

    def _heartbeat() -> None:
        if heartbeat_fn is None:
            return
        try:
            heartbeat_fn()
        except Exception:  # noqa: BLE001 — liveness must never kill the run
            pass

    # G4 stream-liveness throttle: at most one heartbeat per second (dict, not
    # a bare local — on_event must be able to rebind it across calls).
    _stream_throttle = {"at": 0.0}

    def _stream_heartbeat() -> None:
        now = time.monotonic()
        if now - _stream_throttle["at"] < 1.0:
            return
        _stream_throttle["at"] = now
        _heartbeat()

    # Live context fill (30.10.2026): omp 18.10.1 sends usage_update only at
    # agent_end — ONCE per prompt turn. A task turn runs for tens of minutes
    # and many model calls, so the holder sat on serve_loop's 0.0 reset the
    # whole run (live: agent page 0 %, omp's own file 38 %). Every tool event
    # follows a finished model call whose usage omp has just written to its
    # own session file; read that call's prompt size and stamp used/window
    # into the SAME holder. Window = the one MC rendered into omp's
    # models.yml (the window omp itself divides by; no usage_update arrives
    # before the turn ends). Throttled (a tool burst is one read) — except a
    # FINISHED tool, which always reads: omp may flush the assistant line a
    # moment after the tool_call event, so the start alone can read the
    # previous call (review finding). Best-effort, never kills the run; the
    # usage_update at turn end still has the last word.
    _fill = {"at": -1e9}

    def _refresh_live_fill(force: bool = False) -> None:
        if context_pct is None or not outcome.session_id:
            return
        now = time.monotonic()
        if not force and now - _fill["at"] < 2.0:
            return
        _fill["at"] = now
        try:
            folder = acp_chat_events.session_dir(cwd=cwd)
            used = acp_chat_events.omp_prompt_tokens(
                acp_chat_events.omp_own_session_file(folder, outcome.session_id))
            window = acp_chat_events.configured_context_window()
            if used is None or not window:
                return
            context_pct.set(round(min(used, window) / window * 100.0, 1))
        except Exception:  # noqa: BLE001 — a display figure never kills the run
            pass

    def make_client() -> "acp_client.ACPClient":
        if client_factory is not None:
            return client_factory()
        return acp_client.ACPClient(cwd=cwd)

    client = make_client()
    cancel = cancel_state or ACPCancelState()
    saw_session = False
    prompt_result = None
    try:
        client.on_event(on_event)
        client.on_permission(lambda params: _acp_permission_decision_transcribed(
            params, mapper=mapper, emit=emit_transcript,
            policy=permission_policy, task_id=task_id, ask_fn=ask_fn,
        ))
        client._ensure_process()
        # An injected client (tests, reuse) may carry a pre-built _proc whose
        # reader threads were never started — _ensure_process only starts them
        # when it spawns the process itself. Idempotent on the real path.
        if client._reader is None or not client._reader.is_alive():
            import threading as _th
            client._reader = _th.Thread(target=client._read_loop, name="acp-reader", daemon=True)
            client._reader.start()

        sid: Optional[str] = None
        if resume_session_id:
            # Muted from before the handshake: the fake/real server may start
            # replaying as soon as the load request lands.
            _replaying[0] = True
        try:
            client.initialize()
            if resume_session_id:
                try:
                    client.load_session(resume_session_id, cwd)
                    sid = resume_session_id
                    outcome.resumed = True
                except Exception as e:  # noqa: BLE001 — any failed load falls back
                    outcome.resumed = False
                    outcome.resume_error = str(e)
                    sys.stderr.write(
                        f"[acp] session {resume_session_id[:8]} could not be resumed "
                        f"({e}) -> fresh session with the full prompt\n"
                    )
                    if fresh_prompt:
                        prompt = fresh_prompt
                        origin_kind = "task"
        finally:
            _replaying[0] = False
        if sid is None:
            sid = client.new_session(cwd)
        outcome.session_id = sid
        # Review #465 low 5: the REAL sessionId flows into the transcript
        # sink — the file name (and the session header) carry it, so the
        # chat view's session rollover works per actual session.
        mapper.set_session_id(sid)
        if on_session_id is not None:
            try:
                on_session_id(sid)
            except Exception:  # noqa: BLE001 — sink bookkeeping never kills the run
                pass
        # The user turn line goes to the transcript only AFTER the session id
        # is known: emitting it earlier created a stub-named file
        # ("acp-session") holding exactly one line, and the chat view's
        # session rollover split the turn across two files.
        # Every prompt of a task run is written by MC (dispatch or nudge),
        # never typed by the operator — the chat must not show it as theirs.
        _origin = task_prompt_origin(prompt, origin_kind)
        emit_transcript(mapper.map_user_prompt(
            prompt,
            origin=_origin["kind"],
            task_id=task_id,
            title=_origin.get("title"),
            redispatch=bool(_origin.get("redispatch")),
        ))
        saw_session = True
        outcome.saw_session = True
        if model:
            # Never pin a model the session does not offer (acp_model): a
            # stale selector would end the attempt with "Unknown ACP model"
            # before the first token.
            import acp_model as _acp_model_mod  # noqa: PLC0415 — sibling script

            offered_opts = (getattr(client, "last_session_result", None) or {}).get("configOptions")
            pinned, replaced = _acp_model_mod.choose_model(model, offered_opts)
            client.set_config_option(sid, "model", pinned)
            if replaced:
                emit_transcript(mapper.map_chat_notice(
                    _acp_model_mod.MODEL_FALLBACK_CODE,
                    f"Previously chosen model {_acp_model_mod.display_name(replaced)} "
                    f"is not available anymore — using "
                    f"{_acp_model_mod.display_name(pinned)}.",
                    {"previous": _acp_model_mod.display_name(replaced),
                     "current": _acp_model_mod.display_name(pinned)},
                ))
                sys.stderr.write(
                    f"[acp] model {replaced!r} not offered -> pinned {pinned!r}\n"
                )
            model = pinned
        sys.stderr.write(
            f"[acp] session {sid[:8]} {'resumed' if outcome.resumed else 'started'} "
            f"(model={model or 'omp-default'}, "
            f"policy={permission_policy}, cwd={cwd}, task={task_id[:8] if task_id else '-'})\n"
        )
        _t_prompt = time.monotonic()

        # Ladder Stufe 1, pre-prompt: an abort already requested before the turn
        # starts must not run the prompt at all — cancel immediately and let the
        # pending prompt resolve as cancelled.
        if cancel.requested:
            try:
                client.cancel(sid)
            except Exception:  # noqa: BLE001 — cancel is best-effort
                pass

        # Watcher: ladder Stufe 1 — flip to session/cancel when requested.

        stop_watcher = threading.Event()

        def watch_cancel() -> None:
            while not stop_watcher.wait(cancel_poll_interval):
                if cancel.requested:
                    try:
                        client.cancel(sid)
                    except Exception:  # noqa: BLE001 — cancel is best-effort
                        pass
                    return  # one cancel per run; further steps are the caller's

        watcher = threading.Thread(target=watch_cancel, name="acp-cancel", daemon=True)
        watcher.start()
        # P1: a quiet command after an output burst still gets its newest
        # snapshot onto the phone (ToolOutputPump docstring). Only with a
        # preview channel — the pure driver path stays thread-free.
        pump = (
            acp_chat_events.ToolOutputPump(mapper, emit_preview).start()
            if preview_sink is not None else None
        )
        try:
            prompt_result = client.prompt(sid, acp_context_prefix(cwd) + prompt,
                                          timeout=float(max_time) + 120.0)
        finally:
            stop_watcher.set()
            watcher.join(timeout=2)
            if pump is not None:
                pump.stop()
        sys.stderr.write(
            f"[acp] session {sid[:8]} turn end: stopReason="
            f"{getattr(prompt_result, 'stopReason', '?')!r} after "
            f"{time.monotonic() - _t_prompt:.1f}s, text={len(''.join(full_text))} chars, "
            f"tools={tool_count[0]}\n"
        )
    except acp_client.ACPError as e:
        sys.stderr.write(f"[acp] ACPError: {e}\n")
        outcome.error_message = str(e)
        # The task's chat showed only the prompt and "ready" — the reason
        # the agent never started lived in a pane nobody sees (19.10.2026).
        if saw_session:
            emit_transcript(mapper.map_chat_error("rpc_error", str(e)))
    except Exception as e:  # noqa: BLE001 — a launch failure must classify, not crash the loop
        outcome.error_message = f"{type(e).__name__}: {e}"
        if saw_session:
            emit_transcript(mapper.map_chat_error("rpc_error", outcome.error_message))
    finally:
        client.close()

    # Throttle tail: the LAST preview state must always reach the sink so
    # the chat's preview slot never rests on a stale snapshot (or on none).
    if _throttle["pending"] is not None:
        emit_preview([_throttle["pending"]])
        _throttle["pending"] = None

    outcome.saw_session = saw_session or outcome.saw_session
    outcome.tool_calls = tool_count[0]
    outcome.last_turn_had_tool_error = tool_error_flags[0]
    outcome.final_text = "".join(full_text)
    if prompt_result is not None:
        outcome.final_stop_reason = prompt_result.stopReason
        outcome.usage = prompt_result.usage
        outcome.saw_agent_end = True
        # A short, normally ended answer (one chunk) is work too — an omp
        # error ends "refusal", a cancel "cancelled", neither counts.
        if (
            (prompt_result.stopReason or "") in ("end_turn", "max_tokens")
            and outcome.final_text.strip()
        ):
            _first_activity()
        # The turn's LAST assistant line: the reply text not written as a
        # segment yet + usage stamped here (never 0/0 per chunk) + the real
        # sessionId (Review #465 mid 3/5). Reply text only (F1): the
        # thoughts already are their own thinking lines.
        mapper.set_prompt_usage(prompt_result.usage)
        # The backend's turn-ended probe reads message.stopReason; ACP's
        # end_turn is omp's stop. Anything else stays non-terminal — the
        # probe stays conservative (working/idle by mtime only).
        emit_transcript(mapper.map_final_assistant_message(
            "".join(reply_text),
            stop_reason="stop" if outcome.final_stop_reason == "end_turn" else "",
        ))
    elif saw_session:
        # No prompt result (error/abort): the open thought and text segment
        # still land (N11). The error card above already flushed them in the
        # usual case; this is the net for any other way out.
        emit_transcript(mapper.flush_on_abort())

    # Ladder step 1 bookkeeping (review follow-up): when the control channel
    # fired and the turn ended cancelled, carry WHAT interrupted it on the
    # outcome — same stamp as the native path's _observe_native_turn, so
    # drive_live_run logs "interrupted (hard: run_control=stopped ...)"
    # instead of "interrupted (None: None)". Pure bookkeeping: the
    # classification (Kind.INTERRUPTED) and the abort behaviour are decided
    # elsewhere and stay untouched.
    if (
        interrupt_state is not None
        and interrupt_state.fired()
        and (outcome.final_stop_reason or "").strip().lower() == "cancelled"
    ):
        outcome.interrupted = True
        outcome.interrupt_kind = interrupt_state.kind
        outcome.interrupt_reason = interrupt_state.reason
    return outcome


def classify_acp(outcome: RunOutcome) -> Classification:
    """Classify an ACP-path RunOutcome — same terminal Kinds as the native path.

    Key mapping from the ACP stopReason (verified against the golden fixtures):
    - `cancelled`  -> Kind.INTERRUPTED (Fix 3: operator cancel is a decision,
                      never an error, never silently retried).
    - `end_turn`   -> the completion contract (sentinel + reflection), like the
                      native stopReason=stop branch.
    - `error`/`max_tokens`/others -> the matching abort family.
    """
    o = outcome
    sr = (o.final_stop_reason or "").strip().lower()

    if sr == "cancelled":
        return Classification(
            Kind.INTERRUPTED,
            retryable=False,
            reason="interrupted",
            detail="Run was aborted via session/cancel (abort ladder step 1) "
                   "— decided by the operator/ops, no retry.",
        )

    if not o.saw_session:
        return Classification(
            Kind.LAUNCH_PREFLIGHT,
            retryable=False,
            reason="launch_preflight",
            detail=f"omp acp Launch/Handshake-Fehler (keine session): "
                   f"{(o.error_message or '').strip()[:200]}",
        )

    # The model's endpoint went away (task 43788774, 19.10.2026). omp ends
    # such a turn "refusal" — its pattern refus(al|ed) matches
    # "ECONNREFUSED" — or "end_turn" with its retry-budget line as the last
    # text, or the prompt fails with "Internal error: Connection error.";
    # ACP never says "error" here. Not a refusal, not a missing sentinel,
    # not an omp crash: a transient model loss (retryable, never a
    # continue-nudge).
    unreachable = model_unreachable_text(o)
    if unreachable is not None:
        return Classification(
            Kind.ABORT_TRANSIENT_API,
            retryable=True,
            reason="model_unreachable",
            detail=f"Modell nicht erreichbar (stopReason={sr or '-'!r}): {unreachable}",
        )

    if not o.saw_agent_end:
        return Classification(
            Kind.ABORT_CRASH,
            retryable=True,
            reason="crash",
            detail=f"ACP-Stream endete ohne Turn-Ergebnis (Crash/Timeout): "
                   f"{(o.error_message or '').strip()[:200]}",
        )

    if sr == "error":
        blob = f"{o.error_message or ''} {o.final_text or ''}"
        if TRANSIENT_ERROR_RE.search(blob):
            return Classification(
                Kind.ABORT_TRANSIENT_API,
                retryable=True,
                reason="transient_api_error",
                detail=f"Transienter API/Netzwerk-Fehler: {(o.error_message or '').strip()[:200]}",
            )
        return Classification(
            Kind.ABORT_ERROR,
            retryable=True,
            reason="model_error",
            detail=f"Modell/Provider-Fehler (stopReason=error): {(o.error_message or '').strip()[:200]}",
        )

    if sr == "max_tokens":
        # The OUTPUT cap, not wall time (live 27./28.10.2026: three 32k-token
        # turns of pure thinking, then omp's "recovery cap reached"). The
        # session is intact — continue it with a targeted nudge before any
        # fresh retry (CONTINUEABLE_KINDS + RETRYABLE_KINDS).
        return Classification(
            Kind.ABORT_OUTPUT_CAP,
            retryable=True,
            reason="output_cap",
            detail="Turn hit the output token limit (stopReason='max_tokens') "
                   "before writing anything — incomplete.",
        )
    if sr == "maxtime":
        return Classification(
            Kind.ABORT_MAXTIME,
            retryable=True,
            reason="maxtime_cutoff",
            detail=f"Lauf an Token/Zeitlimit geschnitten (stopReason={sr!r}) — unvollstaendig.",
        )

    # Provider/auth failure delivered as the assistant TEXT with a clean
    # end_turn (verified 09.09.2026: omp acp answers a 401 from the provider
    # with the error string as the only chunk, stopReason=end_turn). That is a
    # model error, not a missing sentinel — nudging the same session twice
    # only repeats the 401.
    if PROVIDER_AUTH_ERROR_RE.search(o.final_text or "") and not sentinel_present(o.final_text):
        return Classification(
            Kind.ABORT_ERROR,
            retryable=False,
            reason="model_error",
            detail=f"Provider/Auth-Fehler im Turn-Text: {(o.final_text or '').strip()[:200]}",
        )
    # end_turn (and any other settled reason) -> completion contract, §3.4.
    o.sentinel_ok = sentinel_present(o.final_text)
    o.reflection_block = extract_reflection(o.final_text)
    o.reflection_valid = validate_reflection(o.reflection_block)
    if not o.sentinel_ok:
        return Classification(
            Kind.SILENT_ABORT_NO_SENTINEL,
            retryable=False,
            reason="silent_abort_no_sentinel",
            detail="ACP turn ended (stopReason=%r) without a TASK_COMPLETE sentinel "
                   "as the last line — please check/continue." % sr,
        )
    if not o.reflection_valid:
        return Classification(
            Kind.MALFORMED_REFLECTION,
            retryable=False,
            reason="malformed_reflection",
            detail="Sentinel present, but 4-field reflection missing/<80 characters — "
                   "mc finish would be rejected.",
        )
    if o.last_turn_had_tool_error:
        return Classification(
            Kind.TRAILING_TOOL_ERROR,
            retryable=False,
            reason="trailing_tool_error",
            detail="Final round reported a tool error despite end_turn+sentinel — please check.",
        )
    return Classification(
        Kind.FINISH,
        retryable=False,
        reason="finish",
        detail="Genuiner Abschluss: end_turn + Sentinel + gueltige Reflexion.",
    )


# PR #492 interplay: whether run_acp_once accepts `interrupt_state` is a
# property of the SIGNATURE, evaluated once at import time. The forwarding
# below must key off this flag, NOT off the value being None — serve_loop
# always passes a live InterruptState, so a value check would forward an
# unknown kwarg on a pre-#492 base and kill every ACP turn with a TypeError.
_RUN_ACP_ACCEPTS_INTERRUPT_STATE = (
    "interrupt_state" in inspect.signature(run_acp_once).parameters
)


def _require_prepared_acp_workspace(cwd: str) -> None:
    """Guardrail (G8, docs/dispatch-path-parity.md): refuse an ACP turn whose
    `cwd` points at a directory that does not exist at all, instead of
    silently starting the model in a missing or mistranslated path.

    Incident 2026-09-13: the ACP branch dropped the backend-prepared
    workspace on the floor and fell back to `os.getcwd()` (`/home/agent`,
    unprepared). The model bootstrapped its own `gh repo clone
    mission-control`, which resolved the short repo name against the logged
    in `gh` account (the operator's personal account) instead of `argyelan-ai` — two PRs landed on
    the wrong GitHub org and had to be ported by hand.

    This guard is NOT what fixed that incident. `os.getcwd()` == `/home/agent`
    EXISTS — this guard would have let it through unchanged. The actual fix
    is the `cwd` threading at the call sites above (serve_loop ->
    _make_acp_run_factory), which now passes the backend-prepared workspace
    instead of falling back at all. This guard is a narrower, complementary
    check for a DIFFERENT failure class: `cwd` resolving to a path that is
    missing outright (the prepare step failed, or the host->container path
    translation produced a dead path). `cwd` existing on disk is a cheap,
    no-false-positive signal that SOME preparation ran (ad-hoc tasks fall
    back to the always-present `/workspace` mount root, never to a missing
    path) — but presence alone doesn't prove the RIGHT preparation ran, only
    that some directory is there. A missing directory means the preparation
    step itself failed or the host->container path translation is wrong,
    either way not something to paper over by quietly proceeding.
    """
    if not os.path.isdir(cwd):
        raise RuntimeError(
            f"ACP-Workspace nicht vorbereitet: '{cwd}' existiert nicht im "
            "Container. Dispatch/Bridge-Workspace-Vorbereitung ist "
            "fehlgeschlagen oder der Host-Pfad wurde falsch uebersetzt — "
            "Turn abgebrochen statt stillem Fallback auf einen "
            "unvorbereiteten Ordner."
        )


def _make_acp_run_factory(
    *,
    model: Optional[str],
    max_time: int,
    permission_policy: str,
    task_id: str,
    cwd: Optional[str] = None,
    interrupt_state: Optional[InterruptState] = None,
    context_pct: Optional[ACPContextPct] = None,
    cancel_state: Optional[ACPCancelState] = None,
    heartbeat_fn: Optional[Callable[[], None]] = None,
    on_first_activity: Optional[Callable[[], None]] = None,
) -> Callable[..., RunOutcome]:
    """Bind serve_loop env config into one run_acp_once(prompt) callable.

    Review #465 Blocker 1 (Mandatory-Test target): the transcript sink MUST
    survive a second call. The old sink read `sink_obj.session_id`, a
    property the ChatEventSink class never had (`_session_id` only) — the
    second `sink()` raised AttributeError, `emit_transcript` swallowed it,
    and the chat view stalled after the first line. The sink object is now
    created ONCE per run and reused; its file name carries the REAL ACP
    sessionId via ``mapper.set_session_id`` (flowing through
    ``run_acp_once``'s on-session hook), not the "acp-session" stub.

    ``cancel_state``/``heartbeat_fn`` (2026-09-10, Production-Verdrahtung):
    the factory previously created its OWN ACPCancelState, so serve_loop's
    heartbeat control channel (``_acp_control_sink``) could never flip the
    cancel flag and tool heartbeats went nowhere — the factory was called
    only from a test while serve_loop called run_acp_once bare. serve_loop
    now passes ITS cancel state (ladder Stufe 1: Stop-Knopf) and its tool
    heartbeat (Review #464 Major 7) through here; ``None`` keeps the old
    private-state behaviour (tests, replay).

    ``interrupt_state`` (PR #492 interplay): forwarded to run_acp_once so a
    cancelled turn carries WHAT interrupted it (kind/reason stamp). WITHOUT
    this the merge of #492 would silently drop the stamp for the ACP path —
    both PRs green in isolation, the combination loses the stamp. The keyword
    is forwarded only when run_acp_once's SIGNATURE has the parameter
    (module flag _RUN_ACP_ACCEPTS_INTERRUPT_STATE, evaluated at import) AND
    a state was passed — a value-only check would forward an unknown kwarg
    on a pre-#492 base and kill every ACP turn with a TypeError. After #492
    merges (merge order: #492 first), the flag is True and the pass-through
    is unconditional.

    ``cwd`` (G8, docs/dispatch-path-parity.md): serve_loop's per-task,
    backend-prepared, host-to-container translated workspace directory —
    the SAME value the native branch passes to ``run_native_turn``. Falls
    back to ``OMP_ACP_CWD``/``os.getcwd()`` only when no value is given
    (tests, replay) so old callers keep working unchanged.
    """
    import acp_chat_events

    cancel_state = cancel_state or ACPCancelState()
    cwd = cwd or os.environ.get("OMP_ACP_CWD") or _acp_cwd_default()

    # One transcript sink per ACP session for the life of this factory (one
    # task run): a continue that RESUMES a session (``resume_session_id``)
    # keeps writing into the same file instead of opening a second one for
    # the same session id — the chat view's rollover would split the run.
    sinks_by_session: dict = {}
    psinks_by_session: dict = {}

    def run(
        prompt: str,
        origin_kind: Optional[str] = None,
        resume_session_id: Optional[str] = None,
        fresh_prompt: Optional[str] = None,
    ) -> RunOutcome:
        # Sessions chat view: one JSONL transcript per ACP session, written
        # where the backend's omp chat adapter reads. A sink that resolves
        # to None (no PI_CODING_AGENT_DIR — e.g. local replay) degrades to
        # no-op inside the sink. Created lazily on first write, then REUSED
        # (one file per ACP session — recreating per batch would spawn one
        # file per event).
        holder: dict = {"session_id": "acp-session"}
        # Each run is a turn: a resumed session's preview file holds this
        # turn only (its first snapshot replaces the file), so a task with
        # many continues does not grow it (see PreviewEventSink.begin_turn).
        for psink_obj in psinks_by_session.values():
            psink_obj.begin_turn()

        def on_session_id(session_id: str) -> None:
            holder["session_id"] = session_id

        def sink_obj_for_session() -> "acp_chat_events.ChatEventSink":
            sink_obj = sinks_by_session.get(holder["session_id"])
            if sink_obj is None:
                directory = acp_chat_events.session_dir(cwd=cwd)
                sink_obj = acp_chat_events.ChatEventSink(
                    directory, holder["session_id"], task_id=task_id
                )
                sinks_by_session[holder["session_id"]] = sink_obj
            return sink_obj

        def sink(lines: list[str]) -> None:
            sink_obj_for_session().write(lines)

        def media_sink(name: str, data: bytes) -> bool:
            # P2: the picture goes next to the SAME transcript file the line
            # lands in (dump writes media first, then the line).
            return sink_obj_for_session().write_media(name, data)

        def preview_sink(lines: list[str]) -> None:
            # Vorschau-Kanal (Folge-PR zu #471): the volatile snapshots go to
            # the SIBLING preview file — same reuse discipline as the
            # transcript sink (one file per session, lazy creation, no-op
            # when the directory is unavailable).
            psink_obj = psinks_by_session.get(holder["session_id"])
            if psink_obj is None:
                directory = acp_chat_events.session_dir(cwd=cwd)
                psink_obj = acp_chat_events.PreviewEventSink(
                    directory, holder["session_id"]
                )
                psinks_by_session[holder["session_id"]] = psink_obj
            psink_obj.write(lines)

        return run_acp_once(
            prompt,
            cwd=cwd,
            model=model,
            max_time=max_time,
            permission_policy=permission_policy,
            task_id=task_id,
            cancel_state=cancel_state,
            heartbeat_fn=heartbeat_fn,
            on_first_activity=on_first_activity,
            transcript_sink=sink,
            preview_sink=preview_sink,
            on_session_id=on_session_id,
            media_sink=media_sink,
            context_pct=context_pct,
            origin_kind=origin_kind,
            **(
                {"resume_session_id": resume_session_id, "fresh_prompt": fresh_prompt}
                if resume_session_id else {}
            ),
            **(
                {"interrupt_state": interrupt_state}
                if interrupt_state is not None and _RUN_ACP_ACCEPTS_INTERRUPT_STATE
                else {}
            ),
        )

    return run



def _acp_cwd_default() -> str:
    return os.getcwd()


# ---------------------------------------------------------------------------
# CLI entrypoint
# ---------------------------------------------------------------------------


def main(argv: Optional[list[str]] = None) -> int:
    if argv is None:
        argv = sys.argv[1:]
    if argv and argv[0] == "--serve":
        return serve_loop(
            poll_interval=float(os.environ.get("OMP_POLL_INTERVAL", "5")),
        )
    return _main_replay(argv)


def _main_replay(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="omp-bridge: replay an omp json stream through the MC lifecycle.")
    ap.add_argument("stream", nargs="?", help="path to an NDJSON stream (default: stdin)")
    ap.add_argument("--task-id", default="TASK")
    ap.add_argument("--require-review", action="store_true", default=True,
                    help="board requires review before done (default on, MC-Dev board)")
    ap.add_argument("--no-require-review", dest="require_review", action="store_false")
    ap.add_argument("--retries", type=int, default=0,
                    help="retries left for retryable aborts (0 = terminal decision)")
    ap.add_argument("--json", action="store_true", help="emit a machine-readable decision line")
    args = ap.parse_args(argv)

    fh: TextIO
    if args.stream and args.stream != "-":
        fh = open(args.stream, "r", encoding="utf-8", errors="replace")
    else:
        fh = sys.stdin

    lifecycle = LoggingLifecycle()
    try:
        action = drive_run(
            fh, lifecycle,
            task_id=args.task_id,
            board_requires_review=args.require_review,
            retries_left=args.retries,
        )
    finally:
        if fh is not sys.stdin:
            fh.close()

    cls = action.classification
    if args.json:
        print(json.dumps({
            "action": action.action,
            "kind": cls.kind.value if cls else None,
            "reason": cls.reason if cls else None,
            "review": action.review,
            "blocker_type": action.blocker_type,
            "detail": cls.detail if cls else None,
        }))
    else:
        print(f"\n==> DECISION: {action.action.upper()}"
              f"  (kind={cls.kind.value}, reason={cls.reason})")
        if action.action == "blocker":
            print(f"    blocker_type={action.blocker_type}")
    # exit 0 always: the decision is in the output, not the exit code.
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
