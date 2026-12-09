# ADR-008 — Phase completion via watchdog (centrally orchestrated)

**Status:** Accepted
**Date:** 2026-02
**Scope:** Backend/Watchdog

_Translated from German 2026-12; content unchanged._

## Context

MC uses a phase system: a parent task represents a phase, subtasks are the concrete pieces of work. Example:
- Parent: "Phase 1: Backend Setup"
  - Subtask 1: "Create database model"
  - Subtask 2: "Build API endpoint"
  - Subtask 3: "Write tests"

**Question:** When all subtasks are `done`, who sets the parent task to `review`?

Options:
- **Agent-triggered**: the last agent that completes a subtask checks the siblings and sets the parent
- **Backend-event-triggered**: a check on every `task.status_changed` event
- **Watchdog-central**: a central process checks every 30s

## Decision

The **watchdog** (`watchdog/task_monitor.py`) checks every 30s. For every task with `parent_task_id`:
- Are all siblings `done`?
- If so: parent task → `review` (if `require_review`) or directly `done`
- Emit event `phase.completed`, notify board lead + reviewer

The watchdog is **single-instance via Redis lock** (`mc:watchdog:lock`) — even with a multi-worker backend only one instance runs at a time.

## Alternatives

- **A: Agent-triggered** → rejected because:
  - **Distributed invariant**: the agent does not know who its "siblings" are (N+1 query needed)
  - **Race conditions**: if 2 agents complete the last subtask at the same time (phase with 2 parallel branches), both set the parent → double trigger
  - **Scope problem**: worker agents do not necessarily have the `tasks:manage` scope to update the parent task
- **B: Backend-event-triggered** (on every `PATCH status: done`) → rejected because:
  - Latency is better, but the event handler runs in the request context → race with parallel requests
  - No possibility of asynchronous recovery if an event is lost
  - More code paths for the same logic (multiple handlers)
- **C: DB trigger** → rejected because:
  - Business logic in DB triggers = hard to test, hard to version
  - Postgres-specific
  - No eventing outside the DB possible

## Consequences

### Positive
- **Centralized decision**: the watchdog is the single orchestrator, all phase decisions go through it
- **Race-free**: Redis lock + single-pass loop → no double triggers
- **Idempotent**: if the watchdog crashes and restarts, the checks happen again (no loss)
- **Recovery**: if an event was lost, the watchdog catches up on the next tick
- **Testable**: the watchdog can be tested in isolation (mock time, mock DB)
- **Simpler agent scopes**: agents do not need `tasks:manage`, only `tasks:write` for their own tasks

### Negative
- **Latency**: max 30s until the phase review starts after the last done subtask (acceptable for AI workflows)
- **Watchdog availability**: if the watchdog fails, phase completion is stuck until restart
- **Monitoring needed**: watchdog loop health is its own concern (see watchdog health checks)
- **Polling overhead**: scanning N tasks every 30s — with 1000+ active tasks this becomes expensive (not yet reached)

## References

- Code: `backend/app/services/watchdog/task_monitor.py` (phase completion check)
- Core: `backend/app/services/watchdog/core.py` (singleton + Redis lock)
- Events: `emit_event("phase.completed", ...)` in `activity.py`
- Related: ADR-001 (ACK handshake — also via task runner loop), ADR-009 (agent scopes — agents cannot update the parent themselves)
