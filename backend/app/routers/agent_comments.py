"""Agent-scoped comments router (REF-02).

Owns:
  - GET  /boards/{board_id}/tasks/{task_id}/comments
  - POST /boards/{board_id}/tasks/{task_id}/comments
          + auto-ACK on first assigned-agent comment (sensitive to subagent-dispatch flag)
          + reflection→memory pipeline (writes BoardMemory(memory_type='lesson'))
  - _extract_reflection_lesson regex helper
  - _post_subtask_completion_comment + _post_subtask_blocker_comment helpers
  - AgentCommentCreate Pydantic model

Auth:   Agent PBKDF2 token via require_scope on each endpoint
Scope:  TASKS_WRITE for POST; TASKS_READ for GET

Phase 4 REF-02 step 3 — extracted from agent_scoped.py.
"""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, field_validator
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import require_agent
from app.scopes import Scope, get_agent_effective_scopes, require_scope, require_unsealed
from app.database import get_session
from app.models.agent import Agent
from app.models.memory import BoardMemory
from app.services.board_memory_gate import board_memory_write_skipped
from app.models.task import Task, TaskComment
from app.services.activity import emit_event
from app.services.blocker_triage import is_lead_agent
from app.services.chat_session_guard import (
    CHAT_REPLY_COMMENT_TYPES,
    is_chat_session,
    refuse_chat_task_write,
)
from app.services.chat_run_context import review_run_holds
from app.services.task_state import lock_and_set
from app.utils import utcnow

# Single Source of Truth: app/comment_types.py (REL-01). Same alias as
# agent_scoped.py uses — preserves the historical name for tests.
from app.comment_types import ALL_COMMENT_TYPES as VALID_COMMENT_TYPES
from app.comment_types import CHAT_REPLY_COMMENT_TYPE, validate_comment_content

logger = logging.getLogger("mc.agent_comments")

router = APIRouter(prefix="/api/v1/agent", tags=["agent-comments"])


# ─────────────────────────────────────────────────────────────────────
# Inter-task comment helpers (called from PATCH agent_update_task in
# agent_scoped.py — re-exported via shim so the call sites keep working).
# ─────────────────────────────────────────────────────────────────────
async def _post_subtask_blocker_comment(
    session: AsyncSession,
    task: Task,
    agent: Agent,
    blocker_type: str | None,
    blocker_question: str | None,
    blocker_description: str | None,
) -> None:
    """Post a 'blocker' comment on the parent when a subtask transitions to blocked.

    Live-stream for the parent owner (Boss/Orchestrator): without this comment
    the parent owner saw no indication in /poll that its subtask was blocked —
    it couldn't react and the parent stayed stuck (Bug 2026-04-23).

    Guard logic:
      - No-op for root tasks (parent_task_id is None)
      - No-op when the parent no longer exists
      - No-op when the subtask is waiting on another subtask
        (blocked_by_task_id set) — that's internal orchestration and
        needs no operator decision, hence no parent notify either
      - No-op on self-delegation (worker == parent owner) — otherwise echo loop

    Best-effort: caller wraps this in try/except so a failure here doesn't
    tip the actual PATCH into a 500.
    """
    if task.parent_task_id is None:
        return

    # Callback-wait: no operator decision, no parent notify (same logic
    # as the approval creation further down in the handler).
    if task.blocked_by_task_id is not None:
        return

    parent = await session.get(Task, task.parent_task_id)
    if parent is None:
        return

    # Avoid self-echo: if the worker happens to be the parent owner,
    # it doesn't write a comment to itself.
    if parent.assigned_agent_id == agent.id:
        return

    short_id = str(task.id)[:8]
    parts = [
        f"**Subtask blocked:** {task.title} (`{short_id}`)",
        f"**Agent:** {agent.name}",
    ]
    if blocker_type:
        parts.append(f"**Blocker-Typ:** `{blocker_type}`")
    if blocker_question:
        parts.append(f"**Frage:** {blocker_question}")
    if blocker_description:
        parts.append(f"**Kontext:** {blocker_description}")
    parts.append(
        "Bitte reagieren — entweder die Frage beantworten und den Subtask "
        "wieder freigeben (PATCH status: in_progress + Hilfs-Kommentar), oder "
        "den Parent eskalieren an den Operator via Telegram."
    )
    content = "\n".join(parts)

    comment = TaskComment(
        task_id=parent.id,
        author_type="agent",
        author_agent_id=agent.id,
        comment_type="blocker",
        content=content,
    )
    session.add(comment)
    await session.commit()


async def _post_subtask_completion_comment(
    session: AsyncSession,
    task: Task,
    agent: Agent,
) -> None:
    """Post a summary comment on the parent when a subtask transitions to done.

    Live-stream: gives Boss (parent assignee) real-time visibility into
    subtask completions. No-op for root tasks (parent_task_id is None).
    """
    if task.parent_task_id is None:
        return

    parent = await session.get(Task, task.parent_task_id)
    if parent is None:
        return

    # Get last reflection comment (contains summary) if exists
    reflection_result = await session.exec(
        select(TaskComment)
        .where(TaskComment.task_id == task.id)
        .where(TaskComment.comment_type == "reflection")
        .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
        .limit(1)
    )
    reflection = reflection_result.first()
    summary = ""
    if reflection and reflection.content:
        # Take first 300 chars of reflection as summary
        summary = reflection.content[:300]
        if len(reflection.content) > 300:
            summary += "..."

    content = (
        f"**Subtask abgeschlossen:** {task.title}\n"
        f"**Agent:** {agent.name}\n"
        f"**Task-ID:** `{task.id}`\n"
    )
    if summary:
        content += f"\n**Zusammenfassung:**\n{summary}"

    comment = TaskComment(
        task_id=parent.id,
        author_type="agent",
        author_agent_id=agent.id,
        comment_type="subtask_completed",
        content=content,
    )
    session.add(comment)
    await session.commit()

    await emit_event(
        session,
        "task.subtask_completed",
        f"Subtask '{task.title}' abgeschlossen (von {agent.name})",
        board_id=parent.board_id,
        task_id=parent.id,
        agent_id=agent.id,
        detail={"subtask_id": str(task.id)},
    )


# ─────────────────────────────────────────────────────────────────────
# Pydantic models
# ─────────────────────────────────────────────────────────────────────
class AgentCommentCreate(BaseModel):
    content: str
    comment_type: str = "message"

    @field_validator("comment_type")
    @classmethod
    def _validate_comment_type(cls, v: str) -> str:
        if v not in VALID_COMMENT_TYPES:
            valid = ", ".join(sorted(VALID_COMMENT_TYPES))
            raise ValueError(f"Ungueltiger comment_type: '{v}'. Gueltig: {valid}")
        return v

    @field_validator("content")
    @classmethod
    def _validate_content(cls, v: str) -> str:
        # Defense-in-depth against JSON-envelope content (Bug 2026-05-17).
        # See app/comment_types.py:validate_comment_content for rationale.
        return validate_comment_content(v)


# ─────────────────────────────────────────────────────────────────────
# Endpoints
# ─────────────────────────────────────────────────────────────────────
@router.get("/boards/{board_id}/tasks/{task_id}/comments", dependencies=[Depends(require_unsealed)])
async def agent_list_comments(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_READ)),
):
    """Agent can read a task's comments."""
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    result = await session.exec(
        select(TaskComment).where(TaskComment.task_id == task_id).order_by(TaskComment.created_at)
    )
    comments = result.all()

    # Enrich with agent names
    agent_ids = {c.author_agent_id for c in comments if c.author_agent_id}
    agent_map: dict[uuid.UUID, tuple[str, str]] = {}
    if agent_ids:
        agents_result = await session.exec(select(Agent).where(Agent.id.in_(agent_ids)))  # type: ignore[arg-type]
        agent_map = {a.id: (a.name, a.emoji or "🤖") for a in agents_result.all()}

    return [
        {**c.model_dump(), "author_agent_name": agent_map.get(c.author_agent_id, (None, None))[0],
         "author_agent_emoji": agent_map.get(c.author_agent_id, (None, None))[1]}
        if c.author_agent_id else c.model_dump()
        for c in comments
    ]


@router.post("/boards/{board_id}/tasks/{task_id}/comments", status_code=status.HTTP_201_CREATED)
async def agent_add_comment(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: AgentCommentCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.TASKS_WRITE)),
):
    if agent.board_id != board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    # A chat session never writes the run state of its own agent's task
    # (t1 MUST-1); a plain reply is not run state (round-2 r1 S3).
    await _refuse_chat_run_comment(session, request, agent, task, payload)
    return await _create_comment(session, task, agent, payload, from_chat=is_chat_session(request))


# ─────────────────────────────────────────────────────────────────────
# W5-C: board-agnostic comment endpoint for a Board Lead without an
# active task. `POST /boards/{board_id}/tasks/{task_id}/comments` above
# is unreachable without an active task: poll.sh clears TASK_ID *and*
# BOARD_ID from the CLI env the moment a Lead's task ends (docker/shared/
# poll.sh cancel/stop handlers), so `mc comment` had no board_id to put in
# the URL — a Lead between cards could not even post a `handoff` on a
# worker's card. This route needs only task_id: board_id is resolved from
# the task itself and checked against the caller's OWN board_id (a fixed
# Agent field, independent of any active task) — the same ownership check
# the board-scoped route makes, just derived instead of asserted by the
# caller. Gated on TASKS_MANAGE (Board Leads/orchestrators only) so a
# regular worker without an active task still gets a clear 403 here
# instead of silently landing on its own active task via a different verb.
#
# One exception (round-4 user test t1 SHOULD-1): a chat reply. An agent's
# chat session has no TASK_ID / BOARD_ID of its own (acp_chat
# ``chat_child_env``), so `mc comment message "…" --task-id <id>` is the
# only way it can answer in a task thread — and a developer's chat got
# "Missing scopes: tasks:manage" for it. A ``message`` from the chat needs
# TASKS_WRITE here, the same right the board route above asks for any task
# on the agent's board; everything else stays TASKS_MANAGE.
# ─────────────────────────────────────────────────────────────────────
@router.post("/tasks/{task_id}/comments", status_code=status.HTTP_201_CREATED, dependencies=[Depends(require_unsealed)])
async def agent_add_comment_by_task_id(
    task_id: uuid.UUID,
    payload: AgentCommentCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_agent),
):
    chat_reply = is_chat_session(request) and payload.comment_type in CHAT_REPLY_COMMENT_TYPES
    needed = Scope.TASKS_WRITE if chat_reply else Scope.TASKS_MANAGE
    if needed.value not in get_agent_effective_scopes(agent):
        # Same answer as ``require_scope`` gives.
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing scopes: {needed.value}",
        )
    task = await session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if agent.board_id != task.board_id:
        raise HTTPException(status_code=403, detail="Agent not assigned to this board")

    await _refuse_chat_run_comment(session, request, agent, task, payload)
    return await _create_comment(session, task, agent, payload, from_chat=is_chat_session(request))


async def _refuse_chat_run_comment(
    session: AsyncSession, request: Request, agent: Agent, task: Task,
    payload: AgentCommentCreate,
) -> None:
    """409 for a chat-session comment that moves its own run (progress,
    resolution, blocker, …). A reply (``CHAT_REPLY_COMMENT_TYPES``) passes:
    the operator asked in the task thread, the answer belongs there
    (round-2 review r1 S3). Not on the card this agent's review run works:
    there a reviewer's ``message`` ends the review wait and counts as the
    reviewer having spoken (``review_park``, ``proof_gate``)."""
    if (
        is_chat_session(request)
        and payload.comment_type in CHAT_REPLY_COMMENT_TYPES
        and not review_run_holds(task, agent)
    ):
        return
    await refuse_chat_task_write(session, request, agent, task, f"comment {payload.comment_type}")


async def _create_comment(
    session: AsyncSession,
    task: Task,
    agent: Agent,
    payload: AgentCommentCreate,
    *,
    from_chat: bool = False,
):
    """Shared comment-write path for both comment endpoints above.

    Everything after "which task, is the caller allowed to write to it" —
    the closed-task guard, auto-ACK, resolution auto-promote, report-back
    contract, lead escalation, phase-approval handoff, and the reflection→
    agent-memory pipeline. Factored out so the board-agnostic route (W5-C)
    doesn't fork this logic.
    """
    board_id = task.board_id
    task_id = task.id

    # ── Closed-task guard (live incident 2026-08-06) ─────────────────────
    # A delivered-type comment on a closed task has no vessel: no ACK, no
    # status, no dispatch record, no watchdog. The worker receives a wall of
    # text without a mandate to reopen anything — the order dies silently.
    # Hard 409 on purpose (Bug 9's soft delivery_hint would not have been
    # read); `review` tasks are NOT closed, so review feedback keeps flowing,
    # and plain `message` notes stay allowed as audit trail.
    _DELIVERED_ON_CLOSED = ("handoff", "blocker", "feedback", "resolution")
    if payload.comment_type in _DELIVERED_ON_CLOSED and task.status in (
        "done",
        "failed",
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"Task is {task.status} — a `{payload.comment_type}` comment "
                "no longer reaches anyone here. A follow-up job belongs in a "
                "NEW task: `mc delegate \"…\" --to <agent> --description \"…\"` "
                "(works without an active task too if you are the board lead)."
            ),
        )

    # ── Reflection triage (2026-09-11): validate the verdict BEFORE anything
    # is written. Three verdicts, see _parse_reflection_verdict. Only the
    # lead may triage — otherwise the triage itself could be bypassed.
    reflection_verdict: dict | None = None
    if payload.comment_type == "reflection_verdict":
        if not is_lead_agent(agent):
            raise HTTPException(
                status_code=403,
                detail=(
                    "Only the board lead may triage reflections "
                    "(uebernehmen/ablehnen/spaeter)."
                ),
            )
        try:
            reflection_verdict = _parse_reflection_verdict(payload.content or "")
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    # ── Auto-ACK: first comment from the assigned agent → set ack_at ──
    # Shared handshake (§3.3) — same implementation as the Message channel.
    # Never from the chat session (``from_chat``): its reply is not the run
    # taking the task — the ACK would flip a delivered task to in_progress
    # behind the run's back (round-2 review r1 S3).
    if not from_chat:
        from app.services.task_lifecycle import apply_ack_handshake
        apply_ack_handshake(session, task, agent)

    # A chat reply is stored as ``chat_reply`` (round-3 code review r1 S3):
    # as a plain ``message`` it was the run's sign of life for the watchdogs
    # (``task_evidence.last_real_activity_at``), so "how far are you?" on a
    # hanging run pushed the silent-card alarm back. Shown like a message.
    stored_type = (
        CHAT_REPLY_COMMENT_TYPE
        if from_chat and payload.comment_type in CHAT_REPLY_COMMENT_TYPES
        else payload.comment_type
    )
    comment = TaskComment(
        task_id=task_id,
        author_type="agent",
        author_agent_id=agent.id,
        comment_type=stored_type,
        content=payload.content,
    )
    session.add(comment)
    if not from_chat:
        # Run liveness (watchdogs read it); a chat reply is no sign of the run.
        agent.last_task_activity_at = utcnow()
        session.add(agent)

    # ── Resolution Auto-Promote ──────────────────────────────────────────
    # When an agent writes a "resolution" comment but the task is still
    # in_progress:
    # → subtasks go straight to done (review runs at the phase level)
    # → root tasks go to review (agent forgot to send PATCH)
    auto_promoted = False
    # Phase 8 BUG-01: agent.auto_promote_on_resolution=False suppresses both
    # auto-promote paths (here + task_runner.py:771). Default True preserves
    # single-step worker safety-net (Cody/Rex/Sparky); deployer is False per
    # Migration 0092 data step.
    if (
        payload.comment_type == "resolution"
        and task.status == "in_progress"
        and (task.assigned_agent_id == agent.id or agent.is_board_lead)
        and agent.auto_promote_on_resolution
    ):
        if getattr(agent, "comm_v2", False):
            # Interaction Model 2.0 (§3.3/§8.1): comm_v2 agents drive their own
            # lifecycle via `mc finish` — no silent auto-promote. Nudge instead.
            from app.services.messaging import maybe_post_finish_nudge
            await maybe_post_finish_nudge(session, task)
        else:
            old_status = task.status
            # Subtasks go straight to done (review runs at the phase level).
            # skip_review automation tasks also go straight to done — they must
            # never enter the review gate (live bug 2026-07-18: X-Trends scheduled
            # job kept landing at Boss). human_review_required stays a HARD GATE:
            # even with skip_review, a task routed to Mark still goes to review.
            _skip_review_direct = (
                getattr(task, "skip_review", False)
                and not getattr(task, "human_review_required", None)
            )
            if task.parent_task_id is not None or _skip_review_direct:
                task, _ = await lock_and_set(session, task.id, "done", actor="agent")
                task.completed_at = utcnow()
                # See task_lifecycle.execute_review_decision for why "done"
                # resets the sticky dispatch_intent label.
                task.dispatch_intent = "root"
                task.updated_at = utcnow()
                session.add(task)
                auto_promoted = True
            else:
                from app.services.task_lifecycle import review_card_would_self_dispatch
                if review_card_would_self_dispatch(task, agent):
                    # This IS already a review assignment (dispatch_intent ==
                    # "review_handoff") — a resolution comment here is the
                    # reviewer signalling "I'm done", not a developer handing
                    # off new work. Auto-promoting would spawn a SECOND
                    # review_handoff at a different reviewer (#6e828ffc).
                    # Leave the card in_progress and say so, instead of
                    # silently no-op'ing (a stuck card nobody notices) or
                    # promoting anyway.
                    session.add(TaskComment(
                        task_id=task.id, author_type="system",
                        comment_type="system_notify",
                        content=(
                            "**Auto-Promote uebersprungen.** " + (
                                "Diese Karte ist bereits eine Review-Zuweisung "
                                "(dispatch_intent=review_handoff) — die "
                                "resolution-Meldung wird als Review-Abschluss "
                                "gelesen, nicht als neue Abgabe. Nutze `mc "
                                "review approve|reject` fuer deine Entscheidung "
                                "(siehe #6e828ffc)."
                            )
                        ),
                    ))
                else:
                    task, _ = await lock_and_set(session, task.id, "review", actor="agent")
                    task.updated_at = utcnow()
                    session.add(task)
                    auto_promoted = True
            if auto_promoted:
                # Prevent stale dispatch_attempt_id (audit trail).
                from app.services.dispatch_attempt_audit import clear_dispatch_attempt_id
                await clear_dispatch_attempt_id(
                    session, task,
                    caller="agent_comment",
                    reason="resolution_auto_promote",
                )
                logger.info(
                    "Resolution-Auto-Promote: %s schrieb resolution-Kommentar → Task '%s' in_progress→%s",
                    agent.name, task.title[:60], task.status,
                )

    # ── Fulfill report-back contract ──────────────────────────────
    # When the Board Lead posts a report_back comment → contract fulfilled
    if (
        payload.comment_type == "report_back"
        and agent.is_board_lead
        and task.report_back_required
        and task.report_back_status == "pending"
    ):
        task.report_back_status = "sent"
        task.updated_at = utcnow()
        session.add(task)
        logger.info(
            "Report-back contract fulfilled by %s for task '%s'",
            agent.name, task.title[:60],
        )

    await session.commit()
    await session.refresh(comment)

    # Side effects after auto-promote (outside the transaction)
    if auto_promoted:
        new_status = task.status  # "done" for subtasks, "review" for root tasks
        # Activity Event
        await emit_event(
            session, "task.status_changed",
            f"Auto-Promote: {agent.name} resolution-Kommentar → {new_status}",
            board_id=board_id, task_id=task.id, agent_id=agent.id,
            detail={"old_status": "in_progress", "new_status": new_status, "auto_promoted": True},
        )

        # Active-Task Tracking
        from app.services.task_lifecycle import update_agent_active_task
        await update_agent_active_task(session, agent.id, task, new_status, "in_progress")

        # Review handoff: only for review (subtasks go straight to done).
        # Mirror the PATCH routers' human_review_required gate (tasks.py,
        # agent_task_status.py) — unconditionally calling handle_review_handoff
        # here dispatched an agent reviewer even for tasks routed to Mark /
        # a vertical review-hook (e.g. bench_studio: burns frontier tokens on
        # a review nobody wants, and skips the task_review_hooks that would
        # otherwise finalize the task straight to done — review-hook fix,
        # 2026-07-15).
        if new_status == "review":
            if not getattr(task, "human_review_required", None):
                from app.services.task_lifecycle import handle_review_handoff
                await handle_review_handoff(session, task, board_id, developer=agent)
            else:
                from app.services.task_lifecycle import handle_human_review_handoff
                await handle_human_review_handoff(session, task, board_id, developer=agent)

    # ── Lead escalation (Fix A): the lead decides the blocker is an
    # operator case → stage 2 right away (approval + Telegram), without
    # waiting for the triage window.
    if (
        payload.comment_type == "escalate_to_operator"
        and task.status == "blocked"
    ):
        from app.services.blocker_triage import escalate_blocker_to_operator
        if not is_lead_agent(agent):
            logger.info(
                "escalate_to_operator ignored: %s is not a lead", agent.name,
            )
        else:
            try:
                await escalate_blocker_to_operator(
                    session, task=task, reason="lead_escalated",
                )
            except Exception as e:
                logger.warning(
                    "Lead escalation failed for task %s: %s", task.id, e,
                )

    # Phase Approval Workflow: phase_approved / phase_rewrite_request trigger parent action
    if (
        payload.comment_type in ("phase_approved", "phase_rewrite_request")
        and task.delegation_type == "phase_approval"
        and agent.is_board_lead
    ):
        from app.services.task_lifecycle import handle_phase_approval_decision
        try:
            await handle_phase_approval_decision(
                session, task, agent,
                comment_type=payload.comment_type,
                comment_content=payload.content,
            )
        except Exception as e:
            logger.warning(
                "Phase approval decision failed for task %s: %s",
                task.id, e,
            )

    # Phase 29: RPC notification to the assigned agent removed.
    # The comment is already persisted via session.add(comment); the target
    # agent's cli-bridge poll.sh picks it up on the next tick via
    # GET /agent/me/comments. This makes delivery runtime-agnostic.

    # ── Reflection triage (2026-09-11) — replaces the old automatic
    # reflection → agent memory pipeline (Phase B, 2026-04-11).
    #
    # BEFORE: every `reflection` comment landed UNFILTERED as
    # BoardMemory(memory_type='lesson') in the vault — 81 lessons in 2 days,
    # without evidence and duplicated (operator, 11.09.2026). NOW: a
    # `reflection` comment on its own creates NO memory any more. Only when
    # the lead then answers explicitly with `reflection_verdict`/Urteil=uebernehmen
    # is a BoardMemory entry created — with a source. `ablehnen` and
    # `spaeter` stay as a visible comment but write nothing to
    # board_memory/vault. See _handle_reflection_verdict.
    if payload.comment_type == "reflection_verdict" and reflection_verdict is not None:
        await _handle_reflection_verdict(session, task, agent, reflection_verdict)

    # Bug 9 (2026-05-13): when an agent posts a default `message` comment on
    # a task assigned to someone else (e.g. Boss writes a briefing to
    # Sparky), we warn — `message` is NOT in DELIVERABLE_SYSTEM_TYPES, so
    # the worker never sees it via /me/poll. Instead of failing silently we
    # return a `delivery_hint` in the response — the `mc` CLI renders it.
    from fastapi.encoders import jsonable_encoder
    response = jsonable_encoder(comment)
    if (
        payload.comment_type == "message"
        and task.assigned_agent_id
        and task.assigned_agent_id != agent.id
    ):
        response["delivery_hint"] = (
            "The worker does not get this `message` comment via /me/poll — "
            "it is classified as a routine note/audit. For briefings "
            "on existing tasks use `mc comment handoff \"...\"`, "
            "for new subtasks `mc delegate`."
        )
    return response


def _extract_reflection_lesson(content: str) -> str:
    """Extracts the lesson part from a reflection comment.

    The reflection format's single source of truth is `app.constants`:
    `REFLECTION_REQUIRED_FIELDS`. The last entry is the lesson field —
    the first "meaningful" word variant of it (plus a few synonyms) is
    used as a regex anchor. If the operator ever renames it
    ("Lektion"/"Erkenntnis"/...), the extraction script follows
    automatically. The fallback remains "last 40% of the text".
    """
    import re as _re
    if not content:
        return ""
    from app.constants import REFLECTION_REQUIRED_FIELDS
    # Keyword pool: first word of the lesson field + English synonyms,
    # case-insensitive.
    _last_field = REFLECTION_REQUIRED_FIELDS[-1] if REFLECTION_REQUIRED_FIELDS else "Lesson"
    _primary = _re.sub(r"[^\wäöüÄÖÜ].*$", "", _last_field) or "Lesson"
    _keywords = sorted({_primary.lower(), "lesson", "erkenntnis", "learning", "lektion"})
    _kw_pattern = "|".join(_re.escape(k) for k in _keywords)

    # Case 1: Markdown section with a lesson header
    lines = content.splitlines()
    for i, line in enumerate(lines):
        if _re.match(rf"^\s*#+\s*({_kw_pattern})", line, _re.I):
            tail_lines = []
            for tl in lines[i + 1:]:
                if _re.match(r"^\s*#+\s", tl):
                    break
                tail_lines.append(tl)
            return "\n".join(tail_lines).strip()
    # Case 2: free text with "Lesson:" or equivalent
    m = _re.search(rf"(?i)\*{{0,2}}({_kw_pattern})[:\s]+\*{{0,2}}([^\n#][\s\S]*?)(?:\n#|\Z)", content)
    if m:
        return m.group(2).strip()
    # Case 3: fallback — take the last 40% as the likely lesson
    cut = int(len(content) * 0.6)
    tail = content[cut:].strip()
    return tail if len(tail) >= 20 else ""


# ── Reflection triage (2026-09-11) ───────────────────────────────────────────
#
# Replaces the earlier "every reflection automatically becomes a lesson"
# pipeline. Operator decision, 11.09.2026: 81 lessons in 2 days — without
# evidence, duplicated and unrated, they dilute the memory exactly when it
# comes back as a hit in the next dispatch. From now on the lead rates EVERY
# reflection with EXACTLY ONE of three verdicts — only "uebernehmen" (adopt)
# may create a BoardMemory(memory_type='lesson'); "ablehnen" (reject, with
# Begruendung) and "spaeter" (later, with Ausloeser) stay as a visible
# comment and write nothing to board_memory/vault.
# The verdict keywords are a wire format agents write (english-sweep R1).

_VERDICT_ALIASES: dict[str, str] = {
    "uebernehmen": "uebernehmen",
    "übernehmen": "uebernehmen",
    "ablehnen": "ablehnen",
    "spaeter": "spaeter",
    "später": "spaeter",
}


def _parse_reflection_verdict(content: str) -> dict:
    """Parses a `reflection_verdict` comment body into a structured verdict.

    Expected format (one line per field, order doesn't matter)::

        Urteil: uebernehmen|ablehnen|spaeter
        Quelle: <Karte/Kommentar/Datei>   (required for uebernehmen)
        Begruendung: <Text>               (required for ablehnen)
        Ausloeser: <Text>                 (required for spaeter)

    Raises ValueError with a German, actionable message when the verdict is
    missing/unknown or its companion field is missing — the router turns
    this into a 400 so a sloppy triage is never stored (D-01/D-02 of this
    task: no verdict → no memory entry, no exceptions).
    """
    import re as _re

    if not content or not content.strip():
        raise ValueError(
            "reflection_verdict ist leer. Format: 'Urteil: uebernehmen|ablehnen|spaeter' "
            "plus Quelle/Begruendung/Ausloeser."
        )

    m = _re.search(r"(?im)^\s*urteil\s*:\s*(\S+)", content)
    raw_verdict = m.group(1).strip(".,;:").lower() if m else ""
    if raw_verdict not in _VERDICT_ALIASES:
        raise ValueError(
            "reflection_verdict braucht eine Zeile 'Urteil: uebernehmen|ablehnen|spaeter'. "
            f"Erkannt: {m.group(1) if m else '(keine)'}"
        )
    verdict = _VERDICT_ALIASES[raw_verdict]

    def _field(name_pattern: str) -> str:
        fm = _re.search(rf"(?im)^\s*(?:{name_pattern})\s*:\s*(.+)$", content)
        return fm.group(1).strip() if fm else ""

    quelle = _field("quelle")
    begruendung = _field("begruendung|begründung")
    ausloeser = _field("ausloeser|auslöser")

    if verdict == "uebernehmen" and not quelle:
        raise ValueError(
            "Urteil 'uebernehmen' braucht eine Zeile 'Quelle: <Karte/Kommentar/Datei>' "
            "— sonst landet die Lesson ohne Beleg im Vault."
        )
    if verdict == "ablehnen" and not begruendung:
        raise ValueError(
            "Urteil 'ablehnen' braucht eine Zeile 'Begruendung: <Text>' — sonst kommt "
            "derselbe Vorschlag beim naechsten Mal wieder."
        )
    if verdict == "spaeter" and not ausloeser:
        raise ValueError(
            "Urteil 'spaeter' braucht eine Zeile 'Ausloeser: <wenn X eintritt>' — sonst "
            "verschwindet der Vorschlag im Nichts."
        )

    return {
        "verdict": verdict,
        "quelle": quelle,
        "begruendung": begruendung,
        "ausloeser": ausloeser,
    }


async def _handle_reflection_verdict(
    session: AsyncSession, task: Task, agent: Agent, verdict: dict,
) -> None:
    """Applies a Lead's reflection verdict.

    This is the ONLY code path left that may write a
    BoardMemory(memory_type='lesson') from a reflection. 'ablehnen' and
    'spaeter' are audit-only by design — the reflection_verdict comment
    itself (already persisted by the caller before this runs) IS the
    record: a rejection stays visible so the same suggestion isn't
    re-proposed, and 'spaeter' stays visible with its named trigger. Only
    a real memory-layer would need more than that, and that's explicitly
    out of scope here.
    """
    if verdict["verdict"] != "uebernehmen":
        logger.info(
            "Reflection triage: verdict '%s' for task '%s' — no BoardMemory entry.",
            verdict["verdict"], task.title[:60],
        )
        return

    # author_type != "system" excludes auto_memory.record_task_completion's
    # own comment_type="reflection" telemetry comment (auto_memory.py), which
    # lands AFTER the agent's reflection at task-completion time — exactly
    # when this triage runs. Without the filter, "desc().first()" picks the
    # telemetry text over the agent's actual reflection (PR #513 review).
    result = await session.exec(
        select(TaskComment)
        .where(TaskComment.task_id == task.id)
        .where(TaskComment.comment_type == "reflection")
        .where(TaskComment.author_type != "system")
        .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
    )
    reflection = result.first()
    if not reflection or not (reflection.content or "").strip():
        logger.warning(
            "Reflection triage: verdict 'uebernehmen' for task '%s' without a "
            "reflection comment — no BoardMemory entry.",
            task.title[:60],
        )
        return

    if board_memory_write_skipped("reflection_verdict"):
        return

    lesson_text = _extract_reflection_lesson(reflection.content)
    if not lesson_text or len(lesson_text) < 20:
        lesson_text = reflection.content[:500]

    lesson_memory = BoardMemory(
        board_id=task.board_id,
        agent_id=reflection.author_agent_id,  # agent-scoped → agent layer in Qdrant
        title=f"Lesson: {task.title[:60]}",
        content=f"{lesson_text}\n\n**Quelle:** {verdict['quelle']}",
        memory_type="lesson",
        source=agent.name,  # the triaging lead, not the reflecting agent
        tags=["triaged", "uebernehmen"],
        auto_generated=False,  # triggered by a (human or agent) verdict, not blindly automatic
    )
    session.add(lesson_memory)
    await session.commit()
    await session.refresh(lesson_memory)
    try:
        from app.services.memory_indexing import index_memory
        await index_memory(lesson_memory)
    except Exception as e:
        logger.warning("Reflection triage: index_memory failed: %s", e)
    logger.info(
        "Reflection triage: lead %s adopted the reflection for '%s' (source: %s)",
        agent.name, task.title[:60], verdict["quelle"],
    )
