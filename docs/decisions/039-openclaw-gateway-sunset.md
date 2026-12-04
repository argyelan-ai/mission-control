# ADR-039 — OpenClaw Gateway Sunset

**Status:** Accepted
**Date:** 2026-05-16 (Proposed) · 2026-05-17 (Accepted)
**Scope:** Infra/Runtime, Backend/Dispatch, Backend/DB, Frontend/State

_Translated from German 2026-12; content unchanged._

## Context

Mission Control was originally built on the OpenClaw gateway (port 18789, WebSocket RPC). Over the last 6 weeks a creeping migration has moved ~90% of the functionality to direct paths:

- **ADR-011 (2026-04-08):** Docker agents poll directly via HTTP, no gateway RPC.
- **ADR-013 (2026-04-08):** Docker V2 live; settings via `cli-bridge.py`, not gateway RPC.
- **ADR-014 (2026-04-17):** Boss runs as a macOS host launchd job with the native `claude` binary + Anthropic OAuth — no gateway.
- **ADR-019 (2026-04-20):** 9 Docker agents switch to the `claude` binary in the `mc-claude-agent:latest` image. No gateway.
- **ADR-027/028 (2026-04-28/29):** Runtime binding via `agents.runtime_id` (DB). Gateway orthogonal.
- **ADR-029 (2026-04-30):** Hermes with its own `hermes-bridge.py` — no gateway.

As of 2026-05-16 only **one** agent still hangs on the gateway: **Henry** (board lead, `agent_runtime="openclaw"`). Henry has historically played the "front door" role — as the human interface to the orchestrator. Boss is de facto already the real orchestrator (ADR-014). The backend nevertheless keeps ~2700 LOC of gateway code on standby:

- `services/openclaw_rpc.py` (798 LOC) — WebSocket RPC client
- `services/gateway_sync.py` (425 LOC) — startup sync of gateway agents into the DB
- `services/provisioning.py` (384 LOC) — pushes SOUL.md/TOOLS.md via `agents.files.set`
- `services/gateway_secrets_sync.py` (168 LOC) — distributes LLM API keys in `openclaw.json`
- `routers/gateway.py` (~300 LOC) — health, sessions, Discord channels, provider status
- 35+ RPC call sites in dispatch, watchdog, task runner, approvals, chat, research

The frontend exposes gateway concepts in three places: `/skills` (gateway health + skill marketplace), `/settings` (OpenClaw provider status + sync button), `/agents/[id]` (provision/sync/reset buttons). The DB holds the `Gateway` table plus `agents.gateway_id`, `agents.gateway_agent_id`, `agents.workspace_path`, `boards.gateway_id`.

Telegram, Discord and all 11 worker agents are **not** gateway-dependent — Telegram uses the bot API directly, Discord uses webhooks + the bot API directly, all 11 agents use poll-based HTTP or direct Docker/host runtimes.

## Decision

The OpenClaw gateway component is removed from Mission Control completely — as a runtime, as a code path, as a DB schema, as a frontend concept, as a host service. Henry is not migrated to another runtime but deleted from the system. Boss fully takes over the board-lead role for `dispatch.find_dispatch_target()`.

Implemented in 4 phases (milestone v0.9):

- **Phase 28:** Henry sunset + Boss promotion (active-task migration, Henry DB delete, dispatch default).
- **Phase 29:** Backend code removal (openclaw_rpc, gateway_sync, gateway_secrets_sync, provisioning gateway path, routers/gateway removed; Discord bot endpoints into their own router; sessions_list-based watchdog logic replaced by DB+Redis).
- **Phase 30:** DB schema cleanup (drop the `Gateway` table, `agents.gateway_*`, `boards.gateway_id`; new table `discord_config` for the global Discord config; `agent_runtime` enum drops "openclaw").
- **Phase 31:** Frontend rebuild + host cleanup (/skills rebuilt in 3 tabs without gateway; /settings provider status removed; remove the openclaw launchd job; archive + delete the ~/.openclaw/ gateway dirs, keep symlinks to ~/.mc/).

## Alternatives

- **Alternative A: Migrate Henry to cli-bridge Docker (mc-claude-agent).** Henry would have lived on as the 11th Docker agent — same pattern as Rex/Cody/Davinci. **Rejected because:** Henry is de facto redundant to Boss (both orchestrator roles). A migration would only keep the complexity alive in a new runtime, without functional gain. The operator made clear: "We don't need Henry at all anymore — Boss is already the orchestrator, Henry was only the front door."

- **Alternative B: Migrate Henry to host launchd (Boss pattern).** With a native `claude` binary, own tmux session, ttyd web terminal. **Rejected because:** an additional host service without a clear use case. The pattern exists for Boss + Hermes — a third time is not worth it. Setup effort (ttyd, plist, ports) vs. zero gain.

- **Alternative C: Keep the OpenClaw gateway as a standalone tool for ad-hoc CLI sessions (Mac Mini :18789 keeps running passively), MC only cuts the RPC calls.** **Rejected because:** the operator wants a clean cut. Maintenance overhead for a process that serves nobody anymore. ~/.openclaw/ would stay orphaned.

- **Alternative D: Strangler pattern — `openclaw_rpc.py` to a no-op stub, then gradual cleanup.** **Rejected because:** it prolongs the "half state" and produces dead code in main. The operator chose the GSD phase approach with clear atomic steps.

## Consequences

### Positive

- **~2700 LOC code reduction** in the backend (services/openclaw_rpc.py, gateway_sync.py, provisioning.py, gateway_secrets_sync.py, routers/gateway.py + 35+ call sites).
- **Clearer architecture:** The single source of truth for agent runtimes is the DB (`agents.runtime_id`). No second sync path anymore.
- **Provisioning simplified:** only `cli-bridge.py`-based (Docker agents) + host launchd (Boss/Hermes). No RPC config patch anymore.
- **Frontend clearer:** /skills becomes a clear 3-tab layout (Local Skills / CLI Plugins / MCP Servers). No two truths "gateway skills vs local skills".
- **Filesystem layout tidied up:** ~/.openclaw/ only contains symlinks to ~/.mc/. Gateway's own dirs gone.
- **Mac Mini port 18789 free:** no WebSocket daemon in launchctl anymore.
- **Onboarding easier:** New contributors no longer have to understand the gateway concept.

### Negative

- **Loss of the Henry personality:** The SOUL.md configured as "Henry" goes (unless the operator adopts aspects into Boss). Acceptable, since Boss is already de facto the orchestrator.
- **Migration risk in Phase 28:** Active tasks on Henry must be redirected cleanly. Mitigated by a pre-flight check + dry run.
- **The DB migration is not trivially reversible.** A pre-migration backup via `./backup.sh` is mandatory. The down migration is tested but never 100% lossless once data has been deleted.
- **Frontend breakage between Phase 29 and Phase 31:** During this time /skills + /settings (provider status) show 404/503. Acceptable because Phase 31 follows immediately.
- **We cannot roll this back:** The gateway binary + ~/.openclaw/ files are deleted. If we ever needed a gateway again: reinstall + re-pairing required.

### Where to be careful in future

- **Discussion with external tools:** If the operator in future depends on openclaw's own CLI tools (e.g. for ad-hoc tasks outside of MC): build a separate path, do not resurrect the old gateway setup.
- **Discord bot token:** Moves to its own table `discord_config`. On a config reset, make sure the bot stays available.
- **CLI plugin management:** So far the mechanism shared the "skills" concepts with gateway skills. After the sunset, skills are only local Markdown files + CLI plugins (separate cache). Clear separation.
- **Test coverage:** Before Phase 28, make sure the Boss dispatch flow tests are complete. If Boss fails: nobody takes over.

## References

- **Milestone spec:** `.planning/milestones/v0.9-ROADMAP.md`
- **Design spec:** `docs/superpowers/specs/2026-05-16-openclaw-gateway-sunset-design.md`
- **Memory decision:** `~/.claude/projects/<project-slug>/memory/project_openclaw_henry_removal_decision_2026-05-16.md`
- **Related ADRs:**
  - ADR-003 (Triple Runtime Architecture) — origin
  - ADR-011 (HTTP Polling for Docker Agents) — first gateway bypass
  - ADR-014 (Boss Host Runtime) — orchestrator migration
  - ADR-019 (Claude Fleet Hybrid) — 9-agent migration away from the gateway
  - ADR-027 (Universal Agent ↔ Runtime Binding) — DB as SoT
  - ADR-028 (Runtime Registry DB-only) — registry truth
  - ADR-029 (Hermes Bridge Host Worker) — new pattern without a gateway
- **Affected files (removal targets):**
  - `backend/app/services/openclaw_rpc.py` (798 LOC) — removed completely
  - `backend/app/services/gateway_sync.py` (425 LOC) — removed completely
  - `backend/app/services/provisioning.py:_provision_agent_background` (gateway path) — path removed, cli-bridge stays
  - `backend/app/services/gateway_secrets_sync.py` (168 LOC) — removed completely
  - `backend/app/routers/gateway.py` (~300 LOC) — removed completely; Discord bot endpoints move to a new `routers/discord.py`
  - `backend/app/services/dispatch.py` — remove the `chat_send`/`chat_send_isolated` paths
  - `backend/app/services/dispatch_delivery.py:199,219` — RPC calls removed
  - `backend/app/services/task_lifecycle.py` — RPC calls removed
  - `backend/app/services/task_runner.py:770` — escalation RPC removed
  - `backend/app/services/watchdog/{session,task}_monitor.py` (10+ call sites) — sessions_list + chat_send removed
  - `backend/app/services/cost_collector.py:47` — sessions_list removed
  - `backend/app/services/meeting_service.py` — RPC removed
  - `backend/app/services/telegram_bot.py` — RPC path (telegram:* sessions) removed, direct HTTP stays
  - `backend/app/routers/{agents,agent_scoped,approvals,chat,research,skills,models,tasks}.py` — RPC imports + calls removed
  - `backend/app/main.py` — `_deferred_gateway_sync` lifespan hook removed
  - `backend/app/config.py` — `gateway_url`, `openclaw_ws_url`, `openclaw_token` removed
  - `backend/app/models/{agent,board}.py` — columns + gateway class removed
  - `backend/alembic/versions/01XX_drop_gateway_schema.py` — new
  - `frontend-v2/src/lib/{api,types}.ts` — gateway/OpenClaw interfaces removed
  - `frontend-v2/src/app/{skills,settings,agents/[id]}/page.tsx` — gateway code removed
  - Host: `~/Library/LaunchAgents/com.openclaw.gateway.plist` (or similar) — unload + delete
  - Host: `~/.openclaw/{identity,openclaw.json,logs,cron,credentials,extensions,plugin-store,delivery-queue,exec-approvals.json,restart-sentinel.json}` — archive + delete
- **Commits:** TBD (created in Phase 28–31)

## Outcome (Phase 31 close, 2026-05-17)

All four v0.9 phases delivered:

- **Phase 28 (Henry sunset)** — Henry agent deleted from the DB; Boss takes over the board lead via the `is_board_lead` flag. Active-task migration via the `mc_henry_sunset.py` script with dry-run mode + Discord OPS report. FK-swap migration 0121 (`task_comments.author_agent_id` → ON DELETE SET NULL) + main migration 0122 (pre-flight + reassign tasks → Boss + promote Boss + delete Henry). `dispatch.find_dispatch_target()` now defaults to Boss. Telegram + Discord smoke tests green.

- **Phase 29 (backend detangling)** — ~2700 LOC of backend code removed over 10 plans / 4 waves. **Deleted:** `services/openclaw_rpc.py`, `services/gateway_sync.py`, `services/gateway_secrets_sync.py`, `services/telegram.py` (gateway path), `services/gateway_client.py`, `routers/gateway.py`. **Discord bot endpoints** live in their own `routers/discord.py` (Plan 29-01). **Refactored:** ~200 call sites in `dispatch.py`, `dispatch_delivery.py`, `task_lifecycle.py`, `task_runner.py`, `watchdog/*`, `routers/agents.py`, `agent_scoped.py`, `tasks.py`, `skills.py`, `models.py`, `research.py`, `content.py`, `chat.py`, `approvals.py`, `system.py`, `operations.py`, `cost_collector.py`, `meeting_service.py`, `telegram_bot.py`, `workflow_service.py`, `provisioning.py`. `OPENCLAW_WS_URL` + `OPENCLAW_TOKEN` removed from `config.py`. `watchdog/task_runner` uses DB+Redis instead of `sessions_list()` for stale detection. Pytest green, Telegram + Discord verified live.

- **Phase 30 (DB cleanup)** — Alembic 0123 (`drop_gateway_schema_add_discord_config`) drops the `gateways` table + `agents.gateway_id` + `agents.gateway_agent_id` + `boards.gateway_id`. **`agents.workspace_path` STAYS** — Phase 14 / ADR-022 repurposed it to the agent home path (`~/.mc/workspaces/<slug>`), NOT the gateway VPS path as the SQLModel docstring wrongly claimed. New table `discord_config` (single row, guild_id/category_id/bot_configured) with a CHECK constraint + data migration from `gateways.discord_*`. The `agent_runtime` enum drops the `"openclaw"` value. SQLModel classes `Gateway`, `gateway_id` fields removed from `backend/app/models/`. Up + down migration tested (SQLite E2E + invariant tests).

- **Phase 31 (frontend + filesystem)** — **`/skills` page** rebuilt completely in 3 tabs (Local Skills + CLI Plugins + MCP Servers), no gateway health display (31-01). **`/settings`** OpenClaw provider block + "Sync to Gateway" button removed (31-02). **`/agents/[id]`** provision/reset/sync buttons strictly gated on `agent_runtime === 'cli-bridge'` (31-03). **`lib/types.ts` + `lib/api.ts`** gateway interfaces (`Gateway`, `OpenClawHealth`, `OpenClawModel`, `OpenClawSyncResult`, `GatewaySession`) + `api.gateways.*` / `api.openclaw.*` / `api.secrets.syncToGateway()` removed. Workflows migrated to `api.discord.*` (31-04). **Kept:** `GatewayMessage` / `GatewayMessagePart` types in `types.ts` (Anthropic chat-history shapes — historically misnamed, rename in a follow-up). **Filesystem cleanup (31-06)** — the operator runs it manually: `~/.openclaw-archive-2026-05-17.tar.gz` backup, `launchctl unload` openclaw plist, `rm` of the gateway dirs (identity, logs, cron, credentials, extensions, plugin-store, delivery-queue, exec-approvals.json, restart-sentinel.json). **`~/.openclaw/{agents,skills,plugins,mcp-servers}` symlinks to `~/.mc/`** STAY (actively used by cli-bridge agents).

Six weeks of creeping migration plus a four-phase final sweep close the OpenClaw era of Mission Control. **The multi-agent stack now runs directly:** host Boss (native `claude` binary + Anthropic OAuth), 9 Docker agents (`mc-claude-agent:latest` image with the `claude` binary + `CLAUDE_CODE_OAUTH_TOKEN`), Sparky (`openclaude` with LM Studio / Ollama Cloud), Hermes (host tmux with vLLM provider Qwen3.6-35B), Jarvis (LiveKit / xAI Grok Voice). No WebSocket RPC, no port :18789, no `~/.openclaw/identity` keys in the active path anymore.

Plan trace: 28-01..03, 29-01..10, 30-01..03, 31-01..06.
