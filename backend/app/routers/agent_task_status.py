"""Agent-scoped task status transitions router (REF-02 step 4).

Owns:
  - PATCH /boards/{board_id}/tasks/{task_id}      (the 600-line state-machine endpoint)
  - GET   /boards/{board_id}/tasks/next            (task-claim / pull dispatch)
  - GET   /boards/{board_id}/tasks                 (list)
  - POST  /boards/{board_id}/tasks                 (creation by agent)
  - GET   /boards/{board_id}/tasks/{id}/detail
  - DELETE /boards/{board_id}/tasks/{id}
  - GET   /boards/{board_id}/tasks/pipeline
  - GET   /boards/{board_id}/tasks/{id}/events
  - PATCH /boards/{board_id}/tasks/{id}/report-back
  - POST  /boards/{board_id}/tasks/{id}/review
  - POST  /boards/{board_id}/tasks/{id}/checkpoint (410 — deprecated shim)
  - GET   /boards/{board_id}/tasks/{id}/checkpoint
  - Private helpers: _handle_help_request_resume, _handle_callback_resume,
    _handle_phase_completion_push, dispatch_callback_to_parent, dispatch_resume_to_agent

Auth:   Agent PBKDF2 token via require_scope on each endpoint
Scope:  TASKS_WRITE for state changes, TASKS_READ for GETs

Phase 4 REF-02 step 4 — extracted verbatim from agent_scoped.py.
Calls validators in services/work_context.py (Plan 04-04).
Calls git handlers in routers/agent_git.py (Plan 04-05).
Calls comment helpers re-exported via agent_scoped (Plan 04-06).
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlalchemy import String, cast, func
from sqlmodel import select, or_, and_

from app.auth import require_agent
from app.scopes import Scope, require_agent_on_board, require_scope, require_unsealed
from app.database import get_session
from app.comment_types import activity_comment_filter
from app.models.agent import Agent
from app.models.approval import Approval
from app.models.board import Board, Project
from app.models.task import Task, TaskComment, TaskDependency
from app.services.task_views import agent_task_view
from app.services.activity import emit_event
from app.services.task_state import lock_and_set
from app.services.work_context import (
    enforce_board_rules_agent as _enforce_board_rules_agent,
    VALID_BLOCKER_TYPES,
)
from app.routers.agent_git import (
    handle_review_pr_creation,
    handle_done_pr_merge,
    handle_worktree_cleanup,
)
from app.utils import utcnow

logger = logging.getLogger("mc.agent_task_status")

router = APIRouter(prefix="/api/v1/agent", tags=["agent-status"])

#: A task id prefix as the tools show it: hex digits and dashes (ADR-110 S2r).
_ID_PREFIX_PATTERN = r"^[0-9a-fA-F][0-9a-fA-F-]*$"
# an agent id or name for ``assignee`` (ADR-110 S2r2)
_ASSIGNEE_MAX = 100


# ─────────────────────────────────────────────────────────────────────
# Cross-task callback / help-request helpers (verbatim from agent_scoped.py
# lines 67-402 pre-04-07). Tests import these via re-export shim — Pattern S1.
# ─────────────────────────────────────────────────────────────────────


async def _handle_help_request_resume(session: AsyncSession, subtask):
    """Auto-resume: when a help-request subtask goes done, resume the parent task."""
    from app.models.task import Task
    from app.services.activity import emit_event

    if not subtask.help_request_from:
        return

    if subtask.status != "done":
        if subtask.status == "failed":
            await emit_event(
                session,
                event_type="task.help_request.failed",
                title=f"Help Request fehlgeschlagen: {subtask.title}",
                severity="warning",
                board_id=subtask.board_id,
                task_id=subtask.parent_task_id,
                agent_id=subtask.help_request_from,
                detail={"help_task_id": str(subtask.id)},
            )
        return

    parent = await session.get(Task, subtask.parent_task_id)
    if not parent or parent.blocked_by_task_id != subtask.id:
        return
    # C2 (PR #533 Nacharbeit, 7th claim path): a held parent (mc hold) must
    # stay held even though its blocking help-subtask just finished — the
    # Board Lead's hold is a deliberate, separate lifecycle intent that this
    # auto-resume carries no signal about. `mc release` is the only way out.
    # Shared guard (task_lifecycle.task_still_reactivatable) — same check
    # _handle_callback_resume and dispatch.redispatch_after_blocker_answer
    # use, so the next reactivation path doesn't have to reinvent it.
    from app.services.task_lifecycle import task_still_reactivatable
    if not task_still_reactivatable(parent):
        return

    parent.status = "in_progress"
    parent.blocked_by_task_id = None
    session.add(parent)
    await session.commit()

    import asyncio as _aio
    _aio.create_task(dispatch_resume_to_agent(subtask))

    await emit_event(
        session,
        event_type="task.help_request.resolved",
        title=f"Help Request erledigt: {subtask.title}",
        severity="info",
        board_id=subtask.board_id,
        task_id=parent.id,
        agent_id=subtask.help_request_from,
        detail={
            "help_task_id": str(subtask.id),
            "helper_agent_id": str(subtask.assigned_agent_id),
        },
    )

    logger.info("Help Request resolved: subtask %s done → parent %s resumed", subtask.id, parent.id)


async def _handle_callback_resume(session: AsyncSession, subtask):
    """Auto-resume for the Boss callback pattern: when a subtask goes done and
    a parent references it via blocked_by_task_id (without help_request_from),
    set the parent back to in_progress + fire a callback event.

    Primary path: agent uses `mc delegate` (sets blocked_by_task_id atomically).
    Fallback: if the agent uses `mc blocked` without blocked_by_task_id but
    the subtask has a parent_task_id link and a callback_agent_id, we find
    the parent via parent_task_id — a safety net against a forgotten link.
    Root fallback (#312): a task with no parent_task_id at all has nothing to
    resume, but if it still carries a callback_agent_id (e.g. created via
    `POST /boards/{board_id}/tasks` instead of `mc delegate`), that value
    must not be silently dropped — see _deliver_root_callback below.
    """
    from app.models.task import Task
    from sqlmodel import select
    from app.services.activity import emit_event

    if subtask.status not in ("done", "failed"):
        return

    # Primary path: find the parent via blocked_by_task_id
    parent_result = await session.exec(
        select(Task).where(Task.blocked_by_task_id == subtask.id)
    )
    parents = list(parent_result.all())

    # Fallback: if no parent points directly, but the subtask has a
    # parent_task_id + callback_agent_id → the parent might have forgotten
    # to set the link. Guard: if a pending blocker_decision approval exists
    # on the parent, that's a real operator blocker and not a callback wait
    # — do NOT resume.
    if not parents and subtask.parent_task_id and subtask.callback_agent_id:
        candidate = await session.get(Task, subtask.parent_task_id)
        if (
            candidate is not None
            and candidate.status == "blocked"
            and candidate.blocked_by_task_id is None
            # B2 (Rex-Review PR #510, 11.09.2026): this fallback was designed
            # for ONE scenario — the delegating agent's OWN active task
            # (agent.current_task_id) forgot to set blocked_by_task_id, so we
            # rediscover it via parent_task_id. In that scenario
            # candidate.assigned_agent_id == the delegator == callback_agent_id
            # by construction. `--parent` (W5-F) broke that invariant: it can
            # set parent_task_id + callback_agent_id on a FOREIGN card nobody
            # ever confirmed the delegator owns — this fallback then "resumed"
            # a blocked card that belongs to someone else entirely, contrary
            # to the PR's own claim that an explicit --parent is "never
            # auto-blocked/resumed". Requiring the candidate to actually be
            # assigned to the callback agent restores the original invariant
            # and excludes exactly the --parent-on-a-foreign-card case.
            and candidate.assigned_agent_id == subtask.callback_agent_id
        ):
            from app.models.approval import Approval
            pending_approval = (
                await session.exec(
                    select(Approval).where(
                        Approval.task_id == candidate.id,
                        Approval.action_type == "blocker_decision",
                        Approval.status == "pending",
                    )
                )
            ).first()
            if pending_approval is not None:
                logger.info(
                    "Callback-Fallback skipped: Parent %s hat pending blocker_decision-Approval",
                    candidate.id,
                )
            else:
                logger.info(
                    "Callback-Fallback: Parent %s hat blocked_by_task_id=NULL, resume via parent_task_id",
                    candidate.id,
                )
                parents = [candidate]

    if not parents:
        # Genuinely root (no parent_task_id at all): nothing to resume, but
        # an explicit callback_agent_id still means something (#312) — the
        # delegating agent asked to be told, not just the parent's watcher.
        if subtask.parent_task_id is None and subtask.callback_agent_id:
            await _deliver_root_callback(session, subtask)
        return

    from app.services.task_lifecycle import task_still_reactivatable
    for parent in parents:
        # 8th claim path (Rex, PR #533 counter-check, 2026-09-13): this only
        # checked status=="blocked" — never run_control. A parent stopped via
        # `stop_task_run` while in_progress lands at exactly this fallback's
        # precondition (status="blocked", blocked_by_task_id=None,
        # assigned_agent_id retained), so a callback firing afterwards
        # silently resumed a run the operator had explicitly stopped. Unlike
        # the 7th path, `mc release` does NOT undo this — it only accepts
        # run_control=="manual_hold" — so the operator has no way back out.
        if not task_still_reactivatable(parent, expected_status="blocked"):
            continue
        parent.status = "in_progress"
        parent.blocked_by_task_id = None
        session.add(parent)
        await session.commit()

        await emit_event(
            session,
            event_type="task.callback_received",
            title=f"Callback: Subtask {subtask.title} abgeschlossen",
            severity="info" if subtask.status == "done" else "warning",
            board_id=subtask.board_id,
            task_id=parent.id,
            agent_id=parent.callback_agent_id or parent.assigned_agent_id,
            detail={
                "subtask_id": str(subtask.id),
                "subtask_status": subtask.status,
            },
        )
        logger.info(
            "Callback resume: subtask %s %s → parent %s in_progress",
            subtask.id, subtask.status, parent.id,
        )

        # Callback path (no help_request_from) → separate dispatcher that
        # finds the parent agent via parent.callback_agent_id / assigned_agent_id.
        # dispatch_resume_to_agent() uses subtask.help_request_from and would
        # early-return here.
        try:
            import asyncio as _aio
            _aio.create_task(dispatch_callback_to_parent(parent.id, subtask.id))
        except Exception as e:
            logger.warning("dispatch_callback_to_parent failed: %s", e)


async def _deliver_root_callback(session: AsyncSession, subtask) -> None:
    """Callback delivery for a task with NO parent (#312).

    `_handle_callback_resume`'s primary job is resuming a blocked parent —
    but a root task has none, so a `callback_agent_id` on it (e.g. set via
    `POST /boards/{board_id}/tasks` instead of `mc delegate`) previously went
    nowhere.

    A `TaskComment` on `subtask.id` looked like the obvious "deliverable
    comment" fix, but it isn't one: `/me/poll` scopes comment delivery to
    `Task.assigned_agent_id == agent.id` (agents.py `_collect_and_ack_new_comments`)
    — the finished task's assigned agent is the WORKER, not the
    callback_agent_id. That comment would never reach the callback agent, and
    would instead land on the (already-done) worker's own poll, re-surfacing
    a message meant for someone else on a task they already closed. Caught in
    review (Issue #312 follow-up) — empirically verified with 0 comments
    reaching the callback agent and 1 misdirected comment reaching the worker.

    Real fix: the callback agent's own DM thread (`ensure_dm_thread` +
    `post_message`, Interaction Model 2.0) — genuinely scoped to that one
    agent regardless of any task assignment, and already the mechanism `mc
    msg`/`mc ask` deliver through. Same existing transport as the
    parent-resume path's `dispatch_callback_to_parent` (a system-authored
    message to the target agent), just addressed directly instead of via a
    parent task. The TaskComment stays as a non-deliverable audit trail
    entry on the task itself (comment_type="message" — visible in the task's
    history, never auto-pushed to anyone's poll).

    Double-delivery guard: `agent_task_status.agent_update_task` also wires
    `_notify_lead_on_completion` into the direct in_progress -> done PATCH
    whenever callback_agent_id is set (#312 fix 2) — the SAME PATCH request
    that gets here via `_handle_callback_resume`. For status=="done" that
    fires unconditionally right alongside this function, so sending our own
    DM here too means the callback agent gets two messages for one
    completion (caught in review, empirically verified: 2 DM messages, and
    each post_message() call also mirrors into every active chat channel by
    default — the operator would see it doubled too). `_notify_lead_on_completion`
    only ever runs on "done" though, never on "failed" — so this function
    stays the sole DM sender for the failed case.
    """
    from app.models.agent import Agent
    from app.models.task import TaskComment
    from app.services.messaging import ensure_dm_thread, post_message

    session.add(TaskComment(
        task_id=subtask.id,
        author_type="system",
        content=(
            f"## Callback: Root-Task '{subtask.title}' abgeschlossen ({subtask.status})\n\n"
            f"Kein Parent-Task — Zustellung ging direkt an den callback_agent_id "
            f"per DM-Thread."
        ),
        comment_type="message",
    ))
    await session.commit()

    if subtask.status == "done":
        # _notify_lead_on_completion already delivers a DM for this case.
        pass
    else:
        callback_agent = await session.get(Agent, subtask.callback_agent_id)
        if callback_agent is not None:
            # Best-effort like dispatch_callback_to_parent below: the status
            # transition is already committed at this point — a delivery
            # hiccup must not turn the worker's PATCH into a 500.
            try:
                thread = await ensure_dm_thread(session, callback_agent)
                await post_message(
                    session,
                    thread_id=thread.id,
                    sender_type="system",
                    message_type="system",
                    body=(
                        f"## Callback: Root-Task '{subtask.title}' abgeschlossen ({subtask.status})\n\n"
                        f"Dieser Task hatte keinen Parent — du bekommst die Meldung direkt, "
                        f"weil du als callback_agent_id gesetzt bist.\n\n"
                        f"Task-ID: {subtask.id}"
                    ),
                )
            except Exception as e:
                logger.warning(
                    "Root callback: DM delivery to %s failed: %s",
                    subtask.callback_agent_id, e,
                )
        else:
            logger.warning(
                "Root callback: callback_agent_id %s no longer exists (task %s)",
                subtask.callback_agent_id, subtask.id,
            )

    await emit_event(
        session,
        event_type="task.callback_received",
        title=f"Callback: Root-Task {subtask.title} abgeschlossen",
        severity="info" if subtask.status == "done" else "warning",
        board_id=subtask.board_id,
        task_id=subtask.id,
        agent_id=subtask.callback_agent_id,
        detail={
            "subtask_id": str(subtask.id),
            "subtask_status": subtask.status,
            "root_task": True,
        },
    )
    logger.info(
        "Root callback: task %s (no parent) → DM thread + event for callback_agent_id %s",
        subtask.id, subtask.callback_agent_id,
    )


async def _handle_phase_completion_push(session: AsyncSession, completed_subtask) -> None:
    """Push callback: as soon as the last subtask of a phase is done/failed,
    create the phase-approval task immediately — instead of waiting for the
    watchdog sweep (30s).

    The watchdog stays active as a safety net: if this push fails to go
    through due to an error, the periodic sweep picks up the phase on its
    next cycle.

    Idempotent: if a phase_approval task already exists, nothing happens.
    For failed subtasks we count both done and failed as "completed" —
    the Board Lead decides during review whether a rewrite is needed.
    """
    from app.models.task import Task
    from app.models.agent import Agent as _Agent
    from sqlmodel import select, and_

    if not completed_subtask.parent_task_id:
        return
    if completed_subtask.delegation_type == "phase_approval":
        return

    parent = await session.get(Task, completed_subtask.parent_task_id)
    if not parent or parent.status != "in_progress":
        return

    siblings_result = await session.exec(
        select(Task).where(Task.parent_task_id == parent.id)
    )
    siblings = [s for s in siblings_result.all() if s.delegation_type != "phase_approval"]
    if not siblings:
        return
    if not all(s.status in ("done", "failed") for s in siblings):
        return

    existing_result = await session.exec(
        select(Task).where(
            and_(
                Task.parent_task_id == parent.id,
                Task.delegation_type == "phase_approval",
            )
        )
    )
    if existing_result.first() is not None:
        return

    bl_result = await session.exec(
        select(_Agent).where(
            _Agent.board_id == parent.board_id,
            _Agent.is_board_lead == True,  # noqa: E712
        )
    )
    board_lead = bl_result.first()
    if board_lead is None:
        logger.warning(
            "Phase-completion push: no Board Lead on board %s — the watchdog fallback takes over",
            parent.board_id,
        )
        return

    try:
        from app.services.task_lifecycle import create_phase_approval_task
        approval = await create_phase_approval_task(session, parent, board_lead)
        if approval is not None:
            logger.info(
                "Phase-completion push: '%s' → approval %s created for %s",
                parent.title[:50], approval.id, board_lead.name,
            )
    except Exception as e:
        logger.warning(
            "Phase-completion push failed for parent %s: %s — the watchdog fallback takes over",
            parent.id, e,
        )


async def dispatch_callback_to_parent(parent_task_id, subtask_id):
    """Sends a resume message to the parent agent in the Boss callback flow.

    Unlike dispatch_resume_to_agent (help-request path): we use the
    explicitly stored callback_agent_id OR the parent task's assigned_agent_id
    as the recipient — not subtask.help_request_from.
    """
    from sqlmodel.ext.asyncio.session import AsyncSession as _AS
    from app.database import engine
    from app.models.task import Task, TaskComment
    from app.models.agent import Agent
    from sqlmodel import select

    async with _AS(engine, expire_on_commit=False) as session:
        parent = await session.get(Task, parent_task_id)
        subtask = await session.get(Task, subtask_id)
        if not parent or not subtask:
            return

        target_agent_id = parent.callback_agent_id or parent.assigned_agent_id
        if not target_agent_id:
            logger.info("Callback: parent %s has no target agent, skip message", parent.id)
            return
        target_agent = await session.get(Agent, target_agent_id)
        if not target_agent:
            logger.info("Callback: target agent %s not found, skip message", target_agent_id)
            return

        last_comment = (
            await session.exec(
                select(TaskComment)
                # the subtask run's last word, not its chat's reply
                .where(TaskComment.task_id == subtask.id, activity_comment_filter())
                .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
                .limit(1)
            )
        ).first()

        parts = [
            f"## Callback: Subtask '{subtask.title}' abgeschlossen ({subtask.status})\n",
            f"Du hattest auf dieses Subtask gewartet. Dein Parent-Task '{parent.title}' ist wieder auf `in_progress`.\n",
        ]
        if last_comment:
            parts.append(f"### Letzte Nachricht vom Subtask\n{last_comment.content[:2000]}\n")
        parts.append("**Mach weiter mit deiner urspruenglichen Aufgabe.**")
        message = "\n".join(parts)

        # Phase 29: delivery via TaskComment (runtime-agnostic — poll.sh picks
        # it up on cli-bridge + host). Gateway-RPC chat_send_isolated removed.
        session.add(TaskComment(
            task_id=parent.id,
            author_type="system",
            content=message,
            comment_type="callback_resume",
        ))
        await session.commit()
        logger.info(
            "Callback resume: TaskComment for %s (parent %s) written",
            target_agent.name, parent.id,
        )


async def dispatch_resume_to_agent(subtask):
    """Sends a resume message to the waiting agent with the result."""
    from sqlmodel.ext.asyncio.session import AsyncSession as _AS
    from app.database import engine
    from app.models.task import Task, TaskComment
    from app.models.agent import Agent
    from app.models.deliverable import TaskDeliverable
    from sqlmodel import select

    async with _AS(engine, expire_on_commit=False) as session:
        parent = await session.get(Task, subtask.parent_task_id)
        if not parent:
            return

        waiting_agent = await session.get(Agent, subtask.help_request_from)
        if not waiting_agent:
            return

        comment_q = (
            select(TaskComment)
            # the helper run's last word, not its chat's reply
            .where(TaskComment.task_id == subtask.id, activity_comment_filter())
            .order_by(TaskComment.created_at.desc())
            .limit(1)
        )
        last_comment = (await session.exec(comment_q)).first()

        deliv_q = (
            select(TaskDeliverable)
            .where(TaskDeliverable.task_id == subtask.id)
            .order_by(TaskDeliverable.created_at.desc())
            .limit(1)
        )
        last_deliverable = (await session.exec(deliv_q)).first()

        parts = [
            f"## Help Request erledigt: {subtask.title}\n",
        ]
        if subtask.assigned_agent_id:
            helper = await session.get(Agent, subtask.assigned_agent_id)
            parts.append(f"Dein Help Request wurde von {helper.name if helper else 'unbekannt'} bearbeitet.\n")
        if last_comment:
            parts.append(f"### Zusammenfassung\n{last_comment.content}\n")
        if last_deliverable:
            content_preview = (last_deliverable.content or "")[:2000]
            parts.append(f"### Deliverable: {last_deliverable.title}\n{content_preview}\n")
        parts.append("**Mach weiter mit deiner urspruenglichen Aufgabe.**")

        message = "\n".join(parts)

        # Phase 29: delivery via TaskComment (runtime-agnostic — poll.sh picks
        # it up on cli-bridge + host). Gateway-RPC chat_send_isolated removed.
        session.add(TaskComment(
            task_id=parent.id,
            author_type="system",
            content=message,
            comment_type="help_request_resume",
        ))
        await session.commit()
        logger.info("Resume TaskComment for %s (task %s) written", waiting_agent.name, parent.id)


# ─────────────────────────────────────────────────────────────────────
# Pydantic models for status endpoints (verbatim from agent_scoped.py)
# ─────────────────────────────────────────────────────────────────────


class AgentTaskCreate(BaseModel):
    title: str
    description: str | None = None
    status: str = "inbox"
    priority: str = "medium"
    task_type: str = "story"  # story | bug | revision | chore
    project_id: uuid.UUID | None = None
    parent_task_id: uuid.UUID | None = None
    assigned_agent_id: uuid.UUID | None = None  # Explicit agent assignment (for orchestrator)
    depends_on: list[uuid.UUID] = []  # Task IDs this task waits on
    # Registry repo binding (ADR-052) on the agent-side create — so far a
    # board lead could only set it via the operator route. UUID or name slug
    # ("owner/name" or just "name"); resolution + active check server-side,
    # see app.services.repo_registry.resolve_repo_ref.
    repo_id: str | None = None
    # Deliberate way out of the repo-binding guard (app/services/repo_binding.py)
    # — the same rule as `mc delegate --no-repo-reason`: a card that names
    # concrete file references but binds no repo/project is rejected. The
    # reason records the exception on the card.
    no_repo_reason: str | None = None
    is_auto_created: bool = True
    auto_reason: str | None = None
    # Pre-dispatch gating (Phase 1) — agent input on work items is overridden server-side
    dispatch_phase: Literal["planning", "ready"] | None = None
    # Orchestrator control fields (Phase 4A) — Board Lead may set these on root tasks
    request_kind: Literal["code_change", "content_create", "research", "browser_task", "credential_task", "mixed"] | None = None
    approval_policy: Literal["never", "on_plan", "on_execution", "on_publish", "on_sensitive_action", "always"] | None = None
    autonomy_level: Literal["advise_only", "draft_only", "execute_low_risk", "execute_with_approval_on_risk", "manual_dispatch_required"] | None = None
    needs_browser: bool | None = None
    credential_consent: bool | None = None
    # Delegation Contract (Phase 1.5)
    delegation_type: str | None = None    # code_change | visual_proof | credential_bound | review
    branch_name: str | None = None
    target_url: str | None = None
    acceptance_criteria: str | None = None
    requires_auth: bool = False
    source_task_id: uuid.UUID | None = None  # for review: reference to the reviewed task
    expected_content: str | None = None  # for visual_proof: expected visible content
    # Completion Contract
    report_back_required: bool = False
    report_back_channel: str | None = None       # "telegram" | "discord"
    report_back_chat_id: str | None = None       # Telegram chat_id
    report_back_requirements: str | None = None  # "summary,screenshot,before_after"
    # Credentials (plain text in → gets stored encrypted)
    credentials: str | None = None
    # Requester / Origin Tracking
    requester_channel: str | None = None  # "telegram" | "discord" | "web" | "agent"
    requester_id: str | None = None       # chat ID, user ID, or agent UUID
    # The conversation the order came from (thread-anchor fix 2026-08-05).
    # The final report is mirrored into it server-side; delegated subtasks
    # inherit it. Must be a thread the creating agent takes part in.
    origin_thread_id: uuid.UUID | None = None
    # Project System — Phase-Kontext
    phase_id: uuid.UUID | None = None
    triggered_by_deliverable_id: uuid.UUID | None = None
    # Explicit callback target — overrides the auto-set Board Lead
    callback_agent_id: uuid.UUID | None = None


class AgentTaskUpdate(BaseModel):
    # fail-closed (matches nodes.py / vault.py policy): an unknown key in the
    # PATCH body is a typo or injection attempt, never a harmless extra —
    # 422 instead of a silent 200 that changes nothing (bug 2026-09-09 class).
    model_config = ConfigDict(extra="forbid")
    title: str | None = None
    description: str | None = None
    status: str | None = None
    priority: str | None = None
    project_id: uuid.UUID | None = None
    # Bug 2026-09-09: assigned_agent_id used to be silently discarded here —
    # Pydantic dropped the unknown field, the PATCH answered 200 and the
    # reassignment never happened (same class as Bug 4, 13.05.2026: missing
    # comment_type in CommentCreate). Declared so the field reaches the
    # handler; application + permission check live in agent_update_task.
    # Mirrors TaskUpdate in routers/tasks.py (the Board-Lead endpoint).
    assigned_agent_id: uuid.UUID | None = None
    # Structured blocker (optional — only relevant for status: blocked)
    blocker_type: str | None = None       # missing_info | technical_problem | decision_needed | permission_needed | dependency_blocked | other
    blocker_description: str | None = None  # What is the problem?
    blocker_question: str | None = None     # concrete question to the operator
    # Callback wait (Boss pattern): points to the subtask being waited on
    blocked_by_task_id: uuid.UUID | None = None
    # Explicit PR reference (Task dd4bf92c, 2026-09-13): agents on the
    # Registry-Repo path (task.repo_id) push + create the PR themselves —
    # the backend has no automatic hook there. Pass this alongside
    # status=review so the review-dispatch workspace prep can check out the
    # right PR instead of leaving the reviewer to fetch it by hand.
    pr_number: int | None = None
    pr_url: str | None = None
    # Parent (re)attachment (Task f8c9cdb9, 2026-09-16): `mc delegate` without
    # an active task used to create an orphan card, and attaching a parent
    # afterwards was IMPOSSIBLE on this route — the field was not declared, so
    # `PATCH {"parent_task_id": ...}` died on the fail-closed model_config with
    # 422 extra_forbidden. Declared so the field reaches the handler;
    # application + permission/cycle checks live in agent_update_task.
    parent_task_id: uuid.UUID | None = None
    # Beweis-Tor (services/proof_gate.py): evidence that rides along with a
    # status=review/done transition. Not stored on the card — the gate compares
    # them against GitHub and the MC database, then they are dropped.
    # head_sha/head_branch: the local checkout the agent reports from (the mc
    # CLI fills both). reviewer: the reviewer the agent relies on — he must
    # have commented himself (MC card first, then the PR on GitHub).
    head_sha: str | None = Field(default=None, max_length=64)
    head_branch: str | None = Field(default=None, max_length=255)
    reviewer: str | None = Field(default=None, max_length=100)


class ReviewDecisionBody(BaseModel):
    decision: str  # "approve" | "request_changes" | "hold"
    comment: str

    @field_validator("decision")
    @classmethod
    def validate_decision(cls, v: str) -> str:
        if v not in ("approve", "request_changes", "hold"):
            raise ValueError("decision must be approve, request_changes, or hold")
        return v

    @field_validator("comment")
    @classmethod
    def validate_comment(cls, v: str) -> str:
        if not v or not v.strip():
            raise ValueError("comment is required")
        return v


class ReportBackUpdate(BaseModel):
    status: str  # "sent"
    summary: str | None = None


class CheckpointCreate(BaseModel):
    """Agent writes a checkpoint — brief work status + optional structured data."""
    state_summary: str  # max ~500 characters of free text
    checkpoint_type: Literal["auto", "manual"] = "manual"
    context_data: dict | None = None  # erledigte_schritte, naechste_schritte, artefakte

    @field_validator("state_summary")
    @classmethod
    def summary_not_empty(cls, v: str) -> str:
        v = v.strip()
        if not v:
            raise ValueError("state_summary must not be empty")
        if len(v) > 2000:
            raise ValueError("state_summary max 2000 characters")
        return v

    @field_validator("context_data")
    @classmethod
    def no_secrets_in_context(cls, v: dict | None) -> dict | None:
        """Rough check: no obvious secrets in context_data."""
        if v is None:
            return v
        import json
        dump = json.dumps(v, default=str).lower()
        blocked = ["password", "passwort", "secret_key", "api_key", "token"]
        for keyword in blocked:
            if keyword in dump and any(
                c in dump for c in ["=", ":", "bearer"]
            ):
                raise ValueError(f"context_data must not contain secrets (found: {keyword})")
        return v


# Lazy import: AgentCommentCreate, _post_subtask_blocker_comment,
# _post_subtask_completion_comment live in agent_comments.py and are
# imported INSIDE the PATCH endpoint body (Plan 04-06 boundary).
# Pattern S2 / cycle-break: agent_task_status → agent_comments would be a
# horizontal router-router import; keep it lazy.


# Priority ordering for pull dispatch
_PRIO_CASE = {"critical": 4, "high": 3, "medium": 2, "low": 1}


async def _dependencies_met(session: AsyncSession, task: Task) -> bool:
    """Wrapper — delegates to dispatch.dependencies_met()."""
    from app.services.dispatch import dependencies_met
    return await dependencies_met(session, task)


# ─────────────────────────────────────────────────────────────────────
# Endpoints (verbatim from agent_scoped.py — same line order as source)
# ─────────────────────────────────────────────────────────────────────


@router.get("/boards/{board_id}/tasks/next", dependencies=[Depends(require_unsealed)])
async def get_next_task(
    board_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """Pull-based task dispatch: agent fetches the next available task.

    Returns 200 with task + context when work is available.
    Returns 204 when the agent is busy or there's no work — including while
    the system mode (HALTED / DRAINING) or the MC update drain holds it.
    """
    from starlette.responses import Response

    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    # rule: R-system-mode-holds-poll - pull dispatch holds cards like push dispatch
    # This claim sets in_progress itself and never asks
    # check_dispatch_allowed, so it asks the system-wide gates itself: the
    # MC update drain (ADR-094) here, the system mode per candidate below.
    from app.services import update_drain
    from app.services.operations import get_system_mode, system_mode_refusal

    # rule: R-paused-holds-poll - pull dispatch hands a paused agent nothing
    # The agent's own pause holds this claim like its poll (ADR-089
    # Nachtrag 2026-11-13): 204, as for "no work".
    if (agent.operational_mode or "active") == "paused":
        return Response(status_code=204)
    if (await update_drain.current(session)).active:
        return Response(status_code=204)
    # Pool hygiene (incident 2026-09-14): the mode lives in Redis — release
    # the read transaction before awaiting it.
    await session.commit()
    system_mode = await get_system_mode()

    # 1. Agent busy? (has an active in_progress task)
    active = (await session.exec(
        select(Task).where(
            Task.assigned_agent_id == agent.id,
            Task.status == "in_progress",
        )
    )).first()
    if active:
        return Response(status_code=204)

    # 2. Load assigned inbox tasks
    # dispatch_phase guard: tasks with "planning" are NOT available (must be promoted first)
    # C2 (PR #533 Nacharbeit): same guard as the poll-claim path (agents.py
    # candidates query) — a lead-held card (run_control=manual_hold) or an
    # admin-stopped card must not be claimed here either. This endpoint
    # bypasses check_dispatch_allowed entirely (it calls lock_and_set()
    # directly below), so without this filter it was a second, undocumented
    # door around the hold.
    candidates = (await session.exec(
        select(Task).where(
            Task.assigned_agent_id == agent.id,
            Task.status == "inbox",
            Task.run_control.is_(None),  # type: ignore[union-attr]
            or_(
                Task.dispatch_phase.is_(None),  # type: ignore[union-attr]
                Task.dispatch_phase == "ready",
            ),
        ).order_by(Task.created_at.asc())
    )).all()

    # Python-sort by priority (SQL CASE isn't portable)
    candidates = sorted(candidates, key=lambda t: -_PRIO_CASE.get(t.priority, 2))

    # 3. Check dependencies + root guard + take the first available task
    for task in candidates:
        # HALTED holds every card, DRAINING all but the continuation flows.
        if system_mode_refusal(system_mode, task):
            continue

        if not await _dependencies_met(session, task):
            continue

        # Root tasks (parent_task_id=NULL) may only be pulled by the Board Lead
        if task.parent_task_id is None and not agent.is_board_lead:
            continue

        # Activate the task
        # M6 (PR #478 review): a lost lock_and_set() race here means another
        # poller grabbed this exact candidate between our SELECT and the
        # locked re-read — precisely the race this endpoint exists to
        # arbitrate. Before this fix a 409 aborted the whole candidate loop
        # (and the request), leaving this agent with no task even though
        # other candidates were still available; catch it and try the next
        # one instead, same as the watchdog sites already do.
        try:
            task, _ = await lock_and_set(session, task.id, "in_progress", actor=agent.name)
        except HTTPException as e:
            if e.status_code == 409:
                logger.info(
                    "get_next_task: '%s' lost the lock_and_set() race for "
                    "task '%s' — trying next candidate",
                    agent.name, task.title[:60],
                )
                continue
            raise
        # F2 fix (Plan 26-03): first-set-wins on started_at — preserves
        # original "work began" timestamp on re-opens. Pull-dispatch normally
        # picks fresh inbox tasks (started_at=NULL), but re-queued tasks may
        # have a prior started_at that must not be reset.
        if task.started_at is None:
            task.started_at = utcnow()
        task.ack_at = utcnow()  # pull = implicit ACK
        task.dispatch_phase = None  # reset the gate (like push dispatch)
        task.updated_at = utcnow()
        # Set the active-task lock. Workers in subagent-dispatch mode
        # (parallel sessions) take it only while it is free — same rule as
        # the PATCH ACK (task_lifecycle.point_worker_at_task_if_free).
        from app.config import settings as _pull_settings
        if not (_pull_settings.use_subagent_dispatch and not agent.is_board_lead):
            agent.current_task_id = task.id
        else:
            from app.services.task_lifecycle import point_worker_at_task_if_free
            point_worker_at_task_if_free(agent, task)
        session.add(task)
        session.add(agent)
        await session.commit()
        await session.refresh(task)

        # Task-Event loggen (wie Push-Dispatch)
        from app.services.task_lifecycle import record_task_event
        await record_task_event(
            session, task.id, "inbox", "in_progress",
            changed_by="agent", agent_id=agent.id, reason="pull_dispatch",
        )

        await emit_event(
            session, "task.pull_dispatched",
            f"{agent.emoji or '🤖'} {agent.name} hat Task uebernommen: '{task.title}'",
            board_id=board_id, task_id=task.id, agent_id=agent.id,
        )

        # Build the context
        from app.services.dispatch import _build_dispatch_message
        context = await _build_dispatch_message(task, agent, session)

        # Decrypt credentials for the assigned agent
        credentials = None
        if task.credentials_encrypted:
            from app.services.encryption import safe_decrypt
            credentials = safe_decrypt(task.credentials_encrypted)

        return {"task": agent_task_view(task), "context": context, "credentials": credentials}

    # 4. No task available
    return Response(status_code=204)


@router.get("/boards/{board_id}/tasks")
async def agent_list_tasks(
    board_id: uuid.UUID,
    status_filter: str | None = Query(None, alias="status"),
    assigned_agent_id: uuid.UUID | None = Query(None),
    parent_task_id: uuid.UUID | None = Query(None),
    project_id: uuid.UUID | None = Query(None),
    since: datetime | None = Query(None),
    id_prefix: str | None = Query(None, min_length=8, max_length=36, pattern=_ID_PREFIX_PATTERN),
    assignee: str | None = Query(None, min_length=1, max_length=_ASSIGNEE_MAX),
    limit: int = Query(50, le=200),
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """List a board's tasks — with optional filters.

    ``assignee`` (an agent id or name of the own board, see
    ``_resolve_assignee``) keeps that agent's cards over the whole board,
    exactly as ``task-counts`` counts them (ADR-110 S2r2).

    ``project_id`` keeps one project's tasks; ``since`` (ISO date or time,
    UTC when no zone is given) keeps tasks changed on or after it
    (``updated_at``). Each row carries its project and its dates, so a
    reader can answer "this week" from the data (ADR-110 S2).

    ``id_prefix`` (8–36 characters of a task id, as tools show it) keeps the
    cards whose id starts with it, over the whole own board — not only the
    newest ``limit`` cards (ADR-110 S2r: an older card's short id was "not
    found" and the model invented a full id). More than one row means the
    prefix is ambiguous; the caller lists them, it never picks one."""
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    owner = await _resolve_assignee(session, board_id, assignee)
    query = _task_filter(select(Task).where(Task.board_id == board_id), status_filter, project_id, since,
                         owner.id if owner else None)
    if id_prefix:
        prefix = id_prefix.lower()
        # The first 8 characters read the same in every store (PostgreSQL's
        # uuid text and SQLite's hex both start with them); the rest is
        # checked on the full id below.
        query = query.where(cast(Task.id, String).ilike(prefix[:8] + "%"))
    if assigned_agent_id:
        query = query.where(Task.assigned_agent_id == assigned_agent_id)
    if parent_task_id:
        query = query.where(Task.parent_task_id == parent_task_id)
    query = query.order_by(Task.created_at.desc()).limit(limit)

    result = await session.exec(query)
    tasks = result.all()
    if id_prefix:
        tasks = [t for t in tasks if str(t.id).startswith(id_prefix.lower())]

    # Resolve agent names
    agent_ids = {t.assigned_agent_id for t in tasks if t.assigned_agent_id}
    agent_map: dict[str, str] = {}
    if agent_ids:
        agents_result = await session.exec(
            select(Agent).where(Agent.id.in_(agent_ids))  # type: ignore[attr-defined]
        )
        agent_map = {str(a.id): a.name for a in agents_result.all()}

    project_ids = {t.project_id for t in tasks if t.project_id}
    project_map: dict[str, str] = {}
    if project_ids:
        projects_result = await session.exec(
            select(Project).where(Project.id.in_(project_ids))  # type: ignore[attr-defined]
        )
        project_map = {str(p.id): p.name for p in projects_result.all()}

    return [
        {
            "id": str(t.id),
            "title": t.title,
            "status": t.status,
            "priority": t.priority,
            "task_type": t.task_type,
            "assigned_agent_id": str(t.assigned_agent_id) if t.assigned_agent_id else None,
            "assigned_agent_name": agent_map.get(str(t.assigned_agent_id)) if t.assigned_agent_id else None,
            "parent_task_id": str(t.parent_task_id) if t.parent_task_id else None,
            "project_id": str(t.project_id) if t.project_id else None,
            "project_name": project_map.get(str(t.project_id)) if t.project_id else None,
            "created_at": t.created_at.isoformat() if t.created_at else None,
            "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            "dispatched_at": t.dispatched_at.isoformat() if t.dispatched_at else None,
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        }
        for t in tasks
    ]


async def _resolve_assignee(session: AsyncSession, board_id: uuid.UUID, value: str | None) -> Agent | None:
    """``assignee`` → one agent of the own board, or None when not given.

    An agent id, or a name: an exact name in any case wins, else a unique
    part of a name. Only agents of this board count (archived ones too —
    their cards stay theirs). An unknown value is 404, a part of several
    names is 409 naming them, so a model asks with the full name instead of
    reading an empty list as "no cards" (ADR-110 S2r2)."""
    if value is None:
        return None
    wanted = value.strip()
    if not wanted:
        raise HTTPException(status_code=422, detail="assignee is empty")
    agents = (await session.exec(select(Agent).where(Agent.board_id == board_id))).all()
    try:
        agent_id = uuid.UUID(wanted)
    except ValueError:
        agent_id = None
    if agent_id is not None:
        matches = [a for a in agents if a.id == agent_id]
    else:
        low = wanted.casefold()
        matches = ([a for a in agents if (a.name or "").casefold() == low]
                   or [a for a in agents if low in (a.name or "").casefold()])
    if not matches:
        raise HTTPException(status_code=404, detail=f"No agent '{wanted}' on this board")
    if len(matches) > 1:
        names = ", ".join(sorted(a.name for a in matches))
        raise HTTPException(status_code=409,
                            detail=f"'{wanted}' matches several agents: {names}. Use the full name.")
    return matches[0]


def _task_filter(query, status_filter: str | None, project_id: uuid.UUID | None, since: datetime | None,
                 assignee_id: uuid.UUID | None = None):
    """The filters the task list and the task counts share, so "N of M"
    always counts the same set the list was cut from."""
    if assignee_id:
        query = query.where(Task.assigned_agent_id == assignee_id)
    if status_filter:
        query = query.where(Task.status == status_filter)
    if project_id:
        query = query.where(Task.project_id == project_id)
    if since is not None:
        if since.tzinfo is None:
            since = since.replace(tzinfo=timezone.utc)
        query = query.where(Task.updated_at >= since)  # type: ignore[operator]
    return query


@router.get("/boards/{board_id}/task-counts")
async def agent_task_counts(
    board_id: uuid.UUID,
    project_id: uuid.UUID | None = Query(None),
    since: datetime | None = Query(None),
    assignee: str | None = Query(None, min_length=1, max_length=_ASSIGNEE_MAX),
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """How many tasks the own board holds — in total and per status.

    The list route returns a newest-first slice (``limit``); a tool that
    shows it states "N of M" from these numbers, so a model cannot report a
    20-row slice as the whole board (ADR-110 §6, measured in S1r2: "19 done"
    against 199). Counts only — no title, no text. ``project_id``,
    ``since`` and ``assignee`` narrow the count exactly as they narrow the
    list; with ``assignee`` the answer names the agent it resolved.
    """
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")
    owner = await _resolve_assignee(session, board_id, assignee)
    query = _task_filter(select(Task.status, func.count()).where(Task.board_id == board_id),
                         None, project_id, since, owner.id if owner else None)
    rows = (await session.exec(query.group_by(Task.status))).all()
    by_status = {str(st): int(n) for st, n in rows}
    body: dict = {"total": sum(by_status.values()), "by_status": dict(sorted(by_status.items()))}
    if owner is not None:
        body["assignee"] = {"id": str(owner.id), "name": owner.name}
    return body


@router.get("/boards/{board_id}/tasks/{task_id}/detail", dependencies=[Depends(require_unsealed)])
async def agent_get_task_detail(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """Read a single task with all details."""
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    # Resolve the agent name
    assigned_name = None
    if task.assigned_agent_id:
        assigned = await session.get(Agent, task.assigned_agent_id)
        assigned_name = assigned.name if assigned else None

    data = agent_task_view(task)
    data["assigned_agent_name"] = assigned_name
    return data


@router.delete(
    "/boards/{board_id}/tasks/{task_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    dependencies=[Depends(require_scope(Scope.TASKS_MANAGE))],
)
async def agent_delete_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_agent),
):
    """Delete a task — only with tasks:manage scope (Board Leads).

    Deletes the task + all associated comments, dependencies, events,
    checkpoints, deliverables, checklist items.
    """
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    from app.models.approval import Approval
    from app.models.activity import ActivityEvent
    from app.models.task import TaskEvent
    from app.models.checkpoint import TaskCheckpoint
    from app.models.deliverable import TaskDeliverable
    from app.models.checklist import TaskChecklistItem

    title = task.title

    # Subtasks: clear parent_task_id
    for sub in (await session.exec(select(Task).where(Task.parent_task_id == task_id))).all():
        sub.parent_task_id = None
        session.add(sub)

    # file_index: detach deliverable_id/task_id first — NO-ACTION FKs would
    # block deleting the deliverables and the task below.
    from app.services.file_indexer import release_task_refs
    await release_task_refs(session, task_id)

    # Delete dependent data
    for model, fk in [
        (TaskComment, TaskComment.task_id),
        (TaskDependency, TaskDependency.task_id),
        (Approval, Approval.task_id),
        (ActivityEvent, ActivityEvent.task_id),
        (TaskEvent, TaskEvent.task_id),
        (TaskCheckpoint, TaskCheckpoint.task_id),
        (TaskDeliverable, TaskDeliverable.task_id),
        (TaskChecklistItem, TaskChecklistItem.task_id),
    ]:
        for row in (await session.exec(select(model).where(fk == task_id))).all():
            await session.delete(row)

    # Reverse Dependencies
    for dep in (await session.exec(
        select(TaskDependency).where(TaskDependency.depends_on_task_id == task_id)
    )).all():
        await session.delete(dep)

    # Clear agent current_task_id
    for ag in (await session.exec(select(Agent).where(Agent.current_task_id == task_id))).all():
        ag.current_task_id = None
        session.add(ag)

    # Loops (ADR-051): a deleted round task = failed round (full scoring
    # incl. circuit breaker) + clear FK references.
    from app.services.loop_runner import handle_round_task_deleted
    await handle_round_task_deleted(session, task_id)

    # Reference files (ADR-053): delete rows + files too.
    from app.services.reference_cleanup import delete_references_for
    await delete_references_for(session, task_id=task_id)
    # Clean up the task's E2E media (Playwright MCP videos/screenshots) too —
    # best-effort, never blocks the delete (finding 05.07.).
    from app.services.mcp_media_cleanup import delete_mcp_media_for_task
    try:
        delete_mcp_media_for_task(task_id)
    except Exception:
        pass

    await session.delete(task)
    await session.commit()

    logger.info("Agent %s deleted task '%s' (%s)", agent.name, title[:60], task_id)
    await emit_event(
        session, "task.deleted",
        f"{agent.name} hat Task '{title[:60]}' geloescht",
        agent_id=agent.id, board_id=board_id,
        detail={"task_id": str(task_id), "title": title},
    )


@router.get("/boards/{board_id}/tasks/pipeline", dependencies=[Depends(require_unsealed)])
async def agent_get_pipeline(
    board_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """Pipeline view: active tasks grouped by status."""
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    result = await session.exec(
        select(Task).where(Task.board_id == board_id).order_by(Task.updated_at.desc())
    )
    tasks = result.all()

    # Agent-Map
    agent_ids = {t.assigned_agent_id for t in tasks if t.assigned_agent_id}
    agent_map: dict[str, str] = {}
    if agent_ids:
        agents_result = await session.exec(
            select(Agent).where(Agent.id.in_(agent_ids))  # type: ignore[attr-defined]
        )
        agent_map = {str(a.id): a.name for a in agents_result.all()}

    pipeline: dict[str, list] = {"inbox": [], "in_progress": [], "review": [], "waiting": [], "blocked": [], "done": [], "failed": []}
    for t in tasks:
        bucket = pipeline.get(t.status, pipeline.get("inbox"))
        if bucket is not None:
            bucket.append({
                "id": str(t.id),
                "title": t.title,
                "status": t.status,
                "priority": t.priority,
                "assigned_agent_name": agent_map.get(str(t.assigned_agent_id)),
                "parent_task_id": str(t.parent_task_id) if t.parent_task_id else None,
                "updated_at": t.updated_at.isoformat() if t.updated_at else None,
            })

    return {
        "pipeline": pipeline,
        "counts": {k: len(v) for k, v in pipeline.items()},
        "total": len(tasks),
    }


# NOTE: GET /{task_id} must come AFTER static paths like /pipeline and /next
# (Router Ordering Rule — CLAUDE.md). Static segments must be declared first.
@router.get("/boards/{board_id}/tasks/{task_id}", dependencies=[Depends(require_unsealed)])
async def agent_get_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """Read a single task — short form without the /detail suffix."""
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")
    assigned_name = None
    if task.assigned_agent_id:
        assigned = await session.get(Agent, task.assigned_agent_id)
        assigned_name = assigned.name if assigned else None
    data = agent_task_view(task)
    data["assigned_agent_name"] = assigned_name
    return data


@router.post("/boards/{board_id}/tasks", status_code=status.HTTP_201_CREATED)
async def agent_create_task(
    board_id: uuid.UUID,
    payload: AgentTaskCreate,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_CREATE)),
):
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    # ── Duplicate Root Guard (Idempotency) ────────────────────────
    # Prevents duplicate root tasks from retries/uncertainty.
    # Only roots (no parent_task_id), only within a 60s window, only same channel+sender.
    if not payload.parent_task_id:
        import re as _re
        from datetime import timedelta

        def _normalize_title(t: str) -> str:
            return _re.sub(r"\s+", " ", (t or "").strip().lower())[:50]

        _new_title = _normalize_title(payload.title if hasattr(payload, "title") else "")
        if _new_title:
            _dup_query = select(Task).where(
                Task.parent_task_id.is_(None),  # type: ignore[union-attr]
                Task.board_id == board_id,
                Task.owner_agent_id == agent.id,
                Task.created_at > utcnow() - timedelta(seconds=60),
            )
            # Requester filter only if set
            if getattr(payload, "requester_channel", None):
                _dup_query = _dup_query.where(Task.requester_channel == payload.requester_channel)
            if getattr(payload, "requester_id", None):
                _dup_query = _dup_query.where(Task.requester_id == payload.requester_id)

            _dup_result = await session.exec(_dup_query)
            for _existing in _dup_result.all():
                if _normalize_title(_existing.title) != _new_title:
                    continue
                # inbox → always dedupe
                if _existing.status == "inbox":
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "error": "duplicate_root",
                            "existing_task_id": str(_existing.id),
                            "message": f"A similar root task already exists (created "
                                       f"{int((utcnow() - _existing.created_at).total_seconds())}s ago)",
                        },
                    )
                # in_progress → only if very fresh AND no children
                if _existing.status == "in_progress":
                    _children = await session.exec(
                        select(Task.id).where(Task.parent_task_id == _existing.id).limit(1)
                    )
                    if not _children.first():
                        raise HTTPException(
                            status_code=409,
                            detail={
                                "error": "duplicate_root",
                                "existing_task_id": str(_existing.id),
                                "message": f"A similar root task is in progress (created "
                                           f"{int((utcnow() - _existing.created_at).total_seconds())}s ago, no children yet)",
                            },
                        )

    # Board Lead delegation: description is required when delegating to another agent
    if agent.is_board_lead and payload.assigned_agent_id and payload.assigned_agent_id != agent.id:
        if not payload.description or len(payload.description.strip()) < 50:
            raise HTTPException(
                status_code=422,
                detail=(
                    "Delegation needs a detailed description (at least 50 characters). "
                    "Required points: goal, context, guardrails, expected output, definition of done. "
                    "If credentials are needed: set them in the credentials field or ask the operator."
                ),
            )

    # ── Board Lead Self-Task Guard ─────────────────────────────
    # Board Lead may not create self-assigned child tasks.
    # Self-tasks technically get stuck in inbox (no dispatch path).
    # Non-coding own work should be documented directly on the root task.
    if (agent.is_board_lead
            and payload.parent_task_id
            and payload.assigned_agent_id == agent.id):
        raise HTTPException(
            status_code=422,
            detail=(
                "A board lead may not create self-assigned child tasks. "
                "Document non-coding own work (checking, assessing, summarising) "
                "directly on the root task as a comment."
            ),
        )

    # Planner-delegation guard removed (Phase 6, 2026-04-11).
    # Boss plans itself via openclaude subagents — no planner intermediate,
    # no with_planner blockade, no planning-sibling race.

    # ── Delegation Contract Guard (Phase 1.5) ─────────────────
    # Inheritance: branch_name and requires_auth from the parent
    if payload.parent_task_id:
        parent_for_inherit = await session.get(Task, payload.parent_task_id)
        if parent_for_inherit:
            if not payload.branch_name and parent_for_inherit.branch_name:
                payload.branch_name = parent_for_inherit.branch_name
            if not payload.requires_auth and parent_for_inherit.requires_auth:
                payload.requires_auth = parent_for_inherit.requires_auth
            # credentials are inherited separately further below (existing code)

    # Contract validation (applies to ALL task creators, not just Board Lead)
    # Root credentials count as valid fulfillment for auth-requiring children.
    from app.services.delegation_contracts import validate_delegation_contract
    _inherited_creds = False
    if not payload.credentials and payload.parent_task_id and parent_for_inherit:
        _inherited_creds = bool(parent_for_inherit.credentials_encrypted)
    contract_fields = {
        "branch_name": payload.branch_name,
        "target_url": payload.target_url,
        "acceptance_criteria": payload.acceptance_criteria,
        "credentials": payload.credentials or ("__inherited__" if _inherited_creds else None),
        "requires_auth": payload.requires_auth,
        "source_task_id": payload.source_task_id,
        "expected_content": payload.expected_content,
        "description": payload.description,
    }
    hard_errors, warnings = validate_delegation_contract(payload.delegation_type, contract_fields)

    if hard_errors:
        raise HTTPException(
            status_code=422,
            detail=f"Delegation contract '{payload.delegation_type}' not met: "
                   + "; ".join(hard_errors),
        )

    # Orchestrator control fields: only the Board Lead may set them
    # Workers may not set request_kind/approval_policy/autonomy_level/needs_browser
    _ORCHESTRATOR_FIELDS = {"request_kind", "approval_policy", "autonomy_level", "needs_browser"}
    if not agent.is_board_lead:
        for field in _ORCHESTRATOR_FIELDS:
            if getattr(payload, field, None) is not None:
                setattr(payload, field, None)  # Silently ignore, no 403

    # assigned_agent_id: use this ID if explicitly set, otherwise the creating agent
    effective_assignee = payload.assigned_agent_id or agent.id

    # Archived-agent guard: archived agents may not receive new tasks.
    # Offline is allowed (pending queue / re-dispatch kicks in later).
    if payload.assigned_agent_id and payload.assigned_agent_id != agent.id:
        from app.models.agent import Agent as AgentModel
        target_agent = await session.get(AgentModel, payload.assigned_agent_id)
        if target_agent and target_agent.status == "archived":
            raise HTTPException(
                422,
                f"Agent '{target_agent.name}' is archived and cannot receive new tasks.",
            )

    # Closed-parent guard: no new children under a done/failed root.
    # A parent in review gets reopened (see below), not blocked.
    if payload.parent_task_id:
        parent_for_guard = await session.get(Task, payload.parent_task_id)
        if parent_for_guard and parent_for_guard.status in ("done", "failed"):
            raise HTTPException(
                422,
                f"Parent task '{parent_for_guard.title[:50]}' is already {parent_for_guard.status}. "
                "New work must be planned as its own root task.",
            )
        # Parent reopen: phase approval sets the parent to review as soon as all previous
        # subtasks are done. A subtask created afterward (e.g. Boss delegates a
        # follow-up to Davinci) would otherwise leave the parent stuck in review.
        if parent_for_guard and parent_for_guard.status == "review":
            from app.services.task_lifecycle import reopen_parent_for_new_subtask
            await reopen_parent_for_new_subtask(
                session, payload.parent_task_id,
                new_subtask_title=getattr(payload, "title", None),
            )

    # Origin link (thread-anchor fix): an agent may only link conversations it
    # takes part in — the same rule that governs where it listens and speaks.
    if payload.origin_thread_id is not None:
        from app.services.thread_scope import thread_agent_may_write_to

        if await thread_agent_may_write_to(
            session, agent, payload.origin_thread_id
        ) is None:
            raise HTTPException(
                status_code=422,
                detail=(
                    "origin_thread_id does not point to a conversation you "
                    "take part in — the origin must be your own thread."
                ),
            )

    # Registry repo binding (ADR-052): same strictness as the operator route
    # (routers/tasks.py create_task) — an unknown or deactivated repo is
    # rejected instead of silently ignoring the field.
    resolved_repo_id: uuid.UUID | None = None
    if payload.repo_id:
        from app.services.repo_registry import resolve_repo_ref
        chosen_repo = await resolve_repo_ref(session, payload.repo_id)
        if not chosen_repo or not chosen_repo.is_active:
            raise HTTPException(
                status_code=400,
                detail="repo_id does not point to an active registry repo",
            )
        resolved_repo_id = chosen_repo.id

    task_data = payload.model_dump(exclude={"assigned_agent_id", "depends_on", "credentials", "source_task_id", "callback_agent_id", "repo_id", "no_repo_reason"})
    task_data["repo_id"] = resolved_repo_id
    # phase_id and triggered_by_deliverable_id are automatically included via model_dump

    # Set source_task_id separately (not in exclude because it's an FK)
    if payload.source_task_id:
        task_data["source_task_id"] = payload.source_task_id

    # Encrypt credentials if present
    if payload.credentials:
        from app.services.encryption import encrypt
        task_data["credentials_encrypted"] = encrypt(payload.credentials)

    # project_id assignment (priority: explicit > parent > board default)
    if not payload.project_id:
        if payload.parent_task_id:
            parent = await session.get(Task, payload.parent_task_id)
            if parent and parent.project_id:
                task_data["project_id"] = parent.project_id
        if not task_data.get("project_id"):
            board_for_default = await session.get(Board, board_id)
            if board_for_default and board_for_default.default_project_id:
                task_data["project_id"] = board_for_default.default_project_id

    # Repo-binding guard — the same rule as `mc delegate`
    # (app/services/repo_binding.py). AFTER the project inheritance, because
    # only here is it settled whether the card carries a project; earlier the
    # guard would fire wrongly on every card with a board default.
    from app.services.repo_binding import enforce_repo_binding, project_binds_repo

    # As with `mc delegate`: the inherited `project_id` only counts if the
    # project also carries a GitHub repo — otherwise it binds nothing.
    inherited_project_id = task_data.get("project_id")
    inherited_project = (
        await session.get(Project, inherited_project_id)
        if inherited_project_id is not None
        else None
    )

    enforce_repo_binding(
        title=payload.title,
        description=payload.description,
        repo_bound=resolved_repo_id is not None or project_binds_repo(inherited_project),
        waiver_reason=payload.no_repo_reason,
    )

    # ── Duplicate Child Guard (PRE-COMMIT) ─────────────────
    # Prevents an agent from getting two active subtasks under the same parent.
    # Criteria: same parent + same assigned agent + active status.
    if payload.parent_task_id and effective_assignee:
        existing_children = await session.exec(
            select(Task).where(
                Task.parent_task_id == payload.parent_task_id,
                Task.assigned_agent_id == effective_assignee,
                Task.status.notin_(["done", "failed"]),  # type: ignore[union-attr]
            )
        )
        active_sibling = existing_children.first()
        if active_sibling:
            target_name = (await session.get(Agent, effective_assignee))
            agent_name = target_name.name if target_name else str(effective_assignee)
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Duplicate child blocked: {agent_name} already has an active "
                    f"subtask under this parent: \"{active_sibling.title}\" "
                    f"(status: {active_sibling.status}). "
                    f"Please finish, cancel or reassign the existing task "
                    f"before a new one is created."
                ),
            )

    # Soft validation: check description quality
    if payload.description and len(payload.description) > 100:
        has_markdown = any(signal in payload.description for signal in ("##", "**", "\n\n", "- ", "1. "))
        if not has_markdown:
            logger.warning(
                "description ohne Markdown-Signale (agent=%s, task=%s, len=%d)",
                agent.id, payload.title, len(payload.description),
            )

    task = Task(board_id=board_id, assigned_agent_id=effective_assignee, **task_data)
    # dispatch_intent: agent-created tasks are always subtasks
    task.dispatch_intent = "subtask"
    # owner_agent_id: the creating agent is the owner (immutable, never changes)
    task.owner_agent_id = agent.id

    # callback_agent_id: explicit or auto-set
    # An explicit value from the payload takes precedence
    if payload.callback_agent_id is not None:
        task.callback_agent_id = payload.callback_agent_id
    elif not agent.is_board_lead:
        # Non-Board-Lead creates a task → set callback to Board Lead.
        # Phase 30: gateway_agent_id filter dropped — Board Lead lookup is
        # purely by board + role flag now.
        board_lead = (await session.exec(
            select(Agent).where(
                Agent.board_id == board_id,
                Agent.is_board_lead == True,  # noqa: E712
            )
        )).first()
        if board_lead:
            task.callback_agent_id = board_lead.id
    # Board Lead creates a task → callback_agent_id stays null. This relies
    # on the owner-based fallback inside _notify_lead_on_completion
    # (owner_agent_id → Board Lead), but that function only runs on the
    # review-approve path (execute_review_decision / system_finalize_task_done)
    # plus, since #312, a direct in_progress→done PATCH when callback_agent_id
    # is explicitly set. A Board Lead's own task with no explicit callback on
    # a trust-by-default board (require_review_before_done=False) still
    # bypasses both — the owner-fallback stays unreached there. Not fixed
    # here; #312 only closes the explicit-callback gap.

    # Pre-dispatch gating: close the agent bypass
    # Executable work items → forced "planning", otherwise no gating (null).
    # Executable = assigned to someone else AND (subtask OR creator is not board lead).
    # The second condition (ADR-062) closes the dispatch_to_agent bypass: a
    # non-board-lead (Jarvis) could otherwise hang a parentless root task on a
    # worker and dispatch it without risk/autonomy assessment.
    from app.config import settings as _settings
    if _settings.enable_dispatch_gating:
        from app.services.dispatch_gating import is_executable_work_item
        if is_executable_work_item(
            has_parent=task.parent_task_id is not None,
            assigned_agent_id=task.assigned_agent_id,
            creator_agent_id=agent.id,
            creator_is_board_lead=bool(agent.is_board_lead),
        ):
            task.dispatch_phase = "planning"
        else:
            task.dispatch_phase = None

    session.add(task)
    await session.commit()
    await session.refresh(task)

    # Create dependencies
    if payload.depends_on:
        for dep_id in payload.depends_on:
            session.add(TaskDependency(task_id=task.id, depends_on_task_id=dep_id))
        await session.commit()

    agent.last_task_activity_at = utcnow()
    session.add(agent)
    await session.commit()

    await emit_event(
        session, "task.created", f"Agent {agent.name} created task: {task.title}",
        board_id=board_id, task_id=task.id, agent_id=agent.id,
    )

    # ── Delegation Contract Warnings als Activity Events ────
    for warning in warnings:
        await emit_event(
            session, "delegation.warning", warning,
            severity="warning",
            board_id=board_id, task_id=task.id, agent_id=agent.id,
        )

    # Pre-dispatch gating: auto-promote immediately if possible, otherwise wait for the watchdog
    _skip_dispatch = False
    if _settings.enable_dispatch_gating and task.dispatch_phase == "planning":
        from app.services.dispatch_gating import (
            evaluate_promote_decision, promote_task_to_ready, AUTO_PROMOTE, HIGH_RISK_TAGS,
        )
        try:
            # Tasks delegated by the board lead: set autonomy_level inline (as the watchdog does)
            if task.owner_agent_id and not task.autonomy_level:
                _owner = await session.get(Agent, task.owner_agent_id)
                # Phase 30: gateway_agent_id slug-match dropped (was a legacy
                # planner detection path). Name-substring match covers it.
                _is_authorized = _owner and (
                    _owner.is_board_lead
                    or "planner" in (_owner.name or "").lower()
                )
                if _is_authorized:
                    _tags: set[str] = set()
                    _tags_raw = getattr(task, "tags", None)
                    if isinstance(_tags_raw, list):
                        for _t in _tags_raw:
                            if isinstance(_t, str):
                                _tags.add(_t.lower())
                            elif isinstance(_t, dict) and "name" in _t:
                                _tags.add(_t["name"].lower())
                    if not (_tags & HIGH_RISK_TAGS) and not getattr(task, "requires_auth", False):
                        task.autonomy_level = "execute_low_risk"
                        session.add(task)
                        await session.commit()
                        await session.refresh(task)

            # Load parent for context inheritance (like the watchdog)
            _parent_for_promote = None
            if task.parent_task_id:
                _parent_for_promote = await session.get(Task, task.parent_task_id)

            decision, _promote_reason = evaluate_promote_decision(task, parent_task=_parent_for_promote)
            if decision == AUTO_PROMOTE:
                task = await promote_task_to_ready(task, session)
                await session.refresh(task)
                logger.info(
                    "Inline auto-promote: '%s' → ready (%s)", task.title[:50], _promote_reason
                )
                # Dispatch continues normally below
            else:
                _skip_dispatch = True
                dispatch_info = {"status": "planning", "reason": _promote_reason}
        except Exception as _promote_err:
            logger.warning("Inline auto-promote failed for '%s': %s", task.title, _promote_err)
            _skip_dispatch = True
            dispatch_info = {"status": "planning", "reason": "dispatch_gating_active"}

    # Operational Controls Guard
    from app.services.operations import check_dispatch_allowed

    # Dependency gate — task stays inbox if predecessors aren't 'done'.
    # The direct-dispatch path below (CLI-Bridge + Gateway) would otherwise
    # bypass the dependencies_met() check that auto_dispatch/watchdog/task_lifecycle
    # have. Recovery is automatic: when a predecessor goes status=done,
    # the same router (further down, ~line 2504) scans the dependents and
    # dispatches them afterward.
    if not _skip_dispatch:
        from app.services.dispatch import dependencies_met
        if not await dependencies_met(session, task):
            _skip_dispatch = True
            dispatch_info = {
                "status": "waiting_for_deps",
                "reason": "dependencies not done",
            }
            logger.info(
                "Task '%s' not dispatched — waiting on dependencies",
                task.title[:60],
            )

    # Explicit assignment to another agent → check if busy, then dispatch or queue
    if not _skip_dispatch:
        dispatch_info = None
    target_agent = None
    if _skip_dispatch:
        pass  # dispatch_info already set above
    elif payload.assigned_agent_id and payload.assigned_agent_id != agent.id:
        target_agent = await session.get(Agent, payload.assigned_agent_id)

        if target_agent:
            # Guard: may this agent be dispatched to? (applies to all runtimes)
            allowed, reason = await check_dispatch_allowed(task, target_agent, session)
            if not allowed:
                logger.info("Agent-subtask dispatch blocked: '%s' — %s", task.title, reason)
                dispatch_info = {"status": "blocked", "reason": reason}
                target_agent = None  # Skip dispatch below

        _target_runtime = getattr(target_agent, "agent_runtime", "openclaw") if target_agent else None

        if target_agent and _target_runtime == "cli-bridge":
            # ── CLI-Bridge: dispatch directly, no OpenClaw detour ──
            import uuid as _uuid
            from app.services.dispatch import _build_dispatch_message
            from app.services.cli_bridge_runner import dispatch_to_cli_bridge
            from app.services.dispatch_attempt_audit import set_dispatch_attempt_id
            try:
                await set_dispatch_attempt_id(
                    session, task, str(_uuid.uuid4()),
                    caller="agent_subtask_create",
                    reason="new_subtask_direct_dispatch",
                )
                message = await _build_dispatch_message(task, target_agent, session)
                started = await dispatch_to_cli_bridge(target_agent, task, message, session)
                if started:
                    task.dispatched_at = utcnow()
                    task.updated_at = utcnow()
                    target_agent.run_state = "running"
                    session.add(task)
                    session.add(target_agent)
                    await session.commit()
                    dispatch_info = {"status": "dispatched", "target_agent": target_agent.name}
                    logger.info("CLI bridge direct dispatch: '%s' -> %s", task.title, target_agent.name)
                else:
                    dispatch_info = {"status": "not_dispatched", "reason": "cli_bridge_failed", "target_agent": target_agent.name}
            except Exception as e:
                logger.warning("CLI bridge dispatch failed for '%s': %s", task.title, e)
                dispatch_info = {"status": "not_dispatched", "reason": "cli_bridge_error", "target_agent": target_agent.name}
        elif target_agent:
            # Not a provisioning problem — the agent can be fully provisioned
            # and running. This branch just means "not cli-bridge", so this
            # inline dispatch skips it; the watchdog sweep dispatches it
            # through its own runtime shortly after (#312: the old
            # "agent_not_provisioned" label sent debugging in the wrong
            # direction for a live case where the agent was provisioned and
            # dispatched seconds later).
            dispatch_info = {"status": "not_dispatched", "reason": "runtime_not_inline_dispatchable", "target_agent": target_agent.name}
        else:
            dispatch_info = {"status": "not_dispatched", "reason": "agent_not_found"}

    # Board Lead implicit ACK: creating a subtask = confirming the parent task
    if payload.parent_task_id:
        parent = await session.get(Task, payload.parent_task_id)
        if (parent and parent.status == "inbox"
                and parent.run_control is None
                # C2 (PR #533 Nacharbeit): a held parent (mc hold, e.g. the
                # Board Lead holding its own root task) must stay held —
                # spawning a subtask under it must not silently start it
                # via this side door. `mc release` is the only way out.
                and parent.assigned_agent_id == agent.id):
            parent, _ = await lock_and_set(session, parent.id, "in_progress", actor=agent.name)
            # F2 fix (Plan 26-03): first-set-wins on started_at.
            if parent.started_at is None:
                parent.started_at = utcnow()
            parent.ack_at = utcnow()
            parent.updated_at = utcnow()
            session.add(parent)
            await session.commit()
            logger.info("Implicit ACK: parent task '%s' by %s (subtask created)", parent.title, agent.name)

    # Enrich the response with dispatch feedback
    result = agent_task_view(task)
    result["assigned_agent_name"] = target_agent.name if target_agent else None
    if dispatch_info:
        result["dispatch"] = dispatch_info
    return result


# ─────────────────────────────────────────────────────────────────────
# C2: Board Lead queue control — hold / release / reassign
#
# Distinct from run/stop-resume (operations.py, user/admin-role only,
# requires an ACTIVE run) and distinct from the blocker-approval flow
# (approvals.py, resets status to inbox but never touches run_control).
# Hold uses the pre-existing Task.run_control="manual_hold" value, which
# is already wired into check_dispatch_allowed() and 10+ other dispatch
# guards — an answered blocker escalation only flips status back to
# inbox, it never clears run_control, so a hold survives it (see the
# run_control filter added to the /me/poll inbox-candidates query above).
# ─────────────────────────────────────────────────────────────────────


class TaskHoldRequest(BaseModel):
    reason: str


class TaskReassignRequest(BaseModel):
    to: str  # agent name (case-insensitive) or UUID, resolved server-side


def _require_board_lead(agent: Agent, board_id: uuid.UUID) -> None:
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")
    if not agent.is_board_lead:
        raise HTTPException(
            status_code=403,
            detail="Only board leads may steer the queue (hold/release/reassign)",
        )


async def _load_task_or_404(session: AsyncSession, board_id: uuid.UUID, task_id: uuid.UUID) -> Task:
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


@router.post("/boards/{board_id}/tasks/{task_id}/hold")
async def agent_hold_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: TaskHoldRequest,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_MANAGE)),
):
    """Hold a not-yet-dispatched card so the dispatcher/poll skip it.

    Only cards still sitting in `inbox` can be held — an active run is out
    of scope here (that's Stop/Resume, admin-only, operations.py).
    """
    _require_board_lead(agent, board_id)
    task = await _load_task_or_404(session, board_id, task_id)

    if task.status != "inbox":
        raise HTTPException(
            status_code=409,
            detail=f"Only cards not yet dispatched (status=inbox) can be held, "
                   f"current status: {task.status}",
        )
    if task.run_control == "stopped":
        raise HTTPException(
            status_code=409,
            detail="Task is admin-stopped (run_control=stopped) — resume goes via /stop /resume, not mc hold",
        )
    if not payload.reason or not payload.reason.strip():
        raise HTTPException(status_code=422, detail="reason is required and must not be empty")

    task.run_control = "manual_hold"
    task.hold_reason = payload.reason.strip()
    task.updated_at = utcnow()
    session.add(task)
    await emit_event(
        session, "task.held",
        f"{agent.name} haelt Task '{task.title}' an: {payload.reason.strip()}",
        board_id=board_id, task_id=task.id, agent_id=agent.id,
        detail={"reason": payload.reason.strip(), "held_by": agent.name},
    )
    await session.commit()
    await session.refresh(task)
    return agent_task_view(task)


@router.post("/boards/{board_id}/tasks/{task_id}/release")
async def agent_release_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_MANAGE)),
):
    """Release a card previously held via `mc hold`. Idempotent-safe: only
    clears a hold this mechanism owns, never an admin `stopped` run."""
    _require_board_lead(agent, board_id)
    task = await _load_task_or_404(session, board_id, task_id)

    if task.run_control != "manual_hold":
        raise HTTPException(
            status_code=409,
            detail=f"Task is not on hold (run_control={task.run_control})",
        )

    task.run_control = None
    task.hold_reason = None
    task.updated_at = utcnow()
    session.add(task)
    await emit_event(
        session, "task.released",
        f"{agent.name} gibt Task '{task.title}' wieder frei",
        board_id=board_id, task_id=task.id, agent_id=agent.id,
        detail={"released_by": agent.name},
    )
    await session.commit()
    await session.refresh(task)

    # Trigger re-dispatch immediately — analogous to the blocker-approval
    # unblock path (approvals.py) so a released card doesn't just sit in
    # inbox until the next unrelated dispatch trigger fires.
    from app.utils import create_tracked_task
    from app.services.dispatch import auto_dispatch_task
    create_tracked_task(auto_dispatch_task(str(task.id), str(task.board_id)))

    return agent_task_view(task)


@router.post("/boards/{board_id}/tasks/{task_id}/reassign")
async def agent_reassign_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: TaskReassignRequest,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_MANAGE)),
):
    """Hand a card (any status except done/failed) to another agent on the
    same board. Server-side only: resolves the target, sets
    assigned_agent_id, rotates dispatch_attempt_id and writes the
    TaskAttemptAudit row — the caller never needs to know or supply an
    attempt id (that's the whole point over raw PATCH assigned_agent_id,
    which additionally isn't even in the AgentTaskUpdate schema)."""
    _require_board_lead(agent, board_id)
    task = await _load_task_or_404(session, board_id, task_id)

    if task.status in ("done", "failed"):
        raise HTTPException(
            status_code=409,
            detail=f"Task is already closed (status={task.status}) — no reassign possible",
        )

    target: Agent | None = None
    try:
        target_uuid = uuid.UUID(payload.to)
    except ValueError:
        target_uuid = None
    if target_uuid is not None:
        candidate = await session.get(Agent, target_uuid)
        if candidate and candidate.board_id == board_id:
            target = candidate
    else:
        # C2 (PR #533 Nacharbeit, Warning 3): this is meant to be an exact,
        # case-insensitive name match, not a substring search — ilike()
        # against a raw, unescaped payload.to treats '%' and '_' as SQL
        # wildcards. `--to "%"` matched the first agent row on the board.
        # func.lower() equality has no wildcard semantics, so it needs no
        # escaping at all.
        from sqlalchemy import func as _sa_func
        result = await session.exec(
            select(Agent)
            .where(Agent.board_id == board_id)
            .where(_sa_func.lower(Agent.name) == payload.to.strip().lower())
        )
        target = result.first()

    if target is None:
        raise HTTPException(status_code=404, detail=f"Target agent '{payload.to}' not found on this board")

    old_agent_id = task.assigned_agent_id
    old_agent_name = None
    if old_agent_id is not None:
        old_agent = await session.get(Agent, old_agent_id)
        old_agent_name = old_agent.name if old_agent else str(old_agent_id)
        # C2 (PR #533 Nacharbeit, Warning 2): the old agent's active-task
        # lock must follow the card away. Left dangling, dispatch.py's Guard
        # 1 (`best_agent.current_task_id`) keeps queuing every future push
        # for the old agent behind a task it no longer owns — silently, with
        # no error and no expiry, since nothing else ever clears that field.
        if old_agent is not None and old_agent.current_task_id == task.id:
            old_agent.current_task_id = None
            session.add(old_agent)

    task.assigned_agent_id = target.id
    task.dispatched_at = None
    task.ack_at = None
    task.updated_at = utcnow()
    session.add(task)

    from app.services.dispatch_attempt_audit import set_dispatch_attempt_id
    await set_dispatch_attempt_id(
        session, task, str(uuid.uuid4()),
        caller="board_lead_reassign",
        reason=f"reassigned_by_{agent.name}_from_{old_agent_name}_to_{target.name}",
    )

    await emit_event(
        session, "task.reassigned",
        f"{agent.name} haengt Task '{task.title}' von {old_agent_name or 'niemand'} auf {target.name} um",
        board_id=board_id, task_id=task.id, agent_id=agent.id,
        detail={"from_agent": old_agent_name, "to_agent": target.name, "reassigned_by": agent.name},
    )
    await session.commit()
    await session.refresh(task)

    # Prepare the new assignee's workspace — mirrors every other assignment
    # path that dispatches via auto_dispatch_task (first dispatch,
    # handle_review_handoff, handle_test_handoff, handle_review_rejection).
    # Without this, task.workspace_path keeps pointing at (or stays None
    # from) the OLD agent's layout, and the receiving agent's ACP guard
    # (_require_prepared_acp_workspace, docker/omp-bridge/bridge.py) refuses
    # the turn — Incident 2026-09-13, Host-Agent -> Container-Agent
    # reassign. PR #568 review (B1): "no-ops for agents without
    # workspace_path" is NOT the same as "no-ops for host agents" — Hermes
    # (a host agent) HAS one (alembic 0095) and gets a real Phase-C
    # workspace here too. The actual no-op condition is
    # _needs_non_code_workspace(): task.workspace_path already unset-and-
    # nothing-to-build-from, or already scoped under the TARGET agent's own
    # tree (e.g. a same-agent no-op reassign) — not "is this a host agent".
    from app.services.task_context_builder import prepare_agent_workspace_for_task
    if not await prepare_agent_workspace_for_task(task, target, session):
        # Blocked: task_context_builder already posted a blocker comment,
        # set status=blocked and unassigned the task — reflect that back.
        await session.refresh(task)
        return agent_task_view(task)

    await session.refresh(task)
    return agent_task_view(task)


@router.patch("/boards/{board_id}/tasks/{task_id}")
async def agent_update_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: AgentTaskUpdate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_WRITE)),
):
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    # ── Chat-Session Guard (round-1 user test t1, MUST-1) ─────────
    # ack / finish / patch of the agent's OWN task belong to its run session;
    # a chat turn that tries it would run the task a second time.
    from app.services.chat_session_guard import refuse_chat_task_write
    _status = getattr(payload, "status", None)
    await refuse_chat_task_write(
        session, request, agent, task, f"status {_status}" if _status else "update",
    )

    # ── Run-Control Guard ──────────────────────────────────────────
    # Stopped/held tasks no longer accept agent updates.
    # In-flight Claude calls may still arrive after sessions.reset().
    if task.run_control in ("stopped", "manual_hold"):
        logger.warning(
            "Late update rejected: Agent %s tried PATCH on stopped task '%s' "
            "(run_control=%s, attempted status=%s)",
            agent.name, task.title, task.run_control,
            payload.status if hasattr(payload, "status") else "n/a",
        )
        await emit_event(
            session, "task.late_update_rejected",
            f"Agent {agent.name} Update auf gestoppten Task '{task.title}' abgelehnt",
            severity="warning",
            board_id=board_id, task_id=task.id, agent_id=agent.id,
            # mode="json": AgentTaskUpdate carries uuid.UUID fields (project_id,
            # assigned_agent_id, blocked_by_task_id). emit_event writes this dict
            # into a JSON column and publishes it to Redis, and both serialize with
            # a plain json.dumps — a raw UUID object raises TypeError there, which
            # turns this deliberate 409 into a 500 (reproduced live 2026-09-13).
            detail={
                "run_control": task.run_control,
                "attempted": payload.model_dump(exclude_none=True, mode="json"),
            },
        )
        raise HTTPException(
            status_code=409,
            detail=f"Task run_control={task.run_control} — Updates nicht erlaubt"
        )

    # ── Dispatch Attempt Guard ────────────────────────────────────
    # Protects against stale updates from old runs after stop/requeue.
    # Phase A: warn only. Phase B (ENFORCE_DISPATCH_ATTEMPT_ID=true): hard 409.
    #
    # Two error classes are distinguished:
    # 1. Header missing entirely (received=None) → "missing_dispatch_attempt_id"
    # 2. Header with an old value (received != expected) → "stale_dispatch_attempt_id"
    # The agent needs this distinction to react correctly.
    _req_attempt_id = request.headers.get("X-Dispatch-Attempt-Id")
    if task.dispatch_attempt_id and _req_attempt_id != task.dispatch_attempt_id:
        from app.config import settings as _settings
        _header_missing = _req_attempt_id is None
        _detail = {
            "expected": task.dispatch_attempt_id,
            "received": _req_attempt_id,
            "reason": "missing_header" if _header_missing else "stale_value",
            # mode="json" — see the run_control branch above: the UUID fields of
            # AgentTaskUpdate must reach emit_event as strings. This one dict
            # feeds all three guard branches (stale_value 409, Phase A warning,
            # and a missing_header event should that ever be re-enabled).
            "attempted": payload.model_dump(exclude_none=True, mode="json"),
        }

        if _header_missing:
            _error_detail = (
                f"Fehlender X-Dispatch-Attempt-Id Header. Nutze fuer Status-Aenderungen "
                f"die mc-CLI (`mc ack` / `mc review` / `mc done` / `mc blocked` / `mc failed`) "
                f"oder `mc comment` — die setzt den Header automatisch aus /tmp/mc-context.env. "
                f"Wenn du wirklich raw curl brauchst, sende '-H \"X-Dispatch-Attempt-Id: "
                f"{task.dispatch_attempt_id}\"' mit."
            )
            _event_type = "task.missing_dispatch_attempt_id"
            _event_msg = f"{agent.name}: X-Dispatch-Attempt-Id Header fehlt bei Update auf '{task.title}'"
            _log_msg = "Missing header REJECTED: Agent %s sent no X-Dispatch-Attempt-Id, expected=%s for task '%s'"
            _log_args = (agent.name, task.dispatch_attempt_id, task.title)
        else:
            _error_detail = (
                f"Stale dispatch_attempt_id — your run is outdated. "
                f"Expected: {task.dispatch_attempt_id}, sent: {_req_attempt_id}. "
                f"The task was dispatched again — your update comes from an old run."
            )
            _event_type = "task.stale_update_rejected"
            _event_msg = f"Stale Update von {agent.name} auf '{task.title}' abgelehnt (falsche dispatch_attempt_id)"
            _log_msg = "Stale update REJECTED: Agent %s sent attempt_id=%s, expected=%s for task '%s'"
            _log_args = (agent.name, _req_attempt_id, task.dispatch_attempt_id, task.title)

        if _settings.enforce_dispatch_attempt_id:
            logger.warning(_log_msg, *_log_args)
            # Differentiated event emission (2026-05-18):
            # - missing_header = Agent-Briefing/Tool-Wahl-Problem (z.B. raw curl
            #   instead of `mc done`). The 409 HTTP response nudges the agent
            #   toward the fix and produces the self-recovery we see in the
            #   logs. Discord noise on every dispatch has zero added value.
            #   Just log.warning, no emit_event.
            # - stale_value = a REAL run conflict (an old run writes after
            #   Stop/Requeue). Stays an event with severity=warning, because it
            #   reveals broken run lifecycles.
            if not _header_missing:
                await emit_event(
                    session, _event_type, _event_msg,
                    severity="warning",
                    board_id=board_id, task_id=task.id, agent_id=agent.id,
                    detail=_detail,
                )
            raise HTTPException(status_code=409, detail=_error_detail)
        elif _req_attempt_id is not None:
            # Header sent but wrong → always warn (also in phase A)
            logger.warning(_log_msg, *_log_args)
            await emit_event(
                session, "task.stale_update_warning",
                f"Stale Update von {agent.name} auf '{task.title}' (falsche dispatch_attempt_id, Phase A: durchgelassen)",
                severity="info",
                board_id=board_id, task_id=task.id, agent_id=agent.id,
                detail=_detail,
            )

    # Reviewer detection (defined earlier for use by later guards)
    is_reviewer = False
    if agent.role:
        from app.scopes import AgentRole
        try:
            is_reviewer = AgentRole(agent.role) == AgentRole.REVIEWER
        except ValueError:
            pass
    elif agent.name and ("rex" in agent.name.lower() or "review" in agent.name.lower()):
        is_reviewer = True

    # Ownership check: agent may only change its own tasks (with exceptions)
    if task.assigned_agent_id != agent.id:
        is_lead = agent.is_board_lead
        allowed = is_lead or (is_reviewer and task.status == "review")
        if not allowed:
            raise HTTPException(
                status_code=403,
                detail="An agent may only change its own tasks",
            )

    updates = payload.model_dump(exclude_none=True)

    # Re-fetch under lock_task() before reading old_status / validating: task
    # was loaded above only for the ownership/run-control/dispatch-attempt
    # guards, and a concurrent writer (e.g. the watchdog, another PATCH) may
    # have committed a status change since. Without this, old_status and
    # _enforce_board_rules_agent() below validate against a stale
    # identity-map copy (PR #478 review, B1/B2) — same bug, this endpoint's
    # write path (the one behind `mc ack`/`mc review`/`mc done`/`mc finish`).
    # Does not cover the whole request: see task_state.py's module docstring
    # for the intermediate-commit caveat (blocker-approval resolution,
    # report-back auto-draft, and — further down in this function — the
    # reassignment block's own commit via clear_dispatch_attempt_id(), which
    # releases Postgres's FOR UPDATE at COMMIT just like the others).
    #
    # Must run BEFORE the reassignment block below: `_old_assigned` there
    # (:1721) reads `task.assigned_agent_id` off this same object, and that
    # read drives the "did the assignee actually change?" branch. Read from
    # the pre-lock identity-map copy instead of the freshly-locked row, it
    # can be stale because the DB row has simply moved since `task` was
    # loaded:
    #   DB=B, this object still says A, PATCH targets B: B != A (stale) ->
    #     full dispatch-cycle reset applied to a task already delivered to
    #     B — kills that running dispatch
    #   DB=B, this object still says A, PATCH targets A: A == A (stale) ->
    #     treated as a no-op, updates.pop()s the field -> silent 200 with no
    #     effect, the bug class #482 closed
    if "status" in updates:
        from app.services.task_state import lock_task
        locked_task = await lock_task(session, task_id)
        if locked_task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        task = locked_task

    old_status = task.status

    # W2 (Rex' review of #570): snapshot the assigned agent's active-task
    # lock BEFORE update_agent_active_task's unconditional repoint further
    # down in this function runs. By the time the unblock-notify block
    # executes, current_task_id already reads task.id regardless of what it
    # held before — that repoint is exactly what
    # redispatch_unblocked_task's B-3 fix and requeue_unblocked_task's own
    # comment describe having to UNDO for their branches. Reading it fresh
    # at notify time would make a released lock (W2, Sonde P-B) and a
    # genuinely live paused session (P4) indistinguishable. See
    # task_lifecycle.apply_unblock_notify_reset's docstring.
    _assigned_agent_lock_before_transition: uuid.UUID | None = None
    if task.assigned_agent_id:
        _pre_transition_assignee = await session.get(Agent, task.assigned_agent_id)
        if _pre_transition_assignee is not None:
            _assigned_agent_lock_before_transition = _pre_transition_assignee.current_task_id

    # ── Reassignment (assigned_agent_id) — permission + application ──
    # Bug 2026-09-09: the field used to be silently discarded by the schema
    # (200 without effect). Now: only Board Leads may reassign — a worker
    # reassigning foreign/own tasks around the operator is not a thing the
    # dispatch model wants (mirrors the ownership philosophy above; the
    # Board-Lead endpoint routers/tasks.py:TaskUpdate has no extra guard
    # because user auth is already the operator).
    # Set below when this PATCH actually moves assigned_agent_id to a new,
    # non-None agent — used at the end of the function to prepare that
    # agent's workspace (same gap/fix as the dedicated reassign endpoint
    # above; see the comment there for the incident this closes).
    _reassign_target_agent: Agent | None = None
    if "assigned_agent_id" in updates:
        if not agent.is_board_lead:
            raise HTTPException(
                status_code=403,
                detail=(
                    "Only board leads may change assigned_agent_id. "
                    "Ask the operator / board lead."
                ),
            )
        _new_assignee = updates["assigned_agent_id"]
        if _new_assignee is not None:
            _assignee = await session.get(Agent, _new_assignee)
            if _assignee is None or _assignee.board_id != board_id:
                raise HTTPException(
                    status_code=422,
                    detail="assigned_agent_id: agent does not exist or does not belong to this board.",
                )
        _old_assigned = task.assigned_agent_id
        if _new_assignee != _old_assigned:
            # Same reset semantics as the Board-Lead PATCH (routers/tasks.py):
            # new agent = new dispatch cycle.
            task.dispatched_at = None
            task.ack_at = None
            task.dispatch_intent = "manual_redispatch"
            from app.services.task_lifecycle import clear_spawn_tracking
            clear_spawn_tracking(task)
            from app.services.dispatch_attempt_audit import clear_dispatch_attempt_id
            await clear_dispatch_attempt_id(
                session, task,
                caller="agent_patch_reassign", reason="manual_reassign",
            )
            task.assigned_agent_id = _new_assignee
            updates.pop("assigned_agent_id", None)  # applied; skip generic setattr
            if _new_assignee is not None:
                _reassign_target_agent = _assignee
            await emit_event(
                session, "task.reassigned",
                f"Task '{task.title}' neu zugewiesen durch Lead {agent.name}",
                severity="info",
                board_id=board_id, task_id=task.id, agent_id=agent.id,
                detail={"old_agent_id": str(_old_assigned) if _old_assigned else None,
                        "new_agent_id": str(_new_assignee) if _new_assignee else None},
            )
        else:
            # Same value — nothing to reset, but still skip generic setattr so
            # the dispatched-cycle fields above are not bypassed for a no-op.
            updates.pop("assigned_agent_id", None)

    # ── Parent (re)attachment (parent_task_id) — permission + cycle guard ──
    # Task f8c9cdb9 (2026-09-16): the route could not attach a parent at all —
    # `PATCH {"parent_task_id": ...}` answered 422 extra_forbidden because the
    # field was missing from AgentTaskUpdate. Now declared, and this block is
    # the guard set: same shape as agent_delegate_task's explicit-`--parent`
    # branch, plus the cycle check that route gets for free (it creates a NEW
    # card, so a cycle is impossible there — here it very much is not).
    #
    # Validation happens here (fail fast, before the review/report-back guards
    # below); APPLICATION is left to the generic setattr loop at the end of the
    # function so the field lands in the same commit as everything else. Doing
    # it here would need its own commit (as the reassignment block above does
    # via clear_dispatch_attempt_id) and would leave a parent attached even if
    # a later guard in this function rejects the request.
    #
    # `updates` comes from model_dump(exclude_none=True), so an explicit
    # `{"parent_task_id": null}` never reaches it — model_fields_set is what
    # tells the two apart. Without that, a detach request would be the exact
    # silent-200-no-op class this field's sibling bugs were about, so null is
    # re-injected here to mean "make it a root card again".
    if "parent_task_id" in payload.model_fields_set and "parent_task_id" not in updates:
        updates["parent_task_id"] = None

    _new_parent_id = updates.get("parent_task_id")
    if "parent_task_id" in updates and _new_parent_id is not None:
        if _new_parent_id == task.id:
            raise HTTPException(
                status_code=409,
                detail=f"parent_task_id: task {task.id} cannot be its own parent.",
            )
        _new_parent = await session.get(Task, _new_parent_id)
        if _new_parent is None:
            raise HTTPException(
                status_code=404,
                detail=f"parent_task_id: parent task {_new_parent_id} does not exist.",
            )
        if _new_parent.board_id != board_id:
            raise HTTPException(
                status_code=403,
                detail="parent_task_id: parent task does not belong to this board.",
            )
        if _new_parent.status in ("done", "archived", "failed"):
            raise HTTPException(
                status_code=409,
                detail=(
                    f"parent_task_id: parent task {_new_parent.id} has status "
                    f"'{_new_parent.status}' — a closed card cannot take "
                    f"new children any more."
                ),
            )
        # Only a Board Lead may graft onto an arbitrary card; everyone else
        # only onto a card they are themselves assigned to (parity with
        # agent_delegate_task's B3 check).
        if not agent.is_board_lead and _new_parent.assigned_agent_id != agent.id:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"parent_task_id: parent task {_new_parent.id} is not your "
                    f"own work (assigned_agent_id does not match you). "
                    f"Only board leads may set any card as "
                    f"parent."
                ),
            )
        # Ancestor-cycle guard: walk the proposed parent's chain upward and
        # refuse if this task is anywhere in it.
        #
        # NO depth bound (task b410d705). A `_depth < 64` cap used to sit here;
        # it made the check unsound rather than safe: a chain deeper than the
        # cap was walked only partially, the loop fell through, and the attach
        # was WRITTEN — the exact corruption this guard exists to prevent (a
        # 70-link chain returned 200 and stored the cycle). Depth is also the
        # wrong axis: `_seen` already bounds the walk at the number of
        # DISTINCT tasks above the parent, because every node has exactly one
        # parent pointer and a revisit can only mean the chain loops. So the
        # loop below always terminates on its own — the set is the bound, and
        # it is the tight one (a chain that is genuinely 10^4 deep is walked
        # in full, a cycle is caught at the first repeat).
        #
        # A revisit therefore means the DATA is already damaged. That is not a
        # "stop walking and carry on" case: the write would graft this task
        # onto a loop every other hierarchy walk in the codebase assumes
        # cannot exist. Refuse, and say what to do about it.
        _seen: set[uuid.UUID] = {_new_parent.id}
        _cursor_id = _new_parent.parent_task_id
        while _cursor_id is not None:
            if _cursor_id == task.id:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"parent_task_id: task {task.id} is already an ancestor of "
                        f"{_new_parent.id} — this parent would create a cycle."
                    ),
                )
            if _cursor_id in _seen:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"parent_task_id: the parent chain of {_new_parent.id} "
                        f"already contains a cycle — task {_cursor_id} appears "
                        f"in it twice. This data must be repaired first "
                        f"(clear parent_task_id of the card involved, "
                        f"e.g. via PATCH {{\"parent_task_id\": null}}); until then "
                        f"no new link can be set."
                    ),
                )
            _seen.add(_cursor_id)
            _cursor = await session.get(Task, _cursor_id)
            if _cursor is None:
                break
            _cursor_id = _cursor.parent_task_id

    # ── Review safeguard: detect contradiction ──────────────────────────
    # If the reviewer sets "in_progress" but its last comment says "Approved"
    # → automatically correct to "done" (GLM-5 confuses the status values)
    if (
        old_status == "review"
        and updates.get("status") == "in_progress"
        and agent.role
    ):
        from app.scopes import AgentRole
        try:
            is_reviewer = AgentRole(agent.role) == AgentRole.REVIEWER
        except ValueError:
            is_reviewer = False

        if is_reviewer:
            # The review run's own verdict text: a chat reply ("not approved
            # yet") must not flip a rework into done (round-5 r1 N5).
            recent_cmt = (await session.exec(
                select(TaskComment)
                .where(
                    TaskComment.task_id == task.id,
                    TaskComment.author_agent_id == agent.id,
                    activity_comment_filter(),
                )
                .order_by(TaskComment.created_at.desc())
                .limit(1)
            )).first()
            if recent_cmt:
                content_lower = recent_cmt.content.lower()
                approval_signals = ["approved", "bestanden", "approve", "lgtm"]
                if any(signal in content_lower for signal in approval_signals):
                    logger.warning(
                        "Review safeguard: %s wrote '%s' but set in_progress — correcting to done",
                        agent.name, recent_cmt.content[:80],
                    )
                    updates["status"] = "done"

    # ── M3 (Fix 2, W2-A): self-approve guard on the generic PATCH path ──
    # execute_review_decision() (POST .../tasks/{id}/review) blocks/escalates
    # an agent approving its own implementation work (self-review). This
    # generic PATCH endpoint's "review_decision=approved" fallback below used
    # to bypass that guard entirely — any agent that owns the task (which,
    # per the ownership check above, includes the assignee that did the
    # work) could PATCH status=done and self-approve. Route it through the
    # SAME worker-id check execute_review_decision uses so the guard can't
    # be dodged by using PATCH instead of the dedicated review endpoint.
    # Board leads are exempt (parity with execute_review_decision's
    # escalation target — a board lead approving is the escalation itself).
    if (
        "status" in updates
        and old_status == "review"
        and updates["status"] == "done"
        and not agent.is_board_lead
    ):
        from app.services.task_lifecycle import get_review_worker_agent_ids
        _worker_agent_ids = await get_review_worker_agent_ids(session, task)
        if agent.id in _worker_agent_ids:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"Self-review not allowed: agent '{agent.name}' worked on this "
                    f"task and may not self-approve its own task via PATCH to 'done'. "
                    f"Use the review flow — `mc approve` by another "
                    f"reviewer agent, or POST "
                    f"/api/v1/agent/boards/{board_id}/tasks/{task.id}/review."
                ),
            )

    # ── Fallback: automatically set review_decision on the old PATCH path ──
    # ONLY done → approved. NOT in_progress → changes_requested!
    # Reviewer ACK (review→in_progress) is the start of work, not a decision.
    # For changes_requested, the explicit POST /review endpoint must be used.
    #
    # No `task.review_decision is None` guard here (PR #535 Runde 3): a
    # `hold` decision leaves review_decision="hold" on a task that stays in
    # `review` (execute_review_decision, decision_map["hold"] = "hold"); a
    # subsequent PATCH review->done through this old path must still stamp
    # "approved" — otherwise the card lands on `done` with a stale `hold`
    # decision recorded against it.
    if "status" in updates and old_status == "review" and updates["status"] == "done":
        task.review_decision = "approved"
        task.review_decided_at = utcnow()

    # ── Consistency guard: review_decision ↔ last comment ──
    # If the reviewer sets status=done but the last comment contains "not ship-ready" → warn
    if "status" in updates and old_status == "review" and is_reviewer:
        recent_cmt = (await session.exec(
            select(TaskComment)
            .where(
                TaskComment.task_id == task.id,
                TaskComment.author_agent_id == agent.id,
                activity_comment_filter(),
            )
            .order_by(TaskComment.created_at.desc())
            .limit(1)
        )).first()
        if recent_cmt:
            cmt_lower = recent_cmt.content.lower()
            if updates["status"] == "done" and "not ship-ready" in cmt_lower:
                logger.warning(
                    "Review consistency: %s set done but the comment contains 'not ship-ready' — correcting to in_progress",
                    agent.name,
                )
                updates["status"] = "in_progress"
                task.review_decision = "changes_requested"
                task.review_decided_at = utcnow()

    # Check board rules before the status changes
    if "status" in updates:
        # ── Subtask auto-correction: review → done ─────────────────
        # Subtasks (with parent_task_id) should go straight to done.
        # If a worker sets "review" anyway (old SOUL/session), the
        # backend automatically corrects it to "done".
        if (updates["status"] == "review"
                and task.parent_task_id is not None
                and not agent.is_board_lead):
            updates["status"] = "done"
            logger.info(
                "Subtask auto-correct: review → done for '%s' (the worker should set done)",
                task.title[:40],
            )

        # ── skip_review auto-correct: review → done ────────────────
        # Automation tasks (e.g. scheduler jobs with skip_review=True) must
        # not enter the review gate at all. skip_review's done-gate in
        # work_context.py only PERMITS a direct done — it never stops a
        # developer-role agent from routing completion through `review`,
        # which then hands the task to a reviewer / the Board Lead (Boss).
        # That defeated the flag's purpose (live bug 2026-07-18: "X-Trends"
        # scheduled job, assigned to Grok, kept landing at Boss). Rewrite the
        # review transition to done so the whole done-path runs naturally.
        # human_review_required stays a HARD GATE — skip_review must never
        # route around the operator (mirrors work_context.py's done-gate ordering).
        elif (updates["status"] == "review"
                and getattr(task, "skip_review", False)
                and not getattr(task, "human_review_required", None)
                and not agent.is_board_lead):
            updates["status"] = "done"
            logger.info(
                "skip_review auto-correct: review → done for '%s' (automation, no reviewer)",
                task.title[:40],
            )

        # ── Registry-Repo PR gate (PRE-COMMIT, Task 27ab2ef9) ──────
        # A repo_id card transitioning to review WITHOUT pr_number used to
        # strand: the status was already committed here (developer's turn
        # over), and only the reviewer DISPATCH later hit
        # _setup_review_workspace_for_dispatch's _block() — status=blocked,
        # "Question for @Operator", human repair (3x in 2 days: 6f1afe01,
        # d9910cf3). Fail HERE with an honest 400 while the developer can
        # still fix it in the same turn: push + create the PR, then re-PATCH
        # with pr_number (mc review --pr N / mc patch --status review --pr N).
        #
        # Exemptions mirror the dispatch-time block exactly:
        # - no repo_id → project_id path; handle_review_pr_creation creates
        #   the PR in this very PATCH (pr_number exists by dispatch time).
        # - pr_number already on the card or in this PATCH → nothing to gate.
        # - human_review_required → no agent-reviewer dispatch, no review
        #   workspace prep, so nothing strands (human reviews via GitHub).
        if (
            updates["status"] == "review"
            and task.repo_id
            and task.pr_number is None
            and "pr_number" not in updates
            and not getattr(task, "human_review_required", None)
        ):
            raise HTTPException(
                status_code=400,
                detail=(
                    "Review transition without a PR number refused: on a "
                    "registry-repo card (task.repo_id set) the backend does "
                    "not create a PR automatically. Push + create the PR yourself "
                    "and repeat the transition with pr_number: "
                    "`mc review --pr <number>` or "
                    "`mc patch --status review --pr <number>` — otherwise the "
                    "card strands at reviewer dispatch without a PR to check out."
                ),
            )

        await _enforce_board_rules_agent(session, board_id, task, updates["status"], agent)

        # ── Blocker-approval guard (PRE-COMMIT) ─────────────────
        # Must come BEFORE setattr/commit, otherwise the DB state drifts
        # from the API response.
        # Applies to EVERY way out of `blocked` (in_progress AND inbox —
        # the inbox gap was a known gate bypass). Exception: the board lead
        # may unblock; its unblock supersedes the approval (lead-first
        # triage, fix A) — the operator sees the resolution as an event in
        # the feed instead of an open approval.
        if updates["status"] == "inbox" and task.status != "inbox":
            # Park / Requeue (`mc park`, 08.09.2026): back to inbox = reset the
            # dispatch cycle, exactly like the operator PATCH in tasks.py does.
            # Without this the task kept dispatched_at/ack_at and the bridge
            # never saw a fresh new_task; the worker's lock stayed set and the
            # queue drain (#454) never fired.
            task.dispatched_at = None
            task.ack_at = None
            task.started_at = None
            task.run_control = None
            from app.services.dispatch_attempt_audit import clear_dispatch_attempt_id
            await clear_dispatch_attempt_id(
                session, task, caller="agent_patch", reason="park_requeue",
            )
            if task.assigned_agent_id:
                _worker = await session.get(Agent, task.assigned_agent_id)
                if _worker is not None and _worker.current_task_id == task.id:
                    _worker.current_task_id = None
                    session.add(_worker)
        new_status_check = updates["status"]
        if task.status == "blocked" and new_status_check in ("in_progress", "inbox"):
            pending_approval = (await session.exec(
                select(Approval).where(
                    Approval.task_id == task.id,
                    Approval.action_type == "blocker_decision",
                    Approval.status == "pending",
                )
            )).first()
            if pending_approval:
                from app.services.blocker_triage import is_lead_agent
                if is_lead_agent(agent):
                    pending_approval.status = "superseded"
                    pending_approval.resolved_at = utcnow()
                    pending_approval.resolver_note = f"Vom Board-Lead {agent.name} geloest"
                    session.add(pending_approval)
                    await session.commit()
                    await emit_event(
                        session,
                        "blocker.lead_resolved",
                        f"Lead {agent.name} hat den Blocker bei \"{task.title}\" geloest",
                        board_id=board_id,
                        task_id=task.id,
                        agent_id=agent.id,
                        severity="info",
                        detail={"approval_id": str(pending_approval.id)},
                    )
                else:
                    raise HTTPException(
                        status_code=403,
                        detail=(
                            "Task has an open blocker approval. Only the board lead "
                            "or the operator can unblock it."
                        ),
                    )

    # Soft validation: warn when description contains no markdown signal
    _desc_update = updates.get("description")
    if _desc_update and len(_desc_update) > 100:
        has_markdown = any(signal in _desc_update for signal in ("##", "**", "\n\n", "- ", "1. "))
        if not has_markdown:
            logger.warning(
                "description ohne Markdown-Signale (agent=%s, task_id=%s, len=%d)",
                agent.id, task_id, len(_desc_update),
            )

    # ── Blocked-by-task-ID validation (approval bypass protection) ───────
    # Without this guard, any agent with tasks:write could set an arbitrary
    # UUID in blocked_by_task_id and thereby bypass the operator-approval path.
    # The reference is accepted only if:
    #   - the subtask exists
    #   - is on the same board
    #   - either parent_task_id == self.id (real hierarchy)
    #   - or callback_agent_id == agent.id (the agent delegated itself)
    if updates.get("blocked_by_task_id") is not None:
        _blocked_by = updates["blocked_by_task_id"]
        _sub = await session.get(Task, _blocked_by)
        if _sub is None:
            raise HTTPException(
                status_code=422,
                detail="blocked_by_task_id: the referenced subtask does not exist.",
            )
        if _sub.board_id != board_id:
            raise HTTPException(
                status_code=422,
                detail="blocked_by_task_id: the subtask does not belong to this board.",
            )
        _is_own_subtask = (
            _sub.parent_task_id == task.id
            or _sub.callback_agent_id == agent.id
        )
        if not _is_own_subtask:
            raise HTTPException(
                status_code=422,
                detail=(
                    "blocked_by_task_id: no matching subtask — "
                    "use `mc delegate` for atomic delegation with callback."
                ),
            )

    # ── Blocker required-field validation ─────────────────────────────
    _BLOCKER_ONLY_FIELDS = {"blocker_type", "blocker_description", "blocker_question"}
    if updates.get("status") == "blocked":
        # Callback-wait case: if blocked_by_task_id is set (already validated
        # above), the agent is waiting on a subtask — no operator approval
        # needed, hence no blocker_type/question requirement either.
        _is_callback_wait = (
            updates.get("blocked_by_task_id") is not None
            or task.blocked_by_task_id is not None
        )
        if not _is_callback_wait:
            if not updates.get("blocker_type"):
                raise HTTPException(status_code=422, detail="blocker_type is required for status=blocked")
            if updates["blocker_type"] not in VALID_BLOCKER_TYPES:
                raise HTTPException(
                    status_code=422,
                    detail=f"blocker_type invalid. Allowed: {', '.join(sorted(VALID_BLOCKER_TYPES))}",
                )
            if not updates.get("blocker_question"):
                raise HTTPException(status_code=422, detail="blocker_question is required for status=blocked")
            # Trim fields to max length
            if updates.get("blocker_description"):
                updates["blocker_description"] = updates["blocker_description"][:300]
            updates["blocker_question"] = updates["blocker_question"][:150]

    # ── Report-back hard gate on status=done ─────────────────────────
    # Applies to operator-report root tasks (channel NULL/"telegram"/"report"
    # — the active adapter decides the wire). Discord delivery + subtasks
    # bypassed. Only applies to agent-scoped PATCH (this handler), not user auth.
    from app.services.operator_reports import is_operator_report_channel

    _operator_delivery = is_operator_report_channel(task.report_back_channel)
    if (
        updates.get("status") == "done"
        and task.report_back_required
        and task.parent_task_id is None
        and _operator_delivery
        and not task.report_sent_to_operator
    ):
        raise HTTPException(
            status_code=422,
            detail=(
                "Task has report_back_required=true but no report has been "
                "sent via `mc report` yet. First send a summary "
                "to the operator, then `mc done`. "
                "(Format template: see the 'Reports to the operator' section of your SOUL.md.)"
            ),
        )

    # ── Report-back auto-draft on status=failed ──────────────────────
    # Only for operator-report root tasks. Atomic flag claim prevents
    # double-send on parallel PATCH requests (C4 Race-Fix).
    if (
        updates.get("status") == "failed"
        and task.report_back_required
        and task.parent_task_id is None
        and _operator_delivery
        and not task.report_sent_to_operator
    ):
        from sqlalchemy import update as _sa_update
        # Atomic claim: only one request gets rowcount=1, the others see flag=true
        _claim = await session.exec(
            _sa_update(Task)
            .where(Task.id == task.id, Task.report_sent_to_operator == False)  # noqa: E712
            .values(report_sent_to_operator=True)
        )
        await session.commit()
        _claimed = _claim.rowcount == 1

        if _claimed:
            from app.services.report_auto_draft import render_and_send_failure_draft
            try:
                sent = await render_and_send_failure_draft(session, task, agent)
                if sent:
                    logger.info(
                        "Auto-draft report sent for failed task '%s' (agent %s)",
                        task.title, agent.name,
                    )
                else:
                    # Send failed (e.g. bot unconfigured) — roll back the flag
                    # so a subsequent manual `mc telegram` call can still set the flag
                    await session.exec(
                        _sa_update(Task)
                        .where(Task.id == task.id)
                        .values(report_sent_to_operator=False)
                    )
                    await session.commit()
            except Exception as e:
                # Auto-draft must not block the status change.
                logger.warning(
                    "Auto-draft send failed for task %s: %s — failed transition allowed anyway",
                    task.id, e,
                )
                # On exception: roll back the flag
                try:
                    await session.exec(
                        _sa_update(Task)
                        .where(Task.id == task.id)
                        .values(report_sent_to_operator=False)
                    )
                    await session.commit()
                except Exception:
                    pass  # Best-effort, not critical
        # After the commit above the session is fresh again; the task must be
        # reloaded for subsequent setattr/update actions.
        await session.refresh(task)

    # ── ADR-Gate (PRE-MUTATION) ────────────────────────────────────
    # A card that reaches `done` merges its PR (handle_done_pr_merge further
    # down). If that PR changes a decision document, the merge needs the
    # operator's approval of the ADR *text* — the prose rule PR #602
    # (2026-09-16) violated by squash-merging ADR-084 on a green code verdict.
    #
    # Placed BEFORE the setattr loop, not merely before the commit: recording
    # the approval goes through `enforce_autonomy`, which COMMITS this session.
    # Run after the mutation and that commit flushes precisely the
    # `status=done` transition the gate refuses — the 409 would be a lie while
    # the card sat in `done` with an unresolvable review (the silent-failure
    # class this whole task removes). See
    # tests/test_adr_gate.py::test_agent_patch_done_is_blocked_before_the_status_commits.
    # ── Beweis-Tor (PRE-MUTATION) ─────────────────────────────────
    # rule: R-proof-gate-finish - false finish reports were found by hand, days later
    # A card that carries a PR reaches review/done only with evidence: the PR
    # exists, the reported SHA is the pushed one, CI is green, a commit
    # followed the last change request, a named reviewer commented himself.
    # Server-side on purpose: `mc finish --force` and raw PATCHes run through
    # here too — there is no request field that skips it. warn = comment +
    # event, enforce = 422 (services/proof_gate.py, PROOF_GATE_MODE).
    _proof_head_sha = updates.pop("head_sha", None)
    _proof_head_branch = updates.pop("head_branch", None)
    _proof_reviewer = updates.pop("reviewer", None)
    _proof_result = None
    if updates.get("status") in ("review", "done") and updates["status"] != old_status:
        from app.services.proof_gate import run_proof_gate
        _proof_result = await run_proof_gate(
            session, task,
            target_status=updates["status"], old_status=old_status,
            actor_agent=agent, updates=updates, reviewer=_proof_reviewer,
            head_sha=_proof_head_sha, head_branch=_proof_head_branch,
        )

    if updates.get("status") == "done" and old_status != "done":
        from app.services.adr_gate import guard_adr_merge
        await guard_adr_merge(
            session, task, agent_id=agent.id, board_id=board_id,
        )

    # Don't set blocker-specific fields on the task model (only for the approval payload)
    for k, v in updates.items():
        if k not in _BLOCKER_ONLY_FIELDS:
            setattr(task, k, v)

    if "status" in updates:
        new_status = updates["status"]
        if new_status == "in_progress":
            if old_status != "in_progress":
                # F2 fix (Plan 26-03): first-set-wins. Re-opens
                # (review→in_progress, blocked→in_progress) preserve the
                # original "work began" timestamp for Cycle Time analytics.
                if task.started_at is None:
                    task.started_at = utcnow()
            # Set ACK — even if the task was already in_progress (e.g. set
            # by next-task or dispatch before the agent could ACK).
            # ack_at = "agent explicitly confirmed the task".
            if task.ack_at is None:
                task.ack_at = utcnow()
            # Also set the active-task lock. Pull dispatch does this too
            # (agent_scoped.py:1294). Without this step, Boss stays at push
            # dispatch with agent.current_task_id=None — `mc delegate`, `mc help`
            # etc. then respond with 409 "Kein aktiver Task" even though the agent
            # is working on exactly this task.
            # Live bug 2026-04-24 DGX-Spark task: Boss had to use a direct POST /tasks
            # as a workaround. Skip condition identical to pull dispatch:
            # in subagent-dispatch mode, workers have parallel sessions,
            # the lock stays with Board Leads. Workers get the pointer as a
            # hint (only while free) from update_agent_active_task below.
            from app.config import settings as _ack_settings
            if not (_ack_settings.use_subagent_dispatch and not agent.is_board_lead):
                if agent.current_task_id != task.id:
                    agent.current_task_id = task.id
        elif (
            new_status == "blocked"
            and old_status == "inbox"
            and task.ack_at is None
            and task.dispatched_at is not None
        ):
            # Blocked straight from a delivered card (19.10.2026): the agent
            # answered the delivery — the model never started (runtime down),
            # so the omp-bridge blocks without ever claiming. Stamp the ACK so
            # the poll does not read "blocked + ack_at NULL" as "prompt never
            # delivered" and hand the dead task out again. started_at stays
            # empty: no work began.
            task.ack_at = utcnow()
        elif new_status in ("review", "done") and task.ack_at is None:
            # Retroactive ACK: agent worked on the task without explicitly ACKing.
            # Better late than never — analytics need the timestamp.
            task.ack_at = utcnow()
            if task.started_at is None:
                task.started_at = task.ack_at
        if new_status == "done" and old_status != "done":
            task.completed_at = utcnow()
            # See task_lifecycle.execute_review_decision for why "done"
            # resets the sticky dispatch_intent label.
            task.dispatch_intent = "root"
            agent.total_tasks_completed += 1
            # Release the lock on terminal status (like with failed in
            # task_lifecycle.apply_terminal_unassign)
            if agent.current_task_id == task.id:
                agent.current_task_id = None

    # Task-Event loggen (Event Sourcing)
    if "status" in updates:
        from app.services.task_lifecycle import record_task_event
        await record_task_event(
            session, task.id, old_status, updates["status"],
            changed_by="agent", agent_id=agent.id,
            reason="review_safeguard_correction" if updates.get("status") != payload.status else None,
        )

    task.updated_at = utcnow()
    agent.last_task_activity_at = utcnow()
    session.add(task)
    session.add(agent)
    await session.commit()
    await session.refresh(task)

    if _proof_result is not None and (_proof_result.checked or _proof_result.visible):
        from app.services.proof_gate import publish as _publish_proof_gate
        await _publish_proof_gate(
            session, task_id=task.id, board_id=board_id, title=task.title,
            result=_proof_result, agent_id=agent.id,
        )
        await session.refresh(task)

    # ── Queue Drain (Fix "tote Dispatch-Warteschlange") ───────────────
    # The agent just freed up (task done / failed / aborted — any terminal
    # transition leaves no in_progress task). Drain the agent's dispatch
    # queue in FIFO order NOW instead of waiting for the coarse watchdog
    # tick. Double-dispatch safe: drain → auto_dispatch_task re-runs the
    # busy guards (Guards 1-3) and set_dispatch_attempt_id(only_if_null).
    if updates.get("status") in ("done", "failed", "aborted") and old_status not in (
        "done", "failed", "aborted",
    ):
        try:
            from app.services.task_queue import drain_agent_task_queue
            from app.utils import create_tracked_task
            create_tracked_task(drain_agent_task_queue(str(agent.id)))
        except Exception:
            logger.warning(
                "Queue drain trigger failed for agent %s", agent.id, exc_info=True,
            )

    # Phase Approval Workflow: subtask → done triggers live-stream comment on parent
    # Guards:
    #   - old_status != "done": idempotent re-PATCH (done → done) must not post
    #     posting a duplicate comment.
    #   - try/except: the hook is best-effort (live-stream comment). Errors
    #     (Redis hiccup, integrity error) must not tip the PATCH response
    #     into a 500 — otherwise the agent retries and, despite the
    #     idempotency guard, triggers a second run (race window minimal, but possible).
    new_status_for_hook = updates.get("status")
    if (
        new_status_for_hook == "done"
        and old_status != "done"
        and task.parent_task_id is not None
    ):
        try:
            # Lazy import: agent_comments → agent_task_status would create
            # a horizontal router-router cycle if hoisted to module top.
            from app.routers.agent_comments import _post_subtask_completion_comment
            await _post_subtask_completion_comment(session, task, agent)
        except Exception as e:
            logger.warning(
                "Subtask completion comment failed for task %s: %s",
                task.id, e,
            )

    # ── Subtask blocked → Parent-Notify (Bug 2026-04-23) ──────────────
    # When a worker sets a subtask to blocked, the parent owner
    # (Boss/orchestrator) must immediately get a visible notice — otherwise
    # the parent stays stuck because no action gets triggered.
    # Best-effort: errors here (e.g. Redis hiccup) must not tip the PATCH
    # response into a 500, otherwise the agent retries.
    # Idempotency: old_status != "blocked" prevents duplicate comments on
    # Re-PATCH (z.B. blocked → blocked durch Replay).
    if (
        new_status_for_hook == "blocked"
        and old_status != "blocked"
        and task.parent_task_id is not None
    ):
        try:
            from app.routers.agent_comments import _post_subtask_blocker_comment
            await _post_subtask_blocker_comment(
                session,
                task,
                agent,
                blocker_type=updates.get("blocker_type"),
                blocker_question=updates.get("blocker_question"),
                blocker_description=updates.get("blocker_description"),
            )
        except Exception as e:
            logger.warning(
                "Subtask blocker comment failed for task %s: %s",
                task.id, e,
            )

    # Active-task tracking: set/clear current_task_id on the agent
    if "status" in updates and task.assigned_agent_id:
        from app.services.task_lifecycle import update_agent_active_task
        await update_agent_active_task(
            session, task.assigned_agent_id, task, updates["status"], old_status,
        )

    # Auto-unassign on failed/blocked → prevents a cancel loop in the
    # agent_poll. Callback wait (blocked + blocked_by_task_id) is skipped by the
    # helper, so it's safe after delegate/help_request.
    if "status" in updates:
        from app.services.task_lifecycle import apply_terminal_unassign
        if await apply_terminal_unassign(session, task, updates["status"]):
            await session.commit()
            await session.refresh(task)

    # ── Approval Cleanup: Obsolete Approvals superseden ────
    if "status" in updates:
        from app.services.approval_cleanup import cleanup_obsolete_approvals
        await cleanup_obsolete_approvals(session, task.id, updates["status"], board_id)
        # Clean up the lead triage payload as soon as the task leaves `blocked` —
        # otherwise a later new blocker would escalate the old payload.
        if old_status == "blocked" and updates["status"] != "blocked":
            from app.services.blocker_triage import clear_triage_payload
            await clear_triage_payload(task.id)

    # Vertical hooks (e.g. bench_studio artifact
    # collection) — no-op when no vertical is registered. Hooks self-filter;
    # the old `and task.pipeline_id` gate starved non-pipeline verticals.
    if updates.get("status") == "done":
        from app.verticals import hooks as vertical_hooks
        await vertical_hooks.run_task_done_hooks(session, task)
        await session.commit()
        # Mark the chat room as done (channel-neutral, ADR-072; Telegram:
        # `✓ …` only on the own ad-hoc topic, never project/parents).
        from app.services.chat_rooms import handle_task_done
        await handle_task_done(session, task)

    # Auto-trigger: dispatch dependent tasks whose dependencies are now met
    if updates.get("status") == "done":
        from app.services.dispatch import dependencies_met, auto_dispatch_task
        dep_result = await session.exec(
            select(TaskDependency).where(TaskDependency.depends_on_task_id == task.id)
        )
        for dep in dep_result.all():
            dependent_task = await session.get(Task, dep.task_id)
            # in_progress + dispatched_at=NULL = reopened Rewrite-Dependent
            # (fix C — the prod transition trigger forbids done→inbox).
            if (dependent_task
                    and dependent_task.status in ("inbox", "in_progress")
                    and not dependent_task.dispatched_at
                    and await dependencies_met(session, dependent_task)):
                import asyncio as _aio
                _aio.create_task(auto_dispatch_task(dependent_task.id, dependent_task.board_id))
                logger.info("Auto-trigger: '%s' dispatched (dependency '%s' done)",
                            dependent_task.title, task.title)

    # ── Help Request Auto-Resume ────────────────────────────
    if updates.get("status") in ("done", "failed") and task.help_request_from:
        await _handle_help_request_resume(session, task)

    # ── Boss Callback Auto-Resume (non-help-request) ────────
    # Parent tasks waiting on this subtask via blocked_by_task_id are reset
    # to in_progress (Boss callback pattern for research waits)
    if updates.get("status") in ("done", "failed") and not task.help_request_from:
        await _handle_callback_resume(session, task)

    # ── Lead-Completion-Notice for explicit callbacks (#312) ────────
    # _notify_lead_on_completion previously only ran from the review-approve
    # path (execute_review_decision / system_finalize_task_done). A board
    # with require_review_before_done=False lets an agent PATCH straight
    # in_progress → done, which never touches that path — the Board Lead
    # never learned the task was done. Ungated here for at least the
    # explicit case: callback_agent_id was set on purpose, so the requester
    # asked to be told. old_status != "done" keeps a done → done re-PATCH
    # (idempotent replay) from re-sending the notice.
    # parent_task_id is None: for delegated subtasks (mc delegate --callback
    # sets parent_task_id AND callback_agent_id together) the delegating
    # agent already gets the dispatch_callback_to_parent resume-nudge from
    # _handle_callback_resume above — firing here too would double-message
    # them on every completed callback subtask.
    # reviewed: a PATCH review → done is the legitimate reviewer-approve
    # shortcut (review_decision was auto-set to "approved" earlier in this
    # request) — claiming "kein Review-Gate" there would misreport a real
    # approval.
    if (
        new_status_for_hook == "done"
        and old_status != "done"
        and task.callback_agent_id is not None
        and task.parent_task_id is None
    ):
        from app.services.task_lifecycle import _notify_lead_on_completion
        from app.utils import create_tracked_task
        create_tracked_task(
            _notify_lead_on_completion(
                session, task, board_id, agent.name,
                reviewed=(old_status == "review"),
            )
        )

    # ── Phase-Completion Push ───────────────────────────────
    # As soon as a subtask is done/failed and all siblings are also done,
    # the phase-approval task is created immediately (instead of only 30s later
    # via the watchdog sweep). The watchdog stays active as a safety net.
    if updates.get("status") in ("done", "failed") and task.parent_task_id:
        await _handle_phase_completion_push(session, task)

    # ── Ephemeral Agent Cleanup (Phase 2, 2026-04-11) ────────
    # If the transitioning agent has 'ephemeral' in its skills tag AND
    # set a root task to done/failed → delete the agent after a delay.
    # Uses create_tracked_task for clean shutdown (I6 from review).
    if (
        updates.get("status") in ("done", "failed")
        and task.parent_task_id is None
        and agent.skills and "ephemeral" in agent.skills
    ):
        import asyncio as _aio
        from app.utils import create_tracked_task

        async def _ephemeral_delete(agent_id_to_delete: uuid.UUID, trigger_task_id: uuid.UUID):
            # Short delay so status-change events go out cleanly
            await _aio.sleep(5)
            from sqlmodel.ext.asyncio.session import AsyncSession as _AS
            from app.database import engine as _engine
            async with _AS(_engine, expire_on_commit=False) as _s:
                a = await _s.get(Agent, agent_id_to_delete)
                if not a:
                    return
                # Check: no more open tasks
                open_tasks = await _s.exec(
                    select(Task).where(
                        Task.assigned_agent_id == agent_id_to_delete,
                        Task.status.in_(["inbox", "in_progress", "review", "blocked"]),  # type: ignore[union-attr]
                    )
                )
                if open_tasks.first():
                    logger.info("Ephemeral cleanup skipped for %s — tasks still open", a.name)
                    return
                _name = a.name
                await _s.delete(a)
                await _s.commit()
                logger.info("Ephemeral agent %s (%s) deleted after task done", _name, agent_id_to_delete)
                await emit_event(
                    _s,
                    event_type="agent.ephemeral_deleted",
                    title=f"Ephemeral Agent '{_name}' automatisch geloescht",
                    severity="info",
                    detail={"agent_id": str(agent_id_to_delete), "trigger_task_id": str(trigger_task_id)},
                )

        create_tracked_task(
            _ephemeral_delete(agent.id, task.id),
            name=f"ephemeral-cleanup-{agent.id}",
        )

    # ── Phase auto-advance on done (after review + test gate) ────
    # If a root task (phase) goes done AND has a project,
    # start the next phase automatically.
    if (updates.get("status") == "done"
            and task.parent_task_id is None
            and task.project_id):
        from app.services.watchdog.task_monitor import TaskMonitorMixin
        _monitor = TaskMonitorMixin()
        await _monitor._auto_advance_next_phase(session, task)

    # ── Free the port on done/failed ──────────────────────────
    if updates.get("status") in ("done", "failed") and task.workspace_port:
        task.workspace_port = None

    # ── Worktree cleanup on done/failed (Bundle 4 — REF-02: agent_git.py) ──
    if updates.get("status") in ("done", "failed"):
        await handle_worktree_cleanup(session, task, agent, updates["status"])

    await emit_event(
        session, "task.status_changed",
        f"Agent {agent.name} updated task: {task.title}",
        board_id=board_id, task_id=task.id, agent_id=agent.id,
        detail={"old_status": old_status, "new_status": task.status},
    )

    # report_back.delivered event when the task is done + the report flag was set (happy path)
    if (
        updates.get("status") == "done"
        and task.report_sent_to_operator
        and task.report_back_required
        and task.parent_task_id is None
    ):
        await emit_event(
            session, "report_back.delivered",
            f"Report-back fuer '{task.title}' geliefert (Agent {agent.name}, via `mc telegram`)",
            board_id=board_id, task_id=task.id, agent_id=agent.id,
        )

    # Auto-Memory + Feedback-Lessons (via TaskLifecycleService)
    if updates.get("status") and task.board_id:
        from app.services.task_lifecycle import trigger_auto_memory, trigger_feedback_lesson
        trigger_auto_memory(task, updates["status"], old_status)
        await trigger_feedback_lesson(session, task, updates["status"], old_status)

    # ── Auto Review-Handoff ──────────────────────────────────────────────
    if "status" in updates:
        new_status = updates["status"]

        # ── Evidence guard: at least 1 substantive comment before review ──
        # A reflection counts as evidence: `mc finish --review` posts the
        # structured 4-header reflection FIRST and then PATCHes to review —
        # for small/fast tasks the agent may legitimately never post a
        # separate progress comment, and the reflection (backend-validated,
        # headers + min body chars) is the strongest evidence there is.
        # Rejecting it forced the omp bridge into its blocked fallback
        # (live canary incident 2026-07-10).
        if new_status == "review" and old_status == "in_progress":
            evidence_result = await session.exec(
                select(TaskComment).where(
                    TaskComment.task_id == task.id,
                    TaskComment.author_agent_id == agent.id,
                    TaskComment.comment_type.in_(["progress", "resolution", "checkpoint", "reflection"]),  # type: ignore[union-attr]
                )
            )
            evidence_comments = evidence_result.all()
            if not evidence_comments:
                raise HTTPException(
                    status_code=409,
                    detail="Evidence required before review: at least 1 progress/resolution/reflection comment needed. "
                           "Please document what was done before you set review.",
                )

            # ── Visual-proof evidence hardening (phase 5B) ──
            if task.delegation_type == "visual_proof":
                from app.services.visual_proof import validate_visual_proof_evidence
                vp_valid, vp_issues = validate_visual_proof_evidence(
                    evidence_comments,
                    expected_content=getattr(task, "expected_content", None),
                    target_url=getattr(task, "target_url", None),
                )
                if not vp_valid:
                    raise HTTPException(
                        status_code=409,
                        detail="Visual-proof evidence insufficient: "
                               + "; ".join(vp_issues[:3])
                               + " — please post a screenshot with a MEDIA: path as a comment.",
                    )

        # Developer → review: git push + create PR (REF-02: agent_git.py)
        # CRITICAL call order: PR creation MUST happen BEFORE handle_review_handoff
        # (Pitfall H: marker comment written before reviewer is notified).
        if new_status == "review" and old_status == "in_progress":
            from app.services.task_lifecycle import (
                review_card_would_self_dispatch, REVIEW_CARD_SELF_DISPATCH_DETAIL,
            )
            if review_card_would_self_dispatch(task, agent):
                raise HTTPException(409, REVIEW_CARD_SELF_DISPATCH_DETAIL)
            await handle_review_pr_creation(session, task, agent)
            if not getattr(task, "human_review_required", None):
                from app.services.task_lifecycle import handle_review_handoff
                await handle_review_handoff(session, task, board_id, developer=agent)
            else:
                from app.services.task_lifecycle import handle_human_review_handoff
                await handle_human_review_handoff(session, task, board_id, developer=agent)

        # Merge PR on real completion (after review/test gate — REF-02: agent_git.py)
        if new_status == "done" and old_status in ("review", "user_test"):
            await handle_done_pr_merge(session, task, agent)

        # Reviewer rejects → back to the original developer (via TaskLifecycleService)
        # Also catch done→in_progress (Rex sometimes sets done instead of in_progress by mistake)
        # NOT when the assigned reviewer itself ACKs (review → in_progress = "I'm starting the review")
        if new_status == "in_progress" and old_status in ("review", "done", "user_test"):
            is_reviewer_ack = (
                old_status == "review"
                and task.assigned_agent_id == agent.id
                and agent.role == "reviewer"
            )
            if not is_reviewer_ack:
                from app.services.task_lifecycle import handle_review_rejection
                await handle_review_rejection(session, task, board_id, rejecting_agent=agent)

        # User test: notify the operator via Telegram (Phase 29: direct HTTPS path)
        if new_status == "user_test":
            from app.services.telegram_bot import telegram_bot
            from app.config import phone_test_url
            tailscale_url = phone_test_url()
            await telegram_bot.send_message(
                f"<b>Bereit zum Testen: {task.title}</b>\n\n"
                f"Bitte auf dem Handy testen:\n{tailscale_url}\n\n"
                f"Task-ID: {task.id}"
            )

        # Agent blocked → create approval for the operator + inform the lead (no action options)
        if new_status == "blocked":
            from datetime import timedelta
            from app.services.dispatch import find_agent_by_role
            from app.scopes import AgentRole

            blocker_cmt = (await session.exec(
                select(TaskComment)
                .where(
                    TaskComment.task_id == task.id,
                    TaskComment.author_agent_id == agent.id,
                    activity_comment_filter(),  # the run's blocker, not its chat
                )
                .order_by(TaskComment.created_at.desc())
                .limit(1)
            )).first()
            blocker_text = blocker_cmt.content[:2000] if blocker_cmt else "Kein Blocker-Kommentar"

            # Guard 1 (primary): blocked_by_task_id set (via mc delegate --callback)
            #   → callback wait, no operator decision, NO approval.
            # Guard 2 (fallback): agent has at least one child subtask (parent_task_id=task.id)
            #   with callback_agent_id=agent.id in a non-terminal status (inbox/in_progress/review/blocked).
            #   This happens when an agent does NOT use `mc delegate` but raw curl instead — blocked_by_task_id
            #   stays NULL but it's still an orchestration wait, not an operator-decision wait.
            #   Incident context 2026-04-23: Boss without the mc CLI on the host did a manual curl POST
            #   /tasks + PATCH status=blocked. Without this guard, a blocker_decision approval was created
            #   → operator inbox spam + the watchdog callback fallback was blocked by the pending approval
            #   → parent stuck forever. This guard is the structural fix.
            _is_orchestration_wait = task.blocked_by_task_id is not None
            _fallback_reason = None
            if not _is_orchestration_wait:
                # Search for active child subtasks with a callback to the blocking agent
                active_child = (await session.exec(
                    select(Task)
                    .where(
                        Task.parent_task_id == task.id,
                        Task.callback_agent_id == agent.id,
                        Task.status.in_(("inbox", "in_progress", "review", "blocked")),  # type: ignore[union-attr]
                    )
                    .limit(1)
                )).first()
                if active_child is not None:
                    _is_orchestration_wait = True
                    _fallback_reason = f"active child-subtask {active_child.id} with callback"

            if _is_orchestration_wait:
                blocked_by = task.blocked_by_task_id or (active_child.id if _fallback_reason else None)
                logger.info(
                    "Blocked on subtask without approval: task %s waits for %s (%s)",
                    task.id, blocked_by,
                    "blocked_by_task_id" if task.blocked_by_task_id else _fallback_reason,
                )
                await emit_event(
                    session,
                    event_type="task.blocked_on_subtask",
                    title=f"{agent.name} wartet auf Subtask (kein Operator-Input noetig)",
                    severity="info",
                    board_id=board_id,
                    task_id=task.id,
                    agent_id=agent.id,
                    detail={
                        "blocked_by_task_id": str(blocked_by) if blocked_by else None,
                        "callback_detection": "explicit" if task.blocked_by_task_id else "fallback_via_parent_link",
                    },
                )
                # Skip approval creation + lead notification — pure orchestration.
                # Callback auto-resume kicks in when the subtask goes done (see _handle_callback_resume).
            else:
                blocker_type = payload.blocker_type  # already validated above
                blocker_description = (payload.blocker_description or "")[:1000]
                blocker_question = payload.blocker_question[:1000]

                # Projekt-Name laden
                project_name = None
                if task.project_id:
                    from app.models.board import Project
                    _project = await session.get(Project, task.project_id)
                    project_name = _project.name if _project else None

                blocker_payload = {
                    "blocked_agent_id": str(agent.id),
                    "blocked_agent_name": agent.name,
                    "task_title": task.title,
                    "project_name": project_name,
                    "blocker_type": blocker_type,
                    "description": blocker_description,
                    "question": blocker_question,
                    "blocker_comment": blocker_text,  # free-text fallback
                }

                # ── Lead-first triage (fix A) ──────────────────────
                # Escalation ladder: technical blockers go to the board lead
                # first (triage window), only real operator decisions
                # (decision_needed/permission_needed) go to the operator at once.
                # The watchdog escalates automatically after the deadline.
                from app.services.blocker_triage import (
                    OPERATOR_ONLY_BLOCKER_TYPES,
                    escalate_blocker_to_operator,
                    start_lead_triage,
                )
                from app.models.board import Board as _Board

                _board_row = await session.get(_Board, board_id)
                triage_minutes = (
                    _board_row.blocker_triage_minutes if _board_row is not None else 15
                )
                lead = await find_agent_by_role(session, board_id, AgentRole.LEAD)
                can_triage = (
                    triage_minutes > 0
                    and blocker_type not in OPERATOR_ONLY_BLOCKER_TYPES
                    and lead is not None
                    and lead.id != agent.id
                    # Per-task opt-out of Boss triage: operator wants this task's
                    # blockers directly (still sends the Lead an FYI below).
                    and not task.blocker_to_operator
                )

                if can_triage:
                    await start_lead_triage(
                        session,
                        task=task,
                        agent=agent,
                        lead=lead,
                        blocker_payload=blocker_payload,
                        triage_minutes=triage_minutes,
                    )
                else:
                    await escalate_blocker_to_operator(
                        session,
                        task=task,
                        reason="direct",
                        blocker_payload=blocker_payload,
                        lead_context=False,
                    )
                    # Lead FYI as before — it may contribute information even
                    # when the decision lies with the operator.
                    if lead and lead.id != agent.id:
                        msg = (
                            f"BLOCKER: {agent.name} bei \"{task.title}\"\n\n"
                            f"**Typ:** {blocker_type}\n"
                            f"{blocker_text}\n\n"
                            f"**Task-ID:** {task.id}\n\n"
                            f"Ein Approval wurde fuer den Operator erstellt "
                            f"(Operator-Entscheid).\n"
                            f"Du kannst hilfreiche Infos als Kommentar posten."
                        )
                        session.add(TaskComment(
                            task_id=task.id,
                            author_type="system",
                            content=msg,
                            comment_type="blocker_lead_notify",
                        ))
                        await session.commit()

        # Agent unblocks a task → notify the assigned agent (TaskComment)
        # or — B2 (W2-B, audit G3) — liveness-aware redispatch when the
        # assigned agent has gone offline in the meantime (otherwise nobody reads it).
        # Since 09.09.2026 also waiting→in_progress (end of a park by the lead).
        if new_status == "in_progress" and old_status in ("blocked", "waiting"):
            if task.assigned_agent_id and task.assigned_agent_id != agent.id:
                from app.services.task_lifecycle import (
                    redispatch_unblocked_task,
                    requeue_unblocked_task,
                    resolve_unblock_action,
                )
                _unblock_action = await resolve_unblock_action(session, task)
                if _unblock_action == "redispatch":
                    await redispatch_unblocked_task(session, task, board_id)
                    target = None
                elif _unblock_action == "requeue":
                    # Review fix B-2: agent is busy on another task — back to
                    # inbox so the claim flow re-delivers after current work
                    # (two in_progress tasks would corrupt poll resolution).
                    await requeue_unblocked_task(session, task, board_id)
                    target = None
                else:
                    target = await session.get(Agent, task.assigned_agent_id)
                if target:
                    # W1/W2 (Rex' review of #570): identical twin of the
                    # operator path (routers/tasks.py) — the shared criterion
                    # for all three resolve_unblock_action branches now lives
                    # in task_lifecycle.apply_unblock_notify_reset (see its
                    # docstring for the full reasoning and the W1 correction).
                    # The lock snapshot deliberately comes from BEFORE
                    # update_agent_active_task's repoint above in this
                    # function, not from `target.current_task_id` now.
                    from app.services.task_lifecycle import apply_unblock_notify_reset
                    await apply_unblock_notify_reset(
                        session, task, old_status,
                        _assigned_agent_lock_before_transition,
                        caller="unblock_notify_agent_task_status_router",
                    )
                    hint_cmt = (await session.exec(
                        select(TaskComment)
                        .where(TaskComment.task_id == task.id, activity_comment_filter())
                        .order_by(TaskComment.created_at.desc())
                        .limit(1)
                    )).first()
                    hint_text = hint_cmt.content[:500] if hint_cmt else ""
                    msg = (
                        f"UNBLOCKED: Dein Task \"{task.title}\" wurde von {agent.name} "
                        f"{'entblockt' if old_status == 'blocked' else 'fortgesetzt (war zurueckgestellt)'}.\n\n"
                        f"{hint_text}\n\n"
                        f"Task-ID: {task.id}\n\n"
                        f"**Aktion:** Lies deinen letzten Checkpoint-Kommentar "
                        f"(GET /api/v1/agent/boards/{board_id}/tasks/{task.id}/comments) "
                        f"und arbeite sofort an diesem Task weiter."
                    )
                    # G6: shared cooldown across all "continue"-comment
                    # mechanisms (Tier-3 recap, watchdog nudge, bootstrap
                    # recap) — first one to fire wins, others skip silently.
                    from app.redis_client import get_redis, try_claim_recovery_comment_cooldown
                    _redis = await get_redis()
                    if await try_claim_recovery_comment_cooldown(_redis, str(task.id)):
                        session.add(TaskComment(
                            task_id=task.id,
                            author_type="system",
                            content=msg,
                            comment_type="unblock_notify",
                        ))
                        await session.commit()
                    else:
                        logger.debug(
                            "unblock_notify skipped for task %s — "
                            "recovery-comment cooldown already claimed",
                            task.id,
                        )

    # Prepare the new assignee's workspace (twin of the dedicated reassign
    # endpoint's fix above) — a plain PATCH assigned_agent_id never went
    # through auto_dispatch_task either, so it left the same gap.
    if _reassign_target_agent is not None:
        from app.services.task_context_builder import prepare_agent_workspace_for_task
        if not await prepare_agent_workspace_for_task(task, _reassign_target_agent, session):
            # Blocked: task_context_builder already posted a blocker comment,
            # set status=blocked and unassigned the task — reflect that back
            # instead of returning as if the reassignment succeeded (PR #584
            # review W2: this branch used to ignore the return value, so a
            # workspace-setup failure here left the response looking like a
            # normal successful reassignment).
            await session.refresh(task)
            return agent_task_view(task)
        await session.refresh(task)

    return agent_task_view(task)


@router.get("/boards/{board_id}/tasks/{task_id}/events", dependencies=[Depends(require_unsealed)])
async def agent_get_task_events(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    limit: int = Query(20, le=100),
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """Task event history for agents — shows status changes chronologically."""
    from app.models.task import TaskEvent

    require_agent_on_board(agent, board_id)
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    result = await session.exec(
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id)
        .order_by(TaskEvent.created_at.desc())
        .limit(limit)
    )
    # Explicit field list (not model_dump()): actor_user_id/actor_label carry
    # the operator's real name — must never reach an agent's context, which
    # for external-model runtimes means the model provider (privacy review,
    # 21.09.2026).
    return [
        {
            "id": e.id,
            "task_id": e.task_id,
            "from_status": e.from_status,
            "to_status": e.to_status,
            "changed_by": e.changed_by,
            "agent_id": e.agent_id,
            "reason": e.reason,
            "created_at": e.created_at,
        }
        for e in result.all()
    ]


@router.patch("/boards/{board_id}/tasks/{task_id}/report-back")
async def agent_report_back(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: ReportBackUpdate,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_WRITE)),
):
    """Agent reports: report_back to the operator has been delivered.

    Lifecycle: none → pending (automatic on completion) → sent (agent) → delivered (operator confirms)
    Fallback: pending → fallback_sent (system, 10min timer) → failed
    """
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    # Only Board Leads or the owner may set report_back
    if not agent.is_board_lead and task.owner_agent_id != agent.id:
        raise HTTPException(status_code=403, detail="Only the board lead or the task owner may set report_back")

    valid_transitions = {
        "pending": {"sent", "failed"},
        "sent": {"delivered"},
    }
    current = task.report_back_status or "none"
    allowed = valid_transitions.get(current, set())
    if payload.status not in allowed:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid report_back transition: {current} → {payload.status}",
        )

    task.report_back_status = payload.status
    task.updated_at = utcnow()
    session.add(task)
    await session.commit()

    await emit_event(
        session, f"report_back.{payload.status}",
        f"Report-back für '{task.title}' auf '{payload.status}' gesetzt von {agent.name}",
        board_id=board_id, task_id=task.id, agent_id=agent.id,
    )

    logger.info("Report-back %s → %s for task '%s' by %s", current, payload.status, task.title, agent.name)
    return {"status": payload.status, "task_id": str(task.id)}


@router.post("/boards/{board_id}/tasks/{task_id}/review")
async def agent_review_decision(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    body: ReviewDecisionBody,
    request: Request,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_WRITE)),
):
    """Explicit review decision: approve, request_changes, or hold."""
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    # The reviewer's chat must not decide the review its own review run is
    # doing (round-3 code review r1 S1: "does the delivery fit?" ended in
    # `mc review approve` while the review run still worked the card).
    from app.services.chat_session_guard import refuse_chat_task_write
    await refuse_chat_task_write(session, request, agent, task, f"review {body.decision}")

    # Beweis-Tor: approve is the second road to done. The reviewer's own
    # comment is written atomically by execute_review_decision, so the
    # "verdict on the card" part of (e) holds by construction; PR, CI,
    # change-request and self-review checks run. A refused approve keeps the
    # reviewer's words as his comment (verdict_text) — the rollback must not
    # swallow them.
    _proof_result = None
    if body.decision == "approve" and task.status == "review":
        from app.services.proof_gate import run_proof_gate
        _proof_result = await run_proof_gate(
            session, task,
            target_status="done", old_status=task.status,
            actor_agent=agent, updates={}, reviewer_comment_in_flight=True,
            verdict_text=body.comment,
        )

    from app.services.task_lifecycle import execute_review_decision
    await execute_review_decision(
        session, task, board_id, body.decision, body.comment,
        actor_agent=agent,
    )
    if _proof_result is not None and (_proof_result.checked or _proof_result.visible):
        from app.services.proof_gate import publish as _publish_proof_gate
        await _publish_proof_gate(
            session, task_id=task.id, board_id=board_id, title=task.title,
            result=_proof_result, agent_id=agent.id,
        )
    return {"status": "ok", "decision": body.decision}


@router.post("/boards/{board_id}/tasks/{task_id}/review-note")
async def agent_late_review_note(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    body: ReviewDecisionBody,
    request: Request,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_WRITE)),
):
    """Late review verdict on a card that has already left `review`.

    POST /review needs status == "review"; a reviewer arriving after the
    author's card is closed therefore has no formal way to file its judgement
    (PR #500: both author cards were already `done`). This records the verdict
    — review comment + review_decision — WITHOUT any status transition.
    """
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    # Same rule as /review (round-3 r1 S1): a verdict is the run's word.
    from app.services.chat_session_guard import refuse_chat_task_write
    await refuse_chat_task_write(session, request, agent, task, f"review-note {body.decision}")

    from app.services.task_lifecycle import record_late_review_note
    return await record_late_review_note(
        session, task, board_id, body.decision, body.comment,
        actor_agent=agent,
    )


# ── Checkpoint Endpoints ───────────────────────────────────────────────────


@router.post(
    "/boards/{board_id}/tasks/{task_id}/checkpoint",
    status_code=status.HTTP_410_GONE,
    deprecated=True,
)
async def agent_save_checkpoint(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
):
    """Deprecated — use `mc checklist` + `mc comment progress`.

    Workstream A4 consolidated progress tracking around TaskChecklistItem.
    The checkpoint write path is gone; the GET endpoint below still serves
    historical reads for audit. Migration 0082 moved all prior checkpoint-
    typed comments to `progress`. Route stays registered for 2 releases so
    legacy Sparky SOUL snippets get a clear error instead of 404.
    """
    raise HTTPException(
        status_code=410,
        detail=(
            "POST /checkpoint is gone. Use `mc checklist add/done` for "
            "progress tracking and `mc comment progress \"...\"` for notes."
        ),
    )


@router.get("/boards/{board_id}/tasks/{task_id}/checkpoint", dependencies=[Depends(require_unsealed)])
async def agent_get_latest_checkpoint(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """Read the latest checkpoint for a task."""
    from app.models.checkpoint import TaskCheckpoint

    require_agent_on_board(agent, board_id)
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    result = await session.exec(
        select(TaskCheckpoint)
        .where(TaskCheckpoint.task_id == task_id)
        .order_by(TaskCheckpoint.created_at.desc())  # type: ignore[union-attr]
        .limit(1)
    )
    checkpoint = result.first()
    if not checkpoint:
        raise HTTPException(status_code=404, detail="No checkpoint for this task")

    return {
        "id": str(checkpoint.id),
        "task_id": str(checkpoint.task_id),
        "agent_id": str(checkpoint.agent_id),
        "checkpoint_type": checkpoint.checkpoint_type,
        "state_summary": checkpoint.state_summary,
        "context_data": checkpoint.context_data,
        "created_at": str(checkpoint.created_at),
    }
