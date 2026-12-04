#!/usr/bin/env python3
"""context_detect.py — harness-aware context%-scraper (Python twin of
docker/mc-agent-base/lib/context-detect.sh).

CTX-01 follow-up part 2 (2026-08-10): the bash fix in poll.sh only covers the
containerized/host agents that run docker/shared/poll.sh (Claude, Kimi,
openclaude/Shakespeare). Hermes (scripts/hermes-bridge.py), Grok
(scripts/grok-bridge.py) and omp/Sparky (docker/omp-bridge/bridge.py) each
have their own Python heartbeat loop, which so far did not scrape any
context percentage at all (only `{"status": ...}` or an empty body) — not
a wrong pattern, but NO scraping AT ALL.

This module mirrors EXACTLY the same regex patterns as the bash lib (see
there for the full format documentation and the live evidence). The
equivalence is proven by backend/tests/test_context_detect_equivalence.py:
the same fixtures run through BOTH implementations and must yield
identical results — otherwise they drift apart over time.

Like the lib/*.sh files, this file is a HAND-MAINTAINED duplicate:
scripts/context_detect.py (for hermes-bridge.py + grok-bridge.py, which run
straight from the checkout) and docker/omp-bridge/context_detect.py (for the
omp-bridge Docker image build, which copies only individual files, not
the whole scripts/ folder) MUST stay byte-identical — checked by the
analogue of backend/tests/test_adapter_tck.py::test_lib_copies_byte_identical
in test_context_detect_equivalence.py.

scrape_context_pct(text, harness=None) -> Optional[int]
    Returns the context percentage 0-100, or None if no pattern
    matches OR the value is outside 0-100. NEVER guess 0 if only the
    detection fails (e.g. `ctx --` = freshly started session without a
    value) — None means "omit the context_pct field" to the caller,
    just like in the bash variant.

Supported formats (mirror of the bash lib, as of 2026-09-10):
    claude  `ctx: NN` / `ctx NN` / `ctx:███░░░ NN%` (Balken, claude-cli >= 2.1.2xx)
    kimi    `context: NN%`
    omp     `◫ 8.3%/262K` (openclaude, Prozent vor `/`) oder `▶────NN%────┃──500K─` (TUI 18.x)
    hermes  `[█░░░░░░░░░] NN%`
    fraction `21.3K/262.1K` — denominator MUST carry a K/M suffix (a bare `5/5` is chat text)
All callers scrape `tmux capture-pane -p` WITHOUT `-e`: ANSI sequences
contain digits and would break every bar pattern — a `-e` at a single
call site silently turns off the context value fleet-wide.
"""
from __future__ import annotations

import re
from typing import Optional

# claude-cli >= 2.1.2xx renders a bar between label and number:
# `ctx:███░░░░░░░ 35%`. The gap is limited to BAR GLYPHS + whitespace (review
# #487: an "anything but digits" gap let prose win — `ctx:---   disk 0%`
# scraped as 0, `│ ctx:--- │ cpu 87%` as 87). `ctx:---` never matches:
# `-` is not a bar glyph. The old `ctx: 35` form stays supported. Gap is
# `[ \t]`, never `\s`: `\s` includes `\n` and lets a percent on the NEXT
# line win (review #487 round 2, 160 fuzz cases) — bash greps line by line.
_CLAUDE_BAR_RE = re.compile(r"ctx[: ]*[█▓▒░■□ \t]*([0-9]+)%")
_CLAUDE_RE = re.compile(r"ctx[: ]*([0-9]+)")
_KIMI_RE = re.compile(r"context: ([0-9]+)%")
_OPENCLAUDE_RE = re.compile(r"([0-9]+)(?:\.[0-9]+)?%/")
# omp native TUI statusline (18.x): `▶────10%────┃─────500K─` — percent
# inside the bar after the ▶ marker, no slash anywhere.
_OMP_BAR_RE = re.compile(r"▶[─━┄┈ \t]*([0-9]+)%")
_HERMES_BAR_RE = re.compile(r"\]\s*([0-9]+)(?:\.[0-9]+)?%")
# USED/TOTAL fraction — the TOTAL must carry a K/M suffix (`21.3K/262.1K`,
# `8.3%/262K`): a bare `5/5` in chat text ("CI 5/5 gruen") is NOT a context
# fraction and used to scrape as 100% (live incident 10.09.2026).
_FRACTION_RE = re.compile(
    r"([0-9]+(?:\.[0-9]+)?[KkMm]?)/([0-9]+(?:\.[0-9]+)?[KkMm])"
)


def _resolve_suffix(value: str) -> float:
    """`21.3K` -> 21300.0, `262.1M` -> 262100000.0, `45` -> 45.0."""
    suffix = value[-1]
    if suffix in "Kk":
        return float(value[:-1]) * 1_000
    if suffix in "Mm":
        return float(value[:-1]) * 1_000_000
    return float(value)


def _ctx_claude(text: str) -> Optional[str]:
    """`ctx:███░ NN%` (Balken, claude-cli >= 2.1.2xx) oder `ctx: NN` / `ctx NN`
    — letztes Vorkommen (mirrors bash `tail -1`)."""
    matches = _CLAUDE_BAR_RE.findall(text)
    if matches:
        return matches[-1]
    matches = _CLAUDE_RE.findall(text)
    return matches[-1] if matches else None


def _ctx_omp_bar(text: str) -> Optional[str]:
    """`▶────NN%────` (omp native TUI 18.x) — letztes Vorkommen."""
    matches = _OMP_BAR_RE.findall(text)
    return matches[-1] if matches else None


def _ctx_kimi(text: str) -> Optional[str]:
    """`context: NN%` (kimi-code Statuszeile)."""
    matches = _KIMI_RE.findall(text)
    return matches[-1] if matches else None


def _ctx_openclaude(text: str) -> Optional[str]:
    """Prozent direkt vor `/` (omp/Sparky: `◫ 8.3%/262K`) — erstes Vorkommen."""
    m = _OPENCLAUDE_RE.search(text)
    return m.group(1) if m else None


def _ctx_hermes_bar(text: str) -> Optional[str]:
    """Percentage directly after `]` (Hermes bar: `[█░░░░░░░░░] 8%`).

    `[░░░░░░░░░░] --` (no value) deliberately does not match — the regex
    requires digits before the `%`.
    """
    m = _HERMES_BAR_RE.search(text)
    return m.group(1) if m else None


def _ctx_fraction(text: str) -> Optional[str]:
    """Fraction form `USED/TOTAL` with optional K/M suffix, percentage COMPUTED."""
    m = _FRACTION_RE.search(text)
    if not m:
        return None
    used = _resolve_suffix(m.group(1))
    total = _resolve_suffix(m.group(2))
    if total <= 0:
        return None
    pct = used / total * 100
    return str(int(pct + 0.5))


def scrape_context_pct(text: Optional[str], harness: Optional[str] = None) -> Optional[int]:
    """See the file header. `harness` is one of "claude"/"kimi"/"openclaude"
    or None (unknown/not baked in) — then the full fallback over all
    patterns is tried right away."""
    if not text:
        return None

    pct: Optional[str] = None
    if harness == "claude":
        pct = _ctx_claude(text)
    elif harness == "kimi":
        pct = _ctx_kimi(text)
    elif harness == "openclaude":
        pct = _ctx_openclaude(text)

    if pct is None:
        pct = _ctx_claude(text)
    if pct is None:
        pct = _ctx_kimi(text)
    if pct is None:
        pct = _ctx_openclaude(text)
    if pct is None:
        pct = _ctx_omp_bar(text)
    if pct is None:
        pct = _ctx_hermes_bar(text)
    if pct is None:
        pct = _ctx_fraction(text)

    if pct is None:
        return None
    try:
        val = int(pct)
    except ValueError:
        return None
    if val < 0 or val > 100:
        return None
    return val
