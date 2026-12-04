"""Telemetry history of 1h per host (stage v2 §6, PR 3).

Write path A (mandatory, see spec): this module hooks into the
EXISTING 5s poll of ``GET /hosts/{id}/metrics`` (frontend SlotStage/
useGpuSparkline) — every successful call writes at most one point
every HISTORY_DEDUPE_SECONDS into a Redis ring. No second SSH path.

Write path B (background sampler, setting HOST_METRICS_HISTORY_SAMPLER)
was deliberately NOT built: runtime_manager.get_host_metrics() opens a real
SSH connection + nvidia-smi/free call per host for kind=="ssh"
(_ssh_run) — an every-5s sampler for every registered host, whether or not a
browser is open, would multiply the fleet's SSH load. For
kind=="agent" it would be cheap (only the last pushed snapshot), but
a mixed sampler (cheap for agent, expensive for ssh) is more complexity
than the benefit justifies, as long as PR 3 (SlotStage/stage) requires an open
browser anyway. See the PR description for the full trade-off.
"""

from __future__ import annotations

import json
import logging
import time

import redis.asyncio as aioredis

from app.redis_client import RedisKeys

logger = logging.getLogger(__name__)

# 720 points @ 5s poll interval = 1h window (spec §6).
HISTORY_MAX_POINTS = 720
HISTORY_WINDOW_SECONDS = 3600
# Dedupe: the frontend polls every 5s per host, but several tabs/clients
# can poll the same host at the same time — one point per 4s is enough for
# a 1h/720-point resolution and prevents duplicate/condensed points.
HISTORY_DEDUPE_SECONDS = 4

# How often (at most) a Redis error on ring writing is logged, per host —
# prevents log spam when Redis is down for a longer time (at a 5s poll
# that would otherwise be 12 identical errors per minute).
_ERROR_LOG_THROTTLE_SECONDS = 60
_last_error_logged_at: dict[str, float] = {}


def metrics_to_history_point(metrics: dict, *, t: float | None = None) -> dict:
    """Map the host_metrics() return dict to a history point.

    ``fan`` exists in none of the existing metric sources (SSH parsing of
    nvidia-smi/free, node agent telemetry) — so it always stays ``None``,
    as the spec provides ("fan null if not present")."""
    return {
        "t": t if t is not None else time.time(),
        "gpu": metrics.get("gpu_util_pct"),
        "ram_used": metrics.get("ram_used_mb"),
        "ram_total": metrics.get("ram_total_mb"),
        "temp": metrics.get("gpu_temp_c"),
        "fan": metrics.get("fan_pct"),
    }


async def record_metrics_point(redis: aioredis.Redis, host_id: str, metrics: dict) -> bool:
    """Write a history point for ``host_id``, deduplicated atomically.

    Review finding rev-437: the earlier version read the last timestamp and
    only then wrote — with two simultaneous calls (several open
    tabs/clients poll the same host) both could see the read BEFORE the
    other's write and bypass the dedupe (double point in the
    same 4s window). Now: ``SET NX EX HISTORY_DEDUPE_SECONDS`` on a
    separate marker key — Redis guarantees that exactly ONE simultaneous
    caller gets the marker (atomic operation, no read-then-write).
    Only that one writes the point.

    Intended only for successful, GPU-carrying metric calls — the caller
    (routers/hosts.py) calls this only for ``metrics.get("reachable")`` and
    kind in (ssh, agent). Returns True if written, otherwise
    False (dedupe window still open, or someone else just
    won it) — useful for tests."""
    marker_key = RedisKeys.host_metrics_history_dedupe_marker(host_id)
    won_marker = await redis.set(marker_key, "1", nx=True, ex=HISTORY_DEDUPE_SECONDS)
    if not won_marker:
        return False

    key = RedisKeys.host_metrics_history(host_id)
    point = metrics_to_history_point(metrics)
    await redis.rpush(key, json.dumps(point))
    await redis.ltrim(key, -HISTORY_MAX_POINTS, -1)
    return True


def log_history_failure(host_id: str, op: str, exc: Exception) -> None:
    """Log a failed ring access (write OR read),
    throttled to at most 1x/_ERROR_LOG_THROTTLE_SECONDS per host — at a
    5s poll that would otherwise be 12 identical warnings per minute while
    Redis is down (review finding rev-437). ``op`` is only for the log line
    ("written"/"read") — the throttle itself is per host, not per
    operation, so a flapping Redis does not log twice as often.
    Shared function for ``record_metrics_point_safe`` (write),
    ``read_history_safe`` (read) and the router (error already at
    ``get_redis()``, before either of the two)."""
    now = time.time()
    last_logged = _last_error_logged_at.get(host_id, 0.0)
    if now - last_logged >= _ERROR_LOG_THROTTLE_SECONDS:
        _last_error_logged_at[host_id] = now
        logger.warning(
            "Telemetry history for host %s could not be %s "
            "(throttled log, max. 1/%ss): %s",
            host_id, op, _ERROR_LOG_THROTTLE_SECONDS, exc,
        )


async def record_metrics_point_safe(redis: aioredis.Redis, host_id: str, metrics: dict) -> bool:
    """Like ``record_metrics_point``, but swallows every error.

    The telemetry history is a by-product of the 5s metrics poll, never
    its purpose — if Redis goes down or the JSON serializer raises, that must
    NEVER drag down the actual ``GET /hosts/{id}/metrics`` call (the SlotStage poll of
    the whole page) (review finding rev-437). Returns False
    if nothing was written (error OR dedupe)."""
    try:
        return await record_metrics_point(redis, host_id, metrics)
    except Exception as e:
        log_history_failure(host_id, "written", e)
        return False


async def read_history(
    redis: aioredis.Redis, host_id: str, window_seconds: int = HISTORY_WINDOW_SECONDS
) -> list[dict]:
    """Read the ring, filtered to the last ``window_seconds``.

    Empty ring or broken entries → empty/skipped points instead of
    5xx (same principle as host_metrics: never raise an error)."""
    key = RedisKeys.host_metrics_history(host_id)
    raw_points = await redis.lrange(key, 0, -1)
    cutoff = time.time() - window_seconds
    points: list[dict] = []
    for raw in raw_points:
        try:
            point = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if point.get("t", 0) >= cutoff:
            points.append(point)
    return points


async def read_history_safe(
    redis: aioredis.Redis, host_id: str, window_seconds: int = HISTORY_WINDOW_SECONDS
) -> list[dict]:
    """Like ``read_history``, but swallows every error (Redis down etc.) and
    returns an empty list instead of passing an exception upward —
    GET /{host_id}/metrics/history must always be able to answer 200 with
    ``points: []``, never 5xx (review finding rev-437). The throttled log
    shares its throttle with the write path (``log_history_failure``)."""
    try:
        return await read_history(redis, host_id, window_seconds)
    except Exception as e:
        log_history_failure(host_id, "read", e)
        return []
