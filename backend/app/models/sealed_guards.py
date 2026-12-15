"""ADR-110 §4: a sealed place is offered no work.

Two mapper listeners, so no write path can skip the rule:

- a task is never assigned to a sealed place (every assignment — the user
  routes, the agent routes, dispatch, review handoff — ends in a flush of
  ``tasks.assigned_agent_id``);
- a sealed place never becomes a group member.

The routes and the dispatcher leave sealed places out before they get here
(``dispatch.find_dispatch_target``, ``operations.check_dispatch_allowed``,
``group_service``); these listeners are the wall behind them. A refusal
raises ``SealedPlaceError``, which the app answers with 422.
"""
from __future__ import annotations

import sqlalchemy as sa
from sqlalchemy import event, inspect as sa_inspect

from app.models.agent import Agent, SealedPlaceError
from app.models.group import GroupMember
from app.models.task import Task

_AGENTS = Agent.__table__


def _is_sealed(connection, agent_id) -> bool:
    if agent_id is None:
        return False
    return bool(
        connection.execute(
            sa.select(_AGENTS.c.sealed).where(_AGENTS.c.id == agent_id)
        ).scalar()
    )


def _refuse_sealed_assignee(connection, target: Task, *, inserting: bool) -> None:
    if target.assigned_agent_id is None:
        return
    if not inserting and not sa_inspect(target).attrs.assigned_agent_id.history.has_changes():
        return
    if _is_sealed(connection, target.assigned_agent_id):
        raise SealedPlaceError("a sealed place takes no tasks")


@event.listens_for(Task, "before_insert")
def _task_assignee_on_insert(mapper, connection, target: Task) -> None:
    _refuse_sealed_assignee(connection, target, inserting=True)


@event.listens_for(Task, "before_update")
def _task_assignee_on_update(mapper, connection, target: Task) -> None:
    _refuse_sealed_assignee(connection, target, inserting=False)


@event.listens_for(GroupMember, "before_insert")
def _group_member_on_insert(mapper, connection, target: GroupMember) -> None:
    if _is_sealed(connection, target.agent_id):
        raise SealedPlaceError("a sealed place is no group member")
