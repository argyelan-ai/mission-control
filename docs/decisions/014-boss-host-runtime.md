# ADR-014 — Boss runs as macOS host process (claude binary, OAuth)

**Status:** Accepted
**Date:** 2026-04-17
**Scope:** Infra/Runtime

_Translated from German 2026-12; content unchanged._

## Context

Boss (Henry) is the central orchestrator of Mission Control — it receives all tasks from the operator, delegates to worker agents (Cody, Rex, etc.) and monitors phase completion. Until now Boss ran as a Docker container (`mc-agent-boss`) with `openclaude` as the binary, which routed to a self-hosted LLM instance (GLM 5.1 via Ollama Cloud).

Two problems piled up:

1. **Memory leak in the container**: The `claude`/`openclaude` process grew by ~140 MB / 2 days even when idle (see `feedback_container_memory_leak.md`). Periodic restart was a workaround, but did not fix the cause.
2. **Reasoning quality**: GLM 5.1 was enough for worker tasks, but too weak for Boss orchestration — faulty phase detection, weak task decomposition, frequent re-prompts needed. The operator explicitly wanted **Opus 4.7** (highest model quality) for Boss.

Anthropic API costs for Boss would scale quickly with pay-as-you-go at the current volume. The operator already has a **Claude Max subscription** (flat rate) — the official `claude` CLI binary uses it OAuth-based without additional API costs.

`claude` with OAuth login only works if the process has access to the macOS Keychain (`~/.claude/` tokens). In the Docker container that is not trivially mountable — the Keychain is host-specific and not designed for container sharing.

## Decision

Boss runs as a **macOS launchd job on the host** (`com.openclaw.boss`) and starts the official Anthropic `claude` binary with the OAuth login of the operator's Claude Max subscription.

- **Lifecycle:** launchd → `~/.openclaw/agents/boss-host/entrypoint.sh` → tmux session `boss-host` with two windows (claude + poll.sh).
- **Model:** `ANTHROPIC_MODEL=claude-opus-4-7`. Direct `api.anthropic.com` call (NO openclaude/LM Studio detour as in the container).
- **Terminal visibility for the browser:** a second launchd job `com.openclaw.boss-ttyd` starts ttyd on 127.0.0.1:7681, which exposes the tmux session as a WebSocket. The backend has a new WS proxy endpoint `/api/v1/host-agents/{id}/terminal`, which the frontend sessions page uses identically to the Docker variant.
- **Task loop:** poll.sh in tmux window 1 polls `/api/v1/agent/me/poll` (local) → `tmux load-buffer` + `paste-buffer` → claude in window 0 processes it. Identical pattern to Docker V2 agents, just without the container boundary.
- **DB marker:** New value `agents.agent_runtime = 'host'` (migration 0073). `docker_agent_sync.py` skips these agents (no container lifecycle).
- **Authoritative scripts** live in the repo (`docker/boss-host/`), runtime copies in `~/.openclaw/agents/boss-host/`. Setup doc: `docker/boss-host/README.md`.

## Alternatives

- **API key instead of OAuth (Boss stays in the container):** Boss keeps running in the container, gets an Anthropic API key, calls Opus 4.7 directly. → Rejected because pay-as-you-go costs are significant while the operator already pays for a flat-rate subscription. The memory leak would not be fixed either.
- **Boss stays with GLM 5.1 + periodic container restart:** Keep the memory leak workaround, accept GLM 5.1 for Boss. → Rejected because the reasoning quality is too weak for orchestration (the operator's primary concern).
- **Boss in the container with an OAuth mount:** Mount the `~/.claude/` directory read-write into the container. → Rejected because macOS Keychain access is host-bound (not just file tokens, also system API calls), and a successful OAuth flow in the container violates Anthropic's auth model (account sharing risk).

## Consequences

### Positive
- Boss uses Opus 4.7 → much better orchestration quality (phase detection, task decomposition, recovery recap).
- No additional API costs — the Claude Max subscription covers Boss completely.
- The memory leak issue is effectively moot: claude on the host can be restarted at any time via `launchctl kickstart -k` without a container rebuild, and a host process that grows is trivially visible in Activity Monitor.
- launchd handles auto-restart on crash (KeepAlive). No own watchdog needed.
- The browser terminal works identically to Docker agents (same sessions page UI), only the backend proxy path is different.

### Negative
- **No container isolation anymore for Boss.** The Boss process runs with the user permissions of the Henry account and can access the whole `~/Workspace/`. Mitigation: SOUL prompt + manual monitoring of the sessions page by the operator. Boss has no write access to system directories (user account).
- **Boss setup is macOS-specific** (launchd plists). On a Linux host one would have to write systemd units. Mitigation: the Mac Mini is single-host anyway (was before too), and the setup doc in `docker/boss-host/README.md` makes the reproduction path explicit.
- **Pairing prerequisite:** The backend must be reachable by MC when launchd starts Boss (otherwise the poll loop runs into the void). In practice no problem, since the backend starts earlier.
- **Boss recovery via DB reset does not work** as with container agents (container recreate). Instead: `launchctl unload && load`. Doc in `docker/boss-host/README.md`.

## References

- Repo scripts: [`docker/boss-host/entrypoint.sh`](../../docker/boss-host/entrypoint.sh), [`docker/boss-host/start-claude.sh`](../../docker/boss-host/start-claude.sh), [`docker/boss-host/poll.sh`](../../docker/boss-host/poll.sh)
- Launchd plists: [`docker/boss-host/com.openclaw.boss.plist`](../../docker/boss-host/com.openclaw.boss.plist), [`docker/boss-host/com.openclaw.boss-ttyd.plist`](../../docker/boss-host/com.openclaw.boss-ttyd.plist)
- Setup doc: [`docker/boss-host/README.md`](../../docker/boss-host/README.md)
- Migration: `backend/alembic/versions/0073_*.py` (`agent_runtime = 'host'` as a valid value)
- Backend proxy: `backend/app/routers/host_agents.py` (`/api/v1/host-agents/{id}/terminal`)
- Disabled container Boss: `docker/docker-compose.agents.yml` (`mc-agent-boss` block commented out)
- Plan: `docs/plans/2026-04-17-boss-host-migration.md`
- Related ADRs: ADR-003 (Triple Runtime, now 4 runtimes), ADR-011 (HTTP Polling), ADR-013 (Docker V2)
- Memory leak context: `feedback_container_memory_leak.md`
