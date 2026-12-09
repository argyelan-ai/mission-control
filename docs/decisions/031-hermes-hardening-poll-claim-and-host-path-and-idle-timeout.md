# ADR-031: Hermes Hardening — Poll-Claim Semantic, Per-Agent Idle Timeout, Deliverable Dual-Path

**Status:** Accepted
**Date:** 2026-05-01
**Scope:** Backend/Dispatch · Backend/Watchdog · Backend/Agent-Scoped · Infra/Host-Worker
**Related:** ADR-030 (Hermes Autonomous-Worker Config), ADR-029 (Hermes Host-Side tmux Worker), Migration 0018 (Dispatch ACK Handshake), Migration 0096 (ack_timeout_minutes), Migration 0097 (idle_timeout_minutes), Migration 0098 (deliverable agent_id nullable)

_Translated from German 2026-12; content unchanged._

---

## Context

The Phase 26 smoke test (2026-05-01) on Hermes uncovered three structural gaps that all share the same root: MC's lifecycle, timeout and deliverable-path code contained assumptions that hold only for Docker workers — but Hermes runs on the host.

ADR-030 had established the autonomous worker config bundle (board_id auto-assign, --yolo, env_passthrough, MCP-first). What ADR-030 did not touch: **how the backend server handles the task lifecycle for a host-side worker** and **how file paths on the host are registered**.

Three structural problems, all visible in the same Phase 26 smoke test:

1. **F1/F2/F3 — Poll-claim collapses the ACK handshake into a single moment.**
   `GET /agent/me/poll` atomically wrote `status=in_progress + dispatched_at=now + ack_at=now` on the inbox claim. That violated migration 0018 (Dispatch ACK Handshake): status changed before the LLM session had even seen the prompt (F1), `dispatched_at == ack_at` with no measurable span (F3), and `started_at` stayed NULL because the PATCH path was never reached (F2).

2. **F6 — Global idle timeout kills deployer/heavy-coder agents in the middle of their work.**
   The watchdog used a global `STALE_PROGRESS_MINUTES` for all agents. Deployer tasks include npm install (3–5min) + next build (2–4min) + Vercel deploy (1–3min) + DNS — routinely over 10 minutes without a visible status update. Migration 0096 had already introduced `ack_timeout_minutes` as a per-agent override; the sibling pattern for idle timeout was missing.

3. **F8 — Deliverable path validator accepts only Docker-internal mount paths.**
   Hermes (host worker) creates files under `~/.mc/deliverables/{task_id}/`. The validator only knew `/deliverables/{task_id}/` (Docker-internal mount target) and `/shared-mcp/{task_id}/`. Hermes got a 422, fell back to the `document` type with inline content, and the physically present PDF did not end up in the system as a file deliverable.

---

## Decision 1 — Poll-claim reserves but does not flip the status

### What

`GET /api/v1/agent/me/poll` sets **only** `dispatched_at` (if still NULL) and the `current_task_id` lock on the inbox claim. Status stays `inbox`. `ack_at` and `started_at` are **not** set in the poll path.

The agent's own `PATCH /api/v1/agent/tasks/{id}` with `status=in_progress` is the only path that **atomically** sets: `status=in_progress`, `ack_at=now()`, `started_at=now()` (via tasks.py:1239-1241 — already correct since migration 0018).

**Before** (atomic, faulty write):
```python
was_inbox = task.status == "inbox"
if was_inbox:
    task.status = "in_progress"      # F1: status leaks upward
    task.dispatched_at = now
task.ack_at = now                    # F3: identical now literal, span = 0
```

**After** (split write):
```python
was_inbox = task.status == "inbox"
if was_inbox:
    # F1 fix: status stays "inbox" until the agent sends PATCH itself
    if task.dispatched_at is None:
        task.dispatched_at = now
    # NOTE: do NOT set ack_at. do NOT set status.
else:
    # in_progress/review/blocked recovery path (already-acked tasks)
    task.ack_at = now
```

Response payload extended by `task.status`, `task.dispatched_at`, `task.ack_at` (observability — no consumer had to be adapted, all use `task.id` from the response).

### Why

Migration 0018 defines the ACK handshake as a deliberate time span: dispatch (server sends prompt) → `dispatched_at`; agent confirms receipt → `ack_at`. This span is meaningful to humans: "Has the agent even seen the task?" A poll-claim that sets both at the same time (with the same `datetime.now()` literal) collapses this span to exactly 0ms and makes the field worthless as a diagnostic signal.

Hermes' bridge deduplication (`_last_dispatched_task_id` cache) prevents re-dispatch in tmux as long as the task is still waiting for ACK. Docker agents (`LAST_DISPATCHED_TASK_ID` in poll.sh) have the same guard. No consumer depends on the status change in the poll response — all bridges read `task.id` + `task.title` + `task.prompt`.

### Alternatives

- **`claimed_at` as a new lifecycle status between `inbox` and `in_progress`:** Would extend the 5-stage status flow, require adapting all UIs + watchdog guards, and introduce a completely new status for a problem that the existing ACK handshake already models. Rejected — overkill.
- **Artificially set `ack_at = dispatched_at + 1ms`:** Dishonest — the span should reflect reality (time until the agent processes the dispatch message), not be a constant. Rejected.
- **Bridge sets `dispatched_at` instead of the backend:** Would make the bridging protocol more complex (bridge needs an extra PATCH call) without any benefit. The backend is the right place for lifecycle timestamps.

### Implementation

- `backend/app/routers/agents.py:2944-3055` (poll endpoint, Plan 26-02)
- Commits: `96d568cc` (RED tests), `5d36d36d` (GREEN implementation)
- Tests: `test_hermes_lifecycle_hardening.py` (3 tests: F1/F3/F2), `test_hermes_bridge.py::test_dispatch_then_ack_timestamps_diverge`

---

## Decision 2 — Per-agent `idle_timeout_minutes` as a sibling to `ack_timeout_minutes`

### What

`agents.dispatch_config` (JSON column) gets a new key `idle_timeout_minutes`. `task_runner._idle_threshold_for(agent)` reads in 4-level priority:

1. `dispatch_config["idle_timeout_minutes"]` — **NEW, migration 0097**
2. `dispatch_config["stale_progress_minutes"]` — existing, backwards-compat
3. `STALE_PROGRESS_MINUTES_BY_ROLE` — role-based default
4. `STALE_PROGRESS_MINUTES` — global hard fallback (60min)

Migration 0097 initially sets:
- Deployer: 30 minutes
- FreeCode: 20 minutes
- Davinci: 20 minutes
- Neo: 20 minutes (WARN + skip if the agent is not in the DB — idempotent by design, analogous to migration 0096)
- All other agents: no entry → fallback to existing defaults

### Why

Migration 0096 established `ack_timeout_minutes` as a per-agent override for ACK timeouts. The pattern is known, tested, and DB-driven (no redeploy for adjustments). `idle_timeout_minutes` as a sibling key follows exactly the same pattern — same lookup function, same fallback chain, same idempotence property of the migration.

The alternative "bump the global default to 30min" would needlessly slow down stale detection for fast workers (Rex, Shakespeare, Tester) and leave bugs in these agents undetected for longer. Per-agent is the more honest model: Deployer needs 30min, Reviewer needs 10min.

### Alternatives

- **Raise the global `STALE_PROGRESS_MINUTES`:** Simple, but too broad — slows down stale detection for all fast agents. Rejected.
- **New boolean field `long_running_agent: bool`:** Less flexible than a minutes value (no gradual tuning), would introduce a new migration pattern although the JSON dispatch_config pattern already exists. Rejected.
- **Task-side override (per-task idle_timeout):** Useful for extremely long tasks, but more complex (extend task schema, extend dispatch protocol). Open as a future enhancement, not necessary for Phase 26.

### Implementation

- `backend/alembic/versions/0097_per_agent_idle_timeout_minutes.py` — migration (Plan 26-06)
- `backend/app/services/task_runner.py:67-89` — `_idle_threshold_for(agent)` extension
- Commit: `293dd98e`
- Tests: `test_idle_timeout_hardening.py` (2 tests), `test_hermes_dispatch_config.py` (5 helper-level tests)

**Note for future per-agent timeout knobs:** The pattern is now established — new key in `dispatch_config`, new lookup priority in the respective `_threshold_for(agent)` function, an idempotent migration that updates existing agents. No schema migration on `agents` itself needed.

---

## Decision 3 — Deliverable validator accepts host form and Docker form

### What

`accepted_prefixes` in the deliverable POST validator (`agent_scoped.py:1289-1340`) is extended from:

```python
accepted_prefixes = (agent_prefix, mcp_prefix)  # Docker-only
```

to:

```python
home_host = os.environ.get("HOME_HOST", os.path.expanduser("~"))
host_tilde_prefix    = f"~/.mc/deliverables/{task_id}/"
host_resolved_prefix = f"{home_host}/.mc/deliverables/{task_id}/"
accepted_prefixes = (agent_prefix, mcp_prefix,
                     host_tilde_prefix, host_resolved_prefix)
```

The FileResponse resolver (`tasks.py:_resolve_deliverable_fs_path`) maps host form to Docker-internal form **before** the per-agent slug expansion:

```python
_stored = deliverable.path
if _stored.startswith("~/.mc/deliverables/"):
    _stored = "/deliverables/" + _stored[len("~/.mc/deliverables/"):]
elif _stored.startswith(f"{home_host}/.mc/deliverables/"):
    _stored = "/deliverables/" + _stored[len(f"{home_host}/.mc/deliverables/"):]
```

The ORM object (`deliverable.path`) is never mutated — the DB stores the original host path as the agent wrote it. The mapping is purely server-side for file delivery via `FileResponse`.

Path-traversal protection (`os.path.normpath` + prefix recheck) applies to **all four** prefix forms — there is no bypass by switching forms.

In parallel: `task_deliverables.agent_id` becomes nullable (migration 0098) and a mirror-image admin POST endpoint under `tasks.py` for the MCP path (`mc_register_deliverable` via admin JWT) is introduced — so that Hermes' MCP tool gets a 201 response instead of 405 (Plan 26-04, HERM-11/F4).

### Why

The physical file is the same — `~/.mc/deliverables/` on the host is identical to `/deliverables/` in the backend container via the Docker volume mount. Hermes, however, only knows the host path (where it runs). Forcing it to know the Docker-internal path would be a leaky abstraction: a host worker would have to understand what its filesystem looks like inside the backend container.

Accepting both path forms is honest with respect to the actual runtime topology. The backend resolver is the right place for the mapping, because:
1. It is already the single integration point for all 4 FileResponse handlers (image/file/directory/open)
2. The mapping has to happen before the per-agent slug expansion (existing logic stays unchanged)
3. No consumer (Hermes bridge, mc-mcp.py) has to be changed

### Alternatives

- **Hermes copies files into the Docker-mounted path:** Friction — Hermes would have to know `/deliverables/` on the host and be able to write to it. Same source, needless copy. Rejected.
- **Backend-transparent rewrite without extending the whitelist:** The rewrite in the resolver alone is enough for `FileResponse`, but the validator would still return 422 (it does not know the host form). Both levels have to be adapted for consistent API behavior. Rejected (half-hearted).
- **Separate endpoint for host-worker deliverables:** Unnecessary API surface, no added value. A single endpoint that accepts both forms is simpler. Rejected.
- **Explicit `serve_path` helper (plan proposal):** The plan proposed `_resolve_deliverable_serve_path()` as a separate helper. Rejected in favor of inlining in the existing `_resolve_deliverable_fs_path` resolver — which is already the single call point for all 4 FileResponse handlers, and the mapping has to happen before the slug expansion. No behavior change.

### Implementation

- `backend/app/routers/agent_scoped.py:1289-1340` — validator, HOST_HOST extension (Plan 26-08)
- `backend/app/routers/tasks.py` — `_resolve_deliverable_fs_path` + Admin-POST-Route (Plan 26-04 + Plan 26-08)
- `backend/alembic/versions/0098_deliverable_agent_id_nullable.py` — agent_id nullable (Plan 26-04)
- Commits: `698c999f` (validator + resolver, Plan 26-08), `55f3b4e9` (admin route + migration 0098, Plan 26-04)
- Tests: `test_agent_scoped_deliverables.py` (8 tests), `test_mc_mcp_routes.py` (6 new tests for F4)

---

## Consequences

### Positive

- **Future host workers inherit all three patterns for free.** A new host-side worker gets the poll-claim split (already in the backend), `idle_timeout_minutes` in `dispatch_config` (configurable per agent), and deliverable host-path support (validator knows tilde + HOME_HOST) without new code changes.
- **The migration 0018 ACK handshake is restored.** `dispatched_at < ack_at` is now an invariant property of the system — not just a promise that the poll path could break.
- **Per-agent dispatch_config is an established extension pattern.** `ack_timeout_minutes` (migration 0096) + `idle_timeout_minutes` (migration 0097) show: new per-agent timeout knobs can be added without a schema migration on `agents` itself.
- **Path-traversal protection is consistent** — no asymmetric security between Docker form and host form.

### Negative

- **The poll response now returns `status`, `dispatched_at`, `ack_at`.** Bridge consumers that read these fields would have to understand the new status value. Currently no consumer reads these fields (verified via grep) — but future bridge updates have to take this into account.
- **Two deliverable-path validator implementations** (agent_scoped.py + tasks.py admin route) have to be kept in sync when the prefixes change. Both are connected via docstring cross-references ("Mirrors agent_scoped.py POST"). A third caller would justify extracting a shared `services/deliverables.py`.
- **The `dispatch_config` schema is undocumented.** Known keys: `ack_timeout_minutes`, `idle_timeout_minutes`, `stale_progress_minutes`. No JSON-schema validation — faulty keys are silently ignored. Future enhancement: Pydantic model for dispatch_config.

---

## References

### Affected files

- `backend/app/routers/agents.py:2944-3055` — poll endpoint split write
- `backend/app/routers/agent_scoped.py:1289-1340` — deliverable validator accepted_prefixes
- `backend/app/routers/tasks.py` — admin POST route + `_resolve_deliverable_fs_path` host mapping
- `backend/app/services/task_runner.py:67-89` — `_idle_threshold_for(agent)`
- `backend/alembic/versions/0097_per_agent_idle_timeout_minutes.py`
- `backend/alembic/versions/0098_deliverable_agent_id_nullable.py`
- `scripts/hermes-bridge.py` — Bridge crash-safe try/except + SIGTERM handler (Plan 26-05)
- `docker/hermes/com.mc.hermes-bridge.plist` — KeepAlive: true (Plan 26-05)

### Commits

- `96d568cc` — RED stub tests (Plan 26-01)
- `5d36d36d` — Poll-Claim Split GREEN (Plan 26-02)
- `293dd98e` — per-agent idle_timeout_minutes, Migration 0097 (Plan 26-06)
- `55f3b4e9` — mc_register_deliverable admin route + Migration 0098 (Plan 26-04)
- `698c999f` — Deliverable validator + FileResponse host-path resolver (Plan 26-08)
- `a7e99984` — Bridge crash-safe main loop + plist KeepAlive:true (Plan 26-05)

### Related ADRs

- **ADR-029** — Hermes as host-side tmux worker (Phase 24 foundation)
- **ADR-030** — Hermes Autonomous-Worker Config (Phase 25, directly preceding)
- **Migration 0018** — Dispatch ACK Handshake (Decision 1 restores its intent)
- **Migration 0096** — `ack_timeout_minutes` per agent (Decision 2 mirrors its shape)
