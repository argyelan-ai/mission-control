# ADR-018 — Runtime switch via container restart (no hot reload)

**Status:** Accepted (Extended by ADR-027 — Image-aware lifecycle + atomic switch + rollback)
**Date:** 2026-04-19
**Scope:** Backend/Runtime, Infra/Agent

_Translated from German 2026-12; content unchanged._

## Context

When a cli-bridge Docker agent switches its LLM runtime (`runtime_id` in the DB), the openclaude process in the container must pick up the new `OPENAI_BASE_URL` + `OPENAI_MODEL`. openclaude reads these env vars only at process start — a hot reload is not provided for in the current CLI.

Two variants were on the table:

1. **Hot reload:** reconfigure openclaude via a signal (SIGHUP), or extend the API so that every API call carries the target endpoint in its body.
2. **Container restart:** `docker restart mc-agent-{slug}` after every runtime change; entrypoint.sh loads all env vars fresh from `/internal/bootstrap` + `.env`.

## Decision

Runtime change → `docker restart`. Implemented in `PATCH /agents/{id}`: when `runtime_id` is set or `?restart=true` is given, `sync_docker_agent_files` + `restart_docker_agent_container` are called after the commit.

The UI shows a confirm dialog, because the running session is ended.

## Alternatives

- **Hot reload via SIGHUP:** openclaude does not support this natively. A custom patch in the upstream project would be a multi-day detour with an unclear outcome. Rejected.
- **Per-request endpoint override:** would complicate the API layer (openclaude → backend) and bloat every task dispatch message. And it does not solve the `OPENAI_API_KEY` problem (when the new runtime needs different auth). Rejected.
- **Only `docker kill -s HUP`:** openclaude does not react to it; in practice equivalent to a full restart, but less predictable.

## Consequences

### Positive
- Honest, traceable semantics: one change = one clean restart.
- No special logic needed in openclaude / poll.sh / entrypoint.sh.
- The tmux watchdog's auto-restart kicks in on container exit anyway — the codebase was already built for restarts.

### Negative
- The running session is lost (~5 s downtime per agent). The UI warns about this explicitly.
- Tasks that are currently in flight must be re-dispatched by the task runner (ACK timeout already exists).

## Implementation

- `backend/app/routers/agents.py::update_agent()` accepts `runtime_id` + optional `?restart=true`.
- After the DB commit: `sync_docker_agent_files(session, agent)` renders `.env` with the new values, then `restart_docker_agent_container(agent)` triggers `docker restart -t 5 mc-agent-{slug}`.
- The response contains `_restart: {status, container}` for UI feedback.

## Related ADRs

- ADR-003 (Triple runtime architecture) — defines the agent runtime types.
- ADR-013 (Settings.json as a real copy) — same motivation: Docker mount compatibility instead of more complex sync.
- ADR-017 (Runtime registry in DB) — provides the data source for this flow.
