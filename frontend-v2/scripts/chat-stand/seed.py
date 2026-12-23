"""One operator, one omp agent and its chat, handed over to the chat core.
Prints what a client needs as JSON.

Nothing hands a session over to the core yet (docs/setup/chat-core.md), so this
does what that step will do: the row of the session says `writer = core`."""
import asyncio
import json
import sys
from pathlib import Path

import httpx
from sqlmodel import select

from app.database import async_session_maker
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatSession
from app.services.chat_core import write
from app.utils import utcnow

HOME = Path("/shared/home/.mc/agents/stand/omp-sessions")
API = "http://backend:8000/api/v1"


async def main() -> None:
    async with httpx.AsyncClient(timeout=30) as web:
        who = {"email": "operator@example.com", "password": "stand-only-1", "name": "Operator"}
        got = await web.post(f"{API}/auth/register", json=who)
        if got.status_code >= 400:
            got = await web.post(f"{API}/auth/login", json=who)
        got.raise_for_status()
        login = got.json()
    async with async_session_maker() as db:
        agent = (await db.exec(select(Agent).where(Agent.slug == "stand"))).first()
        if agent is None:
            agent = Agent(name="Stand", slug="stand", agent_runtime="cli-bridge", harness="omp", sealed=False)
            db.add(agent)
            await db.commit()
            await db.refresh(agent)
        chat = (await db.exec(select(Chat).where(Chat.legacy_agent_id == agent.id))).first()
        if chat is None:
            chat = Chat(title="Test stand", harness="omp", legacy_agent_id=agent.id, agent_default=True)
            if hasattr(Chat, "core_since"):  # the chat itself is handed over as well, once that exists
                chat.core_since = utcnow()
            db.add(chat)
            await db.commit()
            await db.refresh(chat)
        chat_id = chat.id
        state = json.loads(next(HOME.glob("*/acp-chat-state.json")).read_text())
        native = state["sessionId"]
        if (await db.exec(select(ChatSession).where(ChatSession.native_session_id == native))).first() is None:
            db.add(ChatSession(chat_id=chat_id, native_session_id=native, writer=write.CORE))
            await db.commit()
    json.dump({"chat": str(chat_id), "token": login["access_token"], "user": login["user"], "session": native}, sys.stdout)


asyncio.run(main())
