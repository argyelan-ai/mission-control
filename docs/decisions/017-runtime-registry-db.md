# ADR-017 — Runtime registry in the DB

**Status:** Accepted
**Date:** 2026-04-19
**Scope:** Backend/DB, Backend/Runtime

_Translated from German 2026-12; content unchanged._

## Context

Until 2026-04-19, the list of available model runtimes (LM Studio, vLLM, Unsloth, cloud providers) was hard-wired in `backend/config/runtimes.json`. Agents had no reference to a runtime — the LLM endpoint came from `docker-compose.agents.yml` (Sparky on `192.0.2.10:1234`, all others on Ollama Cloud). Changes meant a code edit + deploy.

Three drivers for the change:

1. **Runtime switching via UI:** the operator wanted to be able to switch agents between LMS, vLLM, Unsloth and cloud via the MC frontend — without touching docker-compose.
2. **Open-source readiness:** MC is about to be open-sourced. The operator's hardcoded IP `192.0.2.10` is useless for other users; they need their own runtime configuration via UI.
3. **Unsloth integration:** Unsloth Studio is added as a fourth inference path. The list of runtime types must be extensible.

## Decision

Runtimes live authoritatively in the DB table `runtimes`. `backend/config/runtimes.json` remains as a **seed**: on first app start (migration 0077 + seeder in the lifespan) every JSON entry is taken over into the DB via `INSERT … WHERE NOT EXISTS`. After that the DB is the single source of truth — UI CRUD, API, runtime_manager read from there.

Agents get an optional FK `agents.runtime_id → runtimes.id` (ON DELETE SET NULL). Only `agent_runtime = "cli-bridge"` may set the value; Boss (host) and Henry (openclaw) get a validation rejection.

## Alternatives

- **JSON remains source of truth, UI writes JSON** — write access from the backend container to a config file in the git repo is fragile (restart resistance, volume permissions). Rejected.
- **Runtime info directly on the agent table** (endpoint, model as strings per agent) — duplication across N agents, no central place to deactivate or reroute a runtime. Rejected.
- **Env variables per agent in docker-compose** — remains today's chaos, no UI control. Rejected.

## Consequences

### Positive
- The operator can create/edit/deactivate runtimes via UI (phases 3 & 4).
- Agents refer to a runtime instead of a hardcoded URL.
- Open-source users can run the system with their own endpoints without patching code.
- runtime_manager remains the sole owner of lifecycle operations (start/stop/health) — registry reading is replaced by DB queries without an API break.

### Negative
- Double truth during the transition period: JSON seed + DB run side by side. `runtime_manager.load_registry()` still reads the JSON at the moment — the final conversion to DB read is follow-up work (phase 1b).
- Migration 0078 is a data migration and must fix both sides (seed row + agent link) atomically for fresh deploys.

## Migration

1. `0077_runtimes_table.py` — table + FK + index
2. Seeder in the lifespan (`_seed_runtimes`): JSON → DB, idempotent via slug
3. `0078_link_sparky_runtime.py` — creates the `qwen-coder-lms` runtime defensively and links Sparky if already provisioned

## Consequences for deployment

- Fresh deploys: `alembic upgrade head` runs idempotently; the seeder adds missing runtimes; Sparky is linked automatically.
- Existing deploys (the operator's Mac Mini): migration 0078 sets `agents.runtime_id = qwen-coder-lms` for Sparky if NULL — i.e. no interference with manual UI assignments.

## Follow-ups

- Phase 1b: convert `runtime_manager` fully to DB read (AsyncSession injection), reduce `runtimes.json` to seed-only.
- Bootstrap wizard on first start (UX help for open-source users).
