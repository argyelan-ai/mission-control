"""The install kinds as registry entries (ADR-015 / ADR-016 / ADR-111 §7,
moved by ADR-110 PR 3a).

Behaviour is unchanged: the agent files them through their own route
(``POST /api/v1/agent/install-requests``, its five guards and the
fetch-and-pin before the card — the named exception of ADR-111 §7), the
operator decides in MC with the operator role, and the executor runs inline
inside the resolve request (``RESTART_NONE``). Their card shape and the
remaining install-specific pieces follow the right-hand card (ADR-110 PR 6).
"""
from __future__ import annotations

import logging
import uuid
from datetime import timedelta

from pydantic import BaseModel, ConfigDict
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role
from app.models.approval import Approval
from app.services.activity import emit_event
from app.services.install_executor import InstallExecutor
from app.services.request_kinds import (
    CREATE_ROUTE_INSTALL_REQUESTS,
    RESTART_NONE,
    RequestKind,
    register,
)

logger = logging.getLogger("mc.approvals")

INSTALL_TYPES = ("skill", "plugin", "mcp")
OPERATIONS = ("install", "uninstall")
INSTALL_ACTION_TYPES: tuple[str, ...] = tuple(f"{op}_{t}" for t in INSTALL_TYPES for op in OPERATIONS)
# routers/install_requests.py sets expires_at = now + 7 days.
INSTALL_TTL = timedelta(days=7)


class InstallPayload(BaseModel):
    """What ``routers/install_requests.create_install_request`` stores. The
    server writes every key; the requester's own words are ``reason``."""

    model_config = ConfigDict(extra="allow")

    name: str
    source: str | None = None
    target_agent_id: str
    target_agent_name: str | None = None
    requester_agent_id: str | None = None
    requester_agent_name: str | None = None
    reason: str | None = None
    proposed_config: dict | None = None
    requester_task_id: str | None = None
    ref: str | None = None
    commit: str | None = None
    requester_chat_id: str | None = None
    files: list[str] | None = None


def install_card(payload: dict) -> dict:
    p = payload or {}
    return {
        "target": p.get("target_agent_name"),
        "text": " ".join(x for x in (p.get("name"), p.get("source")) if x),
    }


async def post_install_callback(
    session: AsyncSession,
    approval: Approval,
    install_result,
    install_exception: Exception | None,
) -> None:
    """Callback to the requester after the Install-Executor — mirrors subtask_completed.

    Creates a TaskComment (install_completed / install_failed) on the
    requester's task if task_id was captured on request. Always emits an
    activity_event so the UI + poll-listeners see it.

    Flow parallels `_post_subtask_completion_comment` in agent_scoped.py:
    comment → next poll-cycle of requester picks it up → context-aware.
    """
    from app.models.task import Task, TaskComment

    payload = approval.payload or {}
    requester_id_str = payload.get("requester_agent_id")
    requester_task_id_str = payload.get("requester_task_id")
    install_type = approval.action_type.split("_", 1)[-1]  # skill|plugin|mcp
    operation = approval.action_type.split("_", 1)[0]       # install|uninstall
    item_name = payload.get("name", "?")
    target_name = payload.get("target_agent_name", "?")

    # Classify the outcome
    if install_exception is not None:
        outcome = "failed"
        error_text = f"Executor-Crash: {install_exception}"
    elif install_result is None:
        outcome = "failed"
        error_text = "Executor lieferte kein Result-Objekt (internal)"
    elif install_result.result == "success":
        outcome = "success"
        error_text = None
    elif install_result.result == "rolled_back":
        outcome = "rolled_back"
        error_text = install_result.error or "unknown"
    else:
        outcome = "failed"
        error_text = install_result.error or "unknown"

    # activity_event for UI + observability — always, even without task_id
    await emit_event(
        session,
        event_type=f"install.{outcome}",
        title=(
            f"{operation} {install_type} '{item_name}' auf {target_name} "
            f"→ {outcome}"
        ),
        severity="info" if outcome == "success" else "warning",
        board_id=approval.board_id,
        agent_id=uuid.UUID(requester_id_str) if requester_id_str else None,
        detail={
            "approval_id": str(approval.id),
            "requester_agent_id": requester_id_str,
            "requester_task_id": requester_task_id_str,
            "target_agent_id": payload.get("target_agent_id"),
            "install_type": install_type,
            "operation": operation,
            "name": item_name,
            "outcome": outcome,
            "error": error_text,
        },
    )

    # No auto-comment without task_id (requester had no task coupling)
    if not requester_task_id_str or not requester_id_str:
        return

    try:
        task_uuid = uuid.UUID(requester_task_id_str)
        requester_uuid = uuid.UUID(requester_id_str)
    except ValueError:
        logger.warning("Invalid UUID in install-callback payload: %s", payload)
        return

    task = await session.get(Task, task_uuid)
    if task is None:
        logger.info(
            "Install callback: requester_task %s no longer exists (possibly deleted)",
            requester_task_id_str,
        )
        return

    if outcome == "success":
        content = (
            f"**Install request completed:** `{operation} {install_type}` "
            f"{item_name!r}\n"
            f"**Target:** {target_name}\n"
            f"**Approval:** `{approval.id}` (approved by the operator)\n"
        )
        if install_result and install_result.installed_version:
            content += f"**Version:** {install_result.installed_version}\n"
        content += (
            "\nThe capability is available now. "
            "If the target worker is running and the plugins/skills should "
            "take effect at once, trigger `mc worker-restart <agent>` (the "
            "context is lost) or wait for the next natural worker restart."
        )
        comment_type = "install_completed"
    else:
        content = (
            f"**Install request failed:** `{operation} {install_type}` "
            f"{item_name!r}\n"
            f"**Target:** {target_name}\n"
            f"**Approval:** `{approval.id}`\n"
            f"**Outcome:** `{outcome}`\n"
            f"**Error:** {error_text}\n"
            "\nCheck that the source is right, choose an alternative, "
            "or ask the operator directly."
        )
        comment_type = "install_failed"

    comment = TaskComment(
        task_id=task.id,
        author_type="system",
        author_agent_id=None,
        comment_type=comment_type,
        content=content,
    )
    session.add(comment)
    await session.commit()
    logger.info(
        "Install-Callback posted comment on task %s for requester %s (outcome=%s)",
        task.id, requester_uuid, outcome,
    )


async def execute_install(session: AsyncSession, approval: Approval, actor=None) -> None:
    """Install-Executor + requester callback, inline in the resolve request."""
    executor = InstallExecutor(session)
    install_result = None
    install_exception: Exception | None = None
    try:
        install_result = await executor.execute(approval)
        if install_result.result in {"failed", "rolled_back"}:
            approval.failure_reason = install_result.error
            session.add(approval)
            await session.commit()
    except Exception as e:
        install_exception = e
        approval.failure_reason = f"Executor crashed: {e}"
        session.add(approval)
        await session.commit()

    # Callback to the requester: comment on their task (mirrors subtask_completed)
    # If no requester_task_id is set → emit_event only, no comment.
    await post_install_callback(
        session,
        approval=approval,
        install_result=install_result,
        install_exception=install_exception,
    )
    # Agent without a task: one line into its chat (chat_id on the
    # request). Held until concept PR 2 localises it
    # (install_requests.CHAT_LINE_ENABLED); today nothing is written.
    from app.routers.install_requests import notify_requester_chat
    await notify_requester_chat(
        session, approval, "approved",
        install_result=install_result, install_exception=install_exception,
    )


async def install_rejected(session: AsyncSession, approval: Approval, actor=None) -> None:
    from app.routers.install_requests import notify_requester_chat
    await notify_requester_chat(session, approval, "rejected")


for _action_type in INSTALL_ACTION_TYPES:
    register(RequestKind(
        action_type=_action_type,
        create_route=CREATE_ROUTE_INSTALL_REQUESTS,
        # The install route takes any agent for itself and needs agents:manage
        # for another target (its own guard, ADR-015); no scope opens it.
        create_scopes=frozenset(),
        payload_model=InstallPayload,
        required_role=Role.OPERATOR,
        ttl=INSTALL_TTL,
        restart=RESTART_NONE,
        execute=execute_install,
        card=install_card,
        on_rejected=install_rejected,
    ))
