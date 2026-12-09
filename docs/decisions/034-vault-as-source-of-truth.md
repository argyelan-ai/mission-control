# ADR-034 — Vault as Source of Truth (Karpathy-Wiki Memory)

**Status:** Accepted (M.1-M.5 live, merged to main as `0b35ed83` on 2026-05-15)
**Date:** 2026-05-14 (Proposed) · 2026-05-15 (Accepted)
**Scope:** Backend/Memory · Backend/Services · Infra/Storage · Agent Protocol

_Translated from German 2026-12; content unchanged._

## Context

### Current state (phase 7 — 1-way export)

Before this ADR, `board_memory` (PostgreSQL table) is the sole knowledge store for agents, boards and global knowledge. Phase 7 (Obsidian view-only export) built a one-way mirror to `~/.mc/vault/`: `ObsidianExportService` renders BoardMemory rows as Markdown files in the vault folder.

**The structural problem:** Agents cannot write directly into the vault. Every knowledge entry has to go through the backend via REST API (`POST /knowledge`). This turns agent-side insights into a remote-access protocol instead of a natural write flow.

Consequences:
- Lessons and decisions only come into being when the agent makes an API call — "falling out of context" (e.g. context compaction, container restart) destroys unsaved insights
- The Obsidian view is read-only from the agent's perspective — the knowledge graph is created in the backend, not at the agent
- No real agent ownership of knowledge — the `agents/{slug}/` directory exists, but only as a mirror

### Karpathy pattern as the solution

Andrej Karpathy's blog post style: Markdown files in a git repo as the primary knowledge store. The "llmwiki" pattern: SQLite FTS5 as a rebuildable index over a filesystem. No data loss on index loss (the vault is the source of truth, not the index).

**MC Memory Vault**: Each agent has `~/.mc/vault/agents/{slug}/` as its own write space. Cross-agent communication via `~/.mc/vault/_inbox/{target}/`. The backend is a watcher + compaction service, not the primary store.

**Spec:** `docs/superpowers/specs/2026-05-14-mc-memory-vault-as-source-design.md`

## Decision

**The Markdown vault (`~/.mc/vault/`) becomes the source of truth for lessons, decisions, knowledge, concepts.** The backend (`board_memory` table + PostgreSQL) is a watcher, inbox compactor and compatibility shim during the migration — no longer the primary write path.

### M.1 — Read Foundation (2026-05-14, this implementation)

M.1 implements the read infrastructure and the watcher:

| Service | File | Purpose |
|---|---|---|
| `VaultIndex` | `services/vault_index.py` | SQLite FTS5 (`.mc_index.db`), upsert + search, rebuild_from_vault() |
| `VaultActivity` | `services/vault_activity.py` | Redis sorted-set heatmap, track_write(), get_hot_paths() |
| `VaultGit` | `services/vault_git.py` | Stub for M.2 (commit + push per agent write) |
| `VaultEmbeddings` | `services/vault_embeddings.py` | No-op stub for M.1 — full DGX→Qdrant wiring in M.2 |
| `VaultWatcher` | `services/vault_watcher.py` | `watchfiles`-based FS watcher, validates + indexes new/changed .md files, quarantines invalid ones |
| `vault.py` (router) | `routers/vault.py` | `GET /api/v1/vault/notes`, `/search`, `/note/{path}` — user JWT auth |

**New API endpoints (M.1):**
- `GET /api/v1/vault/notes?agent=&type=&limit=&offset=` — paginated vault notes from the FTS index
- `GET /api/v1/vault/search?q=&agent=&type=&limit=` — FTS5 full-text search
- `GET /api/v1/vault/note/{path}` — single note (frontmatter + body)

**New scopes (M.1):**
- `vault:read` — agents can read the vault (GET /vault/*)
- `vault:write` — agents can write directly into the vault (M.2+)

**Lifespan registration:** VaultWatcher and VaultIndex are started/stopped in the `main.py` lifespan hook.

### M.2 — Write Foundation (2026-05-14, implemented)

- `VaultCompactor` + `POST /agent/vault/note` writes via inbox envelope
- Alembic 0112: 881 board_memory rows → fresh Markdown with `id` frontmatter (schema gap from M.1 closed). 884 phase 7 legacy files archived in `~/.mc/vault.phase7-pre-m2-20260515-000723`. 0 conflicts, 0 rejects.
- VaultGit live: auto-commit + push after every write
- VaultEmbeddings live: Qdrant `memory_vault` collection via Spark DGX
- `on_moved` Linux inotify handler in VaultWatcher (filesystem move events)

### M.3 — Agent Rollout (2026-05-14/15, implemented)

- 8 cli-bridge Docker agents get `vault:read+vault:write` scopes via SQL UPDATE
- `compose_renderer.write_compose_agents()` writes a `${HOME}/.mc/vault:/vault:rw` volume mount + `AGENT_VAULT_PATH=/vault/agents/{slug}` + `AGENT_VAULT_INBOX=/vault/_inbox` env vars into `docker/docker-compose.agents.yml`
- `tools_md_builder.py` renders a vault section in the TOOLS.md of all authorized agents
- `SOUL.md.j2` update: vault discipline (own folder belongs to the agent, no cross-writes without the inbox)
- `obsidian_export_enabled=False` (phase 7 export disabled)

### M.4 — Visual Graph + Voice (2026-05-15, implemented)

- `GET /vault/graph` backend: sklearn k-means clustering, wikilink edges, Qdrant similarity edges (W3-A), Redis heatmap
- WebSocket `/vault/stream` for live updates + `/voice-highlight` bridge
- Frontend `MemoryGraph2D` (react-force-graph-2d, Obsidian style):
  - `nodeRadiusFromLinkCount` 2-18px sqrt scaling → visible hub hierarchy
  - `charge=-300, linkDistance=25` for Karpathy spread
  - `forceX(0)/forceY(0).strength(0.12)` for a spherical shape (see Lessons)
  - Filter-aware edge dimming, no auto-zoomToFit
- Voice worker (xAI Grok via LiveKit): `vault_briefing`, `vault_search`, `vault_write_note` tools

### M.5 — BoardMemory Deprecation (2026-05-15, implemented)

- `board_memory` table devalued in migration 0112 — data migrated into the vault, write path switched to the vault API
- `services/auto_memory.py:record_task_completion()` now writes as a TaskComment instead of BoardMemory (W4 audit-trail separation)
- `services/obsidian_export.py` deprecated
- BoardMemory is kept for legacy read access (no breaking change)

### Boss + Voice Rollout (2026-05-15, implemented)

The eight Docker agents got their scopes via an ad-hoc SQL UPDATE during M.3. Boss (host runtime, native claude CLI) and Voice (host runtime, xAI Grok worker) were overlooked in the process — neither is part of the cli-bridge Docker compose group.

Fix (commits `c6b6d59e` + `5ab24da5`):
- Alembic 0114: idempotent scope grant for Boss + Voice
- Boss `agent.env`: `AGENT_VAULT_PATH=$HOME/.mc/vault/agents/boss` + `AGENT_VAULT_INBOX=$HOME/.mc/vault/_inbox` (host paths, since Boss runs natively)
- `tools_md_builder.generate_tools_md(..., runtime="host")` — new runtime variant phrases `"host-Pfad ~/.mc/vault/..."` (German runtime string; "host path") instead of `"im Container"` ("in the container")
- Boss `claude-config/TOOLS.md` regenerated with the vault section
- Voice: no TOOLS.md regeneration needed — Voice uses no Claude CLI but xAI function calling via `voice_worker/mc_client.py:vault_*`

**Henry is deliberately left out** — OpenClaw Council gateway agent, not an MC-orchestrated worker. Has no identity of its own in the MC sense.

## Alternatives

- **Palinode (Apple Notes MCP-based):** Rejected — no OSS license, no agent write access without AppleScript, not containerizable.

- **basic-memory:** Rejected — AGPL license (incompatible with the MC license policy), single-writer architecture (no multi-agent concurrent write without conflicts), no native Redis activity tracking.

- **Keep the Obsidian vault as a read-only mirror (phase 7 status quo):** Rejected — does not solve the fundamental problem (agents cannot manage their knowledge independently). Every insight stays tied to the moment of the REST API call.

- **Qdrant as the primary store (vector-first):** Rejected — no human-readable knowledge graph, no git-history audit trail, Qdrant is a fail-soft addition, not a replacement. Vector search is a retrieval layer over the vault, not the vault itself.

- **Git repo directly (without an SQLite index):** Rejected — FTS5 search over Markdown files without an index is O(n) for every query. An SQLite rebuild takes < 1s for typical vault sizes (1k-10k files). The llmwiki pattern is battle-tested.

## Consequences

### Positive

- **Agent ownership:** agents can store their knowledge in a natural write flow — no context loss on context compaction or container restart if lessons are already in the vault
- **Offline-resilient:** the vault is a local filesystem — no PostgreSQL outage loses knowledge. The index is rebuildable from the vault
- **Natively Obsidian-compatible:** the vault layout is Obsidian-compatible by design. No separate export pipeline needed any more (OBS-* services are deprecated in M.3)
- **Git history:** every agent write is committed in `vault.git` — complete knowledge history
- **FTS5 search < 50ms:** local SQLite search is significantly faster than PostgreSQL full-text at vault sizes
- **Heatmap via Redis:** `VaultActivity` enables "which files are edited most often" — input for the Lorenz-attractor knowledge graph in M.4+

### Negative

- **Migration effort:** BoardMemory entries have to be migrated into the vault in M.5. ~1k-2k rows, automatable via a migration script, but coordination with the live system is needed
- **Filesystem dependency:** the backend container must have `~/.mc/vault` mounted. Already the case in production via the `${HOME}/.mc` mount in `docker-compose.yml`
- **Quarantine maintenance:** VaultWatcher quarantines invalid .md files to `~/.mc/vault/_quarantine/`. The operator has to empty the quarantine occasionally (no auto-delete)
- **`watchfiles` dependency:** new Python dependency in the backend. Fail-soft on a watchfiles error: the index stays at the current state, `rebuild_from_vault()` can be triggered manually

### Schema gap: phase 7 export without an `id` field (resolved in the M.2 cutover)

The E2E test (T12, 2026-05-14) uncovered an important schema gap: the phase 7 Obsidian export (`obsidian_export.py`) writes no `id` fields into the frontmatter of the exported Markdown files.

**Resolution:** Alembic 0112 (`board_memory → vault`) backfills `id` from `memory/{board_id}/{entry_id}` into all newly written Markdown files. The phase 7 export directory is archived in `~/.mc/vault.phase7-pre-m2-20260515-000723` (884 stale files), the new migration writes 881 fresh files with correct frontmatter. Schema gap closed.

### Lessons Learned (2026-05-15)

Three non-obvious bugs from the live rollout phase, documented here because they would otherwise repeat the next time force-graph or constraint tuning is done:

1. **`d3-force.forceCenter` has no `.strength()` method.** Calls to `forceCenter.strength(0.5)` are silently ignored — no error, no warning, but also no effect. For spherical layouts: set `forceX(0).strength(0.12)` + `forceY(0).strength(0.12)` explicitly. See the memory entry `d3-force-center-strength-noop` (the operator's local Claude memory, not part of this repo).

2. **W3-C `related_notes min_length=2` was too strict.** The first note in a new vault area legitimately has no neighbors. Constraint relaxed to `min=0`, `max=8` stays. The `vault_wikilink_backfill` job links orphans retroactively via Qdrant similarity + Spark LLM.

3. **`tools_md_builder.py` hardcoded the phrasing `"im Container"` (German runtime string; "in the container").** Host-runtime agents (Boss) saw "mapped to `/vault/agents/boss/` in the container" although they run natively. A new `runtime` parameter with default `"docker"` adapts the phrasing. Boss gets `runtime="host"` → `"host-Pfad ~/.mc/vault/agents/boss/"` (German runtime string; "host path").

### Services affected by M.5 (BoardMemory deprecation)

With the full switchover, the following services are adapted:
- `services/obsidian_export.py` — deprecated, replaced by direct agent write
- `services/auto_memory.py` — writes to the vault instead of `board_memory`
- `services/intelligence.py` — reads the vault instead of `board_memory` for the lesson layer
- `routers/memory.py` + `routers/knowledge.py` — shims onto vault endpoints
- Frontend `/memory` — new VaultPage instead of BoardMemory tabs (M.3)

### NOTICE for llmwiki pattern users

The SQLite file `~/.mc/vault/.mc_index.db` is generator-managed — **never edit it manually**. On index corruption: `POST /api/v1/vault/rebuild` (admin only) or `python3 -c "from app.services.vault_index import VaultIndex; ..."` in the backend container. A backup via `cp .mc_index.db .mc_index.db.bak` is sufficient (no Qdrant backup needed — Qdrant is rebuildable).

## References

- **Spec:** `docs/superpowers/specs/2026-05-14-mc-memory-vault-as-source-design.md`
- **Plan:** `docs/superpowers/plans/2026-05-14-vault-memory-m1-read-foundation.md`
- Affected files (M.1):
  - `backend/app/services/vault_index.py` — FTS5 SQLite index
  - `backend/app/services/vault_activity.py` — Redis heatmap
  - `backend/app/services/vault_git.py` — git stub
  - `backend/app/services/vault_embeddings.py` — embeddings no-op stub
  - `backend/app/services/vault_watcher.py` — FS watcher + quarantine
  - `backend/app/routers/vault.py` — read API
  - `backend/app/main.py` — lifespan registration
  - `backend/app/config.py` — `vault_path`, `vault_embed_enabled` settings
  - `backend/tests/test_vault_*.py` — tests
- Commits (M.1, 2026-05-14):
  - `8226e8ba` — docs(spec): MC Memory Vault as Source of Truth
  - `bbf03fe1` — docs(plan): M.1 Read Foundation implementation plan (13 tasks)
  - `0011890e` — feat(vault): add deps, vault_path config, vault scopes, NOTICE
  - `ffafc227` — feat(vault): SQLite FTS5 index with upsert (llmwiki pattern)
  - `88747d65` — feat(vault): DGX → Qdrant embeddings adapter with fail-soft
  - `1d02eb84` — feat(vault): Redis sortedset activity tracker for heatmap
  - `4817f0a5` — feat(vault): rebuild_from_vault() — full re-index walking md files
  - `3af19035` — feat(vault): watchdog-based VaultWatcher with validation + quarantine
  - `9b6a48b0` — feat(vault): read API routes — /notes, /search, /note/{path}
  - `4d17f435` — feat(vault): wire vault services into FastAPI lifespan
  - `fe3ea9af` — test(vault): e2e integration test against real vault subset
- Commits (M.2-M.4, 2026-05-14/15):
  - Alembic 0112 — `board_memory → vault` cutover migration (881 rows, id backfill)
  - `81101319` — fix(vault): auto-rebuild FTS5 index after destructive schema migration
  - `a83f3d10` — fix(vault): Qdrant API + TS errors after live orchestrator run
  - `89f0692a` — fix(vault): index frontmatter title + stable graphData memo
  - `e7889fe2` — fix(vault): drop similarity edges referencing W1-archived notes
  - `8c6fcfc5` — fix(memory-graph): forceX/forceY for spherical Obsidian shape
  - `cd7b5305` — feat(memory-graph): true Obsidian-style constellation layout
  - `1fc29f8f` — revert(memory-graph): restore c84537e4 visual baseline that the operator approved
- Commits (Boss + Voice rollout, 2026-05-15):
  - `c6b6d59e` — fix(vault): grant Boss access + relax W3-C related_notes constraint
  - `5ab24da5` — feat(vault): alembic 0114 — codify Boss + Voice vault scopes
- Merge: `0b35ed83` — Merge feature/vault-memory-foundation into main (102 commits)
- Related ADRs:
  - [ADR-004](004-board-memory-unified.md) — BoardMemory as a single knowledge table (superseded by this ADR in M.5)
  - [ADR-022](022-mc-home-workspace-layout.md) — `~/.mc/` home layout (defines the `~/.mc/vault/` base path)
  - [ADR-006](006-jinja2-template-source-of-truth.md) — template as SoT (pattern model for vault-as-SoT)
- External sources:
  - Karpathy blog: plain-text wiki as long-term memory for LLMs
  - llmwiki: SQLite FTS5 as a rebuildable index over a Markdown corpus
