"""One setting for the operator's time zone.

``settings.usage_timezone`` (env ``USAGE_TIMEZONE``, else ``TZ``, else UTC) is
the operator's local time. Every place that needs "the operator's clock" —
scheduler cron triggers, chat quiet hours, the waiting-timeout night pause, the
vault briefing day and greeting, the runtime schedule loop, the Jarvis morning
briefing, the live-voice budget day — reads it through
``app.services.operator_time``. No module hard-codes a city.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.config import Settings, settings

NY = "America/New_York"
APP_DIR = Path(__file__).resolve().parents[1] / "app"
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def new_york(monkeypatch):
    monkeypatch.setattr(settings, "usage_timezone", NY)
    monkeypatch.setattr(settings, "voice_live_budget_tz", "")
    return ZoneInfo(NY)


# ── the helper + the setting ────────────────────────────────────────────


def test_helper_follows_setting(new_york):
    from app.services.operator_time import operator_tz, operator_tz_name

    assert operator_tz() == new_york
    assert operator_tz_name() == NY


@pytest.mark.parametrize("bad", ["", "   ", "Not/AZone"])
def test_helper_falls_back_to_utc(monkeypatch, bad):
    from app.services.operator_time import operator_tz, operator_tz_name

    monkeypatch.setattr(settings, "usage_timezone", bad)
    assert operator_tz_name() == "UTC"
    assert operator_tz().utcoffset(datetime(2026, 7, 1)) == timezone.utc.utcoffset(None)


def test_invalid_setting_warns_and_becomes_utc(monkeypatch, caplog):
    monkeypatch.setenv("USAGE_TIMEZONE", "Mars/Olympus")
    with caplog.at_level(logging.WARNING):
        s = Settings()
    assert s.usage_timezone == "UTC"
    assert "Mars/Olympus" in caplog.text


def test_default_is_utc_without_env(monkeypatch):
    monkeypatch.delenv("USAGE_TIMEZONE", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.delenv("VOICE_LIVE_BUDGET_TZ", raising=False)
    s = Settings(_env_file=None)
    assert s.usage_timezone == "UTC"
    assert s.voice_live_budget_tz == ""


def test_existing_env_names_still_work(monkeypatch):
    monkeypatch.setenv("USAGE_TIMEZONE", NY)
    monkeypatch.setenv("VOICE_LIVE_BUDGET_TZ", "Asia/Tokyo")
    s = Settings(_env_file=None)
    assert s.usage_timezone == NY
    assert s.voice_live_budget_tz == "Asia/Tokyo"


# ── every former hard-coded place follows the setting ───────────────────


def test_scheduler_default_zone_and_cron_triggers(new_york):
    from types import SimpleNamespace

    from app.services.scheduler import SchedulerService

    svc = SchedulerService()
    assert str(svc._scheduler.timezone) == NY
    for job in (
        SimpleNamespace(schedule_type="cron", schedule_cron="0 9 * * *", start_date=None,
                        end_date=None, schedule_time=None, schedule_weekdays=None),
        SimpleNamespace(schedule_type="weekly_custom", schedule_cron=None, start_date=None,
                        end_date=None, schedule_time="09:00", schedule_weekdays=[0, 2]),
    ):
        kind, kw = svc._build_trigger(job)
        assert kind == "__trigger_object__"
        assert str(kw["__trigger__"].timezone) == NY


@pytest.mark.parametrize("schedule_type", ["daily", "weekdays"])
def test_scheduler_daily_and_weekday_triggers_follow_setting_after_start(
    monkeypatch, schedule_type
):
    """The APScheduler default zone is fixed when the service is built (at
    import). Daily / weekday jobs must still use the CURRENT operator zone, so
    they carry it explicitly — like cron and weekly_custom do."""
    from types import SimpleNamespace

    from app.services.scheduler import SchedulerService

    monkeypatch.setattr(settings, "usage_timezone", "UTC")
    svc = SchedulerService()  # built while the zone is still UTC
    monkeypatch.setattr(settings, "usage_timezone", NY)
    job = SimpleNamespace(schedule_type=schedule_type, schedule_cron=None, start_date=None,
                          end_date=None, schedule_time="09:00", schedule_weekdays=None)
    kind, kw = svc._build_trigger(job)
    assert kind == "cron"
    assert str(kw["timezone"]) == NY


@pytest.mark.asyncio
async def test_schedule_preview_uses_operator_zone(new_york):
    from app.routers.schedule import preview_firings

    out = await preview_firings({"schedule_type": "daily", "schedule_time": "09:00", "count": 1})
    first = datetime.fromisoformat(out["firings"][0])
    local = first.astimezone(new_york)
    assert (local.hour, local.minute) == (9, 0)


def test_chat_quiet_hours_use_operator_zone(new_york):
    from app.services.chat_outbound import _is_night

    # 03:00 UTC = 23:00 New York (EDT) → night there.
    assert _is_night(datetime(2026, 7, 1, 3, 0, tzinfo=timezone.utc)) is True
    # 12:00 UTC = 08:00 New York → day.
    assert _is_night(datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)) is False
    # 23:30 UTC = 19:30 New York → day (in UTC it would be night).
    assert _is_night(datetime(2026, 7, 1, 23, 30, tzinfo=timezone.utc)) is False


def test_waiting_quiet_window_uses_operator_zone(new_york):
    from app.services.task_runner import active_waiting_seconds

    # 02:00–04:00 UTC = 22:00–00:00 New York: one active hour, one quiet hour.
    start = datetime(2026, 7, 1, 2, 0, tzinfo=timezone.utc)
    end = datetime(2026, 7, 1, 4, 0, tzinfo=timezone.utc)
    assert active_waiting_seconds(start, end) == 3600


@pytest.mark.parametrize(
    "utc,expected",
    [
        # July (EDT, UTC-4) and January (EST, UTC-5): the bucket follows DST.
        (datetime(2026, 7, 1, 13, 0, tzinfo=timezone.utc), "morgens"),    # 09 local
        (datetime(2026, 1, 15, 13, 0, tzinfo=timezone.utc), "morgens"),   # 08 local
        (datetime(2026, 7, 1, 16, 0, tzinfo=timezone.utc), "mittags"),    # 12 local
        (datetime(2026, 1, 15, 16, 0, tzinfo=timezone.utc), "mittags"),   # 11 local
        (datetime(2026, 7, 1, 3, 0, tzinfo=timezone.utc), "nachts"),      # 23 local
    ],
)
def test_vault_time_of_day_uses_operator_zone(new_york, utc, expected):
    from app.routers.vault import _time_of_day_de

    assert _time_of_day_de(utc) == expected


def test_runtime_schedule_and_briefing_and_voice_use_operator_zone(new_york):
    from app.services import jarvis_briefing, runtime_schedule_service, voice_live_usage

    assert runtime_schedule_service._operator_now().tzinfo == new_york
    assert jarvis_briefing._operator_now().tzinfo == new_york
    assert voice_live_usage._tz() == new_york


def test_voice_budget_tz_overrides_operator_zone(new_york, monkeypatch):
    from app.services import voice_live_usage

    monkeypatch.setattr(settings, "voice_live_budget_tz", "Asia/Tokyo")
    assert voice_live_usage._tz() == ZoneInfo("Asia/Tokyo")


def test_chat_run_context_uses_the_same_helper(new_york):
    from app.services.chat_run_context import operator_zone

    assert operator_zone() == (new_york, NY)


# ── ratchet: no hard-coded home zone in shipped code / config ───────────


# Any IANA region/city literal ("Region/City"). Built from the region list, so
# this file names no city itself.
_ZONE_LITERAL = re.compile(
    r"\b(?:Africa|America|Antarctica|Asia|Atlantic|Australia|Europe|Indian|Pacific)/[A-Z][A-Za-z_]+"
)
# Ratchet: the only zone literals left in backend/app, per file. The count may
# only fall. (user.py: the per-user UI zone column default; agent_scoped.py:
# the same default when the column is empty.)
_ALLOWED_IN_APP = {"models/user.py": 1, "routers/agent_scoped.py": 1}
# The neutral example the deploy docs use.
_DOC_EXAMPLE = "America/New_York"


def test_no_hard_coded_operator_zone_in_backend_app():
    counts: dict[str, int] = {}
    for p in APP_DIR.rglob("*.py"):
        n = len(_ZONE_LITERAL.findall(p.read_text(encoding="utf-8")))
        if n:
            counts[p.relative_to(APP_DIR).as_posix()] = n
    grown = {
        f: n for f, n in counts.items() if n > _ALLOWED_IN_APP.get(f, 0)
    }
    assert grown == {}, (
        f"hard-coded time zone — use app.services.operator_time: {grown}"
    )


@pytest.mark.parametrize("rel", [".env.example", "docker-compose.yml"])
def test_no_hard_coded_operator_zone_in_deploy_config(rel):
    path = REPO_ROOT / rel
    if not path.exists():
        pytest.skip(f"{rel} not in this checkout")
    zones = set(_ZONE_LITERAL.findall(path.read_text(encoding="utf-8")))
    assert zones <= {_DOC_EXAMPLE}, f"{rel}: {sorted(zones)}"
