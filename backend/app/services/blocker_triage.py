"""Lead-first blocker triage (Autonomy Hardening, Fix A).

Escalation ladder for agent blockers:

  Stage 1 (lead triage):  blocker → the board lead gets an actionable
                          comment and may resolve it itself (resolution +
                          PATCH in_progress). NO operator approval,
                          NO Telegram.
  Stage 2 (operator):     Only when the triage window expires (watchdog)
                          or the lead escalates explicitly
                          (comment_type=escalate_to_operator) is the
                          blocker_decision approval + Telegram created — as before.

Go straight to stage 2:
  - blocker_type in {decision_needed, permission_needed} (real operator decisions)
  - boards with blocker_triage_minutes == 0 (triage switched off)
  - boards without an (other) lead — nobody there who could triage

The stage-1 blocker payload lives in Redis (no approval row exists yet).
If Redis is down, the escalation rebuilds the payload from the last
blocker comment — the same degradation as the old flow.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import timedelta

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.approval import Approval
from app.models.task import Task, TaskComment
from app.redis_client import get_redis
from app.services import approval_text
from app.services.activity import emit_event
from app.utils import utcnow

logger = logging.getLogger("mc.blocker_triage")

# Blocker types that are always an operator decision — no lead triage.
OPERATOR_ONLY_BLOCKER_TYPES = {"decision_needed", "permission_needed"}

TRIAGE_KEY_PREFIX = "mc:blocker:triage"
# TTL well above any plausible triage window; orphaned keys
# (task left blocked without escalation) expire on their own.
TRIAGE_PAYLOAD_TTL = 48 * 3600


def triage_key(task_id: uuid.UUID | str) -> str:
    return f"{TRIAGE_KEY_PREFIX}:{task_id}"


async def store_triage_payload(task_id: uuid.UUID, payload: dict) -> None:
    try:
        redis = await get_redis()
        await redis.set(triage_key(task_id), json.dumps(payload), ex=TRIAGE_PAYLOAD_TTL)
    except Exception as exc:  # noqa: BLE001 — Redis is optional, a fallback exists
        logger.warning("Triage payload could not be stored (%s): %s", task_id, exc)


async def load_triage_payload(task_id: uuid.UUID) -> dict | None:
    try:
        redis = await get_redis()
        raw = await redis.get(triage_key(task_id))
        if raw is None:
            return None
        if isinstance(raw, bytes):
            raw = raw.decode()
        return json.loads(raw)
    except Exception as exc:  # noqa: BLE001
        logger.warning("Triage payload could not be read (%s): %s", task_id, exc)
        return None


async def clear_triage_payload(task_id: uuid.UUID) -> None:
    try:
        redis = await get_redis()
        await redis.delete(triage_key(task_id))
    except Exception as exc:  # noqa: BLE001
        logger.debug("Triage payload delete failed (%s): %s", task_id, exc)


def is_lead_agent(agent: Agent) -> bool:
    """Single lead detection for triage rights (gate exception,
    escalate_to_operator). `is_board_lead` AND role='lead' both count — the
    triage notification goes through find_agent_by_role(LEAD), which matches
    on `role`; whoever is notified must also be allowed to resolve
    (otherwise a 403 for the responsible lead = reproducing the incident)."""
    if agent.is_board_lead:
        return True
    return (agent.role or "").strip().lower() == "lead"


async def find_board_lead(
    session: AsyncSession, board_id: uuid.UUID,
) -> Agent | None:
    result = await session.exec(
        select(Agent).where(
            Agent.board_id == board_id,
            Agent.is_board_lead == True,  # noqa: E712
        )
    )
    return result.first()


async def start_lead_triage(
    session: AsyncSession,
    *,
    task: Task,
    agent: Agent,
    lead: Agent,
    blocker_payload: dict,
    triage_minutes: int,
) -> None:
    """Stage 1: park the blocker payload + inform the lead in an actionable way."""
    await store_triage_payload(task.id, blocker_payload)

    question = blocker_payload.get("question") or ""
    description = blocker_payload.get("description") or ""
    msg = (
        f"BLOCKER (Lead-Triage): {agent.name} bei \"{task.title}\"\n\n"
        f"**Typ:** {blocker_payload.get('blocker_type', 'other')}\n"
        f"**Frage:** {question}\n"
        + (f"**Detail:** {description}\n" if description else "")
        + f"**Task-ID:** {task.id}\n\n"
        f"DU bist zustaendig — es gibt (noch) kein Operator-Approval.\n"
        f"1. Loesen: `resolution`-Kommentar auf den Task posten + Task via PATCH auf "
        f"`in_progress` setzen (du darfst das als Lead) → Auto-Redispatch.\n"
        f"2. Eskalieren (nur wenn wirklich ein Operator-Entscheid noetig ist): "
        f"Kommentar mit `comment_type: escalate_to_operator` auf den Task posten.\n"
        f"Loest du nicht innerhalb von {triage_minutes} Minuten, eskaliert der "
        f"Watchdog automatisch an den Operator."
    )
    session.add(TaskComment(
        task_id=task.id,
        author_type="system",
        content=msg,
        comment_type="blocker_lead_notify",
    ))
    await session.commit()

    await emit_event(
        session,
        "blocker.lead_notified",
        f"Blocker-Triage: {agent.name} blockiert bei \"{task.title}\" → Lead {lead.name} ({triage_minutes}min Fenster)",
        board_id=task.board_id,
        task_id=task.id,
        agent_id=agent.id,
        severity="info",
        detail={
            "blocker_type": blocker_payload.get("blocker_type"),
            "lead_id": str(lead.id),
            "triage_minutes": triage_minutes,
        },
    )
    logger.info(
        "Lead triage started: task=%s agent=%s lead=%s window=%dmin",
        task.id, agent.name, lead.name, triage_minutes,
    )


async def _payload_from_comments(
    session: AsyncSession, task: Task,
) -> dict:
    """Fallback: rebuild the blocker payload from the last blocker comment."""
    cmt = (await session.exec(
        select(TaskComment)
        .where(TaskComment.task_id == task.id)
        .where(TaskComment.comment_type.in_(("blocker", "blocker_lead_notify")))  # type: ignore[union-attr]
        .order_by(TaskComment.created_at.desc())
        .limit(1)
    )).first()
    text = cmt.content[:2000] if cmt else "Kein Blocker-Kommentar"
    return {
        "blocker_type": "other",
        "question": text[:1000],
        "description": "",
        "blocker_comment": text,
    }


async def escalate_blocker_to_operator(
    session: AsyncSession,
    *,
    task: Task,
    reason: str,
    blocker_payload: dict | None = None,
    lead_context: bool = True,
) -> Approval | None:
    """Stage 2: create the blocker_decision approval + Telegram + warning event.

    ``reason``: "direct" (type/board forces the operator), "triage_timeout"
    (watchdog), "lead_escalated" (explicit lead decision).
    Idempotent: if a pending approval already exists, nothing happens.
    """
    existing = (await session.exec(
        select(Approval).where(
            Approval.task_id == task.id,
            Approval.action_type == "blocker_decision",
            Approval.status == "pending",
        )
    )).first()
    if existing:
        return None

    if blocker_payload is None:
        blocker_payload = await load_triage_payload(task.id)
    if blocker_payload is None:
        blocker_payload = await _payload_from_comments(session, task)

    agent = await session.get(Agent, task.assigned_agent_id) if task.assigned_agent_id else None
    agent_name = agent.name if agent else "unknown"

    # Enrich with lead context: what did the lead comment during the triage?
    if lead_context:
        lead = await find_board_lead(session, task.board_id)
        if lead:
            from app.comment_types import activity_comment_filter
            lead_comments = (await session.exec(
                select(TaskComment)
                .where(
                    TaskComment.task_id == task.id,
                    TaskComment.author_agent_id == lead.id,
                    # triage notes, not the Lead's chat answering the operator
                    activity_comment_filter(),
                )
                .order_by(TaskComment.created_at.desc())
                .limit(2)
            )).all()
            if lead_comments:
                blocker_payload["lead_triage_notes"] = [
                    c.content[:500] for c in lead_comments
                ]

    blocker_payload.setdefault("task_title", task.title)
    blocker_payload["escalation_reason"] = reason
    if agent:
        blocker_payload.setdefault("blocked_agent_id", str(agent.id))
        blocker_payload.setdefault("blocked_agent_name", agent.name)
    blocker_payload["i18n"] = approval_text.blocker_decision(
        str(blocker_payload.get("blocked_agent_name") or ""),
        str(blocker_payload.get("task_title") or task.title),
    )

    approval = Approval(
        board_id=task.board_id,
        task_id=task.id,
        agent_id=task.assigned_agent_id,
        action_type="blocker_decision",
        description=f"{agent_name} is blocked on \"{task.title}\"",
        payload=blocker_payload,
        expires_at=utcnow() + timedelta(hours=24),
    )
    session.add(approval)
    await session.commit()
    await session.refresh(approval)
    await clear_triage_payload(task.id)

    try:
        from app.services import operator_approvals
        await operator_approvals.send_approval(
            approval.id, agent_name, task.title,
            blocker_payload.get("blocker_comment") or blocker_payload.get("question") or "",
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("Telegram approval failed: %s", e)

    await emit_event(
        session,
        "blocker.escalated_to_operator" if reason != "direct" else "approval.created",
        f"Blocker-Approval: {agent_name} blockiert bei \"{task.title}\" ({reason})",
        board_id=task.board_id,
        task_id=task.id,
        agent_id=task.assigned_agent_id,
        severity="warning",
        detail={"escalation_reason": reason},
    )
    logger.info(
        "Blocker escalated to operator: task=%s reason=%s", task.id, reason,
    )
    return approval
