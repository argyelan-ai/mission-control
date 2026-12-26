"""ADR-053 on real Postgres: a task's delete and its project's delete at once.
Both take the file rows first and the file locks after, so neither waits for
the other for ever - also when a project file and a task file share a path."""
from __future__ import annotations

import asyncio
import uuid

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.board import Project
from app.models.reference_file import ReferenceFile
from app.routers import boards
from app.services import reference_cleanup
from tests.conftest import test_engine
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


def _session() -> AsyncSession:
    return AsyncSession(test_engine, expire_on_commit=False)


async def _project_with_a_task_file(make_board, make_task, *, project_file: bool):
    board = await make_board(slug=f"b-{uuid.uuid4().hex[:8]}")
    async with _session() as s:
        project = Project(board_id=board.id, name="P")
        s.add(project)
        await s.commit()
    task = await make_task(board.id, project_id=project.id)
    path = f"task/{uuid.uuid4().hex}/n.txt"
    rows = [ReferenceFile(task_id=task.id, original_name="n.txt", rel_path=path, mime="text/plain", size=1)]
    if project_file:  # the same content, so the same file on disk
        rows.append(ReferenceFile(project_id=project.id, original_name="n.txt", rel_path=path,
                                  mime="text/plain", size=1))
    async with _session() as s:
        s.add_all(rows)
        await s.commit()
    return board.id, project.id, task.id


async def _task_holds_its_rows(s: AsyncSession, task_id):
    """The first half of ``delete_references_for(task_id=...)``: its rows."""
    return await reference_cleanup._owned(s, ReferenceFile.task_id == task_id)


async def _task_finishes(s: AsyncSession, rows) -> None:
    await reference_cleanup.delete_reference_rows(s, rows)
    await s.flush()
    await s.commit()


async def _left(project_id, task_id) -> list:
    async with _session() as s:
        return (await s.exec(select(ReferenceFile).where(
            (ReferenceFile.task_id == task_id) | (ReferenceFile.project_id == project_id)))).all()


async def test_a_task_delete_and_its_projects_cascade_at_once(make_board, make_task):
    _board_id, project_id, task_id = await _project_with_a_task_file(make_board, make_task, project_file=False)

    async def cascade() -> int:
        async with _session() as s:
            gone = await reference_cleanup.delete_references_for_tasks(s, [task_id], project_id=project_id)
            await s.flush()
            await s.commit()
            return gone

    async with _session() as deleting_task:
        rows = await _task_holds_its_rows(deleting_task, task_id)
        assert len(rows) == 1
        project = asyncio.create_task(cascade())
        await asyncio.sleep(0.5)
        assert not project.done(), "it waits for the row the task's delete holds"
        await asyncio.wait_for(_task_finishes(deleting_task, rows), 10)
    assert await asyncio.wait_for(project, 10) == 0, "the row was gone when it had it"
    assert await _left(project_id, task_id) == []


async def test_a_task_delete_and_its_project_delete_sharing_a_file(make_board, make_task):
    board_id, project_id, task_id = await _project_with_a_task_file(make_board, make_task, project_file=True)

    async def delete_project() -> None:
        async with _session() as s:
            await boards.delete_project(board_id, project_id, session=s, current_user=None)

    async with _session() as deleting_task:
        rows = await _task_holds_its_rows(deleting_task, task_id)
        project = asyncio.create_task(delete_project())
        await asyncio.sleep(0.5)
        assert not project.done()
        await asyncio.wait_for(_task_finishes(deleting_task, rows), 10)
    await asyncio.wait_for(project, 10)
    assert await _left(project_id, task_id) == []
    async with _session() as s:
        assert await s.get(Project, project_id) is None
