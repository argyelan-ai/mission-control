#!/usr/bin/env bash
# test-poll-health-check.sh — mock-based verification for
# scripts/poll-health-check.sh (task 3b9d3a00: align the Telegram key
# names).
#
# WHY a mock test instead of real Telegram/boss host: this script
# runs in a deployer agent container without access to the real host,
# real secrets or the real network to the Telegram bot API (deliberately so — see the
# task comments). The mock replaces ONLY `curl` with a stub binary on the
# PATH; the logic under test is exactly scripts/poll-health-check.sh,
# unchanged, byte for byte as it runs under launchd. What the mock
# does NOT prove: that the real Telegram bot token works on the host
# — that was already confirmed live before this fix (PR #546 proof of effect,
# healthcheck red -> restart), just under the wrong key name.
#
# Until now there was NO test harness for poll-health-check.sh (unlike
# docker-health-restart.sh with test-docker-health-restart.sh) — this file
# is new.
#
# Usage:
#   bash scripts/launchd/test-poll-health-check.sh
#
# Exit 0 = all scenarios PASS, exit 1 = at least one FAIL.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/../poll-health-check.sh"
TEST_ROOT="$(mktemp -d)"
BIN_DIR="$TEST_ROOT/bin"
TEST_HOME="$TEST_ROOT/home"
NOTIFY_LOG="$TEST_ROOT/notify.log"

POLL_LOG_DIR="$TEST_HOME/.mc/agents/boss-host/logs"
ENV_DIR="$TEST_HOME/Workspace/Projects/mission-control"

mkdir -p "$BIN_DIR" "$POLL_LOG_DIR" "$ENV_DIR" "$TEST_HOME/.mc"
: > "$NOTIFY_LOG"

# --- .env variants -----------------------------------------------------
# 1) Only the fallback keys (= real host state, task 3b9d3a00): the
#    reports bot keys do not exist there at all.
FALLBACK_ENV="$ENV_DIR/.env.fallback-only"
cat > "$FALLBACK_ENV" <<EOF
TELEGRAM_BOT_TOKEN=fake-fallback-token
TELEGRAM_CHAT_ID=fake-fallback-chat
EOF

# 2) Both pairs present -- the reports bot must still take precedence
#    (two bots, deliberately separate, see docs/setup/telegram.md).
BOTH_ENV="$ENV_DIR/.env.both"
cat > "$BOTH_ENV" <<EOF
TELEGRAM_REPORTS_BOT_TOKEN=fake-reports-token
TELEGRAM_REPORTS_CHAT_ID=fake-reports-chat
TELEGRAM_BOT_TOKEN=fake-fallback-token
TELEGRAM_CHAT_ID=fake-fallback-chat
EOF

# 3) No Telegram keys at all -- counter-check: must still log LOUDLY and
#    not crash (today's behaviour must not be lost).
NO_KEYS_ENV="$ENV_DIR/.env.no-keys"
cat > "$NO_KEYS_ENV" <<EOF
SOME_OTHER_KEY=irrelevant
EOF

# --- Mock curl: only relevant for the Telegram sendMessage calls in the script --
cat > "$BIN_DIR/curl" <<MOCKCURL
#!/usr/bin/env bash
NOTIFY_LOG="$NOTIFY_LOG"
{
    echo "===CURL-CALL==="
    printf '%s\n' "\$*"
} >> "\$NOTIFY_LOG"
echo '{"ok":true,"result":{"message_id":1}}'
exit 0
MOCKCURL
chmod +x "$BIN_DIR/curl"

# --- Mock awk: ONLY a container environment gap, no change to the
# script under test. poll-health-check.sh:139 uses an interval regex
# (`{19}` for the ISO timestamp) in its only awk call -- that
# works fine with gawk/BSD awk (production Mac), but the
# agent container only has mawk without interval support (tested:
# `echo abc123 | awk '/[0-9]{3}/{print}'` yields NOTHING with mawk). This
# shim recognises ONLY the one call signature (`-v cutoff=`) and reproduces exactly
# the same time-window filter logic in Python (the full
# interval-regex feature set); every other awk call is passed unchanged to
# the real system awk. scripts/poll-health-check.sh itself stays
# untouched, byte for byte.
cat > "$BIN_DIR/awk" <<'MOCKAWK'
#!/usr/bin/env bash
cutoff=""
for a in "$@"; do
    case "$a" in
        cutoff=*) cutoff="${a#cutoff=}" ;;
    esac
done
# poll-health-check.sh always calls `awk -v cutoff=... '<prog>' "$POLL_LOG"` --
# the last argument is the file path, not a stdin call. Do not touch
# stdin, otherwise the mock hangs (no EOF, no redirect from the caller).
last_arg="${@: -1}"
if [ -n "$cutoff" ] && [ -f "$last_arg" ]; then
    python3 -c '
import sys, re
cutoff, path = sys.argv[1], sys.argv[2]
in_window = False
pat = re.compile(r"^\[(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})\]")
with open(path) as f:
    for line in f:
        m = pat.match(line)
        if m:
            in_window = m.group(1) >= cutoff
        if in_window:
            sys.stdout.write(line)
' "$cutoff" "$last_arg"
else
    exec /usr/bin/awk "$@"
fi
MOCKAWK
chmod +x "$BIN_DIR/awk"

# --- Test-Helpers ------------------------------------------------------
FAILURES=0
PASS_COUNT=0
pass() { printf 'PASS  %s\n' "$1"; PASS_COUNT=$((PASS_COUNT + 1)); }
fail() { printf 'FAIL  %s\n' "$1"; FAILURES=$((FAILURES + 1)); }
assert_eq() {
    local desc="$1" expected="$2" actual="$3"
    if [ "$expected" = "$actual" ]; then
        pass "$desc (=$actual)"
    else
        fail "$desc (expected '$expected', was '$actual')"
    fi
}

notify_count() {
    grep -c '^===CURL-CALL===$' "$NOTIFY_LOG" 2>/dev/null
}

log_line_count() {
    grep -cF "$1" "$TEST_HOME/.mc/poll-health.log" 2>/dev/null
}

write_poll_log() {
    local err_line="$1"
    local ts
    ts="$(date '+%Y-%m-%dT%H:%M:%S')"
    printf '[%s] %s\n' "$ts" "$err_line" > "$POLL_LOG_DIR/poll.log"
}

# `set -euo pipefail` in the script under test + own STATE_FILE per run:
# every scenario starts with a fresh state/log, otherwise the
# alert cooldown (1x/hour/pattern) kicks in between the scenarios.
run_check() {
    rm -f "$TEST_HOME/.mc/poll-health-state" "$TEST_HOME/.mc/poll-health.log"
    HOME="$TEST_HOME" \
    PATH="$BIN_DIR:$PATH" \
    SLACK_WEBHOOK_FILE="$TEST_ROOT/no-such-webhook-file" \
    bash "$SCRIPT_PATH"
}

echo "== Test root: $TEST_ROOT =="
echo

# =============================================================================
# Scenario 1 — proof of effect fallback: only TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID
# are present in the .env (real host state). The watcher must still
# deliver -- arrive at the (mock) Telegram with the RIGHT values, not
# just enter the code branch.
# =============================================================================
echo "--- Scenario 1: proof of effect fallback (only command bot keys present) ---"
cp "$FALLBACK_ENV" "$ENV_DIR/.env"
write_poll_log "poll.sh: line 210: mc: command not found"

run_check >/dev/null 2>&1
RC_S1=$?

assert_eq "Scenario1: script runs through cleanly with fallback keys (exit 0)" "0" "$RC_S1"
assert_eq "Scenario1: exactly 1 message delivered via the fallback path" "1" "$(notify_count)"
LAST_MARKER_LINE=$(grep -n '^===CURL-CALL===$' "$NOTIFY_LOG" | tail -n 1 | cut -d: -f1)
LAST_CURL_CALL=$(tail -n "+$LAST_MARKER_LINE" "$NOTIFY_LOG")
echo "$LAST_CURL_CALL" | grep -q "botfake-fallback-token/sendMessage" \
    && pass "Scenario1: curl call uses the fallback TOKEN from TELEGRAM_BOT_TOKEN" \
    || fail "Scenario1: curl call does NOT use the expected fallback TOKEN"
echo "$LAST_CURL_CALL" | grep -q "chat_id=fake-fallback-chat" \
    && pass "Scenario1: curl call uses the fallback CHAT_ID from TELEGRAM_CHAT_ID" \
    || fail "Scenario1: curl call does NOT use the expected fallback CHAT_ID"
[ "$(log_line_count "ALERT sent")" -ge 1 ] \
    && pass "Scenario1: 'ALERT sent' in the log -- delivery confirmed, not just code path entered" \
    || fail "Scenario1: no 'ALERT sent' in the log"
rm -f "$ENV_DIR/.env"
echo

# =============================================================================
# Scenario 2 — precedence: if BOTH key pairs are present, the
# dedicated reports bot still wins (two bots, deliberately separate) -- the fallback
# must not displace a fully configured reports bot pair.
# =============================================================================
echo "--- Scenario 2: reports bot takes precedence over the fallback when both are present ---"
cp "$BOTH_ENV" "$ENV_DIR/.env"
write_poll_log "poll.sh: line 210: mc: command not found"

run_check >/dev/null 2>&1
RC_S2=$?

assert_eq "Scenario2: script runs through cleanly (exit 0)" "0" "$RC_S2"
LAST_MARKER_LINE=$(grep -n '^===CURL-CALL===$' "$NOTIFY_LOG" | tail -n 1 | cut -d: -f1)
LAST_CURL_CALL=$(tail -n "+$LAST_MARKER_LINE" "$NOTIFY_LOG")
echo "$LAST_CURL_CALL" | grep -q "botfake-reports-token/sendMessage" \
    && pass "Scenario2: curl call uses the REPORTS TOKEN, not the fallback" \
    || fail "Scenario2: curl call does NOT use the expected REPORTS TOKEN"
echo "$LAST_CURL_CALL" | grep -q "chat_id=fake-reports-chat" \
    && pass "Scenario2: curl call uses the REPORTS CHAT_ID, not the fallback" \
    || fail "Scenario2: curl call does NOT use the expected REPORTS CHAT_ID"
rm -f "$ENV_DIR/.env"
echo

# =============================================================================
# Scenario 3 — counter-check: if ALL Telegram keys are missing (neither REPORTS_* nor
# the fallback keys) and no Slack webhook is configured, it must still be
# logged LOUDLY and nothing may crash -- above all the script must not
# die silently under `set -euo pipefail` already at the `grep` for the missing keys
# (before this fix that was a real, independent risk:
# without `|| true`, `grep` returns exit 1 when the line is missing completely, and
# pipefail+set -e end the script BEFORE the first log() call).
# =============================================================================
echo "--- Scenario 3: counter-check -- no Telegram keys at all, no Slack webhook ---"
cp "$NO_KEYS_ENV" "$ENV_DIR/.env"
write_poll_log "poll.sh: line 210: mc: command not found"
NOTIFY_BEFORE_S3="$(notify_count)"

run_check >/dev/null 2>&1
RC_S3=$?

assert_eq "Scenario3: script exits cleanly (exit 0), no set -e abort" "0" "$RC_S3"
assert_eq "Scenario3: no curl call -- neither REPORTS_* nor fallback keys present" "$NOTIFY_BEFORE_S3" "$(notify_count)"
[ "$(log_line_count "WARNING: neither Telegram env nor Slack webhook file present")" -ge 1 ] \
    && pass "Scenario3: WARNING logged -- still loud, not silent" \
    || fail "Scenario3: no WARNING logged -- the counter-check would have failed silently"
rm -f "$ENV_DIR/.env"
echo

# =============================================================================
echo "== Result: $PASS_COUNT PASS, $FAILURES FAIL =="
echo "== Logs/state for manual inspection: $TEST_ROOT =="

if [ "$FAILURES" -gt 0 ]; then
    exit 1
fi
exit 0
