#!/bin/bash
# start-kimi-host.sh — Kimi launcher for the host agent (window 0).
#
# SOUL bridge as in the container (start-kimi.sh): Kimi loads AGENTS.md from the
# start directory automatically. CARD.md > SOUL.md, source is the host
# config dir ~/.mc/agents/kimi/ (written by sync/provision).
# Start directory = agent workspace.

set -eu

BASE="$HOME/.mc/agents/kimi"
WORKSPACE="$HOME/.mc/workspaces/kimi"
CARD_FILE="$BASE/CARD.md"
SOUL_FILE="$BASE/SOUL.md"
[ -s "$CARD_FILE" ] || CARD_FILE="$SOUL_FILE"

mkdir -p "$WORKSPACE"
if [ -s "$CARD_FILE" ]; then
    cp "$CARD_FILE" "$WORKSPACE/AGENTS.md"
fi

cd "$WORKSPACE"
exec "${KIMI_BIN:-kimi}" --auto
