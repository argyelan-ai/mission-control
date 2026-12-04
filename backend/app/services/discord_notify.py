"""One door for Discord alerts — with repeat suppression and digest.

Before, ``emit_event`` sent every warning to Discord immediately and
individually. Measured on the live DB (7 days): 164 alert events, 156 of them
warnings, single messages up to 13x word for word identical. Whoever gets that
much reads nothing anymore — the one message that counts drowns in the rest.

Two rules:

* **Repeat suppression.** Per key (event type + affected
  runtime/agent ID) a message goes out at most once per 60 minutes
  (Redis key ``mc:alert:dedup:<key>``, TTL 3600). Further hits in the window
  are counted and added at the next allowed send as
  "+N identical alerts in the last hour". Without an ID in the
  detail payload the normalized title fingerprint applies — numbers in the
  title (milliseconds) thus do not form a new topic.
* **Urgency decides the route.** ``critical`` ALWAYS goes out immediately
  and is NEVER deduped. ``error`` goes out immediately, warnings are collected
  and come as ONE message as soon as the time window is full or too
  many are waiting.
* **Escalation is not a repeat.** The suppression key remembers the level
  that opened the window. If a more urgent message arrives for the same key
  (``error`` after ``warning``), it goes out immediately,
  takes over the window, and the superseded warning drops out of the
  digest. Occasion 2026-10-20: the plain warning "endpoint unreachable"
  swallowed the later confirmed engine death with its cause
  (ADR-096 §11.4).

What does NOT happen here: suppressing the ActivityEvent. The history in the
UI stays complete — only the Discord channel gets quieter. Whoever wants to
trace an incident still finds it without gaps.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time

from app.config import settings
from app.redis_client import get_redis

logger = logging.getLogger("mc.discord_notify")

# Immediate delivery only for these levels. Warnings are collected.
IMMEDIATE_SEVERITIES = ("error", "critical")
DIGEST_SEVERITIES = ("warning",)

DIGEST_KEY = "mc:discord:digest"
ALERT_DEDUP_KEY_PREFIX = "mc:alert:dedup:"
ALERT_DEDUP_TTL_SECONDS = 3600
ALERT_DEDUP_COUNT_PREFIX = "mc:alert:dedupcnt:"
DIGEST_MAX_ITEMS = 20  # digest goes out earlier when this many are waiting

# Level in the suppression key: only a more urgent message breaks the window.
# critical never sees the key (always goes out), so it is missing here.
_SEVERITY_RANK = {"warning": 1, "error": 2}

# Both settable via .env (DISCORD_DIGEST_WINDOW_SECONDS /
# DISCORD_DEDUP_TTL_SECONDS), so the volume can be tuned without a code change.
DEDUP_TTL_SECONDS = settings.discord_dedup_ttl_seconds
DIGEST_WINDOW_SECONDS = settings.discord_digest_window_seconds

# Only bracketed measurements count as noise: "(342ms)", "(3 consecutive
# probes)", "(5 restarts)". Deliberately NOT every number — otherwise
# "deepseek-v4" collapses with "deepseek-v5" and two real runtimes become
# one topic. Better one message too many than a swallowed one.
_MEASURED = re.compile(r"\(\s*\d[^)]*\)")


def _topic(event_type: str, title: str) -> str:
    """Fingerprint of a topic.

    "responds slowly (342ms)" and "(501ms)" are the same problem, not
    two — otherwise the suppression never kicks in, because the watchdog
    measures a different value every 30s.
    """
    normalised = _MEASURED.sub("(#)", title)[:200]
    return hashlib.sha1(f"{event_type}|{normalised}".encode()).hexdigest()


def _affected_key(event_type: str, detail: dict | None, title: str) -> str:
    """Dedup key: (event type, affected runtime/agent ID).

    The ID comes from the detail payload (``slug``/``runtime_slug`` for
    runtimes, ``agent_name``/``agent_id`` for agents). If it is missing, the
    normalized title-topic fingerprint applies — a coarse key is better
    than no suppression.
    """
    affected = ""
    if detail:
        affected = str(
            detail.get("slug")
            or detail.get("runtime_slug")
            or detail.get("agent_name")
            or detail.get("agent_id")
            or detail.get("endpoint")
            or ""
        )
    if not affected:
        affected = _topic(event_type, title)
    return f"{event_type}|{affected}"


def _window_rank(raw) -> int:
    """Level that opened the current window.

    Keys from before the escalation rule carry ``1`` instead of the level: they
    count as a warning. Better one message too many than a swallowed one.
    """
    if isinstance(raw, bytes):
        raw = raw.decode(errors="replace")
    return _SEVERITY_RANK.get(str(raw), _SEVERITY_RANK["warning"])


async def _drop_superseded(redis, affected: str) -> None:
    """Take waiting warnings for the escalated key out of the digest.

    Otherwise they would arrive once more up to ``DIGEST_WINDOW_SECONDS`` AFTER
    the more urgent message, without its content. The history in the UI
    stays complete; only the channel does not say it twice.
    """
    for raw in await redis.lrange(DIGEST_KEY, 0, -1):
        try:
            item = json.loads(raw)
        except (ValueError, TypeError):
            continue
        if isinstance(item, dict) and item.get("key") == affected:
            await redis.lrem(DIGEST_KEY, 1, raw)


def _with_repeat_suffix(description: str, repeats: int) -> str:
    """Appends ' (+N identical alerts in the last hour)'."""
    if repeats <= 0:
        return description
    return f"{description} (+{repeats} identical alerts in the last hour)"


async def _deliver(title: str, description: str, severity: str = "warning") -> None:
    """Actual delivery. Separate function so tests can hook in here."""
    from app.services.discord import send_discord_notification
    from app.services.discord_router import notify_alert

    # The ops webhook is optional and quietly bows out without configuration
    # (discord.py). Where both routes are configured, the same message would
    # otherwise arrive twice — hence the channel post sits in the else.
    if settings.discord_webhook_ops:
        await send_discord_notification(
            title=title, description=description, severity=severity,
        )
    else:
        await notify_alert(title, description, severity)


async def notify_event(
    event_type: str,
    title: str,
    severity: str,
    *,
    detail: dict | None = None,
) -> str:
    """Submit an alert.

    Returns what happened to it — ``sent``, ``queued``,
    ``suppressed`` (repeat) or ``skipped`` (not alert-worthy).
    Never raises: a notification must not topple the workflow.

    Repeat suppression: (event_type, affected runtime/agent ID) goes out
    at most once per 60 minutes (``mc:alert:dedup:<key>``, TTL 3600).
    Suppressed repeats are counted and added at the next
    allowed send as "+N". ``critical`` bypasses the suppression
    and ALWAYS goes out immediately. A more urgent level for the same key
    (``error`` after ``warning``) is not a repeat: it goes out and
    takes over the window.
    """
    if severity not in IMMEDIATE_SEVERITIES and severity not in DIGEST_SEVERITIES:
        return "skipped"

    try:
        redis = await get_redis()

        # critical bypasses ALL suppression: always goes out immediately, is never
        # counted and never deduped.
        if severity == "critical":
            await _deliver(title, f"Event: {event_type}", severity)
            return "sent"

        # Key suppression: (event_type, affected runtime/agent ID) goes out
        # at most once per 60 minutes. The suppression key ``mc:alert:dedup:<key>``
        # (TTL 3600) IS the window: if it exists, a delivery already happened
        # in this window. The counter lives next to it in
        # ``mc:alert:dedupcnt:<key>`` (TTL 7200), so the repeats suppressed
        # in the window outlive the window and can be added at the
        # next allowed send as "+N" — a string key cannot do both:
        # suppression AND a surviving counter.
        # critical (above) sees neither of the two keys.
        affected = _affected_key(event_type, detail, title)
        dedup_key = f"{ALERT_DEDUP_KEY_PREFIX}{affected}"
        count_key = f"{ALERT_DEDUP_COUNT_PREFIX}{affected}"
        opened_by = await redis.get(dedup_key)
        escalation = False
        if opened_by is not None:
            # Same or quieter level: repeat. More urgent level
            # (error after warning): news — it goes out and takes over
            # the window, instead of being swallowed as a repeat.
            if _SEVERITY_RANK[severity] <= _window_rank(opened_by):
                await redis.incr(count_key)
                return "suppressed"
            escalation = True
        repeats = int(await redis.getdel(count_key) or 0)
        await redis.set(dedup_key, severity, ex=ALERT_DEDUP_TTL_SECONDS)
        if escalation:
            await _drop_superseded(redis, affected)

        # repeats > 0: the previous window collected repeats —
        # they are added here. Otherwise first message, no suffix.
        description = _with_repeat_suffix(f"Event: {event_type}", repeats)

        if severity in IMMEDIATE_SEVERITIES:
            await _deliver(title, description, severity)
            return "sent"

        await redis.rpush(DIGEST_KEY, json.dumps({
            "ts": time.time(),
            "title": title,
            "event_type": event_type,
            "severity": severity,
            "repeats": repeats,
            "key": affected,  # so an escalation can withdraw it
        }))
        return "queued"
    except Exception as e:  # noqa: BLE001 — notification is best-effort
        logger.warning("Discord notification failed: %s", e)
        return "skipped"


async def flush_digest() -> int:
    """Send collected warnings out as one message.

    Runs on the watchdog beat. Sends only when the time window has elapsed
    or too many are waiting — otherwise it keeps collecting. Returns the number
    of delivered warnings (0 = nothing done).
    """
    try:
        redis = await get_redis()
        count = await redis.llen(DIGEST_KEY)
        if not count:
            return 0

        if count < DIGEST_MAX_ITEMS:
            oldest_raw = await redis.lindex(DIGEST_KEY, 0)
            if oldest_raw:
                try:
                    oldest = json.loads(oldest_raw)
                    if time.time() - float(oldest.get("ts", 0)) < DIGEST_WINDOW_SECONDS:
                        return 0
                except (ValueError, TypeError):
                    pass  # unreadable entry: better send now

        # Empty atomically, so a second worker does not send the same again.
        items_raw = await redis.lrange(DIGEST_KEY, 0, -1)
        await redis.delete(DIGEST_KEY)

        items = []
        for raw in items_raw:
            try:
                items.append(json.loads(raw))
            except (ValueError, TypeError):
                continue
        if not items:
            return 0

        # Bundle repeats: "3x qwen-general unreachable"
        grouped: dict[str, dict] = {}
        for item in items:
            t = _topic(item.get("event_type", ""), item.get("title", ""))
            entry = grouped.setdefault(t, {"title": item.get("title", ""), "n": 0})
            entry["n"] += 1

        lines = []
        for entry in sorted(grouped.values(), key=lambda e: -e["n"]):
            prefix = f"{entry['n']}x " if entry["n"] > 1 else ""
            lines.append(f"• {prefix}{entry['title']}")

        minutes = max(1, round(DIGEST_WINDOW_SECONDS / 60))
        title = f"{len(items)} warnings collected"
        description = (
            "\n".join(lines[:25])
            + f"\n\nCollected over up to {minutes} minutes. "
            "Errors still come immediately."
        )
        await _deliver(title, description, "warning")
        return len(items)
    except Exception as e:  # noqa: BLE001 — best-effort
        logger.warning("Discord digest failed: %s", e)
        return 0
