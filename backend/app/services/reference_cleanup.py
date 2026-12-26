"""Reference file cleanup (ADR-053) - called by the delete endpoints.

Deletes rows + files together; errors never block the entity delete.
"""

import logging
import os
import uuid
from datetime import datetime

from sqlalchemy import or_
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.reference_file import ReferenceFile
from app.services.fs_roots import mc_home

logger = logging.getLogger("mc.references")

#: ``uploaded_by`` of a file that was put there for a message by chat
#: (``routers/chat_commands.py``): not sent yet, and named by a message.
#: Files of today's view say ``chat``. It keeps no list of what it has sent,
#: so nothing here ever picks one of those.
CHAT_DRAFT, CHAT_SENT = "chat-draft", "chat-sent"


async def delete_unsent_chat_files(session: AsyncSession, *, before: datetime) -> int:
    """Files uploaded for a message that no message has named since. Commits."""
    refs = (await session.exec(select(ReferenceFile).where(
        ReferenceFile.uploaded_by == CHAT_DRAFT, ReferenceFile.created_at < before,
    ).with_for_update(skip_locked=True))).all()
    gone = await delete_reference_rows(session, refs)
    await session.commit()
    await remove_files(session)
    return gone


async def delete_references_for(
    session: AsyncSession,
    *,
    task_id: uuid.UUID | None = None,
    project_id: uuid.UUID | None = None,
    agent_id: uuid.UUID | None = None,
    place_id: uuid.UUID | None = None,
) -> int:
    """Delete the references of EXACTLY ONE owner (task/project/agent/place).
    An agent's are only its own: the files of a chat with a place of its own
    are the place's, also when the chat was begun on that agent."""
    owners = [x for x in (task_id, project_id, agent_id, place_id) if x is not None]
    if len(owners) != 1:
        return 0
    if task_id is not None:
        cond = ReferenceFile.task_id == task_id
    elif project_id is not None:
        cond = ReferenceFile.project_id == project_id
    elif place_id is not None:
        cond = ReferenceFile.place_id == place_id
    else:
        cond = ReferenceFile.agent_id == agent_id
    return await delete_reference_rows(session, await _owned(session, cond))


async def _owned(session: AsyncSession, cond) -> list[ReferenceFile]:
    """The rows of one owner, each locked and asked again once it is held: a
    first message of a chat with a place of its own may take a draft over
    meanwhile (``chat_messages._take_over_drafts``), and then it is the
    place's. Row by row in the order of their ids, as every file row lock is
    taken, and before the file locks of :func:`delete_reference_rows`, as
    ``chat_attachments._sent_by_chat`` does: no two of these wait for each
    other."""
    ids = (await session.exec(select(ReferenceFile.id).where(cond))).all()
    out = []
    for file_id in sorted(ids):
        ref = (await session.exec(select(ReferenceFile).where(ReferenceFile.id == file_id, cond)
                                  .with_for_update().execution_options(populate_existing=True))).first()
        if ref is not None:
            out.append(ref)
    return out


async def delete_references_for_tasks(
    session: AsyncSession, task_ids: list[uuid.UUID], *, project_id: uuid.UUID | None = None,
) -> int:
    """Bulk variant for project cascades (tasks are deleted via SQL): the
    files of these tasks, and with ``project_id`` the project's own, in ONE
    pass. Rows first, then file locks, as :func:`delete_references_for`
    does: a task's delete and its project's delete at once never wait for
    each other, also when a project file and a task file share a path."""
    conds = []
    if task_ids:
        conds.append(ReferenceFile.task_id.in_(task_ids))  # type: ignore[union-attr]
    if project_id is not None:
        conds.append(ReferenceFile.project_id == project_id)
    if not conds:
        return 0
    return await delete_reference_rows(session, await _owned(session, or_(*conds)))


async def delete_reference_rows(session: AsyncSession, refs) -> int:
    """The rows go. A file goes with the last row that names it, but only
    after the commit: the caller calls :func:`remove_files` then."""
    from app.models.file_index import FileIndexEntry
    from app.services.reference_ingest import lock_file

    paths = sorted({ref.rel_path for ref in refs})
    for path in paths:  # always in one order: two of these never wait for each other
        await lock_file(session, path)
    going = {ref.id for ref in refs}
    # Their copies in an agent's working folder (ADR-119) go after the commit too.
    session.info.setdefault(_SHELVED, set()).update(
        (ref.agent_id, ref.place_id, ref.id) for ref in refs if ref.agent_id or ref.place_id)
    index = []
    for path in paths:
        rows = (await session.exec(select(ReferenceFile.id).where(ReferenceFile.rel_path == path))).all()
        if set(rows) - going:
            continue
        session.info.setdefault(_UNNAMED, set()).add(path)
        # Clear the index row too - its task_id FK would otherwise block the task
        # delete (live smoke finding 04.07.).
        index += (await session.exec(
            select(FileIndexEntry).where(
                FileIndexEntry.root_key == "references",
                FileIndexEntry.rel_path == path,
            )
        )).all()
    for row in [*index, *refs]:
        await session.delete(row)
    return len(refs)


#: ``session.info``: files whose last row this session has deleted.
_UNNAMED = "reference_files_unnamed"
#: ``session.info``: (agent id, place id, file id) of rows this session has deleted.
_SHELVED = "reference_files_shelved"


async def remove_files(session: AsyncSession) -> None:
    """After the commit of :func:`delete_reference_rows`, never before: a
    transaction that fails keeps its rows, and they need their files. Looked
    up once more under the file's lock, because somebody may have uploaded the
    same file since. Never raises; a file that stays harms nobody. Commits."""
    from app.services.reference_ingest import lock_file

    await _take_copies_away(session)
    root = os.path.realpath(str(mc_home() / "references"))
    for path in sorted(session.info.pop(_UNNAMED, ())):
        try:
            await lock_file(session, path)
            named = (await session.exec(select(ReferenceFile.id).where(ReferenceFile.rel_path == path).limit(1))).first()
            target = os.path.realpath(os.path.join(root, path))
            if named is None and target.startswith(root + os.sep) and os.path.isfile(target):
                os.remove(target)
            await session.commit()
        except Exception:  # noqa: BLE001
            logger.warning("Reference file could not be deleted: %s", path, exc_info=True)
            await session.rollback()


async def _take_copies_away(session: AsyncSession) -> None:
    """The copies of deleted rows in their agent's working folder, or their
    place's (ADR-121). Only for a row that is really gone: a failed
    transaction keeps its rows."""
    from app.models.agent import Agent
    from app.models.chat_record import Chat
    from app.services import chat_attachment_shelf
    from app.services.chat_place import program_for

    shelved = sorted(session.info.pop(_SHELVED, ()), key=str)
    for agent_id, place_id, file_id in shelved:
        try:
            if await session.get(ReferenceFile, file_id) is not None:
                continue
            if place_id is not None:
                chat = (await session.exec(select(Chat).where(Chat.place_id == place_id))).first()
                agent = program_for(chat) if chat is not None else None
            else:
                agent = await session.get(Agent, agent_id)
            if agent is not None:
                chat_attachment_shelf.take_away(agent, [file_id])
        except Exception:  # noqa: BLE001 — a copy that stays harms nobody
            logger.warning("Copy of reference %s could not be removed", file_id, exc_info=True)
