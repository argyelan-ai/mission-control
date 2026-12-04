"""
Helper to create ActivityEvent rows and publish them to Redis for SSE fan-out.
"""

import logging
import uuid
from datetime import datetime

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.activity import ActivityEvent
from app.redis_client import RedisKeys
from app.services.sse import broadcast
from app.utils import utcnow

logger = logging.getLogger("mc.activity")


def i18n_payload(code: str, params: dict | None = None) -> dict:
    """A display text as code + params instead of a finished sentence in one
    language: the frontend renders ``serverText.<code>`` with ``params`` in the
    viewer's language and falls back to the English text next to it."""
    return {"code": code, "params": {k: v for k, v in (params or {}).items()}}

async def emit_event(
    session: AsyncSession,
    event_type: str,
    title: str,
    severity: str = "info",
    board_id: uuid.UUID | None = None,
    task_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    detail: dict | None = None,
    i18n: tuple[str, dict] | None = None,
) -> ActivityEvent:
    """``title`` is the English fallback text (API clients, logs). ``i18n`` =
    (code, params) lets the UI render the title in the viewer's language from
    its catalog (``serverText.<code>``); it travels in ``detail["i18n"]``."""
    if i18n is not None:
        detail = {**(detail or {}), "i18n": i18n_payload(*i18n)}
    event = ActivityEvent(
        event_type=event_type,
        title=title,
        severity=severity,
        board_id=board_id,
        task_id=task_id,
        agent_id=agent_id,
        project_id=project_id,
        detail=detail,
        created_at=utcnow(),
    )
    session.add(event)
    await session.commit()
    await session.refresh(event)

    # Publish to Redis channels for SSE fan-out
    event_data = {
        "id": str(event.id),
        "event_type": event_type,
        "title": title,
        "severity": severity,
        "board_id": str(board_id) if board_id else None,
        "task_id": str(task_id) if task_id else None,
        "agent_id": str(agent_id) if agent_id else None,
        "project_id": str(project_id) if project_id else None,
        "detail": detail,
        "created_at": event.created_at.isoformat(),
    }

    # Global activity channel
    await broadcast(RedisKeys.activity_events(), event_type, event_data)

    # Board-specific channel
    if board_id:
        await broadcast(RedisKeys.board_events(str(board_id)), event_type, event_data)

    # Agent-specific channel
    if agent_id and event_type.startswith("agent."):
        await broadcast(RedisKeys.agents_events(), event_type, event_data)

    if event_type.startswith("approval."):
        await broadcast(RedisKeys.approvals_events(), event_type, event_data)

    # Discord: eine Tuer statt zwei paralleler Sends. discord_notify entscheidet
    # ueber Wiederholungssperre und Sofort-vs-Sammelmeldung — hier steht bewusst
    # keine Filterlogik mehr, sonst driftet sie wieder auseinander.
    # Das Event oben ist zu diesem Zeitpunkt bereits geschrieben: die Historie
    # in der UI bleibt vollstaendig, auch wenn Discord schweigt.
    # task.stuck receiver (2026-09-18 incident, hole 3): the escalation was a
    # log entry — UI badge mapping + agent pull endpoint only. Route it through
    # the one channel proven to reach a human that night: a lead-visible
    # watchdog_notify comment on the card (see services/stuck_escalation.py).
    if event_type == "task.stuck" and task_id is not None:
        try:
            from app.services.stuck_escalation import relay_stuck_event
            await relay_stuck_event(session, event)
        except Exception as e:  # noqa: BLE001 — alarm routing is best-effort
            logger.debug("task.stuck relay failed: %s", e)

    if severity in ("warning", "error", "critical"):
        from app.services.discord_notify import notify_event as _discord_notify
        await _discord_notify(event_type, title, severity, detail=detail)

    # Agent-spezifische Events an Agent-Discord-Channel routen
    if agent_id and event_type.startswith(("task.", "agent.")):
        try:
            from app.services.discord import send_to_discord_channel
            from sqlmodel import select
            from app.models.agent import Agent
            agent_result = await session.exec(
                select(Agent.discord_channel_id).where(Agent.id == agent_id)
            )
            agent_channel = agent_result.first()
            if agent_channel:
                await send_to_discord_channel(str(agent_channel), embed={
                    "title": title,
                    "description": f"`{event_type}`",
                    "color": 0x3B82F6,
                })
        except Exception:
            pass  # Best-effort

    # user_test Status → #mc-reviews
    if (event_type == "task.status_changed" and detail
            and detail.get("new_status") == "user_test"):
        try:
            from app.services.discord_router import notify_user_test
            await notify_user_test(title, str(task_id) if task_id else "")
        except Exception:
            pass

    return event

