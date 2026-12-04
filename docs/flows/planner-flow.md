# Planner Flow

> Chat-based project planning: from an idea, through rounds of questions, to an executable plan with phases.

## Overview

```
The operator starts planning → chat with planner agent → questions & answers → finalize plan → create tasks
```

## 1. Start Planning

```
routers/planner.py:start_planning()
  → POST /planner/start
  → Body: { board_id, name, description, project_type }
  → Project INSERT (project_type="planner", status="planning", created_by="planner")
  → _find_planning_agent(session, board_id):
      1. Agent with name="planner" + gateway_agent_id → priority
      2. Board Lead (is_board_lead=True) + gateway_agent_id → fallback
      3. First agent with gateway_agent_id → last fallback
  → Create system message (PLANNER_SYSTEM_PROMPT):
      - Role: project planner
      - Instructions for structured planning
      - Board context (name, objective, agents)
      - Output format for phases
  → PlannerMessage INSERT (role="system")
  → User message with project description → PlannerMessage INSERT (role="user")
  → _send_and_capture_reply():
      → rpc.chat_send(planner_agent_id, system_prompt + user_message)
      → rpc.poll_agent_reply(max_attempts=15, interval=2s)
      → Deduplication: check whether the reply already exists as a PlannerMessage
      → PlannerMessage INSERT (role="assistant")
```

## 2. Chat Interaction

```
routers/planner.py:send_message()
  → POST /planner/{project_id}/message
  → Body: { content }
  → PlannerMessage INSERT (role="user")
  → BackgroundTask: _send_and_capture_reply()
      → Load chat history (all PlannerMessages of the project)
      → rpc.chat_send(planner_agent_id, full_conversation)
      → rpc.poll_agent_reply()
      → Deduplication Check
      → PlannerMessage INSERT (role="assistant")
      → broadcast(SSE: "planner.reply")
```

**Fetch chat history:**
```
routers/planner.py:get_chat()
  → GET /planner/{project_id}/chat
  → All PlannerMessages WITHOUT role="system"
```

## 3. Finalize Plan

```
routers/planner.py:finalize_plan()
  → POST /planner/{project_id}/finalize
  → Body: { summary? }
  → Last assistant message = plan text
  → _extract_and_create_tasks(session, project, plan_text, board_id):
      → _parse_plan_to_phases(plan_text):
          → Regex parsing: "## Phase N:" or "Phase N:" pattern
          → Per phase: title + list of subtasks (- or * prefix)
          → Returns: list[{phase_title, tasks: [{title, description}]}]
      → Per phase:
          → Parent-Task INSERT (title="Phase N: {phase_title}")
          → Per subtask:
              → Task INSERT (parent_task_id=parent.id)
              → IF Phase 1:
                  → Subtask.status = "inbox"
                  → BackgroundTask: auto_dispatch_task()
              → IF Phase 2+:
                  → Subtask.status = "inbox" (wait for the operator)
  → Project.status = "active"
  → Project.plan_summary = summary or generated
  → emit_event("project.planned")
```

## 4. Phase System

```
Phase 1 (immediate):
  → Subtasks: inbox + auto_dispatch
  → Agents start working immediately

Phase 2+ (manual):
  → Subtasks: inbox (NO auto_dispatch)
  → The operator must set the parent task to in_progress
  → Then all inbox subtasks are dispatched (via tasks.py:update_task)
```

**Phase completion (via watchdog):**
```
services/watchdog.py:_check_phase_completions()
  → Parent in_progress + all subtasks done?
  → Parent → review
  → Notify board lead
```

## Data Flow

```
User Input
  ↓
PlannerMessage (role="user")
  ↓
rpc.chat_send() → OpenClaw Gateway → Planner Agent
  ↓
rpc.poll_agent_reply() ← Gateway ← Agent Response
  ↓
PlannerMessage (role="assistant")
  ↓
finalize_plan() → _parse_plan_to_phases()
  ↓
Parent-Tasks + Subtasks (DB)
  ↓
Phase 1: auto_dispatch_task() → agent works
```

## Side-Effects

| Action | DB | Redis | SSE | RPC |
|--------|----|----|-----|-----|
| Start planning | Project + PlannerMessages | - | - | chat_send() + poll |
| Send message | PlannerMessage | broadcast | planner.reply | chat_send() + poll |
| Finalize | Tasks (Parent + Subtasks) | broadcast | task.created | auto_dispatch (Phase 1) |

## Edge Cases

- **Deduplication**: `_send_and_capture_reply` checks whether the agent reply already exists as a PlannerMessage (race conditions with multiple requests)
- **No planner agent**: Falls back to the board lead, then to any agent with a gateway
- **System-Prompt**: Is sent with every chat_send() (not only the first time)
- **Plan-Parsing**: Regex-based — if the format is not recognized, a single task without phases is created
- **Empty plan**: finalize_plan() needs at least one assistant message

## Project Types

Defined in `planner.py:PROJECT_TYPES`:
- feature, website, content, research, automation, design, free
