# ADR-012 — `use_alter=True` for cyclic foreign keys

**Status:** Accepted
**Date:** 2025 (during current-task tracking)
**Scope:** Backend/DB

_Translated from German 2026-12; content unchanged._

## Context

The DB schema has circular dependencies:

1. **Agent ↔ Task**:
   - `Agent.current_task_id → Task.id` (the task the agent is currently working on)
   - `Task.assigned_agent_id → Agent.id` (which agent has the task)

2. **Board ↔ Project**:
   - `Board.default_project_id → Project.id` (default project for new tasks)
   - `Project.board_id → Board.id` (which board the project belongs to)

On INSERT, SQLAlchemy automatically tries to find the right order (parent first, then child). With cycles this fails:
```
sqlalchemy.exc.CircularDependencyError: Can't sort tables in Agent/Task insert order
```

On first setup, however, Agent AND Task must be able to exist without one of them being there "first".

## Decision

**`ForeignKey(..., use_alter=True)`** on the sides that close the cycle:

```python
# Agent.current_task_id → Task.id
current_task_id: Optional[UUID] = Field(
    default=None,
    sa_column=Column(ForeignKey("tasks.id", use_alter=True, name="fk_agent_current_task")),
)

# Board.default_project_id → Project.id
default_project_id: Optional[UUID] = Field(
    default=None,
    sa_column=Column(ForeignKey("projects.id", use_alter=True, name="fk_board_default_project")),
)
```

`use_alter=True` means: the foreign key is created after CREATE TABLE as a separate ALTER TABLE (instead of inline). On INSERT the FK checks are deferred — SQLAlchemy then knows that the order is not critical.

## Alternatives

- **A: Accept nullable FKs without use_alter** → rejected because SQLAlchemy detects circular dependencies even with nullable FKs and fails on INSERT
- **B: Resolve the cycle via a join table** → rejected because:
  - The join table `agent_task_assignments` would essentially be a 1:1 with Agent+Task
  - Query complexity rises (a JOIN is always needed for "current task")
  - More indexes, more writes
- **C: Deferred constraints in Postgres** → rejected because:
  - DB-specific (SQLite for tests would break)
  - Less explicit, harder to debug
- **D: Omit one of the two FKs** → rejected because:
  - `current_task_id` is important for "which tasks are currently occupied?"
  - `assigned_agent_id` is important for "which agent is working on the task?"
  - Both directions are actively used

## Consequences

### Positive
- **INSERT order does not matter**: Alembic migrations can create Agent + Task in any order
- **Small change**: only 2 FKs affected, minimally invasive
- **Postgres + SQLite compatible**: works in both (SQLite for tests)
- **Performance-neutral**: the FK check happens at COMMIT, not at INSERT

### Negative
- **One separate ALTER TABLE per FK**: the migration is somewhat longer
- **Explicit constraint name needed** (`name="fk_..."`): without it, Postgres' generated name is used, which can cause problems with Alembic autogenerate
- **Mental overhead**: developers must know why these FKs are "different"
- **Not idiomatic**: the SQLModel/SQLAlchemy standard is an inline FK — `use_alter` is a special solution

## References

- Model definitions: `backend/app/models/agent.py` (current_task_id), `backend/app/models/board.py` (default_project_id)
- Migrations that introduce these FKs: `backend/alembic/versions/` (see the 0013/0014 area)
- SQLAlchemy docs: [use_alter documentation](https://docs.sqlalchemy.org/en/20/core/constraints.html#sqlalchemy.schema.ForeignKey.params.use_alter)
