# ADR-011 — HTTP Polling for Docker Agents (Instead of Push)

**Status:** Accepted
**Date:** 2026-04-07
**Scope:** Infra/Dispatch

_Translated from German 2026-12; content unchanged._

## Context

Docker V2 agents (mc-agent-{slug}) have to receive tasks. Two fundamental models:

1. **Push** (backend sends, agent receives): WebSocket, gRPC bidirectional, message queue
2. **Pull/poll** (agent asks, backend answers): HTTP GET every N seconds

For the Docker container setting, additional constraints apply:
- Containers have no stable inbound addresses (container names, no DNS outside)
- The backend must not need to "know" which containers are currently running (stateless)
- No tasks may be lost on agent restart

## Decision

**HTTP polling** — the agent (poll.sh in the container) makes an HTTP GET to `/api/v1/agent/me/next-task` every 5 seconds. When a task is available: JSON response with the prompt, the agent processes it.

Additionally:
- **Heartbeat**: every 30s POST `/api/v1/agent/me/heartbeat` → the backend knows the agent is alive
- **Agent auth**: bearer token from the `MC_TOKEN` env var
- **Completion detection**: poll.sh checks tmux pane output stability (6×5s without change → task done)
- **Recovery**: after an agent restart, poll.sh polls again → if the task is still `dispatched` without ACK → new dispatch attempt

## Alternatives

- **A: WebSocket** (like the gateway) → rejected because:
  - The backend has to hold connection state per container (stateful)
  - Reconnect logic in the agent is more complex
  - WebSocket proxy through Caddy is an additional layer
  - Overkill for a simple "do you have something for me?" flow
- **B: Message queue** (Redis Streams, RabbitMQ) → rejected because:
  - More infrastructure (RabbitMQ is one more container)
  - The dispatcher logic stays the same — the queue is only the transport layer
  - The agent still needs a queue client lib (not trivial in Bash)
- **C: Server push via SSE** → rejected because:
  - SSE is one-way (backend → agent)
  - The agent would additionally need POST for the heartbeat
  - Only `curl` in the agent container, no SSE client
- **D: Webhooks** (backend HTTP-POSTs to the agent URL) → rejected because:
  - The backend would have to know container URLs
  - NAT/network setup would get complicated
- **E: File queue like the host cli-bridge** → rejected because:
  - Volume-shared state between backend + container is problematic (mount conflicts)
  - File watching in the container (inotify) is not reliable

## Consequences

### Positive
- **Stateless backend**: the backend holds no per-container state — scalable, easy to test
- **Simple implementation**: `curl` + `python3` are enough — no additional libraries
- **NAT-friendly**: the agent initiates all connections → no inbound network config needed
- **Resilient**: agent crash, backend restart, network glitch → the next poll comes, everything continues
- **Easy debugging**: `docker logs mc-agent-{slug}` shows all polls, clearly visible what is happening

### Negative
- **Latency**: max 5s until a new task is seen (acceptable for AI tasks that take minutes anyway)
- **Backend load**: 10 agents × poll every 5s = 2 requests/s just for next-task + 10× heartbeat every 30s. With 100 agents this would be more noticeable.
  - Originally a 2s interval → caused noticeable CPU load on the backend, raised to 5s
- **Polling waste**: most polls get `{"task": null}` back — "empty" requests consume bandwidth
- **ACK handshake is important**: without ADR-001 a race could arise (two polls from two agent instances, both get the same task)

## References

- Agent endpoint: `backend/app/routers/agents.py` (`GET /agent/me/next-task`, `POST /agent/me/heartbeat`)
- Poll loop: `docker/mc-agent-base/poll.sh` (`poll_next_task()`, `heartbeat()`)
- Interval tuning commit: `ec84e5d` (2s → 5s after CPU load analysis)
- Related: ADR-001 (ACK handshake — essential for polling race safety), ADR-003 (triple runtime)
