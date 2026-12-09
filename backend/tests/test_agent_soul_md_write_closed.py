"""The agent-scoped SOUL.md write path is closed (concept step V1).

`agents.soul_md` is only the rendered output of `soul_persona_md` +
`SOUL.md.j2` and is overwritten on the next config sync, so an agent write
there was both unapproved and lost. The PUT now refuses with 410 and tells the
agent the right way; the GET keeps working.
"""

import uuid

import pytest
from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.services.tools_md_builder import generate_tools_md
from tests.conftest import test_engine


async def _lead_with_soul(session: AsyncSession):
    from app.auth import generate_agent_token
    from app.models.agent import Agent
    from app.models.board import Board

    board = Board(id=uuid.uuid4(), name="Soul Board", slug=f"soul-{uuid.uuid4().hex[:8]}")
    session.add(board)
    raw_token, token_hash = generate_agent_token()
    agent = Agent(
        id=uuid.uuid4(),
        name="SoulLead",
        board_id=board.id,
        is_board_lead=True,
        agent_token_hash=token_hash,
        scopes=["agents:manage"],
        soul_md="ORIGINAL SOUL",
    )
    session.add(agent)
    await session.commit()
    return agent.id, raw_token


@pytest.mark.asyncio
async def test_agent_put_soul_md_is_refused_and_field_unchanged(client: AsyncClient):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent_id, token = await _lead_with_soul(s)

    resp = await client.put(
        "/api/v1/agent/config/soul_md",
        json={"content": "HIJACKED", "reason": "test"},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 410, resp.text
    detail = resp.json()["detail"]
    assert "operator" in detail and "mc ask" in detail

    from app.models.agent import Agent
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent = await s.get(Agent, agent_id)
        assert agent.soul_md == "ORIGINAL SOUL"


@pytest.mark.asyncio
async def test_agent_get_soul_md_still_works(client: AsyncClient):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        _, token = await _lead_with_soul(s)

    resp = await client.get(
        "/api/v1/agent/config/soul_md",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200
    assert resp.json() == {"content": "ORIGINAL SOUL"}


def test_tools_md_no_longer_teaches_the_soul_write():
    tools_md = generate_tools_md(
        name="Lead", emoji="🤖", raw_token="tok", board_id="board-uuid",
        is_board_lead=True, scopes=["agents:manage"],
    )
    assert "-X PUT \"$MC_API_URL/api/v1/agent/config/soul_md\"" not in tools_md
    # Reading stays documented.
    assert "/api/v1/agent/config/soul_md" in tools_md
