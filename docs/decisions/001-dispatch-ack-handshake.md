# ADR-001 — Dispatch ACK Handshake

**Status:** Accepted
**Date:** 2026-02
**Scope:** Backend/Dispatch

_Translated from German 2026-12; content unchanged._

## Context

Originally, MC set the task status to `in_progress` immediately at dispatch, right after `chat_send()` had successfully sent the RPC message to the gateway. This led to several problems:

1. **Task loss after agent restart**: The agent crashed after dispatch → the task stayed at `in_progress`, but nobody was working on it
2. **Gateway lags invisible**: The RPC message did not arrive or was delayed → no way to detect that
3. **Hallucinated work**: The agent could answer "working on it" without having actually read the context
4. **Auto-reassign dangerous**: If you automatically reassign on stale progress, you lose the context of the first attempt

## Decision

After dispatch, the task stays in status **`inbox`** (not `in_progress`). Two new timestamps are introduced:
- `dispatched_at` — time when `chat_send()` succeeded
- `ack_at` — time when the agent explicitly confirmed via PATCH `status: in_progress` (= ACK)

The task runner (60s loop) checks: no ACK after 10 min → creates an **approval** for the operator (not auto-reassign). After 3 failed ACK attempts → circuit breaker, Discord notification to the operator.

Every dispatch message contains the ACK instruction explicitly:
> "Confirm IMMEDIATELY with PATCH status: in_progress"

In addition, a `dispatch_attempt_id` (UUID) is generated per dispatch attempt, which the agent must send along as a header on status updates. This prevents stale updates from a previous dispatch attempt.

## Alternatives

- **A: Set to in_progress immediately** (old behavior) → rejected because of task loss on agent crash
- **B: Auto-reassign on timeout** → rejected because it is risky (context gone, duplicate work possible)
- **C: Notification only, no state change** → rejected because the task would then stay undiscovered in the inbox

## Consequences

### Positive
- **Guaranteed delivery confirmation**: A task is only marked "in progress" when the agent has actually answered
- **Idempotency**: The agent can call `next-task` several times — as long as there is no ACK, it gets the same task
- **10 min debugging window**: Failures become visible before they are silently lost
- **Operator-gated recovery**: Escalation to a human instead of auto-magic, transparent
- **Audit trail**: The gap between `dispatched_at` and `ack_at` is measurable (Intelligence can detect patterns)

### Negative
- **More complex dispatch code**: Task runner + watchdog must track timeouts
- **Latency**: With slow agents, ACK approvals can arise unnecessarily (the operator has to wave them off)
- **Two-phase**: The frontend must distinguish `inbox + dispatched_at != null` from `pure inbox`
- **`dispatch_attempt_id` overhead**: The agent must send the header along, otherwise 409 Conflict

## References

- Migration: `backend/alembic/versions/0018_dispatch_ack.py`
- Services: `backend/app/services/task_runner.py` (`_check_dispatch_ack()`)
- Dispatch: `backend/app/services/dispatch.py` (`_build_dispatch_message()`)
- Agent side: `backend/app/routers/agent_scoped.py` (enforcement `dispatch_attempt_id`)
- Design doc: `docs/plans/2026-02-28-dispatch-ack-handshake-design.md`
- Related: ADR-002 (Subagent Dispatch), ADR-007 (Structured Messages)
