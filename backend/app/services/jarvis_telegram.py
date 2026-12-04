"""Jarvis Telegram inbound (ADR-061).

Answers text and voice messages from the operator in the Telegram command chat
with the shared ``JarvisBrain`` (OpenAI function calling). Same persona,
same tools as the voice channel - only via text instead of realtime speech.

Security:
- **Hard chat_id gate:** only messages from ``settings.telegram_chat_id``
  are processed. Everything else is logged and ignored (no reply to
  strangers - no info leaks, no bot abuse by third parties).
- Tool calls run over the agent-scoped MC API path with the Jarvis token
  (no auth bypass, no direct DB).

Feature gate: active only if ``JARVIS_TELEGRAM_ENABLED=true`` AND an
OpenAI key (vault first, ``OPENAI_API_KEY`` as fallback) AND a ``JARVIS_AGENT_TOKEN`` are set. Otherwise the
behaviour stays exactly as before (only approval URL buttons).
"""

from __future__ import annotations

import json
import logging

from app.config import settings
from app.redis_client import get_redis

logger = logging.getLogger("mc.jarvis_telegram")

# History: last turns per chat, so Jarvis keeps context across messages.
# TTL 24h, capped to the last MAX_HISTORY_MESSAGES entries.
_HISTORY_TTL = 24 * 3600
MAX_HISTORY_MESSAGES = 20

# jarvis_core lives in the repo root and is provided in the backend image as a live mount
# (/app/jarvis_core). The import is deliberately soft: if the
# package is missing (pure GHCR image without mount), the inbound feature stays inactive
# instead of endangering the backend start.
try:
    from jarvis_core import mc_client
    from jarvis_core.brain import JarvisBrain, transcribe_audio
    from jarvis_core.channels import TELEGRAM
    from jarvis_core.persona import build_instructions

    _JARVIS_CORE_OK = True
except Exception as _exc:  # noqa: BLE001 — degrade gracefully if package absent
    logger.warning("jarvis_core not importable — Telegram inbound disabled: %s", _exc)
    _JARVIS_CORE_OK = False


async def _api_key() -> str:
    """The OpenAI key: vault first, ``OPENAI_API_KEY`` as fallback."""
    from app.services.secrets_helper import effective_secret

    return await effective_secret("openai_api_key")


def _history_key(chat_id: str) -> str:
    return f"mc:jarvis:tg:history:{chat_id}"


class JarvisTelegramHandler:
    """Orchestrates an incoming Telegram message -> Jarvis reply.

    The ``bot`` is the ``TelegramBotService`` singleton instance and provides the
    Telegram transport (send_message, getFile download). That keeps all
    Telegram API details in one module.
    """

    def __init__(self, bot) -> None:
        self.bot = bot

    @property
    def core_available(self) -> bool:
        """Whether the shared jarvis_core package imported (mount present)."""
        return _JARVIS_CORE_OK

    async def is_enabled(self) -> bool:
        if not (
            _JARVIS_CORE_OK
            and settings.jarvis_telegram_enabled
            and settings.jarvis_agent_token
            and settings.telegram_chat_id
        ):
            return False
        return bool(await _api_key())

    # ── History (Redis) ──────────────────────────────────────────────────

    async def _load_history(self, chat_id: str) -> list[dict[str, str]]:
        try:
            redis = await get_redis()
            raw = await redis.get(_history_key(chat_id))
            if not raw:
                return []
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except Exception as e:  # noqa: BLE001 — history is best-effort
            logger.warning("Jarvis history load failed: %s", e)
            return []

    async def _save_history(self, chat_id: str, turns: list[dict[str, str]]) -> None:
        try:
            redis = await get_redis()
            trimmed = turns[-MAX_HISTORY_MESSAGES:]
            await redis.set(_history_key(chat_id), json.dumps(trimmed), ex=_HISTORY_TTL)
        except Exception as e:  # noqa: BLE001 — history is best-effort
            logger.warning("Jarvis history save failed: %s", e)

    # ── Main entry ───────────────────────────────────────────────────────

    async def handle_message(self, message: dict) -> None:
        """Processes ONE Telegram ``message`` update (text or voice).

        Hard chat_id gate first - only the operator chat is served.
        """
        chat = message.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        if not chat_id or chat_id != str(settings.telegram_chat_id):
            from_user = message.get("from", {}) or {}
            logger.warning(
                "Jarvis inbound from unauthorized chat %s (user=%s) — ignored",
                chat_id or "?",
                from_user.get("username", "unknown"),
            )
            return  # NEVER reply to strangers

        text = (message.get("text") or "").strip()
        voice_prefix = ""

        if not text and message.get("voice"):
            transcript = await self._transcribe_voice(message["voice"])
            if not transcript:
                await self.bot.send_message(
                    "I could not understand the voice message - try again "
                    "or type it briefly."
                )
                return
            text = transcript
            # Echo the transcript so the operator sees STT errors immediately.
            voice_prefix = f"🎤 Understood: \"{transcript}\"\n\n"

        if not text:
            # Authorized chat, but neither text nor voice (photo/sticker/document).
            # Give brief notice instead of silently discarding - foreign chats were
            # already filtered above and stay completely silent.
            logger.info("Jarvis inbound: unsupported media type from operator chat")
            await self.bot.send_message(
                "I can currently only process text and voice messages."
            )
            return

        try:
            reply = await self._run_brain(chat_id, text)
        except Exception as e:  # noqa: BLE001 — never crash the poll loop
            logger.exception("Jarvis brain failed")
            await self.bot.send_message(
                "Something went wrong on my side - try again in a moment."
            )
            return

        await self.bot.send_message((voice_prefix + reply).strip() or "…")

    # ── Voice → text ─────────────────────────────────────────────────────

    async def _transcribe_voice(self, voice: dict) -> str | None:
        """Downloads the Telegram voice note (ogg/opus) + transcribes via OpenAI."""
        file_id = voice.get("file_id")
        if not file_id:
            return None
        audio = await self.bot.get_file_bytes(file_id)
        if not audio:
            logger.warning("Jarvis voice: file download failed for %s", file_id)
            return None
        try:
            return await transcribe_audio(
                audio,
                filename="voice.ogg",
                api_key=await _api_key(),
                model=settings.jarvis_stt_model,
            )
        except Exception as e:  # noqa: BLE001
            logger.warning("Jarvis voice transcription failed: %s", e)
            return None

    # ── Brain ────────────────────────────────────────────────────────────

    async def _run_brain(self, chat_id: str, text: str) -> str:
        history = await self._load_history(chat_id)
        brain = JarvisBrain(
            api_key=await _api_key(),
            model=settings.jarvis_text_model,
            client=mc_client,
            channel=TELEGRAM,
            system_prompt=build_instructions(TELEGRAM),
        )
        try:
            result = await brain.respond(text, history=history)
        finally:
            await brain.aclose()

        # Persist history (only visible user/assistant turns).
        await self._save_history(chat_id, history + result.new_turns)

        reply = result.text
        if not reply and result.actions:
            # Model returned no text, but executed actions - brief
            # fallback confirmation, so the operator never sees an empty reply.
            names = ", ".join(a["name"] for a in result.actions)
            reply = f"Done ({names})."
        return reply or "Ok."
