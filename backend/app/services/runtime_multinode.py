"""Cluster helpers for restarting a multi-node runtime (12.09.2026).

A multi-node runtime ("cluster") runs on more than one box: the head
is in ``runtimes.host_id``, the workers in ``runtime_hosts`` (see
``models/runtime_host.py``). For the lifecycle this means: a
``docker restart`` on the head alone is not a restart of the cluster - the worker
keeps its old NCCL group and the new head starves in the rendezvous.

All that lives here is what the router needs from the DB for this: who is head and who
is worker, and the event that makes the restart traceable. The
actual execution stays in ``runtime_manager`` (stop via
``stop_command``, start via ``launch_command``).
"""

import logging

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.models.runtime import Runtime
from app.models.runtime_host import RuntimeHost
from app.services.activity import emit_event

logger = logging.getLogger("mc.runtime_multinode")


def _host_ref(host: Host | None) -> dict | None:
    if host is None:
        return None
    return {"id": str(host.id), "slug": host.slug, "display_name": host.display_name}


async def worker_host_ids(session: AsyncSession, runtime_id, head_host_id) -> list:
    """The boxes from ``runtime_hosts`` that are NOT the head.

    ``runtime_membership.set_members`` deliberately writes the head too (rank 0), so
    it is subtracted here - otherwise a solo row with a head entry would count as
    a cluster.
    """
    rows = (
        await session.exec(
            select(RuntimeHost).where(RuntimeHost.runtime_id == runtime_id)
        )
    ).all()
    return [r.host_id for r in rows if head_host_id is None or r.host_id != head_host_id]


async def resolve_multi_node(
    session: AsyncSession, runtime: dict, runtime_id
) -> tuple[dict, bool]:
    """Is this runtime a cluster - and does its dict know that too?

    ``topology.nodes`` is the declared truth and normally decides.
    ``runtime_hosts`` is the safety net: a row with a worker box whose
    ``topology`` was never filled (created by hand, or from the time before
    the field) would otherwise be treated as solo - i.e. exactly the half restart
    this path is meant to prevent. In that case the dict gets the missing
    topology, so the lifecycle makes the same decision.
    """
    from app.services import runtime_manager

    if runtime_manager.is_multi_node(runtime):
        return runtime, True
    workers = await worker_host_ids(session, runtime_id, runtime.get("host_id"))
    if not workers:
        return runtime, False
    topology = dict(runtime.get("topology") or {})
    topology["nodes"] = len(workers) + 1
    logger.warning(
        "Runtime %s has %s worker box(es) in runtime_hosts, but no "
        "topology.nodes >= 2 - treated as a cluster for the restart.",
        runtime.get("slug"),
        len(workers),
    )
    return {**runtime, "topology": topology}, True


async def describe_nodes(session: AsyncSession, runtime: Runtime) -> dict:
    """Head + worker boxes of a cluster, as the event shows them.

    The head comes from ``runtime.host_id`` (the only truth for it,
    ADR-048). Only the OTHER boxes come from ``runtime_hosts`` - a row
    that names the head there again is skipped, so it does not appear
    twice in the list.
    """
    head = await session.get(Host, runtime.host_id) if runtime.host_id else None
    rows = (
        await session.exec(
            select(RuntimeHost, Host)
            .join(Host, RuntimeHost.host_id == Host.id)  # type: ignore[arg-type]
            .where(RuntimeHost.runtime_id == runtime.id)
            .order_by(RuntimeHost.node_rank)  # type: ignore[arg-type]
        )
    ).all()
    workers: list[dict] = []
    for membership, member_host in rows:
        if runtime.host_id is not None and member_host.id == runtime.host_id:
            continue
        ref = _host_ref(member_host)
        assert ref is not None
        workers.append({**ref, "role": membership.role, "node_rank": membership.node_rank})
    return {"head": _host_ref(head), "workers": workers}


async def emit_restart_multinode(
    session: AsyncSession, runtime: Runtime, nodes: dict
) -> None:
    """Event ``runtime.restart_multinode`` - head and workers by name.

    Deliberately its own event instead of a silent restart: whoever later asks
    "why was the cluster gone for 5 minutes?" sees here that BOTH boxes were
    restarted, and not only the head touched.
    """
    head = (nodes.get("head") or {}).get("slug") or "?"
    worker_slugs = [w.get("slug") or "?" for w in nodes.get("workers") or []]
    workers = ", ".join(worker_slugs) or "—"
    await emit_event(
        session,
        "runtime.restart_multinode",
        f"{runtime.slug}: cluster restarted (head {head}, workers {workers})",
        severity="info",
        detail={
            "runtime_id": str(runtime.id),
            "slug": runtime.slug,
            "head": nodes.get("head"),
            "workers": nodes.get("workers") or [],
        },
    )

