# ADR-019 — Claude Fleet (Hybrid)

**Status:** Accepted · Partially superseded by [ADR-085](085-head-per-job.md) (2026-09-22) — the persistent fleet is paused (quiet mode), no longer the default worker pool
**Date:** 2026-04-20
**Scope:** Infra/Runtime · LLM Auth
**Superseded:** — (partially: [ADR-085](085-head-per-job.md))
**Supersedes partially:** ADR-003 (Triple Runtime Architecture) — updates the runtime assignment by binary and model

_Translated from German 2026-12; content unchanged._

## Context

After PR #29-#41 (comprehensive workspace hardening), the next logical step was to switch 10 Docker container agents and Boss (host) from the openclaude world (Ollama Cloud + OpenAI shim) to the official Anthropic Claude Code CLI with the operator's Max subscription as the auth basis.

Two designs were up for choice:

- **Option A: Host tmux for all (like Boss)** — 10 launchd services per agent (ttyd + pty-bridge + entrypoint), new port registry (7682+), new routing table in the backend terminal proxy, hand-generated plist files.
- **Option B: Docker containers stay, only binary + auth change** — keep using the existing infra (`mc-agent-base`, `poll.sh`, `entrypoint.sh`, sessions UI, pre-push hook), new image with `claude` instead of `openclaude` + `CLAUDE_CODE_OAUTH_TOKEN` env.

Decisive research findings (3 parallel Explore agents):

1. **Host runtime does not scale trivially**: `cli_terminal.py:763` hardcodes `ws://host.docker.internal:7682/` → only Boss reachable via the sessions page. 9 more agents would have needed port management + routing table + 27 plist files (estimate: 12h initial + 30min per agent).
2. **OAuth file mount is known to break** (Anthropic issue #22066): bearer token error after container restart. But: the env-based `CLAUDE_CODE_OAUTH_TOKEN` (via `claude setup-token`, 1-year token) is stable — made for exactly this.
3. **Max subscription covers 9 parallel sessions** (Max 20x) — rate limit no longer a blocker.
4. **Frontend is runtime-agnostic**: sessions page, SkillMatrix, PluginMatrix keep using `agent.agent_runtime === 'cli-bridge'`; as long as the field is kept, no frontend changes are mandatory.

## Decision

**Option B — hybrid fleet.** Docker containers stay, binary + auth change for 9 agents:

| Agent | Runtime | Binary | Model | Auth |
|---|---|---|---|---|
| Boss | `host` (launchd) | `~/.local/bin/claude` | claude-opus-4-7 | macOS Keychain OAuth |
| Rex, Davinci, Shakespeare, FreeCode, Neo, Tester, Deployer, Researcher, Planner | `cli-bridge` (Docker) | `claude` (native installer in `mc-claude-agent:latest`) | claude-sonnet-4-6 | `CLAUDE_CODE_OAUTH_TOKEN` env (shared 1-year token, from the vault via bootstrap) |
| Sparky | `cli-bridge` (Docker) | `openclaude` (pinned version 0.1.8 for security, in `mc-agent-base:latest`) | qwen3-coder-next | OpenAI shim → LM Studio / Ollama Cloud |
| Henry | `openclaw` (gateway) | — | glm-5.1 (gateway-managed) | openclaw gateway auth |

## Implementation

### New Docker image `mc-claude-agent`
- Base: `node:22.11.0-bookworm-slim` (the claude native binary needs glibc, not musl; Node for plugin subprocesses)
- Install: `curl -fsSL https://claude.ai/install.sh | bash` → `~/.local/bin/claude` (native binary, 80MB)
- No `CLAUDE_CODE_USE_OPENAI`, no `OPENAI_BASE_URL`, no `@ollama/openclaw-web-search`
- `entrypoint.sh` loads `CLAUDE_CODE_OAUTH_TOKEN` from the bootstrap response, fails loudly if missing
- `start-claude.sh` calls `claude --dangerously-skip-permissions --append-system-prompt "$(cat SOUL.md)"`
- `poll.sh` unchanged (runtime-agnostic, `/clear` works the same in claude-code)

### Bootstrap endpoint (`/api/v1/internal/bootstrap`)
- For an agent with `runtime.slug` starting with `anthropic-claude-` → delivers `CLAUDE_CODE_OAUTH_TOKEN` from the vault (key: `claude_code_oauth_token`), NO `OPENAI_*`
- For other cli-bridge runtimes (ollama-cloud, qwen-coder-lms) → still delivers `OPENAI_BASE_URL` + `OPENAI_MODEL` + `OPENAI_API_KEY`

### DB migrations
- `0080` — Seed `anthropic-claude-opus` + `anthropic-claude-sonnet` runtime rows
- `0081` — Bind 9 agents + Boss to the new runtimes (sets `runtime_id` + `model` consistently, leaves `agent_runtime` unchanged)

### docker-compose.agents.yml split
- 2 anchors: `&claude-agent-base` (new image) and `&openclaude-agent-base` (for Sparky)
- 9 services with `<<: *claude-agent-base`, Sparky with `<<: *openclaude-agent-base`

## Alternatives (and why rejected)

- **Host tmux for all** (original plan 2026-04-20): too laborious; Boss is the only agent that benefits from the host pattern (OAuth in the Keychain), the 9 workers can just as well use env-based OAuth.
- **Claude native binary on Alpine**: Alpine has musl libc, the Anthropic installer produces a glibc binary. `node:22-bookworm-slim` accepted as a replacement.
- **Shared OAuth token via file mount**: known bug (#22066) — the env token is the Anthropic-recommended way.
- **Individual per-agent OAuth tokens**: the Max subscription is account-wide, it makes no sense to manage 10 tokens. Possible in future when rate limits become more granular.
- **Switch Sparky to Claude too**: the operator wants to keep a local workforce (qwen) for cost savings + in case of an Anthropic outage.

## Consequences

### Positive
- **Zero host infrastructure change**: no new launchd services, no port registry, no backend terminal routing table
- **Sessions UX unchanged**: scrolling, selecting, copying, typing works identically to openclaude (xterm.js + tmux are runtime-agnostic)
- **SkillMatrix + PluginMatrix**: no filter fix needed (agent_runtime stays `cli-bridge`)
- **Image separation for security**: openclaude 0.1.8 stays pinned in `mc-agent-base`, the Claude fleet has a clean image without npm dependencies
- **Rate-limit fairness**: Max 20x pooling is designed for ~2-3 parallel Opus sessions; with 9 Sonnet agents + 1 Boss Opus that is well above the effective limit

### Negative / risks
- **OAuth token is shared**: if the token is compromised, all containers are affected at the same time. Mitigation: the token is valid for 1 year, rotation via `claude setup-token` + sync-config possible.
- **Anthropic API as SPOF**: during an Anthropic outage 9 agents are down. Mitigation: Sparky (local) stays available as a fallback worker.
- **Container memory leak** (known, see project_container_memory_leak.md) remains — orthogonal to the binary choice.
- **`CLAUDE_CODE_OAUTH_TOKEN` is not in the repo**: must be entered manually in `.env` + vault after `claude setup-token`. Cutover memo in `docs/plans/2026-04-20-claude-fleet-cutover.md`.

## Cutover procedure

See `docs/plans/2026-04-20-claude-fleet-cutover.md` for the interactive host steps (`claude setup-token`, vault entry, Alembic upgrade, docker compose up --build, sync-config loop).

## Relevant files

- `docker/mc-claude-agent/` — new image (Dockerfile, entrypoint.sh, start-claude.sh, poll.sh, lib/)
- `docker/docker-compose.agents.yml` — fleet split (2 anchors)
- `backend/alembic/versions/0080_seed_anthropic_claude_runtimes.py`
- `backend/alembic/versions/0081_claude_fleet_runtime_binding.py`
- `backend/app/routers/internal.py` — bootstrap endpoint with runtime-slug logic
- `backend/config/runtimes.json` — seed file for open-source deploys

## History

- 2026-04-20 — initial plan (`docs/superpowers/plans/2026-04-20-anthropic-claude-fleet-migration.md`)
- 2026-04-20 — pivot to hybrid after the Boss setup audit (host scaling not trivial)
- 2026-04-20 — implementation phases 1-6 on `feature/claude-fleet-migration`
