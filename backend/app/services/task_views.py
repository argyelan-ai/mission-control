"""The one shape a task takes in an agent-facing response.

Every agent route (``/api/v1/agent/...``) that returns a task row goes
through :func:`agent_task_view` instead of ``task.model_dump()`` or a raw
``Task``. It drops the task's stored credentials:

* ``credentials_encrypted`` - Fernet ciphertext of inline credentials. The
  model already excludes it from serialisation (``Field(exclude=True)``);
  the view drops it again so the agent shape does not depend on that.
* ``credential_id`` - the vault pointer. Agents do not need it from a task
  read: the assigned agent gets the resolved values in its dispatch brief,
  and an agent with ``credentials:read`` finds vault entries through
  ``GET /agent/boards/{board_id}/credentials`` (ADR-033).

``has_credentials`` tells the agent that the task carries credentials
without handing out either field.

Guard: ``tests/test_agent_task_view_no_credentials.py``.
"""
from __future__ import annotations

from typing import Any

from app.models.task import Task

AGENT_HIDDEN_TASK_FIELDS = frozenset({"credentials_encrypted", "credential_id"})


def agent_task_view(task: Task) -> dict[str, Any]:
    """``task.model_dump()`` without stored credentials, plus ``has_credentials``."""
    data = task.model_dump(exclude=set(AGENT_HIDDEN_TASK_FIELDS))
    data["has_credentials"] = bool(task.credentials_encrypted or task.credential_id)
    return data
