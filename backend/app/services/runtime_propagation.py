"""Runtime → agent model propagation (Runtime & Model Management v1, ADR-054).

When the runtime watcher confirms that an engine serves a different model,
every cli-bridge agent bound to that runtime must reload it.

Two paths, in this order (ADR-078, 2026-09-05):

1. **Reload (omp).** ``docker exec <container> render-omp-config.sh``
   rewrites ``models.yml`` + ``omp.env`` in the running container.
   ``launch-omp.sh`` re-reads ``omp.env`` on every window respawn, and the
   bridge respawns window 0 for every task — so the next task runs on the
   new model, without a restart. Under ``OMP_DRIVER=acp`` there is no
   window-0 omp: there the chat daemon (``acp_chat.py``) and the task path
   (``bridge.py``) read the selector fresh from ``omp.env`` on EVERY new
   session (``docker/omp-bridge/acp_model.py``) — before that, both kept the
   model of their start for days (incident 2026-10-19: "Unknown ACP model").
   Important since all agents of a box hang on the same slot row: one switch
   flags the whole fleet, and serial restarts with a 60 s health window each
   would be minutes of downtime.
2. **Restart (fallback, and the only path for all other harnesses).**
   ``docker restart``: the entrypoint calls ``/internal/bootstrap`` again and
   gets the fresh ``OPENAI_MODEL`` from the DB row.

``respawn_window_only`` is deliberately still NOT in play here — a bare
window respawn WITHOUT rendering first inherits the old tmux environment and
would keep the old model. That is exactly why path 1 renders the file first
and also updates the tmux server environment.

Busy agents are only flagged (``pending_runtime_sync``); the watcher's next
tick retries until the agent is idle. A Redis failure counter trips a circuit
breaker after MAX_SYNC_ATTEMPTS so a broken container cannot restart-loop.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Collection

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.runtime import Runtime
from app.redis_client import RedisKeys, get_redis
from app.services.activity import emit_event
from app.services.agent_runtime_switch import (
    HEALTH_TIMEOUT_RESTART_OMP,
    OMP_READY_SIGNALS,
    _acquire_lock,
    _lock_key,
    _release_lock,
    is_agent_busy,
)
from app.services.harness_compat import derive_harness
from app.services.docker_agent_sync import (
    _agent_slug,
    restart_docker_agent_container,
    sync_docker_agent_files,
    wait_for_agent_healthy,
)

logger = logging.getLogger(__name__)

MAX_SYNC_ATTEMPTS = 3
_FAIL_TTL = 3600  # failure counter window (seconds)
#: Quiet period after giving up (seconds). Live finding 2026-09-06: the counter
#: gave up after 3 attempts and cleared the flag — the watcher set it again
#: in the next round, so there was one more restart round after round
#: ("model sync for <agent> failed (8/3)"). While this key exists, the agent
#: is skipped: at most ONE restart per incident, then 15 minutes of quiet.
#: A forced sync (the operator's button) lifts it.
_GIVEUP_COOLDOWN = 900
#: Pause after a failed attempt before the next one (seconds). Sync and
#: recreate run once per watcher tick — 30 s since 2026-10-20 (was 90 s). A
#: cause that fails fast (a stalled Docker socket on the Mini) would use all
#: MAX_SYNC_ATTEMPTS in about a minute and give up for 15 minutes while the
#: agent keeps the old model. 90 s keeps the old pace: three attempts span at
#: least three minutes, as they did at the 90 s tick. A forced sync (the
#: operator's button) never waits.
SYNC_RETRY_SPACING = 90
#: Health window of the fallback restart for all non-omp harnesses.
_SYNC_HEALTH_TIMEOUT = 60
_OMP_READY_SIGNALS = OMP_READY_SIGNALS  # omp TUI glyphs + ACP sentinel (ADR-049, fix omp-acp-no-tui-window)

#: The script in the omp image that writes ``models.yml`` + ``omp.env``
#: (docker/omp-bridge/render-omp-config.sh, ADR-078). Lives as a symlink in
#: PATH, because ``docker exec`` does not start a login shell.
_OMP_RENDER_SCRIPT = "render-omp-config.sh"
#: A render is writing files plus ONE bootstrap call — seconds.
#: Waiting longer would delay the restart fallback needlessly.
_OMP_RENDER_TIMEOUT = 30


def reload_omp_config(agent: Agent, env: dict[str, str] | None = None) -> dict[str, str]:
    """Re-render the model INSIDE the running container — instead of restarting it.

    Why this is enough (checked in the code, not assumed): ``launch-omp.sh``
    re-reads ``omp.env`` on EVERY ``tmux respawn-window``, and the bridge
    respawns window 0 for every task (``bridge.py``). So the next task runs
    on the new model — without a restart, without the 60-second health
    window, without a trust dialog, and without losing the running session.

    Before ADR-078 that was a nice advantage and since then it is a necessity:
    ALL agents of a box hang on one slot row, so one switch flags the whole
    fleet — restarted serially that would be minutes of downtime.

    ``env`` holds the values the container would get from the bootstrap at
    start (``build_runtime_env``) — they go along as ``docker exec -e``, and
    the script is called with ``--no-bootstrap``. Why not just let the script
    fetch them itself? Live finding 2026-09-06: its ``curl`` did not send the
    ``Authorization: Bearer <INTERNAL_BOOTSTRAP_SECRET>`` that
    ``/internal/bootstrap`` requires — every reload ended with "no model
    known" and fell back to the restart. The script has since been fixed;
    passing the values here is still the right way: the same source as the
    container start, no second truth, and one network hop less.

    Returns ``{"status": "reloaded"|"error: …"}``. An error is no drama:
    the caller falls back to the restart.
    """
    import subprocess

    slug = _agent_slug(agent)
    container_name = f"mc-agent-{slug}"
    # Same tripwire assertion as in the restart path: the name comes
    # ONLY from the agent slug, never from a model or runtime name.
    # A `docker exec` into a model container would be the incident
    # ADR-059 abolished.
    assert container_name.startswith("mc-agent-"), (
        f"refusing to exec into non-agent container {container_name!r}"
    )

    values = {k: v for k, v in (env or {}).items() if v not in (None, "")}
    missing = [k for k in ("OPENAI_BASE_URL", "OPENAI_MODEL") if not values.get(k)]
    if missing:
        # Without a model a render makes no sense — and a blind exec
        # would overwrite the file with the old values.
        return {
            "status": f"error: runtime row provides no {'/'.join(missing)}",
            "container": container_name,
        }

    cmd = ["docker", "exec"]
    for key in sorted(values):
        cmd += ["-e", f"{key}={values[key]}"]
    # --no-bootstrap: the values are already above; the script must NOT
    # fetch them again over the network.
    cmd += [container_name, _OMP_RENDER_SCRIPT, "--no-bootstrap"]
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_OMP_RENDER_TIMEOUT,
        )
    except Exception as exc:  # noqa: BLE001 — any error means "fallback"
        return {"status": f"error: {exc}", "container": container_name}
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()[:200]
        return {"status": f"error: {detail or result.returncode}", "container": container_name}
    return {"status": "reloaded", "container": container_name}


def is_model_sync_target(agent: Agent, runtime: Runtime) -> bool:
    """Is ``agent`` one that a model sync on ``runtime`` acts on?

    The ONE filter for both sides of the sync: ``mark_agents_for_sync`` flags
    only these agents, and the watcher's stale-model net
    (``runtime_watcher._sync_stale_agent_models``) counts only these as
    stale. Two filters that drift apart loop: an agent the net counts but no
    sync can reach stays "stale" forever and re-fires the net every guard
    window (live 2026-10-20: an archived agent did exactly that, and every
    round restarted a host bridge).

    * cli-bridge agents: yes.
    * host (launchd) agents: only when their harness has an adapter
      registered (ADR-064) — ``_sync_one`` reloads them in place via the
      adapter. Without one, the model-changed activity event is their only
      notification.
    * archived agents: never. Live incident 02.10.2026 (PR #739 fallout): an
      archived agent's container is stopped on purpose; flagging it meant the
      next watcher tick (or a force-sync-agents call) restarted it —
      resurrecting a deliberately shut-down agent. There is nothing to reload.
    """
    if agent.archived_at is not None:
        return False
    if agent.sealed is True:
        # ADR-110 PR 5: a sealed place has no fleet container to reload; its
        # model is part of its rendered seal and changes only by removing
        # and provisioning it again.
        return False
    if agent.agent_runtime == "cli-bridge":
        return True
    if agent.agent_runtime == "host":
        from app.services.host_harness_adapter import get_adapter

        return get_adapter(agent.harness or derive_harness(runtime)) is not None
    return False


async def mark_agents_for_sync(
    session: AsyncSession,
    runtime: Runtime,
    *,
    only_ids: Collection[uuid.UUID] | None = None,
) -> int:
    """Flag the agents bound to ``runtime`` for a model re-sync.

    Flags every agent ``is_model_sync_target`` accepts — or, with
    ``only_ids``, only those of them. A runtime-wide change (new model, new
    context window) flags everyone; the watcher's stale-model net passes the
    agents it found stale, so one agent that cannot converge never drags
    the others through a sync (and a host agent through a process restart)
    once per guard window. Returns the number of flagged agents.
    """
    result = await session.exec(select(Agent).where(Agent.runtime_id == runtime.id))
    flagged = 0
    for agent in result.all():
        if only_ids is not None and agent.id not in only_ids:
            continue
        if not is_model_sync_target(agent, runtime):
            continue
        agent.pending_runtime_sync = True
        session.add(agent)
        flagged += 1
    if flagged:
        await session.commit()
    return flagged


async def sync_pending_agents(
    session: AsyncSession,
    *,
    force: bool = False,
    runtime_id: uuid.UUID | None = None,
) -> None:
    """Sync every flagged agent that is idle (or all flagged when ``force``).

    ``runtime_id`` scopes the sync to agents bound to that runtime — used by
    the force-sync-agents endpoint so a manual per-runtime force-sync cannot
    reach (and restart) busy agents bound to unrelated runtimes.
    """
    query = select(Agent).where(Agent.pending_runtime_sync.is_(True))
    if runtime_id is not None:
        query = query.where(Agent.runtime_id == runtime_id)
    result = await session.exec(query)
    for agent in result.all():
        if is_agent_busy(agent) and not force:
            continue
        await _sync_one(session, agent, force=force)


async def _sync_one(session: AsyncSession, agent: Agent, *, force: bool = False) -> None:
    if agent.archived_at is not None:
        # Defense in depth: mark_agents_for_sync no longer flags archived
        # agents, but a row flagged before that fix (or a stray write) must
        # still never reach restart/reload here — just clear the flag.
        agent.pending_runtime_sync = False
        session.add(agent)
        await session.commit()
        return

    runtime = (
        await session.get(Runtime, agent.runtime_id) if agent.runtime_id else None
    )
    if runtime is None:
        # Binding vanished — nothing to sync against.
        agent.pending_runtime_sync = False
        session.add(agent)
        await session.commit()
        return

    # ── Cooldown after giving up ────────────────────────────────────────────
    # The counter below gives up after MAX_SYNC_ATTEMPTS and clears the flag
    # — but the watcher sets it again in the next round, so a broken agent
    # got one more restart round after round (live finding 2026-09-06:
    # "failed (8/3)"). While the cooldown runs it is skipped.
    # A forced sync (the operator's button) lifts it.
    giveup_key = RedisKeys.agent_model_sync_giveup(str(agent.id))
    if force:
        await _clear_failures(giveup_key)
    elif await _key_exists(giveup_key):
        logger.info(
            "model sync for %s skipped — in cooldown after giving up "
            "(%ss); forcing a sync lifts it",
            agent.name, _GIVEUP_COOLDOWN,
        )
        agent.pending_runtime_sync = False
        session.add(agent)
        await session.commit()
        return

    # ── Pause after a failed attempt (watcher tick 30 s, 2026-10-20) ────────
    if not force and await _retry_too_soon(RedisKeys.agent_model_sync_fails(str(agent.id))):
        logger.debug(
            "model sync for %s waits — the last attempt failed less than %ss ago",
            agent.name, SYNC_RETRY_SPACING,
        )
        return  # stays flagged; a later tick tries again

    if agent.agent_runtime == "host":
        # Host agents (launchd) DO go through agent_runtime_switch now
        # (ADR-064 in-place switch for host+adapter agents), so this branch
        # must hold the exact same switch-lock (mc:agent:{id}:runtime-switch,
        # see agent_runtime_switch._lock_key) before mutating agent.env /
        # reloading — otherwise a watcher auto-forward tick can race a manual
        # in-place switch and interleave two SSH session restarts of the same
        # worker. If the lock is already held, behave like the cli-bridge
        # busy/locked case below: skip this tick without bumping the failure
        # counter, stay flagged, and retry once the lock frees.
        from app.services.host_harness_adapter import get_adapter, sync_host_agent_model

        adapter = get_adapter(agent.harness or derive_harness(runtime))
        if adapter is None:
            agent.pending_runtime_sync = False
            session.add(agent)
            await session.commit()
            return
        if not await _acquire_lock(agent.id):
            logger.info(
                "host model sync for %s skipped — runtime-switch lock is held",
                agent.name,
            )
            return
        try:
            fail_key = RedisKeys.agent_model_sync_fails(str(agent.id))
            try:
                await sync_host_agent_model(agent, runtime, session=session)
                await adapter.reload(agent)
            except Exception as exc:  # noqa: BLE001 — surface via circuit breaker
                fails = await _bump_failures(fail_key)
                logger.warning(
                    "host model sync for %s failed (%s/%s): %s",
                    agent.name, fails, MAX_SYNC_ATTEMPTS, exc,
                )
                if fails >= MAX_SYNC_ATTEMPTS:
                    await _start_giveup_cooldown(giveup_key)
                    agent.pending_runtime_sync = False
                    session.add(agent)
                    await session.commit()
                    await emit_event(
                        session,
                        "agent.model_sync_failed",
                        f"{agent.name}: model sync failed {fails}× — giving up "
                        f"(manual restart required)",
                        severity="error",
                        agent_id=agent.id,
                        detail={"runtime": runtime.slug, "reason": str(exc)},
                    )
                return
            await _clear_failures(fail_key)
            await _clear_failures(giveup_key)
            agent.pending_runtime_sync = False
            if runtime.model_identifier:
                agent.model = runtime.model_identifier
            session.add(agent)
            await session.commit()
            await emit_event(
                session,
                "agent.model_synced",
                f"{agent.name}: now running "
                f"{runtime.model_identifier or runtime.slug} ({runtime.slug})",
                severity="info",
                agent_id=agent.id,
                detail={"runtime": runtime.slug, "model": runtime.model_identifier},
            )
        finally:
            await _release_lock(agent.id)
        return

    # Guard against racing a manual runtime switch in flight: agent_runtime_switch
    # holds this exact key (see agent_runtime_switch._lock_key) for the duration
    # of switch_agent_runtime(). If the lock is already held, skip this tick
    # entirely — do NOT bump the failure counter, the agent stays flagged and
    # the watcher's next tick retries once the switch has released the lock.
    if not await _acquire_lock(agent.id):
        logger.info(
            "model sync for %s skipped — runtime-switch lock is held", agent.name
        )
        return

    try:
        fail_key = RedisKeys.agent_model_sync_fails(str(agent.id))
        try:
            await sync_docker_agent_files(session, agent)
            # B3 (harness-first, ADR-056 follow-up): the omp ready-signal glyphs
            # apply to whichever harness is actually running in the container,
            # not to a runtime_type label — agent.harness wins, derive_harness
            # is the legacy-row fallback (mirrors mark_agents_for_recreate above).
            effective_harness = agent.harness or derive_harness(runtime)

            # ── Reload instead of restart (ADR-078) ──────────────────────────
            # For omp it is enough to rewrite models.yml + omp.env INSIDE the
            # container: the next task respawns window 0 and reads them
            # fresh. No restart means: no health window, no trust dialog,
            # no lost session — and for a whole fleet on the same slot row
            # seconds instead of minutes.
            # If the exec fails (old image without the script, container
            # just gone), the restart stays the fallback exactly as before.
            reloaded = False
            if effective_harness == "omp":
                # Same source as the container start (no second truth):
                # what the bootstrap would deliver goes along as
                # `docker exec -e` — see reload_omp_config.
                from app.routers.internal import build_runtime_env

                render_env = await build_runtime_env(runtime, session, agent=agent)
                reload_result = await asyncio.to_thread(
                    reload_omp_config, agent, render_env
                )
                reloaded = reload_result.get("status") == "reloaded"
                if not reloaded:
                    logger.info(
                        "omp reload for %s not possible (%s) — falling back to restart",
                        agent.name, reload_result.get("status"),
                    )

            if not reloaded:
                # Restart is a blocking subprocess call — run off the event loop
                # so the watcher's asyncio loop isn't stalled for seconds per agent.
                result = await asyncio.to_thread(restart_docker_agent_container, agent)
                status = str(result.get("status", ""))
                if status.startswith("error"):
                    raise RuntimeError(f"container restart failed: {status}")
                is_omp = effective_harness == "omp"
                ready = _OMP_READY_SIGNALS if is_omp else None
                # After a restart the omp TUI needs longer than 60 s until
                # the prompt glyphs appear (live finding 2026-09-05/06:
                # "timeout after 60s — window not ready", container healthy
                # afterwards). Exactly the same window as in the switcher — a
                # generous upper bound costs nothing, we only wait until
                # the glyphs show up.
                health = await wait_for_agent_healthy(
                    agent,
                    timeout=(
                        HEALTH_TIMEOUT_RESTART_OMP if is_omp else _SYNC_HEALTH_TIMEOUT
                    ),
                    respawn_mode=False,
                    ready_signals=ready,
                )
                if not health.get("healthy"):
                    raise RuntimeError(f"health check failed: {health.get('reason')}")
        except Exception as exc:  # noqa: BLE001 — every failure feeds the breaker
            fails = await _bump_failures(fail_key)
            logger.warning(
                "model sync for %s failed (%s/%s): %s",
                agent.name, fails, MAX_SYNC_ATTEMPTS, exc,
            )
            if fails >= MAX_SYNC_ATTEMPTS:
                await _start_giveup_cooldown(giveup_key)
                agent.pending_runtime_sync = False
                session.add(agent)
                await session.commit()
                await emit_event(
                    session,
                    "agent.model_sync_failed",
                    f"{agent.name}: model sync failed {fails}× — giving up "
                    f"(manual restart required)",
                    severity="error",
                    agent_id=agent.id,
                    detail={"runtime": runtime.slug, "reason": str(exc)},
                )
            return

        await _clear_failures(fail_key)
        await _clear_failures(giveup_key)
        agent.pending_runtime_sync = False
        if runtime.model_identifier:
            agent.model = runtime.model_identifier
        session.add(agent)
        await session.commit()
        await emit_event(
            session,
            "agent.model_synced",
            f"{agent.name}: now running "
            f"{runtime.model_identifier or runtime.slug} ({runtime.slug})",
            severity="info",
            agent_id=agent.id,
            detail={
                "runtime": runtime.slug,
                "model": runtime.model_identifier,
                # "reload" = without a container restart (ADR-078). This is the
                # proof the acceptance looks for: same uptime, new model.
                "mode": "reload" if reloaded else "restart",
            },
        )
    finally:
        await _release_lock(agent.id)


async def _bump_failures(key: str) -> int:
    try:
        redis = await get_redis()
        fails = int(await redis.incr(key))
        # Always reset to the full _FAIL_TTL: _retry_too_soon reads the time
        # since this failure as _FAIL_TTL - ttl. A different lifetime here
        # (or a conditional expire) breaks the SYNC_RETRY_SPACING pace.
        await redis.expire(key, _FAIL_TTL)
        return fails
    except Exception:  # noqa: BLE001 — Redis optional; worst case we retry forever
        return 1


async def _retry_too_soon(fail_key: str) -> bool:
    """Did the last attempt fail less than ``SYNC_RETRY_SPACING`` ago? Read
    from the failure counter itself: every failure (``_bump_failures``) sets
    its lifetime back to ``_FAIL_TTL``, so the seconds since the last failure
    are ``_FAIL_TTL - ttl``. No counter, no lifetime, or Redis down → False
    (try, as before)."""
    try:
        redis = await get_redis()
        ttl = int(await redis.ttl(fail_key))
    except Exception:  # noqa: BLE001 — Redis optional
        return False
    if ttl < 0:
        return False
    return _FAIL_TTL - ttl < SYNC_RETRY_SPACING


async def _key_exists(key: str) -> bool:
    try:
        redis = await get_redis()
        return bool(await redis.exists(key))
    except Exception:  # noqa: BLE001 — Redis optional: without Redis no cooldown
        return False


async def _start_giveup_cooldown(key: str) -> None:
    try:
        redis = await get_redis()
        await redis.set(key, "1", ex=_GIVEUP_COOLDOWN)
    except Exception:  # noqa: BLE001 — best effort, as before
        pass


async def _clear_failures(key: str) -> None:
    try:
        redis = await get_redis()
        await redis.delete(key)
    except Exception:  # noqa: BLE001
        pass


# ── CLI-Tool-Updates: rolling recreate propagation ──────────────────────────
#
# When a newer CLI-tool image is built for a harness, every cli-bridge agent on
# that harness must pick it up. Unlike a model change (a plain restart re-reads
# the DB row), a new image needs a full ``--force-recreate`` so the container
# runs the rebuilt binary. Same idle-flagging + circuit-breaker shape as the
# model-sync pass above; a separate flag and failure key keep the two passes
# independent (an agent can be pending on both at once).

_RECREATE_HEALTH_TIMEOUT = 90  # cold recreate (image pull + bootstrap) is slow


async def mark_agents_for_recreate(session: AsyncSession, harness: str) -> int:
    """Flag every cli-bridge agent on ``harness`` for a container recreate.

    Effective harness = ``agent.harness`` if set, else ``derive_harness`` from
    the bound runtime (legacy NULL rows, ADR-056). Host agents (launchd) are
    skipped — they don't run the cli-bridge image. Returns the flag count.
    """
    result = await session.exec(select(Agent))
    flagged = 0
    for agent in result.all():
        if agent.agent_runtime != "cli-bridge" or agent.sealed is True:
            continue  # a sealed place runs its own image (mc-sealed-omp)
        effective = agent.harness
        if effective is None:
            runtime = (
                await session.get(Runtime, agent.runtime_id)
                if agent.runtime_id
                else None
            )
            effective = derive_harness(runtime)
        if effective != harness:
            continue
        agent.pending_recreate = True
        session.add(agent)
        flagged += 1
    if flagged:
        await session.commit()
    return flagged


async def recreate_pending_agents(
    session: AsyncSession,
    *,
    force: bool = False,
) -> None:
    """Recreate every flagged agent that is idle (or all flagged when ``force``).

    Busy agents stay flagged for the next tick. A held runtime-switch lock skips
    the agent without bumping its failure counter.
    """
    result = await session.exec(select(Agent).where(Agent.pending_recreate.is_(True)))
    for agent in result.all():
        if is_agent_busy(agent) and not force:
            continue
        await _recreate_one(session, agent, force=force)


async def _recreate_one(session: AsyncSession, agent: Agent, *, force: bool = False) -> None:
    # Same pace as the model sync: a failed recreate waits SYNC_RETRY_SPACING.
    if not force and await _retry_too_soon(RedisKeys.agent_recreate_fails(str(agent.id))):
        logger.debug(
            "recreate for %s waits — the last attempt failed less than %ss ago",
            agent.name, SYNC_RETRY_SPACING,
        )
        return  # stays flagged

    runtime = (
        await session.get(Runtime, agent.runtime_id) if agent.runtime_id else None
    )

    # Same lock guard as _sync_one: never recreate while a manual runtime switch
    # holds mc:agent:{id}:runtime-switch. Skip the tick WITHOUT bumping the
    # failure counter — the agent stays flagged and retries once the lock frees.
    if not await _acquire_lock(agent.id):
        logger.info(
            "recreate for %s skipped — runtime-switch lock is held", agent.name
        )
        return

    # The base lock TTL (120s) is shorter than a worst-case recreate
    # (force-recreate subprocess up to 90s + health wait up to 90s). Extend it
    # so a concurrently started manual runtime switch cannot grab the expired
    # lock while this container operation is still in flight.
    try:
        redis = await get_redis()
        await redis.expire(_lock_key(agent.id), 300)
    except Exception:  # noqa: BLE001 — best effort, base TTL still applies
        pass

    try:
        fail_key = RedisKeys.agent_recreate_fails(str(agent.id))
        try:
            # force_recreate=True → docker compose up --force-recreate (blocking
            # subprocess) → run off the event loop so the watcher loop isn't
            # stalled. The compose file is unchanged (same image tag, rebuilt
            # content), so no write_compose_agents() is needed here.
            # sync_docker_agent_files is deliberately NOT called (unlike
            # _sync_one): a CLI update changes no rendered config — the .env /
            # settings on disk are current; the recreate only swaps the image.
            result = await asyncio.to_thread(
                restart_docker_agent_container, agent, force_recreate=True
            )
            status = str(result.get("status", ""))
            if status.startswith("error"):
                raise RuntimeError(f"container recreate failed: {status}")
            # B3 (harness-first, ADR-056 follow-up): same treatment as _sync_one.
            effective_harness = agent.harness or (derive_harness(runtime) if runtime else None)
            ready = _OMP_READY_SIGNALS if effective_harness == "omp" else None
            health = await wait_for_agent_healthy(
                agent,
                timeout=_RECREATE_HEALTH_TIMEOUT,
                respawn_mode=False,
                ready_signals=ready,
            )
            if not health.get("healthy"):
                raise RuntimeError(f"health check failed: {health.get('reason')}")
        except Exception as exc:  # noqa: BLE001 — every failure feeds the breaker
            fails = await _bump_failures(fail_key)
            logger.warning(
                "recreate for %s failed (%s/%s): %s",
                agent.name, fails, MAX_SYNC_ATTEMPTS, exc,
            )
            if fails >= MAX_SYNC_ATTEMPTS:
                agent.pending_recreate = False
                session.add(agent)
                await session.commit()
                await emit_event(
                    session,
                    "agent.recreate_failed",
                    f"{agent.name}: CLI-update recreate failed {fails}× — giving "
                    f"up (manual recreate required)",
                    severity="error",
                    agent_id=agent.id,
                    detail={"reason": str(exc)},
                )
            return

        await _clear_failures(fail_key)
        agent.pending_recreate = False
        session.add(agent)
        await session.commit()
        await emit_event(
            session,
            "agent.recreated",
            f"{agent.name}: container recreated — CLI update applied",
            severity="info",
            agent_id=agent.id,
            detail={"harness": agent.harness or (derive_harness(runtime) or "")},
        )
    finally:
        await _release_lock(agent.id)
