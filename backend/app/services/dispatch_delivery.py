"""
Dispatch Delivery — Runtime-specific delivery extracted from dispatch.auto_dispatch_task (REF-01 Step 3).

Owns the three delivery branches (claude-code / cli-bridge / host) that
hand the dispatch message off to the agent runtime. Each branch is
behavior-preserving — same DB writes, same event emission. Post Phase 29
(Gateway-Sunset), the legacy openclaw RPC branch is gone; an "unsupported
runtime" path replaces it as the final else (queues + logs + emits).

Module-access pattern (Pitfall A safety):
    Tests patch `app.services.dispatch.settings` + `app.services.dispatch.engine`.
    To make patches flow through this sibling module without a parallel
    patch, all settings accesses go through `app.services.dispatch`
    namespace via a lazy import — the patched attribute on the dispatch
    module is read by attribute access each call.

Source: backend/app/services/dispatch.py (Phase 4 REF-01 Step 3 Bottom-Up Extraction).
"""
from __future__ import annotations

import logging
import uuid

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.task import Task
from app.models.thread import Message
from app.services.activity import emit_event
from app.utils import utcnow

logger = logging.getLogger(__name__)


# ── Briefing als Message #1 (Interaction 2.0, Task 9) ────────────────────
# Every successful dispatch persists the final dispatch prompt as a `system`
# message on the task thread — so the operator (and later the agent) can read
# the exact briefing that was sent, and so the thread's first message IS the
# task briefing. Idempotent per dispatch_attempt_id: a poll retry that re-runs
# delivery with the SAME attempt id must not duplicate the message; a NEW
# attempt id (re-dispatch, recovery resume, waiting-resume) MAY post a fresh
# briefing. The attempt id is embedded as an HTML-comment marker at the head of
# the body — a durable idempotency key that needs no schema change and stays
# invisible in rendered markdown.
_BRIEFING_MARKER_PREFIX = "mc:briefing:attempt="


def _briefing_marker(attempt_id: str) -> str:
    return f"<!-- {_BRIEFING_MARKER_PREFIX}{attempt_id} -->"


async def persist_briefing_message(
    task: Task,
    message: str,
    session: AsyncSession,
) -> Message | None:
    """Persist the dispatch prompt as a `system` message on the task thread.

    Idempotent per `task.dispatch_attempt_id`: if a system message carrying the
    current attempt's marker already exists, this is a no-op (returns None).
    Best-effort — the caller wraps this so a messaging failure never aborts a
    dispatch that already reached the runtime.
    """
    from app.services.messaging import ensure_task_thread, post_message

    attempt_id = task.dispatch_attempt_id or "none"
    thread = await ensure_task_thread(session, task)
    marker = _briefing_marker(attempt_id)

    existing = (await session.exec(
        select(Message).where(
            Message.thread_id == thread.id,
            Message.message_type == "system",
        )
    )).all()
    for m in existing:
        if marker in (m.body or ""):
            return None  # already persisted for this dispatch attempt

    return await post_message(
        session,
        thread_id=thread.id,
        sender_type="system",
        message_type="system",
        body=f"{marker}\n{message}",
        # Internal 8k dispatch briefing — does not belong in the Telegram chat.
        # telegram_outbound additionally skips it at the marker (belt and braces).
        mirror_to_telegram=False,
    )


#: From here on a switch is no longer "still loading", but a problem that
#: someone should look at.
SWITCH_WAIT_WARN_SECONDS = 45 * 60

#: How often at most one "waiting" event is created per task. The
#: straggler watcher asks the gate every 30 s; without throttling a
#: 30-minute switch would mean 60 events per agent — exactly the alert
#: fatigue this feature was meant to abolish (review 2026-09-05, M2).
DEFER_EVENT_INTERVAL_SECONDS = 5 * 60

#: Redis key for the task's OWN wait counter.
#:
#: Why not the grace marker: it lives only 20 minutes
#: (``runtime_grace.SWITCHING_TTL``) and nobody renews it for a slot row.
#: After 20 minutes ``switching = None`` was true, so the age was unknown —
#: and the 45-minute warning could NEVER fire, precisely for the really dead
#: box it is meant for (review 2026-09-05, H1).
#: The own counter starts at the FIRST deferral and lives long enough to
#: outlast even a 30-minute cold start plus the warning period.
_DEFER_KEY = "mc:dispatch:defer:{task_id}"
_DEFER_TTL = 6 * 60 * 60


async def _check_runtime_readiness(
    task: Task,
    agent: Agent,
    session: AsyncSession,
    board_id: uuid.UUID,
    agent_id_str: str,
) -> bool:
    """Is this agent's runtime reachable right now? (ADR-078)

    Until 2026-09-05 this was ``return True`` — there was no readiness gate.
    That was right as long as an agent hung on the row of ITS recipe: if the
    row was gone, so was the agent. With the slot row, all agents of a box
    share ONE runtime row, and a recipe switch silences them for 8–30
    minutes. A task falling into that window would go to an agent whose model
    answers 404 — and would be lost (operations review 2026-09-05, finding A2).

    Two signals, both already present, none invented:

    * the **transition marker** (``runtime_grace.get_switching``) — someone
      triggered this start, the silence is planned;
    * the watcher's **live snapshot** (``mc:runtime:<slug>:live``) —
      ``reachable = false`` means: the last probe got no answer.

    Delivery is delayed ONLY for agents on a slot row. Every other binding
    behaves exactly as before — the same restraint the readiness gate
    (``services/runtime_readiness``) is built with: a gate error must never
    stop the whole fleet.

    HOW THE DELAY WORKS (checked in the code, not assumed)
    ------------------------------------------------------
    ``False`` sets ``dispatch_mode`` to ``"push_pending"`` in
    ``dispatch.auto_dispatch_task``: NOTHING is delivered, ``task.dispatched_at``
    stays NULL, the status stays ``inbox``. This exact combination is what
    ``watchdog/task_monitor._check_undispatched_tasks`` looks for every 30 s
    and re-delivers — calling this gate again in the process. So the task
    waits visibly and starts by itself as soon as the model answers; no
    second queue had to be built for it.

    Fail-open: any unexpected error lets the delivery through.
    """
    runtime_id = getattr(agent, "runtime_id", None)
    if runtime_id is None:
        return True
    try:
        from app.models.runtime import Runtime

        runtime = await session.get(Runtime, runtime_id)
        if runtime is None or not runtime.is_slot:
            return True

        from app.services.runtime_grace import get_switching

        switching = await get_switching(runtime.slug)
        reachable = await _runtime_reachable(runtime.slug)
        if switching is None and reachable is not False:
            # The box answers again: this task's wait counter has served
            # its purpose. Drop it, otherwise the NEXT switch counts
            # from the old start point and would warn immediately.
            await clear_deferral(str(task.id))
            return True

        waited_seconds, should_emit = await _note_deferral(str(task.id))
        model_hint = runtime.model_identifier or runtime.display_name or runtime.slug
        severity = "info"
        message = (
            f"{agent.name}: {model_hint} is still loading — task '{task.title}' "
            f"is waiting and will be delivered as soon as the model answers."
        )
        if waited_seconds is not None and waited_seconds >= SWITCH_WAIT_WARN_SECONDS:
            severity = "warning"
            message = (
                f"{agent.name}: {model_hint} has been loading for "
                f"{int(waited_seconds // 60)} minutes — task '{task.title}' "
                f"is still waiting. Please check the box."
            )
            # A warning may break through the throttling: it is the one
            # sentence someone is supposed to react to. It still comes only every
            # 5 minutes, not every 30 seconds.
        if should_emit:
            await emit_event(
                session,
                "dispatch.deferred_runtime_loading",
                message,
                board_id=board_id,
                task_id=task.id,
                agent_id=agent.id,
                severity=severity,
                detail={
                    "agent_name": agent.name,
                    "runtime": runtime.slug,
                    "model": runtime.model_identifier,
                    "phase": (switching or {}).get("phase"),
                    "source": (switching or {}).get("source"),
                    "waited_seconds": waited_seconds,
                    "reachable": reachable,
                },
            )
        logger.info(
            "Dispatch deferred: %s hangs on slot row %s "
            "(switching=%s, reachable=%s)",
            agent.name, runtime.slug, bool(switching), reachable,
        )
        return False
    except Exception:  # noqa: BLE001 — a gate error must never stop the fleet
        logger.exception("Readiness gate failed — delivery is allowed")
        return True


async def _runtime_reachable(slug: str) -> bool | None:
    """What the last watcher probe saw: ``True`` / ``False`` / ``None``.

    ``None`` means "never probed" (fresh backend start, Redis empty) —
    that is explicitly NOT a reason to wait, otherwise the whole fleet
    would stand still after every restart.
    """
    try:
        import json as _json

        from app.redis_client import RedisKeys, get_redis

        redis = await get_redis()
        raw = await redis.get(RedisKeys.runtime_live(slug))
        if raw is None:
            return None
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode()
        data = _json.loads(raw)
        value = data.get("reachable")
        return value if isinstance(value, bool) else None
    except Exception:  # noqa: BLE001
        return None


async def _note_deferral(task_id: str) -> tuple[float | None, bool]:
    """Advance this task's wait counter.

    Returns ``(seconds waited, whether an event should be created)``.

    Two numbers in ONE Redis document, because they have the same lifetime:

    * ``first`` — when this task was deferred for the FIRST time. This is the
      source for the 45-minute warning. It must NOT come from the grace
      marker: that dies after 20 minutes, and afterwards the age would be
      unknown forever — the warning would never have fired (H1).
    * ``last_event`` — when an event was last created, for throttling to
      ``DEFER_EVENT_INTERVAL_SECONDS`` (M2).

    The counter is deleted as soon as the task is really delivered
    (:func:`clear_deferral`) — so the next switch starts at zero.

    Fail-open: if Redis is gone, there is no age and an event EVERY time —
    better too loud than silent, but never a blocked dispatch.
    """
    import json as _json
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    key = _DEFER_KEY.format(task_id=task_id)
    try:
        from app.redis_client import get_redis

        redis = await get_redis()
        raw = await redis.get(key)
        doc: dict = {}
        if raw is not None:
            if isinstance(raw, (bytes, bytearray)):
                raw = raw.decode()
            try:
                doc = _json.loads(raw) or {}
            except ValueError:
                doc = {}
        first = _parse_stamp(doc.get("first")) or now
        last_event = _parse_stamp(doc.get("last_event"))
        waited = max(0.0, (now - first).total_seconds())
        should_emit = (
            last_event is None
            or (now - last_event).total_seconds() >= DEFER_EVENT_INTERVAL_SECONDS
        )
        await redis.setex(
            key,
            _DEFER_TTL,
            _json.dumps(
                {
                    "first": first.isoformat(),
                    "last_event": (now if should_emit else last_event).isoformat()
                    if (should_emit or last_event)
                    else None,
                }
            ),
        )
        return waited, should_emit
    except Exception:  # noqa: BLE001
        logger.debug("Wait counter for task %s unavailable", task_id)
        return None, True


async def clear_deferral(task_id: str) -> None:
    """Remove the wait counter — the task is delivered. Best effort."""
    try:
        from app.redis_client import get_redis

        redis = await get_redis()
        await redis.delete(_DEFER_KEY.format(task_id=task_id))
    except Exception:  # noqa: BLE001
        pass


def _parse_stamp(value):
    from datetime import datetime, timezone

    if not value:
        return None
    try:
        stamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=timezone.utc)


def _switch_age_seconds(switching: dict | None) -> float | None:
    """How long has this switch been running? ``None`` if unknown.

    Only extra information in the event detail now — the AGE the warning
    hangs on comes from :func:`_note_deferral`.
    """
    from datetime import datetime, timezone

    started = (switching or {}).get("started_at")
    if not started:
        return None
    try:
        stamp = datetime.fromisoformat(str(started))
    except ValueError:
        return None
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return max(0.0, (datetime.now(timezone.utc) - stamp).total_seconds())


async def _deliver_dispatch_message(
    task: Task,
    agent: Agent,
    message: str,
    session: AsyncSession,
    board_id: uuid.UUID,
    agent_id_str: str,
) -> str:
    """Hand off the dispatch message to the agent runtime (runner-only).

    Returns the resulting `dispatch_mode` string ("claude_code", "cli_bridge",
    "host_poll", "push_pending"). Post Phase 29 / Gateway-Sunset: the
    openclaw RPC `else:` branch is gone — only cli-bridge / host /
    claude-code runners remain (each agent has its own poll-loop).

    For an unrecognized runtime: log an error and return "push_pending"
    (caller treats as unsent; watchdog / next dispatch tick retries).
    """
    # Lazy import: dispatch.settings is the patched attribute in subagent
    # dispatch tests. Reading it via the module ensures patches flow through.
    from app.services import dispatch as _disp

    settings = _disp.settings

    dispatch_mode = "push"

    if getattr(agent, "agent_runtime", "openclaw") == "claude-code":
        from app.services.claude_code_runner import dispatch_to_claude_code
        try:
            started = await dispatch_to_claude_code(agent, task, message, session)
            if started:
                dispatch_mode = "claude_code"
                task.dispatched_at = utcnow()
                task.updated_at = utcnow()
                agent.run_state = "running"
                agent.last_dispatch_error = None
                session.add(task)
                session.add(agent)
                await session.commit()
            else:
                agent.last_dispatch_error = "Claude Code CLI start failed"
                session.add(agent)
                logger.warning("Claude Code start failed for %s", agent.name)
        except Exception as e:
            agent.last_dispatch_error = str(e)[:500]
            session.add(agent)
            logger.warning("Claude Code dispatch failed for %s: %s", agent.name, e)
    elif getattr(agent, "agent_runtime", "openclaw") == "cli-bridge":
        # ── CLI Bridge Dispatch ──
        # Workspace setup only. Task stays inbox.
        # poll.sh in the container picks it up via /me/next-task.
        from app.services.cli_bridge_runner import dispatch_to_cli_bridge
        try:
            prepared = await dispatch_to_cli_bridge(agent, task, message, session)
            if prepared:
                dispatch_mode = "cli_bridge"
                # Set dispatched_at so _check_undispatched_tasks doesn't touch
                # the task again via workspace setup every 30s. Without this
                # flag the watchdog finds dispatched_at=NULL and re-dispatches —
                # combined with poll.sh restarts (LAST_DISPATCHED_ATTEMPT_ID reset)
                # that produces the multi-fire bug (task arrives at the agent multiple times).
                task.dispatched_at = utcnow()
                task.updated_at = utcnow()
                agent.last_dispatch_error = None
                session.add(task)
                session.add(agent)
                await session.commit()
            else:
                agent.last_dispatch_error = "CLI bridge workspace setup failed"
                session.add(agent)
                logger.warning("CLI bridge workspace failed for %s", agent.name)
        except Exception as e:
            agent.last_dispatch_error = str(e)[:500]
            session.add(agent)
            logger.warning("CLI bridge dispatch failed for %s: %s", agent.name, e)
    elif getattr(agent, "agent_runtime", "openclaw") == "host":
        # ── Host Runtime (e.g. Boss via launchd, ADR-014) ──
        # No workspace setup needed (orchestrator doesn't work locally).
        # Task stays inbox — poll.sh on the host claims it via /agent/me/poll
        # and sends the prompt to the tmux session.
        dispatch_mode = "host_poll"
        task.dispatched_at = utcnow()
        task.updated_at = utcnow()
        if settings.enable_dispatch_gating and task.dispatch_phase is not None:
            task.dispatch_phase = None
        agent.run_state = "running"
        agent.last_dispatch_error = None
        session.add(task)
        session.add(agent)
        await session.commit()
    else:
        # ── Unknown / unsupported runtime ──
        # Post Phase 29 / Gateway-Sunset: only cli-bridge / host / claude-code
        # are reachable. Anything else lands here — log + queue for retry.
        runtime = getattr(agent, "agent_runtime", "openclaw")
        from app.services.task_queue import enqueue_pending_dispatch
        dispatch_mode = "push_pending"
        await enqueue_pending_dispatch(agent_id_str, str(task.id))
        agent.last_dispatch_error = f"unsupported_runtime:{runtime}"
        session.add(agent)
        logger.error(
            "No dispatcher available for runtime '%s' on agent %s — dispatch aborted",
            runtime, agent.id,
        )
        await emit_event(
            session, "task.dispatch_runtime_unsupported",
            f"Dispatch not possible: {agent.name} has runtime '{runtime}' (no dispatcher).",
            board_id=board_id, task_id=task.id, agent_id=agent.id,
            severity="warning",
            detail={"runtime": runtime, "agent_name": agent.name},
        )

    # Briefing als Message #1 — only on a delivery that actually reached the
    # runtime (dispatched_at was stamped). push/push_pending are unsent, so no
    # briefing is persisted for them.
    if dispatch_mode in ("claude_code", "cli_bridge", "host_poll"):
        try:
            await persist_briefing_message(task, message, session)
        except Exception as e:
            logger.warning(
                "Briefing message persist failed for task %s: %s",
                task.id, e,
            )

    return dispatch_mode
