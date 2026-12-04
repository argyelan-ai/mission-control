# ADR-005 — Board-lead-first dispatch

**Status:** Accepted · Partially superseded by [ADR-085](085-head-per-job.md) (2026-09-22) — new work no longer routes through the lead agent to fixed-role workers; routing stays for existing cards
**Date:** 2026-02
**Scope:** Backend/Dispatch

_Translated from German 2026-12; content unchanged._

## Context

When a task is created, MC has to decide: **who gets the task?** Options:
- First available agent (round robin)
- Specialized agent by tags/skills (auto-match)
- Explicitly assigned agent (if the user set one)
- Board lead (orchestrator) — who then decides himself whom to delegate to

Without a clear rule, dispatch logic spreads over the whole stack and agents work in parallel uncoordinated.

## Decision

**Board-lead-first dispatch** — `find_dispatch_target()` has the following priority:

1. **Explicitly assigned** (`assigned_agent_id` set) → that agent
2. **Orchestrator** (if the board has a board-lead role) → board lead (Henry)
3. **Board lead fallback**: if no board lead is available → first agent with gateway connection + warning event
4. **No agent available** → event + notification to the operator (manual assignment)

Consequence: **Henry (board lead) sees all new tasks** and then delegates explicitly via `assigned_agent_id` to workers.

Henry's system prompt makes this mandatory behavior (German prompt text, translated here):
- "I am the brain of the team. I receive tasks and delegate."
- "I do NOT code myself — not even small fixes."
- "Delegation table: code → FreeCode, deployment → Deployer, review → Rex, etc."

## Alternatives

- **A: Round robin** → rejected because agents do not have equal skills (Cody cannot do review)
- **B: Auto-match by tags/skills** → rejected because skill matching is fragile, context is often more important than a skill label
- **C: First online agent** → rejected because no audit trail, no orchestrator view of the whole
- **D: Pull-based (agents fetch tasks themselves)** → rejected because of race conditions, no central decider

## Consequences

### Positive
- **Single point of decision**: Henry sees everything, decides deliberately instead of reflexively
- **Audit trail**: all delegations go through Henry (with justification in the task comment)
- **Explicit > implicit**: `assigned_agent_id` has the highest priority — Henry can steer manually at any time
- **Consistency**: no task "disappears" into a worker without Henry's blessing
- **Learning loop**: Henry sees patterns (which agents are overloaded, which are idle)

### Negative
- **Single point of failure**: Henry offline → no dispatch (fallback to the first agent mitigates, but is not ideal)
- **Latency**: new tasks wait for Henry's ack → +seconds to minutes
- **Henry overload**: with many tasks Henry's session context gets long — "lost in the middle"
- **Dependent on the Henry prompt**: if Henry's soul prompt is not strict enough, he tries to do tasks himself (observed: happens occasionally)

## References

- Code: `backend/app/services/dispatch.py:find_dispatch_target()`, `_find_planning_agent()`
- Henry's soul: `backend/templates/SOUL.md.j2` + board lead soul_md in DB
- Dispatch message: always contains the reminder `"Du bist Orchestrator, kein Executor"` (German runtime string; "You are the orchestrator, not an executor") <!-- lang-de-ok -->
- Related: ADR-002 (subagent dispatch — Henry in main session, workers in isolated one)
