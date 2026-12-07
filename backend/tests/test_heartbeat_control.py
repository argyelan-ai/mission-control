"""Fix 3 (omp stop-signal) — heartbeat control channel tests.

agent_heartbeat gains a `control` object: {"interrupt": "hard"|"soft",
"reason": str}. The omp-bridge heartbeater reads it while a native-TUI turn
is running and interrupts the run (hard) or nudges+continues (soft).

Triggers (hard):
  - run_control == "stopped"  (operator Stop-Knopf)
  - task status "blocked" by a FOREIGN actor (user/lead), i.e. the newest
    blocker/handoff comment of the blocked episode is NOT authored by the
    agent itself.
Trigger (soft):
  - unread blocker/handoff comments beyond the agent's comment cursor.
Non-triggers:
  - the agent's OWN block (self `mc blocked`) must NOT interrupt.
  - a plain `message` comment must NOT interrupt.
No-control: a heartbeat on an agent with no active task carries NO `control`
key (legacy response shape).
"""
import datetime as dt
import uuid

import pytest
from httpx import AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.board import Board
from app.models.task import Task, TaskComment
from tests.conftest import test_engine


async def _agent_with_task(
    session: AsyncSession,
    *,
    task_status: str = "in_progress",
    run_control: str | None = None,
    dispatched: bool = True,
):
    """`dispatched=False` mimics the real re-open path (`PATCH
    .../tasks/{id}` with `{"status": "in_progress"}`, `routers/tasks.py`):
    `started_at`/`ack_at` get stamped, `dispatched_at` never does (B-3, PR
    #519 Rex review round 3) — this is NOT a legacy row, it's how every
    "back to in_progress without a fresh dispatch" card looks today."""
    board = Board(name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
    session.add(board)
    raw_token, token_hash = generate_agent_token()
    agent = Agent(
        name=f"Alpha-{uuid.uuid4().hex[:6]}",
        agent_runtime="cli-bridge",
        agent_token_hash=token_hash,
        board_id=board.id,
        scopes=["heartbeat", "tasks:read"],
    )
    session.add(agent)
    now = dt.datetime.now(tz=dt.timezone.utc)
    task = Task(
        board_id=board.id,
        assigned_agent_id=agent.id,
        title="Interrupt probe",
        status=task_status,
        run_control=run_control,
        dispatched_at=now if dispatched else None,
        ack_at=now,
        started_at=now,
        blocked_at=now if task_status == "blocked" else None,
    )
    session.add(task)
    await session.commit()
    # The working agent holds the active-task lock (claim semantics) — the
    # heartbeat's control read uses it to resolve blocked/stopped runs.
    agent.current_task_id = task.id
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    await session.refresh(task)
    return agent, task, raw_token


async def _add_comment(
    session: AsyncSession,
    task: Task,
    *,
    author_type: str = "user",
    author_agent_id: uuid.UUID | None = None,
    comment_type: str = "message",
    content: str = "note",
    created_at: dt.datetime | None = None,
):
    c = TaskComment(
        task_id=task.id,
        author_type=author_type,
        author_agent_id=author_agent_id,
        comment_type=comment_type,
        content=content,
    )
    if created_at is not None:
        c.created_at = created_at
    session.add(c)
    await session.commit()
    await session.refresh(c)
    return c


async def _heartbeat(client: AsyncClient, token: str):
    return await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working"},
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_heartbeat_hard_on_run_control_stopped(client: AsyncClient):
    """Trigger 1: run_control=stopped (Stop-Knopf) -> hard interrupt."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s, run_control="stopped")

    resp = await _heartbeat(client, token)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["control"]["interrupt"] == "hard"
    assert "reason" in body["control"]


@pytest.mark.asyncio
async def test_heartbeat_hard_on_foreign_block(client: AsyncClient):
    """Trigger 2: task blocked by a foreign actor (user blocker comment on
    the blocked episode) -> hard interrupt."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s, task_status="blocked")
        await _add_comment(
            s, task, author_type="user", comment_type="blocker",
            content="STOPP — Umleitung auf Fix 4",
        )

    resp = await _heartbeat(client, token)
    body = resp.json()
    assert body["control"]["interrupt"] == "hard"


@pytest.mark.asyncio
async def test_heartbeat_soft_on_unread_blocker_comment(client: AsyncClient):
    """Trigger 3: unread blocker comment beyond the agent's cursor on an
    in_progress task -> soft (nudge + continue, same session)."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        seen = await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="progress", content="checkpoint",
        )
        # Advance the agent's heartbeat SIGNAL watermark past its own
        # progress comment (not last_seen_comment_id — that's /me/poll's
        # delivery watermark, a separate field since B1, PR #519 Rex review).
        from app.models.agent_task_comment_cursor import AgentTaskCommentCursor
        s.add(AgentTaskCommentCursor(
            agent_id=agent.id, task_id=task.id,
            last_signalled_comment_id=seen.id,
        ))
        await s.commit()
        # THEN the lead posts a blocker comment -> unread -> soft (posted in
        # the second session below).

    # Second session: create the foreign (lead) author + the unread blocker
    # comment.
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}",
            agent_runtime="host",
            agent_token_hash=lead_hash,
            board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="blocker", content="STOPP — bitte License pruefen",
        )

    resp = await _heartbeat(client, token)
    body = resp.json()
    assert body["control"]["interrupt"] == "soft"


@pytest.mark.asyncio
async def test_heartbeat_own_block_does_not_interrupt(client: AsyncClient):
    """The agent's OWN `mc blocked` must NOT interrupt its own run: the
    newest blocker comment of the episode is self-authored -> no control."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s, task_status="blocked")
        await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="blocker", content="Warte auf Approval",
        )
        # The agent has already been signalled about its own comment by a
        # prior beat — advance the SIGNAL watermark so soft doesn't fire
        # either.
        from sqlmodel import select as _select
        from app.models.agent_task_comment_cursor import AgentTaskCommentCursor
        comments = list((await s.exec(
            _select(TaskComment).where(TaskComment.task_id == task.id)
        )).all())
        s.add(AgentTaskCommentCursor(
            agent_id=agent.id, task_id=task.id,
            last_signalled_comment_id=comments[-1].id,
        ))
        await s.commit()

    resp = await _heartbeat(client, token)
    body = resp.json()
    assert "control" not in body


@pytest.mark.asyncio
async def test_heartbeat_message_comment_does_not_interrupt(client: AsyncClient):
    """A plain `message` comment (routine note / audit) is NOT a wake signal
    — no control, no soft, no hard."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        await _add_comment(
            s, task, author_type="user", comment_type="message",
            content="BTW: schones Wetter heute",
        )

    resp = await _heartbeat(client, token)
    body = resp.json()
    assert "control" not in body


@pytest.mark.asyncio
async def test_heartbeat_hard_beats_soft(client: AsyncClient):
    """run_control=stopped AND unread blocker comment -> hard (both at once
    -> hard)."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s, run_control="stopped")
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}",
            agent_runtime="host",
            agent_token_hash=lead_hash,
            board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="blocker", content="STOPP",
        )

    resp = await _heartbeat(client, token)
    body = resp.json()
    assert body["control"]["interrupt"] == "hard"


@pytest.mark.asyncio
async def test_heartbeat_no_task_has_no_control(client: AsyncClient):
    """Legacy response shape: no active task -> NO `control` key (the
    sabotage probe / old poll.sh agents stay byte-compatible)."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(name="B", slug=f"b-{uuid.uuid4().hex[:6]}")
        s.add(board)
        raw_token, token_hash = generate_agent_token()
        agent = Agent(
            name=f"Idle-{uuid.uuid4().hex[:6]}",
            agent_runtime="cli-bridge",
            agent_token_hash=token_hash,
            board_id=board.id,
            scopes=["heartbeat"],
        )
        s.add(agent)
        await s.commit()

    resp = await _heartbeat(client, raw_token)
    body = resp.json()
    assert resp.status_code == 200
    assert body["ok"] is True
    assert "control" not in body


@pytest.mark.asyncio
async def test_heartbeat_with_payload_task_id_sees_stopped_run(client: AsyncClient):
    """Fix 3b case (a): stop AFTER dispatch. agent.current_task_id was
    cleared by stop_task_run and the task is `blocked`+run_control=stopped,
    so the in_progress lookup finds nothing — but the bridge reports its
    live turn context (payload.task_id). The next heartbeat MUST deliver
    control.interrupt=hard — resolved via the payload task_id."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        # Simulate stop_task_run: status blocked + run_control=stopped,
        # agent lock released (operations.py:stop_task_run).
        task.status = "blocked"
        task.run_control = "stopped"
        task.blocked_at = dt.datetime.now(tz=dt.timezone.utc)
        s.add(task)
        agent.current_task_id = None
        s.add(agent)
        await s.commit()

    resp = await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working", "task_id": str(task.id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["control"]["interrupt"] == "hard"
    assert "reason" in body["control"]


@pytest.mark.asyncio
async def test_heartbeat_without_task_id_keeps_legacy_behavior(client: AsyncClient):
    """Fix 3b case (b): an OLD bridge sends no task_id — the response must
    stay byte-identical to the pre-Fix-3b shape (no control for a stopped
    run whose pointer was cleared: the legacy fall-through)."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        task.status = "blocked"
        task.run_control = "stopped"
        task.blocked_at = dt.datetime.now(tz=dt.timezone.utc)
        s.add(task)
        agent.current_task_id = None
        s.add(agent)
        await s.commit()

    resp = await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working"},  # NO task_id — legacy bridge
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Legacy: pre-heal pointer lookup finds nothing (pointer cleared) ->
    # no control. AND the Bug-18 self-heal coerced status to idle.
    assert "control" not in body


@pytest.mark.asyncio
async def test_heartbeat_foreign_task_id_is_ignored(client: AsyncClient):
    """Fix 3b case (c): a task_id of ANOTHER agent's task must NEVER steer
    this agent's control channel (sabotage guard) — response has no control
    and the agent does not flip on the foreign task."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, _own_task, token = await _agent_with_task(s)
        # Foreign agent + its stopped task.
        raw2, hash2 = generate_agent_token()
        other = Agent(
            name=f"Other-{uuid.uuid4().hex[:6]}",
            agent_runtime="cli-bridge",
            agent_token_hash=hash2,
            board_id=agent.board_id,
            scopes=["heartbeat"],
        )
        s.add(other)
        await s.commit()
        now = dt.datetime.now(tz=dt.timezone.utc)
        foreign_task = Task(
            board_id=agent.board_id,
            assigned_agent_id=other.id,
            title="Foreign stopped run",
            status="blocked",
            run_control="stopped",
            blocked_at=now,
        )
        s.add(foreign_task)
        await s.commit()

    resp = await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working", "task_id": str(foreign_task.id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert "control" not in body


@pytest.mark.asyncio
async def test_heartbeat_blocked_turn_signal_keeps_working_status(client: AsyncClient):
    """Fix 3b / Guard 3 (live incident 08.09.2026 10:15): the lead sets the
    RUNNING task to blocked; without a payload task_id the Bug-18 self-heal
    coerced the agent to idle and the next dispatch pasted into the live
    turn. WITH the bridge's task_id the agent stays working (Guard 3 keeps
    queueing) AND the control channel reports hard."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        task.status = "blocked"  # lead stopped the running task
        task.run_control = "stopped"
        task.blocked_at = dt.datetime.now(tz=dt.timezone.utc)
        s.add(task)
        agent.current_task_id = None
        s.add(agent)
        await s.commit()

    resp = await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working", "task_id": str(task.id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["control"]["interrupt"] == "hard"
    # Agent stays working -> Guard 3 (status == "working") still queues.
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        from sqlmodel import select as _select
        fresh = (await s.exec(
            _select(Agent).where(Agent.id == agent.id)
        )).one()
        assert fresh.status == "working"
        assert fresh.run_state == "running"


# ── Withdrawn-task guard (09.09.2026) ────────────────────────────────────────

@pytest.mark.asyncio
async def test_heartbeat_hard_when_running_task_requeued_to_inbox(client: AsyncClient):
    """Lead moves the card back to inbox while the bridge still reports the
    turn (payload.task_id) → hard interrupt with a 'nicht weiterarbeiten'
    reason. Before the fix nothing fired and the turn ran on for 48 min."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        task.status = "inbox"
        s.add(task)
        agent.current_task_id = None
        s.add(agent)
        await s.commit()

    resp = await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working", "task_id": str(task.id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["control"]["interrupt"] == "hard"
    assert "entzogen" in body["control"]["reason"]


@pytest.mark.asyncio
async def test_heartbeat_hard_when_running_task_reassigned_to_other_agent(client: AsyncClient):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        _, other_hash = generate_agent_token()
        other = Agent(
            name=f"Beta-{uuid.uuid4().hex[:6]}", agent_runtime="cli-bridge",
            agent_token_hash=other_hash, board_id=agent.board_id, scopes=["heartbeat"],
        )
        s.add(other)
        await s.commit()
        task.assigned_agent_id = other.id
        s.add(task)
        await s.commit()

    resp = await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working", "task_id": str(task.id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["control"]["interrupt"] == "hard"


@pytest.mark.asyncio
async def test_heartbeat_own_finish_to_review_is_not_withdrawn(client: AsyncClient):
    """The agent's own `mc finish` sets review while its turn context still
    reports the task — that is NOT a withdrawal, no interrupt."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        task.status = "review"
        s.add(task)
        await s.commit()

    resp = await client.post(
        "/api/v1/agent/me/heartbeat",
        json={"status": "working", "task_id": str(task.id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    assert resp.status_code == 200, resp.text
    assert "control" not in resp.json()


# ── Own-comment / missing-cursor guard (12.09.2026, Karte 584795fd) ─────────
#
# An ACP session's cursor row never gets created by /me/poll while a turn is
# blocked (that path only runs between turns). Before this fix a missing
# cursor meant "every historic comment is unseen" — including the agent's
# OWN blocker comment — so the heartbeat soft-interrupted on EVERY beat
# forever: the task sat in_progress while nobody worked it.

async def _cursor_row(session: AsyncSession, agent_id: uuid.UUID, task_id: uuid.UUID):
    from app.models.agent_task_comment_cursor import AgentTaskCommentCursor as _Cursor
    from sqlmodel import select as _select

    return (await session.exec(
        _select(_Cursor).where(
            _Cursor.agent_id == agent_id, _Cursor.task_id == task_id,
        )
    )).first()


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_does_not_flag_own_blocker(client: AsyncClient):
    """No cursor row exists yet (fresh ACP session) and the only comment on
    the task is the agent's OWN blocker — must NOT soft-interrupt, and the
    cursor is seeded to the current tail (not left missing) so this doesn't
    repeat next beat."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        own_comment = await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="blocker", content="Warte auf Review-Antwort",
        )
        assert await _cursor_row(s, agent.id, task.id) is None

    resp = await _heartbeat(client, token)
    assert resp.status_code == 200, resp.text
    assert "control" not in resp.json()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        seeded = await _cursor_row(s, agent.id, task.id)
        assert seeded is not None
        # The heartbeat seeds its OWN watermark, not /me/poll's delivery
        # cursor (B1, PR #519 Rex review) — the two must stay independent.
        assert seeded.last_signalled_comment_id == own_comment.id
        assert seeded.last_seen_comment_id is None


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_seeds_past_foreign_comment_without_flagging(
    client: AsyncClient,
):
    """(b) pinned on its own: no cursor row, and the only pre-beat comment is
    a FOREIGN blocker (not the agent's own) — the agent's-own-comment filter
    (a) must NOT be the only thing keeping this quiet. The dispatch prompt
    already carried this comment as history, so the first beat must still
    seed past it without flagging `control`.

    Without this test, `unseen = []` in the missing-cursor branch could be
    reverted to `unseen = all_comments` and the suite stayed green — every
    other missing-cursor test here uses the agent's own comment as the
    pre-beat state, so filter (a) alone masked (b) (PR #519 Rex review,
    round 2, B2).

    Backdated to before `dispatched_at` (B-1, PR #519 Rex review round 3):
    the missing-cursor fallback now compares against the dispatch boundary,
    not an unconditional `[]` — a comment genuinely predating dispatch (as
    this one claims to, "already there before the first beat") must be
    created BEFORE `dispatched_at` for that claim to hold under the new
    comparison. See `test_heartbeat_missing_cursor_seeds_foreign_comment_after_dispatch_flags_soft`
    for the mirror case where the same setup happens AFTER dispatch."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        foreign_comment = await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="blocker", content="Already there before the first beat",
            created_at=task.dispatched_at - dt.timedelta(minutes=5),
        )
        assert await _cursor_row(s, agent.id, task.id) is None

    resp = await _heartbeat(client, token)
    assert resp.status_code == 200, resp.text
    assert "control" not in resp.json()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        seeded = await _cursor_row(s, agent.id, task.id)
        assert seeded is not None
        assert seeded.last_signalled_comment_id == foreign_comment.id


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_seed_does_not_repeat_next_beat(client: AsyncClient):
    """Sanity: once the first beat seeds the cursor, a second beat with no
    new comments stays clean too (no infinite soft-interrupt loop)."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="blocker", content="Warte auf Review-Antwort",
        )

    first = await _heartbeat(client, token)
    assert "control" not in first.json()
    second = await _heartbeat(client, token)
    assert "control" not in second.json()


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_still_soft_on_later_foreign_comment(client: AsyncClient):
    """The seed-on-first-beat guard must not swallow a REAL foreign message
    that arrives afterwards — the soft channel is the wake mechanism, not
    the bug."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="blocker", content="Warte auf Review-Antwort",
        )

    first = await _heartbeat(client, token)
    assert "control" not in first.json()  # seeds the cursor

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="handoff", content="Bitte Scope X mitnehmen",
        )

    second = await _heartbeat(client, token)
    assert second.json()["control"]["interrupt"] == "soft"

    # Ack: the same foreign comment must not re-trigger a third time in a row.
    third = await _heartbeat(client, token)
    assert "control" not in third.json()


@pytest.mark.asyncio
async def test_heartbeat_own_new_comment_past_existing_cursor_does_not_interrupt(client: AsyncClient):
    """A cursor already exists (agent has been running for a while); the
    agent then posts its OWN new blocker comment (e.g. `mc blocked`) — the
    very next beat must not soft-interrupt on its own comment just because
    it sits past the cursor."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        seen = await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="progress", content="checkpoint",
        )
        from app.models.agent_task_comment_cursor import AgentTaskCommentCursor
        s.add(AgentTaskCommentCursor(
            agent_id=agent.id, task_id=task.id,
            last_signalled_comment_id=seen.id,
        ))
        await s.commit()
        await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="blocker", content="Warte auf Review-Antwort",
        )

    resp = await _heartbeat(client, token)
    assert "control" not in resp.json()


# ── B1 (PR #519 Rex review) — the seam between the heartbeat and /me/poll ──
# The heartbeat advancing the SAME field poll uses as its delivery watermark
# silently swallowed real comments: the heartbeat would mark a comment
# "seen" before poll ever handed it to the agent. Both variants below are
# Rex's exact repro from the review, now as regression tests.

async def _poll(client: AsyncClient, token: str):
    return await client.get(
        "/api/v1/agent/me/poll",
        headers={"Authorization": f"Bearer {token}"},
    )


@pytest.mark.asyncio
async def test_heartbeat_beat_does_not_swallow_poll_delivery_no_prior_cursor(client: AsyncClient):
    """Variante A (Rex review, PR #519): NO comment cursor exists yet (fresh
    ACP session) when an operator comment arrives, then one heartbeat beat
    happens before the agent ever polls. The comment must still be
    deliverable afterwards — the beat's own signal watermark must not double
    as poll's delivery watermark."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        assert await _cursor_row(s, agent.id, task.id) is None
        await _add_comment(
            s, task, author_type="user",
            comment_type="handoff", content="OPERATOR-NACHRICHT",
        )

    beat = await _heartbeat(client, token)
    assert beat.status_code == 200, beat.text

    poll = await _poll(client, token)
    contents = [c["content"] for c in poll.json()["new_comments"]]
    assert contents == ["OPERATOR-NACHRICHT"]


@pytest.mark.asyncio
async def test_heartbeat_beat_does_not_swallow_poll_delivery_with_prior_cursor(client: AsyncClient):
    """Variante B (Rex review, PR #519): the turn has been running long
    enough for the heartbeat to have its own signal watermark already (from
    an earlier beat) AND a real prior poll delivery. A foreign blocker
    arrives mid-turn, the heartbeat correctly soft-interrupts on it — and
    the comment must still come back on the next poll, not an empty
    `new_comments` list."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        seen = await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="progress", content="checkpoint",
        )
        from app.models.agent_task_comment_cursor import AgentTaskCommentCursor
        s.add(AgentTaskCommentCursor(
            agent_id=agent.id, task_id=task.id,
            last_seen_comment_id=seen.id,  # a REAL prior poll delivery
        ))
        await s.commit()

    # An earlier beat during the same turn already signalled up to "seen" —
    # establishes the heartbeat's own watermark (mirrors a turn that has
    # been running a while, several beats in).
    first = await _heartbeat(client, token)
    assert "control" not in first.json()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="blocker", content="STOPP — bitte pruefen",
        )

    beat = await _heartbeat(client, token)
    assert beat.json()["control"]["interrupt"] == "soft"

    poll = await _poll(client, token)
    contents = [c["content"] for c in poll.json()["new_comments"]]
    assert contents == ["STOPP — bitte pruefen"]


# ── B-1 round 3 (PR #519 Rex review round 3) — the seed swallowed a signal
# that arrived AFTER dispatch on a card that had zero comments at dispatch
# time. The missing-cursor branch used to hardcode `unseen = []`; a comment
# posted while that branch was still active (no cursor persisted yet, since
# the ack-write only ever ran once `all_comments` was non-empty) landed
# straight in that `[]` and was seeded away in the very same beat, without
# ever being signalled. Rex's probes P1/P2/P3 below, unchanged in intent.

@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_zero_comments_then_first_handoff_flags_soft(
    client: AsyncClient,
):
    """P1 (Rex review round 3): fresh card, 0 comments, 3 clean beats, THEN
    the first-ever comment on the card — a lead handoff. Before the fix:
    `control: None` (swallowed). After: `soft`."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        assert await _cursor_row(s, agent.id, task.id) is None

    for _ in range(3):
        beat = await _heartbeat(client, token)
        assert "control" not in beat.json()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="handoff", content="Please include scope Y as well",
        )

    beat = await _heartbeat(client, token)
    assert beat.json()["control"]["interrupt"] == "soft"

    # Ack: the same comment does not re-trigger a beat later.
    again = await _heartbeat(client, token)
    assert "control" not in again.json()


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_zero_comments_then_first_user_blocker_flags_soft(
    client: AsyncClient,
):
    """P2 (Rex review round 3): same as P1, but the first-ever comment is a
    user-authored `blocker` instead of a lead `handoff`."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        assert await _cursor_row(s, agent.id, task.id) is None

    for _ in range(3):
        beat = await _heartbeat(client, token)
        assert "control" not in beat.json()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await _add_comment(
            s, task, author_type="user",
            comment_type="blocker", content="Stopp, bitte anders loesen",
        )

    beat = await _heartbeat(client, token)
    assert beat.json()["control"]["interrupt"] == "soft"


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_seeds_foreign_comment_after_dispatch_flags_soft(
    client: AsyncClient,
):
    """P3 (Rex review round 3): the dispatch prompt DID carry history (a
    comment predating `dispatched_at`), but a NEW foreign handoff lands
    after dispatch and before the first beat. The pre-dispatch history must
    stay quiet (mirrors
    `test_heartbeat_missing_cursor_seeds_past_foreign_comment_without_flagging`)
    while the genuinely new comment must still soft-interrupt on the very
    first beat — the seed must not treat "no cursor yet" as "everything up
    to now is old news"."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        await _add_comment(
            s, task, author_type="user", comment_type="message",
            content="Alte Historie, schon im Dispatch-Prompt",
            created_at=task.dispatched_at - dt.timedelta(minutes=5),
        )
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="handoff", content="New, after the dispatch",
        )
        assert await _cursor_row(s, agent.id, task.id) is None

    beat = await _heartbeat(client, token)
    assert beat.json()["control"]["interrupt"] == "soft"


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_no_time_anchor_stays_quiet(
    client: AsyncClient,
):
    """Safety net for the genuinely anchor-less task — `dispatched_at`,
    `ack_at` AND `started_at` all NULL (not "legacy": those three columns
    are old enough that a row missing all of them is essentially only
    possible pre-first-PATCH; B-3, PR #519 Rex review round 3, renamed from
    `..._legacy_task_without_dispatched_at_stays_quiet` because the old name
    and docstring called this "legacy", which the review found is wrong).
    With no boundary at all to compare against, falls back to the old `[]`
    behavior rather than guessing, so it never floods a task with its
    entire history at once."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        task.dispatched_at = None
        task.ack_at = None
        task.started_at = None
        s.add(task)
        await s.commit()
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        tail = await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="handoff", content="No time anchor on this card",
        )

    beat = await _heartbeat(client, token)
    assert "control" not in beat.json()

    # W-3 (PR #519 Rex review round 3): the blanket `except Exception:
    # return None` around the whole decision makes "no control" the answer
    # to EVERY crash, not just genuine silence — a `raise` as the first
    # line of the decision passes this assertion too. Pin a positive anchor
    # that only the healthy path produces: the seed write runs after the
    # decision's try/except, so it never executes on the crash path. If the
    # watermark isn't on the tail, this test passed for the wrong reason.
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        seeded = await _cursor_row(s, agent.id, task.id)
        assert seeded is not None
        assert seeded.last_signalled_comment_id == tail.id


@pytest.mark.asyncio
async def test_heartbeat_missing_cursor_reopened_without_dispatch_flags_soft_first_beat(
    client: AsyncClient,
):
    """B-3 (PR #519 Rex review round 3): `dispatched_at IS NULL` is not a
    legacy case — it's the normal shape of a card that went back to
    `in_progress` via `PATCH .../tasks/{id}` (`{"status": "in_progress"}`,
    the UI's own re-open action) without a fresh dispatch. That PATCH sets
    `ack_at`/`started_at` but never `dispatched_at`. A foreign handoff
    landing after that re-open must still soft-interrupt on the FIRST beat —
    the old code fell back to an unconditional `[]` whenever
    `dispatched_at` was None and swallowed it for two beats (Rex's own probe
    against the live endpoints), catching up only on the third. Pin both:
    the pre-reopen history stays quiet, the post-reopen handoff fires
    immediately."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s, dispatched=False)
        await _add_comment(
            s, task, author_type="user", comment_type="message",
            content="Alte Historie, vor dem Reopen",
            created_at=task.ack_at - dt.timedelta(minutes=5),
        )
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="handoff", content="New, after the reopen without dispatch",
        )
        assert task.dispatched_at is None
        assert await _cursor_row(s, agent.id, task.id) is None

    beat = await _heartbeat(client, token)
    assert beat.json()["control"]["interrupt"] == "soft"


# ── W-1 (PR #519 Rex review round 3) — the ack-guard must compare against
# the SIGNAL watermark, not the delivery watermark. Sabotaging
# `all_comments[-1].id != cursor.last_signalled_comment_id` into
# `... != cursor.last_seen_comment_id` slipped past the whole suite: if
# `last_seen_comment_id` already sits on the tail (a real prior poll
# delivery) while `last_signalled_comment_id` lags behind, the mutated
# guard never writes — the signal watermark is stuck forever and the soft
# interrupt fires on every single beat instead of once.

@pytest.mark.asyncio
async def test_heartbeat_ack_guard_advances_signal_watermark_not_delivery_watermark(
    client: AsyncClient,
):
    """Cursor row where `last_seen_comment_id` (poll's delivery watermark)
    already sits on the tail comment, but `last_signalled_comment_id` (the
    heartbeat's own watermark) lags behind on an earlier comment. The tail
    is a foreign handoff the heartbeat has not signalled yet. First beat:
    soft (tail is unseen relative to the signal watermark) AND the ack-write
    must advance `last_signalled_comment_id` to the tail. Second and third
    beat: quiet — the guard comparing against the wrong field would leave
    the signal watermark stuck and repeat `soft` forever."""
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agent, task, token = await _agent_with_task(s)
        first = await _add_comment(
            s, task, author_type="agent", author_agent_id=agent.id,
            comment_type="progress", content="checkpoint",
        )
        lead_raw, lead_hash = generate_agent_token()
        lead = Agent(
            name=f"Lead-{uuid.uuid4().hex[:6]}", agent_runtime="host",
            agent_token_hash=lead_hash, board_id=task.board_id,
        )
        s.add(lead)
        await s.commit()
        await s.refresh(lead)
        tail = await _add_comment(
            s, task, author_type="agent", author_agent_id=lead.id,
            comment_type="handoff", content="Bitte pruefen",
        )
        from app.models.agent_task_comment_cursor import AgentTaskCommentCursor
        s.add(AgentTaskCommentCursor(
            agent_id=agent.id, task_id=task.id,
            last_seen_comment_id=tail.id,  # poll already delivered up to tail
            last_signalled_comment_id=first.id,  # heartbeat watermark lags
        ))
        await s.commit()

    first_beat = await _heartbeat(client, token)
    assert first_beat.json()["control"]["interrupt"] == "soft"

    second_beat = await _heartbeat(client, token)
    assert "control" not in second_beat.json(), (
        "Soft-Interrupt wiederholt sich endlos"
    )

    third_beat = await _heartbeat(client, token)
    assert "control" not in third_beat.json()
