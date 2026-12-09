"""Alert dedup for #mc-alerts: max. 1x per 60 min per key.

Task bf8d9fa4: the channel drowns in repetitions (98x runtime.unreachable
in 7 days). Rule set, pinned here:

    1. Key: (event_type, affected runtime/agent ID). The first message
          goes out; everything further in the 60-minute window is counted in Redis
          (key ``mc:alert:dedup:<key>``, TTL 3600) and suppressed.
    2. At the next permitted send the text
          "(+N identical alerts in the last hour)" is appended.
    3. ``critical`` ALWAYS goes out immediately and is NEVER deduplicated.

Redis comes from the existing fake-Redis isolation (conftest), Discord
sending is intercepted at the same place as in test_discord_alert_noise.
"""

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


RUNTIME_DETAIL = {"slug": "qwen-general"}


# ── Mandatory case 1: first message goes out ───────────────────────────────

@pytest.mark.asyncio
async def test_erste_meldung_geht_raus(sent):
    result = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    assert result == "sent"
    assert len(sent) == 1


# ── Mandatory case 2: 2-5 in the window do NOT go out, counter = 4 ──────────

@pytest.mark.asyncio
async def test_wiederholungen_im_fenster_werden_gezaehlt_und_unterdrueckt(sent, _redis):
    first = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    results = [
        await discord_notify.notify_event(
            "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
            detail=RUNTIME_DETAIL,
        )
        for _ in range(4)
    ]
    assert first == "sent"
    assert results == ["suppressed"] * 4, "In the 60-min window only the first message may go out"
    assert len(sent) == 1

    counter = await _redis.get("mc:alert:dedupcnt:runtime.unreachable|qwen-general")
    assert counter == "4", f"counter must be 4, is {counter}"


@pytest.mark.asyncio
async def test_zaehler_key_hat_ttl_3600(sent, _redis):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    ttl = await _redis.ttl("mc:alert:dedup:runtime.unreachable|qwen-general")
    assert 0 < ttl <= 3600


# ── Mandatory case 3: after TTL expiry the next one goes out, with "+4" ──────

@pytest.mark.asyncio
async def test_nach_ablauf_geht_naechste_mit_plus4_raus(sent, _redis):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    for _ in range(4):
        await discord_notify.notify_event(
            "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
            detail=RUNTIME_DETAIL,
        )

    # Only let the lock expire — the counter survives the window
    await _redis.delete("mc:alert:dedup:runtime.unreachable|qwen-general")

    result = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    assert result == "sent"
    assert len(sent) == 2
    text = sent[1]["description"]
    assert "(+4 identical alerts in the last hour)" in text, f"+4 missing: {text}"


@pytest.mark.asyncio
async def test_ohne_wiederholungen_kein_plus_anhang(sent):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    assert "+0" not in sent[0]["description"]
    assert "identical alerts" not in sent[0]["description"]


# ── Mandatory case 4: critical bypasses the dedup completely ────────────────────

@pytest.mark.asyncio
async def test_critical_geht_immer_raus_und_wird_nie_dedupt(sent, _redis):
    for _ in range(5):
        result = await discord_notify.notify_event(
            "db.outage", "Database unreachable", "critical",
            detail=RUNTIME_DETAIL,
        )
        assert result == "sent"
    assert len(sent) == 5, "critical must never be deduplicated"


@pytest.mark.asyncio
async def test_critical_hinterlaesst_keinen_dedup_key(sent, _redis):
    await discord_notify.notify_event(
        "db.outage", "Database unreachable", "critical",
        detail=RUNTIME_DETAIL,
    )
    keys = [k async for k in _redis.scan_iter("mc:alert:dedup:*")]
    assert keys == [], "critical must not touch the counter"


@pytest.mark.asyncio
async def test_critical_geht_raus_waehrend_gleicher_key_gesperrt_ist(sent, _redis):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    blocked = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    critical = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "critical",
        detail=RUNTIME_DETAIL,
    )
    assert blocked == "suppressed"
    assert critical == "sent"


# ── Schluessel-Bildung: (event_type, betroffene ID) ──────────────────────

@pytest.mark.asyncio
async def test_verschiedene_runtimes_werden_nicht_zusammen_gededupt(sent):
    a = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail={"slug": "qwen-general"},
    )
    b = await discord_notify.notify_event(
        "runtime.unreachable", "deepseek-v4: endpoint unreachable", "error",
        detail={"slug": "deepseek-v4"},
    )
    assert a == "sent" and b == "sent"
    assert len(sent) == 2


@pytest.mark.asyncio
async def test_agent_name_bildet_eigenen_schluessel(sent, _redis):
    await discord_notify.notify_event(
        "agent.restart_failed", "Agent: restart failed", "error",
        detail={"agent_name": "Rex"},
    )
    again = await discord_notify.notify_event(
        "agent.restart_failed", "Agent: restart failed", "error",
        detail={"agent_name": "Rex"},
    )
    assert again == "suppressed"
    keys = [k async for k in _redis.scan_iter("mc:alert:dedup:*")]
    assert keys == ["mc:alert:dedup:agent.restart_failed|Rex"]


@pytest.mark.asyncio
async def test_gleiche_id_andere_event_type_geht_raus(sent):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "error",
        detail=RUNTIME_DETAIL,
    )
    result = await discord_notify.notify_event(
        "runtime.latency", "qwen-general: responds slowly", "error",
        detail=RUNTIME_DETAIL,
    )
    assert result == "sent", "The key is (event_type, ID) — different kind, different window"


@pytest.mark.asyncio
async def test_ohne_detail_faellt_key_auf_thema_zurueck(sent, _redis):
    """Emitter without a detail-enriched ID: the lock still applies (fallback)."""
    await discord_notify.notify_event(
        "db.outage", "Database unreachable", "error",
    )
    again = await discord_notify.notify_event(
        "db.outage", "Database unreachable", "error",
    )
    assert again == "suppressed"
    keys = [k async for k in _redis.scan_iter("mc:alert:dedup:*")]
    assert len(keys) == 1 and keys[0].startswith("mc:alert:dedup:db.outage|")


# ── Mandatory case 5: escalation is not a repetition ─────────────────────
#
# Occasion 2026-10-20 (watcher tick 30 s, ADR-096 §11.4): the plain
# warning "endpoint unreachable (3 consecutive probes)" opens the window
# for (runtime.unreachable, <slug>). If the anchor only afterwards confirms the engine death
# (probes 4..9), the same key arrives as ``error`` with the
# cause — and was previously swallowed as a repetition. A more urgent
# message on the same subject is news: it goes out, takes over the
# window, and the superseded warning drops out of the collection.


@pytest.mark.asyncio
async def test_fehler_nach_warnung_zum_selben_thema_geht_sofort_raus(sent, _redis):
    first = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable (3 consecutive probes)",
        "warning", detail=RUNTIME_DETAIL,
    )
    death = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general on Box A terminated: Exit 137", "error",
        detail=RUNTIME_DETAIL,
    )
    assert first == "queued"
    assert death == "sent", "The cause must not be swallowed as a repetition of the warning"
    assert [s["severity"] for s in sent] == ["error"]
    assert sent[0]["title"] == "qwen-general on Box A terminated: Exit 137"
    # The window now belongs to the error — a full hour from the escalation.
    key = "mc:alert:dedup:runtime.unreachable|qwen-general"
    assert await _redis.get(key) == "error"
    assert 3590 <= await _redis.ttl(key) <= 3600


@pytest.mark.asyncio
async def test_nach_der_eskalation_wird_wieder_gesperrt(sent):
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "warning",
        detail=RUNTIME_DETAIL,
    )
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general beendet", "error", detail=RUNTIME_DETAIL,
    )
    again = [
        await discord_notify.notify_event(
            "runtime.unreachable", "qwen-general beendet", severity, detail=RUNTIME_DETAIL,
        )
        for severity in ("error", "warning")
    ]
    assert again == ["suppressed", "suppressed"]
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_warnung_nach_fehler_bleibt_gesperrt(sent, _redis):
    """Only upwards is news: a quieter message after an error
    is still a repetition and does not land in the collection either."""
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general beendet", "error", detail=RUNTIME_DETAIL,
    )
    later = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "warning",
        detail=RUNTIME_DETAIL,
    )
    assert later == "suppressed"
    assert await _redis.llen(discord_notify.DIGEST_KEY) == 0
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_eskalation_nimmt_die_ueberholte_warnung_aus_der_sammlung(sent, _redis):
    """Otherwise the warning would arrive up to 30 min AFTER the error with
    cause once more. Warnings about other topics stay put."""
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "warning",
        detail=RUNTIME_DETAIL,
    )
    await discord_notify.notify_event(
        "runtime.unreachable", "deepseek-v4: endpoint unreachable", "warning",
        detail={"slug": "deepseek-v4"},
    )
    await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general beendet", "error", detail=RUNTIME_DETAIL,
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(discord_notify, "DIGEST_WINDOW_SECONDS", 0)
        flushed = await discord_notify.flush_digest()
    assert flushed == 1
    digest = sent[-1]
    assert "deepseek-v4" in digest["description"]
    assert "qwen-general" not in digest["description"]


@pytest.mark.asyncio
async def test_alter_sperrschluessel_ohne_stufe_laesst_einen_fehler_durch(sent, _redis):
    """Keys from before the escalation rule carry "1" instead of the level.
    They count as a warning: better one message too many than a swallowed one
    (the same trade-off as with the digits in the title)."""
    await _redis.set("mc:alert:dedup:runtime.unreachable|qwen-general", 1, ex=3600)
    error = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general beendet", "error", detail=RUNTIME_DETAIL,
    )
    warning = await discord_notify.notify_event(
        "runtime.unreachable", "qwen-general: endpoint unreachable", "warning",
        detail={"slug": "qwen-general"},
    )
    assert error == "sent"
    assert warning == "suppressed"
