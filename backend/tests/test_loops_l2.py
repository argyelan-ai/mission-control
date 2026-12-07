"""Loops L2 (ADR-051): Telegram-Runden-Reports, Schedule-Trigger, Tag-Backlog.

Migration: 0144_loop_telegram_reports.py (loops.telegram_reports, default true).
"""
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from httpx import AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.board import Board
from app.models.loop import Loop
from app.models.scheduled_job import ScheduledJob
from app.models.tag import Tag, TagAssignment
from app.models.task import Task

from tests.conftest import test_engine


async def _mk_board(**kw) -> Board:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        board = Board(
            id=uuid.uuid4(), name="LoopBoard", slug=f"lb-{uuid.uuid4().hex[:6]}",
            auto_dispatch_enabled=False,
            **kw,
        )
        s.add(board)
        await s.commit()
        return board


async def _mk_loop(board: Board, **kw) -> Loop:
    defaults = dict(
        board_id=board.id, name="Polish loop",
        goal="Improve the quality round by round.",
        backlog_source="markdown", backlog_md="- [ ] Item A",
        status="running", max_rounds=5,
    )
    defaults.update(kw)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        loop = Loop(**defaults)
        s.add(loop)
        await s.commit()
        await s.refresh(loop)
        return loop


def _runner():
    from app.services.loop_runner import LoopRunnerService
    return LoopRunnerService()


async def _tick(fake_redis):
    runner = _runner()
    with patch("app.services.loop_runner.emit_event", new_callable=AsyncMock), \
         patch("app.services.task_create.emit_event", new_callable=AsyncMock), \
         patch("app.services.telegram_bot.telegram_bot.send_approval_telegram",
               new_callable=AsyncMock):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            await runner.tick(s)


async def _get_loop(loop_id) -> Loop:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return await s.get(Loop, loop_id)


async def _set_task_status(task_id, status_val):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        task = await s.get(Task, task_id)
        task.status = status_val
        s.add(task)
        await s.commit()


def _mock_configured_reports_service():
    """Same helper pattern as test_report_back_gate.py."""
    mock = MagicMock()
    mock.configured = True
    mock.send = AsyncMock(return_value={"ok": True})
    return mock


def _mock_unconfigured_reports_service():
    mock = MagicMock()
    mock.configured = False
    mock.send = AsyncMock()
    return mock


# ── (a) Telegram-Runden-Reports ────────────────────────────────────────

@pytest.mark.asyncio
async def test_round_completion_sends_telegram_report(fake_redis):
    board = await _mk_board()
    loop = await _mk_loop(board, max_rounds=1)  # 1 round → loop finishes this round
    await _tick(fake_redis)  # start round 1
    fresh = await _get_loop(loop.id)
    await _set_task_status(fresh.current_task_id, "done")

    mock_reports = _mock_configured_reports_service()
    with patch("app.services.telegram_reports.telegram_reports", mock_reports):
        await _tick(fake_redis)  # evaluate round 1

    mock_reports.send.assert_awaited_once()
    text = mock_reports.send.await_args.args[0]
    assert loop.name in text
    assert "1/1" in text
    assert "DONE" in text


@pytest.mark.asyncio
async def test_round_report_fans_out_to_telegram_and_slack(fake_redis, monkeypatch):
    """PR 2 (Slack rework): the round report runs through the OperatorReports
    adapter — with a configured Slack reports channel it lands in BOTH
    backends (fan-out as demonstrated in test_operator_reports.py)."""
    from app.config import settings as cfg
    from app.services.slack_client import SlackPostResult, SlackTransport

    board = await _mk_board()
    loop = await _mk_loop(board, max_rounds=1)
    await _tick(fake_redis)
    fresh = await _get_loop(loop.id)
    await _set_task_status(fresh.current_task_id, "done")

    monkeypatch.setattr(cfg, "slack_reports_channel", "#mc-reports", raising=False)
    mock_reports = _mock_configured_reports_service()
    slack_posts: list[tuple[str, str]] = []

    async def _post_message(self, *, channel, text, **kwargs):
        slack_posts.append((channel, text))
        return SlackPostResult(ok=True, ts="1.0")

    with patch("app.services.telegram_reports.telegram_reports", mock_reports), \
         patch("app.services.slack_client.resolve_channel_id",
               new_callable=AsyncMock, return_value="C0REPORTS"), \
         patch.object(SlackTransport, "post_message", _post_message):
        await _tick(fake_redis)  # evaluate round 1

    # Telegram leg (through the adapter's Telegram backend)
    mock_reports.send.assert_awaited_once()
    tg_text = mock_reports.send.await_args.args[0]
    assert loop.name in tg_text
    # Slack leg: same report, mrkdwn-converted, in the reports channel
    assert len(slack_posts) == 1
    channel, slack_text = slack_posts[0]
    assert channel == "C0REPORTS"
    assert loop.name in slack_text
    assert "DONE" in slack_text


@pytest.mark.asyncio
async def test_telegram_reports_opt_out_skips_send(fake_redis):
    board = await _mk_board()
    loop = await _mk_loop(board, max_rounds=1, operator_reports=False)
    await _tick(fake_redis)
    fresh = await _get_loop(loop.id)
    await _set_task_status(fresh.current_task_id, "done")

    mock_reports = _mock_configured_reports_service()
    with patch("app.services.telegram_reports.telegram_reports", mock_reports):
        await _tick(fake_redis)

    mock_reports.send.assert_not_awaited()


@pytest.mark.asyncio
async def test_telegram_report_skipped_when_not_configured(fake_redis):
    """Not configured (no token/chat) → no crash, no send."""
    board = await _mk_board()
    loop = await _mk_loop(board, max_rounds=1)
    await _tick(fake_redis)
    fresh = await _get_loop(loop.id)
    await _set_task_status(fresh.current_task_id, "done")

    mock_reports = _mock_unconfigured_reports_service()
    with patch("app.services.telegram_reports.telegram_reports", mock_reports):
        await _tick(fake_redis)

    mock_reports.send.assert_not_awaited()


# ── (b) Schedule-Trigger (start_loop action) ────────────────────────────

def _job(**kw) -> ScheduledJob:
    defaults = dict(
        id=uuid.uuid4(), name="Nightly loop kickoff",
        schedule_type="daily", schedule_time="03:00",
        action_type="start_loop",
    )
    defaults.update(kw)
    return ScheduledJob(**defaults)


@pytest.mark.asyncio
async def test_schedule_starts_draft_loop(monkeypatch):
    # Loops are frozen (Etappe 2); the behaviour stays for the way back.
    from app.services import loop_runner as _loop_runner_mod
    monkeypatch.setattr(_loop_runner_mod, "FROZEN", False)
    from app.services.scheduler import SchedulerService

    board = await _mk_board()
    loop = await _mk_loop(board, status="draft")
    job = _job(task_payload={"loop_id": str(loop.id)})

    svc = SchedulerService.__new__(SchedulerService)
    with patch("app.services.loop_runner.emit_event", new_callable=AsyncMock):
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            success, error, detail = await svc._do_start_loop(s, job)

    assert success is True and error is None
    assert detail == {"loop_id": str(loop.id), "action": "started"}
    assert (await _get_loop(loop.id)).status == "running"


@pytest.mark.asyncio
async def test_schedule_start_loop_noop_when_already_running():
    from app.services.scheduler import SchedulerService

    board = await _mk_board()
    loop = await _mk_loop(board, status="running")
    job = _job(task_payload={"loopId": str(loop.id)})  # camelCase tolerant

    svc = SchedulerService.__new__(SchedulerService)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        success, error, detail = await svc._do_start_loop(s, job)

    assert success is True and error is None
    assert detail["action"] == "noop_already_running"
    assert (await _get_loop(loop.id)).status == "running"  # unchanged, no restart


@pytest.mark.asyncio
async def test_schedule_start_loop_missing_loop_id_fails():
    from app.services.scheduler import SchedulerService

    svc = SchedulerService.__new__(SchedulerService)
    job = _job(task_payload={})
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        success, error, detail = await svc._do_start_loop(s, job)

    assert success is False
    assert "loop_id" in error


@pytest.mark.asyncio
async def test_schedule_start_loop_conflict_when_other_loop_active(monkeypatch):
    # Loops are frozen (Etappe 2); the behaviour stays for the way back.
    from app.services import loop_runner as _loop_runner_mod
    monkeypatch.setattr(_loop_runner_mod, "FROZEN", False)
    from app.services.scheduler import SchedulerService

    board = await _mk_board()
    active = await _mk_loop(board, status="running", name="Already running")
    other = await _mk_loop(board, status="draft", name="Second")
    job = _job(task_payload={"loop_id": str(other.id)})

    svc = SchedulerService.__new__(SchedulerService)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        success, error, detail = await svc._do_start_loop(s, job)

    assert success is False
    assert active.name in error
    assert (await _get_loop(other.id)).status == "draft"


# ── (c) Tag-Backlog ──────────────────────────────────────────────────────

async def _mk_tag_task(board: Board, slug: str, title: str) -> Task:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        tag_result = (await s.exec(select(Tag).where(Tag.slug == slug))).first()
        if tag_result is None:
            tag_result = Tag(name=slug, slug=slug)
            s.add(tag_result)
            await s.commit()
            await s.refresh(tag_result)
        task = Task(board_id=board.id, title=title, status="inbox")
        s.add(task)
        await s.commit()
        await s.refresh(task)
        s.add(TagAssignment(tag_id=tag_result.id, task_id=task.id))
        await s.commit()
        return task


@pytest.mark.asyncio
async def test_tag_backlog_lists_open_tasks_in_round_brief(fake_redis):
    board = await _mk_board()
    task = await _mk_tag_task(board, "polish", "Fix flaky checkout test")
    loop = await _mk_loop(
        board, backlog_source="tag", backlog_tag="polish", backlog_md=None,
    )

    await _tick(fake_redis)

    fresh = await _get_loop(loop.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        round_task = await s.get(Task, fresh.current_task_id)
    assert "polish" in round_task.description
    assert task.title in round_task.description
    assert str(task.id) in round_task.description


@pytest.mark.asyncio
async def test_tag_backlog_empty_tells_agent_to_check(fake_redis):
    board = await _mk_board()
    loop = await _mk_loop(
        board, backlog_source="tag", backlog_tag="ghost-tag", backlog_md=None,
    )

    await _tick(fake_redis)

    fresh = await _get_loop(loop.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        round_task = await s.get(Task, fresh.current_task_id)
    assert "Kein offener Task mit Tag" in round_task.description  # lang-de-ok: backend text
    assert "BACKLOG LEER" in round_task.description  # lang-de-ok: backend text


@pytest.mark.asyncio
async def test_tag_backlog_excludes_dispatched_tasks(fake_redis):
    board = await _mk_board()
    task = await _mk_tag_task(board, "polish", "Already dispatched task")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        t = await s.get(Task, task.id)
        from app.utils import utcnow
        t.dispatched_at = utcnow()
        s.add(t)
        await s.commit()

    loop = await _mk_loop(
        board, backlog_source="tag", backlog_tag="polish", backlog_md=None,
    )
    await _tick(fake_redis)

    fresh = await _get_loop(loop.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        round_task = await s.get(Task, fresh.current_task_id)
    assert task.title not in round_task.description
    assert "Kein offener Task mit Tag" in round_task.description  # lang-de-ok: backend text


@pytest.mark.asyncio
async def test_router_requires_backlog_tag_for_tag_source(auth_client: AsyncClient, monkeypatch):
    # Loops are frozen (Etappe 2); the validation stays for the way back.
    from app.services import loop_runner as _loop_runner_mod
    monkeypatch.setattr(_loop_runner_mod, "FROZEN", False)
    board = await _mk_board()
    r = await auth_client.post("/api/v1/loops", json={
        "board_id": str(board.id), "name": "x", "goal": "g",
        "backlog_source": "tag",
    })
    assert r.status_code == 400
    assert "backlog_tag" in r.json()["detail"]


@pytest.mark.asyncio
async def test_router_accepts_tag_source_with_backlog_tag(auth_client: AsyncClient, monkeypatch):
    # Loops are frozen (Etappe 2); the validation stays for the way back.
    from app.services import loop_runner as _loop_runner_mod
    monkeypatch.setattr(_loop_runner_mod, "FROZEN", False)
    board = await _mk_board()
    from app.models.tag import Tag
    async with AsyncSession(test_engine, expire_on_commit=False) as _s:
        _s.add(Tag(name="Polish", slug="polish"))
        await _s.commit()
    r = await auth_client.post("/api/v1/loops", json={
        "board_id": str(board.id), "name": "x", "goal": "g",
        "backlog_source": "tag", "backlog_tag": "polish",
    })
    assert r.status_code == 201
    assert r.json()["backlog_tag"] == "polish"
    assert r.json()["operator_reports"] is True


@pytest.mark.asyncio
async def test_create_tag_loop_rejects_unknown_tag(auth_client, make_board, monkeypatch):
    """Review finding: unknown tag slug → 400 instead of a silently empty backlog."""
    # Loops are frozen (Etappe 2); the validation stays for the way back.
    from app.services import loop_runner as _loop_runner_mod
    monkeypatch.setattr(_loop_runner_mod, "FROZEN", False)
    board = await make_board()
    r = await auth_client.post("/api/v1/loops", json={
        "board_id": str(board.id), "name": "L", "goal": "g",
        "backlog_source": "tag", "backlog_tag": "does-not-exist",
    })
    assert r.status_code == 400
    assert "does not exist" in r.json()["detail"]


# ── L3: budget stop at the round boundary ───────────────────────────────


@pytest.mark.asyncio
async def test_budget_usd_stops_loop(make_board, make_task, fake_redis):
    """Round tasks have attributed costs above budget → budget_exceeded."""
    from unittest.mock import AsyncMock, patch

    from app.models.loop import Loop, LoopRound
    from app.models.model_usage import ModelUsageEvent
    from app.services.loop_runner import LoopRunnerService

    board = await make_board()
    task = await make_task(board.id, title="Runde 1", status="done")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        loop = Loop(board_id=board.id, name="B", goal="g", backlog_source="markdown",
                    backlog_md="- x", status="running", budget_usd=1.0,
                    rounds_completed=0, current_round_no=1, current_task_id=task.id)
        s.add(loop)
        await s.commit(); await s.refresh(loop)
        s.add(LoopRound(loop_id=loop.id, round_no=1, task_id=task.id, status="running"))
        from app.utils import utcnow as _now
        s.add(ModelUsageEvent(agent_id=None, task_id=task.id, harness="claude",
                              model="m", session_id="s1", message_uuid="bgt-1",
                              input_tokens=10, output_tokens=10, cost_usd=1.5,
                              ts=_now(), source_file="test.jsonl"))
        await s.commit()

        runner = LoopRunnerService()
        with patch("app.services.loop_runner.emit_event", new_callable=AsyncMock) as emitted, \
             patch("app.services.activity.broadcast", new_callable=AsyncMock), \
             patch.object(runner, "_send_round_operator_report", new_callable=AsyncMock):
            fresh_task = await s.get(type(task), task.id)
            await runner._complete_round(s, loop, outcome="done", task=fresh_task)
        await s.refresh(loop)
    assert loop.status == "done"
    reasons = [c.kwargs.get("detail", {}).get("reason") for c in emitted.call_args_list]
    assert "budget_exceeded" in reasons


@pytest.mark.asyncio
async def test_no_budget_no_stop(make_board, make_task, fake_redis):
    """Without budget fields the round behaviour does not change (next round)."""
    from unittest.mock import AsyncMock, patch

    from app.models.loop import Loop, LoopRound
    from app.services.loop_runner import LoopRunnerService

    board = await make_board()
    task = await make_task(board.id, title="R1", status="done")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        loop = Loop(board_id=board.id, name="B2", goal="g", backlog_source="markdown",
                    backlog_md="- x", status="running", max_rounds=5,
                    rounds_completed=0, current_round_no=1, current_task_id=task.id)
        s.add(loop)
        await s.commit(); await s.refresh(loop)
        s.add(LoopRound(loop_id=loop.id, round_no=1, task_id=task.id, status="running"))
        await s.commit()

        runner = LoopRunnerService()
        with patch("app.services.activity.emit_event", new_callable=AsyncMock), \
             patch("app.services.activity.broadcast", new_callable=AsyncMock), \
             patch.object(runner, "_send_round_operator_report", new_callable=AsyncMock), \
             patch.object(runner, "_start_round", new_callable=AsyncMock) as next_round:
            fresh_task = await s.get(type(task), task.id)
            await runner._complete_round(s, loop, outcome="done", task=fresh_task)
            next_round.assert_called_once()
