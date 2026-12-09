#!/bin/bash
# entrypoint.sh — container PID 1 for mc-claude-agent
# Window 0: claude interactive (user sees the CLI header + prompt live)
# Window 1: poll.sh polls tasks and sends them via tmux send-keys to window 0
#
# Differences from mc-agent-base/entrypoint.sh (openclaude variant):
#   - Bootstrap reads CLAUDE_CODE_OAUTH_TOKEN (instead of the OPENAI_API_KEY shim)
#   - No OPENAI_BASE_URL / OPENAI_MODEL — claude-code uses the native Anthropic API
#   - tmux window 0 starts `claude` via start-claude.sh (not openclaude)
#
# IMPORTANT: the Debian base has dash as /bin/sh, we need bash for `source` etc.

SESSION="${AGENT_NAME:-agent}"

# Bun in PATH (claude-mem worker needs bun:sqlite, installed under ~/.bun/bin
# once the claude-mem plugin is installed — runs as a subprocess)
export PATH="/home/agent/.bun/bin:${PATH}"

# Graceful shutdown (docker/shared/sigforward.sh): trap TERM/INT, forward to
# the tmux windows, bounded wait, exit 143. Without a handler the kernel never
# delivers TERM to PID 1 and every `docker stop` ends in SIGKILL (Exit 137).
. /home/agent/sigforward.sh

# ── Bootstrap: fetch tokens from the backend (vault-decrypted, no plaintext on disk) ──
# Retry loop: the backend needs a few seconds on a cold start.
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
    # Parse JSON and export directly (no function scope).
    # Relevant keys for claude-code agents:
    #   MC_AGENT_TOKEN         — auth against the MC backend (poll, patch, comment)
    #   CLAUDE_CODE_OAUTH_TOKEN — Anthropic Pro/Max OAuth (valid for 1 year)
    #   GH_TOKEN               — GitHub (gh CLI + git credential.helper)
    _EXPORTS=$(echo "$BOOTSTRAP_RESPONSE" | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
    for k, v in d.items():
        if k in ("MC_AGENT_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "GH_TOKEN", "AGENT_RECYCLER_ENABLED", "CONTEXT_MAX"):
            print(f"{k}={v}")
except Exception:
    sys.exit(1)
' 2>/dev/null)
    if [ $? -eq 0 ] && [ -n "$_EXPORTS" ]; then
        _NEW_TOKEN=$(echo "$_EXPORTS" | grep '^MC_AGENT_TOKEN=' | cut -d= -f2-)
        _NEW_OAUTH=$(echo "$_EXPORTS" | grep '^CLAUDE_CODE_OAUTH_TOKEN=' | cut -d= -f2-)
        _NEW_GH_TOKEN=$(echo "$_EXPORTS" | grep '^GH_TOKEN=' | cut -d= -f2-)
        _NEW_RECYCLER=$(echo "$_EXPORTS" | grep '^AGENT_RECYCLER_ENABLED=' | cut -d= -f2-)
        if [ -n "$_NEW_TOKEN" ]; then
            export MC_AGENT_TOKEN="$_NEW_TOKEN"
            export MC_TOKEN="$_NEW_TOKEN"
        else
            export MC_AGENT_TOKEN="${MC_TOKEN:-}"
        fi
        if [ -n "$_NEW_OAUTH" ]; then
            export CLAUDE_CODE_OAUTH_TOKEN="$_NEW_OAUTH"
        fi
        # Phase 3 (ADR-024) — recycler kill-switch from bootstrap response
        # (effective value computed by docker_agent_sync.py + internal/bootstrap;
        # default-on if backend omits the field). Caveat 3: must export here
        # so tmux Window 2 (recycler.sh) inherits the value.
        if [ -n "$_NEW_RECYCLER" ]; then
            export AGENT_RECYCLER_ENABLED="$_NEW_RECYCLER"
        else
            export AGENT_RECYCLER_ENABLED="${AGENT_RECYCLER_ENABLED:-true}"
        fi
        # CTX-01 (Phase 6): expose context_max so poll.sh has a fallback
        # denominator if the tmux statusline scrape returns no ctx%. Backend
        # bootstrap response includes CONTEXT_MAX = str(agent.context_max).
        _NEW_CONTEXT_MAX=$(echo "$_EXPORTS" | grep '^CONTEXT_MAX=' | cut -d= -f2-)
        if [ -n "$_NEW_CONTEXT_MAX" ]; then
            export CONTEXT_MAX="$_NEW_CONTEXT_MAX"
        else
            export CONTEXT_MAX="${CONTEXT_MAX:-200000}"
        fi
        if [ -n "$_NEW_GH_TOKEN" ]; then
            export GH_TOKEN="$_NEW_GH_TOKEN"
            # git credential.helper (see mc-agent-base/entrypoint.sh for
            # details — why `gh auth login --with-token` does not work together with the
            # GH_TOKEN env).
            GIT_CRED_FILE="${HOME}/.git-credentials"
            echo "https://oauth:${GH_TOKEN}@github.com" > "$GIT_CRED_FILE"
            chmod 600 "$GIT_CRED_FILE"
            git config --global credential.helper "store --file=${GIT_CRED_FILE}"
            git config --global user.email "${AGENT_NAME}@mc.local"
            git config --global user.name "${AGENT_NAME}"
            echo "[entrypoint] GH_TOKEN active (git credential.helper + gh CLI env)"

            # MC pre-push hook — prevents "push to a foreign repo"
            # (see PR #41 / incident 2026-04-19)
            if [ -d /home/agent/.git-hooks ]; then
                git config --global core.hooksPath /home/agent/.git-hooks
                echo "[entrypoint] mc pre-push guard active (core.hooksPath=/home/agent/.git-hooks)"
            fi
        fi
        if [ -n "$CLAUDE_CODE_OAUTH_TOKEN" ]; then
            echo "[entrypoint] Bootstrap OK — MC_AGENT_TOKEN + CLAUDE_CODE_OAUTH_TOKEN loaded"
        else
            echo "[entrypoint] Bootstrap OK — MC_AGENT_TOKEN loaded, OAUTH missing (docker-compose fallback?)"
        fi
    else
        echo "[entrypoint] Bootstrap JSON parse failed — falling back to env vars"
        # Defense layer 2: resolve MC_TOKEN from per-agent env var (loaded by
        # env_file: docker/.env.agents) when MC_TOKEN is still blank.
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
    # Defense layer 2: resolve MC_TOKEN from per-agent env var (loaded by
    # env_file: docker/.env.agents) when MC_TOKEN is still blank.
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

# Guard: without CLAUDE_CODE_OAUTH_TOKEN claude starts the interactive OAuth flow,
# which hangs in the container (no browser). Better fail loudly than hang.
if [ -z "${CLAUDE_CODE_OAUTH_TOKEN:-}" ]; then
    echo "[entrypoint] FEHLER: CLAUDE_CODE_OAUTH_TOKEN fehlt. Setze den Token" # lang-de-ok: operator docs quote this exact log line (docs/setup/first-agent.md, docs/handbook/troubleshooting.md)
    echo "[entrypoint] either in .env.agents, in the secrets vault, or via"
    echo "[entrypoint] docker-compose env. See docs: 'claude setup-token'."
    echo "[entrypoint] Container stays idle (sleep infinity) until the token is there."
    exec sleep infinity
fi

# Pre-accept the trust dialog for /home/agent + /workspace.
# Without it claude-code shows an interactive trust prompt on first start
# ("Is this a project you trust?") which blocks the session — an agent cannot
# answer that with Enter. Must happen BEFORE the first `claude` call.
# IMPORTANT (incident 2026-08-18): claude-code reads its config from
# $CLAUDE_CONFIG_DIR/.claude.json as soon as CLAUDE_CONFIG_DIR is set (for us
# /home/agent/.claude/). The path /home/agent/.claude.json previously hard-coded here
# was therefore NEVER read — the trust dialog came back on EVERY restart and
# blocked the session (affected: several agents; the host-side boss agent for the same
# reason, there in ~/.claude.json). Hence: write into the effective
# config and also take the legacy file along (does no harm, covers
# the case that CLAUDE_CONFIG_DIR goes away later).
python3 - <<'PY' || echo "[entrypoint] warn: could not pre-accept the trust dialog"
import json, os

cfg_dir = os.environ.get("CLAUDE_CONFIG_DIR") or "/home/agent"
targets = []
for base in (cfg_dir, "/home/agent"):
    p = os.path.normpath(os.path.join(base, ".claude.json"))
    if p not in targets:
        targets.append(p)

for p in targets:
  d = {}
  os.makedirs(os.path.dirname(p), exist_ok=True)
  if os.path.exists(p):
      try:
          with open(p) as f:
              d = json.load(f)
      except Exception:
          d = {}
  projects = d.setdefault("projects", {})
  for path in ("/home/agent", "/workspace"):
      e = projects.setdefault(path, {})
      e["hasTrustDialogAccepted"] = True
      e.setdefault("history", [])
      e.setdefault("allowedTools", [])
      e.setdefault("mcpServers", {})
      e.setdefault("enabledMcpjsonServers", [])
      e.setdefault("disabledMcpjsonServers", [])
      e.setdefault("hasClaudeMdExternalIncludesApproved", False)
      e.setdefault("hasClaudeMdExternalIncludesWarningShown", False)
  with open(p, "w") as f:
      json.dump(d, f, indent=2)
  print("[entrypoint] trust-dialog pre-accepted for /home/agent + /workspace in " + p)
PY

# tmux config — loaded automatically on server start
cat > /home/agent/.tmux.conf <<'TMUX_CONF'
# mouse on — tmux handles wheel events natively via mouse button 4/5 CSI sequences
# that xterm.js generates and the backend forwards through the PTY.
# Text selection: Shift+drag (standard tradeoff with tmux mouse on).
# History: 7426520 mouse on (scroll ok, selection broken without shift);
#          4f95fe2 mouse off + JS copy-mode keystrokes (selection ok, scroll broken —
#          Ctrl-B prefix byte via PTY never triggers copy-mode in tmux client);
#          this commit reverts to mouse on as the only working scroll approach.
set -g mouse on
set -g aggressive-resize on
set -g history-limit 50000
set -g default-terminal "xterm-256color"
TMUX_CONF

# W2.1 turn signal (phase A): fresh signal file at boot. A `stop` from
# an earlier container life has no staleness limit and would otherwise
# be read as a fresh idle after docker restart/respawn. poll.sh additionally empties the
# file at startup + on every session reset (belt and suspenders).
# Pattern analogous to omp-bridge/entrypoint.sh (`: > "$OMP_TURN_SIGNAL_FILE"`).
: > /home/agent/.turn-signal

# Helper function: start the tmux session with all windows
# Backoff strategy (ADR-023 ultrareview): exponential instead of flat 5s — otherwise
# persistent auth failures (OAuth expired, token mixed up) build up
# a 12/min restart cascade that eats CPU. Capped at 60s.
start_tmux() {
    # Window 0: claude interactive
    tmux new-session -d -s "$SESSION" \
        'd=2; while true; do /home/agent/start-claude.sh; echo "[entrypoint] claude exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'

    # Window 1: poll.sh
    tmux new-window -t "$SESSION:1" \
        'd=2; while true; do bash /home/agent/poll.sh; echo "[entrypoint] poll.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'

    # Window 2: recycler.sh (Phase 3, ADR-024). Always created — recycler self-gates
    # via AGENT_RECYCLER_ENABLED env-var (exec sleep infinity if disabled). Keeps
    # the watchdog case-block simple (Pitfall 5).
    tmux new-window -t "$SESSION:2" \
        'd=2; while true; do bash /home/agent/recycler.sh; echo "[entrypoint] recycler.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'

    # The user sees window 0 (claude) when connecting
    tmux select-window -t "$SESSION:0"
}

# First start
start_tmux

# Restart a single window (per-window watchdog)
restart_poll_window() {
    tmux new-window -t "$SESSION:1" \
        'd=2; while true; do bash /home/agent/poll.sh; echo "[entrypoint] poll.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    echo "[watchdog] poll window (1) restarted"
}

restart_claude_window() {
    tmux new-window -t "$SESSION:0" \
        'd=2; while true; do /home/agent/start-claude.sh; echo "[entrypoint] claude exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    echo "[watchdog] claude window (0) restarted"
}

restart_recycler_window() {
    tmux new-window -t "$SESSION:2" \
        'd=2; while true; do bash /home/agent/recycler.sh; echo "[entrypoint] recycler.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    echo "[watchdog] recycler window (2) restarted"
}

# PID 1: watchdog — checks every 30s whether the tmux session + all windows are alive.
# See mc-agent-base/entrypoint.sh for details (identical logic).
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
        *) restart_claude_window ;;
    esac
    case " $WINDOWS " in
        *" 1 "*) ;;
        *) restart_poll_window ;;
    esac
    case " $WINDOWS " in
        *" 2 "*) ;;
        *) restart_recycler_window ;;
    esac
done
