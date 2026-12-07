"""The operator's clock — one place for "the operator's local time".

The zone is ``settings.usage_timezone``, from env ``USAGE_TIMEZONE``
(validated at startup in ``app.config``; unknown or empty → UTC).
docker-compose always passes ``USAGE_TIMEZONE`` (default ``UTC``), so under
compose it is the only variable that counts. Outside compose, ``TZ`` is used
only when ``USAGE_TIMEZONE`` is unset (set but empty means UTC, not ``TZ``).

Scheduler triggers, chat quiet hours, the waiting-timeout night pause, the
vault briefing, the runtime schedule loop, the morning briefing and the
live-voice budget day all read it from here, so an install anywhere in the
world gets its own days and hours. The helpers read the setting at call time.
One exception: the APScheduler instance gets its default zone once, when
``SchedulerService`` is built at import — so every scheduler trigger
(cron, daily, weekdays, weekly_custom) passes ``operator_tz()`` explicitly
and never relies on that default.
"""

from __future__ import annotations

import logging
from datetime import datetime, tzinfo
from zoneinfo import ZoneInfo

logger = logging.getLogger("mc.operator_time")

UTC_NAME = "UTC"


def resolve_zone(name: str | None) -> tuple[ZoneInfo, str]:
    """``(ZoneInfo, name)`` for an IANA name; UTC when empty or unknown."""
    cleaned = (name or "").strip()
    if cleaned:
        try:
            return ZoneInfo(cleaned), cleaned
        except Exception:  # noqa: BLE001 — a typo in the env must not break a caller
            logger.warning("unknown time zone %r — using UTC", cleaned)
    return ZoneInfo(UTC_NAME), UTC_NAME


def operator_tz_name() -> str:
    """IANA name of the operator's zone (``"UTC"`` when unset or unknown)."""
    from app.config import settings

    return resolve_zone(settings.usage_timezone)[1]


def operator_tz() -> tzinfo:
    """The operator's zone as a ``ZoneInfo`` (UTC when unset or unknown)."""
    from app.config import settings

    return resolve_zone(settings.usage_timezone)[0]


def operator_now() -> datetime:
    """Current time, aware, on the operator's clock."""
    return datetime.now(operator_tz())
