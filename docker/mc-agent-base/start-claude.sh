#!/bin/sh
# start-claude.sh — openclaude launcher with SOUL.md as system prompt
# and an optional per-agent API key override from .env.
#
# Called by entrypoint.sh via tmux. Three tasks:
#
#   1. Source /home/agent/.claude/.env if present (overrides for
#      OPENAI_API_KEY, etc. — written by docker_agent_sync.py
#      when agent.secret_id is set in the DB. If the file is missing,
#      the docker-compose env applies as a fallback).
#
#   2. Read CARD.md (if present, context-economy stage 2 opt-in) or else
#      SOUL.md and pass it on to openclaude as --append-system-prompt
#      (bridge between the template renderer and openclaude).
#
#   3. Start openclaude. Env vars are inherited by the process.
#
# Other MC config files (TOOLS.md, HEARTBEAT.md, USER.md, MEMORY.md) live
# in the same directory (/home/agent/.claude/) and can be read by the LLM via
# tool call.
#
# See: backend/app/services/docker_agent_sync.py (backend side of the sync)

set -eu

ENV_FILE="/home/agent/.claude/.env"
CARD_FILE="/home/agent/.claude/CARD.md"
SOUL_FILE="/home/agent/.claude/SOUL.md"
# Context-economy stage 2: CARD.md (<=5.5KB) replaces SOUL.md (~29KB) as
# --append-system-prompt, but only for agents with the opt-in flag set
# (docker_agent_sync.write_operating_card writes/deletes the file depending on
# agent.use_operating_card). -s instead of -f: an EMPTY CARD.md (0 bytes) must be
# treated like "missing", otherwise the agent starts without any
# system prompt instead of falling back to SOUL.md (matches the -s check below).
[ -s "$CARD_FILE" ] || CARD_FILE="$SOUL_FILE"
OPENCLAUDE_ARGS="--dangerously-skip-permissions"

# Step 1: source .env (if present) — overrides the container env
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

# Step 2+3: CARD.md/SOUL.md as system prompt + start openclaude
if [ -s "$CARD_FILE" ]; then
    exec openclaude $OPENCLAUDE_ARGS --append-system-prompt "$(cat "$CARD_FILE")"
else
    exec openclaude $OPENCLAUDE_ARGS
fi
