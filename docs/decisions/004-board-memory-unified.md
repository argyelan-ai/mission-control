# ADR-004 — BoardMemory as a single knowledge table

**Status:** Accepted
**Date:** 2025 (originally during the board memory feature)
**Scope:** Backend/DB

_Translated from German 2026-12; content unchanged._

## Context

Knowledge management in MC has three dimensions:
1. **Board memory** — insights/decisions specific to a board (e.g. "MC Dev Board: frontend uses Tailwind v4")
2. **Agent knowledge** — private learnings of a single agent (e.g. "Cody: webpack config trick")
3. **Global knowledge** — team-wide references (e.g. "Design DNA", "security guidelines")

The initially obvious approach: **three separate tables** — `board_memory`, `agent_knowledge`, `global_knowledge`. Each with its own routers, queries, types.

## Decision

**A single table** `board_memory` with triple scoping via nullable fields:

| Scope | `board_id` | `agent_id` | Visibility |
|---|---|---|---|
| Board memory | SET | NULL | All agents on the board |
| Agent knowledge | SET | SET | Only this agent |
| Global knowledge | NULL | NULL | All agents + UI |

Memory types (enum): `knowledge`, `decision`, `lesson`, `reference`, `journal`, `concept`, `weekly_review`, `insight`, `research`.

Routers:
- `routers/memory.py` — board-scoped API (`GET /boards/{id}/memory`) — existing, unchanged
- `routers/memory.py` — global knowledge base API (`GET /knowledge`) — new, with query params `?type=&agent_id=&search=`
- `routers/agent_scoped.py` — agent-side write operations

## Alternatives

- **A: Three separate tables** → rejected because:
  - 3× migration overhead (schema changes must be made in 3 places)
  - 3× routers + 3× types + 3× queries
  - Every feature add affects all three
  - For "turn a board memory into a global learning" → manual copy-move
- **B: Generic `knowledge_entries` table without board reference** → rejected because board memory already existed and agents actively use it
- **C: Nested JSON in the agent table** → rejected because no full-text search, no filtering

## Consequences

### Positive
- **Single source of truth**: one knowledge entry, one place, one ID
- **Easy promotion**: making a board memory global = `UPDATE SET board_id = NULL`, no data migration
- **Uniform API**: all knowledge operations go through the same router
- **Query performance**: one index on `(board_id, agent_id, memory_type)` is enough
- **UI flexibility**: the frontend can build scope filters client-side without 3 endpoints
- **Agent dispatch**: dispatch can load board memory + agent lessons + global in one go with one query (`asyncio.gather()`)

### Negative
- **Denormalization**: semantically different things in one table — conceptual untidiness
- **Filter logic in queries**: every knowledge query must set the scope filter explicitly (otherwise e.g. agent knowledge leaks)
- **Index cost**: several nullable columns → the index has more variance
- **Permission checks more complex**: a user must not see the board memory of another board → must be checked in the router, the schema does not enforce it

## References

- Model: `backend/app/models/memory.py` (`BoardMemory`)
- Routers: `backend/app/routers/memory.py`
- Frontend: `frontend-v2/src/app/memory/page.tsx` (tab "Board Memory" vs "Knowledge Base")
- Dispatch integration: `backend/app/services/dispatch.py:_load_dispatch_context()`
