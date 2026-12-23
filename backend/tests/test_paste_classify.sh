#!/usr/bin/env bash
# test_paste_classify.sh — smoke-tests for the interrupted-nudge fix.
#
# Two behaviours introduced 2026-09-12 (live fleet: four manual Enter presses
# in one day after Esc interrupts):
#
#   1. pane_in_interrupted_dialog  — paste_and_submit must treat the claude
#      post-interrupt dialog (`Interrupted` / `What should Claude do
#      instead?`) as NOT a clean prompt, so the nudge paste waits until the
#      dialog is gone. Old wait_for_clean_prompt only ran detect_pane_ui,
#      which matches inside the dialog (box glyphs / `❯` are visible) and
#      released the paste too early — the Enter landed in the dialog, the
#      text stayed unsubmitted in the input box.
#
#   2. classify_paste_outcome — three-way verification distinguishing
#        "0" submitted (fingerprint in scrollback outside the input tail)
#        "2" sitting in the input box, unsubmitted (fingerprint ONLY in tail)
#        "1" never arrived (fingerprint nowhere)
#      The old binary verify_paste_landed reported case 2 as "fingerprint not
#      visible", sending readers to the wrong place.
#
# Sources docker/mc-agent-base/lib/paste-verify.sh and the shared poll.sh
# functions (POLL_SH_SOURCE_ONLY=1), stubs `tmux` via a PATH shim. Invoked
# via tests/test_paste_classify.py (pytest wrapper) so CI runs it.

set -euo pipefail

CARD_TAIL='Weiter mit der Karte'  # lang-de-ok: recorded pane text in the fixtures
WATCHDOG_LINE='Ich habe den Watchdog-Pfad'  # lang-de-ok: recorded pane text in the fixtures

# Without this definition EVERY failed assertion ends with
# "fail: command not found" (exit 127) instead of the message that says what
# went wrong — the same class of error this card fixes.
fail() { echo "FAIL: $1" >&2; exit 1; }

REPO_ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
LIB="$REPO_ROOT/docker/mc-agent-base/lib/paste-verify.sh"
POLL="$REPO_ROOT/docker/shared/poll.sh"
TMUX_STUB_DIR=$(mktemp -d)
trap 'rm -rf "$TMUX_STUB_DIR"' EXIT

cat > "$TMUX_STUB_DIR/tmux" <<'STUB'
#!/usr/bin/env bash
# Stub tmux: hands back $TMUX_STUB_PANE_FILE for capture-pane (honoring the
# -S -N history window like real tmux), records send-keys in $TMUX_KEYS_LOG.
#
# Fall 4 (14.09.2026): TMUX_STUB_DISMISS_KEY/_MARKER/_AFTER_FILE model a real
# vorher/nachher — as long as no send-keys call has contained
# TMUX_STUB_DISMISS_KEY, capture-pane serves TMUX_STUB_PANE_FILE (the dialog);
# the FIRST send-keys call whose args contain that string drops a marker file,
# and every capture-pane call from then on serves TMUX_STUB_PANE_FILE_AFTER
# (the dialog gone) instead — regardless of how many capture-pane calls
# happened in between. Trigger-based rather than call-counted: a test must not
# depend on exactly how many probes classify_paste_outcome/wait_for_clean_prompt
# happen to make per iteration. All three unset (default): falls back to the
# static TMUX_STUB_PANE_FILE, byte-identical to before this fix.
if [ "${1:-}" = "capture-pane" ]; then
    stub_win=""
    stub_prev=""
    for stub_a in "$@"; do
        if [ "$stub_prev" = "-S" ]; then stub_win="${stub_a#-}"; fi
        stub_prev="$stub_a"
    done
    stub_pane_file="${TMUX_STUB_PANE_FILE:-}"
    if [ -n "${TMUX_STUB_DISMISS_MARKER:-}" ] && [ -f "$TMUX_STUB_DISMISS_MARKER" ] \
       && [ -n "${TMUX_STUB_PANE_FILE_AFTER:-}" ]; then
        stub_pane_file="$TMUX_STUB_PANE_FILE_AFTER"
    fi
    if [ -n "$stub_pane_file" ] && [ -f "$stub_pane_file" ]; then
        if [ -n "$stub_win" ]; then
            tail -n "$stub_win" "$stub_pane_file"
        else
            cat "$stub_pane_file"
        fi
    fi
    exit 0
fi
if [ "${1:-}" = "send-keys" ]; then
    [ -n "${TMUX_KEYS_LOG:-}" ] && echo "send-keys $*" >> "$TMUX_KEYS_LOG"
    if [ -n "${TMUX_STUB_DISMISS_KEY:-}" ] && [ -n "${TMUX_STUB_DISMISS_MARKER:-}" ]; then
        for stub_a in "$@"; do
            [ "$stub_a" = "$TMUX_STUB_DISMISS_KEY" ] && : > "$TMUX_STUB_DISMISS_MARKER"
        done
    fi
    exit 0
fi
exit 0
STUB
chmod +x "$TMUX_STUB_DIR/tmux"
export PATH="$TMUX_STUB_DIR:$PATH"

export SESSION_NAME="testsession"
# Sabotage probe (do not remove): with the OLD fixed 12-line window the
# submitted nudge in the 24-line pane cannot be told apart from a stuck one.
# If this block fails, the anchor logic is dead and C5 would only be green
# by accident.
export PASTE_FINGERPRINT_LEN=40

# ── classify_paste_outcome ──────────────────────────────────────────────────
# shellcheck source=/dev/null
source "$LIB"

# Case C1: fingerprint only inside the input tail → "2" (sitting in the box)
pane_c1=$(mktemp)
printf 'earlier scrollback line\n' > "$pane_c1"
for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo "filler $i" >> "$pane_c1"; done
echo "Fix the watchdog retry logic in poll.sh and rerun the failing" >> "$pane_c1"
export TMUX_STUB_PANE_FILE="$pane_c1"
msg_c1=$(mktemp)
printf 'Fix the watchdog retry logic in poll.sh and rerun the failing tests now\n' > "$msg_c1"
out=$(classify_paste_outcome "$msg_c1")
[ "$out" = "2" ] || fail "case C1: fingerprint only in input tail must classify 2, got '$out'"

# Case C2: fingerprint in the scrollback above the tail → "0" (submitted)
pane_c2=$(mktemp)
printf 'Fix the watchdog retry logic in poll.sh and rerun the failing\n' > "$pane_c2"
echo "✻ Cogitated for 3s" >> "$pane_c2"
for i in 1 2 3 4 5 6 7 8 9 10 11 12; do echo "other $i" >> "$pane_c2"; done
export TMUX_STUB_PANE_FILE="$pane_c2"
out=$(classify_paste_outcome "$msg_c1")
[ "$out" = "0" ] || fail "case C2: fingerprint in scrollback must classify 0, got '$out'"

# Case C3: fingerprint nowhere → "1" (never arrived)
pane_c3=$(mktemp)
printf 'totally unrelated pane content\n' > "$pane_c3"
for i in 1 2 3; do echo "filler $i" >> "$pane_c3"; done
export TMUX_STUB_PANE_FILE="$pane_c3"
out=$(classify_paste_outcome "$msg_c1")
[ "$out" = "1" ] || fail "case C3: missing fingerprint must classify 1, got '$out'"

# Case C4: collapse-marker growth → "0" even without plain fingerprint
pane_c4=$(mktemp)
for i in 1 2 3; do echo "history $i" >> "$pane_c4"; done
echo "[Pasted text #1 +5 lines]" >> "$pane_c4"
for i in 1 2 3 4 5 6 7 8 9; do echo "box filler $i" >> "$pane_c4"; done
export TMUX_STUB_PANE_FILE="$pane_c4"
PASTE_PRE_COLLAPSE_COUNT=0
msg_c4=$(mktemp)
printf 'Uniquely different first line entirely unrelated to pane\n' > "$msg_c4"
out=$(classify_paste_outcome "$msg_c4")
[ "$out" = "0" ] || fail "case C4: collapse-marker growth must classify 0, got '$out'"

# ── Bug B1: real 24-line pane from the alternate screen ────────────────────
# The claude TUI runs in the alternate screen: `capture-pane -S -2000` returns
# only the visible ~24 lines, NO scrollback. A freshly submitted nudge renders
# its echo in the lower half of the screen — with a fixed 12-line field window
# it sat in the "input field" and the submitted nudge could not be told apart
# from the stuck one (both "2"). Fixtures are real panes, not synthetic
# filler lines.
FIX_DIR="$REPO_ROOT/backend/tests/fixtures/paste"
msg_b1="$FIX_DIR/nudge-message.txt"

# Case C5: abgesendet — Echo im Verlauf (Zeile 14), Composer-Box unten leer.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-submitted.txt"
out=$(classify_paste_outcome "$msg_b1")
[ "$out" = "0" ] || fail "case C5: submitted nudge in the 24-line pane must be 0, was '$out'"

# Case C6: stuck — nothing in the history, the text sits IN the box.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-unsubmitted.txt"
out=$(classify_paste_outcome "$msg_b1")
[ "$out" = "2" ] || fail "case C6: unsubmitted nudge in the 24-line pane must be 2, was '$out'"

# Case C7: the anchor hangs on the LOWEST `❯`, not the first. Otherwise the
# echo in the history would pull the box detection upwards and tip C5
# back to "2".
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-submitted.txt"
pane_c7=$(cat "$FIX_DIR/claude-24-submitted.txt")
win=$(_input_field_tail_lines "$pane_c7")
[ "$win" = "3" ] || fail "case C7: input-field window in the 24-line pane must be 3 (box from line 22), was '$win'"

# Case C8: explizit gesetztes PASTE_INPUT_TAIL_LINES gewinnt (Ops-Override).
win=$(PASTE_INPUT_TAIL_LINES=9 _input_field_tail_lines "$pane_c7")
[ "$win" = "9" ] || fail "case C8: explicit PASTE_INPUT_TAIL_LINES must win, was '$win'"

# Case C8b: a pane without a recognisable box must not kill the poll loop.
# poll.sh runs with `set -euo pipefail`; grep without a match returns 1. The
# test runs in its own shell WITH these flags, because the smoke script set
# them itself and an abort here would otherwise pass as "test broken".
win=$(bash -c 'set -euo pipefail; source "$1"; _input_field_tail_lines "$(printf "a\nb\nc\n")"' _ "$LIB") \
    || fail "case C8b: _input_field_tail_lines aborts under set -euo pipefail when there is no anchor in the pane"
[ "$win" = "12" ] || fail "case C8b: without an anchor the default 12 must apply, was '$win'"

# Case C10: the anchor must work on REAL panes of all four runtimes, not
# only on the two fixtures above. If it does not find the composer box, it
# silently falls back to 12 — and then B1 is back without any test turning
# red. Expectation: every recorded pane yields a window smaller than the
# default.
pane_dir="$REPO_ROOT/backend/tests/fixtures/panes"
checked=0
for real in "$pane_dir"/*/idle.txt "$pane_dir"/*/working.txt; do
    [ -f "$real" ] || continue
    win=$(_input_field_tail_lines "$(cat "$real")")
    [ "$win" -gt 0 ] && [ "$win" -lt 12 ] \
        || fail "case C10: ${real#$pane_dir/} gave field window '$win' — composer anchor not found (fallback to 12)"
    checked=$((checked + 1))
done
[ "$checked" -ge 6 ] || fail "case C10: only $checked real panes checked — fixtures missing, the test covers nothing"

# Case C9 (sabotage probe): with the OLD fixed 12-line window C5 and C6
# collapse to the same value — exactly the blindness B1 describes. The
# probe establishes that the anchor logic is the only reason for C5.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-submitted.txt"
out_sub=$(PASTE_INPUT_TAIL_LINES=12 classify_paste_outcome "$msg_b1")
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-unsubmitted.txt"
out_uns=$(PASTE_INPUT_TAIL_LINES=12 classify_paste_outcome "$msg_b1")
[ "$out_sub" = "2" ] && [ "$out_uns" = "2" ] || fail "case C9: sabotage probe expects 2/2 with a fixed window, was '$out_sub'/'$out_uns' — fixture or logic has shifted"

# ── Bug B1/round 2: the collapse-marker path did not know the anchor boundary ──
# claude-cli >= 2.x folds multi-line pastes into `[Pasted text #N +M lines]`
# — the content never renders in the pane. The marker count ran over the
# WHOLE 40-line window and returned before the history/field split, so a
# marker IN the composer box counted like one in the history: the stuck
# paste reported "0 = submitted". That is the normal case, not the edge
# case — dispatch prompts and queue messages always fold.
#
# Both cases are built from the REAL 24-line pane (not from filler lines):
# only the text at the relevant place is replaced by the marker the TUI
# actually renders there. The plain-text fingerprint appears in neither
# pane — otherwise the fingerprint path would answer and the marker path
# would stay untested.
#
# Careful when editing: behind the `❯` of the fixture there is an NBSP (U+00A0),
# not a normal space. A sed pattern `^❯ ` does not match there.
pane_c11=$(mktemp)
sed "s|${CARD_TAIL}.*|[Pasted text #1 +6 lines]|" \
    "$FIX_DIR/claude-24-unsubmitted.txt" > "$pane_c11"
grep -qF '[Pasted text' "$pane_c11" \
    || fail "case C11: fixture setup broken — marker did not land in the box"
grep -qF "$CARD_TAIL" "$pane_c11" \
    && fail "case C11: plain text still in the pane — the test would measure the fingerprint path, not the marker path"
export TMUX_STUB_PANE_FILE="$pane_c11"
PASTE_PRE_COLLAPSE_COUNT=0
out=$(classify_paste_outcome "$msg_b1")
[ "$out" = "2" ] || fail "case C11: collapse marker IN the box must be 2 (stuck), was '$out'"

# Case C11b: control — the same paste, but submitted: the marker is in the
# history, the box is empty. Must stay 0, otherwise the fix would only have
# flipped the sign instead of telling the cases apart.
pane_c11b=$(mktemp)
sed "s|^● ${WATCHDOG_LINE}.*|> [Pasted text #1 +6 lines]|; s|${CARD_TAIL}.*||" \
    "$FIX_DIR/claude-24-unsubmitted.txt" > "$pane_c11b"
grep -qF '[Pasted text' "$pane_c11b" \
    || fail "case C11b: fixture setup broken — marker did not land in the history"
export TMUX_STUB_PANE_FILE="$pane_c11b"
PASTE_PRE_COLLAPSE_COUNT=0
out=$(classify_paste_outcome "$msg_b1")
[ "$out" = "0" ] || fail "case C11b: collapse marker in the history must stay 0 (submitted), was '$out'"

# Case C11c (sabotage probe for C11): with the OLD count over the whole
# window C11 and C11b collapse to the same value — exactly the blindness
# the review describes. Reproduced via the fallback window: without a
# composer anchor the assignment cannot happen, both give 0. If this block
# fails, the anchor boundary in the marker path is dead and C11 would only
# be green by accident.
pane_c11_noanchor=$(mktemp)
sed 's|^[[:space:]]*❯|>|' "$pane_c11" > "$pane_c11_noanchor"
_cpo_field_anchored "$(cat "$pane_c11_noanchor")" \
    && fail "case C11c: sabotage pane still has an anchor — the probe measures nothing"
export TMUX_STUB_PANE_FILE="$pane_c11_noanchor"
PASTE_PRE_COLLAPSE_COUNT=0
out=$(classify_paste_outcome "$msg_b1")
[ "$out" = "0" ] || fail "case C11c: without an anchor the old whole-window count is expected (0), was '$out'"

# ── BSD head: no negative count (incident 2026-09-18) ──────────────────────
# The history/box cut ran through `head -n -N` — GNU-only. BSD/macOS head
# does not know the negative count: "illegal line count" on stderr, rc 1 and
# NOTHING on stdout. `body` became empty, the history match dropped out —
# MEASURED (both interfaces, BSD stub):
#     C5  fingerprint in the history  should 0 -> old 1
#     C6  fingerprint in the box      should 2 -> old 2   (unchanged)
#     C11 marker in the box           should 2 -> old 2   (unchanged)
#     C11b marker in the history      should 0 -> old 1
# On macOS the classifier therefore reported every SUBMITTED paste as
# "1 = did not arrive at all". The caller (paste_and_submit) repeats the
# complete paste (load-buffer + paste-buffer + Enter) against a pane that
# already has the text: double delivery, and the fingerprint of the second
# paste lands in the history while a third retry runs on the same pane.
# No CI lane ran on BSD head, so it stayed silent from c74acc2
# (13.09.) until the incident.
#
# The stub below reproduces exactly this BSD behaviour (negative count →
# error + empty output, everything else goes to the real head). On the OLD
# code the two cases below turn red; on the new code awk does the cut,
# head is no longer called in the cut path at all — proven by the
# extra probe on the head line of the capture call (C13).
BSD_STUB_DIR="$TMUX_STUB_DIR/bsd-bin"
mkdir -p "$BSD_STUB_DIR"
BSD_HEAD_LOG="$TMUX_STUB_DIR/bsd-head.log"
: > "$BSD_HEAD_LOG"
REAL_HEAD=$(command -v head) || fail "case BSD-HEAD: no real head found in PATH"
cat > "$BSD_STUB_DIR/head" <<BSDHEAD
#!/usr/bin/env bash
# BSD/macOS head: the negative count is unknown → stderr + rc 1, no
# output. Positive counts/options go unchanged to the real head.
# Every call is logged, so the test can prove that the cut path no
# longer reaches the negative head at all (C13).
i=1
while [ "\$i" -le "\$#" ]; do
    a="\${!i}"
    case "\$a" in
        -n)
            i=\$((i + 1))
            cur="\${!i:-}"
            case "\$cur" in
                -*)
                    echo "NEG \$*" >> "$BSD_HEAD_LOG"
                    echo "head: illegal line count -- \$cur" >&2
                    exit 1
                    ;;
            esac
            ;;
    esac
    i=\$((i + 1))
done
exec "$REAL_HEAD" "\$@"
BSDHEAD
chmod +x "$BSD_STUB_DIR/head"

# Guard: does the stub take effect at all? Otherwise the cases below would be worthless.
if printf 'a\nb\nc\n' | PATH="$BSD_STUB_DIR:$PATH" head -n -1 >/dev/null 2>&1; then
    fail "case BSD-HEAD: the BSD stub has no effect — a negative count went through, the test measures nothing"
fi
# The guard probe above wrote itself into the log. From here on only what
# the cut path touches counts.
: > "$BSD_HEAD_LOG"

# The cut path itself runs without head and returns rc 0 — even on empty
# input (poll.sh runs under set -euo pipefail). This is exactly where the
# old `head -n -N` aborted with rc 1.
if ! empty_out=$(printf '' | PATH="$BSD_STUB_DIR:$PATH" _cpo_drop_last_lines 5); then
    fail "case BSD-HEAD: _cpo_drop_last_lines aborts on empty input under set -euo pipefail"
fi
[ -z "$empty_out" ] || fail "case BSD-HEAD: empty input must give empty output, was '$empty_out'"

# C12: submitted nudge (echo in the history, box empty). Must stay "0" under
# BSD head — the history match must not die on the negative head.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-submitted.txt"
PASTE_PRE_COLLAPSE_COUNT=0
out=$(PATH="$BSD_STUB_DIR:$PATH" classify_paste_outcome "$msg_b1")
[ "$out" = "0" ] || fail "case BSD-HEAD: submitted nudge (fingerprint in the history) must be 0 under BSD head, was '$out' — the old code reported 1 here and re-delivered the paste"

# C12b: the same paste in the collapse-marker form (marker in the history,
# box empty) — the second interface in the marker path. Without it the
# `body_markers` call would stay unchecked; in the old code it ran into the
# negative head just the same and returned "1" instead of "0".
pane_bsd_marker=$(mktemp)
sed "s|^● ${WATCHDOG_LINE}.*|> [Pasted text #1 +6 lines]|; s|${CARD_TAIL}.*||" \
    "$FIX_DIR/claude-24-unsubmitted.txt" > "$pane_bsd_marker"
grep -qF '[Pasted text' "$pane_bsd_marker" \
    || fail "case BSD-HEAD: fixture setup broken — marker did not land in the history"
export TMUX_STUB_PANE_FILE="$pane_bsd_marker"
PASTE_PRE_COLLAPSE_COUNT=0
out=$(PATH="$BSD_STUB_DIR:$PATH" classify_paste_outcome "$msg_b1")
[ "$out" = "0" ] || fail "case BSD-HEAD: collapse marker in the history must be 0 under BSD head, was '$out' (old code: 1)"

# C13: not a single negative head call may have reached the cut path.
# This distinguishes "accidentally green" from "head is gone there": the
# old `head -n -N` landed in the stub twice per classification (body and
# body_markers) and then shows up as a NEG line in the log.
neg_hits=$(grep -c '^NEG ' "$BSD_HEAD_LOG" 2>/dev/null || true)
[ -n "$neg_hits" ] || neg_hits=0
[ "$neg_hits" = "0" ] \
    || fail "case BSD-HEAD: $neg_hits negative head calls in the cut path — the GNU-only count is back: $(cat "$BSD_HEAD_LOG")"

# ── pane_in_interrupted_dialog (sourced from poll.sh, functions only) ──────
# poll.sh sources $POLL_LIB_DIR/{turn-state,ui-detect,context-detect}.sh even in
# SOURCE_ONLY mode. Point POLL_LIB_DIR at the REAL mc-agent-base lib (so
# paste_and_submit finds classify_paste_outcome) with turn-state/ui-detect/
# context-detect stubbed — this test only exercises pane/tmux heuristics.
POLL_LIB_DIR="$TMUX_STUB_DIR/lib"
mkdir -p "$POLL_LIB_DIR"
cp "$REPO_ROOT/docker/mc-agent-base/lib/paste-verify.sh" "$POLL_LIB_DIR/paste-verify.sh"
for _lib in turn-state ui-detect context-detect; do
    : > "$POLL_LIB_DIR/$_lib.sh"
done
POLL_SH_SOURCE_ONLY=1 source "$POLL"

# Case P1: post-interrupt dialog in the tail → 0 (true): NOT a clean prompt
pane_p1=$(mktemp)
printf '✻ Cogitated for 12s\nInterrupted · What should Claude do instead?\n❯ \n' > "$pane_p1"
export TMUX_STUB_PANE_FILE="$pane_p1"
if ! pane_in_interrupted_dialog "${SESSION_NAME}:0"; then
    fail "case P1: Interrupted dialog in tail must be detected"
fi

# Case P2: old dialog scrolled OUT of the tail → 1 (false): paste may proceed
pane_p2=$(mktemp)
printf 'Interrupted · What should Claude do instead?\n✻ Turn done\n' > "$pane_p2"
for i in $(seq 1 20); do echo "later line $i" >> "$pane_p2"; done
echo "❯ " >> "$pane_p2"
export TMUX_STUB_PANE_FILE="$pane_p2"
if pane_in_interrupted_dialog "${SESSION_NAME}:0"; then
    fail "case P2: dialog scrolled out of tail must NOT block the paste"
fi

# Case P3: normal idle pane → 1 (false)
pane_p3=$(mktemp)
printf '────\n❯ \n────\n  bypass permissions on\n' > "$pane_p3"
export TMUX_STUB_PANE_FILE="$pane_p3"
if pane_in_interrupted_dialog "${SESSION_NAME}:0"; then
    fail "case P3: normal idle pane must not be flagged as interrupted dialog"
fi

# Case P4 (W2, review PR #529, round 3 — regression probe): quoted dialog text
# FAR up in the visible history (not directly above the composer box),
# the box itself shows a normal idle prompt. With the old unanchored
# 15-line window the quote matches anyway and the gate wrongly holds —
# exactly the case from the review (a card text that quotes the dialog
# sentence, like this one). 15 lines in total, so that -S -15 returns the whole fixture.
pane_p4=$(mktemp)
{
    echo "Aeltere Zeile im sichtbaren Verlauf"
    echo "Kartentext-Zitat: \"Interrupted · What should Claude do instead?\" beschreibt den Dialog"
    for i in 1 2 3 4 5 6 7 8 9 10; do echo "filler $i"; done
    echo "────"
    echo "❯ "
    echo "────"
} > "$pane_p4"
[ "$(wc -l < "$pane_p4")" -eq 15 ] || fail "case P4: Fixture-Aufbau kaputt — erwartet 15 Zeilen, war $(wc -l < "$pane_p4")"
export TMUX_STUB_PANE_FILE="$pane_p4"
if pane_in_interrupted_dialog "${SESSION_NAME}:0"; then
    fail "case P4: quoted dialog text far above the composer box must not hold the gate — anchor missing or not effective"
fi

# ── Case 4 (14.09.2026, live): pane_in_survey_dialog / pane_in_model_picker ──
# Feedback survey ("1: Bad  2: Fine  3: Good  0: Dismiss") and model picker
# ("Enter to confirm") cover the input field just like the interrupted
# dialog, but need a DIFFERENT, safe reaction (see paste_and_submit
# below) instead of a blind Enter. Fixtures are built from the same 24-line
# skeleton as claude-24-{submitted,unsubmitted}.txt (real box
# structure, no filler text) — a REAL recording of the survey dialog was not
# available when this fix was built (no access to the container), the
# wording comes 1:1 from the card observation of 14.09.2026.

# Case S1: survey dialog in the composer window is detected.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-survey.txt"
if ! pane_in_survey_dialog "${SESSION_NAME}:0"; then
    fail "case S1: survey dialog (1: Bad .. 0: Dismiss) must be recognised"
fi

# Case S2: normal, submitted pane (no dialog) must not match.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-submitted.txt"
if pane_in_survey_dialog "${SESSION_NAME}:0"; then
    fail "case S2: submitted pane without a dialog must not trigger pane_in_survey_dialog"
fi

# Case S3 (regression probe like P4): survey text quoted FAR up in the history,
# box shows a normal idle prompt — must not match, otherwise a card
# text that quotes this sentence (e.g. this one) wrongly holds the gate.
pane_s3=$(mktemp)
{
    echo "Kartentext-Zitat: \"1: Bad   2: Fine   3: Good   0: Dismiss\" beschreibt den Dialog"
    for i in 1 2 3 4 5 6 7 8 9 10 11; do echo "filler $i"; done
    echo "────"
    echo "❯ "
    echo "────"
} > "$pane_s3"
[ "$(wc -l < "$pane_s3")" -eq 15 ] || fail "case S3: Fixture-Aufbau kaputt — erwartet 15 Zeilen, war $(wc -l < "$pane_s3")"
export TMUX_STUB_PANE_FILE="$pane_s3"
if pane_in_survey_dialog "${SESSION_NAME}:0"; then
    fail "case S3: quoted survey text far above the composer box must not match"
fi

# Case S4 (sabotage probe): only ONE of the two anchors ("0: Dismiss") without the
# other ("N: Bad/Fine/Good") must NOT suffice — otherwise every
# unrelated "0: something" line (e.g. a menu entry) would wrongly count as a
# survey. If this probe does not hold, S1 only measures a single loose
# string instead of the dialog shape.
pane_s4=$(mktemp)
{
    for i in 1 2 3 4 5 6 7 8 9 10; do echo "filler $i"; done
    echo "0: Dismiss this panel (unrelated menu, not a survey)"
    echo "────"
    echo "❯ "
    echo "────"
} > "$pane_s4"
export TMUX_STUB_PANE_FILE="$pane_s4"
if pane_in_survey_dialog "${SESSION_NAME}:0"; then
    fail "case S4: '0: Dismiss' alone (without a 1:/2:/3: option line) must not count as a survey"
fi

# Case M1: Modell-Picker ("Enter to confirm") im Composer-Fenster erkannt.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-model-picker.txt"
if ! pane_in_model_picker "${SESSION_NAME}:0"; then
    fail "case M1: model picker (Enter to confirm) must be recognised"
fi

# Case M2: normal pane without a picker must not match.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-submitted.txt"
if pane_in_model_picker "${SESSION_NAME}:0"; then
    fail "case M2: submitted pane without a picker must not trigger pane_in_model_picker"
fi

# ── Case 5 (15.09.2026, overnight): pane_in_effort_dialog ───────────────────
# The "Change effort level?" dialog covers the input field; the highlighted
# option is "1. Yes, switch to medium" = the expensive switch, so the
# dismiss key must be "2" (No, go back), never Enter. Fixture wording 1:1
# from the card observation of 15.09.2026.

# Case E1: effort dialog in the composer window is detected.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-effort-dialog.txt"
if ! pane_in_effort_dialog "${SESSION_NAME}:0"; then
    fail "case E1: effort dialog (Change effort level? .. No, go back) must be recognised"
fi

# Case E2: a normal, submitted pane must not match.
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-submitted.txt"
if pane_in_effort_dialog "${SESSION_NAME}:0"; then
    fail "case E2: submitted pane without a dialog must not trigger pane_in_effort_dialog"
fi

# Case E3 (sabotage probe): ONLY the title without an option line must not
# suffice — otherwise every card text that quotes "Change effort level"
# counts as an open dialog (the same trap as P4/S3).
pane_e3=$(mktemp)
{
    for i in 1 2 3 4 5 6 7 8 9 10; do echo "filler $i"; done
    echo "Card text: 'Change effort level?' describes the dialog, option line missing"
    echo "────"
    echo "❯ "
    echo "────"
} > "$pane_e3"
export TMUX_STUB_PANE_FILE="$pane_e3"
if pane_in_effort_dialog "${SESSION_NAME}:0"; then
    fail "case E3: 'Change effort level' alone (without 'No, go back') must not count as an effort dialog"
fi

# Case E4 (sabotage probe, opposite direction): ONLY the option line without a title
# must not suffice — "No, go back" is too generic for a sole
# anchor.
pane_e4=$(mktemp)
{
    for i in 1 2 3 4 5 6 7 8 9 10; do echo "filler $i"; done
    echo "  2. No, go back and revisit the earlier step (unrelated, not a dialog)"
    echo "────"
    echo "❯ "
    echo "────"
} > "$pane_e4"
export TMUX_STUB_PANE_FILE="$pane_e4"
if pane_in_effort_dialog "${SESSION_NAME}:0"; then
    fail "case E4: 'No, go back' alone (without 'Change effort level') must not count as an effort dialog"
fi

# ── B2-1 (review PR #529, round 3): wait_for_clean_prompt must also USE the
# gate from pane_in_interrupted_dialog (poll.sh:296) — P1-P3 above only test
# the isolated function, not the wiring. If the call drops out in a
# later refactor, detect_pane_ui still matches inside the dialog (box
# glyphs/❯ are visible) and wait_for_clean_prompt wrongly releases —
# exactly the live case of 12.09. detect_pane_ui() is not available in this test file from
# the (stubbed-empty) ui-detect.sh, so it is re-defined locally here.
detect_pane_ui() { echo claude; }
READY_TIMEOUT_SEC=1
READY_POLL_INTERVAL_SEC=0

# Case G1 (sabotage probe): the pane shows the interrupted dialog on EVERY poll
# (the stub returns the same content constantly) — wait_for_clean_prompt must not
# release, it must give up with rc 1 after READY_TIMEOUT_SEC. If the
# gate condition (poll.sh:296-299) is removed, the function goes straight on to
# detect_pane_ui and wrongly returns 0.
export TMUX_STUB_PANE_FILE="$pane_p1"
rc=0
wait_for_clean_prompt || rc=$?
[ "$rc" = "1" ] || fail "case G1: wait_for_clean_prompt must return rc 1 in the interrupted dialog (gate holds), was '$rc' — pane_in_interrupted_dialog is not used"

# Case G2: idle pane without a dialog releases immediately, PANE_UI_DETECTED is set.
PANE_UI_DETECTED=""
export TMUX_STUB_PANE_FILE="$pane_p3"
rc=0
wait_for_clean_prompt || rc=$?
[ "$rc" = "0" ] || fail "case G2: wait_for_clean_prompt must return rc 0 on an idle pane, was '$rc'"
[ "$PANE_UI_DETECTED" = "claude" ] || fail "case G2: PANE_UI_DETECTED must be set on release, was '$PANE_UI_DETECTED'"

# ── Case 4: wait_for_clean_prompt dismisses known dialogs instead of just
# waiting or blindly pasting fail-open. Proof on the REAL pane state
# before/after (not only on the return value): before the dismiss
# capture-pane shows the dialog, afterwards the cleared idle prompt — see
# TMUX_STUB_DISMISS_KEY/_MARKER/_AFTER_FILE in the stub above.

# Case G3: survey dialog — the gate does not just wait but sends '0'
# (dismiss), then releases as soon as the pane shows idle afterwards.
TMUX_STUB_DISMISS_MARKER=$(mktemp -u)
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-survey.txt"
export TMUX_STUB_PANE_FILE_AFTER="$FIX_DIR/claude-24-idle-after-dismiss.txt"
export TMUX_STUB_DISMISS_KEY="0"
export TMUX_STUB_DISMISS_MARKER
export TMUX_KEYS_LOG=$(mktemp)
: > "$TMUX_KEYS_LOG"
READY_TIMEOUT_SEC=3
PANE_UI_DETECTED=""
# Before: the stub must really show the dialog (check the test setup, not
# only the behaviour of the function).
pane_before=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S -15)
echo "$pane_before" | grep -q '0: Dismiss' \
    || fail "case G3: test setup broken — stub does not show the survey dialog as 'before'"
rc=0
wait_for_clean_prompt || rc=$?
[ "$rc" = "0" ] || fail "case G3: wait_for_clean_prompt must release after the dismiss, was rc='$rc'"
grep -qE '^send-keys .* 0$' "$TMUX_KEYS_LOG" \
    || fail "case G3: '0' (dismiss) was not sent: $(cat "$TMUX_KEYS_LOG")"
# After: the pane the function saw last no longer shows a
# dialog — the actual before/after proof.
pane_after=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S -15)
echo "$pane_after" | grep -q '0: Dismiss' \
    && fail "case G3: pane STILL shows the survey dialog although wait_for_clean_prompt reports rc=0 — before/after contradict each other"
unset TMUX_KEYS_LOG TMUX_STUB_DISMISS_KEY TMUX_STUB_DISMISS_MARKER TMUX_STUB_PANE_FILE_AFTER

# Case G4: Modell-Picker — dieselbe Zusicherung, andere Taste (Enter/-H 0d).
TMUX_STUB_DISMISS_MARKER=$(mktemp -u)
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-model-picker.txt"
export TMUX_STUB_PANE_FILE_AFTER="$FIX_DIR/claude-24-idle-after-dismiss.txt"
export TMUX_STUB_DISMISS_KEY="0d"
export TMUX_STUB_DISMISS_MARKER
export TMUX_KEYS_LOG=$(mktemp)
: > "$TMUX_KEYS_LOG"
READY_TIMEOUT_SEC=3
PANE_UI_DETECTED=""
rc=0
wait_for_clean_prompt || rc=$?
[ "$rc" = "0" ] || fail "case G4: wait_for_clean_prompt must release after the model-picker dismiss, was rc='$rc'"
grep -q -- '-H 0d$' "$TMUX_KEYS_LOG" \
    || fail "case G4: Enter (confirm default) was not sent: $(cat "$TMUX_KEYS_LOG")"
pane_after_m=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S -15)
echo "$pane_after_m" | grep -q 'Enter to confirm' \
    && fail "case G4: pane STILL shows the model picker although wait_for_clean_prompt reports rc=0"
unset TMUX_KEYS_LOG TMUX_STUB_DISMISS_KEY TMUX_STUB_DISMISS_MARKER TMUX_STUB_PANE_FILE_AFTER
READY_TIMEOUT_SEC=1
# Case E5 (wiring): wait_for_clean_prompt must send '2' in the effort dialog
# — NOT Enter — and release afterwards as soon as the pane no longer shows the
# dialog. Proof on the keys log and the before/after capture,
# as with G3/G4. If the wiring is gone, the function either does not release in the dialog at all
# or (worse) pastes fail-open with Enter into
# the dialog.
TMUX_STUB_DISMISS_MARKER=$(mktemp -u)
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-effort-dialog.txt"
export TMUX_STUB_PANE_FILE_AFTER="$FIX_DIR/claude-24-idle-after-dismiss.txt"
export TMUX_STUB_DISMISS_KEY="2"
export TMUX_STUB_DISMISS_MARKER
export TMUX_KEYS_LOG=$(mktemp)
: > "$TMUX_KEYS_LOG"
READY_TIMEOUT_SEC=3
PANE_UI_DETECTED=""
pane_before_e=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S -15)
echo "$pane_before_e" | grep -q 'Change effort level' \
    || fail "case E5: test setup broken — stub does not show the effort dialog as 'before'"
rc=0
wait_for_clean_prompt || rc=$?
[ "$rc" = "0" ] || fail "case E5: wait_for_clean_prompt must release after the effort dismiss, was rc='$rc'"
grep -qE '^send-keys .* 2$' "$TMUX_KEYS_LOG" \
    || fail "case E5: '2' (No, go back) was not sent: $(cat "$TMUX_KEYS_LOG")"
grep -q -- '-H 0d' "$TMUX_KEYS_LOG" \
    && fail "case E5: Enter was sent into the effort dialog — the highlighted option '1. Yes, switch to medium' would have triggered the expensive switch: $(cat "$TMUX_KEYS_LOG")"
pane_after_e=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S -15)
echo "$pane_after_e" | grep -q 'Change effort level' \
    && fail "case E5: pane STILL shows the effort dialog although wait_for_clean_prompt reports rc=0"
unset TMUX_KEYS_LOG TMUX_STUB_DISMISS_KEY TMUX_STUB_DISMISS_MARKER TMUX_STUB_PANE_FILE_AFTER
READY_TIMEOUT_SEC=1

unset -f detect_pane_ui

# ── Bug B3: the loud path ───────────────────────────────────────────────────
# If the text is still in the field after the second Enter, poll.sh must NOT
# carry on silently. Two things are required: a comment on the card AND a
# status edge to blocked (only that starts the lead triage). Here
# report_blocker is stubbed and it is checked that paste_and_submit calls it with the
# right card and returns 2.
export MC_API_URL="http://stub" MC_TOKEN="stub"
PASTE_VERIFY_DELAY_SEC=0
PASTE_RETRY_DELAY_SEC=0
PASTE_MAX_ATTEMPTS=1
READY_TIMEOUT_SEC=0
CURRENT_TASK_ID="stale-task"
CURRENT_BOARD_ID="stale-board"
BLOCKER_LOG=$(mktemp)
report_blocker() { echo "report_blocker task=$1 source=${4:-} detail=$3" >> "$BLOCKER_LOG"; CURRENT_TASK_ID=""; CURRENT_BOARD_ID=""; }
classify_paste_outcome() { echo "2"; }
wait_for_clean_prompt() { PANE_UI_DETECTED="claude"; return 0; }
log() { :; }

msg_e1=$(mktemp)
printf '%s\n' "$CARD_TAIL" > "$msg_e1"

# ── B2-2 (review PR #529, round 3): the second Enter (poll.sh:456, in the
# outcome=2 branch) is the self-healing path that makes the human superfluous.
# E1/E2/E3 below stub classify_paste_outcome to a constant "2" —
# that pins only the escalation, neither that a second Enter is sent
# at all nor the more frequent good outcome (rescue by the second Enter).
#
# Case E0: classify_paste_outcome returns "2" on the FIRST call (in the field,
# not submitted), "0" on the SECOND (after the rescue Enter) — the typical
# rescue case from poll.sh:458-461. rc must be 0, report_blocker must NOT
# run, and the keys log must contain TWO submits (`-H 0d`) — the rc alone
# does not catch a deleted line 456 (the second classify call returns
# "0" regardless of whether it was really submitted), the submit count does.
# classify_paste_outcome is called via `outcome=$(classify_paste_outcome ...)`
# — every command substitution forks a subshell, so a simple
# counter variable would restart at 0 on every call. The counter
# therefore lives in a file, as BLOCKER_LOG/TMUX_KEYS_LOG already show.
e0_count_file=$(mktemp)
echo 0 > "$e0_count_file"
classify_paste_outcome() {
    local n
    n=$(($(cat "$e0_count_file") + 1))
    echo "$n" > "$e0_count_file"
    [ "$n" = "1" ] && echo 2 || echo 0
}
export TMUX_KEYS_LOG=$(mktemp)
: > "$TMUX_KEYS_LOG"
: > "$BLOCKER_LOG"
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "0" ] || fail "case E0: paste_and_submit must return 0 after the rescuing second Enter, was '$rc'"
[ ! -s "$BLOCKER_LOG" ] || fail "case E0: the rescue case must not trigger report_blocker: $(cat "$BLOCKER_LOG")"
e0_submits=$(grep -c -- '-H 0d$' "$TMUX_KEYS_LOG" 2>/dev/null || true)
[ "$e0_submits" = "2" ] || fail "case E0: erwartet zwei Submits (normales + rettendes zweites Enter) im Keys-Log, waren '$e0_submits': $(cat "$TMUX_KEYS_LOG")"
unset TMUX_KEYS_LOG
classify_paste_outcome() { echo "2"; }

# Case E1: dispatch path — the escalation must hit the card JUST pasted,
# not the previous one still in CURRENT_TASK_ID.
PASTE_ESCALATION_TASK_ID="fresh-task"
PASTE_ESCALATION_BOARD_ID="fresh-board"
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "2" ] || fail "case E1: paste_and_submit must return 2 (card blocked), was '$rc'"
grep -q "task=fresh-task" "$BLOCKER_LOG" || fail "case E1: escalation hit the wrong card: $(cat "$BLOCKER_LOG")"
grep -q "source=poll.sh paste_and_submit" "$BLOCKER_LOG" || fail "case E1: source identifier missing: $(cat "$BLOCKER_LOG")"

# Case U1 (opposite direction, protective effect of #581): an UNKNOWN dialog in the
# pane must NOT be clicked away — no '0', no '2', no extra enter —
# but must escalate loudly (report_blocker, rc 2). The pane shows a
# foreign two-option dialog ("Trust this folder?") that NO
# pane_in_* detector matches: the detection list only closes over what is known.
pane_u1=$(mktemp)
{
    for i in 1 2 3 4 5 6 7 8; do echo "filler $i"; done
    echo "Do you trust the files in this folder?"
    echo "\xe2\x9d\xaf 1. Yes, proceed"
    echo "  2. No, exit"
    echo "────"
    echo "❯ ${CARD_TAIL}"
    echo "────"
    echo "  ⏵⏵ bypass permissions on"
} > "$pane_u1"
export TMUX_STUB_PANE_FILE="$pane_u1"
TMUX_KEYS_LOG_U1=$(mktemp)
: > "$TMUX_KEYS_LOG_U1"
export TMUX_KEYS_LOG="$TMUX_KEYS_LOG_U1"
: > "$BLOCKER_LOG"
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "2" ] || fail "case U1: unknown dialog must escalate (rc 2), was '$rc'"
grep -q "task=fresh-task" "$BLOCKER_LOG" || fail "case U1: escalation missing: $(cat "$BLOCKER_LOG")"
grep -qE '^send-keys .* 2$' "$TMUX_KEYS_LOG_U1" \
    && fail "case U1: '2' was sent for an UNKNOWN dialog — dismissing may only run for recognised dialogs: $(cat "$TMUX_KEYS_LOG_U1")"
grep -qE '^send-keys .* 0$' "$TMUX_KEYS_LOG_U1" \
    && fail "case U1: '0' was sent for an UNKNOWN dialog: $(cat "$TMUX_KEYS_LOG_U1")"
u1_submits=$(grep -c -- '-H 0d$' "$TMUX_KEYS_LOG_U1" 2>/dev/null || true)
[ "$u1_submits" = "2" ] || fail "case U1: erwartet genau zwei Submit-Enters, waren '$u1_submits': $(cat "$TMUX_KEYS_LOG_U1")"
unset TMUX_STUB_PANE_FILE TMUX_KEYS_LOG
unset TMUX_KEYS_LOG_U1

# Case E2: without an escalation override it falls back to the running card.
: > "$BLOCKER_LOG"
PASTE_ESCALATION_TASK_ID=""
PASTE_ESCALATION_BOARD_ID=""
CURRENT_TASK_ID="running-task"
CURRENT_BOARD_ID="running-board"
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "2" ] || fail "case E2: paste_and_submit must return 2, was '$rc'"
grep -q "task=running-task" "$BLOCKER_LOG" || fail "case E2: fallback to CURRENT_TASK_ID missing: $(cat "$BLOCKER_LOG")"

# Case E3: without a known card there is nothing to block — but it still
# does not carry on silently.
#
# W2 (review PR #529): this case used to return 2 as well. The
# dispatch caller (poll.sh, branch `paste_rc = 2`) then logs "card was
# blocked and reported to the lead" — a statement that was demonstrably
# false here: without a card neither the comment nor the status edge runs, and the
# escape lives in report_blocker, so it did not run either. The test now pins
# the honest contract: rc 1 (= not delivered, NOTHING escalated), no
# report_blocker, but the field is still cleared.
: > "$BLOCKER_LOG"
CURRENT_TASK_ID=""
CURRENT_BOARD_ID=""
PASTE_ESCALATION_TASK_ID=""
PASTE_ESCALATION_BOARD_ID=""
export TMUX_KEYS_LOG=$(mktemp)
: > "$TMUX_KEYS_LOG"
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "1" ] || fail "case E3: without a card paste_and_submit must return 1 (nothing escalated), was '$rc' — with 2 the caller claims a blockade that never happened"
[ ! -s "$BLOCKER_LOG" ] || fail "case E3: without a card report_blocker must not run: $(cat "$BLOCKER_LOG")"
grep -q 'Escape' "$TMUX_KEYS_LOG" \
    || fail "case E3: without a card the field must still be cleared via Escape — otherwise the next paste attaches to the leftover text: $(cat "$TMUX_KEYS_LOG")"
unset TMUX_KEYS_LOG

# ── Case 4: paste_and_submit "third attempt" — dismiss a known dialog
# instead of escalating (and keep escalating for an UNKNOWN state). All
# three cases share the same stateful classify_paste_outcome mock as
# E0 above: 1st/2nd call "2" (stuck in the field), 3rd call (only reached
# when a dialog was recognised) "0".

# Case D1: survey dialog — dismiss is '0', NO third Enter.
d1_count=$(mktemp); echo 0 > "$d1_count"
classify_paste_outcome() {
    local n; n=$(($(cat "$d1_count") + 1)); echo "$n" > "$d1_count"
    [ "$n" -le 2 ] && echo 2 || echo 0
}
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-survey.txt"
export TMUX_KEYS_LOG=$(mktemp); : > "$TMUX_KEYS_LOG"
: > "$BLOCKER_LOG"
CURRENT_TASK_ID="task-d1"; CURRENT_BOARD_ID="board-d1"
PASTE_ESCALATION_TASK_ID=""; PASTE_ESCALATION_BOARD_ID=""
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "0" ] || fail "case D1: Umfrage-Dismiss haette den Nudge absenden muessen, rc='$rc'"
[ ! -s "$BLOCKER_LOG" ] || fail "case D1: the rescuing survey case must not trigger report_blocker: $(cat "$BLOCKER_LOG")"
grep -qE '^send-keys .* 0$' "$TMUX_KEYS_LOG" \
    || fail "case D1: '0' (dismiss) was not sent on the third attempt: $(cat "$TMUX_KEYS_LOG")"
d1_enters=$(grep -c -- '-H 0d$' "$TMUX_KEYS_LOG" 2>/dev/null || true)
[ "$d1_enters" = "2" ] || fail "case D1: expected exactly two Enters (original + rescuing second) — the dismiss itself is NOT an Enter, were '$d1_enters': $(cat "$TMUX_KEYS_LOG")"
unset TMUX_KEYS_LOG

# Case D2: Modell-Picker — Dismiss ist Enter (Standard bestaetigen), also ein
# DRITTES '-H 0d' zusaetzlich zu den beiden normalen Submits.
d2_count=$(mktemp); echo 0 > "$d2_count"
classify_paste_outcome() {
    local n; n=$(($(cat "$d2_count") + 1)); echo "$n" > "$d2_count"
    [ "$n" -le 2 ] && echo 2 || echo 0
}
export TMUX_STUB_PANE_FILE="$FIX_DIR/claude-24-model-picker.txt"
export TMUX_KEYS_LOG=$(mktemp); : > "$TMUX_KEYS_LOG"
: > "$BLOCKER_LOG"
CURRENT_TASK_ID="task-d2"; CURRENT_BOARD_ID="board-d2"
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "0" ] || fail "case D2: Modell-Picker-Dismiss haette den Nudge absenden muessen, rc='$rc'"
[ ! -s "$BLOCKER_LOG" ] || fail "case D2: the rescuing model-picker case must not trigger report_blocker: $(cat "$BLOCKER_LOG")"
d2_enters=$(grep -c -- '-H 0d$' "$TMUX_KEYS_LOG" 2>/dev/null || true)
[ "$d2_enters" = "3" ] || fail "case D2: erwartet drei Submits (Original + rettendes zweites + Modell-Picker-Bestaetigung), waren '$d2_enters': $(cat "$TMUX_KEYS_LOG")"
unset TMUX_KEYS_LOG

# Case D3 (sabotage/regression probe): WITHOUT a recognisable dialog the new
# code must NOT intervene — the existing escalation (comment + blocked) must
# fire unchanged, no '0' and no third Enter. classify_paste_outcome
# aborts itself if it is called a third time — that would only be
# the case if the new code wrongly "recognised" a dialog.
d3_count=$(mktemp); echo 0 > "$d3_count"
classify_paste_outcome() {
    local n; n=$(($(cat "$d3_count") + 1)); echo "$n" > "$d3_count"
    [ "$n" -le 2 ] || fail "case D3: classify_paste_outcome called a third time — the new code wrongly recognised a dialog although the pane shows none"
    echo 2
}
export TMUX_STUB_PANE_FILE="$pane_c3"  # "totally unrelated pane content" (Case C3) — no dialog, no composer anchor
export TMUX_KEYS_LOG=$(mktemp); : > "$TMUX_KEYS_LOG"
: > "$BLOCKER_LOG"
PASTE_ESCALATION_TASK_ID="task-d3"; PASTE_ESCALATION_BOARD_ID="board-d3"
rc=0
paste_and_submit "$msg_e1" || rc=$?
[ "$rc" = "2" ] || fail "case D3: without a recognisable dialog it must still escalate (rc 2), was '$rc'"
grep -q "task=task-d3" "$BLOCKER_LOG" || fail "case D3: Eskalation ist ausgeblieben: $(cat "$BLOCKER_LOG")"
grep -qE '^send-keys .* 0$' "$TMUX_KEYS_LOG" \
    && fail "case D3: wrongly sent a '0' (dismiss) although no survey dialog is in the pane: $(cat "$TMUX_KEYS_LOG")"
d3_enters=$(grep -c -- '-H 0d$' "$TMUX_KEYS_LOG" 2>/dev/null || true)
[ "$d3_enters" = "2" ] || fail "case D3: still exactly two Enters expected (no additional model-picker Enter), were '$d3_enters': $(cat "$TMUX_KEYS_LOG")"
unset TMUX_KEYS_LOG

# ── W1: the source label must reach the lead triage ─────────────────────────
# The comment already carried the label, but the status PATCH did not — there
# "poll.sh turn-state auto-detection" was hard-wired. The triage reads exactly the
# blocker_question, and for a nudge blocker it therefore said
# the opposite of what the label was built for.
#
# No source grep, but the real path: report_blocker runs unchanged
# against a local HTTP server that records the comment POST and the status PATCH.
# We check the body that was ACTUALLY sent.
w1_dir=$(mktemp -d)
w1_port=$(python3 -c "import socket; s=socket.socket(); s.bind(('127.0.0.1',0)); print(s.getsockname()[1]); s.close()")
python3 - "$w1_dir" "$w1_port" <<'W1SRV' &
import json, sys, http.server
out_dir, port = sys.argv[1], int(sys.argv[2])
class H(http.server.BaseHTTPRequestHandler):
    def _rec(self, kind):
        n = int(self.headers.get('Content-Length') or 0)
        body = self.rfile.read(n).decode()
        with open(f"{out_dir}/{kind}.json", "w") as f:
            f.write(body)
        self.send_response(200); self.end_headers(); self.wfile.write(b'{}')
    def do_POST(self): self._rec("comment")
    def do_PATCH(self): self._rec("patch")
    def log_message(self, *a): pass
http.server.HTTPServer(('127.0.0.1', port), H).serve_forever()
W1SRV
w1_srv_pid=$!
# Wait for the port instead of sleeping blindly — a fixed sleep makes the test
# flaky on slow CI.
for _ in $(seq 1 50); do
    python3 -c "import socket,sys; s=socket.socket();
sys.exit(0) if s.connect_ex(('127.0.0.1', $w1_port)) == 0 else sys.exit(1)" 2>/dev/null && break
    sleep 0.1
done

(
    # Own shell: the REAL report_blocker is meant to run here, not the stub
    # from the B3 block above.
    set -uo pipefail
    POLL_SH_SOURCE_ONLY=1 source "$POLL"
    MC_API_URL="http://127.0.0.1:$w1_port"
    MC_TOKEN="stub-token"
    SESSION_NAME="testsession"
    CURRENT_BOARD_ID="board-1"
    CURRENT_TASK_ID="task-1"
    log() { :; }
    reset_turn_signal() { :; }
    TASK_LOCK_FILE=$(mktemp)
    report_blocker "task-1" "Nudge blieb unabgesendet im Eingabefeld" "detail-text" "poll.sh paste_and_submit"
) || fail "case W1: report_blocker aborted"

kill "$w1_srv_pid" 2>/dev/null || true
wait "$w1_srv_pid" 2>/dev/null || true

[ -s "$w1_dir/patch.json" ] || fail "case W1: no status PATCH arrived — the test measures nothing"
w1_q=$(python3 -c "import json,sys; print(json.load(open(sys.argv[1]))['blocker_question'])" "$w1_dir/patch.json")
case "$w1_q" in
    *"poll.sh paste_and_submit"*) : ;;
    *) fail "case W1: blocker_question does not carry the source label — the triage reads exactly this field. Was: '$w1_q'" ;;
esac
case "$w1_q" in
    *"turn-state"*) fail "case W1: blocker_question still claims turn-state although the nudge path escalated: '$w1_q'" ;;
    *) : ;;
esac
[ -s "$w1_dir/comment.json" ] || fail "case W1: no blocker comment arrived"
grep -qF 'poll.sh paste_and_submit' "$w1_dir/comment.json" \
    || fail "case W1: comment does not carry the source label: $(cat "$w1_dir/comment.json")"

# ── A text that is found is found, however the reader stops (23.12.2026) ─────
# `echo "$text" | grep -q x` under `pipefail`: grep stops reading at the first
# hit, echo can then die of SIGPIPE (141), and the whole counts as "not found".
# In bash 5.2 the open dialog was not seen in a few of 5,000 checks, and the gate
# let a paste through. With more text behind the hit than a pipe holds it happens
# every time: that is what these cases use.
(
    set +e
    LONG=$(head -c 200000 /dev/zero | tr '\0' 'x')
    pane_s=$(mktemp)
    export TMUX_STUB_PANE_FILE="$pane_s"
    seen() { # name, function, pane text…
        name=$1 look=$2; shift 2
        printf '%s\n' "$@" "$LONG" > "$pane_s"
        "$look" "${SESSION_NAME}:0" || fail "case S-$name: it stands in the pane and is not seen"
    }
    seen interrupted pane_in_interrupted_dialog 'Interrupted · What should Claude do instead?'
    seen survey pane_in_survey_dialog '1: Bad   2: Fine   3: Good   0: Dismiss'
    seen picker pane_in_model_picker 'Enter to confirm'
    seen effort pane_in_effort_dialog 'Change effort level' '2. No, go back'
    msg_s=$(mktemp); printf 'Fix the watchdog retry logic in poll.sh\n' > "$msg_s"
    printf '%s\n' 'Fix the watchdog retry logic in poll.sh' "$LONG" > "$pane_s"
    PASTE_PROBE_ATTEMPTS=1 PASTE_PROBE_INTERVAL_SEC=0 verify_paste_landed "$msg_s" || fail "case S-landed: the paste is in the pane and counts as lost"
) || exit 1

# And nobody writes it that way again in what decides about a paste.
for file in "$POLL" "$(dirname "$LIB")"/{paste-verify,turn-state,ui-detect}.sh; do
    if found=$(grep -nE '^[^#]*[^|]\|[[:space:]]*grep[^|]*[[:space:]]-[a-zA-Z]*q' "$file"); then
        fail "case S-guard: $file pipes into grep -q, use grep -q … <<< \"\$text\": $found"
    fi
done

echo "PASS: all paste-classify smoke tests"
