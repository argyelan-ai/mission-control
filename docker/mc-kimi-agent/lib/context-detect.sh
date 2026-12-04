# context-detect.sh — harness-aware context% scraper for poll.sh heartbeat().
#
# CTX-01 follow-up (2026-08-09, bug reported by the operator): heartbeat() only looked for
# Claude's `ctx: NN` format in the pane — for all other harnesses (Hermes,
# omp/openclaude, Kimi) the context bar in the UI stayed at 0%
# permanently, because the word "ctx" does not appear in their status lines at
# all. Confirmed live in the DB: Hermes/omp/Grok/Kimi/openclaude agents 0%,
# while Claude agents reported correct values.
#
# This file is SEPARATE (not in ui-detect.sh) because it must be tested independently of
# the runtime UI detection (bug 14, bracketed paste) — both read
# the same pane text but answer different questions.
#
# scrape_context_pct TEXT — extracts the context percentage from TEXT
# (typically a tmux pane_title or a capture-pane tail). Picks the
# pattern via PANE_UI_OVERRIDE (baked into the image, see ui-detect.sh) — if the
# harness is unknown/empty or the harness's own pattern finds nothing,
# ALL patterns are tried in turn (fallback).
#
# IMPORTANT: prints NOTHING (empty string) when there is no match — NEVER guess
# "0". heartbeat() treats an empty return value as "not reported this time",
# and the backend then keeps the last known value. If "0" were returned
# instead, a freshly started session without a status line (`ctx --`) would
# wrongly be reported as "0% context used".
#
# Supported formats (with example status line):
#   claude:      `ctx: NN` / `ctx NN` / `ctx:███░░░ NN%` (bar, claude-cli >= 2.1.2xx)
#                ✻ ctx 12%   |   ctx:███░░░░░░░ 35%           (pane_title/tail)
#   omp TUI:     `▶────NN%────┃─────500K─` (native TUI 18.x, percent inside the bar)
#                π  > ◒ MC model > 📁 /workspace ▶────10%────┃─────500K─
#   kimi:        `context: NN%`
#                context: 8% (21.3K/262.1K)                    (tail, see ui-detect.sh)
#   openclaude:  percent DIRECTLY before a `/` (fraction display without spaces)
#                ◫ 8.3%/262K                                   (omp status line)
#   hermes:      percent DIRECTLY after a closing bracket `]` (bar)
#                [█░░░░░░░░░] 8%                                (Hermes status line)
#   fraction:    `21.3K/262.1K` without its own % display → percent COMPUTED
#                21.3K/262.1K                                   (Hermes fallback)
#                The denominator MUST carry a K/M suffix — a bare `5/5` is chat text.
#
# All callers scrape `tmux capture-pane -p` WITHOUT `-e`: ANSI sequences
# contain digits and would break every bar pattern — an `-e` at
# one call site silently disables the context value fleet-wide.
#
# `ctx --` / `[░░░░░░░░░░] --` (no value, e.g. a freshly started session)
# DELIBERATELY matches no pattern — no match means "no value", not "0".

# _ctx_claude TEXT — `ctx: NN` / `ctx NN`, optionally followed by `%`.
_ctx_claude() {
    # claude-cli >= 2.1.2xx: `ctx:███░░░░░░░ 35%` (bar before the number);
    # the old form `ctx: 35` stays. `ctx:---` (no value) does not match.
    local bar
    # The gap is ONLY bar glyphs + whitespace (review #487: 'anything but digits'
    # let prose win: ctx:---   disk 0% -> 0). LC_ALL=C.UTF-8, NOT C:
    # under C, BusyBox/musl (runtime = node:alpine, no GNU grep) splits the
    # multibyte glyphs into bytes and then matches ANY character from the same
    # byte set (U+2212 MINUS, U+2014 EM DASH …) — review #487, BMP sweep.
    bar=$(echo "$1" | LC_ALL=C.UTF-8 grep -oE 'ctx[: ]*[█▓▒░■□[:space:]]*[0-9]+%' | LC_ALL=C.UTF-8 grep -oE '[0-9]+%' | tr -d '%' | tail -1)
    if [ -n "$bar" ]; then
        echo "$bar"
        return 0
    fi
    echo "$1" | grep -oE 'ctx[: ]*[0-9]+' | grep -oE '[0-9]+' | tail -1
}

_ctx_omp_bar() {
    # omp native TUI 18.x: `▶────10%────┃─────500K─` — percent inside the bar
    # after the ▶ marker, no slash.
    echo "$1" | LC_ALL=C.UTF-8 grep -oE '▶[─━┄┈[:space:]]*[0-9]+%' | LC_ALL=C.UTF-8 grep -oE '[0-9]+%' | tr -d '%' | tail -1
}

# _ctx_kimi TEXT — `context: NN%` (kimi-code status line).
_ctx_kimi() {
    echo "$1" | grep -oE 'context: [0-9]+%' | grep -oE '[0-9]+' | tail -1
}

# _ctx_openclaude TEXT — percentage DIRECTLY before a `/` (omp:
# `◫ 8.3%/262K`). The integer part before the `.` suffices (we round anyway).
_ctx_openclaude() {
    echo "$1" | grep -oE '[0-9]+(\.[0-9]+)?%/' | grep -oE '[0-9]+' | head -1
}

# _ctx_hermes_bar TEXT — percentage DIRECTLY after a closing
# bar bracket `]` (Hermes: `[█░░░░░░░░░] 8%`). `[░░░░░░░░░░] --` (no
# value) deliberately does not match — the regex requires digits before the `%`.
_ctx_hermes_bar() {
    echo "$1" | grep -oE '\][[:space:]]*[0-9]+(\.[0-9]+)?%' | grep -oE '[0-9]+' | head -1
}

# _ctx_fraction TEXT — fraction form `USED/TOTAL` with optional K/M suffix
# (Hermes without its own % display, or as a cross-check): `21.3K/262.1K` →
# computes used/total*100, rounded. K/M are resolved (K=*1000, M=*1e6);
# a value without suffix stays raw. Division by 0 (total=0) → no match.
_ctx_fraction() {
    local frac
    # TOTAL must carry a K/M suffix — a bare `5/5` in chat text
    # ("CI 5/5 green") is not a context fraction and was scraped as 100% (2026-09-10).
    frac=$(echo "$1" | grep -oE '[0-9]+(\.[0-9]+)?[KkMm]?/[0-9]+(\.[0-9]+)?[KkMm]' | head -1)
    [ -n "$frac" ] || return 0
    echo "$frac" | awk -F'/' '
        function resolve(v,   suf, num) {
            suf = substr(v, length(v), 1)
            if (suf == "K" || suf == "k") {
                num = substr(v, 1, length(v) - 1) + 0
                return num * 1000
            } else if (suf == "M" || suf == "m") {
                num = substr(v, 1, length(v) - 1) + 0
                return num * 1000000
            }
            return v + 0
        }
        {
            used = resolve($1)
            total = resolve($2)
            if (total <= 0) { exit 1 }
            pct = (used / total) * 100
            printf "%d\n", (pct + 0.5)
        }
    '
}

# scrape_context_pct TEXT — see the file header.
scrape_context_pct() {
    local text="$1"
    local pct=""

    case "${PANE_UI_OVERRIDE:-}" in
        claude)
            pct=$(_ctx_claude "$text")
            ;;
        kimi)
            pct=$(_ctx_kimi "$text")
            ;;
        openclaude)
            pct=$(_ctx_openclaude "$text")
            ;;
    esac

    # Fallback: harness unknown/empty OR the harness's own pattern found
    # nothing (e.g. a boss/claude-cli status line in a transitional
    # form) — try all patterns in turn, most specific first.
    if [ -z "$pct" ]; then
        pct=$(_ctx_claude "$text")
    fi
    if [ -z "$pct" ]; then
        pct=$(_ctx_kimi "$text")
    fi
    if [ -z "$pct" ]; then
        pct=$(_ctx_openclaude "$text")
    fi
    if [ -z "$pct" ]; then
        pct=$(_ctx_omp_bar "$text")
    fi
    if [ -z "$pct" ]; then
        pct=$(_ctx_hermes_bar "$text")
    fi
    if [ -z "$pct" ]; then
        pct=$(_ctx_fraction "$text")
    fi

    # Sanitize: must be an integer 0-100 (defense in depth, the backend
    # additionally validates with Field(ge=0, le=100)).
    if ! [[ "$pct" =~ ^[0-9]+$ ]] || [ "$pct" -gt 100 ] 2>/dev/null; then
        pct=""
    fi
    echo "$pct"
}
