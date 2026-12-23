"""One operator, one omp agent and its chat. Prints what a client needs as JSON."""
import asyncio
import json
import os
import sys
from pathlib import Path

import httpx
from sqlalchemy import text

from app.auth import generate_agent_token
from app.database import async_session_maker
from app.models.agent import Agent
from app.models.chat_record import Chat

API = "http://backend:8000/api/v1"


async def main() -> None:
    async with httpx.AsyncClient(timeout=30) as web:
        got = await web.post(f"{API}/auth/register", json={"email": "operator@example.com", "password": "stand-only-1", "name": "Operator"})
        got.raise_for_status()
        login = got.json()
    async with async_session_maker() as db:
        # Nothing hands a session over to the core by itself (docs/setup/chat-core.md).
        # Unless the stand is there to try the real command (CHAT_STAND_HANDOVER=1), here every session is the core's from the first moment: the old writer
        # makes the row too, and would put everything into the chat a second time.
        for line in () if os.environ.get("STAND_OWN_HANDOVER") == "1" else (
            "CREATE FUNCTION stand_core() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN NEW.writer := 'core'; RETURN NEW; END $$",
            "CREATE TRIGGER stand_core BEFORE INSERT ON chat_sessions FOR EACH ROW EXECUTE FUNCTION stand_core()",
        ):
            await db.execute(text(line))
        token, token_hash = generate_agent_token()
        Path("/shared/agent.token").write_text(token)
        agent = Agent(name="Stand", slug="stand", agent_runtime="cli-bridge", harness="omp", sealed=False, model=f"mc-openai/{os.environ.get('STAND_MODEL_NAME') or 'fake'}",
                      agent_token_hash=token_hash, scopes=["chat:write"])
        db.add(agent)
        await db.commit()
        await db.refresh(agent)
        chat = Chat(title="Test stand", harness="omp", legacy_agent_id=agent.id, agent_default=True)
        db.add(chat)
        await db.commit()
        await db.refresh(chat)
        said = {"chat": str(chat.id), "agent": str(agent.id), "token": login["access_token"], "user": login["user"], "model": os.environ.get("STAND_MODEL_NAME")}
    json.dump(said, sys.stdout)


asyncio.run(main())
