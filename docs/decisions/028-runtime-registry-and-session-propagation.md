# ADR-028 — Runtime registry consolidation + session env propagation

**Status:** Accepted (D-22 superseded by [ADR-054](054-runtime-watcher.md), 2026-07-05)
**Date:** 2026-04-29
**Scope:** Backend/Runtime, Backend/DB, Frontend/Runtimes
**Extends:** ADR-027 (Universal Agent ↔ Runtime Binding)

_Translated from German 2026-12; content unchanged._

## Context

ADR-027 established the atomic cross-image switch (claude ↔ openclaude) and thereby solved the bigger problem. In day-to-day operation, three smaller but unpleasant gaps then showed up:

1. **Registry dualism.** `GET /api/v1/runtimes` and `GET /runtimes/{id}` still read from `runtime_manager.load_registry()` (JSON file `backend/config/runtimes.json`), while all mutations since phase 15 went through the DB table `runtimes`. Result: display name + endpoint could be edited in the DB, but the GET handlers served stale JSON values. During the live verify in phase 16 it turned out that `qwen-general` in the DB showed the old vLLM model on dead port 8001, while the JSON seed had the right one on 8000 — no mutation had ever synchronized them.

2. **Same-image switch too slow.** ADR-027 uses `force_recreate=image_change` for every switch. A switch **within the same image class** (e.g. two different vLLM models), however, needs no new container instance at all — only fresh env vars in the running openclaude or claude session. `force_recreate` also kills poll.sh (window 1) + recycler (window 2), costs 30–90s and leads to ACK gaps in the watchdog.

3. **Frontend cache incoherence.** TanStack Query caches with `staleTime: 30_000` showed up to 30s stale runtime and agent data after mutations. In particular the `RuntimeSwitchModal` preview fetched probe data from the cache instead of fresh.

Three additional requirements beyond the gaps were open: (a) bootstrap routing for token vars (`ANTHROPIC_AUTH_TOKEN` for the claude image vs. `OPENAI_API_KEY` + `OPENAI_BASE_URL` for the openclaude image) had to become testable in isolation — previously spread across `routers/internal.py` without unit tests; (b) the operator wanted to be able to manually re-probe a vLLM/LM Studio endpoint without a switch (re-probe button for reload scenarios); (c) a generic background probe every 60s was explicitly rejected.

## Decision

Phase 16 extends ADR-027 in five delimited points:

1. **The DB is the sole truth for the runtime list.** `GET /runtimes` and `GET /runtimes/{id}` read from the `runtimes` table via `runtime_manager.list_db_runtimes(session)`. `load_registry()` is kept — but is only used as a seed source during the lifespan bootstrap (`main.py`). Migration 0094 checks idempotently: for every slug from `runtimes.json` without a DB row, an INSERT with the JSON defaults is executed; existing rows are never UPDATEd or DROPPED.

2. **Same-image switch via tmux respawn-window.** `restart_docker_agent_container` gets a third mode `respawn_window_only=True`, which runs `docker exec mc-agent-{slug} tmux respawn-window -k -t {slug}:0`. Window 1 (poll.sh) and window 2 (recycler.sh) stay untouched. `wait_for_agent_healthy(respawn_mode=True)` polls `tmux capture-pane` until a ready signal (`╭─` header or `❯` prompt) appears. With multi-model endpoints, `_wait_for_window_ready` clicks the model picker away once with Enter. The switch service chooses the mode via `detect_image_change(old_runtime, new_runtime)`: image change → `force_recreate=True`, otherwise `respawn_window_only=True`.

3. **`build_runtime_env(runtime)` helper isolated.** Routing logic extracted from `routers/internal.py` into `runtime_manager.build_runtime_env(rt)` with five unit tests: claude image (`anthropic_*` runtime_type) → sets `ANTHROPIC_AUTH_TOKEN`; openclaude image (`vllm_docker` / `lmstudio` / `openai_compatible` / `unsloth` / `cloud`) → sets `OPENAI_API_KEY` + `OPENAI_BASE_URL`. `agent_bootstrap` calls the helper instead of routing itself.

4. **Frontend cache invalidation.** `staleTime: 0` for `runtime-switch-preview` in `RuntimeSwitchModal`. After every runtime mutation and after every switch, the mutation `onSuccess` invalidates the keys `["runtimes"]`, `["agents"]`, `["agent", agentId]` and `["runtime-switch-preview", agentId]`.

5. **`POST /api/v1/runtimes/{id}/probe-model` endpoint.** Reuses the phase 15 probe logic (`probe_runtime_model`) against a runtime's endpoint. Persists the result (no cache). 422 for `cloud` runtimes, 404 for unknown slugs/UUIDs. On endpoints with several models, `data[0].id` is chosen as canonical. The re-probe button in the frontend triggers the endpoint manually — a periodic background probe is **not** introduced (D-22, deferred).

## Alternatives

- **Live JSON instead of DB.** Keep `runtimes.json` as SSoT, every mutation writes back. Rejected — breaks atomic transactions, blocks multi-worker consistency, and the DB table has existed since ADR-017 anyway.
- **Container hot reload instead of respawn-window.** openclaude and claude have no public reload API. tmux respawn-window was the smallest solution that gets new env vars into the process without a container restart.
- **`staleTime: Infinity` + manual refresh.** Rejected — the whole point is that the list is fresh immediately after a mutation. `0` + targeted invalidate delivers that without polling pressure.
- **Periodic background probing of all runtimes.** Rejected (D-22) — cost/benefit unfavorable, the operator probes manually when needed. The re-probe button makes that accessible in one click. **Superseded 2026-07-05 by [ADR-054](054-runtime-watcher.md):** "engine leads, MC follows" turned out to require exactly the active observation D-22 rejected — the `RuntimeWatcher` now probes every 90s with two-probe drift confirmation.

## Consequences

### Positive

- **Same-image switches in <5s** instead of 30–90s. poll.sh + recycler survive the switch.
- **Display name/endpoint edits in the UI take effect immediately** — no more stale reads from JSON.
- **Token routing testable in isolation** — `build_runtime_env` has unit tests, the behavior on a cross-image switch is no longer "hopefully works".
- **Re-probe button** solves the vLLM reload use case without a round trip via docker compose.
- **Migration 0094 idempotent** — re-applying on already seeded databases is a no-op, no risk with backups/restore.

### Negative

- **Two restart paths** (`force_recreate` + `respawn_window_only`) increase the test matrix. `detect_image_change` must classify correctly — errors in both directions are unpleasant (too many recreates → watchdog gaps; too few → cross-image switch silently broken).
- **The backend needs host-path mounts.** Cross-image switches call `docker compose -f .../docker-compose.yml -f .../docker-compose.agents.yml up -d --force-recreate <service>` from the backend container. The compose files + `.env` must be mounted into the backend under the absolute host path, and `HOME` must be forced to `$HOME_HOST` in the subprocess call, otherwise docker compose expands `${HOME}` to `/home/mcuser` and the daemon refuses mounts.
- **The backend image needs `docker-compose-plugin`** in addition to `docker-ce-cli`. The bare CLI without the plugin does not parse `docker compose ...`.

### Live verification (D-13, 2026-04-29)

During the live verify in phase 16, four phase 15 leftovers were found and fixed; all captured in commits `b5a98432`, `f7566696`, `deabc96c` (plus the wave 1-3 code commits):

- `compose_renderer` needed mounts for `docker-compose.yml`, `docker/docker-compose.agents.yml` and `.env` under the host path in the backend container.
- The `docker compose` plugin was missing in the backend image.
- The `HOME` substitution had to be set explicitly to `$HOME_HOST`.
- RESEARCH.md pitfall 3 was wrong: tmux session = `slug` (lowercase, from the `AGENT_NAME` env var in `docker-compose.agents.yml`), not `agent.name`. `_respawn_agent_window` and `_wait_for_window_ready` corrected.

Plus two UX corrections in the wait loop: openclaude prints `❯` with U+00A0 instead of a regular space (match on bare `❯`), and a model picker on multi-model endpoints is automatically dismissed with Enter. The cross-CLI switch was played through live on Tester (claude → openclaude) and the same-image switch on Sparky (vLLM Qwen → Ollama Cloud) — both paths work.

## References

- Plans: `.planning/phases/16-runtime-registry-sync-and-session-env-propagation/16-{01..05}-*-PLAN.md`
- Backend: `backend/app/services/runtime_manager.py:list_db_runtimes`, `backend/app/services/runtime_manager.py:build_runtime_env`, `backend/app/services/docker_agent_sync.py:_respawn_agent_window`, `backend/app/services/docker_agent_sync.py:_wait_for_window_ready`, `backend/app/services/docker_agent_sync.py:restart_docker_agent_container`, `backend/app/services/agent_runtime_switch.py`, `backend/app/routers/runtimes.py`, `backend/app/routers/internal.py`, `backend/alembic/versions/0094_runtime_registry_seed_check.py`
- Frontend: `frontend-v2/src/lib/api.ts:probeModel`, `frontend-v2/src/components/shared/RuntimeSwitchModal.tsx`, `frontend-v2/src/app/agents/[id]/page.tsx`, `frontend-v2/src/app/runtimes/page.tsx`
- Infra: `backend/Dockerfile` (docker-compose-plugin), `docker-compose.yml` (host-path mounts)
- Related ADRs: ADR-027 (atomic switch + image-aware lifecycle), ADR-017 (DB-backed runtime registry), ADR-018 (container restart as switch mechanism)
