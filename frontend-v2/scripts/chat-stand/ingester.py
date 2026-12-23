"""The reader of the chat journals, alone. In the app it runs in the worker,
together with much that a test stand must not start.

Beside it runs what nothing in the app does yet (docs/setup/chat-core.md): every
session of the stand's agent gets its row as soon as it exists; that it is the
core's says a trigger (`seed.py`)."""
import asyncio
import logging
import os

from sqlmodel import select

from app.database import async_session_maker
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatSession
from app.services.acp_chat_transport import read_acp_chat_state, read_further_chat_state
from app.services.chat_core import ingest, write
from app.utils import utcnow

logger = logging.getLogger("stand")


async def hand_over() -> None:
    async with async_session_maker() as db:
        agent = (await db.exec(select(Agent).where(Agent.slug == "stand"))).first()
        if agent is None:
            return
        for chat in (await db.exec(select(Chat).where(Chat.legacy_agent_id == agent.id))).all():
            state = read_acp_chat_state(agent) if chat.agent_default else read_further_chat_state(agent, str(chat.id))
            native = (state or {}).get("sessionId")
            if hasattr(chat, "core_since") and chat.core_since is None:
                chat.core_since = utcnow()  # the chat itself is handed over as well, once that exists
                db.add(chat)
            if not native:
                continue
            row = (await db.exec(select(ChatSession).where(ChatSession.native_session_id == native))).first()
            if row is None:
                db.add(ChatSession(chat_id=chat.id, native_session_id=native, writer=write.CORE))
        await db.commit()


async def main() -> None:
    logging.basicConfig(level=logging.INFO)
    ingest.ASK_AGAIN_S = 0.3  # a session is handed over a moment after its first line
    await ingest.journal_ingester.start()
    while True:
        try:
            if os.environ.get("STAND_OWN_HANDOVER") != "1":
                await hand_over()
        except Exception:  # noqa: BLE001 — the next round tries again
            logger.warning("not handed over", exc_info=True)
        await asyncio.sleep(0.25)


asyncio.run(main())
