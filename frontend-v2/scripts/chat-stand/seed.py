"""One operator, one omp agent and its chat. Prints what a client needs as JSON."""
import asyncio
import json
import sys

import httpx
from sqlmodel import select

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
        agent = Agent(name="Stand", slug="stand", agent_runtime="cli-bridge", harness="omp", sealed=False)
        db.add(agent)
        await db.commit()
        await db.refresh(agent)
        chat = Chat(title="Test stand", harness="omp", legacy_agent_id=agent.id, agent_default=True)
        db.add(chat)
        await db.commit()
        await db.refresh(chat)
        said = {"chat": str(chat.id), "agent": str(agent.id), "token": login["access_token"], "user": login["user"]}
    json.dump(said, sys.stdout)


asyncio.run(main())
