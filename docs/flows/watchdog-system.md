# Watchdog System

> Periodic system monitoring: agent health, sessions, token sync, phase completion, queue processing.

## Overview

```
30s-Loop → Agent Health → Sessions Check → Token Sync → System Health → Metrics
                                                      → Phase Completion → Queue Processing
                                                      → Expired Approvals
```

**Singleton:** `services/watchdog.py` → `watchdog = WatchdogService()`
**Startup:** via FastAPI Lifespan (`main.py`)
**Lock:** Redis Lock `mc:watchdog:lock` (only one worker)

## Loop Sequence

```
_run():
  → Grace period: wait 10s after startup
  → Endless loop (every 30s):
      → Acquire Redis lock (mc:watchdog:lock)
      → Open DB session
      → 1. _check_agent_health()
      → 2. _check_expired_approvals()
      → 3. Load gateway sessions (rpc.sessions_list)
      → 4. _check_agent_sessions(sessions)
      → 5. _sync_agent_tokens(sessions)
      → 6. db_latency, redis_latency = _check_system_health()
      → 7. _collect_system_metrics(db_latency, redis_latency)
      → 8. _check_phase_completions()
      → 9. _process_task_queues()
      → checks_total++, last_check_at = now()
```

## 1. Agent Health Check

```
_check_agent_health(session):
  → Load all agents with status="restarting"
  → Restarting since when? > AGENT_RESTART_TIMEOUT_MINUTES (3min)?
      → YES: status = "error"
      → emit_event("agent.restart_timeout", severity="warning")
```

## 2. Expired Approvals

```
_check_expired_approvals(session):
  → All approvals with status="pending" + expires_at < now()
  → Status → "expired"
  → emit_event("approval.expired")
```

## 3. RPC Connection Check

```
_check_rpc_connection():
  → Via Callback: rpc.on_state_change(_on_rpc_state_change)
  → On disconnect: emit_event("gateway.disconnected", severity="warning")
  → On reconnect: emit_event("gateway.connected")
  → State flags prevent duplicate events
```

## 4. Agent Sessions Check

```
_check_agent_sessions(session, gw_sessions):
  → Load all agents with gateway_agent_id
  → Gateway sessions as dict: {agent_id: session_data}

  → Restarting agents:
      → Has a session again? → status = "online", last_seen_at = now()
      → emit_event("agent.online")

  → Online agents:
      → No active session anymore? → status = "offline"
      → emit_event("agent.offline")
      → current_task_id = None (task no longer active)
```

## 5. Token Sync

```
_sync_agent_tokens(session, gw_sessions):
  → Per agent with gateway session:
      → read context_tokens from session data
      → session_message_count from session data
      → total_compactions from session data (if present)
      → Agent UPDATE in DB
```

## 6. System Health

```
_check_system_health(session):
  → DB: SELECT 1 (measure latency)
  → Redis: PING (measure latency)
  → Latency > 2000ms? → emit_event("system.slow_*", severity="warning")
  → Return (db_latency_ms, redis_latency_ms)
```

## 7. System Metrics

```
_collect_system_metrics(db_latency, redis_latency):
  → psutil: CPU%, RAM%, Disk%
  → Redis SET mc:system:metrics:current (TTL 120s)
  → Redis LPUSH mc:system:metrics:history (max 60 entries)
  → Data format:
      {
        "cpu_percent": 23.5,
        "memory_percent": 45.2,
        "disk_percent": 67.8,
        "db_latency_ms": 1.2,
        "redis_latency_ms": 0.5,
        "timestamp": "2026-02-24T..."
      }
```

## 8. Phase Completion

```
_check_phase_completions(session):
  → Load parent tasks: status="in_progress" + has subtasks
  → Per parent:
      → Load all subtasks
      → All done?
          → YES: Parent.status = "review"
          → Find board lead (is_board_lead=True + gateway_agent_id)
          → rpc.chat_send(lead, "Phase {title} completed, all subtasks done")
          → emit_event("task.phase_completed")
```

## 9. Queue Processing

```
_process_task_queues(session):
  → Load agents: gateway_agent_id set
  → Agent free? (no in_progress AND no inbox+dispatched_at task)
  → Per free agent:
      → task_queue.dequeue_task(agent_id)
      → Task found?
          → Load task from DB (still inbox?)
          → Task.dispatched_at = now() (status stays inbox — waits for agent ACK!)
          → _build_dispatch_message(session, task) — from dispatch.py
          → rpc.chat_send(gateway_agent_id, message)
          → emit_event("task.dispatched")
```

## Redis Keys

| Key | Type | TTL | Description |
|-----|-----|-----|-------------|
| `mc:watchdog:lock` | String | 60s | Watchdog deduplication |
| `mc:system:metrics:current` | String (JSON) | 120s | Current metrics |
| `mc:system:metrics:history` | List (JSON) | - | Last 60 snapshots |
| `mc:agent:{id}:task_queue` | List | - | Task FIFO Queue |

## Who Consumes Watchdog Data?

| Consumer | Endpoint | Data |
|----------|----------|-------|
| Frontend Dashboard | `GET /api/v1/system/status` | Watchdog `running` (source `local`/`worker`) / `stale` / `stopped`, last_check, checks_total — read from the Redis heartbeat `mc:service:heartbeat:watchdog` the loop writes every tick (the loop runs in the worker container, not the API) |
| Frontend Metrics | `GET /api/v1/system/metrics` | Task/Agent/Approval Counts |
| Frontend Sparklines | `GET /api/v1/system/metrics/history` | 60 metric snapshots |
| Agent Cards | Agent.context_tokens, session_message_count | via token sync |

## Side-Effects

| Check | DB | Redis | SSE | Discord | RPC |
|-------|----|----|-----|---------|-----|
| Agent health | Agent UPDATE | broadcast | agent.status | On warning+ | - |
| Expired Approvals | Approval UPDATE | broadcast | approval.expired | - | - |
| RPC State | - | broadcast | gateway.status | On warning+ | connect() |
| Agent Sessions | Agent UPDATE | broadcast | agent.online/offline | - | sessions_list() |
| Token Sync | Agent UPDATE | - | - | - | sessions_list() |
| System Health | - | metrics SET | - | On slow | - |
| Phase Completion | Task UPDATE | broadcast | task.updated | - | chat_send() |
| Queue Processing | Task + Agent UPDATE | dequeue | task.dispatched | - | chat_send() |

## 10. Pending Dispatches

```
_process_pending_dispatches(session, gw_sessions):
  → Agents mit gateway_agent_id + pending_dispatch queue is not empty
  → Agent now has a session? (from gw_sessions)
  → Max 3 tasks per cycle:
      → Load task from DB (status=inbox + assigned_agent_id set?)
      → chat_send() with dispatch message
      → Success: Task.dispatched_at = now()
      → Failed: back into queue
```

## Edge Cases

- **Grace Period**: 10s after startup — prevents false positives on slow starts
- **Redis Lock**: Only one watchdog worker at a time (multi-container safe)
- **State Flags**: `_rpc_was_connected` prevents duplicate events on repeated checks
- **Offline without queue clear**: When an agent goes offline, its queue is kept
- **Sessions without agent**: Gateway sessions not mapped to any MC agent are ignored
- **Agent-busy definition**: in_progress OR inbox+dispatched_at — dispatched-but-not-ACK'd counts as busy
