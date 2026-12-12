import logging
import uuid
from datetime import datetime, timedelta

from app.utils import create_tracked_task, ensure_aware, utcnow

from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, field_validator
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import select

from app.auth import Role, require_role, require_user
from app.database import get_session
from app.models.agent import Agent
from app.models.board import Board
from app.models.task import Task, TaskComment, TaskDependency, TaskEvent
from app.models.tag import Tag, TagAssignment

logger = logging.getLogger(__name__)
from app.services.activity import emit_event
from app.services.dispatch import auto_dispatch_task
from app.services.sse import broadcast
from app.services.task_state import lock_and_set


# Single Source of Truth — imported from task_status.py
from app.task_status import VALID_TRANSITIONS, STATUS_LABELS, check_children_complete


async def _enforce_board_rules(
    session: AsyncSession,
    board_id: uuid.UUID,
    task: Task,
    new_status: str,
    *,
    agent: "Agent | None" = None,
):
    """Check board workflow rules + status transitions.

    ADR-023 Note: The mandatory reflection is NOT enforced here. This is the
    User/UI-auth variant — the operator can manually close a task via the UI
    (e.g. when taking over the work or cleaning up an aborted task).
    The mandatory reflection is an agent responsibility and is only checked in
    `agent_scoped._enforce_board_rules` (PATCH via agent token).
    If the operator manually closes a task, that's a deliberate opt-out of
    the learning loop.
    """
    board = await session.get(Board, board_id)
    if not board:
        return

    # Rule 1: check valid status transitions
    current = task.status
    allowed = set(VALID_TRANSITIONS.get(current, set()))

    # Operator cleanup: on the User/UI-auth path (agent is None) a failed task
    # may be closed directly as done or aborted. VALID_TRANSITIONS keeps
    # failed → inbox only for agents (they must re-open + rework); Mark closing
    # a dead task from the UI is a deliberate opt-out of the learning loop
    # (see docstring). Only widens the User path, never the agent path.
    operator_closing_failed = agent is None and current == "failed"
    if operator_closing_failed:
        allowed |= {"done", "aborted"}

    if new_status not in allowed:
        from_label = STATUS_LABELS.get(current, current)
        to_label = STATUS_LABELS.get(new_status, new_status)
        # 409 + structured dict, not 400 + prose (PR #478 review, B2
        # Nebenbefund): this is the same "invalid_transition" shape
        # lock_and_set() raises, so a client going through either write path
        # (this operator PATCH, or the lock_and_set() call sites) can tell
        # "lost a race / attempted an invalid transition" apart from a real
        # error the same way — see task_state.py's docstring on incident #477.
        raise HTTPException(
            status_code=409,
            detail={
                "error": "invalid_transition",
                "current_status": current,
                "expected": new_status,
                "allowed": sorted(allowed),
                "message": f"Invalid status transition: {from_label} → {to_label}",
            },
        )

    # Rule 2: parent/child integrity — parent must not become done while children are open
    if new_status == "done":
        children_ok, children_detail = await check_children_complete(task.id, session)
        if not children_ok:
            raise HTTPException(status_code=400, detail=children_detail)

    # Rule 2b: human_review_required is a HARD GATE on done — independent of
    # the board's require_review_before_done flag. A task explicitly routed
    # to Mark must not be closeable by skipping review/user_test.
    # Exception: operator closing a failed task IS Mark performing the review.
    if new_status == "done" and task.status not in ("review", "user_test") \
            and not operator_closing_failed:
        if getattr(task, "human_review_required", None):
            raise HTTPException(
                status_code=400,
                detail="Task erfordert Human-Review (Mark) bevor es auf Done gesetzt werden kann",
            )

    # Rule 3: task must go through review before it can be set to done
    # Exception: parent tasks with all subtasks done (review happened at subtask level)
    # Exception: operator closing a failed task (deliberate cleanup opt-out).
    if board.require_review_before_done and not operator_closing_failed:
        if new_status == "done" and task.status not in ("review", "user_test"):
            subtask_result = await session.exec(
                select(Task).where(Task.parent_task_id == task.id)
            )
            subtasks = subtask_result.all()
            is_completed_parent = subtasks and all(s.status == "done" for s in subtasks)
            if not is_completed_parent:
                raise HTTPException(
                    status_code=400,
                    detail="Task muss zuerst durch Review bevor es auf Done gesetzt werden kann",
                )

    # Rule 3: blocker approval guard — blocked → in_progress only if no approval pending
    if new_status == "in_progress" and task.status == "blocked":
        from app.models.approval import Approval
        pending_approval = (await session.exec(
            select(Approval).where(
                Approval.task_id == task.id,
                Approval.action_type == "blocker_decision",
                Approval.status == "pending",
            )
        )).first()
        if pending_approval:
            raise HTTPException(
                status_code=403,
                detail="Task hat ein offenes Blocker-Approval. Warte auf die Entscheidung des Operators.",
            )

    # Rule 4: only the board lead may change the status (only relevant for agents)
    if board.only_lead_can_change_status and agent is not None:
        if not agent.is_board_lead:
            raise HTTPException(
                status_code=403,
                detail="Nur der Board Lead darf den Task-Status aendern",
            )

router = APIRouter(prefix="/api/v1", tags=["tasks"])


class TaskCreate(BaseModel):
    title: str
    description: str | None = None
    status: str = "inbox"
    priority: str = "medium"
    task_type: str = "story"
    project_id: uuid.UUID | None = None
    parent_task_id: uuid.UUID | None = None
    assigned_agent_id: uuid.UUID | None = None
    due_at: datetime | None = None
    # Pre-dispatch gating (Phase 1 systemic orchestration)
    dispatch_phase: Literal["planning", "ready"] | None = None
    # Delegation contract (Phase 1.5)
    delegation_type: str | None = None
    branch_name: str | None = None
    target_url: str | None = None
    acceptance_criteria: str | None = None
    requires_auth: bool = False
    source_task_id: uuid.UUID | None = None
    triggered_by_deliverable_id: uuid.UUID | None = None
    expected_content: str | None = None
    # Completion contract
    report_back_required: bool = False
    report_back_channel: str | None = None
    report_back_chat_id: str | None = None
    report_back_requirements: str | None = None
    # Credentials (plaintext in → stored encrypted)
    credentials: str | None = None
    credential_id: uuid.UUID | None = None
    # Requester / origin tracking
    requester_channel: str | None = None  # "telegram" | "discord" | "web" | "agent"
    requester_id: str | None = None       # chat ID, user ID, or agent UUID
    # Operator intake (Phase 2 — primarily for root/intake tasks)
    intake_mode: Literal["quick", "structured"] | None = None
    request_kind: Literal["code_change", "content_create", "research", "browser_task", "credential_task", "mixed"] | None = None
    desired_output: str | None = None
    scope_out: str | None = None
    risk_notes: str | None = None
    reference_urls: list[str] | None = None
    reference_notes: str | None = None
    approval_policy: Literal["never", "on_plan", "on_execution", "on_publish", "on_sensitive_action", "always"] | None = None
    autonomy_level: Literal["advise_only", "draft_only", "execute_low_risk", "execute_with_approval_on_risk", "manual_dispatch_required"] | None = None
    publish_allowed: bool | None = None
    needs_browser: bool | None = None
    credential_consent: bool | None = None
    e2e_test_required: bool | None = None
    human_review_required: bool | None = None
    blocker_to_operator: bool | None = None
    # Skip review gate — scheduler/automated tasks don't need a review stage.
    # Matches Task.skip_review (models/task.py) enforced in work_context.py.
    skip_review: bool = False
    # Fields restored after review FB-2 (2026-04-21) — they exist on
    # Task model but had been dropped from TaskCreate schema, so the UI
    # was sending them and pydantic silently discarded them.
    phase_id: uuid.UUID | None = None
    use_separate_repo: bool | None = None  # deprecated — repo_id (ADR-052)
    repo_id: uuid.UUID | None = None  # registry repo for ad-hoc tasks (ADR-052)
    defer_dispatch: bool = False
    # ADR-053: True when the client still uploads reference files after the
    # create — auto-dispatch would otherwise overtake the uploads and the
    # agent brief would have no references. The client promotes explicitly afterwards.
    # planner_mode was removed by Migration 0071; accept+ignore here so
    # older UI code doesn't trigger a 422 while the deprecation finishes.
    planner_mode: str | None = None


class TaskUpdate(BaseModel):
    title: str | None = None
    description: str | None = None
    status: str | None = None
    priority: str | None = None
    task_type: str | None = None
    project_id: uuid.UUID | None = None
    assigned_agent_id: uuid.UUID | None = None
    due_at: datetime | None = None
    sort_order: int | None = None
    # PR link for the card (e.g. recorded by whoever opens the PR for a head
    # branch) — lets the PR merge monitor close the card once it merges.
    # GitHub pull-request URLs only; pr_number is derived from it.
    pr_url: str | None = None

    @field_validator("pr_url")
    @classmethod
    def _validate_pr_url(cls, v: str | None) -> str | None:
        if v is None:
            return v
        from app.services.pr_merge_monitor import parse_pr_url

        if parse_pr_url(v) is None:
            raise ValueError("pr_url must be https://github.com/<owner>/<repo>/pull/<n>")
        return v.strip()


class TaskReorderItem(BaseModel):
    id: uuid.UUID
    sort_order: int
    status: str | None = None


class CommentCreate(BaseModel):
    content: str
    author_type: str = "user"
    author_agent_id: uuid.UUID | None = None
    # Bug 4 (2026-05-13): comment_type was not declared here — Pydantic
    # silently dropped the field and the DB default "message" took over, even
    # when the user explicitly wanted to send feedback/handoff/etc. The
    # validator uses the same SoT as the agent-scoped POST (REL-01 pattern).
    comment_type: str = "message"

    @field_validator("comment_type")
    @classmethod
    def _validate_comment_type(cls, v: str) -> str:
        from app.comment_types import ALL_COMMENT_TYPES

        if v not in ALL_COMMENT_TYPES:
            valid = sorted(ALL_COMMENT_TYPES)
            raise ValueError(f"Ungueltiger comment_type: '{v}'. Gueltig: {valid}")
        return v

    @field_validator("content")
    @classmethod
    def _validate_content(cls, v: str) -> str:
        # Defense-in-depth against JSON-envelope content (Bug 2026-05-17).
        # See app/comment_types.py:validate_comment_content for rationale.
        from app.comment_types import validate_comment_content

        return validate_comment_content(v)


# Priority ordering for task queries
PRIORITY_ORDER = {"critical": 4, "high": 3, "medium": 2, "low": 1}


@router.get("/boards/{board_id}/tasks/{task_id}/hierarchy")
async def get_task_hierarchy(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Task hierarchy: parent, children, report-back, credentials, requester."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    # Parent
    parent = None
    if task.parent_task_id:
        p = await session.get(Task, task.parent_task_id)
        if p:
            parent = {
                "id": str(p.id),
                "title": p.title,
                "status": p.status,
                "priority": p.priority,
            }

    # Children
    children_result = await session.exec(
        select(Task).where(Task.parent_task_id == task_id).order_by(Task.sort_order)
    )
    children = [
        {
            "id": str(c.id),
            "title": c.title,
            "status": c.status,
            "priority": c.priority,
        }
        for c in children_result.all()
    ]

    # Report-Back
    report_back = None
    if task.report_back_required:
        report_back = {
            "required": task.report_back_required,
            "channel": task.report_back_channel,
            "status": task.report_back_status,
            "requirements": task.report_back_requirements,
        }

    # Requester
    requester = None
    if task.requester_channel:
        requester = {
            "channel": task.requester_channel,
            "id": task.requester_id,
        }

    return {
        "parent": parent,
        "children": children,
        "report_back": report_back,
        "has_credentials": task.credentials_encrypted is not None,
        "requester": requester,
    }


@router.get("/boards/{board_id}/tasks/pipeline")
async def get_pipeline(
    board_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Pipeline view: tasks grouped by status with agent info."""
    # Load all active tasks (not done)
    active_result = await session.exec(
        select(Task).where(
            Task.board_id == board_id,
            Task.status != "done",
        ).order_by(Task.updated_at.desc())
    )
    active_tasks = active_result.all()

    # Just count done
    done_result = await session.exec(
        select(Task).where(Task.board_id == board_id, Task.status == "done")
    )
    done_count = len(done_result.all())

    failed_count = sum(1 for t in active_tasks if t.status == "failed")

    # Build agent map
    agent_ids = {t.assigned_agent_id for t in active_tasks if t.assigned_agent_id}
    agent_map: dict[str, dict] = {}
    if agent_ids:
        agents_result = await session.exec(
            select(Agent).where(Agent.id.in_(agent_ids))  # type: ignore[attr-defined]
        )
        for a in agents_result.all():
            agent_map[str(a.id)] = {"name": a.name, "emoji": a.emoji or "🤖"}

    # Check dependencies: which tasks have unfulfilled deps?
    blocked_dep_tasks: set[str] = set()
    if active_tasks:
        from app.models.task import TaskDependency
        dep_result = await session.exec(
            select(TaskDependency).where(
                TaskDependency.task_id.in_([t.id for t in active_tasks])  # type: ignore[attr-defined]
            )
        )
        deps = dep_result.all()
        for dep in deps:
            dep_task = await session.get(Task, dep.depends_on_task_id)
            if dep_task and dep_task.status != "done":
                blocked_dep_tasks.add(str(dep.task_id))

    # Load tags for all active tasks
    tag_map: dict[str, list[dict]] = {}
    if active_tasks:
        tag_result = await session.exec(
            select(Tag.name, Tag.color, TagAssignment.task_id).join(
                TagAssignment, TagAssignment.tag_id == Tag.id
            ).where(
                TagAssignment.task_id.in_([t.id for t in active_tasks])  # type: ignore[union-attr]
            )
        )
        for row in tag_result.all():
            tid = str(row[2])
            tag_map.setdefault(tid, []).append({"name": row[0], "color": row[1]})

    # Group and sort by status (prio desc, updated desc)
    def sort_key(t: Task) -> tuple:
        return (-PRIORITY_ORDER.get(t.priority, 2), -(t.updated_at.timestamp() if t.updated_at else 0))

    pipeline: dict[str, list] = {"inbox": [], "in_progress": [], "review": [], "user_test": [], "waiting": [], "blocked": [], "failed": [], "aborted": []}
    for t in sorted(active_tasks, key=sort_key):
        if t.status not in pipeline:
            continue
        entry = {
            "id": str(t.id),
            "title": t.title,
            "priority": t.priority,
            "parent_task_id": str(t.parent_task_id) if t.parent_task_id else None,
            "agent": agent_map.get(str(t.assigned_agent_id)) if t.assigned_agent_id else None,
            "has_blocked_deps": str(t.id) in blocked_dep_tasks,
            "dispatched_at": t.dispatched_at.isoformat() if t.dispatched_at else None,
            "tags": tag_map.get(str(t.id), []),
            "review_decision": t.review_decision,
            "dispatch_phase": t.dispatch_phase,
        }
        pipeline[t.status].append(entry)

    return {
        "pipeline": pipeline,
        "done_count": done_count,
        "failed_count": failed_count,
    }


@router.get("/boards/{board_id}/tasks")
async def list_tasks(
    board_id: uuid.UUID,
    status: str | None = Query(None),
    agent_id: uuid.UUID | None = Query(None),
    project_id: uuid.UUID | None = Query(None),
    parent_task_id: uuid.UUID | None = Query(None),
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    query = select(Task).where(Task.board_id == board_id)
    if status:
        query = query.where(Task.status == status)
    if agent_id:
        query = query.where(Task.assigned_agent_id == agent_id)
    if project_id:
        query = query.where(Task.project_id == project_id)
    if parent_task_id:
        # Load subtasks of a specific task
        query = query.where(Task.parent_task_id == parent_task_id)
    query = query.order_by(Task.sort_order, Task.created_at)
    result = await session.exec(query)
    tasks = result.all()

    # Compute last_activity_at: max(started_at, updated_at, last comment).
    # A chat session's reply is no sign of the run (round-5 r1 S1): "how far
    # are you?" on a hanging card must not turn its red "no activity" clock
    # back to 0 — same rule as the watchdogs (comment_types.NOT_ACTIVITY_…).
    task_ids = [t.id for t in tasks if t.status == "in_progress"]
    last_comment_map: dict[uuid.UUID, datetime] = {}
    if task_ids:
        from sqlalchemy import func as sa_func
        from app.comment_types import activity_comment_filter
        comment_query = (
            select(TaskComment.task_id, sa_func.max(TaskComment.created_at).label("last_comment"))
            .where(TaskComment.task_id.in_(task_ids), activity_comment_filter())  # type: ignore[union-attr]
            .group_by(TaskComment.task_id)
        )
        comment_result = await session.exec(comment_query)  # type: ignore[arg-type]
        for row in comment_result.all():
            last_comment_map[row[0]] = row[1]

    # Load tags for all tasks
    list_tag_map: dict[str, list[dict]] = {}
    if tasks:
        tag_result = await session.exec(
            select(Tag.name, Tag.color, TagAssignment.task_id).join(
                TagAssignment, TagAssignment.tag_id == Tag.id
            ).where(
                TagAssignment.task_id.in_([t.id for t in tasks])  # type: ignore[union-attr]
            )
        )
        for row in tag_result.all():
            tid = str(row[2])
            list_tag_map.setdefault(tid, []).append({"name": row[0], "color": row[1]})

    # Who delivered a card that waits for review or is done: the hand-off
    # clears/moves assigned_agent_id on purpose, the status history keeps it.
    from app.services.task_delivery import delivery_fields, find_deliverers
    deliverers = await find_deliverers(session, tasks)

    enriched = []
    for t in tasks:
        data = t.model_dump()
        data.update(delivery_fields(deliverers, t.id))
        if t.status == "in_progress":
            candidates = [ts for ts in [t.started_at, t.updated_at] if ts]
            last_comment = last_comment_map.get(t.id)
            if last_comment:
                candidates.append(last_comment)
            data["last_activity_at"] = max(candidates).isoformat() if candidates else None
        else:
            data["last_activity_at"] = None
        data["tags"] = list_tag_map.get(str(t.id), [])
        enriched.append(data)

    return enriched


@router.post("/boards/{board_id}/tasks", status_code=status.HTTP_201_CREATED)
async def create_task(
    board_id: uuid.UUID,
    payload: TaskCreate,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    if payload.task_type not in ("story", "bug", "revision", "chore"):
        raise HTTPException(status_code=422, detail=f"Invalid task_type: {payload.task_type}")

    # Closed-parent guard: no new children under a done/failed root.
    # A parent on review gets reopened (see below), not blocked.
    if payload.parent_task_id:
        parent_for_guard = await session.get(Task, payload.parent_task_id)
        if parent_for_guard and parent_for_guard.status in ("done", "failed"):
            raise HTTPException(
                422,
                f"Parent-Task ist bereits {parent_for_guard.status}. "
                "Neue Arbeit muss als eigener Task geplant werden.",
            )
        # Parent reopen: if the parent is waiting on review and a new subtask is
        # added, the parent must go back to in_progress — otherwise it stays stuck
        # in review while new work runs below (phase-approval deadlock).
        if parent_for_guard and parent_for_guard.status == "review":
            from app.services.task_lifecycle import reopen_parent_for_new_subtask
            await reopen_parent_for_new_subtask(
                session, payload.parent_task_id, new_subtask_title=payload.title,
            )

    # ── Delegation contract guard (Phase 1.5) — also applies to dashboard/API ──
    if payload.delegation_type:
        from app.services.delegation_contracts import validate_delegation_contract
        _inherited_creds_user = False
        if not payload.credentials and payload.parent_task_id:
            _parent_for_creds = await session.get(Task, payload.parent_task_id)
            _inherited_creds_user = bool(_parent_for_creds and _parent_for_creds.credentials_encrypted)
        contract_fields = {
            "branch_name": payload.branch_name,
            "target_url": payload.target_url,
            "acceptance_criteria": payload.acceptance_criteria,
            "credentials": payload.credentials or ("__inherited__" if _inherited_creds_user else None),
            "requires_auth": payload.requires_auth,
            "source_task_id": payload.source_task_id,
            "description": payload.description,
        }
        hard_errors, _warnings = validate_delegation_contract(payload.delegation_type, contract_fields)
        if hard_errors:
            raise HTTPException(
                status_code=422,
                detail=f"Delegation Contract '{payload.delegation_type}' nicht erfuellt: "
                       + "; ".join(hard_errors),
            )

    # Registry repo choice (ADR-052): exists + active?
    if payload.repo_id:
        from app.models.repo import Repo
        chosen_repo = await session.get(Repo, payload.repo_id)
        if not chosen_repo or not chosen_repo.is_active:
            raise HTTPException(
                status_code=400,
                detail="repo_id verweist auf kein aktives Registry-Repo",
            )

    # `planner_mode` is accepted for UI backward compat but has no
    # Task-model column (removed in Migration 0071). Strip before passing
    # to Task(). `use_separate_repo`/`phase_id` DO exist on the model
    # and flow through normally.
    task_data = payload.model_dump(exclude={"credentials", "credential_id", "planner_mode", "defer_dispatch"})

    # Encrypt credentials if present
    if payload.credentials:
        from app.services.encryption import encrypt
        task_data["credentials_encrypted"] = encrypt(payload.credentials)

    # Reference vault credential
    if payload.credential_id:
        task_data["credential_id"] = payload.credential_id

    # project_id assignment (priority: explicit > parent > board default)
    if not payload.project_id:
        if payload.parent_task_id:
            parent = await session.get(Task, payload.parent_task_id)
            if parent and parent.project_id:
                task_data["project_id"] = parent.project_id
        if not task_data.get("project_id"):
            board_obj_for_default = await session.get(Board, board_id)
            if board_obj_for_default and board_obj_for_default.default_project_id:
                task_data["project_id"] = board_obj_for_default.default_project_id

    task = Task(board_id=board_id, created_by_user_id=current_user.id, **task_data)

    # Pre-dispatch gating: executable child work items start in planning,
    # root/container tasks remain without active gating.
    from app.config import settings as _settings
    if _settings.enable_dispatch_gating:
        is_work_item = task.parent_task_id is not None and task.assigned_agent_id is not None
        if is_work_item:
            task.dispatch_phase = "planning"
        else:
            task.dispatch_phase = None

    session.add(task)
    await session.commit()
    await session.refresh(task)

    await emit_event(
        session,
        "task.created",
        f"Task created: {task.title}",
        board_id=board_id,
        task_id=task.id,
    )

    # Auto-dispatch: assign task and send via PUSH
    # Also for pre-assigned tasks (assigned_agent_id set) — so the push gets triggered
    skip_dispatch = _settings.enable_dispatch_gating and task.dispatch_phase == "planning"
    # ADR-053: the client is about to upload reference files — do not
    # start yet, or the dispatch overtakes the uploads and the brief
    # has no references. The client calls POST .../promote afterwards.
    if payload.defer_dispatch:
        skip_dispatch = True
    board_obj = await session.get(Board, board_id)
    if board_obj and board_obj.auto_dispatch_enabled and not skip_dispatch:
        if await _leave_unassigned_for_operator(session, task):
            return task
        create_tracked_task(auto_dispatch_task(task.id, board_id))

    return task


async def _leave_unassigned_for_operator(session: AsyncSession, task: Task) -> bool:
    """ADR-085 §4/§5: True = do NOT auto-dispatch this UI/API task.

    auto_dispatch_task() hands an unassigned card to find_dispatch_target(),
    i.e. the board lead (repo workspace prepared, card queued for it). In
    quiet mode new work goes to a short-lived head instead, so a card created
    without an agent stays unassigned in the inbox. Explicitly assigned cards
    are never held back. settings.lead_auto_assign_effective() decides: an
    explicit LEAD_AUTO_ASSIGN_NEW_TASKS wins, unset follows heads_enabled (no
    heads → nothing would pick the card up → old lead-first path). The
    dispatch core itself is unchanged. The feed event is written once per card
    (the UI retries POST .../dispatch on upload errors).
    """
    from app.config import settings as _settings
    from app.models.activity import ActivityEvent
    if task.assigned_agent_id is not None or _settings.lead_auto_assign_effective():
        return False
    already = (await session.exec(
        select(ActivityEvent.id).where(
            ActivityEvent.task_id == task.id,
            ActivityEvent.event_type == "task.left_unassigned",
        ).limit(1)
    )).first()
    if already is not None:
        return True
    await emit_event(
        session,
        "task.left_unassigned",
        f"Task '{task.title}' bleibt ohne Agent — keine automatische Zuweisung an den Board Lead",
        board_id=task.board_id,
        task_id=task.id,
        detail={"reason": "lead_auto_assign_disabled", "adr": "ADR-085"},
    )
    return True


# ── Reorder (must come BEFORE {task_id} routes) ─────────────────────────────

@router.patch("/boards/{board_id}/tasks/reorder")
async def reorder_tasks(
    board_id: uuid.UUID,
    items: list[TaskReorderItem],
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    for item in items:
        task = await session.get(Task, item.id)
        if task and task.board_id == board_id:
            task.sort_order = item.sort_order
            if item.status and item.status != task.status:
                await _enforce_board_rules(session, board_id, task, item.status)
                from app.services.task_lifecycle import record_task_event
                await record_task_event(
                    session, task.id, task.status, item.status,
                    changed_by="user", reason="reorder",
                    actor_user_id=current_user.id,
                    actor_label=current_user.preferred_name or current_user.name,
                )
                task.status = item.status
            task.updated_at = utcnow()
            session.add(task)
    await session.commit()
    return {"updated": len(items)}


# ── Task Run Control (Stop/Resume) ──────────────────────────────────────────
# IMPORTANT: registered before the {task_id} catch-all (router ordering)


# ── Review Decision (User-scoped) ─────────────────────────────────────────


class ReviewDecisionBody(BaseModel):
    decision: str  # "approve" | "request_changes" | "hold"
    comment: str

    @classmethod
    def validate_decision(cls, v: str) -> str:
        if v not in ("approve", "request_changes", "hold"):
            raise ValueError("decision must be approve, request_changes, or hold")
        return v


@router.post("/boards/{board_id}/tasks/{task_id}/review")
async def user_review_decision(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    body: ReviewDecisionBody,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Explicit review decision by operator."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    if not body.comment or not body.comment.strip():
        raise HTTPException(status_code=422, detail="comment is required")
    if body.decision not in ("approve", "request_changes", "hold"):
        raise HTTPException(status_code=422, detail="decision must be approve, request_changes, or hold")

    from app.services.task_lifecycle import execute_review_decision
    await execute_review_decision(
        session, task, board_id, body.decision, body.comment,
        actor_user_id=current_user.id,
    )
    return {"status": "ok", "decision": body.decision}


# ── Pre-Dispatch Gating: Promote (User-only) ─────────────────────────────


@router.post("/boards/{board_id}/tasks/{task_id}/dispatch")
async def dispatch_deferred_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Run the deferred dispatch for tasks created with defer_dispatch
    (ADR-053: reference uploads first, then send off)."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.status != "inbox" or task.dispatched_at is not None:
        raise HTTPException(
            status_code=409,
            detail=f"Task ist nicht mehr dispatchbar (Status '{task.status}')",
        )
    if await _leave_unassigned_for_operator(session, task):
        return {"status": "left_unassigned", "task_id": str(task.id)}
    create_tracked_task(auto_dispatch_task(task.id, task.board_id))
    return {"status": "dispatch_triggered", "task_id": str(task.id)}


@router.post("/boards/{board_id}/tasks/{task_id}/promote")
async def promote_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Promote child task from planning to ready — triggers dispatch.

    User/Operator only. No Agent-Promote in Phase 1.
    Only executable work items (parent_task_id set, assigned_agent_id set).
    """
    from app.config import settings as _settings
    if not _settings.enable_dispatch_gating:
        raise HTTPException(status_code=409, detail="Dispatch gating is not enabled")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    from app.services.dispatch_gating import promote_task_to_ready
    task = await promote_task_to_ready(task, session)

    # Trigger dispatch
    create_tracked_task(auto_dispatch_task(task.id, task.board_id))

    return task


# ── Task Run Control (Stop/Resume) ────────────────────────────────────────


class StopRunPayload(BaseModel):
    reason: str = ""


@router.post("/boards/{board_id}/tasks/{task_id}/stop")
async def stop_task_run_endpoint(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: StopRunPayload = StopRunPayload(),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Stop an active task run. Only for tasks with an active run (admin only)."""
    from app.services.operations import stop_task_run
    task = await stop_task_run(
        session, task_id, str(current_user.id), payload.reason,
        actor_user_id=current_user.id,
        actor_label=current_user.preferred_name or current_user.name,
    )
    return task


@router.post("/boards/{board_id}/tasks/{task_id}/resume")
async def resume_task_run_endpoint(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Release a stopped task again (admin only)."""
    from app.services.operations import resume_task_run
    task = await resume_task_run(
        session, task_id, str(current_user.id),
        actor_user_id=current_user.id,
        actor_label=current_user.preferred_name or current_user.name,
    )
    return task


# ── Task Deliverables (User-facing) ──────────────────────────────────────────

@router.get("/boards/{board_id}/tasks/{task_id}/deliverables")
async def list_task_deliverables(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    include_subtasks: bool = False,
    depth: int = 2,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """User-facing: all deliverables of a task.

    Query params:
      include_subtasks: If true, deliverables of all descendant subtasks
          (recursive up to `depth`) are included — each gets
          `source_task_id`, `source_task_title`, `source_depth` for UI
          grouping. This lets orchestrator parent tasks see the whole
          tree at a glance.
      depth: Max subtask depth (1=direct children, 2=grandchildren). Default 2,
          max 5 as a response-size guard.
    """
    from app.models.deliverable import TaskDeliverable
    from sqlmodel import col as _col

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    effective_depth = max(1, min(int(depth or 2), 5))

    # task_id -> (title, depth) via BFS
    task_meta: dict[uuid.UUID, tuple[str, int]] = {task_id: (task.title or "", 0)}
    if include_subtasks:
        current_level = [task_id]
        for d in range(1, effective_depth + 1):
            if not current_level:
                break
            children_result = await session.exec(
                select(Task).where(_col(Task.parent_task_id).in_(current_level))
            )
            children = list(children_result.all())
            next_level: list[uuid.UUID] = []
            for child in children:
                if child.id not in task_meta:
                    task_meta[child.id] = (child.title or "", d)
                    next_level.append(child.id)
            current_level = next_level

    result = await session.exec(
        select(TaskDeliverable)
        .where(_col(TaskDeliverable.task_id).in_(list(task_meta.keys())))
        .order_by(TaskDeliverable.created_at.desc())  # type: ignore[union-attr]
    )
    deliverables = result.all()

    # Resolve agent names
    agent_ids = {d.agent_id for d in deliverables}
    agent_map: dict[str, str] = {}
    if agent_ids:
        from app.models.agent import Agent as AgentModel
        agents_result = await session.exec(
            select(AgentModel).where(AgentModel.id.in_(agent_ids))  # type: ignore[attr-defined]
        )
        for a in agents_result.all():
            agent_map[str(a.id)] = a.name

    def _serialize(d: TaskDeliverable) -> dict:
        source_title, source_depth = task_meta.get(d.task_id, ("", 0))
        row = {
            "id": str(d.id),
            "task_id": str(d.task_id),
            "agent_id": str(d.agent_id),
            "agent_name": agent_map.get(str(d.agent_id)),
            "deliverable_type": d.deliverable_type,
            "title": d.title,
            "path": d.path,
            "description": d.description,
            "content": d.content,
            "scope": d.scope,
            "tags": d.tags,
            "is_pinned": d.is_pinned,
            "is_reusable": d.is_reusable,
            "git_commit_hash": d.git_commit_hash,
            "created_at": str(d.created_at),
        }
        if include_subtasks:
            row["source_task_id"] = str(d.task_id)
            row["source_task_title"] = source_title
            row["source_depth"] = source_depth
        return row

    return [_serialize(d) for d in deliverables]


# ── Admin Deliverable Create (HERM-11/F4 — Plan 26-04) ───────────────────
#
# Mirrors agent_scoped.py:1260 (agent-scoped POST) but uses admin JWT auth
# so MCP tools (mc-mcp.py mc_register_deliverable) and the UI can register
# deliverables without an agent token. Same payload schema, same path-
# prefix validator (incl. HERM-14 host-form support), same response shape.
# agent_id is NULL for admin-created rows — the model column was made
# nullable in migration 0098 to allow this.

class AdminDeliverableCreate(BaseModel):
    """Admin-scoped deliverable create payload — superset of agent's DeliverableCreate."""
    deliverable_type: Literal["screenshot", "file", "url", "artifact", "document", "data", "video"]
    title: str
    path: str | None = None
    description: str | None = None
    content: str | None = None
    scope: str = "task"
    tags: list[str] | None = None
    is_pinned: bool = False
    is_reusable: bool = False
    git_commit: bool = False  # accepted for API symmetry; ignored on admin path (no agent context)


@router.post(
    "/boards/{board_id}/tasks/{task_id}/deliverables",
    status_code=status.HTTP_201_CREATED,
)
async def admin_create_task_deliverable(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: AdminDeliverableCreate,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Admin-scoped deliverable create. Mirrors agent_scoped.py POST but uses
    User auth (JWT) so MCP tools and UI can post deliverables without an
    agent token. agent_id is NULL on rows created here. Used by Hermes via
    MCP after Plan 26-04 (HERM-11/F4)."""
    import os as _os_admin
    from app.models.deliverable import TaskDeliverable

    # Title validation (mirrors agent-scoped DeliverableCreate.title_not_empty)
    title = (payload.title or "").strip()
    if not title:
        raise HTTPException(status_code=422, detail="title darf nicht leer sein")
    if len(title) > 500:
        raise HTTPException(status_code=422, detail="title max 500 Zeichen")

    if payload.scope not in ("task", "phase", "project"):
        raise HTTPException(status_code=422, detail="scope muss task | phase | project sein")

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found in board")

    if payload.deliverable_type in ("document", "data") and not (
        payload.content and payload.content.strip()
    ):
        raise HTTPException(
            status_code=400,
            detail=(
                f"deliverable_type='{payload.deliverable_type}' requires inline 'content' "
                "(Markdown/Text)."
            ),
        )

    from app.services.deliverable_paths import validate_deliverable_path
    validate_deliverable_path(payload.path, payload.content, task_id)

    deliverable = TaskDeliverable(
        task_id=task_id,
        agent_id=None,  # Admin-created — no agent context (model nullable since 0098)
        deliverable_type=payload.deliverable_type,
        title=title,
        path=payload.path,
        description=payload.description,
        content=payload.content,
        scope=payload.scope,
        tags=payload.tags,
        is_pinned=payload.is_pinned,
        is_reusable=payload.is_reusable,
        git_commit_hash=None,
    )
    session.add(deliverable)
    await session.commit()
    await session.refresh(deliverable)

    logger.info(
        "Deliverable created (admin): task=%s user=%s type=%s title='%s' scope=%s",
        task_id, getattr(current_user, "email", "?"),
        payload.deliverable_type, title[:60], payload.scope,
    )

    # Phase A vault-as-brain: enqueue wrapper sync. Same pattern as the
    # agent-scoped create endpoint — best-effort, errors stay inside the
    # background task and never propagate to the admin caller.
    from app.routers.agent_scoped import _sync_deliverable_to_vault_bg as _sync_bg
    background_tasks.add_task(_sync_bg, deliverable.id)

    return {
        "id": str(deliverable.id),
        "task_id": str(deliverable.task_id),
        "agent_id": None,
        "deliverable_type": deliverable.deliverable_type,
        "title": deliverable.title,
        "path": deliverable.path,
        "scope": deliverable.scope,
        "is_pinned": deliverable.is_pinned,
        "created_at": str(deliverable.created_at),
        "git_commit_hash": None,
    }


async def _resolve_deliverable_fs_path(
    deliverable,
    session: AsyncSession,
    *,
    target: str = "container",
) -> str | None:
    """Thin wrapper → ``fs_service.resolve_deliverable``.

    The translation logic (runtime-aware slug injection, host-form mapping,
    sidecar handling) lives in the single ``fs_service`` resolver now. Kept as
    a module-local name so the deliverable endpoints below stay unchanged.
    """
    from app.services.fs_service import resolve_deliverable

    return await resolve_deliverable(deliverable, session, target=target)


@router.get("/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/image")
async def get_deliverable_image(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    deliverable_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Serve the image file of a screenshot deliverable."""
    import os
    from fastapi.responses import FileResponse
    from app.models.deliverable import TaskDeliverable

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    deliverable = await session.get(TaskDeliverable, deliverable_id)
    if not deliverable or deliverable.task_id != task_id:
        raise HTTPException(status_code=404, detail="Deliverable not found")

    if deliverable.deliverable_type != "screenshot":
        raise HTTPException(status_code=400, detail="Only screenshot deliverables have images")

    resolved = await _resolve_deliverable_fs_path(deliverable, session)
    if not resolved:
        raise HTTPException(status_code=404, detail="No path set or unresolvable")
    if ".." in deliverable.path:
        raise HTTPException(status_code=400, detail="Invalid path")

    clean_path = os.path.realpath(resolved)
    if not os.path.isfile(clean_path):
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(
        clean_path,
        media_type="image/png",
        headers={"Cache-Control": "public, max-age=3600"},
    )


# Pydantic model for the open endpoint (used in Task 3)
class _OpenDeliverableBody(BaseModel):
    reveal: bool = False
    subpath: str | None = None


@router.get("/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/file")
async def get_deliverable_file(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    deliverable_id: uuid.UUID,
    subpath: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Serve any file of a deliverable (with optional subpath for dir deliverables)."""
    import mimetypes
    import os
    from fastapi.responses import FileResponse
    from app.models.deliverable import TaskDeliverable

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    deliverable = await session.get(TaskDeliverable, deliverable_id)
    if not deliverable or deliverable.task_id != task_id:
        raise HTTPException(status_code=404, detail="Deliverable not found")

    resolved = await _resolve_deliverable_fs_path(deliverable, session)
    if not resolved:
        raise HTTPException(status_code=404, detail="No path set or unresolvable")
    if ".." in deliverable.path:
        raise HTTPException(status_code=400, detail="Invalid path")

    root_real = os.path.realpath(resolved)

    if subpath is not None:
        if ".." in subpath:
            raise HTTPException(status_code=400, detail="Invalid subpath")
        target = os.path.realpath(os.path.join(root_real, subpath))
        if not (target == root_real or target.startswith(root_real + os.sep)):
            raise HTTPException(status_code=400, detail="Subpath escapes root")
    else:
        target = root_real

    if not os.path.isfile(target):
        raise HTTPException(status_code=404, detail="File not found on disk")

    media_type, _ = mimetypes.guess_type(target)
    if not media_type:
        media_type = "application/octet-stream"

    return FileResponse(
        target,
        media_type=media_type,
        headers={"Cache-Control": "no-cache"},
    )


@router.post("/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/open")
async def open_deliverable(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    deliverable_id: uuid.UUID,
    body: _OpenDeliverableBody,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Open a file or directory with the native macOS app (open -R = Finder reveal).

    Only for a viewer at the MC host (403 otherwise), and a failing open is a
    502 — never ``{"ok": true}`` for nothing (``services/host_open.py``)."""
    import os
    from app.models.deliverable import TaskDeliverable
    from app.services.host_open import open_on_host_or_502, require_host_viewer

    require_host_viewer(request)

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    deliverable = await session.get(TaskDeliverable, deliverable_id)
    if not deliverable or deliverable.task_id != task_id:
        raise HTTPException(status_code=404, detail="Deliverable not found")

    # Existence check in the backend container (where we can read).
    resolved_container = await _resolve_deliverable_fs_path(deliverable, session, target="container")
    if not resolved_container:
        raise HTTPException(status_code=404, detail="No path set or unresolvable")
    if ".." in deliverable.path:
        raise HTTPException(status_code=400, detail="Invalid path")

    root_real = os.path.realpath(resolved_container)

    if body.subpath is not None:
        if ".." in body.subpath:
            raise HTTPException(status_code=400, detail="Invalid subpath")
        target = os.path.realpath(os.path.join(root_real, body.subpath))
        if not (target == root_real or target.startswith(root_real + os.sep)):
            raise HTTPException(status_code=400, detail="Subpath escapes root")
    else:
        target = root_real

    if not os.path.exists(target):
        raise HTTPException(status_code=404, detail="Path not found on disk")

    # For the host helper (macOS `open`) we need the REAL host path,
    # not the container mount path. Mapping /deliverables/ → ${HOME}/.mc-deliverables.
    resolved_host = await _resolve_deliverable_fs_path(deliverable, session, target="host")
    if not resolved_host:
        # Legacy/absolute host paths: fall back to container path
        resolved_host = resolved_container
    host_root_real = os.path.realpath(resolved_host) if resolved_host.startswith(("/Users/", "/tmp/", "/var/")) else resolved_host
    if body.subpath is not None:
        host_target = os.path.join(host_root_real, body.subpath)
    else:
        host_target = host_root_real

    # The HOST path goes to `open` (directly on a Mac, via the host helper
    # from Docker) — never the container mount path.
    await open_on_host_or_502(host_target, reveal=body.reveal)
    return {"ok": True}


@router.get("/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/directory")
async def list_deliverable_directory(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    deliverable_id: uuid.UUID,
    subpath: str | None = None,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """List the directory contents of a deliverable (for the directory browser)."""
    import os
    from app.models.deliverable import TaskDeliverable

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    deliverable = await session.get(TaskDeliverable, deliverable_id)
    if not deliverable or deliverable.task_id != task_id:
        raise HTTPException(status_code=404, detail="Deliverable not found")

    resolved = await _resolve_deliverable_fs_path(deliverable, session)
    if not resolved:
        raise HTTPException(status_code=404, detail="No path set or unresolvable")
    if ".." in deliverable.path:
        raise HTTPException(status_code=400, detail="Invalid path")

    root_real = os.path.realpath(resolved)

    if not os.path.isdir(root_real):
        raise HTTPException(status_code=400, detail="Deliverable path is not a directory")

    if subpath is not None:
        if ".." in subpath:
            raise HTTPException(status_code=400, detail="Invalid subpath")
        target = os.path.realpath(os.path.join(root_real, subpath))
        if not (target == root_real or target.startswith(root_real + os.sep)):
            raise HTTPException(status_code=400, detail="Subpath escapes root")
    else:
        target = root_real

    if not os.path.isdir(target):
        raise HTTPException(status_code=404, detail="Directory not found")

    entries = []
    try:
        for entry in sorted(os.scandir(target), key=lambda e: (not e.is_dir(), e.name.lower())):
            size: int | None = None
            if entry.is_file():
                try:
                    size = entry.stat().st_size
                except OSError:
                    pass
            entries.append({
                "name": entry.name,
                "type": "directory" if entry.is_dir() else "file",
                "size": size,
            })
    except PermissionError:
        raise HTTPException(status_code=403, detail="Permission denied")

    return {
        "root_path": root_real,
        "current_path": subpath if subpath is not None else "",
        "entries": entries,
    }


# ── Task Workspace (User-facing, read-only browser over task.workspace_path) ─

@router.get("/boards/{board_id}/tasks/{task_id}/workspace/list")
async def list_task_workspace(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    subpath: str = "",
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """List a task workspace directory for the Workspace tab.

    Returns ``exists: false`` (200, not 404) whenever ``workspace_path`` is
    unset or the directory has since vanished — the frontend renders a hint
    instead of an error in that case.
    """
    from dataclasses import asdict
    from app.services import task_workspace_files
    from app.services.fs_service import FsAccessError, FsNotFound

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        exists, entries = task_workspace_files.list_workspace(task.workspace_path, subpath)
    except FsAccessError:
        raise HTTPException(status_code=400, detail="Invalid path")
    except FsNotFound:
        raise HTTPException(status_code=404, detail="Not found")

    if not exists:
        return {"exists": False, "subpath": "", "entries": []}
    return {"exists": True, "subpath": subpath, "entries": [asdict(e) for e in entries]}


@router.get("/boards/{board_id}/tasks/{task_id}/workspace/content")
async def get_task_workspace_content(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    subpath: str,
    download: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Stream a single file out of a task's workspace (preview or download)."""
    import mimetypes
    from fastapi.responses import FileResponse
    from app.services import task_workspace_files
    from app.services.fs_service import FsAccessError, FsNotFound

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    try:
        target = task_workspace_files.resolve_workspace_file(task.workspace_path, subpath)
    except FsAccessError:
        raise HTTPException(status_code=400, detail="Invalid path")
    except FsNotFound:
        raise HTTPException(status_code=404, detail="Not found")

    mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(
        path=str(target),
        media_type=mime,
        filename=target.name if download else None,
        headers={"X-Content-Type-Options": "nosniff"},
    )


# ── Checklist (User-facing, read-only) ───────────────────────────────────────

@router.get("/boards/{board_id}/tasks/{task_id}/checklist")
async def get_task_checklist(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """User reads a task's checklist (read-only, for UI)."""
    from app.models.checklist import TaskChecklistItem

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task nicht gefunden")

    result = await session.exec(
        select(TaskChecklistItem)
        .where(TaskChecklistItem.task_id == task_id)
        .order_by(TaskChecklistItem.sort_order)
    )
    return result.all()


@router.get("/boards/{board_id}/tasks/{task_id}/model-wait")
async def get_task_model_wait(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Is this not-yet-started task waiting for its agent's MODEL? For the
    task card (follow-up to ADR-097, delivered is not working): an assigned
    ``inbox`` task is either delivered and waiting for the model's first
    answer, or held because the model does not answer. Same decision the
    poll and the ACK ladder use (``runtime_readiness``, cached, fail-open,
    local runtimes included) — but a read: no timeline note.

    ``applies`` is false for every other task; the card then shows nothing."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task nicht gefunden")
    result = {"applies": False, "delivered": False, "ready": True,
              "runtime": None, "reason": None}
    if task.status != "inbox" or task.assigned_agent_id is None:
        return result
    agent = await session.get(Agent, task.assigned_agent_id)
    if agent is None:
        return result
    from app.models.runtime import Runtime
    from app.services.runtime_readiness import runtime_ready_for_agent

    runtime = await session.get(Runtime, agent.runtime_id) if agent.runtime_id else None
    delivered = task.dispatched_at is not None
    runtime_name = runtime.display_name if runtime else None
    # Pool hygiene: the gate awaits Redis and maybe an HTTP probe — release
    # the read transaction first (read phase, nothing uncommitted).
    await session.commit()
    ready, reason = await runtime_ready_for_agent(
        agent, session, include_local=True, notify=False,
    )
    result.update(
        applies=True, delivered=delivered, ready=bool(ready),
        runtime=runtime_name, reason=reason,
    )
    return result


@router.get("/boards/{board_id}/tasks/{task_id}/git-info")
async def get_task_git_info_endpoint(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Git status of a task for UI display."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task nicht gefunden")

    if not task.workspace_path:
        return {
            "branch": None,
            "last_commit": None,
            "uncommitted": False,
            "ahead": 0,
            "workspace_path": None,
        }

    from app.services.git_service import git_service
    # Only the task's own commits: what its branch adds over the base, or —
    # working on the base branch itself — what came after the task started.
    info = await git_service.get_task_git_info(
        task.workspace_path,
        branch_name=task.branch_name,
        since=task.started_at or task.dispatched_at,
    )
    info["workspace_path"] = task.workspace_path

    # Attach repo metadata from the project
    if task.project_id:
        from app.models.board import Project as ProjectModel
        project = await session.get(ProjectModel, task.project_id)
        if project:
            info["repo_url"] = project.github_repo_url
            info["repo_name"] = project.github_repo_name

    return info


@router.get("/boards/{board_id}/tasks/{task_id}/git-diff")
async def get_task_git_diff_endpoint(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    commit: str,
    current_user=Depends(require_user),
    session: AsyncSession = Depends(get_session),
):
    """Git diff for a single commit from the task workspace."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task nicht gefunden")

    if not task.workspace_path:
        raise HTTPException(status_code=404, detail="Kein Workspace gefunden")

    from app.services.git_service import git_service
    try:
        diff = await git_service.get_commit_diff(task.workspace_path, commit)
    except RuntimeError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return diff


# ── Single Task CRUD ─────────────────────────────────────────────────────────

@router.get("/boards/{board_id}/tasks/{task_id}")
async def get_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")
    from app.services.task_delivery import delivery_fields, find_deliverers
    data = task.model_dump()
    data.update(delivery_fields(await find_deliverers(session, [task]), task.id))
    return data


@router.patch("/boards/{board_id}/tasks/{task_id}")
async def update_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: TaskUpdate,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    updates = payload.model_dump(exclude_none=True)

    if "task_type" in updates and updates["task_type"] not in ("story", "bug", "revision", "chore"):
        raise HTTPException(status_code=422, detail=f"Invalid task_type: {updates['task_type']}")

    # Re-fetch under lock_task() before reading old_status / validating: task
    # was loaded above only for the 404 check, and a concurrent writer may
    # have committed a status change since. Without this, old_status and
    # _enforce_board_rules() below validate against a stale identity-map
    # copy (PR #478 review, B1/B2) — same bug, this endpoint's write path.
    if "status" in updates:
        from app.services.task_state import lock_task
        locked_task = await lock_task(session, task_id)
        if locked_task is None:
            raise HTTPException(status_code=404, detail="Task not found")
        task = locked_task

    old_status = task.status
    old_assigned = task.assigned_agent_id

    # Check board rules before status is changed
    if "status" in updates:
        await _enforce_board_rules(session, board_id, task, updates["status"])

    if "pr_url" in updates:
        from app.services.pr_merge_monitor import parse_pr_url

        updates["pr_number"] = parse_pr_url(updates["pr_url"])[2]

    for k, v in updates.items():
        setattr(task, k, v)

    # Auto-set timestamps on status transitions
    if "status" in updates:
        new_status = updates["status"]
        if new_status == "inbox":
            # Back to inbox = reset the dispatch cycle
            task.dispatched_at = None
            task.ack_at = None
            task.started_at = None
            # Reset run_control: otherwise an old 'stopped' flag stays stuck,
            # the task gets dispatched again, the agent works, but isn't
            # allowed to switch to review -> deadlock.
            task.run_control = None
            # hold_reason is free text set by mc hold (agent_task_status.py)
            # and normally cleared by mc release. A direct PATCH status=inbox
            # bypasses that verb, so without this the reason string survives
            # as a phantom justification for a hold that no longer exists
            # (PR #533 Nacharbeit, Warning 1).
            task.hold_reason = None
        elif old_status == "inbox" and task.run_control == "manual_hold":
            # C2 (PR #533 Nacharbeit Runde 3, Rex review W1): an operator
            # PATCH overriding a held card (e.g. inbox -> in_progress,
            # bypassing `mc release`) left run_control=manual_hold and
            # hold_reason in place. The card then ran, but every subsequent
            # agent status update (review/blocker/...) hit the run_control
            # 409 guard in task_lifecycle.py for a hold the operator just
            # overrode and can no longer see — a deadlock the agent cannot
            # escape (`mc release` only accepts status=inbox, not this
            # card's new status). Overriding the lead's hold is fine — the
            # operator is allowed to — it just must not leave the card
            # running under a lock nothing can lift. The check reads
            # run_control=="manual_hold" specifically, not "not None" —
            # not as a deliberate exclusion of "stopped" among two live
            # possibilities, but because "stopped" structurally can't reach
            # this branch at all: stop_task_run (operations.py) always sets
            # status="blocked" together with run_control="stopped", so a
            # stopped task never has old_status=="inbox" for this elif to
            # see in the first place. Only mc hold (agent-scoped, on an
            # inbox card) produces the inbox+manual_hold combination this
            # branch exists for. Nit (PR #533 Nacharbeit, review card
            # 041bee7c): an earlier version of this comment framed the
            # narrowing as a deliberate choice to defer to operations.py's
            # own resume path for "stopped" — that implied a live case this
            # elif was choosing not to touch, when in fact none exists.
            task.run_control = None
            task.hold_reason = None

        if new_status == "in_progress" and old_status != "in_progress":
            # F2 fix (Plan 26-03): first-set-wins. Re-opens (review→in_progress,
            # blocked→in_progress) preserve the original started_at for accurate
            # Cycle Time analytics. Only set when currently NULL.
            if task.started_at is None:
                task.started_at = utcnow()
            task.ack_at = utcnow()  # ACK — manual or via UI
        elif new_status == "done" and old_status != "done":
            task.completed_at = utcnow()
            # See task_lifecycle.execute_review_decision for why "done"
            # resets the sticky dispatch_intent label.
            task.dispatch_intent = "root"

    # Log task event (event sourcing)
    if "status" in updates:
        from app.services.task_lifecycle import record_task_event, clear_spawn_tracking
        await record_task_event(
            session, task.id, old_status, updates["status"],
            changed_by="user", reason="manual_update",
            actor_user_id=current_user.id,
            actor_label=current_user.preferred_name or current_user.name,
        )
        # Clear spawn tracking on terminal/inactive status
        if updates["status"] in ("done", "failed", "blocked", "inbox"):
            clear_spawn_tracking(task)
            from app.services.dispatch_attempt_audit import clear_dispatch_attempt_id
            await clear_dispatch_attempt_id(
                session, task,
                caller="user_task_update",
                reason=f"status_to_{updates['status']}",
            )

        # Free the port on done/failed
        if updates["status"] in ("done", "failed") and task.workspace_port:
            task.workspace_port = None

        # Auto-unassign on failed/blocked → prevents a cancel loop in
        # agent_poll. See apply_terminal_unassign() docs.
        from app.services.task_lifecycle import apply_terminal_unassign
        await apply_terminal_unassign(session, task, updates["status"])

    # ── Approval cleanup: supersede obsolete approvals ────
    if "status" in updates:
        from app.services.approval_cleanup import cleanup_obsolete_approvals
        await cleanup_obsolete_approvals(session, task.id, updates["status"], board_id)

    task.updated_at = utcnow()
    session.add(task)
    await session.commit()
    await session.refresh(task)

    # Vertical hooks (e.g. bench_studio
    # artifact collection) — no-op if no vertical is registered (stripped public
    # release). Hooks self-filter (run_task_done_hooks swallows hook errors);
    # the old `and task.pipeline_id` gate starved non-pipeline verticals.
    if "status" in updates and updates["status"] == "done":
        from app.verticals import hooks as vertical_hooks
        await vertical_hooks.run_task_done_hooks(session, task)
        await session.commit()
        await session.refresh(task)
        # Mark the chat room done (channel-neutral, ADR-072; Telegram:
        # `✓ …` only on the task's own ad-hoc topic, never project/parent).
        from app.services.chat_rooms import handle_task_done
        await handle_task_done(session, task)

    # Auto-trigger: notify agent when a task is assigned
    if "assigned_agent_id" in updates and task.assigned_agent_id != old_assigned:
        # Notify the old agent: task withdrawn (Phase 29: via TaskComment)
        if old_assigned:
            old_agent = await session.get(Agent, old_assigned)
            if old_agent:
                msg = (
                    f"REASSIGNED: Task \"{task.title}\" wurde dir entzogen.\n"
                    f"STOPPE sofort alle Arbeiten an diesem Task.\n"
                    f"Task-ID: {task.id}\n\n"
                    f"**Aktion:** Beende sofort alle Arbeiten an diesem Task. "
                    f"Lies deinen letzten Checkpoint-Kommentar fuer eventuelle andere offene Tasks."
                )
                session.add(TaskComment(
                    task_id=task.id,
                    author_type="system",
                    content=msg,
                    comment_type="reassignment_notice",
                ))

        # New agent = new dispatch cycle → reset old tracking data
        task.dispatched_at = None
        task.ack_at = None
        task.dispatch_intent = "manual_redispatch"
        from app.services.task_lifecycle import clear_spawn_tracking
        clear_spawn_tracking(task)
        from app.services.dispatch_attempt_audit import clear_dispatch_attempt_id
        await clear_dispatch_attempt_id(
            session, task,
            caller="user_task_update", reason="manual_reassign",
        )
        agent = await session.get(Agent, task.assigned_agent_id)

        # Operational controls guard
        from app.services.operations import check_dispatch_allowed
        _dispatch_allowed = True
        if agent:
            allowed, reason = await check_dispatch_allowed(task, agent, session)
            if not allowed:
                logger.info("Manual re-dispatch blocked: '%s' — %s", task.title, reason)
                from app.services.operations import UPDATE_DRAIN_REASON
                # An MC update only holds the dispatch back: auto_dispatch_task
                # records it and the drain's catch-up delivers it afterwards.
                _dispatch_allowed = reason == UPDATE_DRAIN_REASON

        # Phase 29: Re-dispatch via auto_dispatch_task (cli-bridge / host / claude-code
        # runtimes). Gateway-only path removed.
        session.add(task)
        await session.commit()
        await session.refresh(task)
        if _dispatch_allowed and agent:
            create_tracked_task(auto_dispatch_task(task.id, board_id))

    event_type = "task.status_changed" if "status" in updates else "task.updated"
    await emit_event(
        session,
        event_type,
        f"Task {event_type}: {task.title}",
        board_id=board_id,
        task_id=task.id,
        detail={"old_status": old_status, "new_status": task.status} if "status" in updates else None,
    )

    # ── Status-transition side effects (via TaskLifecycleService) ────────
    if "status" in updates:
        from app.services.task_lifecycle import (
            handle_review_handoff, handle_review_rejection,
            trigger_auto_memory, trigger_feedback_lesson,
        )
        new_status = updates["status"]

        # User sets task to review → find reviewer and notify via push,
        # unless the task is routed to human_review_required — then Mark
        # is the reviewer, no Rex dispatch (mirrors agent_task_status.py).
        if new_status == "review" and old_status == "in_progress":
            if not getattr(task, "human_review_required", None):
                # Author exclusion on the UI path too: the developer assigned
                # to the card (author of the submitted work) must not become
                # their own reviewer. No assignment → no known author → None
                # is correct.
                _author = (
                    await session.get(Agent, task.assigned_agent_id)
                    if task.assigned_agent_id else None
                )
                await handle_review_handoff(session, task, board_id, developer=_author)
            else:
                from app.services.task_lifecycle import handle_human_review_handoff
                await handle_human_review_handoff(session, task, board_id)

        # User rejects review → back to original developer
        # Also catch done→in_progress (re-open after accidental done)
        if new_status == "in_progress" and old_status in ("review", "done", "user_test"):
            await handle_review_rejection(session, task, board_id)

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

        # User/operator unblocks task → notify assigned agent (Phase 29: TaskComment)
        # or — B2 (W2-B, audit G3) — liveness-aware redispatch when the
        # assigned agent has gone offline meanwhile (otherwise nobody reads it).
        # Since 09.09.2026 this also covers waiting→in_progress (park via
        # `mc park` / deploy window): before, this change delivered the task
        # to NOBODY — the agent sat with an empty prompt next to its
        # in_progress task until someone restarted it (lead incident, 2 h).
        if new_status == "in_progress" and old_status in ("blocked", "waiting"):
            if task.assigned_agent_id:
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
                    # W1/W2 (Rex' review of #570): one shared criterion for
                    # all three resolve_unblock_action branches now lives in
                    # task_lifecycle.apply_unblock_notify_reset — see its
                    # docstring for the full rationale and the W1 correction.
                    # This operator PATCH never touches current_task_id
                    # itself, so the live value read on `target` above is
                    # already the pre-transition snapshot the helper needs.
                    from app.services.task_lifecycle import apply_unblock_notify_reset
                    await apply_unblock_notify_reset(
                        session, task, old_status, target.current_task_id,
                        caller="unblock_notify_tasks_router",
                    )
                    _verb = "entblockt" if old_status == "blocked" else "fortgesetzt (war zurueckgestellt)"
                    msg = (
                        f"UNBLOCKED: Dein Task \"{task.title}\" wurde {_verb}.\n\n"
                        f"Task-ID: {task.id}\n\n"
                        f"**Aktion:** Lies deinen letzten Checkpoint-Kommentar "
                        f"(GET /api/v1/agent/boards/{board_id}/tasks/{task.id}/comments) "
                        f"und arbeite sofort an diesem Task weiter."
                    )
                    session.add(TaskComment(
                        task_id=task.id,
                        author_type="system",
                        content=msg,
                        comment_type="system_notify",
                    ))
                    # Latent bug (found 09.09.2026): the last commit of this
                    # handler is BEFORE this block — the comment was never
                    # persisted, the agent never notified.
                    await session.commit()

        # Auto-memory + feedback lessons
        trigger_auto_memory(task, new_status, old_status)
        await trigger_feedback_lesson(session, task, new_status, old_status)

    # Phase start: when a parent task goes to in_progress → dispatch all inbox subtasks
    new_status = updates.get("status")
    if new_status == "in_progress" and task.parent_task_id is None:
        subtask_result = await session.exec(
            select(Task).where(
                Task.parent_task_id == task.id,
                Task.status == "inbox",
            )
        )
        subtasks = subtask_result.all()
        if subtasks:
            board = await session.get(Board, board_id)
            if board and board.auto_dispatch_enabled:
                for subtask in subtasks:
                    create_tracked_task(auto_dispatch_task(subtask.id, board_id))
                logger.info(
                    "Phase start: dispatching %d subtasks for '%s'",
                    len(subtasks),
                    task.title,
                )

    # Phase done → auto-advance to the next phase + project progress
    if new_status == "done" and task.parent_task_id is None and task.project_id:
        # Find and start the next phase
        # C2 (PR #533 Nacharbeit Runde 3, Rex review B1): a lead-held next
        # phase (run_control=manual_hold) must STOP the advance, not be
        # skipped over. `run_control.is_(None)` used to sit as a filter on
        # this query — a filter removes the held row from the result set,
        # it doesn't halt the walk, so the query happily returned the next
        # *unheld* phase after it and started that one instead (leapfrog).
        # Worse: on a later tick with the held phase's predecessor already
        # "done" again (it never changed), the same leapfrog re-fires for
        # every phase behind the hold — one `mc hold` cascades the whole
        # rest of the project into parallel in_progress. The check now runs
        # AFTER selecting the immediate next phase by sort_order: if that
        # phase is held, stop — don't look further. The phase stays
        # status="inbox" until released; the watchdog's periodic
        # _auto_advance_next_phase (task_monitor.py) then starts it on its
        # own the first tick after release.
        next_phase = (await session.exec(
            select(Task).where(
                Task.project_id == task.project_id,
                Task.parent_task_id.is_(None),  # type: ignore[attr-defined]
                Task.status == "inbox",
                Task.sort_order > task.sort_order,
            ).order_by(Task.sort_order.asc()).limit(1)
        )).first()
        if next_phase and next_phase.run_control is not None:
            next_phase = None
        if next_phase:
            from app.services.task_lifecycle import record_task_event
            await record_task_event(
                session, next_phase.id, "inbox", "in_progress",
                changed_by="system", reason="phase_auto_advance",
            )
            next_phase, _ = await lock_and_set(session, next_phase.id, "in_progress", actor="system")
            # F2 fix (Plan 26-03): first-set-wins on started_at.
            if next_phase.started_at is None:
                next_phase.started_at = utcnow()
            next_phase.updated_at = utcnow()
            session.add(next_phase)
            await session.commit()
            await emit_event(
                session, "task.phase_auto_started",
                f"Phase auto-gestartet: '{next_phase.title}'",
                board_id=board_id, task_id=next_phase.id,
            )
            # Dispatch subtasks of the new phase
            sub_result = await session.exec(
                select(Task).where(Task.parent_task_id == next_phase.id, Task.status == "inbox")
            )
            board = await session.get(Board, board_id)
            if board and board.auto_dispatch_enabled:
                for sub in sub_result.all():
                    create_tracked_task(auto_dispatch_task(sub.id, board_id))

    return task


@router.get("/boards/{board_id}/tasks/{task_id}/events")
async def get_task_events(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    limit: int = Query(50, le=200),
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Task status event history (event sourcing) — chronological."""
    from app.models.task import TaskEvent

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    result = await session.exec(
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id)
        .order_by(TaskEvent.created_at.desc())
        .limit(limit)
    )
    events = result.all()

    # Enrich with agent names
    agent_ids = {e.agent_id for e in events if e.agent_id}
    agent_name_map: dict[uuid.UUID, str] = {}
    if agent_ids:
        agents_result = await session.exec(select(Agent).where(Agent.id.in_(agent_ids)))
        agent_name_map = {a.id: a.name for a in agents_result.all()}

    return [
        {
            **e.model_dump(),
            "agent_name": agent_name_map.get(e.agent_id) if e.agent_id else None,
        }
        for e in events
    ]


# ── Task Flight Recorder ─────────────────────────────────────────────────────
#
# Correlates the event sources that already exist (they were just never
# shown together) into one chronological timeline. No new event capture,
# no new writes — pure read + merge.

TIMELINE_CAP = 500

# Window used to decide whether a "task.status_changed" ActivityEvent is a
# duplicate of a TaskEvent row (both are usually emitted from the same code
# path within milliseconds of each other) — see _has_matching_task_event().
_STATUS_CHANGE_DEDUP_WINDOW = timedelta(seconds=2)

# ActivityEvent.event_type -> coarse timeline kind. Anything not matched
# here falls back to "system". task.commented and task.created are always
# skipped (_ACTIVITY_SKIP below) — they unconditionally duplicate the
# TaskComment / created-milestone entries built from their own sources.
# task.status_changed is handled separately (see _has_matching_task_event):
# most call sites pair it with a record_task_event() TaskEvent row (skip the
# duplicate), but some (e.g. agent_comments.py resolution auto-promote) emit
# ONLY the ActivityEvent — those are kept, with kind="status_change" so they
# render identically to their TaskEvent siblings elsewhere in the timeline.
_ACTIVITY_KIND_MAP: dict[str, str] = {
    "task.auto_dispatched": "dispatch",
    "task.pull_dispatched": "dispatch",
    "task.claude_code_started": "dispatch",
    "task.cli_bridge_ready": "dispatch",
    "task.dispatch_attempt_rotated": "dispatch",
    "task.dispatch_blocked": "dispatch",
    "task.dispatch_failed": "dispatch",
    "task.dispatch_fallback": "dispatch",
    "task.dispatch_pending": "dispatch",
    "task.dispatch_queued": "dispatch",
    "task.dispatch_held_runtime_down": "dispatch",
    "task.dispatch_runtime_unsupported": "dispatch",
    "task.unblock_redispatched": "dispatch",
    "task.unblock_requeued": "dispatch",
    "task.agent_recovery": "recovery",
    "task.recovery": "recovery",
    "task.recovery_triggered": "recovery",
    "task.orphan_recovered": "recovery",
    "task.undispatched_recovery": "recovery",
    "task.blocked": "blocked",
    "task.blocked_reminder": "blocked",
    "task.dependency_zombie": "blocked",
    "task.human_review_requested": "review",
    "task.review_approved": "review",
    "task.review_decision_missing": "review",
    "task.review_escalated": "review",
    "task.review_escalation": "review",
    "task.review_handoff": "review",
    "task.review_hold": "review",
    "task.review_nudge": "review",
    "task.review_rejected": "review",
    "task.review_stuck": "review",
    "task.stuck": "stuck",
    "task.stuck_awaiting_orchestrator_close": "stuck",
    "task.auto_closed_stuck": "stuck",
    "task.late_update_rejected": "stuck",
    "task.chat_write_rejected": "stuck",
    "task.stale_update_warning": "stuck",
    "task.promoted": "promote",
    "task.promote_approval_required": "promote",
    "task.promote_manual_wait": "promote",
    "task.promote_rejected": "promote",
    "task.phase_approval_created": "phase",
    "task.phase_approved": "phase",
    "task.phase_auto_started": "phase",
    "task.phase_completed": "phase",
    "task.phase_rewrite_requested": "phase",
    "task.subtask_completed": "subtask",
    "task.parent_reopened": "subtask",
    "task.test_handoff": "handoff",
    "task.run_stopped": "system",
    "task.run_resumed": "system",
}

# Events whose title already says everything the operator needs: their
# detail dict is machine context (``action: … · status: …``) and stays in
# ``meta.detail`` only, not under the title (PR #954 review SHOULD 2).
#
_ACTIVITY_DETAIL_IN_TITLE = {"task.chat_write_rejected"}

# operator.notice of these action types (round-2 Q5, t4 S-neu-5): the detail
# repeats the title and carries the report-channel body, which stays ASCII on
# purpose (test_notice_only_escalations: "Review fuer … haengt … noetig") —
# that transliteration must not land in the operator's timeline. The matching
# task.review_stuck row already says reviewer and minutes. Other notice types
# (dispatch_escalation: reason + minutes, dependency_zombie: upstream status)
# keep their detail — it is the only place that information shows
# (PR #961 review SHOULD 2).
_NOTICE_DETAIL_IN_TITLE = {"review_stuck"}


def _activity_detail_in_title(event_type: str, detail: dict | None) -> bool:
    if event_type in _ACTIVITY_DETAIL_IN_TITLE:
        return True
    return (
        event_type == "operator.notice"
        and (detail or {}).get("action_type") in _NOTICE_DETAIL_IN_TITLE
    )

# Events whose signal is ALWAYS fully represented elsewhere in the timeline
# (task.status_changed is handled conditionally — see _has_matching_task_event).
_ACTIVITY_SKIP = {"task.commented", "task.created"}


def _truncate(text: str | None, limit: int = 300) -> str | None:
    if text is None:
        return None
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + "…"


_I18N_DETAIL_KEYS = {"i18n", "body_i18n"}


def _format_detail_dict(detail: dict | None) -> str | None:
    """Compact "key: value" rendering of an ActivityEvent.detail JSON blob
    (dispatch_failed/blocked/stuck carry their reason in here — MEDIUM 2
    review fix). Truncated like comment content; the raw dict still travels
    in full in the entry's `meta.detail` for anything that needs it.

    The ``i18n``/``body_i18n`` keys (code + params for the UI catalog) are
    machine context and never printed: the UI renders their words in the
    viewer's language."""
    if not detail:
        return None
    lines = [f"{k}: {v}" for k, v in detail.items() if k not in _I18N_DETAIL_KEYS]
    return _truncate("\n".join(lines)) if lines else None


def _activity_detail_text(event_type: str, detail: dict | None) -> str | None:
    """Display detail of an activity row in the task timeline (English
    fallback; the UI prefers the words of ``detail["i18n"]``).

    An ``operator.notice`` carries ``action_type``/``title``/``body`` for
    the report channels; its row shows the body only — never the dict
    (PR #1140 review: the German timeline showed the English title, body
    and the raw ``i18n`` dict)."""
    if _activity_detail_in_title(event_type, detail):
        return None
    if event_type == "operator.notice" and isinstance((detail or {}).get("body"), str):
        return _truncate(detail["body"])
    return _format_detail_dict(detail)


def _has_matching_task_event(
    activity_ts: datetime, activity_detail: dict | None, task_events: list["TaskEvent"]
) -> bool:
    """True if a TaskEvent row already covers this task.status_changed
    ActivityEvent (same transition, emitted within the same code path a few
    milliseconds apart) — in which case the ActivityEvent is a duplicate and
    gets skipped. False means this ActivityEvent is the ONLY record of the
    transition (e.g. the resolution auto-promote path in agent_comments.py
    calls emit_event() but never record_task_event()) and must be kept."""
    old_status = (activity_detail or {}).get("old_status")
    new_status = (activity_detail or {}).get("new_status")
    for te in task_events:
        if abs(te.created_at - activity_ts) > _STATUS_CHANGE_DEDUP_WINDOW:
            continue
        if old_status is not None and new_status is not None:
            if te.from_status == old_status and te.to_status == new_status:
                return True
        else:
            # No old/new in the detail blob to verify against — a TaskEvent
            # landed in the same instant is still the stronger signal.
            return True
    return False


@router.get("/boards/{board_id}/tasks/{task_id}/timeline")
async def get_task_timeline(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Task Flight Recorder — every recorded event for one task, merged into
    a single chronological list, so "why is this task stuck?" is answerable
    in seconds instead of grepping five tables.

    Sources (V1, all read-only, nothing new is written):
      - Task field milestones (created / dispatched / acked / blocked)
      - TaskEvent (status transitions — event sourcing)
      - ActivityEvent rows scoped to this task (dispatch/recovery/review/etc.)
      - TaskComment, all comment_types (system comments are the recovery /
        nudge / blocker markers)
    """
    from app.models.activity import ActivityEvent

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    entries: list[dict] = []

    # ── Milestones (Task field timestamps) ──────────────────────────────
    if task.created_at:
        entries.append({
            "_id": f"milestone-created-{task.id}",
            "ts": task.created_at, "source": "milestone", "kind": "created",
            "title": "Task created", "detail": None, "actor": None, "meta": None,
        })
    if task.dispatched_at:
        entries.append({
            "_id": f"milestone-dispatched-{task.id}",
            "ts": task.dispatched_at, "source": "milestone", "kind": "dispatched",
            "title": "Dispatched to agent", "detail": None, "actor": None, "meta": None,
        })
    if task.ack_at:
        entries.append({
            "_id": f"milestone-acked-{task.id}",
            "ts": task.ack_at, "source": "milestone", "kind": "acked",
            "title": "Acknowledged by agent", "detail": None, "actor": None, "meta": None,
        })
    if task.blocked_at:
        entries.append({
            "_id": f"milestone-blocked-{task.id}",
            "ts": task.blocked_at, "source": "milestone", "kind": "blocked",
            "title": "Blocked", "detail": None, "actor": None, "meta": None,
        })

    # ── Load each source capped to its own most-recent TIMELINE_CAP rows ──
    # (MEDIUM 3 review fix — these were unbounded). Safe: the final merged
    # list is also capped to TIMELINE_CAP, so no source can contribute more
    # than that many rows to the result anyway — fetching more up front was
    # pure waste (and a full-table-scan risk on a long-lived task).

    # ── TaskEvent (status transitions) ──────────────────────────────────
    task_events_result = await session.exec(
        select(TaskEvent)
        .where(TaskEvent.task_id == task_id)
        .order_by(TaskEvent.created_at.desc())
        .limit(TIMELINE_CAP)
    )
    task_events = task_events_result.all()

    # ── ActivityEvent (rich task.* signals: dispatch, recovery, review, …) ─
    activity_result = await session.exec(
        select(ActivityEvent)
        .where(ActivityEvent.task_id == task_id)
        .order_by(ActivityEvent.created_at.desc())
        .limit(TIMELINE_CAP)
    )
    activity_events = activity_result.all()

    # ── TaskComment (all types — system comments carry recovery/nudge/blocker) ─
    comments_result = await session.exec(
        select(TaskComment)
        .where(TaskComment.task_id == task_id)
        .order_by(TaskComment.created_at.desc())
        .limit(TIMELINE_CAP)
    )
    comments = comments_result.all()

    # Agent name enrichment (shared across TaskEvent + ActivityEvent + TaskComment)
    agent_ids = {e.agent_id for e in task_events if e.agent_id}
    agent_ids |= {e.agent_id for e in activity_events if e.agent_id}
    agent_ids |= {c.author_agent_id for c in comments if c.author_agent_id}
    agent_name_map: dict[uuid.UUID, str] = {}
    if agent_ids:
        agents_result = await session.exec(select(Agent).where(Agent.id.in_(agent_ids)))
        agent_name_map = {a.id: a.name for a in agents_result.all()}

    for e in task_events:
        actor = agent_name_map.get(e.agent_id) if e.agent_id else e.changed_by
        from_label = str(e.from_status).replace("_", " ")
        to_label = str(e.to_status).replace("_", " ")
        entries.append({
            "_id": str(e.id),
            "ts": e.created_at, "source": "task_event", "kind": "status_change",
            "title": f"{from_label} → {to_label}",
            "detail": e.reason, "actor": actor,
            "actor_label": e.actor_label,
            "meta": {"from_status": e.from_status, "to_status": e.to_status},
        })

    for e in activity_events:
        if e.event_type in _ACTIVITY_SKIP:
            continue
        if e.event_type == "task.status_changed":
            # MEDIUM 1 review fix: only skip when a TaskEvent already covers
            # this exact transition — some call sites (resolution
            # auto-promote) emit ONLY the ActivityEvent, and dropping those
            # unconditionally silently lost real transitions from the timeline.
            if _has_matching_task_event(e.created_at, e.detail, task_events):
                continue
            old_status = (e.detail or {}).get("old_status")
            new_status = (e.detail or {}).get("new_status")
            kind = "status_change"
            title = (
                f"{str(old_status).replace('_', ' ')} → {str(new_status).replace('_', ' ')}"
                if old_status and new_status else e.title
            )
        else:
            kind = _ACTIVITY_KIND_MAP.get(e.event_type, "system")
            title = e.title
        actor = agent_name_map.get(e.agent_id) if e.agent_id else None
        entries.append({
            "_id": str(e.id),
            "ts": e.created_at, "source": "activity_event", "kind": kind,
            "title": title,
            # MEDIUM 2 review fix: detail dict (the dispatch_failed/blocked/
            # stuck reason lives here) is no longer discarded — compact
            # "key: value" string for display, full dict in meta.detail.
            "detail": _activity_detail_text(e.event_type, e.detail),
            "actor": actor,
            "meta": {"event_type": e.event_type, "severity": e.severity, "detail": e.detail},
        })

    for c in comments:
        if c.author_agent_id:
            actor = agent_name_map.get(c.author_agent_id) or "Agent"
        elif c.author_type == "user":
            actor = "Operator"
        else:
            actor = "System"
        entries.append({
            "_id": str(c.id),
            "ts": c.created_at, "source": "comment", "kind": c.comment_type,
            "title": c.comment_type.replace("_", " ").capitalize(),
            "detail": _truncate(c.content), "actor": actor,
            "meta": None,
        })

    # ── Sort ascending, stable 3-way tiebreak (ts, source, id) ───────────
    # The id tiebreak matters for entries sharing an identical timestamp
    # (fast-path code emits several events in the same instant) — without
    # it, entries.sort()'s stability depended on insertion order alone,
    # which is an implementation detail, not a documented contract.
    _SOURCE_ORDER = {"milestone": 0, "task_event": 1, "activity_event": 2, "comment": 3}
    entries.sort(key=lambda x: (x["ts"], _SOURCE_ORDER.get(x["source"], 9), x["_id"]))

    total = len(entries)
    truncated = total > TIMELINE_CAP
    if truncated:
        # Cap keeps the most RECENT entries — the oldest are the least
        # useful for "why is this task stuck right now?" triage.
        entries = entries[-TIMELINE_CAP:]

    for entry in entries:
        del entry["_id"]

    return {
        "task": {
            "id": task.id,
            "board_id": task.board_id,
            "title": task.title,
            "status": task.status,
            "priority": task.priority,
            "assigned_agent_id": task.assigned_agent_id,
            "created_at": task.created_at,
            "dispatched_at": task.dispatched_at,
            "ack_at": task.ack_at,
            "blocked_at": task.blocked_at,
            "completed_at": task.completed_at,
        },
        "entries": entries,
        "total": total,
        "truncated": truncated,
    }


@router.get("/boards/{board_id}/tasks/{task_id}/dependencies")
async def get_task_dependencies(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Load a task's dependencies with the status of the dependent tasks."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    dep_result = await session.exec(
        select(TaskDependency).where(TaskDependency.task_id == task_id)
    )
    deps = dep_result.all()

    result = []
    for dep in deps:
        dep_task = await session.get(Task, dep.depends_on_task_id)
        if dep_task:
            result.append({
                "task_id": str(dep_task.id),
                "title": dep_task.title,
                "status": dep_task.status,
            })
    return result


@router.delete("/boards/{board_id}/tasks/{task_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_task(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    from app.models.approval import Approval
    from app.models.activity import ActivityEvent

    # 1. Subtasks: clear parent_task_id
    subtask_result = await session.exec(
        select(Task).where(Task.parent_task_id == task_id)
    )
    for sub in subtask_result.all():
        sub.parent_task_id = None
        session.add(sub)

    # 2. Delete comments
    comment_result = await session.exec(
        select(TaskComment).where(TaskComment.task_id == task_id)
    )
    for c in comment_result.all():
        await session.delete(c)

    # 3. Delete dependencies (both directions)
    dep_result = await session.exec(
        select(TaskDependency).where(
            (TaskDependency.task_id == task_id) | (TaskDependency.depends_on_task_id == task_id)
        )
    )
    for d in dep_result.all():
        await session.delete(d)

    # 4. Delete tag assignments
    tag_result = await session.exec(
        select(TagAssignment).where(TagAssignment.task_id == task_id)
    )
    for t in tag_result.all():
        await session.delete(t)

    # 5. Delete approvals
    approval_result = await session.exec(
        select(Approval).where(Approval.task_id == task_id)
    )
    for a in approval_result.all():
        await session.delete(a)

    # 6. Delete activity events
    event_result = await session.exec(
        select(ActivityEvent).where(ActivityEvent.task_id == task_id)
    )
    for e in event_result.all():
        await session.delete(e)

    # 6b. Delete task events (event sourcing)
    from app.models.task import TaskEvent
    task_event_result = await session.exec(
        select(TaskEvent).where(TaskEvent.task_id == task_id)
    )
    for te in task_event_result.all():
        await session.delete(te)

    # 6c. Delete task checkpoints (non-nullable FK — would otherwise block the delete)
    from app.models.checkpoint import TaskCheckpoint
    checkpoint_result = await session.exec(
        select(TaskCheckpoint).where(TaskCheckpoint.task_id == task_id)
    )
    for cp in checkpoint_result.all():
        await session.delete(cp)

    # 6d. Cost events: set task_id to null (nullable FK)
    from app.models.cost_event import CostEvent
    cost_result = await session.exec(
        select(CostEvent).where(CostEvent.task_id == task_id)
    )
    for ce in cost_result.all():
        ce.task_id = None
        session.add(ce)

    # 6d2. Model usage events (Token Harvester): set task_id to null —
    # nullable FK without ondelete (NO ACTION) would otherwise block the
    # delete as soon as the harvester attributes events to tasks.
    from app.models.model_usage import ModelUsageEvent
    usage_result = await session.exec(
        select(ModelUsageEvent).where(ModelUsageEvent.task_id == task_id)
    )
    for ue in usage_result.all():
        ue.task_id = None
        session.add(ue)

    # 6e. Delete task deliverables (non-nullable FK → RESTRICT). First detach
    # the files index (deliverable_id/task_id are NO-ACTION FKs — the
    # deliverable capture writes them, so the delete would fail otherwise).
    from app.services.file_indexer import release_task_refs
    await release_task_refs(session, task_id)
    from app.models.deliverable import TaskDeliverable
    del_result = await session.exec(
        select(TaskDeliverable).where(TaskDeliverable.task_id == task_id)
    )
    for d in del_result.all():
        await session.delete(d)

    # 6f. Delete task checklist items (non-nullable FK → RESTRICT)
    from app.models.checklist import TaskChecklistItem
    checklist_result = await session.exec(
        select(TaskChecklistItem).where(TaskChecklistItem.task_id == task_id)
    )
    for item in checklist_result.all():
        await session.delete(item)

    # 6g. Loops (ADR-051): a deleted round task = failed round (full scoring
    # incl. circuit breaker) + release FK references. Never blocks the delete.
    from app.services.loop_runner import handle_round_task_deleted
    await handle_round_task_deleted(session, task_id)

    # 6h. Reference files (ADR-053): delete rows + files too.
    from app.services.reference_cleanup import delete_references_for
    await delete_references_for(session, task_id=task_id)
    # Clean up the task's E2E media (Playwright MCP videos/screenshots) too —
    # best-effort, never blocks the delete (found 05.07.).
    from app.services.mcp_media_cleanup import delete_mcp_media_for_task
    try:
        delete_mcp_media_for_task(task_id)
    except Exception:
        pass

    # 7. Clear agent current_task_id
    agent_result = await session.exec(
        select(Agent).where(Agent.current_task_id == task_id)
    )
    for ag in agent_result.all():
        ag.current_task_id = None
        session.add(ag)

    # 8. Clean up Redis queue (remove task_id from agent queues)
    if task.assigned_agent_id:
        try:
            from app.redis_client import get_redis
            redis = await get_redis()
            queue_key = f"mc:agent:{task.assigned_agent_id}:task_queue"
            await redis.lrem(queue_key, 0, str(task_id))
        except Exception:
            logger.warning("Redis cleanup failed for task %s", task_id)

    # 8b. Kill FreeCode tmux session if the agent is a FreeCode agent
    if task.assigned_agent_id:
        try:
            assigned_agent = await session.get(Agent, task.assigned_agent_id)
            if assigned_agent and getattr(assigned_agent, "agent_runtime", "openclaw") in ("free-code-bridge", "cli-bridge"):
                from app.config import settings
                from app.services.cli_bridge_auth import bridge_headers
                import urllib.request
                req = urllib.request.Request(
                    f"{settings.free_code_bridge_url}/sessions/{task_id}",
                    headers=bridge_headers(),
                    method="DELETE"
                )
                urllib.request.urlopen(req, timeout=3)
                logger.info("FreeCode tmux session killed for deleted task %s", task_id)
        except Exception:
            pass  # Bridge unreachable or session doesn't exist — not a problem

    # 9. Delete the task itself
    await session.delete(task)
    await session.commit()


# ── Usage / Cost Attribution (Token Harvester task_id join) ────────────────


@router.get("/tasks/{task_id}/usage")
async def get_task_usage(
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Token/cost usage attributed to this task (model_usage_events.task_id).

    Events are attributed by the Token Harvester matching transcript cwd
    against the task's workspace_path — see services/token_harvester.py.
    """
    from sqlalchemy import func

    from app.models.model_usage import ModelUsageEvent

    task = await session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    result = await session.exec(
        select(
            func.count(ModelUsageEvent.id),
            func.coalesce(func.sum(ModelUsageEvent.input_tokens), 0),
            func.coalesce(func.sum(ModelUsageEvent.output_tokens), 0),
            func.coalesce(func.sum(ModelUsageEvent.cache_read_tokens), 0),
            func.coalesce(func.sum(ModelUsageEvent.cache_write_tokens), 0),
            func.coalesce(func.sum(ModelUsageEvent.cost_usd), 0.0),
        ).where(ModelUsageEvent.task_id == task_id)
    )
    event_count, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd = result.one()

    return {
        "task_id": str(task_id),
        "event_count": event_count,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cache_read_tokens": cache_read_tokens,
        "cache_write_tokens": cache_write_tokens,
        "total_tokens": input_tokens + output_tokens + cache_read_tokens + cache_write_tokens,
        "cost_usd": round(cost_usd, 6),
    }


# ── Transcript ────────────────────────────────────────────────────────────────


@router.get("/tasks/{task_id}/transcript")
async def get_task_transcript(
    task_id: uuid.UUID,
    limit: int = Query(30, le=100),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Task transcript: agent session messages during processing."""
    task = await session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    transcript_mode = "direct"
    session_role = None
    session_key = task.spawn_session_key

    if not session_key:
        # Reconstruction: check the last TaskEvent to derive the role
        transcript_mode = "reconstructed"
        last_event = (await session.exec(
            select(TaskEvent)
            .where(TaskEvent.task_id == task_id)
            .order_by(TaskEvent.created_at.desc())
            .limit(1)
        )).first()

        # Phase 30: gateway_agent_id session-key reconstruction dropped.
        # The OpenClaw-session-history path is gone since Phase 29; the
        # canonical channel below (TaskComment rows) is runtime-agnostic.

    # Phase 29: Gateway chat_history removed. Transcript is now reconstructed
    # from TaskComment rows (runtime-agnostic canonical channel).
    comment_result = await session.exec(
        select(TaskComment)
        .where(TaskComment.task_id == task_id)
        .order_by(TaskComment.created_at.desc())
        .limit(limit)
    )
    rows = list(reversed(comment_result.all()))
    messages = [
        {
            "role": c.author_type or "agent",
            "content": c.content,
            "ts": c.created_at.isoformat() if c.created_at else None,
            "comment_type": c.comment_type,
        }
        for c in rows
    ]
    return {
        "transcript_mode": "taskcomment" if session_key else "reconstructed",
        "session_role": session_role,
        "session_key": session_key,
        "messages": messages,
    }


# ── Thread messages (Interaction 2.0 §9.1 — user/operator side) ────────────────


class ThreadMessageCreate(BaseModel):
    """Operator posts onto a task thread — an answer, note, or decision.

    Questions are an agent-only affair (POST /agent/tasks/current/ask); a
    `reply_to` pointing at an open question clears its awaiting flag and — if
    the task was parked `waiting` — resumes it.
    """
    body: str
    reply_to: uuid.UUID | None = None
    message_type: str = "message"

    @field_validator("body")
    @classmethod
    def _body_not_empty(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("body must not be empty")
        return v

    @field_validator("message_type")
    @classmethod
    def _validate_message_type(cls, v: str) -> str:
        # Operators post message | status | decision. Questions go via /ask;
        # `system` lines are backend-authored only.
        allowed = ("message", "status", "decision")
        if v not in allowed:
            raise ValueError(f"message_type muss eines von {allowed} sein")
        return v


@router.post("/tasks/{task_id}/thread/messages", status_code=status.HTTP_201_CREATED)
async def post_thread_message(
    task_id: uuid.UUID,
    payload: ThreadMessageCreate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Operator posts a message onto a task thread.

    If `reply_to` points at an open question, its awaiting flag clears. When
    that answer empties the thread's open questions AND the task was parked
    `waiting` (blocking ask, §3.3), the task is explicitly resumed
    waiting→in_progress and a "▶ Antwort erhalten" system line is posted. The
    answer itself reaches the agent via the existing poll delivery (Task 4/5).
    """
    from app.services.messaging import (
        answer_clears_awaiting,
        ensure_task_thread,
        post_message,
    )

    task = await session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    thread = await ensure_task_thread(session, task)

    message = await post_message(
        session,
        thread_id=thread.id,
        sender_type="user",
        message_type=payload.message_type,
        body=payload.body,
        reply_to=payload.reply_to,
    )

    if payload.reply_to is not None:
        await answer_clears_awaiting(session, message)

        # Resume (session-alive case): only a BLOCKING question parks the task
        # as `waiting`, so only open blocking questions hold the resume. Once
        # no open blocking question remains, transition back to in_progress
        # explicitly (VALID_TRANSITIONS + event) — open non-blocking questions
        # never gate the resume. Parking via dispatch-death is Task 9's concern.
        from app.services.messaging import resume_task_after_answer
        await resume_task_after_answer(
            session, task, thread, changed_by="user",
            actor_user_id=current_user.id,
            actor_label=current_user.preferred_name or current_user.name,
        )
    return {
        "message_id": str(message.id),
        "thread_id": str(thread.id),
        "task_status": task.status,
    }


# ── Thread read API (Interaction 2.0 — user/operator side, UI THREAD panel) ──
#
# Seq-based read contract for the task chat view (shape proposal
# mc-ui-redesign/04-thread-read-api-shape.md §1/§3): the client keeps only
# `latest_seq`, polls deltas via `since_seq`, and pages older history via
# `before_seq`. `delivery` is derived from the recipient agent's
# AgentThreadCursor — no delivered_at/read_at timestamps are tracked, so the
# proposal's timestamp fields are intentionally omitted. `my_read_seq` is the
# caller's own UserThreadCursor.


_THREAD_DIRECTIONS = {
    "user": "user_to_agent",
    "agent": "agent_to_user",
    "system": "system",
}


def _thread_author_dict(message, agent_map: dict) -> dict:
    """Author block for a thread message.

    Message.sender_id only ever references agents — user/system rows carry
    no user identity, so their author degrades to a generic Operator/System
    (documented deviation from the proposal's per-user author.id). Agent
    display falls back to the raw sender_id when the agent row is gone.
    """
    if message.sender_type == "agent" and message.sender_id is not None:
        agent = agent_map.get(message.sender_id)
        if agent is not None:
            return {"kind": "agent", "id": agent.slug or str(agent.id), "display": agent.name}
        fallback = str(message.sender_id)
        return {"kind": "agent", "id": fallback, "display": fallback}
    if message.sender_type == "user":
        return {"kind": "user", "id": None, "display": "Operator"}
    return {"kind": "system", "id": None, "display": "System"}


def _serialize_thread_message(message, *, agent_map: dict, delivery: str | None) -> dict:
    """User-side message shape (proposal §1). `delivery` is only set for
    user_to_agent messages — agent/system rows carry no delivery tracking.
    """
    data = {
        "seq": message.seq,
        "id": str(message.id),
        "direction": _THREAD_DIRECTIONS.get(message.sender_type, "system"),
        "author": _thread_author_dict(message, agent_map),
        "body": message.body,
        "body_format": "text",
        "created_at": ensure_aware(message.created_at).isoformat().replace("+00:00", "Z"),
    }
    if delivery is not None:
        data["delivery"] = delivery
    return data


async def _thread_recipient(session: AsyncSession, task: Task):
    """Current recipient of a task thread ("who is listening here").

    Primary: the assigned agent (reason "assignee") — assignment already
    flips on review hand-off, so it always names the current holder.
    Fallback: the board lead (reason "board_lead", an extension of the
    proposal's reason enum), mirroring the callback_agent_id fallback for
    unrouted traffic. `listening` derives from the heartbeat-driven agent
    status. Returns (recipient_dict | None, agent | None); the agent also
    drives the delivery derivation.
    """
    agent: Agent | None = None
    reason: str | None = None
    if task.assigned_agent_id is not None:
        agent = await session.get(Agent, task.assigned_agent_id)
        if agent is not None:
            reason = "assignee"
    if agent is None:
        result = await session.exec(
            select(Agent)
            .where(
                Agent.board_id == task.board_id,
                Agent.is_board_lead == True,  # noqa: E712
                Agent.archived_at.is_(None),
            )
            .limit(1)
        )
        agent = result.first()
        if agent is not None:
            reason = "board_lead"
    if agent is None:
        return None, None
    recipient = {
        "kind": "agent",
        "id": agent.slug or str(agent.id),
        "display": agent.name,
        "listening": agent.archived_at is None and agent.status in ("online", "idle", "working"),
        "reason": reason,
    }
    return recipient, agent


@router.get("/tasks/{task_id}/thread")
async def get_task_thread(
    task_id: uuid.UUID,
    since_seq: int | None = Query(None, ge=0),
    before_seq: int | None = Query(None, ge=0),
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Read a task thread (comm_v2 user side) — seq-paged, ascending seq order.

    - no params: the newest `limit` messages
    - since_seq: forward delta — messages with seq > since_seq (polling)
    - before_seq: backward pagination — the `limit` messages with seq < before_seq
    - has_more_before: True when messages older than the page's first exist
      ("Load older" with before_seq = messages[0].seq)

    A task without a thread yet (never messaged) reads as an empty page
    instead of 404 — GET never creates the thread.
    """
    from sqlalchemy import func

    from app.models.thread import AgentThreadCursor, Message, UserThreadCursor
    from app.services.messaging import open_questions, pick_open_question

    task = await session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    if since_seq is not None and before_seq is not None:
        raise HTTPException(
            status_code=400,
            detail="since_seq and before_seq are mutually exclusive",
        )

    recipient, recipient_agent = await _thread_recipient(session, task)

    if task.thread_id is None:
        return {
            "task_id": str(task.id),
            "recipient": recipient,
            "messages": [],
            "has_more_before": False,
            "latest_seq": 0,
            "my_read_seq": 0,
            "open_question": None,
        }

    thread_id = task.thread_id

    latest_seq = (
        await session.exec(
            select(func.coalesce(func.max(Message.seq), 0)).where(Message.thread_id == thread_id)
        )
    ).one()

    if since_seq is not None:
        result = await session.exec(
            select(Message)
            .where(Message.thread_id == thread_id, Message.seq > since_seq)
            .order_by(Message.seq.asc())
            .limit(limit)
        )
        rows = list(result.all())
    else:
        stmt = select(Message).where(Message.thread_id == thread_id)
        if before_seq is not None:
            stmt = stmt.where(Message.seq < before_seq)
        result = await session.exec(stmt.order_by(Message.seq.desc()).limit(limit))
        rows = list(reversed(result.all()))

    has_more_before = False
    if rows:
        older = await session.exec(
            select(Message.seq)
            .where(Message.thread_id == thread_id, Message.seq < rows[0].seq)
            .limit(1)
        )
        has_more_before = older.first() is not None

    read_cursor = (
        await session.exec(
            select(UserThreadCursor).where(
                UserThreadCursor.user_id == current_user.id,
                UserThreadCursor.thread_id == thread_id,
            )
        )
    ).first()
    my_read_seq = read_cursor.last_read_seq if read_cursor is not None else 0

    # Delivery state of user_to_agent messages lives on the recipient agent's
    # cursor: acked = read, delivered = delivered, else queued. "failed" is
    # never emitted — no failure state is tracked on this path.
    delivery_cursor = None
    if recipient_agent is not None:
        delivery_cursor = (
            await session.exec(
                select(AgentThreadCursor).where(
                    AgentThreadCursor.agent_id == recipient_agent.id,
                    AgentThreadCursor.thread_id == thread_id,
                )
            )
        ).first()

    def _delivery_for(message) -> str | None:
        if message.sender_type != "user":
            return None
        if delivery_cursor is None:
            return "queued"
        if message.seq <= delivery_cursor.last_acked_seq:
            return "read"
        if message.seq <= delivery_cursor.last_delivered_seq:
            return "delivered"
        return "queued"

    # The question the task's "Reply" answers (thread reply with reply_to) —
    # independent of the page, an old question can sit outside it.
    open_q = pick_open_question(await open_questions(session, thread_id=thread_id))

    agent_ids = {m.sender_id for m in rows if m.sender_id is not None}
    if open_q is not None and open_q.sender_id is not None:
        agent_ids.add(open_q.sender_id)
    agent_map: dict[uuid.UUID, Agent] = {}
    if agent_ids:
        agents_result = await session.exec(select(Agent).where(Agent.id.in_(agent_ids)))  # type: ignore[arg-type]
        agent_map = {a.id: a for a in agents_result.all()}

    return {
        "task_id": str(task.id),
        "recipient": recipient,
        "messages": [
            _serialize_thread_message(m, agent_map=agent_map, delivery=_delivery_for(m))
            for m in rows
        ],
        "has_more_before": has_more_before,
        "latest_seq": latest_seq,
        "my_read_seq": my_read_seq,
        "open_question": (
            {
                "id": str(open_q.id),
                "body": open_q.body,
                "blocking": bool((open_q.question_meta or {}).get("blocking")),
                "options": (open_q.question_meta or {}).get("options") or [],
                "author": _thread_author_dict(open_q, agent_map),
                "asker_agent_id": str(open_q.sender_id) if open_q.sender_id else None,
                "created_at": ensure_aware(open_q.created_at).isoformat().replace("+00:00", "Z"),
            }
            if open_q is not None
            else None
        ),
    }


class ThreadReadMarker(BaseModel):
    """Read-marker payload — the caller's cursor target."""
    last_read_seq: int

    @field_validator("last_read_seq")
    @classmethod
    def _not_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("last_read_seq must not be negative")
        return v


@router.post("/tasks/{task_id}/thread/read", status_code=status.HTTP_204_NO_CONTENT)
async def mark_thread_read(
    task_id: uuid.UUID,
    payload: ThreadReadMarker,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Advance the caller's per-thread read cursor (idempotent, never backwards).

    Mirrors the agent-side inbox-ack semantics. Creates the task thread
    lazily when the marker lands before the first message.
    """
    from app.models.thread import UserThreadCursor
    from app.services.messaging import ensure_task_thread

    task = await session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    thread = await ensure_task_thread(session, task)

    result = await session.exec(
        select(UserThreadCursor).where(
            UserThreadCursor.user_id == current_user.id,
            UserThreadCursor.thread_id == thread.id,
        )
    )
    cursor = result.first()
    if cursor is None:
        session.add(UserThreadCursor(
            user_id=current_user.id,
            thread_id=thread.id,
            last_read_seq=payload.last_read_seq,
        ))
    elif payload.last_read_seq > cursor.last_read_seq:
        cursor.last_read_seq = payload.last_read_seq
    await session.commit()



# ── Checklist item delete (Bug 2026-09-09) ──────────────────────────────────
# Until now checklist items could only be marked done/skipped — a parked
# (inbox) task with open items could never be closed honestly, and marking
# foreign items done falsifies the history. DELETE removes the item and
# recomputes the denormalized counters.

@router.delete("/boards/{board_id}/tasks/{task_id}/checklist/{item_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_checklist_item(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    item_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """User deletes a single checklist item (UI: clean up a replaced task)."""
    from app.models.checklist import TaskChecklistItem

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task nicht gefunden")

    item = await session.get(TaskChecklistItem, item_id)
    if not item or item.task_id != task_id:
        raise HTTPException(status_code=404, detail="Checklist-Item nicht gefunden")

    await session.delete(item)
    await session.flush()

    # Recalculate counters from DB (post-flush, so the delete is visible)
    result = await session.exec(
        select(TaskChecklistItem).where(TaskChecklistItem.task_id == task_id)
    )
    all_items = result.all()
    task.checklist_total = len(all_items)
    task.checklist_done = sum(1 for i in all_items if i.status == "done")
    session.add(task)

    await session.commit()
    return None


# ── Comments ─────────────────────────────────────────────────────────────────

@router.post("/boards/{board_id}/tasks/{task_id}/comments", status_code=status.HTTP_201_CREATED)
async def add_comment(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    payload: CommentCreate,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    comment = TaskComment(task_id=task_id, **payload.model_dump())
    session.add(comment)
    await session.commit()
    await session.refresh(comment)

    await emit_event(
        session,
        "task.commented",
        f"Comment on {task.title}",
        board_id=board_id,
        task_id=task_id,
    )

    # Phase 29: TaskComment is the canonical delivery channel for cli-bridge / host
    # / claude-code runtimes. poll.sh pulls new_comments[] on next iteration. No
    # additional gateway notify needed — the TaskComment write above is sufficient.

    # A task parked `waiting` on a blocking question gets no comments delivered
    # — an operator comment there is the answer (backstop for the Reply button).
    if comment.author_type == "user":
        from app.services.messaging import answer_by_operator_comment
        await answer_by_operator_comment(
            session, task,
            actor_user_id=current_user.id,
            actor_label=current_user.preferred_name or current_user.name,
        )
        await session.refresh(comment)

    return comment


@router.get("/boards/{board_id}/tasks/{task_id}/comments")
async def list_comments(
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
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
        from app.models.agent import Agent
        agents_result = await session.exec(select(Agent).where(Agent.id.in_(agent_ids)))  # type: ignore[arg-type]
        agent_map = {a.id: (a.name, a.emoji or "🤖") for a in agents_result.all()}

    return [
        {**c.model_dump(), "author_agent_name": agent_map.get(c.author_agent_id, (None, None))[0],
         "author_agent_emoji": agent_map.get(c.author_agent_id, (None, None))[1]}
        if c.author_agent_id else c.model_dump()
        for c in comments
    ]
