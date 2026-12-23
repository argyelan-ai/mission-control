#!/bin/bash
# poll.sh — agent HTTP poll loop (runs in window 1)
# Polls the MC backend for the next task, sends the prompt via tmux paste-buffer to
# interactive openclaude in window 0. The user sees the CLI header + AI answer live.
#
# Single endpoint: GET /agent/me/poll
# Returns one of: cancelled, working, new_task, idle

set -euo pipefail

# Test hook: when poll.sh is sourced (unit tests of the bash functions), only
# define functions — no env requirements, no poll loop. Tests set
# POLL_SH_SOURCE_ONLY=1 and override the tmux/lib helpers after sourcing.
POLL_SH_SOURCE_ONLY="${POLL_SH_SOURCE_ONLY:-0}"
# Lib directory — /home/agent/lib in the container, redirected via ENV in tests.
POLL_LIB_DIR="${POLL_LIB_DIR:-/home/agent/lib}"

if [ "$POLL_SH_SOURCE_ONLY" != "1" ]; then
    : "${MC_API_URL:?MC_API_URL is not set — container misconfigured}"
    : "${MC_TOKEN:?MC_TOKEN is not set — container misconfigured}"
fi

SESSION_NAME="${AGENT_NAME:-agent}"
POLL_INTERVAL="${POLL_INTERVAL:-5}"
HEARTBEAT_INTERVAL=30
LAST_HEARTBEAT=0

# Turn-state tracking (see docker/mc-agent-base/lib/turn-state.sh)
# shellcheck source=lib/turn-state.sh
source "$POLL_LIB_DIR/turn-state.sh"
# UI runtime detection (see docker/mc-agent-base/lib/ui-detect.sh) —
# Bug 14: openclaude breaks on the bracketed-paste end marker, claude-cli needs it.
# shellcheck source=lib/ui-detect.sh
source "$POLL_LIB_DIR/ui-detect.sh"
# Harness-aware context-percent scraper (see docker/mc-agent-base/lib/context-detect.sh)
# — CTX-01 follow-up: heartbeat() used to look ONLY for Claude's `ctx: NN` format,
# so all other harnesses stayed at 0% permanently.
# shellcheck source=lib/context-detect.sh
source "$POLL_LIB_DIR/context-detect.sh"
# Card to which paste_and_submit escalates when a paste stays stuck unsent in the
# input field. Empty => CURRENT_TASK_ID/CURRENT_BOARD_ID. Only the dispatch
# path sets it, because CURRENT_TASK_ID there still holds the PREVIOUS card.
PASTE_ESCALATION_TASK_ID=""
PASTE_ESCALATION_BOARD_ID=""

# Cached runtime UI of tmux window 0. Set by wait_for_clean_prompt() on every
# successful detect, used by paste_and_submit() to decide whether to send the
# `\e[201~` end-marker. Empty until first detection — paste_and_submit treats
# empty as "send marker" (safe default for claude-cli majority).
PANE_UI_DETECTED=""
CURRENT_TASK_ID=""
CURRENT_BOARD_ID=""
LAST_TURN_STATE=""
LAST_ACTIVITY_HASH=""
# Task ID of the task last sent to openclaude via run_task(). Used to
# detect task switches — on a switch /clear fires, on a
# re-dispatch of the same task (review rejection, recovery) the context stays.
LAST_DISPATCHED_TASK_ID=""
LAST_DISPATCHED_ATTEMPT_ID=""   # Dedup-Guard via dispatch_attempt_id (sicherer als task_id)
# Task ID of the last handled stop (idempotency guard against repeated /clear).
LAST_STOPPED_TASK_ID=""
# Epoch seconds of the most recent stop_task_session() — used by run_task() to
# detect "operator stop+restart of the same task within a short window" and
# skip a redundant /clear (the stop already cleared). See Bug 2026-05-12
# ("/clear/clear" injected mid-paste during operator blocked->in_progress flip).
LAST_STOPPED_AT_EPOCH=0
# Window inside which a re-dispatch of the just-stopped task is treated as a
# resume rather than a fresh task switch (no second /clear). 60s covers the
# typical operator round-trip (notice failure -> set blocked -> set in_progress)
# while still triggering a normal /clear for "stopped task that comes back
# minutes later".
QUICK_RESTART_WINDOW_SEC="${QUICK_RESTART_WINDOW_SEC:-60}"
STAGNATION_COUNT=0
# Bug 6 (2026-05-13): threshold raised from 12 (60s) to 36 (180s).
# 60s without a screen change is too aggressive for complex LLM reasoning (Cogitated/
# Crunched phases, long tool calls). Sparky got a false-positive blocker during
# a 12-minute cook. ENV-tunable so the operator
# can set it differently for individual agents (Researcher, Sparky).
STAGNATION_THRESHOLD="${STAGNATION_THRESHOLD:-36}"   # 36 * POLL_INTERVAL (5s) = 180s
# Bug 6 idempotency: dedup marker so poll.sh does not post a blocker again
# every cycle once the threshold is reached. Reset when switching
# to a new CURRENT_TASK_ID.
LAST_BLOCKED_TASK_ID=""
# G6 idempotency (dispatch-path-parity.md line 31/32): one Escape per task
# for a HARD interrupt from the heartbeat control channel, not per
# 30s heartbeat cycle. Reset when switching to a new CURRENT_TASK_ID
# (see run_task()), analogous to LAST_BLOCKED_TASK_ID.
LAST_HARD_INTERRUPT_TASK_ID=""
# Lockfile: poll.sh writes this file as soon as a task is active.
# recycler.sh checks it before an idle kill — prevents a recycle in the middle of a task.
# Stale-lock protection: the recycler checks whether poll.sh is still running (pgrep).
# ENV-overridable for host operation (kimi-host, 2026-07-24): macOS has
# no /home/agent — the host entrypoint sets the path into the agent config dir.
TASK_LOCK_FILE="${TASK_LOCK_FILE:-/home/agent/.task-active.lock}"
# Recycler idle marker (ADR-024): recycler.sh measures "idle" EXCLUSIVELY
# by the mtime of this file. ENV-overridable for the same reasons as
# TASK_LOCK_FILE (host operation without /home/agent, tests on macOS) — default
# byte-identical to the previous literal.
RECYCLER_MARKER_FILE="${RECYCLER_MARKER_FILE:-/home/agent/.claude/last-task.marker}"

# poll-internal prompt files (only poll.sh reads/writes them: run_task pastes
# TASK_PROMPT_FILE, deliver_comments pastes COMMENTS_PROMPT_FILE). In the container
# /tmp is isolated per container; on the host, several poll.sh
# processes share the same /tmp and would overwrite each other's prompt
# — so the host entrypoint redirects them into the agent config dir. Exported
# so the python3 blocks read the paths via os.environ (default = old
# behaviour, byte-identical for the containers).
export TASK_PROMPT_FILE="${TASK_PROMPT_FILE:-/tmp/current_task_prompt.txt}"
export COMMENTS_PROMPT_FILE="${COMMENTS_PROMPT_FILE:-/tmp/new_comments_prompt.txt}"

# W5 (2026-09-13): mc-context.env per host agent instead of a shared /tmp file.
# In the container /tmp is isolated (OUT of scope of this change) — the legacy
# default stays /tmp/mc-context.env, byte-identical to the previous literal.
# On the host all poll.sh loops, bridges AND the agents' mc CLIs share
# the same file: whoever writes last sets TASK_ID and
# X_DISPATCH_ATTEMPT_ID for ALL (evidence 13.09.2026: Hermes' TASK_ID=4c9bb492
# bled into other cards, progress comments landed on the wrong
# card). The host entrypoint (docker/boss-host|kimi-host/entrypoint.sh) therefore
# redirects the path into the agent config dir, like TASK_PROMPT_FILE:
#   MC_CONTEXT_ENV_PATH="$BASE/mc-context.env"
# The mc CLI reads the same variable (mc_cli/config.py:context_env_path) and
# falls back to the legacy path without it — running turns do not break.
export MC_CONTEXT_ENV_PATH="${MC_CONTEXT_ENV_PATH:-/tmp/mc-context.env}"


# Interaction Model 2.0 (comm_v2) — turn-boundary gate for thread messages.
# new_messages from /me/poll (task 4) are NOT pasted immediately: while
# claude is working (turn_state=working) or the prompt is not clean, they land
# in a queue (one file per message, named by seq) and are only flushed in seq order at
# the next turn boundary (idle + clean prompt).
# Only a seq that was actually PASTED (not merely received) is confirmed via
# acked_seq in the next poll — pasting is the consumption that
# the backend's at-least-once semantics wait for.
MSG_QUEUE_DIR="${MSG_QUEUE_DIR:-/home/agent/.msg-queue}"
# Highest seq already PASTED per thread — appended to /me/poll as acked_seq.
# One file per thread (name = thread_id, content = seq). High-water
# mark, persists (backend caps + takes max → idempotent). As files
# instead of a bash assoc array: survives a poll.sh restart (no re-paste of already
# delivered messages) and also works under bash 3.2 (macOS test environment).
MSG_ACK_DIR="${MSG_ACK_DIR:-/home/agent/.msg-acked}"

# W2.1 Nudge+Pull delivery mode. Two modes:
#   paste (DEFAULT) — today's behaviour, byte-identical: new_messages are
#                     pasted as full text at the turn boundary (queue/ack files).
#   nudge          — poll.sh pastes only ONE fixed wake-up call ("📬 …"); the content
#                     the agent fetches itself via `mc inbox`, the ack happens on the
#                     API call (POST /me/inbox/ack), not via a screen heuristic.
#
# Set per agent: add the env var to the `environment:` block of the agent service in
# docker/docker-compose.agents.yml (generator-managed via
# compose_renderer — or via docker/.env.agents), e.g.:
#     environment:
#       - MSG_DELIVERY_MODE=nudge
# poll.sh reads it directly from the container environment (like MC_API_URL/AGENT_NAME).
MSG_DELIVERY_MODE="${MSG_DELIVERY_MODE:-paste}"
# Seconds without cursor progress (the agent has not yet acked via `mc inbox`,
# the backend keeps delivering the same seqs) after which an already nudged seq
# is nudged again. 0 would be permanent spam — default 10 min.
NUDGE_REMIND_SECONDS="${NUDGE_REMIND_SECONDS:-600}"
# High-water state for nudge mode: one line PER THREAD
# "<thread_id> <last_nudged_seq> <epoch>". Per thread (not global), because seq
# is only unique WITHIN a thread — otherwise a new thread with a
# low seq would be hidden behind an old thread with a high seq. Replaces the
# queue/ack files (in nudge mode the server cursor is the truth).
NUDGE_STATE_FILE="${NUDGE_STATE_FILE:-/home/agent/.msg-nudge-state}"
# The wake-up call carries a UNIQUE token (highest seq + epoch) so the
# paste-verify fingerprint mechanism recognises every nudge as new text. A
# constant text would false-pass: the fingerprint of the FIRST nudge stays
# in the 2000-line scrollback and would let every later verify pass (no
# retry when a paste really failed). The 📬 prefix stays stable for the
# SOUL trigger. Format: "📬 Neue Nachrichten (bis seq <max>, <epoch>) — lies sie
# jetzt mit: mc inbox" — built in deliver_messages_nudge().  # lang-de-ok

# W2.1 turn signal (phase A): file to which the Claude Code hooks
# UserPromptSubmit/Stop each append a `<epoch> submit|stop` line.
# detect_turn_state (lib/turn-state.sh) reads it first; scraping stays the
# fallback. Cleared on every session reset (/clear, new task) via reset_turn_signal,
# so an old turn state does not leak into the new task.
TURN_SIGNAL_FILE="${TURN_SIGNAL_FILE:-/home/agent/.turn-signal}"


# reset_turn_signal — clears the turn-signal file on a session reset.
# Prevents a `stop`/`submit` from the previous task from wrongly colouring the
# new turn state (detect_turn_state falls back to the byte-identical scraping
# when the file is empty, until the next hook fires). A missing
# file is fine — the hooks recreate it on the next submit.
reset_turn_signal() {
    : > "$TURN_SIGNAL_FILE" 2>/dev/null || true
}

# touch_recycler_marker — activity signal to recycler.sh (mtime = now).
# Fail-silent like the previous inline touches: on hosts without /home/agent
# (kimi-host, tests) a missing path must not kill poll.sh (set -e).
touch_recycler_marker() {
    touch "$RECYCLER_MARKER_FILE" 2>/dev/null || true
}

# protect_chat_turn_if_working — recycler protection for running chat turns.
#
# Fix 2026-08-23: board tasks signal activity twice (TASK_LOCK_FILE
# + marker touch on state=working), but a chat turn (comm_v2 nudge/message,
# sessions-chat input) ran completely invisible to the recycler — it killed
# agents in the middle of a turn as soon as they had previously been idle for >= RECYCLER_IDLE_MIN
# (live evidence group run 22.08.: two speakers were killed 2s after their
# search result — the turn was not finished yet.)
#
# Deliberately SELF-LIMITING so the recycler keeps its purpose (memory
# hygiene): touching happens ONLY as long as detect_turn_state really reports "working".
# When the turn ends, the touches end — after RECYCLER_IDLE_MIN of real
# inactivity it is recycled as before. One touch per incoming message
# (without a turn check) would have disabled the recycler permanently.
# crashed deliberately does not protect: the recycler respawn is the cure there.
protect_chat_turn_if_working() {
        # Active board task: the task path signals itself — do nothing,
        # so this path stays byte-identical to the previous behaviour.
    [ -n "$CURRENT_TASK_ID" ] && return 0
    local ts
    ts=$(detect_turn_state "$SESSION_NAME" 2>/dev/null || echo "unknown")
    if [ "$ts" = "working" ]; then
        touch_recycler_marker
    fi
}

log() {
    echo "[$(date '+%Y-%m-%dT%H:%M:%S')] [$SESSION_NAME] $*"
}

# tmux_submit TARGET — send a Carriage Return (\r, 0x0d) to TARGET.
#
# Bug 2026-05-15 (live qwen incident): `tmux send-keys ... Enter` translates
# to LF (\n, 0x0a). claude-cli accepts LF as submit (lenient line-discipline
# handler), but openclaude runs the pty in raw mode and only recognises CR
# (\r, 0x0d) as Enter — LF gets buffered as a literal newline character
# inside the input field.
#
# Empirically reproduced in Sparky (openclaude/qwen) with
# `tmux send-keys "/clear" Enter`:
#   1. `/clear\n` bytes arrive at openclaude pty
#   2. openclaude accumulates `/clear` in input box, ignores `\n`
#   3. Later `tmux paste-buffer` writes brief content INTO same input box
#   4. Result: `/clear<BRIEF>` submitted as one message
#
# With `tmux send-keys -H 0d` (raw CR byte) openclaude submits cleanly:
#   - `/clear` → executes as slash-command, clears context
#   - paste-buffer brief → submits as standalone message
#
# claude-cli is unaffected (tested with /help + paste-buffer + brief):
# both LF and CR work, so CR is the universal safe choice.
tmux_submit() {
    tmux send-keys -t "$1" -H 0d
}

# paste_and_submit FILE — loads FILE into the tmux paste buffer, pastes into window 0,
# sends an explicit bracketed-paste end marker + Enter to submit.
#
# Background (bug 2026-04-23): tmux paste-buffer enables bracketed-paste mode
# (\e[200~ ... \e[201~). In some constellations the \e[201~ end
# marker does not arrive reliably — claude/openclaude stays stuck in paste mode,
# the following Enter is interpreted as a newline IN the paste buffer
# (instead of a submit). Result: prompt sits in the input field, agent does not work,
# DB says "in_progress" (poll-claim set the ack) — system hangs.
#
# Fix: after paste-buffer, send the end marker EXPLICITLY as hex (-H ...),
# THEN Enter. Verified on the boss host on 2026-04-23.
#
# Defense (bug 2026-05-12): before the paste, wait until openclaude shows a clean
# prompt. Otherwise pending keystrokes from the pty buffer (e.g. a
# `/clear` from a stop_task_session sent shortly before) land IN the paste
# boundary → appear as text in the prompt instead of as a slash command. We poll
# the pane capture for openclaude's input-box border glyph (╭ / ╰). If after
# READY_TIMEOUT_SEC no clean prompt is detected: paste anyway (fail-open
# as before), but log a WARNING so the operator/we can see it in the logs.
READY_TIMEOUT_SEC="${READY_TIMEOUT_SEC:-5}"
READY_POLL_INTERVAL_SEC="${READY_POLL_INTERVAL_SEC:-0.2}"

wait_for_clean_prompt() {
        # Success: returns 0 when the pane shows a clean prompt.
        # Failure: returns 1 after timeout — the caller decides whether to paste anyway
        # or retry.
    #
        # Bug 12+13 fix (2026-05-13): tolerates both runtime UIs via detect_pane_ui.
    # - claude-cli: input box mit `╭─` / `╰─` glyphs
    # - openclaude: horizontal `────` lines mit `❯` prompt
    #
        # Bug 14 fix (2026-05-13): on every positive match the global
        # PANE_UI_DETECTED is set, so paste_and_submit knows whether it may send the
        # bracketed-paste end marker (claude) or not (openclaude).
    #
        # Interrupt-gate fix (2026-09-12): after a user interrupt (Esc) the
        # TUI shows the dialog `Interrupted · What should Claude do instead?`. The box
        # glyphs / `❯` are VISIBLE in it, so detect_pane_ui still matches —
        # the old gate opened the paste too early, the submit Enter went into the
        # dialog instead of the input field, and the nudge was left unsent
        # (four live cases on 2026-09-12). A pane in the interrupted dialog is NOT a
        # clean prompt: as long as the dialog is visible, we keep polling.
    #
        # W3 (review PR #529) — who resolves the dialog? Deliberately NOT this gate.
        # It is resolved (a) by the next successfully submitted paste — the
        # dialog composer accepts the text, and the second-Enter path in
        # paste_and_submit catches it when the first Enter was swallowed in the
        # dialog, (b) by the Escape in report_blocker on the escalation path, (c) by the
        # human who interrupted. An Escape here would be wrong: the gate
        # runs before EVERY paste, and a blind Escape would cancel a legitimately
        # running turn.
        # Consequence for the queue: only flush_msg_queue (--no-fail-open) holds strictly
        # and leaves the message queued; the nudge and dispatch paths paste after
        # READY_TIMEOUT_SEC fail-open, and their result is now correctly
        # classified and, if need be, loudly escalated. A permanently standing dialog
        # therefore backs up the queue, but does not stay silent — the escalation on the
        # nudge path blocks the card beforehand.
    local deadline
    deadline=$(( $(date +%s) + READY_TIMEOUT_SEC ))
        # Case 4 (14.09.2026): at most ONE dismiss attempt per dialog type
        # per call — otherwise a dialog that stays up for another reason
        # (e.g. a real ratings dialog waiting for a person) could send poll.sh
        # into an endless loop of keystrokes. If it stays up anyway,
        # the same fail-open + escalation as before applies afterwards.
    local survey_dismissed=false
    local effort_dismissed=false
    local picker_dismissed=false
    while [ "$(date +%s)" -lt "$deadline" ]; do
        local ui
        if pane_in_interrupted_dialog "${SESSION_NAME}:0"; then
            sleep "$READY_POLL_INTERVAL_SEC"
            continue
        fi
        if ! $survey_dismissed && pane_in_survey_dialog "${SESSION_NAME}:0"; then
            log "wait_for_clean_prompt: feedback survey dialog detected — sending '0' (dismiss), no Enter (it could otherwise submit a rating)."
            tmux send-keys -t "${SESSION_NAME}:0" "0" 2>/dev/null || true
            survey_dismissed=true
            sleep "$READY_POLL_INTERVAL_SEC"
            continue
        fi
        if ! $picker_dismissed && pane_in_model_picker "${SESSION_NAME}:0"; then
            log "wait_for_clean_prompt: Modell-Picker erkannt — sende Enter (Standard bestaetigen), analog wait_for_agent_healthy."
            tmux_submit "${SESSION_NAME}:0"
            picker_dismissed=true
            sleep "$READY_POLL_INTERVAL_SEC"
            continue
        fi
        if ! $effort_dismissed && pane_in_effort_dialog "${SESSION_NAME}:0"; then
            log "wait_for_clean_prompt: effort dialog detected — sending '2' (No, go back), NOT Enter (Enter would pick the highlighted option '1. Yes, switch to medium' = the expensive switch, see pane_in_effort_dialog)."
            tmux send-keys -t "${SESSION_NAME}:0" "2" 2>/dev/null || true
            effort_dismissed=true
            sleep "$READY_POLL_INTERVAL_SEC"
            continue
        fi
        if ui=$(detect_pane_ui "${SESSION_NAME}:0"); then
            PANE_UI_DETECTED="$ui"
            return 0
        fi
        sleep "$READY_POLL_INTERVAL_SEC"
    done
    return 1
}

# pane_in_interrupted_dialog TARGET — 0 (true) if the pane renders the claude
# interrupt dialog (`Interrupted` + `What should Claude do instead?`).
#
# W2 (review PR #529, round 3): the comment "only the last ~15 lines
# count" described a scrollback exclusion — but the alternate screen (claude
# TUI) has NO scrollback, `capture-pane -S -15` only returns the
# visible ~15 of the ~24 pane lines (same insight as in B1). Within
# those 15 lines the substring match could still trigger on quoted text
# in the visible history — a card text that describes exactly this sentence
# (this one, for example) wrongly keeps the gate open: on
# --no-fail-open (queue) messages stay put as long as the text is visible;
# on nudge/dispatch it only costs READY_TIMEOUT_SEC (fail-open).
#
# Fix: anchor more tightly. The dialog structurally always renders directly ABOVE
# the composer box (see fixture claude-24-unsubmitted.txt: dialog text line
# 18, box from line 21). With the same ❯/╭ anchor as _input_field_tail_lines
# (paste-verify.sh), the search window is limited to the composer box plus
# PASTE_DIALOG_LOOKBACK_LINES lines above it — enough for the
# blank-line gap, too tight for quotes further up in the history. Without a
# recognisable anchor (foreign CLI, box outside the range) it falls back to
# the full 15-line window — old behaviour, no new risk.
PASTE_DIALOG_LOOKBACK_LINES="${PASTE_DIALOG_LOOKBACK_LINES:-6}"

# _dialog_lookback_window TARGET — common basis for all four
# pane_in_*_dialog detectors below: the same anchor/fallback excerpt
# (composer box plus PASTE_DIALOG_LOOKBACK_LINES lines above it, or the
# full 15-line window without a recognisable anchor) as the original
# pane_in_interrupted_dialog before this refactor (case 4, 2026-09-14) — written
# only once so a new dialog type does not bring its own, possibly
# diverging window logic. Returns rc 1 when the pane is empty
# (no real tmux session) — callers treat that like "no dialog".
#
# The detectors compare in the shell itself. Never `echo "$window" | grep -q`:
# grep stops reading at its first hit, echo can then die of SIGPIPE, and under
# `pipefail` the open dialog counts as "not there" (a few of 5,000 checks in
# bash 5.2): the gate opened and the paste went into the dialog.
_dialog_lookback_window() {
    local tail
    tail=$(tmux capture-pane -t "$1" -p -S -15 2>/dev/null || echo "")
    [ -n "$tail" ] || return 1
    local window="$tail"
    if _cpo_field_anchored "$tail"; then
        local field_lines dialog_window
        field_lines=$(_input_field_tail_lines "$tail")
        dialog_window=$(( field_lines + PASTE_DIALOG_LOOKBACK_LINES ))
        window=$(printf '%s\n' "$tail" | tail -n "$dialog_window")
    fi
    printf '%s\n' "$window"
    return 0
}

pane_in_interrupted_dialog() {
    local window
    window=$(_dialog_lookback_window "$1") || return 1
    [[ "$window" == *'Interrupted'* && "$window" == *'What should Claude do instead'* ]]
}

# pane_in_survey_dialog TARGET — case 4 (14.09.2026, found live at Rex):
# Claude Code occasionally shows a feedback survey dialog
# ("1: Bad   2: Fine   3: Good   0: Dismiss"). It occupies the input field just
# like the interrupted dialog — but a generic Enter would be wrong: it
# could submit "1: Bad" as a rating instead of merely dismissing the dialog.
# Hence its own detection + its own safe action (dismiss_known_dialog
# below sends "0", not Enter).
pane_in_survey_dialog() {
    local window
    window=$(_dialog_lookback_window "$1") || return 1
    [[ "$window" == *'0: Dismiss'* && "$window" =~ [1-3]:\ (Bad|Fine|Good) ]]
}

# pane_in_model_picker TARGET — the same mechanism as the model picker
# that wait_for_agent_healthy/_wait_for_window_ready (backend/app/services/
# docker_agent_sync.py:849) already handles at container start: openclaude
# shows "Enter to confirm" when the endpoint offers several models. There
# it is handled once at boot — but the same situation can also appear
# IN THE MIDDLE of operation (model-switch nudge, recovery), where poll.sh
# had no view of it so far. Deliberately the same pattern (detect the text,
# Enter confirms the default) instead of a second, independent route.
pane_in_model_picker() {
    local window
    window=$(_dialog_lookback_window "$1") || return 1
    [[ "$window" == *'Enter to confirm'* ]]
}

# pane_in_effort_dialog TARGET — case 5 (15.09.2026, live overnight during
# a regression run): Claude Code occasionally asks by itself on sessions with cached
# history ("Change effort level? / Your next
# response will be slower and use more tokens / ❯ 1. Yes, switch to medium /
#   2. No, go back") and covers the input field like the survey dialog —
# the agent stood still over it for more than an hour.
#
# WHY key "2" and NEVER Enter: Enter confirms the HIGHLIGHTED option,
# and that is "1. Yes, switch to medium" here — exactly the expensive switch
# (next answer slower, more tokens, entire conversation
# re-read). A blind Enter in the overnight incident would have
# switched the working level of an agent that had been sitting for over an hour on a
# regression run. "2" picks "No, go back" directly: the dialog is closed,
# the agent unchanged at the same level. (The backend path
# backend/app/services/agent_chat_input.py deliberately confirms the same dialog
# with Enter — there the operator explicitly wants the switch; here
# the dialog appears UNREQUESTED, so always decline.)
#
# WHY these two anchors ("Change effort level" + "No, go back"), and not
# just one: the title alone could stand in the visible history as a card-text
# quote (same trap as P4/S3 — substring match on quoted
# text); the option line alone ("No, go back") is too generic. Only
# title + option line together prove that the TWO-option dialog is
# actually open above the composer box — the state in which a
# key press triggers anything at all. The subtitle pattern ("Your next
# response will be slower ...") is deliberately NOT anchored: longest,
# most wording-rich text, the one a CLI update is most likely to rephrase.
pane_in_effort_dialog() {
    local window
    window=$(_dialog_lookback_window "$1") || return 1
    [[ "$window" == *'Change effort level'* && "$window" == *'No, go back'* ]]
}

# Bug 10 (2026-05-13): the fail-open of the paste step was silent — on a race
# between paste-buffer and the openclaude pty the input occasionally did
# NOT land in the pane (claude stayed idle, task stuck, no hint in the log).
#
# Tunables for post-paste verify + retry:
#   PASTE_VERIFY_DELAY_SEC — wait after Enter before we try capture-pane
#   PASTE_RETRY_DELAY_SEC  — extra wait between attempt 1 and 2
#   PASTE_FINGERPRINT_LEN  — characters of the first non-empty line used as fingerprint
#   PASTE_MAX_ATTEMPTS     — how often to retry (default 2 = 1 original + 1 retry)
PASTE_VERIFY_DELAY_SEC="${PASTE_VERIFY_DELAY_SEC:-2}"
PASTE_RETRY_DELAY_SEC="${PASTE_RETRY_DELAY_SEC:-1}"
PASTE_FINGERPRINT_LEN="${PASTE_FINGERPRINT_LEN:-40}"
PASTE_MAX_ATTEMPTS="${PASTE_MAX_ATTEMPTS:-2}"

# verify_paste_landed is loaded from lib/paste-verify.sh (sourceable for tests).
# shellcheck source=lib/paste-verify.sh
source "$POLL_LIB_DIR/paste-verify.sh"

# escalate_unsubmitted_nudge TASK_ID BOARD_ID DETAIL — the loud path.
#
# If the text is STILL unsubmitted in the input field after the second Enter,
# the agent is wedged: the next paste would attach itself to the remainder in the
# field, and the running turn never starts. Exactly here, on
# 12.09.2026, a human pressed Enter by hand four times, because poll.sh only wrote
# the failure to the log — visible to nobody.
#
# "Loud" therefore means two things, not one:
#   1. A comment on the card (comment_type=blocker) with the exact diagnosis.
#   2. Status blocked — only the status edge starts the lead triage
#      (blocker_triage.py). A blocker comment alone pings nobody.
# report_blocker already does both; the Escape in it additionally clears the
# stuck text from the input field, so the next dispatch
# does not land on a dirty field.
#
# Without a known card (dispatch before the first task, nudge without an active task)
# only the ERROR log remains — then there is no card to write on.
# Still, we never move on silently: the caller returns 2.
escalate_unsubmitted_nudge() {
    local task_id="$1"
    local board_id="$2"
    local detail="$3"
    if [ -z "$task_id" ] || [ -z "$board_id" ]; then
        log "ERROR: Nudge is sitting unsent in the input field and NO card is assigned (task_id='${task_id}', board_id='${board_id}') — escalation not possible, only this log. Manual intervention needed."
        return 1
    fi
    local prev_task="$CURRENT_TASK_ID" prev_board="$CURRENT_BOARD_ID"
    CURRENT_TASK_ID="$task_id"
    CURRENT_BOARD_ID="$board_id"
    report_blocker "$task_id" \
        "Nudge stayed unsent in the input field — even the second Enter did not send it" \
        "$detail" \
        "poll.sh paste_and_submit"
        # report_blocker deliberately clears CURRENT_TASK_ID/BOARD_ID. If a
        # DIFFERENT card was active before, we do not restore it — it would now be
        # wrong; if it was the same one, it must stay cleared.
    if [ -n "$prev_task" ] && [ "$prev_task" != "$task_id" ]; then
        log "WARNING: escalate_unsubmitted_nudge blocked card $task_id, previously active was $prev_task ($prev_board) — turn-state tracking has been reset."
    fi
    return 0
}

paste_and_submit() {
        # Optional first parameter --no-fail-open: instead of pasting anyway after
        # READY_TIMEOUT_SEC (fail-open), aborts with return code 2. Uses
        # the turn-boundary gate (flush_msg_queue): no clean prompt ⇒ do not paste,
        # the message stays queued and is retried at the next idle.
    local no_fail_open=false
    if [ "${1:-}" = "--no-fail-open" ]; then
        no_fail_open=true
        shift
    fi
    local file="$1"
        # W1 (review PR #529, round 3): rc 2 has two meanings on the --no-fail-open path
        # — "gate closed, not pasted at all" (below) and "pasted, stuck
        # in the field, card escalated/blocked" (escalation branch
        # below). PASTE_LAST_ESCALATED disambiguates this for callers such as
        # flush_msg_queue without changing the existing rc contract (E1/E2
        # still expect rc=2 for the escalation).
    PASTE_LAST_ESCALATED=0
    if ! wait_for_clean_prompt; then
        if $no_fail_open; then
            log "paste_and_submit --no-fail-open: no clean prompt after ${READY_TIMEOUT_SEC}s — NOT pasted (turn-boundary gate). Message stays queued."
            return 2
        fi
        log "WARNING: paste_and_submit without clean prompt after ${READY_TIMEOUT_SEC}s — pasting anyway (fail-open). Pending keystrokes in the pty buffer may be pasted along."
                # Bug 14: last chance for UI detection before the paste, so we can route
                # the end marker correctly even if wait_for_clean_prompt
                # did not reach a clean prompt.
        if [ -z "$PANE_UI_DETECTED" ]; then
            local ui_probe
            if ui_probe=$(detect_pane_ui "${SESSION_NAME}:0"); then
                PANE_UI_DETECTED="$ui_probe"
            fi
        fi
    fi
    local attempt=1
    while [ "$attempt" -le "$PASTE_MAX_ATTEMPTS" ]; do
                # Pre-paste snapshot for the collapse-marker path in
                # verify_paste_landed (claude-cli >=2.x renders multi-line pastes
                # as "[Pasted text #N +M lines]" — the fingerprint can never match).
                # Verify only accepts an INCREASE of the marker count in the
                # tail window, hence snapshot fresh per attempt.
        PASTE_PRE_COLLAPSE_COUNT=$(tmux capture-pane -t "${SESSION_NAME}:0" -p -S "-${PASTE_COLLAPSE_TAIL_LINES:-40}" 2>/dev/null | grep -cF '[Pasted text' 2>/dev/null || true)
        [ -n "$PASTE_PRE_COLLAPSE_COUNT" ] || PASTE_PRE_COLLAPSE_COUNT=0
        tmux load-buffer "$file"
        tmux paste-buffer -t "${SESSION_NAME}:0"
        sleep 0.3
                # Bug 14 (2026-05-13): bracketed-paste end marker `\e[201~` is
                # runtime-specific. claude-cli NEEDS it (otherwise the pty stays in
                # paste mode and the Enter is interpreted as a newline). openclaude
                # BREAKS on the marker (shows it as literal text + swallows the
                # submit). Skip when openclaude is detected. For an unknown UI: send
                # (safe default — claude-cli is the majority of agents).
        if [ "$PANE_UI_DETECTED" != "openclaude" ]; then
            tmux send-keys -t "${SESSION_NAME}:0" -H 1b 5b 32 30 31 7e
            sleep 0.2
        fi
        tmux_submit "${SESSION_NAME}:0"
                # Post-paste verify (bug 10 fix). We wait briefly and classify the
                # result THREE-WAY (interrupt-gate fix 2026-09-12):
                #   0 = submitted  (fingerprint in scrollback OR field empty)
                #   2 = in the field, not submitted (fingerprint only in the input-field tail)
                #   1 = did not arrive at all (fingerprint nowhere)
                # The old messages concealed case 2 ("fingerprint not visible"),
                # although the text was visible in the field — whoever read that looked in the
                # wrong place.
        sleep "$PASTE_VERIFY_DELAY_SEC"
        local outcome
        outcome=$(classify_paste_outcome "$file")
        if [ "$outcome" = "0" ]; then
            if [ "$attempt" -gt 1 ]; then
                log "paste_and_submit succeeded on attempt ${attempt}."
            fi
            return 0
        fi
        if [ "$outcome" = "2" ]; then
                        # Text is visible in the input field, the Enter went elsewhere
                        # (classically: into the interrupted dialog). Push a second Enter
                        # after it before we give up — that is the intended self-healing
                        # path, not a silent failure.
            log "WARNING: paste_and_submit attempt ${attempt}: text is in the input field but was NOT submitted — second Enter."
            tmux_submit "${SESSION_NAME}:0"
            sleep "$PASTE_VERIFY_DELAY_SEC"
            outcome=$(classify_paste_outcome "$file")
            if [ "$outcome" = "0" ]; then
                log "paste_and_submit: second Enter submitted the nudge (attempt ${attempt})."
                return 0
            fi
            if [ "$outcome" = "2" ]; then
                                # Case 4 (14.09.2026, live at Rex): the second Enter can
                                # itself trigger or reveal a known dialog (feedback survey,
                                # model picker) instead of submitting the nudge — it covers the field just like the
                                # interrupted dialog. A THIRD blind Enter would be wrong here
                                # (the survey would count "1: Bad" as a rating
                                # instead of closing it). Therefore: check once for a
                                # known dialog type and react with its SAFE key press
                                # (never a blanket Enter), only then re-classify.
                                # No match: falls through unchanged into the
                                # existing escalation below.
                # bestehende Eskalation unten durch.
                local dialog_kind=""
                if pane_in_survey_dialog "${SESSION_NAME}:0"; then
                    dialog_kind="Umfrage-Dialog"
                    log "WARNING: paste_and_submit attempt ${attempt}: feedback survey dialog covers the input field — sending '0' (dismiss), third attempt."
                    tmux send-keys -t "${SESSION_NAME}:0" "0" 2>/dev/null || true
                elif pane_in_model_picker "${SESSION_NAME}:0"; then
                    dialog_kind="Modell-Picker"
                    log "WARNING: paste_and_submit attempt ${attempt}: model picker covers the input field — sending Enter (confirm default), third attempt."
                    tmux_submit "${SESSION_NAME}:0"
                elif pane_in_effort_dialog "${SESSION_NAME}:0"; then
                    dialog_kind="Effort-Dialog"
                    log "WARNING: paste_and_submit attempt ${attempt}: effort dialog covers the input field — sending '2' (No, go back), NOT Enter (Enter would pick the highlighted expensive option, see pane_in_effort_dialog)."
                    tmux send-keys -t "${SESSION_NAME}:0" "2" 2>/dev/null || true
                fi
                if [ -n "$dialog_kind" ]; then
                    sleep "$PASTE_VERIFY_DELAY_SEC"
                    outcome=$(classify_paste_outcome "$file")
                    if [ "$outcome" = "0" ]; then
                        log "paste_and_submit: ${dialog_kind} dismissed — third attempt submitted the nudge (attempt ${attempt})."
                        return 0
                    fi
                fi
            fi
            if [ "$outcome" = "2" ]; then
                log "ERROR: paste_and_submit FAILED (attempt ${attempt}): nudge is STILL sitting unsent in the input field — even the second Enter did not send it. Escalation: comment on the card plus status blocked (lead triage). NEVER move on silently — a silent failure here costs hours."
                                # W2 (review PR #529): evaluate the rc. Without an assigned card
                                # escalate_unsubmitted_nudge does NOTHING — no comment,
                                # no blocked, and no Escape either, because that lives in
                                # report_blocker. A blanket `return 2` made the
                                # caller log "card was blocked and reported to the lead"
                                # although nobody was told anything: again
                                # a message that does not describe what happened.
                if escalate_unsubmitted_nudge \
                    "${PASTE_ESCALATION_TASK_ID:-$CURRENT_TASK_ID}" \
                    "${PASTE_ESCALATION_BOARD_ID:-$CURRENT_BOARD_ID}" \
                    "paste_and_submit attempt ${attempt}: the text is visibly in the input field but was not submitted (classify_paste_outcome=2 even after the second Enter). Typical cause: the submit Enter landed in a dialog instead of the field. The field was cleared with Escape; the nudge was NOT delivered."; then
                                        # 2 instead of 1: the caller should know the card
                                        # was already blocked and that it must not set up
                                        # turn-state tracking any more. PASTE_LAST_ESCALATED=1 additionally marks this
                                        # case for callers that must tell rc 2 apart from the
                                        # gate-closed case (above) (W1).
                    PASTE_LAST_ESCALATED=1
                    return 2
                fi
                                # No card assigned: send the Escape here ourselves, otherwise
                                # the unsent text stays in the field and the next
                                # paste attaches to it. rc 1 = "not delivered, NOTHING
                                # escalated" — the caller must not claim a block.
                tmux send-keys -t "${SESSION_NAME}:0" Escape 2>/dev/null || true
                log "ERROR: paste_and_submit (attempt ${attempt}): nudge is sitting unsent in the field AND no card is assigned — field cleared with Escape, but NOTHING was escalated. Only this log. Manual intervention needed."
                return 1
            fi
                        # outcome=1 after the second Enter: field became empty, but fingerprint
                        # not in the scrollback — report as not-arrived and retry normally.
            log "WARNING: paste_and_submit attempt ${attempt}: field empty after the second Enter, but fingerprint not in the history — treating as not arrived."
        elif [ "$attempt" -lt "$PASTE_MAX_ATTEMPTS" ]; then
            log "WARNING: paste_and_submit attempt ${attempt}: input did NOT arrive in the claude pane (fingerprint not visible anywhere) — retry in ${PASTE_RETRY_DELAY_SEC}s."
            sleep "$PASTE_RETRY_DELAY_SEC"
        fi
        attempt=$((attempt + 1))
    done
    log "ERROR: paste_and_submit FAILED after ${PASTE_MAX_ATTEMPTS} attempts — input did NOT land in the claude pane (neither submitted nor visible in the field). Task stuck. Manual intervention (status flip or tmux send-keys) needed."
    return 1
}

# build_heartbeat_payload STATUS CTX_PCT TASK_ID ATTEMPT_ID — pure JSON encoding,
# no network side effects (testable without a mock, analogous to build_acked_seq_param).
#
# G6 (dispatch-path-parity.md #31/#32): the bridge path reports in the heartbeat
# WHICH task/attempt is currently running (_build_heartbeat_payload, bridge.py) —
# poll.sh never did that. task_id/attempt_id are only sent along when TASK_ID
# is not empty (the caller gates that via CURRENT_TASK_ID — set by run_task(),
# cleared by cancel_task()/stop_task_session(); mirrors bridge.py's
# turn_ctx gate).
build_heartbeat_payload() {
    local status="$1" ctx_pct="$2" task_id="$3" attempt_id="$4"
        # Pass values via env vars instead of f-string interpolation — defense against
    # shell-metachar injection if pane_title is ever attacker-controlled
    # (T-06-03-01).
    STATUS="$status" CTX_PCT="$ctx_pct" TASK_ID="$task_id" ATTEMPT_ID="$attempt_id" python3 -c "
import json, os
payload = {'status': os.environ.get('STATUS', 'idle')}
ctx = os.environ.get('CTX_PCT', '').strip()
if ctx.isdigit():
    val = int(ctx)
    if 0 <= val <= 100:
        payload['context_pct'] = float(val)
task_id = os.environ.get('TASK_ID', '').strip()
if task_id:
    payload['task_id'] = task_id
    attempt_id = os.environ.get('ATTEMPT_ID', '').strip()
    if attempt_id:
        payload['attempt_id'] = attempt_id
print(json.dumps(payload))
"
}

heartbeat() {
    local status="${1:-idle}"
        # CTX-01 (Phase 6) + CTX-01 follow-up (2026-08-09): scrape ctx% from the
    # harness's statusline in tmux Window 0 via scrape_context_pct()
        # (docker/mc-agent-base/lib/context-detect.sh) — harness-aware, with
        # a fallback across all known patterns.
    # Strategy 1: pane_title (claude writes status-right here in newer versions).
        # Strategy 2: capture-pane tail (older versions / other harnesses write
        # into the bottom status line).
    # On scrape failure: omit context_pct entirely — backend handler treats None
    # as "not reported this cycle" and preserves previous context_tokens value.
    local ctx_pct=""
    ctx_pct=$(scrape_context_pct "$(tmux display-message -t "${SESSION_NAME}:0" -p "#{pane_title}" 2>/dev/null || true)")
    if [ -z "$ctx_pct" ]; then
        ctx_pct=$(scrape_context_pct "$(tmux capture-pane -t "${SESSION_NAME}:0" -p 2>/dev/null | tail -10 || true)")
    fi
    local payload
    payload=$(build_heartbeat_payload "$status" "$ctx_pct" "$CURRENT_TASK_ID" "$LAST_DISPATCHED_ATTEMPT_ID" 2>/dev/null || true)
    [ -n "$payload" ] || payload="{\"status\":\"${status}\"}"
        # G6 (dispatch-path-parity.md #31/#32): the response used to be discarded
        # completely (backend field `control`, set by `_collect_heartbeat_control`/
        # `_withdrawn_task_reason`, agents.py:3798/3767, never read). Now it is
        # read in and passed to handle_heartbeat_control.
    local response
    response=$(PAYLOAD="$payload" python3 -c "
import json, urllib.request, os, sys
data = os.environ['PAYLOAD'].encode()
req = urllib.request.Request(
    os.environ['MC_API_URL'] + '/api/v1/agent/me/heartbeat',
    data=data,
    headers={
        'Authorization': 'Bearer ' + os.environ['MC_TOKEN'],
        'Content-Type': 'application/json'
    },
    method='POST'
)
try:
    body = urllib.request.urlopen(req, timeout=5).read()
    sys.stdout.write(body.decode('utf-8', 'replace'))
except Exception as e:
    print(f'Heartbeat failed: {e}', file=sys.stderr)
" 2>/dev/null || true)
    handle_heartbeat_control "$response"
}

# handle_heartbeat_control RESPONSE_JSON — G6 fix: reacts to the `control`
# field of the heartbeat response. The bridge path has done this for a long time (`_on_control`,
# bridge.py:1717); poll.sh did not read the response at all so far.
#
# Only "hard" is handled — "soft" deliberately stays a no-op here, UNLIKE
# the bridge, not as a mirror of it: bridge.py:3660 checks
# interrupt_state.fired() in every turn round, and fired() is set for "soft"
# just as for "hard" (InterruptState docstring, bridge.py:3419-
# 3422: "soft also ends the run"). So the bridge cancels the turn on
# "soft" too via the same abort ladder (_run_interrupt_ladder, bridge.py:3453) —
# bridge.py:2916 is only the post-processing AFTER it (the nudge comment),
# not evidence that "soft" would leave the turn running. The bridge
# can afford the abort because it continues the same session afterwards with
# the nudge (serve_loop). poll.sh has no continuation path: an
# Escape on "soft" would kill the turn and resume nothing, so it would be
# strictly worse than waiting. The underlying unread
# comments that trigger a soft interrupt arrive anyway via the
# existing deliver_comments/deliver_messages channel — an additional
# Escape here would be a new intervention, not a parity alignment.
#
# Idempotency via LAST_HARD_INTERRUPT_TASK_ID (like LAST_CANCELLED_TASK_ID /
# LAST_STOPPED_TASK_ID): one Escape per task, not per 30s heartbeat cycle.
# Deliberately NO /clear and NO CURRENT_TASK_ID reset here — that remains
# the business of the existing state=cancelled/stopped paths (next poll, <=5s),
# which already handle the full session reset including backend semantics correctly.
# This path sends ONLY the otherwise missing, immediate Escape.
handle_heartbeat_control() {
    local response="$1"
    [ -n "$response" ] || return 0
    local interrupt
    interrupt=$(echo "$response" | python3 -c "
import json, sys
try:
    print(json.load(sys.stdin).get('control', {}).get('interrupt', ''))
except Exception:
    print('')
" 2>/dev/null || echo "")
    [ "$interrupt" = "hard" ] || return 0
    local key="${CURRENT_TASK_ID:-none}"
    if [ "$key" = "$LAST_HARD_INTERRUPT_TASK_ID" ]; then
        return 0
    fi
    local reason
    reason=$(echo "$response" | python3 -c "
import json, sys
try:
    print(json.load(sys.stdin).get('control', {}).get('reason', ''))
except Exception:
    print('')
" 2>/dev/null || echo "")
    log "WARNING: Heartbeat control reports HARD interrupt (task ${CURRENT_TASK_ID:-unknown}): ${reason:-no reason given} — sending Escape."
    tmux send-keys -t "${SESSION_NAME}:0" Escape 2>/dev/null || true
    LAST_HARD_INTERRUPT_TASK_ID="$key"
}

# build_acked_seq_param — serialises ACKED_SEQ (thread_id → highest
# pasted seq) as urlencoded JSON {thread_id: seq} for the acked_seq
# query parameter. Empty when nothing was pasted (no parameter appended).
build_acked_seq_param() {
        # In nudge mode there are no local ack files — the ack happens
        # server-side via `mc inbox` (POST /me/inbox/ack). No acked_seq param.
    [ "$MSG_DELIVERY_MODE" = "nudge" ] && return 0
    [ -d "$MSG_ACK_DIR" ] || return 0
    local json="{" first=1 tid seq f
    for f in "$MSG_ACK_DIR"/*; do
        [ -f "$f" ] || continue
        tid=$(basename "$f")
        seq=$(cat "$f" 2>/dev/null || echo "")
        [ -n "$seq" ] || continue
        [ "$first" -eq 1 ] || json+=","
        json+="\"${tid}\":${seq}"
        first=0
    done
    [ "$first" -eq 1 ] && return 0   # no ack files → no parameter
    json+="}"
    ACKED_JSON="$json" python3 -c "import os,urllib.parse; print(urllib.parse.quote(os.environ['ACKED_JSON']))"
}

poll() {
    local qs=""
    local enc
    enc=$(build_acked_seq_param)
    if [ -n "$enc" ]; then
        qs="?acked_seq=$enc"
    fi
    curl -sf \
        -H "Authorization: Bearer $MC_TOKEN" \
        "$MC_API_URL/api/v1/agent/me/poll$qs" \
        --max-time 10 \
        2>/dev/null || echo '{"state":"error"}'
}

# Recovery (ADR-024): read-only prompt re-delivery after a container restart.
# New route GET /me/active-task-recovery instead of the old POST /recover-task
# (which mutated the status → dispatch-loop risk). Response shape is
# identical to /me/poll new_task so run_task() is reused directly.
#
# Bug 15 (2026-05-13): before this fix run_task() returned early on `task.status=
# in_progress` from the "session-restart exception" block (commit
# 35dc7b16, 2026-05-03) without calling paste_and_submit. Effect: on every
# container recreate Sparky/FreeCode never saw the prompt — pane stayed empty
# at the ❯/╭─ prompt. recover_task() now sets IS_RECOVERY_DISPATCH=true
# so run_task() skips the /clear BUT still pastes.
recover_task() {
    local response
    response=$(curl -sf \
        -H "Authorization: Bearer $MC_TOKEN" \
        "$MC_API_URL/api/v1/agent/me/active-task-recovery" \
        --max-time 8 2>/dev/null || echo '{"active":false}')
    local active
    active=$(echo "$response" | python3 -c "import json,sys; print(json.load(sys.stdin).get('active', False))" 2>/dev/null || echo "False")
    if [ "$active" = "True" ]; then
        local tid
        tid=$(echo "$response" | python3 -c "import json,sys; print(json.load(sys.stdin).get('task',{}).get('id','?'))" 2>/dev/null)
        log "Startup recovery: active task $tid — prompt is re-dispatched (read-only, no status change)"
        IS_RECOVERY_DISPATCH=true run_task "$response"
    else
        log "Startup recovery: no active task — agent is free"
    fi
}

run_task() {
    local response_json="$1"
    local task_id
    local board_id
    local attempt_id
    task_id=$(echo "$response_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['task']['id'])")
    board_id=$(echo "$response_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['task'].get('board_id') or '')" 2>/dev/null || echo "")
    attempt_id=$(echo "$response_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['task'].get('dispatch_attempt_id') or '')" 2>/dev/null || echo "")

        # Guard 1 (client-side twin of the backend's Guard 2 — done/foreign
        # card incident, 14.09.2026, see scripts/hermes-bridge.py
    # _task_is_dispatchable_for_me for the sibling implementation). The
    # backend (agents.py _task_still_dispatchable) is what's actually
    # supposed to prevent a done/foreign card from ever reaching
    # state=new_task — this is defense in depth for whatever slips past it.
    # Missing fields (older backend without assigned_agent_id/my_agent_id)
    # fail OPEN — this must never become the reason a legit dispatch drops.
    local task_status task_assigned_agent_id my_agent_id is_board_lead
    task_status=$(echo "$response_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['task'].get('status') or '')" 2>/dev/null || echo "")
    task_assigned_agent_id=$(echo "$response_json" | python3 -c "import json,sys; print(json.load(sys.stdin)['task'].get('assigned_agent_id') or '')" 2>/dev/null || echo "")
    my_agent_id=$(echo "$response_json" | python3 -c "import json,sys; print(json.load(sys.stdin).get('my_agent_id') or '')" 2>/dev/null || echo "")
        # Role for the /clear gate below. Comes EXCLUSIVELY from the poll
        # response (top-level key `is_board_lead`) — NEVER derive it from agent names:
        # the naming convention is not a contract, and a renamed
        # lead would lose its running orchestration. Everything except the
        # literal `True` counts as false; a missing key (older backend)
        # must not break the dispatch.
    is_board_lead=$(echo "$response_json" | python3 -c "import json,sys; print(json.load(sys.stdin).get('is_board_lead'))" 2>/dev/null || echo "")
    if [ "$task_status" = "done" ] || [ "$task_status" = "failed" ]; then
        log "GUARD 1: Task $task_id hat status=$task_status — Dispatch verweigert (erledigte Karte)"
        return
    fi
    if [ -n "$my_agent_id" ] && [ -n "$task_assigned_agent_id" ] && [ "$my_agent_id" != "$task_assigned_agent_id" ]; then
        log "GUARD 1: task $task_id has assigned_agent_id=$task_assigned_agent_id, I am $my_agent_id — dispatch refused (foreign card)"
        return
    fi

    log "Task erhalten: $task_id"

    # Workstream A fix — expose task context to the `mc` CLI running inside
    # openclaude. Same mechanism as mc-claude-agent: tmux session env so new
    # shells inherit, plus a /tmp file as a belt-and-braces fallback.
    tmux set-environment -t "$SESSION_NAME" TASK_ID "$task_id" 2>/dev/null || true
    tmux set-environment -t "$SESSION_NAME" BOARD_ID "$board_id" 2>/dev/null || true
    tmux set-environment -t "$SESSION_NAME" X_DISPATCH_ATTEMPT_ID "$attempt_id" 2>/dev/null || true
    tmux set-environment -t "$SESSION_NAME" MC_CONTEXT_ENV_PATH "$MC_CONTEXT_ENV_PATH" 2>/dev/null || true
    cat > "$MC_CONTEXT_ENV_PATH" <<EOF
TASK_ID=$task_id
BOARD_ID=$board_id
X_DISPATCH_ATTEMPT_ID=$attempt_id
EOF
        # Per-agent path: strictly 0600 (contains attempt IDs). Legacy /tmp path:
        # 644 as before — container behaviour byte-identical.
    if [ "$MC_CONTEXT_ENV_PATH" = "/tmp/mc-context.env" ]; then
        chmod 644 "$MC_CONTEXT_ENV_PATH" 2>/dev/null || true
    else
        chmod 600 "$MC_CONTEXT_ENV_PATH" 2>/dev/null || true
    fi

        # Write prompt to file
    echo "$response_json" | python3 -c "
import json, sys, os
data = json.load(sys.stdin)
with open(os.environ['TASK_PROMPT_FILE'], 'w') as f:
    f.write(data['task']['prompt'])
"

    heartbeat "working"

    # Phase 3 — Marker for the recycler's idle-detection (ADR-024).
    # Updates mtime so recycler.sh sees activity = now. File-only signal,
    # no syscall to backend. First-boot is handled by recycler.sh itself.
    touch_recycler_marker
        # Lockfile: recycler.sh checks this file before an idle kill.
    echo "$task_id" > "$TASK_LOCK_FILE" 2>/dev/null || true

        # /clear on a real task switch, not on a re-dispatch of the same task.
    #
        # Why clear at all: openclaude keeps the complete conversation
        # history in its session, also across finished tasks. Without a
        # reset every dispatch prompt adds up with the entire old history
        # in the request payload. With cloud LLMs (ollama.com / glm-5.1:cloud observed
        # today) this leads to "API Error: fetch failed" after 1-2 tasks —
        # the streaming response aborts, the model hangs in the Sauteed/Moseying/Churned
        # state.
    #
        # Why NOT always clear: on a re-dispatch (review rejection, recovery)
        # the same task comes back — the agent has intermediate state,
        # lessons, file reads. Throwing them away would be a loss. poll.sh remembers the
        # last delivered task ID and clears only on a switch.
    #
        # Session-restart exception: after a manual restart (sessions page)
        # LAST_DISPATCHED_TASK_ID is empty — the active task looks like a "new" one.
        # If task.status is already "in_progress", the agent is in the middle of
        # work. /clear would destroy the running session. Solution: read the status
        # from the response and always skip when in_progress, regardless of whether
        # LAST_DISPATCHED_TASK_ID is empty.
    local current_task_status=""
    current_task_status=$(echo "$response_json" | python3 -c "
import json, sys
try:
    print(json.load(sys.stdin)['task'].get('status', ''))
except Exception:
    print('')
" 2>/dev/null || echo "")

    if [ "$task_id" != "$LAST_DISPATCHED_TASK_ID" ]; then
        if [ "$current_task_status" = "in_progress" ]; then
                        # Task is already running (session restart or recovery path) — preserve context.
            log "Task $task_id: already in_progress (session restart or recovery) — /clear SKIPPED"
            LAST_DISPATCHED_TASK_ID="$task_id"
                        # Bug 15 (2026-05-13): before this fix there was a hard `return` here
                        # that skipped the paste step on every container recreate / recovery
                        # — Sparky never got the prompt. Now: skip the paste only on a
                        # real session restart (poll.sh is already running, the operator restarts the
                        # claude pane manually, the agent may still be cooking).
                        # On recovery (container recreate, claude process is new, pane
                        # empty) do the paste — otherwise the agent knows nothing about the
                        # active task.
            if [ "${IS_RECOVERY_DISPATCH:-false}" != "true" ]; then
                LAST_DISPATCHED_ATTEMPT_ID="$attempt_id"
                return
            fi
            # IS_RECOVERY_DISPATCH=true → fall through to paste path below.
                        # LAST_DISPATCHED_ATTEMPT_ID is only set on a successful paste
                        # (see after the attempt-dedup section).
        fi

        # Quick stop+restart of THIS task — the stop already did ESC + /clear,
        # sending a second /clear now is redundant AND risks landing in the
        # bracketed-paste boundary of the upcoming dispatch (Bug 2026-05-12:
        # operator blocked->in_progress within 17s produced "/clear/clear"
        # inside the prompt because the second /clear was queued in the pty
        # while paste-buffer was still flushing).
        local now_epoch
        now_epoch=$(date +%s)
        local time_since_stop=$(( now_epoch - LAST_STOPPED_AT_EPOCH ))
        if [ "$task_id" = "${LAST_STOPPED_TASK_ID:-}" ] \
           && [ "$LAST_STOPPED_AT_EPOCH" -gt 0 ] \
           && [ "$time_since_stop" -lt "$QUICK_RESTART_WINDOW_SEC" ]; then
            log "Task $task_id: stop+restart within ${time_since_stop}s — /clear SKIPPED (session already cleared by stop_task_session)"
        else
                        # Defense against context loss: if the PREVIOUS task is still in_progress,
                        # /clear would destroy the running work.
            local prev_status=""
            if [ -n "$LAST_DISPATCHED_TASK_ID" ] && [ -n "$board_id" ]; then
                prev_status=$(curl -sf \
                    -H "Authorization: Bearer $MC_TOKEN" \
                    "$MC_API_URL/api/v1/agent/boards/$board_id/tasks/$LAST_DISPATCHED_TASK_ID/detail" \
                    --max-time 5 2>/dev/null \
                    | python3 -c "import json,sys; print(json.load(sys.stdin).get('status',''))" 2>/dev/null || echo "")
            fi

            if [ "$prev_status" = "in_progress" ]; then
                log "WARNING: Task $task_id arrived, but previous task $LAST_DISPATCHED_TASK_ID is still in_progress — /clear SKIPPED (context preservation, see dispatch _skip_busy)"
            else
                                # Two more reasons NOT to throw the context away. Both
                                # are independent of the card switch: in both cases /clear destroys
                                # running work that nobody can restore.
                                # The reason is logged, otherwise the operator only sees
                                # a missing /clear without an explanation.
                #
                                # 1. Board lead (incident 2026-09-18): a lead creates its
                                #    cards ITSELF and works across card boundaries.
                                #    Every self-created card thus looked like a "new task"
                                #    and cleared away the running orchestration. The role
                                #    comes from the poll response (see above); the lead path
                                #    wins over the turn check, because it names the cause.
                                # 2. Running turn: detect_turn_state=working means the TUI
                                #    is working right now (e.g. the lead created this card itself
                                #    while its turn was still running). A /clear in
                                #    between deletes the turn before it is finished.
                local clear_skip_reason=""
                if [ "$is_board_lead" = "True" ]; then
                    clear_skip_reason="Board Lead — orchestrates across card boundaries"
                else
                    local turn_state
                    turn_state=$(detect_turn_state "$SESSION_NAME" 2>/dev/null || echo "unknown")
                    if [ "$turn_state" = "working" ]; then
                        clear_skip_reason="Turn running (detect_turn_state=working)"
                    fi
                fi
                if [ -n "$clear_skip_reason" ]; then
                    log "Task $task_id: /clear SKIPPED ($clear_skip_reason)"
                else
                    tmux send-keys -t "${SESSION_NAME}:0" "/clear"
                    tmux_submit "${SESSION_NAME}:0"
                    sleep 2
                    reset_turn_signal   # W2.1: do not leak the old turn state into the new task
                    log "Task $task_id: context cleared (new task, previous: ${LAST_DISPATCHED_TASK_ID:-none}, prev_status=${prev_status:-unknown})"
                fi
            fi
        fi

    else
        log "Task $task_id: re-dispatch, context kept"
    fi
    LAST_DISPATCHED_TASK_ID="$task_id"

        # Dedup via dispatch_attempt_id: same attempt_id = the same dispatch attempt,
        # no ACK from the agent yet — do not send again (prevents a loop).
        # New attempt_id = a real re-dispatch (review rejection, unblocking) — send.
        # Fallback: an empty attempt_id disables dedup (safe fallback).
    if [ "$attempt_id" = "$LAST_DISPATCHED_ATTEMPT_ID" ] && [ -n "$attempt_id" ]; then
        log "Task $task_id: attempt $attempt_id already sent, waiting for ACK"
        return
    fi
    LAST_DISPATCHED_ATTEMPT_ID="$attempt_id"

    sleep 0.5
        # Bug 12 fix (2026-05-13): paste_and_submit can fail with return 1
        # (bug 10 fix). Before: `set -euo pipefail` killed poll.sh completely, the
        # entrypoint restarted the loop, and a race condition decided whether the
        # task ran after all. Now: handle the return code explicitly — on error only a
        # WARN log, no poll.sh exit. The task stays assigned + in_progress,
        # claude either reports in by itself or the operator sees the task stuck.
        # The escalation in paste_and_submit needs the card that is BEING pasted
        # right now — CURRENT_TASK_ID still points to the previous one here (it is only set
        # below). Without these two variables a failure would block the
        # wrong card.
    PASTE_ESCALATION_TASK_ID="$task_id"
    PASTE_ESCALATION_BOARD_ID="$board_id"
    local paste_rc=0
    paste_and_submit "$TASK_PROMPT_FILE" || paste_rc=$?
    PASTE_ESCALATION_TASK_ID=""
    PASTE_ESCALATION_BOARD_ID=""
    if [ "$paste_rc" = "2" ]; then
                # Card is already blocked + field cleared (escalate_unsubmitted_nudge).
                # Do not set up turn-state tracking — otherwise the just-blocked
                # card would be set active as "working" again below.
        log "Task $task_id: prompt stayed unsent in the input field — card was blocked and reported to the lead. No turn-state tracking."
        return
    fi
    if [ "$paste_rc" != "0" ]; then
        log "WARNING: paste_and_submit returned non-zero for task $task_id — claude may process the prompt with a delay or the task is stuck. No poll.sh exit, task stays in_progress."
    else
        log "Task $task_id (attempt ${attempt_id:-unknown}) sent to claude (fire-and-forget)"
    fi

        # Initialise turn-state tracking for crashed/stagnation detection
    CURRENT_TASK_ID="$task_id"
    CURRENT_BOARD_ID="$board_id"
    LAST_TURN_STATE="working"
    STAGNATION_COUNT=0
    LAST_ACTIVITY_HASH=$(turn_activity_hash "$SESSION_NAME")
        # Reset stop-dedup marker — allows a later stop of this task to clear again.
    LAST_STOPPED_TASK_ID=""
        # Reset bug-6 dedup marker (LAST_BLOCKED_TASK_ID) as soon as we start a new
        # task — otherwise false-positive blockers in the next task
        # would no longer be reported when it REALLY is stagnation-blocked.
    LAST_BLOCKED_TASK_ID=""
        # G6: same principle for the heartbeat-control dedup — a new
        # task dispatch must not be suppressed by the escape dedup of a PREVIOUS card.
    LAST_HARD_INTERRUPT_TASK_ID=""
        # No waiting for completion — claude reports in itself via the MC API.
}

cancel_task() {
        # Idempotent via the $LAST_CANCELLED_TASK_ID marker — the backend returns state=cancelled
        # as long as the task stays failed, but we want to send ESC only ONCE (otherwise
        # every 5s poll hammers an ESC into the session). Analogous to stop_task_session().
    local task_id="$1"
    if [ "$task_id" = "${LAST_CANCELLED_TASK_ID:-}" ]; then
        return 0
    fi
    log "Task $task_id set to 'failed' externally — sending ESC to claude"
    tmux send-keys -t "${SESSION_NAME}:0" Escape
    reset_turn_signal   # W2.1: ESC aborts the turn, stop hook does not fire — lone submit otherwise until staleness
    LAST_CANCELLED_TASK_ID="$task_id"
    CURRENT_TASK_ID=""
    CURRENT_BOARD_ID=""
    LAST_TURN_STATE=""
    STAGNATION_COUNT=0
    rm -f "$TASK_LOCK_FILE" 2>/dev/null || true
    heartbeat "idle"
}

stop_task_session() {
        # Manual stop by the operator (run_control=stopped). Idempotent via the $LAST_STOPPED_TASK_ID
        # marker — the backend returns `state=stopped` as long as run_control=stopped, but
        # we want to send /clear only ONCE (otherwise every 5s poll hammers a /clear
        # into the session).
    local task_id="$1"
    if [ "$task_id" = "${LAST_STOPPED_TASK_ID:-}" ]; then
        return 0
    fi
    log "Task $task_id stopped by the operator — ESC + /clear + context reset"
    tmux send-keys -t "${SESSION_NAME}:0" Escape 2>/dev/null || true
    sleep 0.5
    tmux send-keys -t "${SESSION_NAME}:0" "/clear" 2>/dev/null || true
    tmux_submit "${SESSION_NAME}:0" 2>/dev/null || true
    reset_turn_signal   # W2.1: clear the turn signal on operator stop
    : > "$MC_CONTEXT_ENV_PATH"
    tmux set-environment -t "$SESSION_NAME" TASK_ID "" 2>/dev/null || true
    tmux set-environment -t "$SESSION_NAME" BOARD_ID "" 2>/dev/null || true
    tmux set-environment -t "$SESSION_NAME" X_DISPATCH_ATTEMPT_ID "" 2>/dev/null || true
    CURRENT_TASK_ID=""
    CURRENT_BOARD_ID=""
    LAST_TURN_STATE=""
    STAGNATION_COUNT=0
    LAST_DISPATCHED_TASK_ID=""
    LAST_DISPATCHED_ATTEMPT_ID=""
    LAST_STOPPED_TASK_ID="$task_id"
    LAST_STOPPED_AT_EPOCH=$(date +%s)
    rm -f "$TASK_LOCK_FILE" 2>/dev/null || true
    heartbeat "idle"
}

# Report the task as blocked to the backend + post a blocker comment.
# Called when poll.sh detects a crashed/stagnated turn.
report_blocker() {
    local task_id="$1"
    local reason="$2"
    local error_detail="${3:-no error detail captured}"
        # Source identifier in the comment. Default = the old wording, so the
        # two turn-state callers stay unchanged; the nudge path
        # (escalate_unsubmitted_nudge) sets its own, so the lead sees at
        # first glance that it was NOT the turn-state detection.
    local source_label="${4:-poll.sh turn-state}"
    log "Blocker erkannt auf Task $task_id: $reason"

        # Blocker comment via Python (safe JSON encoding with newlines/quotes)
    if [ -n "$CURRENT_BOARD_ID" ]; then
        POLL_REASON="$reason" POLL_ERROR="$error_detail" POLL_SOURCE="$source_label" \
        POLL_URL="$MC_API_URL/api/v1/agent/boards/$CURRENT_BOARD_ID/tasks/$task_id/comments" \
        POLL_TOKEN="$MC_TOKEN" python3 -c "
import json, os, urllib.request
reason = os.environ['POLL_REASON']
err = os.environ['POLL_ERROR']
body = {
    'content': f'**Automatisch erkannt ({os.environ[\"POLL_SOURCE\"]}):** {reason}\n\n\`\`\`\n{err}\n\`\`\`',
    'comment_type': 'blocker',
}
req = urllib.request.Request(
    os.environ['POLL_URL'],
    data=json.dumps(body).encode(),
    headers={'Authorization': 'Bearer ' + os.environ['POLL_TOKEN'], 'Content-Type': 'application/json'},
    method='POST',
)
try:
    urllib.request.urlopen(req, timeout=5)
except Exception as e:
    print(f'blocker-comment failed: {e}', file=__import__('sys').stderr)
" 2>/dev/null || true
    fi

        # Set task status to blocked (PATCH).
        # IMPORTANT: since phase 28+ agent_task_status.py:1599-1608 requires
        # blocker_type + blocker_question for status=blocked
        # (the D-14 callback-wait special case does not apply here). Without these
        # fields → HTTP 422 + task stays in_progress → watchdog stale loop
        # every 60 min (recovery_started Discord spam). So here we send
        # a complete body with blocker_type='technical_problem'.
        # W1 (review PR #529): POLL_SOURCE belongs HERE too. The
        # blocker_question is the field the lead triage reads — with
        # "turn-state auto-detection" hard-wired there, it said the opposite of
        # what the label was built for on a nudge blocker.
    POLL_REASON="$reason" POLL_ERROR="$error_detail" POLL_SOURCE="$source_label" \
    POLL_URL="$MC_API_URL/api/v1/agent/me/tasks/$task_id" \
    POLL_TOKEN="$MC_TOKEN" python3 -c "
import json, os, urllib.request
body = {
    'status': 'blocked',
    'blocker_type': 'technical_problem',
    'blocker_question': f'Agent stalled — {os.environ[\"POLL_SOURCE\"]}: {os.environ[\"POLL_REASON\"]}',
    'blocker_description': os.environ['POLL_ERROR'][:300],
}
req = urllib.request.Request(
    os.environ['POLL_URL'],
    data=json.dumps(body).encode(),
    headers={'Authorization': 'Bearer ' + os.environ['POLL_TOKEN'], 'Content-Type': 'application/json'},
    method='PATCH',
)
try:
    urllib.request.urlopen(req, timeout=5)
except Exception as e:
    print(f'status-patch failed: {e}', file=__import__('sys').stderr)
" 2>/dev/null || true

        # Free claude from the crashed/stalled state
    tmux send-keys -t "${SESSION_NAME}:0" Escape 2>/dev/null || true
    reset_turn_signal   # W2.1: ESC abort does not fire a stop hook — lone submit otherwise until staleness

    CURRENT_TASK_ID=""
    CURRENT_BOARD_ID=""
    LAST_TURN_STATE=""
    STAGNATION_COUNT=0
    rm -f "$TASK_LOCK_FILE" 2>/dev/null || true
}

deliver_comments() {
        # Hand new user comments from the poll response to claude.
        # No delivery when empty. Avoids spam from the agent's own comments
        # (the backend already filters those out via author_type).
    local response_json="$1"
    local count
    count=$(echo "$response_json" | python3 -c "
import json, sys
try:
    print(len(json.load(sys.stdin).get('new_comments') or []))
except Exception:
    print(0)
" 2>/dev/null || echo 0)
    if [ "$count" = "0" ] || [ -z "$count" ]; then
        return
    fi

    log "Liefere $count neuen Kommentar(e)/Event(s) an claude"

        # Pass the response via an env var (a heredoc would block stdin)
    export MC_POLL_RESPONSE="$response_json"
    python3 -c "
import json, os
data = json.loads(os.environ['MC_POLL_RESPONSE'])
comments = data.get('new_comments') or []
user_c = [c for c in comments if c.get('source') == 'user']
sys_c  = [c for c in comments if c.get('source') == 'system']

lines = []
if user_c:
    lines += [
        '# Neue User-Kommentare auf deinen aktiven Tasks',  # lang-de-ok
        '',
        'Der Operator hat kommentiert. Lies, antworte im Task-Thread, arbeite am Task weiter.',
        '',
    ]
    for c in user_c:
        lines.append(f\"## Task: {c['task_title']}  (id: {c['task_id']})\")
        lines.append(f\"- Zeit: {c['created_at']}\")
        lines.append('- Inhalt:')
        for line in c['content'].splitlines():
            lines.append(f'  > {line}')
        lines.append('')

if sys_c:
    if user_c:
        lines += ['---', '']
    lines += [
        '# System-Events auf deinen aktiven Tasks',
        '',
        'Automatische Events (kein User-Input). Reagiere faktenbasiert:',
        '- subtask_completed: Subtask ist fertig. Pruefe Deliverables (GET /deliverables auf Root-Task-ID!), entscheide ob Parent-Task auf review kann.',  # lang-de-ok
        '- resolution: Agent hat Task abgeschlossen.',
        '- blocker: Task blockiert. Pruefe Impact + Entscheidung.',
        '',
        '**WICHTIG — State vor Block pruefen:** Bevor du einen Task auf blocked setzt, MUSS du den aktuellen Deliverable/Task-Zustand via GET frisch abfragen. Alte Checkpoints koennten ueberholt sein.',  # lang-de-ok
        '',
    ]
    for c in sys_c:
        ct = c.get('comment_type', 'system')
        lines.append(f\"## [{ct}] {c['task_title']}  (id: {c['task_id']})\")
        lines.append(f\"- Zeit: {c['created_at']}\")
        lines.append('- Inhalt:')
        for line in c['content'].splitlines():
            lines.append(f'  > {line}')
        lines.append('')

lines.append('**Aktion:** Arbeite am relevanten Task weiter. Antwort-Kommentar nur wenn inhaltlich noetig.')  # lang-de-ok
with open(os.environ['COMMENTS_PROMPT_FILE'], 'w') as f:
    f.write('\n'.join(lines))
" || { log "deliver_comments: python parse failed — skipping"; unset MC_POLL_RESPONSE; return; }
    unset MC_POLL_RESPONSE

        # Bug 12 fix (2026-05-13): see run_task — no set-e kill on error.
    if ! paste_and_submit "$COMMENTS_PROMPT_FILE"; then
        log "WARNING: paste_and_submit for new_comments returned non-zero — comments may not have been delivered to the claude pane. Not fatal, poll loop continues."
    else
                # Delivered comments start a turn — zero the recycler clock,
                # otherwise an old idle window kills the turn seconds after the paste
                # (same gap as with comm_v2, fix 2026-08-23).
        touch_recycler_marker
    fi
}

# ── Interaction Model 2.0: turn-boundary gate for thread messages ───────────
# Only active for comm_v2 pilot agents (the backend then delivers `new_messages`).
# The legacy path deliver_comments/`new_comments` stays untouched.

# _record_ack THREAD SEQ — remembers the highest actually pasted seq
# per thread (high-water mark for the next acked_seq). One file per thread.
_record_ack() {
    local tid="$1" seq="$2"
    mkdir -p "$MSG_ACK_DIR"
    local f="$MSG_ACK_DIR/$tid"
    local cur=0
    [ -f "$f" ] && cur=$(cat "$f" 2>/dev/null || echo 0)
    [ -n "$cur" ] || cur=0
    if [ "$seq" -gt "$cur" ]; then
        echo "$seq" > "$f"
    fi
}

# msg_gate_open — 0 (open) only at a real turn boundary: claude is NOT
# working (turn_state=idle) AND the prompt shows a clean input box.
# working/crashed/unknown ⇒ 1 (closed, message stays queued).
msg_gate_open() {
    local ts
    ts=$(detect_turn_state "$SESSION_NAME" 2>/dev/null || echo "unknown")
    if [ "$ts" != "idle" ]; then
        return 1
    fi
    wait_for_clean_prompt
}

# queue_or_deliver RESPONSE_JSON — writes every received new_messages message
# as its own seq-named file into MSG_QUEUE_DIR (persisted BEFORE any paste,
# so nothing is lost on a crash and the ack is correctly only set
# after the paste). Idempotent: a redelivery overwrites the same file.
queue_or_deliver() {
    local response_json="$1"
    mkdir -p "$MSG_QUEUE_DIR"
    MC_POLL_RESPONSE="$response_json" MSG_QUEUE_DIR="$MSG_QUEUE_DIR" python3 -c "
import json, os
data = json.loads(os.environ['MC_POLL_RESPONSE'])
qdir = os.environ['MSG_QUEUE_DIR']
msgs = data.get('new_messages') or []
n = 0
for m in msgs:
    seq = int(m['seq'])
    tid = str(m['thread_id'])
        # File name <seq>__<thread_id>.msg — sort -n orders by the leading seq;
        # thread_id (UUID, no underscores) prevents a collision of the same seq
        # across different threads.
    fname = f'{seq}__{tid}.msg'
    lines = [
        '# Neue Nachricht (Interaction 2.0)',
        '',
    ]
    body = m.get('body') or ''
    lines.append(body)
    lines += ['', f\"[thread {tid} · seq {seq} · von {m.get('sender','?')} · typ {m.get('message_type','?')}]\"]
    with open(os.path.join(qdir, fname), 'w') as f:
        f.write('\n'.join(lines))
    n += 1
print(n)
" >/dev/null 2>&1 || { log "queue_or_deliver: python parse failed — skipping"; return; }
}

# flush_msg_queue — pastes all queued messages in seq order (sort -n).
# Precondition: the gate is open (the caller checks). Uses paste_and_submit
# --no-fail-open: if claude goes back into a turn in the middle of the flush (no clean
# prompt any more), the paste aborts with code 2 — the rest stays queued, NO ack.
# Only a successful paste sets the ack (high-water) and deletes the file.
# msg_queue_files — prints the base names of all queued messages, sorted numerically
# by leading seq (sort -n). Glob + nullglob instead of `ls` (SC2012).
msg_queue_files() {
    local f files
    shopt -s nullglob
    files=( "$MSG_QUEUE_DIR"/*.msg )
    shopt -u nullglob
    for f in "${files[@]}"; do
        printf '%s\n' "${f##*/}"
    done | sort -n
}

flush_msg_queue() {
    [ -d "$MSG_QUEUE_DIR" ] || return 0
    local f seq tid rest path
    while IFS= read -r f; do
        [ -n "$f" ] || continue
        path="$MSG_QUEUE_DIR/$f"
        [ -f "$path" ] || continue
        seq="${f%%__*}"
        rest="${f#*__}"
        tid="${rest%.msg}"
        local rc=0
        paste_and_submit --no-fail-open "$path" || rc=$?
        if [ "$rc" -eq 0 ]; then
                        # Pasted message = turn start: zero the recycler clock (fix
                        # 2026-08-23). ONLY on a successful paste — merely queueing is
                        # no activity, otherwise the recycler would be disabled permanently.
            touch_recycler_marker
            _record_ack "$tid" "$seq"
            rm -f "$path"
        elif [ "$rc" -eq 2 ]; then
                        # W1 (review PR #529, round 3): since the interrupt-gate
                        # fix rc 2 means two different things — PASTE_LAST_ESCALATED separates them, otherwise
                        # the log for an already escalated/blocked card
                        # wrongly says "gate closed" and whoever reads it looks in the wrong place.
            if [ "${PASTE_LAST_ESCALATED:-0}" = "1" ]; then
                log "flush_msg_queue: paste for seq $seq (thread $tid) was escalated — nudge stayed in the input field, card was blocked and the field cleared with Escape. Flush stopped, rest stays queued."
            else
                log "flush_msg_queue: paste for seq $seq (thread $tid) not possible (gate closed) — flush stopped, rest stays queued."
            fi
            return 1
        else
            log "flush_msg_queue: paste for seq $seq (thread $tid) FAILED (verify) — flush stopped, rest stays queued, no ack."
            return 1
        fi
    done < <(msg_queue_files)
    return 0
}

# _nudge_thread_seqs RESPONSE_JSON — prints "<thread_id> <max_seq>" per thread
# (highest seq PER thread) from new_messages. Empty when nothing is pending. Basis
# for the per-thread dedup (seq is only unique within a thread).
_nudge_thread_seqs() {
    echo "$1" | python3 -c "
import json, sys
try:
    data = json.load(sys.stdin)
    msgs = data.get('new_messages') or []
    per = {}
    for m in msgs:
        tid = str(m['thread_id']); s = int(m['seq'])
        if s > per.get(tid, 0):
            per[tid] = s
    for tid, s in per.items():
        print(tid, s)
except Exception:
    pass
" 2>/dev/null
}

# _nudge_state_get THREAD — prints "<last_nudged_seq> <epoch>" for THREAD from
# the state file, or "0 0" if the thread has never been nudged.
_nudge_state_get() {
    local tid="$1" line
    if [ -f "$NUDGE_STATE_FILE" ]; then
        line=$(grep "^${tid} " "$NUDGE_STATE_FILE" 2>/dev/null | head -1)
        if [ -n "$line" ]; then
            echo "${line#* }"   # thread_id abschneiden → "<seq> <epoch>"
            return 0
        fi
    fi
    echo "0 0"
}

# deliver_messages_nudge RESPONSE_JSON — nudge mode: instead of full text paste only a
# wake-up call at the turn boundary. PER-THREAD dedup via NUDGE_STATE_FILE
# (one line per thread): nudge as soon as ANY thread has a seq above its
# last nudged state OR after NUDGE_REMIND_SECONDS without progress
# (the backend keeps delivering the same seqs as long as the agent has not acked via `mc inbox`).
# Empty new_messages = everything fetched+acked → delete state.
deliver_messages_nudge() {
    local response_json="$1"
    local seqs
    seqs=$(_nudge_thread_seqs "$response_json")
    if [ -z "$seqs" ]; then
        rm -f "$NUDGE_STATE_FILE" 2>/dev/null || true
        return 0
    fi

    local now; now=$(date +%s)
    local do_nudge=0 global_max=0
    local tid mseq rest sseq sts
        # Decision + global max (only for the unique token) — heredoc instead of
        # pipe, so the assignments stay in function scope in bash 3.2.
    while read -r tid mseq; do
        [ -n "$tid" ] || continue
        [ "$mseq" -gt "$global_max" ] && global_max="$mseq"
        rest=$(_nudge_state_get "$tid")
        sseq="${rest%% *}"; sts="${rest##* }"
        [ -n "$sseq" ] || sseq=0
        [ -n "$sts" ] || sts=0
        if [ "$mseq" -gt "$sseq" ]; then
            do_nudge=1   # new, higher seq in THIS thread → nudge immediately
        elif [ $(( now - sts )) -ge "$NUDGE_REMIND_SECONDS" ]; then
            do_nudge=1   # remind: this thread has not been acked yet
        fi
    done <<EOF
$seqs
EOF
    [ "$do_nudge" -eq 1 ] || return 0

        # Only nudge at a real turn boundary (same gate as paste mode).
    if ! msg_gate_open; then
        log "deliver_messages_nudge: gate closed (claude working / prompt not clean) — nudge deferred (up to seq=$global_max)."
        return 0
    fi

    local nf
    nf="${NUDGE_TMP_FILE:-/tmp/mc-nudge.txt}"
        # Unique token (global_max + epoch) — see the comment at NUDGE_STATE_FILE.
    printf '📬 Neue Nachrichten (bis seq %s, %s) — lies sie jetzt mit: mc inbox\n' \
        "$global_max" "$now" > "$nf"
    if paste_and_submit "$nf"; then
                # Pasted nudge = turn start: zero the recycler clock (fix 2026-08-23).
                # Exactly here the group run of 22.08. died: the nudge came after >15 min idle,
                # the marker stayed old, recycler.sh killed the turn 18s later.
        touch_recycler_marker
                # One nudge covers ALL pending threads (the agent reads everything via `mc inbox`)
                # — so set the high-water for every currently pending thread.
        : > "$NUDGE_STATE_FILE"
        while read -r tid mseq; do
            [ -n "$tid" ] || continue
            printf '%s %s %s\n' "$tid" "$mseq" "$now" >> "$NUDGE_STATE_FILE"
        done <<EOF
$seqs
EOF
        log "Nudge gepastet (bis seq $global_max) — Agent holt Inhalt via 'mc inbox'."
    else
        log "WARNING: nudge paste failed (up to seq $global_max) — retry on the next poll (state unchanged)."
    fi
}

# deliver_messages RESPONSE_JSON — entry point from the poll loop (comm_v2 path).
# paste mode (default): persists new messages and flushes the queue only at
# the turn boundary. nudge mode: only a wake-up call, content via `mc inbox`.
deliver_messages() {
    local response_json="$1"
    if [ "$MSG_DELIVERY_MODE" = "nudge" ]; then
        deliver_messages_nudge "$response_json"
        return 0
    fi
    queue_or_deliver "$response_json"
        # Nothing to do when the queue is empty.
    local pending
    pending=$(msg_queue_files | grep -c . || true)
    if [ "$pending" -eq 0 ]; then
        return 0
    fi
    if msg_gate_open; then
        flush_msg_queue || true
    else
        log "deliver_messages: gate closed (claude working / prompt not clean) — $pending message(s) stay queued, no ack."
    fi
}

# response_has_new_messages RESPONSE_JSON — 0 if the key `new_messages`
# is present in the poll response (comm_v2 pilot agents only). True even for an
# empty list: allows flushing an earlier queued, not yet
# pasted message as soon as the agent goes idle.
response_has_new_messages() {
    echo "$1" | python3 -c "
import json, sys
try:
    sys.exit(0 if 'new_messages' in json.load(sys.stdin) else 1)
except Exception:
    sys.exit(1)
" 2>/dev/null
}

# run_poll_loop — the actual runtime part (trap, startup log, poll loop).
# Encapsulated in a function so poll.sh can be sourced for unit tests
# (POLL_SH_SOURCE_ONLY=1) without starting the loop — the call below is
# gated. All previous global variables stay global (unqualified
# assignments in a bash function write into the global scope).
run_poll_loop() {

# Remove a stale lock from a previous poll.sh run (e.g. after SIGKILL where the trap did not run).
rm -f "$TASK_LOCK_FILE" 2>/dev/null || true
# W2.1: clear the turn signal at poll.sh startup. A `stop` from an earlier
# container life has NO staleness limit and would otherwise be read as a fresh idle after a docker
# restart/respawn. The entrypoints additionally truncate the
# file at boot (belt and suspenders).
reset_turn_signal
# Clean up the lockfile on a clean exit. SIGKILL cannot be caught by a trap —
# so recycler.sh additionally checks whether poll.sh is still running (pgrep).
#
# TERM/INT get their own trap WITH exit: since the entrypoints forward TERM to the
# tmux windows (sigforward.sh), poll.sh really sees the signal —
# without `exit` the handler would carry on and poll.sh would keep pinging as a zombie in the dead
# container. exit 143 = 128+SIGTERM; the EXIT trap then cleans up again
# (idempotent), without changing the code.
trap 'rm -f "$TASK_LOCK_FILE"' EXIT
trap 'rm -f "$TASK_LOCK_FILE"; exit 143' TERM INT

log "Started. Polling $MC_API_URL every ${POLL_INTERVAL}s..."

# Startup-recovery flag: set to false after the first poll cycle.
# If the backend already reports `state=working` on the very first poll, the
# container/host went through a restart while a task was running — the tmux
# session is empty and claude no longer has the prompt. Then trigger recovery.
FIRST_POLL=true

while true; do
    NOW=$(date +%s)

        # Heartbeat every 30s. Bug 13 fix (2026-05-13): previously a blanket
        # "idle" was sent — even when claude is cooking. The backend had to compensate with
        # bug 2 self-heal (too aggressive, masked real inactivity).
        # Now: detect_turn_state from lib/turn-state.sh returns working|crashed|
        # idle|unknown. We map it to "working" or "idle" for the heartbeat
        # payload — the backend takes that 1:1 into agent.status (bug 2 refined).
    if [ $((NOW - LAST_HEARTBEAT)) -ge $HEARTBEAT_INTERVAL ]; then
        HB_STATE="idle"
        if [ -n "$CURRENT_TASK_ID" ]; then
            HB_TS=$(detect_turn_state "$SESSION_NAME")
            if [ "$HB_TS" = "working" ]; then
                HB_STATE="working"
            fi
        fi
        heartbeat "$HB_STATE"
        LAST_HEARTBEAT=$NOW
                # Chat-turn protection at the heartbeat cadence (30s — easily enough with a 15-minute idle
                # threshold): if a turn is running WITHOUT a board task, zero the recycler
                # clock. Covers turns > RECYCLER_IDLE_MIN and also turns not
                # started by poll.sh (sessions-chat input directly into the container).
                # No-op (early return) with an active task — task path stays unchanged.
        protect_chat_turn_if_working
    fi

        # Turn-state check — if we have an active task, check whether claude
        # is still working (vs. crashed / stagnated). See lib/turn-state.sh.
    if [ -n "$CURRENT_TASK_ID" ]; then
        CUR_STATE=$(detect_turn_state "$SESSION_NAME")

        if [ "$CUR_STATE" = "crashed" ]; then
                        # 3 CONSECUTIVE crashed detections as a minimum before the blocker fires.
                        # Single matches often happen when the agent is self-correcting from a transient
                        # error. Only a persistent crashed state
                        # (3x in a row, ~15s) is a real turn crash.
            CRASHED_COUNT=$((${CRASHED_COUNT:-0} + 1))
            if [ "$CRASHED_COUNT" -ge 3 ]; then
                ERR=$(extract_turn_error "$SESSION_NAME")
                report_blocker "$CURRENT_TASK_ID" "claude turn crashed (API/fetch error)" "$ERR"
                CRASHED_COUNT=0
            fi
        elif [ "$CUR_STATE" = "idle" ] && [ "$LAST_TURN_STATE" = "working" ]; then
                        # Was working, now idle without a completion signal → check for stagnation.
            CUR_HASH=$(turn_activity_hash "$SESSION_NAME")
            if [ "$CUR_HASH" = "$LAST_ACTIVITY_HASH" ]; then
                STAGNATION_COUNT=$((STAGNATION_COUNT + 1))
            else
                STAGNATION_COUNT=0
                LAST_ACTIVITY_HASH="$CUR_HASH"
            fi
            if [ $STAGNATION_COUNT -ge $STAGNATION_THRESHOLD ]; then
                                # Bug 6 fix (2026-05-13): final re-check before the blocker post.
                                # Long LLM reasoning can keep the pane static for 3+ min
                                # without claude actually having stopped. We wait
                                # 2s and check detect_turn_state + activity_hash again.
                                # If it is now working OR the hash changed → false positive,
                                # reset counter and no blocker.
                sleep 2
                RECHECK_STATE=$(detect_turn_state "$SESSION_NAME")
                RECHECK_HASH=$(turn_activity_hash "$SESSION_NAME")
                if [ "$RECHECK_STATE" = "working" ] || [ "$RECHECK_HASH" != "$LAST_ACTIVITY_HASH" ]; then
                    log "Stagnation re-check shows activity (state=$RECHECK_STATE, hash-change=$([ "$RECHECK_HASH" != "$LAST_ACTIVITY_HASH" ] && echo yes || echo no)) — skip blocker, reset counter."
                    STAGNATION_COUNT=0
                    LAST_ACTIVITY_HASH="$RECHECK_HASH"
                elif [ "$LAST_BLOCKED_TASK_ID" = "$CURRENT_TASK_ID" ]; then
                                        # Idempotency: already reported once for this task,
                                        # do not spam until the operator/agent reacts.
                    :
                else
                    report_blocker "$CURRENT_TASK_ID" \
                        "Agent idle after working, ${STAGNATION_THRESHOLD} cycles without a screen change" \
                        "turn ended without status completion (PATCH review/blocked/failed missing)"
                    LAST_BLOCKED_TASK_ID="$CURRENT_TASK_ID"
                fi
            fi
        elif [ "$CUR_STATE" = "working" ]; then
            LAST_TURN_STATE="working"
            STAGNATION_COUNT=0
            CRASHED_COUNT=0
            LAST_ACTIVITY_HASH=$(turn_activity_hash "$SESSION_NAME")
        else
                        # idle/unknown → reset crash counter.
            CRASHED_COUNT=0
        fi
    fi

        # Unified poll: one request, four possible states
    RESPONSE=$(poll)
    STATE=$(echo "$RESPONSE" | python3 -c "
import json, sys
try:
    print(json.load(sys.stdin).get('state', 'error'))
except Exception:
    print('error')
" 2>/dev/null || echo "error")

        # Startup recovery: the backend reports an active task, we have no local
        # context (container restart or poll.sh crash). Active polling via
        # detect_turn_state() until Claude shows a stable state — max 30s,
        # check every 2s. The backend additionally rate-limits to 1x/60s per task.
    #
        # Bug 2026-04-28: the previous PANE_SIGNALS check used grep -E '●|...' —
        # the '●' alone was a false positive: the Claude Code TUI shows '●' during
        # system-prompt initialisation (--append-system-prompt, 29KB SOUL.md).
        # detect_turn_state() correctly matches only '● Bash\(', '● Read\(' etc.
        # (space + concrete tool name) and is the canonical detection method.
    if $FIRST_POLL && [ "$STATE" = "working" ] && [ -z "$CURRENT_TASK_ID" ]; then
        STARTUP_RESOLVED=false
        STARTUP_WAIT=0
        STARTUP_MAX_WAIT=30

        while [ "$STARTUP_WAIT" -lt "$STARTUP_MAX_WAIT" ]; do
            sleep 2
            STARTUP_WAIT=$((STARTUP_WAIT + 2))
            STARTUP_TURN_STATE=$(detect_turn_state "$SESSION_NAME" 2>/dev/null || echo "unknown")

            case "$STARTUP_TURN_STATE" in
                working)
                    log "Startup-Skip recovery: turn_state=working nach ${STARTUP_WAIT}s (Claude arbeitet)"
                    STARTUP_RESOLVED=true
                    break
                    ;;
                idle|crashed)
                    log "Startup recovery: turn_state=${STARTUP_TURN_STATE} after ${STARTUP_WAIT}s → re-dispatch"
                    recover_task
                    STARTUP_RESOLVED=true
                    break
                    ;;
                *) ;;  # unknown → Claude still loading, keep waiting
            esac
        done

        if ! $STARTUP_RESOLVED; then
            log "Startup recovery: timeout after ${STARTUP_MAX_WAIT}s (turn_state=unknown) → re-dispatch"
            recover_task
        fi

        FIRST_POLL=false
        sleep "$POLL_INTERVAL"
        continue
    fi
    FIRST_POLL=false

    case "$STATE" in
        new_task)
            run_task "$RESPONSE"
            LAST_HEARTBEAT=0
            ;;
        cancelled)
            CANCEL_TASK_ID=$(echo "$RESPONSE" | python3 -c "
import json, sys
print(json.load(sys.stdin).get('task_id', '?'))" 2>/dev/null || echo "?")
            cancel_task "$CANCEL_TASK_ID"
            ;;
        stopped)
            STOP_TASK_ID=$(echo "$RESPONSE" | python3 -c "
import json, sys
print(json.load(sys.stdin).get('task_id', '?'))" 2>/dev/null || echo "?")
            stop_task_session "$STOP_TASK_ID"
            ;;
        working)
                        # Refresh the marker so the recycler knows the agent is active.
                        # Without this touch a task lasting longer than RECYCLER_IDLE_MIN
                        # (default 15 min) would be killed by the recycler — bug 2026-05-03.
            touch_recycler_marker
            ;;
        idle)
                        # Task state unchanged — only deliver comments (below).
                        # If CURRENT_TASK_ID is set but the backend reports idle → the task was
                        # completed or deleted externally. Clear the monitoring state so
                        # the recycler is not blocked permanently (release the lock).
            if [ -n "$CURRENT_TASK_ID" ]; then
                log "Task $CURRENT_TASK_ID is no longer active (state=idle) — resetting"
                CURRENT_TASK_ID=""
                CURRENT_BOARD_ID=""
                LAST_TURN_STATE=""
                STAGNATION_COUNT=0
                rm -f "$TASK_LOCK_FILE" 2>/dev/null || true
                heartbeat "idle"
            fi
            ;;
        error|*)
                        # Backend unreachable or unexpected response — do not spam.
            :
            ;;
    esac

        # Deliver comments/system events — also on new_task (a re-dispatch
        # after review_rejection sends the task prompt AND appends the operator's
        # review comment). Skip only error/cancelled/stopped.
    if [ "$STATE" != "error" ] && [ "$STATE" != "cancelled" ] && [ "$STATE" != "stopped" ]; then
        deliver_comments "$RESPONSE"
                # comm_v2 pilot: delivers `new_messages` via the turn-boundary gate. Only if
                # the backend sends the key (non-pilot agents unchanged). Also call
                # with an empty list — flushes an earlier queued message as soon as idle.
        if response_has_new_messages "$RESPONSE"; then
            deliver_messages "$RESPONSE"
        fi
    fi

    sleep "$POLL_INTERVAL"
done
}

# Only start the loop on a real run; not when sourced (tests).
if [ "$POLL_SH_SOURCE_ONLY" != "1" ]; then
    run_poll_loop
fi
