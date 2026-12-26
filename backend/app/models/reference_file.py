"""ReferenceFile — uploaded reference/asset files for tasks & projects (ADR-053).

The operator uploads example files (layout screenshot, example CSV,
specification PDF …); agents read them directly from the mounted ~/.mc path
(backend and agent containers mount ${HOME}/.mc 1:1 — same absolute
paths). The dispatch directive lists the paths.

Exactly ONE of task_id/project_id/agent_id is set. Project references
apply to all tasks of the project (inheritance in the dispatch context).
Agent references (migration 0172, Slack file ingest) hang off no task:
the operator sends a file top-level in the chat — it belongs to the agent
(Boss), not to a job. board_id has been nullable since, because an agent
does not have to belong to a board.
"""

import uuid
from datetime import datetime
from app.utils import utcnow

from sqlalchemy import DateTime, ForeignKey, Uuid, text
from sqlmodel import Column, Field, SQLModel


class ReferenceFile(SQLModel, table=True):
    __tablename__ = "reference_files"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    board_id: uuid.UUID | None = Field(
        default=None, foreign_key="boards.id", nullable=True, index=True
    )
    task_id: uuid.UUID | None = Field(
        default=None, foreign_key="tasks.id", nullable=True, index=True
    )
    project_id: uuid.UUID | None = Field(
        default=None, foreign_key="projects.id", nullable=True, index=True
    )
    # ondelete=SET NULL: a reference must never block the deletion of its
    # agent (delete_agent already had FK gaps — no new one here). The
    # orphaned row is cleaned up by reference_cleanup.
    agent_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            Uuid,
            ForeignKey("agents.id", ondelete="SET NULL"),
            nullable=True,
            index=True,
        ),
    )
    # A chat with a place of its own files its uploads by that place, never
    # by the agent it was begun on (ADR-121, 0247): they outlive that agent
    # and go with the place. SET NULL as for agents: never blocks a delete.
    place_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(Uuid, ForeignKey("places.id", ondelete="SET NULL"), nullable=True),
    )
    rel_path: str  # relative to the files root "references" (~/.mc/references/)
    original_name: str
    mime: str | None = None
    size: int = 0
    note: str | None = None  # optional: what the file is meant for
    uploaded_by: str = "user"
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
