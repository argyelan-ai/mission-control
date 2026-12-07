"""Tests for app.services.daily_metrics_digest — "four metrics, daily".

RED phase (run 3, worker "Tests"): the module does not exist yet.
All tests here must fail with ModuleNotFoundError/ImportError/AttributeError
until the implementer builds app/services/daily_metrics_digest.py.

Fixture notes for the implementer:
- Events/tasks are created directly via SQLModel instances + AsyncSession(test_engine)
    (pattern of tests/test_task_events.py), not via the factories from
    conftest.py (they do not cover activity_events/task_events).
- Agents with is_board_lead=True are created via make_agent(is_board_lead=True).
- Redis is NOT used via the real get_redis()/fakeredis fixture,
    but mocked directly: `monkeypatch.setattr(daily_metrics_digest_module,
    "get_redis", AsyncMock(return_value=fake_redis))` with a simple
    in-memory fake object (get/set as AsyncMock with dict backing) — faster
    and more explicit than fakeredis for the dedup assertions.
- send_report is patched as AsyncMock: `monkeypatch.setattr(
  "app.services.daily_metrics_digest.send_report", AsyncMock())`.
- test_background_starts_digest follows the source-inspection pattern from
    tests/test_background_services_flag.py (do not run a real .start(),
    only check that app.background knows the singleton + calls it).
"""

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.utils import utcnow
from tests.conftest import test_engine


# ── Helpers ────────────────────────────────────────────────────────────

async def _add_task_event(task_id, *, changed_by="agent", created_at=None, reason=None):
    from app.models.task import TaskEvent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        ev = TaskEvent(
            id=uuid.uuid4(),
            task_id=task_id,
            from_status="in_progress",
            to_status="review",
            changed_by=changed_by,
            reason=reason,
        )
        if created_at is not None:
            ev.created_at = created_at
        s.add(ev)
        await s.commit()
        await s.refresh(ev)
        return ev


async def _add_task_comment(task_id, *, created_at=None):
    from app.models.task import TaskComment

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        c = TaskComment(
            id=uuid.uuid4(),
            task_id=task_id,
            author_type="agent",
            content="progress update",
        )
        if created_at is not None:
            c.created_at = created_at
        s.add(c)
        await s.commit()
        await s.refresh(c)
        return c


async def _add_activity_event(event_type, *, task_id=None, agent_id=None, created_at=None):
    from app.models.activity import ActivityEvent

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        ev = ActivityEvent(
            id=uuid.uuid4(),
            event_type=event_type,
            task_id=task_id,
            agent_id=agent_id,
            title=event_type,
        )
        if created_at is not None:
            ev.created_at = created_at
        s.add(ev)
        await s.commit()
        await s.refresh(ev)
        return ev


class _FakeRedis:
    """Minimal in-memory fake for get/set/delete with ex=/nx= (TTL is
    ignored). nx=True mimics real SET...NX: returns None instead of
    overwriting if the key already exists (rework item 2: the
    dedup key is now reserved atomically BEFORE sending)."""

    def __init__(self):
        self.store: dict[str, str] = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.store:
            return None
        self.store[key] = value
        return True

    async def delete(self, key):
        self.store.pop(key, None)


# ── M1: stale cards ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stale_cards_over_4h_listed_and_fresh_excluded(make_board, make_task, monkeypatch):
    from app.services.daily_metrics_digest import compute_daily_metrics

    # compute_daily_metrics(session=None) opens its own session via
    # app.database.engine — point that at the SQLite test engine the
    # fixtures above write to (established pattern, e.g.
    # tests/test_agent_create_flow.py:176).
    monkeypatch.setattr("app.database.engine", test_engine)

    board = await make_board()
    now = utcnow()

    stale = await make_task(
        board.id, title="Stale Card", status="in_progress",
        updated_at=now - timedelta(hours=5),
    )
    fresh = await make_task(
        board.id, title="Fresh Card", status="in_progress",
        updated_at=now - timedelta(hours=1),
    )

    metrics = await compute_daily_metrics(None, now=now)

    stale_ids = {c["id"] for c in metrics["stale_cards"]}
    assert str(stale.id) in stale_ids
    assert str(fresh.id) not in stale_ids
    entry = next(c for c in metrics["stale_cards"] if c["id"] == str(stale.id))
    assert entry["title"] == "Stale Card"
    assert entry["status"] == "in_progress"
    assert entry["hours_still"] >= 4.9


# ── M2: reviews to lead ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_reviews_to_lead_counted(make_board, make_task, make_agent, monkeypatch):
    from app.services.daily_metrics_digest import compute_daily_metrics

    monkeypatch.setattr("app.database.engine", test_engine)

    board = await make_board()
    lead = await make_agent(name="Lead", is_board_lead=True)
    other = await make_agent(name="Not Lead", is_board_lead=False)
    task1 = await make_task(board.id, title="T1")
    task2 = await make_task(board.id, title="T2")

    await _add_activity_event(
        "task.review_handoff", task_id=task1.id, agent_id=lead.id,
    )
    await _add_activity_event(
        "task.review_handoff", task_id=task2.id, agent_id=other.id,
    )

    metrics = await compute_daily_metrics(None, now=utcnow())

    assert metrics["reviews_total_24h"] == 2
    assert metrics["reviews_to_lead_24h"] == 1


# ── M3: double dispatch vs healer repeat ──────────────────────────────────

@pytest.mark.asyncio
async def test_double_dispatch_vs_healer_repeat(make_board, make_task, monkeypatch):
    from app.services.daily_metrics_digest import compute_daily_metrics

    monkeypatch.setattr("app.database.engine", test_engine)

    board = await make_board()
    task = await make_task(board.id, title="Flaky Card")
    now = utcnow()

    # Paar 1: auto_dispatched -> auto_dispatched binnen 15 min = double_dispatch
    await _add_activity_event(
        "task.auto_dispatched", task_id=task.id, created_at=now - timedelta(minutes=30),
    )
    await _add_activity_event(
        "task.auto_dispatched", task_id=task.id, created_at=now - timedelta(minutes=25),
    )
    # Paar 2: auto_dispatched -> undispatched_recovery binnen 15 min = healer_repeat
    await _add_activity_event(
        "task.undispatched_recovery", task_id=task.id, created_at=now - timedelta(minutes=10),
    )

    metrics = await compute_daily_metrics(None, now=now)

    assert metrics["double_dispatch_24h"] == 1
    assert metrics["healer_repeats_24h"] == 1


# ── M4: hand status changes grouped by reason ─────────────────────────────

@pytest.mark.asyncio
async def test_hand_status_changes_grouped_by_reason(make_board, make_task, monkeypatch):
    from app.services.daily_metrics_digest import compute_daily_metrics

    monkeypatch.setattr("app.database.engine", test_engine)

    board = await make_board()
    task = await make_task(board.id, title="T")

    await _add_task_event(task.id, changed_by="user", reason="blocked_manually")
    await _add_task_event(task.id, changed_by="user", reason="blocked_manually")
    await _add_task_event(task.id, changed_by="user", reason="priority_bump")
    await _add_task_event(task.id, changed_by="agent", reason="ignored")

    metrics = await compute_daily_metrics(None, now=utcnow())

    assert metrics["hand_status_changes_24h"] == 3
    assert metrics["hand_status_changes_by_reason"] == {
        "blocked_manually": 2,
        "priority_bump": 1,
    }


# ── 24h window respected (rework item 4 / review report T2) ────────
# The original M2/M3/M4 tests put all events at "now" — the
# cutoff was untested (if you removed it, all 8 tests stayed green). These
# three tests each create one event outside (>24h) and one inside
# (<24h) the window and can be sabotaged at the cutoff before the N4 fix.

@pytest.mark.asyncio
async def test_hand_status_changes_respects_24h_window(make_board, make_task, monkeypatch):
    from app.services.daily_metrics_digest import compute_daily_metrics

    monkeypatch.setattr("app.database.engine", test_engine)

    board = await make_board()
    task = await make_task(board.id, title="T")
    now = utcnow()

    await _add_task_event(
        task.id, changed_by="user", reason="too_old", created_at=now - timedelta(hours=25),
    )
    await _add_task_event(
        task.id, changed_by="user", reason="fresh_enough", created_at=now - timedelta(hours=23),
    )

    metrics = await compute_daily_metrics(None, now=now)

    assert metrics["hand_status_changes_24h"] == 1
    assert metrics["hand_status_changes_by_reason"] == {"fresh_enough": 1}


@pytest.mark.asyncio
async def test_reviews_to_lead_respects_24h_window(make_board, make_task, make_agent, monkeypatch):
    from app.services.daily_metrics_digest import compute_daily_metrics

    monkeypatch.setattr("app.database.engine", test_engine)

    board = await make_board()
    lead = await make_agent(name="Lead", is_board_lead=True)
    task = await make_task(board.id, title="T")
    now = utcnow()

    await _add_activity_event(
        "task.review_handoff", task_id=task.id, agent_id=lead.id,
        created_at=now - timedelta(hours=25),
    )
    await _add_activity_event(
        "task.review_handoff", task_id=task.id, agent_id=lead.id,
        created_at=now - timedelta(hours=23),
    )

    metrics = await compute_daily_metrics(None, now=now)

    assert metrics["reviews_total_24h"] == 1
    assert metrics["reviews_to_lead_24h"] == 1


@pytest.mark.asyncio
async def test_dispatch_pairs_respects_24h_window(make_board, make_task, monkeypatch):
    from app.services.daily_metrics_digest import compute_daily_metrics

    monkeypatch.setattr("app.database.engine", test_engine)

    board = await make_board()
    task = await make_task(board.id, title="Flaky Card")
    now = utcnow()

    # Both events and therefore the pair lie completely outside the
    # 24h window -> must count neither as double_dispatch nor healer_repeat.
    await _add_activity_event(
        "task.auto_dispatched", task_id=task.id,
        created_at=now - timedelta(hours=25, minutes=10),
    )
    await _add_activity_event(
        "task.auto_dispatched", task_id=task.id,
        created_at=now - timedelta(hours=25),
    )

    metrics = await compute_daily_metrics(None, now=now)

    assert metrics["double_dispatch_24h"] == 0
    assert metrics["healer_repeats_24h"] == 0


# ── format_digest ──────────────────────────────────────────────────────

def test_format_digest_is_short_ascii():
    """Rework item 5 (review report T1): the zero values "3"/"2"/"1"/"4"
    from the original probe were already trivially in the digest skeleton
    (date, "M3:", "4 h still") — now unambiguous, non-overlapping
    numbers per metric, checked against the concrete line, not just "in
    text"."""
    from app.services.daily_metrics_digest import format_digest

    metrics = {
        "stale_cards": [
            {"id": "x", "title": "Some Card " * 6, "status": "in_progress", "hours_still": 5.2},
        ],
        "reviews_to_lead_24h": 9,
        "reviews_total_24h": 13,
        "double_dispatch_24h": 6,
        "healer_repeats_24h": 8,
        "hand_status_changes_24h": 11,
        "hand_status_changes_by_reason": {"blocked_manually": 7, "priority_bump": 4},
    }

    text = format_digest(metrics)

    lines = text.splitlines()
    assert len(lines) <= 14
    assert text.isascii()
    assert "5.2" in text or "5,2" in text  # stale hours
    assert "M2: 9 von 13 Reviews beim Lead" in text  # lang-de-ok
    assert "M3: 6 Doppel-Dispatch, 8 Healer-Wiederholungen" in text
    assert "M4: 11 Hand-Statuswechsel" in text


def test_format_digest_umlaut_title_becomes_ascii():
    """Rework item 1 (blocker B1): a card title with umlauts must not
    make format_digest fail (the old `assert text.isascii()`
    threw live on 482/1134 card titles)."""
    from app.services.daily_metrics_digest import format_digest

    metrics = {
        "stale_cards": [
            {
                "id": "x",
                "title": "seitwärts groß",  # lang-de-ok
                "status": "in_progress",
                "hours_still": 29.0,
            },
        ],
        "reviews_to_lead_24h": 0,
        "reviews_total_24h": 0,
        "double_dispatch_24h": 0,
        "healer_repeats_24h": 0,
        "hand_status_changes_24h": 0,
        "hand_status_changes_by_reason": {},
    }

    text = format_digest(metrics)

    assert text.isascii()
    assert "seitwaerts gross" in text


# ── DailyMetricsDigest scheduling ────────────────────────────────────────

@pytest.mark.asyncio
async def test_maybe_send_once_per_day_and_respects_hour(monkeypatch):
    import app.services.daily_metrics_digest as mod

    fake_redis = _FakeRedis()
    monkeypatch.setattr(mod, "get_redis", AsyncMock(return_value=fake_redis))
    monkeypatch.setattr(mod, "send_report", AsyncMock(return_value=(True, [])))
    monkeypatch.setattr(
        mod, "compute_daily_metrics",
        AsyncMock(return_value={
            "stale_cards": [], "reviews_to_lead_24h": 0, "reviews_total_24h": 0,
            "double_dispatch_24h": 0, "healer_repeats_24h": 0,
            "hand_status_changes_24h": 0, "hand_status_changes_by_reason": {},
        }),
    )
    monkeypatch.setattr(mod.settings, "daily_metrics_hour", 7)
    monkeypatch.setattr(mod.settings, "daily_metrics_enabled", True)

    digest = mod.DailyMetricsDigest()

    before_hour = utcnow().replace(hour=6, minute=0, second=0, microsecond=0)
    await digest._maybe_send(before_hour)
    mod.send_report.assert_not_called()

    after_hour = before_hour.replace(hour=7, minute=30)
    await digest._maybe_send(after_hour)
    mod.send_report.assert_called_once()

    # Second call on the same calendar day -> no further send.
    later_same_day = after_hour.replace(hour=20)
    await digest._maybe_send(later_same_day)
    mod.send_report.assert_called_once()


@pytest.mark.asyncio
async def test_disabled_flag_sends_nothing(monkeypatch):
    import app.services.daily_metrics_digest as mod

    fake_redis = _FakeRedis()
    monkeypatch.setattr(mod, "get_redis", AsyncMock(return_value=fake_redis))
    monkeypatch.setattr(mod, "send_report", AsyncMock(return_value=(True, [])))
    monkeypatch.setattr(
        mod, "compute_daily_metrics",
        AsyncMock(return_value={
            "stale_cards": [], "reviews_to_lead_24h": 0, "reviews_total_24h": 0,
            "double_dispatch_24h": 0, "healer_repeats_24h": 0,
            "hand_status_changes_24h": 0, "hand_status_changes_by_reason": {},
        }),
    )
    monkeypatch.setattr(mod.settings, "daily_metrics_hour", 7)
    monkeypatch.setattr(mod.settings, "daily_metrics_enabled", False)

    digest = mod.DailyMetricsDigest()
    after_hour = utcnow().replace(hour=9, minute=0, second=0, microsecond=0)
    await digest._maybe_send(after_hour)

    mod.send_report.assert_not_called()


def test_background_starts_digest():
    """app.background wiring: daily_metrics_digest.start() next to intelligence.start()
    (pattern of tests/test_background_services_flag.py — source inspection instead of
    real start, because no Postgres/Redis service runs in CI)."""
    import inspect

    import app.background as bg_mod
    from app.services.daily_metrics_digest import daily_metrics_digest

    assert bg_mod.daily_metrics_digest is daily_metrics_digest
    src = inspect.getsource(bg_mod.start_background_services)
    assert "await daily_metrics_digest.start()" in src

    stop_src = inspect.getsource(bg_mod.stop_background_services)
    assert "daily_metrics_digest" in stop_src


# ── M5: token week (E0 baseline) ───────────────────────────────────────

def test_format_digest_shows_token_week():
    from app.services.daily_metrics_digest import format_digest

    metrics = {
        "usage_week": {
            "week": "2026-W39",
            "total_tokens": 1_863_200_000,
            "output_tokens": 4_700_000,
            "local_share": 0.0623,
            "local_output_share": 0.0817,
            "cost_usd": 851.81,
        },
    }

    lines = format_digest(metrics).splitlines()

    assert "M5: Tokens 2026-W39 bisher 1863.2 M (Output 4.7 M), lokal 6.2 % (Output 8.2 %), Listenpreis 852 USD" in lines


def test_format_digest_token_week_without_data():
    from app.services.daily_metrics_digest import format_digest

    assert "M5: Tokens diese Woche: keine Daten" in format_digest({"usage_week": None}).splitlines()  # lang-de-ok


@pytest.mark.asyncio
async def test_compute_daily_metrics_includes_token_week(session, monkeypatch):
    from datetime import datetime, timezone
    import uuid as _uuid

    from app.models.model_usage import ModelUsageEvent
    from app.services.daily_metrics_digest import compute_daily_metrics

    now = datetime(2026, 9, 24, 12, 0, tzinfo=timezone.utc)
    session.add(ModelUsageEvent(
        id=_uuid.uuid4(), harness="host", model="claude-opus-5", session_id="s",
        message_uuid=f"d-{_uuid.uuid4()}", input_tokens=7, output_tokens=3,
        cache_read_tokens=0, cache_write_tokens=0, cost_usd=0.5,
        ts=datetime(2026, 9, 22, tzinfo=timezone.utc), source_file="/x.jsonl",
    ))
    await session.commit()

    metrics = await compute_daily_metrics(session, now=now)

    assert metrics["usage_week"]["week"] == "2026-W39"
    assert metrics["usage_week"]["total_tokens"] == 10
    assert metrics["usage_week"]["output_tokens"] == 3
    assert metrics["usage_week"]["cost_usd"] == pytest.approx(0.5)


@pytest.mark.asyncio
async def test_token_week_failure_keeps_the_other_metrics(session, monkeypatch):
    from app.services import daily_metrics_digest as dmd

    async def boom(*_a, **_k):
        raise RuntimeError("usage query broken")

    monkeypatch.setattr(dmd, "_usage_week", boom)

    metrics = await dmd.compute_daily_metrics(session)

    assert metrics["usage_week"] == {"error": True}
    assert "stale_cards" in metrics
    assert "M5: Tokens diese Woche: nicht verfuegbar" in dmd.format_digest(metrics).splitlines()  # lang-de-ok


# ── MC first: the same numbers on Home ────────────────────────────────

@pytest.mark.asyncio
async def test_daily_metrics_endpoint_serves_the_digest_numbers(auth_client, session):
    from datetime import datetime, timezone
    import uuid as _uuid

    from app.models.model_usage import ModelUsageEvent

    session.add(ModelUsageEvent(
        id=_uuid.uuid4(), harness="host", model="claude-opus-5", session_id="s",
        message_uuid=f"e-{_uuid.uuid4()}", input_tokens=5, output_tokens=4,
        cache_read_tokens=0, cache_write_tokens=0, cost_usd=0.25,
        ts=datetime.now(timezone.utc), source_file="/x.jsonl",
    ))
    await session.commit()

    resp = await auth_client.get("/api/v1/system/daily-metrics")

    assert resp.status_code == 200
    body = resp.json()
    assert body["stale_cards"] == []
    assert body["reviews_total_24h"] == 0
    assert body["usage_week"]["total_tokens"] == 9
    assert body["usage_week"]["cost_usd"] == pytest.approx(0.25)
    assert "computed_at" in body


@pytest.mark.asyncio
async def test_daily_metrics_endpoint_requires_login(client):
    assert (await client.get("/api/v1/system/daily-metrics")).status_code in (401, 403)
