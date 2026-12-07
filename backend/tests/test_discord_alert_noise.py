"""Discord alerts: repetition lock + collective message for warnings.

Measured occasion (live DB, 7 days): 164 alert events, of which 156 warnings.
The same message arrived up to 13x verbatim ("endpoint unreachable"), and
every warning went out at once, one by one. The operator had switched off and stopped looking.

Two rules, pinned here:
  1. Repetition lock: the same topic within the time window goes out only
     ONCE. Numbers in the title (milliseconds, counters) do not make a new
     topic — otherwise the lock never applies.
  2. Urgency decides the route: error/critical immediately, warnings
     collected as one message.

The ActivityEvent itself remains untouched — the history in the UI
must not get gaps, only Discord gets quieter.
"""

import json

import pytest

from app.services import discord_notify


@pytest.fixture(autouse=True)
def _redis(fake_redis, monkeypatch):
    """discord_notify fetches Redis via get_redis() — point it at fakeredis."""
    async def _get():
        return fake_redis
    monkeypatch.setattr(discord_notify, "get_redis", _get)
    return fake_redis


@pytest.fixture
def sent(monkeypatch):
    """Intercepts what would actually go out to Discord."""
    calls = []

    async def _fake_send(title, description, severity="warning"):
        calls.append({"title": title, "description": description, "severity": severity})

    monkeypatch.setattr(discord_notify, "_deliver", _fake_send)
    return calls


# ── Dringlichkeit ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_error_geht_sofort_raus(sent):
    result = await discord_notify.notify_event(
        "agent.recreate_failed", "Agent: container recreation failed", "error",
    )
    assert result == "sent"
    assert len(sent) == 1
    assert sent[0]["severity"] == "error"


@pytest.mark.asyncio
async def test_critical_geht_sofort_raus(sent):
    result = await discord_notify.notify_event(
        "system.component_down", "Database unreachable", "critical",
    )
    assert result == "sent"
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_warnung_wird_gesammelt_statt_sofort_gesendet(sent):
    result = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable", "warning",
    )
    assert result == "queued"
    assert sent == [], "A single warning must not disturb the operator immediately"


@pytest.mark.asyncio
async def test_info_geht_gar_nicht_nach_discord(sent):
    result = await discord_notify.notify_event(
        "task.created", "New task created", "info",
    )
    assert result == "skipped"
    assert sent == []


# ── Wiederholungssperre ──────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_gleiche_meldung_zweimal_geht_nur_einmal_raus(sent):
    first = await discord_notify.notify_event(
        "agent.recreate_failed", "Agent: container recreation failed", "error",
    )
    second = await discord_notify.notify_event(
        "agent.recreate_failed", "Agent: container recreation failed", "error",
    )
    assert first == "sent"
    assert second == "suppressed"
    assert len(sent) == 1, "The repetition must not reach the operator a second time"


@pytest.mark.asyncio
async def test_zahlen_im_titel_machen_kein_neues_thema(sent):
    """'responds slowly (342ms)' and '(501ms)' are the same problem.

    Without this normalisation the lock never applies: the watchdog measures a
    different value every 30s and every measurement would be a new topic.
    """
    a = await discord_notify.notify_event(
        "system.slow_response", "Database responds slowly (342ms)", "error",
    )
    b = await discord_notify.notify_event(
        "system.slow_response", "Database responds slowly (501ms)", "error",
    )
    assert a == "sent"
    assert b == "suppressed"
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_verschiedene_themen_werden_nicht_verschluckt(sent):
    a = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable", "error",
    )
    b = await discord_notify.notify_event(
        "runtime.unreachable", "deepseek-v4: unreachable", "error",
    )
    assert a == "sent" and b == "sent"
    assert len(sent) == 2, "Two different runtimes are two real messages"


@pytest.mark.asyncio
async def test_nach_ablauf_der_sperre_meldet_es_sich_wieder(sent, _redis):
    """A permanent problem must not stay silent forever."""
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable", "error",
    )
    # Let the lock key expire instead of letting real time pass
    keys = [k async for k in _redis.scan_iter("mc:alert:dedup:*")]
    assert keys, "The lock must set a key at all"
    for k in keys:
        await _redis.delete(k)

    again = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable", "error",
    )
    assert again == "sent"
    assert len(sent) == 2


# ── Sammelmeldung ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_leere_sammlung_sendet_nichts(sent):
    flushed = await discord_notify.flush_digest()
    assert flushed == 0
    assert sent == []


@pytest.mark.asyncio
async def test_sammlung_wartet_solange_fenster_und_menge_klein_sind(sent):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable", "warning",
    )
    flushed = await discord_notify.flush_digest()
    assert flushed == 0, "A fresh, single warning is still being collected"
    assert sent == []


@pytest.mark.asyncio
async def test_sammlung_geht_raus_wenn_zu_viele_warten(sent):
    for i in range(discord_notify.DIGEST_MAX_ITEMS):
        await discord_notify.notify_event(
            "runtime.unreachable", f"runtime-{i}: unreachable", "warning",
        )
    flushed = await discord_notify.flush_digest()
    assert flushed == discord_notify.DIGEST_MAX_ITEMS
    assert len(sent) == 1, "Many warnings result in ONE message"


@pytest.mark.asyncio
async def test_sammlung_geht_raus_wenn_das_fenster_abgelaufen_ist(sent, _redis):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable", "warning",
    )
    # Artificially age the oldest entry
    raw = await _redis.lindex(discord_notify.DIGEST_KEY, 0)
    item = json.loads(raw)
    item["ts"] = item["ts"] - discord_notify.DIGEST_WINDOW_SECONDS - 1
    await _redis.lset(discord_notify.DIGEST_KEY, 0, json.dumps(item))

    flushed = await discord_notify.flush_digest()
    assert flushed == 1
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_sammlung_ist_danach_leer(sent):
    for i in range(discord_notify.DIGEST_MAX_ITEMS):
        await discord_notify.notify_event(
            "runtime.unreachable", f"runtime-{i}: unreachable", "warning",
        )
    await discord_notify.flush_digest()
    second = await discord_notify.flush_digest()
    assert second == 0, "What has been reported once must not come again"
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_sammelmeldung_zaehlt_wiederholungen_zusammen(sent, _redis):
    """13x the same line should appear as '13x ...', not 13 lines."""
    for _ in range(3):
        await discord_notify.notify_event(
            "runtime.unreachable", "qwen-general: unreachable", "warning",
        )
        # Delete the lock so that all three land in the collection
        async for k in _redis.scan_iter("mc:alert:dedup:*"):
            await _redis.delete(k)
    for i in range(discord_notify.DIGEST_MAX_ITEMS - 3):
        await discord_notify.notify_event(
            "runtime.unreachable", f"other-{i}: unreachable", "warning",
        )

    await discord_notify.flush_digest()
    assert len(sent) == 1
    text = sent[0]["description"]
    assert "3x" in text or "3×" in text, f"repetitions must be bundled: {text}"


@pytest.mark.asyncio
async def test_sammelmeldung_nennt_die_anzahl_im_titel(sent):
    for i in range(discord_notify.DIGEST_MAX_ITEMS):
        await discord_notify.notify_event(
            "runtime.unreachable", f"runtime-{i}: unreachable", "warning",
        )
    await discord_notify.flush_digest()
    assert str(discord_notify.DIGEST_MAX_ITEMS) in sent[0]["title"]


@pytest.mark.asyncio
async def test_aehnliche_namen_mit_ziffer_bleiben_getrennt(sent):
    """Only bracketed measured values are noise — digits in the name are not.

    This trap showed up during the build: a blanket number normalisation
    turned 'deepseek-v4' and 'deepseek-v5' into one topic and would have silenced the
    second runtime. Two different deployments are two
    different messages.
    """
    a = await discord_notify.notify_event(
        "runtime.unreachable", "deepseek-v4-flash: unreachable", "error",
    )
    b = await discord_notify.notify_event(
        "runtime.unreachable", "deepseek-v5-flash: unreachable", "error",
    )
    assert a == "sent" and b == "sent"
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_eingeklammerter_messwert_ist_rauschen(sent):
    a = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable (3 attempts)", "error",
    )
    b = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: unreachable (7 attempts)", "error",
    )
    assert a == "sent"
    assert b == "suppressed"
    assert len(sent) == 1
