# Dispatch System — Unified PUSH + ACK Handshake

> All agents receive tasks via PUSH (chat_send). No PULL mode anymore.
> Agents must explicitly confirm tasks (ACK) — without an ACK the task is escalated automatically.

## Overview

```
Task created → auto_dispatch_task()
  → Pre-assigned? → push directly to the assigned agent
  → Board lead first (orchestrator)
  → Fallback: first agent with a gateway
  → No agent → warning event (manual assignment needed)
  → Agent busy? → Redis queue (FIFO)
  → Agent free? → push:
      1. chat_send() (existing session)
      2. Failed? → pending_dispatch queue (watchdog redelivery)
  → Task stays "inbox" — agent must send ACK (PATCH status: in_progress)
  → No ACK after 10 min → re-assign + escalation
```

**Main file:** `services/dispatch.py`
**Queue:** `services/task_queue.py`
**Watchdog integration:** `services/watchdog.py` (`_process_task_queues()` + `_process_pending_dispatches()` + `_check_undispatched_tasks()`)

## 1. Dispatch Triggers

Auto-dispatch is triggered by:

| Trigger | File | Condition |
|---------|-------|-----------|
| Task created (user) | `routers/tasks.py` | Board.auto_dispatch_enabled + no assigned_agent_id |
| Task created (agent) | `routers/agent_scoped.py` | Board.auto_dispatch_enabled |
| Plan finalized (phase 1) | `routers/planner.py` | Phase 1 subtasks only |
| Phase started | `routers/tasks.py` | Parent → in_progress: all inbox subtasks |
| Queue Processing | `services/watchdog.py` | Agent becomes free (no active in_progress task) |
| Pending Delivery | `services/watchdog.py` | Agent gets a session (was offline before) |
| Undispatched Recovery | `services/watchdog.py` | Task assigned + active but never dispatched |

## 2. Target Finding

```
auto_dispatch_task(task_id, board_id):
  → Task.assigned_agent_id set?
      → YES: load agent, push directly to it (no find_dispatch_target)
      → NO: find_dispatch_target()

find_dispatch_target(session, task, board_id) → Agent | None:
  → 1. BOARD LEAD (priority!)
      → Agent mit is_board_lead=True + gateway_agent_id
      → return board_lead

  → 2. FALLBACK (no board lead with a gateway)
      → First agent with gateway_agent_id
      → Warning event: "Board Lead offline"
      → return fallback_agent

  → 3. NO AGENT
      → return None
      → Warning event: "Kein Agent verfuegbar fuer '{task.title}' — manuelle Zuweisung noetig" (German runtime string: "No agent available for '{task.title}' — manual assignment needed") <!-- lang-de-ok -->
```

## 3. Unified PUSH Dispatch + ACK Handshake

```
auto_dispatch_task(task_id, board_id):  [BackgroundTask]
  → Load board: auto_dispatch_enabled?
  → Load task

  → Pre-assigned? (assigned_agent_id != None)
      → YES: load agent, push directly
      → NO: find_dispatch_target() + assign

  → Agent busy? (in_progress OR inbox+dispatched_at = dispatched but not ACK'd)
      → YES: task_queue.enqueue_task(agent_id, task_id)
      → NO: continue

  → Task.status STAYS "inbox" (no immediate status change!)
  → Push:
      1. chat_send(gateway_agent_id, message)
         → Success: Task.dispatched_at = now()    → mode="push"
      2. Failed:
         → enqueue_pending_dispatch(agent_id, task_id) → mode="push_pending"
  → emit_event("task.auto_dispatched", mode=...)

ACK-Handshake:
  → Agent receives dispatch message with ACK instruction
  → Agent must PATCH /agent/boards/{board_id}/tasks/{task_id} → {"status": "in_progress"}
  → Backend sets: task.status = "in_progress", task.ack_at = now(), task.started_at = now()
  → No ACK after 10 min → Task Runner escalates (see section 7)
```

### Dispatch State Machine
```
inbox (created)
  → inbox + assigned_agent_id (assigned)
  → inbox + dispatched_at (message sent, waiting for ACK)
  → in_progress + ack_at (agent confirmed — working)
  → review | blocked | failed | done (final status)
```

### New Task Fields (Migration 0018)
| Field | Type | Meaning |
|------|-----|-----------|
| `dispatched_at` | DateTime nullable | When chat_send() succeeded |
| `ack_at` | DateTime nullable | When the agent sent PATCH status: in_progress |

## 4. Dispatch Message

```
_build_dispatch_message(task, agent, session):
  → Base: "# New Task: {task.title}" + Priority + Task-ID + Board-ID
  → Description: task.description
  → Project context (if task.project_id is set)
  → Board memory context (up to 3 pinned/newest entries)
  → Agent-Lessons (what this agent has learned)
  → Relevant lessons (keyword match)
  → Team insights
  → Intelligence Insights
  → ACK instruction (NEW):
      → "Confirm this task IMMEDIATELY: PATCH status: in_progress"
      → "Without confirmation the task is automatically reassigned after 10 minutes"
  → Comment protocol (Update/Evidence/Next format)
  → Callback protocol:
      → PATCH .../tasks/{id} → status: review | blocked | failed
      → POST .../tasks/{id}/comments → comment
```

## 5. Queue Management

### Task Queue (agent busy)
```
Redis Key: mc:agent:{agent_id}:task_queue (FIFO, RPUSH/LPOP)
Enqueue: task_queue.enqueue_task(agent_id, task_id)
Dequeue: task_queue.dequeue_task(agent_id) — via Watchdog
```

### Pending Dispatch Queue (agent offline)
```
Redis Key: mc:agent:{agent_id}:pending_dispatch (FIFO, RPUSH/LPOP)
Enqueue: task_queue.enqueue_pending_dispatch(agent_id, task_id)
Dequeue: task_queue.dequeue_pending_dispatch(agent_id) — via Watchdog
```

### Watchdog Processing (every 30s)
```
_process_task_queues():
  → All agents with gateway_agent_id (unified, not only the board lead)
  → Agent free? (no in_progress AND no inbox+dispatched_at task) → dequeue + dispatch
  → On success: Task.dispatched_at = now() (NOT status = in_progress!)

_process_pending_dispatches(gw_sessions):
  → All agents with gateway_agent_id
  → Pending queue not empty?
  → Agent now has a session? (from gw_sessions)
  → Catch up max 3 tasks per cycle via chat_send()
  → On success: Task.dispatched_at = now()
  → Failed? → back into queue, next cycle

_check_undispatched_tasks():
  → Tasks with: assigned_agent_id != NULL + dispatched_at = NULL + status IN (in_progress, review)
  → SEQUENTIAL: max 1 task per agent per cycle (no batch overload)
  → BUSY CHECK: Does the agent already have a dispatched in_progress task? → skip
  → AUTO-ACK: Task already in_progress? → ack_at = now() (no pointless ACK needed)
  → On success: dispatched_at = now(), event: task.undispatched_recovery
  → Catches tasks that were never sent due to manual reassignment or an interrupted dispatch
```

## 6. Review Handoff (Push)

```
Developer sets status=review:
  → Find reviewer (_find_reviewer)
  → Assign task
  → Push: review message to reviewer via chat_send()
  → Fallback: pending_dispatch queue

Reviewer sets status=in_progress (reject):
  → Find original developer
  → Assign task
  → Push: reject message to developer via chat_send()
  → Fallback: pending_dispatch queue
```

## 7. Undispatched Recovery (Watchdog)

```
_check_undispatched_tasks() (every 30s):

  Finds "lost" tasks that were never sent:
    → Tasks with status IN (in_progress, review)
    → assigned_agent_id IS NOT NULL
    → dispatched_at IS NULL

  Can happen when:
    → Task was manually reassigned (e.g. after a review rejection)
    → Dispatch flow was interrupted
    → Agent-created task with explicit assignment

  Sequential dispatch (no batch overload):
    → Per agent: max 1 task per cycle (dispatched_agents set)
    → Busy check: agent already has a dispatched in_progress task? → skip
    → Next task only comes once the current one is finished (→ review/done)

  For each task (that passes the check):
    → Load agent (must have gateway_agent_id)
    → _build_dispatch_message() (with full context + feedback)
    → chat_send() with reset_session=True
    → Success: dispatched_at = now()
    → Auto-ACK: if task already in_progress → ack_at = now()
    → Event: task.undispatched_recovery
```

## 7b. Re-Dispatch Messages

```
_build_dispatch_message() detects a re-dispatch automatically:

  → Loads the last 3 feedback comments (comment_type="feedback")
  → Has feedback? → re-dispatch mode:
      → Title: "CORRECTION NEEDED: {task.title}" (instead of "New Task")
      → Reviewer feedback prominently at the top
      → Agent immediately sees what went wrong
  → Task already in_progress? → ACK instruction skipped
      → Agent does not need to set in_progress again
```

## 8. Board Lead Interventions

The board lead can intervene at any time:

| Action | How | Effect |
|--------|-----|--------|
| **Reassign task** | PATCH assigned_agent_id | Immediate push to the new agent |
| **Create subtasks** | POST task with assigned_agent_id | Immediate push to the target agent |
| **Force status** | PATCH status: in_progress | Activates the task without an ACK |
| **Start phase** | PATCH Parent → in_progress | All inbox subtasks are dispatched |

The board lead is the central orchestrator — all unassigned tasks go through it.
It creates subtasks and assigns them to worker agents.

## 9. ACK Timeout & Escalation (Task Runner)

```
task_runner.py → _check_dispatch_ack() (every 60s):

  1. ACK timeout check:
     → Tasks with status=inbox + dispatched_at set + no ack_at
     → dispatched_at more than 10 minutes ago?
         → YES: _handle_ack_timeout()
             → Find board lead
             → Re-assign task to the board lead (or another agent)
             → emit_event("task.ack_timeout", severity="warning")
             → New dispatch via chat_send()

  2. Dispatch pending check:
     → Tasks with status=inbox + assigned_agent_id + no dispatched_at
     → assigned_at more than 15 minutes ago?
         → YES: _handle_dispatch_pending()
             → Retry: chat_send() to the assigned agent
             → Success: dispatched_at = now()
             → Failed: pending_dispatch queue

  3. Circuit Breaker (escalation):
     → _handle_final_escalation() after MAX_DISPATCH_ATTEMPTS (3):
         → emit_event("task.dispatch_exhausted", severity="error")
         → → Discord notification to the operator (severity error = auto Discord)
         → Task stays inbox — manual assignment needed

Constants:
  ACK_TIMEOUT_MINUTES = 10
  DISPATCH_PENDING_TIMEOUT_MINUTES = 15
  MAX_DISPATCH_ATTEMPTS = 3
```

## Data Flow Diagram

```
Task (inbox)
  │
  ▼
auto_dispatch_task()
  │
  ├─ Pre-assigned? ──YES──▶ directly to agent
  │
  ├─ find_dispatch_target()
  │   ├→ Board Lead
  │   ├→ Fallback Agent + Warning
  │   └→ No agent → warning event
  │
  ├─ Agent busy? ──YES──▶ task_queue (watchdog redelivers)
  │
  └─ Agent free:
       │
       ├─ chat_send() OK ──▶ Task stays inbox, dispatched_at = now()
       │                          │
       │                          ▼
       │                     Agent ACK? (PATCH status: in_progress)
       │                          │
       │                     ├─ YES: ack_at = now(), status = in_progress
       │                     │
       │                     └─ NO (10 min): Task Runner escalates
       │                          → Re-assign to board lead
       │                          → After 3 attempts: Discord to the operator
       │
       └─ chat_send() FAILED ──▶ pending_dispatch Queue
                                     │
                                     ▼
                                Watchdog (30s)
                                Agent has session? ──▶ catch up chat_send()
```

## Side-Effects

| Action | DB | Redis | SSE | RPC |
|--------|----|----|-----|-----|
| Task dispatched (push) | Task UPDATE (dispatched_at) | broadcast | task.auto_dispatched | chat_send() |
| Task dispatched (pending) | Task UPDATE | pending_dispatch + broadcast | task.auto_dispatched | - |
| Task ACK'd | Task UPDATE (status, ack_at, started_at) | broadcast | task.updated | - |
| ACK Timeout | Task UPDATE (re-assign) | broadcast | task.ack_timeout | chat_send() (new agent) |
| Dispatch exhausted | ActivityEvent | broadcast | task.dispatch_exhausted | - |
| Task queued (busy) | - | task_queue + broadcast | task.dispatch_queued | - |
| Task dequeued | Task UPDATE (dispatched_at) | task_queue + broadcast | task.queue_dispatched | chat_send() |
| Pending delivered | Task UPDATE (dispatched_at) | pending_dispatch + broadcast | task.pending_dispatch_delivered | chat_send() |
| No agent found | ActivityEvent | broadcast | task.dispatch_failed | - |
| Board Lead offline | ActivityEvent | broadcast | task.dispatch_fallback | - |
| Review handoff | Task UPDATE | broadcast | task.review_handoff | chat_send() |
| Review rejected | Task UPDATE | broadcast | task.review_rejected | chat_send() |
| Undispatched recovery | Task UPDATE (dispatched_at) | broadcast | task.undispatched_recovery | chat_send() |

## Safety Nets (Summary)

```
Level 1 — Immediate:   auto_dispatch_task() on task creation
Level 2 — 30s:        Watchdog: task_queue (agent was busy, now free)
Level 3 — 30s:        Watchdog: pending_dispatch (RPC was down, now online)
Level 4 — 30s:        Watchdog: undispatched_recovery (assigned but never sent)
Level 5 — 60s:        Task Runner: ACK timeout (10 min) → re-assign
Level 6 — 60s:        Task Runner: dispatch pending (15 min) → retry
Level 7 — Escalation:  Circuit breaker (3 attempts) → Discord to the operator
```

No task can get "lost" — there is always a process that picks it up.

## Edge Cases

- **Pre-assigned tasks**: Are pushed correctly; status stays inbox until ACK
- **Race condition**: Task with assigned_agent_id → load agent + push (no find_dispatch_target)
- **Board lead duty**: The board lead sees new tasks first (for tasks that are not pre-assigned)
- **No gateway**: Agents without `gateway_agent_id` are skipped
- **Queue persistence**: Redis queues survive an agent going offline
- **Pending Limit**: Max 3 pending tasks per watchdog cycle (prevents blocking)
- **Board Lead Implicit ACK**: When the board lead creates a subtask (parent_task_id), the parent task is automatically marked as ACK'd
- **Agent-busy definition**: in_progress OR inbox+dispatched_at (dispatched but not ACK'd)
- **Circuit Breaker**: 3 failed dispatch attempts → severity=error event → Discord notification
- **Backfill (Migration 0018)**: Existing in_progress tasks get dispatched_at = started_at, ack_at = started_at
- **Undispatched Recovery**: Tasks that are in_progress/review but have dispatched_at=NULL are resent automatically via the watchdog (e.g. after a manual reassignment). Sequential: 1 task per agent per cycle + busy check + auto-ACK
- **Re-dispatch with feedback**: Dispatch messages detect review feedback automatically. The title becomes "CORRECTION NEEDED", feedback prominently at the top. ACK instruction skipped if the task is already in_progress
- **Sequential dispatch**: Undispatched recovery dispatches max 1 task per agent per cycle. The agent gets the next task only when the current one is finished. Prevents batch overload
