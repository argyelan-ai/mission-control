"""Daily metrics digest — "four metrics, daily" (run 3; today M1–M6).

Once a day (from settings.daily_metrics_hour, a UTC hour — no time-zone
setting in the system, containers run on UTC) send the metrics as a
report:

  M1 stale_cards               — open cards without movement > 4h
  M2 reviews_to_lead / total   — task.review_handoff events of the last 24h,
                                  how many went to a board lead
  M3 double_dispatch/healer    — dispatch events (< 15 min apart) per task:
                                  both auto_dispatched -> double_dispatch,
                                  otherwise -> healer_repeat
  M4 hand_status_changes       — task_events with changed_by='user' of the
                                  last 24h, grouped by reason
  M5 usage_week                — tokens of the current ISO week, local
                                  share, list price (E0 baseline,
                                  app/services/usage_baseline.py)
  M6 operator_minutes_7d       — operator minutes per finished job, median
                                  of the last 7 days (estimate, rules:
                                  app/services/operator_minutes.py)

Pattern: app/services/intelligence.py (singleton, asyncio loop, Redis dedup
for "once a day").
"""

import asyncio
import logging
import unicodedata
from datetime import timedelta

from sqlalchemy import func
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.database import async_session_maker
from app.models.activity import ActivityEvent
from app.models.agent import Agent
from app.models.task import Task, TaskComment, TaskEvent
from app.redis_client import get_redis
from app.services.operator_reports import send_report
from app.utils import ensure_aware, utcnow

logger = logging.getLogger("mc.daily_metrics_digest")

_OPEN_STATUSES = ("in_progress", "review", "waiting", "blocked", "user_test")
_STALE_THRESHOLD = timedelta(hours=4)
_LOOKBACK_24H = timedelta(hours=24)
_DISPATCH_EVENT_TYPES = (
    "task.auto_dispatched",
    "task.orphaned_run_redispatched",
    "task.undispatched_recovery",
)
_DISPATCH_PAIR_WINDOW = timedelta(minutes=15)


async def compute_daily_metrics(session: AsyncSession | None, *, now=None) -> dict:
    """Compute the metrics.

    ``session`` is used when given (the caller manages its lifetime
    itself); without a session, an own one is opened via
    ``async_session_maker()`` and closed afterwards. Plain
    SQLModel ``select()`` + Python post-processing — runs unchanged on
    SQLite (tests) and Postgres.
    """
    now = ensure_aware(now) if now is not None else utcnow()
    if session is not None:
        return await _compute(session, now)
    async with async_session_maker() as own_session:
        return await _compute(own_session, now)


async def _compute(session: AsyncSession, now) -> dict:
    stale_cards = await _stale_cards(session, now)
    reviews_to_lead, reviews_total = await _reviews_to_lead(session, now)
    double_dispatch, healer_repeats = await _dispatch_pairs(session, now)
    hand_total, hand_by_reason = await _hand_status_changes(session, now)
    try:
        usage_week = await _usage_week(session, now)
    except Exception as e:
        # M5 is additive — a broken usage query must not swallow M1–M4.
        logger.warning("DailyMetricsDigest: usage week failed (non-critical): %s", e)
        usage_week = {"error": True}
    try:
        operator_minutes = await _operator_minutes_7d(session, now)
    except Exception as e:
        # M6 is additive as well — never swallow M1–M5.
        logger.warning("DailyMetricsDigest: operator minutes failed (non-critical): %s", e)
        operator_minutes = {"error": True}
    return {
        "stale_cards": stale_cards,
        "reviews_to_lead_24h": reviews_to_lead,
        "reviews_total_24h": reviews_total,
        "double_dispatch_24h": double_dispatch,
        "healer_repeats_24h": healer_repeats,
        "hand_status_changes_24h": hand_total,
        "hand_status_changes_by_reason": hand_by_reason,
        "usage_week": usage_week,
        "operator_minutes_7d": operator_minutes,
    }


async def _stale_cards(session: AsyncSession, now) -> list[dict]:
    """M1: open cards whose last movement (updated_at, last TaskEvent,
    last TaskComment) is more than 4h ago.

    A chat session's answer (``chat_reply``) is not a movement of the card
    (round 5, r1 S1): "how far along are you?" must not take a hanging card
    off the list for 4h."""
    from app.comment_types import activity_comment_filter

    result = await session.exec(select(Task).where(Task.status.in_(_OPEN_STATUSES)))
    tasks = result.all()
    if not tasks:
        return []
    task_ids = [t.id for t in tasks]

    event_max_result = await session.exec(
        select(TaskEvent.task_id, func.max(TaskEvent.created_at))
        .where(TaskEvent.task_id.in_(task_ids))
        .group_by(TaskEvent.task_id)
    )
    event_max = dict(event_max_result.all())

    comment_max_result = await session.exec(
        select(TaskComment.task_id, func.max(TaskComment.created_at))
        .where(TaskComment.task_id.in_(task_ids), activity_comment_filter())
        .group_by(TaskComment.task_id)
    )
    comment_max = dict(comment_max_result.all())

    entries: list[dict] = []
    for task in tasks:
        candidates = [ensure_aware(task.updated_at)]
        ev_ts = event_max.get(task.id)
        if ev_ts is not None:
            candidates.append(ensure_aware(ev_ts))
        co_ts = comment_max.get(task.id)
        if co_ts is not None:
            candidates.append(ensure_aware(co_ts))
        last_movement = max(candidates)
        hours_still = (now - last_movement).total_seconds() / 3600
        if hours_still > _STALE_THRESHOLD.total_seconds() / 3600:
            entries.append(
                {
                    "id": str(task.id),
                    "title": task.title,
                    "status": task.status,
                    "hours_still": round(hours_still, 1),
                }
            )
    entries.sort(key=lambda e: e["hours_still"], reverse=True)
    return entries


async def _reviews_to_lead(session: AsyncSession, now) -> tuple[int, int]:
    """M2: task.review_handoff events of the last 24h, share sent to a board lead.

    N4 (review report): the cutoff runs directly in the SQL WHERE clause, no
    longer only after loading the complete event history into Python — the
    table keeps growing without limit (live: 18k+ activity_events)."""
    cutoff = now - _LOOKBACK_24H
    result = await session.exec(
        select(ActivityEvent).where(
            ActivityEvent.event_type == "task.review_handoff",
            ActivityEvent.created_at >= cutoff,
        )
    )
    events = result.all()
    if not events:
        return 0, 0

    lead_result = await session.exec(select(Agent.id).where(Agent.is_board_lead == True))  # noqa: E712
    lead_ids = set(lead_result.all())
    reviews_to_lead = sum(1 for e in events if e.agent_id in lead_ids)
    return reviews_to_lead, len(events)


async def _dispatch_pairs(session: AsyncSession, now) -> tuple[int, int]:
    """M3: dispatch events of the last 24h per task in order; consecutive
    pairs <= 15 min: both auto_dispatched -> double_dispatch,
    otherwise -> healer_repeat."""
    cutoff = now - _LOOKBACK_24H
    result = await session.exec(
        select(ActivityEvent).where(
            ActivityEvent.event_type.in_(_DISPATCH_EVENT_TYPES),
            ActivityEvent.created_at >= cutoff,
        )
    )
    events = [e for e in result.all() if e.task_id is not None]

    by_task: dict = {}
    for e in events:
        by_task.setdefault(e.task_id, []).append(e)

    double_dispatch = 0
    healer_repeats = 0
    for task_events in by_task.values():
        task_events.sort(key=lambda e: ensure_aware(e.created_at))
        for prev, cur in zip(task_events, task_events[1:]):
            diff = ensure_aware(cur.created_at) - ensure_aware(prev.created_at)
            if diff <= _DISPATCH_PAIR_WINDOW:
                if (
                    prev.event_type == "task.auto_dispatched"
                    and cur.event_type == "task.auto_dispatched"
                ):
                    double_dispatch += 1
                else:
                    healer_repeats += 1
    return double_dispatch, healer_repeats


async def _hand_status_changes(session: AsyncSession, now) -> tuple[int, dict[str, int]]:
    """M4: task_events with changed_by='user' of the last 24h, grouped by reason
    (no reason -> "ohne_grund")."""
    cutoff = now - _LOOKBACK_24H
    result = await session.exec(
        select(TaskEvent).where(
            TaskEvent.changed_by == "user",
            TaskEvent.created_at >= cutoff,
        )
    )
    events = result.all()

    by_reason: dict[str, int] = {}
    for e in events:
        reason = e.reason or "ohne_grund"
        by_reason[reason] = by_reason.get(reason, 0) + 1
    return len(events), by_reason


async def _usage_week(session: AsyncSession, now) -> dict | None:
    """M5: totals of the current ISO week from the E0 baseline (up to now).
    None when no usage has been harvested this week yet."""
    from app.services.usage_baseline import compute_weekly_baseline

    week = (await compute_weekly_baseline(session, weeks=1, now=now))["weeks"][-1]
    totals = week["totals"]
    if not totals["events"]:
        return None
    return {
        "week": week["week"],
        "total_tokens": totals["total_tokens"],
        "output_tokens": totals["output_tokens"],
        "local_share": totals["local_share"],
        "local_output_share": totals["local_output_share"],
        "cost_usd": totals["cost_usd"],
    }


async def _operator_minutes_7d(session: AsyncSession, now) -> dict:
    """M6: operator-minutes estimate over the jobs finished in the last 7
    days (7 instead of 24 h: per day there are too few for a median)."""
    from app.services.operator_minutes import operator_minutes_window

    return await operator_minutes_window(session, days=7, now=now)


_UMLAUT_MAP = str.maketrans(
    {
        "ä": "ae", "ö": "oe", "ü": "ue",  # lang-de-ok — transliteration table
        "Ä": "Ae", "Ö": "Oe", "Ü": "Ue",  # lang-de-ok
        "ß": "ss",  # lang-de-ok
    }
)


def _to_ascii(text: str) -> str:
    """Rewrite a string to ASCII instead of failing on it.

    Review report B1: card titles come from the live DB and often contain
    umlauts (live 482/1134 titles) — an `assert text.isascii()` meant the
    report never came about in practice. First replace umlauts on purpose
    (ae/oe/ue/ss stays readable instead of vanishing), then fold away the
    rest (e.g. emoji) best-effort via NFKD normalisation."""
    text = text.translate(_UMLAUT_MAP)
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")


def format_digest(metrics: dict, *, now=None) -> str:
    """Format the metrics as a short German ASCII report
    (<= 14 lines — fit for Telegram/Slack, no umlauts)."""
    now = ensure_aware(now) if now is not None else utcnow()
    today = now.strftime("%Y-%m-%d")
    lines: list[str] = [f"Taeglicher Messzahlen-Digest ({today})"]

    lines.append("")
    lines.append("M1: Karten ueber 4 h still")
    stale_cards = metrics.get("stale_cards") or []
    if not stale_cards:
        lines.append("  keine")
    else:
        for card in stale_cards[:3]:
            title = _to_ascii(card["title"])[:40]
            lines.append(
                f"  {title} ({card['status']}, {card['hours_still']} h)"
            )

    lines.append(
        f"M2: {metrics.get('reviews_to_lead_24h', 0)} von "
        f"{metrics.get('reviews_total_24h', 0)} Reviews beim Lead"
    )

    lines.append(
        f"M3: {metrics.get('double_dispatch_24h', 0)} Doppel-Dispatch, "
        f"{metrics.get('healer_repeats_24h', 0)} Healer-Wiederholungen"
    )

    by_reason = metrics.get("hand_status_changes_by_reason") or {}
    top_reasons = sorted(by_reason.items(), key=lambda kv: kv[1], reverse=True)[:3]
    reasons_str = (
        ", ".join(f"{_to_ascii(r)}: {c}" for r, c in top_reasons) if top_reasons else "keine"
    )
    lines.append(
        f"M4: {metrics.get('hand_status_changes_24h', 0)} Hand-Statuswechsel "
        f"({reasons_str})"
    )

    usage = metrics.get("usage_week")
    if usage and usage.get("error"):
        lines.append("M5: Tokens diese Woche: nicht verfuegbar")
    elif usage:
        def _pct(share):
            return "-" if share is None else f"{share * 100:.1f} %"

        lines.append(
            f"M5: Tokens {usage['week']} bisher {usage['total_tokens'] / 1e6:.1f} M "
            f"(Output {usage['output_tokens'] / 1e6:.1f} M), lokal {_pct(usage['local_share'])} "
            f"(Output {_pct(usage['local_output_share'])}), "
            f"Listenpreis {usage['cost_usd']:.0f} USD"
        )
    elif "usage_week" in metrics:
        lines.append("M5: Tokens diese Woche: keine Daten")

    om = metrics.get("operator_minutes_7d")
    if om and om.get("error"):
        lines.append("M6: Bedienminuten je fertigem Auftrag: nicht verfuegbar")
    elif om and om.get("jobs"):
        median = om["median_minutes"]
        median_str = f"{median:.0f}" if float(median).is_integer() else f"{median:.1f}"
        lines.append(
            f"M6: Bedienminuten je fertigem Auftrag (Median, Schaetzung, 7 T): "
            f"{median_str} min bei {om['jobs']} Auftraegen, "
            f"{om.get('jobs_over_target', 0)} ueber 15 min"
        )
    elif om is not None:
        lines.append("M6: Bedienminuten je fertigem Auftrag: keine fertigen Auftraege (7 T)")

    # Belt-and-braces: anything that has not gone through _to_ascii yet (e.g.
    # a future field) silently falls back to ASCII here instead of
    # swallowing the whole send (before: assert -> AssertionError, caught in
    # _maybe_send, and the whole day stayed silent).
    return _to_ascii("\n".join(lines))


class DailyMetricsDigest:
    """Singleton: once a day (from settings.daily_metrics_hour, UTC) compute
    and send the metrics digest. Redis dedup per calendar day
    (pattern: intelligence._maybe_daily_destillation)."""

    def __init__(self) -> None:
        self._running = False
        self._task: asyncio.Task | None = None

    async def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._run_loop())
        logger.info("DailyMetricsDigest started")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        logger.info("DailyMetricsDigest stopped")

    async def _run_loop(self) -> None:
        try:
            while self._running:
                try:
                    await self._maybe_send(utcnow())
                except asyncio.CancelledError:
                    return
                except Exception as e:
                    logger.warning("DailyMetricsDigest tick failed (non-critical): %s", e)
                await asyncio.sleep(600)  # check every 10 minutes
        except asyncio.CancelledError:
            pass

    async def _maybe_send(self, now) -> None:
        """now.hour is checked against settings.daily_metrics_hour — both
        UTC (no TZ setting in the system, containers run on UTC; see the
        field comment in config.py)."""
        try:
            if not settings.daily_metrics_enabled:
                return
            if now.hour < settings.daily_metrics_hour:
                return

            redis = await get_redis()
            dedup_key = f"mc:daily_metrics_digest:{now.strftime('%Y-%m-%d')}"

            # N1 (review report): reserve the key atomically BEFORE computing/
            # sending (SET NX). Before, it was set only AFTER sending — if
            # just the `set` failed (e.g. a Redis blip between GET and SET),
            # the report went out again on every 10-minute tick. With NX the
            # reservation itself is the dedup boundary.
            acquired = await redis.set(dedup_key, "1", nx=True, ex=20 * 3600)
            if not acquired:
                return

            try:
                metrics = await compute_daily_metrics(None, now=now)
                delivered, results = await send_report(format_digest(metrics, now=now))
                # N2 (review report): evaluate send_report's return value.
                # Without a configured channel send_report returns (False, [])
                # WITHOUT its own log — the day still counts as "done"
                # (no channel = no spam tomorrow morning), but it only stays
                # visible if we warn ourselves.
                if not delivered:
                    logger.warning(
                        "DailyMetricsDigest: send_report delivered nothing (results=%s)",
                        results,
                    )
            except Exception:
                # Take the reservation back so the next tick (in <=10 min)
                # tries again instead of waiting until tomorrow.
                try:
                    await redis.delete(dedup_key)
                except Exception as cleanup_err:
                    logger.warning(
                        "DailyMetricsDigest: Dedup-Key-Cleanup fehlgeschlagen: %s",
                        cleanup_err,
                    )
                raise
        except Exception as e:
            logger.warning("DailyMetricsDigest send failed (non-critical): %s", e)


daily_metrics_digest = DailyMetricsDigest()
