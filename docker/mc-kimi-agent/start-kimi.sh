#!/bin/bash
# start-kimi.sh — Kimi Code launcher with SOUL.md/CARD.md as the agent identity.
#
# Called by entrypoint.sh via tmux. Three tasks:
#
#   1. Source /home/agent/.claude/.env if present (MC render convention —
#      the folder is historically called claude-config, but is the harness-
#      neutral MC config mount of the whole fleet).
#
#   2. SOUL bridge: Kimi has no --append-system-prompt, but loads
#      AGENTS.md from the start directory automatically as project identity
#      (spike 2026-07-24: the AGENTS.md instruction wins against the default
#      identity; --agent-file is experimental-only and therefore unsuitable).
#      CARD.md (context-economy opt-in) > SOUL.md, same fallback as
#      start-claude.sh.
#
#   3. Start kimi — --auto (fully autonomous, no permission prompt) is the
#      fleet equivalent of claude --dangerously-skip-permissions.

set -eu

ENV_FILE="/home/agent/.claude/.env"
CARD_FILE="/home/agent/.claude/CARD.md"
SOUL_FILE="/home/agent/.claude/SOUL.md"
[ -s "$CARD_FILE" ] || CARD_FILE="$SOUL_FILE"

if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

# SOUL → AGENTS.md bridge. Copy instead of symlink: the mount folder and $HOME
# are different filesystems, and a copy freezes the state per
# session start (sync-config + window respawn delivers the fresh state).
if [ -s "$CARD_FILE" ]; then
    cp "$CARD_FILE" /home/agent/AGENTS.md
fi

cd /home/agent
exec kimi --auto
