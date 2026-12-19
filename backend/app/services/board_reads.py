"""Board read services — the query bodies behind the agent read routes
(ADR-115 build order, PR 1).

Each function takes ``(session, board_id, …)`` and returns the exact JSON
the route returns today. Auth stays in the route: the scope dependency and
the "agent is on this board" check run there, before a function here is
called. What stays here is what the data itself decides: a task or a
deliverable outside the board answers 404, an unknown or ambiguous assignee
404/409. Those errors are ``HTTPException`` with the route's status and
detail, so a route passes them through unchanged and another caller (the
voice executor, ADR-115) reads the same status.

The sealed reader catalog (``egress_proxy/tool_catalogs/sealed.reader.json``)
names the routes; the box status read lives in ``services/box_status.py``.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from fastapi import HTTPException, status
from sqlalchemy import String, cast, func, or_
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.approval import Approval
from app.models.board import Project
from app.models.task import Task

#: Characters of a deliverable's text one read returns (ADR-110 S2r), after
#: masking and neutralising — the chat read routes' item size.
DELIVERABLE_TEXT_MAX_CHARS = 4000


def _iso(v: datetime | None) -> str | None:
    return v.isoformat() if v else None


# ── agents ──────────────────────────────────────────────────────────────


async def list_board_agents(session: AsyncSession, board_id: uuid.UUID) -> list[dict[str, Any]]:
    """The agents of a board, by name, with live state and ``archived``."""
    agents = (
        await session.exec(
            select(Agent)
            .where(Agent.board_id == board_id)
            .order_by(Agent.name)
        )
    ).all()

    return [
        {
            "id": str(a.id),
            "name": a.name,
            "role": a.role,
            "emoji": a.emoji,
            "is_board_lead": a.is_board_lead,
            "provision_status": a.provision_status,
            # ADR-110 S2: "which agents are working" needs live state, not
            # only provisioning — idle/offline and active/paused.
            "status": a.status,
            "operational_mode": a.operational_mode,
            # ADR-110 S2r: an archived agent showed as "paused"; it is gone
            # (runtime stopped), not resting.
            "archived": a.archived_at is not None,
        }
        for a in agents
    ]


# ── tasks ───────────────────────────────────────────────────────────────


async def resolve_assignee(session: AsyncSession, board_id: uuid.UUID, value: str | None) -> Agent | None:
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


def task_filter(query, status_filter: str | None, project_id: uuid.UUID | None, since: datetime | None,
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


async def list_tasks(
    session: AsyncSession,
    board_id: uuid.UUID,
    *,
    status_filter: str | None = None,
    assigned_agent_id: uuid.UUID | None = None,
    parent_task_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    since: datetime | None = None,
    id_prefix: str | None = None,
    assignee: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """A board's tasks, newest first, each with its agent and project name
    and its dates. ``id_prefix`` searches the whole board, not only the
    newest ``limit`` cards (ADR-110 S2r)."""
    owner = await resolve_assignee(session, board_id, assignee)
    query = task_filter(select(Task).where(Task.board_id == board_id), status_filter, project_id, since,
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


async def task_counts(
    session: AsyncSession,
    board_id: uuid.UUID,
    *,
    project_id: uuid.UUID | None = None,
    since: datetime | None = None,
    assignee: str | None = None,
) -> dict[str, Any]:
    """How many tasks the board holds, in total and per status, narrowed
    exactly as the list narrows; with ``assignee`` the answer names the
    agent it resolved. Counts only — no title, no text."""
    owner = await resolve_assignee(session, board_id, assignee)
    query = task_filter(select(Task.status, func.count()).where(Task.board_id == board_id),
                        None, project_id, since, owner.id if owner else None)
    rows = (await session.exec(query.group_by(Task.status))).all()
    by_status = {str(st): int(n) for st, n in rows}
    body: dict = {"total": sum(by_status.values()), "by_status": dict(sorted(by_status.items()))}
    if owner is not None:
        body["assignee"] = {"id": str(owner.id), "name": owner.name}
    return body


async def task_checklist(session: AsyncSession, board_id: uuid.UUID, task_id: uuid.UUID) -> list:
    """A task's checklist rows in their order; a task outside the board is 404."""
    from app.models.checklist import TaskChecklistItem

    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    result = await session.exec(
        select(TaskChecklistItem)
        .where(TaskChecklistItem.task_id == task_id)
        .order_by(TaskChecklistItem.sort_order)
    )
    return list(result.all())


# ── projects ────────────────────────────────────────────────────────────


async def project_task_counts(
    session: AsyncSession, board_id: uuid.UUID, project_ids: list[uuid.UUID],
) -> dict[uuid.UUID, dict]:
    """Tasks per project of one board: ``{project_id: {total, done, by_status}}``.

    Counts only (no titles). ``done / total`` is a project's progress from
    its tasks; the stored ``progress_pct`` is a separate, hand-kept number
    (ADR-110 S2: a model answered "progress" without either)."""
    out: dict[uuid.UUID, dict] = {
        pid: {"total": 0, "done": 0, "by_status": {}} for pid in project_ids
    }
    if not project_ids:
        return out

    rows = (
        await session.exec(
            select(Task.project_id, Task.status, func.count())
            .where(Task.board_id == board_id, Task.project_id.in_(project_ids))  # type: ignore[union-attr]
            .group_by(Task.project_id, Task.status)
        )
    ).all()
    for pid, st, n in rows:
        entry = out[pid]
        entry["by_status"][str(st)] = int(n)
        entry["total"] += int(n)
    for entry in out.values():
        entry["done"] = entry["by_status"].get("done", 0)
        entry["by_status"] = dict(sorted(entry["by_status"].items()))
    return out


async def list_projects(session: AsyncSession, board_id: uuid.UUID) -> list[dict[str, Any]]:
    """A board's projects, newest first — a fixed field list (no
    ``project_config``, no chat-channel ids) with task counts per project."""
    projects = (
        await session.exec(
            select(Project)
            .where(Project.board_id == board_id)
            .order_by(Project.created_at.desc())
        )
    ).all()
    counts = await project_task_counts(session, board_id, [p.id for p in projects])

    return [
        {
            "id": str(p.id),
            "board_id": str(p.board_id),
            "name": p.name,
            "description": p.description,
            "project_type": p.project_type,
            "status": p.status,
            "priority": p.priority,
            "progress_pct": p.progress_pct,
            "github_repo_url": p.github_repo_url,
            "workspace_path": p.workspace_path,
            "parent_project_id": str(p.parent_project_id) if p.parent_project_id else None,
            "created_at": _iso(p.created_at),
            "updated_at": _iso(p.updated_at),
            "completed_at": _iso(p.completed_at),
            "task_counts": counts[p.id],
        }
        for p in projects
    ]


async def get_project_row(session: AsyncSession, project_id: uuid.UUID) -> Project:
    """The project row, or 404. The caller checks the board before it reads
    :func:`project_detail` (an agent route answers 403 for another board)."""
    project = await session.get(Project, project_id)
    if not project:
        raise HTTPException(status_code=404, detail="Project not found")
    return project


async def project_detail(session: AsyncSession, project: Project) -> dict[str, Any]:
    """One project with its phases and task counts — a fixed field list
    (no ``project_config``)."""
    from app.models.project_phase import ProjectPhase

    phases = (
        await session.exec(
            select(ProjectPhase)
            .where(ProjectPhase.project_id == project.id)
            .order_by(ProjectPhase.order)
        )
    ).all()

    def _id(v):
        return str(v) if v else None

    return {
        "id": str(project.id),
        "board_id": str(project.board_id),
        "name": project.name,
        "description": project.description,
        "project_type": project.project_type,
        "status": project.status,
        "priority": project.priority,
        "plan_summary": project.plan_summary,
        "progress_pct": project.progress_pct,
        "github_repo_url": project.github_repo_url,
        "workspace_path": project.workspace_path,
        "briefing_doc": project.briefing_doc,
        "resume_briefing": project.resume_briefing,
        "parent_project_id": _id(project.parent_project_id),
        "last_active_phase_id": _id(project.last_active_phase_id),
        "task_counts": (await project_task_counts(session, project.board_id, [project.id]))[project.id],
        "phases": [
            {
                "id": str(p.id),
                "title": p.title,
                "order": p.order,
                "status": p.status,
                "depends_on_phases": p.depends_on_phases,
                "gate_required": p.gate_required,
                "git_branch": p.git_branch,
            }
            for p in phases
        ],
    }


# ── deliverables ────────────────────────────────────────────────────────


async def list_deliverables(
    session: AsyncSession,
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    *,
    include_content: bool = False,
    include_subtasks: bool = False,
    depth: int = 2,
) -> list[dict[str, Any]]:
    """A task's deliverables, newest first; with ``include_subtasks`` those
    of its subtasks too (up to ``depth`` levels, at most 5), each with its
    source task. ``include_content`` adds the raw text — the caller decides
    whether it may (a sealed place may not, ADR-110 §7)."""
    from app.models.deliverable import TaskDeliverable

    # Depth clamp (server-side safety)
    effective_depth = max(1, min(int(depth or 2), 5))

    # Collect task IDs + titles via BFS (if include_subtasks).
    # Map: task_id -> (task_title, depth)
    task_meta: dict[uuid.UUID, tuple[str, int]] = {task_id: ("", 0)}

    # Fetch the root task's title (for consistent source_task_title output)
    root_task = await session.get(Task, task_id)
    if root_task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if root_task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not in this board")
    task_meta[task_id] = (root_task.title or "", 0)

    if include_subtasks:
        current_level = [task_id]
        for d in range(1, effective_depth + 1):
            if not current_level:
                break
            children_result = await session.exec(
                select(Task).where(col(Task.parent_task_id).in_(current_level))
            )
            children = list(children_result.all())
            next_level: list[uuid.UUID] = []
            for child in children:
                if child.id not in task_meta:
                    task_meta[child.id] = (child.title or "", d)
                    next_level.append(child.id)
            current_level = next_level

    # Deliverables for all collected task_ids
    deliverables_result = await session.exec(
        select(TaskDeliverable)
        .where(col(TaskDeliverable.task_id).in_(list(task_meta.keys())))
        .order_by(TaskDeliverable.created_at.desc())  # type: ignore[union-attr]
    )
    deliverables = deliverables_result.all()

    def _serialize(d: TaskDeliverable) -> dict:
        source_title, source_depth = task_meta.get(d.task_id, ("", 0))
        row = {
            "id": str(d.id),
            "task_id": str(d.task_id),
            "agent_id": str(d.agent_id),
            "deliverable_type": d.deliverable_type,
            "title": d.title,
            "path": d.path,
            "description": d.description,
            "created_at": str(d.created_at),
            "content_length": len(d.content) if d.content else 0,
        }
        if include_content:
            row["content"] = d.content
        if include_subtasks:
            # Only when include_subtasks is set, otherwise the LIST-response
            # shape would needlessly change for callers expecting the old field names.
            row["source_task_id"] = str(d.task_id)
            row["source_task_title"] = source_title
            row["source_depth"] = source_depth  # 0=self, 1=direct child, ...
        return row

    return [_serialize(d) for d in deliverables]


async def deliverable_text(
    session: AsyncSession,
    board_id: uuid.UUID,
    task_id: uuid.UUID,
    deliverable_id: uuid.UUID,
    *,
    sealed: bool | None,
) -> dict[str, Any]:
    """One deliverable's text: masked (``heads.redact.mask_text``),
    neutralised for ``sealed`` (``neutralise.seal_text``), cut to
    :data:`DELIVERABLE_TEXT_MAX_CHARS` and framed ``{source, trust, text,
    total_chars, truncated}``; ``total_chars`` counts the stored text. A
    deliverable of another task or board is 404."""
    from app.models.deliverable import TaskDeliverable
    from app.services.chat_reads import TRUST
    from app.services.heads.redact import mask_text
    from app.services.neutralise import seal_text

    task = await session.get(Task, task_id)
    if task is None or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")
    deliverable = await session.get(TaskDeliverable, deliverable_id)
    if deliverable is None or deliverable.task_id != task_id:
        raise HTTPException(status_code=404, detail="Deliverable not found")

    raw = deliverable.content or ""
    clean = seal_text(sealed, mask_text(raw))
    truncated = len(clean) > DELIVERABLE_TEXT_MAX_CHARS
    return {
        "source": {
            "deliverable_id": str(deliverable.id),
            "task_id": str(task_id),
            "title": seal_text(sealed, mask_text(deliverable.title or "")),
            "deliverable_type": deliverable.deliverable_type,
        },
        "trust": TRUST,
        "text": clean[:DELIVERABLE_TEXT_MAX_CHARS],
        "total_chars": len(raw),
        "truncated": truncated,
    }


# ── install requests ────────────────────────────────────────────────────


def install_request_out(a: Approval) -> dict[str, Any]:
    p = a.payload or {}
    return {
        "approval_id": str(a.id),
        "status": a.status,
        "action_type": a.action_type,
        "name": p.get("name"),
        "source": p.get("source"),
        "commit": p.get("commit"),
        "files": p.get("files"),
        "target_agent_name": p.get("target_agent_name"),
        "chat_id": p.get("requester_chat_id"),
        "task_id": p.get("requester_task_id"),
        "failure_reason": a.failure_reason,
        "resolver_note": a.resolver_note,
        "created_at": a.created_at.isoformat() if getattr(a, "created_at", None) else None,
        "resolved_at": a.resolved_at.isoformat() if a.resolved_at else None,
        "expires_at": a.expires_at.isoformat() if getattr(a, "expires_at", None) else None,
    }


def install_request_concerns(a: Approval, agent_id: uuid.UUID | str) -> bool:
    """An agent sees a request it filed or one that targets it."""
    p = a.payload or {}
    me = str(agent_id)
    return p.get("requester_agent_id") == me or p.get("target_agent_id") == me


async def list_install_requests(session: AsyncSession, agent_id: uuid.UUID, *, limit: int = 20) -> dict[str, Any]:
    """The install requests an agent filed or that target it, newest first:
    ``{requests, total}`` — ``total`` counts all of them, not only the
    ``limit`` newest (ADR-110 §6)."""
    from app.services.request_kinds.install import INSTALL_ACTION_TYPES

    me = str(agent_id)
    mine = (
        Approval.action_type.in_(INSTALL_ACTION_TYPES),
        or_(
            Approval.payload["requester_agent_id"].as_string() == me,  # type: ignore[index]
            Approval.payload["target_agent_id"].as_string() == me,  # type: ignore[index]
        ),
    )
    rows = (
        await session.exec(
            select(Approval).where(*mine).order_by(Approval.created_at.desc()).limit(limit)
        )
    ).all()
    total = (await session.exec(select(func.count()).select_from(Approval).where(*mine))).one()
    return {
        "requests": [install_request_out(r) for r in rows if install_request_concerns(r, agent_id)],
        "total": int(total),
    }


async def get_install_request(session: AsyncSession, agent_id: uuid.UUID, approval_id: uuid.UUID) -> dict[str, Any]:
    """One install request the agent filed or that targets it, else 404."""
    from app.services.request_kinds.install import INSTALL_ACTION_TYPES

    a = await session.get(Approval, approval_id)
    if a is None or a.action_type not in INSTALL_ACTION_TYPES or not install_request_concerns(a, agent_id):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Install request not found")
    return install_request_out(a)
