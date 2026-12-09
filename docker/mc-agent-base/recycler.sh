#!/bin/bash
# recycler.sh — claude process watchdog (phase 3, MEM-01).
# Lives in tmux window 2. Polls the claude process in window 0 every 60s
# and respawns it (`tmux respawn-pane -t {session}:0 -k`) when:
#   1. idle ≥ 15 min (mtime of /home/agent/.claude/last-task.marker), OR
#   2. claude RSS > $RECYCLER_RSS_MB_THRESHOLD MB (default 1500), OR
#   3. (debounce: only if the last recycle was ≥ 5 min ago)
#
# Guard: TASK_LOCK_FILE (/home/agent/.task-active.lock) — if poll.sh has an
# active task (file exists + poll.sh is running), the idle kill is blocked.
# Stale-lock protection: if poll.sh is no longer running (pgrep), ignore the lock.
#
# Window 1 (poll.sh) is NOT touched — task polling keeps running.
# Kill switch: AGENT_RECYCLER_ENABLED=false → no-op via exec sleep infinity.
#
# openclaude scope: pgrep -x claude (exact basename). openclaude does NOT match
# → openclaude agents: silent no-op. The operator can set RECYCLER_PROCESS_NAME if
# they want to include them (deferred per CONTEXT Open Question 1).
#
# Marker bootstrap: always an unconditional touch of $MARKER on start → every freshly
# started container gets a fresh idle window. A stale mtime on the
# persistent host mount could otherwise trigger an immediate idle recycle (fix 2026-06-27).
#
# Logs go to PID-1 stdout (pitfall 6): echo ... >> /proc/1/fd/1 so that
# docker logs mc-agent-{slug} sees the lines.
#
# See ADR-024 (Claude process recycling) for design + rollback.

set -euo pipefail

# Shared process-inspection helpers (proc_rss_mb / proc_state / proc_alive).
# Synced from docker/shared/recycler-lib.sh via scripts/build-agent-images.sh.
# shellcheck source=/dev/null
. "$(dirname "$0")/recycler-lib.sh"

SESSION="${AGENT_NAME:-agent}"
INTERVAL="${RECYCLER_INTERVAL_SECONDS:-60}"
IDLE_THRESHOLD_MIN="${RECYCLER_IDLE_MIN:-15}"
RSS_THRESHOLD_MB="${RECYCLER_RSS_MB_THRESHOLD:-1500}"
DEBOUNCE_MIN="${RECYCLER_DEBOUNCE_MIN:-5}"
PROCESS_NAME="${RECYCLER_PROCESS_NAME:-claude}"
MARKER="/home/agent/.claude/last-task.marker"
RECYCLE_MARKER="/tmp/recycler-last-recycle.epoch"
TASK_LOCK_FILE="/home/agent/.task-active.lock"

# ── V5 Input Validation: RSS_THRESHOLD_MB must be a positive integer ≥100 ──
if ! [[ "$RSS_THRESHOLD_MB" =~ ^[0-9]+$ ]] || [ "$RSS_THRESHOLD_MB" -lt 100 ]; then
    echo "[agent-recycler] FATAL: RECYCLER_RSS_MB_THRESHOLD must be positive integer >=100, got: $RSS_THRESHOLD_MB" >> /proc/1/fd/1
    exec sleep infinity
fi

# ── Log helper: write to PID-1 stdout so docker logs sees it (Pitfall 6) ──
log() {
    echo "[agent-recycler $(date -u +%Y-%m-%dT%H:%M:%SZ)] $*" >> /proc/1/fd/1
}

# ── Kill-switch: strict parse, fail-closed (V5: anything != "true" disables) ──
if [ "${AGENT_RECYCLER_ENABLED:-true}" != "true" ]; then
    log "disabled (AGENT_RECYCLER_ENABLED=${AGENT_RECYCLER_ENABLED:-unset}) — sleeping forever"
    exec sleep infinity
fi

log "starting (session=$SESSION interval=${INTERVAL}s idle=${IDLE_THRESHOLD_MIN}min rss_max=${RSS_THRESHOLD_MB}MB debounce=${DEBOUNCE_MIN}min process=$PROCESS_NAME)"

# ── Bootstrap marker: always refresh mtime on (re)start ──
# The marker lives on a persistent host-mount (~/.mc/agents/<slug>/claude-config →
# /home/agent/.claude) and survives container recreates with its old mtime intact.
# A conditional [ -f ] || touch would skip the refresh → the recycler sees an idle
# window of "hours since last session" and fires an immediate idle-recycle, killing
# the agent mid-task (live incident 2026-06-26, idle_min=2279).
# Unconditional touch gives every freshly (re)started container a clean slate.
mkdir -p "$(dirname "$MARKER")"; touch "$MARKER"

do_recycle() {
    local trigger="$1" rss="$2" idle="$3"
    # Re-read mtime IMMEDIATELY before kill (Pitfall 3 — race window).
    local now last fresh_idle
    now=$(date +%s)
    last=$(stat -c %Y "$MARKER" 2>/dev/null || echo "$now")
    fresh_idle=$(( (now - last) / 60 ))
    if [ "$trigger" = "idle" ] && [ "$fresh_idle" -lt "$IDLE_THRESHOLD_MIN" ]; then
        log "abort recycle: dispatch arrived during decision (idle was ${idle}min, now ${fresh_idle}min)"
        return
    fi
    # Bug 3 fix (2026-05-13): log "recycled" AFTER a successful respawn,
    # not before. Previously the recycler logged "recycled claude (rss_mb=0,...)"
    # even when tmux respawn-pane failed or the PID never matched → the
    # logs contradicted reality (an openclaude agent kept running happily despite
    # the "recycled" entry).
    if ! tmux respawn-pane -t "${SESSION}:0" -k 2>/dev/null; then
        log "ERROR: tmux respawn-pane failed — session=$SESSION may be missing (no-op, claude still running)"
        return
    fi
    log "recycled claude (trigger=${trigger}, rss_mb=${rss}, idle_min=${idle})"
    echo "$now" > "$RECYCLE_MARKER" 2>/dev/null || true
}

# ── Main loop ──
while true; do
    sleep "$INTERVAL"

    # Cooldown / debounce check (Pattern 5)
    if [ -f "$RECYCLE_MARKER" ]; then
        LAST_RECYCLE=$(cat "$RECYCLE_MARKER" 2>/dev/null || echo 0)
        NOW=$(date +%s)
        SINCE_LAST_MIN=$(( (NOW - LAST_RECYCLE) / 60 ))
        if [ "$SINCE_LAST_MIN" -lt "$DEBOUNCE_MIN" ]; then
            continue
        fi
    fi

    # Find target process PID — exact basename match (Pitfall 4)
    PID=$(pgrep -x "$PROCESS_NAME" 2>/dev/null | head -1 || true)
    if [ -z "$PID" ]; then
        # process not running yet (mid-restart, or the openclaude case) — skip
        continue
    fi
    # Process inspection via /proc — works on both BusyBox (Alpine) and GNU userlands.
    # proc_alive returns false for zombies/dead/missing — replaces the old kill -0 check
    # which couldn't distinguish "alive but stopped" from "zombie".
    STATE=$(proc_state "$PID")
    if ! proc_alive "$PID"; then
        log "skip: PID=$PID state=$STATE (not alive — zombie/dead/missing, process=$PROCESS_NAME)"
        continue
    fi

    # RSS in MB via /proc/$PID/status VmRSS line.
    # Bug fix 2026-05-17: previously `ps -o rss= -p $PID` on BusyBox failed
    # (no -p flag) → false-positive "rss-unreadable (zombie/dead)" every minute
    # on Alpine-based agents. /proc is distribution-agnostic.
    RSS_MB=$(proc_rss_mb "$PID")
    if [ -z "$RSS_MB" ]; then
        log "skip: PID=$PID VmRSS unreadable (kernel thread? proc-entry race?). state=$STATE process=$PROCESS_NAME"
        continue
    fi

    # Idle calc
    NOW=$(date +%s)
    LAST=$(stat -c %Y "$MARKER" 2>/dev/null || echo "$NOW")
    IDLE_MIN=$(( (NOW - LAST) / 60 ))

    # G4 (parity audit #521): a silent child process is work. A
    # long pytest/build run renders NOTHING in the pane — the marker stays
    # old, IDLE_MIN rises, and the recycler killed a working agent
    # (12.09.: "idle after working, 36 cycles", twice
    # orphaned_run_redispatched). CPU/IO activity of the TUI process OR
    # one of its descendants counts as life: jiffies delta (utime+stime from
    # /proc/<pid>/stat) over the process tree between two loop ticks —
    # progress, not cumulative load. Only the IDLE path is affected —
    # the RSS threshold (memory hygiene) stays untouched.
    #
    # Review-blocker rule: subtree_busy must run EVERY tick, not only
    # behind the IDLE-threshold AND. The first call only primes the baseline
    # and returns false — exactly the tick in which IDLE_MIN reaches the
    # threshold would otherwise be the PRIMING tick, and a busy silent
    # child process would be recycled as "not busy" right there.
    # Continuous calls keep the baseline fresh; the guard only evaluates
    # the cached delta result in the threshold case.
    SUBTREE_BUSY_NOW=false
    subtree_busy "$PID" && SUBTREE_BUSY_NOW=true
    if [ "$IDLE_MIN" -ge "$IDLE_THRESHOLD_MIN" ] && [ "$SUBTREE_BUSY_NOW" = "true" ]; then
        log "abort recycle: silent child busy (pid=$PID busy=$(subtree_cpu_jiffies "$PID"), idle=${IDLE_MIN}min) — work without pane output"
        continue
    fi

    # Task-lock guard: if poll.sh has an active task AND is still running,
    # block the idle kill. Stale-lock protection: only respect the lock if poll.sh
    # is still running (prevents an eternal block after a poll.sh crash).
    if [ "$IDLE_MIN" -ge "$IDLE_THRESHOLD_MIN" ] && [ -f "$TASK_LOCK_FILE" ]; then
        LOCK_TASK_ID=$(cat "$TASK_LOCK_FILE" 2>/dev/null || echo "")
        if [ -n "$LOCK_TASK_ID" ] && pgrep -f "poll.sh" > /dev/null 2>&1; then
            log "abort recycle: active task=$LOCK_TASK_ID (lock file present, poll.sh running) — idle=${IDLE_MIN}min"
            continue
        fi
        log "stale lock detected (task=$LOCK_TASK_ID, poll.sh not running) — proceeding with recycle"
    fi

    # Decision (idle takes precedence — primary path; threshold is safety net)
    if [ "$IDLE_MIN" -ge "$IDLE_THRESHOLD_MIN" ]; then
        do_recycle "idle" "$RSS_MB" "$IDLE_MIN"
    elif [ "$RSS_MB" -gt "$RSS_THRESHOLD_MB" ]; then
        do_recycle "threshold" "$RSS_MB" "$IDLE_MIN"
    fi
done
