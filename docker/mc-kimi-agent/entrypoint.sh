#!/bin/bash
# entrypoint.sh — container PID 1 for mc-kimi-agent
# Window 0: kimi interactive (user sees the CLI header + prompt live)
# Window 1: poll.sh polls tasks and sends them via tmux send-keys to window 0
#
# Differences from mc-claude-agent/entrypoint.sh:
#   - Auth: Kimi OAuth lives as credentials/ files in the mounted
#     KIMI_CODE_HOME (no env token — Kimi has no long-lived token,
#     and credential copies die on refresh ROTATION, spike 2026-07-24).
#     Missing credentials are NOT a startup abort: the TUI starts anyway,
#     the operator runs /login (device code) once in the sessions terminal.
#   - config.toml (hooks + defaults) is written here idempotently —
#     credentials/ is NEVER touched.
#   - tmux needs `extended-keys on`, otherwise Enter does NOT submit in the kimi TUI
#     (spike 2026-07-24 — the TUI warns about it in its banner itself).
#   - No recycler window (claude-mem specific).

SESSION="${AGENT_NAME:-agent}"
KIMI_HOME="${KIMI_CODE_HOME:-/home/agent/.kimi-code}"

# Graceful shutdown (docker/shared/sigforward.sh): trap TERM/INT, forward to
# the tmux windows, bounded wait, exit 143. Without a handler the kernel never
# delivers TERM to PID 1 and every `docker stop` ends in SIGKILL (Exit 137).
. /home/agent/sigforward.sh

# ── Bootstrap: fetch tokens from the backend (vault-decrypted) ──
BOOTSTRAP_URL="${MC_API_URL:-http://backend:8000}/api/v1/internal/bootstrap?agent_name=${AGENT_NAME}"
BOOTSTRAP_RESPONSE=""
# We also read the HTTP code (instead of just curl -sf), because "empty response" can mean two
# completely different things: backend not there yet (retry) or
# wrong secret (no retry will fix that). Previously the container carried on
# silently without tokens in BOTH cases — looking online without doing any work
# (PR #404 review, MEDIUM-2).
_BOOTSTRAP_BODY="/tmp/.mc-bootstrap-$$.json"
BOOTSTRAP_HTTP=""
for _attempt in 1 2 3 4 5 6; do
    BOOTSTRAP_HTTP=$(curl -s -o "$_BOOTSTRAP_BODY" -w '%{http_code}' --max-time 5 -H "Authorization: Bearer ${INTERNAL_BOOTSTRAP_SECRET:-}" "$BOOTSTRAP_URL" 2>/dev/null)
    [ -z "$BOOTSTRAP_HTTP" ] && BOOTSTRAP_HTTP="000"
    if [ "$BOOTSTRAP_HTTP" = "200" ]; then
        BOOTSTRAP_RESPONSE=$(cat "$_BOOTSTRAP_BODY" 2>/dev/null)
        break
    fi
    if [ "$BOOTSTRAP_HTTP" = "401" ] || [ "$BOOTSTRAP_HTTP" = "403" ]; then
        echo "[entrypoint] FATAL: bootstrap $BOOTSTRAP_HTTP — INTERNAL_BOOTSTRAP_SECRET is missing or does not match the backend (source: docker/.env.shared). Rebuild the agent images after a backend deploy and recreate the container." >&2
        rm -f "$_BOOTSTRAP_BODY"
        exit 1
    fi
    echo "[entrypoint] Bootstrap attempt $_attempt failed (HTTP $BOOTSTRAP_HTTP), retry in 3s..."
    sleep 3
done
rm -f "$_BOOTSTRAP_BODY"

# A 5xx can pass on a cold start, so only give up after all attempts
# — but then loudly instead of silently.
case "$BOOTSTRAP_HTTP" in
    5??)
        echo "[entrypoint] FATAL: bootstrap $BOOTSTRAP_HTTP — backend answers with a server error; the agent does not start without tokens." >&2
        exit 1
        ;;
esac

if [ -n "$BOOTSTRAP_RESPONSE" ]; then
    _EXPORTS=$(echo "$BOOTSTRAP_RESPONSE" | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
    for k, v in d.items():
        if k in ("MC_AGENT_TOKEN", "GH_TOKEN", "CONTEXT_MAX"):
            print(f"{k}={v}")
except Exception:
    sys.exit(1)
' 2>/dev/null)
    if [ $? -eq 0 ] && [ -n "$_EXPORTS" ]; then
        _NEW_TOKEN=$(echo "$_EXPORTS" | grep '^MC_AGENT_TOKEN=' | cut -d= -f2-)
        _NEW_GH_TOKEN=$(echo "$_EXPORTS" | grep '^GH_TOKEN=' | cut -d= -f2-)
        _NEW_CONTEXT_MAX=$(echo "$_EXPORTS" | grep '^CONTEXT_MAX=' | cut -d= -f2-)
        if [ -n "$_NEW_TOKEN" ]; then
            export MC_AGENT_TOKEN="$_NEW_TOKEN"
            export MC_TOKEN="$_NEW_TOKEN"
        else
            export MC_AGENT_TOKEN="${MC_TOKEN:-}"
        fi
        # Kimi K3 has a 1M window — CONTEXT_MAX comes from the DB
        # (agent.context_max), generous fallback.
        export CONTEXT_MAX="${_NEW_CONTEXT_MAX:-${CONTEXT_MAX:-1000000}}"
        if [ -n "$_NEW_GH_TOKEN" ]; then
            export GH_TOKEN="$_NEW_GH_TOKEN"
            GIT_CRED_FILE="${HOME}/.git-credentials"
            echo "https://oauth:${GH_TOKEN}@github.com" > "$GIT_CRED_FILE"
            chmod 600 "$GIT_CRED_FILE"
            git config --global credential.helper "store --file=${GIT_CRED_FILE}"
            git config --global user.email "${AGENT_NAME}@mc.local"
            git config --global user.name "${AGENT_NAME}"
            echo "[entrypoint] GH_TOKEN active (git credential.helper + gh CLI env)"
            if [ -d /home/agent/.git-hooks ]; then
                git config --global core.hooksPath /home/agent/.git-hooks
                echo "[entrypoint] mc pre-push guard active"
            fi
        fi
        echo "[entrypoint] Bootstrap OK — MC_AGENT_TOKEN loaded"
    else
        echo "[entrypoint] Bootstrap JSON parse failed — falling back to env vars"
        if [ -z "${MC_TOKEN:-}" ]; then
            _agent_upper=$(printf '%s' "${AGENT_NAME:-}" | tr '[:lower:]' '[:upper:]' | tr '-' '_')
            _tok_var="MC_TOKEN_${_agent_upper}"
            eval "_tok_val=\${${_tok_var}:-}"
            if [ -n "$_tok_val" ]; then
                export MC_TOKEN="$_tok_val"
                echo "[entrypoint] MC_TOKEN resolved from ${_tok_var} (env_file fallback)"
            fi
        fi
        export MC_AGENT_TOKEN="${MC_TOKEN:-}"
    fi
else
    echo "[entrypoint] Bootstrap failed — falling back to env vars"
    if [ -z "${MC_TOKEN:-}" ]; then
        _agent_upper=$(printf '%s' "${AGENT_NAME:-}" | tr '[:lower:]' '[:upper:]' | tr '-' '_')
        _tok_var="MC_TOKEN_${_agent_upper}"
        eval "_tok_val=\${${_tok_var}:-}"
        if [ -n "$_tok_val" ]; then
            export MC_TOKEN="$_tok_val"
            echo "[entrypoint] MC_TOKEN resolved from ${_tok_var} (env_file fallback)"
        fi
    fi
    export MC_AGENT_TOKEN="${MC_TOKEN:-}"
fi

# ── Kimi config: write config.toml idempotently (NEVER touch credentials/) ──
mkdir -p "$KIMI_HOME/oauth" "$KIMI_HOME/credentials"
touch "$KIMI_HOME/oauth/kimi-code"
cat > "$KIMI_HOME/config.toml" <<'KIMI_CONF'
# GENERATED by mc-kimi-agent entrypoint.sh — hand edits are overwritten on the next
# container start. credentials/ is left untouched.
default_model = "kimi-code/k3"

[thinking]
enabled = true
effort = "high"

[providers."managed:kimi-code"]
type = "kimi"
api_key = ""
base_url = "https://api.kimi.com/coding/v1"

[providers."managed:kimi-code".oauth]
storage = "file"
key = "oauth/kimi-code"

# W2.1 turn signal (ADR-071): UserPromptSubmit/Stop append
# `<epoch> submit|stop` to ~/.turn-signal — same file + same format
# as the claude harness, lib/turn-state.sh reads it unchanged.
# Path deliberately absolute AND container-local: a path outside $HOME would
# mix up the signal files with multiple Kimi instances (spike finding).
[[hooks]]
event = "UserPromptSubmit"
command = "printf '%s submit\n' \"$(date +%s)\" >> /home/agent/.turn-signal"
timeout = 5

[[hooks]]
event = "Stop"
command = "printf '%s stop\n' \"$(date +%s)\" >> /home/agent/.turn-signal"
timeout = 5
KIMI_CONF

if [ ! -s "$KIMI_HOME/credentials/kimi-code.json" ]; then
    echo "[entrypoint] WARNING: No Kimi credentials in $KIMI_HOME/credentials/."
    echo "[entrypoint] Run '/login' once in the sessions terminal (device code flow)."
fi

# tmux config — extended-keys is MANDATORY for kimi (Enter submit!)
cat > /home/agent/.tmux.conf <<'TMUX_CONF'
set -g mouse on
set -g aggressive-resize on
set -g history-limit 50000
set -g default-terminal "xterm-256color"
# kimi TUI: without extended-keys the submit Enter is swallowed
# (spike 2026-07-24 — the TUI warns about it in its banner itself).
set -g extended-keys on
TMUX_CONF

# W2.1 turn signal: fresh signal file at boot (pattern from mc-claude-agent).
: > /home/agent/.turn-signal

start_tmux() {
    tmux new-session -d -s "$SESSION" \
        'd=2; while true; do /home/agent/start-kimi.sh; echo "[entrypoint] kimi exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    tmux new-window -t "$SESSION:1" \
        'd=2; while true; do bash /home/agent/poll.sh; echo "[entrypoint] poll.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    tmux select-window -t "$SESSION:0"
}

start_tmux

restart_poll_window() {
    tmux new-window -t "$SESSION:1" \
        'd=2; while true; do bash /home/agent/poll.sh; echo "[entrypoint] poll.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    echo "[watchdog] poll window (1) restarted"
}

restart_kimi_window() {
    tmux new-window -t "$SESSION:0" \
        'd=2; while true; do /home/agent/start-kimi.sh; echo "[entrypoint] kimi exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    echo "[watchdog] kimi window (0) restarted"
}

# PID 1: watchdog — checks every 30s whether the tmux session + all windows are alive.
while true; do
    # mc_sleep_wait, NOT bare `sleep 30` — a foreground external sleep defers
    # the TERM trap until it completes (30s > 20s stop_grace_period).
    mc_sleep_wait 30
    if ! tmux has-session -t "$SESSION" 2>/dev/null; then
        echo "[watchdog] tmux session '$SESSION' gone — restarting"
        start_tmux
        continue
    fi
    WINDOWS=$(tmux list-windows -t "$SESSION" -F '#{window_index}' 2>/dev/null | tr '\n' ' ')
    case " $WINDOWS " in
        *" 0 "*) ;;
        *) restart_kimi_window ;;
    esac
    case " $WINDOWS " in
        *" 1 "*) ;;
        *) restart_poll_window ;;
    esac
done
