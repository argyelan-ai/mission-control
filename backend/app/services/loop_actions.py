"""Loop action services — start, pause, stop (ADR-115 build order, PR 1;
action F2 of the voice plan).

The logic that lived inline in ``routers/loops.py``. The routes keep auth
(``require_user``) and call these functions. Loops are frozen (ADR-102 §3):
start answers 410 while ``loop_runner.FROZEN`` is set; pause and stop keep
working. Errors are ``HTTPException`` with the route's status and detail.
"""
from __future__ import annotations

import uuid

from fastapi import HTTPException, status
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.loop import Loop, LoopRound, TERMINAL_LOOP_STATUSES
from app.services import loop_runner
from app.services.activity import emit_event
from app.utils import utcnow


def refuse_if_frozen() -> None:
    if loop_runner.FROZEN:
        raise HTTPException(status_code=status.HTTP_410_GONE, detail=loop_runner.FROZEN_DETAIL)


async def _loop(session: AsyncSession, loop_id: uuid.UUID) -> Loop:
    loop = await session.get(Loop, loop_id)
    if not loop:
        raise HTTPException(status_code=404, detail="Loop not found")
    return loop


async def start_loop(session: AsyncSession, loop_id: uuid.UUID) -> Loop:
    """Start (or resume) a loop; one active loop per board (409 otherwise)."""
    refuse_if_frozen()
    loop = await _loop(session, loop_id)
    try:
        return await loop_runner.start_loop(session, loop)
    except loop_runner.LoopAlreadyActiveError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e


async def pause_loop(session: AsyncSession, loop_id: uuid.UUID) -> Loop:
    """Pause a running loop; its pending gates are superseded."""
    loop = await _loop(session, loop_id)
    if loop.status not in ("running", "waiting_gate"):
        raise HTTPException(status_code=409, detail=f"Loop is not active (status '{loop.status}')")
    loop.status = "paused"
    loop.updated_at = utcnow()
    await loop_runner.supersede_pending_gates(session, loop.id)
    session.add(loop)
    await session.commit()
    await session.refresh(loop)
    await emit_event(
        session, "loop.paused", f"Loop '{loop.name}' pausiert (Operator)",
        board_id=loop.board_id, detail={"loop_id": str(loop.id), "reason": "operator"},
    )
    return loop


async def stop_loop(session: AsyncSession, loop_id: uuid.UUID) -> Loop:
    """End the loop for good. A running round (a normal task) keeps running
    as an ordinary task or is stopped via the task tools — the loop starts
    no new round anymore."""
    loop = await _loop(session, loop_id)
    if loop.status in TERMINAL_LOOP_STATUSES:
        raise HTTPException(status_code=409, detail="Loop is already finished")
    # Close the running round cleanly in the history (review Mi5) —
    # the round task itself keeps running as a normal task.
    if loop.current_task_id is not None:
        running_round = (await session.exec(
            select(LoopRound).where(
                LoopRound.loop_id == loop.id,
                LoopRound.round_no == loop.current_round_no,
            )
        )).first()
        if running_round and running_round.outcome is None:
            running_round.outcome = "aborted"
            running_round.report = "Loop wurde vom Operator beendet — Runde abgebrochen."  # lang-de-ok
            running_round.finished_at = utcnow()
            session.add(running_round)
        loop.current_task_id = None
    loop.status = "done"
    loop.finished_at = utcnow()
    loop.updated_at = utcnow()
    await loop_runner.supersede_pending_gates(session, loop.id)
    session.add(loop)
    await session.commit()
    await session.refresh(loop)
    await emit_event(
        session, "loop.finished",
        f"Loop '{loop.name}' vom Operator beendet ({loop.rounds_completed} Runden)",
        board_id=loop.board_id,
        detail={"loop_id": str(loop.id), "reason": "operator_stop"},
    )
    return loop
