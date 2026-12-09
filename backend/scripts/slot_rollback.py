"""Way back for the slot runtimes (ADR-078).

What the script does
--------------------
1. It rebinds every agent bound to a slot row back to a recipe row of ITS box
   — preferably the enabled instance currently running there; otherwise the
   one it was bound to before (from the ``agent.slot_rebound`` activity event
   that ``ensure_slot_runtimes`` writes per agent).
2. Afterwards it deletes the slot rows.

Why a script and not a down migration: the rebinding is an update on
``agents.runtime_id``. An Alembic down revision no longer knows the old ID —
that is why it is stored in the event, and why the way back is a command
instead of manual work.

Usage (inside the backend container):

    docker compose exec -u mcuser backend python -m scripts.slot_rollback --dry-run
    docker compose exec -u mcuser backend python -m scripts.slot_rollback
    docker compose exec -u mcuser backend python -m scripts.slot_rollback --keep-rows

``--dry-run`` writes nothing and only shows what would happen.
``--keep-rows`` rebinds the agents back but leaves the slot rows in place
(useful if only the binding should go back).

**All or nothing.** If no target can be found for even ONE agent, the script
aborts BEFORE it writes anything (exit code 2). And a slot row is only deleted
if no agent is demonstrably still bound to it. The earlier flow could stop
halfway and delete a row that an agent was still bound to — a foreign-key
violation in the worst possible intermediate state.

**Two steps, not one.** For the rollback to survive a backend restart,
``SLOT_RUNTIMES_ENABLED=false`` must additionally be set in ``.env``:
``main.py`` calls ``ensure_slot_runtimes()`` at startup, which would otherwise
recreate the rows immediately and rebind the agents again. The script reminds
you of this at the end of every run.

After the run the affected containers must refetch their model — the script
sets ``pending_runtime_sync`` for that, which the runtime watcher processes in
its next cycle.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import sys

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.models.activity import ActivityEvent
from app.models.agent import Agent
from app.models.runtime import Runtime
from app.services.slot_runtimes import COMMAND_DRIVEN_TYPES

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s: %(message)s",
)
logger = logging.getLogger("mc.slot_rollback")


async def _previous_runtime_slug(session: AsyncSession, agent: Agent) -> str | None:
    """The row this agent was bound to before the rebinding — from the event."""
    rows = (
        await session.exec(
            select(ActivityEvent)
            .where(
                ActivityEvent.event_type == "agent.slot_rebound",
                ActivityEvent.agent_id == agent.id,
            )
            .order_by(ActivityEvent.created_at.desc())  # type: ignore[union-attr]
        )
    ).all()
    for row in rows:
        detail = row.detail if isinstance(row.detail, dict) else {}
        slug = detail.get("previous_runtime_slug")
        if slug:
            return str(slug)
    return None


async def rollback(*, dry_run: bool, keep_rows: bool) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        slots = list(
            (
                await session.exec(select(Runtime).where(Runtime.is_slot == True))  # noqa: E712
            ).all()
        )
        if not slots:
            logger.info("No slot rows found — nothing to do.")
            return 0

        runtimes = list((await session.exec(select(Runtime))).all())

        # ── Step 1: PLAN. Nothing is written. ────────────────────────────────
        # All or nothing (review 2026-09-05, H3): previously agents were
        # rebound and committed one by one, and if no target could be found for
        # one, it stayed on the slot row — which was deleted anyway. The result
        # would be a foreign-key violation in the middle of a half-executed
        # rollback: the worst state of all.
        plan: list[tuple[Agent, Runtime, Runtime]] = []   # (agent, slot, target)
        homeless: list[tuple[str, str]] = []              # (agent, slot)
        for slot in slots:
            candidates = sorted(
                (
                    rt
                    for rt in runtimes
                    if not rt.is_slot
                    and rt.host_id == slot.host_id
                    and rt.runtime_type in COMMAND_DRIVEN_TYPES
                ),
                key=lambda rt: (rt.ui_order or 999, rt.slug),
            )
            by_slug = {rt.slug: rt for rt in candidates}
            active = next((rt for rt in candidates if rt.enabled), None)

            agents = list(
                (await session.exec(select(Agent).where(Agent.runtime_id == slot.id))).all()
            )
            for agent in agents:
                previous_slug = await _previous_runtime_slug(session, agent)
                target = by_slug.get(previous_slug or "") or active
                if target is None:
                    homeless.append((agent.name, slot.slug))
                    continue
                plan.append((agent, slot, target))

        if homeless:
            for name, slot_slug in homeless:
                logger.error(
                    "%s is bound to slot row %s, and this box has no recipe "
                    "row it could go back to.",
                    name, slot_slug,
                )
            logger.error(
                "Aborted — NOTHING was changed. First create a target for these "
                "agents (add a recipe on the box or set the binding by hand), "
                "then run again."
            )
            return -1

        for agent, slot, target in plan:
            logger.info(
                "%s: %s → %s%s",
                agent.name, slot.slug, target.slug, " (dry run)" if dry_run else "",
            )
        for slot in slots:
            logger.info(
                "Slot row %s will be %s%s",
                slot.slug,
                "kept (--keep-rows)" if keep_rows else "deleted",
                " (dry run)" if dry_run else "",
            )

        if dry_run:
            logger.info(
                "Dry run finished — %s agents would be rebound back, "
                "%s slot rows %s. Nothing was written.",
                len(plan), len(slots), "would stay" if keep_rows else "would be deleted",
            )
            _remind_about_the_switch()
            return len(plan)

        # ── Step 2: WRITE. First rebind, then delete. ────────────────────────
        for agent, _slot, target in plan:
            agent.runtime_id = target.id
            if target.model_identifier:
                agent.model = target.model_identifier
            agent.pending_runtime_sync = True
            session.add(agent)
        await session.commit()

        if not keep_rows:
            for slot in slots:
                # Cross-check BEFORE deleting: is really nobody bound to it any
                # more? An agent that arrived between plan and write must not
                # run into a foreign-key violation.
                still = (
                    await session.exec(select(Agent).where(Agent.runtime_id == slot.id))
                ).all()
                if still:
                    logger.error(
                        "Slot row %s is NOT deleted — %s agents are still bound "
                        "to it (%s). The rebindings are saved; the script can "
                        "run again after cleanup.",
                        slot.slug, len(still), ", ".join(a.name for a in still),
                    )
                    continue
                await session.delete(slot)
            await session.commit()

        logger.info(
            "Done: %s agents rebound back, %s slot rows%s.",
            len(plan), len(slots), " kept" if keep_rows else " deleted",
        )
        _remind_about_the_switch()
        return len(plan)


def _remind_about_the_switch() -> None:
    """Without this reminder the rollback only lasts until the next deploy.

    ``main.py`` calls ``ensure_slot_runtimes()`` at startup — the rows would
    be back immediately and the agents rebound again (review, H2).
    """
    logger.warning(
        "IMPORTANT: For the rollback to survive a backend restart, "
        "SLOT_RUNTIMES_ENABLED=false must be set in .env — otherwise the next "
        "start recreates the slot rows and rebinds the agents again."
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Roll back slot runtimes (ADR-078)")
    parser.add_argument("--dry-run", action="store_true", help="only show, write nothing")
    parser.add_argument(
        "--keep-rows",
        action="store_true",
        help="rebind agents back but leave the slot rows in place",
    )
    args = parser.parse_args()
    result = asyncio.run(rollback(dry_run=args.dry_run, keep_rows=args.keep_rows))
    # Exit code != 0 if aborted — so a wrapping script notices and does not
    # cheerfully carry on.
    return 2 if result < 0 else 0


if __name__ == "__main__":
    sys.exit(main())
