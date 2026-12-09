"""Capabilities — skills, CLI plugins and MCP servers read through one registry.

``GET /api/v1/capabilities`` lists every installed item of every kind in
``services/capabilities.py`` in one shape, with — per active agent — whether
it is enabled (the agent's allowlist field) and whether it takes effect there
(``install_executor.effect_reason``, which reads the harness capability
matrix in ``harness_compat``). Read-only: nothing is written or synced.

The older per-kind routes (``/skills``, ``/plugins``, ``/mcp-servers``,
``/agents/{id}/skills``, ``/agents/{id}/mcp-servers``) stay until the new
capabilities page replaces the old skills page; they are removed in its
clean-up PR.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import require_user
from app.database import get_session
from app.models.agent import Agent
from app.services import capabilities
from app.services.install_executor import effect_reason

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["capabilities"])


def _items_of(kind: capabilities.CapabilityKind) -> tuple[list[capabilities.CapabilityItem], str | None]:
    """One kind's items; a kind that fails to list yields ``list_failed``
    instead of taking the whole answer down."""
    try:
        return list(kind.list_items()), None
    except Exception as e:  # a provider reads disk; never let one kill the list
        logger.warning("capability kind %s failed to list: %s", kind.id, e)
        return [], "list_failed"


@router.get("/capabilities")
async def list_capabilities(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """All capabilities of all kinds, each with its per-agent state."""
    result = await session.exec(
        select(Agent).where(Agent.archived_at.is_(None)).order_by(Agent.name)
    )
    agents = list(result.all())

    kinds_out = []
    caps_out = []
    for kind in capabilities.all_kinds():
        items, error = _items_of(kind)
        kinds_out.append({"id": kind.id, "count": len(items), "error": error})
        # The static "does it load" answer depends only on agent and kind.
        effect = {a.id: effect_reason(a, kind.id) for a in agents}
        for item in items:
            rows = []
            for a in agents:
                selection = getattr(a, kind.agent_field, None)
                reason = effect[a.id]
                rows.append({
                    "agent_id": str(a.id),
                    "enabled": capabilities.enabled_for(selection, item.name),
                    "via_all": selection is None,
                    "takes_effect": reason is None,
                    "reason": reason,
                })
            caps_out.append({
                "kind": kind.id,
                "name": item.name,
                "display_name": item.display_name,
                "description": item.description,
                "source": item.source,
                "version": item.version,
                "state": item.state,
                "agents": rows,
            })

    return JSONResponse(
        content={
            "kinds": kinds_out,
            "agents": [
                {"id": str(a.id), "name": a.name, "agent_runtime": a.agent_runtime,
                 "harness": a.harness}
                for a in agents
            ],
            "capabilities": caps_out,
            "total": len(caps_out),
        },
        headers={"Cache-Control": "no-store"},
    )
