"""Groups API (group chat V1, PR A) — CRUD, members, messages, document.

A group = Thread(kind="group") + agent_groups row + group_members
(models/group.py). Write logic lives in group_service — this router
only translates HTTP ↔ service and owns the error vocabulary:
422 = invalid input · 409 = member not group-capable (comm_v2 missing,
mirror of input_not_supported in the sessions chat) · 404 = does not exist.

Round control (start/pause/stop) comes with the engine in PR B.
"""

import os
import re
import uuid
from pathlib import Path, PurePosixPath

import logging

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import require_user
from app.database import get_session, release_session
from app.models.agent import Agent
from app.models.group import AgentGroup, GroupMember
from app.models.memory import BoardMemory
from app.models.thread import Message
from app.redis_client import RedisKeys
from app.routers.agent_chat import _resolve_transcript_path
from app.services import group_service, reference_ingest
from app.services.group_service import (
    GroupMemberNotCapable,
    GroupRunningError,
    GroupValidationError,
)
from app.services.memory_indexing import index_memory
from app.services.sse import broadcast

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["groups"])


class GroupCreate(BaseModel):
    goal: str
    member_ids: list[uuid.UUID]
    name: str | None = None
    lead_agent_id: uuid.UUID | None = None
    lifecycle: str = "one_shot"
    max_rounds: int = 3
    max_duration_minutes: int | None = None
    budget_usd: float | None = None
    budget_tokens: int | None = None


class GroupUpdate(BaseModel):
    name: str | None = None
    goal: str | None = None
    # The lead must be switchable: if it fails (hanging CLI, archived),
    # the group is otherwise stuck — it cannot be removed, and only it may
    # judge and write the result document. Live finding 21.08.2026.
    lead_agent_id: uuid.UUID | None = None
    max_rounds: int | None = None
    max_duration_minutes: int | None = None
    budget_usd: float | None = None
    budget_tokens: int | None = None
    human_every_n_rounds: int | None = None
    pause_on_failed_rounds: int | None = None
    speaker_timeout_seconds: int | None = None


class MemberAdd(BaseModel):
    agent_id: uuid.UUID
    role: str = "member"


class GroupMessageCreate(BaseModel):
    text: str


def _serialize_member(member: GroupMember, agent: Agent) -> dict:
    return {
        "id": str(agent.id),
        "name": agent.name,
        "slug": agent.slug,
        "emoji": agent.emoji,
        "role": member.role,
        "archived": agent.archived_at is not None,
    }


def _serialize_message(m: Message) -> dict:
    return {
        "id": str(m.id),
        "thread_id": str(m.thread_id),
        "seq": m.seq,
        "sender_type": m.sender_type,
        "sender_id": str(m.sender_id) if m.sender_id else None,
        "message_type": m.message_type,
        "body": m.body,
        "mentions": m.mentions,
        "created_at": m.created_at.isoformat() if m.created_at else None,
    }


async def _members_with_agents(
    session: AsyncSession, group: AgentGroup
) -> list[tuple[GroupMember, Agent]]:
    rows = (
        await session.exec(
            select(GroupMember, Agent)
            .join(Agent, Agent.id == GroupMember.agent_id)  # type: ignore[arg-type]
            .where(GroupMember.group_id == group.id)
            .order_by(GroupMember.added_at.asc())  # type: ignore[union-attr]
        )
    ).all()
    return list(rows)


async def _serialize_group(session: AsyncSession, group: AgentGroup) -> dict:
    members = await _members_with_agents(session, group)
    return {
        "id": str(group.id),
        "thread_id": str(group.thread_id),
        "name": group.name,
        "goal": group.goal,
        "lifecycle": group.lifecycle,
        "status": group.status,
        "lead_agent_id": str(group.lead_agent_id) if group.lead_agent_id else None,
        "max_rounds": group.max_rounds,
        "max_duration_minutes": group.max_duration_minutes,
        "budget_usd": group.budget_usd,
        "budget_tokens": group.budget_tokens,
        "rounds_completed": group.rounds_completed,
        "current_round_no": group.current_round_no,
        "result_doc_rel_path": group.result_doc_rel_path,
        "archived_at": group.archived_at.isoformat() if group.archived_at else None,
        "created_at": group.created_at.isoformat() if group.created_at else None,
        "members": [_serialize_member(m, a) for m, a in members],
    }


async def _get_group_or_404(session: AsyncSession, group_id: uuid.UUID) -> AgentGroup:
    group = await session.get(AgentGroup, group_id)
    if group is None:
        raise HTTPException(status_code=404, detail="Gruppe nicht gefunden")
    return group


# IMPORTANT: static segments BEFORE parametrised routes (router ordering
# note in CLAUDE.local.md) — otherwise "eligible-members" is parsed as a UUID.

# `mc msg --attach` and the composer append attachments as a line of their own
# `[Anhang: <pfad>]` (see frontend chat/attachments.ts). The sidebar
# preview is ONE line — after collapsing the line breaks the
# frontend could no longer recognise the line, so it is taken out here:
# text stays, a pure image only names the file name, never the storage path.
_ATTACHMENT_LINE = re.compile(r"^\[Anhang:\s*(.+?)\]$")


def _preview_body(raw: str) -> str:
    text: list[str] = []
    names: list[str] = []
    for line in raw.split("\n"):
        m = _ATTACHMENT_LINE.match(line.strip())
        if m:
            names.append(PurePosixPath(m.group(1).strip()).name)
        else:
            text.append(line)
    joined = " ".join(part for part in (t.strip() for t in text) if part)
    return joined or " · ".join(names)


@router.get("/groups/eligible-members")
async def eligible_members(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Group-capable agents: comm_v2 AND not archived. The backend decides the
    capability — the UI does not re-implement the rule."""
    agents = (
        await session.exec(
            select(Agent)
            .where(
                Agent.comm_v2 == True,  # noqa: E712
                Agent.archived_at.is_(None),
                Agent.sealed == False,  # noqa: E712  (ADR-110 §4)
            )
            .order_by(Agent.name.asc())  # type: ignore[union-attr]
        )
    ).all()
    return [
        {"id": str(a.id), "name": a.name, "slug": a.slug, "emoji": a.emoji}
        for a in agents
    ]


@router.get("/groups")
async def list_groups(
    include_archived: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    # Archived groups are not deleted, only put away — the list
    # shows them again on request (operator request 22.08.2026).
    query = select(AgentGroup).order_by(AgentGroup.created_at.desc())  # type: ignore[union-attr]
    if not include_archived:
        query = query.where(AgentGroup.archived_at.is_(None))  # type: ignore[union-attr]
    groups = (await session.exec(query)).all()
    out = []
    for group in groups:
        members = await _members_with_agents(session, group)
        # Preview of the last message + avatars: the sidebar row shows
        # both (Hermes model), but should not need a second request
        # per group for that.
        last = (
            await session.exec(
                select(Message)
                .where(Message.thread_id == group.thread_id)
                .order_by(Message.seq.desc())  # type: ignore[union-attr]
                .limit(1)
            )
        ).first()
        agent_names = {str(a.id): a.name for _m, a in members}
        last_preview = None
        if last is not None:
            sender = "System"
            if last.sender_type == "user":
                sender = "Operator"
            elif last.sender_id is not None:
                sender = agent_names.get(str(last.sender_id), "Agent")
            body = _preview_body(last.body or "")
            last_preview = {
                "body": body[:160] + ("…" if len(body) > 160 else ""),
                "sender": sender,
                "created_at": last.created_at.isoformat() if last.created_at else None,
            }
        out.append(
            {
                "id": str(group.id),
                "thread_id": str(group.thread_id),
                "name": group.name,
                "goal": group.goal,
                "status": group.status,
                "lifecycle": group.lifecycle,
                "member_count": len(members),
                "member_avatars": [
                    {"id": str(a.id), "emoji": a.emoji, "name": a.name} for _m, a in members
                ],
                "last_message": last_preview,
                "rounds_completed": group.rounds_completed,
                "current_round_no": group.current_round_no,
                "max_rounds": group.max_rounds,
                # With include_archived=true active and archived
                # rows are in ONE list — without this field the
                # archive section in the frontend could not tell them apart.
                "archived_at": group.archived_at.isoformat() if group.archived_at else None,
                "created_at": group.created_at.isoformat() if group.created_at else None,
            }
        )
    return out


@router.post("/groups", status_code=status.HTTP_201_CREATED)
async def create_group(
    payload: GroupCreate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    try:
        group = await group_service.create_group(
            session,
            goal=payload.goal,
            member_ids=payload.member_ids,
            name=payload.name,
            lead_agent_id=payload.lead_agent_id,
            lifecycle=payload.lifecycle,
            max_rounds=payload.max_rounds,
            max_duration_minutes=payload.max_duration_minutes,
            budget_usd=payload.budget_usd,
            budget_tokens=payload.budget_tokens,
        )
    except GroupMemberNotCapable as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except GroupValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return await _serialize_group(session, group)


@router.get("/groups/{group_id}")
async def group_detail(
    group_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    return await _serialize_group(session, group)


@router.patch("/groups/{group_id}")
async def update_group(
    group_id: uuid.UUID,
    payload: GroupUpdate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    changes = payload.model_dump(exclude_unset=True)
    if "goal" in changes and not (changes["goal"] or "").strip():
        raise HTTPException(status_code=422, detail="goal darf nicht leer werden")
    if "max_rounds" in changes and (changes["max_rounds"] or 0) < 1:
        raise HTTPException(status_code=422, detail="max_rounds muss >= 1 sein")

    new_lead = changes.pop("lead_agent_id", None)
    if new_lead is not None and new_lead != group.lead_agent_id:
        member = await session.get(GroupMember, (group.id, new_lead))
        if member is None:
            raise HTTPException(
                status_code=422, detail="Der neue Lead muss Mitglied der Gruppe sein"
            )
        # Move the roles along: there is exactly one lead, and the old one falls back to
        # "member" — otherwise the member list would carry two leads.
        if group.lead_agent_id is not None:
            old = await session.get(GroupMember, (group.id, group.lead_agent_id))
            if old is not None and old.role == "lead":
                old.role = "member"
                session.add(old)
        member.role = "lead"
        session.add(member)
        group.lead_agent_id = new_lead

    for key, value in changes.items():
        setattr(group, key, value)
    session.add(group)
    await session.commit()
    await session.refresh(group)
    return await _serialize_group(session, group)


@router.post("/groups/{group_id}/members", status_code=status.HTTP_201_CREATED)
async def add_group_member(
    group_id: uuid.UUID,
    payload: MemberAdd,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    try:
        member = await group_service.add_member(
            session, group, payload.agent_id, role=payload.role
        )
    except GroupMemberNotCapable as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    except GroupValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await broadcast(
        RedisKeys.group_events(str(group.id)),
        "group.member_changed",
        {"group_id": str(group.id), "agent_id": str(payload.agent_id), "change": "added"},
    )
    agent = await session.get(Agent, payload.agent_id)
    return _serialize_member(member, agent)


@router.delete(
    "/groups/{group_id}/members/{agent_id}", status_code=status.HTTP_204_NO_CONTENT
)
async def remove_group_member(
    group_id: uuid.UUID,
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    try:
        await group_service.remove_member(session, group, agent_id)
    except GroupValidationError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    await broadcast(
        RedisKeys.group_events(str(group.id)),
        "group.member_changed",
        {"group_id": str(group.id), "agent_id": str(agent_id), "change": "removed"},
    )


@router.get("/groups/{group_id}/messages")
async def group_messages(
    group_id: uuid.UUID,
    since_seq: int | None = None,
    limit: int = 200,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    query = (
        select(Message)
        .where(Message.thread_id == group.thread_id)
        .order_by(Message.seq.asc())  # type: ignore[union-attr]
    )
    if since_seq is not None:
        query = query.where(Message.seq > since_seq)
    msgs = (await session.exec(query.limit(max(1, min(limit, 500))))).all()
    return {"messages": [_serialize_message(m) for m in msgs]}


@router.post("/groups/{group_id}/messages", status_code=status.HTTP_201_CREATED)
async def post_group_message(
    group_id: uuid.UUID,
    payload: GroupMessageCreate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    text = (payload.text or "").strip()
    if not text:
        raise HTTPException(status_code=422, detail="Leere Nachricht")
    message = await group_service.post_user_message(session, group, text)
    serialized = _serialize_message(message)
    await broadcast(
        RedisKeys.group_events(str(group.id)),
        "group.message_posted",
        {"group_id": str(group.id), "message": serialized},
    )
    return serialized


@router.get("/groups/{group_id}/stream")
async def group_stream(
    group_id: uuid.UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """SSE stream of a group room (channel `mc:events:group:{id}`).

    Carries group.message_posted / round_started / turn_started /
    round_completed / doc_updated / gate_requested / status_changed /
    member_changed — the live view in the frontend hangs on this.

    Additionally ``group.preview {agent_id, text, ts}``: what a member
    is typing in the terminal right now, before its message is posted. The source is
    the same preview stream as in the sessions chat (``group_preview``).
    """
    from app.services.group_preview import group_stream_frames
    from app.services.sse import sse_response

    group = await _get_group_or_404(session, group_id)
    # Resolve transcript paths NOW — the DB session does not live as long
    # as the stream.
    sources = await _group_preview_sources(session, group)
    # The old comment above believed the session does not live as long as
    # the stream — wrong: FastAPI resolves Depends(get_session) only AFTER the
    # complete stream (routing.py request_response). Without this
    # explicit release the autobegin transaction from `_get_group_or_404`
    # runs along for minutes (405-s finding 2026-09-16).
    await release_session(session, route=request.url.path)
    return sse_response(group_stream_frames(str(group_id), sources))


async def _group_preview_sources(
    session: AsyncSession, group: AgentGroup
) -> list[tuple[Agent, Path]]:
    """(Agent, transcript path) per active member with a live session.
    Archived members and agents without a transcript (host agents, no
    session yet) drop out silently — the preview is comfort, not a gate."""
    sources: list[tuple[Agent, Path]] = []
    for _member, agent in await _members_with_agents(session, group):
        if agent.archived_at is not None:
            continue
        resolved = await _resolve_transcript_path(agent.id, session)
        if isinstance(resolved, JSONResponse):
            continue
        resolved_agent, path, _adapter = resolved
        sources.append((resolved_agent, path))
    return sources


@router.post("/groups/{group_id}/start")
async def start_group_endpoint(
    group_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    from app.services import group_runner as runner_service

    group = await _get_group_or_404(session, group_id)
    try:
        group = await runner_service.start_group(session, group)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return await _serialize_group(session, group)


@router.post("/groups/{group_id}/pause")
async def pause_group_endpoint(
    group_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    from app.services import group_runner as runner_service

    group = await _get_group_or_404(session, group_id)
    try:
        group = await runner_service.pause_group(session, group)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))
    return await _serialize_group(session, group)


@router.post("/groups/{group_id}/stop")
async def stop_group_endpoint(
    group_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    from app.services import group_runner as runner_service

    group = await _get_group_or_404(session, group_id)
    group = await runner_service.stop_group(session, group)
    return await _serialize_group(session, group)


@router.get("/groups/{group_id}/rounds")
async def group_rounds(
    group_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    from app.models.group import GroupRound
    from app.services import group_runner as runner_service

    group = await _get_group_or_404(session, group_id)
    # The token harvester reads with a lag — recompute finished rounds on read,
    # otherwise the last round of a run stays at 0.
    if await runner_service.group_runner.refresh_run_usage(session, group):
        await session.commit()
    rounds = (
        await session.exec(
            select(GroupRound)
            .where(GroupRound.group_id == group.id)
            .order_by(GroupRound.created_at.asc())  # type: ignore[union-attr]
        )
    ).all()
    return {
        "rounds": [
            {
                "id": str(r.id),
                "round_no": r.round_no,
                "kind": r.kind,
                # The UI places the round divider exactly at this seq — without
                # the field it would have to parse the brief text (fragile).
                "brief_seq": r.brief_seq,
                "outcome": r.outcome,
                "report": r.report,
                "pending_speakers": r.pending_speakers,
                "has_doc_snapshot": r.doc_snapshot is not None,
                "tokens_used": r.tokens_used,
                "cost_usd": r.cost_usd,
                "started_at": r.started_at.isoformat() if r.started_at else None,
                "finished_at": r.finished_at.isoformat() if r.finished_at else None,
            }
            for r in rounds
        ]
    }


@router.get("/groups/{group_id}/document")
async def group_document(
    group_id: uuid.UUID,
    version: int | None = None,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Current result document (file) — or with ?version=n the
    snapshot of round n (version browser in the UI)."""
    from app.models.group import GroupRound

    group = await _get_group_or_404(session, group_id)
    if not group.result_doc_rel_path:
        raise HTTPException(status_code=404, detail="Gruppe hat kein Ergebnis-Dokument")

    if version is not None:
        snap = (
            await session.exec(
                select(GroupRound)
                .where(
                    GroupRound.group_id == group.id,
                    GroupRound.round_no == version,
                    GroupRound.doc_snapshot != None,  # noqa: E711
                )
                .order_by(GroupRound.created_at.desc())  # type: ignore[union-attr]
                .limit(1)
            )
        ).first()
        if snap is None:
            raise HTTPException(
                status_code=404, detail=f"No document snapshot for round {version}"
            )
        return {
            "rel_path": group.result_doc_rel_path,
            "content": snap.doc_snapshot,
            "version": version,
        }

    abs_path = os.path.join(
        reference_ingest.references_root(), group.result_doc_rel_path
    )
    if not os.path.isfile(abs_path):
        # Honest instead of an empty 200: the file is missing on disk (deleted?).
        raise HTTPException(
            status_code=404, detail="Ergebnis-Dokument fehlt auf der Platte"
        )
    with open(abs_path, encoding="utf-8") as fh:
        content = fh.read()
    return {
        "rel_path": group.result_doc_rel_path,
        "content": content,
        "version": None,
        "mtime": os.path.getmtime(abs_path),
    }


# ── Wrap-up: archive, delete, adopt into memory ────────────────────────────
# Operator request 22.08.2026. Three stages with clearly different meanings,
# plus a memory adoption that is independent of all three.


class MemorizeGroupPayload(BaseModel):
    title: str | None = None
    memory_type: str = "research"
    tags: list[str] = []


@router.post("/groups/{group_id}/archive")
async def archive_group(
    group_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    group = await group_service.archive_group(session, group)
    return await _serialize_group(session, group)


@router.post("/groups/{group_id}/unarchive")
async def unarchive_group(
    group_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    group = await _get_group_or_404(session, group_id)
    group = await group_service.unarchive_group(session, group)
    return await _serialize_group(session, group)


# Deliberately NOT behind the board_memory write switch (board_memory_gate):
# this is the operator's own "keep the result" in the Finish dialog, not a
# background second truth. The dialog treats any refusal as a failure, and
# with "delete everything" a skipped write would lose the result. Clean-up
# PR H removes the group tab and gates this route with it.
@router.post("/groups/{group_id}/memorize", status_code=status.HTTP_201_CREATED)
async def memorize_group_result(
    group_id: uuid.UUID,
    payload: MemorizeGroupPayload,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Store the result document as BoardMemory — the same store
    tasks use, so the same embedding applies.

    Deliberately a call of its own and not an appendage of deleting: an
    insight should be able to outlive its working material.
    """
    group = await _get_group_or_404(session, group_id)
    content = await group_service.read_result_document(group)
    if not content.strip():
        raise HTTPException(
            status_code=422, detail="There is no result yet to adopt"
        )

    memory = BoardMemory(
        title=(payload.title or group.name or "Gruppen-Ergebnis")[:200],
        # The goal moves along: without the question the answer cannot be placed
        # in half a year — and the embedding finds it less well.
        content=f"# {group.name}\n\n**Ziel:** {group.goal}\n\n---\n\n{content}",
        tags=list(payload.tags),
        source="group",
        memory_type=payload.memory_type,
        auto_generated=True,
    )
    session.add(memory)
    await session.commit()
    await session.refresh(memory)

    # Embed best effort: the entry is already in the database, a
    # failed embedding service must not take it away again.
    # index_memory takes care of retries itself.
    try:
        await index_memory(memory)
    except Exception as exc:  # pragma: no cover - network/service edge case
        logger.warning("Embedding the group result %s failed: %s", memory.id, exc)

    return {"memory_id": str(memory.id), "title": memory.title}


@router.delete("/groups/{group_id}")
async def delete_group(
    group_id: uuid.UUID,
    scope: str = "all",
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """`scope=chat` deletes only the history (result stays), `scope=all` everything.

    Two response shapes, because two things come back: with `chat` the
    group still exists, with `all` it no longer does.
    """
    if scope not in ("all", "chat"):
        raise HTTPException(status_code=422, detail="scope muss 'all' oder 'chat' sein")
    group = await _get_group_or_404(session, group_id)
    try:
        if scope == "chat":
            group = await group_service.delete_group_chat(session, group)
            await broadcast(
                RedisKeys.group_events(str(group.id)),
                "group.group_changed",
                {"group_id": str(group.id), "reason": "chat_deleted"},
            )
            return await _serialize_group(session, group)
        await group_service.delete_group_completely(session, group)
    except GroupRunningError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return Response(status_code=status.HTTP_204_NO_CONTENT)
