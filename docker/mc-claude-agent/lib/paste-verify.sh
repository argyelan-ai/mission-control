# paste-verify.sh — Post-paste verification heuristic for poll.sh.
#
# Bug 10 (2026-05-13): paste_and_submit used to be silent-fail — when the
# tmux paste-buffer raced with openclaude's pty (most often during a quick
# re-dispatch after Re-Open/Review-Rejection), the input never landed in
# the pane. The log said "paste trotzdem (fail-open)" and claude sat idle.
#
# verify_paste_landed FILE
#   Extracts the first non-empty line of FILE (clipped to PASTE_FINGERPRINT_LEN
#   chars) and checks via `tmux capture-pane` whether that fingerprint shows
#   up in the most recent 100 lines of pane scrollback. Returns 0 if the
#   fingerprint is found OR if no fingerprint could be extracted (optimistic
#   fallback for edge cases like empty files); 1 otherwise.
#
# Internal probe-loop (Bug 12 fix, 2026-05-13): performs PASTE_PROBE_ATTEMPTS
# capture-pane probes with PASTE_PROBE_INTERVAL_SEC gaps. Reduces false-
# negatives when openclaude renders the paste a beat later than expected
# (live-bug 2026-05-13 sparky: verify said miss but paste landed 2s later).
#
# Plus: progressive fingerprint shrinking. claude wraps long lines at the
# terminal width and adds box-border glyphs in the middle. So if the full
# fingerprint misses, we retry with shorter prefixes (50%, 25% of full).
#
# Bug 16 fix (2026-05-14): scrollback widened from -S -100 to -S -2000.
# Long dispatch prompts (Voice-Foundation context + code + memory >200 lines)
# push the fingerprint (first line of paste) out of the -100 window because
# claude wraps + renders extras above. Result was: paste landed correctly
# but verify_paste_landed returned 1 → unnecessary retry → second paste hit
# the running cook. -S -2000 matches tmux default history-limit and covers
# virtually any prompt.
#
# Required env:
#   SESSION_NAME — tmux session name (poll.sh sets this from AGENT_NAME)
#
# Tunables (with defaults):
#   PASTE_FINGERPRINT_LEN     (40)    — clip the first line to this many chars
#   PASTE_PROBE_ATTEMPTS      (3)     — how many capture-pane probes per call
#   PASTE_PROBE_INTERVAL_SEC  (1)     — sleep between probes
#   PASTE_SCROLLBACK_LINES    (2000)  — capture-pane -S window depth

verify_paste_landed() {
    local file="$1"
    local full
    # Strip markdown syntax (live pilot 2026-07-20): claude renders the
    # submitted message — "# New message" becomes "New message", so a
    # fingerprint WITH '#' can never appear in the pane.
    full=$(grep -v '^$' "$file" 2>/dev/null | head -n 1 | sed 's/^[#>*[:space:]]*//' | cut -c1-"${PASTE_FINGERPRINT_LEN:-40}")
    if [ -z "$full" ]; then
        return 0
    fi
    # Second anchor: the LAST non-empty line. For queue messages that is
    # the unique footer "[thread <uuid> · seq <n> · …]" — it survives
    # rendering verbatim and identifies exactly THIS message (the
    # first-line fingerprint is identical for all queue messages).
    local last_line
    last_line=$(grep -v '^$' "$file" 2>/dev/null | tail -n 1 | sed 's/^[#>*[:space:]]*//' | cut -c1-"${PASTE_FINGERPRINT_LEN:-40}")
    # Progressive fingerprints: full, then 50%, then 25%. Three lengths total.
    local len_full=${#full}
    local len_half=$(( len_full / 2 ))
    local len_quarter=$(( len_full / 4 ))
    [ "$len_half" -lt 8 ] && len_half=$len_full
    [ "$len_quarter" -lt 8 ] && len_quarter=$len_half
    local fp_half="${full:0:$len_half}"
    local fp_quarter="${full:0:$len_quarter}"

    local attempt=1
    local max_attempts=${PASTE_PROBE_ATTEMPTS:-3}
    local interval=${PASTE_PROBE_INTERVAL_SEC:-1}
    local scrollback=${PASTE_SCROLLBACK_LINES:-2000}
    local collapse_tail=${PASTE_COLLAPSE_TAIL_LINES:-40}
    while [ "$attempt" -le "$max_attempts" ]; do
        local pane
        pane=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S "-${scrollback}" 2>/dev/null || echo "")
        if [ -n "$pane" ]; then
            # Try full -> half -> quarter. Any match counts.
            if echo "$pane" | grep -qF "$full" 2>/dev/null \
               || echo "$pane" | grep -qF "$fp_half" 2>/dev/null \
               || echo "$pane" | grep -qF "$fp_quarter" 2>/dev/null; then
                return 0
            fi
            if [ -n "$last_line" ] && [ "$last_line" != "$full" ] \
               && echo "$pane" | grep -qF "$last_line" 2>/dev/null; then
                return 0
            fi
        fi
        # claude-cli >= 2.x collapses multi-line pastes to "[Pasted text #N
        # +M lines]" — the content never renders in the pane, so no
        # fingerprint length can ever match (live pilot finding 2026-07-20:
        # every comm_v2 message flush failed verify although the paste
        # landed, queue wedged, endless redelivery; the dispatch path
        # double-pasted for the same reason). A collapse marker counts as
        # landed — but only if the marker COUNT in the tail window (input
        # area + freshest turn) grew vs. the pre-paste snapshot
        # (PASTE_PRE_COLLAPSE_COUNT, set by paste_and_submit). A stale
        # marker from an earlier paste never increases the count, so
        # back-to-back queue flushes can't false-ack an undelivered
        # message. Unset snapshot (direct callers, tests) degrades to 0 —
        # any visible marker counts.
        local tail_pane marker_count
        tail_pane=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S "-${collapse_tail}" 2>/dev/null || echo "")
        if [ -n "$tail_pane" ]; then
            marker_count=$(printf '%s\n' "$tail_pane" | grep -cF '[Pasted text' 2>/dev/null || true)
            [ -n "$marker_count" ] || marker_count=0
            if [ "$marker_count" -gt "${PASTE_PRE_COLLAPSE_COUNT:-0}" ]; then
                return 0
            fi
        fi
        if [ "$attempt" -lt "$max_attempts" ]; then
            sleep "$interval"
        fi
        attempt=$((attempt + 1))
    done
    return 1
}

# _input_field_tail_lines PANE — how many lines at the end of the pane belong
# to the input field (composer box) rather than the history?
#
# Bug B1 (2026-09-12): the field window was a fixed number (12 lines). The
# claude TUI runs in the alternate screen — `capture-pane -S -2000` returns
# exactly the visible ~24 lines, NO scrollback. A freshly submitted nudge
# renders its echo in the lower half of the screen, i.e. INSIDE the last
# 12 lines, while the history above no longer contains it.
# classify_paste_outcome saw "fingerprint only in the tail" and reported
# "2 = stuck" for a nudge that had long been running. Result: a second
# Enter in the middle of the running turn plus a loud false alarm on a
# healthy path — exactly the error the fix is meant to remove, just with
# the opposite sign.
#
# The input field is structurally recognisable and ALWAYS sits at the end
# of the pane:
#   `❯`  — claude-cli >= 2.1 and openclaude (prompt line)
#   `╭`  — kimi-code and claude-cli <= 2.0 (top box edge)
# The LOWEST match is the composer box; every `❯` further up is the echo
# of an already submitted message and belongs to the history.
#
# Without an anchor (foreign CLI, box scrolled out of the visible area) the
# function falls back to PASTE_INPUT_TAIL_LINES (default 12) — the old
# behaviour. An explicitly set PASTE_INPUT_TAIL_LINES always wins.
# _cpo_field_anchored PANE — is there a recognisable composer box in the
# pane at all? rc 0 = yes (anchor found), rc 1 = no (fallback window).
#
# Needed by the collapse-marker path: without an anchor the boundary
# between history and input field is a guess, and a marker cannot be
# assigned to either side. Deliberately a separate function rather than a
# return value of _input_field_tail_lines: its caller sits in a command
# substitution, and a variable set there never reaches the calling shell.
_cpo_field_anchored() {
    printf '%s\n' "$1" | grep -q -E '^[[:space:]]*(❯|╭)' 2>/dev/null
}

_input_field_tail_lines() {
    local pane="$1"
    local fallback="${PASTE_INPUT_TAIL_LINES:-12}"
    if [ -n "${PASTE_INPUT_TAIL_LINES:-}" ]; then
        echo "$fallback"
        return 0
    fi
    local total anchor
    total=$(printf '%s\n' "$pane" | grep -c '' 2>/dev/null || echo 0)
    # `|| true` is mandatory, not cosmetic: poll.sh runs with
    # `set -euo pipefail`, and grep returns 1 when nothing matches. Unguarded,
    # the fallback path (pane without a recognisable box) would abort the
    # entire poll loop.
    anchor=$(printf '%s\n' "$pane" | grep -n -E '^[[:space:]]*(❯|╭)' 2>/dev/null | tail -n 1 | cut -d: -f1 || true)
    if [ -z "$anchor" ] || [ "$total" -le 0 ] 2>/dev/null; then
        echo "$fallback"
        return 0
    fi
    echo $(( total - anchor + 1 ))
}

# classify_paste_outcome FILE — three-way classification of the post-paste
# state (interrupt-gate fix 2026-09-12). verify_paste_landed only answered
# in binary and hid the most important live case: the Enter went into the
# Interrupted dialog and the text was visibly IN THE INPUT FIELD — the
# fingerprint still matched there (the field is part of the capture), and
# the message "fingerprint not visible" did not describe what had really
# happened.
#
# Returns (on stdout):
#   "0" — submitted: fingerprint visible in the history above the input
#         field, or collapse marker grew.
#   "2" — stuck in the input field: fingerprint visible ONLY in the input
#         field, not in the history above it.
#   "1" — never arrived: fingerprint visible nowhere.
#
# Same progressive shrinking (full/50%/25%) + the last_line anchor as
# verify_paste_landed. No probe loop: the caller (paste_and_submit) controls
# timing and retries.
#
# _cpo_drop_last_lines N — copy stdin without the last N lines.
#
# Replaces the earlier `head` with a NEGATIVE count: GNU head understands it
# ("all but the last N"), BSD/macOS head does not — it aborts with "illegal
# line count" on stderr and rc 1 and prints NOTHING. That hits both call
# sites here (body and body_markers) and with them the history/field
# separation. Measured with a BSD stub (backend/tests/
# test_paste_classify.sh, cases C12/C12b): `body` and `body_markers` came
# back empty, the history match failed and a long since SUBMITTED paste
# reported "1 = never arrived" — both for the fingerprint in the history and
# for the collapse marker in the history. The caller then repeated the
# complete paste against a pane that already had the text (double
# delivery). No CI red: all lanes ran on GNU head.
#
# One pass, ONE reader: stdin is a pipe here and cannot be read twice — a
# leading `wc -l` drains it and the output would always be empty. awk holds
# the lines until the decision (pane captures are bounded by
# PASTE_SCROLLBACK_LINES) and also exits with rc 0 on empty input; under
# `set -euo pipefail` a non-zero rc would abort the classification of all
# things.
_cpo_drop_last_lines() {
    awk -v drop="$1" '
        { lines[NR] = $0 }
        END {
            keep = NR - drop
            if (keep < 0) keep = 0
            for (i = 1; i <= keep; i++) print lines[i]
        }
    '
}

classify_paste_outcome() {
    local file="$1"
    local full
    full=$(grep -v '^$' "$file" 2>/dev/null | head -n 1 | sed 's/^[#>*[:space:]]*//' | cut -c1-"${PASTE_FINGERPRINT_LEN:-40}")
    if [ -z "$full" ]; then
        echo "0"
        return 0
    fi
    local last_line
    last_line=$(grep -v '^$' "$file" 2>/dev/null | tail -n 1 | sed 's/^[#>*[:space:]]*//' | cut -c1-"${PASTE_FINGERPRINT_LEN:-40}")
    local len_full=${#full}
    local len_half=$(( len_full / 2 ))
    local len_quarter=$(( len_full / 4 ))
    [ "$len_half" -lt 8 ] && len_half=$len_full
    [ "$len_quarter" -lt 8 ] && len_quarter=$len_half
    local fp_half="${full:0:$len_half}"
    local fp_quarter="${full:0:$len_quarter}"

    local pane
    pane=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S "-${PASTE_SCROLLBACK_LINES:-2000}" 2>/dev/null || echo "")
    if [ -z "$pane" ]; then
        echo "1"
        return 0
    fi

    _cpo_matches_fp() {
        # $1 = pane text; matches full/half/quarter + last_line anchor.
        # The last_line anchor only if it is non-empty and not identical to
        # the first-line fingerprint: otherwise `grep -qF ""` matches ANY text
        # and the classification always falls to "submitted".
        echo "$1" | grep -qF "$full" 2>/dev/null \
            || echo "$1" | grep -qF "$fp_half" 2>/dev/null \
            || echo "$1" | grep -qF "$fp_quarter" 2>/dev/null \
            || { [ -n "$last_line" ] && [ "$last_line" != "$full" ] \
                 && echo "$1" | grep -qF "$last_line" 2>/dev/null; }
    }

    local input_tail_lines
    input_tail_lines=$(_input_field_tail_lines "$pane")
    local tail_fingerprint="0" tail_pane body
    tail_pane=$(echo "$pane" | tail -n "$input_tail_lines")
    if _cpo_matches_fp "$tail_pane"; then
        tail_fingerprint="1"
    fi
    # Everything ABOVE the input field is history. If the fingerprint is here,
    # the TUI has rendered the message — so it was submitted.
    body=$(echo "$pane" | _cpo_drop_last_lines "$input_tail_lines")

    # ── Collapse-Marker-Pfad ────────────────────────────────────────────
    # claude-cli >= 2.x folds multi-line pastes into `[Pasted text #N +M lines]`
    # — the content NEVER renders in the pane, only the marker. So here an
    # INCREASE against the pre-paste snapshot (PASTE_PRE_COLLAPSE_COUNT,
    # set in poll.sh) counts as evidence instead of the fingerprint.
    #
    # Bug B1/round 2 (review PR #529, 2026-09-13): the count ran over the
    # WHOLE 40-line window and returned BEFORE the history/field separation.
    # The composer box lies inside this window — a marker sitting unsent IN
    # the box therefore counted like one in the history, and the classifier
    # reported "0 = submitted". That hits the normal case, not the edge
    # case: dispatch prompts and queue messages are multi-line and always
    # fold. For exactly them there was then no second Enter, no escalation,
    # no blocker — the silent stall survived the fix at the most common spot.
    #
    # The window is built like the pre-snapshot (last $collapse_tail lines of
    # the pane) and ONLY THEN split at the anchor boundary. If one counted
    # over the whole `body` instead, the window would reach further up than
    # the pre-snapshot whenever scrollback exists, and old markers would
    # look like growth.
    local collapse_tail=${PASTE_COLLAPSE_TAIL_LINES:-40}
    local window body_markers tail_markers
    window=$(printf '%s\n' "$pane" | tail -n "$collapse_tail")
    if _cpo_field_anchored "$pane"; then
        body_markers=$(printf '%s\n' "$window" | _cpo_drop_last_lines "$input_tail_lines" | grep -cF '[Pasted text' 2>/dev/null || true)
        tail_markers=$(printf '%s\n' "$tail_pane" | grep -cF '[Pasted text' 2>/dev/null || true)
    else
        # No recognisable box: the boundary would be a guess, a marker could
        # not be assigned to either side. So the old behaviour over the whole
        # window stays. Deliberately in this direction: a false "2" sends a
        # second Enter into a possibly running turn and escalates loudly on
        # a healthy path — the same error with the opposite sign that the
        # previous round already found.
        body_markers=$(printf '%s\n' "$window" | grep -cF '[Pasted text' 2>/dev/null || true)
        tail_markers=0
    fi
    [ -n "$body_markers" ] || body_markers=0
    [ -n "$tail_markers" ] || tail_markers=0

    # Order: history beats input field. Fingerprint OR marker growth above
    # the box means the TUI has rendered the message.
    if _cpo_matches_fp "$body" || [ "$body_markers" -gt "${PASTE_PRE_COLLAPSE_COUNT:-0}" ]; then
        echo "0"
        return 0
    fi
    if [ "$tail_fingerprint" = "1" ] || [ "$tail_markers" -gt 0 ]; then
        # Fingerprint or collapse marker ONLY in the input field → stuck, the
        # submit Enter landed elsewhere (classic: in the Interrupted
        # dialog). For the marker any occurrence suffices: the box is empty
        # before the paste, anything standing there is the new paste.
        echo "2"
        return 0
    fi

    echo "1"
    return 0
}
