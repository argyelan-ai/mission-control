# ADR-027 — Universal Agent ↔ Runtime Binding (atomic switch + image-aware lifecycle)

**Status:** Accepted
**Date:** 2026-04-28
**Scope:** Backend/Runtime, Backend/DB, Frontend/Runtimes
**Extends:** ADR-018 (Runtime switch via container restart)

_Translated from German 2026-12; content unchanged._

## Context

ADR-018 established the same-image runtime switch via `docker restart`. In day-to-day operation, however, a second, silently broken scenario showed up:

When the operator switches an agent from `cloud` (claude binary, `mc-claude-agent:latest`) to `vllm_docker` / `lmstudio` / `openai_compatible` (`mc-agent-base:latest` with openclaude), that is an **image change** — but `docker/docker-compose.agents.yml` was hardcoded via YAML anchors (`<<: *claude-agent-base` vs `<<: *openclaude-agent-base`). A plain `docker restart` never reloads the image, the container keeps starting with the old binary, and the new `OPENAI_BASE_URL` env vars are either ignored by the claude binary or break the start.

In addition, the previous PATCH path was not atomic: on a health fail after restart the DB stayed in the new state, the files reflected the new runtime, but the container was broken — and there was no rollback. Concurrent PATCHes could overtake each other, in-progress switches rolled over active tasks without a confirm.

Three options were on the table:

1. **Static fix by hand:** The operator edits `docker-compose.agents.yml` on every cross-image switch. Rejected — manual YAML edits are error-prone and break the UI flow.
2. **Own image layer per agent:** prebuild every image, switch = change the image tag. Rejected — only 2 image classes (claude vs openclaude), extra effort without extra benefit.
3. **DB-driven compose generation + atomic switch service:** `agent.runtime_id` is the single source of truth. A renderer generates `docker-compose.agents.yml` from the DB state; a switch service orchestrates DB → files → image → container in one transaction with rollback. **Chosen.**

## Decision

`agent.runtime_id` (FK to `runtimes.id`) is the sole truth for the runtime binding. From it follow the image tag (`compose_renderer.pick_image_for_runtime`), the `.env` file (`docker_agent_sync.sync_docker_agent_files`) and the restart mode (`force_recreate=image_change`). The switch runs atomically through `services/agent_runtime_switch.switch_agent_runtime()`:

1. Validate (runtime exists, enabled, agent is cli-bridge, optional compatibility soft warnings).
2. Optional in-progress block (`AgentBusyError` with a force toggle in the UI).
3. Snapshot the old state.
4. Acquire the Redis lock `mc:agent:{id}:runtime-switch` (TTL 120s, prevents concurrent switches).
5. On image change: render the new compose file BEFORE the container is touched.
6. DB commit `agent.runtime_id`.
7. `sync_docker_agent_files` re-renders `.env` + `settings.json`.
8. `restart_docker_agent_container(force_recreate=image_change)` → either `docker restart -t 5` or `docker compose up -d --force-recreate`.
9. `wait_for_agent_healthy` (30s same-image / 90s recreate).
10. On any failure: full rollback (DB + files + compose + container) + `agent.runtime_switch_failed` event.
11. On success: `agent.runtime_switched` event + Redis publish on `mc:agent:{id}:terminal:remount` so that the sessions page re-mounts the WebSocket.

The dry-run variant (`POST /agents/{id}/preview-runtime-switch`) returns the same `SwitchResult` shape without mutation and drives the confirm modal in the frontend.

## Alternatives

- **`docker compose --build`:** rebuild completely instead of force-recreate. Rejected — we switch between 2 prebuilt images, not between image variants of the same build.
- **Per-agent image tag:** tag every image uniquely per agent (e.g. `mc-agent-davinci:claude` vs `mc-agent-davinci:openclaude`). Rejected — storage overhead, no added value; the 2 base images cover all 10 agents.
- **Hot-reload openclaude:** would not cross the image boundary (claude ↔ openclaude), so it only solves the same-image problem, which already works.
- **Optimistic locking on the agent row:** instead of the Redis lock. Rejected — the lock must also cover concurrent subprocess restarts (docker compose), not just DB writes; Redis is the natural place.

## Consequences

### Positive
- **Cross-CLI switches work** (claude ↔ openclaude). This was silently broken before — the DB said "switched", the container ran with the old binary.
- **Atomic with rollback:** a health fail or compose render fail rolls back DB + files + image + container.
- **Concurrency-safe:** Redis lock + 120s TTL.
- **Auditable:** `agent.runtime_switched` / `agent.runtime_switch_failed` activity events with old/new runtime, image-switch flag, duration, warnings.
- **The UI gains substance:** dry-run preview, compatibility warnings, force toggle on an active task, automatic sessions remount, bound-agents footer on RuntimeCards with a bind modal.
- **`docker-compose.agents.yml` becomes generator-managed:** manual edits are no longer needed (and get overwritten), but a `.bak` backup is created before every write.

### Negative
- **30–90s latency on an image switch** (`docker compose up -d --force-recreate` has to load the image + recreate the container). Same-image stays at ~5s.
- **`docker-compose.agents.yml` must no longer be edited by hand** — the next switch overwrites it. ADR + backup file mitigate this.
- **The lock can hang** if a switch crashes without releasing the lock — the TTL of 120s cleans up automatically, but in edge cases the operator may have to call `redis-cli del mc:agent:{id}:runtime-switch`.
- **Subprocess calls from the backend container:** `docker compose` must be reachable from the backend (Mac → docker.sock mount), but this was already a prerequisite for the existing restart path.

## Implementation

- `backend/app/services/compose_renderer.py` — `pick_image_for_runtime`, `detect_image_change`, `render_compose_agents`, `write_compose_agents` (atomic write + .bak).
- `backend/app/services/docker_agent_sync.py` — `restart_docker_agent_container(force_recreate=)`, `wait_for_agent_healthy`.
- `backend/app/services/agent_runtime_switch.py` — `switch_agent_runtime`, 6 typed exceptions, validate_compatibility, is_agent_busy, terminal_remount publish.
- `backend/app/routers/agents.py` — PATCH delegates to the switch service; `POST /agents/{id}/preview-runtime-switch` for dry-run; `GET /agents/{id}/terminal-events/stream` for sessions auto-remount.
- `frontend-v2/src/components/shared/RuntimeSwitchModal.tsx` — confirm modal with preview + force toggle.
- `frontend-v2/src/components/shared/BindAgentModal.tsx` + RuntimeCard footer — `/runtimes` bound-agents UI.
- `frontend-v2/src/components/shared/RuntimePill.tsx` — extracted, default + compact variant.
- `frontend-v2/src/hooks/useTerminalRemountSignal.ts` — SSE consumer for sessions auto-remount.

Tests: 14 backend (`tests/test_agent_runtime_switch.py`) + 8 frontend vitest.

## Related ADRs

- **ADR-018** (Runtime switch via container restart) — predecessor; ADR-027 extends it with image lifecycle, atomicity, rollback, UI hardening.
- **ADR-006** (Single Source of Truth: Templates → DB → Files) — same line, here supplemented with the image tag in docker-compose.
- **ADR-017** (Runtime Registry in DB) — provides the schema that ADR-027 uses as the single source of truth.
- **ADR-003** (Triple Runtime Architecture) — defines host / openclaw / cli-bridge; only cli-bridge is switchable.
