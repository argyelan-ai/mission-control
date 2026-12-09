"""Repo-binding guard (2026-09): a delegation that names concrete
file references but binds no repo is rejected.

Incident: three cards without `mc delegate --repo` whose descriptions named references
like `backend/app/routers/x.py:123`; the worker landed in the shared
ad-hoc clone `<owner>/mc-workspace` instead of the system repo, and the work was
worthless. The rule is written down as a rule of thumb in the docs — this test makes it
technically binding.

Sabotage in BOTH directions, as the card demanded:
  - forbidden case (reference, no binding)  → 422, no task created
  - allowed case (research card without reference) → 201
  - allowed case (bound with repo/project)   → 201
  - allowed case (deliberate marker)         → 201 + documented exception

The mutation guard at the end pins down the TWO conditions of the rule: if
one of them drops out, the guard either becomes toothless or it fires wrongly on
everyday cards.
"""

import re
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.board import Board
from app.models.repo import Repo
from app.models.task import Task

from tests.conftest import test_engine


async def _mk(objs: list):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        for o in objs:
            s.add(o)
        await s.commit()
        for o in objs:
            await s.refresh(o)


async def _agent(board_id, **kw) -> tuple[Agent, str]:
    token, token_hash = generate_agent_token()
    kw.setdefault("role", "orchestrator")
    agent = Agent(
        id=uuid.uuid4(),
        name=f"Agent-{uuid.uuid4().hex[:5]}",
        board_id=board_id,
        agent_token_hash=token_hash,
        scopes=["tasks:read", "tasks:write", "tasks:create"],
        provision_status="provisioned",
        **kw,
    )
    await _mk([agent])
    return agent, token


def _delegate_patches():
    return (
        patch("app.routers.agent_scoped.emit_event", new_callable=AsyncMock),
        patch("app.services.dispatch.auto_dispatch_task", new_callable=AsyncMock),
        patch(
            "app.services.operations.check_dispatch_allowed",
            new_callable=AsyncMock,
            return_value=(True, None),
        ),
    )


async def _open_card(board_id, agent) -> Task:
    """A card the delegating lead owns/works on, to hang the delegation under.

    Since task f8c9cdb9 `mc delegate` no longer opens a parentless card: with
    no active task the caller must name a parent, otherwise the server refuses
    with 409 before creating anything. These tests are about the repo-binding
    guard, not about the parent rule, so they run from a lead with a real
    active card — the shape the guard normally sees in production.
    """
    parent = Task(
        id=uuid.uuid4(),
        board_id=board_id,
        title="Active card of the lead",
        status="in_progress",
        assigned_agent_id=agent.id,
    )
    await _mk([parent])
    agent.current_task_id = parent.id
    await _mk([agent])
    return parent


# ── Forbidden case: reference without binding ─────────────────────────────


@pytest.mark.asyncio
async def test_delegate_with_file_reference_and_no_repo_is_rejected(client, fake_redis):
    """The incident itself: reference in the description, no repo, no
    project, no marker → 422 and NO task fragment."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    lead, lead_token = await _agent(board.id, is_board_lead=True)
    worker, _ = await _agent(board.id, role="researcher")
    parent = await _open_card(board.id, lead)

    p1, p2, p3 = _delegate_patches()
    with p1, p2, p3:
        resp = await client.post(
            f"/api/v1/agent/boards/{board.id}/delegate",
            json={
                "title": "Fix am Delegationspfad",
                "description": (
                    "The bug sits in backend/app/routers/agent_scoped.py:1289 "
                    "and must be fixed there."
                ),
                "assigned_agent_id": str(worker.id),
            },
            headers={"Authorization": f"Bearer {lead_token}"},
        )
    assert resp.status_code == 422, resp.text
    # The message must name the reference — otherwise the caller does not know
    # what the binding requires.
    assert "agent_scoped.py:1289" in resp.text

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        leftovers = (await s.exec(select(Task).where(Task.board_id == board.id))).all()
    assert [t.id for t in leftovers] == [parent.id], (
        "a rejected delegation must not leave a card behind"
    )


@pytest.mark.asyncio
async def test_agent_create_task_with_file_reference_and_no_repo_is_rejected(client, fake_redis):
    """The same guard on the second create path (POST /tasks) — otherwise the
    rule could be bypassed via the other endpoint."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    agent, token = await _agent(board.id, is_board_lead=True)

    resp = await client.post(
        f"/api/v1/agent/boards/{board.id}/tasks",
        json={
            "title": "Card with reference",
            "description": "Siehe frontend-v2/src/components/chat/Composer.tsx:610.",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422, resp.text
    assert "Composer.tsx:610" in resp.text


# ── Allowed cases ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_delegate_with_file_reference_and_repo_passes(client, fake_redis):
    """With an explicit repo the binding is there — the reference stays allowed."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    repo = Repo(
        full_name=f"acme/tool-{uuid.uuid4().hex[:5]}",
        url="https://example.invalid/acme/tool",
        is_active=True,
    )
    await _mk([board, repo])
    lead, lead_token = await _agent(board.id, is_board_lead=True)
    worker, _ = await _agent(board.id, role="developer")
    await _open_card(board.id, lead)

    p1, p2, p3 = _delegate_patches()
    with p1, p2, p3:
        resp = await client.post(
            f"/api/v1/agent/boards/{board.id}/delegate",
            json={
                "title": "Fix am Delegationspfad",
                "description": "Der Fehler sitzt in backend/app/routers/agent_scoped.py:1289.",
                "assigned_agent_id": str(worker.id),
                "repo_id": str(repo.id),
            },
            headers={"Authorization": f"Bearer {lead_token}"},
        )
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_delegate_research_card_without_file_reference_passes(client, fake_redis):
    """Research card without a reference — everyday work must NOT be blocked.
    A rule that blocks everyday work gets bypassed instead of followed."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    lead, lead_token = await _agent(board.id, is_board_lead=True)
    worker, _ = await _agent(board.id, role="researcher")
    await _open_card(board.id, lead)

    p1, p2, p3 = _delegate_patches()
    with p1, p2, p3:
        resp = await client.post(
            f"/api/v1/agent/boards/{board.id}/delegate",
            json={
                "title": "Research: comparison of message queues",
                "description": (
                    "Compare RabbitMQ, NATS and Redis Streams. Deliver a "
                    "decision template with pros and cons."
                ),
                "assigned_agent_id": str(worker.id),
            },
            headers={"Authorization": f"Bearer {lead_token}"},
        )
    assert resp.status_code == 201, resp.text


@pytest.mark.asyncio
async def test_delegate_waiver_records_reason_on_card(client, fake_redis):
    """The deliberate marker goes through AND stays traceable — without the
    comment `--no-repo-reason` would be a silent bypass."""
    from app.models.task import TaskComment

    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    lead, lead_token = await _agent(board.id, is_board_lead=True)
    worker, _ = await _agent(board.id, role="researcher")
    await _open_card(board.id, lead)

    p1, p2, p3 = _delegate_patches()
    with p1, p2, p3:
        resp = await client.post(
            f"/api/v1/agent/boards/{board.id}/delegate",
            json={
                "title": "Docs for the reference",
                "description": "Beschreibe backend/app/routers/agent_scoped.py:1289 im Handbuch.",
                "assigned_agent_id": str(worker.id),
                "no_repo_reason": "Docs only, no code in the repo",
            },
            headers={"Authorization": f"Bearer {lead_token}"},
        )
    assert resp.status_code == 201, resp.text
    subtask_id = uuid.UUID(resp.json()["subtask_id"])

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        comments = (
            await s.exec(select(TaskComment).where(TaskComment.task_id == subtask_id))
        ).all()
    waiver = [c for c in comments if c.comment_type == "repo_binding_waiver"]
    assert len(waiver) == 1, "the exception must be documented on the card"
    assert "Docs only, no code in the repo" in waiver[0].content


@pytest.mark.asyncio
async def test_delegate_inherits_project_from_parent_so_guard_stays_silent(client, fake_redis):
    """Card under a parent WITH a project: the binding is inherited, the
    guard must NOT strike. Without this case it would not be proven
    that the guard applies after the inheritance rather than before it."""
    from app.models.board import Project

    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    project = Project(
        id=uuid.uuid4(),
        board_id=board.id,
        name=f"Proj-{uuid.uuid4().hex[:5]}",
        github_repo_name="acme/proj",
        github_repo_url="https://example.invalid/acme/proj.git",
    )
    await _mk([board, project])
    lead, lead_token = await _agent(board.id, is_board_lead=True)
    worker, _ = await _agent(board.id, role="developer")

    parent = Task(
        id=uuid.uuid4(),
        board_id=board.id,
        project_id=project.id,
        title="Parent with project",
        status="in_progress",
        assigned_agent_id=lead.id,
    )
    await _mk([parent])
    lead.current_task_id = parent.id
    await _mk([lead])

    p1, p2, p3 = _delegate_patches()
    with p1, p2, p3:
        resp = await client.post(
            f"/api/v1/agent/boards/{board.id}/delegate",
            json={
                "title": "Fix with reference",
                "description": "Der Fehler sitzt in backend/app/routers/agent_scoped.py:1289.",
                "assigned_agent_id": str(worker.id),
            },
            headers={"Authorization": f"Bearer {lead_token}"},
        )
    assert resp.status_code == 201, resp.text


# ── Detection rule: what counts as a reference, what does not ────────────


@pytest.mark.parametrize(
    "text,expected",
    [
        ("backend/app/routers/agent_scoped.py:1289", True),
        ("frontend-v2/src/components/chat/Composer.tsx:610", True),
        (".github/workflows/ci.yml:167", True),
        # Absolute reference — occurs in existing cards.
        ("/workspace/mission-control/backend/app/main.py:258", True),
        # Not unambiguous without a directory -> do NOT count as a reference.
        ("Composer.tsx:610", False),
        # False-positive probes from the existing cards.
        ("Release on 16.09.2026", False),
        ("Python 3.5 is supported", False),
        ("The socket .tmux.sock got stuck", False),
        ("See chapter 4:12 in the manual", False),
    ],
)
def test_file_reference_detection(text, expected):
    from app.services.repo_binding import find_file_references

    assert bool(find_file_references(text)) is expected


def test_guard_stays_silent_when_repo_or_project_is_bound():
    """Mutation guard: the rule has TWO conditions. If you remove the
    binding condition, the guard fires wrongly on every everyday card
    with a reference; if you remove the reference condition, it is
    toothless. Both contrast cases are pinned down here."""
    from app.services.repo_binding import enforce_repo_binding

    ref = "backend/app/routers/agent_scoped.py:1289"

    # Condition 1 missing (no binding, no marker) -> must raise.
    with pytest.raises(Exception) as exc:
        enforce_repo_binding(
            title="x", description=ref, repo_bound=False, waiver_reason=None
        )
    assert "422" in str(exc.value) or "file locations" in str(exc.value)

    # Condition 1 met (bound) -> goes through.
    enforce_repo_binding(title="x", description=ref, repo_bound=True, waiver_reason=None)
    # Condition 1 met (marker) -> goes through.
    enforce_repo_binding(title="x", description=ref, repo_bound=False, waiver_reason="Doku")
    # Condition 2 missing (no reference) -> goes through.
    enforce_repo_binding(
        title="x", description="Research without a reference", repo_bound=False, waiver_reason=None
    )


def test_waiver_reason_may_not_be_empty_string():
    """An empty reason is not a marker — otherwise `--no-repo-reason ''` would be
    a silent bypass that looks like a deliberate decision."""
    from app.services.repo_binding import enforce_repo_binding

    with pytest.raises(Exception):
        enforce_repo_binding(
            title="x",
            description="backend/app/x.py:12",
            repo_bound=False,
            waiver_reason="",
        )


# ── Effective project binding: a project WITHOUT a GitHub repo binds nothing ──
#
# Reviewer finding C: `repo_bound = resolved_repo_id is not None or project_id is
# not None` counted EVERY project inheritance as a binding — even for projects without a
# GitHub repo. There, however, the work lands exactly in the shared ad-hoc clone,
# i.e. in the case the guard is supposed to prevent.


async def _board_project_without_repo(board_id) -> "Project":
    from app.models.board import Project

    project = Project(
        id=uuid.uuid4(),
        board_id=board_id,
        name=f"Proj-without-repo-{uuid.uuid4().hex[:5]}",
    )
    await _mk([project])
    return project


@pytest.mark.asyncio
async def test_delegate_into_project_without_github_repo_is_rejected(client, fake_redis):
    """Delegation inherits a project WITHOUT a GitHub repo and names a reference
    → 422. Without the fix the mere project_id counts as a binding and the worker
    lands in the ad-hoc clone."""
    from app.models.board import Project  # noqa: F401 — Modell registrieren

    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    project = await _board_project_without_repo(board.id)
    lead, lead_token = await _agent(board.id, is_board_lead=True)
    worker, _ = await _agent(board.id, role="developer")

    parent = Task(
        id=uuid.uuid4(),
        board_id=board.id,
        project_id=project.id,
        title="Parent in project without repo",
        status="in_progress",
        assigned_agent_id=lead.id,
    )
    await _mk([parent])
    lead.current_task_id = parent.id
    await _mk([lead])

    p1, p2, p3 = _delegate_patches()
    with p1, p2, p3:
        resp = await client.post(
            f"/api/v1/agent/boards/{board.id}/delegate",
            json={
                "title": "Fix with reference",
                "description": "Der Fehler sitzt in backend/app/routers/agent_scoped.py:1289.",
                "assigned_agent_id": str(worker.id),
            },
            headers={"Authorization": f"Bearer {lead_token}"},
        )
    assert resp.status_code == 422, resp.text
    assert "agent_scoped.py:1289" in resp.text

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        leftovers = (await s.exec(select(Task).where(Task.board_id == board.id))).all()
    assert [t.id for t in leftovers] == [parent.id], (
        "a rejected delegation must not leave a card behind"
    )


@pytest.mark.asyncio
async def test_agent_create_task_into_project_without_github_repo_is_rejected(
    client, fake_redis
):
    """The same case on the second create path (POST /tasks) — otherwise the
    rule could be bypassed via the other endpoint."""
    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    project = await _board_project_without_repo(board.id)
    agent, token = await _agent(board.id, is_board_lead=True)

    resp = await client.post(
        f"/api/v1/agent/boards/{board.id}/tasks",
        json={
            "title": "Card with reference",
            "project_id": str(project.id),
            "description": "Siehe frontend-v2/src/components/chat/Composer.tsx:610.",
        },
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 422, resp.text
    assert "Composer.tsx:610" in resp.text


@pytest.mark.asyncio
async def test_waiver_is_recorded_even_when_the_project_has_no_repo(client, fake_redis):
    """The control sample for the rejection: a project binding without a repo is not a
    binding — so `--no-repo-reason` must yield a documented exception here.
    Otherwise the way out would be impossible exactly where it is needed,
    and the comment check (`not resolved_repo_id and project_id is
    None`) would trail behind the rejection."""
    from app.models.task import TaskComment

    board = Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    await _mk([board])
    project = await _board_project_without_repo(board.id)
    lead, lead_token = await _agent(board.id, is_board_lead=True)
    worker, _ = await _agent(board.id, role="researcher")

    parent = Task(
        id=uuid.uuid4(),
        board_id=board.id,
        project_id=project.id,
        title="Parent in project without repo",
        status="in_progress",
        assigned_agent_id=lead.id,
    )
    await _mk([parent])
    lead.current_task_id = parent.id
    await _mk([lead])

    p1, p2, p3 = _delegate_patches()
    with p1, p2, p3:
        resp = await client.post(
            f"/api/v1/agent/boards/{board.id}/delegate",
            json={
                "title": "Docs for the reference",
                "description": "Beschreibe backend/app/routers/agent_scoped.py:1289 im Handbuch.",
                "assigned_agent_id": str(worker.id),
                "no_repo_reason": "Docs only, no code in the repo",
            },
            headers={"Authorization": f"Bearer {lead_token}"},
        )
    assert resp.status_code == 201, resp.text
    subtask_id = uuid.UUID(resp.json()["subtask_id"])

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        comments = (
            await s.exec(select(TaskComment).where(TaskComment.task_id == subtask_id))
        ).all()
    waiver = [c for c in comments if c.comment_type == "repo_binding_waiver"]
    assert len(waiver) == 1, (
        "a project binding without a GitHub repo is not a binding — the "
        "exception must therefore be documented"
    )
