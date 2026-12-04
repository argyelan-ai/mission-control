# ADR-003 — Triple-Runtime Architecture

**Status:** Accepted
**Date:** 2026-04-07
**Scope:** Infra/Runtime

_Translated from German 2026-12; content unchanged._

## Context

Over time, three different agent runtimes have emerged in MC:

1. **openclaw (V1)** — Gateway-based, WebSocket RPC, session-driven. Original architecture for the Claude Code CLI on the host.
2. **cli-bridge (host side)** — Host worker via `worker.sh` + tmux + file queue in `~/.openclaw/agents/{name}/queue/pending/`. Created for openclaude/openclaude with local models (LM Studio).
3. **Docker V2** — one Docker container per agent, HTTP poll via `poll.sh`, tmux in the container, PTY proxy into the browser terminal.

The question was: **consolidate on one runtime, or run all in parallel?**

Reasons against "only one":
- **Risk appetite**: A complete migration with downtime is too risky (the operator works with it daily)
- **Boss vs. the rest**: Boss needs the real `claude` binary for the orchestrator role (Anthropic API, not openclaude)
- **Legacy gateway agents**: Existing sessions/chats should not be lost
- **Security isolation**: Docker gives container isolation that the host cli-bridge never had

## Decision

**Run all three runtimes in parallel.** Distinguished via:
- `agent.agent_runtime` DB field: `openclaw` | `cli-bridge`
- Docker V2 agents have `agent_runtime = 'cli-bridge'` but additionally a running `mc-agent-{slug}` Docker container
- Runtime detection in routers: `docker ps` check in the `/docker-sessions/agents` endpoint

The **dispatch router** (`find_dispatch_target()` in `dispatch.py`) picks the right path:
- openclaw → `rpc.chat_send()` via WebSocket gateway
- cli-bridge (host) → file queue in `~/.openclaw/agents/{slug}/queue/`
- cli-bridge (Docker V2) → HTTP poll, the agent fetches tasks itself via `GET /api/v1/agent/me/next-task`

**Config rendering** (cli-bridge.py) is **shared** for host and Docker V2 — the same Jinja2 templates, the same `settings.json`/`agent.env`. The volume mount mounts `~/.openclaw/agents/{slug}/claude-config` → `/home/agent/.claude`.

## Alternatives

- **A: Migrate everything to Docker V2** → rejected because gateway agents (Boss with the claude binary) would be affected, risk too high
- **B: Keep host cli-bridge, drop Docker V2** → rejected because of missing container isolation, no browser visibility into the terminal
- **C: Gateway as proxy for all** → rejected because the gateway would then be a single point of failure, additional protocol layer
- **D: A completely new runtime from scratch** → too big, too risky, no obvious improvement

## Consequences

### Positive
- **Zero-downtime migration possible**: switch agent by agent, roll back at any time via DB update
- **Role-specific optimization**: Boss on the claude binary (orchestrator quality), workers on openclaude/Ollama (cost)
- **Security isolation** through Docker for most agents
- **Browser terminal insight** for all Docker V2 agents (live debugging)
- **Cost saving**: Docker V2 uses Ollama Cloud GLM (cheaper than Anthropic)

### Negative
- **3 code paths in dispatch**: every new dispatch feature must be tested in 3 places
- **Template consistency**: changes in `cli_agent_settings.json.j2` must work on host AND Docker (see symlink bug, ADR-013)
- **Harder debugging**: "Which runtime does this agent have?" must always be kept in mind
- **More services**: gateway process + cli-bridge.py + Docker containers in parallel → more monitoring needed
- **Documentation duty**: without careful docs (like this one) you lose the overview

## References

- Dispatch routing: `backend/app/services/dispatch.py:find_dispatch_target()`
- Docker V2 implementation: `docker/mc-agent-base/`, `docker/docker-compose.agents.yml`
- CLI bridge: `scripts/cli-bridge.py` (host HTTP server :18792)
- Gateway: `backend/app/services/openclaw_rpc.py`, host process on port 18789
- Runtime filter: `backend/app/routers/cli_terminal.py:list_docker_session_agents()`
- Related: ADR-011 (HTTP polling), ADR-013 (Docker V2 deployment lessons)
