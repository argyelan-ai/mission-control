#!/usr/bin/env bash
# poll-health-check.sh — silent-failure monitor for boss host poll.sh
#
# Background: on 2026-04-23 the boss host ran ~2 weeks with a shell-escape
# bug (bug C) in deliver_comments(). The error produced these log lines on every system
# comment dispatch:
#   poll.sh: line XXX: mc: command not found
#   poll.sh: line XXX: command substitution: syntax error
# Silent regression — nobody grepped, close reminders did not reach the boss for 2 weeks,
# but the safety-net auto-close (PR #68) masked it.
#
# This script runs every 5min via launchd (~/Library/LaunchAgents/
# com.mc.poll-health.plist), checks the last 5min window of
# ~/.mc/agents/boss-host/logs/poll.log for error patterns and alerts
# via the reports Telegram bot if any are found.
#
# A state file prevents alert spam: 1x per error pattern per hour.
#
# Stop:
#   launchctl unload ~/Library/LaunchAgents/com.mc.poll-health.plist

set -euo pipefail

POLL_LOG="$HOME/.mc/agents/boss-host/logs/poll.log"
STATE_FILE="$HOME/.mc/poll-health-state"
LOG_FILE="$HOME/.mc/poll-health.log"

# Lookback window: last 6min (5min interval + 1min buffer). If the poll
# log is 5min+ old, tail -n 500 is evaluated anyway. That is OK —
# alert state dedup prevents repetition.
LOOKBACK_MIN=6

# Dedup cooldown: max 1 alert per error pattern per 3600s.
ALERT_COOLDOWN=3600

# Error patterns: regex → label
# If one of the patterns matches → alert with the label as error type.
declare -a PATTERNS=(
    "command substitution.*syntax error|BossPoll: Python shell escape (bug C regression)"
    "deliver_comments: python parse failed|BossPoll: deliver_comments python crash"
    "command not found|BossPoll: host command missing (PATH or tool reference broken)"
    "ERROR.*asyncpg|BossPoll: DB integrity error from the backend"
    "active-task-recovery.*5[0-9][0-9]|BossPoll: Active-Task-Recovery 5xx"
)

# Telegram Bot env
ENV_FILE="$HOME/Workspace/Projects/mission-control/.env"

# Slack incoming webhook (R4): file with exactly the webhook URL, 600 permissions.
# DELIBERATELY a file and not an MC API call — this watcher must also be able to alert
# when MC itself is down (MC independence is the invariant).
# Telegram keeps running in parallel (Telegram stays an optional channel).
SLACK_WEBHOOK_FILE="${SLACK_WEBHOOK_FILE:-$HOME/.mc/secrets/mission-control/slack-webhook-alerts}"

log() { echo "[$(date '+%Y-%m-%dT%H:%M:%S')] $*" >> "$LOG_FILE"; }

if [ ! -f "$POLL_LOG" ]; then
    log "ERROR: poll.log not found: $POLL_LOG"
    exit 0  # No failure — maybe the boss is just not set up
fi

# Pull token + chat ID from .env (only these keys — leak no others).
# Prefers the separate reports bot (TELEGRAM_REPORTS_*, see docs/setup/
# telegram.md); if it is missing on this host (most common case: only the command
# bot is set up), the watcher falls back to TELEGRAM_BOT_TOKEN/_CHAT_ID
# instead of going silent — same reasoning as in
# docker-health-restart.sh notify().
# shellcheck disable=SC1090
REPORTS_TOKEN=""
REPORTS_CHAT=""
if [ -f "$ENV_FILE" ]; then
    REPORTS_TOKEN=$(grep -E '^TELEGRAM_REPORTS_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
    REPORTS_CHAT=$(grep -E '^TELEGRAM_REPORTS_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
    if [ -z "$REPORTS_TOKEN" ] || [ -z "$REPORTS_CHAT" ]; then
        REPORTS_TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
        REPORTS_CHAT=$(grep -E '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
    fi
fi

SLACK_WEBHOOK=""
if [ -f "$SLACK_WEBHOOK_FILE" ]; then
    SLACK_WEBHOOK=$(head -n 1 "$SLACK_WEBHOOK_FILE" | tr -d '[:space:]')
fi

if { [ -z "$REPORTS_TOKEN" ] || [ -z "$REPORTS_CHAT" ]; } && [ -z "$SLACK_WEBHOOK" ]; then
    log "WARNING: neither Telegram env nor Slack webhook file present — no alert possible"
    exit 0
fi

# State format: each line `LABEL\tTIMESTAMP` (TAB as separator so labels
# may contain spaces). macOS bash 3.2 has no associative arrays,
# hence grep-based lookups instead of declare -A.
touch "$STATE_FILE"

_get_last_alert() {
    local key="$1"
    # Exact-match key up to TAB, return TS. grep exit 1 on no match is OK here —
    # we catch it via || true so pipefail does not kill the whole script.
    { grep -F "$(printf '%s\t' "$key")" "$STATE_FILE" 2>/dev/null || true; } | tail -n 1 | cut -f2
}

_set_last_alert() {
    local key="$1" ts="$2"
    # Remove old entries for this key, append the new one
    grep -vF "$(printf '%s\t' "$key")" "$STATE_FILE" > "$STATE_FILE.tmp" 2>/dev/null || true
    printf '%s\t%s\n' "$key" "$ts" >> "$STATE_FILE.tmp"
    mv "$STATE_FILE.tmp" "$STATE_FILE"
}

_cleanup_state() {
    local now="$1" max_age="$2"
    local tmp="$STATE_FILE.tmp"
    : > "$tmp"
    while IFS=$'\t' read -r key ts; do
        [ -z "$key" ] && continue
        if [ "$((now - ts))" -lt "$max_age" ] 2>/dev/null; then
            printf '%s\t%s\n' "$key" "$ts" >> "$tmp"
        fi
    done < "$STATE_FILE"
    mv "$tmp" "$STATE_FILE"
}

NOW_EPOCH=$(date +%s)

# Extract the lookback window — TIME-BASED, not line-based.
#
# We used to use `tail -n 500` as an approximation. Problem: at a ~30s
# heartbeat interval, 500 lines are several HOURS of history. Historical
# errors from before a fix (e.g. 2026-04-23 bug C before PR #85) thus stayed
# visible in the tail window until the next log rotation and triggered
# a new alert after every 1h cooldown. Result: false alarms for long-since
# fixed errors.
#
# Now: awk filters only lines that belong to a log entry within the
# last $LOOKBACK_MIN minutes. Error lines without their own timestamp
# (e.g. bash error `poll.sh: line 210: mc: command not found`) follow a
# timestamped heartbeat line — awk carries the "in_window" flag along.
CUTOFF_TS=$(date -v-${LOOKBACK_MIN}M '+%Y-%m-%dT%H:%M:%S' 2>/dev/null || date -d "-${LOOKBACK_MIN} minutes" '+%Y-%m-%dT%H:%M:%S')
RECENT_LOG=$(awk -v cutoff="$CUTOFF_TS" '
    /^\[[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\]/ {
        ts = substr($0, 2, 19)
        in_window = (ts >= cutoff) ? 1 : 0
    }
    in_window
' "$POLL_LOG" 2>/dev/null || echo "")

alert_count=0
for pattern_spec in "${PATTERNS[@]}"; do
    pattern="${pattern_spec%%|*}"
    label="${pattern_spec#*|}"

    # Grep extended regex, case-sensitive (poll.log logs are in German+English,
    # the error patterns are deliberately English/shell standard). Only the
    # FIRST match line per run — details are shown by the alert text.
    first_match=$(echo "$RECENT_LOG" | grep -E "$pattern" | tail -n 1 || true)
    [ -z "$first_match" ] && continue

    # Dedup: was the last alert for this label < $ALERT_COOLDOWN seconds ago?
    last_ts="$(_get_last_alert "$label")"
    last_ts="${last_ts:-0}"
    age=$((NOW_EPOCH - last_ts))
    if [ "$age" -lt "$ALERT_COOLDOWN" ]; then
        log "Match '$label' supressed (cooldown: ${age}s < ${ALERT_COOLDOWN}s)"
        continue
    fi

    # Send the alert — fan out to both channels (Telegram + Slack webhook);
    # counts as sent if AT LEAST one arrived. A dead channel
    # must block neither the other nor the next pattern check.
    sample=$(echo "$first_match" | head -c 300)
    now_human=$(date '+%Y-%m-%d %H:%M:%S')
    sent_any=0

    if [ -n "$REPORTS_TOKEN" ] && [ -n "$REPORTS_CHAT" ]; then
        msg="⚠️ <b>MC Health-Check Alert</b>

<b>Pattern:</b> ${label}

<b>Log sample:</b>
<code>$(echo "$sample" | sed 's/</\&lt;/g; s/>/\&gt;/g')</code>

<b>File:</b> <code>${POLL_LOG}</code>
<b>Time:</b> ${now_human}

<i>Next alert for this pattern at the earliest in $((ALERT_COOLDOWN/60))min.</i>"

        response=$(curl -sf "https://api.telegram.org/bot${REPORTS_TOKEN}/sendMessage" \
            -d "chat_id=${REPORTS_CHAT}" \
            --data-urlencode "text=${msg}" \
            -d "parse_mode=HTML" \
            --max-time 10 2>&1) && sent_any=1 || \
            log "ERROR: Telegram alert failed for '$label': $response"
    fi

    if [ -n "$SLACK_WEBHOOK" ]; then
        # Build the JSON safely via python3 (log samples contain quotes/backslashes)
        slack_payload=$(python3 - "$label" "$sample" "$POLL_LOG" "$now_human" <<'PYEOF'
import json, sys
label, sample, poll_log, now = sys.argv[1:5]
print(json.dumps({"text": (
    f":warning: *MC Health-Check Alert*\n\n"
    f"*Pattern:* {label}\n\n*Log sample:*\n```{sample}```\n"
    f"*File:* `{poll_log}`\n*Time:* {now}"
)}))
PYEOF
        )
        slack_response=$(curl -sf -X POST -H 'Content-type: application/json' \
            -d "$slack_payload" "$SLACK_WEBHOOK" --max-time 10 2>&1) && sent_any=1 || \
            log "ERROR: Slack alert failed for '$label': $slack_response"
    fi

    if [ "$sent_any" -eq 0 ]; then
        continue  # no channel accepted -> do not set a cooldown, retry on the next run
    fi

    log "ALERT sent: '$label' — sample: $first_match"
    _set_last_alert "$label" "$NOW_EPOCH"
    alert_count=$((alert_count + 1))
done

# State cleanup: remove entries older than 48h (172800s)
_cleanup_state "$NOW_EPOCH" 172800

if [ "$alert_count" -gt 0 ]; then
    log "Run finished — $alert_count alert(s) sent"
fi
