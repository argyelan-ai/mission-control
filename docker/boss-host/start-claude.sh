#!/bin/bash
# start-claude.sh — host variant of the Boss launcher
#
# Starts the official claude binary with OAuth login (from the macOS keychain
# under ~/.claude/) + SOUL.md as --append-system-prompt.
#
# Model: comes from agent.env (ANTHROPIC_MODEL, sourced below from
# runtime.model_identifier — see backend/app/routers/internal.py
# build_runtime_env). Direct Anthropic API call, NO openclaude/
# LM Studio detour as in the container.
#
# Called by entrypoint.sh via tmux (task B4).

set -eu

CONFIG_DIR="$HOME/.mc/agents/boss-host/claude-config"
CARD_FILE="$CONFIG_DIR/CARD.md"
SOUL_FILE="$CONFIG_DIR/SOUL.md"
# Context economy stage 2: CARD.md (<=5.5KB) replaces SOUL.md (~29KB) as
# --append-system-prompt, but only for agents with the opt-in flag set
# (docker_agent_sync.write_operating_card writes/deletes the file depending on
# agent.use_operating_card). -s instead of -f: an EMPTY CARD.md (0 bytes) must
# be treated like "missing", otherwise the agent starts with no
# system prompt at all instead of falling back to SOUL.md (matches the -s check below).
[ -s "$CARD_FILE" ] || CARD_FILE="$SOUL_FILE"
CLAUDE_BIN="$HOME/.local/bin/claude"
# Boss's own MCP config — empty for now, can be extended later.
# Used with --strict-mcp-config so claude does NOT load the operator's personal
# ~/.claude.json (with youtube-transcript etc.) as an MCP source.
# Fixes the "1 MCP server failed" warning + privacy/security issue. See
# docs/plans/2026-04-25-boss-host-claude-config-isolation.md (Phase 1).
MCP_CONFIG="$CONFIG_DIR/.mcp.json"
[ -f "$MCP_CONFIG" ] || echo '{"mcpServers": {}}' > "$MCP_CONFIG"

# Source agent.env defensively — if claude is restarted independently of the
# entrypoint (e.g. via tmux respawn-window), we need the
# MC_API_URL + MC_AGENT_TOKEN env vars. The unsets below only affect
# ANTHROPIC/OPENAI vars, not MC_*.
ENV_FILE="$HOME/.mc/agents/boss-host/agent.env"
if [ -f "$ENV_FILE" ]; then
    set -a
    # shellcheck disable=SC1090
    . "$ENV_FILE"
    set +a
fi

# Make sure we use the REAL claude (not openclaude)
if ! "$CLAUDE_BIN" --version 2>&1 | grep -q "Claude Code"; then
    echo "ERROR: $CLAUDE_BIN is not the official Claude Code binary." >&2
    exit 1
fi

# Remove container-Boss env contamination — these vars route claude
# to LM Studio/Ollama instead of api.anthropic.com:
unset CLAUDE_CONFIG_DIR    # so claude finds the OAuth keychain under ~/.claude/
unset ANTHROPIC_BASE_URL
unset OPENAI_BASE_URL
unset OPENAI_API_KEY
unset OPENAI_MODEL
unset CLAUDE_CODE_USE_OPENAI
# ANTHROPIC_MODEL is deliberately NOT unset — it is the only model channel
# for host claude (comes from agent.env, sourced above) and must not
# be lost here.

if [ -n "${ANTHROPIC_MODEL:-}" ]; then
    # runtime.model_identifier is the only source of truth: agent.env was sourced
    # above (lines 37-43) and already set ANTHROPIC_MODEL. Do nothing.
    echo "[start-claude] ANTHROPIC_MODEL=$ANTHROPIC_MODEL (from agent.env)"
else
    # Since 2026-07-25 harness "claude" is registered in HOST_ADAPTERS
    # (backend/app/services/host_harness_adapter.py -> ClaudeHostAdapter), i.e.
    # sync_host_agent_model regularly writes ANTHROPIC_MODEL from
    # runtime.model_identifier into this agent.env. If the value is missing anyway,
    # the agent is bound to no runtime (or to one without model_identifier).
    #
    # In that case NO model is pinned: the claude CLI takes its account default,
    # which follows new releases automatically. A pin hard-coded here would
    # instead go stale silently (exactly the incident: the fleet stayed on an old
    # opus while Anthropic had long moved on). Warn instead of guessing.
    echo "WARN: ANTHROPIC_MODEL missing in $ENV_FILE — Boss is bound to no runtime with a model_identifier. No pin set, claude uses its account default." >&2
fi

# --dangerously-skip-permissions matches current container behavior.
# A whitelist was deliberately NOT built in (operator requirement: "perfect + clean" =
# no loss of function compared to container Boss). If needed, restrict later
# via --allowed-tools "Read,Grep,..." or --permission-mode.
if [ -s "$CARD_FILE" ]; then
    exec "$CLAUDE_BIN" \
        --dangerously-skip-permissions \
        --strict-mcp-config \
        --mcp-config "$MCP_CONFIG" \
        --append-system-prompt "$(cat "$CARD_FILE")"
else
    echo "WARN: $CARD_FILE empty or missing — starting without system prompt" >&2
    exec "$CLAUDE_BIN" \
        --dangerously-skip-permissions \
        --strict-mcp-config \
        --mcp-config "$MCP_CONFIG"
fi
