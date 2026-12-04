"""Stop ↔ Autostart coupling + Dispatch-Gate (PR 2, Buehne v2 Spec §5/§7).

Two independent things the router needs when stopping a host-bound
runtime — both are pure DB/Redis operations, no SSH, so they stay testable
in pytest without real boxes:

1. ``check_dispatch_gate`` — RUNS BEFORE the actual stop. An agent that is
   currently dispatching on this runtime (or its slot row on the same box,
   Duo) must not be cut off mid-turn. ``force=True`` overrides deliberately.
2. ``apply_stop_autostart_coupling`` — RUNS AFTER a SUCCESSFUL stop.
   If ``hosts.autostart_enabled`` was on, it is switched off — otherwise the
   watcher (``runtime_watcher._maybe_auto_recover``) brings the model that
   was just stopped back within 15 minutes (that was exactly the incident
   that made the ``mc-runtime-pause`` skill necessary).

For Duo (head+worker) autostart hangs on the box where the runtime row
itself sits (``runtime.host_id``) — that is always the head box, because the
catalog switcher creates the Duo instance there (P3, ``recipe_switcher``).
"""

import logging
import uuid

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.host import Host
from app.models.runtime import Runtime
from app.services.activity import emit_event

logger = logging.getLogger("mc.runtime_stop")


async def find_busy_agents(
    session: AsyncSession, runtime_id: uuid.UUID, host_id: uuid.UUID | None
) -> list[Agent]:
    """Agents dispatching against this runtime, or against the slot row of
    the same host (Duo: agents bind to the slot runtime, not to the
    recipe instance itself — ADR-078)."""
    runtime_ids: set[uuid.UUID] = {runtime_id}
    if host_id is not None:
        slot_ids = (
            await session.exec(
                select(Runtime.id).where(
                    Runtime.host_id == host_id, Runtime.is_slot == True  # noqa: E712
                )
            )
        ).all()
        runtime_ids.update(slot_ids)
    agents = (
        await session.exec(
            select(Agent).where(
                Agent.runtime_id.in_(runtime_ids),  # type: ignore[union-attr]
                Agent.current_task_id.is_not(None),
            )
        )
    ).all()
    return list(agents)


def busy_agents_detail(agents: list[Agent]) -> list[dict]:
    return [
        {"name": a.name, "slug": a.slug, "task_id": str(a.current_task_id)}
        for a in agents
    ]


async def emit_stop_forced(session: AsyncSession, runtime: Runtime, agents: list[Agent]) -> None:
    names = ", ".join(a.name for a in agents) or "—"
    await emit_event(
        session,
        "runtime.stop_forced",
        f"{runtime.slug}: stop forced despite running work ({names})",
        severity="warning",
        detail={
            "runtime_id": str(runtime.id),
            "slug": runtime.slug,
            "agents": busy_agents_detail(agents),
        },
    )


async def apply_stop_autostart_coupling(
    session: AsyncSession, host_id: uuid.UUID | None
) -> dict:
    """After a successful stop: switch off the box's autostart if it was on.

    Always returns a dict (even if there was nothing to do), so the
    router can merge it into the response as-is.
    """
    if host_id is None:
        return {"autostart_disabled": False, "host_slug": None}
    host = await session.get(Host, host_id)
    if host is None:
        return {"autostart_disabled": False, "host_slug": None}
    if not host.autostart_enabled:
        return {"autostart_disabled": False, "host_slug": host.slug}
    host.autostart_enabled = False
    session.add(host)
    await session.commit()
    await emit_event(
        session,
        "host.autostart_disabled_by_stop",
        f"{host.slug}: autostart switched off because the model was stopped manually",
        severity="info",
        detail={"host_id": str(host.id), "slug": host.slug},
    )
    return {"autostart_disabled": True, "host_slug": host.slug}
