"""Incident: review card lands with the board lead instead of Rex.

Card 09dc3c11 ("Latecomer PR #500") went to Boss (board lead), not to
Rex, because find_reviewer() returns via find_agent_by_role()'s board-lead fallback
before its own name fallback (which would never have reached Rex
filtered by role=None anyway) even runs.

Reproduces exactly the board constellation from the incident: Rex carries a
free-text role ("Review & Security Expert - code reviews, PRs, security,
quality assurance") instead of the enum value "reviewer", because the model validates the
role only on creation - legacy data with free text stays in the DB.
The test therefore writes the free-text role via a raw UPDATE (bypassing the
Pydantic validation), exactly like the real row in the production DB.
"""
import uuid

import pytest
from sqlalchemy import update as _sa_update

from app.models.agent import Agent
from app.scopes import AgentRole


async def _set_freetext_role(session, agent_id: uuid.UUID, freetext: str) -> None:
    """Write a role value the Pydantic validator would reject on create.

    Mirrors how legacy rows end up with freetext role: SQLAlchemy ORM
    reconstruction from a DB row does not re-run field_validator(mode="before"),
    so a raw UPDATE is the only way to reproduce the real broken state.
    """
    await session.exec(
        _sa_update(Agent).where(Agent.id == agent_id).values(role=freetext)
    )
    await session.commit()


@pytest.mark.asyncio
async def test_find_reviewer_finds_rex_not_board_lead_when_role_is_freetext(
    session, make_board, make_agent,
):
    """Incident 09dc3c11: Rex has a free-text role, Boss is board lead.

    find_reviewer() must return Rex (name fallback), NEVER the
    board lead — not even as find_agent_by_role()'s built-in
    board-lead fallback, which is the wrong answer for a reviewer search.
    """
    board = await make_board()
    rex = await make_agent(name="Rex", role=None, board_id=board.id)
    await _set_freetext_role(
        session, rex.id,
        "Review & Security Expert — code reviews, PRs, security, quality assurance",
    )
    boss = await make_agent(
        name="Boss", role=None, board_id=board.id, is_board_lead=True,
    )
    await _set_freetext_role(session, boss.id, "Board Lead — orchestration, planning")

    from app.services.work_context import find_reviewer
    result = await find_reviewer(session, board.id)

    assert result is not None
    assert result.id == rex.id, (
        f"find_reviewer lieferte {result.name if result else None} "
        f"({result.id if result else None}), erwartet Rex ({rex.id}) — "
        f"not Boss ({boss.id})"
    )


@pytest.mark.asyncio
async def test_find_reviewer_returns_none_without_silent_board_lead_when_no_reviewer_exists(
    session, make_board, make_agent,
):
    """No reviewer on the board (neither role nor name) → None, NOT board lead.

    A card must not silently land with the board lead (and thereby in the
    operator's approval inbox) just because find_agent_by_role() internally
    has a board-lead fallback for the normal dispatch logic. The
    caller (handle_review_handoff) already treats None correctly as a
    visible "no reviewer assigned" state instead of a silent escalation.
    """
    board = await make_board()
    boss = await make_agent(
        name="Boss", role=None, board_id=board.id, is_board_lead=True,
    )
    await _set_freetext_role(session, boss.id, "Board Lead — orchestration, planning")
    # No agent with "rex"/"review" in the name, none with role="reviewer"

    from app.services.work_context import find_reviewer
    result = await find_reviewer(session, board.id)

    assert result is None, (
        f"find_reviewer returned {result.name if result else None} instead of None — "
        f"card would have silently landed with the board lead"
    )
