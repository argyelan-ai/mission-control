"""Telegram forum topic <-> MC thread mapping + lifecycle service.

A Telegram topic (message_thread_id) maps 1:1 to an MC thread. These
tests run without network: the Telegram client is injected and faked. The
live facts (27.07., measured on the production bot) are pinned down here:
createForumTopic/editForumTopic/deleteForumTopic work in a private chat,
closeForumTopic does NOT, and `not a forum` must degrade cleanly instead of raising.
"""
import uuid

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.task import Task
from app.models.thread import Thread


async def _task_thread(async_session: AsyncSession, title: str = "Recherche") -> Thread:
    """A task thread as ensure_task_thread creates it (task + kind='task')."""
    task = Task(board_id=uuid.uuid4(), title=title)
    async_session.add(task)
    await async_session.commit()
    await async_session.refresh(task)

    thread = Thread(kind="task", task_id=task.id)
    async_session.add(thread)
    await async_session.commit()
    await async_session.refresh(thread)
    return thread


# ── DB foundation: the 1:1 mapping is unique ────────────────────────────
#
# The constraint is in the SQLModel model AND in the migration. If it is only in
# the migration, the test builds its table from the model without it and proves
# nothing (exactly this error happened in PR #171). Hence: the test must hit the
# constraint on the model-built table.

@pytest.mark.asyncio
async def test_double_topic_assignment_is_rejected_by_the_database(async_session: AsyncSession):
    a = await _task_thread(async_session, "A")
    b = await _task_thread(async_session, "B")

    a.telegram_topic_id = 4242
    async_session.add(a)
    await async_session.commit()

    b.telegram_topic_id = 4242  # dasselbe Thema an zwei Threads -> verboten
    async_session.add(b)
    with pytest.raises(IntegrityError):
        await async_session.commit()
    await async_session.rollback()


@pytest.mark.asyncio
async def test_many_threads_may_have_no_topic(async_session: AsyncSession):
    """NULL is not a value in the sense of UNIQUE — any number of threads without a topic."""
    await _task_thread(async_session, "A")
    await _task_thread(async_session, "B")
    await _task_thread(async_session, "C")

    rows = (await async_session.exec(select(Thread))).all()
    assert sum(1 for t in rows if t.telegram_topic_id is None) == 3


# ── Faked Telegram client (no network) ──────────────────────────────

from app.services.telegram_topics import (  # noqa: E402
    GENERAL_TOPIC_ID,
    TELEGRAM_TOPIC_NAME_MAX,
    TelegramNotAForumError,
    TelegramRateLimitError,
    TelegramTopicError,
    ensure_topic_for_thread,
    mark_topic_done,
    purge_old_topics,
)


class FakeForumClient:
    """Records calls and can raise errors on demand — replaces the network."""

    def __init__(self, *, next_id: int = 100, create_raises: Exception | None = None,
                 edit_raises: Exception | None = None, delete_raises: Exception | None = None):
        self.created: list[str] = []
        self.edited: list[tuple[int, str]] = []
        self.deleted: list[int] = []
        self._next_id = next_id
        self._create_raises = create_raises
        self._edit_raises = edit_raises
        self._delete_raises = delete_raises

    async def create_forum_topic(self, name: str) -> int:
        self.created.append(name)
        if self._create_raises is not None:
            raise self._create_raises
        tid = self._next_id
        self._next_id += 1
        return tid

    async def edit_forum_topic(self, message_thread_id: int, name: str) -> None:
        if self._edit_raises is not None:
            raise self._edit_raises
        self.edited.append((message_thread_id, name))

    async def delete_forum_topic(self, message_thread_id: int) -> None:
        if self._delete_raises is not None:
            raise self._delete_raises
        self.deleted.append(message_thread_id)


async def _dm_thread(async_session: AsyncSession) -> Thread:
    thread = Thread(kind="dm", agent_id=uuid.uuid4(), title="DM Boss")
    async_session.add(thread)
    await async_session.commit()
    await async_session.refresh(thread)
    return thread


# ── ensure_topic_for_thread ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_ensure_topic_creates_and_persists(async_session: AsyncSession):
    thread = await _task_thread(async_session, "Landing-Page")
    client = FakeForumClient(next_id=555)

    topic_id = await ensure_topic_for_thread(async_session, thread, client)

    assert topic_id == 555
    assert len(client.created) == 1
    await async_session.refresh(thread)
    assert thread.telegram_topic_id == 555


@pytest.mark.asyncio
async def test_ensure_topic_handles_unique_collision(async_session: AsyncSession):
    """Last resort (P2.2 review): if our commit fails on the unique constraint
    (uq_threads_telegram_topic_id) because another thread already holds this topic,
    ensure degrades cleanly instead of passing the IntegrityError through.

    In practice Telegram assigns globally unique IDs — here the
    collision is forced by the faked client handing out the same ID twice
    ausgibt: A belegt 500, B bekommt 500 -> Kollision an der DB."""
    a = await _task_thread(async_session, "A")
    b = await _task_thread(async_session, "B")

    assert await ensure_topic_for_thread(async_session, a, FakeForumClient(next_id=500)) == 500

    # B gets the same ID 500 from (faked) Telegram.
    colliding = FakeForumClient(next_id=500)
    result = await ensure_topic_for_thread(async_session, b, colliding)

    assert result is None, "no crash, B stays unmapped"
    await async_session.refresh(b)
    assert b.telegram_topic_id is None


@pytest.mark.asyncio
async def test_ensure_topic_is_idempotent(async_session: AsyncSession):
    thread = await _task_thread(async_session, "Recherche")
    client = FakeForumClient()

    first = await ensure_topic_for_thread(async_session, thread, client)
    second = await ensure_topic_for_thread(async_session, thread, client)

    assert first == second
    assert len(client.created) == 1, "second call must not create a second topic"


@pytest.mark.asyncio
async def test_ensure_topic_degrades_when_chat_not_a_forum(async_session: AsyncSession):
    """The chat only becomes a forum once the user creates the first topic.
    Before that Telegram returns `not a forum` — that must yield None, not raise."""
    thread = await _task_thread(async_session, "Recherche")
    client = FakeForumClient(create_raises=TelegramNotAForumError("the chat is not a forum"))

    topic_id = await ensure_topic_for_thread(async_session, thread, client)

    assert topic_id is None
    await async_session.refresh(thread)
    assert thread.telegram_topic_id is None, "no half state on degradation"


@pytest.mark.asyncio
async def test_ensure_topic_survives_rate_limit(async_session: AsyncSession):
    """HTTP 429 must not cause a crash — the thread simply stays unmapped."""
    thread = await _task_thread(async_session, "Recherche")
    client = FakeForumClient(create_raises=TelegramRateLimitError("Too Many Requests"))

    topic_id = await ensure_topic_for_thread(async_session, thread, client)

    assert topic_id is None
    await async_session.refresh(thread)
    assert thread.telegram_topic_id is None


@pytest.mark.asyncio
async def test_ensure_topic_survives_generic_error(async_session: AsyncSession):
    thread = await _task_thread(async_session, "Recherche")
    client = FakeForumClient(create_raises=TelegramTopicError("boom"))

    assert await ensure_topic_for_thread(async_session, thread, client) is None


@pytest.mark.asyncio
async def test_general_topic_is_never_created(async_session: AsyncSession):
    """The General topic (DM thread) has no ID of its own (reserved: 0) and
    is never created via the API — its messages go without message_thread_id."""
    thread = await _dm_thread(async_session)
    client = FakeForumClient()

    topic_id = await ensure_topic_for_thread(async_session, thread, client)

    assert topic_id == GENERAL_TOPIC_ID == 0
    assert client.created == [], "no createForumTopic may run for the General topic"
    await async_session.refresh(thread)
    assert thread.telegram_topic_id is None, "0 is not persisted — the thread has no topic of its own"


@pytest.mark.asyncio
async def test_topic_title_is_truncated_to_telegram_limit(async_session: AsyncSession):
    long_title = "L" * 300
    thread = await _task_thread(async_session, long_title)
    client = FakeForumClient()

    await ensure_topic_for_thread(async_session, thread, client)

    assert len(client.created) == 1
    assert len(client.created[0]) <= TELEGRAM_TOPIC_NAME_MAX


# ── mark_topic_done ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_mark_done_prefixes_check_once(async_session: AsyncSession):
    thread = await _task_thread(async_session, "Recherche")
    client = FakeForumClient()
    await ensure_topic_for_thread(async_session, thread, client)

    await mark_topic_done(async_session, thread, client)
    await mark_topic_done(async_session, thread, client)

    assert len(client.edited) == 2
    for _tid, name in client.edited:
        assert name.startswith("✓ ")
        assert not name.startswith("✓ ✓"), "the checkmark must never be set twice"


@pytest.mark.asyncio
async def test_mark_done_does_not_double_prefix_an_already_checked_title(async_session: AsyncSession):
    """Hits the strip line in telegram_topics.py (`base = title[len(PREFIX):]
    ...`) for real: if the title origin already carries a `✓ ` (e.g. an
    operator-set thread title or a repeated run), mark_done must not put a
    second checkmark in front.

    The existing idempotency test misses this line because it computes the title fresh
    from the task (`#<id> Recherche` never starts with `✓ `) — the
    reviewer could sabotage the line without any test turning red. This
    thread has no task/no project, its title IS already `✓ …`."""
    thread = Thread(kind="task", title="✓ Erledigt", telegram_topic_id=777)
    async_session.add(thread)
    await async_session.commit()
    await async_session.refresh(thread)
    client = FakeForumClient()

    await mark_topic_done(async_session, thread, client)

    assert len(client.edited) == 1
    _tid, name = client.edited[0]
    assert name == "✓ Erledigt", "exactly one checkmark — the strip line must take effect"


@pytest.mark.asyncio
async def test_mark_done_skips_threads_without_own_topic(async_session: AsyncSession):
    """Tasks that ran silently (no topic) and the General topic have nothing
    to rename."""
    silent = await _task_thread(async_session, "Still")
    general = await _dm_thread(async_session)
    client = FakeForumClient()

    await mark_topic_done(async_session, silent, client)   # telegram_topic_id is None
    await mark_topic_done(async_session, general, client)  # DM = Allgemein

    assert client.edited == []


# ── Parent-Kette: Tiefe vs. Zyklus (Task b410d705) ────────────────────────
#
# The same rule as in agent_task_status' cycle check: the limit is the
# set of visited tasks, not a depth number. These two cases are the
# control test for the old `_MAX_PARENT_DEPTH = 10`.

@pytest.mark.asyncio
async def test_topic_owner_walks_a_chain_deeper_than_the_old_cap(async_session: AsyncSession):
    """The owner is 14 steps up — beyond the old cap of 10.

    The old cap aborted after 10 steps and silently returned the own
    thread topic; with the set the climb runs through to the project. The
    return value tells the two apart: project instead of thread. Exactly this
    difference is the purpose of the change — without it the wrong topic would
    have gone unnoticed for years.
    """
    from app.models.board import Project
    from app.models.task import Task
    from app.services.telegram_topics import _resolve_topic_owner

    project = Project(board_id=uuid.uuid4(), name="Tiefes Projekt")
    async_session.add(project)
    await async_session.commit()
    await async_session.refresh(project)

    parent = None
    for level in range(15):
        task = Task(
            board_id=uuid.uuid4(),
            title=f"L{level}",
            parent_task_id=parent,
            project_id=project.id if level == 0 else None,
        )
        async_session.add(task)
        await async_session.commit()
        await async_session.refresh(task)
        parent = task.id

    thread = Thread(kind="task", task_id=parent)
    async_session.add(thread)
    await async_session.commit()
    await async_session.refresh(thread)

    owner = await _resolve_topic_owner(async_session, thread)

    assert owner is not thread, (
        "the climb must run 14 steps up to the project — "
        "a depth cap returns the own thread topic here"
    )
    assert owner.id == project.id


@pytest.mark.asyncio
async def test_topic_owner_terminates_on_a_preexisting_cycle(async_session: AsyncSession):
    """An already looping chain must not run endlessly and must not raise.

    `_seen` is the only barrier here — without it the while loop would run
    forever between the two nodes. The climb only assigns a display
    (it writes no edge), so the right reaction is the fallback to
    the thread topic instead of a rejection.
    """
    import asyncio

    from app.models.task import Task
    from app.services.telegram_topics import _resolve_topic_owner

    a = Task(board_id=uuid.uuid4(), title="A")
    async_session.add(a)
    await async_session.commit()
    await async_session.refresh(a)
    b = Task(board_id=uuid.uuid4(), title="B", parent_task_id=a.id)
    async_session.add(b)
    await async_session.commit()
    await async_session.refresh(b)
    # Damaged state that no endpoint produces: A -> B -> A.
    a.parent_task_id = b.id
    async_session.add(a)
    await async_session.commit()

    thread = Thread(kind="task", task_id=b.id)
    async_session.add(thread)
    await async_session.commit()
    await async_session.refresh(thread)

    owner = await asyncio.wait_for(
        _resolve_topic_owner(async_session, thread), timeout=10
    )

    assert owner is thread


# ── purge_old_topics ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_purge_deletes_old_closed_topics_and_nulls_the_id(async_session: AsyncSession):
    from datetime import datetime, timedelta

    thread = await _task_thread(async_session, "Alt")
    client = FakeForumClient()
    topic_id = await ensure_topic_for_thread(async_session, thread, client)
    thread.closed_at = datetime.utcnow() - timedelta(days=45)
    async_session.add(thread)
    await async_session.commit()

    purged = await purge_old_topics(async_session, client, older_than_days=30)

    assert purged == 1
    assert client.deleted == [topic_id]
    await async_session.refresh(thread)
    assert thread.telegram_topic_id is None


@pytest.mark.asyncio
async def test_purge_leaves_recent_and_open_topics_alone(async_session: AsyncSession):
    from datetime import datetime, timedelta

    recent = await _task_thread(async_session, "Neu")
    still_open = await _task_thread(async_session, "Offen")
    client = FakeForumClient()
    await ensure_topic_for_thread(async_session, recent, client)
    await ensure_topic_for_thread(async_session, still_open, client)
    recent.closed_at = datetime.utcnow() - timedelta(days=5)  # geschlossen, aber jung
    async_session.add(recent)
    await async_session.commit()

    purged = await purge_old_topics(async_session, client, older_than_days=30)

    assert purged == 0
    assert client.deleted == []
