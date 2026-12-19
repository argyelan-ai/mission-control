"""Agent action services — restart an agent (ADR-115 build order, PR 1;
action B3 of the voice plan).

The logic that lived inline in ``routers/agents.py`` ``reset_agent``. The
route keeps auth (a login user, or an agent token with ``agents:manage``)
and calls :func:`restart_agent`. Errors are ``HTTPException`` with the
route's status and detail.
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent


async def restart_agent(session: AsyncSession, agent_id: uuid.UUID) -> Any:
    """Restart an agent by its runtime: a cli-bridge agent's worker through
    the bridge, a host agent through its lifecycle restart. Any other
    runtime answers 410 (the gateway session reset is gone)."""
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if getattr(agent, "agent_runtime", "openclaw") == "cli-bridge":
        # CLI-Bridge agents: restart the worker instead of resetting the session
        from app.routers.cli_terminal import _bridge_post
        agent_slug = agent.name.lower().replace(" ", "-")
        result = _bridge_post(f"/worker/{agent_slug}/restart", {})
        if result is None or not result.get("ok"):
            raise HTTPException(status_code=503, detail=f"Worker restart fehlgeschlagen: {result}")
        return {"ok": True, "message": f"Worker für {agent.name} neu gestartet.", "bridge_result": result}  # lang-de-ok
    if getattr(agent, "agent_runtime", "openclaw") == "host":
        # Phase 26 / HERM-13 follow-up: host-runtime agents delegate to the
        # host-agent lifecycle endpoint (bridge HTTP or SSH + launchctl,
        # depending on the agent). Same code path as
        # POST /host-agents/{id}/restart.
        from app.routers.cli_terminal import _host_agent_lifecycle
        return await _host_agent_lifecycle(agent, "restart")
    # Gateway-based reset removed in Phase 29 (Gateway sunset).
    # Only cli-bridge and host runtimes are supported above; falling through here
    # means the agent has an obsolete agent_runtime value.
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail=(
            "Gateway-based session reset removed in Phase 29 (Gateway sunset). "
            "Only cli-bridge (worker restart) and host (lifecycle restart) "
            "runtimes are supported."
        ),
    )
