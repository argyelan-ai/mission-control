"""Group service — the only place that writes groups (group chat V1, PR A).

Enforces the invariants the data model cannot hold on its own:
- goal is required (a group without a goal does not exist),
- at least 2 members, all comm_v2-capable and not archived,
- the lead is always a member and cannot be removed (switch first),
- the operator's messages get resolved mentions (fold-tolerant against the
  members; "@alle" → all; no mention → lead) — without mentions the delivery
  filter (routers/agents._group_message_visible_to) would deliver the
  message to nobody.

The result document (plan §4.4) is created here as a skeleton under
references/groups/<slug>/result.md + a ReferenceFile row for the lead: the
backend and agent containers mount ~/.mc 1:1, the lead later edits it with
its normal file tools — no dedicated write endpoint.
"""
from __future__ import annotations

import logging
import os
import uuid

from sqlalchemy import delete as sa_delete
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.group import (
    ACTIVE_GROUP_STATUSES,
    GROUP_LIFECYCLES,
    AgentGroup,
    GroupMember,
    GroupRound,
)
from app.models.reference_file import ReferenceFile
from app.models.thread import AgentThreadCursor, Message, Thread
from app.services import reference_ingest
from app.services.chat_inbound import _fold, parse_handles
from app.services.messaging import post_message
from app.utils import slugify, utcnow


# Broadcast handles: "@alle" addresses the whole group. MC is bilingual
# (German and English UI) and public — whoever uses the English UI types
# "@all". A single-language comparison would have silently sent that message
# only to the lead instead of everyone: no error, no notice, half the group
# simply not reached.
BROADCAST_HANDLES = frozenset({"alle", "all", "everyone"})


logger = logging.getLogger(__name__)


class GroupValidationError(ValueError):
    """Invalid input — the router answers 422."""


class GroupRunningError(Exception):
    """Deleting a running group — the router answers 409. Stop it first:
    otherwise the thread would be pulled away from agents mid-turn."""


class GroupMemberNotCapable(Exception):
    """Member without comm_v2 (or archived, or sealed) — the router answers 409,
    mirror of input_not_supported in the sessions chat."""

    def __init__(self, agent_names: list[str]):
        self.agent_names = agent_names
        super().__init__(
            "Not group-capable (comm_v2 missing, archived or sealed): "
            + ", ".join(agent_names)
        )


_DOC_SKELETON = """# {name}

> Lebendes Ergebnis-Dokument dieser Gruppe. Es schreibt NUR der Lead-Agent —
> im Synthese-Turn am Ende jeder Runde. Jede Runde hinterlässt einen
> Snapshot (Versions-Verlauf in der Gruppen-Ansicht).

## Ziel

{goal}

## Stand

_Noch keine Runde gelaufen._
"""


def _canonical_handle(agent: Agent) -> str:
    """The slug is the canonical handle; fallback: name in slug form."""
    return agent.slug or slugify(agent.name or "") or str(agent.id)


# Public alias — the round engine (group_runner) needs the same
# canonical handle for pending_speakers/mentions.
canonical_handle = _canonical_handle


async def _load_capable_agents(
    session: AsyncSession, member_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Agent]:
    agents = (
        await session.exec(select(Agent).where(Agent.id.in_(member_ids)))  # type: ignore[union-attr]
    ).all()
    by_id = {a.id: a for a in agents}
    missing = [str(i) for i in member_ids if i not in by_id]
    if missing:
        raise GroupValidationError(f"Unknown agents: {', '.join(missing)}")
    incapable = [
        a.name
        for a in agents
        if not getattr(a, "comm_v2", False) or a.archived_at is not None
        # ADR-110 §4: a sealed place is no group member.
        or getattr(a, "sealed", False) is True
    ]
    if incapable:
        raise GroupMemberNotCapable(incapable)
    return by_id


async def create_group(
    session: AsyncSession,
    *,
    goal: str,
    member_ids: list[uuid.UUID],
    name: str | None = None,
    lead_agent_id: uuid.UUID | None = None,
    lifecycle: str = "one_shot",
    max_rounds: int = 3,
    max_duration_minutes: int | None = None,
    budget_usd: float | None = None,
    budget_tokens: int | None = None,
) -> AgentGroup:
    goal = (goal or "").strip()
    if not goal:
        raise GroupValidationError("goal is required — a group without a goal does not exist")
    ids = list(dict.fromkeys(member_ids or []))
    if len(ids) < 2:
        raise GroupValidationError("A group needs at least 2 members")
    if lifecycle not in GROUP_LIFECYCLES:
        raise GroupValidationError(f"lifecycle must be one of {GROUP_LIFECYCLES}")
    if max_rounds < 1:
        raise GroupValidationError("max_rounds must be >= 1 (hard cap, required)")

    by_id = await _load_capable_agents(session, ids)
    if lead_agent_id is None:
        # Default: the board-lead member, otherwise the first member.
        lead_agent_id = next(
            (i for i in ids if by_id[i].is_board_lead), ids[0]
        )
    if lead_agent_id not in by_id:
        raise GroupValidationError("The lead must be a member of the group")

    display_name = (name or "").strip() or goal[:60]

    thread = Thread(kind="group", title=display_name)
    session.add(thread)
    await session.commit()
    await session.refresh(thread)

    group = AgentGroup(
        thread_id=thread.id,
        name=display_name,
        goal=goal,
        lifecycle=lifecycle,
        lead_agent_id=lead_agent_id,
        max_rounds=max_rounds,
        max_duration_minutes=max_duration_minutes,
        budget_usd=budget_usd,
        budget_tokens=budget_tokens,
        status="idle",
    )
    session.add(group)
    await session.commit()
    await session.refresh(group)

    for agent_id in ids:
        session.add(
            GroupMember(
                group_id=group.id,
                agent_id=agent_id,
                role="lead" if agent_id == lead_agent_id else "member",
            )
        )
    await session.commit()

    # Document skeleton + ReferenceFile row (plan §4.4). id suffix in the slug:
    # two groups may share a name, their documents never the same path.
    doc_slug = f"{slugify(display_name) or 'gruppe'}-{group.id.hex[:6]}"
    rel_path = f"groups/{doc_slug}/result.md"
    abs_path = os.path.join(reference_ingest.references_root(), rel_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    content = _DOC_SKELETON.format(name=display_name, goal=goal)
    with open(abs_path, "w", encoding="utf-8") as fh:
        fh.write(content)

    group.result_doc_rel_path = rel_path
    session.add(group)
    session.add(
        ReferenceFile(
            agent_id=lead_agent_id,
            rel_path=rel_path,
            original_name="result.md",
            mime="text/markdown",
            size=len(content.encode("utf-8")),
            note=f"Result document of the group «{display_name}»",
            uploaded_by="system",
        )
    )
    await session.commit()
    await session.refresh(group)
    return group


async def group_member_agents(session: AsyncSession, group: AgentGroup) -> list[Agent]:
    """Members in join order (stable for speaker_order, PR B)."""
    rows = (
        await session.exec(
            select(GroupMember, Agent)
            .join(Agent, Agent.id == GroupMember.agent_id)  # type: ignore[arg-type]
            .where(GroupMember.group_id == group.id)
            .order_by(GroupMember.added_at.asc())  # type: ignore[union-attr]
        )
    ).all()
    return [agent for _member, agent in rows]


def _member_mention_hits(members: list[Agent], text: str) -> tuple[list[str], list[str]]:
    """(hits as canonical slugs, explicit raw handles) — fold-tolerant
    against slug AND name, in order of mention, deduplicated."""
    explicit, candidates = parse_handles(text or "")
    by_fold: dict[str, str] = {}
    for agent in members:
        canonical = _canonical_handle(agent)
        for key in (_fold(agent.slug or ""), _fold(agent.name or "")):
            if key:
                by_fold.setdefault(key, canonical)
    hits: list[str] = []
    for handle in candidates:
        canonical = by_fold.get(_fold(handle))
        if canonical is not None and canonical not in hits:
            hits.append(canonical)
    return hits, explicit


def resolve_user_mentions(
    members: list[Agent], text: str, *, lead_agent_id: uuid.UUID | None
) -> list[str]:
    """Mentions of an operator message → canonical member slugs.

    The broadcast handle beats everything. No hit → the lead (the message
    must reach SOMEONE — delivery is mention-filtered).
    """
    hits, explicit = _member_mention_hits(members, text)
    if any(_fold(h) in BROADCAST_HANDLES for h in explicit):
        return [_canonical_handle(a) for a in members]
    if hits:
        return hits
    lead = next((a for a in members if a.id == lead_agent_id), None)
    return [_canonical_handle(lead)] if lead is not None else []


def resolve_agent_mentions(members: list[Agent], text: str) -> list[str]:
    """Mentions of an AGENT post — deliberately narrower than for the operator:
    no lead default (an unsolicited post wakes nobody — storm protection) and
    no "@alle" (an agent cannot wake the whole group; only the round engine
    gives the floor to everyone)."""
    hits, _explicit = _member_mention_hits(members, text)
    return hits


async def post_user_message(
    session: AsyncSession,
    group: AgentGroup,
    text: str,
    *,
    message_type: str = "message",
) -> Message:
    """The operator's message into the group thread, with resolved mentions.

    mirror_to_telegram=False: in V1 groups deliberately do NOT mirror into the
    chat channels (plan §4.5) — an autonomous round would flood Slack/Telegram.
    """
    members = await group_member_agents(session, group)
    mentions = resolve_user_mentions(
        members, text, lead_agent_id=group.lead_agent_id
    )
    return await post_message(
        session,
        thread_id=group.thread_id,
        sender_type="user",
        message_type=message_type,
        body=text,
        mentions=mentions,
        mirror_to_telegram=False,
    )


async def add_member(
    session: AsyncSession, group: AgentGroup, agent_id: uuid.UUID, *, role: str = "member"
) -> GroupMember:
    await _load_capable_agents(session, [agent_id])
    existing = await session.get(GroupMember, (group.id, agent_id))
    if existing is not None:
        return existing
    member = GroupMember(group_id=group.id, agent_id=agent_id, role=role)
    session.add(member)
    await session.commit()
    return member


async def remove_member(
    session: AsyncSession, group: AgentGroup, agent_id: uuid.UUID
) -> None:
    if agent_id == group.lead_agent_id:
        raise GroupValidationError(
            "The lead cannot be removed — choose a new lead first"
        )
    member = await session.get(GroupMember, (group.id, agent_id))
    if member is None:
        return
    await session.delete(member)
    await session.commit()


# ── Wrap-up: archive, delete, adopt into memory ────────────────────────────
# Operator request 22.08.2026: decide yourself whether to delete with or
# without data — and the result should land in memory like a task (embedded).
#
# Three levels, because they are three different intents:
#   archive          → only out of the list (reversible, the normal case)
#   delete chat      → history gone, result document stays
#   delete everything → group, rounds, history and file gone
#
# The memory adoption deliberately sits NEXT to this, not inside it: an
# insight may outlive its working material.


async def archive_group(session: AsyncSession, group: AgentGroup) -> AgentGroup:
    group.archived_at = utcnow()
    group.updated_at = utcnow()
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return group


async def unarchive_group(session: AsyncSession, group: AgentGroup) -> AgentGroup:
    group.archived_at = None
    group.updated_at = utcnow()
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return group


def _assert_not_running(group: AgentGroup) -> None:
    """Deleting a running group would pull the thread out from under agents
    mid-turn — they would answer into a 404. Stop it first."""
    if group.status in ACTIVE_GROUP_STATUSES:
        raise GroupRunningError(
            "The group is still running. Stop it first, then it can be deleted."
        )


async def delete_group_chat(session: AsyncSession, group: AgentGroup) -> AgentGroup:
    """History only: messages and read cursors gone, group and document
    stay. The chat was working material, the result is what counts."""
    _assert_not_running(group)
    await session.exec(
        sa_delete(AgentThreadCursor).where(AgentThreadCursor.thread_id == group.thread_id)
    )
    await session.exec(sa_delete(Message).where(Message.thread_id == group.thread_id))
    # Round reports point at deleted messages via brief_seq; the pointers
    # would dangle and fill the round view with dividers at places where
    # nothing is left.
    for row in (
        await session.exec(select(GroupRound).where(GroupRound.group_id == group.id))
    ).all():
        row.brief_seq = None
        row.lead_prompt_seq = None
        session.add(row)
    group.archived_at = utcnow()
    group.updated_at = utcnow()
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return group


async def delete_group_completely(session: AsyncSession, group: AgentGroup) -> None:
    """Everything: group, members, rounds, thread with messages and the
    result file. Any memory entry stays — that is the point."""
    _assert_not_running(group)
    rel_path = group.result_doc_rel_path
    thread_id = group.thread_id

    await session.exec(
        sa_delete(AgentThreadCursor).where(AgentThreadCursor.thread_id == thread_id)
    )
    await session.exec(sa_delete(Message).where(Message.thread_id == thread_id))
    await session.exec(sa_delete(GroupRound).where(GroupRound.group_id == group.id))
    await session.exec(sa_delete(GroupMember).where(GroupMember.group_id == group.id))
    if rel_path:
        await session.exec(
            sa_delete(ReferenceFile).where(ReferenceFile.rel_path == rel_path)
        )
    await session.delete(group)
    thread = await session.get(Thread, thread_id)
    if thread is not None:
        await session.delete(thread)
    await session.commit()

    # File last and best effort: a file that cannot be removed must not
    # undo the database part.
    if rel_path:
        abs_path = os.path.join(reference_ingest.references_root(), rel_path)
        try:
            if os.path.isfile(abs_path):
                os.remove(abs_path)
            parent = os.path.dirname(abs_path)
            if os.path.isdir(parent) and not os.listdir(parent):
                os.rmdir(parent)
        except OSError as exc:  # pragma: no cover - filesystem edge case
            logger.warning("Result file %s could not be deleted: %s", rel_path, exc)


async def read_result_document(group: AgentGroup) -> str:
    if not group.result_doc_rel_path:
        return ""
    abs_path = os.path.join(reference_ingest.references_root(), group.result_doc_rel_path)
    try:
        with open(abs_path, encoding="utf-8") as fh:
            return fh.read()
    except OSError:
        return ""
