# ADR-002 — Subagent Dispatch with Kill Switch

**Status:** Accepted
**Date:** 2026-03
**Scope:** Backend/Dispatch

_Translated from German 2026-12; content unchanged._

## Context

Originally, every agent ran in **one single persistent session** (via `chat_send()`). That meant:
- **Serial work**: The agent could only work through one task after the other (session lock)
- **Context pollution**: Old tasks stayed in the session history, "Lost in the Middle" effect → the agent forgot details
- **Queue needed**: The backend had to buffer tasks in a Redis FIFO when the agent was busy
- **Review rejection complicated**: On rejection, the whole session had to be reloaded

## Decision

**Two dispatch modes** in parallel:

1. **Board Lead (Henry)** — `rpc.chat_send()`: main session, persistent, full context (the orchestrator sees everything)
2. **Worker (Cody, Rex, others)** — `rpc.chat_send_isolated(session_key)`: task-isolated session per task

**Session key scheme:**
- Developer: `agent:{agentId}:task:{taskId}:work`
- Reviewer: `agent:{agentId}:task:{taskId}:review`

**Review rejection**: REUSE of the same `:work` key (context is kept, new dispatch with `dispatch_intent=review_rework`)

**Kill switch**: Env `USE_SUBAGENT_DISPATCH=true` (default). Switched to `false` → immediate legacy mode via `chat_send()` + Redis FIFO queue. The legacy code is fully preserved.

**Gateway config**: `maxConcurrent: 1` (one gateway slot per agent, but an unlimited number of isolated sessions).

## Alternatives

- **A: Keep only `chat_send()`** → serial work, context pollution
- **B: Multiple sessions without a key scheme** → race conditions, no clean review rework
- **C: Completely new session model** → too invasive, no rollback option
- **D: Start one agent per task** → too resource-intensive, gateway provisioning slow

## Consequences

### Positive
- **Parallelization**: Workers can in theory work on several tasks at the same time (isolated sessions)
- **Smaller context size**: Every task gets a clean context, less "Lost in the Middle"
- **Review rework works**: `:work` key reuse, context is kept
- **Fallback safety**: The kill switch allows a rollback in seconds
- **Gradual rollout**: Could be tested first for the planner, then the developer, then all
- **Board Lead stays a single brain**: Henry has all board decisions in one session (good overview)

### Negative
- **More complex dispatch code**: `is_board_lead` check in many places in `dispatch.py` + `task_runner.py` + `watchdog/`
- **Two code paths**: Legacy + subagent maintained in parallel → more test surface
- **Session key management**: Invalid/old session keys can cause leaks
- **Gateway load**: More session spawns per hour → higher RPC load

## References

- Implementation: `backend/app/services/dispatch.py`, `backend/app/services/openclaw_rpc.py` (`chat_send_isolated`)
- Kill switch: `.env` → `USE_SUBAGENT_DISPATCH=true|false`
- Watchdog: `backend/app/services/watchdog/task_monitor.py` (skips `current_task_id` tracking in subagent mode)
- Related: ADR-001 (Dispatch ACK), ADR-005 (Board-Lead-First), ADR-007 (Structured Messages)
