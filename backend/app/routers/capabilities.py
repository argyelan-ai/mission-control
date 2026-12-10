"""Capabilities — skills, CLI plugins and MCP servers read through one registry.

``GET /api/v1/capabilities`` lists every installed item of every kind in
``services/capabilities.py`` in one shape, with — per active agent — whether
it is enabled (the agent's allowlist field) and whether it takes effect there
(``install_executor.effect_reason``, which reads the harness capability
matrix in ``harness_compat``). A name an agent's allowlist holds that is not
installed (any more) is listed with state ``missing``. ``?agent=<id>`` keeps
only that agent's column. Read-only: nothing is written or synced.

The answer carries no harness or runtime: the UI reads ``takes_effect`` and
``reason`` and never decides by harness itself.

The older per-kind routes (``/skills``, ``/plugins``, ``/mcp-servers``,
``/agents/{id}/skills``, ``/agents/{id}/mcp-servers``) stay until the new
capabilities page replaces the old skills page; they are removed in its
clean-up PR.
"""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import require_user
from app.database import get_session
from app.models.agent import Agent
from app.services import capabilities
from app.services.capabilities import KindError, Reason, State
from app.services.install_executor import effect_reason

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["capabilities"])


class CapabilityKindOut(BaseModel):
    id: str
    count: int
    #: Set when the kind's listing failed; its items are then absent.
    error: KindError | None = None
    runs_code: bool


class CapabilitiesAgent(BaseModel):
    id: str
    name: str


class CapabilityAgentRow(BaseModel):
    agent_id: str
    enabled: bool
    #: Enabled because the agent's allowlist is ``None`` (= all).
    via_all: bool
    takes_effect: bool
    reason: Reason | None = None


class CapabilityEntry(BaseModel):
    kind: str
    name: str
    display_name: str
    description: str | None = None
    source: str | None = None
    version: str | None = None
    state: State
    runs_code: bool
    agents: list[CapabilityAgentRow]


class CapabilitiesResponse(BaseModel):
    kinds: list[CapabilityKindOut]
    agents: list[CapabilitiesAgent]
    capabilities: list[CapabilityEntry]
    total: int


def _items_of(kind: capabilities.CapabilityKind) -> tuple[list[capabilities.CapabilityItem], str | None]:
    """One kind's items; a kind that fails to list yields ``list_failed``
    instead of taking the whole answer down."""
    try:
        return list(kind.list_items()), None
    except Exception as e:  # a provider reads disk; never let one kill the list
        logger.warning("capability kind %s failed to list: %s", kind.id, e)
        return [], "list_failed"


@router.get("/capabilities", response_model=CapabilitiesResponse)
async def list_capabilities(
    response: Response,
    agent: uuid.UUID | None = Query(
        None, description="Only this agent's column (an active agent's id)."),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
) -> CapabilitiesResponse:
    """All capabilities of all kinds, each with its per-agent state."""
    query = select(Agent).where(Agent.archived_at.is_(None))
    if agent is not None:
        query = query.where(Agent.id == agent)
    result = await session.exec(query.order_by(Agent.name))
    agents = list(result.all())
    if agent is not None and not agents:
        raise HTTPException(status_code=404, detail="agent not found")

    kinds_out: list[CapabilityKindOut] = []
    caps_out: list[CapabilityEntry] = []
    for kind in capabilities.all_kinds():
        items, error = _items_of(kind)
        selections = {a.id: getattr(a, kind.agent_field, None) for a in agents}
        if error is None:
            # Only when the listing worked can "not installed" be told.
            items = capabilities.with_missing(items, list(selections.values()))
        kinds_out.append(CapabilityKindOut(
            id=kind.id, count=len(items), error=error, runs_code=kind.runs_code))
        # The static "does it load" answer depends only on agent and kind.
        effect = {a.id: effect_reason(a, kind.id) for a in agents}
        for item in items:
            rows = [
                CapabilityAgentRow(
                    agent_id=str(a.id),
                    enabled=capabilities.enabled_for(selections[a.id], item.name),
                    via_all=selections[a.id] is None,
                    takes_effect=effect[a.id] is None,
                    reason=effect[a.id],
                )
                for a in agents
            ]
            caps_out.append(CapabilityEntry(
                kind=kind.id,
                name=item.name,
                display_name=item.display_name,
                description=item.description,
                source=item.source,
                version=item.version,
                state=item.state,
                runs_code=kind.runs_code,
                agents=rows,
            ))

    response.headers["Cache-Control"] = "no-store"
    return CapabilitiesResponse(
        kinds=kinds_out,
        agents=[CapabilitiesAgent(id=str(a.id), name=a.name) for a in agents],
        capabilities=caps_out,
        total=len(caps_out),
    )
