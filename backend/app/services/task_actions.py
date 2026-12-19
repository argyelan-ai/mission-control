"""Task action services — an operator comments on a task or posts on its
thread (ADR-115 build order, PR 1; action A5 of the voice plan).

The logic that lived inline in ``routers/tasks.py``; the routes keep auth
(``require_user``) and call these functions with the logged-in user. Errors
are ``HTTPException`` with the route's status and detail, so a route passes
them through unchanged and another caller (the voice executor, ADR-115)
reads the same status.
"""
from __future__ import annotations

import uuid
from typing import Any

from fastapi import HTTPException
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.task import Task, TaskComment
from app.services.activity import emit_event


async def add_task_comment(
    session: AsyncSession, user: Any, board_id: uuid.UUID, task_id: uuid.UUID, **fields: Any,
) -> TaskComment:
    """Write a comment on a task of the board and log ``task.commented``.

    ``fields`` are the comment's columns (``content``, ``author_type``,
    ``author_agent_id``, ``comment_type``). The comment row is the delivery
    channel to the agent (poll pulls new comments), so nothing else is sent.
    An operator comment on a task parked ``waiting`` on a blocking question
    is the answer to it."""
    task = await session.get(Task, task_id)
    if not task or task.board_id != board_id:
        raise HTTPException(status_code=404, detail="Task not found")

    comment = TaskComment(task_id=task_id, **fields)
    session.add(comment)
    await session.commit()
    await session.refresh(comment)

    await emit_event(
        session,
        "task.commented",
        f"Comment on {task.title}",
        board_id=board_id,
        task_id=task_id,
    )

    # Phase 29: TaskComment is the canonical delivery channel for cli-bridge / host
    # / claude-code runtimes. poll.sh pulls new_comments[] on next iteration. No
    # additional gateway notify needed — the TaskComment write above is sufficient.

    # A task parked `waiting` on a blocking question gets no comments delivered
    # — an operator comment there is the answer (backstop for the Reply button).
    if comment.author_type == "user":
        from app.services.messaging import answer_by_operator_comment
        await answer_by_operator_comment(
            session, task,
            actor_user_id=user.id,
            actor_label=user.preferred_name or user.name,
        )
        await session.refresh(comment)

    return comment


async def post_task_thread_message(
    session: AsyncSession,
    user: Any,
    task_id: uuid.UUID,
    *,
    body: str,
    message_type: str = "message",
    reply_to: uuid.UUID | None = None,
) -> dict[str, Any]:
    """Post an operator message on a task's thread: ``{message_id,
    thread_id, task_status}``.

    If ``reply_to`` points at an open question, its awaiting flag clears.
    When that answer empties the thread's open blocking questions and the
    task was parked ``waiting``, the task is resumed waiting → in_progress.
    The answer reaches the agent through the existing poll delivery."""
    from app.services.messaging import (
        answer_clears_awaiting,
        ensure_task_thread,
        post_message,
    )

    task = await session.get(Task, task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    thread = await ensure_task_thread(session, task)

    message = await post_message(
        session,
        thread_id=thread.id,
        sender_type="user",
        message_type=message_type,
        body=body,
        reply_to=reply_to,
    )

    if reply_to is not None:
        await answer_clears_awaiting(session, message)

        # Resume (session-alive case): only a BLOCKING question parks the task
        # as `waiting`, so only open blocking questions hold the resume. Once
        # no open blocking question remains, transition back to in_progress
        # explicitly (VALID_TRANSITIONS + event) — open non-blocking questions
        # never gate the resume. Parking via dispatch-death is Task 9's concern.
        from app.services.messaging import resume_task_after_answer
        await resume_task_after_answer(
            session, task, thread, changed_by="user",
            actor_user_id=user.id,
            actor_label=user.preferred_name or user.name,
        )
    return {
        "message_id": str(message.id),
        "thread_id": str(thread.id),
        "task_status": task.status,
    }
