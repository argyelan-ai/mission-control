# Mission Control — Architecture

> **Living documentation.** Whenever the architecture changes (new services, runtime switch, dispatch flow, schema migration), this document must be updated. For design decisions, also create a new ADR in `docs/decisions/`.

**Last update:** 2026-09-10
**Status:** v0.9+ Sessions-Chat-View (ADR-073); Benchmark Studio Vertical + core building blocks (ADR-070); OpenClaw Gateway Sunset complete (Phases 28-31, ADR-039 Accepted)

---

## Overview

Mission Control (MC) is a self-hosted AI Agent Command Center. It orchestrates AI agents (Claude Code, openclaude/omp, custom), distributes tasks via structured dispatch messages, monitors their execution and aggregates learnings. Goal: the operator can describe ideas, and agents implement them. **Since ADR-085/089/090 (2026-09-22) the permanent fleet is paused** — only the lead agent (coordinates, has hands) and one local omp agent are active; the MC chat is the operator's remote control, and short-lived "heads" per job are the opt-in preview for new work. Details: [PRINCIPLES.md](PRINCIPLES.md), [ROADMAP.md](ROADMAP.md).

**Key properties:**
- **Self-hosted**: Runs entirely locally on a Mac Mini M4 (Docker Compose)
- **Multi-Runtime**: 2 parallel agent runtimes (host launchd + Docker cli-bridge) — OpenClaw Gateway removed (v0.9, ADR-039)
- **Structured dispatch messages**: Agents receive the full task context incl. curl callbacks
- **Dispatch ACK handshake**: The task stays in `inbox` until the agent explicitly confirms
- **Watchdog-driven recovery**: phase completion, ACK timeout, stale progress, silent-abort auto-block (ADR-046)
- **Single Source of Truth**: DB → Jinja2 templates → rendered files (settings.json, SOUL.md, worker.sh)

---

## Stack Overview

```mermaid
flowchart TB
    Browser["Browser / phone<br/>(Caddy :80)"] --> Frontend["Frontend<br/>Next.js 15 (:3000)"]
    Frontend --> Backend["Backend<br/>FastAPI (:8000)"]
    Backend --> DB[("PostgreSQL 16 (:5432)<br/>Redis 7 (:6379)<br/>Qdrant (:6333)")]
    Backend --> LeadAgent["Lead agent<br/>host launchd (macOS) · tmux + native binary<br/>HTTP-poll /agent/me/poll"]
    Backend --> OmpAgent["Local omp agent<br/>Docker container mc-agent-*<br/>tmux + poll.sh"]
    Backend -. preview, opt-in .-> Heads["Heads per job<br/>short-lived CLI session, own git worktree<br/>HEADS_ENABLED (macOS host)"]
    LeadAgent --> Models["Your models<br/>local GPU (omp/OpenClaude) · Claude Code · cloud fallback"]
    OmpAgent --> Models
    Heads --> Models
    LeadAgent --> Repo[("Your git repo<br/>branch → PR")]
    Heads --> Repo
```

All runtimes are poll-based (agent asks the backend for work, not the other
way round); see [Runtimes](handbook/concepts/runtimes.md). "Heads per job" is
an opt-in preview, macOS host only — see
[Heads and remote control](handbook/concepts/heads-and-remote-control.md).

**Backend volumes (critical):**
- `${HOME}/.openclaw` — Agent workspaces, settings.json, tokens
- `/var/run/docker.sock` — Docker access for the agent container lifecycle

**Docker calls of the backend:** Every call that creates,
replaces, starts, restarts, stops or removes a container runs through
`backend/app/services/docker_gateway.py` (`run` / `create_subprocess`). The
gateway reads the update drain (10 s cache, ADR-094 §7) and answers in
a drain "deferred" instead of starting; read-only calls (`ps`, `inspect`,
`logs`) and `docker exec` stay free. `backend/tests/test_docker_gateway_lint.py`
turns red as soon as a state-changing `docker` call appears anywhere else.

**Update drain (ADR-094 §7):** The drain is a row in Postgres
(`system_state`, `key='update_drain'`, with an expiry date) that the update engine
sets via `psql`. `backend/app/services/update_drain.py` reads it: fresh via
the session for dispatch (`operations.check_dispatch_allowed`, also holds
review handovers), the poll claim of new inbox cards, the watchdog redispatch,
new group chat and loop rounds and due schedules; from a cache (refreshed every
5 s in the watcher, in API and worker) for the Docker gateway. What the
drain holds back (dispatch, schedule jobs) is stored as `deferred:<kind>:<id>` in
`system_state` and is caught up as soon as it is gone — even across a
restart. "Running work" that the engine waits for and that the UI
shows has one definition: the SQL function `update_running_work()`
(Migration 0219).

---

## Building blocks

### 1. Backend (FastAPI)

**Path:** `backend/app/`

**Routers (22)**, grouped by domain:

| Group | Router | Purpose |
|---|---|---|
| Auth | `auth.py` | User JWT, Agent PBKDF2, Legacy Token |
| Agents | `agents.py`, `agent_scoped.py`, `agent_templates.py` | Agent CRUD, Provisioning, agent-side callbacks (status updates). Wizard-Endpoints (ADR-063): `POST /agents/preview-soul` (side-effect-free SOUL.md live render), `POST /agents/{id}/health-check` (runtime-aware readiness check) |
| Tasks | `tasks.py`, `consensus.py`, `run_record.py` (Run 5) | Task CRUD, multi-agent consensus. `run_record.py`: run record — curated summary of the task history across six sources (`GET /tasks/{id}/run-record[.md]` viewer+, `POST .../to-vault` operator+) |
| Boards & Projects | `boards.py`, `projects.py`, `project_git.py` | Board/Project CRUD, GitHub sync |
| Memory & Intelligence | `memory.py`, `system.py` | Knowledge Base, 3-Layer Memory (Qdrant), Insights |
| Realtime | `activity.py`, `cli_terminal.py` | SSE Streams, PTY WebSocket |
| Ops | `approvals.py`, `runtimes.py`, `scheduler` | Approvals, runtime mgmt, cron |
| Admin | `credentials.py`, `secrets.py`, `cli_plugins.py`, `skills.py` | Credentials Vault, Plugins, Tags |

**Services (30)** — Singletons, all async:

| Service | Purpose | Interval |
|---|---|---|
| `run_record.py` (Run 5) | Run record: `build_run_record()` pulls eight curated boxes (job+children, times, plan, steps, evidence, costs, decisions, friction) from TaskEvent/TaskComment/ActivityEvent/TaskDeliverable/Approval/ModelUsageEvent; `render_run_record_markdown()` renders a ≤120-line Markdown version of it. Text truncation always in Python, never SQL `substr`/`left` (review report round 3: the originally claimed SQL crash was not reproducible — Python truncation is still the safe, character-exact choice) | on-demand |
| `dispatch.py` | Assign task → agent, build structured message, RPC send | on-demand |
| `task_runner.py` | Dispatch-ACK-Timeout, Stale Progress, Circuit Breaker, Silent-Abort-Auto-Block (ADR-046, cli-bridge v1) | 60s |
| `watchdog/` (core + mixins) | Phase-Completion, Session-Recovery, Health-Checks | 30s |
| `intelligence.py` | Task duration analysis, failure patterns, LLM distillation (Ollama) | 300s |
| `daily_metrics_digest.py` (Run 3) | Four metrics (stale cards >4h, reviews to the lead, double dispatch/healer repeats, manual status changes by reason) as a report, once a day from `daily_metrics_hour` (UTC), Redis dedup `mc:daily_metrics_digest:<YYYY-MM-DD>` (20h TTL) | 600s tick |
| `heads/night_shift.py` (ROADMAP E2) | Night shift: starts tasks marked "run tonight" within the time window (`night_shift_*` in app_settings, default 22:00–06:00, off) one after another via the head starter (`heads/start.py`), one head per GPU box, cloud share only for cloud pairs; blocked heads (question or 15 min without a sign of life) and the morning report appear in MC (home page, "Last night" card, `GET /api/v1/night-shift/last-night`); to Slack/Telegram (`operator_reports.send_report`) only with `night_shift_send_to_channels` (default off). Markers as files under `heads_root/night/` (no migration, no FK) | 60s |
| `git_service.py` | GitHub repo + PR management for agents | on-demand |
| `provisioning.py` | Agent-Create Background-Task (cli-bridge only — `host` excluded since ADR-063, provisions only explicitly via `POST /agents/{id}/provision`), template render | on-demand |
| `host_provisioning.py` (NEW 2026-07-10, ADR-063) | Generic staging (`.plist`+`run.sh`+`agent.env`) for arbitrary host-runtime agents in `~/.mc/agents/<slug>/`; `launchctl` load gated behind `host_agent_autoload_enabled` | on-demand |
| `template_renderer.py` | Jinja2 render: SOUL.md, TOOLS.md, HEARTBEAT.md, settings.json | on-demand |
| `activity.py` + `sse.py` | ActivityEvent Emit + Redis pub/sub Fan-Out | streaming |
| `dispatch_delivery.py` | Task → Agent Delivery (cli-bridge filesystem-queue, host tmux-paste) — Single Path post-v0.9 | on-demand |
| `plugin_manager.py` | CLI-Plugin Shared-Cache, per-Agent Allowlist | on-demand |
| `memory_indexing.py` | Auto-Embedding + Qdrant upsert on memory create | on-demand |
| `memory_query.py` | Hybrid Vector/Keyword Search over 3 Qdrant collections | on-demand |
| `embedding_service.py` | nomic-embed-text-v1.5 via Spark (LM Studio, 768-dim) | on-demand |
| `qdrant_service.py` | 3 Collections (semantic/agent/episodic), Recency-Boost | on-demand |
| `auto_memory.py` | Auto-journal on task done, auto-lesson on failure, Weekly Digest | event-driven |
| `install_executor.py` | Skills/plugin install & uninstall after operator approval (ADR-015). Service-layer direct, audit trail in `install_log`, Auto-Rollback | on-demand |
| `mcp_registry.py` | Filesystem-based registry for installable MCP servers under `~/.openclaw/mcp-servers/<name>/manifest.json`. CRUD + npm/git install + JSON-RPC smoke test. See ADR-016 | on-demand |
| `mcp_sync.py` | Renders `.mcp.json` per agent from the registry + `Agent.mcp_servers` allowlist. Writes to `~/.openclaw/agents/<slug>/claude-config/.mcp.json`. Called by the `sync-config` flow and `InstallExecutor` | on-demand |

**DB (29 SQLModel Tables)** — Highlights:

- **Agent** — 29 fields, incl. `agent_runtime` (`cli-bridge` / `host` — `openclaw` value removed in v0.9 migration 0123), `provision_status`, `current_task_id` (FK with `use_alter=True` to break the cycle), `scopes` (16 permissions), `cli_plugins`, `skill_filter`. **`workspace_path`** stays — Phase 14 / ADR-022 repurposed it to `~/.mc/workspaces/<slug>`, NOT the gateway VPS path.
- **Task** — 100+ fields, incl. `parent_task_id` (phases), `callback_agent_id` (done notification), `dispatched_at` + `ack_at` (ACK-Handshake), `workspace_path`, `dispatch_attempt_id`
- **Board** — Workflow rules (`require_review_before_done`, `require_approval_for_done`), `default_project_id`, `stats_cache` (1h TTL)
- **Project** — `github_repo_url`, `phases` (ProjectPhase), status flow
- **BoardMemory** — Triple-Scoping: `board_id` set = Board Memory, `agent_id` set = Agent Knowledge, both null = Global Knowledge. Types: knowledge/decision/lesson/reference/journal/concept/weekly_review/research/insight. Auto-indexed in Qdrant (3 Layer: semantic/agent/episodic)
- **Approval** — Circuit Breaker Events, Expiry
- **Credential** — Fernet-encrypted

**Migrations:** 75 total (0001 → 0075). Neueste: 0073 host runtime, 0074 install_requests table, 0075 install_log + approval failure_reason.

**Auth-System (3-Tier):**
1. **User JWT (HS256)** — Login via `auth/login` (valid 7 days, `JWT_ACCESS_TOKEN_EXPIRE_MINUTES`), localStorage storage, `token_version` for logout invalidation (also on password change: all other sessions are signed out, the current one gets a new token)
2. **Agent PBKDF2 (200k iter)** — `POST /agents` creates the token only once, Redis cache `SHA256(token) → agent_id` + fingerprint of the stored hash (5min TTL) prevents N×200ms hash per request; a replaced token (reset) is rejected immediately
3. **Legacy LOCAL_AUTH_TOKEN** — only if explicitly set, fallback

**Step-up (re-entering the password, ADR-094 §9):** dangerous admin actions attach `Depends(require_recent_auth())` from `services/step_up.py`. `POST /api/v1/auth/step-up` checks the password (same rate limit as login, plus per account) and issues a one-time token, valid 5 min, bound to the user + `token_version`; the client sends it in the header `X-MC-Step-Up`. Rejected: `LOCAL_AUTH_TOKEN` and the MCP service token, accounts without a password, cookie/`?token=`. If the token is missing → **403** `step_up_required` (never 401 — that would sign the UI out). `GET /api/v1/auth/step-up` tells the UI whether the button is possible. Which login a request carried is in `request.state.mc_auth_method` (`app/auth.py`).

**16 scopes**, filtered by default per agent type (Lead/Developer/Planner/Reviewer/Deployer/Researcher/Writer). The `require_scope()` dependency enforces scopes on the backend; in addition, TOOLS.md sections are filtered (fewer tokens, smaller attack surface).

### 2. Frontend (Next.js 15)

**Path:** `frontend-v2/src/`

**Pages (App Router):**

| Page | Purpose |
|---|---|
| `/` Home | Horizontal pipeline (Inbox/In Progress/Review/Done), activity feed |
| `/tasks` | Projects view (Linear style), phase hierarchy, ad hoc |
| `/inbox` | Approval/Review Queue, Task-Acceptance |
| `/agents` + `/agents/[id]` | Agent grid, detail with 4 tabs (overview/skills/config/memory) |
| `/sessions` | Projects→Sessions sidebar + chat view (default view for agents with a Claude Code transcript, ADR-073) with composer, approval cards, terminal/diff/browser as toggle panels; PTY terminal + lifecycle buttons (Start/Stop/Restart) remain one panel toggle away |
| `/chat` | Gateway chat, direct agent communication |
| `/memory` | 3-Layer Memory (Episodic/Semantic/Agent Tabs), Qdrant search, scope dropdown |
| `/insights` | Intelligence Dashboard: KPIs, Agent-Performance, Failure Patterns, LLM Reports |
| `/runtimes` | Fleet tab "The Stage" (v2, ADR-079, default since 2026-09-06): one running model = one card (`FleetStage`/`Stage`), boxes as members instead of one tile per box; free boxes as `FreeBox`, sleeping ones as `AsleepBox` (whether a box is asleep is told only by its own check `GET /hosts/{id}/metrics` — a dark model port alone means "checking", never "asleep"; the Models tab uses the same rule via `services/host_liveness.py`: awake + port dark = `no_model`), box details in the gear cockpit (`BoxCockpit`). Tabs Cloud/Models/Infrastructure unchanged |
| `/schedule` | Cron Jobs + Runs |
| `/settings` | Profile, Autonomy, Intelligence, Secrets, Admin Users, CLI Plugins (7 Tabs) |
| `/skills` | Skill marketplace, team assignments (matrix), Plugin Audit Trail |
| `/content` | Content-Pipeline (Research → Review → Publish) |

**State:**
- **TanStack Query v5** for server state. Polling intervals: Inbox/Tasks 15s, Chat 5-10s, Insights 30-120s, Memory 60s. `staleTime: 5s`, `gcTime: 5min`, `refetchOnWindowFocus: true`
- **Zustand** (`lib/store.ts`) for UI state (activeBoardId, sidebarCollapsed, commandPaletteOpen) — persisted in localStorage
- **SSE streams** (`lib/sse.ts`) for realtime events (`useAgentStream`, `useActivityStream`, `useApprovalStream`). Token auth via query param (EventSource cannot send headers)

**API client** (`lib/api.ts`): typed, with a `request<T>()` wrapper, auto-401 → /login, JWT from localStorage.

**Design System:**
- **Dark = default, Light = per-browser option** (ADR-087): color tokens as CSS variables in the plain `:root` of `globals.css` (light: `:root[data-theme="light"]`), `lib/colors.ts` holds the `var()` names, `lib/theme.ts` switches
- **Glassmorphism** (GlassCard): `backdrop-blur-[16px]`, `bg-[rgba(255,255,255,0.03)]`, top-edge highlight
- **Geist Sans/Mono** via `next/font`
- **Colors:** bg-base #0A0A0A → bg-elevated #1A1A1A; online #00CC88, warning #F59E0B, error #EF4444, accent #8B5CF6
- **Framer Motion** for animations, **ambient static blobs** instead of animated backgrounds (performance)

**Component organization by ownership:**
- `components/layout/` — AppShell, Sidebar, StatusBar
- `components/shared/` — GlassCard, KPICard, StatusDot, CommandPalette
- `components/task/` — TaskDetailPanel, TaskHeader, TaskActions, TaskComments, TaskHistory
- `components/agent/` — AgentCard, AgentGrid, CliTerminalTab
- `components/memory/` — MemoryLayerTabs, EpisodicTimeline, SemanticCardGrid, AgentLessonMatrix, MemoryQueryBar

**xterm.js Terminal** (`app/sessions/page.tsx`): WebSocket → `/api/v1/agents/{id}/terminal?ticket=...` (single-use stream ticket, `POST /api/v1/auth/stream-ticket`) → PTY proxy in the backend → `docker exec -itu agent tmux attach`. Scrollback 5000, copy-on-select, Cmd+V paste, auto-reconnect after 3s. Lifecycle buttons: Start/Stop/Restart.

### 3. Docker Stack

**Main Stack** (`docker-compose.yml`):

| Service | Image | Volumes | Purpose |
|---|---|---|---|
| db | postgres:16-alpine | `mc_postgres_data` | Main DB |
| redis | redis:7-alpine | `mc_redis_data` | Cache, Pub/Sub, Queues |
| backend | Custom (./backend) | `${HOME}/.openclaw`, `/var/run/docker.sock` | FastAPI |
| frontend | Custom (./frontend-v2) | — | Next.js |
| qdrant | qdrant/qdrant | `mc_qdrant_data` | Vector DB (KB/RAG) |
| caddy | caddy:2-alpine | caddy_data | Reverse Proxy :80/:443 |

**Network:** `mission-control_default` (internal, also used by agent containers as `external: true`).

**Agent Stack** (`docker/docker-compose.agents.yml`) — 10 containers based on the `mc-agent-base` image:

- boss, planner, researcher, shakespeare, rex, davinci (base tools)
- freecode, sparky, tester (+ `gh` CLI)
- deployer (+ `gh` CLI + `vercel` CLI)

**`mc-agent-base` Image** (`docker/mc-agent-base/Dockerfile`):
- `node:22.23.4-alpine` (Node security floor: `backend/tests/test_image_security_floor.py`)
- Tools: git, curl, python3, bash, openssh-client, tmux
- `openclaude@0.1.8` installed globally
- Non-root `agent` user, `/bin/sh` login shell (important: not `/sbin/nologin`, otherwise tmux zombie)
- `CLAUDE_CONFIG_DIR=/home/agent/.claude/`
- Default: `OPENAI_BASE_URL=https://ollama.com/v1`, `OPENAI_MODEL=glm-5.1:cloud`
- Sparky exception: `http://192.0.2.10:1234/v1` (DGX Spark local)

**Entrypoint** (`entrypoint.sh`, PID 1):
1. Writes `.tmux.conf` (mouse off, history-limit 50000, aggressive-resize)
2. Window 0: `tmux new-session -d -s $AGENT_NAME "openclaude --dangerously-skip-permissions"`
3. Window 1: `poll.sh` in the background
4. `exec sleep infinity` (PID 1 keep-alive, no CPU spin)

**poll.sh**: HTTP poll loop every 5s to `$MC_API_URL/api/v1/agent/me/next-task`, heartbeat every 30s. On a task: `tmux load-buffer` + `paste-buffer -t {agent}:0` + `Enter` — sends the prompt to the interactive openclaude in window 0. Completion detection via output stability (6×5s without change = done).

**Runtime adapter contract (W2.1, ADR-071):** poll.sh talks to every CLI (claude/openclaude/…) through four functions — `detect_turn_state` / `paste_and_submit` / `verify_paste` / `detect_pane_ui`, maintained by hand byte-identically in `docker/mc-agent-base/lib/` + `docker/mc-claude-agent/lib/`. Turn detection follows a signal hierarchy: 1. native signal/hook (claude-code `UserPromptSubmit`/`Stop` → `~/.turn-signal`, `TURN_SIGNAL_MODE=auto`) → 2. structured output → 3. pane scraping (fragile, REQUIRED fallback). The golden-fixture TCK `backend/tests/test_adapter_tck.py` (fixtures under `backend/tests/fixtures/panes/<cli>/`, recorder `tools/record-pane-fixtures.sh`) pins the scraping layer per CLI, so that a CLI update causes a red test instead of a broken fleet. Full contract + onboarding checklist: **[`docs/adapters.md`](adapters.md)**.

**Volume mount per agent:** `${HOME}/.openclaw/agents/{slug}/claude-config:/home/agent/.claude`. `OPENAI_API_KEY=${OLLAMA_API_KEY}` (from `docker/.env.agents`, gitignored, from `~/.openclaw/plugin-store/batcode-plugins.env`).

### 4. Host side: CLI-Bridge (post-v0.9 Sunset)

**Note:** The OpenClaw Gateway (WebSocket daemon on port `18789`) was removed completely with v0.9 (ADR-039) — as a runtime, code path, DB schema, frontend concept and host service. Remaining host components:

**CLI-Bridge** (`scripts/cli-bridge.py`) — host HTTP server on port `18792` (+ WebSocket-PTY `18793`):
- **Auth:** every request except `GET /ping` and every PTY attach needs the header `X-MC-Bridge-Token` (HTTP 401, even in the WS handshake). Token file `~/.mc/secrets/cli-bridge.token` (0600, created on first start); backend + worker read it via the `~/.mc` mount or `CLI_BRIDGE_TOKEN`. Only header source in the backend: `services/cli_bridge_auth.py`. The browser never talks directly to the bridge — terminal and plugin shell run through the backend WS proxy (stream ticket + admin). Bind `CLI_BRIDGE_BIND`, default `127.0.0.1` (Linux: gateway of the network `mission-control_default`, set by `./install.sh --bridge`, backend reads `FREE_CODE_BRIDGE_URL`). Details + rollout: `docs/setup/cli-bridge-auth.md`.
- **Update door (ADR-094):** `/mc-update/{preflight,start,status,rollback,resume}` with its own token `X-MC-Update-Token` (`scripts/mc_update_door.py`); starts `scripts/mc_update.py` detached and resumes an interrupted run at bridge start.
- Renders agent config from Jinja2 templates (`backend/templates/*.j2`):
  - `cli_agent_settings.json.j2` → `settings.json` + `claude-config/settings.json` (copy, **no symlink** — Docker compatibility)
  - `cli_agent.env.j2` → `agent.env` (MC_AGENT_TOKEN)
  - `cli_agent_worker.sh.j2` → `worker.sh` (host worker, legacy)
  - `SOUL.md.j2`, `HEARTBEAT.md.j2`, `TOOLS.md`, `MEMORY.md.j2`
- Plugin settings from the `cli_plugins` DB field (allowlist, null = all, [] = none)
- `enabledPlugins` always rendered as a **dict** `{k: True for k in plugins}` — array format fails openclaude schema validation
- Agent directory structure: `~/.openclaw/agents/{slug}/{settings.json, agent.env, worker.sh, queue/, claude-config/}`

### 5. Agent runtime types

Mission Control supports **3 parallel runtime types** after the v0.9 sunset (see ADR-003 + ADR-014 + ADR-039):

| Runtime | Where it runs | Dispatch | Terminal | Status |
|---|---|---|---|---|
| **cli-bridge** (Host) | Host tmux via worker.sh | File-Queue `queue/pending/{id}.json` | Host tmux attach | Legacy, deprecated |
| **cli-bridge** (Docker V2) | Docker container mc-agent-{slug} | HTTP poll `/agent/me/next-task` + `tmux send-keys` | PTY proxy WS → docker exec tmux attach | Productive since 2026-04-08 |
| **host** (Boss) | macOS launchd job on the host | HTTP poll `/agent/me/poll` + `tmux paste-buffer` | ttyd → WS proxy → browser xterm.js | Productive since 2026-04-17 |
| **host** (Hermes) | macOS launchd job + own `hermes-bridge.py` | tmux session `hermes-worker`, vLLM (Qwen/Qwen3.6-35B-A3B-FP8) | xterm.js via `cli_terminal.py` | Pilot v0.8 (2026-04-30, ADR-029) |
| **host** (Grok) | macOS launchd job + own `grok-bridge.py` | persistent `grok` TUI in tmux session `grok`, bridge **pastes** dispatches (poll→paste), xAI cloud (grok-4.5) | tmux session `grok` via `cli_terminal.py` (xterm.js) | Adapter+bridge built, provisioning = the operator's gate (v2 TUI model 2026-07-11, ADR-068; basis ADR-066) |

Both Docker V2 and host cli-bridge set `agent_runtime = 'cli-bridge'` in the DB — they are told apart by whether a Docker container `mc-agent-{slug}` is running (check via `docker ps` in the `/docker-sessions/agents` endpoint). The `"openclaw"` enum value was removed with migration 0123 (Phase 30, v0.9).

**All runtimes are poll-based** after v0.9 — they actively poll `/agent/me/poll` instead of holding a gateway session. Single source of truth: `dispatch.find_dispatch_target()` + `dispatch_delivery.deliver()`. Henry (the only gateway agent) was deleted from the DB in Phase 28; Boss takes over the board lead role via the `is_board_lead` flag.

#### Runtime: `host` (NEW 2026-04-17)

Boss has run since 2026-04-17 as a macOS launchd job directly on the host (not in the
Docker container) — see ADR-014.
- **Binary:** official Anthropic `claude` (Opus 4.7) with OAuth login (Claude Max subscription, no API key)
- **Lifecycle:** launchd `com.openclaw.boss` → `~/.openclaw/agents/boss-host/entrypoint.sh` → tmux session `boss-host` with window 0 (claude) + window 1 (poll.sh)
- **Terminal visibility:** `com.openclaw.boss-ttyd` (ttyd → tmux) on 127.0.0.1:7681. The backend proxies via `/api/v1/host-agents/{id}/terminal` (WS) to the Sessions page
- **DB:** `agents.agent_runtime = 'host'` (Migration 0073)
- **Sync:** `docker_agent_sync.py` skips `host` agents (no container lifecycle)
- **Setup doc:** [`docker/boss-host/README.md`](../docker/boss-host/README.md)

#### Runtime: `host` — Hermes (NEW 2026-04-30)

Hermes adds to the `host` runtime bucket as the 12th agent (pilot, v0.8) — see ADR-029.
- **Binary:** `~/.local/bin/hermes` (its own Hermes Agent CLI, not claude)
- **LLM backend:** vLLM via `OPENAI_BASE_URL=http://192.0.2.10:8000/v1` with `Qwen/Qwen3.6-35B-A3B-FP8` — same provider as Sparky, shared
- **Bridge:** its own `scripts/hermes-bridge.py` (NOT `cli-bridge.py`, NOT `free-code-bridge.py`) — the Hermes binary differs fundamentally from claude
- **Lifecycle:** launchd `com.mc.hermes-bridge` → `hermes-bridge.py` → tmux session `hermes-worker`
- **DB:** `agents.agent_runtime = 'host'` + `runtimes.single_instance = true` on the Hermes runtime → the switch service raises `AgentNotSwitchableError` (HTTP 422), a generic pattern for future host-side workers
- **NOT in `docker/docker-compose.agents.yml`** — host-side, the file is generator-managed via `compose_renderer.py`
- **Deliverable paths:** Host workers like Hermes can register deliverables with host paths (`~/.mc/deliverables/{task_id}/` or `${HOME_HOST}/.mc/deliverables/{task_id}/`). This is the same physical file via a volume mount (`~/.mc/deliverables:/deliverables` in the backend container). The backend validator accepts both forms; the FileResponse resolver maps the host form → the Docker-internal form before the slug expansion. Path traversal protection applies to all forms. See ADR-031.
- **Setup doc:** ADR-029 + (following phases) `docs/agent-state.md`

#### `HostHarnessAdapter` — generic host-agent runtime layer (NEW 2026-07-07, ADR-064)

Before, Hermes' runtime binding was **cosmetic**: `agent.env` had `OPENAI_BASE_URL`/`OPENAI_MODEL`
written correctly, but the Hermes binary only reads `~/.hermes/config.yaml` — never the env vars.
Result: Hermes ran permanently on `ollama-cloud/kimi-k2.6`, regardless of the bound runtime.
`backend/app/services/host_harness_adapter.py` (new) encapsulates the only variability between
host CLIs in one `HostHarnessAdapter` protocol (`build_agent_env`, `bootstrap`, `reload`) + Registry
`HOST_ADAPTERS` (`get_adapter(harness)`); shared building blocks (launchctl, `agent.env` write,
workspace layout) remain unchanged.

- **`HermesAdapter`** (fully implemented, `harness="hermes"`, `protocol="openai"`) delegates
  `build_agent_env`/`bootstrap` to the existing `build_hermes_agent_env`/`bootstrap_hermes_agent`
  and `reload` to the already existing `_host_agent_lifecycle(agent, "restart")` path
  (`routers/cli_terminal.py`, SSH → `hermes-bridge` `/restart`). `sync_host_agent_model()` writes
  on a model sync **only** the `OPENAI_*` keys in `agent.env` anew — `MC_AGENT_TOKEN` stays
  preserved.
- **Native config render:** `scripts/hermes-config-patch.py` patches `model.provider=custom` +
  `model.base_url` + `model.default` from `OPENAI_BASE_URL`/`OPENAI_MODEL` in
  `~/.hermes/config.yaml` (Hermes' built-in `custom` provider reads `base_url` directly, no
  `providers` entry needed). Guard: if one of the two env vars is missing, the `model:` block stays
  untouched (no regression against a deliberate manual config). `docker/hermes/entrypoint.sh` calls
  the patcher after `source agent.env` and before the Hermes start, on **every** (re)start —
  which makes the reload path trivial: new `agent.env` + session restart = new model live.
- **Provisioning dispatch** (`routers/agents.py`): the hard-coded `if runtime.runtime_type == "hermes"`
  branch is replaced by `get_adapter(harness)` (400 on an unknown harness) +
  `harness_compat.is_compatible(harness, runtime)` (422 on protocol mismatch, ADR-056) — now also runs
  at the host provisioning entry point.
- **Auto-forward also for host agents:** `runtime_propagation.mark_agents_for_sync()` (ADR-054)
  no longer skips host agents outright, but flags them too if an adapter is registered.
  Idle agents get `sync_host_agent_model()` + `adapter.reload()` instead of
  `sync_docker_agent_files()` + `docker restart`; busy agents stay `pending_runtime_sync` until the
  next watcher tick (no task abort in the middle, same pattern as cli-bridge). A
  manual "Reload host agent" button in the frontend triggers the same path immediately.
- **In-place runtime switch + `single_instance` clarification (amendment to ADR-029):** ADR-029's
  `single_instance` was meant to mean "no **parallel** instance", but was applied as a blanket
  switch block. `agent_runtime_switch._is_host_inplace(agent)` detects host agents with
  adapter and routes them to a sequential in-place switch (commit runtime ID →
  `sync_host_agent_model()` → `adapter.reload()` → rollback on error) instead of the hard 422 —
  there is at no point a second Hermes process against the same state DB. The
  `single_instance` check now only applies if `not is_host_inplace` — the actual
  protection goal (no **second/adapterless** agent on a `single_instance` runtime) remains hard
  blocked. `ollama-cloud` is registered as a regular `runtime_type: cloud` runtime (OpenAI-compatible)
  and is thus a normal switch target — Hermes can switch back and forth between Spark and ollama-cloud
  at will.
- **No LiteLLM/protocol shim.** The adapter translates nothing between protocols — a harness
  only gets protocol-compatible runtimes offered (`harness_compat`, ADR-056). `protocol="anthropic"`
  for a future Claude Code host adapter would still only accept Anthropic-compatible runtimes
  allow.
- **`ClaudeCodeHostAdapter` — designed, not implemented.** `get_adapter("claude")` returns
  deliberately `None`. Boss (`docker/boss-host/start-claude.sh`, hard-coded model, pure OAuth) remains
  in this round completely untouched.
- **Setup docs:** ADR-064.

#### Host harness: `grok` — Grok Build CLI (NEW 2026-07-10, ADR-066; v2 TUI model 2026-07-11, ADR-068)

Grok is the **second** host harness via the ADR-064 adapter: the official xAI `grok build` CLI
(`brew install --cask grok-build`, `/opt/homebrew/bin/grok`) runs on the host, via OAuth with the operator's
X-Premium+ subscription logged in (`~/.grok/auth.json`, auto-refresh, no API key, marginal cost 0). It
talks exclusively to the xAI cloud (`cli-chat-proxy.grok.com`) — no MC-bound model,
no provider env.

- **Delivery (ADR-068, paste model):** a **persistent interactive `grok` TUI** runs in
  tmux session `grok` (`grok --no-alt-screen --permission-mode acceptEdits`, cwd
  `~/.mc/workspaces/grok`) — **like Hermes**, no longer headless. The fleet-wide `-p` print mode
  is forbidden (extra cost + inconsistency, the operator's rule). **No `-p`, no `--prompt-file`,
  no streaming-json** anywhere.
- **Bridge:** own `scripts/grok-bridge.py` (port 18795, 127.0.0.1) — poll loop + heartbeat +
  SIGTERM/crash contract modeled on `hermes-bridge.py`; **paste delivery** (`load-buffer`/`paste-buffer`/
  bracketed-paste-end/Enter, poll.sh mechanics) + session autostart via prompt glyph `❯` + pane-
  capture no-progress watchdog modeled on `docker/omp-bridge/bridge.py`.
- **Lifecycle agent-driven:** the grok agent calls `mc ack` **itself** (immediately), `mc comment
  progress`, `mc deliverable` and closes **itself** via `mc finish --review` / `mc blocked` —
  exactly like any claude/hermes host agent. The **bridge does not close tasks**. Context comes
  via `/tmp/mc-context.env` (3-key contract, written before every paste) + `tmux set-environment`.
  A silent hang is handled by a capped **no-progress nudge** (pane capture comparison)
  un-stuck, not by bridge force.
- **Adapter/protocol (unchanged from ADR-066):** `GrokAdapter` (`harness="grok"`,
  `protocol="grok"`), `build_agent_env` renders **only** MC_* env (no `OPENAI_*`/`ANTHROPIC_*`).
  `HARNESS_PROTOCOLS["grok"]={"grok"}` — protocol-fixed; the seed runtime `grok-cloud`
  (`runtime_type:"grok"`, `single_instance:true`) is a display anchor, `is_compatible()` rejects
  every openai/anthropic runtime for grok with 422. `sync_host_agent_model()` is a
  no-op for grok. `reload` = launchctl kickstart of `com.mc.grok-bridge.plist`.
- **Sessions page:** `bootstrap_grok_agent` returns `tmux_session="grok"`,
  `cli_terminal._HOST_AGENT_TMUX_TARGETS["grok"]` mounts the TUI via the same host-pty path as
  Hermes (xterm.js).
- **NOT in `HARNESSES`** (cli-bridge switch matrix) — host-only, like hermes.
- **Setup docs:** ADR-066 (adapter/protocol) + ADR-068 (delivery). Live provisioning (launchctl,
  real grok run) remains the operator's gate.

### 6. LLM Runtime Registry (NEW 2026-04-19)

Besides the **agent runtime types** (cli-bridge / host — where does the agent run? — `openclaw` removed in v0.9) there is the **LLM runtime registry** (which model / which OpenAI-compatible server answers agent requests?).

Since 2026-04-19 this registry is DB-backed (`runtimes` table) instead of hardcoded JSON — see ADR-017. Since Phase 16 (2026-04-29, ADR-028) the DB is the **sole source of truth** also for `GET /runtimes` + `GET /runtimes/{id}` — `runtime_manager.list_db_runtimes(session)` reads directly from the table, `load_registry()` (JSON) is only used at the lifespan bootstrap. Agents have an optional FK `agents.runtime_id` that is rendered on every `sync-config` and in `/internal/bootstrap`: the backend writes `OPENAI_BASE_URL` + `OPENAI_MODEL` into the agent `.env` (routing helper: `routers/internal.py::build_runtime_env(rt, session)` — claude image → `ANTHROPIC_AUTH_TOKEN`, openclaude image → `OPENAI_API_KEY` + `OPENAI_BASE_URL`); the entrypoint exports the same values from the bootstrap response.

| Runtime type | Lifecycle | Where | UI management |
|---|---|---|---|
| `lmstudio` | `lms load/unload` via SSH | Host of the runtime (host registry) | Start/stop per model |
| `vllm_docker` | `docker start/stop/restart` via SSH | Host of the runtime (host registry) | Start/stop container |
| `llamacpp_docker` | `docker start/stop/restart` via SSH (like `vllm_docker`) | Host of the runtime (host registry) | Start/stop container |
| `ssh_process` | `nohup` start / `stop_command` or `pkill -x` via SSH, state via `pgrep -x` | Host of the runtime (host registry) | Install + start/stop |
| `unsloth` | tmux `new-session` / `kill-session` via SSH | Host of the runtime (host registry) | Start/stop Studio |
| `openai_compatible` | Health probe only (remote lifecycle) | External | Enable/Disable |
| `cloud` | Health probe only (e.g. Ollama Cloud) | External | Enable/Disable |
| `unsloth_porsche` | Start/stop via Flask `:5555` (PowerShell) + Wake-on-LAN | Host of the runtime (host registry, kind `flask_wol`) | Wake/start/stop, power-managed |
| `hermes` | Host-side Hermes worker (launchd) | Mac | Enable/Disable |
| `omp` | Native omp **TUI** (tmux window 0) + `bridge.py` poll driver (window 1) in the `mc-omp-agent` container (ADR-049; replaces the headless `bridge.py --serve` model of ADR-045) | Host of the runtime (host registry, Qwen vLLM) | Enable/Disable + Switch |

##### `llamacpp_docker` — GGUF second engine alongside vLLM

`llamacpp_docker` runs `llama-server` from the official image
`ghcr.io/ggml-org/llama.cpp:server` (CPU) or `:server-cuda` (GPU). The image
is multi-arch — the same tag runs on the ARM64 DGX Spark and on x86, so
there is no second build path. The type shares **all four lifecycle chains**
with `vllm_docker` (`runtime_manager.DOCKER_ENGINE_TYPES`): SSH + Docker on the
resolved host, OpenAI-compatible endpoint, HTTP health probe. It counts toward
`_OPENAI_TYPES`, `_PROBEABLE_RUNTIME_TYPES` and `runtime_protocol() == "openai"`,
Agents therefore bind it like any other OpenAI runtime (openclaude image).

Three deliberate differences:

1. **Health path `/health` instead of `/v1/models`** (default, only if the row
   `healthcheck_path` is left empty). `llama-server` answers 503 there
   `"Loading model"` while loading and 200 only once the model is really
   up — this separates `warming` from `ready` more sharply than `/v1/models`.
2. **Own start verification** `verify_llamacpp_process_started()`: the
   vLLM variant matches on `vllm serve` and never applies here. Deliberately via SSH /
   `docker top` and **not** via HTTP poll — measured on 2026-08-05, `llama-server`
   binds the port only *after* the GGUF download (at 400 MB ~9 s
   connection refused, then 503, then 200). A download takes unbounded time,
   an HTTP poll could not tell "still loading" from "crashed"
   and would wrongly report every slow start as a failure.
3. **Stop/restart only label-scoped** (`stop_llamacpp_containers_by_label`,
   `_labelled_containers`) instead of via `evict_spark_runtime_containers`: the
   eviction additionally clears all `sparkrun_*_solo` and `vllm_node` containers,
   because a vLLM recipe switch needs the whole GPU. llama.cpp is the
   opposite case — small models that are meant to run *next to* the big one.
   reuse of the eviction would silently turn "stop the small helper" into
   killing the vLLM next to it.

**No recipe switch** *(historical — `switch-recipe` was removed in ADR-077; recipe changes run via `POST /hosts/{id}/recipes/{slug}/start`)*: `POST /runtimes/{id}/switch-recipe` remained strictly on
`vllm_docker`. "Recipe" there means a sparkrun recipe, which exists only for vLLM on
the Spark. Changing the model with llama.cpp = a different container or a different
`launch_command`; hot-swapping behind one port would be a later
llama-swap PR. Template (no longer in the seed since 2026-10 — fresh installations
get no example hardware; create via `POST /api/v1/runtimes/db`):
`runtime_type: "llamacpp_docker"`, `endpoint: "http://<box>:8080/v1"`,
`healthcheck_path: "/health"`, `container_name: "mc-llamacpp-<slug>"`,
`launch_command: "docker run -d --rm --name mc-llamacpp-<slug> --label mc.runtime.slug=<slug> -p 8080:8080 ghcr.io/ggml-org/llama.cpp:server-cuda -hf Qwen/Qwen3-8B-GGUF:Q4_K_M --host 0.0.0.0 --port 8080 -c 32768 --jinja"`.
The label `mc.runtime.slug=<slug>` is mandatory: stop, restart and the
start check find the container through it. On a pure CPU box `:server`
instead of `:server-cuda`.

##### `ssh_process` — host engine instead of container (NEW 2026-08-06)

Not every local engine is a container. `ds4-server` (DwarfStar 4, C/CUDA,
by Salvatore Sanfilippo) is run via `start.sh`/`stop.sh` as a **host process**
and reads an *asymmetric* GGUF that vLLM cannot load at all —
that is why the repo brings its own server. `ssh_process` is the
generic answer to that: same OpenAI `/v1` contract, just without Docker.

The handle is `runtimes.process_name` — exactly the role that `container_name`
plays for the Docker types. Without it, MC could start a process but
then neither see nor stop it; the runtime therefore reports `unknown`
instead of `stopped`.

| Observation | State | Why |
|---|---|---|
| Process + HTTP 200 | `ready` | serves requests |
| Process, no HTTP | `warming` | loading weights (110 GiB takes minutes) |
| no process | `stopped` | — |
| SSH broken / `pgrep` exit >1 | `unknown` | "we don't know" is not "nothing is running" |

* **Start** is idempotent (if it is already running, nothing happens) and is checked against the
  process table: `nohup … &` returns exit 0 the moment
  the shell forks — whether the engine survived is not told by that. The same
  class of lie as ADR-059, one level deeper.
* **Stop** takes the engine's script (`stop_command`), otherwise `pkill -x`, and
  then checks that really nothing is running anymore. `pgrep -x`/`pkill -x`
  match exactly on the name — a pattern would hit the `bash -lc` wrapper and
  also hit other people's shells.
* **Auto-recovery stays Docker-only** (`runtime_watcher`): a Docker start is
  checkable against a label that the daemon carries; a process that loads
  110 GiB for an hour could be made worse by a restart on probe timeout
  than before. Manual start remains one click away.

##### Compose stacks without a new runtime type (NEW 2026-08-07)

Some recipes are not a `docker run`, but a pinned
`docker-compose` stack (e.g. DeepSeek V4 Flash via SparkInfer). They get
**no** runtime type of their own: install and launch templates write, next to the
project's `compose.yaml`, a `compose.override.yaml` that gives the serving service
`container_name: mc-<slug>` and the label `mc.runtime.slug=<slug>`.
That way stop, restart, `verify_spark_container_started`, the
exclusivity sweeps and auto-recovery unchanged — they filter on exactly
this label or address exactly this name. The override is rewritten on **every**
launch so that a re-clone does not leave the runtime orphaned;
it is stopped with `docker compose stop` (not `down`), because
`docker stop` sets the manual-stop flag and `restart: unless-stopped` then does not
revive the container.

##### Memory exclusivity (`exclusive_memory`)

A GB10 box holds **one** ~110 GB model. Two do not coexist, and the
failure case is not a clean error, but an OOM minutes after the
start, while the first model keeps serving. `runtime_manager.ensure_exclusive_host()`
therefore stops, before the start of every `exclusive_memory` runtime, **every other**
activated exclusive runtime on the **same** host — Docker types via
`evict_spark_runtime_containers`, `ssh_process` via its stop path. If
stopping, the start is aborted.

This is deliberately **not** `single_instance`: since Phase 24 (HERM-04/D-08) that flag limits
the *agent bindings* of a runtime and locks the switch dialog.
A 110 GB model that no agent may switch to would be the opposite of the
goal. Existing runtimes are untouched: the field defaults to `false`,
and without the flag the hook is a no-op.

##### Memory preparation before the start (NEW 2026-08-08)

Freeing up the box is not enough on a GB10 — it must also be *measurably*
free. vLLM determines the KV cache size at start from MemFree in
CUDA's view, and the following are deducted from it: the page cache (after a ~100 GB download
completely full), `vm.min_free_kbytes` (on the Spark a 5 GiB watermark from July)
and the desktop baseline. None of it is reclaimed; the engine reads
the number, finds too little and dies. This is exactly why DeepSeek V4 Flash failed
until 2026-08-08.

`services/host_memory_prep.py` turns this into five commands that MC itself
runs — via disposable `--privileged` containers, because the SSH user is in
the `docker` group, but `sudo` is not required:

1. **read** the current watermark value and write the handle to Redis,
   *before* anything is changed,
2. lower the watermark to `runtimes.prestart_watermark_kb` (NULL = do not touch
   it at all, the default for every existing row),
3. empty the page cache once,
4. a long-running dropper container (`mc-cache-dropper`) for the loading phase
   start — the coalesce phase refills the cache during loading,
5. after **Ready** both are reverted: dropper removed, watermark set to **exactly the
   value that was found** (never to a hard-coded default).

"Ready" is the watcher probe that sees the engine answer for the first time — not
the return of `docker compose up`, which happens after seconds, while the
measurement takes place minutes later. `start_runtime` only cleans up if the
start never happened in the first place (error or exception). If the backend dies
in the middle of the start, a lowered watermark with no knowledge of the original value would be left
back — that is why the handle lives in Redis (`mc:host-memprep:{host}`) and the
watcher repairs everything older than 30 minutes.

The intervention applies only to `exclusive_memory` on an SSH host with aarch64
(uname probe, cached per host for one day): on an x86 box with dedicated
VRAM, the engine does not measure against host MemFree.

##### Crash-loop detection (NEW 2026-08-08)

A compose stack with `restart: unless-stopped` whose engine dies on every boot
looks **identical** from the outside to a slow cold load: the
endpoint is down both times, and the switch grace (PR5) suppresses every
alarm. Docker knows the difference, so the watcher asks it: `RestartCount`
against the state at the *first* unreachable probe of this outage (a
absolute counter says nothing — a container running for weeks legitimately has
a few restarts). Three restarts in the grace window **or** "Engine core
initialization failed" in the last 200 log lines = loop.

Then the loop is **stopped first** (`docker update --restart=no` +
`docker stop`) and reported afterwards (`runtime.crash_loop_stopped`, severity
`warning`, with the last `ValueError` line as the reason). Merely reporting would mean the
Box would keep booting one engine every few seconds until someone reads the feed.
A long loading phase without restarts is left alone — not even its logs
are read.

##### Engine tuning in the recipe (`local_recipes.env`, NEW 2026-08-08)

The values that make a stack fit on a box belong in the recipe, not in
a hand-written file on the box (there it does not survive a `git clone` and
nobody sees it without SSH). `env` is a flat `{"KEY": "value"}` map that
the compose templates render via the optional placeholder `{env_yaml}` into the
`environment:` block of the **same** `compose.override.yaml` that already carries
`container_name` and the `mc.runtime.slug` label.

Values are **validated instead of escaped**: the file is created via `printf`
inside a shell command, and a quotation mark, a percent sign or
a backslash would otherwise only show up hours later as broken YAML on the box.
An already existing `compose.tuning.yaml` is still loaded —
**before** the override, so that MC's name/label/env win and everything else
is preserved.

##### One-click installation of recipes

`local_recipes.install_template` + `POST /api/v1/local-registry/{slug}/install`
(admin) bring an engine onto the box with one click. The job runs **detached**
on the box (`nohup`, log to a file there) and is tailed by byte offset into a
Redis log that the UI polls cursor-based — an SSH session left open
for hours would be dead at the first network hiccup, and with it half the
110 GiB download. The exit code is carried by an `MC_EXIT:<code>` marker that
the wrapper appends; in-band, this is the only way out of a `nohup` job.

The job runner itself (`services/job_log.JobLog`) was pulled out of `host_bootstrap`
and is used by both — the Redis keys stayed
unchanged. Before the start, `df` is checked against `est_weights_gb` and the result is
**warned about, not blocked**: the size figure is an estimate, and the
operator may know a mount that we cannot see. Idempotency is the job of
`install_template` (clone only if missing, skip existing weights).

Two-box recipes (`topology.nodes >= 2`, addendum to ADR-077 of 2026-10-01): the
install picks the second box (body `worker_host_id`, otherwise `role=worker`
first), writes the recipe's `.env` on the head **before** the job (same
upsert function as the start, may create the folder) and renders the
`install_template` with the address placeholders (`{worker_ssh}` & co.); `df`
runs on both boxes. The install dialog then starts a two-box recipe
via `POST /hosts/{id}/recipes/{slug}/start` (recipe switcher), not via
`POST /runtimes`. Recipes with `drop_page_cache: false` get no page-cache drop at start,
no `mc-cache-dropper` and no lowered
watermark (`services/host_memory_prep`), only the MemAvailable wait.

Credits: `local_recipes.author` / `author_url` appear on every card in the
model browser ("by {author} ↗"). For the shipped recipes, the
migration 0177 backfills them — the seeder is insert-only and would have
never touched rows again. Since 2026-10-18 `sync_builtin_recipes` brings
unchanged `builtin` rows to the catalog state at startup
(fingerprints in `config/local-recipes.shipped.json`, after every
catalog change run `backend/scripts/record_shipped_recipes.py`);
locally changed rows stay (ADR-077, addendum of 2026-10-18).

##### Box wizard — connect a GPU box with one click

`frontend-v2/src/app/runtimes/BoxWizard.tsx` (button "Add box" in
the hosts header) leads in five steps from SSH credentials to the running
Runtime: test connection → basic check/bootstrap → engine+model →
overview → result. It **replaces nothing** — it calls, in order,
`POST /hosts`, `POST /runtimes` and the existing start endpoint. There is deliberately no
separate deploy or lifecycle path.

Three backend building blocks, all in `routers/hosts.py`:

1. **`POST /hosts/probe`** (`services/host_probe.py`) — inventory of the box in
   **one** SSH command: arch/os, GPUs including VRAM, Docker + NVIDIA runtime,
   free space, RAM, `sudo -n`. Read-only. An unreachable box is a
   **200 with `reachable: false`** plus a reason, not a 500 — exactly this state
   is what step 1 must be able to show. The body accepts ad-hoc credentials
   (box has no row yet) or a `host_id`.
2. **`POST /hosts/{id}/bootstrap`** + **`GET /hosts/{id}/bootstrap/log?cursor=N`**
   (`services/host_bootstrap.py`) — idempotently closes exactly three gaps:
   Docker missing, NVIDIA container toolkit missing (only if a GPU is present),
   user not in the docker group. Runs as an asyncio background task,
   progress in Redis (`mc:host:bootstrap:{id}:log` as a list +
   `:status` as a document, both TTL 1h). The poll contract is cursor-based:
   the client sends back what it received and gets only new lines —
   status and lines come from **one** read, so the UI never shows "done"
   shows "done" while the last lines are still missing.
3. **`POST /hosts/launch-command`** (`services/launch_template.py`) — renders
   a registry entry for the `launch_command` (`{port}`/`{model}`/`{slug}`/
   `{container_name}`/`{image}`). Pure function behind an endpoint, so that
   there is exactly **one** renderer; the wizard shows the string and sends
   the same to `POST /runtimes`. `--label mc.runtime.slug=<slug>` is mandatory
   — without the label MC cannot find the container again later.

Hard limits of the bootstrap: **no driver, kernel or reboot actions**
(a missing `nvidia-smi` is only reported), every action is logged **before**
execution, every privileged step runs via `sudo -n` — without
passwordless sudo the run ends with status `needs_sudo` and a
copyable command instead of an invisible password prompt. The
Docker installer is downloaded, **hashed and logged**, then executed —
never `curl | sh`. All remote work goes through
`runtime_manager._ssh_run`; there is no second SSH implementation.

The fit check in step 3 measures against the **probed** inventory (sum of
GPU VRAM, otherwise RAM) and thereby replaces the 121 GB constant of the
model browser. *(Historically: `sparkrun` recipes did not appear in the wizard and
ran via `switch-recipe`. Since ADR-077 they are ordinary catalog rows with a
start command and appear like any other recipe.)*

#### Host-Registry (NEU 2026-07-02, ADR-048)

Since ADR-048, the **hosts** of the LLM runtimes are themselves DB rows: table `hosts` (migration `0133_host_registry`, model `backend/app/models/host.py`) with `kind` = `ssh` | `flask_wol` | `local` plus connection data (`ssh_host`/`ssh_user`/`ssh_key_path`, `control_url`, `wol_mac_address`, `power_managed`). `runtimes.host_id` (FK, nullable, `ondelete=SET NULL`) binds a runtime to its host — this supersedes the old pattern "new box = new runtime_type + copy-paste control code" (ADR-042 remains valid for the `flask_wol` mechanics).

Resolution via `services/host_resolver.py::resolve_host_for_runtime()` — backward-compatibility chain: 1. `runtime.host_id` → host row, 2. legacy field `runtime.host`, 3. `settings.dgx_ssh_host` (today's behavior), 4. `None` (lifecycle ops return a clear error, HTTP-only probes keep running). `runtime_manager` now works only with the resolved `ResolvedHost` (never directly with `settings.dgx_ssh_*`); `get_host_metrics(host)` replaces `get_spark_metrics()`, eviction is host-scoped. Legacy runtime fields (`host`, `control_url`, `wol_mac_address`, `power_managed`) are kept as a **deprecated fallback**. Bootstrap seed in the lifespan (idempotent, analogous to the runtime seed ADR-028) — **fresh install without a GPU host: 0 hosts, 0 errors**, cloud runtimes need no host. API: `routers/hosts.py` (CRUD admin-only, `/hosts/{id}/metrics`, delete guard for bound runtimes) + backward-compat alias `GET /runtimes/spark/metrics` → host slug `dgx-spark`.

**Telemetry history 1h (Stage v2 §6/§7 PR 3, `services/host_metrics_history.py`):** no second collector — every successful `GET /hosts/{id}/metrics` call with `kind` in (`ssh`, `agent`) and `reachable=true` writes one point into the Redis ring `mc:host:{host_id}:metrics:history` (deduplicated to at most 1 point/4s, `LTRIM` to 720 points = 1h @ 5s poll). Read via `GET /hosts/{id}/metrics/history?window=` → `{points, window, sample_seconds}`, empty ring → `points: []`, never 5xx. The optional background sampler from the spec (`HOST_METRICS_HISTORY_SAMPLER`) was deliberately not built: for `kind=ssh` it would be one SSH connection per host every 5s regardless of open browsers — more expensive than the existing frontend poll justifies (see PR description).

#### Power-managed Runtime: PORSCHE (`unsloth_porsche`, NEU 2026-06-24, ADR-042)

PORSCHE is a **Windows box** with a local **unsloth OpenAI server** that **sleeps** when idle. Unlike the DGX (`unsloth`, SSH/tmux, runs continuously) it has its own control plane and a power lifecycle — hence a **separate `runtime_type` instead of extending the DGX branch** (zero DGX regression risk).

- **Control plane:** Flask server on `:5555` (`POST /powershell`, `GET /health`) instead of SSH/tmux. Helpers in `runtime_manager.py`: `_porsche_reachable()` (box awake?) + `_porsche_powershell()` (analogous to `_ssh_run`). Start uses `runtime.launch_command` (PowerShell), stop kills the process on the OpenAI port (frees VRAM). Health via OpenAI `/v1/models`.
- **New runtime fields** (migration 0130, all nullable/default-off → existing runtimes untouched): `control_url` (`:5555` URL), `wol_mac_address`, `power_managed` (bool). Seed in `runtimes.json` as `enabled=false` until real values (port/model/`launch_command`) are set.
- **State mapping** (`get_runtime_state`, field `state` + debug field `container_status`): `:5555` off → `stopped`/`asleep`; `:5555` up, `/v1` ≠ 200 → `stopped`/`booted_no_model`; `/v1/models` = 200 → `ready`/`serving`.
- **On-demand:** WoL only wakes the box (cheap); the model loads only on demand via start (warmup ~1–3 min) — GPU/VRAM/power run only during use, no autostart.
- **Wake flow (the backend cannot send L2 broadcast from Docker):** `POST /api/v1/runtimes/{id}/wake` → `runtime_manager.wake_runtime()` writes a trigger file to `~/.mc/wake-requests/<slug>.request.json` (under the existing `~/.mc` bind mount; shape `{slug, mac, ip, broadcast, requested_at}`). A host-side launchd watcher reads it and calls `~/.claude/skills/wake-porsche/wake_porsche.py`, which sends the magic packet. The endpoint is hard-gated on `power_managed` (400 otherwise, 404 if the runtime is missing). **On the host (round 5 follow-up check L1):** `POST /api/v1/hosts/{id}/wake` → `runtime_manager.wake_host()` takes the same trigger path (shared `_write_wake_request`), gated on `hosts.power_managed` (no runtime row needs the flag), operator/admin; afterwards it forgets the remembered host check (`host_liveness.forget`) and the readiness of the runtimes on the box. **Wake helper missing (PR #976 review, sign of life since round 7 L5):** The watcher (`scripts/porsche-wake-watcher.py`, launchd `com.mc.porsche-wake-watcher`, WatchPaths + every 30 s) updates `~/.mc/wake-requests/watcher.alive` on **every** run (in place via `utime` — a new folder entry would trigger WatchPaths again) and clears away every request immediately. `_write_wake_request` checks two signs: (1) the **sign of life** is missing or older than `WAKE_HELPER_HEARTBEAT_S` (90 s = three missed runs), (2) a `*.request.json` has been waiting longer than `WAKE_HELPER_STALE_S` (120 s, watcher is running but cannot work through the folder). If either applies, nothing new is written, and the answer is `ok:false, helper_down:true, reason: no_heartbeat|heartbeat_stale|request_waiting` with a message; both wake endpoints return 503 with `detail: {message, reason}` (shared in `services/box_wake.py`: `raise_unless_sent` + `forget_box_after_wake`, so the two paths do not drift apart again), card **and** runtime detail say "Not woken: The wake helper on the Mac is not running." instead of "Waking…". Before, the honest 503 depended only on a leftover file — an empty folder showed "Waking…" for 2 min. A still-fresh request for the same box stays unchanged (otherwise its age would be hidden). The watcher does not wake for a request older than 5 min (`MAX_REQUEST_AGE_S`, status `expired`) — an old file does not wake the box on first start. **Stable path:** The plist calls the script from `~/.mc/checkouts/mission-control` (pinned to `main` by `docker/shared/ensure-checkout.sh`), never from a worktree or the working checkout; for installation see `scripts/launchd/README.md`. Since L5, `POST /runtimes/{id}/wake` follows the same rules as the host path: operator/admin, `host_liveness.forget` + readiness of all runtimes on the box. `GET /hosts/{id}/metrics` answers a freshly remembered "asleep" (≤ `AWAKE_TTL_S`) from memory instead of checking for ~3 s every time. The Runtimes page shows every power-managed box without a running model as a sleep card; "Wake" (`WakeBoxButton`) goes to the host, and for "asleep"/"checking" there is no "Start model".
- **Runtime readiness dispatch gate** (`services/runtime_readiness.py`): an agent whose LLM brain sits on a sleeping PORSCHE should not get a task injected into the session. Consulted at both dispatch entry points — `operations.check_dispatch_allowed` (step 3.5, new optional `session` param; all 6 push call sites across 5 files — `task_lifecycle.py` with two — pass it) + `routers/agents.py::agent_poll` (only the fresh inbox claim, recovery/phase_approval untouched). **Applies exclusively to `power_managed`-bound agents:** `runtime_id` NULL, a non-power-managed runtime or kill switch `enable_runtime_readiness_gate=false` → immediate early return, every other agent (24/7 cli-bridge, host, DGX, cloud) runs the unchanged path. Readiness is cached in Redis for ~15 s (no hammering of `:5555`), and **every error fails OPEN** — a gate bug can never leave the fleet stalled. If the box is asleep, the task stays parked (inbox, `dispatched_at` unset) until `ready`. **Since ADR-097 (2026-10-19)** the poll claim (`include_local=True`) also holds for every **local** runtime (`heads.pairs.is_local`) whose models endpoint does not answer (one cached GET, answer < 500 = present) — the task stays in the inbox, the timeline gets a line `task.dispatch_held_runtime_down`; push sites stay ungated for local runtimes. The omp bridge (ACP) sets `in_progress` only at the model's first work (`FirstActivityAck`), not at delivery.
- **Default is manual waking** (auto-wake-on-dispatch deferred as a later opt-in stage).

**omp runtime (NEW 2026-07-01, ADR-045):** Third harness image type next to `mc-claude-agent` (native claude) and `mc-agent-base` (openclaude). Instead of an interactive CLI pane in tmux window 0, `docker/omp-bridge/bridge.py --serve` runs as a persistent poll→omp→lifecycle driver; `omp -p --mode json` is a short-lived subprocess whose structured NDJSON stream is deterministically mapped to `mc ack` / `mc finish` / `mc blocked` (closes the silent-abort gap — every run ends terminally). omp speaks OpenAI completions natively and drives Qwen on the DGX Spark directly (no openclaude shim). Three routing branch points learn `omp` **without a token-routing duplicate**:
- **Image selection** — `compose_renderer.pick_image_for_runtime` → `mc-omp-agent:latest` (`runtime_type == "omp"`, checked before the openclaude allowlist).
- **`.env` tokens** — `internal.build_runtime_env` has an explicit `omp` branch (mirrors `hermes`): `OPENAI_BASE_URL` + `OPENAI_MODEL`, **no** anthropic tokens. The container entrypoint renders omp's native `models.yml` from them (`qwen-spark` provider, `auth: none`).
- **`docker_agent_sync`** — **no new branch**: the non-anthropic slug `omp-qwen` takes the existing OpenAI branch (`OPENAI_BASE_URL`/`OPENAI_MODEL`/`OPENAI_API_KEY`).

Readiness re-anchors on the `OMP_BRIDGE_READY` sentinel (headless omp emits no glyph): `wait_for_agent_healthy(ready_signals=("OMP_BRIDGE_READY",))` scrapes the window-0 pane **on both** switch paths (also cross-image, where `respawn_mode=False` would otherwise only check `docker inspect …==running` → false positive with a crash-looping bridge). Registration: idempotent seed entry `omp-qwen` in `backend/config/runtimes.json` (or `docker/omp-bridge/register-omp-runtime.sh`). All production actions (image build, registration, switch) are GATED.

**omp native TUI rework (NEW 2026-07-04, ADR-049 — replaces the drive model of ADR-045):** So that the Sessions page shows the **real, scrollable native omp CLI** (parity with claude/openclaude) instead of `bridge.py` JSON logs, **window 0 = the native omp TUI** now runs (`launch-omp.sh` → `omp --hook turn-end-hook.mjs --model qwen-spark/<model> --cwd <task-cwd> --approval-mode yolo`), **window 1 = `bridge.py --serve`** (poll driver), **window 2 = recycler** (now tracks TUI **and** bridge). Flow per task (everything verified in-container against real Qwen):
- **Wizard skip:** The entrypoint sets `omp config set startup.setupWizard false` + `setupVersion 1` (a raw-written `config.yml` is not honored by omp) → the TUI boots straight to the chat prompt.
- **Completion via hook, no scraping:** `turn-end-hook.mjs` (`api.on('turn_end', …)`) writes one JSON line per turn into a signal file that the bridge tails. A **non-`toolUse` turn** is terminal: `stop` → completion contract (finish|silent-abort), `error`/`aborted` → error family, `toolUse`/`length` → keep waiting. The reduced `RunOutcome` runs through the **unchanged** `classify()`/`decide_lifecycle()`/`drive_live_run()` (same taxonomy, same ack/finish/blocked + finish→blocked fallback).
- **Task injection via `@file`:** dispatch body → `$OMP_HOME/tasks/task-<id>.md`, injected as an `@/abs/path` mention via `tmux send-keys` (no paste). Sequence: `@path` → `Escape` (close the autocomplete popup, keep the text) → `Enter` (submit → omp `Read`s the file).
- **Per-task isolation:** between tasks `tmux respawn-window -k` on window 0 with the new `--cwd` (isolation + cwd rebind + fresh context in one; `/new` cannot change the cwd).
- **Silent-abort watchdog (non-negotiable):** no terminal turn by the per-task deadline, no-progress idle timeout, **or** TUI child dead → **SIGKILL + relaunch** of the TUI + task → `blocked` (`ABORT_HANG`), never `in_progress`.
- **Readiness anchor shifts** from `OMP_BRIDGE_READY` (now in window 1) to the **TUI chat glyph** (`╭─`/`❯`/`> `) in window 0 — implies a **one-line backend follow-up change** (for `runtime_type=="omp"` pass the default glyphs instead of the sentinel to `wait_for_agent_healthy`; `agent_runtime_switch.py`).

**Switch semantics (phase 15, 2026-04-28):** A runtime switch of a cli-bridge agent runs atomically through `services/agent_runtime_switch.switch_agent_runtime` (ADR-027 extends ADR-018):

1. Validate (runtime exists, enabled, agent is cli-bridge, soft warnings for tools/state mismatch).
2. In-progress block (`current_task_id`) — force toggle in the UI.
3. Redis lock `mc:agent:{id}:runtime-switch` (TTL 120s) against concurrency.
4. On image change (claude ↔ openclaude): `compose_renderer.write_compose_agents()` renders `docker/docker-compose.agents.yml` from the DB state BEFORE the container is touched. Atomic write + `.bak` backup.
5. DB commit `agent.runtime_id` → `sync_docker_agent_files()` (`.env` + `settings.json`) → `restart_docker_agent_container(...)`. Three modes since phase 16 (ADR-028): **`respawn_window_only=True`** for same-image switches — only `tmux respawn-window -k -t {slug}:0`, poll.sh + recycler survive (<5s). **`force_recreate=True`** for cross-image switches (claude ↔ openclaude) — `docker compose up -d --force-recreate <service>` (~30–90s). **Default** — `docker restart -t 5` for an env refresh without an image change.
6. `wait_for_agent_healthy` with mode awareness: `respawn_mode=True` → polls `tmux capture-pane` for ready signals (`╭─` / `❯` / `> ` / `$ `) and dismisses the model picker once with Enter; otherwise → `docker inspect` on container state. On fail: full rollback (DB + files + compose + container) + `agent.runtime_switch_failed` event.
7. On success: Redis publish to `mc:agent:{id}:terminal:remount` (the Sessions page re-mounts the WebSocket automatically) + `agent.runtime_switched` activity event.

UI: dropdown in the Config tab + RuntimeSwitchModal (dry-run preview, image banner, compat warnings, force toggle). The Bound Agents footer on RuntimeCards (`/runtimes`) shows active bindings + BindAgentModal for binding directly without AgentDetailPage. The AgentCard mini grid shows RuntimePill (compact). Validation: only `agent_runtime = cli-bridge` can set `runtime_id`; Boss + Hermes (host, single instance) show a locked badge.

**Migration path:** JSON (`backend/config/runtimes.json`) is now only a seed source. At startup the lifespan hook `_seed_runtimes` seeds all missing entries by slug into the DB (idempotent). UI/API CRUD endpoints: `POST/PATCH/DELETE /api/v1/runtimes/db`.

#### Harness/Provider-Decoupling (NEW 2026-07-05, ADR-056)

Before ADR-056, the **harness** (which CLI binary drives the container — Claude Code / OpenClaude / omp) was implicitly embedded in the bound runtime (`runtime_type`/slug prefix), scattered across three files. Since ADR-056 these are **two independent axes**: `agents.harness` (migration `0143`, nullable — `claude`|`openclaude`|`omp`) and the runtime as a pure provider. `backend/app/services/harness_compat.py` is the central matrix: `runtime_protocol(runtime)` classifies `"anthropic"`|`"openai"`|`None`, `HARNESS_PROTOCOLS` defines the v1 compatibility (`claude`→anthropic, `openclaude`/`omp`→openai), `derive_harness(runtime)` is the legacy fallback for agents with `harness IS NULL` (backfill via migration `0143`). **Image follows harness, not runtime:** `compose_renderer.pick_image_for_harness(harness, runtime)` first looks up `HARNESS_IMAGES[harness]` and falls back to the old `pick_image_for_runtime` coupling only when `harness=None`. `agent_runtime_switch.switch_agent_runtime` has a second switch axis (`new_harness`); incompatible combinations (e.g. `claude` against an OpenAI-protocol runtime) are rejected with `incompat_reason` before any mutation. **Provider key resolution** (`resolve_provider_credentials`, shared source for `/internal/bootstrap` and `.env` render): `agent.secret_id` > `runtimes.api_key_secret_id` (new column, writable via `routers/runtimes.py`). No global fallback any more (amendment 2026-07-05, ADR-056 finding 5) — an earlier global `ollama_api_key` fallback let every OpenAI-protocol runtime, including local keyless vLLM/LM Studio instances, silently inherit the paid cloud key; if neither level resolves, simply no `OPENAI_API_KEY` is set. `GET /runtimes/compat-matrix` delivers `compatible_harnesses`/`incompat_reason` per runtime for the frontend harness selector (RuntimeSwitchModal, add-runtime wizard). **Out of scope (v2):** `claude`×OpenAI and `omp`/`openclaude`×Anthropic need a LiteLLM proxy shim for protocol translation — deliberately parked, no hot swap without restart.

#### Runtime Watcher — model-drift auto-detection (NEW 2026-07-05, ADR-054)

"Engine leads, MC follows": `services/runtime_watcher.py` is a singleton
background loop (same pattern as `intelligence.py` — asyncio task, Redis
lock for multi-worker dedup, `settings.runtime_watcher_enabled` kill-switch,
`settings.runtime_watcher_interval` default 30 s since 2026-10-20, was 90 s) that supersedes **D-22**
(ADR-028's "no periodic background probing" call — see ADR-054 for the
full reversal rationale). Every tick it probes all `enabled` runtimes of a
probeable `runtime_type` (`vllm_docker`, `llamacpp_docker`, `lmstudio`,
`openai_compatible`, `unsloth`) via `GET {endpoint}/v1/models` (reuses the Phase-15
`probe_runtime_model` helper) and writes a live snapshot to Redis
(`mc:runtime-live:{slug}`, TTL 3 ticks but at least 270 s — `reachable`, `served_model`,
`latency_ms`, `last_probe_at`), feeding the `/runtimes` cockpit live-dot
via `GET /api/v1/runtimes/live-status`.

Drift (`served_model != runtime.model_identifier`) is only acted on after
**two consecutive identical probes** (guards against flapping during
engine warm-up); a confirmed drift persists `model_identifier`, invalidates
the resolver cache, emits `runtime.model_changed`, and flags every bound
cli-bridge agent `pending_runtime_sync = true`
(`services/runtime_propagation.py::mark_agents_for_sync`, column added by
Migration `0141`). Unreachable endpoints only update live status;
`runtime.unreachable` fires after 3 consecutive failed probes.

**Stale-model net** (`RuntimeWatcher._sync_stale_agent_models`, ADR-078
follow-up): the row is right, but a bound agent's `agents.model` still
differs. The net flags **only those agents**
(`mark_agents_for_sync(..., only_ids=…)`), at most once per runtime per
`AGENT_MODEL_GUARD_TTL` (600 s). "Stale" and "flagged" use one filter,
`runtime_propagation.is_model_sync_target` (cli-bridge agents, host agents
with a registered adapter, never archived ones). Both rules come from a live
loop (2026-10-20): an archived agent no sync can reach stayed "stale"
forever, and flagging the whole runtime each window restarted a converged
host bridge about every 10.5 minutes, all day. Host agents' `agent.env` is
written only when its bytes change (`services/agent_env_writer.py`), because
a launchd `WatchPaths` job restarts on every write.

**Propagation** (`services/runtime_propagation.py`) runs a sync pass at the
end of every tick: idle flagged agents get `sync_docker_agent_files()` +
a **plain `docker restart`** (re-runs the container entrypoint →
`/internal/bootstrap` → fresh `OPENAI_MODEL`/`OPENAI_BASE_URL`) —
deliberately **not** `respawn_window_only` (ADR-028's same-image fast
path), because a window respawn keeps the stale tmux environment and would
never pick up the new model. Busy agents (`current_task_id` set) stay
flagged and are retried by the *next* watcher tick (≤ 30 s after the task
ends, plus the rest of that tick) rather than via a `task_lifecycle` hook — no new coupling into the
task-completion path. A Redis failure counter trips a circuit breaker after
3 failed sync attempts (`agent.model_sync_failed`, agent left as-is — no
restart-loop); a failed attempt waits at least 90 s for the next one
(`SYNC_RETRY_SPACING`), so the 30 s tick does not burn the three attempts in a minute. Force path for operators who don't want to wait:
`POST /runtimes/db/{slug}/sync-agents`.

#### Runtime Pulse — tok/s heat strip poller (NEW 2026-09-06, Runtimes Stage v2 PR 1)

`services/runtime_pulse.py` is a second singleton loop (same pattern as the
watcher above, `settings.runtime_pulse_interval` default 5s, 0 = off) that
feeds the Stage card's "Heartbeat" heat strip with live tokens/second.
Every tick it walks every **slot runtime** (`runtimes.is_slot=True` with a
bound `host_id` — the fixed box endpoint, e.g. a Duo's Head box), skips any
host the watcher's own liveness cache (`mc:runtime-live:{slug}`) already
marked unreachable (no second probe), and otherwise scrapes
`GET {endpoint-base}/metrics` (Prometheus text; vLLM
`vllm:generation_tokens_total`, SGLang fallback
`sglang:generation_tokens_total` / `gen_throughput`). The delta between two
probes' cumulative counters divided by the elapsed time is tok/s (first
probe after a gap always reports 0, a counter reset clamps to 0 — never a
raise, never negative). Samples land in a capped Redis ring
(`mc:host:{host_id}:pulse`, 180 points) plus a meta doc
(`mc:host:{host_id}:pulse:meta` — `available`/`last_ok`/`engine`).
`GET /api/v1/hosts/{host_id}/pulse` (`routers/hosts.py`) reads both and
never 5xx's; no data is `available: false, points: []`.

#### Switch-Grace + Auto-Recovery (NEW 2026-08-05)

Two operational gaps around the same fact: a Spark recipe switch takes
2.5–8.5 min and a cold first load 10–15 min, during which the engine is
legitimately down.

**Grace.** `services/runtime_grace.py` holds one Redis marker per runtime
(`mc:runtime-switching:{slug}` → `{phase, source, started_at}`, TTL 20 min).
`phase` is `evicting|launching|loading`, `source` is
`switch_recipe|manual_start|auto_recovery`. *(`sparkrun_manager.switch_recipe` is gone
since ADR-077; the `switch_recipe` source label remains for compatibility.)*
It used to set the marker **before** the eviction and clear it on every abort path;
`runtime_manager.start_runtime`/`restart_runtime` set it for
`DOCKER_ENGINE_TYPES` and clear it when the call itself fails. A marked
runtime is written to the live snapshot as `status: "switching"` + `phase`
**without** incrementing the failure counter or emitting
`runtime.unreachable` — that combination is what produced a notification
storm on every planned switch. The watcher is the single place a successful
switch ends: the first probe that sees the engine serve clears the marker.
The TTL is the safety net for a backend that dies mid-switch; once it
expires, alerting behaves exactly as before. `/runtimes` renders a
"switching model / loading" chip instead of the red unreachable line.

**Auto-Recovery.** `runtime_autostart` (ADR-057) only covers "start on host
boot" — after a hard box crash the Spark comes back with no container and
nothing starts it. The watcher now makes exactly ONE start attempt when all
of these hold: confirmed outage (fail counter at `UNREACHABLE_EVENT_THRESHOLD`),
no grace marker, runtime `enabled` and of a docker engine type, resolved host
`kind == "ssh"`, the box answers a trivial SSH command (box up, container
gone — not a box that is simply off), and a `SET nx ex 900` cooldown claim
succeeds (that claim is also the multi-worker race guard). Events:
`runtime.auto_recovery_started`/`_succeeded` (info),
`_failed`/`_given_up` (**warning** → operator notification). The attempt
counter (`mc:runtime-recovery:failures:{slug}`, TTL 6h) is incremented
*before* the attempt and cleared by the next probe that actually sees the
engine serve, so a start that returns ok but never produces a serving engine
still counts; after 2 consecutive attempts the watcher gives up until an
operator intervenes. Kill switch: `settings.runtime_auto_recovery_enabled`
(`RUNTIME_AUTO_RECOVERY_ENABLED=false`) disables recovery only — grace stays
active either way. Everything is best-effort: with Redis down there is no
grace and no recovery, and the watcher behaves exactly as it did before.

**omp** provider was renamed `qwen-spark` → `mc-openai` and its hardcoded
Spark model defaults removed from the seeds (`runtimes.json`,
`register-omp-runtime.sh` now ship `model_identifier: null`) — the first
probe fills it in, closing the last "MC leads" hole in the omp boot path.

**Runtime-Switch-Progress (NEW, ADR-054):** `RuntimeSwitchModal` polls
`GET /api/v1/agents/{id}/runtime-switch-progress` (published by
`agent_runtime_switch.publish_switch_progress`) for an explicit stepper —
`rendering → restarting → waiting_healthy → done | rolled_back` — instead
of a fire-and-forget confirm dialog.

#### CLI Tool Updates — Manifest + Host-Bridge-Build + Rolling Recreate (NEW 2026-07-05, ADR-058)

The three agent CLI tools (`openclaude`, `claude`, `omp`) used to be
pinned inconsistently in the Dockerfiles (`openclaude` as a literal, `claude`
unpinned/`latest`, only `omp` already versioned via `ARG`+sha256). An
update required a Dockerfile edit + a manual rebuild + a manual recreate.
Since ADR-058, `docker/cli-versions.json` is the **single source of truth**
for target versions (+ `omp` sha256): `scripts/build-agent-images.sh` reads
them for the build args, every image additionally carries the OCI labels
`mc.cli.name`/`mc.cli.version`/`mc.image.built-at` for the actual state
(`docker image inspect`, no separate tracking).

`services/cli_update_check.py` runs as a singleton loop (pattern like
`runtime_watcher.py`, `settings.cli_update_check_interval` default 6h,
`0` = off) and caches `{installed, target, latest, update_available}` per tool
in Redis (`mc:cli:versions`) — sources are the npm registry
(`openclaude`/`claude`) and GitHub Releases (`omp`, `can1357/oh-my-pi`).
`target=None` deliberately does not count as an update signal, and a finding only triggers
the deduplicated event `cli.update_available` — no auto-update.

**The build runs on the host, never in the backend container** — the
Docker socket proxy has `BUILD: 0` (ADR-047). `scripts/cli-bridge.py`
(the same bridge through which plugin installs also run, port 18792) gets
`POST /agent-images/build` for this (background subprocess, log file, 409 on
a running build), `GET /agent-images/build/status` (polling) and
`POST /agent-images/omp-sha256` (TOFU digest, in case the GitHub release provides no
asset digest).

`services/cli_update_runner.py` orchestrates the click flow behind a
Redis lock (`mc:cli:update-lock`, TTL 1800s): bump manifest → bridge build
trigger + poll progress to `mc:cli:update-progress` → on
build failure manifest rollback (old image tag stays untouched, event
`cli.update_failed`) → on success rolling recreate of the affected
harness agents (`agents.harness`, ADR-056): idle ones get `force_recreate` immediately,
busy ones → `agents.pending_recreate = true` (Migration `0146`,
`services/runtime_propagation.mark_agents_for_recreate`/
`recreate_pending_agents`, runs in the same watcher tick after
`sync_pending_agents` — the same ADR-054 propagation mechanism, but
`force_recreate` instead of `docker restart`, because the image has changed).
Circuit breaker after 3 failed attempts like ADR-054. Success emits
`cli.updated`; the manifest change deliberately stays uncommitted in the repo —
committing is up to the user.

API `routers/cli_tools.py` under `/api/v1/cli-tools`: `GET ""` (list,
`require_user`), `POST /check`, `GET /update-status` (polling), `POST
/{tool}/update` (202, `operator` role only, 409 on a running update).
Frontend: new section "CLI Tools" on `/runtimes`
(`CliToolsSection.tsx`) — actual/latest/update badge per tool, confirmation dialog,
progress display (phases: manifest → build (log tail) → recreate).
**Not in v1:** GHCR publish of the agent images, auto-update policy,
changelog display in the dialog.

#### Sparkrun Recipe-Switching — Solo-Capability-Guard (2026-07-06, ADR-059 — **superseded by ADR-077**)

> **Status 2026-09-02:** `sparkrun_manager.list_recipes`/`switch_recipe`, `solo_capable`,
> The TP override and `SparkRecipeSwitcher` are removed (ADR-077). What remains: the
> post-launch process check `verify_spark_vllm_process_started` in `start_runtime`.
> The rest of this section is history.

The DGX Spark has **1 GPU**. `sparkrun` (the recipe CLI that controls vLLM containers on
the Spark) sometimes offers several registry variants for the same model
— an `@official` variant with `tp=1`/`nodes=1` (solo-capable) and
`@eugr`/`@community` variants with `tp=2`/`tp=4` + `vllm-ray` backend for
Multi-GPU-Cluster. `services/sparkrun_manager.list_recipes()` previously parsed
only `name`/`model`/`registry` from `sparkrun list` and **discarded the TP/nodes
columns** — exactly the signal that distinguishes solo recipes from cluster recipes.
`build_launch_command()` never set `--tensor-parallel` (`--solo` only controls
the Ray node bootstrap, not the tp value) — a recipe switch to a
tp=2 variant failed silently on the 1-GPU host ("engine unreachable").

**Fix:** `list_recipes()` parses `tp`/`nodes` (columns 2/3, `-` → `None`) and
computes `solo_capable` against the **actual** GPU count of the target host
(`get_host_gpu_count()`, `nvidia-smi -L | wc -l`, host-scoped via the ADR-048
`ResolvedHost` chain, fallback `1` on SSH error — never hardcoded).
`switch_recipe()` consults this BEFORE every evict:

- **`nodes > 1`** → switch aborted (activity event
  `runtime.recipe_switch_rejected`) **before** the currently running container
  is evicted — a multi-node recipe can never succeed on this single-host deployment,
  so an unwinnable switch must not kill the healthy model first.
- **`tp > host_gpu_count`, `nodes <= 1`** → `build_launch_command(...,
  tp_override=host_gpu_count)` injects `--tensor-parallel <N>` and the
  switch continues (best-effort — whether the model fits with less VRAM/GPU
  is decided by vLLM itself, see below).
- Recipe unknown (not in `sparkrun list`) or the guard itself not
  reachable (SSH error) → the switch continues without the guard instead of
  blocking on missing information.

**Second fix (same incident):** `runtime_manager.start_runtime()` previously only checked
whether a container with the `mc.runtime.slug` label appears
(`verify_spark_container_started`) — not whether vLLM is actually running inside it.
Some launches (sparkrun solo wrapper, manual containers) keep PID1 as
`sleep infinity`, while vLLM runs as a separate, out-of-band started process
— which can die (wrong tp, OOM, crash) while the container
"running". New second check `verify_spark_vllm_process_started`
polls `docker top` for a real `vllm serve` process (same scan as
`_container_runs_vllm_server` for discovery) before `start_runtime` reports
success — closes exactly the silent-failure gap from the incident (sparkrun
reports `exit 0` fire-and-forget, nothing is actually served).

Frontend: `SparkRecipeSwitcher` shows `tp`/`nodes` as a badge and disables
non-solo-capable recipes (tooltip + hint text) instead of leaving them equally
clickable.

Verified as a side finding (no code fix needed): the agent restart
propagation path (`services/runtime_propagation.py` → `docker_agent_sync.
restart_docker_agent_container`) can structurally never hit a sparkrun model
container — the container name comes exclusively from the agent slug
(`mc-agent-<slug>`), never from a runtime/model identifier. An
assertion + regression test (`test_agent_restart_never_targets_runtime_
container.py`) pin this down as a tripwire. The `docker restart` that reset the sparkrun container
during the incident instead came from the manual
restart button (`runtime_manager.restart_runtime()`, `/runtimes/{id}/restart`)
— expected behavior for a deliberate restart click, but a hint
that a restart on a sparkrun solo container kills the injected vLLM
process without restarting it (v2 candidate, not part of this fix).

---

### 7. Vertical Modules + Content Building Blocks (NEW 2026-07-11, ADR-044/069)

#### Vertical Architecture (ADR-044)

`backend/app/verticals/` is the strippable feature package. pkgutil discovery
(`register_all()` in the lifespan) loads all verticals; an installation without the
directory boots unchanged. Coupling only via the **hook registry** in
`backend/app/verticals/hooks.py` (core, never stripped) — the core never imports verticals.

**Available verticals:**

| Vertical | Path | Flag in `verticals.ts` | Purpose |
|---|---|---|---|
| `bench_studio` | `backend/app/verticals/bench_studio/` | `benchStudio` (default on) | LLM capability demos as video on X |

**Hook-Registries (`verticals/hooks.py`):**

| Registry | Called from | Use |
|---|---|---|
| `background_loops` | `main.py::lifespan()` via `start_background_loops()` / `stop_background_loops()` | Long-running loops of a vertical in the API process (not in the worker): started once at startup, cancelled at shutdown. Factory without arguments → coroutine until `cancel`; the loop catches errors itself, a throwing factory is logged and skipped (bench_studio: orphan sweep every 60 s, W0.8) |
| `task_done_hooks` | `routers/tasks.py`, `routers/agent_task_status.py` | Callback when an agent task becomes `done` (bench_studio: collect artifact) |
| `tools_md_sections` | Template renderer | Additional TOOLS.md sections for agents |
| `x_post_resolved_hooks` (NEW) | `routers/approvals.py::_handle_x_post_resolution()` | Callback on approve/reject of an `x_post` approval (bench_studio: challenge → `published`) |
| `completion_callback_skip_hooks` | `services/task_lifecycle.py::_notify_lead_on_completion()` | The vertical handles the follow-up work of its own tasks itself → no completion callback to the board lead (bench_studio: bench tasks no longer wake the lead, W0.11). A throwing hook = callback as before |

#### Core Building Blocks for Publishing (ADR-065, ADR-070)

| Building block | File | Description |
|---|---|---|
| Text-Post | `services/x_publisher.post_text()` | Tweepy OAuth 1.0a, 4 system secrets, rate-limit/duplicate classification |
| Media-Post | `services/x_publisher.post_media()` | Tweepy media upload, `media_paths[]`, tweet with `media_ids` |
| Draft-API | `routers/x_posts.py` | `POST /api/v1/agent/x-posts` (Scope `content:submit`), idempotency guard |
| Approve/post hook | `routers/approvals.py` | `_handle_x_post_resolution()` on `action_type="x_post"` |

#### mc-playwright — Record + Compose (NEW 2026-07-11, ADR-070)

`docker/mc-playwright/` (Playwright headless service, profile `browser`) gets two
new endpoints for the Benchmark Studio workflow:

- `POST /record` — renders a local HTML file or URL headless (Playwright), records
  a video (webm); returns `video_path`.
- `POST /compose` — takes N video paths + labels, composes a grid video via ffmpeg
  with captions.

**Volume change:** `mc_shared_deliverables` from `ro` to `rw` in `docker-compose.yml`
— the bench orchestrator writes `/shared-deliverables/bench-<id>/<label>/index.html`,
mc-playwright reads and writes in the same volume (precedent: mcp-screenshots ro→rw).

**Browser (since 2026-10-22):** Playwright 1.64 / Chrome for Testing 156, always started via
`_launch_chromium` (`channel="chromium"`, new headless mode) so the managed eMudhra distrust
policy applies; the driver runs on a pinned patched Node, not Playwright's bundled one.

#### bench_studio Vertical (NEW 2026-07-11, ADR-070)

Orchestrates the complete Benchmark Studio chain.

**Backend:** `backend/app/verticals/bench_studio/`
- `orchestrator.py` — state machine + two generation paths (Spark direct vs.
  fleet dispatch), writes status + errors to the DB at every step
- `drafts.py` — draft idempotency (409 guard), pipeline reuse, edited-text-wins
- `routers.py` — `/api/v1/bench/*` (5 endpoints, operator JWT)

**DB tables (core, migration 0153):**
- `bench_challenges` — one run; status `generating → rendering → composing → review →
  drafted → published | failed`; `prompt_text` frozen copy (template is editable)
- `bench_entries` — one model in the run; `task_id` `ondelete=SET NULL` (mc-task-delete-guard);
  `metrics` JSON (`duration_ms`, `tokens_in`, `tokens_out`, `tok_per_s` for Spark)

**Frontend:** `frontend-v2/src/verticals/bench_studio/`
- Studio page `/bench` (tab *Challenges* + tab *Prompt Library*)
- 5-s polling for challenge progress, DraftDialog with character counter, metrics toggle

**Prompt Library (core, migration 0152):**
- Table `prompt_templates` (`id`/`title`/`body`/`tags`/`created_at`/`updated_at`)
- Generic — not tied to challenges; CRUD under `/api/v1/prompt-templates`

---

### 8. Extension points and building blocks (new 2026-12-04, ADR-107)

An **extension point** is a fixed, named place where entries register, e.g.
`chat.panel` or `nav.page`. A **building block** is a named set of entries in
one or more extension points; built-in features are building blocks too.

- **Rule:** one registry per extension point. Consumers read only through the
  registry (`all()` / `get()`), never through a second list or a `switch`
  over ids; built-in entries register through the same `register()` a later
  source would use.
- **Frontend:** registries live in `frontend-v2/src/extensionPoints/` (from
  stage 1 on, PR by PR), each listed in `extensionPoints/index.ts`. Declared
  exception: `settings.section` stays the data list in
  `components/settings/sections.ts`.
- **Backend:** the hook lists in `backend/app/verticals/hooks.py` (§7) and the
  existing registries (`config_checks.register`, `HOST_ADAPTERS`,
  `chat_adapter`, recipes) are extension points already.
- **Catalog and status:** [`docs/extension-points.md`](extension-points.md),
  generated from `docs/extension-points.json` (guard
  `backend/tests/test_extension_points_catalog.py`). Foreign extensions
  (stage 2) follow ADR-112: only rows with `open_to_extensions: true` accept
  them; known extensions are listed in `docs/extensions-known.json`.

---

## Core flows

### Task lifecycle

```
inbox → in_progress → review → done
  ↓         ↓            ↓       ↓
blocked  failed      (re-open: → in_progress)
  ↓
failed (re-open: → inbox)
```

**Automatically set fields:**
- `started_at` on → `in_progress`
- `completed_at` on → `done`
- `dispatched_at` when `chat_send()` succeeds OR on the first `/agent/me/poll` (task stays `inbox`)
- `ack_at` when the agent PATCHes `status: in_progress` (= ACK handshake)

**Poll-vs-PATCH split (Plan 26-02, HERM-10/F1+F3):** The endpoint `GET /agent/me/poll`
only delivers the prompt + sets `dispatched_at` (status stays `inbox`, `ack_at` stays
NULL). Status only flips through the explicit agent PATCH `status:in_progress` — there
`started_at` AND `ack_at` are set together. This guarantees `dispatched_at < ack_at`
with a measurable gap (no shared `now` literal anymore).

**On MC Dev Board**: tasks must pass through `review` before they can become `done`. `failed` can only be re-opened to `inbox`.

### Dispatch flow (Docker V2 active)

1. **Task Creation** — `POST /boards/{id}/tasks` or planner phase instantiation
2. **Auto-Dispatch** — `dispatch.auto_dispatch_task()`:
   - `find_dispatch_target()` chooses by priority: explicitly assigned → orchestrator → board lead → first online agent
   - `_load_dispatch_context()` loads in parallel (asyncio.gather): board memory, agent lessons, intelligence, project context, git info
   - `_build_dispatch_message()` produces a structured message with task details + curl callbacks + project context + ACK instruction
   - `rpc.chat_send()` (board lead, main session) or `rpc.chat_send_isolated()` (worker, own task session)
   - `dispatched_at = now()`, task stays **inbox**
3. **Agent ACK** — Agent sends `PATCH /agent/boards/{board_id}/tasks/{task_id}` with `{"status": "in_progress"}`
   - Backend validates scopes + board rules + `dispatch_attempt_id` header
   - Sets `started_at`, `ack_at`
   - Emit `task.ack_received`
4. **Work** — Agent posts progress comments (`comment_type: progress/evidence/next`)
   - Task Runner (60s): ACK timeout > 10min → approval to the operator (not auto-reassign!)
   - Stale progress > 60min → Discord warning, after 3x → circuit breaker
   - **Silent-abort auto-block (ADR-046, cli-bridge v1):** acked task, but the agent goes silent (`last_task_activity_at` stale > `stuck_block_minutes`, default 25min/45min-slow) while the wrapper is alive (`last_seen_at` fresh) → tick 1 nudge, tick 2+ → `blocked` via `apply_terminal_unassign` + `blocker_decision` approval (Telegram). cli-bridge only (host/manual hard-skip, Prime Directive). `task_runner._check_stuck_in_progress`
   - Auto-promote: last comment `comment_type: resolution` → task automatically to `review`
5. **Review** — subtask → `done`, root task → `review`
   - For a git project: `GitService.create_pr()` (squash-merge)
   - Reviewer (Rex) gets an isolated review session
   - On rejection: `review` → `in_progress` (context stays), on approval: `review` → `done` + PR merge
6. **Phase completion** (watchdog 30s): all subtasks `done` → parent auto `review`
7. **Callback** — `callback_agent_id` gets a done notification (fallback: board lead)

### Agent Docker task loop

```
poll.sh (Window 1)
  ↓ HTTP GET /api/v1/agent/me/next-task (every 5s)
  ↓ Task JSON with prompt
  ↓ tmux load-buffer /tmp/prompt.txt
  ↓ tmux paste-buffer -t {agent}:0
  ↓ tmux send-keys Enter
    ↓ openclaude in window 0 processes
    ↓ Output via PTY → docker exec → WebSocket → Browser
  ← poll.sh checks output stability (6×5s unchanged = done)
  ← Heartbeat POST /api/v1/agent/me/heartbeat (every 30s)
```

### Sessions chat flow (NEW 2026-08-16, ADR-073)

Codex/Claude-Code-Web-style chat view on `/sessions` as a **second, independent
surface on top of the unchanged interactive CLI** — the tmux TUI keeps running exactly as
before, the chat reads/writes alongside it.

```
tmux (unchanged)           Backend
claude-TUI ──JSONL live──▶  transcript_chat.ChatTailerManager (1s-Poll, refcounted)
     ▲                        → parse → Redis mc:agent:{id}:chat → SSE /chat/stream
     │ send-keys              → pane_state probe (~2s) → state events
     └── docker exec /      GET  /agents/{id}/chat/history   (parse file from the start)
         host-pty-bridge ◀──POST /agents/{id}/chat/input     (text, separate Enter frame)
                             POST /agents/{id}/chat/keys      (Escape/digits/Enter)
                             POST /agents/{id}/chat/effort    (low|medium|high, 204;
                                                               409 input_not_supported for
                                                               host agents, 409 agent_busy
                                                               mid-turn/open prompt,
                                                               409 effort_switch_failed if
                                                               not verifiable)
                             GET  /agents/{id}/chat/diff      (git diff in the agent workspace)
```

- **Transcript source:** Claude Code writes every session live as JSONL to
  `$CLAUDE_CONFIG_DIR/projects/<encoded-cwd>/<sessionId>.jsonl` — for Docker agents
  under the `~/.mc/agents/{slug}/claude-config/…` that is mounted anyway, for Boss under
  its personal `~/.claude/projects/…` (opt-in ro mount). `transcript_chat.py`
  parses these lines into normalized events (`message`/`tool`/`thinking`/`command`/
  `usage`/`state`/`session_changed`), merges `tool_use`+`tool_result` via the
  `toolu_*` ID and deduplicates on the top-level `uuid` — the same rule that
  `token_harvester.py` already uses for cost attribution.
- **`ChatTailerManager`** (one asyncio task per agent, refcounted across all open
  browser tabs) seeds its read offset synchronously on `acquire()` to the current
  file size (not 0) and afterwards reads only new bytes, binary + offset-based — otherwise
  a first connect would replay the entire transcript again as "live" events.
- **Boss privacy filter (fail-closed):** Boss' `~/.claude` is shared with the operator's private
  sessions. `transcript_allowed()` always lets cli-bridge agents (own isolated
  container workspaces) through, but gates Boss hard on the
`token_harvester._should_attribute_boss_path` heuristic (MC workspace CWD or
  `task/` branch) — every read error falls back to **denied**.
- **Input** (`services/agent_chat_input.py`) runs over the same channels as the
  existing live terminal: Docker agents via `docker exec … tmux send-keys`,
  Boss via a short-lived connection to the host pty bridge. Text and the submitting `Enter`
  **always go out as separate frames** (Docker: two `docker exec` calls;
  Boss WS: two frames with a 150 ms pause) — merged into one frame, the
  Claude TUI reads it as a paste and swallows the Enter (found live: the message sat
  sat unsent in the input box for hours).
- **Attachments** (`services/reference_ingest.py`, ADR-074): images and files
  reach the CLI without a new protocol — the upload lands as
  **Agenten-Referenz** unter
  **agent reference** under
  **absolute path** is appended to the message as its own line `[Attachment: /path]`;
  the CLI reads the file itself. It is the same storage as in the
  Slack file ingest — the ownership kind `reference_files.agent_id` exists precisely
  for that, and it cleans up when the agent is deleted. The folder is mounted into every container
  under the *same* absolute path, host agents read it directly —
  so a path is valid everywhere, without per-agent translation. The history recovers
  the tiles from the text (`frontend-v2/…/chat/attachments.ts`), so that
  the transcript remains the only source. **No MIME allowlist and no
  20-file cap** for this one caller (`allowed_mimes=None`,
  `max_files=None`; deliberate, ADR-074) — references upload and Slack ingest
  keep both. In exchange, `fs_service.read_stream` **always** delivers active content
  (HTML/SVG/XML/JS) repo-wide as a download, never inline.
- **Pane-state probe** (`services/pane_state.py`, every ~2 ticks piggybacked on the tailer)
  delivers via a `tmux capture-pane` heuristic what the transcript does not
  contain: permission prompts, model picker, ready/working/idle. No match →
  `unknown`, never a guessed answer — approvals stay in the CLI.
- **Statusline state as context truth:** `docker/shared/statusline-mc.sh`
  (claude-harness agents) mirrors Claude Code's own context-window bookkeeping to
  `<claude-config>/statusline-state/<session_id>.json`; `read_statusline_state()` prefers
  this CLI-own number (source `"cli"`) ahead of the static `resolve_context_window()`
  model→size estimate (source `"estimate"`) — the context meter in the composer
  thus shows the real CLI truth as soon as a turn has run.
- **Recycler coupling:** The agent recycler kills idle Claude sessions by
  `~/.claude/last-task.marker` age. Chat activity was originally invisible to it
  (running chat conversations were recycled mid-conversation) — `send_text()`
  therefore touches the marker on every chat input.
- **Diff panel:** `GET /agents/{id}/chat/diff?scope=worktree|last-commit` runs
  `git diff`/`git show` in the agent workspace and returns the same `CommitDiff` shape that
  `GitDiffView` already knows from the git workflow (above) — read-only (writing: see actions below).
  Which repo: `workspace_diff.choose_repo` — running task → folder of the chat session
  (`TranscriptAdapter.session_cwd`, per harness from its own transcript; upward to
  the workspace boundary) → only if the session knows no folder at all: the agent workspace
  itself. **Never guessed:** nothing is searched below a folder; if the chat folder
  is not a repo, the endpoint answers 404 `no_workspace` and the panel says so honestly.
  The response carries `source{kind,repo,branch,path,ahead,behind}`, `scope` and
  `committed_at` (ISO) — codes instead of sentences; the panel uses them to name repo, branch, state
  relative to upstream and reason, and reloads at the end of every turn. "Working state" also shows new,
  untracked files (without symlink targets); MC's own helper files
  (`workspace_diff.MC_HELPER_FILES`, e.g. `.mc-expected-remote`) never appear and
  have also been in the checkout's `info/exclude` since 2026-10-12.
  Before 2026-10-04 the most recently updated task row always won; until 2026-10-12 a
  third level ("recently used") guessed — a chat in `/workspace` (not a repo) then saw
  a foreign, old benchmark worktree.
- **Panel "Changes" / tab "This chat" (default):** `GET /agents/{id}/chat/changes`
  folds the diffs per tool call from the transcript (P1, `chat_diff.py`) per file
  merges per file (`chat_changes.aggregate_changes`: +/−, number of edits, newest first,
  combined diff; failed calls and MC helper files do not count) — for every
  harness and without git. The response carries `repo` (the same `source` block as above, or
  `null`); only with a repo does the panel show the tabs "Working state"/"Last commit".
- **Panel "Changes" / actions (part 3, operator decision 2026-10-12):** three writing
  actions, each behind exactly one confirmation (sheet; the server requires `confirm: true`,
  only `require_user`, so never an agent token), each as an activity event with `actor:
  "operator"` — refusals included (`chat.action_refused`).
  Executed in the backend on the same host path the panel reads (no second channel).
  Logic: `services/chat_actions.py`, endpoints in `routers/agent_chat.py`.
  - `POST /chat/revert {path}` — a file that THIS chat changed, back to the
    state before the chat. The source is the transcript itself (`chat_diff.capture_texts`: raw
    before/after texts, only in this context, never in a chat frame): backwards from the
    file on disk — a whole-file edit must match exactly, a snippet edit must still be
    there, otherwise `changed_externally` (never overwrite). File created by the chat → deleted.
    In a repo: if the origin is exactly the last commit → `git checkout HEAD -- <file>`.
    Only inside the chat folder (or the repo of a running task), resolved without a `..`/
    symlink escape; never `.git/`. Repeat → `already` (via the activity event).
  - `GET /chat/commit/draft` + `POST /chat/commit {message}` — commit everything open
    (MC helper files excluded), message proposed deterministically and editable,
    hooks run (never `--no-verify`); not on the default branch of a repo with a remote.
  - `GET /chat/pr/draft` + `POST /chat/pr {title}` — normal push of the branch and PR via
    `GitService.push_branch`/`create_pr` (the same path as the task flow); never `--force`,
    never `main`/`master`/default branch; an open PR of the branch is returned instead of
    a second one. `GET /chat/changes` carries `actions{commit,pr}` with a repo (ok + reason), so that
    the panel only shows buttons that can run. Classification per ADR-089: triggered by the
    operator, their tap is the approval; there is no dedicated PR gate yet.
- **Adapter contract:** the four building blocks (session resolution + parser, tailer,
  input channel, pane probe) are deliberately kept swappable per CLI (pattern like
  `HOST_ADAPTERS`/ADR-064 and the turn-signal contract/ADR-071) — v1 only delivers
  Claude Code adapter (8 Docker agents + Boss), Hermes/Jarvis/Sparky honestly show
  "no transcript available" instead of a faked chat. Onboarding guide:
  `~/.claude/skills/mc-chat-cli-adapter/SKILL.md`.
- **Auth:** all endpoints go through `require_user` (user JWT), no agent scopes —
  the chat input is operator input, equivalent to the existing terminal WS.

### Knowledge base scoping

A `board_memory` table stores three scopes via `board_id`/`agent_id` null checks:
- **board_id set, agent_id null** → Board Memory (all board agents see it)
- **board_id set, agent_id set** → agent-private knowledge
- **both null** → Global Knowledge (team-wide)

Memory types: `knowledge | decision | lesson | reference | journal | concept | weekly_review | insight | research`.

### 3-layer memory system (Qdrant, since 2026-04-11)

Every memory entry is automatically indexed into one of 3 Qdrant collections:

| Layer | Collection | Memory types | Purpose |
|---|---|---|---|
| **Semantic** | `memory_semantic` | knowledge, decision, concept, reference, research | Reusable knowledge, team-wide |
| **Agent** | `memory_agent` | lesson (with agent_id) | Agent-private lessons, learnable |
| **Episodic** | `memory_episodic` | journal, weekly_review, insight | Time-bound events, recency boost |

**Embedding:** nomic-embed-text-v1.5 (768-dim) via Spark/LM Studio at 192.0.2.10:1234.

**Dispatch context:** Every task dispatch brings along the top 3 semantic + top 3 agent hits via Qdrant query (score threshold 0.3). Verified with score 0.85.

**Reflection pipeline (closed loop):**
1. Agent writes `comment_type: reflection` with 4 required fields (what was done / what works / what is unclear / lesson)
2. `enforce_reflection=True` blocks the status transition without a reflection (min. 80 characters)
3. A lesson from reflection is extracted as `BoardMemory(memory_type=lesson, agent_id=...)`
4. Auto-index into the Qdrant agent layer → the next dispatch brings the lesson along

**Recency boost (episodic):** 30-day linear decay, max 25% score boost. Events < 1 day get the full boost.

**Fail-soft:** If Spark/Qdrant is down → the memory is still saved in the DB, backfill script can be run afterwards. Frontend shows a "keyword fallback" badge.

**Frontend `/memory`:** 3-layer tabs (Episodic Timeline / Semantic Card Grid / Agent Lesson Matrix) + scope dropdown (Global/Board/Agent) + MemoryQueryBar (vector search across all 3 layers).

### Boss autonomy (since 2026-04-11)

Boss (Henry) is the central orchestrator with a new SOUL:
- **Memory first:** Before every decision run a semantic memory query, then act
- **Callback wait:** For delegated tasks, post a `waiting_on_callback` comment, do not keep working until the watchdog reactivates
- **Spawn approval:** New Docker agents only with the operator's approval (via the question function)
- **Reflection duty:** Before task completion a 4-field reflection, min. 80 characters
- **Plugin self-service:** Boss can set `PATCH /agents/{id}/plugins` for itself and workers

**Planner removed** (phase 6 + D): `planner.py` router, `planner_mode` DB field (migration 0071), delegation guards, dispatch gating — all ripped out. Henry takes over planning directly.

### Multi-agent consensus helper (since 2026-04-12)

`POST /api/v1/agent/consensus` — Boss dispatches the same question to N agents (2-6), waits in parallel:
1. Root task as a container (`task_type: consensus`, `status: in_progress`)
2. N subtasks (`task_type: consensus_subtask`, one per agent, auto-dispatch)
3. Watchdog detects phase completion → parent → review
4. `GET /api/v1/agent/consensus/{id}` returns status (pending/partial/complete) + all answers

### Git workflow for coder agents

1. Planner finalizes plan → `GitService.create_repo()` (private GitHub) → `github_repo_url` in `Project`
2. Dispatch: `GitService.ensure_workspace()` (clone) + `create_task_branch()` (`task/{slug}`)
3. Agent status `review` → `GitService.create_pr()` (squash-merge PR to main)
4. Reviewer status `done` → `GitService.merge_pr()` (squash-merge + branch delete)

Ad-hoc tasks without a project use a `<GITHUB_OWNER>/mc-workspace` shared repo.

### Install flow (Phase 1)

```
Agent/Boss (curl POST /api/v1/agent/install-requests)
  → Allowlist check + scope check + already-installed check + duplicate check
  → Approval(action_type=install_skill|..., status=pending, expires_at=now+7d)
  → SSE: approvals_events fires
  → Operator sees InstallRequestCard in Inbox
  → Operator clicks Approve/Reject → POST /api/v1/approvals/{id}
  → approvals.py resolve_approval() hook triggers InstallExecutor.execute()
  → Executor: update Agent.cli_skills/cli_plugins → service-layer install
    → on success: write install_log(result=success) + sync-config (Redis lock)
    → on failure: rollback cli_skills/cli_plugins → write install_log(result=rolled_back)
  → Agent picks up change on next sync or restart
```

See ADR-015.

### MCP sync flow (Phase 2)

```
Admin sets Agent.mcp_servers (frontend matrix or PATCH /agents/{id}/mcp-servers)
  → sync_agent_mcp_to_disk(agent)
  → reads ~/.openclaw/mcp-servers/*/manifest.json
  → filters via allowlist (null=all, []=none, [...]=list)
  → writes ~/.openclaw/agents/<slug>/claude-config/.mcp.json
  → stdio MCPs available under /mc-servers/<name>/... in the container via shared mount
  → Claude Code in the container reads .mcp.json at the next session start
```

See ADR-016.

### Intelligence system

Singleton loop every 5min (configurable). Rule-based analysis in parallel via `asyncio.gather()`:
- Task durations (7d), agent performance, failure patterns (keyword matching), anomalies
- Hourly AgentMetrics snapshots
- Optional daily: LLM distillation via Ollama `qwen2.5-coder:14b` → BoardMemory (`memory_type: insight`, `auto_generated=True`)
- Redis-Cache `mc:intelligence:insights` (10min TTL)

Frontend `/insights`: 7 sections (KPIs, agent performance bar chart, task duration bars, error pattern pie chart, anomalies cards, daily LLM reports).

### Runtime drift & propagation (NEW 2026-07-05, ADR-054)

```
vLLM / LM Studio: model changed at the engine
  → Watcher probe (≤30s + tick run time): served_model ≠ runtime.model_identifier
  → two-probe confirmation (guards against warm-up flapping)
  → Runtime row updated + resolver cache invalidated + runtime.model_changed event
  → agents bound to this runtime (agent.runtime_id == runtime.id):
      idle  → sync_docker_agent_files() + docker restart (re-bootstrap) → agent.model_synced
      busy  → pending_runtime_sync=true → banner → synced on next watcher tick (≤30s after task ends)
      3 failed sync attempts → circuit breaker → agent.model_sync_failed (manual restart required)
  → /runtimes cockpit shows live model + drift-/pending-sync badges until synced
```

Down-detection is separate: an unreachable endpoint only updates the live
status (`mc:runtime-live:{slug}`); `runtime.unreachable` fires after 3
consecutive failed probes, and the `runtimes` row is left untouched (no
false "drift to nothing"). Host agents (Boss/Hermes/Jarvis) are excluded
from auto-sync — launchd-managed, they only get the activity event. See
ADR-054 (supersedes D-22, ADR-028).

### Recipe → instance → start (NEW 2026-09-02, ADR-077)

A **recipe** is a catalog row (`local_recipes`): engine · start command
(template `launch_template`, required) · port · topology `{"nodes": 1|2}` —
only the **number** of boxes, never the devices. An **instance** is a runtime
on concrete boxes: `runtimes.host_id` = head (the box MC talks to),
`runtime_hosts` = further members. The **state** ("running?") comes only
from the health probe at the head, never from a status column.

```
Box wizard / Runtimes page / detail panel
  → GET /api/v1/hosts/{host_id}/recipes            (routers/host_recipes.py)
      recipe_switcher.list_host_recipes:
        catalog (enabled) + runtimes (enabled, host-bound) + runtime_hosts
        + parallel health probe per instance (probe_running)
        → per recipe: fit solo|duo|none · startable · running · reason (sentence)
                     · busy_hosts · candidate_workers
        → order: running → startable → grey
      Frontend (HostRecipeSwitcher.tsx) shows, computes NOTHING itself
  → click "Start" (2 clicks: choose → confirm)
  → POST /api/v1/hosts/{host_id}/recipes/{slug}/start   (admin-only)
      recipe_switcher.start_recipe_on_host:
        nodes ≥ 2   → 409 "Zweibox-Start kommt in Phase 3" (German reason text, as the backend sends it today)   (P3 open)
        no SSH    → 409 "Box hat keinen SSH-Zugang …" (German reason text)
        no instance for this box → build_runtime_from_recipe
            (fields like the box wizard; topology copied from the catalog + recipe_slug;
             exclusive_memory = min_vram_gb set; start command from template)
        no start command → 422 "Startbefehl fehlt" (German reason text)
        → runtime_manager.start_runtime(instance, host=Head)
            ensure_exclusive_host (displacement) → SSH nohup bash -lc <launch_command>
            → verification: label mc.runtime.slug + vLLM process check (ADR-059)
  → list polls until running flips ("starting …" never longer than the deadline)
```

**Two-box recipes (Duo):** MC talks **only to the head**. The recipe pulls in
its worker itself (its `start.sh` via SSH, controlled via
`HEAD_IP`/`WORKER_IP`). There is no MC-owned multi-host start path;
`runtime_hosts` serves display and conflict checking. P3 writes the two
values from the worker choice into the recipe's `.env` (the `.env` wins there
over the environment — verified 2026-09-02). P2 brings `hosts.role` (head/worker) as
default; solo ignores the role.

**sparkrun** is no longer a concept: a sparkrun recipe is an ordinary
start command (`uvx sparkrun run …`, engine `vllm_docker`, label verification).
Old `engine=sparkrun` rows are converted by the startup
(`local_registry.repair_legacy_sparkrun_rows`), never delete. The earlier
sections on `switch-recipe`, `sparkrun_manager` and `SparkRecipeSwitcher`
in this document are history.

### Slot runtime per head box (NEW 2026-09-05, ADR-078)

All recipes of a GPU box listen on the **same URL** (convention: port 8000).
An agent attached to the runtime row of a specific *recipe* asks, after
the next switch, for a model that nobody serves anymore. That is why, since ADR-078, it attaches
to a **slot row of the box** (`runtimes.is_slot = true`).

```
runtimes (is_slot = true)          a pointer, not an engine
  runtime_type  openai_compatible  (the only type the watcher follows without an anchor)
  host_id       <head box>         (stays set: otherwise short omp timers, internal.py)
  container_name/process_name      NULL   → no anchor → "drift IS the feature"
  launch_command/stop_command      NULL   → is never started or stopped
  exclusive_memory                 false  → never a displacement victim

Who writes into it
  recipe_switcher.start_recipe_on_host  model + window IMMEDIATELY after the start
  runtime_watcher._handle_drift         after that the engine leads (2-probe rule)
  runtime_watcher._handle_context_drift likewise for the context window

Who excludes it everywhere (always on is_slot, never on the type)
  recipe_switcher.recipe_matches_runtime   never an instance of a recipe
  recipe_switcher._load_fleet              never occupancy of a box
  runtime_manager._ensure_exclusive_host   never a displacement victim
  runtime_watcher._autostart_target        never an autostart target
  runtime_watcher._maybe_auto_recover      never a revival

Uptime display of the stage (W3, 2026-09-06): `runtimes.serving_since`
(migration 0195, nullable) — set/cleared in `runtime_watcher._probe_one`
on the transition not reachable/unknown ↔ reachable (set only if empty,
delete at the same threshold as `runtime.unreachable`), additionally anew
set in `slot_runtimes.write_slot_state` on a confirmed recipe start —
otherwise the slot row showed the uptime during the switch grace period
of the PREVIOUS model. `GET /runtimes/live-status` delivers the value as an
ISO string per row. Frontend (#443 follow-up, `stage/Stage.tsx` +
`stage/uptimeFormat.ts`): the top-right corner shows "up 2 h 41"/"up 34 min"
instead of just "serving" as soon as `live.serving_since` (fallback `runtime.
serving_since`) is present — minute resolution, no own ticker (the card's
5s pulse query forces enough re-renders anyway). If the value is missing
or the runtime is not in the "serving" state, it stays with the word.

Transition period (8-30 min load time)
  runtime_grace.mark_switching(slot)          a switch is not an outage
  runtime_watcher._refresh_slot_grace         renew marker while the
                                              instance is loading (TTL otherwise 20 min)
  dispatch_delivery._check_runtime_readiness  task waits instead of failing
                                              (dispatch.deferred_runtime_loading,
                                               max. 1 event / 5 min per task,
                                               warning after 45 min)
  mc:dispatch:defer:<task_id>                 own wait counter per task —
                                              the source for the 45-min warning

Create / Rollback
  main lifespan → slot_runtimes.ensure_slot_runtimes()   idempotent, no migration data
  SLOT_RUNTIMES_ENABLED=false                            switch: create nothing, re-point nothing
  backend/scripts/slot_rollback.py                       agents back + rows gone (all or nothing)
```

**Reload instead of restart:** a model change reaches omp agents via
`docker exec <container> render-omp-config.sh` (writes `models.yml` +
`omp.env`), no longer via `docker restart`. `launch-omp.sh` re-reads `omp.env`
on every window respawn and the bridge respawns window 0 for every
task — so the next task runs on the new model, without a restart,
without a health deadline, without a lost session. Necessary because ALL agents of a box
attach to a slot row. `docker restart` remains the fallback
(`runtime_propagation._sync_one`; the event `agent.model_synced` names the
path taken in the field `mode`). The agent entrypoints also
no longer give up immediately when there is no model yet, but keep asking for up to 30 minutes
— "no model" here usually means "the box is just loading".

**Vision pass-through (W3, 2026-09-06, ADR-078 addendum):** `runtimes.
supports_vision` / `local_recipes.supports_vision` (Migration 0196) laufen
via the same reload channel as model name/window — `build_runtime_env` sets
`OMP_MODEL_INPUT` (`text`|`text,image`), `render-omp-config.sh` renders from it
`input:` in models.yml plus the role `vision` in the `modelRoles` set (only if
vision-capable, see next paragraph) or `images.blockImages: true` (otherwise) —
the latter prevents omp, when the vision role is missing, from falling back to an
unchecked external default provider (verified live against the omp binary,
see ADR-078). The earlier call `omp config set modelRoles.vision …` never set
anything: omp 18.10.1 answers it with "Unknown setting".

**Model roles + provider lock (2026-10-20, ADR-086):** omps Subagenten
choose their model via roles (`task` → `@task`, `scout` → `@smol`,
`reviewer` → `@slow`, Effort-Richter `judge`). `render-omp-config.sh`
writes three settings on EVERY run (start, reload, runtime switch),
each on its own with its own WARN line: `disabledProviders` (omp's built-in
model providers; `web`, `local`, `cursor` stay open and, as the only
discovery provider, `lm-studio` — without it a running omp never re-reads models.yml after a
reload), `modelRoles` as a whole set (all
chat roles + `judge` → the bound model) and
`task.agentModelOverrides: {}`. Limit: this is omp's profile level.
Project settings in the working directory (`.omp/config.yml`,
`.claude/settings.json`) override the lock; as long as `OPENAI_API_KEY` is in
omp's environment, omp then reaches the built-in `openai`
provider. The list comes from omp 18.10.1 (`_OMP_LOCK_CHECKED`; a test
ties it to `docker/cli-versions.json`, a different omp logs WARN) —
on an omp update, run `MC_OMP_IMAGE=… pytest
docker/omp-bridge/tests/test_render_omp_model_roles.py`.

### Vault (Karpathy-Wiki Memory) — live (M.1-M.5 + Boss/Jarvis on main 2026-05-15)

- **Path:** `~/.mc/vault/`
- **Source of truth** for lessons, decisions, knowledge, concepts. BoardMemory deprecated.
- **Services:** `vault_watcher`, `vault_compactor`, `vault_index`, `vault_embeddings`, `vault_activity`, `vault_git`, `vault_similarity_edges`, `vault_wikilink_backfill`, `vault_cleanup`
- **Write:** agents write straight to the FS (`agents/{slug}/`) OR via inbox (`_inbox/`, cross-agent)
- **Read:** Backend, Frontend `/memory` (list + graph tabs), Jarvis (OpenAI Realtime via voice-worker, xAI fallback see ADR-060), Obsidian-App
- **Index:** SQLite FTS5 (`.mc_index.db`), auto-rebuild on schema migration (commit `81101319`)
- **Embeddings:** Spark DGX (Qwen3.6 + nomic-embed) → Qdrant `memory_vault`
- **Spec:** `docs/superpowers/specs/2026-05-14-mc-memory-vault-as-source-design.md`
- **ADR:** [ADR-034](decisions/034-vault-as-source-of-truth.md) — **Status Accepted**
- **Migration to main:** `0b35ed83` (Merge feature/vault-memory-foundation, 102 commits)

**Agent Coverage:**
- 8 docker cli-bridge Agents (Sparky, Davinci, Rex, FreeCode, Researcher, Tester, Deployer, Shakespeare) — `/vault:rw` Mount + vault section in TOOLS.md
- Boss (host-runtime, native claude CLI) — host-path agent.env + regenerated TOOLS.md with `runtime="host"` phrasing
- Jarvis (host runtime, OpenAI/xAI Realtime worker in the voice-worker container; formerly "Voice", see ADR-038; provider switch see ADR-060; channel-agnostic + Telegram inbound see ADR-061) — `jarvis_core/mc_client.py:vault_*` function tools (moved from `voice_worker/` via `git mv`), no TOOLS.md needed
- Henry (openclaw gateway) — deliberately left out

**Frontend `/memory` (M.4 — Obsidian-style 2D Graph):**
- `VaultMemoryPage.tsx` with list + graph tabs
- `MemoryGraph2D.tsx` — react-force-graph-2d (Canvas), library defaults + d3-force overrides
  - `nodeRadiusFromLinkCount` 2-18px sqrt scaling (hub hierarchy)
  - charge=-300, linkDistance=25, forceX/Y(0).strength(0.12) for a spherical shape
  - filter-aware edge dimming, no auto-zoomToFit (operator feedback iteration)
  - 1-2s settle animation, then static
- Hooks: `useVaultGraph`, `useVaultStream`, `useVoiceHighlight`, `useVaultSearch`, `useVaultList`, `useVaultNote`

**Backend Routes:**
- `GET /vault/notes`, `/search`, `/note/{path}` (read, user-JWT)
- `POST /agent/vault/note` (write, agent-token, related_notes optional)
- `GET /vault/graph` (k-means Clustering + Wikilinks + Qdrant similarity edges + Heatmap)
- `GET /agent/vault/briefing` (Jarvis pre-session context)
- `WS /vault/stream` (live updates), `WS /vault/voice-highlight` (Jarvis → Redis Pub/Sub)
- `POST /voice/graph-highlight` (Jarvis → Redis publish for frontend filter commands)
- Admin: `POST /vault/_admin/rebuild` (FTS5 re-index from the filesystem)

**Migrations:**
- Alembic 0112 — `board_memory → vault` cutover (881 rows, id backfill, 884 Phase-7 legacy archived)
- Alembic 0114 — Boss + Voice vault-scope grants (idempotent; historical name, Voice → Jarvis via ADR-038/0120)
- Alembic 0120 — Voice → Jarvis Rename (agents.name + activity_events.title)

**Lessons saved in:**
- `~/.claude/projects/<project-slug>/memory/feedback_d3_force_center_strength_noop.md` (operator-local Claude memory)

---

## Critical design decisions (overview)

All ADRs in `docs/decisions/`:

- **ADR-001** — Dispatch ACK handshake (task stays inbox until the agent explicitly confirms)
- **ADR-002** — Subagent dispatch with kill switch (`chat_send_isolated` for workers, `chat_send` for board lead)
- **ADR-003** — Triple-runtime architecture (openclaw + cli-bridge host + Docker-V2 in parallel) — *openclaw branch removed in v0.9 (ADR-039)*
- **ADR-004** — BoardMemory unified (single table with triple scoping instead of 3 separate tables)
- **ADR-005** — Board-Lead-First Dispatch (Henry orchestrates all tasks, explicit delegation)
- **ADR-006** — Jinja2 template as single source of truth (agent config in git, not DB)
- **ADR-007** — Structured Dispatch Messages (curl callbacks self-contained instead of TOOLS.md lookup)
- **ADR-008** — Phase-Completion via Watchdog (orchestrated centrally, not agent-triggered)
- **ADR-009** — Agent-Scoped Router separate (`agent_scoped.py` vs `agents.py`, scopes instead of user roles)
- **ADR-010** — Redis cache for PBKDF2 (`SHA256(token) → agent_id` + hash fingerprint, 5min TTL; addendum 2026-11-13: a replaced token is invalid immediately)
- **ADR-011** — HTTP polling for Docker agents (instead of push/webhooks)
- **ADR-012** — `use_alter=True` foreign keys to break the Agent↔Task / Board↔Project cycle
- **ADR-013** — Settings.json as a real copy (no symlink) in the Docker mount
- **ADR-014** — Boss runs as macOS host process (claude binary, OAuth-Login, launchd + ttyd)
- **ADR-015** — Install-Approval Flow for Boss (agent-scoped install-requests, InstallExecutor, Allowlist, 7d TTL)
- **ADR-016** — MCP-Registry + Sync (filesystem-based registry under `~/.openclaw/mcp-servers/`, per-agent allowlist)
- **ADR-017** — Runtime Registry in DB (JSON as seed, per-agent runtime switching)
- **ADR-018** — Runtime switch via container restart (no hot reload, `docker restart`)
- **ADR-019** — Claude Fleet Hybrid (9 Docker agents on claude-code, Sparky + Boss unchanged)
- **ADR-020** — Harness Phase 2 (`mc` CLI + Dispatch Split + TaskChecklistItem as progress SSoT)
- **ADR-021** — Agent Personas (Grounded Identities + Shared Reflection Charter in `app/constants.py`)
- **ADR-022** — `~/.mc/` Home + Standardized Workspace Layout
- **ADR-023** — Review-Policy: Trust-by-Default + Reflection-Decoupling
- **ADR-024** — Claude process recycling in the Docker agent container
- **ADR-025** — Dispatch & Agent-Scoped Split (Phase 4)
- **ADR-026** — Context Management & Auto-Recovery (Draft)
- **ADR-027** — Universal Agent ↔ Runtime Binding (atomic switch + image-aware lifecycle, supersedes ADR-018 path)
- **ADR-033** — Secrets vs Credentials: codify the boundary instead of unifying
- **ADR-034** — Vault as Source of Truth (Karpathy-Wiki Memory, M.1 Read Foundation)
- **ADR-039** — OpenClaw Gateway Sunset (runtime + code path + DB schema + frontend + host service removed, v0.9)
- **ADR-042** — unsloth_porsche power-managed runtime (PORSCHE Windows box, Flask `:5555`/PowerShell instead of DGX SSH, Wake-on-LAN via host helper, demand-driven lifecycle, fail-open runtime-readiness dispatch gate only for power-managed agents)
- **ADR-046** — Lifecycle Safety Watchdog (Silent-Abort Auto-Block; acked+went silent → `blocked`; cli-bridge v1, host deferred; Prime-Directive-safe: runtime gate + conservative floored threshold + corroboration + staged nudge)
- **ADR-077** — One recipe model (engine · start command (required) · port · topology = number of boxes, never devices); sparkrun is no longer a concept; one interface `GET /hosts/{id}/recipes` for both switchers, backend computes, frontend displays; no new multi-host start code (MC talks only to the head). Supersedes ADR-059
- **ADR-107** — Extension points and building blocks, stage 1: one registry per extension point, built-in features are entries; each user composes the main navigation; foreign code needs its own ADR (§8, `docs/extension-points.md`)

---

## Where do I change what?

| Change | File(s) | Additionally |
|---|---|---|
| New API endpoint (user auth) | `backend/app/routers/{domain}.py` | Frontend `lib/api.ts` + `lib/types.ts` |
| New agent endpoint (agent auth) | `backend/app/routers/agent_scoped.py` | Adapt the TOOLS.md template |
| Agent config field | `backend/app/models/agent.py` + Alembic migration | `cli-bridge.py` template context |
| Agent config content | `backend/templates/*.j2` | Agents need to be reprovisioned |
| Host agent staging (`.plist`/`run.sh`/`agent.env`) | `backend/app/services/host_provisioning.py` | ADR-063 — only for generic host agents (not Hermes, which stays `bootstrap_hermes_agent`); `launchctl` load behind `settings.host_agent_autoload_enabled` |
| Dispatch behavior | `backend/app/services/dispatch.py` | Adapt watchdog + task runner if needed |
| MCP tools for agents (worker flow, vault, comms) | `scripts/mc-mcp.py` | ADR-085 §4, ADR-100 §2, ADR-101 — thin layer over the `/agent/...` routes; finishing reuses `scripts/mc-cli` (`_cmd_finish`); tool sets per mode are pinned in `backend/tests/test_mc_mcp_worker_flow.py`; matrix row `mc-mcp` in `docs/harness-matrix.json` |
| New task status / workflow | `backend/app/models/task.py` + Routers + Frontend types | Watchdog + Task Lifecycle |
| Runtime switch per agent | `backend/app/services/agent_runtime_switch.py` (atomic) | Tests + UI modal in `RuntimeSwitchModal.tsx` |
| Runtime drift probing / interval | `backend/app/services/runtime_watcher.py` (`settings.runtime_watcher_interval`/`_enabled`) | ADR-054 — 2-Probe-Confirm, `/runtimes/live-status` |
| Tok/s pulse per box (heat strip data) | `backend/app/services/runtime_pulse.py` (`settings.runtime_pulse_interval`, 0=off) + `routers/hosts.py::host_pulse` | Runtimes stage v2 PR 1 — Prometheus scrape only when `runtime_live` is reachable, Redis ring `mc:host:{id}:pulse` |
| Runtime auto-recovery (one start attempt after a confirmed outage) | `backend/app/services/runtime_watcher.py` (`settings.runtime_auto_recovery_enabled`) | Kill switch `RUNTIME_AUTO_RECOVERY_ENABLED=false`; cooldown 15 min, give up after 2 failed attempts. Switch grace stays active |
| Agent model sync after drift | `backend/app/services/runtime_propagation.py` (`docker restart`, no respawn) | ADR-054 — circuit breaker 3 failed attempts, force route `POST /runtimes/db/{slug}/sync-agents` |
| Engine control (autostart flag) | `backend/app/services/runtime_autostart.py` (SSH via `runtime_manager._ssh_run`) | ADR-057 — `runtimes.autostart_supported`/`autostart_flag_path`, `GET/POST /runtimes/db/{slug}/autostart`, `AutostartToggle.tsx` |
| Docker Compose image mapping | `backend/app/services/compose_renderer.py` (DB-driven) | `docker/docker-compose.agents.yml` is generator-managed |
| Hermes Worker (host-side) | `scripts/hermes-bridge.py` + `~/.openclaw/agents/hermes/` | ADR-029 — its own bridge, NOT cli-bridge.py |
| Per-agent timeout overrides | `agents.dispatch_config` JSON keys (`ack_timeout_minutes`, `idle_timeout_minutes`) + new Alembic migration | Idempotent migration analogous to 0096/0097; `task_runner._idle_threshold_for(agent)` reads a 4-level priority. See ADR-031. |
| Silent-abort block threshold | `agents.dispatch_config["stuck_block_minutes"]` (per agent) + `config.lifecycle_watchdog_enabled` (kill switch) | `task_runner._stuck_block_threshold_for(agent, runtime)`: the override is FLOORED (`max(role_idle, 20)` — Prime Directive, never below the recovery threshold). cli-bridge only (guard 0). See ADR-046. |
| Docker agent image | `docker/mc-agent-base/{Dockerfile, entrypoint.sh, poll.sh}` | Rebuild with `--no-cache`, recreate container |
| omp harness image | `docker/omp-bridge/{Dockerfile, entrypoint.sh, bridge.py, omp-recycler.sh}` (`mc-omp-agent:latest`) | ADR-045 — `bridge.py --serve` Poll→omp→Lifecycle. Routing: `compose_renderer.pick_image_for_runtime` + `internal.build_runtime_env` (`omp`-Branch) + `agent_runtime_switch` (ready_signals). GATED build |
| tmux behavior | `docker/mc-agent-base/entrypoint.sh` (`.tmux.conf` write) | Rebuild |
| New chat channel (Slack, …) | `backend/app/services/chat_<channel>.py` (implements `ChatAdapter`) + entry in `chat_adapter._registry()` + harness in `backend/tests/chat_harnesses.py` | ADR-072 — do NOT touch any channel-neutral file; the TCK `tests/test_chat_adapter_tck.py` runs automatically and is red without a harness |
| New check "test + age" (API key, channel, box, endpoint) | `backend/app/services/config_checks/kinds.py`: one `register(CheckKind(...))` per check type or one `SECRET_TESTERS` entry per API key (procedure + cost hint `free`/`rate_limited`/`quota`; each procedure sets a reason code from `REASON_CODES` + parameters, the UI translates it via i18n — `message` is only English free text for the detail) | ADR-093 §2/§4 — result + timestamp in `config_checks` (one row per subject, `value_fingerprint` makes a replaced value "never tested" again); API `GET /config-checks`, `POST /config-checks/{kind}/{subject_id}/run`. Old test buttons call `config_checks.run_check` instead of their own logic |
| Claude account (token status, reconnect, agents with an old token) | `backend/app/services/claude_account.py` + router `routers/claude_account.py` (`/api/v1/claude-account`), UI `frontend-v2/src/components/settings/ClaudeAccountTab.tsx` (Settings → Claude) | ADR-093 — status reads the check `secret`/`claude_code_oauth_token` (no call on read, E8a); "Reconnect" = `claude setup-token` in a throwaway container from the Claude agent image, token via `secrets_helper.upsert_secret_by_key`; restart via `POST /agents/{id}/restart`. Host agents keep reading the token from `.env` |
| Chat rule (what is mirrored, how loud, quiet hours, routing) | `backend/app/services/chat_outbound.py` or `chat_inbound.py` | ADR-072 — never rebuild it in an adapter; applies immediately to all channels |
| The operator's time zone (schedules, quiet hours, briefing hour, day counting) | setting `usage_timezone` (env `USAGE_TIMEZONE`) in `backend/app/config.py`, read via `backend/app/services/operator_time.py` | Never hard-code a zone; guard `backend/tests/test_operator_timezone.py` |
| Turn a chat channel on/off | `.env` `CHAT_CHANNELS=` (comma list, several allowed; empty = no explicit selection) + channel-specific switch (Telegram: `TELEGRAM_TEAM_CHAT_ENABLED`, setup: `docs/setup/telegram.md`; Slack: `SLACK_TEAM_CHAT_ENABLED` + `SLACK_DEFAULT_CHANNEL`, setup: `docs/setup/slack.md`) | ADR-072 — no active channel is a silent no-op, no code is removed |
| Sessions chat: connect a new CLI harness | `backend/app/services/transcript_chat.py` (parser + tailer), `pane_state.py` (probe), `agent_chat_input.py` (input) | ADR-073 — Mandatory discovery first: `~/.claude/skills/mc-chat-cli-adapter/SKILL.md`; never make the SSE core / frontend reducer CLI-specific |
| Sessions chat: event schema / parsing rule | `backend/app/services/transcript_chat.py::parse_transcript_line` | Frontend `lib/chatTypes.ts` keep in sync (event shapes mirrored) |
| Sessions chat: input channel / recycler marker | `backend/app/services/agent_chat_input.py` | A separate Enter frame per transport is mandatory (ADR-073) — never text+Enter in one frame |
| Group chat: group/members/config | `backend/app/models/group.py` + `services/group_service.py` + `routers/groups.py` (migration 0181) | ADR-075 — the history lives as messages on `Thread(kind="group")`, NO separate message system; goal is required, members only comm_v2 |
| Group chat: delivery/visibility | `services/thread_scope.py` (group join) + `routers/agents.py::_group_message_visible_to` (mention filter) | ADR-075 — one scope rule for delivery AND the right to reply; agent posts without a mention structurally wake NOBODY (storm protection) — never weaken |
| Group chat: round flow/cap/verdict | `services/group_runner.py` (brief, collect, lead turn, cascade) | ADR-075 — the engine NEVER calls an LLM; change the verdict marker + cascade order only with a test; timeout notes carry no mentions |
| Group chat: UI (room, sidebar, result panel) | `frontend-v2/src/components/groupchat/*` + `hooks/useGroupStream.ts` | ADR-075 — lives INSIDE the Sessions page; texts only via the `sessions.groups` i18n (de+en); speakers stay achromatic; never claim a state when the SSE stream is gone |
| Recipes & switcher: add a new recipe | `backend/config/local-recipes.json` (seed) or catalog row `local_recipes` with `engine`, `launch_template` (required: the launch command is built from it), `port`, `topology` `{"nodes":1\|2}` | ADR-077 — ONLY the number of boxes goes into the recipe, never devices; no device data/model names of the operator in the repo (leak gate). Skill `mc-recipe-integration` |
| Recipes & switcher: rule "fits / startable / reason" | `backend/app/services/recipe_switcher.py::list_host_recipes` (reasons as sentences: `REASON_*`, `reason_port_busy`) | ADR-077 — the backend computes, `HostRecipeSwitcher.tsx` only displays; never rebuild a second rule in the frontend |
| Recipes & switcher: start from the catalog | `backend/app/services/recipe_switcher.py::start_recipe_on_host` → `build_runtime_from_recipe` + `runtime_manager.start_runtime` | ADR-077 — no second lifecycle; duo (`nodes=2`) until P3 = 409 with a sentence; MC talks only to the head |
| Recipes & switcher: launch command required | `backend/app/routers/runtimes.py::_require_launch_command` (`COMMAND_DRIVEN_RUNTIME_TYPES` in `recipe_switcher.py`) | ADR-077 — router rule, NOT a DB NOT NULL (cloud/LM Studio legitimately have no command) |
| Recipes & switcher: old sparkrun rows | `backend/app/services/local_registry.py::normalise_legacy_engine` / `repair_legacy_sparkrun_rows` (startup) | ADR-077 — convert, never delete: with a command → `vllm_docker`, without → `ssh_process` + "launch command missing" |
| Frontend page | `frontend-v2/src/app/{page}/page.tsx` | `lib/api.ts` + types if needed |
| Add/change a browsable file root | `backend/app/services/fs_roots.py` (registry, SSoT) | Never make `secrets`/token config browsable (ADR-040) |
| File access (list/stat/stream) | `backend/app/services/fs_service.py` (the only containment guard) | Never use os.listdir/open around `fs_service` |
| Deliverable path resolution | `backend/app/services/fs_service.py::resolve_deliverable` (runtime-aware) | `deliverable_fs_resolver` + `tasks.py` only delegate |
| Files-API / `/files` page | `backend/app/routers/files.py` + `frontend-v2/src/app/files/page.tsx` | `api.files` Namespace + `file_index` (Accelerator) |
| Design-Token | `frontend-v2/src/styles/globals.css` (`@theme`) | — |
| Side panel next to the chat (`chat.panel`) | One `chatPanels.register()` entry in `frontend-v2/src/extensionPoints/chatPanels.tsx` (`chatKinds`, `trigger`, `render(ctx)`) | Header buttons, phone ⋯ sheet, panel title and body read the registry; the body sits in `BuildingBlockBoundary` |
| Page with a menu entry (`nav.page`) | One `navPages.register()` entry in `frontend-v2/src/extensionPoints/navPages.ts` (`href`, `defaultPlacement`, optional `menu`, `landing`, `phoneRank`, `keywords`) | Main rows (column + overview), the More page and Cmd-K's pages derive from it via `lib/navLayout.ts`; each user places it in Settings › Navigation (`hooks/useNavLayout.ts`, user setting `nav.layout`) |
| Command in Cmd-K (`palette.command`) | One `paletteCommands.register()` entry in `frontend-v2/src/extensionPoints/paletteCommands.ts` (`keywords`, `run({navigate, close})`) | `CommandPalette.tsx` lists and ranks the registry; the voice assistant item stays hand-wired (ROADMAP stage 2) |
| Section in Settings (`settings.section`) | One entry in `frontend-v2/src/components/settings/sections.ts` (data only) + its body in `sectionBodies.tsx` (`SECTION_BODIES`) | Never a new `activeSection === "…"` branch in `app/settings/page.tsx` (ratchet test) |
| New panel, page, command or card (an entry at an extension point) | One `register()` entry in the registry of the extension point (`frontend-v2/src/extensionPoints/…`) + label keys in `en.json` and `de.json` | ADR-107 — a row in `docs/extension-points.json` + `python3 tools/render-extension-points.py`; never a second list or an `if` over ids |

**Before larger changes:** `python3 tools/generate-code-map.py` + read `docs/code-map.md` (dependency graph).

---

## References

- **Project rules:** [`CLAUDE.md`](../CLAUDE.md) (root)
- **Code Map (Dependencies):** `docs/code-map.md` — generated locally via `python3 tools/generate-code-map.py`, gitignored, not a checked-in document
- **Agent State:** `docs/agent-state.md` — generated locally via `python3 tools/generate-agent-map.py`, gitignored, not a checked-in document
- **Releases:** [`CHANGELOG.md`](../CHANGELOG.md)
- **Design Decisions:** [`docs/decisions/`](decisions/)

---

## Change history (high-level)

- **2026-12-22** — **Proof of access to the agent browser (ADR-088 addendum), off by default.** cdp-gateway knows
  MC by a key and every client by a token, both headers (`gateway/access.py`). `CDP_GATEWAY_AUTH=off|report|enforce`
  decides what a missing proof means; `CDP_GATEWAY_ADMIN_DIGEST` comes from `python -m app.services.browser_access`.
  `services/browser_access.py` derives key and tokens and keeps the gateway's client register in line with the
  agents (part of the browser-session loop). The omp relay fetches its own token
  (`GET /api/v1/agent/browser/token`); the playwright-mcp router gives each token its own child. Report:
  `GET /api/v1/browser-sessions/access`.
- **2026-12-22** — **The agent browser listens on no debug port (ADR-088 addendum 2026-12-22).** The
  `cdp-browser` entrypoint is `gateway/agent_browser.py`: it starts Chromium with `--remote-debugging-pipe`,
  offers the DevTools shapes on a private unix socket (`PipeBrowser`, one object per Chromium) and runs
  `cdp-gateway` on it. Port 9300 is the only way in; :9223 and socat are gone. The gateway refuses its own host
  (except `GET /mc/health`, which now asks the browser itself), the playwright-mcp router refuses requests with an
  `Origin`. The live view uses `CDP_GATEWAY_URL`; `CDP_BROWSER_URL` is gone.
  Test: `docker/cdp-browser/test_control_access.sh` (CI, real image).
- **2026-12-14** — **Sealed workloads: rendering, image side, seal check, Linux CI (ADR-114, PR D).**
  `backend/app/services/sealed_workloads.py` renders, from one `SealedWorkload` declaration per place,
  the sealed container profile (`network_mode: none`, `cap_drop: [ALL]`, `no-new-privileges`, read-only
  root, tmpfs, non-root, `ipc: private`, only named volumes — its `mc-egress-<slug>` volume read-only —,
  no `env_file`, placeholder tokens only), the `egress-guard` service (backend image, `python -m
  app.egress_proxy`, uid 0 without capabilities, read-only root, MC network only) and the bindings file
  `docker/egress/bindings.json` (no secret, gitignored). `compose_renderer.render/write_compose_agents`
  take `sealed_workloads=`; `None` (every caller today) leaves the fleet file byte-identical. Checks:
  merged `docker compose config`, the outside `docker inspect` check
  (`keys(NetworkSettings.Networks) == {"none"}`, `enforce_sealed_container()` stops on a mismatch) and
  the inside `seal-check` (`docker/mc-sealed/`: socat forwarder entrypoint, `/proc/net` vs. the image
  manifest, socket files, mounts, canaries, guard health, the vector matrix through the real socket;
  fixed exit codes 10–20). Drift: `scripts/egress-guard-sync.sh` (from `start-all.sh`) recreates the
  guard when its image differs from the backend's. CI: workflow `sealed-egress.yml` (optional) runs guard +
  sealed probe on Linux with stubs and sabotage. No sealed workload is declared yet (ADR-110).

- **2026-12-04** — **Settings › Navigation (ADR-107, PR C2).** Each user places every page in the
  navigation (at most six rows, ordered; desktop drag, phone ↑/↓), under More, or hidden; stored
  per user as `nav.layout` in `user_settings` through the existing settings routes, repaired by
  `resolveLayout` on read; one order for the desktop column and the phone's overview (`/chats`). Every menu
  surface shows a page's menu name; Cmd-K finds every page. New Settings sections take their body
  from `SECTION_BODIES`. The unmounted legacy `Sidebar.tsx`, `QuickSheet.tsx`, `NAV_TREE`,
  `NAV_ITEMS`, the pinned routes in the app store and `sheetPages` are gone.

- **2026-12-04** — **`nav.page` and `palette.command` registries (ADR-107, PR C1).** Pages with
  a menu entry are entries of `frontend-v2/src/extensionPoints/navPages.ts`, Cmd-K commands of
  `paletteCommands.ts`; `lib/navLayout.ts` derives the main rows, the More page and the lit row
  (default Chat · Models · Knowledge). `NAV_ITEMS` is derived; the hand-written `TAB_*` lists, the
  palette's command list and its `NAV_TREE` read are gone. No visible change.
- **2026-12-04** — **`chat.panel` registry (ADR-107, PR B).** Registry core in
  `frontend-v2/src/extensionPoints/` (`types.ts`, `registry.ts`, `buildingBlocks.ts`, `index.ts`);
  the chat side panels (Changes, Browser, Group result) are entries of `chatPanels.tsx`; the
  closed `PanelKind` union and the four copies of the panel list are gone; panel content
  renders inside `components/shared/BuildingBlockBoundary.tsx`. No visible change.
- **2026-12-04** — **Extension points and building blocks (ADR-107), docs only.** New §8;
  catalog `docs/extension-points.json` → `docs/extension-points.md` (101 places: 34 registry or
  hook, 55 hardwired, 7 missing, 5 locked on purpose), renderer `tools/render-extension-points.py`,
  guard `backend/tests/test_extension_points_catalog.py`, rule `R-extension-points-catalog-current`.
  No runtime code; the stage-1 registries follow PR by PR.
- **2026-11-13** — **Pause holds the poll too (ADR-089 addendum 2026-11-13).** `agent_poll`
  (`_paused_hold` in `backend/app/routers/agents.py`) hands a paused agent no card — fresh,
  phase approval or undelivered — and answers `idle` + `agent_paused`; a card in flight keeps
  its answer and running work is still reported. The undispatched-card watcher skips a paused
  agent's card. Before, a paused agent's poll still claimed any card assigned to it, so *Pause*
  could not stop an MCP worker (ADR-101). Rule `R-paused-holds-poll` replaces
  `R-paused-poll-takes-assigned`; guard `backend/tests/test_paused_agent_poll_hold.py`.
- **2026-11-13** — **A replaced agent token is refused at once (ADR-010 addendum).**
  The Redis token cache (`mc:agent-auth:{SHA256(token)}`) now stores the agent id plus a
  fingerprint of the stored token hash; `_resolve_agent_from_token` (`backend/app/auth.py`)
  accepts a hit only while the agent still has that hash. Before, an old token kept working
  for up to five minutes after `POST /agents/{id}/reset-token`. No route, no migration;
  entries in the old format are verified again once. Guard:
  `backend/tests/test_agent_token_cache_revocation.py`.
- **2026-11-12** — **Worker flow over MCP (ADR-101).** `scripts/mc-mcp.py` in agent mode with
  `MC_MCP_WORKER=1` lets a registered agent work its cards without a bridge and without the `mc`
  command in a shell: `mc_next_task` (poll + accept with the dispatch attempt id, takes over the
  fresh id on re-delivery), `mc_progress`, `mc_finish` (runs `mc finish` in-process — one finish
  logic, ADR-037), `mc_handbook`, plus `mc_vault_search` / `mc_vault_read` / `mc_vault_write`.
  The server tells the model how MC works: MCP `instructions` on connect, the handbook on demand,
  the next step in every tool answer. While a card is held the server sends the agent heartbeat;
  it stops after 20 minutes without a tool call, so it proves "process alive and recently in
  touch", not model output. No new route, table, scope or status. A guest session (ADR-100 §2)
  gets none of these tools. Setup: `docs/setup/mcp-worker.md`.
- **2026-10-23** — **Wake helper: a real heartbeat instead of a leftover file (round-7 L5).**
  `scripts/porsche-wake-watcher.py` (stdlib, Python 3.9 — launchd runs the Mac's `/usr/bin/python3`)
  touches `~/.mc/wake-requests/watcher.alive` on every run
  (in place, so launchd's WatchPaths does not refire) and retires requests older than 5 min
  without waking (`expired`). `runtime_manager._write_wake_request` queues a wake only with a
  heartbeat younger than 90 s and no request waiting > 120 s; else `helper_down` + `reason`
  (German message) → 503 with `detail: {message, reason}` on both wake routes (shared in
  `services/box_wake.py`). `POST /runtimes/{id}/wake` is operator-only and
  forgets the box's remembered "asleep" like the host route; the runtime detail panel shows the
  helper sentence. The launchd plist runs the script from `~/.mc/checkouts/mission-control`.
  Rule `R-wake-needs-helper-heartbeat`. No migration.
- **2026-10-23** — **Credentials Vault admin-only, masks without length (ADR-098):** all five
  `/api/v1/credentials` routes need the admin role (viewers could list, change and delete
  logins); `GET /api/v1/secrets` needs operator+. `encryption.mask()` returns a fixed
  `••••••••` (no length), keeps the last 4 characters only for values of 20+ characters, and
  `mask_credential_field` never shows a tail for password-like fields or free text. The task
  form skips the credentials query for non-admins. Amends ADR-033 (write-auth row).
- **2026-10-23** — **"Open on the Mac" only at the Mac, with an honest answer.** Both host-open
  endpoints (`POST …/deliverables/{id}/open`, `POST /files/open`) go through
  `services/host_open.py`: 403 unless the caller opened MC via a loopback name (the browser's
  `Origin`, else `X-Forwarded-Host`/`Host` — the client IP is always local behind Tailscale Serve,
  Caddy and the Next proxy), and a helper that is down or answers an error is a 502 instead of
  `{"ok": true}`. The frontend applies the same rule to `location.hostname`
  (`lib/hostOnly.ts` `useIsHostViewer`) next to the phone/mouse CSS, and the deliverable card drops
  the buttons when its file or folder cannot be loaded. Not a security boundary (headers can be
  set by any logged-in client). Rule `R-host-open-at-host-only`. No migration.

- **2026-10-22** — **Token harvester: lead cost only from the lead's own session dir.** The host's
  `~/.claude/projects` is shared by the lead agent and the operator's interactive Claude Code; the
  harvester booked every MC-looking line there on the lead (cwd/branch heuristic), inflating its
  cost ~150x. Now only `<projects>/<encode_cwd(lead_checkout_path())>/**` (incl. subagents) is the
  lead; other MC-looking dirs are written with `agent_id` NULL + harness `operator-session` and show
  as "Operator sessions" in `/intelligence/costs` and as `operator` in the usage baseline; private
  dirs stay skipped (`_should_attribute_boss_path` is now only that privacy filter + the chat's
  fail-closed gate). `lead_checkout_path()` (setting `mc_checkout_path` / `MC_CHECKOUT_PATH`, default
  as `docker/shared/ensure-checkout.sh`) is the one source for the harvester, the Sessions chat and
  `usage_baseline`. Old rows: `backend/scripts/reattribute_operator_sessions.py` (dry run by
  default, `--apply`, `--since`). Rule `R-lead-usage-only-from-lead-dir`. No migration.

- **2026-10-22** — **mc-playwright on Playwright 1.64 (eMudhra follow-up):** base
  `playwright/python:v1.48.0-jammy` → `v1.64.0-noble` (Chrome for Testing 156, Ubuntu 24.04,
  Python 3.12, ffmpeg 6.1). The driver's bundled Node (1.64: v24.21.0) is replaced by a pinned
  `node:24.22.1` binary (`PLAYWRIGHT_NODEJS_PATH`, build floor `NODE_MIN`). Every launch goes through
  `_launch_chromium` = full browser in new headless mode (`channel="chromium"`), because
  chrome-headless-shell ignores managed policies; the headless shell is removed from the image and
  the cdp-browser eMudhra `CADistrustedCertificates` policy is installed for Chrome for Testing.
  The build proves both by effect (`docker/mc-playwright/check_browser.py`: chrome://policy shows
  the policy with status OK; a launch without the channel finds no browser). Guarded in
  `backend/tests/test_image_security_floor.py`; `docker/mc-playwright/tests` get their own CI lane.

- **2026-10-22** — **Image security floor (Node 2026-10-21 release + eMudhra CA):** the backend
  image moves from NodeSource Node 20 (end of life) to the 22 line with a build-time floor
  (`NODE_MIN`); `mc-agent-base` / `mc-claude-agent` move from `node:22.11.0` to `node:22.23.4`,
  `playwright-mcp` to the `22.23.4` digest. MCP servers the backend installs with npm run under
  the agents' node, so the backend's Node major stays at or below every agent image's (omp: 24).
  `mc-agent-base` is now Alpine 3.24 / Python 3.14; the CI BusyBox lanes run on that image. certifi floor
  2026.10.19 in the backend (pyproject + lock) and voice worker; `mc-playwright` upgrades the
  stale jammy `ca-certificates`. `backend/tests/test_image_security_floor.py` keeps the floor.

- **2026-10-19** — **Terminal door + crash matrix (ADR-094, update plan PR 2c):** on the stable
  channel `install.sh --update`, `--rollback` and `--resume` only run `scripts/mc_update.py`
  (`mc_update_door`: the install's own engine, else the one next to the installer, else main's)
  with stdin closed and the engine's lines unchanged, then name the next step per exit code;
  python3 ≥ 3.9 is part of the prerequisites report (`MC_PYTHON`). `mc_update_guard_open_run`
  reads `status --json` before anything restarts the stack (`--update` offers the resume at a
  terminal; installer re-run and edge update stop; `rollback_failed` sends to `--rollback`).
  Edge keeps the installer's own path. The engine records its install folder (resume/rollback
  from another folder → 409), writes the drain into the journal before the row, and `resume`
  without an open run tidies ended runs (leftover drain, private copies).
  `scripts/tests/test_mc_update_crash.py` kills the engine before and after every journal write
  (found by a probe run, `MC_UPDATE_TEST_CRASH_SAVE` / `MC_UPDATE_TEST_SAVE_LOG`), at the named
  inner points and inside the resume, and checks the end state (CI job `mc-update-crash`).
- **2026-10-19** — **Pre-update backup + R2 (ADR-094, update plan PR 2b):** the engine's
  `backup` phase runs `backup.sh preupdate` (database + pins + encrypted `.env`, prefix
  `mc_backup_preupdate_*`, own rotation 3 / 14 days, no `~/.mc` archive) from a copy of the
  script in the run folder, and records the schema it backed up; the switch refuses to start
  unless that equals `schema_before`. The way back picks R1 only when `alembic_version ==
  schema_before`; otherwise (new head, half-way chain, unreadable) R2: stop `backend` +
  `mc-worker`, `backup.sh restore <own backup> --yes --no-safety-copy --keep-env`, check the
  schema, then R1. `.env` is always written in place. A manual way back is refused (409) when
  a newer update exists or the run's backup is gone. Tests drive the real `backup.sh` against
  the fake docker (`scripts/tests/fake_docker.py`); `backend/tests/test_backup_sh.py` covers
  the new mode against a throwaway Postgres.
- **2026-10-19** — **Self-update card in Settings → About (ADR-094, update plan PR 5):**
  `frontend-v2/src/components/settings/MCUpdateCard.tsx` — lights of the preflight (red first,
  green folded), the password sheet (step-up, `ResponsiveModal` = bottom sheet on the phone),
  waiting for quiet, the five-step phase bar (never backwards), the restart gap (a status call
  without an answer is "restarting" for up to 25 min, never "failed"), success / set back /
  aborted / interrupted / the way back failed, *Back to …* within 14 days, history, copyable
  commands, EN/DE. The state rules live in one place, `frontend-v2/src/lib/mcUpdate.ts`. Admin
  only; the status API's `404` (switch off) hides the card, a managed install's `409` carries
  `enabled` so the "deploy procedure" note appears only once the switch is on. Tests:
  `src/lib/__tests__/mcUpdate.test.ts`, `src/components/settings/__tests__/MCUpdateCard*.test.tsx`,
  `src/app/settings/__tests__/AboutUpdateCard.test.tsx`, browser: `playwright/mc-update-card.spec.ts`.
- **2026-10-19** — **Self-update API + drain in Postgres (ADR-094, update plan PR 4c):**
  `backend/app/routers/system_update.py` — `/api/v1/system/update/{preflight,start,status,
  rollback,resume,history}`, admin only, `start` + `rollback` behind step-up
  (`services/step_up.py`); `MC_UPDATE_MANAGED=deploy` → `409` on every route, feature switch
  `MC_SELF_UPDATE_ENABLED` (off) → `404`. The backend only talks to the bridge's update door
  (`services/mc_update_runner.py`, door token from `~/.mc/secrets/mc-update.token`) and adds
  what only it can see: scheduled jobs due within 15 min (red), group-chat rounds and loops
  (notes), step-up availability. Status is filtered (no paths, no raw log), mirrored into the
  history (`system_updates`) and Redis; the backend reconciles the history with the journal at
  start. Migration 0219: `system_state` (the engine's drain row + deferred work),
  `system_updates`, function `update_running_work()` — the engine now waits for tasks in
  progress **and** open group-chat rounds. The drain (`services/update_drain.py`) holds
  dispatch, the poll claim, watchdog re-dispatch, new group/loop rounds and due jobs, feeds the
  Docker gateway, and catches up held-back dispatches and jobs once it is gone. Tests:
  `backend/tests/test_update_drain.py`, `test_system_update_api.py`,
  `test_system_update_postgres.py` (Postgres lane: the engine's own SQL against the migrated
  table).
- **2026-10-19** — **Update door in the cli-bridge (ADR-094, update plan PR 3):**
  `scripts/mc_update_door.py`, served by `scripts/cli-bridge.py` under `/mc-update/*`: exactly
  five routes (`preflight`, `start`, `status`, `rollback`, `resume`), its own token
  (`X-MC-Update-Token`, `~/.mc/secrets/mc-update.token`), `409` managed install / target
  mismatch, `423` live or interrupted run, `429` start limit (`MC_UPDATE_MAX_STARTS_PER_DAY`, 3).
  The engine runs detached (`systemd-run --user` on Linux, double fork + new session elsewhere;
  `KillMode=process` / `AbandonProcessGroup` in the service units), its exit code in
  `~/.mc/update/bridge/`. Start routine: an interrupted run is resumed when the bridge starts and
  Docker answers; otherwise an orphaned drain is lifted (`mc_update.py drain-sweep`). `/ping`
  names `api_version`. `install.sh` sets the bridge up after a yes (`--bridge`, offered after
  install and update); on Linux it binds to the gateway of `mission-control_default`, points
  backend + worker there (`FREE_CODE_BRIDGE_URL`) and offers linger (explicit yes, sudo). A
  missing tmux is a warning now, not a crash. Tests: `scripts/tests/test_mc_update_door.py`,
  `backend/tests/test_install_bridge_setup.py`.
- **2026-10-19** — **Update engine core (ADR-094, update plan PR 2a):** `scripts/mc_update.py`
  (host, python3 standard library) is the one engine for terminal and the Settings button:
  phases `preflight → drain → fetch → verify_release → pull → backup → switch → up → verify`,
  an atomic journal per run under `~/.mc/update/journal/`, a `flock` lock with PID + start time,
  the resume rule (before `switch` → `aborted`; after → finish or go back), rollback R1 (old
  code, `.env` in place, fleet file, four checks against the old version), the four success
  checks with failures counted only after the backend's `start_period`, the real compose project
  name, pulls of `backend`/`frontend` only, the target tag's own engine from `switch` on, and the
  drain row `system_state.update_drain` (with expiry) the backend reads from PR 4c. Not wired to
  `install.sh` or the bridge yet (PR 2c / PR 3); R2 (database restore) is PR 2b, signature checks
  PR 6. Tests: `scripts/tests/test_mc_update.py` (CI job `mc-update`, Python 3.9 + 3.12).
- **2026-10-17** — **Any host uid on Linux:** the backend image starts as root only in
  `backend/docker-entrypoint.sh`, gives `mcuser` the host user's ids (`PUID`/`PGID` from `.env`,
  written by `setup.sh` on Linux; empty = uid 1000 as before, macOS/Windows unchanged) and drops
  to it with `setpriv` before migrations/server. Migration 0112 no longer touches the disk on a
  fresh database; the `~/.mc` core directories come from the boot step
  `services/mc_home_preflight.py` (in `prepare_process`, API + worker), which reports a
  non-writable `~/.mc` as one log line and `/health` `status: degraded` + `mc_home` instead of
  crashing. Guide: `docs/handbook/operations/platforms.md#host-user-id-linux-nas`.
- **2026-10-16** — **cli-bridge auth:** the host helper (`scripts/cli-bridge.py`) listened on
  `0.0.0.0` without auth (HTTP 18792 + WebSocket PTY 18793). It now requires `X-MC-Bridge-Token`
  on everything except `GET /ping`, binds `127.0.0.1` by default (`CLI_BRIDGE_BIND`), and creates
  its 0600 token file on first start. Backend side: `services/cli_bridge_auth.py`. Rollout
  backend-first: `docs/setup/cli-bridge-auth.md`.
- **2026-10-09** — **Stale thread messages no longer wake an agent (rule R-stale-messages-do-not-wake, ADR-071
  pull delivery):** `/me/poll` (source of the poll.sh/bridge "📬 … mc inbox" nudge) and `GET /me/inbox` share
  `routers/agents._pending_thread_messages`. Operator messages never expire. A system notice older than
  `agent_message_stale_after_seconds` (default 24 h) is never delivered — **an agent that was paused or blocked
  for more than 24 h misses old completion notices; the task state stays the source of truth.** A peer-agent
  message that old on a finished card (`task_status.FINISHED_STATUSES`) or closed thread is withheld: it never
  wakes the agent alone, is shown next to anything else delivered there, and comes back if the card is reopened.
  The ack cursor is caught up past a leading run of never-deliverable messages (own, briefing, unmentioned
  group post, stale notice), so unacked phantom backlog clears itself.
- **2026-10-07** — **playwright-mcp router (ADR-088 router step):** the playwright-mcp image's entrypoint is
  now `docker/playwright-mcp/router.mjs` (Node standard library): `/s/<token>/mcp` gets its own playwright-mcp
  child on the gateway's session address, `/a/<slug>/mcp` one on the agent address, `/mcp` stays the shared child
  on the legacy endpoint. Children start on first use (a session child only for a token the gateway knows),
  listen on 127.0.0.1 on a port no other child holds, stop after 30 min without an open request or via
  `DELETE /_router/sessions/<token>`, at most 16 session/agent children; the shared child never idles out and
  takes no slot. A child that dies aborts its open responses. Tokens never reach the log. No host port yet
  (harness wiring).
- **2026-10-07** — **Agent browser images (ADR-088 images step):** `cdp-browser` moves from the frozen
  `zenika/alpine-chrome` (Chromium 124) to a digest-pinned `debian:trixie-slim` with Debian's Chromium 154
  (SwiftShader WebGL), websocat as a checksum-verified static binary, `mem_limit: 2g`, `--window-size=1280,900`.
  `playwright-mcp` is built from `docker/playwright-mcp` (exact `@playwright/mcp@0.0.83`, no browser download,
  `WORKDIR /output` so named screenshots land in the shared folder) with `--viewport-size 1280x800`.
- **2026-10-06** — **Browser sessions, lifecycle (ADR-088 addendum, migration 0212):** loop
  `browser_session_lifecycle` in the background-services process: re-registers sessions after a gateway restart,
  opens an agent's working phase lazily at its first tab and ends it after 30 min idle (with its tabs), ends a
  head's session with its run, hard age limit, last image per session (`<browser_sessions_root>/<id>/last.jpg`,
  `GET /api/v1/browser-sessions/{id}/last-frame`, 30-day retention). Gateway: `/mc/sessions/<token>/snapshot`,
  `idleSeconds` per tab, `DELETE …?agent_tabs=1`. The shared Chromium stays always on.
- **2026-10-06** — **Browser sessions, foundation (ADR-088, S1, migration 0211):** every agent session and
  head run is to get its own browser area in the shared `cdp-browser`. New: table `browser_sessions` (owner
  agent or head run, `open → live → ended`, at most one open session per owner),
  `services/browser_sessions.py` (token = HMAC of the session id, never stored), `/api/v1/browser-sessions`
  (listing without token; open/end operator only). `cdp-gateway` gets a session register
  (`PUT/GET/DELETE /mc/sessions`) and the address `/s/<token>/` **next to** `/a/<slug>/`; everything created
  over the address belongs to the session; ending cuts its connections, closes its tabs and contexts. No
  caller in operation yet (harness wiring follows); invisible to the operator.
- **2026-09-10** — **Jarvis' voice model becomes a runtime binding (ADR-082):** `JarvisVoiceAdapter`
  in `HOST_ADAPTERS` (ADR-064-Muster) makes Jarvis switchable in the MC runtime picker like any
  other agents — until now `voice_worker/main.py` read the provider only from the container env
  (`VOICE_PROVIDER`/`VOICE_MODEL`, ADR-060). New wire protocol `"voice"` in
  `harness_compat.py` (`VOICE_RUNTIME_TYPES`, classified BEFORE `_OPENAI_TYPES` — otherwise
  `voice_openai` would slip through as a generic OpenAI provider and every OpenAI-speaking
  CLI harness would appear compatible). New route `GET /api/v1/agent/voice/config` (only harness
  `jarvis`, otherwise 403; never key material, fail-soft `{provider:"openai", model:null, …}`
  without a binding). `voice_worker/main.py::entrypoint()` pulls the binding before every call (LiveKit
  gives a fresh room per call → the switch takes effect without a container restart). Decision logic
  (`jarvis_core/voice_provider.py::resolve_voice_choice`) deliberately without a `livekit` import, so it runs
  in the normal backend test run (lesson 2026-08-21: ten worker tests were silently skipped before,
  because `livekit` is missing in the backend venv). Model switching runs via the already existing
  `PATCH /api/v1/runtimes/db/{slug}` + `mark_agents_for_sync` propagation (ADR-054/078) — no
  no new code needed once the adapter is registered. No migration needed (`agents.harness =
  'jarvis'` was already in the DB). Replaces the never-merged ADR-074 draft (PR #339).
  **Same-day follow-up:** OpenAI's new Live API (`v1/live/sessions`) is a disjoint
  wire protocol from Realtime (`gpt-live-*` models) — the binding now additionally carries
  `api: "realtime"|"live"` (`jarvis_core.voice_provider.classify_voice_api`, ONE rule for
  Backend + Worker). `voice_worker/main.py` gets an `_API_TRANSPORTS` registry (today
  only `realtime`); if the picker binds Jarvis to `gpt-live-*`, `entrypoint()` refuses that LOUDLY
  (Log + `POST /api/v1/agent/voice/unsupported-model` → Activity-Event
  `agent.voice_unsupported_model`) instead of failing with the wrong endpoint, and falls back to
  the env defaults. No live transport in this PR — the next one is a builder +
  a registry entry.

- **2026-09-10** — **GPT-Live-Transport, `_API_TRANSPORTS["live"]` implemented (ADR-083):**
  fills the slot ADR-082 deliberately left open — `_build_live_transport()` builds
  `GPTLiveModel` (OpenAI Live API, LiveKit-PR #7212, pre-installed by PR SHA in the consolidated
  `voice_worker/Dockerfile` (no separate test image). `delegation="responses"`:
  a backend model (default `gpt-5.6-luna`, its own env `JARVIS_LIVE_BACKEND_MODEL`, separate
  of `JARVIS_FRONTIER_MODEL`) calls the `@function_tool` methods as before — no rework of the
  ~20 tool handlers. Instructions split: short voice-layer persona (style/pace/laughter/
  tone-of-voice direction, no self-introduction ban) as top-level agent `instructions`, full
  procedure/honesty/`CONFIRMATION ECHO` rules in the backend `responses_options.instructions`.
  Situational greeting (`jarvis_core/voice_greeting.py`, livekit-free) instead of a numbers report,
  real time-of-day wording. Latency tuning after the operator's first call: 16s → ~3s
  (`reasoning=low`/`text-verbosity=low`/`service_tier=priority`/`max_output_tokens=400`,
  `delegation_latency_s` log). Typed `openai.types.beta.realtime.session.TurnDetection`
  fixes an independent regression finding in the realtime fallback
  (livekit-plugins-openai≥~1.7 rejects a dict). **Review fix (rev-490):** new seed runtime
  `voice-openai-live` (`gpt-live-1`) in `backend/config/runtimes.json` — without a manual binding
  in the runtime picker Jarvis stays on Realtime, even with this PR merged.
  `entrypoint()`'s guard now enforces a realtime fallback (not just an env re-resolve)
  when `api="live"` is bound but `GPTLiveModel` is missing on the image.

- **2026-09-02** — **One recipe model + recipe switcher (ADR-077, #388 Backend, #389
  Frontend):** Recipe = engine · start command (required) · port · topology (number of boxes).
  `local_recipes.topology` `{"nodes":1|2}` + `port` (Migration 0191, additiv). sparkrun ist
  no longer a concept: `services/sparkrun_manager.py`, `POST /runtimes/{id}/switch-recipe`,
  the `sparkrun_managed` gate and `SparkRecipeSwitcher.tsx` removed; old catalog rows
  are converted at startup (`repair_legacy_sparkrun_rows` → `vllm_docker`), never
  deleted. One interface for both switchers: `GET/POST /api/v1/hosts/{id}/recipes`
  (`routers/host_recipes.py` + `services/recipe_switcher.py`) — `fit`/`startable`/`running`/
  `reason` on the backend side, reasons as sentences, `HostRecipeSwitcher.tsx` only displays.
  `launch_command` required in the router (`_require_launch_command`), not as a DB NOT NULL.
  No new multi-host start code: MC talks only to the head; duo start until P3 = 409.
  Trigger: switcher silent (`sparkrun_managed`), `runtime_hosts` empty/without a write path,
  two-box recipe without a start command. Supersedes ADR-059 (process check stays).
- **2026-08-20** — **Multi-agent group chat V1, Sessions-UI (ADR-075, PR C):** Groups live
  in the existing `/sessions` page, not on its own island (lesson from the
  unused loops page). New under `frontend-v2/src/components/groupchat/`: GroupRow +
  AvatarStack (sidebar section GROUPS at the top, one state chip, waiting groups on top),
  GroupChatView (header with goal + ▶⏸⏹, round dividers via `brief_seq`, gate card),
  GroupMessage/RoundDivider (strictly achromatic — speakers carry no color),
  GroupStatusLine (truthful states including "Status unclear" when the stream is dead),
  GroupComposer (@-mention palette), GroupGateCard, ResultDocPanel (version pager per
  round), CreateGroupModal (only 2 required fields). Data hook `hooks/useGroupStream.ts`
  (SSE + polling safety net + seq merge), types `lib/groupTypes.ts`, `api.groups.*`.
  `MarkdownContent` extracted from ChatMessage (one renderer for both chats). i18n
  fully bilingual under `sessions.groups` (de + en, 76 keys).
- **2026-08-20** — **Multi-agent group chat V1, Round engine (ADR-075, PR B):**
  `services/group_runner.py` — GroupRunnerService (15s tick, Redis lock): parallel
  rounds (round 1 blind), timeout skip with an honest note, lead synthesis turn with
  forced format (the German keywords `ZIEL ERREICHT | WEITER | FRAGE AN OPERATOR`, parsed by `group_runner.py`), document snapshot per round
  (+unchanged note), cap cascade (circuit breaker → gate → goal →
  progress brake → max_rounds → max_duration → budget → human gate).
  `group_gate` approvals (Migration 0182: `approvals.board_id` nullable — groups are
  board-free), resolve twin in `routers/approvals.py`. Anti-ping-pong cap for
  agent mention chains in `agent_scoped` (live_max_turns_per_impulse). Endpoints
  start/pause/stop + rounds + document?version=n. Meetings officially DEPRECATED.
- **2026-08-20** — **Multi-agent group chat V1, Foundation (ADR-075, PR A):** A group =
  `Thread(kind="group")` + `agent_groups` + `group_members` (migration 0181). Scope via
  `thread_scope` (member hears AND replies, one rule), delivery mention-filtered
  (storm protection, structural), agent @-mentions are, in the reply path, resolved against the
  members, SSE channel `mc:events:group:{id}`. New: `services/group_service.py`,
  `routers/groups.py` (CRUD, messages, result document, eligible members).
  Result document skeleton under `references/groups/<slug>/result.md` (ReferenceFile on the
  lead). Round engine follows as PR B (`group_runner`), UI as PR C.
- **2026-08-16** — **Sessions-Chat-View: read-only transcript tailing + tmux input as
  zweite Surface (ADR-073):** `/sessions` gets a Codex/Claude-Code-web-style
  chat view **next to** the unchanged interactive TUI, instead of replacing it. New:
  `services/transcript_chat.py` (parser for Claude Code's live-written
  JSONL transcript + `ChatTailerManager` — 1s poll, refcounted across all open tabs,
  offset seeded synchronously at `acquire()` so that a first connect does not replicate the entire
  transcript as "live", binary byte reads against UTF-8 splits, dedup on
  top-level `uuid` as in `token_harvester`), `services/pane_state.py` (heuristic probe
  for permission prompts/menus that the transcript does not contain — no match =
  `unknown`, never guessed), `services/agent_chat_input.py` (input via the same
  Docker-exec-tmux-send-keys/host-pty-bridge channels as the existing live terminal,
  text and submitting `Enter` **always as separate frames**, otherwise the
  Claude TUI swallows the Enter as part of a paste), `routers/agent_chat.py` (`GET
  /agents/{id}/chat/history`, `GET .../chat/stream` SSE, `POST .../chat/input`,
  `POST .../chat/keys`, `POST .../chat/effort`, `GET .../chat/diff`), Frontend
  `components/chat/*` (ChatView, Composer, ApprovalCard, ToolRow, ThinkingRow,
  ToolGroup, SubagentGroup, StatusLine, ContextPanel, ChatOptionsSheet, PanelRail,
  DiffPanel, TerminalPanel, SessionSidebar) +
  `lib/chatTypes.ts`/`hooks/useChatStream.ts`.
  **`usage.components`** (`{input, cacheRead, cacheCreation, output}`) sits next to
  the summed `inputTokens` and carries the breakdown for `ContextPanel`
  (the popover behind the context ring). Fresh CLI status-line data wins
  over the transcript line: it describes a single turn, the status line the
  whole live window. If `components` is missing, the panel shows only used/free instead of
  inventing segments.
  **`capabilities`** (`{effortLevels, canSwitchEffort}`, from
  `agent_chat_input.effort_capabilities`) sits on the history response and builds the
  effort chip: only the reported list is rendered, so that a new
  CLI version changes a backend constant and not the UI. Host agents (Boss
  included) report an empty list + `canSwitchEffort: false` — the chip then only shows
  the level, instead of offering a picker that cannot work.
  The persistence semantics differ per level (low/medium/high/xhigh become
  the default, max/ultracode apply only to the session) — see ADR-073. **Boss privacy filter fail-closed**
  reuses `token_harvester._should_attribute_boss_path` (Boss' `~/.claude` shares
  with the operator's private sessions — every read error falls back to denied). **Recycler
  coupling:** chat input now also touches the agent recycler idle marker, otherwise
  the recycler killed running chat conversations with otherwise idle agents mid-turn
  (live-gate finding). **Context meter** prefers the CLI's own statusline state file
  (`docker/shared/statusline-mc.sh`) before the static model→window-size estimate.
  Adapter contract (session resolution+parser / tailer / input / pane probe) keeps the
  door open for further CLI harnesses (pattern like ADR-064/ADR-071); v1 only Claude Code
  (8 Docker agents + Boss), Hermes/Jarvis/Sparky honestly show "no transcript
  available". Additive, no existing dispatch/terminal path changed — rollback =
  PR revert. Onboarding: `~/.claude/skills/mc-chat-cli-adapter/SKILL.md`. ADR-073.

- **2026-07-28** — **ChatAdapter contract for the team chat (ADR-072):** The team chat becomes channel-neutral, so that a second channel (Slack) can be placed next to it without touching the shared logic. New: `services/chat_adapter.py` (protocol + registry + switch `CHAT_CHANNELS` + catalog — same pattern as `HOST_ADAPTERS`/ADR-064), `chat_outbound.py` (skip rules including loop protection, sender resolution, ping rule, quiet hours, fan-out across all active channels), `chat_inbound.py` (routing decision: known room → its thread, unknown room → ask instead of guess, no room → DM with Boss; `INBOUND_MESSAGE_KWARGS` carries the loop protection), `chat_rooms.py` (fan-out for task-done + 30-day purge), `chat_telegram.py` (`TelegramChatAdapter`). **Sender identity is a concept of its own** — the neutral pipeline passes `ChatSender(kind, display_name, agent_id)` through; a channel without `capabilities.sender_identity` (Telegram: a single bot) visibly degrades it to a prefix, never loses it. Rewired (no behavior change): `messaging.post_message` mirrors via `chat_outbound.mirror_message_to_all`, `task_lifecycle`/`routers/tasks`/`routers/agent_task_status` call `chat_rooms.handle_task_done`, `main._telegram_topic_purge_loop` calls `chat_rooms.purge_rooms_tick`. New TCK `backend/tests/test_chat_adapter_tck.py` parametrized over the registered adapters, with a mandatory harness per channel (`tests/chat_harnesses.py`) — a registered channel without a harness turns the suite red. Telegram behavior unchanged, all existing Telegram tests untouched and green. ADR-072.

- **2026-07-22** — **W2.1 Delivery Foundation — native turn signals, pull-based delivery, adapter TCK (ADR-071):** Three-stage foundation for safe delivery, byte-identical fleet. (A) claude-code hooks (`UserPromptSubmit`/`Stop`) write `<epoch> submit|stop` into `~/.turn-signal`; `detect_turn_state` reads them first (`TURN_SIGNAL_MODE=auto`), pane scraping remains the REQUIRED fallback (`Stop` does not fire on interrupt/crash → `crashed` is scrape-authoritative). (B) `mc inbox` nudge + pull delivery. (C) 4-function adapter contract (`detect_turn_state`/`paste_and_submit`/`verify_paste`/`detect_pane_ui`) with a signal hierarchy (native signal → structured output → pane scraping+fixtures), new golden-fixture TCK `backend/tests/test_adapter_tck.py` (parametrized over `backend/tests/fixtures/panes/<cli>/` — connecting a new CLI = adding fixtures, the suite runs along automatically), fixture recorder `tools/record-pane-fixtures.sh` (records panes live from containers), byte-identity guard for the two hand-maintained lib copies (`docker/mc-agent-base/lib/` + `docker/mc-claude-agent/lib/`). The TCK immediately uncovered a real scraping gap: claude-cli 2.1.x renders the input box with a bare `❯` even mid-turn, so the idle check in scrape mode classifies an active turn as `idle` (masked in prod by the phase-A signal) — encoded as `xfail(strict)`, the fix belongs in `turn-state.sh`. Contract + onboarding checklist: `docs/adapters.md`. ADR-071.

- **2026-07-11** — **Benchmark Studio vertical + core building blocks (ADR-070, PRs #97/#101/#105):** Complete LLM capability demo chain in MC. (1) `x_publisher.post_media()` (tweepy media upload, `media_paths[]`, core). (2) mc-playwright `/record` (HTML/URL→webm via Playwright) + `/compose` (N videos→grid via ffmpeg), ffmpeg into the image, `mc_shared_deliverables` mount ro→rw. (3) Core table `prompt_templates` (migration 0153, generic prompt library, CRUD `/api/v1/prompt-templates`). (4) Vertical `bench_studio`: core tables `bench_challenges`+`bench_entries` (migration 0154, `task_id ondelete=SET NULL`), orchestrator state machine (`generating→rendering→composing→review→drafted→published`), router `/api/v1/bench/*` (5 endpoints, operator JWT), studio page `/bench` (challenges + prompt library, 5-s polling), DraftDialog, flag `benchStudio` (strippable). (5) `x_post_resolved_hooks` (new registry in `verticals/hooks.py`) so that the vertical can flip the challenge status without the core importing the vertical (ADR-044 coupling direction). `task_done_hooks` ungated from the `pipeline_id` gate (bench agent tasks have no pipeline; hooks self-filter). Two generation paths: Spark direct (vLLM `/chat/completions`, usage metrics) + fleet dispatch (normal agent task via `auto_dispatch_task`, artifact collection via task_done hook). Draft idempotency 409 guard + pipeline reuse. Inbox ApprovalCard: x_post preview with media. Publish part unchanged approval + ContentPipeline (ADR-065, no second lifecycle). Known design gaps: crash-recovery gap in rendering/composing (operator reset via rerender), theoretical race window in the 409 guard, expired-pending blocks re-draft. ADR-070.

- **2026-07-10** — **Agent Onboarding Wizard + Generic Host-Agent Provisioning (ADR-063):** Replaces the three old create modals (cli-bridge quick create, legacy gateway dialog, ad-hoc host flow) with a single `frontend-v2/src/app/agents/wizard/` wizard that creates every runtime via `POST /agents` with create-time `harness`/`scopes`/`soul_md`/`skill_filter`. New side-effect-free live preview `POST /agents/preview-soul` renders SOUL.md.j2 against a transient, non-persisted `Agent` object (no DB write while typing). New generic staging service `services/host_provisioning.py` renders `.plist`+`run.sh`+`agent.env` to `~/.mc/agents/<slug>/` for arbitrary host-runtime agents (Hermes' dedicated `bootstrap_hermes_agent` path stays unchanged for `runtime_type=="hermes"` — the new service is the fallback for everything else); the `launchctl` load stays gated behind `settings.host_agent_autoload_enabled` (default off) — staging and loading are deliberately two separate, individually approvable steps. **Race fix:** `create_agent` previously did not exclude `host` from `_provision_agent_background` — the no-op host branch in `provisioning.py` wrongly flipped `provision_status` to `"provisioned"` before the wizard had even issued its explicit `POST /provision` call; `host` is now in the exclusion list next to `free-code-bridge`/`manual`. Verified: the Boss's own agent-create path (`agent_scoped.py`) can never set `agent_runtime` (schema default stays `cli-bridge`) — the fix does not affect it. New runtime-aware readiness endpoint `POST /agents/{id}/health-check` (cli-bridge: helper reachability + heartbeat; host: `last_seen_at` freshness) replaces the synchronous trigger dry run that was dropped with the gateway (ADR-039). **Frontend fix:** `ReviewStep` previously discarded the rotated token response returned by `provision()` and kept showing the dead create-time token — the fresh token is now adopted into the wizard state. ADR-063.
- **2026-07-10** — **jarvis_core + Jarvis Telegram inbound (ADR-061):** Jarvis becomes channel-agnostic and mobile. New repo-root package `jarvis_core/` bundles the persona previously wired into the `voice_worker` (`persona.py`: `PERSONA_CORE` + `VOICE_ADDENDUM`/`TELEGRAM_ADDENDUM`, `build_instructions(channel, briefing_ctx)`), channel capabilities (`channels.py`: `VOICE`/`TELEGRAM` with `supports_cards`/`supports_graph_highlight`), provider-neutral tool specs with channel degradation (`tools.py`: `ToolSpec` + handler `(client, channel, **kwargs)`, `openai_tool_schemas`, `dispatch`; `show_*` pushes a card on the desk, text/link on Telegram; `highlight_graph` voice-only → `desk_only`), the HTTP tool client moved via `git mv` (`mc_client.py`) and a text brain (`brain.py`: `JarvisBrain` with an OpenAI function-calling loop over `httpx` — no new dependency — plus `transcribe_audio` for ogg/opus directly, no ffmpeg). `voice_worker/main.py` is now a thin wrapper (12 `@function_tool` methods delegate to the shared handlers with `channel=VOICE`; behavior identical, all voice tests green). **Telegram inbound:** `services/telegram_bot.py` subscribes to `message` updates (getUpdates polling only started when gated) + `get_file_bytes()`; `services/jarvis_telegram.py::JarvisTelegramHandler` with a **hard chat_id gate** (only `settings.telegram_chat_id`, otherwise logged+ignored, never a reply to strangers), text and voice flow (voice note → download → OpenAI transcribe → brain; the transcript is prepended to the reply), conversation history per chat in Redis (20 messages, TTL 24h). Tool calls run via the agent-scoped API path with the Jarvis token (no auth bypass, no direct DB). **Feature gate** `JARVIS_TELEGRAM_ENABLED` (default false) + `OPENAI_API_KEY` + `JARVIS_AGENT_TOKEN` — otherwise behavior exactly as before (only approval URL buttons). **Deploy:** voice-worker build context raised to the repo root (Dockerfile copies `jarvis_core/` into the image); backend keeps context `./backend` (GHCR path) and gets `jarvis_core` as a live mount `./jarvis_core:/app/jarvis_core:ro` (like templates/docker), import lazy+gated. New settings `jarvis_telegram_enabled`/`openai_api_key`/`jarvis_text_model`/`jarvis_stt_model`/`jarvis_agent_token`/`mc_backend_url`. Tests: `test_jarvis_core_tools.py`, `test_jarvis_brain.py`, `test_jarvis_telegram_handler.py`. ADR-061.
- **2026-07-10** — **Voice provider switch to OpenAI Realtime, xAI fallback (ADR-060):** `voice_worker/main.py::_build_realtime_model()` picks the realtime LLM via the `VOICE_PROVIDER` env var (default `openai`, instead of hard-wired xAI): OpenAI path via `livekit.plugins.openai.realtime.RealtimeModel` with `VOICE_MODEL` (default `gpt-realtime-2.1`) + voice `marin`; xAI path kept unchanged (`VOICE_PROVIDER=xai`, voice `ara`) as a fallback for an OpenAI outage. `turn_detection` stays a provider-independent module constant (`_TURN_DETECTION`) — both plugins accept the same `server_vad` dict structure. Fail-fast `RuntimeError` with clear instructions when `OPENAI_API_KEY`/`XAI_API_KEY` is missing for the chosen provider (instead of a cryptic error deep in the LiveKit connect). `requirements.txt` installs both extras (`livekit-agents[openai,xai]~=1.5`); `docker-compose.yml` voice-worker gets `OPENAI_API_KEY`, `VOICE_PROVIDER`, `VOICE_MODEL` env passthrough, `VOICE_VOICE_ID` default set to empty (the provider now determines the default). ADR-060.
- **2026-07-07** — **HostHarnessAdapter — generic host-agent runtime layer (ADR-064, originally created as 060):** Fixes the problem
  that Hermes' runtime binding was purely cosmetic — `agent.env` received `OPENAI_BASE_URL`/`OPENAI_MODEL`
  correct, but the Hermes binary reads only `~/.hermes/config.yaml`, never env vars, so it ran permanently
  on `ollama-cloud` instead of the bound Spark runtime. New `backend/app/services/host_harness_adapter.py`:
  `HostHarnessAdapter` protocol + `HOST_ADAPTERS` registry + fully implemented `HermesAdapter`
  (`build_agent_env`/`bootstrap` delegate to existing Hermes bootstrap functions, `reload` to the
  existing `_host_agent_lifecycle` SSH path, `sync_host_agent_model()` rewrites only `OPENAI_*`,
  `MC_AGENT_TOKEN` is preserved). `scripts/hermes-config-patch.py` patcht `model.provider=custom` +
  `base_url`/`default` from the `OPENAI_*` env vars into `~/.hermes/config.yaml` (guard on missing vars,
  idempotent); `docker/hermes/entrypoint.sh` calls the patcher on every (re)start after `source agent.env`.
  Provisioning dispatch (`routers/agents.py`) replaces the hard `runtime_type == "hermes"` branch
  with `get_adapter(harness)` + an `is_compatible()` gate (400/422). `runtime_propagation.mark_agents_for_sync`
  (ADR-054) no longer skips host agents with an adapter — idle agents are pulled along via
  `sync_host_agent_model()` + `adapter.reload()`, busy agents stay until the next
  watcher tick `pending_runtime_sync`. **Amendment to ADR-029:** `single_instance` means "no
  parallel instance", not "no rebinding" — `agent_runtime_switch._is_host_inplace()` routes
  host agents with an adapter to a sequential in-place switch (kill → agent.env anew → reload,
  never two processes at once) instead of the hard 422; the block remains only for a
  second/adapterless agent on the same `single_instance` runtime. `ollama-cloud` registered as a
  regular `cloud` runtime (normal switch target). Deliberately not part of this round: no
  LiteLLM/protocol shim (the harness chooses the protocol, does not translate), `ClaudeCodeHostAdapter` only
  designed (`get_adapter("claude")` → `None`), Boss completely untouched. ADR-064.
- **2026-07-06** — **Solo-capability-aware recipe switching (ADR-059):** Fixes the "engine unreachable" incident when switching recipes to `@eugr/qwen3.6-35b-a3b-fp8` (tp=2 on the 1-GPU Spark). `sparkrun_manager.list_recipes()` now parses `tp`/`nodes` from `sparkrun list` and computes `solo_capable` against the real GPU count determined via `get_host_gpu_count()` (`nvidia-smi -L | wc -l`, host-scoped ADR-048). `switch_recipe()` aborts multi-node recipes BEFORE the evict (`runtime.recipe_switch_rejected` event) and injects `--tensor-parallel <host_gpu_count>` for pure TP overages (`build_launch_command(..., tp_override=...)`) instead of relying on `--solo` (which only controls the Ray bootstrap, never the tp value). Second, independent fix for the same incident: `runtime_manager.start_runtime()` gets a second post-launch check `verify_spark_vllm_process_started` (`docker top` scan for a real `vllm serve` process) — closes the gap where a container can be "running" (PID1 `sleep infinity`) while the injected vLLM process crashed long ago, and sparkrun never reports it because of `--no-follow`. Frontend `SparkRecipeSwitcher` shows tp/nodes badges and disables non-solo-capable recipes. Verified as a side finding: the agent restart propagation path (`runtime_propagation.py`) can structurally never hit a sparkrun container (the container name comes only from the agent slug) — assertion + regression test as a tripwire; the `docker restart` that reset the sparkrun container during the incident came from the manual `/runtimes/{id}/restart` button, not from the propagation. ADR-059.
- **2026-07-05** — **Engine Control v0: autostart flag via SSH (ADR-057):** First building block of Cockpit v2 ("MC follows the engine" → "MC controls the engine"). New columns `runtimes.autostart_supported`/`autostart_flag_path` (migration 0146, additive, default off) — the operator sets them at runtime via `PATCH /runtimes/db/{slug}` or the UI, never seeded. `services/runtime_autostart.py` runs `test -f`/`touch`/`rm -f` via the existing `runtime_manager._ssh_run()` + host registry resolver (`host_id` → `hosts`, ADR-048) — no second SSH implementation, no separate host/user field per runtime. `GET/POST /runtimes/db/{slug}/autostart` (on-demand, not part of the 90s watcher cycle, ADR-054 precedent): POST touches/removes the flag file and reads it back for verification, emits `runtime.autostart_changed`; an unreachable host returns `enabled: null, reachable: false` or, on POST, a 502 with a clear message instead of a stack trace. Frontend `AutostartToggle.tsx` on the `/runtimes` card (only if `autostart_supported=true`): 3 states on/off/unknown, disabled for an unknown host, no optimistic UI. ADR-057.
- **2026-07-05** — **CLI tool updates from the user's perspective (ADR-058, migration 0147):** `docker/cli-versions.json` becomes the single source of truth for the target versions of the three agent CLIs (`openclaude`/`claude`/`omp`), read by `build-agent-images.sh` (build args) and `services/cli_versions.py` (actual state via OCI labels `mc.cli.name`/`mc.cli.version`). `services/cli_update_check.py` periodically checks (6h, npm/GitHub releases) for new versions, no auto-update. A UI click on `/runtimes` → CLI tools triggers `services/cli_update_runner.py`: bump manifest → build via `cli-bridge.py` `POST /agent-images/build` on the host (Docker socket proxy rule `BUILD: 0`, ADR-047) → on failure manifest rollback, on success rolling recreate of the affected harness agents (idle immediately, busy → `agents.pending_recreate`, handled by the next runtime watcher tick — ADR-054 propagation mechanism reused). New API `/api/v1/cli-tools`, new frontend section `CliToolsSection` on `/runtimes`. Deliberately not v1: GHCR publish, auto-update policy, changelog display.
- **2026-07-05** — **Human-simulating E2E toggle (migration 0142):** The task form gets the toggle pill »E2E test« (`tasks.e2e_test_required`) — after review approval the task goes through the existing `user_test` gate even WITHOUT subtasks/needs_browser; the tester agent drives real user flows via the Playwright MCP (`browser_navigate/click/type/snapshot`, screenshots inline). Two legacy bugs were fixed along the way: (1) **`handle_test_handoff` passed the string `tester` to `find_agent_by_role`, which calls `role.value` → EVERY test handoff had always crashed silently** (try/except warning), so user_test tasks never got a tester — now `AgentRole.TESTER` + regression test; (2) the tester directive (`_build_test_message`) hardcoded the dead `dev-browser` CLI heredoc — now the Playwright MCP flow, consistent with SOUL.md. Fail-loud: an explicitly requested E2E without an available tester agent → `blocked` + operator blocker comment instead of a silent skip (the implicit gate keeps the legacy behavior).
- **2026-07-05** — **GitHub connection as a first-class connector (ADR-055):** New central resolver `services/github_config.py` resolves owner + token (vault keys `github_owner`/`github_token` > env `GITHUB_OWNER`/`GH_TOKEN`, 30s TTL cache, invalidation on vault writes) — the module constant `git_service.GITHUB_OWNER`, which was frozen at import, and the one-time auth flag are gone: `_ensure_git_auth` rewrites `~/.git-credentials` when the token changes and injects the resolved token into every `gh`/`git` subprocess env (a UI rotation takes effect immediately, without a restart). Visibility: `GET /repos/github-status[?probe=true]` (sources + live check of login/owner/rate-limit), `PUT /repos/github-config` (admin, vault upsert; `""` deletes → env fallback), settings section **GitHub** (status card + Test connection), optional Connect-GitHub step in the setup wizard, onboarding banner on `/repos`, interactive owner/token prompt in `install.sh` (token no-echo). Startup seed extended (`GITHUB_OWNER` → vault, cache priming for sync render contexts); `github_visibility_monitor` now loops instead of giving up at boot and activates live as soon as an owner is configured. The secrets API invalidates the resolver cache on `github_*` writes; provider templates extended with `github`. Docs: `docs/setup/github.md`. ADR-055.
- **2026-07-05** — **Runtime Watcher & Model-Propagation (ADR-054, supersedes D-22):** `services/runtime_watcher.py` singleton loop (90s default) probes enabled probeable runtimes (`vllm_docker`/`lmstudio`/`openai_compatible`/`unsloth`) via `/v1/models`, publishes live status to Redis (`mc:runtime-live:{slug}`), and confirms model drift with two consecutive identical probes before persisting `model_identifier` + invalidating the resolver cache + emitting `runtime.model_changed`. `services/runtime_propagation.py` syncs bound cli-bridge agents: idle agents get `sync_docker_agent_files()` + a plain `docker restart` (re-bootstrap, **not** `respawn_window_only` — that would keep the stale tmux env); busy agents stay `pending_runtime_sync` until the next watcher tick (Migration `0141`). Circuit breaker after 3 failed syncs (`agent.model_sync_failed`). New routes: `GET /runtimes/live-status`, `POST /runtimes/probe-endpoint` (wizard backend), `POST /runtimes/db/{slug}/sync-agents` (force), `GET /agents/{id}/runtime-switch-progress` (stepper: `rendering → restarting → waiting_healthy → done|rolled_back`). `/runtimes` cockpit: live-dot, "Engine serves" model, drift/pending badges, force sync, guided Add-Runtime wizard. omp provider renamed `qwen-spark` → `mc-openai`; seeds ship `model_identifier: null`. ADR-054.
- **2026-07-04** — **Unified repo selection in the task form (ADR-052):** `tasks.repo_id` (migration 0139) — ad-hoc tasks pick their repo from the registry (precedence task > project > mc-workspace for clone AND rule injection; a clone failure blocks, as with the project repo). `POST /repos/new` as the single creation path (private + initial commit + registered). `use_separate_repo` deprecated: it now registers its repo as well (no shadow repos). `git-info` returns `repo_id`+`has_rules` → rules badge in the form; a project without a repo can link an existing registry repo. The scheduler passes `project_id`/`repo_id` from job templates through (it previously dropped them silently). ADR-052.
- **2026-07-04** — **Loops L1 (ADR-051):** Result-driven task loops as a **meta-controller over normal tasks** — in each round `services/loop_runner.py` (singleton, 30s tick, per-cycle Redis lock) creates a normal parent task (board-lead-first via `create_task_internal`) and evaluates its outcome: circuit breaker (default 2 failed rounds → paused + `loop_gate` approval with Telegram quick-resolve), stop conditions (max_rounds, max_duration, »BACKLOG EMPTY« reflection), optional human gate (`human_every_n_rounds`, default 0 — the operator's decision: gates only on problems/merges), otherwise the next round with report continuity (last 3 round reports in the brief). Tables `loops`+`loop_rounds` (migration 0138), API `/api/v1/loops` (CRUD + start/pause/stop, 1 active loop per board), frontend `/loops`. The task delete endpoints release the new nullable loop FKs. L2 (Telegram reports, schedule trigger, project/tag backlogs), L3 (token budget via cost_collector revival), L4 (lessons) follow. ADR-051.
- **2026-07-04** — **Repos Registry (ADR-050):** GitHub repos become first-class: new table `repos` (migration 0137, `full_name` canonical `owner/name`, `rules_md`, `source`, `is_active`) + `projects.repo_id` FK with backfill from the legacy strings. **Per-repo working rules** flow automatically into every worker directive (`task_context_builder` resolves the repo via `repo_id`/legacy name → `dispatch_message_builder` appends "Repository working rules — BINDING" to the git section). Legacy sync contract: `services/repo_registry.apply_repo_link` keeps `github_repo_url/_name` consistent — all clone/PR/merge flows unchanged. API `/api/v1/repos` (CRUD, `gh repo list` import, sync, link/unlink; delete NEVER deletes on GitHub), frontend page `/repos` (list, rules editor, import dialog). Bugfix along the way: `init-repo` wrote `github_repo_name` without the owner prefix → broke `gh --repo` calls. ADR-050.
- **2026-07-02** — **Host registry (ADR-048):** Generic multi-host control plane instead of a new runtime_type per box. New table `hosts` (migration 0133, kind `ssh`/`flask_wol`/`local`) + `runtimes.host_id` FK; `services/host_resolver.py` with a 4-step back-compat chain (host_id → legacy `runtime.host` → `settings.dgx_ssh_host` → None); `runtime_manager` now works only with `ResolvedHost` (`_ssh_run` host-parameterized, `get_spark_metrics()` → `get_host_metrics(host)`, eviction host-scoped); idempotent bootstrap seed (dgx-spark/porsche), fresh install without a GPU host = 0 hosts, 0 errors; `routers/hosts.py` CRUD+metrics + Spark metrics alias; frontend `/runtimes` with a hosts section + `HostMetricsBar`. Legacy runtime fields deprecated, wave 3 (placement/scheduler) deliberately parked. ADR-048.
- **2026-07-02** — **Docker socket proxy (ADR-047):** The backend now talks to Docker only via `DOCKER_HOST=tcp://docker-socket-proxy:2375` (tecnativa/docker-socket-proxy, API whitelist: containers/images/networks/volumes/exec/info+POST; build/swarm/system blocked). Socket mount + `group_add: "0"` removed from the backend. Also: compose profiles `voice` (livekit, voice-worker) + `browser` (mc-playwright, playwright-mcp) — the default boot is the lean core (6 services); the omp bridge sends heartbeats (daemon thread, working/idle from the task lock); `approvals.agent_id` nullable + board archiving frees the slug (migration 0132); `scripts/demo-seed.py`.

- **2026-07-02** — **Vertical modules (ADR-044)**. New `app/verticals/` package with pkgutil discovery (`register_all`) + hook registry (`app/verticals/hooks.py`) as the only vertical→core coupling. First vertical `news_studio` extracted (7 routers + content_agent callback + 10 services; frontend `src/verticals/news-studio/` with its own types/api, sidebar gating via `src/lib/verticals.ts`). Models + migrations stay in the core. The public release strips the vertical (release/internal-paths.txt + flag flip). Verified: boot with/without the package (416/349 paths), export backend boots, Next build of the export green, backend 2518 + frontend 93 green. ADR-044.
- **2026-07-02** — **Open-source release preparation (ADR-043)**. Fresh-history release process via `scripts/release-public.sh` (internals strip + zero-grep gate + Gitleaks gate). Identity/path contract via env: `OPERATOR_NAME` (templates render `{{ operator_name }}`), `GITHUB_OWNER`, `TELEGRAM_CHAT_ID`, `NEWSLETTER_BRAND`, `NEWS_REPO_PATH`, `HOST_SSH_USER`, `MC_OWNED_REPO_PREFIXES`, `MC_REPO_PATH`, `HOST_UID`, `LIVEKIT_NODE_IP`; host paths via `HOME_HOST` (`settings.home_host`), repo path via `settings.mc_repo_path` (force-recreate/runtime switch/compose renderer). Machine mounts → `docker-compose.override.yml` (example file), Caddy ships only `:80` (TLS via `caddy/Caddyfile.tls.example`), `pg_hba.conf` set to scram-sha-256, setup.sh GNU/BSD-portable (writes + backfills HOST_UID/MC_REPO_PATH), real `DB_PASSWORD` removed from `tools/generate-agent-map.py`. LICENSE (Apache-2.0) + CONTRIBUTING + SECURITY + English README. Migration 0095 seeds the Hermes workspace via `_home()`. Time-bomb fix test_model_prices. Backend 2467 green, frontend 93 green. ADR-043.
- **2026-07-01** — **omp runtime type — clean-stream headless agent (ADR-045)**. Third harness image type `mc-omp-agent:latest` next to `mc-claude-agent` (native claude) and `mc-agent-base` (openclaude). An agent (Sparky first) can be switched to `runtime_type = "omp"`: it appears in `/runtimes`, is switchable via the standard `switch_agent_runtime` path, and runs headless via `docker/omp-bridge/bridge.py --serve` (persistent poll→omp→lifecycle driver, `omp -p --mode json` as a short-lived subprocess). Closes the silent-abort gap: the deterministic NDJSON classifier (`classify`/`decide_lifecycle`) maps every run terminally to `mc ack` / `mc finish` / `mc blocked` — no task stays `in_progress`. **Routing (no token duplicate):** `compose_renderer.pick_image_for_runtime` → `mc-omp-agent:latest`; `internal.build_runtime_env` `omp` branch → `OPENAI_BASE_URL`+`OPENAI_MODEL` (no anthropic tokens); `docker_agent_sync` unchanged (the non-anthropic slug `omp-qwen` takes the OpenAI branch). **Readiness:** `wait_for_agent_healthy(ready_signals=("OMP_BRIDGE_READY",))` scrapes the window-0 pane on both switch paths (also cross-image, where `respawn_mode=False` would otherwise falsely return `docker inspect …==running`). **Config:** the entrypoint renders omp's `models.yml` (`qwen-spark` provider, `auth: none`) from `OPENAI_BASE_URL`/`OPENAI_MODEL`. Registration: idempotent seed `omp-qwen` in `backend/config/runtimes.json` + `docker/omp-bridge/register-omp-runtime.sh`. All production actions (image build, registration, switch) GATED. Tests: `backend/tests/test_omp_runtime.py` (12) + `docker/omp-bridge/tests/test_serve_loop.py` (7) + `test_bridge.py` golden (17). Design: `docs/plans/omp-runtime-design.md`.
- **2026-07-01** — **Lifecycle safety watchdog — silent-abort auto-block (ADR-046)**. Closes the silent-abort bug: an agent acks a task (`in_progress`, `ack_at` set) and then goes silent without ever sending a terminal `PATCH` (review/blocked/failed) → the task hangs `in_progress` forever. **New check** `task_runner._check_stuck_in_progress` (peer of `_check_stale_in_progress`, runs in the 60s tick AFTER it so that tiered recovery acts first). **Prime-directive-safe by design:** (guard 0) only `agent_runtime=='cli-bridge'` — the only runtime that stamps `last_task_activity_at` *during* work (poll.sh bug 13); host/manual/claude-code are hard-skipped. Liveness delta: `last_seen_at` fresh (wrapper alive) AND `last_task_activity_at` stale beyond `stuck_block_minutes` (runtime-aware default 25min claude / 45min slow-local, per-agent override FLOORED at `max(role_idle, 20)`). Corroboration (no agent TaskComment in the window) + staged (tick 1 nudge, tick 2+ block via a `≥2`-tick Redis counter). **Block action:** `apply_terminal_unassign(…, "blocked")` (assignment stays → resumable, lock free, `run_state='blocked'`) + `blocker_decision` approval (Telegram push) + `emit_event(task.status_changed, severity=warning)`. Idempotent via `RedisKeys.task_runner_stuck_block*` (24h) + DB fallback (pending-approval recheck). Kill switch `config.lifecycle_watchdog_enabled`. Host coverage is deliberately deferred (it first needs the bug 13 working heartbeat in `boss-host/poll.sh`). Files: `services/task_runner.py`, `redis_client.py`, `config.py`, `tests/test_stuck_in_progress_watchdog.py` (24 tests, incl. FP regression host/slow/healthy/dead-process). ADR-046.
- **2026-06-24** — **`unsloth_porsche` — power-managed runtime (PORSCHE) + Wake-on-LAN + runtime readiness dispatch gate (ADR-042)**. PORSCHE (Windows box, local unsloth OpenAI server) becomes a full LLM runtime to which agents bind via `runtime_id` — like the DGX, except that the box **sleeps** when idle. **Own `runtime_type` instead of extending the DGX `unsloth` branch** (zero DGX regression risk). **Control plane:** Flask `:5555` (`POST /powershell`, `GET /health`) + OpenAI health `/v1/models` instead of SSH/tmux — new helpers `_porsche_reachable`/`_porsche_powershell`/`_porsche_default_stop_command` + one `unsloth_porsche` branch each in `get_runtime_state`/`start_runtime`/`stop_runtime`/`restart_runtime` (`services/runtime_manager.py`). **Demand-driven power lifecycle:** WoL only wakes the box (cheap), the model loads on demand via start (warmup ~1–3 min) → GPU/VRAM/power only when in use. State mapping: `:5555` off → `stopped`/`asleep`, up but `/v1`≠200 → `stopped`/`booted_no_model`, `/v1/models`=200 → `ready`/`serving`. **New runtime fields** (migration 0130, all nullable/default-off): `control_url`, `wol_mac_address`, `power_managed` — on the `Runtime` model + `RuntimeCreate`/`RuntimeUpdate` + `to_registry_dict`; seed in `runtimes.json` as `enabled=false` (TODO placeholders for port/model/`launch_command`). **Wake flow** (the backend cannot send L2 broadcasts from Docker): `POST /api/v1/runtimes/{id}/wake` → `runtime_manager.wake_runtime()` writes the trigger file `~/.mc/wake-requests/<slug>.request.json` (`{slug, mac, ip, broadcast, requested_at}`), a host-side launchd watcher calls `~/.claude/skills/wake-porsche/wake_porsche.py`; the endpoint is hard-gated on `power_managed` (400/404). **Runtime readiness gate** (`services/runtime_readiness.py`): consulted in `operations.check_dispatch_allowed` (step 3.5, new optional `session` param; all 6 push call sites/5 files supply it) + `routers/agents.py::agent_poll` (only a fresh inbox claim). **Applies exclusively to `power_managed`-bound agents** — `runtime_id` NULL / not power-managed / kill switch `enable_runtime_readiness_gate=false` → immediate early return; every other agent (24/7 cli-bridge, host, DGX, cloud) runs the unchanged path. Readiness is Redis-cached for ~15 s (no hammering of `:5555`), **every error fails OPEN** (a gate bug can never stall the fleet). A sleeping box → the task stays parked (inbox, `dispatched_at` unset) until `ready`. **Default is manual waking**; auto-wake-on-dispatch + periodic background probing deliberately rejected/deferred. **Security:** runtime DB writes (`launch_command`/`control_url` → PowerShell/POST) are admin-only (`require_role(Role.ADMIN)`, previously `require_user`) + `control_url` validated to `http(s)://` → RCE/SSRF vector closed; `:5555` auth remains an open PORSCHE-side operational item (firewall/shared secret recommended). **Config:** `porsche_lan_ip`/`porsche_mac`/`porsche_broadcast`/`porsche_control_url`/`wake_request_dir`/`enable_runtime_readiness_gate`/`runtime_readiness_cache_ttl`. **Migration:** 0130 (3 runtime columns). **Tests:** `test_runtime_manager_porsche.py`, `test_runtime_readiness_gate.py`. Design doc: `docs/plans/2026-06-24-porsche-unsloth-runtime-design.md`.
- **2026-06-18** — **MC Files System — portable, runtime-aware file access (ADR-040)**. New global `/files` page + portable filesystem layer that fixes the mobile bug (the folder icon ran `open -R` on the Mac Mini, never on the phone) and makes MC reusable. **Backend:** `services/fs_roots.py` (SSoT of the browsable `~/.mc` roots; `secrets`/token config/`browser-profiles`/`logs`/`backups` hard-excluded), `services/fs_service.py` (ONE sandboxed access with one containment guard `safe_join` against `..`/symlink escape/NUL + runtime-aware `resolve_deliverable`, which consolidates the two resolver copies from `deliverable_fs_resolver`+`tasks.py` and drops the `.mc-deliverables` hyphen landmine), `models/file_index.py` + `services/file_indexer.py` (capture-at-write + background walk; only a listing/search accelerator, bytes are always streamed live), stable `agents.slug` column (before_insert, rename-proof), `routers/files.py` (`/api/v1/files/roots|list|search|content|meta|open|reindex`; native open capability-detected via TCP probe `:8765`). **Portability:** `HOME_HOST→settings.home_host` (default `Path.home()`, fail-loud warning), `PUBLIC_HOST`/`EXTRA_CORS_ORIGINS` instead of the hardcoded Tailscale IP `<tailscale-ip>` (CORS + 2 Telegram phone links). **Frontend:** `/files` page (root selector + browser table + preview panel), `api.files` namespace, `FilePreview` renders Markdown rich + download everywhere, `isHostPath()` guessing removed → backend flags `reachable`/`native_open_available` (the Finder button hides itself on mobile). **Deliberately deferred:** physical deliverable layout normalization (host workers to `<slug>/<task_id>/`) — touches high-risk dispatch + the `mc` CLI + file migration; the resolver already handles both layouts uniformly. Spec: `docs/superpowers/specs/2026-06-18-mc-files-system-design.md`. Migration 0129 (file_index + agents.slug).
- **2026-05-17** — **OpenClaw Gateway sunset (v0.9, ADR-039)**. A six-week creeping migration plus a four-phase final sweep remove the OpenClaw Gateway as a runtime component, code path, DB schema, frontend concept and host service. **Scope:** Phase 28 (Henry agent deleted, Boss takes over board lead via the `is_board_lead` flag; active-task migration via the `mc_henry_sunset.py` script; migrations 0121 FK swap + 0122 reassign+delete), Phase 29 (~2700 LOC of backend code removed — `services/openclaw_rpc.py`, `services/gateway_sync.py`, `services/gateway_secrets_sync.py`, `services/telegram.py` gateway path, `services/gateway_client.py`, `routers/gateway.py`; Discord bot endpoints live in their own `routers/discord.py` (plan 29-01); ~200 call sites refactored in `dispatch.py`, `dispatch_delivery.py`, `task_lifecycle.py`, `task_runner.py`, `watchdog/*`, `routers/agents.py`, `agent_scoped.py`, `tasks.py`, `skills.py`, `models.py`, `research.py`, `content.py`, `chat.py`, `approvals.py`, `system.py`, `operations.py`, `cost_collector.py`, `meeting_service.py`, `telegram_bot.py`, `workflow_service.py`, `provisioning.py`; `OPENCLAW_WS_URL` + `OPENCLAW_TOKEN` removed from `config.py`; `watchdog/task_runner` uses DB+Redis instead of `sessions_list()` for stale detection), Phase 30 (Alembic 0123 drops the `gateways` table + `agents.gateway_id`/`agents.gateway_agent_id`/`boards.gateway_id`; new `discord_config` table (single row, guild_id/category_id/bot_configured) with a CHECK constraint + data migration from `gateways.discord_*`; the `agent_runtime` enum loses `"openclaw"`. **`agents.workspace_path` STAYS** — Phase 14 / ADR-022 repurposed it as the agent home path (`~/.mc/workspaces/<slug>`), NOT the gateway VPS path as the SQLModel docstring wrongly claimed), Phase 31 (`/skills` page rebuilt with 3 local tabs — Local Skills + CLI Plugins + MCP Servers; `/settings` OpenClaw provider block + Sync-to-Gateway button removed; `/agents/[id]` provision/reset/sync buttons strictly gated on `agent_runtime === 'cli-bridge'`; `lib/types.ts` + `lib/api.ts` gateway interfaces (`Gateway`, `OpenClawHealth`, `OpenClawModel`, `OpenClawSyncResult`, `GatewaySession`) + `api.gateways.*` / `api.openclaw.*` / `api.secrets.syncToGateway()` removed; workflows migrated to `api.discord.*`; host filesystem cleanup `~/.openclaw/{identity,logs,cron,credentials,extensions,plugin-store,delivery-queue,exec-approvals.json,restart-sentinel.json}` archived as `~/.openclaw-archive-2026-05-17.tar.gz` + deleted, symlinks `~/.openclaw/{agents,skills,plugins,mcp-servers}` to `~/.mc/` STAY — actively used by cli-bridge agents). **Preserved:** `GatewayMessage` / `GatewayMessagePart` types in `types.ts` (Anthropic chat-history shapes, historically misnamed — rename in a follow-up), `agents.workspace_path` column + field. **The multi-agent stack now runs directly:** host Boss (native `claude` binary + Anthropic OAuth), 9 Docker agents (`mc-claude-agent:latest` image), Sparky (`openclaude` with LM Studio / Ollama Cloud), Hermes (host tmux with vLLM Qwen3.6-35B), Jarvis (LiveKit / xAI Grok Voice). No WebSocket RPC, no port :18789, no `~/.openclaw/identity` keys in the active path any more. ADR-039 from Proposed → Accepted. Plan trace: 28-01..03, 29-01..10, 30-01..03, 31-01..06.
- **2026-05-16** — **Voice agent → Jarvis rename (ADR-038)**. The xAI Grok-powered concierge agent had been called "Voice" since its creation — the same term as the LiveKit voice infrastructure beneath it. Every code hit for "Voice" was ambiguous: persona, agent row, or infrastructure layer? The rename cleans this up. **Scope:** persona "Voice" → "Jarvis" everywhere the identity is meant; LiveKit/worker/routes (`voice-worker`, `/voice/*`, `VoiceWidget`, Redis channel `voice:graph-highlight`) stay "voice" because they describe the infrastructure. **Migration 0120** atomically does `UPDATE agents SET name='Jarvis' WHERE id='156b915b-…' AND name='Voice'` + a rewrite of 5 historical `activity_events.title` entries (explicitly requested by the operator, historical accuracy yields to operator clarity). **Env var rename** `VOICE_AGENT_TOKEN` → `JARVIS_AGENT_TOKEN` with an `os.environ.get("JARVIS_AGENT_TOKEN") or os.environ.get("VOICE_AGENT_TOKEN")` fallback in `voice_worker/mc_client.py` for bootstrap phases. **System prompt** in `voice_worker/main.py:JARVIS_INSTRUCTIONS` teaches Grok its new name + an anti-confusion note ("if someone says 'Voice': old name, you are now called Jarvis"). **Test fixtures** in 4 files (~14 replacements) + 1 assertion (`requested_by` slug from "voice" → "jarvis"). 47/47 tests green after the update. **Live verify:** voice-worker rebuild + force-recreate, `GET /api/v1/agent/me` → `name='Jarvis'`. **Migrations:** 0120 (rename agent + activity_events). **Touch points documented:** backend migration, voice_worker code, test fixtures, .env + compose, docs (ARCHITECTURE.md, agent-state.md). LiveKit room naming + frontend VoiceProvider/widget deliberately untouched.
- **2026-05-16** — Three structural fixes after the DNA PDF + qwen runtime + dispatch race incidents (ADR-035 + ADR-036 + ADR-037). **ADR-035 `dispatch_attempt_id` audit trail** — migration 0116 creates the `task_attempt_audit` table; the `dispatch_attempt_audit.set_/clear_dispatch_attempt_id()` helpers are from now on the only write point for `tasks.dispatch_attempt_id` (12 callers in 5 services + 7 routers migrated). `set_(only_if_null=True)` does a conditional `UPDATE … WHERE dispatch_attempt_id IS NULL` — first writer wins, closing the `auto_dispatch_task` ↔ `/agent/me/poll` race in the git clone window. Forensics is now an SQL query instead of a 30 min code walkthrough. Trigger: the 2026-05-15 researcher/weather pile-up incident with a silent attempt_id rotation. **ADR-036 runtime `launch_command`** — extends ADR-028: new nullable column `runtimes.launch_command` (migration 0117) + path A/B/C logic in `start_runtime()`: if the container exists → `docker start`, otherwise SSH `bash -lc <launch_command>` (detached via nohup, `shlex.quote` for shell injection protection). Migration 0118 seeds `qwen-general` with the live-verified call `uvx sparkrun run @official/qwen3.6-35b-a3b-fp8-vllm --solo --no-rm --ensure --no-follow --label mc.runtime.slug=qwen-general` (idempotent `WHERE launch_command IS NULL`). Closes the `--rm`-induced cleanup bug in which `/runtimes` start returned a 404 for a long-removed container. **Live verify:** sparkrun_1299888bb0f6_solo up after 5 min build + 3 min warmup, /v1/models HTTP 200, researcher weather task in 82 s with qwen3.6 (44× faster than Nemotron). **Vault watcher trash exclusion** — added `_trash/` to `vault_constants.EXCLUDED_PREFIXES`. Before: after a soft delete the watcher indexed the file under its new `_trash/<ts>-foo.md` path → the "deleted" note immediately reappeared in the list view, and clicking it returned a 404 (the GET endpoint refused `_trash/` paths). 4 leaked index entries in the live system cleaned up via SQL DELETE. **ADR-037 `mc finish` preflight + idempotency** — the CLI wrapper now makes explicit GET pre-checks (status / checklist / recent self-reflection / literal `\n` shell escape) BEFORE the reflection POST goes out. Idempotent no-op if the task is already in the target status; 5-min dedup window for recent self-reflections; recovery hint on a post-POST PATCH failure (`# reflection posted, retry with mc done`). Closes the DNA PDF incident in which the researcher posted 3 reflections in 53 s because `mc finish` was POST-then-pray and every PATCH 422 (open checklist) led to a retry with another comment. **Live verify:** the "LLM models for DGX Spark" task ran in 358 s with **1** reflection (instead of 3 as in the DNA PDF incident without the fix). Image rebuild + force-recreate of all 8 cli-bridge agents deployed. **Migrations:** 0116 (task_attempt_audit), 0117 (runtimes.launch_command), 0118 (qwen-general seed). **Test delta:** +6 backend (`test_dispatch_attempt_audit.py`) + +14 backend (`test_runtimes_endpoints.py` for the DB-aware /start/stop/restart/health endpoints, follow-up to ADR-028) + +8 backend (`test_runtime_launch_command.py`) + +1 backend (`test_vault_watcher.py::test_trash_paths_not_reindexed`) + +19 mc CLI (`tests/test_finish_preflight.py`).
- **2026-05-15** — Vault as Source of Truth live on main (merge `0b35ed83`, 102 commits from `feature/vault-memory-foundation`). **M.1-M.5 + M.4 Graph + Boss/Voice Rollout** — the Markdown vault under `~/.mc/vault/` is now the source of truth for lessons/decisions/knowledge/concepts; the BoardMemory write path is deprecated. **Agent coverage:** 8 docker cli-bridge agents (Sparky/Davinci/Rex/FreeCode/Researcher/Tester/Deployer/Shakespeare) get a `/vault:rw` mount + AGENT_VAULT_PATH env + a vault section in TOOLS.md + vault:read/write scopes (M.3 SQL UPDATE). Boss (host runtime, native claude CLI) gets a host-path agent.env + regenerated TOOLS.md with `runtime="host"` phrasing. Voice (host runtime, xAI Grok worker) uses the `voice_worker/mc_client.py:vault_*` function tools. Henry is deliberately left out (OpenClaw Council Gateway, not an MC-orchestrated worker). **Alembic 0114** codifies the Boss + Voice scope grants idempotently. **Backend services:** `vault_index` (SQLite FTS5 with auto-rebuild on schema migration), `vault_compactor`, `vault_watcher`, `vault_embeddings` (Spark DGX Qwen3.6 → Qdrant), `vault_activity` (Redis heatmap), `vault_git`, `vault_similarity_edges` (W3-A), `vault_wikilink_backfill` (W3-B LLM via Spark), `vault_cleanup`. **Frontend `/memory`:** VaultMemoryPage with list + graph tabs. `MemoryGraph2D` (react-force-graph-2d) as an Obsidian-style constellation with `nodeRadiusFromLinkCount` 2-18px hub hierarchy + charge=-300/linkDistance=25/forceX(0).strength(0.12) + forceY(0).strength(0.12) for a spherical shape. **W3-C `related_notes min_length=2 → 0` relaxed** — the first note in a new vault area legitimately has no neighbors; the wikilink backfill job links orphans retroactively. **W4** redirected `auto_memory.record_task_completion()` from BoardMemory to TaskComments (audit-trail separation). **Lessons learned (documented in ADR-034):** (1) `d3-force.forceCenter.strength()` is a silent no-op — spherical layouts need `forceX(0)/forceY(0).strength(...)` explicitly. (2) `tools_md_builder.py` needs runtime awareness so host agents do not get docs written "inside the container". **Migrations:** Alembic 0112 (board_memory → vault cutover, 881 rows, id backfill, 884 Phase-7 legacy rows archived in `~/.mc/vault.phase7-pre-m2-20260515-000723`) + Alembic 0114 (Boss + Voice scope grants). **ADR-034 status:** Proposed → Accepted (2026-05-15). **Tests:** 1899+ green, 7 stale because of live activation (compose_renderer_vault x4, vault_e2e_m1 x3).
- **2026-05-13** — Bug 14 + Bug 15 fix: openclaude end-marker skip + recover_task paste path. **Bug 14:** `paste_and_submit` in `docker/shared/poll.sh` sent the bracketed-paste end marker `\e[201~` blanket after every `tmux paste-buffer`. claude-cli needs the marker (otherwise the pty gets stuck in paste mode); openclaude breaks on it (shows it as literal text and swallows the submit). Live symptom: Sparky sat at the `❯` prompt for hours although poll.sh logged "success". New lib `docker/{mc-agent-base,mc-claude-agent}/lib/ui-detect.sh` with a `detect_pane_ui()` heuristic (claude-cli `╭─` vs openclaude `❯`/`bypass permissions` footer) — cached in the global `PANE_UI_DETECTED`. `wait_for_clean_prompt` sets the variable on every positive match. `paste_and_submit` skips the end marker when `PANE_UI_DETECTED=openclaude`. The fail-open path additionally probes once more right before the paste. Default when unknown: send (safe for the claude-cli majority). 7-case bash smoke test + pytest wrapper (`backend/tests/test_ui_detect.{sh,py}`). **Bug 15 (discovered live):** `recover_task` calls `run_task` with the recovery response, but commit `35dc7b16` (2026-05-03, "session restart fix") had added an early `return` for `task.status=in_progress` — the whole paste step was skipped. Effect: on every container recreate, Sparky/FreeCode never saw the prompt. Fix: `recover_task` now sets `IS_RECOVERY_DISPATCH=true`; with this env var `run_task` skips only the `/clear` but falls through to the paste path. Both bugs verified live together: after `bash scripts/build-agent-images.sh openclaude` + force-recreate, Sparky was cooking on the Voice-Foundation task within 20s (`status=working`, `current_task_id=c9fbe9cb...`, window 0 shows code-reading output). Follow-up Bug 16 (low priority): `verify_paste_landed` capture-pane `-S -100` is too small for dispatch prompts of >80 lines → false-negative WARN logs, the paste workflow still runs.
- **2026-05-13** — Bug 2 refined + Bug 13 (NEW) + wait_for_clean_prompt openclaude tolerance (Bug 14 prep). **Bug 2 refined:** the original fix (heartbeat blanket-sets status=working when there is an active task) masked real inactivity — Sparky stood at the ❯ prompt but the DB showed working+last_task_activity_at=now. Now: `agent.current_task_id` is self-healed from the task table (the drift fix stays), but `status`/`run_state`/`last_task_activity_at` follow the payload — `status=working` only when poll.sh really sends "working". The operator thus sees the truth: `status=idle + current_task_id=xxx` = "task assigned but agent not active". **Bug 13 (NEW):** the poll.sh main-loop heartbeat used to send "idle" across the board, even when claude is cooking. Now: the heartbeat uses `detect_turn_state` from lib/turn-state.sh — it sends "working" only when the pane shows working glyphs. Bug 2 + Bug 13 together give an accurate live view without masking. **`wait_for_clean_prompt` openclaude tolerance:** now also accepts the `❯` prompt + `bypass permissions` footer (openclaude pattern), not only claude-cli's `╭─` box glyphs. Prepares the Bug 14 fix (end-marker skip for openclaude). 8 heartbeat tests green.
- **2026-05-13** — Bug 12 fix (follow-up to Bug 10): after the image rebuild it turned out that `paste_and_submit` return 1 (Bug 10 fix) killed poll.sh completely because `set -euo pipefail` propagates every non-zero exit. Sparky's poll.sh crashed → the entrypoint restarted the loop → race condition whether the paste landed in the meantime after all. Plus: the verify heuristic gave false negatives when openclaude rendered the paste 2-3s late. Fix in 3 parts: (a) `paste_and_submit` callers in `run_task` + `deliver_comments` now handle the return code explicitly (`if ! paste_and_submit ...; then log WARNING; fi`) instead of a set-e kill; (b) `verify_paste_landed` now has an internal probe loop with `PASTE_PROBE_ATTEMPTS` (default 3) × `PASTE_PROBE_INTERVAL_SEC` (default 1s) capture-pane probes — reduces false negatives with delayed rendering; (c) progressive fingerprint shortening — if the full 40-char fingerprint misses, the heuristic tries 50% + 25% prefix (catches claude's text wrap and box-border injection). 2 new bash test cases (9 of 9 green). Takes effect at the next image rebuild. Verified live after container recreate: Sparky cooks cleanly on Voice-Foundation without paste failures.
- **2026-05-13** — Bug 3 fix: recycler.sh PID sanity + log accuracy. Before: `pgrep -x claude` + `head -1` occasionally returned a PID that vanished between pgrep and ps or was a zombie → `ps -o rss= -p PID` returned 0 → the recycler logged `recycled claude (rss_mb=0, ...)` and tried a tmux respawn-pane, although the PID did not match the actual claude process at all. Sparky kept running happily, the log was misleading. Fix in both `docker/mc-agent-base/recycler.sh` + `docker/mc-claude-agent/recycler.sh` (no shared/recycler.sh — the drift is left in place with the copy-paste pattern, see bug memo): (1) after pgrep a `kill -0 PID` check as an existence probe, (2) `RSS_KB=0` or empty → skip with a WARN log instead of a fake recycle, (3) `do_recycle` now logs "recycled claude" AFTER a successful `tmux respawn-pane`, not before — so the log reflects reality. Takes effect at the next image rebuild. No unit test (integration-heavy, same reasoning as Bug 6).
- **2026-05-13** — Bug 4 fix: the user-side `POST /api/v1/boards/{board_id}/tasks/{task_id}/comments` now respects `comment_type`. Before: `CommentCreate` in `tasks.py:188` did not declare the field → Pydantic silently dropped it, the DB default `message` applied. The operator sent `{"comment_type":"feedback",...}` and got `comment_type:"message"` back. Fix: `comment_type: str = "message"` + `field_validator` against `ALL_COMMENT_TYPES` (same SoT as the agent-scoped POST). 4 new tests in `test_user_comment_type.py` (feedback passed through, handoff passed through, default message when omitted, 422 for unknown type). Takes effect at the next backend rebuild.
- **2026-05-13** — Bug 6 fix: poll.sh false-positive stagnation blocker. `STAGNATION_THRESHOLD` in `docker/shared/poll.sh` raised from 12 (60s) to 36 (180s) + ENV-tunable (`STAGNATION_THRESHOLD` env var). Before: long LLM reasonings (Cogitated/Crunched phases without tool output) triggered an automatic `blocker` comment after 60s — Sparky got a false-positive blocker during a 12-minute cook. In addition: **final re-check** before the blocker post — `sleep 2` + `detect_turn_state` + `turn_activity_hash` checked once more; if working OR the hash changed, reset instead of blocker. **Idempotency** via a new `LAST_BLOCKED_TASK_ID` marker: max 1 blocker per task (reset when `run_task` starts a new task). Only takes effect after the mc-agent-base + mc-claude-agent image rebuild. No unit test (integration-heavy tmux loop); verification via container smoke test at the next rebuild.
- **2026-05-13** — Bug 2 fix: `agent_heartbeat` self-heal vs. drift between the `agents` row and the `tasks` table. Before: poll.sh sends `status: idle` because it has no NEW task → the handler blanket-overwrote agent.status with "idle", even when an `in_progress` task was assigned to the agent (live bug 2026-05-13: Sparky was cooking on Voice-Foundation for 12 minutes, the DB showed `status=idle, current_task_id=None, last_task_activity_at` frozen at ACK time). Now: the heartbeat reads the `tasks` table. If an `in_progress` task is pinned to the agent → `status="working"`, `run_state="running"`, `current_task_id=task.id`, `last_task_activity_at=now()` — regardless of what the payload says. `blocked`/`review`/`done`/`failed` are deliberately not counted as "active". The agent row thus converges to the truth at the next heartbeat at the latest (~30s); operator/Boss cannot carelessly dispatch a second task because the current_task_id lock self-heals. 4 new tests in `test_heartbeat_status_sync.py` (active task overrides idle payload, blocked task lets idle through, no task lets idle through, working payload without task stays working) → 10/10 in `test_heartbeat_status_sync.py` + 3/3 in `test_heartbeat_context_pct.py` green, 65 tests total regression-clean. Backend-only fix.
- **2026-05-13** — Bug 10 fix: `paste_and_submit` in `docker/mc-agent-base/poll.sh` no longer fails silently. New lib `docker/mc-agent-base/lib/paste-verify.sh` with `verify_paste_landed FILE` — extracts the first non-empty line (shortened to `PASTE_FINGERPRINT_LEN` characters, default 40) and checks via `tmux capture-pane -S -100` whether this string is visible in the pane after the paste. `paste_and_submit` now wraps the paste-buffer+Enter block in a retry loop (`PASTE_MAX_ATTEMPTS` default 2) with verify after each attempt. On final failure: LOUD ERROR log + return code 1 (the caller `run_task` can propagate it in future). Default tunables: `PASTE_VERIFY_DELAY_SEC=2`, `PASTE_RETRY_DELAY_SEC=1`. Trigger: live bug 2026-05-13 — a re-dispatch after the blocked->in_progress flip logged `paste anyway (fail-open)`, but the input did not land in the pane, claude stayed idle. Tests: 7-case bash smoke test + pytest wrapper (`backend/tests/test_paste_verify.{sh,py}`) — empty/blank files (optimistic 0), fingerprint match/miss, leading blank lines, clipped 40-char fingerprint, `PASTE_FINGERPRINT_LEN` override. Only takes effect after the container rebuild of `mc-agent-base` (poll.sh + new lib are baked into the image via `COPY --chown=agent:agent lib /home/agent/lib`).
- **2026-05-13** — Bug 9 fix: comment handoff between agents. Added `handoff` to `DELIVERABLE_SYSTEM_TYPES` in `backend/app/comment_types.py` — board leads can now wake a worker on an existing assigned task via `mc comment handoff "<text>"`. `agent_comments.agent_add_comment` replies with `delivery_hint` when a default `message` comment was posted on a foreign assigned task (not a failure — only a warning; the `mc` CLI renders the hint on stderr). SOUL.md.j2 (orchestrator + is_board_lead) teaches the delegation/briefing/note distinction with a table. mc CLI: `handoff` in `COMMENT_TYPES`, help text annotated delivered vs silent. Trigger: live bug Voice-Foundation 2026-05-13 — Boss posted `mc comment message "Briefing..."` to Sparky, Sparky polled normally but saw nothing. **Deliberately not runtime-specific:** all runtimes use `/me/poll` → the fix works for cli-bridge (Sparky), host (Boss in future), not cemented to OpenClaw. Follow-up Bug 10 (hermes-bridge.py does not read `new_comments` from `/me/poll` — to be fixed separately when a host worker is added). 4 new tests + 14 existing → 19/19 in `test_comment_delivery_via_poll.py`. Drift check in `test_comment_types_sot.py` (9/9) green.
- **2026-05-13** — ADR-033 (Proposed): Secrets vs Credentials boundary codified. No DB or API change. Clarified: `secrets` = system token wallet (1 per provider, admin-only, no agent-scoped endpoints — for `openai_api_key`, `anthropic_api_key`, `github_token`, `openclaw_token`, `discord_bot_token`). `credentials` = agent task vault (N per use case, typed login/token/custom, any user may write, agents read via scope `credentials:read`). Trigger: Voice-Foundation incident 2026-05-13 (Boss POST to `/api/v1/secrets` → 401, because system tokens are admin-only and the Voice-Foundation secrets were actually task credentials). Follow-up commits: SOUL.md.j2 / TOOLS.md.j2 / dispatch.py templates / UI labels will be clarified — separately from this ADR. See `docs/decisions/033-secrets-vs-credentials-boundary.md`.
- **2026-05-13** — Bug 5 permanent fix: `docker_agent_sync.py` re-renders settings.json on every sync via `plugin_manager.sync_agent_plugins_to_disk()` from the `cli_agent_settings.json.j2` template, instead of only merging the `model` field. systemPrompt drift between the DB `agent.soul_md` and the on-disk file is thereby closed (it was the root of the Sparky+FreeCode identity loss). Self-check `len(soul_md) < 1000 → skip+warn` protects against stub-state overwrites. Backward-compatible: `settings_path.exists()` stays as a guard (initial provisioning creates the file). 4 new tests + 23 existing → 27/27 green in `test_docker_agent_sync_runtime.py`. ADR-006 (template→DB→file) is explicitly followed — no new ADR needed.
- **2026-05-01** — Phase 26 Hermes hardening complete (plans 26-02..26-08, ADR-031). Three structural fixes: (1) **Poll-claim split** (HERM-10): `GET /agent/me/poll` no longer sets `status=in_progress + ack_at` atomically — status stays `inbox` until the agent explicitly sends a PATCH, a `dispatched_at < ack_at` span is guaranteed (migration 0018 ACK handshake restored). (2) **Per-agent `idle_timeout_minutes`** (FND-06, migration 0097): Deployer=30min, FreeCode/Davinci=20min, fallback chain via the `dispatch_config` JSON key — the watchdog no longer kills long deploy tasks mid-work. (3) **Deliverable dual path** (HERM-14, HERM-11): validator + FileResponse resolver accept the host form (`~/.mc/deliverables/{task_id}/`) AND the Docker form (`/deliverables/{task_id}/`) — same physical file via volume mount; path-traversal protection for both forms; the `mc_register_deliverable` MCP tool now returns 201 via the admin POST route (no curl fallback any more). Bonus: bridge resilience (HERM-12): `KeepAlive: true` + crash-safe try/except + `SystemExit(1)` on crash → launchd restarts the bridge within 5s (kill -9 verified). See ADR-031.
- **2026-05-01** — Phase 26 hardening plan 26-02 (HERM-10 F1+F3): poll-claim split. `GET /agent/me/poll` no longer sets `status=in_progress` + `ack_at` atomically on the inbox claim. Instead: poll only sets `dispatched_at` (if None) + delivers the prompt + sets the `current_task_id` lock; status stays `inbox`. Only the agent's own PATCH `status:in_progress` (tasks.py:1239-1241) flips the status + sets `started_at` + `ack_at`. This means (a) the UI status no longer sees an "in_progress" jump before the LLM session has even seen the prompt (F1), (b) `dispatched_at < ack_at` with a measurable span is guaranteed (F3), (c) `started_at` is set deterministically via the PATCH path (F2 turns green as a side effect). The bridge stays timestamp-passive (poll.sh / hermes-bridge.py dedupe via the `LAST_DISPATCHED_TASK_ID` / `_last_dispatched_task_id` cache → no re-paste in tmux despite repeated `state=new_task` while the ACK is pending). Response payload extended by `task.status`, `task.dispatched_at`, `task.ack_at` for observability.
- **2026-04-30** — Phase 24: Hermes integrated as the 12th agent (host-side tmux worker, single-instance runtime, own `scripts/hermes-bridge.py`). New DB field `runtimes.single_instance: bool` as a generic non-switchable pattern; vLLM provider reuse with Sparky (Qwen/Qwen3.6-35B-A3B-FP8 @ 192.0.2.10:8000); NO entry in `docker/docker-compose.agents.yml` (host-side, generator-managed). See ADR-029.
- **2026-04-29** — Phase 16 runtime registry consolidation + session env propagation (ADR-028, extends ADR-027). **DB-only registry:** `GET /runtimes` + `GET /runtimes/{id}` read via the new `runtime_manager.list_db_runtimes(session)` from the `runtimes` table; `load_registry()` (JSON) remains only as a lifespan bootstrap seed. Migration 0094 idempotent (INSERT-only for missing slugs, never UPDATE/DROP). **`build_runtime_env(rt)` helper** extracted in `runtime_manager.py` + 5 unit tests — claude image → `ANTHROPIC_AUTH_TOKEN`, openclaude image → `OPENAI_API_KEY` + `OPENAI_BASE_URL`. **Same-image switch via `respawn_window_only`:** `restart_docker_agent_container(respawn_window_only=True)` calls `_respawn_agent_window` (`docker exec mc-agent-{slug} tmux respawn-window -k -t {slug}:0`) — poll.sh + recycler survive, <5s. `wait_for_agent_healthy(respawn_mode=True)` polls `tmux capture-pane` with ready signals (`╭─` / `❯` / `> ` / `$ `) and dismisses the model picker once via Enter. `agent_runtime_switch.switch_agent_runtime` dispatches `respawn_window_only` (same-image) vs `force_recreate` (cross-image) via `detect_image_change()`. **POST `/api/v1/runtimes/{id}/probe-model`** (re-uses Phase-15 `probe_runtime_model`, persists the result, 422 for `cloud` type, `data[0].id` as canonical). **Frontend cache coherence:** `staleTime: 0` for `runtime-switch-preview`, `["runtimes"]` + `["agents"]` + `["agent", id]` + `["runtime-switch-preview", id]` invalidated after mutations. Re-probe button in the `/runtimes` card footer (vLLM reload use case). **Docker Compose plumbing for cross-image switch:** the backend image gets `docker-compose-plugin` in addition to `docker-ce-cli`; `docker-compose.yml`, `docker/`, `.env` are mounted into the backend under the absolute host path; the `force_recreate` subprocess sets `HOME=$HOME_HOST` so that `${HOME}` substitutions in the compose files hit the host path instead of `/home/mcuser`. **Live verify (D-13, 2026-04-29):** cross-CLI switch on Tester (claude → openclaude) + same-image switch on Sparky (vLLM Qwen → Ollama Cloud) played through. Additionally: Pitfall 3 from RESEARCH.md corrected — tmux session name = `slug` (lowercase, from the `AGENT_NAME` env in `docker-compose.agents.yml`), not `agent.name`. **Test delta:** +9 backend (`test_runtimes_db_list`, `test_build_runtime_env`, `test_runtimes_probe`) + extended (`test_docker_agent_sync_runtime`, `test_agent_runtime_switch`). **D-22 deferred** (no periodic background probing — the re-probe button is enough). **Rollback:** remove the `respawn_window_only` branch in `restart_docker_agent_container` + always call the switch service with `force_recreate=image_change` as before Phase 16; let the DB reads in the GET handlers fall back to `load_registry()`.
- **2026-04-28** — Phase 15 Universal Agent ↔ Runtime Binding (ADR-027). NEW service `backend/app/services/agent_runtime_switch.py` orchestrates atomic runtime switches with DB→files→compose render→container restart→health check + full rollback on any error. NEW service `backend/app/services/compose_renderer.py` renders `docker/docker-compose.agents.yml` from the DB state (the DB is the single source of truth for image tags per agent — cross-image switches `cloud ↔ vllm/lmstudio` now work; before, silently broken). Redis lock `mc:agent:{id}:runtime-switch` (TTL 120s) against concurrency. 6 typed exceptions (`RuntimeNotFoundError 404 / RuntimeIncompatibleError 422 / AgentNotSwitchableError 422 / AgentBusyError 409 / RuntimeSwitchLockTimeout 409 / SwitchHealthCheckFailed 503`). PATCH `/agents/{id}` delegates to the switch service. NEW endpoint `POST /agents/{id}/preview-runtime-switch` (dry run). NEW SSE endpoint `GET /agents/{id}/terminal-events/stream` and Redis channel `mc:agent:{id}:terminal:remount` so the Sessions page automatically re-mounts the WebSocket after an external switch. Frontend: `RuntimeSwitchModal` (dry-run preview + image banner + compat warnings + force toggle for in-progress) replaces `window.confirm`; `BindAgentModal` + bound-agents footer on `/runtimes` RuntimeCards; `RuntimePill` extracted to `components/shared/` (default + compact); `useTerminalRemountSignal` hook. `agent.runtime_switched` and `agent.runtime_switch_failed` activity events. Test delta: +14 backend (`tests/test_agent_runtime_switch.py`), +1 backend (`tests/test_agent_runtime_patch.py` extended), +8 frontend vitest (`RuntimeSwitchModal`, `RuntimePill`, `useTerminalRemountSignal`). Backend suite **1414 passed / 1 skipped** after wave 2. ADR-018 marked as "Extended by ADR-027". **Rollback:** delete `agent_runtime_switch.py` + put the PATCH path in `agents.py` back to inline DB+sync+restart as before Phase 15. compose_renderer can stay standalone (idempotent, only active when the switch service calls it).
- **2026-04-27** — Phase 7 Obsidian view-only export (OBS-01..04, v0.5). **No new ADR (D-28 analog):** Phase 7 is a unidirectional read-only mirror onto existing boundaries (BoardMemory + MSY-03 attachments) — no new structural decision. **OBS-01 vault layout (plan 07-01):** NEW service file `backend/app/services/obsidian_export.py` (698 lines) — `ObsidianExportService` singleton (mirror of the `EmbeddingRetryLoop` plan 05-02 pattern, now 4× in the code). 5 vault subdirs under `${HOME_HOST}/.mc/vault/{memory/{agents,projects,global},attachments/{tasks,deliverables}}/` are created idempotently on the first `.start()`. `_vault_root()` resolver chain `HOME_HOST` → `HOME` → `expanduser('~')` (same pattern as `_attachments_root()` plan 05-06 — `feedback_home_host_pattern.md` strictly followed, never `expanduser` standalone). `_safe_join()` path-traversal guard via `os.path.realpath` + `startswith` raises `RuntimeError` on escape (service context — not `HTTPException` as in routers). 4 NEW settings: `obsidian_export_interval: int = 300` + `obsidian_export_enabled: bool = True` (kill switch). NEW `RedisKeys.obsidian_export_lock()` → `mc:obsidian_export:lock` (cross-worker dedup, `ex=interval` TTL). **OBS-02 export pipeline (plan 07-02):** 5 helper functions + `trigger_cycle()` body. `_render_frontmatter(entry, agent_slug, project_slug)` renders deterministic 7-key YAML in literal insertion order (`title, type, tags, date, agent, project, status` — Pitfall 1 closure: `yaml.safe_dump(sort_keys=False)` + the Python 3.7+ dict-order guarantee). `_render_body(entry)` renders `# {title}\n\n{content}\n\n---\n<footer>` with the footer ALWAYS present (even with empty source/linked — deterministic output shape required for SHA-256 idempotency). `_atomic_write(target, content)` via `tempfile.mkstemp(dir=parent)` + `os.replace` (POSIX atomic guarantee, no partial-write risk). `_write_if_changed(target, content)` → False on SHA-256 identity (mtime preserved — idempotency invariant). `_resolve_agent_slug` + `_resolve_project_slug` (routing via `agent.name` and `board.default_project_id` → `project.name` respectively; fallback `_unprojected/{board-short}/`). Lifespan registration in `main.py:127/156` (start after `embedding_retry.start()`, stop in matching reverse order). Per-row exception isolation in `trigger_cycle()` mirrors the `intelligence.py:_analyze` pattern — one corrupt BoardMemory row does not abort the cycle. Live smoke test against dev PostgreSQL: 457 rows → 457 .md files in one cycle, second cycle 0 writes / 457 skipped (idempotency verified live). **OBS-03 attachment mirror + wiki links (plan 07-03):** 3 NEW helpers. `_resolve_collision_safe_attachments(attachments)` assigns a `display_name` with an sha16 prefix segment when `original_name` occurs 2+ times within the same memory_id (Pitfall 5 closure: two same-named attachments under the same entry resolve to distinct images). `_mirror_attachment(src, dst)` via `shutil.copy2` (preserved mtime → idempotent second-cycle skip on size+mtime match). Defensive: missing source → WARN log + return False instead of raise (mirror per-row pattern). `_rewrite_wikilinks(body, attachments, memory_id)` with BOUNDED regex `r"!\[[^\]]*\]\(" + re.escape(needle) + r"\)"` per known attachment URL → `![[display_name]]` Obsidian wiki link (Pitfall 6 closure: only EXACT known attachment URLs are rewritten — a user-authored unrelated `![cat](https://example.com/cat.jpg)` stays verbatim). T-7-03-01 source-path-traversal guard (`os.path.realpath(src).startswith(_attachments_root + os.sep)`) in `trigger_cycle` BEFORE `_mirror_attachment` is called. T-7-03-02 destination side via `_safe_join` (plan 07-01). Directly consumes the MSY-03 storage layout `${HOME_HOST}/.mc/attachments/{board|_global}/{memory_id}/{sha16}-{original_name}`. Per-attachment exception isolation. **OBS-04 MCP passthrough spike (plan 07-04):** `.planning/spikes/obsidian-mcp-passthrough.md` (121 lines). **Verdict: INVALIDATED** for the headline question "Can MC pass MCP traffic through the OpenClaw gateway?" based on a 791-line audit of `openclaw_rpc.py` (27 `request("...")` call sites enumerated, ZERO `mcp.*` methods — `grep -E 'request\("mcp' = 0`). PARTIAL nuance documented as finding 4: the gateway transports the MCP server *list* via `config.patch` + `sessions_reset`, but the MCP traffic itself (tool-call request/response) never crosses the gateway. **Recommendation:** v0.6+ Obsidian MCP integration as a standalone stdio server in `~/.openclaw/mcp-servers/obsidian/` via the existing MCP registry (ADR-016) + per-agent allowlist — no gateway changes, no schema changes, no Phase-7 follow-up plan. **Link to Phase 5:** the OBS-03 attachment mirror consumes the plan 05-06 (MSY-03) storage layout 1:1 — Phase 7 added no new schema changes, only a read sink. **Test-count delta:** Phase 6 close 1348 passed → plan 07-00 wave 0 1348 + 11 xfailed (4 OBS stub files + 1 spike gate) → Phase 7 close **1366 passed / 1 skipped / 0 xfailed / 0 failed** (+18 net across plans 07-01..04; every wave-0 stub flipped; +5 bonus tests beyond the plan target). Frontend-v2 vitest unchanged at **14 passed / 0 failed** (Phase 7 is backend-only — no frontend touch). Phase 1 race tests `test_dispatch_race.py` **3/3 green** throughout (REF-03 contract held). **Module diffs (measured via git diff --stat):** obsidian_export.py NEW +698 + main.py +8 (lifespan import + start + stop) + config.py +12 (2 settings) + redis_client.py +5 (1 RedisKeys helper) + 5 NEW test files + 1 NEW spike file = ~+730 insertions across 9 production files (excluding tests). **Manual smoke test (plan 07-05 task 3 — DEFERRED to the operator via checkpoint:human-verify):** the operator opens `~/.mc/vault/` in Obsidian and checks that the frontmatter renders as a Properties UI + the wiki link `![[name]]` renders an inline image preview. **Rollback:** `OBSIDIAN_EXPORT_ENABLED=false` in `.env` + `docker compose restart backend` → the loop skips cycles silently, no FS writes. View-only by design — no reverse sync, no BoardMemory mutations, MC stays the single source of truth.
- **2026-04-27** — Phase 6 Context Management & Auto-Recovery (CTX-01..03 + REC-01..03, v0.5). **ADR-026 Accepted.** **CTX-01 (Plan 06-02 + 06-03):** Docker claude-binary agents self-report context-window usage via a `poll.sh` tmux statusline scrape (two strategies: `tmux display-message -p '#{pane_title}'` primary, `tmux capture-pane | tail -10 | grep -oE 'ctx[: ]+[0-9]+%?'` fallback, shell-injection mitigation via env-var passing in `python3 -c` + bash regex sanitize `^[0-9]+$` and a `>100` guard). Backend `AgentHeartbeatPayload` extended with `context_pct: float | None = Field(default=None, ge=0, le=100)` (Pydantic 422 on garbage). The handler write path inverts the display formula: `agent.context_tokens = round(payload.context_pct / 100 * agent.context_max)`. `/internal/bootstrap` exposes `tokens["CONTEXT_MAX"] = str(agent.context_max or 200_000)` as the fallback denominator + the container-side `entrypoint.sh` exports it with a `${CONTEXT_MAX:-200000}` chain (bootstrap > existing env > 200000 default). Backward-compatible: on scrape failure `context_pct` is omitted, and the backend preserves the prior `context_tokens`. **CTX-02 (Plan 06-04):** `_compact_overflowed_sessions` (in `services/watchdog/session_monitor.py`, +167 lines, 1 new method) replaces the buggy `_reset_overflowed_sessions`. Threshold 80% → 85% (`COMPACTION_THRESHOLD = 0.85` class constant). Flow: `agent.compaction` event → checkpoint instruction via `rpc.chat_send` (German, format: `Task / Status / Next steps / Open questions`, max 500 words) → `asyncio.sleep(60)` → session reset via `runtime_context.get_session_context_for_runtime` (CLAUDE.md "Absolute Prohibitions" enforcement: never a direct `rpc.sessions_reset()` call). Per-(agent) Redis dedup lock `RedisKeys.compaction_lock(agent_id)` with `ex=90` (covers the 60s wait + margin). Kill switch: `settings.context_compaction_enabled: bool = True` (default-on, ADR-026 rollback). The deprecated `_reset_overflowed_sessions` body stays in the code with a `# DEPRECATED Plan 06-04` marker as the kill-switch fallback (lint-greppable). The watchdog tick loop call site (`watchdog/core.py:141`) was flipped to the new method. **CTX-03 (Plan 06-04 + 06-06):** New `agent.compaction` event with a structured detail dict (`context_pct`, `total_tokens`, `context_limit`, `checkpoint_summary_received`, `task_active`); severity=info. The `total_compactions` counter on the Agent model is incremented. Frontend `ActivityFeed.tsx` `eventTypeToStatus` map extended by 4 Phase 6 entries — no JSX changes, no StatusType union extension. **REC-01..03 (Plan 06-01 + 06-05):** `_run_tiered_recovery` (in `services/task_runner.py`, +176 lines, 1 new method) replaces the direct stale escalation in `_check_stale_in_progress`. Tier 1: heartbeat probe `asyncio.timeout(10)` — short-circuit on OK (agent alive but quiet); Tier 2: per-runtime restart (docker → `asyncio.to_thread(restart_docker_agent_container, agent)`; host → `await _host_agent_lifecycle(agent, "restart")`; cli-bridge / openclaw → skip with debug log) + 30s wait after restart; Tier 3: task resume with a structured recovery recap composed of `_ctx.recovery_recap` (Absolute Prohibitions intro) + `build_recovery_context` extras (checklist + last 5 lifecycle comments) via `rpc.chat_send(..., reset_session=True)`; Tier 4: `emit_event(severity='error')` for auto Discord fan-out via the existing `activity.py:73-80` webhook path — the operator is only paged if ALL three auto tiers fail. Per-(agent, task) Redis dedup lock `RedisKeys.recovery_inprogress(agent_id, task_id)` with `ex=600` (10 min TTL covers the Tier 1+2+3 budget). Task status stays `in_progress` through all tiers — only Tier 4 effectively changes anything in the lifecycle. **REC-03 as audit log:** Activity events serve as the audit trail (D-23/24 — no new DB table). 4 new event_types: `agent.compaction`, `agent.recovery_started`, `agent.recovery_tier_complete` (3× — once per Tier 1/2/3), `agent.recovery_failed`. severity='error' triggers the Discord webhook automatically via existing infrastructure. **New Redis namespaces (Plan 06-01):** `RedisKeys.compaction_lock(agent_id)` → `mc:compaction:{agent_id}` + `RedisKeys.recovery_inprogress(agent_id, task_id)` → `mc:recovery:inprogress:{agent_id}:{task_id}`. Collision-free — `grep -r "mc:compaction\|mc:recovery:inprogress" backend/` returned zero pre-existing matches. **Test-count delta:** Backend Plan 05-07 baseline 1330 passed → Phase 6 close **1348 passed / 1 skipped / 0 xfailed / 0 failed** (+18 net; every Wave-0 stub flipped by a named follow-up plan + Plan 06-02 delivered 2 bootstrap extras + Plan 06-04 delivered 2 compaction extras — counter increment + kill-switch path). Frontend-v2 vitest 10 → **14 passed / 0 failed / 5 files** (+4 / +1 file via Plan 06-06). Phase 1 race tests `test_dispatch_race.py` **3/3 green** throughout (REF-03 contract held). **Module diffs (measured via `git diff --stat`):** task_runner.py +216/-33 + session_monitor.py +167 + redis_client.py +14 + agents.py +10 + internal.py +5 + config.py +7 + ActivityFeed.tsx +7 = **+393 insertions / -33 deletions across 7 files** (Phase 6 implementation, without tests). **Live chaos smoke:** Plan 06-07 Task 3 step 6 — kill the claude PID inside the `mc-agent-tester` container while a task is in_progress → MC restarts the container + resumes the task via the Tier 3 recap → no Tier 4 page. Verification deferred to the operator's manual smoke (autonomous: false sign-off, `checkpoint:human-verify`). **Rollback:** `settings.context_compaction_enabled = False` + `docker compose restart backend` → CTX-02 falls back to the bug-compatible `_reset_overflowed_sessions`. REC has no kill switch (the stale path stays backward-compatible with the approval escalation as the Tier 4 fallback). **Phase 7 (Obsidian View-Only Export) UNBLOCKED** — Phase 6 introduced no MSY/MEM dependencies, so OBS-* can now start.
- **2026-04-27** — Phase 5 (MSY-01..05) Memory System Hardening. **No new ADR (D-28):** Phase 5 refines existing boundaries (BoardMemory write path + /memory API + dispatch resilience) without a new structural decision. **MSY-01 Reflection fold:** `record_task_completion` (in `services/auto_memory.py`) now reads `comment_type='reflection'` comments and writes one `BoardMemory(memory_type='journal', tags=['auto','reflection_fold',...])` row per reflection. Per-reflection dedup via the Redis key `mc:auto_memory:reflection_fold:{task_id}:{sha256(text)[:16]}` (30-day TTL). Lazy backfill for legacy reflections (the fold runs OUTSIDE the `auto_memory_task_done` short-circuit). The existing `agent_comments.py:395-422` reflection→lesson pipeline stays byte-identical (Pitfall 1 — two write paths by design: `lesson` agent-scoped at comment post + `journal` board-scoped at task completion). **MSY-02 Dedup + MERGE badge:** Hash dedup with `_normalize_content_for_hash` + `_content_hash` in `routers/memory.py` (same formula as the Migration 0091 backfill — single source of truth). Cosine flag via the NEW `services/memory_indexing._find_merge_candidate(layer, vector, board_id, agent_id, threshold)` with Qdrant top_k=1, sets `merge_candidate_id` when score ≥ `settings.memory_merge_threshold` (default 0.9). 3 NEW endpoints (`POST /knowledge/{id}/merge_into/{target_id}` + `keep_both` + `unrelated`). 2 NEW frontend components (`MergeCandidateBadge.tsx` violet pill + `MergeResolutionPanel.tsx` inline expansion with 3 action buttons), wired into 3 card grids + MemoryModal. **MSY-03 Attachments:** 3 NEW endpoints (`POST/GET/DELETE /knowledge/{id}/attachments[/{filename}]`) with a MIME allowlist (5 types) + 10 MB size cap + 5-files-per-entry cap + 3-layer path-traversal guard (literal `..`/`/`/`\\` check on the raw filename BEFORE `os.path.basename`, then `os.path.realpath` + `startswith` check). HOME_HOST resolver chain in `_attachments_root()` (`HOME_HOST` → `HOME` → `expanduser('~')` — never `expanduser` standalone, per `feedback_home_host_pattern.md`). Cascade `shutil.rmtree` on `DELETE /knowledge/{id}`. SVG deliberately not allowed (XSS risk via embedded `<script>`). 3 NEW frontend components (`AttachmentPanel` + `AttachmentThumb` 120×80 image / 80×80 PDF icon card + `AttachmentLightbox` Radix dialog full-screen viewer). **v0.5 scope decision (W7):** In-app upload UI deferred — `AttachmentPanel editMode={false}` hardcoded in `/memory/page.tsx`; backend endpoints fully functional + tested. **MSY-04 Embedding resilience:** NEW singleton `services/embedding_retry.py` (293 lines, mirrors `intelligence.py` — pattern now 4× in the code). `EmbeddingRetryLoop` with `start/stop/_run_loop/_drain_once/_process_one` + module-level `enqueue()` + `get_dropped_total()`. `RETRY_BACKOFFS_SEC = (60, 300, 900, 3600, 21600, 21600, 21600, 21600)` — 8 attempts over ~24h. `MAX_QUEUE_LEN = 1000`, `DRAIN_BATCH_SIZE = 50`. `embedding_service.health_check` renamed → `is_available()` with `asyncio.wait_for(timeout=2.0)`. The `memory_indexing.index_memory` except branch is wired with `_enqueue_embedding_retry` — fail-soft to fail-soft (the BoardMemory lands anyway; retry tracking is best-effort). Lifespan registration in `main.py` (start after `intelligence.start()`, stop before `runtime_schedule_service.stop()`). `Settings.embedding_retry_interval = 60` default. **Roadmap success criterion 4 empirically proven:** `test_dispatch_unaffected_by_outage` runs `asyncio.wait_for(index_memory, timeout=1.0)` and finishes in 0.49s when `embed()` raises ConnectionError — dispatch is never blocked longer than 1s. **MSY-05 Scope filter:** Backend `GET /api/v1/knowledge?scope=global|board|agent|all` query param via FastAPI `Literal[...] | None`. Frontend `MemoryPage.tsx` 3-branch `as const` ternary replaces the silent `{}` fallback. `api.knowledge.list` + `listByLayer` extended with a `scope?:` type. **Migration 0091 (additive, all columns nullable):** `board_memory.content_hash TEXT NULL` indexed + `merge_candidate_id UUID NULL FK self-ref ON DELETE SET NULL` indexed + `attachments JSON NULL`. Python-loop content_hash backfill (pgcrypto-extension-free, same formula as the Plan 05-05 runtime helper). Phase 3 Plan 03-03 lesson honoured: NO `server_default` — null = "not set" is distinct from an explicit value. Pitfall 5: `attachments` uses `default=None` (NOT `default_factory=list` — SQLAlchemy mutable-default-arg trap). Frontend `BoardMemoryAttachment` interface + 3 optional `?` fields on the `BoardMemory` interface (backward-compatible for the 27+ `lib/types.ts` dependants). **Behaviour-preserving:** All new columns nullable + no DB DEFAULT → no data risk on rollback; Pitfall 5 strictly observed. **New files:** `backend/app/services/embedding_retry.py`, `backend/alembic/versions/0091_memory_dedup_attachments.py`, 5 frontend components (`MergeCandidateBadge.tsx`, `MergeResolutionPanel.tsx`, `AttachmentPanel.tsx`, `AttachmentThumb.tsx`, `AttachmentLightbox.tsx`), 6 test files (`test_auto_memory_reflections.py`, `test_memory_dedup.py`, `test_memory_attachments.py`, `test_embedding_retry_queue.py`, `test_knowledge_scope_filter.py`, `test_migration_0091.py`). **Test-count delta:** Phase 4 baseline 1310 passed → Plan 05-00 baseline 1310 + 20 xfailed → Phase 5 close **1330 passed / 1 skipped / 0 xfailed / 0 failed** (+22 net relative to the roadmap estimate; +20 tests landed across Plans 05-01..06; every Wave-0 stub flipped). Frontend-v2 vitest **10 passed / 0 failed**. Phase 1 race tests 3/3 green throughout (REF-03 contract held). **Phase 6 (Context Management & Auto-Recovery) + Phase 7 (Obsidian View-Only Export) UNBLOCKED** — Phase 7 OBS-03 attachment mirroring consumes Plan 05-06's `{HOME_HOST}/.mc/attachments/{board|_global}/{memory_id}/sha-prefix-name` directory layout directly.
- **2026-04-26** — Phase 3 (MEM-01) Memory Leak Root-Cause Fix. **Recycler system (ADR-024):** Bash watchdog `recycler.sh` as tmux window 2 in both Docker agent image targets (mc-agent-base + mc-claude-agent). Polls every 60s, recycles `claude` at idle ≥15min OR RSS >1500MB via `tmux respawn-pane -t <session>:0 -k` (container stays up, claude PID changes cleanly). Two-tier kill switch: env var `AGENT_RECYCLER_ENABLED` (global default-on, `${AGENT_RECYCLER_ENABLED:-true}` in compose) + `agents.recycler_enabled BOOL NULL` per-agent override (Migration 0090). **Tmux layout (Docker agents) extended:** Window 0 (claude) + Window 1 (poll.sh) + **Window 2 (recycler.sh) NEW**. The PID-1 watchdog has a third case block for window 2. Backend env render in `docker_agent_sync` writes `AGENT_RECYCLER_ENABLED` into `claude-config/.env` on sync-config; `/internal/bootstrap` delivers the key for live refetch. **Sparky out of scope by design:** `pgrep -x claude` (exact match) does not hit Sparky's `openclaude` binary → silent no-op without a code-path branch. **Soak validation:** 7-day soak window running since 2026-04-26T11:50:04Z. Sign-off in Plan 03-07 (T+7d ≥ 2026-05-03) fills ADR-024 with before/after numbers. **Rollback:** `AGENT_RECYCLER_ENABLED=false` in `docker/.env.agents` + `docker compose ... up -d --force-recreate` → recycler.sh disables itself via `exec sleep infinity`; claude accumulates again as before Phase 3.
- **2026-04-20** — Review policy trust-by-default (ADR-023). `boards.require_review_before_done` on `mc-dev` flipped from `True` to `False` (Migration 0088). Reflection decoupled from the board flag: the guard in `agent_scoped.py` now checks `enforce_reflection` + closing transition (review/done), independent of the board. `SOUL.md.j2` has a new `Review-Policy` block in the shared `role != "orchestrator"` area that states clearly when `mc review` is mandatory and when going straight to `mc done` is OK. The guard check now tests "does a reflection exist" instead of "is it the last comment" — progress updates after a reflection are now unproblematic. 1020 tests green (test_predone_validation, test_task_events, test_workflow_scenarios extended with explicit reflection posts).
- **2026-04-21** — `~/.mc/` home + workspace layout standardization. Migration 0087 sets `agents.workspace_path` consistently to `~/.mc/workspaces/<slug>`. Docker mount convention: `/workspace` (rw, per agent) + `/workspace-ref` (ro, the operator's `~/Workspace/Projects/` — only Rex/FreeCode/Sparky/Tester/Deployer/Researcher) + `/deliverables`. Shakespeare + Davinci get NO `/workspace-ref` (security reduction). The backend additionally gets `HOME/.mc` mounted (via docker-compose.yml). The `_container_workspace_path()` helper in `dispatch.py` translates host paths to container paths in the prompt. Symlink-based backward compat: `~/.openclaw/{agents,mcp-servers,plugins,skills} → ~/.mc/<same>`. Old workspaces archived as `~/.openclaw/*.pre-mc-migration/`. ADR-022.
- **2026-04-20** — Harness Phase 2 + Agent Personas. The `mc` CLI (`scripts/mc-cli/`) replaces ~2000 characters of curl boilerplate in the dispatch message with commands (`mc ack / done / review / blocked / failed / comment / checklist / question / help / deliverable / memory search`). Dispatch budget 2000 / 2500 / 4000 characters with the `_assemble_with_budget` helper. Memory on demand via the new `GET /me/memory/search`. Progress consolidated onto TaskChecklistItem (Migration 0082 migrates checkpoint comments to progress; `POST /checkpoint` → 410 Gone). Per-agent persona in the DB (`agents.soul_persona_md`, Migration 0084 + seed 0085). Team Reflection Charter + REFLECTION_REQUIRED_FIELDS in `backend/app/constants.py` as the single source of truth. Henry reduced to messenger scope (Migration 0083). Neo + Planner removed (Migration 0086). Workspace convention: `.mc-scratch/` (gitignored) + `.mc-deliverables/{task_id}/` (committed). ADR-020 + ADR-021.
- **2026-04-19** — LLM runtime registry in the DB + per-agent runtime switching for cli-bridge Docker agents. Migration 0077 (runtimes table + agents.runtime_id FK), Migration 0078 (qwen-coder-lms seed + Sparky link). `docker_agent_sync` + `/internal/bootstrap` inject OPENAI_BASE_URL + OPENAI_MODEL from the DB; entrypoint.sh exports both. Docker-compose Sparky hardcode removed. New runtime_types: `unsloth` (tmux lifecycle) + `openai_compatible` / `cloud` (probe-only). Frontend: runtime dropdown in agent detail with a colored left border per runtime type, locked badge for Boss/Henry. ADR-017 + ADR-018.
- **2026-04-18** — Boss Install System Phase 2 (MCP): New field `agents.mcp_servers` + `agent_templates.mcp_servers` (JSONB allowlist). New services: MCPRegistry (`mcp_registry.py`) + MCPSync (`mcp_sync.py`). New approval types: `install_mcp` + `uninstall_mcp`. Install executor: `_install_mcp` / `_uninstall_mcp` handlers with smoke-test rollback. Admin endpoints: `/api/v1/mcp-servers/*` + `PATCH /agents/{id}/mcp-servers`. Frontend: Settings → MCP section + Agent detail → MCP tab with MCPServerMatrix. **Pending**: Docker mount `~/.openclaw/mcp-servers:/mc-servers:ro` (requires agent restart). See ADR-016.
- **2026-04-18** — Boss Install System Phase 1: New endpoint `POST /api/v1/agent/install-requests` (agent-scoped, 5 guards). New approval types: install_skill, uninstall_skill, install_plugin, uninstall_plugin. New service: InstallExecutor (service-layer-direct). New table: install_log (audit trail + rollback pointer). Frontend: InstallRequestCard in the inbox. Phase 2 (MCP) + Phase 3 (Gateway) as separate releases. See ADR-015.
- **2026-04-18** — Dispatch fix for the `host` runtime: `NON_GATEWAY_RUNTIMES` constant in `dispatch.py` (central source). `find_dispatch_target()` now recognizes `host` as "always online", `auto_dispatch_task()` accepts pre-assigned host agents, `_extract_auth_token()` delivers `$MC_AGENT_TOKEN` for host as well. Dedicated `host_poll` dispatch branch (no RPC, task stays inbox → poll.sh claims it)
- **2026-04-17** — Boss host migration: Boss runs as a macOS launchd job (`com.openclaw.boss`) with the real `claude` binary (Opus 4.7, OAuth) instead of in the container. New runtime type `host` (Migration 0073). ttyd + WS proxy for the browser terminal. Container Boss commented out in `docker/docker-compose.agents.yml`. Authoritative scripts in `docker/boss-host/`. ADR-014
- **2026-04-12** — Phase F (Memory 3-layer rewrite), Phase G (ReflectionForm), Phase H (Plugin audit tab), Phase I (Consensus helper). ARCHITECTURE.md fully updated
- **2026-04-11/12** — Boss autonomy + 3-tier memory system (Qdrant). 6 phases + follow-ups A-E, G. Planner removed (Migration 0071). enforce_reflection=True. 68+ memories indexed in Qdrant. 819 backend tests green
- **2026-04-08** — MC V2 Docker agents deployed live. 8 deployment bugs fixed (Docker socket permissions, network isolation, tmux nologin zombie, PID 1 CPU spin, keystroke forwarding, endpoint conflict, settings symlink in the Docker mount, enabledPlugins array→dict)
- **2026-04-07** — MC V2 spec + plan finalized. 6 feature trains implemented (backend patches, frontend cleanup, Docker image, HTTP-poll queue, PTY terminal, Worker.sh PID lock)
- **2026-05-15** — M.4 3D Jarvis graph + voice tools (feature/vault-memory-foundation). The `/memory/graph` route (T10) assembles MemoryGraph3D (Three.js, react-force-graph-3d, forwardRef), ClusterOverlay (SVG RAF), GraphFilterSidebar, NoteSidePanel, VoiceHighlightBridge, TraversalAnimation. New hooks: `useVaultGraph` (TanStack Query, 60s staleTime), `useVaultStream` (WS live-invalidate), `useVoiceHighlight` (30s auto-clear). api.ts: `vault.graph()` added. Sidebar: Network icon link `/memory/graph` after the Brain icon. ARCHITECTURE.md vault section updated with M.2/M.3/M.4 status entries. No schema change, no new ADR (frontend-only assembly task).
- **2026-05-14** — M.1 read foundation for Vault-as-Source landed (spec `8226e8ba`, plan `bbf03fe1`, 13 tasks on the `feature/vault-memory-foundation` branch). New services: VaultIndex (SQLite FTS5), VaultActivity (Redis heatmap), VaultGit (stub), VaultEmbeddings (no-op stub), VaultWatcher (watchfiles FS watcher + quarantine). New routes: `GET /api/v1/vault/notes`, `/search`, `/note/{path}`. New scopes: `vault:read`, `vault:write`. ADR-034 (Proposed).
- **2026-03-xx** — Subagent dispatch (isolated sessions) as default. Kill switch `USE_SUBAGENT_DISPATCH=false` for rollback
- **2026-02-xx** — Dispatch ACK handshake (Migration 0018). Prevents task loss after an agent restart
- **2026-02-xx** — Agent help requests + clarification + structured blockers
- **2026-01-xx** — Credentials vault (Fernet-encrypted, Migration 0067)
- **2026-01-xx** — Unified Plugin Management (shared cache, DB assignment, skills UI)
