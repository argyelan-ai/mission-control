"""Agent-scoped thread attachments — POST /api/v1/agent/threads/{id}/attachment.

The way back for files: an agent attaches a picture (mockup, screenshot) or
a file to a thread message — also in a group that has no task
and no chat mirror (ADR-075). Live finding 07.09.2026: both agents
of a brainstorm group answered "please send screenshots" with "technically
not possible", because `--vault-path` only serves the Slack/Telegram mirror
and `mc report --photo` requires a task.

Same trick as the operator upload in the sessions chat (routers/agent_chat.
post_chat_attachment, #330): the file is stored as an AGENT reference
(``reference_files.agent_id``) and the absolute path is returned. `mc msg
--attach` appends it as an ``[Anhang: <pfad>]`` line to the message — the
format the composer writes and the frontend turns into a tile. No
second storage location, no second protocol.

Own file instead of agent_scoped.py: small, testable on its own, and the big
router is being worked on in open PRs (avoiding conflicts).

Auth:  agent token, scope CHAT_WRITE — the same rule as for posting.
404:   thread missing OR agent is not part of it (no probing of other
       conversations, see thread_agent_may_write_to).
"""
from __future__ import annotations

import logging
import uuid

from fastapi import APIRouter, Depends, File, HTTPException, UploadFile, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.database import get_session
from app.models.agent import Agent
from app.scopes import Scope, require_scope
from app.services.reference_ingest import (
    ReferenceIngestError,
    ReferenceTooLargeError,
    is_image_reference,
    serialize_reference,
    store_reference,
)
from app.services.thread_scope import thread_agent_may_write_to

logger = logging.getLogger("mc.agent_thread_attachments")

router = APIRouter(prefix="/api/v1/agent", tags=["agent-thread-attachments"])


@router.post("/threads/{thread_id}/attachment", status_code=status.HTTP_201_CREATED)
async def agent_post_thread_attachment(
    thread_id: uuid.UUID,
    file: UploadFile = File(...),
    session: AsyncSession = Depends(get_session),
    agent: Agent = Depends(require_scope(Scope.CHAT_WRITE)),
):
    """Store a file for a thread message; returns the absolute path.

    First the permission, then the bytes: a stranger gets 404 before
    anything lands on disk. No type restriction and no
    file cap — like the operator upload: whether the reader can do anything
    with the file is its business; the files endpoint serves active content
    only as a download anyway.
    """
    thread = await thread_agent_may_write_to(session, agent, thread_id)
    if thread is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Thread not found or not yours.",
        )

    contents = await file.read()
    if not contents:
        raise HTTPException(status_code=422, detail="The file is empty.")

    try:
        ref = await store_reference(
            session,
            contents=contents,
            filename=file.filename or "",
            mime=file.content_type,
            agent_id=agent.id,
            uploaded_by="agent",
            allowed_mimes=None,
            max_files=None,
        )
    except ReferenceTooLargeError as exc:
        raise HTTPException(status_code=413, detail=str(exc))
    except ReferenceIngestError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    logger.info(
        "Thread attachment: %s stores %s (%d B) for thread %s",
        agent.name, ref.original_name, ref.size, thread.id,
    )
    return {
        "path": serialize_reference(ref)["abs_path"],
        "name": ref.original_name,
        "bytes": ref.size,
        "isImage": is_image_reference(ref.original_name),
        "root": "references",
        "subpath": ref.rel_path,
    }
