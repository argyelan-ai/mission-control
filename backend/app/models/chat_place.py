"""A chat's own computer (ADR-121): the place its container runs in.

One row per place: what state it is in, the image digest its container was
made from, whether it may read the GitHub key, when it was last used, and
when its container was last made new.
``chats.place_id`` is the only link to a chat.
"""
from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, Column, DateTime, Index, String, false, text
from sqlmodel import Field, SQLModel

from app.utils import utcnow

#: What a place can be. ``off`` = its container is stopped or not made yet,
#: files and programs stay; ``starting`` = it comes up; ``on`` = the chat runs
#: in it; ``paused`` = frozen, ready at once, its memory stays taken;
#: ``failed`` = it did not come up.
PLACE_STATES = ("off", "starting", "on", "paused", "failed")
STATE_CHECK = "state IN (" + ", ".join(f"'{state}'" for state in PLACE_STATES) + ")"


class ChatPlace(SQLModel, table=True):
    __tablename__ = "places"
    __table_args__ = (
        CheckConstraint(STATE_CHECK, name="ck_places_state"),
        # Which paused place was used longest ago.
        Index("ix_places_state_last_used", "state", "last_used_at"),
    )

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    state: str = Field(default="off", sa_column=Column(String(20), nullable=False, server_default="off"))
    #: The image digest its container was made from.
    image: str | None = Field(default=None, max_length=300)
    #: May this place read the GitHub key.
    github: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, server_default=false()))
    last_used_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    #: When its container was last made new for a place that had one before
    #: (a renewal, or a container that was gone): its installed programs went
    #: then. NULL: never since its first start.
    renewed_at: datetime | None = Field(
        default=None, sa_column=Column(DateTime(timezone=True), nullable=True)
    )
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("CURRENT_TIMESTAMP")),
    )
