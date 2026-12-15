# Agent Configuration Standard

> **Gold-standard document.** This document describes the binding configuration of all agent roles in the Mission Control fleet. Every change to scopes, plugins or MCPs must be documented here. Authoritative source for scopes: `backend/app/scopes.py` `DEFAULT_SCOPES`.

**Created:** 2026-04-28
**Status:** Phase 11 — MCP Assignment Fixes + Config Standard
**Related ADRs:** ADR-013 (Settings SSoT), ADR-016 (MCP Management), ADR-025 (dispatch split)

---

## Overview

A fleet consists of agents in different roles. Each role has defined:

1. **Scopes** — which API endpoints the agent may use (enforced via TOOLS.md + `require_scope()`)
2. **CLI Plugins** — which Claude Code plugins are enabled in `settings.json`
3. **MCP servers** — which Model Context Protocol servers are assigned to the agent
4. **Runtime** — how the agent is started and managed

Goal of this document: any operator or developer can answer the question "What does a tester agent get?" without reverse engineering.

**Which agents you run is not listed here.** This document describes
ROLES, not a concrete fleet. Mission Control shows your own agents, their
models and containers under **Agents**; the container is always called
`mc-agent-<slug>`, and the image follows from the harness (see
`backend/app/services/compose_renderer.py`). A list at this spot would be
its author's fleet — and wrong after the next model change.

---

## Scope of Validity

| Area | Applies to |
|------|-----------|
| Scopes | All agents, all runtimes |
| CLI Plugins | Only CLI bridge and host agents (claude binary) |
| MCP servers | Only agents with a claude or openclaude binary |
| SOUL.md | All agents (different render mechanisms per runtime) |

The relay agent (OpenClaw Gateway) is a special role — MCP concepts do not apply.

---

## Role Architecture

| Role (AgentRole enum) | Purpose |
|------------------------|---------|
| `orchestrator` | Autonomous orchestrator, distributes tasks, makes decisions |
| `relay` | OpenClaw Gateway relay, front door for the operator |
| `reviewer` | Code review, security, quality assurance |
| `writer` | Content creation, documentation, video/graphics |
| `developer` | Feature implementation, bug fixing |
| `tester` | QA, browser automation, E2E tests |
| `deployer` | Deployment to Vercel, Docker, infra |
| `researcher` | Research, knowledge synthesis, lessons |
| `planner` | **RETIRED** — see below |

---

## Configuration Layers

Every agent has four independent configuration layers:

**1. SOUL.md (identity + lifecycle rules)**
Rendered via `backend/templates/SOUL.md.j2` — a Jinja2 template with role-specific branches. Never edit directly in the DB — it is overwritten on the next reprovision. To change: edit the template → rebuild the backend → sync-config.

**2. Scopes (API access)**
Stored as a JSON array in `agents.scopes` (DB). Controls TOOLS.md generation and backend `require_scope()` checks. Authoritative source: `DEFAULT_SCOPES` in `backend/app/scopes.py`. An empty array `[]` = every scope except the opt-in ones (`OPT_IN_SCOPES`: `comms:talk`, `chats:read`, `requests:create` — they count only when listed explicitly, ADR-110 §4). A sealed place (`agents.sealed`, ADR-110) holds a non-empty list within `SEALED_ALLOWED` and reaches only the routes in `backend/app/sealed_routes.py`.

**3. CLI Plugins (Claude Code extensions)**
Stored as a JSON array in `agents.cli_plugins` (DB). Rendered into `settings.json` as an `enabledPlugins` dict. Shared cache under `~/.openclaw/plugins/`. Change via `PATCH /api/v1/agents/{id}/skills` with `update_cli_plugins: true`.

**4. MCP servers (Model Context Protocol)**
Stored as a JSON array in `agents.mcp_servers` (DB). Rendered into `~/.mc/agents/{slug}/claude-config/.claude.json`. Three installed servers: `filesystem`, `higgsfield`, `playwright`. Null = all (legacy bug — always set explicitly).

---

## Role: orchestrator

### Purpose

Autonomous top-level orchestrator. The orchestrator receives tasks from the operator or the relay agent, creates subtasks, coordinates the worker team and makes architecture decisions. It never implements itself — it always delegates.

### Scopes

The orchestrator has every scope except the opt-in ones (`DEFAULT_ALL_SCOPES`) — identical to the `lead` default for backward-compat reasons:

- `tasks:read` — task read access
- `tasks:write` — task status changes
- `tasks:create` — create new tasks
- `tasks:manage` — task administration
- `knowledge:read` — read the knowledge base
- `knowledge:write` — write the knowledge base
- `memory:read` — read board memory
- `memory:write` — write board memory
- `approvals:create` — raise approval requests
- `chat:write` — send chat messages
- `agents:manage` — create and manage agents
- `content:submit` — submit content
- `heartbeat` — send heartbeat
- `deploy:execute` — start deployments
- `project:read` — read project metadata
- `project:write` — write project metadata
- `tasks:help` — raise help requests
- `credentials:read` — read the credentials vault

### CLI Plugins

```
code-review, discord, firecrawl, frontend-design, playground, playwright,
skill-creator, supabase, superpowers, ui-ux-pro-max, vercel,
voltagent-core-dev, voltagent-meta, voltagent-research,
document-skills, example-skills, claude-api, github
```

The orchestrator is the fully equipped agent — it gets all available plugins.

### MCP Servers

```
[] (empty — no MCP)
```

**Why no MCP:** The orchestrator runs as a host process (launchd), not in a Docker container. The MCP sync mechanism (`PATCH mcp-servers`) writes to `~/.mc/agents/<slug>/claude-config/.claude.json`, not into the active `boss-host/` workspace directory. The orchestrator uses direct CLI commands and subagent delegation instead of MCP tools.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "orchestrator" %}
```

Orchestrator-specific identity: autonomous orchestrator, decision maker, no direct implementing.

### Runtime Notes

- **Runtime:** `host` — no Docker, runs directly on the operator's Mac
- **Start:** `launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.openclaw.boss.plist`
- **Stop:** `launchctl bootout gui/$(id -u) com.openclaw.boss`
- **Active workspace:** `boss-host/` (not `boss/` — the legacy directory is no longer used)
- **sync-config:** Fails with 400 (`No gateway configured`) — the orchestrator has `gateway_id=null`. Make config changes directly in the `boss-host/` files
- **DB sync:** `PATCH mcp-servers` writes to `boss/claude-config/` (wrong path) — ignore this for the orchestrator
- **Restart after a config change:** `launchctl bootout` + `launchctl bootstrap`

---

## Role: relay

### Purpose

OpenClaw Gateway relay. The relay agent is the front door for the operator — it receives instructions via Telegram/chat, forwards them to the agent team and aggregates results. No local process — it runs exclusively in the OpenClaw Gateway.

### Scopes

The relay agent has every scope except the opt-in ones (`DEFAULT_ALL_SCOPES`) — identical to orchestrator:

- `tasks:read`, `tasks:write`, `tasks:create`, `tasks:manage`
- `knowledge:read`, `knowledge:write`
- `memory:read`, `memory:write`
- `approvals:create`, `chat:write`, `agents:manage`, `content:submit`
- `heartbeat`, `deploy:execute`, `project:read`, `project:write`
- `tasks:help`, `credentials:read`

### CLI Plugins

```
[] (none — not applicable)
```

The relay agent has no local `claude` process. CLI plugin concepts do not apply to the gateway runtime.

### MCP Servers

```
N/A (not applicable)
```

MCP is a Claude Code / claude-binary concept. The relay agent runs in the OpenClaw Gateway, which does not manage a local LLM client. `agents.mcp_servers = []` in the DB, but the value is never rendered or applied.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "relay" %}
```

Relay-specific identity: the operator's personal right hand, coordinator, communication hub.

### Runtime Notes

- **Runtime:** `openclaw` — no local binary, no `.claude.json`, no `settings.json`
- **SOUL.md sync:** Via gateway RPC (`rpc.agents_files_set("SOUL.md", content)`) — the gateway manages the system prompt
- **sync-config:** Works via the OpenClaw path — pushes SOUL.md via RPC
- **After sync-config:** No container restart needed — the gateway loads SOUL.md automatically
- **No disk files:** `~/.mc/agents/<slug>/` does not exist on the host for this agent — no claude-config, no plugins

---

## Role: reviewer

### Purpose

Code review, security analysis and quality assurance. The reviewer checks the developer agents' work, gives structured feedback and sets tasks to `done` (approve) or `in_progress` (request changes).

### Scopes

From `DEFAULT_SCOPES[AgentRole.REVIEWER]` in `scopes.py`:

- `tasks:read` — read tasks and their details
- `tasks:write` — change task status (review → done / in_progress)
- `knowledge:read` — read project documentation
- `knowledge:write` — document review findings
- `memory:read` — read earlier lessons and decisions
- `approvals:create` — raise approval requests to the operator
- `chat:write` — write feedback comments
- `heartbeat` — send heartbeat
- `tasks:help` — raise help requests

**Deliberately absent:** `memory:write`, `tasks:create`, `agents:manage`, `deploy:execute`, `credentials:read`, `project:read/write`

The reviewer documents findings in knowledge (`knowledge:write`) but does not write to board memory. Task creation and agent management are the orchestrator's domain.

### CLI Plugins

```
code-review, discord, firecrawl, playground, superpowers, skill-creator,
document-skills, example-skills, github, playwright
```

Code-review plugin for structured review feedback. playwright for visual verification of frontend changes. Discord for direct communication.

### MCP Servers

```
["filesystem"]
```

**Why filesystem:** The reviewer frequently reads local project files directly for code review — direct file access via MCP is more efficient than `cat` commands.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "reviewer" %}
```

Reviewer-specific identity: critical, precise, security-conscious. Knows good code quality.

### Runtime Notes

- **Runtime:** `cli-bridge` — Docker container, `mc-claude-agent:latest` image
- **Binary:** `claude` (native Anthropic CLI) + `CLAUDE_CODE_OAUTH_TOKEN`
- **Workspace:** `~/.mc/agents/<slug>/claude-config/` (bind-mounted as `/home/agent/.claude/`)
- **sync-config:** Runs via `docker_agent_sync.sync_docker_agent_files()` — writes directly into the bind mount
- **Container restart:** After `PATCH mcp-servers` the container must be restarted so that `.claude.json` is read in

---

## Role: writer

### Purpose

Content creation, documentation, blog posts, video scripts and graphics production. Two specialized agents: a video/graphics writer and a text/content writer.

### Scopes

From `DEFAULT_SCOPES[AgentRole.WRITER]` in `scopes.py`:

- `knowledge:read` — read project documentation and reference material
- `memory:read` — look up earlier content decisions
- `chat:write` — chat communication
- `content:submit` — submit final content
- `heartbeat` — send heartbeat
- `tasks:help` — raise help requests

**Deliberately absent:** `tasks:write`, `tasks:create`, `knowledge:write`, `memory:write`, `agents:manage`, `deploy:execute`, `credentials:read`, `project:read/write`

Writer agents are pure content producers. They read context, create content and submit it — no system access, no task status changes except via orchestrator delegation.

### CLI Plugins

**Video/graphics specialist:**
```
frontend-design, playground, skill-creator, superpowers, ui-ux-pro-max,
code-review, discord, github, firecrawl, remotion-superpowers,
document-skills, example-skills
```

The video/graphics writer has `remotion-superpowers` — a specialized plugin for programmatic video creation (Remotion framework). `ui-ux-pro-max` and `frontend-design` for visual tasks.

**Text/content specialist:**
```
github, skill-creator, firecrawl, superpowers, document-skills, example-skills
```

The text/content writer has a narrower plugin set — focused on research (firecrawl), GitHub (content publishing) and standard utilities.

### MCP Servers

```
[] (empty)
```

**Why no MCP:** Writer agents create content via natural language and CLI tools. Direct filesystem or browser-automation access is not part of the writer workflow.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "writer" %}
```

Writer-specific identity: creative, style-conscious. Different personas per agent (video/graphics = artist, text = writer).

### Runtime Notes

- **Runtime:** `cli-bridge` — Docker container, `mc-claude-agent:latest` image
- **Binary:** `claude` (native Anthropic CLI) + `CLAUDE_CODE_OAUTH_TOKEN`
- **Workspace per agent:** `~/.mc/agents/<slug>/claude-config/`
- **Note:** The `remotion-superpowers` plugin is only on the video/graphics writer — for new writer agents, check whether the plugin is needed

---

## Role: developer

### Purpose

Feature implementation, bug fixing, code changes. Developer agents receive concrete implementation tasks, work in Git branches and set the status to `review` when done.

### Scopes

From `DEFAULT_SCOPES[AgentRole.DEVELOPER]` in `scopes.py`:

- `tasks:read` — read tasks and their details
- `tasks:write` — change task status (in_progress → review/blocked/failed)
- `knowledge:read` — read project documentation and API references
- `knowledge:write` — document lessons and findings
- `memory:read` — read board memory and earlier decisions
- `memory:write` — write learnings to board memory
- `approvals:create` — approval requests for architecture decisions
- `chat:write` — status updates and questions
- `heartbeat` — send heartbeat
- `project:read` — read project metadata and GitHub repo URL
- `project:write` — update project status
- `tasks:help` — raise help requests
- `credentials:read` — read API keys and secrets from the credentials vault

**Not present:** `tasks:create`, `agents:manage`, `deploy:execute`

Developers do not create tasks themselves (orchestrator domain) and do not deploy themselves (deployer domain).

### CLI Plugins

**General-purpose developer agent:**
```
superpowers, github, skill-creator, code-review, frontend-design, playground,
document-skills, example-skills, claude-api, playwright
```

**Workhorse developer agent (local LLM):**
```
code-review, discord, firecrawl, frontend-design, github, skill-creator,
supabase, superpowers, ui-ux-pro-max, voltagent-research,
document-skills, example-skills, claude-api, playwright
```

The workhorse developer has `supabase` and `voltagent-research` — more specialized for backend infrastructure and research tasks.

### MCP Servers

```
[] (empty)
```

**Why no MCP:** Developer agents work via the `claude` CLI with editor integration (Read/Write/Edit tools). The playwright MCP is for browser automation (tester domain). Direct filesystem access via MCP would compete with Claude's native file tools.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "developer" %}
```

Developer-specific identity: pragmatic, solution-oriented, knows the MC codebase.

### Runtime Notes

- **Runtime:** `docker` (`mc-agent-base:latest`, openclaude — against a cloud model or against a local OpenAI-compatible runtime) — `exec openclaude --append-system-prompt`
- **Workspace:** `~/.mc/agents/<slug>/claude-config/`
- **sync-config (workhorse agent):** Routing via the OpenClaw path using the agent's `gateway_agent_id` — pushes SOUL.md via RPC. `.claude.json` is written directly into the bind mount via `PATCH mcp-servers`
- **sync-config (general-purpose agent):** Routing via the OpenClaw path using the agent's `gateway_agent_id` — both are registered in the gateway

---

## Role: tester

### Purpose

QA automation, browser tests, end-to-end tests. Tester agents run test suites, create Playwright tests and visually verify deployments.

### Scopes

From `DEFAULT_SCOPES[AgentRole.TESTER]` in `scopes.py`:

- `tasks:read` — read tasks and test requirements
- `tasks:write` — set task status after test completion
- `knowledge:read` — read existing test documentation
- `knowledge:write` — document test results and findings
- `memory:write` — write test learnings to board memory
- `chat:write` — communicate test reports
- `heartbeat` — send heartbeat
- `tasks:help` — raise help requests
- `credentials:read` — test accounts and API keys from the credentials vault

**Not present:** `memory:read`, `tasks:create`, `agents:manage`, `deploy:execute`, `project:read/write`

Testers write findings (`memory:write`) but do not systematically read the entire memory context.

### CLI Plugins

```
superpowers, github, skill-creator, code-review, playwright, document-skills, example-skills
```

`playwright` plugin for browser automation and snapshot tests.

### MCP Servers

```
["playwright"]
```

**Why playwright MCP:** Tester agents perform browser automation as their primary task. The playwright MCP server (`mcr.microsoft.com/playwright/mcp`, HTTP transport) enables browser control via the MCP protocol — more efficient than CLI commands for complex UI tests.

**Transport:** HTTP (Docker container `playwright/mcp`). The container must be reachable while the tester is running.

**Why not filesystem:** The tester reads test code via Claude's native file tools. Direct MCP filesystem access is not necessary.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "tester" %}
```

Tester-specific identity: methodical, detail-oriented, knows testing best practices.

### Runtime Notes

- **Runtime:** `cli-bridge` — Docker container, `mc-claude-agent:latest` image
- **Binary:** `claude` (native Anthropic CLI) + `CLAUDE_CODE_OAUTH_TOKEN`
- **Workspace:** `~/.mc/agents/<slug>/claude-config/`
- **playwright MCP prerequisite:** The `mcr.microsoft.com/playwright/mcp` Docker image must be running and reachable from the tester container
- **After `PATCH mcp-servers`:** Container restart required (`docker compose -f docker/docker-compose.agents.yml restart mc-agent-<slug>`)

---

## Role: deployer

### Purpose

Deployment automation for Vercel, Docker and other infrastructure. Deployer agents run deployment commands, monitor the deploy status and report results.

### Scopes

From `DEFAULT_SCOPES[AgentRole.DEPLOYER]` in `scopes.py`:

- `tasks:read` — read tasks and deployment requirements
- `tasks:write` — set task status after deployment
- `knowledge:read` — read deployment documentation and runbooks
- `knowledge:write` — document deployment results
- `memory:write` — record deployment learnings
- `chat:write` — communicate deploy status
- `heartbeat` — send heartbeat
- `deploy:execute` — start deployments (e.g. `POST /api/v1/deployments`)
- `tasks:help` — raise help requests
- `credentials:read` — deployment credentials (Vercel token, etc.) from the vault

**Not present:** `memory:read`, `tasks:create`, `agents:manage`, `project:read/write`

`deploy:execute` is the exclusive scope for deployment operations — only deployer agents have this access.

### CLI Plugins

```
superpowers, github, skill-creator, vercel, document-skills
```

`vercel` plugin for Vercel deployments. `github` for deployment branches and release management.

### MCP Servers

```
[] (empty)
```

**Why no MCP:** The deployer uses the Vercel CLI, GitHub CLI (`gh`) and Docker CLI — all via shell commands in Claude's Bash tool. MCP tools would add no value and needlessly widen the attack surface.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "deployer" %}
```

Deployer-specific identity: precise, understands deployment risks, confirms before irreversible operations.

### Runtime Notes

- **Runtime:** `cli-bridge` — Docker container, `mc-claude-agent:latest` image
- **Binary:** `claude` (native Anthropic CLI) + `CLAUDE_CODE_OAUTH_TOKEN`
- **Workspace:** `~/.mc/agents/<slug>/claude-config/`
- **Vercel auth:** Via `credentials:read` + credentials vault (no hardcoded token)
- **GitHub auth:** Via the `GH_TOKEN` env var in the container

---

## Role: researcher

### Purpose

Research, knowledge synthesis and lesson extraction. Researcher agents conduct deep research, write knowledge base entries and distill findings into structured lessons.

### Scopes

From `DEFAULT_SCOPES[AgentRole.RESEARCHER]` in `scopes.py`:

- `knowledge:read` — read existing knowledge (knowledge base, board memory)
- `knowledge:write` — write research results to the knowledge base
- `memory:read` — look up earlier lessons (for mc memory search, reflection flow)
- `memory:write` — write new lessons to board memory
- `chat:write` — communicate research reports
- `content:submit` — submit content artifacts
- `heartbeat` — send heartbeat
- `project:read` — understand project context for research
- `project:write` — write research findings into project documentation
- `tasks:help` — raise help requests

**Note:** `memory:read` was added to the researcher in phase v0.5 (2026-04-23). Before that, `mc memory search` failed with 403 — the lesson reflection loop was broken. Never remove it again.

**Not present:** `tasks:write`, `tasks:create`, `agents:manage`, `deploy:execute`, `approvals:create`, `credentials:read`

### CLI Plugins

```
superpowers, github, skill-creator, firecrawl, voltagent-research, document-skills
```

`firecrawl` for web scraping and research. `voltagent-research` for structured research workflows.

### MCP Servers

```
[] (empty)
```

**Why no MCP:** The researcher uses the `firecrawl` plugin and web search commands for research. MCP filesystem is not necessary — the researcher reads external sources, not local codebases. MCP access would inappropriately widen the research scope.

### SOUL.md Template

Branch in `backend/templates/SOUL.md.j2`:
```jinja2
{% elif agent.role == "researcher" %}
```

Researcher-specific identity: analytical, source-oriented, structured.

### Runtime Notes

- **Runtime:** `cli-bridge` — Docker container, `mc-claude-agent:latest` image
- **Binary:** `claude` (native Anthropic CLI) + `CLAUDE_CODE_OAUTH_TOKEN`
- **Workspace:** `~/.mc/agents/<slug>/claude-config/`

---

## Role: planner (RETIRED)

### Why It Was Retired

The `planner` role and all planner agents were removed in **phase 9 (2026-04-28)**.

**Background:** A dedicated planner agent was responsible for structured phase planning. The role turned out to be a bottleneck: the orchestrator has the same planning context and all necessary scopes. A separate planner created an unnecessary dispatch hop with no added value.

**Current state:**
- No active agent has `role = "planner"` in the DB
- Ghost planner agents were removed (no longer in the DB)
- `AgentRole.PLANNER` enum and `DEFAULT_SCOPES[AgentRole.PLANNER]` remain in `scopes.py` (backward compat for existing scope checks)
- `_find_planning_agent()` in `dispatch.py` still checks for a planner — if none is found, it falls back to the board lead (the relay agent)

**Scopes the planner had (historical):**
`tasks:read`, `knowledge:read/write`, `memory:write`, `approvals:create`, `chat:write`, `heartbeat`, `project:read/write`, `tasks:help`

**If a new planner agent is wanted:** Create a new agent with `role="planner"` — the template and the scopes are still there. The orchestrator currently takes over the planning function.

---

## Changing Configuration — Workflows

### 1. Change Scopes

Scopes are stored in the DB and rendered to the agent via TOOLS.md.

```bash
# Option A: Via API (recommended)
curl -X PATCH http://localhost/api/v1/agents/{agent_id} \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"scopes": ["tasks:read", "tasks:write", "knowledge:read", ...]}'

# Afterwards: sync-config so that TOOLS.md is regenerated
curl -X POST http://localhost/api/v1/agents/{agent_id}/sync-config \
  -H "Authorization: Bearer $TOKEN"

# Option B: Directly in the DB (emergencies only)
docker compose exec db psql -U mc mission_control
UPDATE agents SET scopes = '["tasks:read", "tasks:write"]' WHERE name = '<agent-name>';
```

**After the change:** sync-config generates a new TOOLS.md. A container restart is NOT strictly necessary (TOOLS.md is loaded via append-system-prompt at the next claude start).

### 2. Change CLI Plugins

```bash
# Via API — re-renders settings.json + restarts the worker
curl -X PATCH http://localhost/api/v1/agents/{agent_id}/skills \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{
    "update_cli_plugins": true,
    "cli_plugins": ["superpowers@claude-plugins-official", "github@claude-plugins-official"]
  }'
```

Plugin keys have the format `{name}@{publisher}`. All installed plugins: `GET /api/v1/plugins`.

**Important:** `enabledPlugins` in `settings.json` MUST be a dict, not an array. `plugin_manager.py` renders correctly — never edit `settings.json` manually.

### 3. Change MCP Servers

```bash
# Set (overwrites completely)
curl -X PATCH http://localhost/api/v1/agents/{agent_id}/mcp-servers \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mcp_servers": ["playwright"]}'

# Reset to empty
curl -X PATCH http://localhost/api/v1/agents/{agent_id}/mcp-servers \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"mcp_servers": []}'
```

**After `PATCH mcp-servers`:** A container restart is mandatory — the claude binary reads `.claude.json` only at startup.

```bash
docker compose -f docker/docker-compose.agents.yml restart mc-agent-{slug}
```

**Available MCP names:** `filesystem`, `higgsfield`, `playwright`
**Semantics:** `null` = all (legacy bug), `[]` = none, `["name"]` = explicit (recommended)

### 4. Change SOUL.md

```bash
# 1. Edit the template (NEVER edit the DB directly)
vi backend/templates/SOUL.md.j2

# 2. Rebuild the backend
docker compose up --build -d backend

# 3. sync-config to push the new SOUL.md
curl -X POST http://localhost/api/v1/agents/{agent_id}/sync-config \
  -H "Authorization: Bearer $TOKEN"

# For the relay agent: PUT /config/soul_md + sync-config (since there is no --append-system-prompt)
curl -X PUT http://localhost/api/v1/agents/{relay_agent_id}/config/soul_md \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"soul_md": "..."}'
```

**Absolute prohibition:** Never edit soul_md directly in the DB — it is overwritten on the next reprovision.

### 5. Add a New Agent to a Role

```bash
# 1. Create the agent (automatically sets DEFAULT_SCOPES for the role)
curl -X POST http://localhost/api/v1/agents \
  -H "Authorization: Bearer $TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"name": "NewAgent", "role": "developer", "model": "claude-sonnet-4-6"}'

# 2. Provision (creates workspace, SOUL.md, TOOLS.md)
curl -X POST http://localhost/api/v1/agents/{id}/provision \
  -H "Authorization: Bearer $TOKEN"

# 3. Assign plugins (optional, default = all)
# 4. Set MCP (always set explicitly — never leave null)
curl -X PATCH http://localhost/api/v1/agents/{id}/mcp-servers \
  -H "Authorization: Bearer $TOKEN" \
  -d '{"mcp_servers": []}'
```

---

## Change History

| Date | Version | Change |
|-------|---------|---------|
| 2026-04-28 | 1.0 | Created as part of phase 11 (AUD-07). 8 active roles + planner retired documented. MCP target state after phase 11 recorded. |
