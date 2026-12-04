#!/bin/bash
# turn-state.sh — classification of the claude/openclaude turn state.
# Sourced by poll.sh. Exports: detect_turn_state(), extract_turn_error(),
# turn_activity_hash().
#
# CANONICAL SOURCE: this file exists byte-identically as
#   docker/mc-claude-agent/lib/turn-state.sh
#   docker/mc-agent-base/lib/turn-state.sh
# Both copies MUST stay identical (test_turn_state.py runs against both).
# build-agent-images.sh only syncs shared/poll.sh, NOT lib/ — so maintain by hand.
#
# Background (plan 2026-04-17-agent-turn-state-observability.md):
# openclaude treats transient API errors (fetch failed, Connection error, 5xx)
# as a turn abort and returns to the interactive `❯` prompt. The claude process
# stays alive, but nobody reports the error to the backend — the task stays
# in_progress forever. This helper closes the feedback loop: poll.sh classifies
# the turn state and reports crashed/stagnated runs as blockers.
#
# W2.1 turn signal (phase A, 2026-07-22): native Claude Code hooks
# (UserPromptSubmit/Stop) append `<epoch> submit` or `<epoch> stop` to a
# signal file (default /home/agent/.turn-signal). detect_turn_state reads it
# first and only falls back to the (fragile) pane scraping when the file is
# missing or stale. Stop does NOT fire on user interrupt (Esc) or API
# error — so the scraping fallback is MANDATORY, not a nice-to-have.

# _turn_signal_truncate_if_large FILE — trims a runaway signal file down to
# its last line (the current state). A long-running agent would otherwise let
# the file grow without bound (one append per submit/stop). Cheap stat check
# per poll cycle, rare rewrite. Default cap 1 MB, tunable via ENV.
# stat is platform-dependent: BSD/macOS `-f%z` vs GNU/Linux `-c%s` — try
# both (tests run on the Mac, prod in the Debian container).
_turn_signal_truncate_if_large() {
    local file="$1"
    local max="${TURN_SIGNAL_MAX_BYTES:-1048576}"
    local size
    size=$(stat -f%z "$file" 2>/dev/null || stat -c%s "$file" 2>/dev/null || echo 0)
    [ -n "$size" ] || size=0
    case "$size" in
        ''|*[!0-9]*) return ;;
    esac
    if [ "$size" -gt "$max" ]; then
        local tmp="${file}.tmp.$$"
        if tail -n 1 "$file" > "$tmp" 2>/dev/null; then
            mv "$tmp" "$file" 2>/dev/null || rm -f "$tmp" 2>/dev/null || true
        fi
    fi
}

# _turn_signal_probe FILE — echoes "<kind> <age>" where kind = stop|submit and
# age = seconds since the epoch of the last signal line. Echoes "none" if the
# file is missing / empty / unreadable / unparseable. bash-3.2-safe, only date+tail.
_turn_signal_probe() {
    local file="$1"
    [ -f "$file" ] && [ -r "$file" ] || { echo "none"; return; }
    _turn_signal_truncate_if_large "$file"
    local last
    last=$(tail -n 1 "$file" 2>/dev/null || echo "")
    [ -n "$last" ] || { echo "none"; return; }
    # Line format: "<epoch> <kind>" — first field epoch, last field kind.
    local epoch kind
    epoch=${last%% *}
    kind=${last##* }
    case "$epoch" in
        ''|*[!0-9]*) echo "none"; return ;;
    esac
    case "$kind" in
        stop|submit) : ;;
        *) echo "none"; return ;;
    esac
    local now age
    now=$(date +%s)
    age=$((now - epoch))
    echo "$kind $age"
}

# _pane_is_crashed SESSION — 0 (true) if the pane shows a real turn-crash
# marker (an API/network error that aborts the turn). Called from the turn-
# signal fast path: a fresh `submit` paints working, but a crash in the
# middle of a turn fires NO Stop hook — so crash detection stays
# scrape-authoritative. Pattern deliberately identical to the crashed check in
# the scrape path of detect_turn_state (keep a change there in sync here).
_pane_is_crashed() {
    local session="$1" cap
    cap=$(tmux capture-pane -t "${session}:0" -p -S -50 2>/dev/null || echo "")
    [ -n "$cap" ] || return 1
    echo "$cap" | grep -qE 'API Error: fetch failed|API Error: Connection error|API Error: 5[0-9]{2}|Error: OAuth login expired|rejected OAuth credentials'
}

# Prints one of: working | crashed | idle | unknown
detect_turn_state() {
    local session="${1:?session name required}"

    # ── W2.1 Turn-Signal (Phase A) ────────────────────────────────────────
    # TURN_SIGNAL_MODE: auto (default) | hooks | scrape.
    #   scrape → ignore the signal, go straight to the old path (byte-identical).
    #   hooks  → signal ONLY (for tests): no scrape fallback.
    #   auto   → signal if present+fresh, otherwise scrape fallback.
    # Without a signal file auto is byte-identical to the old behaviour (fleet live).
    local sig_mode="${TURN_SIGNAL_MODE:-auto}"
    if [ "$sig_mode" != "scrape" ]; then
        local sig_file="${TURN_SIGNAL_FILE:-/home/agent/.turn-signal}"
        local probe kind age
        probe=$(_turn_signal_probe "$sig_file")
        if [ "$probe" != "none" ]; then
            kind=${probe%% *}
            age=${probe##* }
            if [ "$kind" = "stop" ]; then
                echo "idle"
                return
            elif [ "$kind" = "submit" ]; then
                if [ "$sig_mode" = "hooks" ]; then
                    # hooks-only (test mode): pure signal, no crash scrape.
                    echo "working"
                    return
                fi
                # auto: a `submit` means claude is IN a turn — but an
                # API/network crash in the middle of a turn fires NO Stop hook. The
                # crash marker must therefore stay scrape-authoritative: let the cheap
                # crashed scraping run, crashed wins over working.
                # Otherwise a crash hides behind the fresh submit until the staleness
                # limit (~900s) instead of firing as a blocker within ~15s.
                if _pane_is_crashed "$session"; then
                    echo "crashed"
                    return
                fi
                # Staleness guard: Stop does not fire on interrupt (Esc). A
                # `submit` older than STALE_SECONDS is suspicious → fall back to
                # full scraping (idle/crashed are detected there).
                local stale="${TURN_SIGNAL_STALE_SECONDS:-900}"
                if [ "$age" -lt "$stale" ]; then
                    echo "working"
                    return
                fi
                # auto + stale submit → fall through to scraping.
            fi
        elif [ "$sig_mode" = "hooks" ]; then
            # hooks-only: no (usable) file → nothing to report.
            echo "unknown"
            return
        fi
        # auto + (none | stale submit) → continue to the scraping below.
    fi

    local capture
    capture=$(tmux capture-pane -t "${session}:0" -p -S -50 2>/dev/null || echo "")

    if [ -z "$capture" ]; then
        echo "unknown"
        return
    fi

    # claude-cli 2.1.x renders the idle prompt as `❯` + NO-BREAK SPACE
    # (U+00A0). The `^❯ *$` idle check below only knows plain spaces, so an
    # idle pane classified as working forever and the comm_v2 message gate
    # never opened (live pilot finding 2026-07-20). Normalize NBSP to plain
    # space before any pattern runs.
    # (printf-octal instead of $'\\u00a0' — bash 3.2 on macOS does not know \\uHHHH,
    # the tests also run on the host.)
    local _nbsp
    _nbsp=$(printf '\302\240')
    capture=${capture//${_nbsp}/ }

    # Crashed markers: ONLY real LLM/network errors that abort the turn.
    # `Error: Exit code [^0]` used to be here — removed because that is a
    # normal Bash tool failure (mc deliverable 422, mkdir permission,
    # etc). Claude gets the exit code back as tool output and
    # reacts self-correcting; that is NOT a session crash. It used to make
    # poll.sh kill agents in the middle of a self-correct flow.
    # kimi-code auth crash (spike 2026-07-24): expired/rotated OAuth
    # credentials render `Error: OAuth login expired. Send /login to login.`
    # or `... rejected OAuth credentials`. Network drops, on the other hand,
    # render NO error at all in kimi (endless silent retry spinner) — those
    # are caught not by this pattern but by the stagnation watchdog.
    if echo "$capture" | grep -qE 'API Error: fetch failed|API Error: Connection error|API Error: 5[0-9]{2}|Error: OAuth login expired|rejected OAuth credentials'; then
        echo "crashed"
        return
    fi

    # Idle marker: a ❯ prompt in the last 5 lines shows that Claude is waiting.
    # Checked before the working check — scrolled tool outputs (● Write, ✻ Churned)
    # in the pane history would otherwise cause false positives in the working check.
    if echo "$capture" | tail -5 | grep -qE '^❯ *$'; then
        echo "idle"
        return
    fi

    # Working markers — only the last 20 lines (not the full history).
    # ONLY live signals count (live pilot finding 2026-07-20): claude-cli
    # leaves the COMPLETED turn summary ("✻ Cogitated for 21s") and
    # transcript lines in the pane — past-tense verbs like
    # Cogitated/Crunched/Spelunking as working markers classified every
    # idle pane as working permanently and the comm_v2 message gate never
    # opened. Live means: "esc to interrupt" in the status line or an
    # active spinner with ellipsis ("✻ Verbing… (12s"). ✻ Churned stays
    # excluded (timeout/stagnation, not an active turn).
    local recent
    recent=$(echo "$capture" | tail -20)
    if echo "$recent" | grep -qE 'esc to interrupt|● Bash\(|● Read\(|● Write\(|● Edit\('; then
        echo "working"
        return
    fi
    if echo "$recent" | grep -qE '✻.*…' && ! echo "$recent" | grep -qE '✻ Churned'; then
        echo "working"
        return
    fi

    # kimi-code working: during a turn kimi renders a spinner line
    # that disappears completely at the end of the turn (no past-tense artifact
    # in the transcript). TWO documented forms — both must match, otherwise
    # the status-line idle check below classifies an active turn as
    # idle (live finding 2026-07-25, K2.7 prod agent):
    #   a) moon-phase emoji + middle dot: ` 🌓 · Tip: …`   (spike 24.07., K3)
    #   b) braille spinner + literal:     ` ⠸ working... · Tip: …` (prod 25.07.)
    # The literal `working...` alone suffices as an anchor for (b) — it appears
    # only on this line. Alternation instead of a bracket class: multibyte-safe
    # regardless of the grep locale.
    if echo "$recent" | grep -qE '(🌑|🌒|🌓|🌔|🌕|🌖|🌗|🌘) ·|working\.\.\.'; then
        echo "working"
        return
    fi

    # kimi-code idle: the status line `context: N% (x/256k)` is always visible
    # (idle AND working) — idle is it WITHOUT the spinner line (working is
    # already caught above). Allow lower- AND upper-case units: the model determines the
    # window (`1M` on K3, `256k` on K2.7 — live finding 2026-07-25). No
    # claude/openclaude pane renders this format, so the check is kimi-unique.
    if echo "$capture" | tail -8 | grep -qE 'context: [0-9]+%( \([0-9.]+[kKmM]?/[0-9.]+[kKmM]?\))?'; then
        echo "idle"
        return
    fi

    # claude-cli 2.1.x idle: the input box often carries ghost text
    # (prompt suggestions / pending wakeup display) — `^❯ *$` then never
    # matches. If the status line is visible WITHOUT "esc to interrupt", the
    # turn is over: idle. (Deliberately AFTER the working checks — during
    # a turn the status line shows "… · esc to interrupt · …" and is
    # already caught above as working.)
    if echo "$capture" | tail -10 | grep -qE '⏵⏵ bypass permissions|bypass permissions on'; then
        echo "idle"
        return
    fi

    # Fallback idle: bypass permissions visible (Claude TUI status bar).
    if echo "$capture" | tail -5 | grep -qE 'bypass permissions'; then
        echo "idle"
        return
    fi

    echo "unknown"
}

# Extracts the last error line from the pane (max 200 chars). Fallback: empty.
extract_turn_error() {
    local session="${1:?session name required}"
    tmux capture-pane -t "${session}:0" -p -S -100 2>/dev/null \
        | grep -E 'API Error|Error: Exit code|fetch failed|Connection error|Error: OAuth login expired|rejected OAuth credentials' \
        | tail -1 \
        | cut -c1-200
}

# Hash of the last 20 visible lines (for activity-stagnation detection).
# Portable across both worlds: Debian containers only have `sha1sum`, macOS hosts
# (boss/kimi-host) only `shasum`. A missing command here is NOT a
# cosmetic flaw: under `set -e` it terminates poll.sh, the entrypoint restarts,
# and the fresh state re-dispatches the active task with /clear — every
# ~14s (incident 2026-07-30, the boss agent's /clear spam). Same output ($hash  -).
_turn_sha1() {
    if command -v sha1sum >/dev/null 2>&1; then sha1sum; else shasum -a 1; fi
}
turn_activity_hash() {
    local session="${1:?session name required}"
    tmux capture-pane -t "${session}:0" -p 2>/dev/null | tail -20 | _turn_sha1 | awk '{print $1}'
}
