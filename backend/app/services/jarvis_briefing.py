"""Taegliches Jarvis-Morgenbriefing (ADR-062).

Ein Hintergrund-Loop (gleiche Konvention wie ``_vault_lint_loop`` /
``_vault_decay_loop`` in ``app.main``) generiert einmal taeglich um
``JARVIS_BRIEFING_HOUR`` (Europe/Zurich) ein kompaktes deutsches Morgenbriefing:

1. Aggregierte Vault-/Board-Daten holen — ueber den geteilten
   ``jarvis_core.mc_client`` (Self-Call gegen ``/agent/vault/briefing`` mit dem
   Jarvis-Token, exakt der V1.5-Briefing-Pfad: age_days, staleness, dedup).
2. Das Frontier-Modell (C1-Codepfad, ``jarvis_core.frontier``) schreibt daraus
   einen kurzen Briefing-Text (was offen ist, was neu ist, was Marks Entscheidung
   braucht).
3. Der Text wird als Vault-Note ``Morgenbriefing YYYY-MM-DD`` abgelegt (durable)
   und zusaetzlich in Redis gecacht (schneller, lag-freier Read-Path fuer das
   ``briefing``-Tool + Idempotenz-Guard).

Idempotent per day: the Redis key is set via ``SET NX``; a second run
on the same day is a no-op. If generation fails, the guard is released again,
so that a later run can try again.

Feature gate: active only with ``JARVIS_BRIEFING_ENABLED=true`` AND a set
``OPENAI_API_KEY``. Otherwise the loop does not even start.
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from app.config import settings

logger = logging.getLogger("mc.jarvis_briefing")


def _resolve_zurich():
    """Europe/Zurich tz, mit defensivem UTC-Fallback.

    Fehlt tzdata im Image (ZoneInfoNotFoundError), soll der Briefing-Loop NICHT
    dauerhaft crashen — dann laeuft er auf UTC-Basis weiter (die Uhrzeit ist dann
    UTC statt lokal, aber das Feature bleibt funktionsfaehig) und warnt einmal.
    """
    try:
        return ZoneInfo("Europe/Zurich")
    except Exception as e:  # noqa: BLE001 — tzdata missing → degrade to UTC
        logger.warning("tzdata Europe/Zurich unavailable (%s) — falling back to UTC", e)
        return timezone.utc


ZURICH = _resolve_zurich()
# 36h TTL: longer than a day, so the read path surely still finds today's
# briefing, but old days expire on their own.
BRIEFING_TTL_SECONDS = 36 * 3600
# Short TTL for the "__generating__" placeholder: if generation fails
# hard (process crash before the finally release kicks in), the guard must
# not block for 36h - after 15 min a retry on the same day is possible again.
PLACEHOLDER_TTL_SECONDS = 15 * 60

# jarvis_core lives in the repo root (live mount in the backend image, ADR-061). Soft
# import: if the package is missing, the feature stays silently inactive instead of
# endangering the start - identical to the jarvis_telegram convention.
try:
    from jarvis_core import frontier
    from jarvis_core import mc_client
    from jarvis_core import tools as jtools

    _JARVIS_CORE_OK = True
except Exception as _exc:  # noqa: BLE001 — degrade gracefully if package absent
    logger.error(
        "jarvis_core import failed — morning briefing DISABLED. Expected the "
        "jarvis_core package (repo-root live-mount at /app/jarvis_core, ADR-061). "
        "Error: %s",
        _exc,
    )
    _JARVIS_CORE_OK = False


def parse_hhmm(value: str, *, default: tuple[int, int] = (6, 30)) -> tuple[int, int]:
    """Parses 'HH:MM' -> (hour, minute); falls back to ``default`` on nonsense."""
    try:
        h_str, m_str = str(value).split(":", 1)
        h, m = int(h_str), int(m_str)
        if 0 <= h < 24 and 0 <= m < 60:
            return h, m
    except (ValueError, AttributeError):
        pass
    logger.warning("Invalid JARVIS_BRIEFING_HOUR %r — using default %02d:%02d", value, *default)
    return default


def seconds_until_next(hour: int, minute: int, now: datetime) -> float:
    """Seconds until the next time of day hour:minute (tz-aware ``now``).

    If the time has already passed today, it is the time
    tomorrow. Pure function - testable without real time.
    """
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return (target - now).total_seconds()


def _briefing_prompt(context_md: str, date_iso: str) -> tuple[str, str]:
    """System + user prompt for the frontier model."""
    system = (
        "Du schreibst das taegliche Morgenbriefing fuer Mark, den Operator eines "
        "AI-Agent-Command-Centers (Mission Control). Fasse die gelieferten Board-/"
        "Vault-Daten zu einem KURZEN, klaren deutschen Briefing zusammen. Struktur: "
        "1) was gerade offen/in Arbeit ist, 2) was neu ist, 3) was Marks Entscheidung "
        "braucht. Sei ehrlich zur Aktualitaet: die Daten tragen Altersangaben (z.B. "
        "'(vor 3 Tagen)') — uebernimm diese, praesentiere Altes nie als frisch. Wenn "
        "wenig los ist, sag das knapp statt zu fuellen. Keine Anrede-Floskeln, kein "
        "Meta-Kommentar. Maximal ~150 Woerter."
    )
    user = f"Datum: {date_iso}\n\nAggregierte Daten:\n{context_md or '(keine Daten)'}"
    return system, user


async def run_briefing_once(now: datetime | None = None) -> dict:
    """Generates + stores the morning briefing for TODAY (idempotent).

    Returns a status dict (for tests/logs). Does not raise - errors are
    returned as ``{"ok": False, ...}`` and the idempotency guard is
    released again.
    """
    if not (_JARVIS_CORE_OK and settings.jarvis_briefing_enabled):
        return {"ok": False, "reason": "disabled"}
    # Vault first, OPENAI_API_KEY as fallback — read per run, so a key saved
    # in the app works from the next briefing on, without a restart.
    from app.services.secrets_helper import effective_secret

    api_key = await effective_secret("openai_api_key")
    if not api_key:
        return {"ok": False, "reason": "disabled"}

    from app.redis_client import RedisKeys, get_redis

    now = now or datetime.now(ZURICH)
    date_iso = now.strftime("%Y-%m-%d")
    key = RedisKeys.jarvis_daily_briefing(date_iso)

    redis = await get_redis()
    # Short TTL only on the placeholder (W1): the finished text gets 36h below.
    acquired = await redis.set(key, "__generating__", nx=True, ex=PLACEHOLDER_TTL_SECONDS)
    if not acquired:
        logger.info("Morning briefing for %s already done/in progress — skip", date_iso)
        return {"ok": True, "skipped": True, "reason": "already_done_today", "date": date_iso}

    try:
        briefing = await mc_client.vault_briefing()
        context_md = jtools.format_briefing_as_context(briefing)
        system, user = _briefing_prompt(context_md, date_iso)
        text = await frontier.complete_text(
            system=system,
            user=user,
            api_key=api_key,
            model=settings.jarvis_frontier_model or None,
            max_tokens=frontier.BRIEFING_MAX_TOKENS,
        )
        if not text:
            raise RuntimeError("Frontier model returned no briefing text")

        # Read path + idempotency: put the real text under the same key.
        await redis.set(
            key,
            json.dumps({"date": date_iso, "text": text}),
            ex=BRIEFING_TTL_SECONDS,
        )
        # Durable vault note (upsert to a deterministic path via the title slug).
        await mc_client.vault_write_note(
            text,
            type="note",
            tags=["briefing", "jarvis"],
            title=f"Morgenbriefing {date_iso}",
        )
        logger.info("Morning briefing generated for %s (%d chars)", date_iso, len(text))
        return {"ok": True, "date": date_iso, "chars": len(text)}
    except Exception as e:  # noqa: BLE001 — release guard so a retry can run
        try:
            await redis.delete(key)
        except Exception:  # noqa: BLE001
            logger.warning("Failed to release briefing guard for %s", date_iso)
        logger.exception("Morning briefing generation failed for %s", date_iso)
        return {"ok": False, "error": str(e), "date": date_iso}


async def jarvis_briefing_loop() -> None:
    """Loop: sleeps until the next JARVIS_BRIEFING_HOUR, generates, repeats.

    Starts only when the feature is active. The OpenAI key is NOT checked here,
    but per run in ``run_briefing_once`` (vault first, env as
    fallback) - otherwise a key saved later in the app would only take effect after
    a restart. Per-iteration errors are logged, the loop keeps running; only a
    ``CancelledError`` (shutdown) aborts.
    """
    if not (_JARVIS_CORE_OK and settings.jarvis_briefing_enabled):
        logger.info("jarvis_briefing_loop not started (feature disabled)")
        return

    hour, minute = parse_hhmm(settings.jarvis_briefing_hour)
    logger.info("jarvis_briefing_loop started (daily at %02d:%02d Europe/Zurich)", hour, minute)
    while True:
        try:
            delay = seconds_until_next(hour, minute, datetime.now(ZURICH))
            await asyncio.sleep(delay)
            await run_briefing_once()
        except asyncio.CancelledError:
            logger.info("jarvis_briefing_loop cancelled")
            break
        except Exception as e:  # noqa: BLE001 — never kill the loop
            logger.error("jarvis_briefing_loop iteration error: %s", e, exc_info=True)
            # Short pause so an immediately recurring error does not cause a tight loop.
            await asyncio.sleep(60)
