#!/usr/bin/env bash
# install-boss-host.sh — bind the host agent (boss) runtime scripts to the repo
#
# Problem: the boss runs host-native (claude-opus-4-7 via launchd), not in a
# Docker container. Its runtime scripts (poll.sh, entrypoint.sh, start-
# claude.sh) live under ~/.mc/agents/boss-host/. Without this installer
# you would have to cp the scripts by hand after every git pull — drift risk.
# This happened on 2026-04-23: PR #85 fixed bug C in docker/boss-host/poll.sh,
# but the host copy was not synchronised. The boss kept running with the
# broken shell escape, close reminders never arrived, the operator got
# an auto-close escalation Telegram.
#
# Solution: runtime scripts as symlinks from ~/.mc/agents/boss-host/
# to the canonical versions in <repo>/docker/boss-host/. A git pull on the repo
# automatically updates the host runtime.
#
# IMPORTANT: non-runtime files (agent.env, settings.json, claude-config/, logs/)
# stay untouched — they are agent/DB specific and belong in the
# host path, not in git.
#
# Usage:
#   scripts/install-boss-host.sh              # Symlinks + launchd reload
#   scripts/install-boss-host.sh --no-reload  # symlinks without launchd reload
#   scripts/install-boss-host.sh --dry-run    # show what would happen
#
# Exit-Codes:
#   0  Success
#   1  Error (host path missing, permission denied, etc.)
#   2  Config problem (launchd plist missing)

set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
REPO_DIR="$ROOT/docker/boss-host"
HOST_DIR="$HOME/.mc/agents/boss-host"
LAUNCHD_PLIST="$HOME/Library/LaunchAgents/com.openclaw.boss.plist"
LAUNCHD_LABEL="com.openclaw.boss"

# Runtime files that are bound to the repo via symlink (drift-free).
# NOT in the list: agent.env, settings.json, claude-config/, logs/,
# .tmux.conf, .tmux.sock, com.openclaw.boss*.plist — they are either
# agent specific (env/config) or installed separately (plist).
#
# poll.sh is deliberately NOT here any more: since comm_v2 (2026-07-27) the boss runs the
# SHARED docker/shared/poll.sh, which entrypoint.sh starts directly from the repo checkout
# ($REPO/docker/shared/poll.sh). There is no boss-specific poll.sh copy
# any more — the old ~/.mc/agents/boss-host/poll.sh symlink is removed at the
# cutover (see handoff). Model: kimi-host (also without its own poll.sh).
SYMLINK_FILES=(
    "entrypoint.sh"
    "start-claude.sh"
)

DRY_RUN=false
DO_RELOAD=true
for arg in "$@"; do
    case "$arg" in
        --dry-run) DRY_RUN=true ;;
        --no-reload) DO_RELOAD=false ;;
        -h|--help)
            sed -n '1,/^$/p' "$0" | sed 's/^# \?//'
            exit 0
            ;;
        *) echo "Unknown arg: $arg" >&2; exit 1 ;;
    esac
done

log() { echo "[install-boss-host] $*"; }

run() {
    if [ "$DRY_RUN" = true ]; then
        echo "  DRY-RUN: $*"
    else
        "$@"
    fi
}

# Preflight
if [ ! -d "$REPO_DIR" ]; then
    log "ERROR: repo path missing: $REPO_DIR"
    exit 1
fi
if [ ! -d "$HOST_DIR" ]; then
    log "Host path does not exist — creating it: $HOST_DIR"
    run mkdir -p "$HOST_DIR/logs"
fi

# Do the source files exist?
for f in "${SYMLINK_FILES[@]}"; do
    if [ ! -f "$REPO_DIR/$f" ]; then
        log "ERROR: source file missing in the repo: $REPO_DIR/$f"
        exit 1
    fi
done

# Set symlinks. If a file is already a symlink to the right target,
# skip idempotently. If a real file exists: remove it (that was the
# manual copy) and replace it with a symlink.
log "Setting symlinks: $HOST_DIR/{${SYMLINK_FILES[*]}} → $REPO_DIR/"
for f in "${SYMLINK_FILES[@]}"; do
    src="$REPO_DIR/$f"
    dst="$HOST_DIR/$f"

    if [ -L "$dst" ]; then
        current_target="$(readlink "$dst")"
        if [ "$current_target" = "$src" ]; then
            log "  $f — symlink correct (idempotent skip)"
            continue
        fi
        log "  $f — symlink points to $current_target, updating..."
        run rm "$dst"
    elif [ -f "$dst" ]; then
        log "  $f — real copy found, replacing with symlink..."
        run rm "$dst"
    fi

    run ln -s "$src" "$dst"
    log "  $f → $src"
done

# Install the `mc` CLI on the host. The boss runs host-native, not in a Docker
# container — it has no /home/agent/.local/bin/mc symlink. Without this
# step the boss has to replace `mc delegate`/`mc done`/etc. with raw `curl POST`
# → anti-pattern (e.g. mc task-create + mc blocked instead of atomic mc delegate).
# That was an unnoticed problem until 2026-04-23: the boss's SOUL said
# "ALWAYS use `mc delegate`" — but `mc` did not exist in the host PATH.
HOST_MC_BIN="$HOME/.local/bin/mc"
REPO_MC_BIN="$ROOT/scripts/mc-cli/mc"
log "Setting symlink: $HOST_MC_BIN → $REPO_MC_BIN"
if [ ! -f "$REPO_MC_BIN" ]; then
    log "ERROR: mc CLI missing in the repo: $REPO_MC_BIN"
    exit 1
fi
if [ -L "$HOST_MC_BIN" ] && [ "$(readlink "$HOST_MC_BIN")" = "$REPO_MC_BIN" ]; then
    log "  mc — symlink correct (idempotent skip)"
else
    run mkdir -p "$(dirname "$HOST_MC_BIN")"
    if [ -e "$HOST_MC_BIN" ] || [ -L "$HOST_MC_BIN" ]; then
        run rm -f "$HOST_MC_BIN"
    fi
    run ln -s "$REPO_MC_BIN" "$HOST_MC_BIN"
    log "  mc → $REPO_MC_BIN"
    log "  (Check: 'command -v mc && mc --help | head -5')"
fi

# launchd plist: also maintained in the repo, but expected in
# ~/Library/LaunchAgents/. If the repo version differs → warn (do not auto-copy, that
# is a separate install action the user takes consciously).
if [ -f "$LAUNCHD_PLIST" ] && [ -f "$REPO_DIR/com.openclaw.boss.plist" ]; then
    if ! diff -q "$LAUNCHD_PLIST" "$REPO_DIR/com.openclaw.boss.plist" > /dev/null 2>&1; then
        log "WARNING: launchd plist differs from the repo:"
        log "  $LAUNCHD_PLIST"
        log "  vs $REPO_DIR/com.openclaw.boss.plist"
        log "  (not overwritten automatically — check manually + cp if desired)"
    fi
fi

# launchd reload — loads the new poll.sh/entrypoint.sh contents via kill+restart
# of the boss process. Interrupts active work; skippable with --no-reload.
if [ "$DO_RELOAD" = true ]; then
    if [ ! -f "$LAUNCHD_PLIST" ]; then
        log "WARNING: launchd plist not found: $LAUNCHD_PLIST — skip reload"
        log "  (install it with: cp $REPO_DIR/com.openclaw.boss.plist $LAUNCHD_PLIST && launchctl load $LAUNCHD_PLIST)"
        exit 2
    fi

    log "Reloading launchd agent '$LAUNCHD_LABEL'..."
    if launchctl list | grep -q "$LAUNCHD_LABEL"; then
        run launchctl unload "$LAUNCHD_PLIST"
        run sleep 2
    fi
    run launchctl load "$LAUNCHD_PLIST"

    # Verify — launchctl list sometimes lags up to 5s after load(),
    # hence a retry loop instead of a single check.
    if [ "$DRY_RUN" = false ]; then
        for i in 1 2 3 4 5 6; do
            sleep 2
            if launchctl list | grep -q "$LAUNCHD_LABEL"; then
                log "  ✓ $LAUNCHD_LABEL loaded (after ${i}x2s)"
                break
            fi
            if [ "$i" = "6" ]; then
                log "  ✗ $LAUNCHD_LABEL NOT loaded after 12s — check launchd logs"
                exit 1
            fi
        done
    fi
else
    log "Reload skipped (--no-reload). The boss runs with the old poll.sh until the manual reload:"
    log "  launchctl unload $LAUNCHD_PLIST && launchctl load $LAUNCHD_PLIST"
fi

log "Done."
