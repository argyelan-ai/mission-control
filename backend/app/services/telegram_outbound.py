"""Outbound mirroring: thread message -> Telegram topic (P2.3).

Since ADR-072 this is only **Telegram's entry point** into the channel-neutral
pipeline: the rules (what is mirrored at all, who speaks, how loudly it
arrives, into which room) live in ``chat_outbound``, the Telegram behavior
(prefix instead of sender identity, topic as room) in
``chat_telegram.TelegramChatAdapter``. Behavior unchanged — only the seat
of the rules.

This function remains the documented injection point: topic client and bot
are passed in here so that tests run without network.

── Loop protection (P2.4 builds on it) ─────────────────────────────────────
A message *incoming* from Telegram (P2.4) must not be mirrored back to Telegram,
otherwise an endless loop. There are TWO independent locks:

  1. `sender_type == "user"` is never mirrored. The operator is the only
     user source; they wrote the message themselves (on the web or from
     Telegram). That alone breaks the loop for today's inbound path,
     which stores incoming Telegram messages as sender_type="user".
  2. Explicit origin switch `post_message(..., mirror_to_telegram=False)`.
     P2.4 sets it on ingest from Telegram — the documented discriminator,
     which also protects if a future inbound path should use another
     sender_type.

Belt and braces: (1) is semantic, (2) is explicit. Together
they guarantee that nothing that came from Telegram flows back to Telegram.
Both locks now sit in ``chat_outbound``/``chat_inbound`` and thus apply
to every channel.
"""
from datetime import datetime

from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.thread import Message

# Re-export: the ping/quiet-hours rules are channel-neutral and live in
# chat_outbound. They stay importable here because they were introduced
# under these names (and are tested).
from app.services.chat_outbound import (  # noqa: F401
    NIGHT_END_HOUR,
    NIGHT_START_HOUR,
    OPERATOR_TZ,
    _is_night,
    _mentions_mark,
    _ping_is_loud,
    _should_disable_notification,
    _skip_reason,
)
from app.services.chat_telegram import TelegramChatAdapter
from app.services.telegram_topics import ForumTopicClient


async def mirror_message_to_telegram(
    session: AsyncSession,
    message: Message,
    *,
    topic_client: ForumTopicClient,
    bot,
    now: datetime | None = None,
    attachment=None,
) -> bool:
    """Mirror a thread message into its Telegram topic.

    Returns True if a send attempt ran, otherwise False (skipped
    or Telegram not ready). NEVER raises — every error is logged so that the
    caller (`post_message`) and the agent work never topple.
    """
    from app.services.chat_outbound import mirror_message

    adapter = TelegramChatAdapter(topic_client=topic_client, bot=bot)
    return await mirror_message(
        session, message, adapter, now=now, attachment=attachment
    )
