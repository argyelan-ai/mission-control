"""Tests for AgentRole enum, get_default_scopes(), Agent.role validator, find_agent_by_role()."""
import uuid
from unittest.mock import AsyncMock, patch

import pytest

from app.scopes import AgentRole, DEFAULT_SCOPES, get_default_scopes, ALL_SCOPES, WORKER_ROLES, NON_WORKER_ROLES


# ── AgentRole Enum Tests ──────────────────────────────────────────────


def test_agent_role_values():
    """All 10 roles are defined."""
    assert set(AgentRole) == {
        AgentRole.LEAD, AgentRole.DEVELOPER, AgentRole.REVIEWER,
        AgentRole.TESTER, AgentRole.PLANNER, AgentRole.RESEARCHER,
        AgentRole.DEPLOYER, AgentRole.WRITER, AgentRole.ORCHESTRATOR,
        AgentRole.RELAY,
    }


def test_agent_role_matches_default_scopes_keys():
    """Every AgentRole has an entry in DEFAULT_SCOPES."""
    for role in AgentRole:
        assert role in DEFAULT_SCOPES, f"AgentRole.{role.name} missing from DEFAULT_SCOPES"


def test_worker_roles():
    assert WORKER_ROLES == frozenset({AgentRole.DEVELOPER, AgentRole.DEPLOYER})


def test_non_worker_roles():
    assert NON_WORKER_ROLES == frozenset({AgentRole.PLANNER, AgentRole.RESEARCHER, AgentRole.WRITER, AgentRole.ORCHESTRATOR})


# ── get_default_scopes() Tests ────────────────────────────────────────


def test_get_default_scopes_with_enum():
    """Lookup with AgentRole enum works."""
    scopes = get_default_scopes(AgentRole.DEVELOPER)
    assert "tasks:read" in scopes
    assert "tasks:write" in scopes


def test_get_default_scopes_with_string():
    """Legacy: lookup with string still works."""
    scopes = get_default_scopes("developer")
    assert "tasks:read" in scopes


def test_get_default_scopes_with_uppercase_string():
    """Legacy: case-insensitive string lookup."""
    scopes = get_default_scopes("REVIEWER")
    assert "tasks:read" in scopes


def test_get_default_scopes_unknown_returns_all():
    """Unknown template name → every scope except the opt-in ones (ADR-110 §4)."""
    from app.scopes import DEFAULT_ALL_SCOPES

    scopes = get_default_scopes("unknown_role")
    assert scopes == list(DEFAULT_ALL_SCOPES)


def test_get_default_scopes_lead_has_all():
    """Lead has every scope except the opt-in ones (ADR-110 §4)."""
    from app.scopes import DEFAULT_ALL_SCOPES

    scopes = get_default_scopes(AgentRole.LEAD)
    assert scopes == list(DEFAULT_ALL_SCOPES)


# ── Agent.role Validator Tests ────────────────────────────────────────


def test_agent_role_validator_valid():
    from app.models.agent import Agent
    agent = Agent(name="TestAgent", role="developer")
    assert agent.role == "developer"


def test_agent_role_validator_none():
    from app.models.agent import Agent
    agent = Agent(name="TestAgent", role=None)
    assert agent.role is None


def test_agent_role_validator_invalid():
    from app.models.agent import Agent
    # SQLModel table=True uses model_validate for Pydantic validation
    with pytest.raises(Exception):
        Agent.model_validate({"name": "TestAgent", "role": "hacker"})


def test_agent_role_validator_all_roles():
    from app.models.agent import Agent
    for role in AgentRole:
        agent = Agent(name="Test", role=role.value)
        assert agent.role == role.value


# ── find_agent_by_role() Tests ────────────────────────────────────────


@pytest.mark.asyncio
async def test_find_agent_by_role_finds_correct_role(session, make_board, make_agent):
    """Finds agent with matching role."""
    board = await make_board()
    reviewer = await make_agent(
        name="Rex", role="reviewer", board_id=board.id,     )
    developer = await make_agent(
        name="Cody", role="developer", board_id=board.id,     )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(session, board.id, AgentRole.REVIEWER)
    assert result is not None
    assert result.id == reviewer.id


@pytest.mark.asyncio
async def test_find_agent_by_role_fallback_to_lead(session, make_board, make_agent):
    """Falls back to board lead when no role is found."""
    board = await make_board()
    lead = await make_agent(
        name="Henry", role="lead", board_id=board.id,
        is_board_lead=True,     )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(session, board.id, AgentRole.REVIEWER)
    assert result is not None
    assert result.id == lead.id


@pytest.mark.asyncio
async def test_find_agent_by_role_exclude(session, make_board, make_agent):
    """Exclude filter works."""
    board = await make_board()
    reviewer = await make_agent(
        name="Rex", role="reviewer", board_id=board.id,     )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(
        session, board.id, AgentRole.REVIEWER, exclude_agent_id=reviewer.id,
    )
    # No other reviewer, no board lead → None
    assert result is None


@pytest.mark.asyncio
async def test_find_agent_by_role_least_busy(session, make_board, make_agent, make_task):
    """With multiple candidates: agent with fewer active tasks is preferred."""
    board = await make_board()
    dev1 = await make_agent(
        name="Dev1", role="developer", board_id=board.id,     )
    dev2 = await make_agent(
        name="Dev2", role="developer", board_id=board.id,     )

    # dev1 has 2 active tasks, dev2 has 0
    await make_task(board_id=board.id, status="in_progress", assigned_agent_id=dev1.id)
    await make_task(board_id=board.id, status="in_progress", assigned_agent_id=dev1.id)

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(session, board.id, AgentRole.DEVELOPER)
    assert result is not None
    assert result.id == dev2.id


@pytest.mark.asyncio
async def test_find_agent_by_role_counts_held_review_cards(
    session, make_board, make_agent, make_task,
):
    """Held review cards count towards the load — a reviewer with 5
    waiting reviews and 0 turns is NOT chosen."""
    board = await make_board()
    busy = await make_agent(name="Busy Rex", role="reviewer", board_id=board.id)
    free = await make_agent(name="Free Rex", role="reviewer", board_id=board.id)

    # Busy holds 5 reviews, but runs 0 turns (no in_progress).
    for i in range(5):
        await make_task(
            board_id=board.id, title=f"Review {i}",
            status="review", assigned_agent_id=busy.id,
        )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(session, board.id, AgentRole.REVIEWER)
    assert result is not None
    assert result.id == free.id


@pytest.mark.asyncio
async def test_find_agent_by_role_skips_offline_reviewer(session, make_board, make_agent):
    """Offline reviewer (last_seen_at stale) is not chosen."""
    from datetime import timedelta
    from app.utils import utcnow

    board = await make_board()
    offline = await make_agent(
        name="Offline Rex", role="reviewer", board_id=board.id,
        last_seen_at=utcnow() - timedelta(hours=1),
    )
    online = await make_agent(
        name="Online Rex", role="reviewer", board_id=board.id,
        last_seen_at=utcnow(),
    )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(session, board.id, AgentRole.REVIEWER)
    assert result is not None
    assert result.id == online.id
    assert result.id != offline.id


@pytest.mark.asyncio
async def test_find_agent_by_role_none_when_only_offline_reviewer(
    session, make_board, make_agent,
):
    """Only offline reviewers, no lead → explicitly None (no silent fallback)."""
    from datetime import timedelta
    from app.utils import utcnow

    board = await make_board()
    await make_agent(
        name="Offline Rex", role="reviewer", board_id=board.id,
        last_seen_at=utcnow() - timedelta(hours=1),
    )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(session, board.id, AgentRole.REVIEWER)
    assert result is None


@pytest.mark.asyncio
async def test_find_agent_by_role_excludes_author(session, make_board, make_agent):
    """The author of the card (exclude_agent_id) is not chosen — not even
    as the only candidate; no silent fallback to them."""
    board = await make_board()
    author = await make_agent(name="Author Rex", role="reviewer", board_id=board.id)

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(
        session, board.id, AgentRole.REVIEWER, exclude_agent_id=author.id,
    )
    assert result is None


@pytest.mark.asyncio
async def test_handle_review_handoff_never_selects_author(
    make_board, make_agent, make_task,
):
    """End to end (PR author bug, incident 2026-09-13): author of the PR == only reviewer →
    handle_review_handoff returns None and does NOT assign the card."""
    board = await make_board(name="Author Board", slug="author-board")
    developer = await make_agent(
        name="Pr Author", board_id=board.id, role="reviewer", is_board_lead=False,
    )
    task = await make_task(
        board_id=board.id, title="PR Review",
        status="review", assigned_agent_id=developer.id,
    )

    from tests.conftest import test_engine
    from sqlmodel.ext.asyncio.session import AsyncSession

    with (
        patch("app.services.activity.broadcast", new_callable=AsyncMock),
        patch("app.services.operations.get_system_mode", new_callable=AsyncMock, return_value="active"),
    ):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            t = await s.get(type(task), task.id)
            from app.services.task_lifecycle import handle_review_handoff
            result = await handle_review_handoff(s, t, board.id, developer=developer)

        assert result is None
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            t = await s.get(type(task), task.id)
            assert t.assigned_agent_id == developer.id  # unchanged, no self-review
            assert t.dispatch_intent != "review_handoff"


# ── _find_reviewer() Role-Based Tests ────────────────────────────────


@pytest.mark.asyncio
async def test_find_reviewer_by_role(session, make_board, make_agent):
    """Reviewer is found by role='reviewer', not by name."""
    board = await make_board()
    reviewer = await make_agent(
        name="Agent007", role="reviewer", board_id=board.id,     )

    from app.routers.agent_scoped import _find_reviewer
    result = await _find_reviewer(session, board.id)
    assert result is not None
    assert result.id == reviewer.id


@pytest.mark.asyncio
async def test_find_reviewer_legacy_fallback(session, make_board, make_agent):
    """Legacy: agent with 'rex' in its name is found when role=None."""
    board = await make_board()
    rex = await make_agent(
        name="Rex", role=None, board_id=board.id,     )

    from app.routers.agent_scoped import _find_reviewer
    result = await _find_reviewer(session, board.id)
    assert result is not None
    assert result.id == rex.id


# ── Blocker 2: author exclusion at the board-lead stage ─────────────


@pytest.mark.asyncio
async def test_find_agent_by_role_excludes_author_on_board_lead_fallback(
    session, make_board, make_agent,
):
    """Blocker 2 (Rex, PR #148): author exclusion also applies at the
    board-lead stage. No role candidate, the author IS the board lead →
    explicitly None, not the author itself."""
    board = await make_board()
    author = await make_agent(
        name="Author Lead", role="developer", board_id=board.id,
        is_board_lead=True,
    )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(
        session, board.id, AgentRole.REVIEWER, exclude_agent_id=author.id,
    )
    assert result is None, (
        "Author (here: board lead) must not be fallback-selected as their own reviewer"
    )


@pytest.mark.asyncio
async def test_find_agent_by_role_lead_fallback_selects_other_lead(
    session, make_board, make_agent,
):
    """Counter-check: without exclusion the lead stage delivers the (foreign)
    board lead — the stage itself works, only the author is
    excluded."""
    board = await make_board()
    author = await make_agent(
        name="Author", role="developer", board_id=board.id,
        is_board_lead=True,
    )
    other_lead = await make_agent(
        name="Second Lead", role="developer", board_id=board.id,
        is_board_lead=True,
    )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(
        session, board.id, AgentRole.REVIEWER, exclude_agent_id=author.id,
    )
    assert result is not None
    assert result.id == other_lead.id


@pytest.mark.asyncio
async def test_find_agent_by_role_lead_fallback_skips_offline_lead(
    session, make_board, make_agent,
):
    """Liveness also applies at the lead stage: a lead with stale
    last_seen_at is not delivered (dead lead → explicitly None)."""
    from datetime import timedelta
    from app.utils import utcnow

    board = await make_board()
    await make_agent(
        name="Dead Lead", role="developer", board_id=board.id,
        is_board_lead=True, last_seen_at=utcnow() - timedelta(hours=1),
    )

    from app.services.dispatch import find_agent_by_role
    result = await find_agent_by_role(session, board.id, AgentRole.REVIEWER)
    assert result is None


# ── Blocker 3: role_count-Guard in work_context.find_reviewer ────────


@pytest.mark.asyncio
async def test_find_reviewer_no_legacy_fallback_when_reviewer_role_exists(
    session, make_board, make_agent,
):
    """Blocker 3 (Rex, PR #148): If at least one agent with
    role='reviewer' exists, the name-based legacy fallback must NOT fire —
    not even if the role candidate was eliminated (here: author
    exclusion). Without the guard 'Rex reviewer stand-in' (role=None)
    would get the card."""
    board = await make_board()
    author = await make_agent(name="Rex", role="reviewer", board_id=board.id)
    # Legacy candidate: 'rex' in the name, role=None — would bypass the guard
    await make_agent(name="Rex reviewer stand-in", role=None, board_id=board.id)

    from app.services.work_context import find_reviewer
    result = await find_reviewer(session, board.id, exclude_agent_id=author.id)
    assert result is None, (
        "role_count > 0 must lead to the abort — the legacy name fallback "
        "must not bring eliminated role reviewers back in"
    )


@pytest.mark.asyncio
async def test_find_reviewer_legacy_fallback_still_fires_without_role_reviewer(
    session, make_board, make_agent,
):
    """Counter-check to the guard: not a single agent with role='reviewer' on
    the board → legacy name fallback still applies (incident 94fda9f9)."""
    board = await make_board()
    rex = await make_agent(name="Rex", role=None, board_id=board.id)
    author = await make_agent(name="Cody", role="developer", board_id=board.id)

    from app.services.work_context import find_reviewer
    result = await find_reviewer(session, board.id, exclude_agent_id=author.id)
    assert result is not None
    assert result.id == rex.id
