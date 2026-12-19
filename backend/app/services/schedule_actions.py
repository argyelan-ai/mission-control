"""Schedule job action services — create, snooze, run now (ADR-115 build
order, PR 1; action F1 of the voice plan).

The logic that lived inline in ``routers/schedule.py``. The routes keep
auth (role ``operator``) and call these functions. ``scheduler`` defaults to
the process-wide one; the router passes its own reference so it stays the
single place tests replace. Errors are ``HTTPException`` with the route's
status and detail.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import HTTPException
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.scheduled_job import ScheduledJob


def _scheduler(scheduler):
    if scheduler is not None:
        return scheduler
    from app.services.scheduler import scheduler as default

    return default


def refuse_start_loop_if_frozen(action_type: str | None) -> None:
    """Etappe 2: loops are frozen — no new `start_loop` jobs (410 "frozen").

    Existing start_loop jobs are refused when they run (loop_runner.start_loop).
    """
    from app.services import loop_runner

    if action_type == "start_loop" and loop_runner.FROZEN:
        raise HTTPException(status_code=410, detail=loop_runner.FROZEN_DETAIL)


async def create_job(session: AsyncSession, fields: dict[str, Any], *, scheduler=None) -> dict[str, Any]:
    """Store a new job from its validated fields and register it with the scheduler."""
    refuse_start_loop_if_frozen(fields.get("action_type"))
    job = ScheduledJob(**fields)
    session.add(job)
    await session.commit()
    await session.refresh(job)
    await _scheduler(scheduler).add_job(job)
    return job.model_dump()


async def _job(session: AsyncSession, job_id: uuid.UUID) -> ScheduledJob:
    job = await session.get(ScheduledJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return job


async def snooze_job(session: AsyncSession, job_id: uuid.UUID, hours: Any = 24) -> dict[str, Any]:
    """Set ``snoozed_until`` to now + ``hours`` (default 24)."""
    job = await _job(session, job_id)
    job.snoozed_until = datetime.now(timezone.utc) + timedelta(hours=int(hours))
    session.add(job)
    await session.commit()
    await session.refresh(job)
    return job.model_dump()


async def trigger_job(session: AsyncSession, job_id: uuid.UUID, *, scheduler=None) -> dict[str, Any]:
    """Run a job now, outside its schedule."""
    await _job(session, job_id)
    await _scheduler(scheduler).trigger_now(str(job_id))
    return {"status": "triggered", "job_id": str(job_id)}
