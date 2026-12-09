"""Review cards get a prepared working folder at dispatch.

Incident 2026-09-12 (task dd4bf92c): the general workspace path
(setup_git_workspace_for_dispatch) runs on EVERY dispatch of the same task
— also on the review handoff — and always creates a fresh branch from
main. For the reviewer that means: the folder is not empty,
but without the PR changes. The reviewer had to fetch the PR state by hand
and was blocked for 81 minutes before this was recognised as the
normal state.

Fix: with `task.dispatch_intent == "review_handoff"` the
PR state is checked out instead (`gh pr checkout`) and the target SHA is written as a comment onto
the card. If that fails (checkout error or no
PR number found), the card is visibly blocked instead of being dispatched silently with an
empty/stale folder.
"""
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.board import Board, Project
from app.models.repo import Repo
from app.models.task import Task, TaskComment

from tests.conftest import test_engine


async def _mk(objs: list):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        for o in objs:
            s.add(o)
        await s.commit()
        for o in objs:
            await s.refresh(o)


def _board(**kw) -> Board:
    return Board(id=uuid.uuid4(), name="B", slug=f"b-{uuid.uuid4().hex[:6]}",
                 auto_dispatch_enabled=False, **kw)


def _repo(**kw) -> Repo:
    d = dict(full_name=f"acme/tool-{uuid.uuid4().hex[:5]}",
             url="https://github.com/acme/tool")
    d.update(kw)
    return Repo(**d)


def _reviewer(board) -> Agent:
    return Agent(
        id=uuid.uuid4(), name=f"Rex-{uuid.uuid4().hex[:6]}", role="reviewer",
        board_id=board.id, agent_runtime="cli-bridge", model="x",
        workspace_path="/tmp/reviewer-ws",
    )


async def _seed_review_task(*, with_pr_number: bool = True) -> tuple[uuid.UUID, uuid.UUID]:
    """Returns (reviewer_id, task_id). Task has repo_id set + dispatch_intent
    review_handoff (as handle_review_handoff leaves it) and, unless
    with_pr_number=False, the explicit task.pr_number field (Option B,
    Boss decision 2026-09-13 — NOT the 'PR erstellt:' comment heuristic)."""
    board, repo = _board(), _repo(full_name="acme/mytool", url="https://github.com/acme/mytool")
    reviewer = _reviewer(board)
    await _mk([board, repo, reviewer])

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        task = Task(
            board_id=board.id, title="Fix the thing", status="review",
            repo_id=repo.id, assigned_agent_id=reviewer.id,
            dispatch_intent="review_handoff",
            pr_number=148 if with_pr_number else None,
            pr_url="https://github.com/acme/mytool/pull/148" if with_pr_number else None,
        )
        s.add(task)
        await s.commit()
        await s.refresh(task)
        return reviewer.id, task.id


# ── Review card gets the PR state ──────────────────────────────────

@pytest.mark.asyncio
async def test_review_dispatch_checks_out_pr_head(fake_redis):
    """Review card with repo_id + PR comment: gh pr checkout instead of a
    fresh branch from main."""
    from app.services.task_context_builder import setup_git_workspace_for_dispatch

    reviewer_id, task_id = await _seed_review_task()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        reviewer = await s.get(Agent, reviewer_id)
        task = await s.get(Task, task_id)

        with patch(
            "app.services.git_service.git_service.prepare_review_checkout",
            new=AsyncMock(return_value=("/tmp/reviewer-ws/mytool", "abc123deadbeef")),
        ) as checkout, \
             patch(
            "app.services.git_service.git_service.setup_git_identity",
            new=AsyncMock(),
        ):
            ok = await setup_git_workspace_for_dispatch(task, reviewer, s)

    assert ok is True
    checkout.assert_awaited_once()
    args = checkout.await_args.args
    assert args[0] == "/tmp/reviewer-ws"
    assert args[1] == "https://github.com/acme/mytool.git"
    assert args[2] == "mytool"
    assert args[3] == 148  # PR number from the "PR erstellt:" comment  # lang-de-ok: marker emitted by production code

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        fresh = await s.get(Task, task_id)
        assert fresh.workspace_path == "/tmp/reviewer-ws/mytool"
        assert fresh.status != "blocked"


# ── Target SHA lands on the card ───────────────────────────────────────

@pytest.mark.asyncio
async def test_review_dispatch_writes_target_sha_to_card(fake_redis):
    """Definition of Done: the target SHA is on the card, so that the reviewer
    can prove their checked SHA against the PR head without
    resolving it themselves."""
    from app.services.task_context_builder import setup_git_workspace_for_dispatch

    reviewer_id, task_id = await _seed_review_task()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        reviewer = await s.get(Agent, reviewer_id)
        task = await s.get(Task, task_id)

        with patch(
            "app.services.git_service.git_service.prepare_review_checkout",
            new=AsyncMock(return_value=("/tmp/reviewer-ws/mytool", "cafef00d1234")),
        ), patch(
            "app.services.git_service.git_service.setup_git_identity",
            new=AsyncMock(),
        ):
            ok = await setup_git_workspace_for_dispatch(task, reviewer, s)

    assert ok is True
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        comments = list((await s.exec(
            select(TaskComment).where(TaskComment.task_id == task_id)
        )).all())
        sha_comments = [c for c in comments if "cafef00d1234" in c.content]
        assert len(sha_comments) == 1, "target SHA must be on the card as a comment"
        assert "Ziel-SHA" in sha_comments[0].content  # lang-de-ok: production comment text


# ── A checkout failure is visible, no silent empty folder ───────

@pytest.mark.asyncio
async def test_review_dispatch_checkout_failure_is_visible_not_silent(fake_redis):
    """gh pr checkout fails (e.g. PR closed, network) —
    the card must be visibly blocked, NOT dispatched silently with an empty/stale
    folder."""
    from app.services.task_context_builder import setup_git_workspace_for_dispatch

    reviewer_id, task_id = await _seed_review_task()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        reviewer = await s.get(Agent, reviewer_id)
        task = await s.get(Task, task_id)

        with patch(
            "app.services.git_service.git_service.prepare_review_checkout",
            new=AsyncMock(side_effect=RuntimeError("gh: pull request #148 is closed")),
        ), patch(
            "app.services.task_lifecycle.apply_terminal_unassign",
            new=AsyncMock(),
        ):
            ok = await setup_git_workspace_for_dispatch(task, reviewer, s)

    assert ok is False

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        fresh = await s.get(Task, task_id)
        assert fresh.status == "blocked"

        comments = list((await s.exec(
            select(TaskComment).where(TaskComment.task_id == task_id)
        )).all())
        blockers = [c for c in comments if c.comment_type == "blocker"]
        assert len(blockers) == 1
        assert "Review-Workspace nicht vorbereitet" in blockers[0].content
        assert "is closed" in blockers[0].content


@pytest.mark.asyncio
async def test_review_dispatch_missing_pr_number_is_visible_not_silent(fake_redis):
    """Known gap: registry repo tasks do not get the 'PR erstellt:'
    comment automatically today (see mc-ask to the boss, task dd4bf92c).
    If the PR number is missing, the card must still be visibly blocked —
    no guessing from the title, no silent empty folder."""
    from app.services.task_context_builder import setup_git_workspace_for_dispatch

    reviewer_id, task_id = await _seed_review_task(with_pr_number=False)

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        reviewer = await s.get(Agent, reviewer_id)
        task = await s.get(Task, task_id)

        with patch(
            "app.services.git_service.git_service.prepare_review_checkout",
            new=AsyncMock(),
        ) as checkout, patch(
            "app.services.task_lifecycle.apply_terminal_unassign",
            new=AsyncMock(),
        ):
            ok = await setup_git_workspace_for_dispatch(task, reviewer, s)

    assert ok is False
    checkout.assert_not_awaited()  # no guess attempt, no checkout without a PR number

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        fresh = await s.get(Task, task_id)
        assert fresh.status == "blocked"

        comments = list((await s.exec(
            select(TaskComment).where(TaskComment.task_id == task_id)
        )).all())
        blockers = [c for c in comments if c.comment_type == "blocker"]
        assert len(blockers) == 1
        assert "Keine PR-Nummer" in blockers[0].content


# ── Regression: Entwickler-Karten verhalten sich unveraendert ──────────

@pytest.mark.asyncio
async def test_developer_dispatch_unaffected_by_review_branch(fake_redis):
    """dispatch_intent != review_handoff -> the new review branch must not
    be entered at all; the existing registry repo path (branch
    from main, no PR checkout) keeps running unchanged."""
    from app.services.task_context_builder import setup_git_workspace_for_dispatch

    board, repo = _board(), _repo(full_name="acme/mytool", url="https://github.com/acme/mytool")
    agent = Agent(
        id=uuid.uuid4(), name="Worker", role="Developer", board_id=board.id,
        agent_runtime="cli-bridge", model="x", workspace_path="/tmp/dev-ws",
    )
    await _mk([board, repo, agent])

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        task = Task(
            board_id=board.id, title="Fix bug", status="inbox",
            repo_id=repo.id, assigned_agent_id=agent.id,
        )  # dispatch_intent default == "root"
        s.add(task)
        await s.commit()
        await s.refresh(task)

        with patch("app.services.dispatch.is_backend_writable_path", return_value=True), \
             patch("app.services.git_service.git_service.ensure_workspace",
                   new=AsyncMock(return_value="/tmp/dev-ws/mytool")) as ensure, \
             patch("app.services.git_service.git_service.create_task_worktree",
                   new=AsyncMock(return_value="/tmp/dev-ws/mytool-wt")), \
             patch("app.services.git_service.git_service.setup_git_identity",
                   new=AsyncMock()), \
             patch("app.services.git_service.git_service.prepare_review_checkout",
                   new=AsyncMock()) as checkout:
            ok = await setup_git_workspace_for_dispatch(task, agent, s)

    assert ok is True
    ensure.assert_awaited_once()  # normal developer path ran
    checkout.assert_not_awaited()  # review branch was not entered at all
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        fresh = await s.get(Task, task.id)
    assert fresh.workspace_path == "/tmp/dev-ws/mytool-wt"


# ── Write path: handle_review_pr_creation sets the field (project_id path) ─

@pytest.mark.asyncio
async def test_handle_review_pr_creation_persists_pr_number_field():
    """Boss decision (option B, task dd4bf92c, 2026-09-13): the
    backend path that creates the PR itself (project_id) must fill the
    reliable `pr_number`/`pr_url` column — in addition to the
    unchanged `PR erstellt:` comment (pitfall H), not instead of it."""
    from app.routers.agent_git import handle_review_pr_creation

    board = _board()
    project = Project(
        id=uuid.uuid4(), board_id=board.id, name="AI Project",
        github_repo_url="https://github.com/test-owner/ai-project.git",
    )
    agent = Agent(
        id=uuid.uuid4(), name="Worker", role="developer",
        agent_runtime="cli-bridge", workspace_path="/tmp/dev-ws",
    )
    await _mk([board, project, agent])

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        task = Task(
            board_id=board.id, title="Fix the thing", status="in_progress",
            project_id=project.id, assigned_agent_id=agent.id,
        )
        s.add(task)
        await s.commit()
        await s.refresh(task)

        with patch("app.services.git_service.git_service._run_cmd", new=AsyncMock()), \
             patch("app.services.git_service.git_service.push_branch", new=AsyncMock()), \
             patch("app.services.git_service.git_service.create_pr",
                   new=AsyncMock(return_value="https://github.com/test-owner/ai-project/pull/271")):
            pr_url = await handle_review_pr_creation(s, task, agent)

    assert pr_url == "https://github.com/test-owner/ai-project/pull/271"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        fresh = await s.get(Task, task.id)
        assert fresh.pr_number == 271
        assert fresh.pr_url == "https://github.com/test-owner/ai-project/pull/271"

        # The existing comment contract stays untouched (pitfall H).
        comments = list((await s.exec(
            select(TaskComment).where(TaskComment.task_id == task.id)
        )).all())
        marker = [c for c in comments if "PR erstellt:" in c.content]
        assert len(marker) == 1
