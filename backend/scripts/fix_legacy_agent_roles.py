"""One-shot data fix: Agent.role freetext -> AgentRole enum value.

Incident 94fda9f9 (2026-09-11): review cards ended up with the board lead
instead of the reviewer agent, because find_agent_by_role() strictly matches
Agent.role == "reviewer", while the reviewer's role column holds a free-text
role description ("Review & Security Expert — code reviews, PRs, security,
quality assurance"). The code side is fixed in work_context.find_reviewer() /
dispatch.find_agent_by_role() (fallback_to_lead=False, name fallback without
the role-IS-NULL filter). This data fix closes the actual root cause: the
reviewer gets the enum value, so the role-based lookup (the primary path)
finds it directly instead of via the name fallback.

Same check for tester/deployer/researcher, because according to the incident
report the same mechanism breaks there next (only one agent has an enum role
value, another has None, all the others including the reviewer have free
text).

Scope (deliberately narrow): ONLY the four agents named in TARGET_ROLES
below. Other agents with free-text roles have no 1:1 AgentRole counterpart
and are explicitly NOT part of this incident/card — changing them would be a
role-system rework, which the task explicitly puts out of scope. The
--dry-run reporting below still shows them (pure visibility, see further
below), just unchanged.

Execution (needs DB access, which an agent token does not have — changing
other agents' roles is an operator action, see Team Charter item 6):

    docker compose exec -u mcuser backend python -m scripts.fix_legacy_agent_roles --board-id <id> --dry-run
    docker compose exec -u mcuser backend python -m scripts.fix_legacy_agent_roles --board-id <id>

Idempotent: an agent whose role column already holds the target enum value
is skipped (no no-op write, no duplicate logging). Matches exclusively by
agent NAME (not by the current role free text, which can change at any time)
— deliberately a fixed, auditable list instead of a heuristic.

What happens to today's free text (boss review, task 94fda9f9, seq 3)? It is
deliberately NOT moved to another column — there is no suitable one:
`identity_md` is already a complete, per-role templated document
(IDENTITY.md), `soul_persona_md` is a fixed seeded 80-120-token character
snippet for a different, specific set of 9 agents, `dispatch_config` is
behavioural JSON, not a label field — each of them would be misused for a
1-line role title and would collide with existing content. The free text is
instead deliberately discarded, but fully auditable: every old value appears
unchanged in the "before" column of this script (--dry-run as well as live)
AND is archived as a comment on the incident card before execution.

The --dry-run (and the normal) board reporting ALWAYS shows ALL agents of the
board, not just the four target agents (boss review, task 94fda9f9, seq 3:
"I want to see beforehand who else it affects") — only the four named agents
are written, the rest is pure visibility.
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import sys
import uuid

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import engine
from app.models.agent import Agent
from app.scopes import AgentRole
from app.utils import utcnow

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger("fix_legacy_agent_roles")

# Agent name -> target enum value. Named explicitly from incident card 94fda9f9.
TARGET_ROLES: dict[str, AgentRole] = {
    "Rex": AgentRole.REVIEWER,
    "Tester": AgentRole.TESTER,
    "Deployer": AgentRole.DEPLOYER,
    "Researcher": AgentRole.RESEARCHER,
}


async def _run(board_id: uuid.UUID, dry_run: bool) -> int:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        result = await session.exec(
            select(Agent).where(Agent.board_id == board_id).order_by(Agent.name)
        )
        board_agents = list(result.all())
        by_name = {a.name: a for a in board_agents}

        # Full board report FIRST — Boss-Review (task 94fda9f9, seq 3):
        # "I want to see beforehand who else it affects", not just the
        # four target agents. Only the four named ones ever get written.
        print(f"## Before — all {len(board_agents)} agents on board {board_id}")
        for a in board_agents:
            marker = " <- will be written" if a.name in TARGET_ROLES else ""
            print(f"- {a.name}: {a.role!r}{marker}")

        missing = [name for name in TARGET_ROLES if name not in by_name]
        for name in missing:
            logger.warning("Target agent %r not found on board %s — skipped", name, board_id)

        changed = 0
        for name, target in TARGET_ROLES.items():
            agent = by_name.get(name)
            if not agent:
                continue
            if agent.role == target.value:
                logger.info("%s: role already %r — idempotent, no write", name, target.value)
                continue
            old_role = agent.role
            if not dry_run:
                agent.role = target.value
                agent.updated_at = utcnow()
                session.add(agent)
            logger.info(
                "%s: role %r -> %r%s (old free text deliberately discarded, see docstring)",
                name, old_role, target.value,
                " (dry-run, not written)" if dry_run else "",
            )
            changed += 1

        if not dry_run and changed:
            await session.commit()
            for a in board_agents:
                await session.refresh(a)

        print(
            "\n## After — all agents"
            + (" (dry-run — values show the CURRENT state, nothing was written)" if dry_run else "")
        )
        for a in board_agents:
            if a.name in TARGET_ROLES and dry_run:
                target = TARGET_ROLES[a.name].value
                would = target if a.role != target else a.role
                print(f"- {a.name}: {a.role!r} (would be: {would!r})")
            else:
                print(f"- {a.name}: {a.role!r}")

        print(f"\n{changed} agent(s) {'would be changed' if dry_run else 'changed'} (of {len(TARGET_ROLES)} target agents).")
        return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--board-id", required=True, type=uuid.UUID, help="Board UUID (e.g. 7bd0be90-c45a-4a15-9037-ebb72f15ba09)")
    parser.add_argument("--dry-run", action="store_true", help="Only show, write nothing")
    args = parser.parse_args()
    return asyncio.run(_run(board_id=args.board_id, dry_run=args.dry_run))


if __name__ == "__main__":
    sys.exit(main())
