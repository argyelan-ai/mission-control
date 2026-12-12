"""
Telegram Bot Service — approval URL buttons for the operator.

Sends approvals as a Telegram message with URL buttons (no polling).
URLs point to quick-resolve endpoints (GET = confirmation page, POST = action).
Tokens are random one-time tokens in Redis (TTL 48h, single-use).

Stores message_id in Redis (TTL 2 days) for later message editing.

Pattern: Singleton (no more background loop — polling disabled).
"""

import asyncio
import json
import logging
import secrets
import uuid

import httpx

from app.config import settings
from app.redis_client import get_redis
from app.utils import utcnow

logger = logging.getLogger("mc.telegram_bot")

TELEGRAM_API = "https://api.telegram.org/bot{token}"
POLL_INTERVAL = 3  # seconds (legacy, unused)
REDIS_TTL = 172800  # 2 days
ACTION_TOKEN_TTL = 48 * 3600  # 48h


def _redis_key(approval_id: str) -> str:
    return f"mc:telegram:approval:{approval_id}"


# ── One-Time Token Helpers ──────────────────────────────────────────────


async def create_approval_tokens(approval_id: uuid.UUID) -> tuple[str, str]:
    """Generate 2 single-use tokens (approve + reject), store in Redis (TTL 48h)."""
    approve_token = secrets.token_urlsafe(32)
    reject_token = secrets.token_urlsafe(32)
    redis = await get_redis()

    await redis.set(
        f"mc:telegram:action_token:{approve_token}",
        json.dumps({"approval_id": str(approval_id), "action": "approve", "created_at": utcnow().isoformat()}),
        ex=ACTION_TOKEN_TTL,
    )
    await redis.set(
        f"mc:telegram:action_token:{reject_token}",
        json.dumps({"approval_id": str(approval_id), "action": "reject", "created_at": utcnow().isoformat()}),
        ex=ACTION_TOKEN_TTL,
    )
    # Sibling-Lookup for cleanup
    await redis.set(
        f"mc:telegram:approval_tokens:{approval_id}",
        json.dumps({"approve": approve_token, "reject": reject_token}),
        ex=ACTION_TOKEN_TTL,
    )
    return approve_token, reject_token


async def peek_action_token(token: str) -> dict | None:
    """Read token data WITHOUT consuming it. Returns {approval_id, action} or None."""
    redis = await get_redis()
    data = await redis.get(f"mc:telegram:action_token:{token}")
    if not data:
        return None
    return json.loads(data)


async def consume_action_token(token: str) -> dict | None:
    """Consume token (single-use). Returns {approval_id, action} or None."""
    redis = await get_redis()
    key = f"mc:telegram:action_token:{token}"
    data = await redis.get(key)
    if not data:
        return None  # Expired or already used

    payload = json.loads(data)
    # Delete this token (single-use)
    await redis.delete(key)
    # Delete sibling token too
    siblings_key = f"mc:telegram:approval_tokens:{payload['approval_id']}"
    siblings_raw = await redis.get(siblings_key)
    if siblings_raw:
        siblings = json.loads(siblings_raw)
        for t in siblings.values():
            await redis.delete(f"mc:telegram:action_token:{t}")
        await redis.delete(siblings_key)
    return payload


def _is_parse_error(description: str) -> bool:
    """Whether Telegram rejected the message because of its formatting.

    Telegram gives no error code for this, only prose like
    "Bad Request: can't parse entities: Unsupported start tag ..." — deliberately
    matched broadly, because a missed hit costs the message, whereas a
    false positive only costs an unformatted second attempt.
    """
    low = description.lower()
    return "parse" in low and ("entit" in low or "tag" in low or "markup" in low)


class TelegramBotService:
    def __init__(self):
        self._running = False
        self._task: asyncio.Task | None = None
        self._offset: int = 0  # getUpdates offset
        self._client: httpx.AsyncClient | None = None
        # Jarvis Telegram-Inbound (ADR-061). The handler stays inert unless the
        # feature is gated on (JARVIS_TELEGRAM_ENABLED + keys present).
        from app.services.jarvis_telegram import JarvisTelegramHandler
        self._jarvis = JarvisTelegramHandler(self)

    @property
    def configured(self) -> bool:
        return bool(settings.telegram_bot_token and settings.telegram_chat_id)

    def _api_url(self, method: str) -> str:
        return f"{TELEGRAM_API.format(token=settings.telegram_bot_token)}/{method}"

    async def _get_client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=30)
        return self._client

    # ── Bot API Methods ─────────────────────────────────────────────────

    async def send_message(
        self,
        text: str,
        reply_markup: dict | None = None,
        message_thread_id: int | None = None,
        disable_notification: bool = False,
    ) -> int | None:
        """Send message, return message_id or None on failure.

        `message_thread_id` routes the message into a Telegram forum topic (P2.3
        — its absence is why Jarvis' reply landed in the main chat). Falsy values
        (None or the General-topic sentinel 0) omit the parameter, so the message
        goes to the chat root. `disable_notification=True` sends it silently (the
        ping rule decides). Both default to the pre-P2.3 behaviour, so existing
        callers are unaffected.
        """
        client = await self._get_client()
        payload: dict = {
            "chat_id": settings.telegram_chat_id,
            "text": text,
            "parse_mode": "HTML",
        }
        if reply_markup:
            payload["reply_markup"] = json.dumps(reply_markup)
        if message_thread_id:  # None und 0 (Allgemein-Thema) fallen weg
            payload["message_thread_id"] = message_thread_id
        if disable_notification:
            payload["disable_notification"] = True

        try:
            resp = await client.post(self._api_url("sendMessage"), data=payload)
            data = resp.json()
            if data.get("ok"):
                return data["result"]["message_id"]

            description = data.get("description") or ""
            # Delivery beats formatting: agents constantly write code
            # (`a < b`, `<div>`), and Telegram rejects such a body in HTML mode
            # with "can't parse entities". Without this second attempt the
            # message would silently be gone — logged, but never delivered. That very
            # silent loss is what comm_v2 is meant to abolish, so better to arrive
            # unformatted than to vanish formatted.
            if "parse_mode" in payload and _is_parse_error(description):
                logger.info(
                    "sendMessage: HTML parse rejected (%s) — resending unformatted.",
                    description,
                )
                retry = {k: v for k, v in payload.items() if k != "parse_mode"}
                resp = await client.post(self._api_url("sendMessage"), data=retry)
                data = resp.json()
                if data.get("ok"):
                    return data["result"]["message_id"]
                description = data.get("description") or description

            logger.warning("sendMessage failed: %s", description)
        except Exception as e:
            logger.warning("sendMessage error: %s", e)
        return None

    async def send_photo(
        self, photo_path: str, caption: str | None = None
    ) -> int | None:
        """Send photo from local file, return message_id or None."""
        import pathlib
        path = pathlib.Path(photo_path)
        if not path.exists() or path.stat().st_size < 1024:
            logger.warning("send_photo skipped: %s (missing or too small)", photo_path)
            return None
        client = await self._get_client()
        data: dict = {
            "chat_id": settings.telegram_chat_id,
        }
        if caption:
            data["caption"] = caption[:1024]  # Telegram caption limit
            data["parse_mode"] = "HTML"
        try:
            with open(photo_path, "rb") as f:
                resp = await client.post(
                    self._api_url("sendPhoto"),
                    data=data,
                    files={"photo": (path.name, f, "image/png")},
                )
            result = resp.json()
            if result.get("ok"):
                return result["result"]["message_id"]
            logger.warning("sendPhoto failed: %s", result.get("description"))
        except Exception as e:
            logger.warning("sendPhoto error: %s", e)
        return None

    async def send_document(
        self,
        document_path: str,
        caption: str | None = None,
        message_thread_id: int | None = None,
        disable_notification: bool = False,
    ) -> int | None:
        """Send a local file as a Telegram document, return message_id or None.

        Team-chat counterpart of the reports bot's sendDocument (the chat
        adapter's ``files`` capability, mc msg attachment). Same thread/silence
        semantics as ``send_message``; the caption is capped at Telegram's
        1024-character limit.
        """
        import pathlib

        path = pathlib.Path(document_path)
        if not path.is_file():
            logger.warning("send_document skipped: %s (missing)", document_path)
            return None
        client = await self._get_client()
        data: dict = {"chat_id": settings.telegram_chat_id}
        if caption:
            data["caption"] = caption[:1024]
        if message_thread_id:  # None und 0 (Allgemein-Thema) fallen weg
            data["message_thread_id"] = message_thread_id
        if disable_notification:
            data["disable_notification"] = True
        try:
            with open(document_path, "rb") as f:
                resp = await client.post(
                    self._api_url("sendDocument"),
                    data=data,
                    files={"document": (path.name, f)},
                )
            result = resp.json()
            if result.get("ok"):
                return result["result"]["message_id"]
            logger.warning("sendDocument failed: %s", result.get("description"))
        except Exception as e:
            logger.warning("sendDocument error: %s", e)
        return None

    async def edit_message_text(self, message_id: int, text: str) -> bool:
        """Edit message text (removes inline keyboard). Returns success."""
        client = await self._get_client()
        payload = {
            "chat_id": settings.telegram_chat_id,
            "message_id": message_id,
            "text": text,
            "parse_mode": "HTML",
        }
        try:
            resp = await client.post(
                self._api_url("editMessageText"), data=payload
            )
            data = resp.json()
            if not data.get("ok"):
                logger.warning("editMessageText failed: %s", data.get("description"))
                return False
            return True
        except Exception as e:
            logger.warning("editMessageText error: %s", e)
            return False

    async def get_file_bytes(self, file_id: str) -> bytes | None:
        """Resolve a Telegram file_id → download its bytes (voice notes etc.).

        Two-step Telegram flow: getFile returns a temporary file_path, then the
        binary is fetched from the /file/bot<token>/<path> URL. Returns None on
        any failure (caller degrades gracefully).
        """
        client = await self._get_client()
        try:
            resp = await client.get(self._api_url("getFile"), params={"file_id": file_id})
            data = resp.json()
            if not data.get("ok"):
                logger.warning("getFile failed: %s", data.get("description"))
                return None
            file_path = data["result"]["file_path"]
            file_url = (
                f"https://api.telegram.org/file/bot"
                f"{settings.telegram_bot_token}/{file_path}"
            )
            file_resp = await client.get(file_url)
            if file_resp.status_code != 200:
                logger.warning("Telegram file download failed: %s", file_resp.status_code)
                return None
            return file_resp.content
        except Exception as e:
            logger.warning("get_file_bytes error: %s", e)
            return None

    async def answer_callback_query(
        self, callback_query_id: str, text: str
    ) -> None:
        """Acknowledge button click."""
        client = await self._get_client()
        try:
            await client.post(
                self._api_url("answerCallbackQuery"),
                data={"callback_query_id": callback_query_id, "text": text},
            )
        except Exception as e:
            logger.warning("answerCallbackQuery error: %s", e)

    # ── Approval-specific ────────────────────────────────────────────────

    async def send_approval_telegram(
        self,
        approval_id: uuid.UUID,
        agent_name: str,
        task_title: str,
        blocker_comment: str,
        tokens: tuple[str, str] | None = None,
    ) -> None:
        """Send approval notification with URL buttons (no polling needed).

        ``tokens`` lets the channel-neutral fan-out (operator_approvals) hand
        in ONE shared approve/reject pair for every channel. Two pairs would
        overwrite each other's sibling-cleanup key
        (``mc:telegram:approval_tokens:{id}``) and leave stale single-use
        tokens alive after the first click. None = create our own (the
        legacy single-channel behaviour).
        """
        if not self.configured:
            return

        approve_token, reject_token = tokens or await create_approval_tokens(approval_id)

        base = settings.mc_base_url.rstrip("/")
        approve_url = f"{base}/api/v1/approvals/{approval_id}/quick-resolve?token={approve_token}"
        reject_url = f"{base}/api/v1/approvals/{approval_id}/quick-resolve?token={reject_token}"

        text = (
            f"<b>Approval noetig</b>\n\n"
            f"<b>Agent:</b> {_escape_html(agent_name)}\n"
            f"<b>Task:</b> {_escape_html(task_title)}\n\n"
            f"<b>Blocker:</b>\n{_escape_html(blocker_comment[:500])}"
        )

        reply_markup = {
            "inline_keyboard": [
                [
                    {"text": "Entblocken", "url": approve_url},
                    {"text": "Abbrechen", "url": reject_url},
                ]
            ]
        }

        message_id = await self.send_message(text, reply_markup)
        if message_id:
            redis = await get_redis()
            await redis.set(
                _redis_key(str(approval_id)),
                str(message_id),
                ex=REDIS_TTL,
            )
            logger.info(
                "Approval %s sent to Telegram (msg=%d, URL buttons)", approval_id, message_id
            )

    async def update_resolved_telegram(
        self, approval_id: uuid.UUID, status: str, resolver_note: str | None = None
    ) -> None:
        """Update Telegram message when approval is resolved (via UI or button)."""
        if not self.configured:
            return

        redis = await get_redis()
        key = _redis_key(str(approval_id))
        message_id_str = await redis.get(key)
        if not message_id_str:
            return

        message_id = int(message_id_str)
        emoji = "✅" if status == "approved" else "❌"
        source = "Telegram" if not resolver_note else "Dashboard"
        note_line = f"\n\n<b>Notiz:</b> {_escape_html(resolver_note)}" if resolver_note else ""

        text = (
            f"{emoji} <b>Approval {status}</b> (via {source})"
            f"{note_line}"
        )

        success = await self.edit_message_text(message_id, text)
        if success:
            await redis.delete(key)

    # ── Poller ──────────────────────────────────────────────────────────

    async def start(self) -> None:
        # Approval notifications use URL buttons (no polling needed). The getUpdates
        # loop is started for exactly ONE inbound consumer — Telegram allows no two
        # parallel pollers. Which destination the single loop feeds is decided per
        # message in _handle_inbound_message by telegram_team_chat_enabled:
        #   * team-chat on  → inbound goes into the MC thread (P2.4, Jarvis-Umzug)
        #   * team-chat off → inbound goes to the Jarvis handler (ADR-061)
        # Flipping the flag is therefore atomic — the poller never doubles up.
        # With both off, behaviour is unchanged: no getUpdates loop at all.
        if settings.jarvis_telegram_enabled and not self._jarvis.core_available:
            logger.warning(
                "JARVIS_TELEGRAM_ENABLED=true but jarvis_core is not importable "
                "— Telegram-Jarvis disabled (check the ./jarvis_core mount)."
            )
        team_chat = settings.telegram_team_chat_enabled
        if not (team_chat or await self._jarvis.is_enabled()):
            logger.info("Telegram bot ready (inbound disabled — URL-button approvals only)")
            return
        if not self.configured:
            logger.info("Telegram bot not configured — skipping inbound poll")
            return
        if self._running:
            return
        self._running = True
        self._task = asyncio.create_task(self._poll_loop())
        mode = "team-chat" if team_chat else "Jarvis"
        logger.info("Telegram inbound poller started (mode=%s, interval=%ds)", mode, POLL_INTERVAL)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._client and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
        logger.info("Telegram poller stopped")

    async def _poll_loop(self) -> None:
        await asyncio.sleep(5)  # Grace period
        while self._running:
            try:
                await self._poll_updates()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error("Telegram poll error: %s", e)
            await asyncio.sleep(POLL_INTERVAL)

    async def _poll_updates(self) -> None:
        client = await self._get_client()
        try:
            resp = await client.get(
                self._api_url("getUpdates"),
                params={
                    "offset": self._offset,
                    "timeout": 1,
                    # ADR-061: subscribe to message updates too (Jarvis inbound).
                    "allowed_updates": json.dumps(["callback_query", "message"]),
                },
            )
            data = resp.json()
        except Exception as e:
            logger.debug("getUpdates failed: %s", e)
            return

        if not data.get("ok"):
            return

        for update in data.get("result", []):
            self._offset = update["update_id"] + 1
            callback = update.get("callback_query")
            if callback:
                await self._handle_callback(callback)
                continue
            message = update.get("message")
            if message:
                await self._handle_inbound_message(message)

    async def _handle_inbound_message(self, message: dict) -> None:
        """Route an inbound Telegram message by feature flag (P2.4 Jarvis-Umzug).

        team_chat on → into the MC thread; off → the Jarvis handler (ADR-061).
        Wrapped so a per-message error never breaks the poll loop. Both targets
        run their own hard chat_id gate.
        """
        try:
            if settings.telegram_team_chat_enabled:
                await self._ingest_to_thread(message)
            else:
                await self._jarvis.handle_message(message)
        except Exception as e:  # noqa: BLE001 — isolate per-message failures
            logger.exception("Telegram inbound handler error: %s", e)

    async def _ingest_to_thread(self, message: dict) -> None:
        """Store an inbound Telegram message in its MC thread (P2.4).

        Opens its own session (the poll loop has none). Voice notes reuse the
        shared jarvis_core STT chain via `_voice_transcriber`.
        """
        from sqlmodel.ext.asyncio.session import AsyncSession
        from app.database import engine
        from app.services.telegram_inbound import ingest_inbound_message

        async with AsyncSession(engine, expire_on_commit=False) as session:
            await ingest_inbound_message(
                session, message, bot=self, transcribe=await self._voice_transcriber()
            )

    async def _voice_transcriber(self):
        """Async ``(audio_bytes) -> str | None`` bound to the shared STT chain,
        or None when unavailable. The wiring lives in `voice_transcription`
        since Slack voice arrived — one chain, imported by both channels, so
        they cannot drift apart on how the operator's voice becomes text."""
        from app.services.voice_transcription import get_voice_transcriber

        transcriber = await get_voice_transcriber()
        if transcriber is None:
            return None

        async def _transcribe(audio: bytes) -> str | None:
            return await transcriber(audio, filename="voice.ogg")

        return _transcribe

    async def _handle_callback(self, callback: dict) -> None:
        callback_id = callback["id"]
        from_user = callback.get("from", {})
        chat_id = str(callback.get("message", {}).get("chat", {}).get("id", ""))

        # Security: only accept the operator's chat ID
        if chat_id != settings.telegram_chat_id:
            logger.warning(
                "Callback from unauthorized chat %s (user: %s)",
                chat_id,
                from_user.get("username", "unknown"),
            )
            await self.answer_callback_query(callback_id, "Nicht autorisiert.")
            return

        data = callback.get("data", "")
        if ":" not in data:
            await self.answer_callback_query(callback_id, "Ungueltige Aktion.")
            return

        action, approval_id_str = data.split(":", 1)
        if action not in ("approve", "reject"):
            await self.answer_callback_query(callback_id, "Unbekannte Aktion.")
            return

        try:
            approval_id = uuid.UUID(approval_id_str)
        except ValueError:
            await self.answer_callback_query(callback_id, "Ungueltige ID.")
            return

        # Resolve approval
        resolved = await self._resolve_approval(approval_id, action)
        if resolved == "resolved":
            status_text = "Entblockt" if action == "approve" else "Abgebrochen"
            await self.answer_callback_query(callback_id, f"{status_text}!")
            await self.update_resolved_telegram(approval_id, "approved" if action == "approve" else "rejected")
        elif resolved == "task_conflict":
            # Approval itself resolved fine; the task's status write lost the
            # lock_and_set() race (PR #478 review, M5) — tell Mark explicitly
            # instead of leaving the button spinning to timeout with no
            # explanation (the old behavior: an uncaught 409 propagated out
            # of _resolve_approval, was swallowed by the poll loop's broad
            # `except Exception`, and none of answer_callback_query /
            # update_resolved_telegram / emit_event ran).
            await self.answer_callback_query(
                callback_id,
                "Approval resolved, but the task status changed in the meantime "
                "— please check the board.",
            )
            await self.update_resolved_telegram(
                approval_id,
                "approved" if action == "approve" else "rejected",
                resolver_note=(
                    "Task status changed in the meantime (race) — "
                    "please check the board."
                ),
            )
        elif resolved == "task_held":
            # Distinct from task_conflict (W2, PR #563 review): the task's
            # status hasn't changed at all here — it's still "blocked",
            # exactly as when the button was tapped. The card is held via
            # run_control (mc hold / stop_task_run), not stale.
            await self.answer_callback_query(
                callback_id,
                "Approval resolved, but the card is stopped/held — "
                "release it on the board first, then unblock again.",
            )
            await self.update_resolved_telegram(
                approval_id,
                "approved" if action == "approve" else "rejected",
                resolver_note=(
                    "Card is stopped/held (run_control) — release it on the "
                    "board first, then unblock again."
                ),
            )
        elif resolved == "refused":
            # Nothing was written; the card stays open in MC.
            await self.answer_callback_query(
                callback_id,
                "This request cannot be decided here. Open Mission Control to decide it.",
            )
        else:
            await self.answer_callback_query(callback_id, "Already handled.")

    async def _resolve_approval(self, approval_id: uuid.UUID, action: str) -> str:
        """Resolve approval in DB.

        Returns "resolved" (approval + task write both succeeded),
        "already_resolved" (approval wasn't pending — legitimate double-click
        or already handled elsewhere), "task_conflict" (approval WAS
        resolved, but the blocker-decision task write lost the
        lock_and_set() race — PR #478 review, M5: the approval commits
        before the task write, so a 409 there must not raise past this
        method uncaught; the caller still needs to know the task-side write
        didn't happen), or "task_held" (approval WAS resolved, but the task
        is no longer reactivatable per task_still_reactivatable —
        run_control is set, e.g. stopped/held; unlike "task_conflict" the
        status hasn't changed, so callers need a distinct message — W2,
        PR #563 review), or "refused" (nothing written: this kind is not
        decided from a chat button, see routers.approvals.resolve_refusal).
        """
        from fastapi import HTTPException
        from sqlmodel.ext.asyncio.session import AsyncSession
        from app.database import engine
        from app.models.approval import Approval
        from app.models.task import Task, TaskComment
        from app.services.activity import emit_event
        from app.services.task_lifecycle import task_still_reactivatable
        from app.services.task_state import lock_and_set
        from app.utils import utcnow

        status = "approved" if action == "approve" else "rejected"

        from app.routers.approvals import resolve_refusal

        async with AsyncSession(engine, expire_on_commit=False) as session:
            approval = await session.get(Approval, approval_id)
            if not approval or approval.status != "pending":
                return "already_resolved"
            # Same gate as the MC route and the quick-resolve link: the
            # button stands for the operator only for the kinds MC pushes to
            # this chat; anything else is decided in MC (Jarvis plan PR V).
            if resolve_refusal(approval, channel="telegram"):
                return "refused"

            approval.status = status
            approval.resolved_at = utcnow()
            approval.resolver_note = f"Via Telegram ({status})"
            session.add(approval)
            await session.commit()

            task_conflict = False
            task_held = False

            # Blocker decision: unblock/fail the task
            if approval.action_type == "blocker_decision" and approval.task_id:
                task = await session.get(Task, approval.task_id)
                if task and task.status == "blocked":
                    try:
                        if status == "approved" and not task_still_reactivatable(
                            task, expected_status="blocked"
                        ):
                            # 9th reactivation path (task_lifecycle.task_still_reactivatable
                            # ledger): this only checked task.status == "blocked" above,
                            # never run_control — a task held/stopped via stop_task_run
                            # while blocked got reactivated anyway. Same shape as the
                            # three call sites already routed through this guard.
                            # Distinct from task_conflict (W2, PR #563 review): the
                            # status here hasn't changed at all, so the "status changed
                            # in the meantime" message would point Mark at the wrong
                            # thing — he needs to know the card is held, not stale.
                            logger.warning(
                                "Telegram approval %s resolved but task %s is no "
                                "longer reactivatable (run_control=%s, status=%s) — "
                                "skipping in_progress write.",
                                approval_id, task.id, task.run_control, task.status,
                            )
                            task_held = True
                        elif status == "approved":
                            task, _from_status = await lock_and_set(session, task.id, "in_progress", actor="user")
                            task.updated_at = utcnow()
                            session.add(task)
                            from app.services.task_lifecycle import record_task_event
                            await record_task_event(
                                session, task.id, _from_status, "in_progress",
                                changed_by="user", reason="telegram_button_resume",
                                actor_label="telegram",
                            )
                            await session.commit()
                            # Notify agent via TaskComment (runtime-agnostic delivery
                            # channel — cli-bridge / host poll /agent/me/comments).
                            # Phase 29 D-10: replaces the former gateway chat path.
                            if task.assigned_agent_id:
                                session.add(TaskComment(
                                    task_id=task.id,
                                    author_type="user",
                                    content=(
                                        f'**UNBLOCKED:** "{task.title}"\n\n'
                                        f"Anweisung des Operators: Via Telegram entblockt.\n\n"
                                        f"**Aktion:** Weiterarbeiten."
                                    ),
                                    comment_type="resolution",
                                ))
                                await session.commit()
                        elif status == "rejected":
                            task, _from_status = await lock_and_set(session, task.id, "failed", actor="user")
                            task.updated_at = utcnow()
                            # Auto-unassign — a failed task in agent_poll would otherwise
                            # trigger a cancel loop. The operator explicitly cancelled
                            # the task via Telegram.
                            from app.services.task_lifecycle import apply_terminal_unassign, record_task_event
                            await apply_terminal_unassign(session, task, "failed")
                            session.add(task)
                            await record_task_event(
                                session, task.id, _from_status, "failed",
                                changed_by="user", reason="telegram_button_reject",
                                actor_label="telegram",
                            )
                            await session.commit()
                    except HTTPException as e:
                        if e.status_code != 409:
                            raise
                        logger.warning(
                            "Telegram approval %s resolved but task %s's "
                            "status write lost the lock_and_set() race "
                            "(status changed since the 'blocked' check): %s",
                            approval_id, task.id, e.detail,
                        )
                        task_conflict = True

            await emit_event(
                session,
                "approval.resolved",
                f"Approval {status} via Telegram: {approval.description}",
                board_id=approval.board_id,
                agent_id=approval.agent_id,
                detail={
                    "status": status,
                    "source": "telegram",
                    "task_conflict": task_conflict,
                    "task_held": task_held,
                },
            )

        if task_conflict:
            return "task_conflict"
        if task_held:
            return "task_held"
        return "resolved"


def _escape_html(text: str) -> str:
    """Escape HTML special chars for Telegram HTML parse mode."""
    return (
        text.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
    )


# Singleton
telegram_bot = TelegramBotService()
