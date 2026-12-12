"""Task Monitor Mixin — phase completion, review/blocked/zombie checks, recovery.

Phase 29 (Gateway sunset): all Gateway RPC notifies replaced by TaskComment
writes (Pattern A from 29-PATTERNS.md). poll.sh / launchd-host deliver the
comments via /agent/me/comments. Legacy queue paths (_recover_aborted_tasks,
_process_task_queues, _process_pending_dispatches, _check_spawn_timeouts) were
removed — they all operated on Gateway concepts (spawn-session-key,
sessions-list). Stale-task ownership lies with task_runner._check_dispatch_ack.
"""

import logging
import uuid
from datetime import datetime, timedelta

from fastapi import HTTPException
from sqlalchemy import or_, and_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.comment_types import REVIEW_NOTE_COMMENT_TYPES, activity_comment_filter
from app.models.agent import Agent
from app.models.task import Task, TaskComment, TaskEvent
from app.redis_client import RedisKeys, get_redis, try_claim_heal
from app.services.activity import emit_event, i18n_payload
from app.services.operator_notices import notice_active, raise_notice, retract_notice
from app.services.task_state import lock_and_set
from app.utils import ensure_aware, utcnow

logger = logging.getLogger("mc.watchdog")

# Silent-card watchdog (report-only). A card in in_progress OR waiting with
# no agent turn and no non-system comment for this long is reported to the
# Board Lead — never auto-moved. One notify per silent phase (DB, not Redis
# TTL: a 1h key is what stacked identical watchdog_notify comments overnight).
#
# The threshold is per status, not an exception list: the status already
# carries the intent ("waiting" = parked on purpose, "in_progress" = someone
# should be working), so a deliberately parked card only alerts once the
# park itself looks forgotten. A whitelist ("never alert on waiting") would
# silence genuinely forgotten parked cards forever.
# "Review decision missing" nudges per review round (round-2 user test,
# t4 S-neu-5: 12 nudges in 5.5 h on one card, also after the escalation).
# After the lid, or once the round was escalated (lead informed / operator
# notice), the agent is not reminded again — the escalation owns the card.
REVIEW_DECISION_NUDGE_CAP = 3
REVIEW_ROUND_ESCALATION_EVENTS = ("task.review_escalation", "task.review_stuck")

SILENT_CARD_STATUSES = ("in_progress", "waiting")
SILENT_CARD_THRESHOLD_MINUTES = {
    "in_progress": 30,
    "waiting": 12 * 60,  # parked ≠ forgotten: alert after half a day
}
# A watched status missing from the map falls back to the STRICTEST
# threshold in the map, never to "never alert": forgetting to add a status
# must not re-create the whitelist through the back door. Worst case of the
# fallback is an over-eager alert — loud, and a human sees it. A
# quiet default would be the exact failure mode this check exists to catch.
SILENT_CARD_FALLBACK_THRESHOLD_MINUTES = min(
    SILENT_CARD_THRESHOLD_MINUTES.values()
)

# Second stage (_check_lead_notify_escalations below): a stage-1 lead
# message that got NO lead reaction for this long is reported to the
# operator — exactly once per silent phase. "Lead reaction" is explicit:
# a comment posted by the Board Lead on the card, or a status change
# authored by the Board Lead, both AFTER the stage-1 message.
LEAD_NOTIFY_OPERATOR_ESCALATION_MINUTES = 30
# Stage-1 messages this escalation watches. Both end in the same dead end:
# the Lead is addressed on the card, and if he never reads it, nobody
# louder is ever told (incident 2026-09-12 07:16: 81 minutes, no reaction).
LEAD_NOTIFY_COMMENT_TYPES = ("watchdog_notify", "blocker_lead_notify")

# Retract path (candidate A, 2026-09-17): every comment type that can open a
# silent-card alert (stage 1 AND stage 2). One shared retraction check covers
# both — a card that moves again closes whichever alert is still open, up to
# and including the operator-facing lead_escalation Approval.
SILENT_CARD_ALERT_COMMENT_TYPES = (*LEAD_NOTIFY_COMMENT_TYPES, "lead_escalated_notify")

_SILENT_CARD_OPEN_CHILD = frozenset({
    "inbox", "in_progress", "review", "waiting", "user_test", "blocked",
})


# Silent-mailbox watchdog (report-only, same family as silent-card above,
# one grain coarser). An agent with >= 1 card in `inbox` and none in
# `in_progress` for this long looks busy to a lead reading queue *length*
# but is not working at all. A `waiting`/`blocked` card for the same agent
# is deliberate wait, not silence, and excludes the report (see
# _check_silent_mailbox).
SILENT_MAILBOX_THRESHOLD_MINUTES = 15
_SILENT_MAILBOX_DELIBERATE_WAIT = frozenset({"waiting", "blocked"})
_SILENT_MAILBOX_MARKER = "STILLE SCHLANGE"


async def _cards_the_system_holds(session: AsyncSession, cards: list[Task]) -> set[uuid.UUID]:
    """Ids of the ``cards`` that no path may hand out now, or only just can again.

    Held: the MC update drain holds every card (ADR-094); the system mode
    holds what ``system_mode_refusal`` refuses (HALTED every card, DRAINING
    every card but the continuation flows). Just released: the ACK ladder
    marks each held card with ``RedisKeys.dispatch_system_hold`` for one ACK
    timeout plus margin, so the first poll after the hold can deliver it
    before anyone reads its old timestamps.

    A Redis error leaves the grace window out: the silent-mailbox alarm then
    fires as it did before, loud rather than quiet. The system mode itself
    reads as "active" on a Redis error (``get_system_mode``).
    """
    from app.services import update_drain
    from app.services.operations import get_system_mode, system_mode_refusal

    if (await update_drain.current(session)).active:
        return {t.id for t in cards}
    system_mode = await get_system_mode()
    held = {t.id for t in cards if system_mode_refusal(system_mode, t)}
    rest = [t for t in cards if t.id not in held]
    if not rest:
        return held
    try:
        redis = await get_redis()
        marks = await redis.mget([RedisKeys.dispatch_system_hold(str(t.id)) for t in rest])
    except Exception as e:  # noqa: BLE001 — report-only, never break the tick
        logger.debug("system-hold grace marks unreadable (%s) — no grace window", e)
        return held
    held.update(t.id for t, mark in zip(rest, marks) if mark)
    return held


def _dt_max(*values: datetime | None) -> datetime | None:
    """Return the latest timezone-aware instant, ignoring Nones."""
    aware = [ensure_aware(v) for v in values if v is not None]
    return max(aware) if aware else None


class TaskMonitorMixin:
    """Task-related watchdog checks."""

    async def _check_phase_completions(self, session: AsyncSession) -> None:
        """Check whether all subtasks of a phase are completed."""
        result = await session.exec(
            select(Task).where(
                Task.status == "in_progress",
                Task.parent_task_id.is_(None),  # type: ignore[attr-defined]
            )
        )
        parent_tasks = result.all()

        for parent in parent_tasks:
            subtask_result = await session.exec(
                select(Task).where(Task.parent_task_id == parent.id)
            )
            all_subtasks = subtask_result.all()
            # Phase-approval tasks are internal and don't count as regular phase subtasks
            subtasks = [s for s in all_subtasks if s.delegation_type != "phase_approval"]

            if not subtasks:
                continue

            all_done = all(s.status == "done" for s in subtasks)
            if not all_done:
                continue

            # Idempotency: content hash of the child set + status.
            # Fires again when status changes (e.g. after rejection + rework).
            import hashlib
            child_fingerprint = hashlib.md5(
                ",".join(sorted(f"{s.id}:{s.status}" for s in subtasks)).encode()
            ).hexdigest()
            redis = await get_redis()
            dedup_key = f"mc:watchdog:phase_done:{parent.id}"
            stored = await redis.get(dedup_key)
            if stored and stored == child_fingerprint:
                continue  # Same child set, already fired (Redis cache)

            # DB-level dedup: Redis-restart-proof.
            # Check whether a phase_completed event with the same fingerprint already exists.
            from app.models.activity import ActivityEvent
            from datetime import timedelta
            recent_cutoff = utcnow() - timedelta(hours=24)
            existing_evt = await session.exec(
                select(ActivityEvent).where(
                    ActivityEvent.task_id == parent.id,
                    ActivityEvent.event_type == "task.phase_completed",
                    ActivityEvent.created_at >= recent_cutoff,
                )
            )
            if existing_evt.first():
                # Phase completion already fired (DB fallback) — restore Redis key
                await redis.set(dedup_key, child_fingerprint)
                continue

            logger.info(
                "Phase completion: All %d subtasks of '%s' done — notifying lead",
                len(subtasks),
                parent.title,
            )

            await emit_event(
                session,
                "task.phase_completed",
                f"Phase abgeschlossen: '{parent.title}' ({len(subtasks)} Tasks erledigt)",
                board_id=parent.board_id,
                task_id=parent.id,
                detail={
                    "subtasks_count": len(subtasks),
                },
            )

            from app.services.auto_memory import record_phase_completion
            from app.services.watchdog.core import _create_background_task
            _create_background_task(record_phase_completion(parent.id, [s.id for s in subtasks]))

            # Send screenshots from children to Telegram
            requirements = (parent.report_back_requirements or "").lower()
            if "screenshot" in requirements or "visual" in requirements or "before_after" in requirements:
                _parent_id = parent.id
                _child_ids = [s.id for s in subtasks]
                _create_background_task(
                    self._send_phase_screenshots_bg(_parent_id, _child_ids)
                )

            # Phase approval: instead of going straight to review + Rex handoff, a phase-approval
            # task is created for the Board Lead (Boss). Boss decides: approved (→ parent review
            # → operator) or rewrite (→ subtasks re-open). Falls back to Rex handoff if no
            # Board Lead exists.
            if parent.status == "in_progress":
                # Idempotency guard: phase was already approved AND the current
                # child set is exactly what was approved. Skip re-creation —
                # the stuck_orchestrator_close path nudges Boss to close instead.
                #
                # Important for rewrite-path correctness:
                # If Boss issued a `phase_rewrite_request` and workers
                # reworked the subtasks, the current child set is NOT
                # what was approved anymore. In that case a new approval
                # must be created (fingerprint-unchanged means: subtask IDs
                # + status unchanged since approval; if a rewrite happened,
                # the status flipped to inbox in between and back to done
                # → latest subtask.updated_at > approval.completed_at).
                latest_done_approval = (await session.exec(
                    select(Task)
                    .where(
                        Task.parent_task_id == parent.id,
                        Task.delegation_type == "phase_approval",
                        Task.status == "done",
                    )
                    .order_by(Task.completed_at.desc())  # type: ignore[attr-defined]
                )).first()

                open_approval_exists = (await session.exec(
                    select(Task).where(
                        Task.parent_task_id == parent.id,
                        Task.delegation_type == "phase_approval",
                        Task.status.in_(["inbox", "in_progress", "review"]),  # type: ignore[union-attr]
                    )
                )).first()

                if latest_done_approval is not None and open_approval_exists is None:
                    # Check: was ANY subtask modified AFTER the approval?
                    approval_done_at = latest_done_approval.completed_at or latest_done_approval.updated_at
                    latest_subtask_mod = max(
                        (s.updated_at for s in subtasks if s.updated_at is not None),
                        default=None,
                    )
                    phase_unchanged_since_approval = (
                        approval_done_at is not None
                        and latest_subtask_mod is not None
                        and latest_subtask_mod <= approval_done_at
                    )
                    if phase_unchanged_since_approval:
                        logger.info(
                            "Phase already approved for '%s' (approval=%s done, child-set unchanged) — skip re-create, stuck-check handles close",
                            parent.title[:40], latest_done_approval.id,
                        )
                        await redis.set(dedup_key, child_fingerprint)
                        continue
                    # else: child set changed (e.g. rewrite) → let it fall through,
                    # `_existing_phase_approval_for_parent` in the create call handles idempotency

                # Find Board Lead
                bl_result = await session.exec(
                    select(Agent).where(
                        Agent.board_id == parent.board_id,
                        Agent.is_board_lead == True,  # noqa: E712
                    )
                )
                board_lead = bl_result.first()

                if board_lead is not None:
                    from app.services.task_lifecycle import create_phase_approval_task
                    try:
                        approval = await create_phase_approval_task(session, parent, board_lead)
                        logger.info(
                            "Phase-Approval created for '%s' → %s (approval_id=%s)",
                            parent.title[:40], board_lead.name, approval.id,
                        )
                    except Exception as e:
                        logger.warning(
                            "Phase-Approval creation failed for '%s': %s — notifying lead",
                            parent.title[:40], e,
                        )
                        await self._redispatch_parent_to_lead(session, parent, subtasks)
                else:
                    # No Board Lead → legacy Rex handoff
                    logger.warning(
                        "Phase complete but no Board Lead on board %s — fallback to Rex handoff",
                        parent.board_id,
                    )
                    try:
                        parent, _ = await lock_and_set(session, parent.id, "review", actor="watchdog")
                    except HTTPException as e:
                        if e.status_code == 409:
                            # Expected outcome of a lost race (status changed between
                            # this sweep's SELECT and lock_and_set's re-read) — skip
                            # this parent, next watchdog tick retries. Must not abort
                            # the whole sweep for the remaining parent_tasks.
                            logger.info(
                                "Phase-completion review transition lost the race for "
                                "'%s' — skipping, next tick retries",
                                parent.title[:40],
                            )
                            continue
                        raise
                    parent.updated_at = utcnow()
                    session.add(parent)
                    await session.commit()
                    try:
                        from app.services.task_lifecycle import handle_review_handoff
                        await handle_review_handoff(session, parent, parent.board_id)
                    except Exception as e:
                        logger.warning("Fallback review handoff failed: %s", e)
                        await self._redispatch_parent_to_lead(session, parent, subtasks)

            # Dedup with fingerprint — stays permanent until child set changes
            await redis.set(dedup_key, child_fingerprint)

            # Auto-advance: only start the next phase if the current phase is REALLY
            # complete (done). Not for review/user_test — the review/test gate
            # is still running there.
            if parent.status == "done":
                await self._auto_advance_next_phase(session, parent)

            if parent.project_id:
                await self._update_project_progress(session, parent.project_id)

    async def _send_phase_screenshots_bg(
        self, parent_id: "uuid.UUID", child_ids: list["uuid.UUID"]
    ) -> None:
        """Send screenshot artifacts from children to Telegram.

        Runs as a background task with its own DB session (the watchdog
        session may already be closed by this point).
        """
        import re
        import uuid
        from app.models.task import Task, TaskComment
        from app.services.telegram_bot import telegram_bot
        from app.database import engine

        if not telegram_bot.configured:
            logger.info("Phase screenshots: Telegram not configured")
            return

        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                parent = await session.get(Task, parent_id)
                if not parent:
                    return
                parent_title = parent.title[:60]

                sent = 0
                seen_paths: set[str] = set()  # Deduplicate: send the same path only once
                for child_id in child_ids:
                    child = await session.get(Task, child_id)
                    if not child:
                        continue
                    child_title = child.title[:60]

                    comments = (await session.exec(
                        select(TaskComment)
                        # the child run's own output, not its chat's replies
                        .where(TaskComment.task_id == child_id, activity_comment_filter())
                        .order_by(TaskComment.created_at.desc())
                        .limit(5)
                    )).all()

                    for cmt in comments:
                        paths = re.findall(
                            r'(/Users/[^\s;,)]+\.(?:png|jpg|jpeg))',
                            cmt.content or "",
                        )
                        for p in paths:
                            if p in seen_paths:
                                continue
                            seen_paths.add(p)
                            if sent >= 4:
                                logger.info("Phase screenshots: sent %d, limit reached", sent)
                                return
                            mid = await telegram_bot.send_photo(
                                p, caption=f"{parent_title} — {child_title}"
                            )
                            if mid:
                                sent += 1
                                logger.info("Phase screenshot sent: %s", p)

                if sent == 0:
                    logger.info("Phase screenshots: no image paths found in child comments")
                else:
                    logger.info("Phase screenshots: %d image(s) sent to Telegram", sent)
        except Exception as e:
            logger.warning("Phase screenshots failed: %s", e)

    async def _check_stuck_orchestrator_close(self, session: AsyncSession) -> None:
        """Safety net + auto-close for stuck parents after phase_approved.

        Problem (2026-04-22 live tests x3): On trust-by-default boards, the
        parent stays `in_progress` after `phase_approved` until the orchestrator
        calls `mc done`. If it forgets or confuses task IDs (PATCH
        on subtask instead of parent), the task hangs permanently.

        Two-stage safety net:
        1. **Nudge phase** (starting 3 min after updated_at): active re-reminder via
           system comment (poll.sh) OR RPC. Max 2 nudges, 3 min apart.
        2. **Auto-close phase** (after 2 unresolved nudges ~= 6 min): backend
           sets the parent directly to `review`. Event + operator notification. After
           that, the operator can manually set `done` if the output is ok.

        Conditions (now more liberal than PR #59):
        - Root task (parent_task_id IS NULL), status=in_progress
        - At least 1 subtask with delegation_type=phase_approval + status=done
        - All non-approval subtasks done, no OPEN approval (no race with
          a currently running repeat phase approval)
        - updated_at > 3 min ago

        Removed filters (were too narrow):
        - `report_back_required=True` — previously, normal tasks without
          a Telegram hard gate were ignored. Now: all stuck parents.
        - Lead runtime filter (Phase 29-30, Gateway sunset) — previously
          host-runtime leads (Boss) were skipped. Now: all lead types get
          nudged (system-comment-based, runtime-agnostic).

        Idempotency: Redis counter mc:watchdog:stuck_orch_close_count:{id} (TTL 1h).
        """
        cutoff = utcnow() - timedelta(minutes=3)
        result = await session.exec(
            select(Task).where(
                Task.status == "in_progress",
                Task.parent_task_id.is_(None),  # type: ignore[attr-defined]
                Task.updated_at < cutoff,
            )
        )
        candidates = result.all()
        if not candidates:
            return

        redis = await get_redis()

        for parent in candidates:
            subtask_result = await session.exec(
                select(Task).where(Task.parent_task_id == parent.id)
            )
            subtasks = subtask_result.all()
            if not subtasks:
                continue

            approval_done = [
                s for s in subtasks
                if s.delegation_type == "phase_approval" and s.status == "done"
            ]
            if not approval_done:
                continue

            # If there's an OPEN approval ALONGSIDE the done approval
            # (inbox/in_progress/review), Boss is in a new phase — skip
            # so we don't nudge in parallel to a running approval.
            open_approval = [
                s for s in subtasks
                if s.delegation_type == "phase_approval"
                and s.status in ("inbox", "in_progress", "review")
            ]
            if open_approval:
                continue

            non_approval = [s for s in subtasks if s.delegation_type != "phase_approval"]
            if non_approval and not all(s.status == "done" for s in non_approval):
                continue

            # Nudge counter: how many times have we already nudged this parent?
            count_key = f"mc:watchdog:stuck_orch_close_count:{parent.id}"
            try:
                nudge_count = int(await redis.get(count_key) or 0)
            except Exception:
                nudge_count = 0

            # Dedup key per nudge iteration (prevents 2 nudges in the same watchdog loop)
            dedup_key = f"mc:watchdog:stuck_orch_close:{parent.id}"
            if await redis.get(dedup_key):
                continue

            # Find Board Lead (orchestrator)
            bl_result = await session.exec(
                select(Agent).where(
                    Agent.board_id == parent.board_id,
                    Agent.is_board_lead == True,  # noqa: E712
                )
            )
            lead = bl_result.first()
            if not lead:
                continue

            # ── Auto-close after 2 unresolved nudges ──
            # Logic: 1st nudge at iter 1 (t=3min), 2nd nudge at iter 2 (t=6min).
            # If we're now at count=2 and the parent is STILL stuck,
            # we auto-close (review). The operator makes the final decision (done).
            if nudge_count >= 2:
                # W0.1: one heal per card per round -- the auto-close IS a
                # card mutation (in_progress -> review) and must claim
                # mc:heal like every other healer. Without the claim it can
                # race _maybe_redispatch_orphaned_run (HTTP poll path, runs
                # outside any tick), which re-dispatches the same card.
                if not await try_claim_heal(redis, str(parent.id)):
                    logger.info(
                        "Auto-close of stuck parent '%s' skipped — another "
                        "mechanism healed this task this round (mc:heal)",
                        (parent.title or "")[:60],
                    )
                    continue
                logger.warning(
                    "Auto-close stuck parent '%s' (id=%s): %d nudges ohne Reaktion",
                    (parent.title or "")[:60], parent.id, nudge_count,
                )
                try:
                    parent, _ = await lock_and_set(session, parent.id, "review", actor="watchdog")
                except HTTPException as e:
                    if e.status_code == 409:
                        # Lost race (status changed between SELECT and lock_and_set's
                        # re-read) — skip this parent, next tick retries. Must not
                        # abort the whole sweep for the remaining candidates.
                        logger.info(
                            "Auto-close review transition lost the race for '%s' — "
                            "skipping, next tick retries",
                            (parent.title or "")[:60],
                        )
                        continue
                    raise
                parent.updated_at = utcnow()
                session.add(parent)
                await session.commit()

                try:
                    await emit_event(
                        session,
                        "task.auto_closed_stuck",
                        f"Parent '{(parent.title or '')[:60]}' automatisch auf review "
                        f"gesetzt nach {nudge_count} ergebnislosen Nudges.",
                        board_id=parent.board_id,
                        task_id=parent.id,
                        agent_id=lead.id,
                        severity="warning",
                    )
                except Exception as e:
                    logger.debug("auto_closed_stuck event emit failed: %s", e)

                # Notify operator via reports bot (idempotent via escalation key)
                try:
                    from app.services.task_lifecycle import _escalate_orch_close_to_mark
                    await _escalate_orch_close_to_mark(parent, lead, nudge_count)
                except Exception as e:
                    logger.warning("Auto-close mark notification failed: %s", e)

                # Reset counter — auto-close ended the cycle.
                try:
                    await redis.delete(count_key)
                except Exception:
                    pass
                continue

            # ── Otherwise: normal nudge ──
            try:
                from app.services.task_lifecycle import send_orchestrator_close_nudge
                nudged = await send_orchestrator_close_nudge(
                    session, parent, lead, reason="stuck_safety_net",
                )
            except Exception as e:
                logger.warning(
                    "Stuck orchestrator close nudge for parent %s failed: %s",
                    parent.id, e,
                )
                continue

            if not nudged:
                continue

            # Counter increment (TTL 1h — parent should be completed long before that)
            try:
                new_count = int(await redis.incr(count_key))
                if new_count == 1:
                    await redis.expire(count_key, 3600)
            except Exception:
                new_count = nudge_count + 1

            await redis.set(dedup_key, "1", ex=180)  # 3 min — matches watchdog interval
            try:
                await emit_event(
                    session,
                    "task.stuck_awaiting_orchestrator_close",
                    f"Parent '{(parent.title or '')[:60]}' wartet 3+ Min nach phase_approved — "
                    f"Nudge {new_count}/2 an {lead.name}",
                    board_id=parent.board_id,
                    task_id=parent.id,
                    agent_id=lead.id,
                    severity="warning",
                )
            except Exception as e:
                logger.debug("stuck_awaiting_orchestrator_close event emit failed: %s", e)

    async def _redispatch_parent_to_lead(
        self, session: AsyncSession, parent_task: Task, subtasks: list[Task]
    ) -> None:
        """Notify Board Lead in a structured way: all subtasks done, decision needed.

        Phase 29: gateway-agent-id gate removed. Find lead via is_board_lead flag;
        notify via TaskComment (poll.sh / launchd-host deliver it).
        """
        if not parent_task.board_id:
            return

        # Find lead (assigned agent or Board Lead)
        lead = None
        if parent_task.assigned_agent_id:
            lead = await session.get(Agent, parent_task.assigned_agent_id)
        if not lead:
            result = await session.exec(
                select(Agent).where(
                    Agent.board_id == parent_task.board_id,
                    Agent.is_board_lead == True,  # noqa: E712
                )
            )
            lead = result.first()

        if not lead:
            return

        # Build subtask summary + evidence
        subtask_lines = []
        evidence_lines = []
        for s in subtasks:
            agent = await session.get(Agent, s.assigned_agent_id) if s.assigned_agent_id else None
            agent_name = agent.name if agent else "unbekannt"
            subtask_lines.append(f"  - {s.title} ({agent_name}, {s.status})")
            # Collect evidence from resolution/review comments
            last_cmt = (await session.exec(
                select(TaskComment)
                .where(
                    TaskComment.task_id == s.id,
                    TaskComment.comment_type.in_(["resolution", *REVIEW_NOTE_COMMENT_TYPES]),
                )
                .order_by(TaskComment.created_at.desc())
                .limit(1)
            )).first()
            if last_cmt:
                evidence_lines.append(f"**{s.title}:** {last_cmt.content[:300]}")

        subtask_summary = "\n".join(subtask_lines)
        evidence_text = "\n\n".join(evidence_lines) if evidence_lines else "(Keine Evidence)"

        # Report-back is NO LONGER handled by the lead — the executing agent
        # must send `mc telegram` before `mc done` itself (hard gate in agent_scoped.py).
        # Lead only gets the completion info.
        report_back_hint = ""
        if parent_task.report_back_required:
            report_back_hint = (
                f"\n**Hinweis:** Dieser Task hat `report_back_required=true`. "
                f"Der ausfuehrende Agent muss `mc telegram` VOR `mc done` aufrufen — "
                f"das Backend blockiert `done` sonst (Hard-Gate).\n"
            )

        message = (
            f"# AUFTRAG ABGESCHLOSSEN: {parent_task.title}\n\n"
            f"**Task-ID:** {parent_task.id}\n\n"
            f"Alle {len(subtasks)} Subtasks sind erledigt:\n{subtask_summary}\n"
            f"{report_back_hint}\n"
            f"## Evidence aus Subtasks\n{evidence_text}\n\n"
            f"## Deine Entscheidung\n"
            f"1. **Task abschliessen** → PATCH status: done "
            f"(bei report_back_required: erst `mc telegram` senden)\n"
            f"2. **Weitere Subtasks erstellen**\n"
        )

        # TaskComment as runtime-agnostic delivery (Pattern A 29-PATTERNS.md)
        session.add(TaskComment(
            task_id=parent_task.id,
            author_type="system",
            content=message,
            comment_type="watchdog_notify",
        ))
        # Set dispatched_at so _check_undispatched_tasks doesn't dispatch
        # the root again (race prevention).
        # Reset dispatch_attempt_id: Board Lead works in the
        # main session without an attempt header.
        parent_task.dispatched_at = utcnow()
        session.add(parent_task)
        await session.commit()

        from app.services.dispatch_attempt_audit import clear_dispatch_attempt_id
        await clear_dispatch_attempt_id(
            session, parent_task,
            caller="watchdog_phase_complete",
            reason="parent_redispatched_to_board_lead",
        )

        # Fallback timer removed (2026-04-22): the executing agent now sends
        # directly via `mc telegram` before `mc done` (hard gate enforces this).
        # Auto-draft on failed handles the failure case.

    async def _update_project_progress(self, session: AsyncSession, project_id: uuid.UUID) -> None:
        """Update progress_pct based on completed subtasks."""
        from app.models.board import Project
        project = await session.get(Project, project_id)
        if not project:
            return

        all_result = await session.exec(
            select(Task).where(
                Task.project_id == project_id,
                Task.parent_task_id.isnot(None),  # type: ignore[attr-defined]
            )
        )
        all_subtasks = all_result.all()
        if not all_subtasks:
            return

        done_count = sum(1 for t in all_subtasks if t.status == "done")
        project.progress_pct = int((done_count / len(all_subtasks)) * 100)
        project.updated_at = utcnow()
        session.add(project)
        await session.commit()

        await self._check_project_completion(session, project)

    async def _check_project_completion(self, session: AsyncSession, project) -> None:
        """Check whether all phases of a project are complete → status review."""
        if project.status not in ("active", "planning"):
            return

        phases_result = await session.exec(
            select(Task).where(
                Task.project_id == project.id,
                Task.parent_task_id.is_(None),  # type: ignore[attr-defined]
            )
        )
        phases = phases_result.all()
        if not phases:
            return

        if all(p.status == "done" for p in phases):
            project.status = "review"
            project.updated_at = utcnow()
            session.add(project)
            await session.commit()

            await emit_event(
                session, "project.review",
                f"Projekt bereit: {project.name} — alle Phasen abgeschlossen",
                board_id=project.board_id,
                detail={"project_id": str(project.id), "progress_pct": 100},
            )
            logger.info("Project '%s' moved to review (all phases done)", project.name)

    async def _auto_advance_next_phase(self, session: AsyncSession, completed_parent: Task) -> None:
        """Automatically start the next phase when the previous one is done."""
        if not completed_parent.project_id:
            return

        # C2 (PR #533 Nacharbeit Runde 3, Rex review B1): mirrors the fix in
        # tasks.py's inline phase-auto-advance. `run_control.is_(None)` used
        # to sit as a filter on this query — a filter removes the held row
        # from the result set instead of halting the walk, so the query
        # returned the next *unheld* phase after it and started that one
        # (leapfrog). Since this runs on every watchdog tick as long as
        # completed_parent stays "done", every phase behind the hold gets
        # force-started on successive ticks — one `mc hold` cascades the
        # rest of the project into parallel in_progress. The check now runs
        # AFTER selecting the immediate next phase by sort_order: if that
        # phase is held, stop — the phase stays "inbox" and is picked up
        # automatically on the first tick after release.
        next_phase = (await session.exec(
            select(Task).where(
                Task.project_id == completed_parent.project_id,
                Task.parent_task_id.is_(None),  # type: ignore[attr-defined]
                Task.status == "inbox",
                Task.sort_order > completed_parent.sort_order,
            ).order_by(Task.sort_order.asc()).limit(1)
        )).first()

        if not next_phase or next_phase.run_control is not None:
            return

        try:
            next_phase, _ = await lock_and_set(session, next_phase.id, "in_progress", actor="watchdog")
        except HTTPException as e:
            if e.status_code == 409:
                # Lost race (status changed between the SELECT above and
                # lock_and_set's re-read) — skip auto-advance for this phase,
                # next tick retries. Checked BEFORE record_task_event (not
                # after, as before this fix) so a lost race can't leave a
                # phantom "auto_advance_phase" TaskEvent for a transition
                # that never happened — the caller's loop still runs
                # _update_project_progress() afterwards, which commits.
                logger.info(
                    "Auto-advance transition lost the race for phase '%s' — "
                    "skipping, next tick retries",
                    next_phase.title[:40],
                )
                return
            raise

        from app.services.task_lifecycle import record_task_event
        await record_task_event(
            session, next_phase.id, "inbox", "in_progress",
            changed_by="watchdog", reason="auto_advance_phase",
        )

        next_phase.started_at = utcnow()
        next_phase.updated_at = utcnow()
        session.add(next_phase)
        await session.commit()

        logger.info("Auto-advance: Phase '%s' started", next_phase.title)

        await emit_event(
            session, "task.phase_auto_started",
            f"Phase auto-gestartet: '{next_phase.title}'",
            board_id=next_phase.board_id, task_id=next_phase.id,
        )

        # Dispatch subtasks of the new phase (always on auto-advance)
        subtask_result = await session.exec(
            select(Task).where(
                Task.parent_task_id == next_phase.id,
                Task.status == "inbox",
            )
        )
        subtasks = subtask_result.all()
        if subtasks:
            from app.services.dispatch import auto_dispatch_task, dependencies_met
            from app.services.watchdog.core import _create_background_task
            for subtask in subtasks:
                if await dependencies_met(session, subtask):
                    _create_background_task(auto_dispatch_task(subtask.id, next_phase.board_id))

    # Phase 29: _recover_aborted_tasks removed — operated on
    # has_session check (Gateway sessions-list) and Gateway RPC chat-send.
    # Stale/aborted tasks are now caught via task_runner._check_dispatch_ack
    # and _recover_orphaned_tasks (heartbeat-based).

    # Phase 29: _process_task_queues + _process_pending_dispatches removed —
    # both were gateway-only (queue_length, sessions-list, Gateway RPC).
    # CLI-bridge agents have their own poll.sh queue; re-dispatch runs
    # via dispatch.auto_dispatch_task (runtime-aware).

    async def _check_blocked_tasks(self, session: AsyncSession) -> None:
        """Blocked-task ladder (fix A):

        1. Callback waits (blocked_by_task_id) are orchestration — skip.
        2. Pending approval exists → the operator is up; reminder event only.
        3. No approval → lead triage is running. After the board's
           triage window has elapsed, the watchdog escalates to the operator
           (blocker_decision approval + Telegram).
        """
        from app.models.approval import Approval
        from app.models.board import Board
        from app.services.blocker_triage import escalate_blocker_to_operator

        result = await session.exec(
            select(Task).where(Task.status == "blocked")
        )
        blocked_tasks = result.all()

        if not blocked_tasks:
            return

        now = utcnow()
        redis = await get_redis()

        for task in blocked_tasks:
            if not task.board_id or not task.updated_at:
                continue
            # Orchestration wait: callback resume takes care of it, not a case
            # for the lead or the operator.
            if task.blocked_by_task_id is not None:
                continue
            # Deliberately stopped/held (stop_task_run — e.g. a bench time
            # limit with changed_by="system" — or mc hold): no agent blocker,
            # no triage payload, no blocker comment. Escalating built an empty
            # "Kein Blocker-Kommentar" blocker_decision from the comment
            # fallback (live 2026-11-02). Resume releases these, not a
            # blocker card.
            if task.run_control is not None:
                continue

            # W2-B review fix (B-1): key the escalation clock off the
            # dedicated blocked_at timestamp, NOT updated_at — updated_at is
            # a generic onupdate column that any metadata PATCH (title,
            # priority, labels) resets, which silently suppressed operator
            # escalation indefinitely. updated_at stays only as the fallback
            # for legacy rows blocked before migration 0150.
            blocked_ref = task.blocked_at or task.updated_at
            age_minutes = (now - blocked_ref).total_seconds() / 60

            # Open approvals (blocker OR clarification question) → the case is
            # already with the operator; periodic reminder only.
            pending_approval = (await session.exec(
                select(Approval).where(
                    Approval.task_id == task.id,
                    Approval.action_type.in_(  # type: ignore[union-attr]
                        ("blocker_decision", "clarification_question")
                    ),
                    Approval.status == "pending",
                )
            )).first()

            assigned_name = "unbekannt"
            if task.assigned_agent_id:
                assigned_agent = await session.get(Agent, task.assigned_agent_id)
                if assigned_agent:
                    assigned_name = assigned_agent.name

            if pending_approval:
                if age_minutes < 30:
                    continue
                dedup_key = f"mc:watchdog:blocked_remind:{task.id}"
                if await redis.get(dedup_key):
                    continue
                await redis.set(dedup_key, "1", ex=7200)  # 2h TTL
                await emit_event(
                    session, "task.blocked_reminder",
                    f"Blocked-Reminder: '{task.title}' ({assigned_name}) — {int(age_minutes)}min — Approval pending",
                    board_id=task.board_id, task_id=task.id,
                )
                logger.info(
                    "Blocked reminder (approval pending) for '%s' (%dmin)",
                    task.title, int(age_minutes),
                )
                continue

            # Lead triage is running: escalate as soon as the board window is over.
            # (Legacy entries without a triage payload escalate the same way — the
            # Kommentar-Fallback in escalate_blocker_to_operator greift.)
            board = await session.get(Board, task.board_id)
            triage_minutes = getattr(board, "blocker_triage_minutes", 15) if board else 15
            if age_minutes < max(triage_minutes, 1):
                continue

            # Dedup: trigger the escalation only once per 2h (escalate itself
            # is additionally idempotent against existing pending approvals).
            # Set the key only AFTER a successful escalate — otherwise a
            # commit failure suppresses the escalation for 2h (exactly the silent death,
            # den Fix E verhindert).
            dedup_key = f"mc:watchdog:blocker_escalated:{task.id}"
            if await redis.get(dedup_key):
                continue

            try:
                approval = await escalate_blocker_to_operator(
                    session, task=task, reason="triage_timeout",
                )
            except Exception as e:  # noqa: BLE001 — naechster Tick versucht erneut
                logger.warning(
                    "Blocker escalation failed for '%s': %s", task.title, e,
                )
                continue
            await redis.set(dedup_key, "1", ex=7200)
            if approval:
                logger.info(
                    "Blocker-Triage abgelaufen (%dmin > %dmin): '%s' → Operator",
                    int(age_minutes), triage_minutes, task.title,
                )

    async def _check_dependency_zombies(self, session: AsyncSession) -> None:
        """Find tasks waiting on impossible dependencies (zombie prevention).

        A task is a zombie if it is inbox/in_progress and a dependency
        is in a terminal failure status (failed, blocked). That dependency
        will never become done → the task waits forever.

        Action: create an approval so the operator can resolve the dependency.
        """
        from app.models.approval import Approval
        from app.models.task import TaskDependency

        result = await session.exec(
            select(TaskDependency)
        )
        all_deps = result.all()
        if not all_deps:
            return

        redis = await get_redis()

        now = utcnow()

        for dep in all_deps:
            # ── Fresh status reads BEFORE any decision (identity-map trap) ──
            # With expire_on_commit=False everywhere in this codebase,
            # session.get() returns the cached object from THIS session's
            # identity map — if another session resolved the dependency (or
            # dispatched the waiting task) since this session last saw it,
            # the cached "failed"/"inbox" would still produce a zombie
            # approval for a problem that no longer exists. Column selection
            # bypasses the identity map (see the review_stuck guard in
            # _check_review_tasks for the same pattern).
            task_row = (await session.exec(
                select(Task.status).where(Task.id == dep.task_id)
            )).first()
            if task_row is None or task_row not in ("inbox", "in_progress"):
                continue

            dep_row = (await session.exec(
                select(Task.status, Task.updated_at).where(Task.id == dep.depends_on_task_id)
            )).first()
            if dep_row is None or dep_row.status not in ("failed", "blocked"):
                continue

            task = await session.get(Task, dep.task_id)
            dep_task = await session.get(Task, dep.depends_on_task_id)
            if not task or not dep_task:
                continue
            # Use the FRESH status/updated_at below, not the cached object's
            dep_status = dep_row.status
            dep_updated_at = dep_row.updated_at

            # ── `blocked` ist NICHT terminal (Fix D, Incident 2026-07-04) ──
            # A blocked upstream has an active resolution path:
            # lead triage is running or an operator approval is open. An
            # additional zombie approval would be a second approval for the
            # same incident (in the incident: 60s after the original blocker).
            # Zombie escalation only if the upstream has been blocked >60min AND
            # no open case exists (ladder effectively dead = safety net).
            if dep_status == "blocked":
                pending_upstream = (await session.exec(
                    select(Approval).where(
                        Approval.task_id == dep_task.id,
                        Approval.action_type.in_(  # type: ignore[union-attr]
                            ("blocker_decision", "clarification_question")
                        ),
                        Approval.status == "pending",
                    )
                )).first()
                blocked_minutes = (
                    (now - dep_updated_at).total_seconds() / 60
                    if dep_updated_at else 0
                )
                if pending_upstream is not None or blocked_minutes < 60:
                    continue

            # Approval needs agent_id — skip if task isn't assigned to an agent
            if not task.assigned_agent_id:
                continue

            # Dedup: only once per dependency pair
            dedup_key = RedisKeys.recovery_attempt(str(task.id), "dependency_zombie")
            if await redis.get(dedup_key):
                continue

            from app.config import settings

            notice_body = (
                f"Task '{task.title}' waits on '{dep_task.title}', "
                f"which is in status '{dep_status}'. "
                f"The dependency will never be met - resolve it by hand."
            )

            if settings.notice_only_escalations_enabled:
                await raise_notice(
                    session,
                    action_type="dependency_zombie",
                    task=task,
                    title=f"Dependency stuck: '{task.title}' waits on '{dep_task.title}'",
                    body=notice_body,
                    agent_id=task.assigned_agent_id,
                    i18n=("notice_dependency_zombie", {"task": task.title, "dep": dep_task.title}),
                    body_i18n=(
                        "approval_dependency_zombie",
                        {"task": task.title, "dep": dep_task.title, "status": dep_status},
                    ),
                )
            else:
                # Check whether an approval already exists
                existing = (await session.exec(
                    select(Approval).where(
                        Approval.task_id == task.id,
                        Approval.action_type == "dependency_zombie",
                        Approval.status == "pending",
                    )
                )).first()

                if not existing:
                    approval = Approval(
                        board_id=task.board_id,
                        task_id=task.id,
                        agent_id=task.assigned_agent_id,
                        action_type="dependency_zombie",
                        description=notice_body,
                        payload={"i18n": i18n_payload(
                            "approval_dependency_zombie",
                            {"task": task.title, "dep": dep_task.title, "status": dep_status},
                        )},
                    )
                    session.add(approval)
                    await session.commit()

            await redis.set(dedup_key, "1", ex=14400)  # 4h TTL

            await emit_event(
                session, "task.dependency_zombie",
                f"Dependency stuck: '{task.title}' waits on '{dep_task.title}' ({dep_status})",
                board_id=task.board_id, task_id=task.id,
                severity="warning",
                i18n=(
                    "dependency_zombie_event",
                    {"task": task.title, "dep": dep_task.title, "status": dep_status},
                ),
            )
            logger.warning(
                "Dependency zombie: '%s' waits on '%s' (status=%s)",
                task.title, dep_task.title, dep_status,
            )

    async def _check_review_tasks(self, session: AsyncSession) -> None:
        """Monitor review tasks: timeout escalation + decision-missing nudge.

        Timeout escalation (existing, with HOLD exception):
        1. 60 min without update → nudge reviewer (RPC push)
        2. 120 min → notify lead
        3. 180 min → create approval for the operator

        Decision-missing (new):
        Reviewer commented but made no decision → nudge after 15 min.
        """
        from app.models.task import TaskComment
        from app.models.board import Board
        from sqlalchemy import func

        # Archived boards are cleaned up — their tasks must never escalate.
        # Otherwise e.g. a demo-seed review task (no reviewer, board later
        # archived) would hang forever at >180min and fire a Discord warning every 2h.
        result = await session.exec(
            select(Task)
            .join(Board, Board.id == Task.board_id)
            .where(Task.status == "review", Board.is_archived == False)  # noqa: E712
        )
        review_tasks = result.all()

        if not review_tasks:
            return

        now = utcnow()
        redis = await get_redis()

        for task in review_tasks:
            if not task.board_id or not task.updated_at:
                continue

            # ── HOLD exception: deliberately paused → skip escalation entirely ──
            if task.review_decision == "hold":
                continue

            # ── Human-review tasks wait on Mark by design — no "hanging
            # reviewer" nudge/escalation (there is no agent reviewer to nudge).
            if getattr(task, "human_review_required", None):
                continue

            # ── Don't escalate operationally stopped tasks ──
            if task.run_control in ("stopped", "manual_hold"):
                continue

            # ── Decision-missing check ──────────────────────────────────────
            # If decision is missing and reviewer has already commented
            if task.review_decision is None and task.assigned_agent_id:
                await self._check_review_decision_missing(
                    session, task, now, redis,
                )

            # ── Existing timeout escalation ──────────────────────────────
            # Only if no decision has been made yet (approved/changes_requested
            # means the task shouldn't be in review anymore → inconsistency, ignore)
            if task.review_decision in ("approved", "changes_requested"):
                continue

            # Bugfix (Lauf 4, notice-only escalations): ensure_aware on both
            # sides. SQLite (tests) hands back naive datetimes regardless of
            # the column's timezone=True, while Postgres (prod) and some
            # tests' patched utcnow() are naive/aware inconsistently — see
            # the identical pattern at line ~2596.
            age_minutes = (
                ensure_aware(now) - ensure_aware(task.updated_at)
            ).total_seconds() / 60
            if age_minutes < 60:
                continue

            # Dedup key per escalation level
            if age_minutes >= 180:
                escalation_level = "approval"
            elif age_minutes >= 120:
                escalation_level = "lead"
            else:
                escalation_level = "nudge"

            dedup_key = f"mc:watchdog:review_{escalation_level}:{task.id}"
            if await redis.get(dedup_key):
                continue

            # Get reviewer agent
            reviewer_name = "-"
            reviewer_agent = None
            if task.assigned_agent_id:
                reviewer_agent = await session.get(Agent, task.assigned_agent_id)
                if reviewer_agent:
                    reviewer_name = reviewer_agent.name

            if escalation_level == "nudge":
                # Level 1: nudge reviewer via TaskComment (Pattern A 29-PATTERNS.md)
                if reviewer_agent:
                    msg = (
                        f"REVIEW-REMINDER: Task \"{task.title}\" wartet seit "
                        f"{int(age_minutes)} Min auf dein Review.\n"
                        f"Task-ID: {task.id}\n"
                        f"Board-ID: {task.board_id}\n\n"
                        f"Bitte jetzt den Review-Endpoint nutzen:\n"
                        f"POST .../review {{\"decision\": \"approve\", \"comment\": \"...\"}}\n"
                        f"POST .../review {{\"decision\": \"request_changes\", \"comment\": \"...\"}}"
                    )
                    session.add(TaskComment(
                        task_id=task.id,
                        author_type="system",
                        content=msg,
                        comment_type="watchdog_notify",
                    ))
                    await session.commit()

                await redis.set(dedup_key, "1", ex=3600)  # 1h TTL
                await emit_event(
                    session, "task.review_nudge",
                    f"Review-Nudge: '{task.title}' ({reviewer_name}) — {int(age_minutes)}min",
                    board_id=task.board_id, task_id=task.id,
                )
                logger.info("Review nudge posted for '%s' (%dmin)", task.title, int(age_minutes))

            elif escalation_level == "lead":
                # Level 2: notify lead via TaskComment
                lead_result = await session.exec(
                    select(Agent).where(
                        Agent.board_id == task.board_id,
                        Agent.is_board_lead == True,  # noqa: E712
                    )
                )
                lead = lead_result.first()
                if lead:
                    msg = (
                        f"REVIEW STUCK: Task \"{task.title}\" ist seit {int(age_minutes)} Min im Review.\n"
                        f"Reviewer: {reviewer_name}\n"
                        f"Task-ID: {task.id}\n\n"
                        f"Bitte pruefen ob Reviewer aktiv ist."
                    )
                    session.add(TaskComment(
                        task_id=task.id,
                        author_type="system",
                        content=msg,
                        comment_type="watchdog_notify",
                    ))
                    await session.commit()

                await redis.set(dedup_key, "1", ex=3600)
                await emit_event(
                    session, "task.review_escalation",
                    f"Review-Eskalation: '{task.title}' ({reviewer_name}) — {int(age_minutes)}min — Lead informiert",
                    board_id=task.board_id, task_id=task.id,
                    severity="warning",
                )
                logger.info("Review escalation to lead posted for '%s' (%dmin)", task.title, int(age_minutes))

            elif escalation_level == "approval":
                # Level 3: create approval for the operator
                from app.models.approval import Approval
                from datetime import timedelta

                # `review_tasks` was fetched once at the top of this method
                # (line ~975) and — with expire_on_commit=False everywhere in
                # this codebase — never refreshes afterwards. If a *different*
                # session finished the review in the meantime (e.g. the
                # reviewer approved it while this tick was still working
                # through the list), `task.status` here is stale. Re-read the
                # status fresh right before creating the operator approval so
                # an already-closed card doesn't land in Mark's inbox.
                # Column selection with intent — select(Task) would hit the
                # session's identity map and hand back this same stale
                # object (expire_on_commit=False), silently turning this
                # guard into a no-op. Only select(Task.status) bypasses it.
                current_status = (await session.exec(
                    select(Task.status).where(Task.id == task.id)
                )).first()
                if current_status != "review":
                    logger.info(
                        "Review-stuck approval skipped for '%s' (%dmin) — "
                        "status is now '%s', not 'review' anymore",
                        task.title, int(age_minutes), current_status,
                    )
                    continue

                from app.config import settings

                notice_body = (
                    f"Review of '{task.title}' has been stuck for {int(age_minutes)} min. "
                    f"Reviewer: {reviewer_name}. Check it by hand."
                )

                if settings.notice_only_escalations_enabled:
                    await raise_notice(
                        session,
                        action_type="review_stuck",
                        task=task,
                        title=f"Review stuck: '{task.title}' ({reviewer_name})",
                        body=notice_body,
                        agent_id=task.assigned_agent_id,
                        i18n=("notice_review_stuck", {"task": task.title, "reviewer": reviewer_name}),
                        body_i18n=(
                            "approval_review_stuck",
                            {"task": task.title, "minutes": int(age_minutes), "reviewer": reviewer_name},
                        ),
                    )
                    outcome_text, outcome_code = "notice raised", "review_stuck_noticed"
                else:
                    existing = (await session.exec(
                        select(Approval).where(
                            Approval.task_id == task.id,
                            Approval.action_type == "review_stuck",
                            Approval.status == "pending",
                        )
                    )).first()

                    if not existing:
                        approval = Approval(
                            board_id=task.board_id,
                            task_id=task.id,
                            agent_id=task.assigned_agent_id,
                            action_type="review_stuck",
                            description=notice_body,
                            payload={"i18n": i18n_payload(
                                "approval_review_stuck",
                                {"task": task.title, "minutes": int(age_minutes), "reviewer": reviewer_name},
                            )},
                            expires_at=now + timedelta(hours=24),
                        )
                        session.add(approval)
                        await session.commit()
                    outcome_text, outcome_code = "approval created", "review_stuck_approval"

                await redis.set(dedup_key, "1", ex=7200)
                await emit_event(
                    session, "task.review_stuck",
                    f"Review stuck: '{task.title}' ({reviewer_name}) — {int(age_minutes)}min — {outcome_text}",
                    board_id=task.board_id, task_id=task.id,
                    severity="warning",
                    i18n=(outcome_code, {
                        "task": task.title, "reviewer": reviewer_name, "minutes": int(age_minutes),
                    }),
                )
                logger.warning("Review stuck approval for '%s' (%dmin)", task.title, int(age_minutes))

    async def _review_nudges_exhausted(self, session: AsyncSession, task: Task) -> bool:
        """True when this review round already had REVIEW_DECISION_NUDGE_CAP
        decision-missing nudges or an escalation.

        The round starts with the latest status move into ``review``; nudges
        and escalations of earlier rounds do not count. No such move recorded
        → the whole history counts (the safe direction: fewer nudges).

        A move into review is either a TaskEvent or — for paths that only
        emit the ActivityEvent (resolution auto-promote in agent_comments /
        the task_runner stale check via lock_and_set) — a
        ``task.status_changed`` ActivityEvent with ``new_status=review``
        (PR #961 review NICE 1).
        """
        from app.models.activity import ActivityEvent
        from sqlalchemy import func

        task_event_start = (await session.exec(
            select(func.max(TaskEvent.created_at)).where(
                TaskEvent.task_id == task.id,
                TaskEvent.to_status == "review",
            )
        )).one()
        activity_start = (await session.exec(
            select(func.max(ActivityEvent.created_at)).where(
                ActivityEvent.task_id == task.id,
                ActivityEvent.event_type == "task.status_changed",
                ActivityEvent.detail["new_status"].as_string() == "review",  # type: ignore[index]
            )
        )).one()
        starts = [t for t in (task_event_start, activity_start) if t is not None]
        round_start = max(starts) if starts else None

        def _in_round(stmt):
            return stmt.where(ActivityEvent.created_at >= round_start) if round_start else stmt

        escalated = (await session.exec(_in_round(
            select(func.count()).select_from(ActivityEvent).where(
                ActivityEvent.task_id == task.id,
                ActivityEvent.event_type.in_(REVIEW_ROUND_ESCALATION_EVENTS),  # type: ignore[attr-defined]
            )
        ))).one()
        if escalated:
            logger.info("Decision-missing nudge skipped for '%s' — review already escalated", task.title)
            return True
        nudged = (await session.exec(_in_round(
            select(func.count()).select_from(ActivityEvent).where(
                ActivityEvent.task_id == task.id,
                ActivityEvent.event_type == "task.review_decision_missing",
            )
        ))).one()
        if nudged >= REVIEW_DECISION_NUDGE_CAP:
            logger.info(
                "Decision-missing nudge skipped for '%s' — %d nudges this round (cap %d)",
                task.title, nudged, REVIEW_DECISION_NUDGE_CAP,
            )
            return True
        return False

    async def _check_review_decision_missing(
        self,
        session: AsyncSession,
        task: Task,
        now,
        redis,
    ) -> None:
        """Reviewer commented but made no decision → nudge after 15 min.

        6 conditions to guard against false positives:
        1. Task is in review (caller checks)
        2. review_decision is None (caller checks)
        3. run_control not stopped/manual_hold (caller checks)
        4. Reviewer has commented
        5. Comment > 15 min old
        6. No operator comment afterward
        """
        from app.models.task import TaskComment
        from sqlalchemy import func

        # 4. Has the reviewer commented? Its chat session's reply is no
        # review activity (round-5 r1 N5) — only the review run's own words.
        reviewer_comments = await session.exec(
            select(TaskComment)
            .where(
                TaskComment.task_id == task.id,
                TaskComment.author_agent_id == task.assigned_agent_id,
                activity_comment_filter(),
            )
            .order_by(TaskComment.created_at.desc())
            .limit(1)
        )
        last_reviewer_comment = reviewer_comments.first()
        if not last_reviewer_comment:
            return  # Reviewer hasn't commented yet → normal timeout applies

        # 5. Is the last reviewer comment > 15 min old?
        comment_age_min = (now - last_reviewer_comment.created_at).total_seconds() / 60
        if comment_age_min < 15:
            return  # Reviewer was just active

        # 6. Was there NO operator comment after the reviewer comment?
        operator_after = await session.exec(
            select(func.count()).select_from(TaskComment).where(
                TaskComment.task_id == task.id,
                TaskComment.author_type == "user",
                TaskComment.created_at > last_reviewer_comment.created_at,
            )
        )
        if operator_after.one() > 0:
            return  # Operator is actively involved

        # ── All conditions met → nudge ──────────────
        dedup_key = f"mc:watchdog:review_decision_missing:{task.id}"
        if await redis.get(dedup_key):
            return  # Already nudged, cooldown running

        # 7. Lid per review round: N nudges, none after an escalation.
        if await self._review_nudges_exhausted(session, task):
            return

        # ── Fresh status check BEFORE nudging (identity-map trap) ──
        # `task` was fetched once at the top of _check_review_tasks and, with
        # expire_on_commit=False, never refreshes. If the reviewer (or the
        # lead) closed the review while this tick was still walking the list,
        # the cached "review" is stale and the nudge would land on a card
        # that no longer waits for a decision. Column selection bypasses the
        # session's identity map — same pattern as the review_stuck guard.
        current_status = (await session.exec(
            select(Task.status).where(Task.id == task.id)
        )).first()
        if current_status != "review":
            logger.info(
                "Decision-missing nudge skipped for '%s' — status is now "
                "'%s', not 'review' anymore",
                task.title, current_status,
            )
            return

        # Nudge reviewer via TaskComment (Pattern A 29-PATTERNS.md)
        reviewer_agent = await session.get(Agent, task.assigned_agent_id)
        if reviewer_agent:
            review_path = f"/api/v1/agent/boards/{task.board_id}/tasks/{task.id}/review"
            msg = (
                f"REVIEW-ENTSCHEIDUNG FEHLT: Du hast Task \"{task.title}\" kommentiert "
                f"aber keine Review-Entscheidung getroffen.\n\n"
                f"Bitte jetzt entscheiden:\n"
                f"POST {review_path} {{\"decision\": \"approve\", \"comment\": \"...\"}}\n"
                f"POST {review_path} {{\"decision\": \"request_changes\", \"comment\": \"...\"}}\n\n"
                f"Ein Kommentar allein schliesst kein Review ab."
            )
            session.add(TaskComment(
                task_id=task.id,
                author_type="system",
                content=msg,
                comment_type="watchdog_notify",
            ))
            await session.commit()

        await redis.set(dedup_key, "1", ex=1800)  # 30 min cooldown

        await emit_event(
            session, "task.review_decision_missing",
            f"Review-Entscheidung fehlt: '{task.title}' ({reviewer_agent.name if reviewer_agent else 'unbekannt'}) — Kommentar vor {int(comment_age_min)}min",
            board_id=task.board_id, task_id=task.id,
            severity="warning",
        )
        logger.info(
            "Review decision missing nudge for '%s' (comment %dmin ago)",
            task.title, int(comment_age_min),
        )

    async def _check_silent_cards(self, session: AsyncSession) -> None:
        """Report silent in_progress/waiting cards to the Board Lead.

        A card is silent when, for its status's threshold in
        ``SILENT_CARD_THRESHOLD_MINUTES`` (a status missing from the map
        falls back to the strictest listed threshold), there has been
        neither an agent turn on this card nor a non-system comment.
        The watchdog posts exactly one ``watchdog_notify`` per silent phase
        (until real activity resumes) and does **not** change status.

        Why this exists: the other watchdogs either skip in_progress
        (assuming someone is working) or auto-block/reset. Three live
        incidents (finished card left in_progress, waiting parent with
        all children done, wrapper-alive/turn-dead worker) were caught
        by a human, not the system.

        Dedup is DB-based on the last ``watchdog_notify``, not a Redis
        TTL — a 1h key is what stacked a dozen identical reminders
        overnight. If another watchdog already posted ``watchdog_notify``
        in this silent phase, we stay quiet (one message, not two).
        """
        from app.models.approval import Approval
        from app.models.board import Board

        result = await session.exec(
            select(Task)
            .join(Board, Board.id == Task.board_id)
            .where(
                Task.status.in_(SILENT_CARD_STATUSES),  # type: ignore[union-attr]
                Board.is_archived == False,  # noqa: E712
            )
        )
        candidates = result.all()
        if not candidates:
            return

        now = utcnow()

        for task in candidates:
            threshold = timedelta(minutes=SILENT_CARD_THRESHOLD_MINUTES.get(
                task.status, SILENT_CARD_FALLBACK_THRESHOLD_MINUTES,
            ))
            if not task.board_id:
                continue
            if task.review_decision == "hold":
                continue
            if task.run_control in ("stopped", "manual_hold"):
                continue

            agent = None
            if task.assigned_agent_id:
                agent = await session.get(Agent, task.assigned_agent_id)
            if agent is not None and getattr(agent, "operational_mode", "active") == "paused":
                continue

            children = list((await session.exec(
                select(Task).where(Task.parent_task_id == task.id)
            )).all())

            # Parent still waiting on open children: orchestration, not silence.
            # The silent *child* (if any) is selected on its own row.
            if any(c.status in _SILENT_CARD_OPEN_CHILD for c in children):
                continue

            # Callback-wait on a still-open card: same — the blocking child
            # is the one to report if *it* is silent.
            if task.blocked_by_task_id is not None:
                blocker = await session.get(Task, task.blocked_by_task_id)
                if blocker is not None and blocker.status in _SILENT_CARD_OPEN_CHILD:
                    continue

            # in_progress parent, all children done, phase_approval done:
            # _check_stuck_orchestrator_close already nudges (and may
            # auto-close). Stay out of that conversation.
            if (
                task.status == "in_progress"
                and children
                and any(
                    c.delegation_type == "phase_approval" and c.status == "done"
                    for c in children
                )
                and not any(
                    c.delegation_type == "phase_approval"
                    and c.status in ("inbox", "in_progress", "review")
                    for c in children
                )
            ):
                continue

            # Operator already has a ticket on this card — don't add a
            # second report (existing watchdogs must not get louder).
            # Notice-only escalations (Lauf 4) leave no Approval row, so a
            # card silenced today by an open review_stuck/dispatch_escalation
            # etc. would otherwise get LOUDER (stage-1 notify + stage-2
            # escalation) once the flag is on — check the notice marker too
            # (Pruefbericht B1).
            pending_approval = (await session.exec(
                select(Approval).where(
                    Approval.task_id == task.id,
                    Approval.status == "pending",
                )
            )).first()
            if pending_approval is not None or await notice_active(task.id):
                continue

            last_activity = await self._silent_card_last_activity_at(
                session, task, agent, children,
            )
            if last_activity is None:
                last_activity = ensure_aware(task.created_at) if task.created_at else now
            else:
                last_activity = ensure_aware(last_activity)

            silent_for = now - last_activity
            if silent_for < threshold:
                continue

            last_notify = (await session.exec(
                select(TaskComment)
                .where(
                    TaskComment.task_id == task.id,
                    TaskComment.comment_type == "watchdog_notify",
                )
                .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
                .limit(1)
            )).first()
            if (
                last_notify is not None
                and last_notify.created_at is not None
                and ensure_aware(last_notify.created_at) >= last_activity
            ):
                continue  # same silent phase, already reported (us or another watchdog)

            lead_result = await session.exec(
                select(Agent).where(
                    Agent.board_id == task.board_id,
                    Agent.is_board_lead == True,  # noqa: E712
                )
            )
            lead = lead_result.first()
            if lead is None:
                logger.debug(
                    "Silent card '%s' has no Board Lead — skip (no operator escalate)",
                    (task.title or "")[:60],
                )
                continue

            minutes_silent = int(silent_for.total_seconds() / 60)
            assigned_name = agent.name if agent else "unzugewiesen"
            child_line = ""
            if children:
                done_n = sum(1 for c in children if c.status == "done")
                child_line = f"Kinder: {done_n}/{len(children)} done\n"

            msg = (
                f"STILLE KARTE: \"{task.title}\" steht seit {minutes_silent}min "
                f"auf `{task.status}` — kein Agenten-Zug, kein Kommentar.\n\n"
                f"**Board-Lead {lead.name}:** bitte pruefen. "
                f"Der Waechter aendert den Status NICHT.\n\n"
                f"Task-ID: {task.id}\n"
                f"Agent: {assigned_name}\n"
                f"Letzte echte Aktivitaet: vor {minutes_silent}min\n"
                f"{child_line}"
                f"Wenn du nicht reagierst, greift die bestehende Operator-Eskalation."
            )
            session.add(TaskComment(
                task_id=task.id,
                author_type="system",
                content=msg,
                comment_type="watchdog_notify",
            ))
            await session.commit()

            try:
                await emit_event(
                    session,
                    "task.silent_card",
                    f"Stille Karte: '{task.title}' ({task.status}, {minutes_silent}min) "
                    f"→ Lead {lead.name}",
                    board_id=task.board_id,
                    task_id=task.id,
                    agent_id=lead.id,
                    severity="warning",
                    detail={
                        "status": task.status,
                        "minutes_silent": minutes_silent,
                        "lead_id": str(lead.id),
                        "source": "silent_card_watchdog",
                    },
                )
            except Exception as e:  # noqa: BLE001 — notify already persisted
                logger.debug("silent_card event emit failed: %s", e)

            logger.info(
                "Silent card reported to lead %s: '%s' (%s, %dmin)",
                lead.name, (task.title or "")[:60], task.status, minutes_silent,
            )

    async def _silent_card_last_activity_at(
        self,
        session: AsyncSession,
        task: Task,
        agent: Agent | None,
        children: list[Task],
    ) -> datetime | None:
        """Latest real activity on this card — server-observed evidence only.

        Delegates to :func:`app.services.task_evidence.last_real_activity_at`
        (the documented list of what counts and what is deliberately
        omitted lives there), so every reader of "last sign of life" — this
        watchdog, the retraction pass, the Bench Studio entry card — uses the
        exact same evidence.
        """
        from app.services.task_evidence import last_real_activity_at

        return await last_real_activity_at(session, task, children)

    async def _check_silent_mailbox(self, session: AsyncSession) -> None:
        """Report agents whose mailbox has queued work but nobody pulling it.

        A card sitting in `inbox` next to zero `in_progress` cards for the
        same agent, for SILENT_MAILBOX_THRESHOLD_MINUTES, looks like normal
        load to a lead reading queue *length* (several inbox cards) — but
        the agent is not working on anything. Report-only, one notify per
        silent episode, to the Board Lead. Never touches status.

        Incident (2026-09-14): Hermes sat 100 minutes with four inbox cards
        and zero in_progress (cause: a hung ACP session elsewhere — not this
        watchdog's job to find, only to report the state). Nobody was told:
        a silent agent by definition reports nothing, and a lead reading
        queue length sees four waiting cards and reads that as load, not
        as a dead mailbox. Found only by a random routine sweep.

        Twin check (grepped, not assumed):
        - ``_check_stuck_in_progress`` (task_runner.py) filters
          ``Task.status == "in_progress"``. With in_progress == 0 for the
          agent, its query has zero rows for this agent — structurally
          cannot see or report this state.
        - ``_check_dispatch_ack`` / ``_handle_dispatch_pending``
          (task_runner.py) filters ``Task.status == "inbox"`` and CAN
          escalate an individual never-dispatched card after
          DISPATCH_PENDING_TIMEOUT_MINUTES (=15, coincidentally the same
          number) — but per card, to the operator via an Approval, not per
          mailbox to the Board Lead. It has no notion of "this agent's
          in_progress count is 0": a normally-busy agent with one card
          in_progress and three more queued behind it can trip that same
          15-minute clock on the queued three, which is normal backlog, not
          a dead mailbox. That path also goes silent the moment
          ``dispatched_at`` gets set (ack-timeout branch takes over with a
          different, agent-runtime-specific timeout) or the dispatch
          readiness gate keeps re-touching the task without reporting
          anything (``_check_undispatched_tasks``'s silent
          ``continue`` on a not-ready runtime). Net: real overlap risk on
          individual never-dispatched cards, but no coverage at all for the
          aggregate "whole mailbox is dead" signal this rule reports —
          that gap is exactly the incident.

        Placed directly after ``_check_silent_cards`` in the tick: same
        report-only, DB-based dedup design (#518), one grain coarser (per
        agent mailbox instead of per card).

        False-positive guards (each covered by its own test):
        - No cards at all → the agent never enters the candidate set
          (inbox count is 0 for them).
        - Just finished a card, hasn't pulled the next one yet → the
          mailbox's last-activity includes the agent's most recent
          ``completed_at`` across ALL their cards, not just the current
          inbox ones, so finishing something resets the silence clock even
          if the still-queued card itself looks old.
        - A `waiting` or `blocked` card for the same agent → deliberate
          wait, excluded explicitly, regardless of how long the inbox card
          has sat.
        - A card the system holds (HALTED, DRAINING for a non-continuation
          card, the MC update drain) or only just released does not count:
          the poll answers ``idle`` for it on purpose, so an agent with only
          held cards is not silent (ADR-089 Nachtrag 2026-10-20 (c)).

        Episode boundary: the agent picking up a card (in_progress > 0) or
        the queue going empty (inbox == 0) each remove the agent from the
        candidate set on the very next tick — no separate end-of-episode
        bookkeeping needed, the guard clause IS the boundary. A restart
        that causes either resets the same way. Re-silencing after real
        activity requires a fresh SILENT_MAILBOX_THRESHOLD_MINUTES, exactly
        like the #518 per-card dedup.
        """
        from app.models.board import Board

        result = await session.exec(
            select(Task)
            .join(Board, Board.id == Task.board_id)
            .where(
                Task.status == "inbox",
                Task.assigned_agent_id.isnot(None),  # type: ignore[arg-type]
                Board.is_archived == False,  # noqa: E712
            )
        )
        inbox_candidates = list(result.all())
        if not inbox_candidates:
            return

        # rule: R-system-mode-holds-poll - a card the system holds is not a dead mailbox
        # The poll, push dispatch, the undispatched-card watcher and pull
        # dispatch all refuse to hand such a card out, so nobody pulling
        # it is the system's doing. Counted, it reached the Board Lead 15
        # minutes into every hold and the operator 30 minutes later
        # (_check_lead_notify_escalations). Same skip as the ACK ladder.
        held_by_system = await _cards_the_system_holds(session, inbox_candidates)

        now = utcnow()
        threshold = timedelta(minutes=SILENT_MAILBOX_THRESHOLD_MINUTES)

        # Group by (agent, board) — an agent's mailbox is scoped to the
        # board its queued cards live on.
        grouped: dict[tuple, list[Task]] = {}
        for t in inbox_candidates:
            key = (t.assigned_agent_id, t.board_id)
            grouped.setdefault(key, []).append(t)

        for (agent_id, board_id), inbox_tasks in grouped.items():
            # A card an operator explicitly paused/stopped isn't "queued
            # work the agent should have pulled" — don't count it. Neither
            # is a card the system holds (above).
            active_inbox = [
                t for t in inbox_tasks
                if t.run_control not in ("stopped", "manual_hold")
                and t.id not in held_by_system
            ]
            if not active_inbox:
                continue

            agent = await session.get(Agent, agent_id)
            if not agent:
                continue
            if getattr(agent, "operational_mode", "active") == "paused":
                continue

            other_result = await session.exec(
                select(Task.status).where(
                    Task.assigned_agent_id == agent_id,
                    Task.board_id == board_id,
                    Task.status.in_(("in_progress",) + tuple(_SILENT_MAILBOX_DELIBERATE_WAIT)),  # type: ignore[union-attr]
                )
            )
            other_statuses = set(other_result.all())
            if "in_progress" in other_statuses:
                continue  # agent took a card — not silent
            if other_statuses & _SILENT_MAILBOX_DELIBERATE_WAIT:
                continue  # waiting/blocked card — deliberate wait, not silence

            last_activity = await self._silent_mailbox_last_activity_at(
                session, agent, board_id, active_inbox,
            )
            silent_for = now - last_activity
            if silent_for < threshold:
                continue

            # Dedup on TaskComment (DB, not a Redis TTL — #518's reasoning:
            # a TTL is what stacked identical reminders overnight there).
            # Scoped to agent+board and this rule's own marker text, NOT a
            # single anchor task's id — the anchor (oldest active inbox
            # card) can rotate between ticks as cards get added/removed.
            last_notify_result = await session.exec(
                select(TaskComment)
                .join(Task, Task.id == TaskComment.task_id)  # type: ignore[arg-type]
                .where(
                    Task.assigned_agent_id == agent_id,
                    Task.board_id == board_id,
                    TaskComment.comment_type == "watchdog_notify",
                    TaskComment.content.like(f"{_SILENT_MAILBOX_MARKER}%"),  # type: ignore[union-attr]
                )
                .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
                .limit(1)
            )
            last_notify = last_notify_result.first()
            if (
                last_notify is not None
                and last_notify.created_at is not None
                and ensure_aware(last_notify.created_at) >= last_activity
            ):
                continue  # same silent episode, already reported

            lead_result = await session.exec(
                select(Agent).where(
                    Agent.board_id == board_id,
                    Agent.is_board_lead == True,  # noqa: E712
                )
            )
            lead = lead_result.first()
            if lead is None:
                logger.debug(
                    "Silent mailbox for agent '%s' has no Board Lead — skip",
                    agent.name,
                )
                continue

            minutes_silent = int(silent_for.total_seconds() / 60)
            anchor = min(
                active_inbox,
                key=lambda t: ensure_aware(t.created_at) if t.created_at else now,
            )

            msg = (
                f"{_SILENT_MAILBOX_MARKER}: {agent.name} steht seit {minutes_silent}min "
                f"mit {len(active_inbox)} Karte(n) in `inbox` und keiner in "
                f"`in_progress`.\n\n"
                f"**Board-Lead {lead.name}:** bitte pruefen. "
                f"Der Waechter aendert den Status NICHT.\n\n"
                f"Agent: {agent.name}\n"
                f"Karten in inbox: {len(active_inbox)}\n"
                f"Letzte echte Aktivitaet: vor {minutes_silent}min\n"
                f"Wenn du nicht reagierst, greift die bestehende Operator-Eskalation."
            )
            session.add(TaskComment(
                task_id=anchor.id,
                author_type="system",
                content=msg,
                comment_type="watchdog_notify",
            ))
            await session.commit()

            try:
                await emit_event(
                    session,
                    "task.silent_mailbox",
                    f"Stille Schlange: {agent.name} — {len(active_inbox)} inbox, "
                    f"0 in_progress ({minutes_silent}min) -> Lead {lead.name}",
                    board_id=board_id,
                    task_id=anchor.id,
                    agent_id=agent.id,
                    severity="warning",
                    detail={
                        "agent_name": agent.name,
                        "inbox_count": len(active_inbox),
                        "minutes_silent": minutes_silent,
                        "lead_id": str(lead.id),
                        "source": "silent_mailbox_watchdog",
                    },
                )
            except Exception as e:  # noqa: BLE001 — notify already persisted
                logger.debug("silent_mailbox event emit failed: %s", e)

            logger.info(
                "Silent mailbox reported to lead %s: agent=%s inbox=%d (%dmin)",
                lead.name, agent.name, len(active_inbox), minutes_silent,
            )

    async def _silent_mailbox_last_activity_at(
        self,
        session: AsyncSession,
        agent: Agent,
        board_id: "uuid.UUID",
        inbox_tasks: list[Task],
    ) -> datetime:
        """Latest real activity for this agent's mailbox (not heartbeats).

        Deliberately mirrors ``_silent_card_last_activity_at``'s exclusion
        of heartbeats: ``last_seen_at`` (wrapper alive) is NOT counted —
        the wrapper-alive/mailbox-dead split is exactly the incident this
        rule exists for.

        Counts:
        - the agent's most recent non-system comment on ANY of their cards
          on this board (not just the current inbox ones — a comment left
          on a just-finished card is still evidence the agent was just
          active)
        - the agent's most recent ``completed_at`` across ALL their cards
          on this board (finishing a card resets the clock even though the
          next one still sits, untouched, in inbox)
        - ``agent.last_task_activity_at`` (a turn happened, anywhere)
        - the oldest CURRENT inbox card's ``created_at`` as a floor — that
          specific card proves the queue has been non-empty at least that
          long, even with no other signal
        """
        comment_result = await session.exec(
            select(TaskComment)
            .join(Task, Task.id == TaskComment.task_id)  # type: ignore[arg-type]
            .where(
                Task.assigned_agent_id == agent.id,
                Task.board_id == board_id,
                TaskComment.author_type != "system",
                # A chat reply proves the chat, not the mailbox (round-3 r1 S3).
                activity_comment_filter(),
            )
            .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
            .limit(1)
        )
        last_comment = comment_result.first()

        last_completed = (await session.exec(
            select(Task.completed_at)
            .where(
                Task.assigned_agent_id == agent.id,
                Task.board_id == board_id,
                Task.completed_at.isnot(None),  # type: ignore[union-attr]
            )
            .order_by(Task.completed_at.desc())  # type: ignore[union-attr]
            .limit(1)
        )).first()

        oldest_inbox_created = min(
            (ensure_aware(t.created_at) for t in inbox_tasks if t.created_at is not None),
            default=None,
        )

        return _dt_max(
            agent.last_task_activity_at,
            last_comment.created_at if last_comment else None,
            last_completed,
            oldest_inbox_created,
        ) or utcnow()


    async def _lead_reacted_after(
        self,
        session: AsyncSession,
        task: Task,
        lead: Agent,
        since: datetime,
    ) -> bool:
        """Explicit definition of "the Lead reacted" (task card, 2026-09-12).

        Reaction means, AFTER ``since`` (the stage-1 message):
        - the Board Lead posted ANY comment on the card himself (his chat
          session's ``chat_reply`` excluded — answering the operator in the
          chat is not acting on the card), or
        - the card's status changed with the Board Lead as the author
          (``mc review``/``mc done``/PATCH — every real status change is a
          TaskEvent row).
        System comments, watchdog messages and other agents' activity do
        NOT count — they are exactly the noise the Lead is not reading.
        """
        lead_comment = (await session.exec(
            select(TaskComment)
            .where(
                TaskComment.task_id == task.id,
                TaskComment.author_agent_id == lead.id,
                TaskComment.author_type == "agent",
                # The Lead's chat answering the operator is not the Lead
                # acting on the card (round-5 r1 N5): escalate anyway.
                activity_comment_filter(),
                TaskComment.created_at > since,  # type: ignore[union-attr]
            )
            .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
            .limit(1)
        )).first()
        if lead_comment is not None:
            return True

        status_event = (await session.exec(
            select(TaskEvent)
            .where(
                TaskEvent.task_id == task.id,
                TaskEvent.agent_id == lead.id,
                TaskEvent.created_at > since,  # type: ignore[union-attr]
            )
            .order_by(TaskEvent.created_at.desc())  # type: ignore[union-attr]
            .limit(1)
        )).first()
        return status_event is not None

    async def _check_lead_notify_escalations(self, session: AsyncSession) -> None:
        """Second stage: an unanswered lead message goes to the operator.

        Stage 1 (silent-card watchdog, blocker lead-triage FYI) posts
        ``watchdog_notify``/``blocker_lead_notify`` addressed to the Board
        Lead. If the Lead does not react within
        LEAD_NOTIFY_OPERATOR_ESCALATION_MINUTES, the operator is told —
        via a pending ``lead_escalation`` Approval + a push through the
        existing approval fan-out (Telegram/Slack).

        Exactly once per silent phase, deduped in the DB: the last
        stage-1 message is compared against the last
        ``lead_escalated_notify`` system comment. No new task status, no
        schema change, no repeated reminders — a second stage-1 message
        (new silent phase) legitimately opens a new escalation window.
        """
        from app.models.approval import Approval
        from app.models.board import Board

        result = await session.exec(
            select(TaskComment)
            .join(Task, Task.id == TaskComment.task_id)
            .join(Board, Board.id == Task.board_id)
            .where(
                TaskComment.author_type == "system",
                TaskComment.comment_type.in_(LEAD_NOTIFY_COMMENT_TYPES),  # type: ignore[union-attr]
                Board.is_archived == False,  # noqa: E712
            )
            .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
        )
        stage1_messages = result.all()
        if not stage1_messages:
            return

        now = utcnow()
        seen_tasks: set[uuid.UUID] = set()

        for stage1 in stage1_messages:
            if stage1.task_id in seen_tasks:
                continue  # newest stage-1 message per task wins
            seen_tasks.add(stage1.task_id)

            task = await session.get(Task, stage1.task_id)
            if task is None or task.status in ("done", "failed", "aborted"):
                continue

            # Same deliberate-silence conditions as _check_silent_cards:
            # a card the stage-1 watchdog deliberately stays quiet on must
            # not wake the operator 30 minutes later through the LOUDER
            # channel (review feedback B1, PR #525).
            if task.review_decision == "hold":
                continue  # Lead parked this card on purpose
            if task.run_control in ("stopped", "manual_hold"):
                continue  # operator/lead-controlled hold

            if stage1.created_at is None:
                continue
            stage1_at = ensure_aware(stage1.created_at)

            waiting_for = now - stage1_at
            if waiting_for < timedelta(minutes=LEAD_NOTIFY_OPERATOR_ESCALATION_MINUTES):
                continue

            lead = None
            if task.board_id:
                lead_result = await session.exec(
                    select(Agent).where(
                        Agent.board_id == task.board_id,
                        Agent.is_board_lead == True,  # noqa: E712
                    )
                )
                lead = lead_result.first()
            if lead is None:
                continue

            if await self._lead_reacted_after(session, task, lead, stage1_at):
                continue

            # Paused assigned agent: stage 1 stays silent on purpose (#518).
            if task.assigned_agent_id:
                assigned_agent = await session.get(Agent, task.assigned_agent_id)
                if (
                    assigned_agent is not None
                    and getattr(assigned_agent, "operational_mode", "active") == "paused"
                ):
                    continue

            # Operator already has a live decision ticket on this card —
            # a second, parallel channel would be noise, not escalation.
            # Notice-only escalations (Lauf 4) leave no Approval row — check
            # the notice marker too (Pruefbericht B1).
            pending_approval = (await session.exec(
                select(Approval).where(
                    Approval.task_id == task.id,
                    Approval.status == "pending",
                )
            )).first()
            if pending_approval is not None or await notice_active(task.id):
                continue

            # Exactly-once: only escalate if no escalation marker exists
            # AFTER the newest stage-1 message of this silent phase.
            last_escalation = (await session.exec(
                select(TaskComment)
                .where(
                    TaskComment.task_id == task.id,
                    TaskComment.comment_type == "lead_escalated_notify",
                )
                .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
                .limit(1)
            )).first()
            if (
                last_escalation is not None
                and last_escalation.created_at is not None
                and ensure_aware(last_escalation.created_at) >= stage1_at
            ):
                continue

            minutes_waiting = int(waiting_for.total_seconds() / 60)
            assigned_name = "unassigned"
            if task.assigned_agent_id:
                assigned = await session.get(Agent, task.assigned_agent_id)
                if assigned is not None:
                    assigned_name = assigned.name

            msg = (
                f"ESCALATION STAGE 2: \"{task.title}\" — board lead {lead.name} "
                f"has not reacted to the lead notice for {minutes_waiting}min.\n\n"
                f"**Operator:** the lead was told about this card {minutes_waiting}min "
                f"ago and has neither commented nor changed the status. "
                f"Please check it yourself.\n\n"
                f"Task ID: {task.id}\n"
                f"Status: {task.status}\n"
                f"Agent: {assigned_name}\n"
                f"Lead notice from: {stage1_at.isoformat()}"
            )
            from app.config import settings

            # Marker and effect commit TOGETHER (review feedback B2, PR #525)
            # — true for the else (Approval) branch below: marker + Approval
            # are added to the SAME session and committed in one
            # transaction, so an approval-write failure can't leave a marker
            # with no escalation behind it.
            #
            # The if (notice-only) branch does NOT have that guarantee: the
            # marker commits first, then raise_notice() runs separately —
            # if its emit_event() call raises (not caught inside
            # raise_notice, unlike the redis-marker and send_report steps),
            # the marker exists but the escalation never reached the
            # operator, and exactly-once dedup then suppresses a retry
            # (Pruefbericht Punkt 8, documented not fixed this round).
            if settings.notice_only_escalations_enabled:
                session.add(TaskComment(
                    task_id=task.id,
                    author_type="system",
                    content=msg,
                    comment_type="lead_escalated_notify",
                ))
                await session.commit()

                await raise_notice(
                    session,
                    action_type="lead_escalation",
                    task=task,
                    title=(
                        f"Escalation stage 2: '{task.title}' - lead {lead.name} "
                        f"is not responding"
                    ),
                    body=(
                        f"Lead {lead.name} has not reacted to the "
                        f"lead notice on \"{task.title}\" for {minutes_waiting}min"
                    ),
                    agent_id=lead.id,
                    i18n=("notice_lead_escalation", {"task": task.title, "lead": lead.name}),
                    body_i18n=(
                        "approval_lead_escalation",
                        {"lead": lead.name, "task": task.title, "minutes": minutes_waiting},
                    ),
                )
            else:
                approval = Approval(
                    board_id=task.board_id,
                    task_id=task.id,
                    agent_id=task.assigned_agent_id,
                    action_type="lead_escalation",
                    description=(
                        f"Lead {lead.name} has not reacted to the "
                        f"lead notice on \"{task.title}\" for {minutes_waiting}min"
                    ),
                    payload={
                        "stage1_comment_type": stage1.comment_type,
                        "stage1_at": stage1_at.isoformat(),
                        "minutes_waiting": minutes_waiting,
                        "lead_id": str(lead.id),
                        "task_status": task.status,
                        "i18n": i18n_payload(
                            "approval_lead_escalation",
                            {"lead": lead.name, "task": task.title, "minutes": minutes_waiting},
                        ),
                    },
                    status="pending",
                    expires_at=now + timedelta(hours=24),
                )
                session.add(approval)
                session.add(TaskComment(
                    task_id=task.id,
                    author_type="system",
                    content=msg,
                    comment_type="lead_escalated_notify",
                ))
                await session.commit()

                try:
                    from app.services import operator_approvals
                    await operator_approvals.send_approval(
                        approval.id, assigned_name, task.title,
                        f"Lead-Meldung ohne Reaktion seit {minutes_waiting}min "
                        f"(Lead: {lead.name}).",
                    )
                except Exception as e:  # noqa: BLE001 — approval + marker are persisted,
                    # the operator sees it in the approval inbox even without a push
                    logger.warning(
                        "Lead-escalation operator push failed for '%s': %s",
                        task.title, e,
                    )

            try:
                await emit_event(
                    session,
                    "task.lead_notify_escalated",
                    f"Stufe 2: Lead {lead.name} reagierte nicht ({minutes_waiting}min) "
                    f"auf '{task.title}' → Operator",
                    board_id=task.board_id,
                    task_id=task.id,
                    agent_id=lead.id,
                    severity="warning",
                    detail={
                        "stage1_comment_type": stage1.comment_type,
                        "minutes_waiting": minutes_waiting,
                        "lead_id": str(lead.id),
                        "source": "lead_notify_escalation",
                    },
                )
            except Exception as e:  # noqa: BLE001 — escalation is persisted
                logger.debug("lead_notify_escalated event emit failed: %s", e)

            logger.info(
                "Lead notify escalated to operator: '%s' (lead %s, %dmin no reaction)",
                (task.title or "")[:60], lead.name, minutes_waiting,
            )

    async def _check_silent_card_retractions(self, session: AsyncSession) -> None:
        """Retract stage-1/stage-2 silent-card alerts once the card moves again.

        A watchdog without a retract path degrades into noise: two
        ``lead_escalation`` approvals from last night (18:49, 01:36) are
        still sitting in the operator's pending list hours after the cards
        they were about resumed. Nobody closes them, so Mark has to open
        each one by hand and work out whether it still applies.

        "Moves again" is deliberately NOT a status change — a status flip
        can come from a watchdog, a reassign, or a human, none of which
        prove a turn ran. Instead this reuses
        :meth:`_silent_card_last_activity_at`, the exact same evidence
        (a non-system comment, an agent turn recorded on THIS card, ack/
        start, or a child completing) that :meth:`_check_silent_cards`
        already uses to decide a card is silent. Symmetric definition:
        whatever proves the card is quiet also proves it woke up.

        Retraction is always visible: a ``watchdog_retract`` TaskComment on
        the card naming the resolved alert and the activity timestamp that
        closed it, plus — if a stage-2 ``lead_escalation`` Approval is
        still pending — the Approval is superseded (never approved/
        rejected: that stays the operator's own decision, same convention
        as :mod:`app.services.approval_cleanup`) and the same channel that
        pushed the escalation (Telegram/Slack) is told via
        ``operator_approvals.update_resolved`` so it does not just vanish
        from the pending list. Never touches ``task.status``.
        """
        from app.models.approval import Approval

        result = await session.exec(
            select(TaskComment)
            .where(TaskComment.comment_type.in_(SILENT_CARD_ALERT_COMMENT_TYPES))  # type: ignore[union-attr]
            .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
        )
        alerts = result.all()
        if not alerts:
            return

        latest_alert_by_task: dict[uuid.UUID, TaskComment] = {}
        for comment in alerts:
            if comment.task_id is None or comment.task_id in latest_alert_by_task:
                continue  # first hit per task, in DESC order, is the newest alert
            latest_alert_by_task[comment.task_id] = comment

        for task_id, alert in latest_alert_by_task.items():
            if alert.created_at is None:
                continue
            alert_at = ensure_aware(alert.created_at)

            task = await session.get(Task, task_id)
            if task is None:
                continue

            last_retract = (await session.exec(
                select(TaskComment)
                .where(
                    TaskComment.task_id == task_id,
                    TaskComment.comment_type == "watchdog_retract",
                )
                .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
                .limit(1)
            )).first()
            if (
                last_retract is not None
                and last_retract.created_at is not None
                and ensure_aware(last_retract.created_at) >= alert_at
            ):
                continue  # this alert phase is already retracted

            agent = None
            if task.assigned_agent_id:
                agent = await session.get(Agent, task.assigned_agent_id)
            children = list((await session.exec(
                select(Task).where(Task.parent_task_id == task.id)
            )).all())

            last_activity = await self._silent_card_last_activity_at(
                session, task, agent, children,
            )
            if last_activity is None:
                continue
            last_activity = ensure_aware(last_activity)
            if last_activity <= alert_at:
                continue  # still silent — nothing moved after the alert

            resolver_note = (
                f"Card is moving again: real activity since "
                f"{last_activity.isoformat()} (alert from {alert_at.isoformat()})."
            )
            session.add(TaskComment(
                task_id=task.id,
                author_type="system",
                content=(
                    f"ALARM ZURUECKGEZOGEN: \"{task.title}\" — {resolver_note}\n\n"
                    f"Task-ID: {task.id}"
                ),
                comment_type="watchdog_retract",
            ))

            pending_escalation = (await session.exec(
                select(Approval).where(
                    Approval.task_id == task.id,
                    Approval.status == "pending",
                    Approval.action_type == "lead_escalation",
                )
            )).first()
            if pending_escalation is not None:
                pending_escalation.status = "superseded"
                pending_escalation.resolved_at = utcnow()
                pending_escalation.resolver_note = resolver_note
                session.add(pending_escalation)

            await session.commit()

            try:
                await emit_event(
                    session,
                    "task.silent_card_retracted",
                    f"Alarm zurueckgezogen: '{task.title}' bewegt sich seit "
                    f"{last_activity.isoformat()} wieder",
                    board_id=task.board_id,
                    task_id=task.id,
                    severity="info",
                    detail={
                        "alert_at": alert_at.isoformat(),
                        "last_activity_at": last_activity.isoformat(),
                        "approval_closed": pending_escalation is not None,
                        "source": "silent_card_retraction",
                    },
                )
            except Exception as e:  # noqa: BLE001 — retract comment already persisted
                logger.debug("silent_card_retracted event emit failed: %s", e)

            if pending_escalation is not None:
                try:
                    from app.services import operator_approvals
                    await operator_approvals.update_resolved(
                        pending_escalation.id, "superseded", resolver_note,
                    )
                except Exception as e:  # noqa: BLE001 — Approval is persisted either way
                    logger.warning(
                        "Retract operator push failed for '%s': %s",
                        task.title, e,
                    )
            elif await notice_active(task.id):
                # Notice-only path (Lauf 4, Pruefbericht B2): no Approval row
                # to supersede, so the ESKALATION notice would otherwise
                # never get its all-clear. lead_escalation is the only
                # notice type this watchdog covers a stage-2 for.
                await retract_notice(
                    session,
                    action_type="lead_escalation",
                    task=task,
                    title=f"All clear: '{task.title}' is moving again",
                    body=resolver_note,
                )

            logger.info(
                "Silent-card alert retracted for '%s' (active since %s)",
                (task.title or "")[:60], last_activity.isoformat(),
            )

    async def _check_undispatched_tasks(self, session: AsyncSession) -> None:
        """Find tasks that are assigned but were never dispatched, and re-dispatch them.

        IMPORTANT: Respects the dispatch_phase gate — tasks in "planning" are
        NOT dispatched here, only via the promote orchestrator or manual promote.

        Phase 29: Gateway branch removed. CLI-bridge path remains; other runtimes
        (host) are handled via dispatch.auto_dispatch_task (see TODO below).
        """
        from app.services.dispatch import _build_dispatch_message
        from app.services.operations import get_system_mode, system_mode_refusal

        # System mode, read once per pass. core.py runs this watcher only
        # when the system is not HALTED and no MC update drains it; DRAINING
        # still reaches here. The cli-bridge branch below never asks
        # check_dispatch_allowed, so the rule is asked here for every branch.
        system_mode = await get_system_mode()

        # Grace: don't touch tasks created/promoted in the last 5s.
        # Prevents a race with auto_dispatch_task (background task after promote).
        grace_cutoff = utcnow() - timedelta(seconds=5)
        result = await session.exec(
            select(Task).where(
                Task.assigned_agent_id.isnot(None),  # type: ignore[arg-type]
                Task.dispatched_at.is_(None),  # type: ignore[arg-type]
                Task.status.in_(["inbox", "in_progress"]),  # type: ignore[arg-type]
                Task.updated_at < grace_cutoff,  # type: ignore[operator]
                # Planning gate: do NOT dispatch tasks in the planning phase here
                or_(
                    Task.dispatch_phase.is_(None),  # type: ignore[union-attr]
                    Task.dispatch_phase == "ready",
                ),
            )
        )
        tasks = result.all()
        if not tasks:
            return

        dispatched_agents: set[uuid.UUID] = set()

        for task in tasks:
            if not task.assigned_agent_id:
                continue

            if task.assigned_agent_id in dispatched_agents:
                continue

            # rule: R-system-mode-holds-poll - the watcher leaves a card the system holds untouched
            # A card the system mode holds stays untouched: no workspace
            # preparation, no dispatched_at for the ACK ladder to count, no
            # "Nachdispatcht" note for auto_dispatch_task to refuse anyway.
            # The first pass after the hold picks it up.
            if system_mode_refusal(system_mode, task):
                continue

            agent = await session.get(Agent, task.assigned_agent_id)
            if not agent:
                continue
            # rule: R-paused-holds-poll - no preparation for a paused agent's card
            # The poll holds it (ADR-089 Nachtrag 2026-11-13); preparing it
            # now would show the agent as running. The first pass after the
            # operator sets the agent active picks it up.
            if (agent.operational_mode or "active") == "paused":
                continue

            agent_runtime = getattr(agent, "agent_runtime", "openclaw")

            # CLI-bridge agents: own dispatch path via bridge
            if agent_runtime in ("free-code-bridge", "cli-bridge"):
                # Busy check analogous to auto_dispatch_task: cli-bridge/host have
                # no isolated sessions — if the agent already has a task dispatched
                # or in_progress, DO NOT overwrite. Otherwise /clear → context loss.
                # (Bug 8 from 2026-04-22: undispatched recovery bypassed the push-dispatch
                # busy check and delivered task B even though task A wasn't acked yet.)
                existing_busy = await session.exec(
                    select(Task).where(
                        Task.assigned_agent_id == agent.id,
                        Task.id != task.id,
                        or_(
                            Task.status == "in_progress",
                            (Task.status == "inbox") & (Task.dispatched_at.isnot(None)),  # type: ignore[union-attr,arg-type]
                        ),
                    )
                )
                if existing_busy.first():
                    logger.info(
                        "Undispatched recovery skipped (CLI bridge busy): '%s' -> %s",
                        task.title, agent.name,
                    )
                    dispatched_agents.add(agent.id)  # Once per agent per tick
                    continue

                # Readiness gate (ADR-078): this path is the second way
                # to the agent and has not seen the gate at all so far. Without
                # these lines the task that auto_dispatch_task has just
                # deliberately held back would be delivered here anyway 30 s later
                # — into a model that is still loading.
                from app.services.dispatch_delivery import _check_runtime_readiness
                if not await _check_runtime_readiness(
                    task, agent, session, task.board_id, str(agent.id),
                ):
                    dispatched_agents.add(agent.id)
                    continue

                # W0.1: one heal per card per round.
                redis = await get_redis()
                if not await try_claim_heal(redis, str(task.id)):
                    logger.info(
                        "Undispatched recovery (CLI bridge) skipped for '%s' — "
                        "another watchdog healed this task this round",
                        task.title,
                    )
                    continue

                try:
                    message = await _build_dispatch_message(task, agent, session)
                    from app.services.cli_bridge_runner import dispatch_to_cli_bridge
                    started = await dispatch_to_cli_bridge(agent, task, message, session)
                    if started:
                        task.dispatched_at = utcnow()
                        task.updated_at = utcnow()
                        agent.run_state = "running"
                        session.add(task)
                        session.add(agent)
                        await session.commit()
                        dispatched_agents.add(agent.id)
                        logger.info("Undispatched recovery (CLI bridge): '%s' -> %s", task.title, agent.name)
                except Exception as e:
                    logger.warning("Undispatched recovery failed (CLI bridge) '%s': %s", task.title, e)
                continue

            # Phase 29: host/manual/claude-code etc. — delegate to auto_dispatch_task
            # (runtime-aware path). Gateway branch (chat-send / chat-send-isolated /
            # spawn-session-key) was removed. Tests exist in dispatch suite.
            busy_result = await session.exec(
                select(Task).where(
                    Task.assigned_agent_id == agent.id,
                    Task.id != task.id,
                    or_(
                        Task.status == "in_progress",
                        and_(Task.status == "inbox", Task.dispatched_at.isnot(None)),  # type: ignore[arg-type]
                    ),
                )
            )
            if busy_result.first():
                continue

            # W0.1: one heal per card per round.
            _redis = await get_redis()
            if not await try_claim_heal(_redis, str(task.id)):
                logger.info(
                    "Undispatched recovery skipped for '%s' — another "
                    "watchdog healed this task this round",
                    task.title,
                )
                continue

            try:
                from app.services.dispatch import auto_dispatch_task
                import asyncio as _asyncio
                _asyncio.create_task(auto_dispatch_task(task.id, task.board_id))
                dispatched_agents.add(agent.id)
                logger.info(
                    "Undispatched recovery (%s): '%s' -> %s via auto_dispatch_task",
                    agent_runtime, task.title, agent.name,
                )
                await emit_event(
                    session, "task.undispatched_recovery",
                    f"Nachdispatcht: '{task.title}' -> {agent.name} (war {task.status} ohne dispatch)",
                    board_id=task.board_id, task_id=task.id, agent_id=agent.id,
                )
            except Exception as e:
                logger.warning("Undispatched recovery failed for '%s' -> %s: %s", task.title, agent.name, e)

    # Phase 29: _check_spawn_timeouts removed — operated on task.spawn-session-key
    # (gateway-only) and sessions-list (Gateway API). CLI-bridge agents have no
    # spawn-session-key concept. TODO Phase 31: cli-bridge task-queue timeouts.

    async def _recover_orphaned_tasks(self, session: AsyncSession) -> int:
        """Reset tasks stuck in 'in_progress' without an agent heartbeat back to 'inbox'.

        Conditions:
        - Task.status == "in_progress"
        - Task.updated_at > 30 minutes ago
        - Assigned agent hasn't sent a heartbeat in the last 30 minutes

        Returns the number of reset tasks.
        """
        from app.utils import ensure_aware

        cutoff = utcnow() - timedelta(minutes=30)

        result = await session.exec(
            select(Task).where(
                Task.status == "in_progress",
                Task.updated_at < cutoff,  # type: ignore[operator]
                Task.assigned_agent_id.isnot(None),  # type: ignore[arg-type]
            )
        )
        stuck_tasks = result.all()

        if not stuck_tasks:
            return 0

        recovered = 0
        now = utcnow()

        for task in stuck_tasks:
            if not task.assigned_agent_id:
                continue

            agent = await session.get(Agent, task.assigned_agent_id)
            if agent and agent.last_seen_at:
                last_seen = ensure_aware(agent.last_seen_at)
                # Agent sent a heartbeat in the last 30 minutes → skip
                if (now - last_seen).total_seconds() < 1800:
                    continue

            redis = await get_redis()
            if not await try_claim_heal(redis, str(task.id)):
                logger.info(
                    "Orphan recovery skipped for '%s' — another watchdog "
                    "healed this task this round (mc:heal claim held)",
                    task.title,
                )
                continue

            # Reset task back to inbox
            try:
                task, old_status = await lock_and_set(session, task.id, "inbox", actor="watchdog")
            except HTTPException as e:
                if e.status_code == 409:
                    # Lost race (status changed between the SELECT above and
                    # lock_and_set's re-read) — skip this task, next tick
                    # retries. Must not abort the batch commit for the other
                    # already-processed / still-to-process stuck_tasks.
                    logger.info(
                        "Orphan-recovery transition lost the race for '%s' — "
                        "skipping, next tick retries",
                        task.title[:40] if task.title else task.id,
                    )
                    continue
                raise
            task.updated_at = now
            session.add(task)
            recovered += 1

            # Log task event
            try:
                from app.services.task_lifecycle import record_task_event
                await record_task_event(
                    session, task.id, old_status, "inbox",
                    changed_by="watchdog", reason="orphan_recovery",
                )
            except Exception as e:
                logger.debug("record_task_event failed for orphan recovery: %s", e)

            await emit_event(
                session, "task.orphan_recovered",
                f"Orphan-Recovery: '{task.title}' → inbox (Agent inaktiv)",
                board_id=task.board_id, task_id=task.id, agent_id=task.assigned_agent_id,
                severity="warning",
            )
            logger.info(
                "Orphan recovery: '%s' reset to inbox (agent=%s, stuck=%dmin)",
                task.title,
                agent.name if agent else "unknown",
                int((now - ensure_aware(task.updated_at)).total_seconds() / 60) if task.updated_at else 0,
            )

        if recovered > 0:
            await session.commit()

        return recovered
