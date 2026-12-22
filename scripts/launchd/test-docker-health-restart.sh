#!/usr/bin/env bash
# test-docker-health-restart.sh — mock-based verification for
# scripts/docker-health-restart.sh (task 6a5ea249: host watcher).
#
# WHY a mock test instead of a real Docker/launchctl: this script was
# written by a deployer agent container that itself has neither `docker`
# nor `launchctl` nor host SSH access (deliberately so — see the
# task comments). The mock replaces ONLY `docker` and `curl` with
# stub binaries on the PATH; the logic under test is exactly
# scripts/docker-health-restart.sh, unchanged, byte for byte as it runs
# under launchd. What the mock does NOT prove: that `/usr/local/bin/docker`
# exists on the real Mac mini, that launchd actually fires the script
# every 60s, and that the real Telegram bot token works — that
# has to be checked live once after the host installation (see README.md).
#
# Usage:
#   bash scripts/launchd/test-docker-health-restart.sh
#
# Exit 0 = all scenarios PASS, exit 1 = at least one FAIL.
#
# LESSON for anyone who later adds a REAL container sabotage here
# (instead of the health-file mocks below): `kill -STOP 1` against the PID 1
# process INSIDE the container does nothing — Linux ignores stop/kill signals
# to PID 1 from its own namespace. In the proof of effect of PR #546 the
# first two sabotage attempts (Playwright, then Chromium via PID 1 signal)
# therefore came to nothing; only freezing a CHILD PROCESS in the cdp-browser
# container (today: the main chromium process) turned the healthcheck red. So if you want
# to sabotage live instead of mocked: hit the child process, not
# PID 1 (paid-for experience, do not learn it from scratch again).

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SCRIPT_PATH="$SCRIPT_DIR/../docker-health-restart.sh"
TEST_ROOT="$(mktemp -d)"
BIN_DIR="$TEST_ROOT/bin"
TEST_HOME="$TEST_ROOT/home"
REGISTRY="$TEST_ROOT/registry.tsv"
HEALTH_DIR="$TEST_ROOT/health"
RESTART_LOG="$TEST_ROOT/restart.log"
NOTIFY_LOG="$TEST_ROOT/notify.log"
FAKE_ENV="$TEST_ROOT/fake.env"
CURL_FAIL_FLAG="$TEST_ROOT/curl-should-fail"

mkdir -p "$BIN_DIR" "$TEST_HOME" "$HEALTH_DIR"
: > "$REGISTRY"
: > "$RESTART_LOG"
: > "$NOTIFY_LOG"

cat > "$FAKE_ENV" <<EOF
TELEGRAM_REPORTS_BOT_TOKEN=fake-test-token
TELEGRAM_REPORTS_CHAT_ID=fake-test-chat
EOF

# --- Broken .env for the blocker 1 probe: TOKEN key is missing completely (rename/
# commenting out/typo) — CHAT_ID is there, which per review is enough
# to let the old watcher die silently.
BROKEN_ENV_MISSING_TOKEN="$TEST_ROOT/broken-missing-token.env"
cat > "$BROKEN_ENV_MISSING_TOKEN" <<EOF
TELEGRAM_REPORTS_CHAT_ID=fake-test-chat
EOF

# --- .env as it actually looks on the real host (task 3b9d3a00):
# TELEGRAM_REPORTS_* does not exist there at all, only the command bot keys.
# Proves the fallback path (scenario 10), not only that the branch is entered
# but that a message actually arrives at the mock Telegram.
FALLBACK_ENV="$TEST_ROOT/fallback-only.env"
cat > "$FALLBACK_ENV" <<EOF
TELEGRAM_BOT_TOKEN=fake-fallback-token
TELEGRAM_CHAT_ID=fake-fallback-chat
EOF

# --- .env without any Telegram key (counter-check scenario 11): neither
# REPORTS_* nor the fallback keys are present. Must still log
# LOUDLY and must not crash — today's behaviour must not be lost.
NO_TELEGRAM_KEYS_ENV="$TEST_ROOT/no-telegram-keys.env"
cat > "$NO_TELEGRAM_KEYS_ENV" <<EOF
SOME_OTHER_KEY=irrelevant
EOF

# --- Mock docker: ps/inspect/restart against $REGISTRY + $HEALTH_DIR ---------
cat > "$BIN_DIR/docker" <<MOCKDOCKER
#!/usr/bin/env bash
REGISTRY="$REGISTRY"
HEALTH_DIR="$HEALTH_DIR"
RESTART_LOG="$RESTART_LOG"

if [ "\$1" = "ps" ]; then
    svc=""
    prev=""
    for a in "\$@"; do
        if [ "\$prev" = "--filter" ]; then
            svc="\${a#label=com.docker.compose.service=}"
        fi
        prev="\$a"
    done
    awk -F'\t' -v svc="\$svc" '\$1==svc{print \$2}' "\$REGISTRY"
    exit 0
fi

if [ "\$1" = "inspect" ]; then
    container=""
    for a in "\$@"; do container="\$a"; done  # last arg, bash-3.2 compatible (kein \${@: -1})
    if [ -f "\$HEALTH_DIR/\$container" ]; then
        cat "\$HEALTH_DIR/\$container"
    else
        echo "missing"
    fi
    exit 0
fi

if [ "\$1" = "restart" ]; then
    container="\$2"
    printf '%s\t%s\n' "\$(date +%s)" "\$container" >> "\$RESTART_LOG"
    exit 0
fi

echo "mock-docker: unhandled args: \$*" >&2
exit 1
MOCKDOCKER
chmod +x "$BIN_DIR/docker"

# --- Mock curl: only relevant for the Telegram notify() calls in the script ----
# Controllable via the CURL_FAIL_FLAG file (blocker 2 probe: simulates a
# Telegram outage/network hang without touching the real network) — `touch`/`rm`
# switches the failure case at runtime without recreating the mock.
cat > "$BIN_DIR/curl" <<MOCKCURL
#!/usr/bin/env bash
NOTIFY_LOG="$NOTIFY_LOG"
FAIL_FLAG="$CURL_FAIL_FLAG"
{
    echo "===CURL-CALL==="
    printf 'ts=%s\n' "\$(date +%s)"
    printf '%s\n' "\$*"
} >> "\$NOTIFY_LOG"
if [ -f "\$FAIL_FLAG" ]; then
    echo "mock-curl: simulated network error (blocker 2 probe)" >&2
    exit 7
fi
echo '{"ok":true,"result":{"message_id":1}}'
exit 0
MOCKCURL
chmod +x "$BIN_DIR/curl"

# --- Test-Helpers -----------------------------------------------------------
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

register_container() {
    local svc="$1" container="$2" health="$3"
    printf '%s\t%s\n' "$svc" "$container" >> "$REGISTRY"
    echo "$health" > "$HEALTH_DIR/$container"
}

set_health() {
    echo "$2" > "$HEALTH_DIR/$1"
}

restart_count_for() {
    # grep -c already prints "0" on 0 matches AND returns exit code 1 —
    # an extra "|| echo 0" would append a second "0" line.
    grep -cF "$(printf '\t%s' "$1")" "$RESTART_LOG" 2>/dev/null
}

notify_count() {
    # Every notify message is itself multi-line (HTML with blank lines) —
    # wc -l on the raw log would count lines INSIDE a message.
    # The mock curl therefore writes an explicit separator per call. Counts
    # EVERY curl call (also failed ones, blocker 2 probes) — for
    # "really delivered" use the log lines "...-NOTICE sent".
    grep -c '^===CURL-CALL===$' "$NOTIFY_LOG" 2>/dev/null
}

log_line_count() {
    grep -cF "$1" "$TEST_HOME/.mc/docker-health-restart.log" 2>/dev/null
}

# Debounce (debounce ticks, recovery ticks) and the broken .env are
# deliberately NOT in the run_tick default, but via CUR_DEBOUNCE/CUR_HEALTHY_CLEAR
# preset to "1" (= effective immediately, the old pre-round-2 behaviour) — the
# existing scenarios 1-5 check other properties and should not
# drag along extra ticks for the new debounce. Scenario 8/9
# test the debounce itself explicitly with the production defaults (2/3).
run_tick() {
    HOME="$TEST_HOME" \
    PATH="$BIN_DIR:$PATH" \
    MC_ENV_FILE="${CUR_ENV_FILE:-$FAKE_ENV}" \
    MC_HEALTH_ALLOWLIST="${CUR_ALLOWLIST:-cdp-browser playwright-mcp}" \
    MC_HEALTH_MAX_ATTEMPTS="${CUR_MAX_ATTEMPTS:-3}" \
    MC_HEALTH_BACKOFF_BASE_SECONDS="${CUR_BACKOFF:-120}" \
    MC_HEALTH_DEBOUNCE_TICKS="${CUR_DEBOUNCE:-1}" \
    MC_HEALTH_HEALTHY_CLEAR_TICKS="${CUR_HEALTHY_CLEAR:-1}" \
    MC_HEALTH_MAX_GIVEUP_NOTIFY_ATTEMPTS="${CUR_MAX_GIVEUP_NOTIFY:-5}" \
    bash "$SCRIPT_PATH"
}

echo "== Test root: $TEST_ROOT =="
echo

# =============================================================================
# Scenario 1 — Proof of effect by sabotage: unhealthy -> restart + exactly 1 message
# =============================================================================
echo "--- Scenario 1: sabotage proof of effect ---"
register_container "cdp-browser" "cdp-browser-mock-1" "healthy"

SABOTAGE_TS=$(date '+%Y-%m-%dT%H:%M:%S')
run_tick >/dev/null 2>&1
assert_eq "Scenario1: healthy container not restarted on the first tick" "0" "$(restart_count_for cdp-browser-mock-1)"

# Sabotage: set health to unhealthy (corresponds e.g. to a hanging CDP connection)
set_health "cdp-browser-mock-1" "unhealthy"
run_tick >/dev/null 2>&1
RESTART_TS=$(date '+%Y-%m-%dT%H:%M:%S')

assert_eq "Scenario1: restart triggered after sabotage" "1" "$(restart_count_for cdp-browser-mock-1)"
assert_eq "Scenario1: exactly 1 message after the first unhealthy tick" "1" "$(notify_count)"
echo "  Sabotage time      : $SABOTAGE_TS"
echo "  Restart time       : $RESTART_TS  (< 2min, same tick — the 60s interval covers the DoD requirement)"
grep -q "Docker-Health-Restart" "$NOTIFY_LOG" && pass "Scenario1: notify payload contains the expected title" || fail "Scenario1: notify payload missing/wrong"

# Further ticks while still unhealthy (but < MAX_ATTEMPTS) must NOT
# report again (only once per incident start).
run_tick >/dev/null 2>&1
assert_eq "Scenario1: no spam on another unhealthy tick (still < MAX_ATTEMPTS, backoff active)" "1" "$(notify_count)"

# Recovery: container becomes healthy again -> state reset, no further message
set_health "cdp-browser-mock-1" "healthy"
run_tick >/dev/null 2>&1
assert_eq "Scenario1: no further message after recovery" "1" "$(notify_count)"
[ ! -f "$TEST_HOME/.mc/docker-health-restart-state/cdp-browser.state" ] \
    && pass "Scenario1: incident state cleared after recovery" \
    || fail "Scenario1: incident state should have been cleared"
echo

# =============================================================================
# Scenario 2 — counter-check: healthy services stay untouched over several ticks
# =============================================================================
echo "--- Scenario 2: counter-check healthy services ---"
register_container "playwright-mcp" "playwright-mcp-mock-1" "healthy"
for i in 1 2 3 4 5; do
    run_tick >/dev/null 2>&1
done
assert_eq "Scenario2: healthy service never restarted after 5 ticks" "0" "$(restart_count_for playwright-mcp-mock-1)"
BASELINE_NOTIFY="$(notify_count)"
assert_eq "Scenario2: no new messages from healthy services" "1" "$BASELINE_NOTIFY"
echo

# =============================================================================
# Scenario 3 — agent counter-check: mc-agent-* is NEVER touched, even if
# it is (wrongly) in the allowlist — the most dangerous case.
# =============================================================================
echo "--- Scenario 3: counter-check mc-agent-* hard guard ---"
register_container "mc-agent-hermes" "mc-agent-hermes-mock-1" "unhealthy"
CUR_ALLOWLIST="cdp-browser playwright-mcp mc-agent-hermes"  # misconfiguration simulated
run_tick >/dev/null 2>&1
CUR_ALLOWLIST=""  # back to default for the following scenarios

assert_eq "Scenario3: mc-agent-* NOT restarted despite allowlist entry" "0" "$(restart_count_for mc-agent-hermes-mock-1)"
assert_eq "Scenario3: no additional message from the blocked agent" "$BASELINE_NOTIFY" "$(notify_count)"
grep -q "SECURITY-VIOLATION" "$TEST_HOME/.mc/docker-health-restart.log" \
    && pass "Scenario3: security violation was logged (allowlist misconfiguration visible)" \
    || fail "Scenario3: no log entry for the blocked mc-agent-* case"
echo

# =============================================================================
# Scenario 4 — backoff: stays unhealthy permanently -> stop after MAX_ATTEMPTS
# + exactly 1 additional message, then silence (no endless loop).
# =============================================================================
echo "--- Scenario 4: Backoff + Give-up ---"
register_container "test-stuck-svc" "test-stuck-svc-mock-1" "unhealthy"
CUR_ALLOWLIST="test-stuck-svc"
CUR_MAX_ATTEMPTS=3
CUR_BACKOFF=1   # 1s instead of the 120s production value — tests the same logic in real time without waiting

NOTIFY_BEFORE_S4="$(notify_count)"

run_tick >/dev/null 2>&1   # attempt 1 (immediately, no backoff before the first attempt)
sleep 1.2
run_tick >/dev/null 2>&1   # attempt 2 (backoff 1*2^0=1s already elapsed)
sleep 2.2
run_tick >/dev/null 2>&1   # attempt 3 (backoff 1*2^1=2s already elapsed)
run_tick >/dev/null 2>&1   # attempts=3=MAX -> give-up tick (no backoff wait needed, branch comes before the backoff check)

assert_eq "Scenario4: exactly MAX_ATTEMPTS(3) restart attempts" "3" "$(restart_count_for test-stuck-svc-mock-1)"
assert_eq "Scenario4: exactly 2 messages for this incident (start + give-up)" "$((NOTIFY_BEFORE_S4 + 2))" "$(notify_count)"

# 5 more ticks after give-up: absolute silence, no endless loop
for i in 1 2 3 4 5; do
    run_tick >/dev/null 2>&1
done
assert_eq "Scenario4: no further restarts after give-up (5 more ticks)" "3" "$(restart_count_for test-stuck-svc-mock-1)"
assert_eq "Scenario4: no further messages after give-up (5 more ticks)" "$((NOTIFY_BEFORE_S4 + 2))" "$(notify_count)"
grep -q "given up" "$NOTIFY_LOG" \
    && pass "Scenario4: give-up message contains the expected text" \
    || fail "Scenario4: give-up message missing/wrong text"
echo

# =============================================================================
# Scenario 5 — static check: no docker.sock in any container
# =============================================================================
echo "--- Scenario 5: docker.sock check (repo-wide) ---"
COMPOSE_FILE="$SCRIPT_DIR/../../docker-compose.yml"
if [ -f "$COMPOSE_FILE" ]; then
    # Carry the service context (awk: last "  <name>:" top-level key before
    # the docker.sock hit) instead of a plain line text search — a comment
    # line ("but via DOCKER_HOST with this proxy") OR the volume line
    # itself do NOT contain the word "docker-socket-proxy" verbatim.
    # Only real volume mount lines count ("- /var/run/docker.sock:...") —
    # not comment lines that only mention docker.sock in prose (e.g. the
    # explanatory comment ABOVE the docker-socket-proxy service, which would otherwise
    # be wrongly attributed to the textually preceding service).
    SOCK_SERVICES=$(awk '
        /^  [a-zA-Z0-9_-]+:$/ { svc = $1 }
        /^[ \t]*-[ \t]*\/var\/run\/docker\.sock:/ { print svc }
    ' "$COMPOSE_FILE" | sort -u)
    if [ "$SOCK_SERVICES" = "docker-socket-proxy:" ]; then
        pass "Scenario5: the only docker.sock reference stays the existing docker-socket-proxy (ro, filtered) — no new mount"
    else
        fail "Scenario5: unexpected services referencing docker.sock: $SOCK_SERVICES"
    fi
else
    fail "Scenario5: docker-compose.yml not found at $COMPOSE_FILE"
fi
# A bare substring check would be a false positive here: the script EXPLAINS in
# comments on purpose WHY it avoids docker.sock. All that matters is whether
# the actual socket path is referenced/mounted.
grep -q '/var/run/docker\.sock' "$SCRIPT_DIR/../docker-health-restart.sh" \
    && fail "Scenario5: docker-health-restart.sh references the docker.sock path directly" \
    || pass "Scenario5: docker-health-restart.sh does NOT mount/reference /var/run/docker.sock (uses the docker CLI directly on the host)"
echo

# =============================================================================
# Scenario 6 — sabotage blocker 1: a missing Telegram key no longer kills the watcher
# silently (scripts/docker-health-restart.sh:117-124).
# =============================================================================
echo "--- Scenario 6: sabotage blocker 1 (missing Telegram key) ---"
register_container "b1-svc" "b1-svc-mock-1" "unhealthy"
CUR_ALLOWLIST="b1-svc"
CUR_ENV_FILE="$BROKEN_ENV_MISSING_TOKEN"
NOTIFY_BEFORE_S6="$(notify_count)"

run_tick >/dev/null 2>&1
RC_S6=$?
CUR_ALLOWLIST=""
CUR_ENV_FILE=""

assert_eq "Scenario6: script exits with 0 despite the missing TOKEN key (no set -e abort)" "0" "$RC_S6"
assert_eq "Scenario6: restart still happens (independent of the Telegram key)" "1" "$(restart_count_for b1-svc-mock-1)"
assert_eq "Scenario6: no curl call (REPORTS_TOKEN empty -> notify() bails out earlier)" "$NOTIFY_BEFORE_S6" "$(notify_count)"
[ "$(log_line_count "WARNING: no Telegram alert possible")" -ge 1 ] \
    && pass "Scenario6: WARNING log line present instead of a silent abort" \
    || fail "Scenario6: no WARNING line -- the watcher would have died silently before the blocker 1 fix"
[ "$(log_line_count "UNHEALTHY b1-svc")" -ge 1 ] \
    && pass "Scenario6: normal tick processing (UNHEALTHY log) continued despite the missing key" \
    || fail "Scenario6: no UNHEALTHY log line -- the script probably aborted before the first log() (blocker 1 regression)"
echo

# =============================================================================
# Scenario 7 — sabotage blocker 2: the give-up message does not count as delivered
# if Telegram fails on the give-up tick (scripts/docker-health-restart.sh:293-311).
# =============================================================================
echo "--- Scenario 7: sabotage blocker 2 (Telegram fails on give-up) ---"
register_container "b2-svc" "b2-svc-mock-1" "unhealthy"
CUR_ALLOWLIST="b2-svc"
CUR_MAX_ATTEMPTS=3
CUR_BACKOFF=1

run_tick >/dev/null 2>&1   # attempt 1
sleep 1.2
run_tick >/dev/null 2>&1   # attempt 2
sleep 2.2
run_tick >/dev/null 2>&1   # attempt 3 (attempts=3=MAX reached, the next tick is the give-up tick)

RESTARTS_BEFORE_S7_GIVEUP="$(restart_count_for b2-svc-mock-1)"
touch "$CURL_FAIL_FLAG"    # Telegram "goes down" -- from now on every notify() call fails
run_tick >/dev/null 2>&1   # give-up tick #1, Telegram broken

assert_eq "Scenario7: no additional restart attempt on the give-up tick" "$RESTARTS_BEFORE_S7_GIVEUP" "$(restart_count_for b2-svc-mock-1)"
[ "$(log_line_count "Telegram alert failed")" -ge 1 ] \
    && pass "Scenario7: Telegram error was logged" \
    || fail "Scenario7: no log entry for the Telegram error"
assert_eq "Scenario7: give-up message does NOT count as sent while Telegram is broken" "0" "$(log_line_count "GIVE-UP-NOTICE sent for b2-svc")"

run_tick >/dev/null 2>&1   # give-up tick #2, Telegram still broken -- must retry, not give up
[ "$(log_line_count "GIVE-UP-NOTICE for b2-svc failed")" -ge 1 ] \
    && pass "Scenario7: failed give-up message is retried (not booked as done)" \
    || fail "Scenario7: no retry log entry for the failed give-up message"
assert_eq "Scenario7: still no delivered give-up message after 2 failed Telegram attempts" "0" "$(log_line_count "GIVE-UP-NOTICE sent for b2-svc")"

rm -f "$CURL_FAIL_FLAG"   # Telegram healthy again
run_tick >/dev/null 2>&1   # give-up tick #3, now it should arrive
assert_eq "Scenario7: as soon as Telegram is reachable again, the give-up message is caught up exactly once" "1" "$(log_line_count "GIVE-UP-NOTICE sent for b2-svc")"

RESTARTS_AFTER_S7_SUCCESS="$(restart_count_for b2-svc-mock-1)"
run_tick >/dev/null 2>&1
run_tick >/dev/null 2>&1
assert_eq "Scenario7: given_up holds now -- no further restarts after the successful give-up message" "$RESTARTS_AFTER_S7_SUCCESS" "$(restart_count_for b2-svc-mock-1)"
assert_eq "Scenario7: given_up holds now -- no second give-up message" "1" "$(log_line_count "GIVE-UP-NOTICE sent for b2-svc")"

CUR_ALLOWLIST=""
CUR_MAX_ATTEMPTS=""
CUR_BACKOFF=""
echo

# =============================================================================
# Scenario 8 — debounce: a single unhealthy tick does NOT trigger a restart
# but two consecutive ones do (scripts/docker-health-restart.sh:272-279).
# =============================================================================
echo "--- Scenario 8: debounce ---"
register_container "debounce-svc" "debounce-svc-mock-1" "healthy"
CUR_ALLOWLIST="debounce-svc"
CUR_DEBOUNCE=2
run_tick >/dev/null 2>&1   # baseline tick, healthy

set_health "debounce-svc-mock-1" "unhealthy"
RESTARTS_BEFORE_S8="$(restart_count_for debounce-svc-mock-1)"
NOTIFY_BEFORE_S8="$(notify_count)"

run_tick >/dev/null 2>&1   # 1st unhealthy tick in a row
assert_eq "Scenario8: ONE unhealthy tick does NOT trigger a restart" "$RESTARTS_BEFORE_S8" "$(restart_count_for debounce-svc-mock-1)"
assert_eq "Scenario8: ONE unhealthy tick does NOT trigger a message" "$NOTIFY_BEFORE_S8" "$(notify_count)"
[ "$(log_line_count "DEBOUNCE debounce-svc")" -ge 1 ] \
    && pass "Scenario8: DEBOUNCE log line on the first unhealthy tick" \
    || fail "Scenario8: no DEBOUNCE log line on the first unhealthy tick"

run_tick >/dev/null 2>&1   # 2nd unhealthy tick IN A ROW -- now it may start
assert_eq "Scenario8: TWO unhealthy ticks IN A ROW trigger the restart" "$((RESTARTS_BEFORE_S8 + 1))" "$(restart_count_for debounce-svc-mock-1)"
assert_eq "Scenario8: start message on reaching the debounce threshold" "$((NOTIFY_BEFORE_S8 + 1))" "$(notify_count)"

# Counter-check: non-consecutive unhealthy ticks do NOT accumulate --
# the streak must fall back to 0 on every healthy tick.
register_container "debounce-reset-svc" "debounce-reset-svc-mock-1" "healthy"
CUR_ALLOWLIST="debounce-reset-svc"
run_tick >/dev/null 2>&1
set_health "debounce-reset-svc-mock-1" "unhealthy"
run_tick >/dev/null 2>&1                              # Streak 1/2
set_health "debounce-reset-svc-mock-1" "healthy"
run_tick >/dev/null 2>&1                              # streak breaks
set_health "debounce-reset-svc-mock-1" "unhealthy"
run_tick >/dev/null 2>&1                              # streak only 1/2 again, NOT 2/2
assert_eq "Scenario8: non-consecutive unhealthy ticks do not accumulate (streak breaks on every healthy tick)" "0" "$(restart_count_for debounce-reset-svc-mock-1)"

CUR_ALLOWLIST=""
CUR_DEBOUNCE=""
echo

# =============================================================================
# Scenario 9 — sabotage blocker 3 + flapping test: given_up survives a
# single healthy tick, messages stay bounded over many flapping ticks
# (scripts/docker-health-restart.sh:237-256).
# =============================================================================
echo "--- Scenario 9: sabotage blocker 3 + flapping test (production debounce) ---"
register_container "flatter-svc" "flatter-svc-mock-1" "unhealthy"
CUR_ALLOWLIST="flatter-svc"
CUR_MAX_ATTEMPTS=3
CUR_BACKOFF=0        # backoff wait disabled -- isolates the streak logic from real waiting, no sleep needed.
CUR_DEBOUNCE=2       # production default, explicit (harness default for the older scenarios is 1).
CUR_HEALTHY_CLEAR=3  # production default.

RESTARTS_BEFORE_S9="$(restart_count_for flatter-svc-mock-1)"
NOTIFY_BEFORE_S9="$(notify_count)"

# Flapping pattern: 2x unhealthy, 1x healthy, repeated -- a WebSocket
# connection that briefly "recovers" before it hangs again (the
# incident behind this PR), not pure every-tick alternation.
TICK_PATTERN="U U H U U H U U H U U H"
for tick_state in $TICK_PATTERN; do
    if [ "$tick_state" = "U" ]; then
        set_health "flatter-svc-mock-1" "unhealthy"
    else
        set_health "flatter-svc-mock-1" "healthy"
    fi
    run_tick >/dev/null 2>&1
done
TICK_COUNT=$(echo "$TICK_PATTERN" | wc -w | tr -d ' ')
RESTARTS_S9=$(( $(restart_count_for flatter-svc-mock-1) - RESTARTS_BEFORE_S9 ))
NOTIFY_S9=$(( $(notify_count) - NOTIFY_BEFORE_S9 ))

echo "  Flapping probe: ${TICK_COUNT} ticks (pattern 2x unhealthy / 1x healthy repeated)"
echo "  Result: ${RESTARTS_S9} restarts, ${NOTIFY_S9} messages (reference Rex review, old behaviour: 5 restarts / 5 messages on 10 alternating ticks)"

assert_eq "Scenario9: flapping probe over ${TICK_COUNT} ticks -- exactly MAX_ATTEMPTS(3) restarts, no double cycle after a healthy blip" "3" "$RESTARTS_S9"
assert_eq "Scenario9: flapping probe over ${TICK_COUNT} ticks -- exactly 2 messages (start + give-up), not one per cycle" "2" "$NOTIFY_S9"

# Continued flapping in the same incident: given_up holds now (blocker 3) --
# messages must NOT keep growing with the tick count.
EXTRA_PATTERN="U U H U U H"
for tick_state in $EXTRA_PATTERN; do
    if [ "$tick_state" = "U" ]; then
        set_health "flatter-svc-mock-1" "unhealthy"
    else
        set_health "flatter-svc-mock-1" "healthy"
    fi
    run_tick >/dev/null 2>&1
done
EXTRA_COUNT=$(echo "$EXTRA_PATTERN" | wc -w | tr -d ' ')
TOTAL_TICKS=$((TICK_COUNT + EXTRA_COUNT))
RESTARTS_S9_EXTENDED=$(( $(restart_count_for flatter-svc-mock-1) - RESTARTS_BEFORE_S9 ))
NOTIFY_S9_EXTENDED=$(( $(notify_count) - NOTIFY_BEFORE_S9 ))
echo "  After ${TOTAL_TICKS} flapping ticks in total: ${RESTARTS_S9_EXTENDED} restarts, ${NOTIFY_S9_EXTENDED} messages"
assert_eq "Scenario9: after ${TOTAL_TICKS} flapping ticks in total it stays at 3 restarts (given_up holds across every healthy blip)" "3" "$RESTARTS_S9_EXTENDED"
assert_eq "Scenario9: after ${TOTAL_TICKS} flapping ticks in total it stays at 2 messages" "2" "$NOTIFY_S9_EXTENDED"

# Blocker 3 core proof, isolated: given_up (field 4) is still 1 after the
# flapping ticks -- a single healthy tick did NOT
# clear it (that was exactly the bug).
STATE_AFTER_S9=$(cat "$TEST_HOME/.mc/docker-health-restart-state/flatter-svc.state" 2>/dev/null)
GIVEN_UP_FIELD=$(printf '%s' "$STATE_AFTER_S9" | cut -f4)
assert_eq "Scenario9: given_up is still 1 after the flapping ticks (not cleared by a healthy blip)" "1" "$GIVEN_UP_FIELD"

CUR_ALLOWLIST=""
CUR_MAX_ATTEMPTS=""
CUR_BACKOFF=""
CUR_DEBOUNCE=""
CUR_HEALTHY_CLEAR=""
echo

# =============================================================================
# Scenario 10 — proof of effect fallback: the reports bot keys are missing completely in the
# .env (real host state, task 3b9d3a00), only the command bot keys
# TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID are there. The watcher must still
# deliver -- not just enter the code branch but arrive at the (mock)
# Telegram with the RIGHT values.
# =============================================================================
echo "--- Scenario 10: proof of effect fallback (only command bot keys present) ---"
register_container "fallback-svc" "fallback-svc-mock-1" "unhealthy"
CUR_ALLOWLIST="fallback-svc"
CUR_ENV_FILE="$FALLBACK_ENV"
NOTIFY_BEFORE_S10="$(notify_count)"
# Delta instead of an absolute value: scenario 6 already wrote "no Telegram alert possible"
# earlier into the SAME (cumulative) log.
WARN_BEFORE_S10="$(log_line_count "no Telegram alert possible")"

run_tick >/dev/null 2>&1
RC_S10=$?
CUR_ALLOWLIST=""
CUR_ENV_FILE=""

assert_eq "Scenario10: script runs through cleanly with fallback keys (exit 0)" "0" "$RC_S10"
assert_eq "Scenario10: exactly 1 message delivered via the fallback path" "$((NOTIFY_BEFORE_S10 + 1))" "$(notify_count)"
# The last curl call is itself multi-line (HTML text with blank lines) --
# read from the LAST marker line to the end of the file, not `tail -n 5` (which
# cuts off the `-d chat_id=...` part before it comes into view).
LAST_MARKER_LINE=$(grep -n '^===CURL-CALL===$' "$NOTIFY_LOG" | tail -n 1 | cut -d: -f1)
LAST_CURL_CALL=$(tail -n "+$LAST_MARKER_LINE" "$NOTIFY_LOG")
echo "$LAST_CURL_CALL" | grep -q "botfake-fallback-token/sendMessage" \
    && pass "Scenario10: curl call uses the fallback TOKEN from TELEGRAM_BOT_TOKEN" \
    || fail "Scenario10: curl call does NOT use the expected fallback TOKEN"
echo "$LAST_CURL_CALL" | grep -q "chat_id=fake-fallback-chat" \
    && pass "Scenario10: curl call uses the fallback CHAT_ID from TELEGRAM_CHAT_ID" \
    || fail "Scenario10: curl call does NOT use the expected fallback CHAT_ID"
[ "$(log_line_count "no Telegram alert possible")" -eq "$WARN_BEFORE_S10" ] \
    && pass "Scenario10: no NEW 'no Telegram alert possible' WARNING -- the fallback kicked in" \
    || fail "Scenario10: WARNING logged although fallback keys were present"
echo

# =============================================================================
# Scenario 11 — counter-check: if ALL Telegram keys are missing (neither REPORTS_* nor
# the fallback keys), it must still be logged LOUDLY and nothing may
# crash -- today's behaviour (PR #546) is better than silent
# failure and must not be lost through the fallback.
# =============================================================================
echo "--- Scenario 11: counter-check -- no Telegram keys at all ---"
register_container "no-keys-svc" "no-keys-svc-mock-1" "unhealthy"
CUR_ALLOWLIST="no-keys-svc"
CUR_ENV_FILE="$NO_TELEGRAM_KEYS_ENV"
NOTIFY_BEFORE_S11="$(notify_count)"

run_tick >/dev/null 2>&1
RC_S11=$?
CUR_ALLOWLIST=""
CUR_ENV_FILE=""

assert_eq "Scenario11: script exits cleanly (exit 0), no set -e abort" "0" "$RC_S11"
assert_eq "Scenario11: restart still happens (independent of the Telegram key)" "1" "$(restart_count_for no-keys-svc-mock-1)"
assert_eq "Scenario11: no curl call -- neither REPORTS_* nor fallback keys present" "$NOTIFY_BEFORE_S11" "$(notify_count)"
[ "$(log_line_count "WARNING: no Telegram alert possible (neither TELEGRAM_REPORTS_* nor TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID")" -ge 1 ] \
    && pass "Scenario11: WARNING names both candidate pairs -- still loud, not silent" \
    || fail "Scenario11: no (or wrong) WARNING -- the counter-check would have failed silently"
echo

# =============================================================================
echo "== Result: $PASS_COUNT PASS, $FAILURES FAIL =="
echo "== Logs/state for manual inspection: $TEST_ROOT =="

if [ "$FAILURES" -gt 0 ]; then
    exit 1
fi
exit 0
