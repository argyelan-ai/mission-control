"""Reference file cleanup (ADR-053) - called by the delete endpoints.

Deletes rows + files together; errors never block the entity delete.
"""

import logging
import os
import uuid
from datetime import datetime

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.reference_file import ReferenceFile
from app.services.fs_roots import mc_home

logger = logging.getLogger("mc.references")

#: ``uploaded_by`` of a file of a chat message (today's view, and every file
#: a message has named), and of one that was put there for a message that was
#: not sent yet (``routers/chat_commands.py``). Only the second kind is ever
#: cleaned up by age: today's view keeps no list of what it has sent.
CHAT_FILE, CHAT_DRAFT = "chat", "chat-draft"


async def delete_unsent_chat_files(session: AsyncSession, *, before: datetime) -> int:
    """Files uploaded for a message that no message has named since. Commits."""
    refs = (await session.exec(select(ReferenceFile).where(
        ReferenceFile.uploaded_by == CHAT_DRAFT, ReferenceFile.created_at < before,
    ).with_for_update(skip_locked=True))).all()
    gone = await _delete_rows(session, refs)
    await session.commit()
    return gone


async def delete_references_for(
    session: AsyncSession,
    *,
    task_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
) -> int:
    """Delete the references of EXACTLY ONE owner (task/project/agent)."""
    owners = [x for x in (task_id, project_id, agent_id) if x is not None]
    if len(owners) != 1:
        return 0
    if task_id is not None:
        cond = ReferenceFile.task_id == task_id
    elif project_id is not None:
        cond = ReferenceFile.project_id == project_id
    else:
        cond = ReferenceFile.agent_id == agent_id
    refs = (await session.exec(select(ReferenceFile).where(cond))).all()
    return await _delete_rows(session, refs)


async def delete_references_for_tasks(
    session: AsyncSession, task_ids: list[uuid.UUID]
) -> int:
    """Bulk variant for project cascades (tasks are deleted via SQL)."""
    if not task_ids:
        return 0
    refs = (await session.exec(
        select(ReferenceFile).where(ReferenceFile.task_id.in_(task_ids))  # type: ignore[union-attr]
    )).all()
    return await _delete_rows(session, refs)


async def _delete_rows(session: AsyncSession, refs) -> int:
    """The rows go; a file goes with the last row that names it."""
    from app.models.file_index import FileIndexEntry
    from app.services.reference_ingest import lock_file

    root = os.path.realpath(str(mc_home() / "references"))
    paths = sorted({ref.rel_path for ref in refs})
    for path in paths:  # always in one order: two of these never wait for each other
        await lock_file(session, path)
    going = {ref.id for ref in refs}
    needed, index = set(), []
    for path in paths:
        rows = (await session.exec(select(ReferenceFile.id).where(ReferenceFile.rel_path == path))).all()
        if set(rows) - going:
            needed.add(path)
            continue
        # Clear the index row too - its task_id FK would otherwise block the task
        # delete (live smoke finding 04.07.).
        index += (await session.exec(
            select(FileIndexEntry).where(
                FileIndexEntry.root_key == "references",
                FileIndexEntry.rel_path == path,
            )
        )).all()
    for path in paths:
        target = os.path.realpath(os.path.join(root, path))
        if path not in needed and target.startswith(root + os.sep) and os.path.isfile(target):
            try:
                os.remove(target)
            except OSError:
                logger.warning("Reference file could not be deleted: %s", target)
    for row in [*index, *refs]:
        await session.delete(row)
    return len(refs)
