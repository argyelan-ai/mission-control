#!/usr/bin/env bash
# docker-health-restart.sh — host watcher for unhealthy MC Docker services.
#
# Background: the cdp-browser container reported "healthy" for 5 days while
# its WebSocket connection had actually hung (PR #544 fixes the DETECTION
# itself — CDP/WS healthcheck instead of HTTP only). Detection alone does not
# heal: without this job the container would keep hanging until a human steps
# in — TODAY nobody reacts automatically to `unhealthy`, and
# `restart: unless-stopped` only applies on process exit. An autoheal sidecar
# with a docker.sock mount was rejected — it effectively gives a container
# full access to the whole Docker host, disproportionate for the problem of a
# "hanging browser". Instead this watcher runs HOST-SIDE via launchd
# (~/Library/LaunchAgents/com.mc.docker-health-restart.plist) — the Docker
# rights live there anyway, no container gets extra privileges, the attack
# surface does not grow.
#
# Deliberately SEPARATE from com.mc.poll-health (boss host poll.log error
# alert) — different concerns, different intervals, different state files.
# See scripts/launchd/README.md.
#
# Allowlist (NOT a denylist): only services listed here are ever touched.
# mc-agent-* containers are additionally blocked by a hard guard, even if they
# slipped into the list by accident — an agent container with a running task
# must never be restarted automatically.
#
# Runs every 60s via launchd. Debounced in BOTH directions: a single
# unhealthy tick does not trigger an attempt yet (only DEBOUNCE_UNHEALTHY_TICKS
# in a row), and a single healthy tick does not clear a running incident yet
# (only HEALTHY_CLEAR_TICKS in a row count as over) — otherwise a flapping
# service starts again at attempt 1 after every short recovery. On unhealthy:
# docker restart with exponential backoff. After MAX_ATTEMPTS failed attempts:
# stop, report ONCE (only when the message demonstrably arrived), a human
# takes over. No repeat message per tick (13 repeats in 2h elsewhere were the
# reason for this rule) — and no new spam source through flapping
# (Rex review PR #546, round 2).
# Stoppen:
#   launchctl unload ~/Library/LaunchAgents/com.mc.docker-health-restart.plist

set -euo pipefail

# --- Allowlist (compose service names, not container names — robust ---
# --- against a changing COMPOSE_PROJECT_NAME prefix) ------------------------
# cdp-browser    = dedicated CDP Chromium for the agent browser workflow
#                  (the incident that started this). Stateless, profile=browser.
# playwright-mcp = Playwright MCP sidecar, attached to cdp-browser via CDP.
#                  Stateless, profile=browser.
# Deliberately NOT in it: db/redis/qdrant (stateful, blind restart risky),
# backend/frontend/caddy/mc-worker (own deploy workflow with backup, see
# TOOLS.md), mc-playwright (separate visual verifier, different incident),
# every mc-agent-* instance (see hard guard below).
#
# Overridable via MC_HEALTH_ALLOWLIST (space-separated) — the default stays
# the production value. Exists mainly so tests (see
# scripts/launchd/test-docker-health-restart.sh) can INJECT an mc-agent-*
# entry to check the hard guard, without touching the production file.
# shellcheck disable=SC2206
ALLOWLIST=(${MC_HEALTH_ALLOWLIST:-cdp-browser playwright-mcp})

# --- Numbers (rationale: see scripts/launchd/README.md) ---------------------
# Overridable for tests (see test-docker-health-restart.sh) — the defaults
# are the justified production values.
MAX_ATTEMPTS="${MC_HEALTH_MAX_ATTEMPTS:-3}"                   # 3 attempts survive transient outliers (e.g. a
                           # short image-pull hang) without working on a
                           # truly broken service forever.
BACKOFF_BASE_SECONDS="${MC_HEALTH_BACKOFF_BASE_SECONDS:-120}" # Healthcheck settle time of the candidates is up to
                           # ~90s (interval 30s * retries 3) — a 120s backoff
                           # gives the freshly restarted container a
                           # fair chance before we judge again.
INCIDENT_MAX_AGE_SECONDS=86400  # State cleanup: remove orphaned incident files
                                 # (e.g. service was removed by hand)
                                 # after 24h.
DEBOUNCE_UNHEALTHY_TICKS="${MC_HEALTH_DEBOUNCE_TICKS:-2}"     # Debounce: a single unhealthy tick does not trigger
                           # an attempt yet (could be a single
                           # missed healthcheck tick) — only from this many
                           # CONSECUTIVE unhealthy ticks does it count
                           # as the start of an incident.
HEALTHY_CLEAR_TICKS="${MC_HEALTH_HEALTHY_CLEAR_TICKS:-3}"     # Flip side of the debounce: a single healthy
                           # tick no longer clears an incident (incl. given_up)
                           # completely — only after this many
                           # CONSECUTIVE healthy ticks is the
                           # incident really over. Prevents a
                           # flapping service from starting a whole new round
                           # (restarts + messages) from scratch after every
                           # short healthy blip (Rex review PR #546
                           # blocker 3).
MAX_GIVEUP_NOTIFY_ATTEMPTS="${MC_HEALTH_MAX_GIVEUP_NOTIFY_ATTEMPTS:-5}"  # The give-up message ("human,
                           # take over") must not count as delivered
                           # if it never arrived (Rex review PR #546
                           # blocker 2) — it is retried on a Telegram error,
                           # but not forever: after this many
                           # failed attempts it goes quiet with a
                           # log entry instead of nagging forever.

# --- Paths (follows the ~/.mc/ convention from poll-health-check.sh) --------
DOCKER_BIN="${DOCKER_BIN:-/usr/local/bin/docker}"
STATE_DIR="$HOME/.mc/docker-health-restart-state"
LOG_FILE="$HOME/.mc/docker-health-restart.log"
ENV_FILE="${MC_ENV_FILE:-$HOME/Workspace/Projects/mission-control/.env}"

mkdir -p "$STATE_DIR"

log() { echo "[$(date '+%Y-%m-%dT%H:%M:%S')] $*" >> "$LOG_FILE"; }

if [ ! -x "$DOCKER_BIN" ] && ! command -v docker >/dev/null 2>&1; then
    log "ERROR: docker binary not found ($DOCKER_BIN) — aborting"
    exit 0
fi
command -v docker >/dev/null 2>&1 && DOCKER_BIN="$(command -v docker)"

# --- Telegram reports bot (same pattern as poll-health-check.sh) ------------
# Prefers the separate reports bot (TELEGRAM_REPORTS_*, see docs/setup/
# telegram.md) — its own chat on the phone instead of mixing with approvals.
# If it is missing on this host (most common case: only the command bot is set
# up in the .env), the watcher falls back to TELEGRAM_BOT_TOKEN/_CHAT_ID
# instead of going silent — an alert on the "wrong" bot beats a restart nobody
# hears about (PR #546 proof of effect: the message did not arrive because
# the secrets .env only had the command bot keys).
REPORTS_TOKEN=""
REPORTS_CHAT=""
if [ -f "$ENV_FILE" ]; then
    # `|| true` is mandatory: if one of the two keys is missing, `grep` returns
    # non-zero, `pipefail` passes that on, and `set -e` would end the script
    # HERE — before the first log() call, i.e. silently and without a log line
    # (Rex review PR #546 blocker 1; same pattern as poll-health-check.sh).
    REPORTS_TOKEN=$(grep -E '^TELEGRAM_REPORTS_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
    REPORTS_CHAT=$(grep -E '^TELEGRAM_REPORTS_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
    if [ -z "$REPORTS_TOKEN" ] || [ -z "$REPORTS_CHAT" ]; then
        REPORTS_TOKEN=$(grep -E '^TELEGRAM_BOT_TOKEN=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
        REPORTS_CHAT=$(grep -E '^TELEGRAM_CHAT_ID=' "$ENV_FILE" | cut -d= -f2- | tr -d '"' | tr -d "'" || true)
    fi
fi

notify() {
    local text="$1"
    if [ -z "$REPORTS_TOKEN" ] || [ -z "$REPORTS_CHAT" ]; then
        log "WARNING: no Telegram alert possible (neither TELEGRAM_REPORTS_* nor TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID in $ENV_FILE) — message only logged: $text"
        return 0
    fi
    local response
    response=$(curl -sf "https://api.telegram.org/bot${REPORTS_TOKEN}/sendMessage" \
        -d "chat_id=${REPORTS_CHAT}" \
        --data-urlencode "text=${text}" \
        -d "parse_mode=HTML" \
        --max-time 10 2>&1) || {
        log "ERROR: Telegram alert failed: $response"
        return 1
    }
    return 0
}

# --- Hard guard: mc-agent-* is NEVER touched, no matter what is in the --------
# --- allowlist. Second line of defence, not the only one. --------
is_forbidden_agent_container() {
    case "$1" in
        mc-agent-*) return 0 ;;
        *) return 1 ;;
    esac
}

# --- Resolve the container name from a compose service name ---------------
# Via the compose label instead of a hard-wired "<project>-<service>-1"
# name — robust against a changing COMPOSE_PROJECT_NAME.
resolve_container_name() {
    local svc="$1"
    "$DOCKER_BIN" ps -a --filter "label=com.docker.compose.service=${svc}" --format '{{.Names}}' | head -n 1
}

health_status() {
    local container="$1"
    "$DOCKER_BIN" inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}no-healthcheck{{end}}' "$container" 2>/dev/null || echo "missing"
}

# --- State format per service: ONE line "attempts<TAB>last_attempt_ts<TAB>
# notified_start<TAB>given_up<TAB>giveup_notify_attempts<TAB>unhealthy_streak
# <TAB>healthy_streak" in $STATE_DIR/<service>.state. Bash 3.2 compatible
# (macOS default bash) — no associative arrays, see the poll-health-check.sh
# comment on the same topic.
#   giveup_notify_attempts — how often the give-up message was tried
#                            without success (blocker 2: given_up is only set
#                            once it arrived).
#   unhealthy_streak        — consecutive unhealthy ticks in a row,
#                            for the debounce (reset on every healthy
#                            tick).
#   healthy_streak          — consecutive healthy ticks in a row,
#                            decides whether an incident is really over
#                            (blocker 3: reset on every unhealthy tick).
state_file() { echo "$STATE_DIR/$1.state"; }

read_state() {
    local f
    f="$(state_file "$1")"
    if [ -f "$f" ]; then
        cat "$f"
    else
        echo "0	0	0	0	0	0	0"
    fi
}

write_state() {
    local svc="$1" attempts="$2" last_ts="$3" notified_start="$4" given_up="$5"
    local giveup_notify_attempts="$6" unhealthy_streak="$7" healthy_streak="$8"
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\n' \
        "$attempts" "$last_ts" "$notified_start" "$given_up" \
        "$giveup_notify_attempts" "$unhealthy_streak" "$healthy_streak" \
        > "$(state_file "$svc")"
}

clear_state() {
    rm -f "$(state_file "$1")"
}

NOW_EPOCH=$(date +%s)

for svc in "${ALLOWLIST[@]}"; do
    if is_forbidden_agent_container "$svc"; then
        log "SECURITY-VIOLATION: '$svc' matched mc-agent-* but was in the allowlist anyway — ignored, NOT touched."
        continue
    fi

    container="$(resolve_container_name "$svc")"
    if [ -z "$container" ]; then
        log "SKIP $svc — no running container with label com.docker.compose.service=$svc found"
        continue
    fi

        # Second line of defence: the RESOLVED container name must never be
        # mc-agent-* either (in case compose labels could ever be manipulated).
    if is_forbidden_agent_container "$container"; then
        log "SECURITY-VIOLATION: resolved container '$container' for service '$svc' matched mc-agent-* — ignored, NOT touched."
        continue
    fi

    status="$(health_status "$container")"

        # Always read the state, also in the healthy case — the streak counters for
        # both debounce directions must survive the OPPOSITE
        # single tick (Rex review PR #546 blocker 3).
    IFS=$'\t' read -r attempts last_ts notified_start given_up giveup_notify_attempts unhealthy_streak healthy_streak <<< "$(read_state "$svc")"
        # Defensive against old 4-column state files from before this fix.
    giveup_notify_attempts="${giveup_notify_attempts:-0}"
    unhealthy_streak="${unhealthy_streak:-0}"
    healthy_streak="${healthy_streak:-0}"

    if [ "$status" = "healthy" ] || [ "$status" = "no-healthcheck" ]; then
        if [ ! -f "$(state_file "$svc")" ]; then
            continue  # no open incident — nothing to do.
        fi

        new_healthy_streak=$((healthy_streak + 1))
        if [ "$new_healthy_streak" -ge "$HEALTHY_CLEAR_TICKS" ]; then
                        # Only after HEALTHY_CLEAR_TICKS consecutive healthy
                        # ticks is the incident really over — a single
                        # healthy blip no longer clears given_up (blocker 3: otherwise
                        # a flapping service starts a complete new 3-attempt round
                        # from scratch after every short recovery).
            log "RECOVERED $svc ($container) — Status=$status for ${new_healthy_streak} ticks in a row, incident state cleared"
            clear_state "$svc"
        else
            log "HEALTHY-TICK $svc ($container) — ${new_healthy_streak}/${HEALTHY_CLEAR_TICKS} healthy ticks in a row, incident stays open (given_up=${given_up})"
            write_state "$svc" "$attempts" "$last_ts" "$notified_start" "$given_up" "$giveup_notify_attempts" "0" "$new_healthy_streak"
        fi
        continue
    fi

    # --- unhealthy ---
    new_unhealthy_streak=$((unhealthy_streak + 1))

    if [ "$given_up" = "1" ]; then
                # Backoff exhausted, human was informed once.
                # No further restart attempt, no further message — silence until
                # the service is repaired by hand (HEALTHY_CLEAR_TICKS
                # consecutive healthy ticks) or a human removes the state file
                # manually.
        log "SKIP $svc ($container) — given_up=1, waiting for manual intervention (status still $status)"
        write_state "$svc" "$attempts" "$last_ts" "$notified_start" "1" "$giveup_notify_attempts" "$new_unhealthy_streak" "0"
        continue
    fi

    if [ "$new_unhealthy_streak" -lt "$DEBOUNCE_UNHEALTHY_TICKS" ]; then
                # Debounce: a single unhealthy tick is not enough yet — could be
                # a single missed healthcheck. No attempt, no
                # message, attempts stays untouched.
        log "DEBOUNCE $svc ($container) — Status=$status, Tick ${new_unhealthy_streak}/${DEBOUNCE_UNHEALTHY_TICKS}, no incident yet"
        write_state "$svc" "$attempts" "$last_ts" "$notified_start" "$given_up" "$giveup_notify_attempts" "$new_unhealthy_streak" "0"
        continue
    fi

    if [ "$attempts" -ge "$MAX_ATTEMPTS" ]; then
                # Last attempt was attempt #MAX_ATTEMPTS and the service is
                # still unhealthy -> end of backoff reached, report ONCE,
                # stop.
        msg="🛑 <b>Docker-Health-Restart — given up</b>

<b>Service:</b> <code>${svc}</code> (<code>${container}</code>)
<b>Status:</b> still ${status} after ${MAX_ATTEMPTS} restart attempts
<b>Last attempt:</b> $(date -r "$last_ts" '+%Y-%m-%d %H:%M:%S' 2>/dev/null || date -d "@$last_ts" '+%Y-%m-%d %H:%M:%S')
<b>Now:</b> $(date '+%Y-%m-%d %H:%M:%S')

Automatic restart has been stopped — please check manually. No further messages for this incident."
        if notify "$msg"; then
            log "GIVE-UP-NOTICE sent for $svc after $attempts attempts"
                        # Set given_up only AFTER a successful notify (blocker 2) —
                        # otherwise "human, take over" counts as delivered although it never
                        # arrived, and the watcher goes quiet for good without anyone
                        # noticing.
            write_state "$svc" "$attempts" "$last_ts" "$notified_start" "1" "0" "$new_unhealthy_streak" "0"
        else
            next_giveup_attempt=$((giveup_notify_attempts + 1))
            if [ "$next_giveup_attempt" -ge "$MAX_GIVEUP_NOTIFY_ATTEMPTS" ]; then
                                # Telegram stays unreachable for good — do not nag
                                # forever (otherwise a new spam vector), but the surrender
                                # is logged instead of silent.
                log "GIVE-UP-NOTICE for $svc permanently undeliverable after ${next_giveup_attempt} failed attempts — going quiet (given_up is set anyway)"
                write_state "$svc" "$attempts" "$last_ts" "$notified_start" "1" "$next_giveup_attempt" "$new_unhealthy_streak" "0"
            else
                log "GIVE-UP-NOTICE for $svc failed (attempt ${next_giveup_attempt}/${MAX_GIVEUP_NOTIFY_ATTEMPTS}) — given_up stays 0, next tick retries"
                write_state "$svc" "$attempts" "$last_ts" "$notified_start" "0" "$next_giveup_attempt" "$new_unhealthy_streak" "0"
            fi
        fi
        continue
    fi

        # Backoff: after an attempt, wait BACKOFF_BASE_SECONDS * 2^(attempts-1)
        # before the next one, so the container's own healthcheck has
        # time to stabilise.
    if [ "$attempts" -gt "0" ]; then
        backoff=$((BACKOFF_BASE_SECONDS * (1 << (attempts - 1))))
        elapsed=$((NOW_EPOCH - last_ts))
        if [ "$elapsed" -lt "$backoff" ]; then
            log "SKIP $svc ($container) — backoff active (${elapsed}s/${backoff}s since last attempt #${attempts})"
            write_state "$svc" "$attempts" "$last_ts" "$notified_start" "0" "$giveup_notify_attempts" "$new_unhealthy_streak" "0"
            continue
        fi
    fi

    next_attempt=$((attempts + 1))
    log "UNHEALTHY $svc ($container) — Status=$status, starting attempt #${next_attempt}/${MAX_ATTEMPTS}"

    restart_ok=1
    if "$DOCKER_BIN" restart "$container" >> "$LOG_FILE" 2>&1; then
        restart_ok=0
        log "RESTART OK $svc ($container) — attempt #${next_attempt}"
    else
        log "RESTART FAILED $svc ($container) — attempt #${next_attempt}"
    fi

    new_notified_start="$notified_start"
    if [ "$notified_start" != "1" ]; then
        msg="🔄 <b>Docker-Health-Restart</b>

<b>Service:</b> <code>${svc}</code> (<code>${container}</code>)
<b>Status before restart:</b> ${status}
<b>Action:</b> docker restart (attempt #${next_attempt}/${MAX_ATTEMPTS})
<b>Time:</b> $(date '+%Y-%m-%d %H:%M:%S')

<i>Further attempts run silently in the background. Next message only if the service is still unhealthy after ${MAX_ATTEMPTS} attempts.</i>"
        if notify "$msg"; then
            new_notified_start="1"
            log "START-NOTICE sent for $svc (attempt #${next_attempt})"
        fi
    fi

    write_state "$svc" "$next_attempt" "$NOW_EPOCH" "$new_notified_start" "0" "0" "$new_unhealthy_streak" "0"
done

# --- Clean up orphaned state files (service no longer in allowlist) -----
if [ -d "$STATE_DIR" ]; then
    for f in "$STATE_DIR"/*.state; do
        [ -e "$f" ] || continue
        svc_name="$(basename "$f" .state)"
        found=0
        for allowed in "${ALLOWLIST[@]}"; do
            [ "$allowed" = "$svc_name" ] && found=1 && break
        done
        if [ "$found" = "0" ]; then
            mtime=$(date -r "$f" +%s 2>/dev/null || stat -c %Y "$f" 2>/dev/null || echo "$NOW_EPOCH")
            if [ "$((NOW_EPOCH - mtime))" -gt "$INCIDENT_MAX_AGE_SECONDS" ]; then
                log "CLEANUP orphaned state file for '$svc_name' (no longer in allowlist)"
                rm -f "$f"
            fi
        fi
    done
fi
