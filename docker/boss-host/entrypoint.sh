#!/bin/bash
# entrypoint.sh — Boss host PID 1 (started by launchd, com.openclaw.boss).
#
# Creates tmux session 'boss-host' with two windows:
#   Window 0 'claude' — start-claude.sh in a loop (auto-restart on crash, 5s backoff)
#   Window 1 'poll'   — the SHARED poll.sh (docker/shared/poll.sh) in comm_v2
#                       nudge mode, HTTP poll against localhost:8000
#
# comm_v2 (2026-07-27): Boss now runs on the shared poll.sh instead of its
# own copy — the same nudge+pull delivery as the Docker fleet and the
# kimi-host. The host specifics (no /home/agent, tmux session is called
# 'boss-host' although agent.env sets AGENT_NAME=boss, native claude instead of
# openclaude) are set exclusively via env overrides below — poll.sh itself
# stays unchanged. Model: docker/kimi-host/entrypoint.sh.
#
# Watchdog: every 30s checks whether the tmux session is still alive; if not → restart.
# Counterpart to the container entrypoint.sh, but without bootstrap (the token comes from
# agent.env, which was created by B1).

set -eu

SESSION="boss-host"
BASE="$HOME/.mc/agents/boss-host"

# Stable agent checkout instead of the operator checkout (problem class "hangs on a
# random branch", 3rd incarnation 2026-07-30): poll.sh, adapter libs and
# Boss' working directory come from a dedicated checkout pinned to origin/main
# (~/.mc/checkouts/mission-control, configurable via
# MC_CHECKOUT_PATH/MC_CHECKOUT_REF) — never from the checkout the operator is
# currently developing in. Bootstrap chicken-and-egg: on the very first start
# the checkout does not exist yet, so ensure-checkout.sh lives in the
# operator checkout (MC_REPO_PATH) and renders/clones the stable one.
ENSURE="${MC_REPO_PATH:-$HOME/Workspace/Projects/mission-control}/docker/shared/ensure-checkout.sh"
if [ -x "$ENSURE" ] || [ -f "$ENSURE" ]; then
    REPO="$(bash "$ENSURE")"
else
    # Older installation without ensure-checkout.sh: old path as fallback.
    REPO="${MC_REPO_PATH:-$HOME/Workspace/Projects/mission-control}"
fi
# Pre-accept the trust dialog for Boss' working directory (incident 2026-08-18).
# Boss unsets CLAUDE_CONFIG_DIR (start-claude.sh: OAuth keychain lives under
# ~/.claude/) and therefore reads the operator config ~/.claude.json. If it held
# no accepted trust entry for the pinned checkout, Boss got stuck after EVERY
# restart in the interactive "Is this a project you trust?" dialog — without a
# transcript, without a model, without poll. Set only this one flag, leave the rest of
# the file untouched, atomic write (the operator works in the same file).
MC_TRUST_REPO="$REPO" python3 - <<'PY' || echo "[entrypoint] warn: konnte Trust-Dialog nicht pre-akzeptieren"
import json, os, tempfile

repo = os.environ["MC_TRUST_REPO"]
p = os.path.expanduser("~/.claude.json")
try:
    with open(p) as f:
        d = json.load(f)
except Exception:
    d = {}
e = d.setdefault("projects", {}).setdefault(repo, {})
if e.get("hasTrustDialogAccepted") is True:
    print("[entrypoint] trust already accepted for " + repo)
else:
    e["hasTrustDialogAccepted"] = True
    for k, v in (("history", []), ("allowedTools", []), ("mcpServers", {}),
                 ("enabledMcpjsonServers", []), ("disabledMcpjsonServers", [])):
        e.setdefault(k, v)
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(p))
    with os.fdopen(fd, "w") as f:
        json.dump(d, f, indent=2)
    os.replace(tmp, p)
    print("[entrypoint] trust-dialog pre-accepted for " + repo)
PY

POLL_SH="$REPO/docker/shared/poll.sh"
LOG_DIR="$BASE/logs"
TMUX_SOCKET="$BASE/.tmux.sock"

mkdir -p "$LOG_DIR"

# Source agent.env in the entrypoint scope so tmux/claude/poll all inherit the
# MC_API_URL + MC_AGENT_TOKEN env vars. Without it claude would have to call
# `source agent.env` manually in the running task (see E2 smoke test).
ENV_FILE="$BASE/agent.env"
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

# ── comm_v2 host overrides for the shared poll.sh ─────────────────────────────
# Exported BEFORE the tmux server starts; the fresh server (kill-server
# below) inherits them and passes them on to both windows.
#   AGENT_NAME=boss-host  — SESSION_NAME in poll.sh MUST point to the tmux session
#     'boss-host'. agent.env sets AGENT_NAME=boss (backend identity
#     runs via MC_TOKEN, not AGENT_NAME) → override here,
#     otherwise all capture-pane/paste-buffer calls target an empty session 'boss'.
#   PANE_UI_OVERRIDE=claude — Boss runs the native Anthropic `claude`, which
#     NEEDS the bracketed-paste end marker (bug 14). Without the override the
#     heuristic would misread claude-cli 2.1.x as openclaude (ui-detect.sh).
#   Paths → $BASE instead of /home/agent (does not exist on the host).
#   POLL_LIB_DIR → repo checkout (the TCK-verified adapter libs), no host copy.
#   MSG_DELIVERY_MODE=nudge — fleet default: only a wake-up call, content via `mc inbox`.
export AGENT_NAME="boss-host"
export MC_API_URL="${MC_API_URL:-http://localhost:8000}"
export PANE_UI_OVERRIDE="claude"
export MSG_DELIVERY_MODE="${MSG_DELIVERY_MODE:-nudge}"
export TASK_LOCK_FILE="$BASE/.task-active.lock"
export TURN_SIGNAL_FILE="$BASE/.turn-signal"
export MSG_QUEUE_DIR="$BASE/.msg-queue"
export MSG_ACK_DIR="$BASE/.msg-acked"
export NUDGE_STATE_FILE="$BASE/.msg-nudge-state"
export TASK_PROMPT_FILE="$BASE/.current-task-prompt.txt"
export COMMENTS_PROMPT_FILE="$BASE/.new-comments-prompt.txt"
export MC_CONTEXT_ENV_PATH="${MC_CONTEXT_ENV_PATH:-$BASE/mc-context.env}"
export POLL_LIB_DIR="$REPO/docker/mc-agent-base/lib"

# Kill any existing server on this socket completely (not just the session):
# a tmux server surviving from an earlier boot would have cached the OLD env
# vars globally and pass them on to new windows — the overrides above
# would then not take effect. kill-server forces a fresh server with this env.
tmux -S "$TMUX_SOCKET" kill-server 2>/dev/null || true

# tmux-Konfig (mouse off → xterm.js Browser-Selection funktioniert nativ)
TMUX_CONF="$BASE/.tmux.conf"
cat > "$TMUX_CONF" <<'TMUX_EOF'
set -g mouse off
set -g aggressive-resize on
set -g history-limit 50000
set -g default-terminal "xterm-256color"
TMUX_EOF

start_tmux() {
    # Window 0: claude in Auto-Restart-Loop (KEIN tee — destroys PTY).
    # -c "$REPO": claude starts IN the stable checkout (instead of cwd / or the
    # operator checkout) — statusline shows main, relative paths hit the
    # deployed code state.
    tmux -S "$TMUX_SOCKET" -f "$TMUX_CONF" new-session -d -s "$SESSION" -n "claude" -c "$REPO" \
        "while true; do $BASE/start-claude.sh; echo '[entrypoint] claude exited, restart in 5s...'; sleep 5; done"

    # mouse on → Sessions web terminal scrolls output, not input history (matches
    # every other agent). Session-scoped on Boss's dedicated tmux socket.
    tmux -S "$TMUX_SOCKET" set-option -t "$SESSION" mouse on 2>/dev/null || true

    # Window 1: geteilter poll.sh (docker/shared/poll.sh) in Auto-Restart-Loop (kein tee)
    tmux -S "$TMUX_SOCKET" new-window -t "$SESSION:1" -n "poll" -c "$REPO" \
        "while true; do bash '$POLL_SH'; echo '[entrypoint] poll.sh exited, restart in 5s...'; sleep 5; done"

    # tmux-natives Pane-Logging (PTY bleibt erhalten)
    tmux -S "$TMUX_SOCKET" pipe-pane -o -t "$SESSION:0" "cat >> $LOG_DIR/claude.log"
    tmux -S "$TMUX_SOCKET" pipe-pane -o -t "$SESSION:1" "cat >> $LOG_DIR/poll.log"

    # User landet auf Window 0 (claude)
    tmux -S "$TMUX_SOCKET" select-window -t "$SESSION:0"
}

start_tmux

# Einzelnes Fenster nachstarten (fuer Watchdog — Window-weise statt Session-weise)
restart_poll_window() {
    tmux -S "$TMUX_SOCKET" new-window -t "$SESSION:1" -n "poll" -c "$REPO" \
        "while true; do bash '$POLL_SH'; echo '[entrypoint] poll.sh exited, restart in 5s...'; sleep 5; done"
    tmux -S "$TMUX_SOCKET" pipe-pane -o -t "$SESSION:1" "cat >> $LOG_DIR/poll.log"
    echo "[watchdog] poll window (1) neugestartet"
}

restart_claude_window() {
    tmux -S "$TMUX_SOCKET" new-window -t "$SESSION:0" -n "claude" -c "$REPO" \
        "while true; do $BASE/start-claude.sh; echo '[entrypoint] claude exited, restart in 5s...'; sleep 5; done"
    tmux -S "$TMUX_SOCKET" pipe-pane -o -t "$SESSION:0" "cat >> $LOG_DIR/claude.log"
    echo "[watchdog] claude window (0) neugestartet"
}

# PID 1 Watchdog: tmux-Server UND einzelne Windows am Leben halten.
# A session check alone is not enough — if only window 1 (poll) dies,
# the session survives but tasks hang (no dispatch).
while true; do
    sleep 30
    if ! tmux -S "$TMUX_SOCKET" has-session -t "$SESSION" 2>/dev/null; then
        echo "[watchdog] tmux session '$SESSION' weg — neustart"
        start_tmux
        continue
    fi
    # Window-weiser Check: listet aktive Windows, sucht Indizes 0 + 1
    WINDOWS=$(tmux -S "$TMUX_SOCKET" list-windows -t "$SESSION" -F '#{window_index}' 2>/dev/null | tr '\n' ' ')
    case " $WINDOWS " in
        *" 0 "*) ;;
        *) restart_claude_window ;;
    esac
    case " $WINDOWS " in
        *" 1 "*) ;;
        *) restart_poll_window ;;
    esac
done
