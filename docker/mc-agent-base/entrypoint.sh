#!/bin/sh
# entrypoint.sh — Container PID 1
# Window 0: openclaude interactive (user sees the CLI header + prompt live)
# Window 1: poll.sh polls tasks and sends them via tmux send-keys to window 0

SESSION="${AGENT_NAME:-agent}"

# Bun in PATH (claude-mem worker needs bun:sqlite, installed under ~/.bun/bin)
export PATH="/home/agent/.bun/bin:${PATH}"

# Graceful shutdown (docker/shared/sigforward.sh): trap TERM/INT, forward to
# the tmux windows, bounded wait, exit 143. Without a handler the kernel never
# delivers TERM to PID 1 (/proc/1/status SigCgt lacked 0x4000) and every
# `docker stop` ended in SIGKILL on the whole tree (Exit 137).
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
    # Parse JSON and export directly (no function scope)
    _EXPORTS=$(echo "$BOOTSTRAP_RESPONSE" | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
    for k, v in d.items():
        if k in ("MC_AGENT_TOKEN", "OPENAI_API_KEY", "OPENAI_BASE_URL", "OPENAI_MODEL", "GH_TOKEN", "AGENT_RECYCLER_ENABLED", "CONTEXT_MAX"):
            print(f"{k}={v}")
except Exception:
    sys.exit(1)
' 2>/dev/null)
    if [ $? -eq 0 ] && [ -n "$_EXPORTS" ]; then
        # Only adopt bootstrap values if they are non-empty.
        # Agents without a secret_id get no MC_AGENT_TOKEN from the bootstrap —
        # then the docker-compose MC_TOKEN must NOT be overwritten.
        _NEW_TOKEN=$(echo "$_EXPORTS" | grep '^MC_AGENT_TOKEN=' | cut -d= -f2-)
        _NEW_API_KEY=$(echo "$_EXPORTS" | grep '^OPENAI_API_KEY=' | cut -d= -f2-)
        _NEW_BASE_URL=$(echo "$_EXPORTS" | grep '^OPENAI_BASE_URL=' | cut -d= -f2-)
        _NEW_MODEL=$(echo "$_EXPORTS" | grep '^OPENAI_MODEL=' | cut -d= -f2-)
        _NEW_GH_TOKEN=$(echo "$_EXPORTS" | grep '^GH_TOKEN=' | cut -d= -f2-)
        _NEW_RECYCLER=$(echo "$_EXPORTS" | grep '^AGENT_RECYCLER_ENABLED=' | cut -d= -f2-)
        if [ -n "$_NEW_TOKEN" ]; then
            export MC_AGENT_TOKEN="$_NEW_TOKEN"
            export MC_TOKEN="$_NEW_TOKEN"
        else
            # No token from the bootstrap — docker-compose MC_TOKEN as fallback
            export MC_AGENT_TOKEN="${MC_TOKEN:-}"
        fi
        if [ -n "$_NEW_API_KEY" ]; then
            export OPENAI_API_KEY="$_NEW_API_KEY"
        fi
        # Per-agent runtime override — from the bootstrap response. If empty:
        # the docker-compose env applies (OPENAI_BASE_URL/MODEL defaults).
        if [ -n "$_NEW_BASE_URL" ]; then
            export OPENAI_BASE_URL="$_NEW_BASE_URL"
        fi
        if [ -n "$_NEW_MODEL" ]; then
            export OPENAI_MODEL="$_NEW_MODEL"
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
            # Two ways to make the token effective in the container:
            #   gh CLI  → uses the GH_TOKEN env automatically (no extra config)
            #   git     → needs a credential helper with auth info
            # `gh auth login --with-token` refuses when the GH_TOKEN env is
            # set ("clear the value from the environment first"),
            # so we configure git directly via credential-store. Format:
            # https://<user>:<token>@github.com  — git reads this on push.
            # git does not parse the user name itself, only the token field counts,
            # but a correct user in the URL does no harm.
            GIT_CRED_FILE="${HOME}/.git-credentials"
            echo "https://oauth:${GH_TOKEN}@github.com" > "$GIT_CRED_FILE"
            chmod 600 "$GIT_CRED_FILE"
            git config --global credential.helper "store --file=${GIT_CRED_FILE}"
            git config --global user.email "${AGENT_NAME}@mc.local"
            git config --global user.name "${AGENT_NAME}"
            echo "[entrypoint] GH_TOKEN active (git credential.helper + gh CLI env)"

            # Enable the MC pre-push hook globally. On every push the hook checks
            # whether the origin URL matches the expected remote URL (stored
            # as .mc-expected-remote in the workspace). Without an expectation file
            # it stays silent. Prevents "push to a foreign repo" (2026-04-19).
            if [ -d /home/agent/.git-hooks ]; then
                git config --global core.hooksPath /home/agent/.git-hooks
                echo "[entrypoint] mc pre-push guard active (core.hooksPath=/home/agent/.git-hooks)"
            fi
        fi
        echo "[entrypoint] Bootstrap OK — tokens loaded from vault"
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

# Fail-fast guard (ADR-054 pattern, modelled exactly on
# docker/omp-bridge/entrypoint.sh:136-139): this image is used exclusively
# for the openclaude harness, which routes OpenAI-compatibly against
# OPENAI_BASE_URL/OPENAI_MODEL. Without a bootstrap value AND without an
# env fallback (since the cleanup the Dockerfile no longer bakes in a default model)
# OPENAI_MODEL would be empty/unknown — better not to start at all than to run with
# the wrong model or none.
#
# ADR-078 (2026-09-05): the guard stays, the IMMEDIATE abort does not.
# Since all agents of a box hang off ONE slot row, "no model"
# usually does not mean "bootstrap broken" but "the box is currently loading a different
# recipe" (8–30 minutes). An exit sent the container into a
# restart carousel for that. So: ask again every 20 seconds for up to 30 minutes
# — and only then give up. A silent fallback to an old model stays
# ruled out: we wait for the REAL value, never for a default.
_wait_for_bootstrap_model() {
    _waited=0
    while [ "$_waited" -lt 1800 ]; do
        _RETRY=$(curl -sf --max-time 5 "$BOOTSTRAP_URL" 2>/dev/null) || {
            echo "[entrypoint] MC not reachable — waiting (${_waited}s/1800s)"
            mc_sleep_wait 20
            _waited=$((_waited + 20))
            continue
        }
        _RETRY_EXPORTS=$(echo "$_RETRY" | python3 -c '
import sys, json
try:
    d = json.load(sys.stdin)
    for k in ("OPENAI_BASE_URL", "OPENAI_MODEL", "OPENAI_API_KEY"):
        v = d.get(k)
        if v:
            print(f"{k}={v}")
except Exception:
    sys.exit(1)
' 2>/dev/null) || _RETRY_EXPORTS=""
        # No `continue` without sleeping: a broken response would otherwise spin
        # an endless loop at full CPU load instead of waiting.
        _R_MODEL=$(echo "$_RETRY_EXPORTS" | grep '^OPENAI_MODEL=' | cut -d= -f2-)
        _R_URL=$(echo "$_RETRY_EXPORTS" | grep '^OPENAI_BASE_URL=' | cut -d= -f2-)
        _R_KEY=$(echo "$_RETRY_EXPORTS" | grep '^OPENAI_API_KEY=' | cut -d= -f2-)
        [ -n "$_R_KEY" ] && export OPENAI_API_KEY="$_R_KEY"
        if [ -n "$_R_MODEL" ] && [ -n "$_R_URL" ]; then
            export OPENAI_MODEL="$_R_MODEL"
            export OPENAI_BASE_URL="$_R_URL"
            echo "[entrypoint] Model available: $OPENAI_MODEL"
            return 0
        fi
        # Sleep only AFTER the attempt: if the model arrived in the very second
        # the container came up, a whole wait step would otherwise be wasted.
        echo "[entrypoint] No model from MC — waiting for the box (${_waited}s/1800s)"
        mc_sleep_wait 20
        _waited=$((_waited + 20))
    done
    return 1
}

if [ -z "${OPENAI_MODEL:-}" ] || [ -z "${OPENAI_BASE_URL:-}" ]; then
    _wait_for_bootstrap_model || true
fi

if [ -z "${OPENAI_MODEL:-}" ]; then
    echo "[entrypoint] FATAL: OPENAI_MODEL not set (bootstrap failed and no env fallback) — refusing to boot with an unknown model" >&2
    exit 1
fi
# Same symmetry for the endpoint. Until 08.08. the image baked in an
# ollama.com default that would have silently kicked in when the bootstrap was missing
# — an agent that unnoticed ends up at a foreign provider is
# worse than an agent that does not start.
if [ -z "${OPENAI_BASE_URL:-}" ]; then
    echo "[entrypoint] FATAL: OPENAI_BASE_URL not set (bootstrap failed and no env fallback) — refusing to boot against an unknown endpoint" >&2
    exit 1
fi

# Pre-accept the trust dialog for /home/agent + /workspace.
# Without it claude-code shows an interactive trust prompt on first start
# which blocks the session. Same fix as in mc-claude-agent/entrypoint.sh.
# IMPORTANT (incident 2026-08-18): claude-code reads its config from
# $CLAUDE_CONFIG_DIR/.claude.json as soon as CLAUDE_CONFIG_DIR is set. The path
# previously hard-coded here was therefore NEVER read — the trust dialog came back on EVERY
# restart and blocked the session. Details in the comment in
# docker/mc-claude-agent/entrypoint.sh.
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
# (openclaude gets no hooks — the file stays empty here, harmless.)
: > /home/agent/.turn-signal

# Helper function: start the tmux session with all windows
# Backoff strategy (ADR-023 ultrareview): exponential 2,4,8,16,32,60s instead of
# flat 5s — prevents a restart cascade on persistent auth/connection errors.
start_tmux() {
    # Window 0: openclaude interactive
    tmux new-session -d -s "$SESSION" \
        'd=2; while true; do /home/agent/start-claude.sh; echo "[entrypoint] openclaude exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'

    # Window 1: poll.sh
    tmux new-window -t "$SESSION:1" \
        'd=2; while true; do bash /home/agent/poll.sh; echo "[entrypoint] poll.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'

    # Window 2: recycler.sh (Phase 3, ADR-024). Always created — recycler self-gates
    # via AGENT_RECYCLER_ENABLED env-var (exec sleep infinity if disabled). Keeps
    # the watchdog case-block simple (Pitfall 5).
    tmux new-window -t "$SESSION:2" \
        'd=2; while true; do bash /home/agent/recycler.sh; echo "[entrypoint] recycler.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'

    # The user sees window 0 (openclaude) when connecting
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
        'd=2; while true; do /home/agent/start-claude.sh; echo "[entrypoint] openclaude exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    echo "[watchdog] claude window (0) restarted"
}

restart_recycler_window() {
    tmux new-window -t "$SESSION:2" \
        'd=2; while true; do bash /home/agent/recycler.sh; echo "[entrypoint] recycler.sh exited, restart in ${d}s..."; sleep "$d"; d=$(( d*2 > 60 ? 60 : d*2 )); done'
    echo "[watchdog] recycler window (2) restarted"
}

# PID 1: watchdog — checks every 30s whether the tmux session + all windows are alive.
# The session alone is not enough: if only window 1 (poll) dies, the
# session survives, but tasks hang without poll.sh (no dispatch, no heartbeat).
while true; do
    # mc_sleep_wait, NOT bare `sleep 30`: a foreground external sleep defers
    # the TERM trap until it completes (30s > the 20s stop_grace_period —
    # SIGKILL would win). `wait` is interrupted by the trapped signal.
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
