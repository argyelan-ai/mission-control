"""Jarvis' greeting, GPT-Live voice validation, latency tracking — pure,
no ``livekit`` import (ADR-083 review finding, 2026-09-10).

Why a separate module instead of ``voice_worker/main.py``: that module
imports ``livekit`` at module level, so EVERY test that needs
``_import_main()`` was silently skipped in CI (no ``livekit`` in the backend
venv) — exactly the pattern from the lesson of 2026-08-21 that
``jarvis_core/voice_provider.py`` already avoids. A sabotage probe in the
review confirmed it concretely: the greeting-numbers regression and a broken
voice validation were NOT caught by CI, because both tests needed
``_import_main()`` and were silently skipped.

``voice_worker/main.py`` now only imports the functions from here and wires
them to livekit-specific things (``session.on(...)``, ``AgentSession``) — the
actual logic lives here, livekit-free, and runs in the ordinary backend test
job.
"""
from __future__ import annotations

import logging
import random

logger = logging.getLogger("jarvis_core.voice_greeting")


# ── GPT-Live voice validation (ADR-083) ──────────────────────────────
#
# From the PR code itself (not from doc guesses) —
# `GPTLiveVoices = Literal["aster", "beacon", "cinder", "marin", "stone",
# "vesper"]` and `DEFAULT_VOICE = "marin"` in gpt_live_model.py (PR #7212,
# SHA de3c5ce, as of 2026-09-10). "marin" (also the OpenAI realtime default) is
# therefore actually VALID for gpt-live-1 — not a misconfiguration.
GPT_LIVE_KNOWN_VOICES = frozenset({"aster", "beacon", "cinder", "marin", "stone", "vesper"})
GPT_LIVE_DEFAULT_VOICE = "marin"


def validate_live_voice(voice: str | None) -> str:
    """Validates an already-resolved voice (from ``VoiceChoice.voice``)
    against ``GPT_LIVE_KNOWN_VOICES`` — loud warning + fallback to
    ``GPT_LIVE_DEFAULT_VOICE`` for unknown values, instead of silently passing
    a probably wrong voice (e.g. an xAI realtime name like "ara" that does
    not apply to this API) through to the API.
    """
    raw = (voice or "").strip()
    if not raw:
        return GPT_LIVE_DEFAULT_VOICE
    if raw.lower() not in GPT_LIVE_KNOWN_VOICES:
        logger.warning(
            "voice %r is not a known gpt-live-1 voice (known: %s) — falling "
            "back to default %r. If OpenAI added a new voice name, add it to "
            "GPT_LIVE_KNOWN_VOICES in jarvis_core/voice_greeting.py.",
            raw, sorted(GPT_LIVE_KNOWN_VOICES), GPT_LIVE_DEFAULT_VOICE,
        )
        return GPT_LIVE_DEFAULT_VOICE
    return raw.lower()


# ── Greeting — situational opening (ADR-083 polish, operator feedback) ──
#
# Previous version: EVERY greeting worked task/approval counts into the
# first sentence ("10 tasks on the board, <name>. Where do we start?") — exactly
# the finding from the operator's first GPT-Live call: "that's not natural,
# it reports right at the start". Replaced by a SITUATIONAL opening
# (variant b from the review discussion):
#
#   - Greeting + vocative, GENUINELY time-of-day dependent (review finding: an
#     earlier version only claimed that in a comment, "Abend" could land in the
#     morning via random.choice), NO numbers.
#   - ONLY if there is a real reason (an approval is waiting, or a task is
#     stuck in "blocked") — ONE short, natural extra sentence.
#     Otherwise it stays at greeting + open question, like with a colleague.
#
# (Two rejected alternatives, see PR/ADR: (a) Jarvis does NOT mention the
# briefing at all at the start, only when asked — rejected, because a real
# approval/blocked task would then go unnoticed until the operator happens to
# ask; (c) Jarvis waits 1-2s and lets the operator speak first — rejected,
# a GPT-Live call WITHOUT any first utterance feels like a dead line.)
_GREETINGS_NEUTRAL = [
    "Hey{vok}. Was liegt an?",
    "Servus{vok}, was machst du?",
    "Hi{vok} — was steht an?",
    "Bereit{vok}. Sag an.",
    "Hallo{vok}. Was brauchst du?",
]
# Additional, GENUINELY time-of-day-fitting variants — only mixed into the
# selection pool when ``briefing["current_time_of_day_de"]`` (backend/app/routers/
# vault.py::_time_of_day_de, buckets "morgens"/"mittags"/"nachmittags"/
# "abends"/"nachts") actually matches. "mittags"/"nachmittags" have no
# words of their own — the neutral greetings fit there anyway.
_GREETINGS_BY_TIME_OF_DAY: dict[str, list[str]] = {
    "morgens": ["Morgen{vok}. Was liegt an?", "Guten Morgen{vok}, was steht an?"],
    "abends": ["Abend{vok}. Was treibst du?", "Guten Abend{vok}, was liegt an?"],
    "nachts": ["Hey{vok}, spaet noch unterwegs? Was brauchst du?"],
}
_GREETINGS_FALLBACK = [
    "Hi{vok}, bin da. Was machst du?",
    "Ich hoere{vok} — was brauchst du?",
    "Bereit{vok}. Sag an.",
]
# Extra sentence ONLY for a real reason, appended to a plain greeting.
_URGENT_APPROVAL_SINGLE = [
    "Ein Approval wartet auf dich.",
    "Da haengt ein Approval, wenn du magst.",
]
_URGENT_APPROVAL_MULTI = [
    "{appr} Approvals warten auf dich.",
    "Es haengen {appr} Approvals, falls du Zeit hast.",
]
_URGENT_BLOCKED_NAMED = [
    "Uebrigens, '{title}' haengt fest — magst du kurz reinschauen?",
    "Ach, '{title}' ist blockiert, falls du das noch siehst.",  # lang-de-ok
]
_URGENT_BLOCKED_GENERIC = [
    "Uebrigens, ein Task haengt gerade fest.",
    "Ach, da ist was blockiert, falls du kurz Zeit hast.",
]


def urgent_note(briefing: dict) -> str | None:
    """Exactly ONE short extra sentence, ONLY for a real reason — otherwise None.

    "Real reason" = an open approval (needs the operator explicitly) OR a
    task with status="blocked" (the only "something went wrong" signal
    the briefing API delivers — "failed" tasks are NOT in
    open_tasks, see backend/app/routers/vault.py). The mere count of open
    tasks (inbox/in_progress/review) is explicitly NOT a reason any more — that
    was exactly the status-report tone criticised as unnatural.
    """
    n_appr = briefing.get("open_approvals_count", 0) or 0
    if n_appr == 1:
        return random.choice(_URGENT_APPROVAL_SINGLE)
    if n_appr > 1:
        return random.choice(_URGENT_APPROVAL_MULTI).format(appr=n_appr)

    blocked = [t for t in (briefing.get("open_tasks") or []) if t.get("status") == "blocked"]
    if blocked:
        title = (blocked[0].get("title") or "").strip()
        # Short enough for a spoken aside; a long/generic title sounds
        # read out instead of told — better to go generic then.
        if title and len(title) <= 40:
            return random.choice(_URGENT_BLOCKED_NAMED).format(title=title)
        return random.choice(_URGENT_BLOCKED_GENERIC)

    return None


def build_greeting(briefing: dict | None, operator_name: str | None = None) -> str:
    """Situational greeting: greeting + vocative, plus ONE extra sentence only
    for a real reason (see ``urgent_note()``) — never a numbers status report.

    The greeting wording is GENUINELY time-of-day dependent when the briefing
    delivers ``current_time_of_day_de`` (see ``_GREETINGS_BY_TIME_OF_DAY``);
    otherwise the time-neutral pool is used.

    If no briefing is available (backend unreachable at session start),
    uses the fallback pool — Jarvis then mentions nothing substantive.

    ``operator_name`` is the display name from ``mc_client.get_operator``. Without
    a name the vocative stays empty and the greeting comes without any address.
    """
    vok = f", {operator_name.strip()}" if (operator_name or "").strip() else ""

    if not briefing:
        line = random.choice(_GREETINGS_FALLBACK).format(vok=vok)
        return (
            f"Sag GENAU diesen Text auf Deutsch, WORTWOERTLICH und NICHTS "
            f"SONST — kein Zusatz-Satz, keine Einleitung: '{line}'"
        )

    time_of_day = (briefing.get("current_time_of_day_de") or "").strip().lower()
    pool = list(_GREETINGS_NEUTRAL) + _GREETINGS_BY_TIME_OF_DAY.get(time_of_day, [])
    line = random.choice(pool).format(vok=vok)
    extra = urgent_note(briefing)
    if extra:
        line = f"{line} {extra}"

    return (
        f"Sag GENAU diesen Text auf Deutsch, WORTWOERTLICH und NICHTS "
        f"SONST — kein Zusatz-Satz, keine Einleitung, keine Nachfrage "
        f"danach, auch wenn dir spontan noch etwas Freundliches einfaellt "
        f"(Schweizer-Hochdeutsche Aussprache, kein englischer Akzent, "
        f"klingt wie ein kurzer Gruss unter Kollegen, NICHT wie ein "
        f"Statusreport): '{line}'"
    )


# ── Delegation latency — pure computation (ADR-083 polish) ───────────
#
# session.on("conversation_item_added") delivers events in any
# order/frequency; the actual "last user turn to first
# assistant reply" tracking is pure arithmetic and needs no livekit.
# voice_worker/main.py's _attach_latency_logging() now only holds the
# state (a dict) and calls this function per event.
def track_latency(last_user_at: float | None, role: str | None, ts: float) -> tuple[float | None, float | None]:
    """Returns ``(new last_user_at, latency-or-None)``.

    - role == "user": remembers ts as the new last_user_at, no latency.
    - role == "assistant" AND there is an open last_user_at: latency =
      ts - last_user_at, last_user_at is reset (next round).
    - everything else (unknown role, or assistant without a preceding user
      turn): pass through unchanged, no latency.
    """
    if role == "user":
        return ts, None
    if role == "assistant" and last_user_at:
        return None, ts - last_user_at
    return last_user_at, None
