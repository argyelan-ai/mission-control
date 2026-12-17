import uuid
from datetime import datetime
from app.utils import utcnow
from typing import Any

from sqlalchemy import JSON, DateTime, text
from sqlmodel import Column, Field, SQLModel


class Approval(SQLModel, table=True):
    __tablename__ = "approvals"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    # Nullable since migration 0182: group_gate approvals (ADR-075) belong to
    # a group, not a board — groups are board-free on purpose.
    # The global pending list (GET /approvals) still shows them.
    board_id: uuid.UUID | None = Field(
        default=None, foreign_key="boards.id", nullable=True, index=True
    )
    task_id: uuid.UUID | None = Field(
        default=None, foreign_key="tasks.id", nullable=True
    )
    # Nullable: watchdog approvals (e.g. review_stuck) also concern tasks
    # without an assigned agent — NOT NULL made every watchdog tick crash.
    agent_id: uuid.UUID | None = Field(
        default=None, foreign_key="agents.id", nullable=True
    )
    action_type: str  # 'mark_done', 'deploy', 'config_change', 'question'
    description: str
    payload: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    confidence: float | None = None
    status: str = "pending"  # pending | approved | rejected | expired

    resolved_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    resolver_note: str | None = None
    failure_reason: str | None = None  # set by InstallExecutor on install failure
    # ADR-110 §8: the outcome of a registered agent-route request's one run —
    # {"state": "done", "proof": {...}} | {"state": "failed", "code": ...} |
    # {"state": "interrupted"}. NULL while open or running (approved, no
    # result). Only the server writes it (services/request_kinds).
    result: dict[str, Any] | None = Field(
        default=None, sa_column=Column(JSON, nullable=True)
    )
    expires_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )

    # Autonomy Level (Theme 3: Wave 2)
    autonomy_level: str | None = None  # "L1" | "L2" | "L3" | null

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()")),
    )
