# ADR-035 — `dispatch_attempt_id` Audit Trail + Race-Safe Initialisation

**Status:** Accepted
**Date:** 2026-05-15
**Scope:** Backend/Dispatch

_Translated from German 2026-12; content unchanged._

## Context

`tasks.dispatch_attempt_id` is the header token (`X-Dispatch-Attempt-Id`) that
poll.sh + cli-bridge use to detect *stale* status updates from an agent:
if the agent sets e.g. `status: review` with an old ID, the
PATCH is silently rejected. The field was mutated directly in **12 different places**
(5 services, 7 routers) — as a simple
`task.dispatch_attempt_id = str(uuid.uuid4()); session.add(task); commit()`.

Two problems manifested on 2026-05-15 (Researcher / "Wetter-Staufen"
incident):

1. **Race between `auto_dispatch_task` and `/agent/me/poll`**: both paths
   compete for the initial assignment of the `dispatch_attempt_id` during
   a ~5s window (git clone). Both saw `NULL`, each set a
   UUID, the later commit won (last-writer-wins). Consequence: poll.sh
   was delivered header A, the backend stored header B → every agent
   PATCH was discarded as stale.
2. **Forensics impossible**: after the incident we knew that the ID had
   changed, but NOT *which code path* caused the change. 30 min of code archaeology ended in a hypothesis, not certainty.

## Decision

Every write access to `tasks.dispatch_attempt_id` now goes
exclusively through the two helpers from
`app/services/dispatch_attempt_audit.py`:

```python
await set_dispatch_attempt_id(
    session, task, new_id,
    caller="auto_dispatch",        # short identifier for forensic grouping
    reason="initial_dispatch",     # free-form context
    only_if_null=True,             # for race-prone init sites
)

await clear_dispatch_attempt_id(
    session, task, caller="task_lifecycle", reason="status_to_done",
)
```

Both helpers:

1. Mutate the field in the same transaction as a `TaskAttemptAudit`
   insert (migration 0116 creates the table).
2. Log a structured line (`mc.dispatch_attempt_audit`).
3. `set_dispatch_attempt_id(only_if_null=True)` does a conditional
   `UPDATE … WHERE dispatch_attempt_id IS NULL` — first-writer-wins, race-
   free. Losers see `False` as the return value and refresh the ORM instance
   to the canonical value.

Table `task_attempt_audit`:

| Column | Type | Content |
|--------|-----|--------|
| `id` | UUID | PK |
| `task_id` | UUID | FK to `tasks.id` (CASCADE on delete) |
| `old_attempt` | UUID | NULL for initial assignment |
| `new_attempt` | UUID | NULL on `clear_*` |
| `caller` | VARCHAR(64) | code path identifier (e.g. `agent_poll`, `d1_silent_retry`) |
| `reason` | VARCHAR(256) | free-form context |
| `created_at` | TIMESTAMPTZ | server default `NOW()` |

Index `ix_task_attempt_audit_task_id_created_at` makes forensics a single
SQL statement:

```sql
SELECT created_at, caller, reason, old_attempt, new_attempt
FROM task_attempt_audit WHERE task_id = '<uuid>' ORDER BY created_at;
```

## Alternatives

- **Pessimistic lock with `SELECT … FOR UPDATE`** on the `tasks` row when
  setting → Rejected because it cannot be applied to the `auto_dispatch_task`-vs-
  `/agent/me/poll` race (two separate sessions can
  still both do a `SELECT`) and lock escalation in async paths
  carries deadlock risk.
- **Backend logging without a separate table** → Rejected because logs rotate,
  aggregation per `task_id` is laborious, and SQL-based forensics is the
  default operations tooling language.
- **Generic audit table per mutation of all fields** (e.g. via trigger)
  → Rejected because of performance overhead + complexity in selective
  recovery; the `dispatch_attempt_id` field is a hot-path special case.
- **`compare_and_swap` via Redis** → Rejected because the source of truth
  is Postgres and a second store adds inconsistency risk.

## Consequences

### Positive

- Race-free initialisation: first atomic `UPDATE`-wins semantics closes
  the git-clone window.
- Complete audit trail: every mutation has timestamp, caller, reason,
  old, new. The next similar incident is an SQL query, not a
  code walkthrough.
- Clear API for new callers: a single helper call instead of three lines of
  boilerplate (`task.dispatch_attempt_id = …; session.add; commit`).
- `clear_spawn_tracking()` (in `task_lifecycle.py`) **hands off the responsibility**:
  callers that wanted the field cleared now have to explicitly
  call `clear_dispatch_attempt_id` — with their own `caller`/`reason`,
  so the audit trail knows the call context.

### Negative

- One additional insert operation per mutation. Negligible at the ~50-100 status
  changes per day, but with a hypothetical load spike
  of 1000+ dispatches/sec the audit table would be the densest hot path.
- Caller/reason strings are a public contract. If we change the value of a
  `caller` string in a refactor, forensic queries break (rarely
  written but critical when needed).
- `clear_spawn_tracking()` now does **less** than the name suggests —
  callers must deliberately also call the dispatch_attempt_id clear.
- Migration `0116` must have been run before every backend restart, otherwise
  500 errors on every status update.

## References

- Affected files:
  - `backend/app/services/dispatch_attempt_audit.py` (NEW, single source of truth)
  - `backend/app/models/task_attempt_audit.py` (NEW model)
  - `backend/alembic/versions/0116_task_attempt_audit.py` (NEW migration)
  - `backend/app/services/dispatch.py:517-540` (`auto_dispatch_task` race-fix)
  - `backend/app/services/operations.py:223-310` (stop/resume)
  - `backend/app/services/task_lifecycle.py:128-145, 297-303, 750-755, 843-848`
  - `backend/app/services/task_runner.py:353-365` (D-1 silent retry)
  - `backend/app/services/watchdog/task_monitor.py:569-581, 1474-1495`
  - `backend/app/routers/agent_comments.py:306-316` (auto-promote)
  - `backend/app/routers/agent_task_status.py:1267-1280` (subtask create)
  - `backend/app/routers/agents.py:3016-3032` (`/me/poll` race-fix)
  - `backend/app/routers/approvals.py:248-258, 791-799`
  - `backend/app/routers/tasks.py:1424-1430, 1481-1487`
- Commit: `2aae4788` — feat(dispatch): race-free dispatch_attempt_id with audit trail
- Related ADRs: ADR-027 (Universal Agent Runtime Binding), ADR-031 (Hermes Hardening — Poll Claim)
- Tests: `backend/tests/test_dispatch_attempt_audit.py` (6 cases), updated
  `test_operations.py::test_resume_rotates_dispatch_attempt_id`
