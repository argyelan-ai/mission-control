"""The one place a chat channel gets its speech-to-text from.

Telegram wired jarvis_core's STT chain into its bot in P2.4; when Slack voice
arrived it needed the exact same thing. Copying the wiring would have been the
third copy of a "shared" chain (the Jarvis channel itself being the first) —
and the drift between two copies of one rule is precisely what bit this
codebase three times on 2026-07-28. So the wiring lives here and the channels
import it.

Returns None (not a raiser) when STT cannot run at all — no OpenAI key, or the
./jarvis_core mount is absent. Callers treat that as "channel has no ears" and
fall back or tell the operator; they must never crash on it.
"""
from __future__ import annotations

import logging

logger = logging.getLogger("mc.voice_transcription")

# Which inferred choices were already announced (once per process).
_announced: set[str] = set()


def _chosen_provider(local_url: str, api_key: str) -> str | None:
    """"local", "cloud" or None (= no ears), from the ``stt_provider`` setting.

    An explicit value is obeyed and never second-guessed: "local" does not
    fall back to the cloud, "cloud" does not look at the local address, an
    unknown value is off. Empty keeps the behaviour installs had before the
    setting existed (a local address wins, else the cloud with a key) and
    says once, in the log, which way it went and how to make it explicit.
    """
    from app.config import settings

    mode = (settings.stt_provider or "").strip().lower()
    if mode in ("local", "cloud"):
        return mode
    if mode:
        logger.error("STT_PROVIDER=%r is not 'local' or 'cloud': voice notes stay off", mode)
        return None
    inferred = "local" if local_url else ("cloud" if api_key else None)
    if inferred and inferred not in _announced:
        _announced.add(inferred)
        logger.warning(
            "STT_PROVIDER is not set: voice notes use the %s speech-to-text because of "
            "how the other settings stand. Set STT_PROVIDER=%s to make it a decision.",
            inferred, inferred,
        )
    return inferred


async def get_voice_transcriber():
    """Async ``(audio_bytes, filename) -> str | None``, or None when STT is
    unavailable. Bound to the shared jarvis_core chain — the exact voice path
    the Jarvis channel uses, never a second STT stack.

    Two configurations, same protocol, chosen by ``STT_PROVIDER`` (ADR-119);
    when that is empty the choice is inferred as described below and logged:

      * ``STT_BASE_URL`` set — an OpenAI-compatible server of the operator's
        own (Parakeet v3 on the Mac Mini, see scripts/stt-server). His voice
        never leaves the machine, and NO cloud key is required: demanding one
        here would defeat the reason local STT exists. When both are
        configured, local wins — the URL was set deliberately.
      * otherwise — the OpenAI cloud with the OpenAI key (vault first,
        ``OPENAI_API_KEY`` as fallback — ``effective_secret``).

    Async because the key is read from the vault per call: a key saved in
    the app is used from the next voice note on, without a restart.
    """
    from app.config import settings
    from app.services.secrets_helper import effective_secret

    local_url = (settings.stt_base_url or "").strip()
    api_key = await effective_secret("openai_api_key")
    provider = _chosen_provider(local_url, api_key)
    if provider == "local" and not local_url:
        return None  # chosen local, no address: off — never the cloud
    if provider == "cloud" and not api_key:
        return None
    if provider is None:
        return None
    try:
        from jarvis_core import brain
    except Exception:  # noqa: BLE001 — the ./jarvis_core mount may be absent
        return None

    async def _transcribe(audio: bytes, filename: str = "voice.ogg") -> str | None:
        try:
            # Called through the module (not a closure-bound name) so tests —
            # and a hot-reloaded jarvis_core — see the current function.
            if provider == "local":
                return await brain.transcribe_audio(
                    audio,
                    filename=filename,
                    # A local server does not check the key, but the OpenAI
                    # client insists on one — any non-empty value satisfies it
                    # without pretending a real credential exists.
                    api_key=api_key or "local",
                    model=(settings.stt_model or "").strip()
                    or settings.jarvis_stt_model,
                    base_url=local_url,
                )
            return await brain.transcribe_audio(
                audio,
                filename=filename,
                api_key=api_key,
                model=settings.jarvis_stt_model,
            )
        except Exception as e:  # noqa: BLE001 — a bad clip must not kill ingest
            logger.warning("voice transcription failed: %s", type(e).__name__)
            return None

    return _transcribe
