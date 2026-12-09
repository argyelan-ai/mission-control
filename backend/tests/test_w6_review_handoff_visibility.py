"""W6 — no silent lingering + the closing line names the real reviewer.

(A) Since PR #504 `find_reviewer` deliberately returns `None` when no reviewer
    agent exists on the board — correct, see
    test_find_reviewer_board_lead_fallback.py. But all three callers of
    `handle_review_handoff` (agent_task_status.py, tasks.py,
    watchdog/task_monitor.py) discarded the return value: the card stayed
    unassigned in `review`, without a notice to anyone. The fix sits
    in `handle_review_handoff` itself (the one place all three
    share) instead of at each call site — the three tests below
    still exercise every real caller path, so that a refactor that
    rebuilds one of the three does not silently reopen the gap.

(B) PR #535 round 1/2 had `_notify_lead_on_completion` derive the reviewer
    identity from the most recent `comment_type="review"` comment,
    instead of taking the passed-through name — as a reaction to an
    incident in which the closing line named "Approved von Hermes" although
    Rex had reviewed. Round 3 reverts this: Rex himself had shown in
    round 1 that all three callers of
    `_notify_lead_on_completion` (execute_review_decision, the generic
    PATCH fallback in agent_task_status.py, system_finalize_task_done) pass
    through the agent actually acting, never an assignment — the
    premise of the heuristic does not exist. Round 2 instead patched the
    heuristic itself (a round anchor via `review_decided_at`), although
    the own investigation had already found no failure path. The incident of
    2026-09-13 that triggered PR #535 remains unexplained — see the
    corresponding paragraph in the PR. The tests below now check the
    opposite: the closing line ALWAYS names the passed-through name,
    regardless of who wrote a review comment last.
"""
import datetime as dt
import uuid
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.board import Board
from app.models.task import Task, TaskComment
from app.models.thread import Message
from app.utils import utcnow

from tests.conftest import test_engine


# ── Helpers ──────────────────────────────────────────────────────────────


async def _system_notify_comments(s: AsyncSession, task_id: uuid.UUID) -> list[TaskComment]:
    result = await s.exec(
        select(TaskComment).where(
            TaskComment.task_id == task_id,
            TaskComment.comment_type == "system_notify",
        )
    )
    return list(result.all())


async def _lead_dm_messages(s: AsyncSession, lead: Agent) -> list[Message]:
    from app.services.messaging import ensure_dm_thread
    thread = await ensure_dm_thread(s, lead)
    result = await s.exec(
        select(Message).where(Message.thread_id == thread.id).order_by(Message.seq)
    )
    return list(result.all())


# ── Part A: visible state for all three callers ───────────────────────────


@pytest.mark.asyncio
async def test_no_reviewer_visible_via_agent_patch_endpoint(make_board, make_agent, auth_client):
    """Caller 1: agent_task_status.py PATCH in_progress -> review."""
    board = await make_board(name="W6-Agent-Patch", slug=f"w6-a-{uuid.uuid4().hex[:6]}")
    lead = await make_agent(name="Lead", board_id=board.id, role="orchestrator", is_board_lead=True)
    dev = await make_agent(name="Dev", board_id=board.id, role="developer")
    # No agent with role="reviewer" or "rex"/"review" in the name.

    raw_token, token_hash = generate_agent_token()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        d = await s.get(Agent, dev.id)
        d.agent_token_hash = token_hash
        d.scopes = []
        s.add(d)

        task = Task(
            id=uuid.uuid4(), board_id=board.id, title="W6 Agent-Patch Task",
            status="in_progress", assigned_agent_id=dev.id,
        )
        s.add(task)
        await s.commit()
        await s.refresh(task)

        # Evidence-Guard + ADR-023-Pflichtreflexion vor Review.
        s.add(TaskComment(
            task_id=task.id, author_type="agent", author_agent_id=dev.id,
            comment_type="progress", content="Implementiert + getestet.",
        ))
        s.add(TaskComment(
            task_id=task.id, author_type="agent", author_agent_id=dev.id,
            comment_type="reflection",
            content=(
                "## Was wurde gemacht\nFeature X implementiert.\n\n"  # lang-de-ok: German production text
                "## Was hat funktioniert\nTests liefen sauber durch.\n\n"  # lang-de-ok: German production text
                "## Was war unklar\nNichts.\n\n"  # lang-de-ok: German production text
                "## Lesson für Agent-Memory\nKeine neue Lesson."  # lang-de-ok: German production text
            ),
        ))
        await s.commit()

    with (
        patch("app.services.activity.broadcast", new_callable=AsyncMock),
        patch("app.services.operations.get_system_mode", new_callable=AsyncMock, return_value="active"),
        patch("app.routers.agent_task_status.handle_review_pr_creation", new_callable=AsyncMock),
    ):
        resp = await auth_client.patch(
            f"/api/v1/agent/boards/{board.id}/tasks/{task.id}",
            json={"status": "review"},
            headers={"Authorization": f"Bearer {raw_token}"},
        )

    assert resp.status_code == 200, resp.text

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        notices = await _system_notify_comments(s, task.id)
        assert any("Kein Reviewer gefunden" in c.content for c in notices), (  # lang-de-ok: German production text
            "No visible system_notify comment when the reviewer is missing "
            "(caller: agent_task_status.py)"
        )

        lead_fresh = await s.get(Agent, lead.id)
        lead_msgs = await _lead_dm_messages(s, lead_fresh)
        assert any("Kein Reviewer gefunden" in m.body for m in lead_msgs), (  # lang-de-ok: German production text
            "Board lead was not informed by DM about the missing reviewer"
        )


@pytest.mark.asyncio
async def test_no_reviewer_visible_via_operator_patch_endpoint(make_board, make_agent, auth_client):
    """Caller 2: tasks.py PATCH (operator path) in_progress -> review."""
    board = await make_board(name="W6-Operator-Patch", slug=f"w6-o-{uuid.uuid4().hex[:6]}")
    await make_agent(name="Dev", board_id=board.id, role="developer")
    # No reviewer agent on the board.

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        task = Task(
            id=uuid.uuid4(), board_id=board.id, title="W6 Operator-Patch Task",
            status="in_progress",
        )
        s.add(task)
        await s.commit()
        await s.refresh(task)

    with patch("app.services.activity.broadcast", new_callable=AsyncMock):
        resp = await auth_client.patch(
            f"/api/v1/boards/{board.id}/tasks/{task.id}",
            json={"status": "review"},
        )

    assert resp.status_code == 200, resp.text

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        notices = await _system_notify_comments(s, task.id)
        assert any("Kein Reviewer gefunden" in c.content for c in notices), (  # lang-de-ok: German production text
            "No visible system_notify comment when the reviewer is missing "
            "(caller: tasks.py operator PATCH)"
        )


@pytest.mark.asyncio
async def test_no_reviewer_visible_via_watchdog_phase_completion(make_board, make_agent, session):
    """Caller 3: watchdog/task_monitor.py — phase-complete fallback without a board lead."""
    import fakeredis.aioredis
    from app.services.watchdog.task_monitor import TaskMonitorMixin
    from app.models.board import Project

    board = await make_board(name="W6-Watchdog", slug=f"w6-w-{uuid.uuid4().hex[:6]}")
    # Deliberately NO board lead on this board -> legacy Rex handoff branch.
    # Deliberately NO reviewer agent -> handle_review_handoff returns None.

    project = Project(
        id=uuid.uuid4(), board_id=board.id, name="W6 Projekt",
        status="active", project_type="feature",
    )
    session.add(project)
    await session.commit()
    await session.refresh(project)

    parent = Task(
        id=uuid.uuid4(), board_id=board.id, project_id=project.id,
        title="W6 Phase", status="in_progress", sort_order=1,
        parent_task_id=None,
    )
    session.add(parent)
    await session.commit()
    await session.refresh(parent)

    sub = Task(
        id=uuid.uuid4(), board_id=board.id, project_id=project.id,
        parent_task_id=parent.id, title="W6 Sub", status="done",
    )
    session.add(sub)
    await session.commit()

    fake_server = fakeredis.aioredis.FakeServer()
    fake_redis = fakeredis.aioredis.FakeRedis(server=fake_server, decode_responses=True)

    async def _get_redis():
        return fake_redis

    monitor = TaskMonitorMixin()
    with (
        patch("app.services.watchdog.task_monitor.get_redis", _get_redis),
        patch("app.services.watchdog.task_monitor.emit_event", new_callable=AsyncMock),
        patch("app.services.activity.broadcast", new_callable=AsyncMock),
    ):
        await monitor._check_phase_completions(session)

    await session.refresh(parent)
    assert parent.status == "review"

    notices = await _system_notify_comments(session, parent.id)
    assert any("Kein Reviewer gefunden" in c.content for c in notices), (  # lang-de-ok: German production text
        "No visible system_notify comment when the reviewer is missing "
        "(caller: watchdog task_monitor.py, no-board-lead fallback)"
    )


# ── Teil B: Abschlusszeile nennt IMMER den durchgereichten Namen ─────────


@pytest.mark.asyncio
async def test_completion_line_names_the_approver_after_a_request_changes_round():
    """Constellation (a) of the definition of done: Rex rejects in round 1
    (request_changes, one comment_type="review" comment), Hermes approves in
    round 2 (approval = a second comment_type="review" comment,
    author=Hermes). The closing line must name Hermes.

    If one reintroduces the derivation from the review comment that was
    reverted in round 1/2, this test STILL passes — Hermes' own
    comment is the most recent one, after all. The derivation does not show here,
    because its premise (the card is reassigned) never occurs, according to
    Rex's own investigation: the passed-through name AND the most recent
    comment author are always the same person in the real flow. The
    actual proof that the derivation is gone comes from the next
    constellation below.
    """
    from app.services.task_lifecycle import _notify_lead_on_completion

    board_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    rex_id = uuid.uuid4()
    hermes_id = uuid.uuid4()
    task_id = uuid.uuid4()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(id=board_id, name="W6-Konstellation-A", slug=f"w6-ka-{uuid.uuid4().hex[:6]}"))
        s.add(Agent(
            id=lead_id, name="Lead", role="orchestrator",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            is_board_lead=True, scopes=["tasks:read"],
        ))
        s.add(Agent(
            id=rex_id, name="Rex", role="reviewer",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            scopes=["tasks:read"],
        ))
        s.add(Agent(
            id=hermes_id, name="Hermes", role="reviewer",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            scopes=["tasks:read"],
        ))
        s.add(Task(
            id=task_id, board_id=board_id, title="Request-Changes dann Freigabe",
            status="done", assigned_agent_id=hermes_id, callback_agent_id=lead_id,
            review_decision="approved", review_decided_at=utcnow(),
        ))
        # Round 1: Rex rejects.
        s.add(TaskComment(
            task_id=task_id, author_type="agent", author_agent_id=rex_id,
            comment_type="review", content="not ship-ready — Blocker in foo.py:12",
            created_at=utcnow() - dt.timedelta(hours=2),
        ))
        # Round 2: Hermes approves.
        s.add(TaskComment(
            task_id=task_id, author_type="agent", author_agent_id=hermes_id,
            comment_type="review", content="LGTM, approved.",
        ))
        await s.commit()

        task = await s.get(Task, task_id)
        with patch("app.database.engine", test_engine):
            await _notify_lead_on_completion(s, task, board_id, "Hermes")

        lead = await s.get(Agent, lead_id)
        lead_msgs = await _lead_dm_messages(s, lead)
        assert len(lead_msgs) == 1
        assert "Approved von Hermes" in lead_msgs[0].body
        assert "Approved von Rex" not in lead_msgs[0].body


@pytest.mark.asyncio
async def test_completion_line_names_the_approver_without_a_new_review_comment():
    """Constellation (b) of the definition of done: Rex holds in round 1
    (`hold` — writes a comment_type="review" comment). Afterwards
    Hermes closes via PATCH review->done (agent_task_status.py's
    generic fallback, no new TaskComment). `_notify_lead_on_completion`
    gets `reviewer_name="Hermes"` passed through — exactly the agent that
    made the PATCH request (agent_task_status.py:2369, `agent.name`).

    This is the constellation where the reverted derivation
    actually failed: the only existing review comment
    comes from Rex (hold), `task.review_decided_at` still sits on Rex's
    hold timestamp (this test deliberately does not change it — it tests
    `_notify_lead_on_completion` in isolation, regardless of whether the
    calling PATCH path updates `review_decided_at` itself; see
    test_patch_review_to_done_after_hold_corrects_stale_review_decision
    for the data correctness of this field).

    Sabotage probe: re-insert the lookup block removed in round 1/2 (picking the
    most recent comment_type="review" comment in
    `_notify_lead_on_completion`, task_lifecycle.py) — it
    finds Rex's hold comment (sits exactly on `review_decided_at`, so it also
    satisfies a `>=` round filter) and wrongly reports
    "Approved von Rex". Verified locally: with the block reintroduced this
    test fails (assert "Approved von Hermes" ... is then False,
    "Approved von Rex" shows up instead).
    """
    from app.services.task_lifecycle import _notify_lead_on_completion

    board_id = uuid.uuid4()
    lead_id = uuid.uuid4()
    rex_id = uuid.uuid4()
    hermes_id = uuid.uuid4()
    task_id = uuid.uuid4()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(id=board_id, name="W6-Konstellation-B", slug=f"w6-kb-{uuid.uuid4().hex[:6]}"))
        s.add(Agent(
            id=lead_id, name="Lead", role="orchestrator",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            is_board_lead=True, scopes=["tasks:read"],
        ))
        s.add(Agent(
            id=rex_id, name="Rex", role="reviewer",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            scopes=["tasks:read"],
        ))
        s.add(Agent(
            id=hermes_id, name="Hermes", role="reviewer",
            board_id=board_id, agent_token_hash=generate_agent_token()[1],
            scopes=["tasks:read"],
        ))
        hold_at = utcnow()
        s.add(Task(
            id=task_id, board_id=board_id, title="Hold dann PATCH review->done",
            status="done", assigned_agent_id=rex_id, callback_agent_id=lead_id,
            review_decision="hold", review_decided_at=hold_at,
        ))
        s.add(TaskComment(
            task_id=task_id, author_type="agent", author_agent_id=rex_id,
            comment_type="review", content="hold — brauche mehr Kontext.",
            created_at=hold_at,
        ))
        await s.commit()

        task = await s.get(Task, task_id)
        with patch("app.database.engine", test_engine):
            await _notify_lead_on_completion(s, task, board_id, "Hermes", reviewed=True)

        lead = await s.get(Agent, lead_id)
        lead_msgs = await _lead_dm_messages(s, lead)
        assert len(lead_msgs) == 1
        assert "Approved von Hermes" in lead_msgs[0].body, (
            f"Closing line does not name the actual approver Hermes: {lead_msgs[0].body!r}"
        )
        assert "Approved von Rex" not in lead_msgs[0].body, (
            "Rex (hold, round 1) was wrongly named as the approver"
        )


@pytest.mark.asyncio
async def test_patch_review_to_done_after_hold_corrects_stale_review_decision(
    make_board, make_agent, auth_client,
):
    """Standalone data correctness (Rex's one-line fix, independent of
    the closing line): after `hold`, `task.review_decision="hold"`
    stays on the card. A plain approval via PATCH review->done (without the
    dedicated POST .../review endpoint) must still correct this state to
    "approved" — the old fallback condition
    (`task.review_decision is None`) no longer applied after a `hold`,
    because review_decision was then already "hold" instead of None.

    Sabotage probe: re-insert the `and task.review_decision is None` condition in
    agent_task_status.py — review_decision stays "hold"
    and this test fails.
    """
    from app.auth import generate_agent_token
    from app.services.task_lifecycle import execute_review_decision

    board = await make_board(name="W6-Stale-Decision", slug=f"w6-sd-{uuid.uuid4().hex[:6]}")
    rex = await make_agent(name="Rex", board_id=board.id, role="reviewer")
    hermes = await make_agent(name="Hermes", board_id=board.id, role="reviewer")

    raw_token, token_hash = generate_agent_token()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        h = await s.get(Agent, hermes.id)
        h.agent_token_hash = token_hash
        h.scopes = []
        s.add(h)

        task = Task(
            id=uuid.uuid4(), board_id=board.id, title="W6 Hold dann PATCH-Approve",
            status="review", assigned_agent_id=rex.id,
        )
        s.add(task)
        await s.commit()
        await s.refresh(task)
        task_id = task.id

        rex_agent = await s.get(Agent, rex.id)
        with (
            patch("app.utils.create_tracked_task"),
            patch("app.services.task_lifecycle.emit_event", new_callable=AsyncMock),
        ):
            await execute_review_decision(
                s, task, board.id, "hold", "hold — brauche mehr Kontext.",
                actor_agent=rex_agent,
            )
        await s.commit()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        pre_patch = await s.get(Task, task_id)
        assert pre_patch.review_decision == "hold"
        stale_decided_at = pre_patch.review_decided_at

    with (
        patch("app.services.activity.broadcast", new_callable=AsyncMock),
        patch("app.services.operations.get_system_mode", new_callable=AsyncMock, return_value="active"),
        patch("app.routers.agent_task_status.handle_review_pr_creation", new_callable=AsyncMock),
    ):
        resp = await auth_client.patch(
            f"/api/v1/agent/boards/{board.id}/tasks/{task_id}",
            json={"status": "done"},
            headers={"Authorization": f"Bearer {raw_token}"},
        )
    assert resp.status_code == 200, resp.text

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        after_patch = await s.get(Task, task_id)
        assert after_patch.status == "done"
        assert after_patch.review_decision == "approved", (
            f"review_decision stayed at the hold state: {after_patch.review_decision!r}"
        )
        assert after_patch.review_decided_at is not None
        assert after_patch.review_decided_at > stale_decided_at, (
            "review_decided_at was not updated to the PATCH time"
        )


@pytest.mark.asyncio
async def test_no_reviewer_notice_survives_lead_dm_failure(make_board, make_agent, auth_client):
    """W2 (Rex review 09a860f6): the durable system_notify comment must
    outlive a failing best-effort DM to the Board Lead — `_notify_no_reviewer_
    found` commits the comment BEFORE attempting the DM, wrapped so a raise
    from `post_message` can't roll anything back or bubble up. Correctly
    built already (per Rex's own probe); this locks the behavior in with a
    test so a later refactor that moves the commit after the DM attempt
    doesn't regress silently.

    Sabotage-Probe: moving `await session.commit()` (task_lifecycle.py,
    `_notify_no_reviewer_found`) to AFTER the DM try/except block turns this
    red — 0 system_notify comments once `post_message` raises.
    """
    board = await make_board(name="W2 DM Failure Board", slug=f"w2-dm-fail-{uuid.uuid4().hex[:6]}")
    lead = await make_agent(name="Lead", board_id=board.id, role="orchestrator", is_board_lead=True)
    dev = await make_agent(name="Dev", board_id=board.id, role="developer")

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        task = Task(
            board_id=board.id, title="Probe DM-Ausfall",
            status="in_progress", assigned_agent_id=dev.id,
        )
        s.add(task)
        await s.commit()
        await s.refresh(task)
        task_id = task.id

    with patch("app.services.messaging.post_message", side_effect=RuntimeError("DM-Transport down")), \
         patch("app.services.activity.broadcast", new_callable=AsyncMock):
        resp = await auth_client.patch(
            f"/api/v1/boards/{board.id}/tasks/{task_id}",
            json={"status": "review"},
        )
    assert resp.status_code == 200, resp.text

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        refreshed = await s.get(Task, task_id)
        assert refreshed.status == "review"
        notices = await _system_notify_comments(s, task_id)
        assert len(notices) == 1, (
            "The durable system_notify comment no longer survives a DM outage"
        )
        assert "Kein Reviewer gefunden" in notices[0].content
