"""Loop runner — meta-controller for result-driven task loops (ADR-051, L1).

The runner executes NOTHING itself. Per round it creates a normal
parent task (board-lead-first via create_task_internal, no assigned_agent_id)
and watches its outcome. Then it decides:

    round terminal → evaluate (LoopRound.outcome + report)
      → circuit breaker (N failed rounds in a row → paused + loop_gate approval)
      → stop conditions (max_rounds, max_duration, backlog_empty for project)
      → human gate (human_every_n_rounds → waiting_gate + loop_gate approval)
      → otherwise: start the next round.

Guardrails (workspace practice): every round runs through the full gates of
the task pipeline (review requirement, watchdog, approvals); the runner starts
no new round while the last one is not terminal; 1 active loop per board.
"""

import asyncio
import logging
from datetime import timedelta

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.models.approval import Approval
from app.models.loop import ACTIVE_LOOP_STATUSES, Loop, LoopRound, TERMINAL_LOOP_STATUSES
from app.models.tag import Tag, TagAssignment
from app.models.task import Task, TaskComment
from app.redis_client import get_redis
from app.services.activity import emit_event, i18n_payload
from app.utils import utcnow

logger = logging.getLogger("mc.loop_runner")

# "aborted" is terminal: otherwise the loop hangs forever on an
# aborted round (stop conditions are only checked at round boundaries).
TERMINAL_TASK_STATUSES = ("done", "failed", "aborted")
REPORT_HISTORY_ROUNDS = 3  # how many round reports go into the next brief
TAG_BACKLOG_LIMIT = 20  # how many open tag tasks at most go into the brief

LOCK_KEY = "mc:loop_runner:cycle_lock"


class LoopAlreadyActiveError(Exception):
    """Another active loop is already running on the board (1 per board, ADR-051)."""

    def __init__(self, other_loop_name: str) -> None:
        self.other_loop_name = other_loop_name
        super().__init__(
            f"Loop '{other_loop_name}' is already running on this board — "
            "only 1 active loop per board"
        )


async def active_loop_on_board(
    session: AsyncSession, board_id, exclude=None,
) -> Loop | None:
    query = select(Loop).where(
        Loop.board_id == board_id,
        Loop.status.in_(ACTIVE_LOOP_STATUSES),  # type: ignore[attr-defined]
    )
    if exclude:
        query = query.where(Loop.id != exclude)
    return (await session.exec(query)).first()


async def supersede_pending_gates(session: AsyncSession, loop_id) -> None:
    """An operator action (UI or scheduler trigger) supersedes open loop_gate approvals."""
    pending = (await session.exec(
        select(Approval).where(
            Approval.action_type == "loop_gate",
            Approval.status == "pending",
        )
    )).all()
    for a in pending:
        if (a.payload or {}).get("loop_id") == str(loop_id):
            a.status = "superseded"
            a.resolved_at = utcnow()
            session.add(a)


# Stage 2 "clean up" (ADR-102 §3): loops are frozen — page counter
# 28.09.–19.11.: 4 views, 0 in the last 14 days; last loop round 07.07.
# The switch lives HERE, in the shared service, so every caller obeys it:
# the HTTP router (create/start/edit/delete → 410), the scheduler's
# `start_loop` job (→ job error) and a loop_gate approval (→ loop stays
# paused). Existing loops stay readable; a running one keeps running until
# it is paused or stopped. While frozen, pause is final (start is refused).
# Way back: set this to False (and take /loops out of FROZEN_ITEMS in
# frontend-v2/src/lib/nav.ts).
FROZEN = True
FROZEN_DETAIL = {
    "code": "frozen",
    "message": "Loops are frozen: existing loops stay readable, "
    "but loops can no longer be created, started, edited or deleted.",
}


class LoopsFrozenError(ValueError):
    """A loop start was refused because loops are frozen (see FROZEN)."""

    def __init__(self) -> None:
        super().__init__(FROZEN_DETAIL["message"])


async def start_loop(session: AsyncSession, loop: Loop) -> Loop:
    """Start a loop (draft/paused/waiting_gate → running).

    Shared path for the router endpoint (operator UI) AND the
    scheduler trigger `start_loop` action (ADR-051 L2) — both should have
    exactly the same behavior instead of maintaining a second implementation.
    Raises ValueError for an invalid status, LoopAlreadyActiveError on a
    board conflict — the caller translates that into HTTPException or
    a job error.
    """
    if FROZEN:
        raise LoopsFrozenError()
    if loop.status not in ("draft", "paused", "waiting_gate"):
        raise ValueError(f"Loop cannot be started from status '{loop.status}'")

    other = await active_loop_on_board(session, loop.board_id, exclude=loop.id)
    if other:
        raise LoopAlreadyActiveError(other.name)

    loop.status = "running"
    if loop.started_at is None:
        loop.started_at = utcnow()
    loop.consecutive_failed_rounds = 0
    loop.updated_at = utcnow()
    await supersede_pending_gates(session, loop.id)
    session.add(loop)
    await session.commit()
    await session.refresh(loop)
    await emit_event(
        session, "loop.started",
        f"Loop '{loop.name}' started ({loop.rounds_completed}/{loop.max_rounds} rounds)",
        board_id=loop.board_id, detail={"loop_id": str(loop.id)},
    )
    return loop


def _short(text: str | None, limit: int = 500) -> str:
    if not text:
        return ""
    text = text.strip()
    return text if len(text) <= limit else text[: limit - 1] + "…"


class LoopRunnerService:
    """Singleton following the watchdog pattern: interval tick with per-cycle Redis lock."""

    def __init__(self, interval: int = 30) -> None:
        self.interval = interval
        self._running = False
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("Loop runner started (interval %ss)", self.interval)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("Loop runner stopped")

    async def _run_loop(self) -> None:
        await asyncio.sleep(15)  # boot grace, let DB/Redis come up
        while self._running:
            try:
                redis = await get_redis()
                got_lock = await redis.set(
                    LOCK_KEY, "1", nx=True, ex=self.interval * 3
                )
                if got_lock:
                    async with AsyncSession(engine, expire_on_commit=False) as session:
                        await self.tick(session)
                    await redis.delete(LOCK_KEY)
            except Exception:  # noqa: BLE001 — an error must never kill the runner
                logger.exception("Loop runner tick failed")
            await asyncio.sleep(self.interval)

    # ── Core tick (callable separately for tests) ───────────────────────

    async def tick(self, session: AsyncSession) -> None:
        result = await session.exec(select(Loop).where(Loop.status == "running"))
        for loop in list(result.all()):
            try:
                await self._advance(session, loop)
            except Exception:  # noqa: BLE001
                logger.exception("Loop %s: advance failed", loop.id)
                # Keep the session clean — otherwise all following loops
                # of this tick fail on the aborted transaction (review M2).
                try:
                    await session.rollback()
                except Exception:  # noqa: BLE001
                    pass

    async def _advance(self, session: AsyncSession, loop: Loop) -> None:
        if loop.current_task_id is None:
            # Freshly started or after gate/resume: next round is due.
            # MC update drain (ADR-094 decision 7): no new round while an
            # update runs — the loop stays "running" and its next round
            # starts on the first tick after the drain is gone.
            from app.services import update_drain
            if (await update_drain.current(session)).active:
                logger.info("Loop %s: next round waits for the MC update to end", loop.id)
                return
            await self._start_round(session, loop)
            return

        task = await session.get(Task, loop.current_task_id)
        if task is None:
            # Round task was deleted → count as a failed round.
            await self._complete_round(session, loop, outcome="failed",
                                       note="Round task was deleted")
            return
        if task.status not in TERMINAL_TASK_STATUSES:
            return  # Round is running — the full gates of the task pipeline apply.

        await self._complete_round(session, loop, outcome=task.status, task=task)

    # ── Start round ─────────────────────────────────────────────────────

    async def _start_round(self, session: AsyncSession, loop: Loop) -> None:
        from app.services.task_create import create_task_internal

        round_no = loop.current_round_no + 1
        brief = await self._build_round_brief(session, loop, round_no)
        title = f"Loop round {round_no}/{loop.max_rounds}: {loop.name}"

        task = await create_task_internal(
            session,
            board_id=loop.board_id,
            title=title,
            description=brief,
            project_id=loop.project_id,
            is_auto_created=True,
            auto_reason=f"loop:{loop.id}:round:{round_no}",
            # NO assigned_agent_id → board-lead-first dispatch applies.
        )

        session.add(LoopRound(
            loop_id=loop.id, round_no=round_no, task_id=task.id,
            started_at=utcnow(),
        ))
        loop.current_round_no = round_no
        loop.current_task_id = task.id
        loop.updated_at = utcnow()
        session.add(loop)
        await session.commit()

        await emit_event(
            session, "loop.round_started",
            f"Loop '{loop.name}': round {round_no}/{loop.max_rounds} started",
            board_id=loop.board_id, task_id=task.id,
            detail={"loop_id": str(loop.id), "round_no": round_no},
        )

    async def _build_round_brief(
        self, session: AsyncSession, loop: Loop, round_no: int,
    ) -> str:
        parts = [
            f"# Loop: {loop.name} — Runde {round_no}/{loop.max_rounds}",
            "",
            "## Ziel des Loops",
            loop.goal.strip(),
        ]

        # Backlog source
        if loop.backlog_source == "markdown" and loop.backlog_md:
            parts += ["", "## Backlog",
                      loop.backlog_md.strip(),
                      "",
                      "Nimm das NÄCHSTE noch offene Item aus dem Backlog. "
                      "Genau EIN Item pro Runde — nicht mehrere."]
        elif loop.backlog_source == "project":
            parts += ["", "## Backlog",
                      "Das Backlog sind die offenen Tasks dieses Projekts. "
                      "Nimm den wichtigsten offenen Task als Runden-Thema "
                      "(genau EINEN)."]
        elif loop.backlog_source == "tag":
            tag_tasks = await self._open_tag_backlog(session, loop)
            if tag_tasks:
                listing = "\n".join(f"- {title} (`{tid}`)" for tid, title in tag_tasks)
                parts += ["", "## Backlog",
                          f"Offene Tasks mit Tag `{loop.backlog_tag}` auf diesem Board:",
                          listing, "",
                          "Nimm GENAU EINEN dieser Tasks als Runden-Thema."]
            else:
                parts += ["", "## Backlog",
                          f"Kein offener Task mit Tag `{loop.backlog_tag}` gefunden. "
                          "Prüfe, ob das Tag-Backlog vollständig abgearbeitet ist — "
                          "falls ja, schreibe »BACKLOG LEER« in die Abschluss-Reflexion."]
        else:  # open_ended
            parts += ["", "## Backlog",
                      "Open-ended: Finde selbst das nächste sinnvollste Item "
                      "im Sinne des Loop-Ziels (z.B. den nächsten Bug, die "
                      "nächste Verbesserung). Genau EIN Item pro Runde."]

        if loop.round_brief:
            parts += ["", "## Runden-Anweisungen", loop.round_brief.strip()]

        # Continuity: reports of the last N rounds
        reports = (await session.exec(
            select(LoopRound)
            .where(LoopRound.loop_id == loop.id, LoopRound.report != None)  # noqa: E711
            .order_by(LoopRound.round_no.desc())  # type: ignore[union-attr]
            .limit(REPORT_HISTORY_ROUNDS)
        )).all()
        if reports:
            parts += ["", f"## Reports der letzten {len(reports)} Runden"]
            for r in sorted(reports, key=lambda x: x.round_no):
                parts += [f"### Runde {r.round_no}", (r.report or "").strip()]

        parts += [
            "",
            "## Loop-Kontrakt (BINDEND)",
            "- Diese Runde ist Teil einer autonomen Schleife. Arbeite GENAU ein "
            "Backlog-Item ab — kein Scope-Creep.",
            "- Ist das Backlog vollständig abgearbeitet oder das Loop-Ziel "
            "erreicht, schreibe das EXPLIZIT in die Abschluss-Reflexion "
            "(»BACKLOG LEER« bzw. »ZIEL ERREICHT«).",
            "- Merges/destruktive Aktionen laufen über die normalen Gates.",
        ]
        return "\n".join(parts)

    # ── Evaluate round ───────────────────────────────────────────────────

    async def _complete_round(
        self, session: AsyncSession, loop: Loop, *,
        outcome: str, task: Task | None = None, note: str = "",
    ) -> None:
        round_row = (await session.exec(
            select(LoopRound).where(
                LoopRound.loop_id == loop.id,
                LoopRound.round_no == loop.current_round_no,
            )
        )).first()

        report = await self._build_round_report(session, loop, outcome, task, note)
        goal_reached = False
        reflection = None
        if task is not None:
            reflection = await self._last_reflection(session, task)
            up = (reflection or "").upper()
            goal_reached = "BACKLOG LEER" in up or "ZIEL ERREICHT" in up

        if round_row:
            round_row.outcome = outcome
            round_row.report = report
            round_row.finished_at = utcnow()
            session.add(round_row)

        loop.rounds_completed += 1
        loop.current_task_id = None
        if outcome == "done":
            loop.consecutive_failed_rounds = 0
        else:
            loop.consecutive_failed_rounds += 1
        loop.updated_at = utcnow()
        session.add(loop)
        await session.commit()

        await emit_event(
            session, "loop.round_completed",
            f"Loop '{loop.name}': round {loop.current_round_no} → {outcome}",
            board_id=loop.board_id, task_id=task.id if task else None,
            severity="info" if outcome == "done" else "warning",
            detail={"loop_id": str(loop.id), "round_no": loop.current_round_no,
                    "outcome": outcome},
        )

        if loop.operator_reports:
            await self._send_round_operator_report(
                loop, round_no=loop.current_round_no, outcome=outcome,
                reflection=reflection, note=note,
            )

        # 1) Circuit breaker: N failed rounds in a row → pause + escalation.
        if loop.consecutive_failed_rounds >= max(loop.pause_on_failed_rounds, 1):
            await self._pause_with_gate(
                session, loop,
                reason="circuit_breaker",
                description=(
                    f"Loop '{loop.name}' paused: "
                    f"{loop.consecutive_failed_rounds} failed rounds in a row"
                ),
                i18n=i18n_payload(
                    "approval_loop_circuit_breaker",
                    {"loop": loop.name, "n": loop.consecutive_failed_rounds},
                ),
            )
            return

        # 2) Stop conditions (checked at round boundaries).
        stop_reason = None
        if goal_reached and loop.stop_on_backlog_empty:
            stop_reason = "backlog_empty"
        elif loop.rounds_completed >= loop.max_rounds:
            stop_reason = "max_rounds"
        elif (
            loop.max_duration_minutes and loop.started_at
            and utcnow() - loop.started_at >= timedelta(minutes=loop.max_duration_minutes)
        ):
            stop_reason = "max_duration"
        elif loop.budget_usd is not None or loop.budget_tokens is not None:
            # L3: budget at the round boundary — sum of the task-attributed
            # usage events of all round tasks. Without attribution the
            # sum is 0 (the budget then simply never triggers, no false stop).
            used_tokens, used_usd = await self._loop_usage(session, loop)
            if loop.budget_usd is not None and used_usd >= loop.budget_usd:
                logger.info("Loop '%s': budget reached (%.2f/%.2f USD)",
                            loop.name, used_usd, loop.budget_usd)
                stop_reason = "budget_exceeded"
            elif loop.budget_tokens is not None and used_tokens >= loop.budget_tokens:
                logger.info("Loop '%s': budget reached (%d/%d tokens)",
                            loop.name, used_tokens, loop.budget_tokens)
                stop_reason = "budget_exceeded"
        if stop_reason:
            await self._finish(session, loop, reason=stop_reason)
            return

        # 3) Human gate on schedule (default 0 = never; operator's decision:
        #    gates only on problems/merges — the task pipeline gates merges).
        if (
            loop.human_every_n_rounds > 0
            and loop.rounds_completed % loop.human_every_n_rounds == 0
        ):
            await self._wait_for_gate(session, loop)
            return

        # 4) Continue: next round immediately.
        await self._start_round(session, loop)

    async def _build_round_report(
        self, session: AsyncSession, loop: Loop,
        outcome: str, task: Task | None, note: str,
    ) -> str:
        lines = [f"**Outcome:** {outcome}"]
        if note:
            lines.append(f"**Hinweis:** {note}")
        if task is not None:
            lines.append(f"**Task:** {task.title} (`{task.id}`)")
            from app.models.deliverable import TaskDeliverable
            deliverables = (await session.exec(
                select(TaskDeliverable).where(TaskDeliverable.task_id == task.id)
            )).all()
            if deliverables:
                lines.append(
                    "**Deliverables:** "
                    + "; ".join(_short(d.title, 80) for d in deliverables[:5])
                )
            reflection = await self._last_reflection(session, task)
            if reflection:
                lines.append(f"**Reflexion:** {_short(reflection)}")
        return "\n".join(lines)

    async def _last_reflection(self, session: AsyncSession, task: Task) -> str | None:
        comment = (await session.exec(
            select(TaskComment)
            .where(
                TaskComment.task_id == task.id,
                TaskComment.comment_type.in_(["reflection", "progress"]),  # type: ignore[attr-defined]
            )
            .order_by(TaskComment.created_at.desc())  # type: ignore[union-attr]
            .limit(1)
        )).first()
        return comment.content if comment else None

    async def _open_tag_backlog(
        self, session: AsyncSession, loop: Loop,
    ) -> list[tuple]:
        """Open, not-yet-dispatched board tasks with `loop.backlog_tag` (L2)."""
        if not loop.backlog_tag:
            return []
        rows = (await session.exec(
            select(Task.id, Task.title)
            .join(TagAssignment, TagAssignment.task_id == Task.id)
            .join(Tag, Tag.id == TagAssignment.tag_id)
            .where(
                Tag.slug == loop.backlog_tag,
                Task.board_id == loop.board_id,
                Task.status == "inbox",
                Task.dispatched_at.is_(None),  # type: ignore[union-attr]
            )
            .limit(TAG_BACKLOG_LIMIT)
        )).all()
        return list(rows)

    async def _send_round_operator_report(
        self, loop: Loop, *, round_no: int, outcome: str,
        reflection: str | None, note: str,
    ) -> None:
        """Compact report to the operator after every round (L2, opt-out via
        `loop.operator_reports`). Errors must never disturb the runner.

        Goes through the OperatorReports adapter (fan-out Telegram + Slack,
        PR 2 of the Slack rework) — no backend configured = the same
        silent skip as before with an unconfigured reports bot."""
        try:
            from app.services.operator_reports import report_backends, send_report
            if not report_backends():
                return
            lines = [
                f"🔁 <b>{loop.name}</b> — round {round_no}/{loop.max_rounds}: "
                f"<b>{outcome.upper()}</b>",
            ]
            excerpt = _short(reflection or note, 220)
            if excerpt:
                lines.append(excerpt)
            if loop.max_rounds:
                remaining = max(loop.max_rounds - loop.rounds_completed, 0)
                lines.append(
                    f"Remaining: {remaining} round{'s' if remaining != 1 else ''}"
                )
            await send_report("\n".join(lines))
        except Exception as e:  # noqa: BLE001
            logger.warning("Loop round report failed: %s", e)

    # ── Gates / pause / finish ──────────────────────────────────────────

    async def _create_gate_approval(
        self, session: AsyncSession, loop: Loop, *, reason: str, description: str,
        i18n: dict,
    ) -> Approval:
        approval = Approval(
            board_id=loop.board_id,
            task_id=None,
            agent_id=None,
            action_type="loop_gate",
            description=description,
            payload={
                "loop_id": str(loop.id),
                "loop_name": loop.name,
                "round_no": loop.current_round_no,
                "rounds_completed": loop.rounds_completed,
                "max_rounds": loop.max_rounds,
                "reason": reason,
                "consecutive_failed_rounds": loop.consecutive_failed_rounds,
                "i18n": i18n,
            },
            expires_at=utcnow() + timedelta(hours=24),
        )
        session.add(approval)
        await session.commit()
        await session.refresh(approval)

        try:
            from app.services import operator_approvals
            await operator_approvals.send_approval(
                approval.id, f"Loop '{loop.name}'", description,
                f"Round {loop.rounds_completed}/{loop.max_rounds} — "
                f"Approve = keep running, Reject = stay paused.",
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Loop gate Telegram failed: %s", e)
        return approval

    async def _pause_with_gate(
        self, session: AsyncSession, loop: Loop, *, reason: str, description: str,
        i18n: dict,
    ) -> None:
        loop.status = "paused"
        loop.updated_at = utcnow()
        session.add(loop)
        await session.commit()
        await self._create_gate_approval(
            session, loop, reason=reason, description=description, i18n=i18n,
        )
        await emit_event(
            session, "loop.paused", description,
            board_id=loop.board_id, severity="warning",
            detail={"loop_id": str(loop.id), "reason": reason},
        )

    async def _wait_for_gate(self, session: AsyncSession, loop: Loop) -> None:
        loop.status = "waiting_gate"
        loop.updated_at = utcnow()
        session.add(loop)
        await session.commit()
        await self._create_gate_approval(
            session, loop,
            reason="scheduled_gate",
            description=(
                f"Loop '{loop.name}': gate after round {loop.rounds_completed} — "
                "keep running?"
            ),
            i18n=i18n_payload(
                "approval_loop_scheduled_gate",
                {"loop": loop.name, "round": loop.rounds_completed},
            ),
        )
        await emit_event(
            session, "loop.gate_requested",
            f"Loop '{loop.name}' is waiting for your go (round {loop.rounds_completed})",
            board_id=loop.board_id, severity="info",
            detail={"loop_id": str(loop.id)},
        )

    async def _loop_usage(self, session, loop) -> tuple[int, float]:
        """Sum (input+output tokens, cost_usd) of the events of all round tasks.

        Cache tokens deliberately do NOT count toward budget_tokens (they would
        skew the budget by orders of magnitude); cost_usd includes them
        correctly weighted via the price calculation anyway.
        """
        from sqlalchemy import func as sa_func

        from app.models.loop import LoopRound
        from app.models.model_usage import ModelUsageEvent

        task_ids = (await session.exec(
            select(LoopRound.task_id).where(
                LoopRound.loop_id == loop.id, LoopRound.task_id != None,  # noqa: E711
            )
        )).all()
        if not task_ids:
            return 0, 0.0
        row = (await session.exec(
            select(
                sa_func.coalesce(sa_func.sum(
                    ModelUsageEvent.input_tokens + ModelUsageEvent.output_tokens), 0),
                sa_func.coalesce(sa_func.sum(ModelUsageEvent.cost_usd), 0.0),
            ).where(ModelUsageEvent.task_id.in_(task_ids))  # type: ignore[union-attr]
        )).one()
        return int(row[0]), float(row[1])

    async def _finish(
        self, session: AsyncSession, loop: Loop, *, reason: str,
    ) -> None:
        loop.status = "done"
        loop.finished_at = utcnow()
        loop.last_error = None
        loop.updated_at = utcnow()
        session.add(loop)
        await session.commit()
        await emit_event(
            session, "loop.finished",
            f"Loop '{loop.name}' finished ({reason}) — "
            f"{loop.rounds_completed} rounds",
            board_id=loop.board_id,
            detail={"loop_id": str(loop.id), "reason": reason},
        )


async def handle_round_task_deleted(session: AsyncSession, task_id) -> None:
    """Called by the task delete endpoints BEFORE the task is deleted.

    A deleted round task is a failed round (ADR-051 §guardrails) —
    fully scored incl. circuit breaker/stop/gate decision. Without this
    hook, merely nulling the FK would bypass the runner's fail path
    (review finding M1). Errors must never block the delete.
    """
    runner = LoopRunnerService()
    loops = (await session.exec(
        select(Loop).where(Loop.current_task_id == task_id))
    ).all()
    for loop in loops:
        try:
            if loop.status == "running":
                await runner._complete_round(
                    session, loop, outcome="failed",
                    note="Round task was deleted",
                )
            else:
                loop.current_task_id = None
                loop.updated_at = utcnow()
                session.add(loop)
        except Exception:  # noqa: BLE001
            logger.exception("Loop %s: delete scoring failed — FK is only released", loop.id)
            await session.rollback()
            fresh = await session.get(Loop, loop.id)
            if fresh and fresh.current_task_id == task_id:
                fresh.current_task_id = None
                session.add(fresh)

    rounds = (await session.exec(
        select(LoopRound).where(LoopRound.task_id == task_id))
    ).all()
    for lr in rounds:
        lr.task_id = None
        session.add(lr)


async def apply_loop_gate_decision(
    session: AsyncSession, approval: Approval, decision: str,
) -> None:
    """Apply a loop_gate decision — shared path for
    resolve_approval (UI) AND Telegram quick-resolve.

    approved → loop keeps running (failure streak reset, runner starts
    the next round on the next tick); rejected → stays paused.
    """
    import uuid as _uuid

    _loop_id = (approval.payload or {}).get("loop_id")
    if not _loop_id:
        return
    try:
        loop = await session.get(Loop, _uuid.UUID(str(_loop_id)))
    except (ValueError, TypeError):
        logger.warning("loop_gate with broken loop_id in payload: %r", _loop_id)
        return
    if loop is None or loop.status not in ("paused", "waiting_gate"):
        return  # Loop gone or meanwhile moved on differently — no-op.

    resumed = decision == "approved" and not FROZEN
    if resumed:
        loop.status = "running"
        loop.consecutive_failed_rounds = 0
    else:
        # rejected, or approved while loops are frozen: the loop stays paused.
        loop.status = "paused"
    loop.updated_at = utcnow()
    session.add(loop)
    await session.commit()
    await emit_event(
        session, "loop.gate_resolved",
        f"Loop '{loop.name}': gate {decision} — "
        + ("keeps running" if resumed else (
            "stays paused (loops frozen)" if decision == "approved"
            else "stays paused"
        )),
        board_id=loop.board_id,
        detail={"loop_id": str(loop.id), "decision": decision},
    )


loop_runner = LoopRunnerService()
