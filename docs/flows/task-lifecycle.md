# Task Lifecycle

> Complete lifecycle of a task from creation to completion.

## Status-Flow

```
inbox → in_progress → review → done
                  ↘ blocked
                  ↘ failed
```

**Valid transitions** (defined in `routers/tasks.py:VALID_TRANSITIONS`):
- `inbox` → in_progress, blocked, done
- `in_progress` → review, done, blocked, failed
- `review` → in_progress, done
- `blocked` → inbox, in_progress
- `failed` → inbox, in_progress

## 1. Task Creation

### Via User (frontend)
```
routers/tasks.py:create_task()
  → POST /boards/{board_id}/tasks
  → DB: Task INSERT (status=inbox)
  → emit_event("task.created")
  → broadcast(SSE)
  → IF no assigned_agent_id AND board.auto_dispatch_enabled:
      → BackgroundTask: auto_dispatch_task(task_id, board_id)
```

### Via Agent (API)
```
routers/agent_scoped.py:agent_create_task()
  → POST /agent/boards/{board_id}/tasks
  → DB: Task INSERT (can set assigned_agent_id)
  → emit_event("task.created")
```

### Via Planner (finalize plan)
```
routers/planner.py:finalize_plan()
  → POST /planner/{project_id}/finalize
  → _extract_and_create_tasks() → _parse_plan_to_phases()
  → Creates parent task (phase) + subtasks
  → Phase 1 Subtasks: status=inbox + auto_dispatch_task()
  → Phase 2+ Subtasks: status=inbox (wait for the operator)
```

### Via Content Pipeline
```
routers/content.py:create_pipeline()
  → POST /content/pipelines
  → Creates tasks for research, writing, review
  → TaskDependency: Writing depends_on Research, Review depends_on Writing
```

## 2. Auto-Dispatch + ACK Handshake

```
services/dispatch.py:auto_dispatch_task()
  → Check: Board.auto_dispatch_enabled?
  → find_dispatch_target(session, task, board_id)
      → 1. Board Lead (is_board_lead=True + gateway_agent_id) — priority!
      → 2. Fallback: first agent with gateway_agent_id
  → Agent found?
      → Agent busy? (in_progress OR inbox+dispatched_at)
          → YES: task_queue.enqueue_task() — Redis FIFO Queue
          → NO: Task.status STAYS "inbox"
                  → _build_dispatch_message() (with context + ACK instruction)
                  → rpc.chat_send() — message to agent via gateway
                  → Success: Task.dispatched_at = now()
                  → Failed: pending_dispatch queue
```

**ACK Handshake:**
- Task stays `inbox` until the agent explicitly sends `PATCH status: in_progress`
- On ACK: `task.ack_at = now()`, `task.started_at = now()`, `task.status = "in_progress"`
- No ACK after 10 min → Task Runner escalates (re-assign, Discord after 3 attempts)
- New fields: `dispatched_at` (message sent), `ack_at` (agent confirmed)

**Dispatch message content:**
- Task title + description + project context
- Board memory + agent lessons + relevant lessons + intelligence
- ACK instruction ("Confirm IMMEDIATELY with PATCH status: in_progress")
- Comment protocol (Update/Evidence/Next format)
- Callback URLs for status updates

## 3. Status Changes

### User Changes Status
```
routers/tasks.py:update_task()
  → PATCH /boards/{board_id}/tasks/{task_id}
  → _enforce_board_rules():
      → require_review_before_done: inbox/in_progress → done is blocked (must go through review)
      → only_lead_can_change_status: only the board lead may change status
  → Timestamp updates:
      → → in_progress: started_at = now(), ack_at = now() (= ACK)
      → → done: completed_at = now()
  → IF status=in_progress AND parent_task_id:
      → Dispatch all inbox subtasks of the parent (phase start)
  → emit_event("task.updated")
  → broadcast(SSE)
  → IF pipeline task reaches done: pipeline_sync.sync_pipeline_from_task_done()
```

### Agent Changes Status
```
routers/agent_scoped.py:agent_update_task()
  → PATCH /agent/boards/{board_id}/tasks/{task_id}
  → Same board rules + timestamps
  → IF inbox → in_progress: task.ack_at = now() (= ACK Handshake)
  → IF → done: total_tasks_completed++
  → emit_event()
```

### Board Lead Implicit ACK
```
routers/agent_scoped.py:agent_create_task()
  → POST /agent/boards/{board_id}/tasks (with parent_task_id)
  → Load parent task
  → IF parent.status == "inbox" AND parent.assigned_agent_id == current_agent:
      → Parent automatically ACK'd: status = "in_progress", ack_at = now()
      → (board lead confirms implicitly by creating a subtask)
```

## 4. Phase-Completion (Watchdog)

```
services/watchdog.py:_check_phase_completions()
  → Every 30s: check parent tasks with status=in_progress
  → All subtasks done?
      → YES: Parent → review
      → Notify board lead via rpc.chat_send()
      → emit_event("task.phase_completed")
```

## 5. Queue Processing (Watchdog)

```
services/watchdog.py:_process_task_queues()
  → Every 30s: check agents (no in_progress, no inbox+dispatched_at)
  → task_queue.dequeue_task(agent_id)
  → Task found?
      → Task.dispatched_at = now() (status stays inbox!)
      → _build_dispatch_message()
      → rpc.chat_send()
      → Agent must send ACK (PATCH status: in_progress)
```

## Side-Effects

| Action | DB | Redis | SSE | Discord | RPC |
|--------|----|----|-----|---------|-----|
| Task created | Task INSERT, ActivityEvent | Pub/Sub broadcast | task.created | On warning+ | - |
| Task dispatched | Task UPDATE, Agent UPDATE | Queue (if busy) | task.updated | - | chat_send() |
| Status changed | Task UPDATE, ActivityEvent | Pub/Sub broadcast | task.updated | On warning+ | - |
| Phase complete | Task UPDATE (parent) | Pub/Sub broadcast | task.updated | - | chat_send() (Lead notify) |
| Task done | Task UPDATE, Agent UPDATE | Pub/Sub broadcast | task.updated | - | - |

## Edge Cases

- **Race condition during dispatch**: `auto_dispatch_task` freshly loads the task from the DB and checks that it is still inbox
- **Board Rules**: `require_review_before_done` prevents skipping review
- **Pipeline-Sync Loop**: `sync_pipeline_from_task_done` checks `pipeline.status == task.pipeline_stage` to prevent loops
- **ACK Timeout**: Task Runner checks every 60s: dispatched_at > 10 min without ack_at → re-assign
- **Dispatch pending**: assigned_agent_id set but dispatched_at empty > 15 min → retry
- **Circuit Breaker**: 3 failed dispatch attempts → severity=error → Discord to the operator
- **Phase-Start**: When a parent task is set to in_progress, all inbox subtasks are dispatched automatically
- **Implicit ACK**: Board lead creates subtask → parent is automatically ACK'd
