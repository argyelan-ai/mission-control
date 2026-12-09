"""Deleting an agent clears EVERY foreign-key reference — including newly added ones.

Live finding 2026-08-31: DELETE /agents/{id} ended with HTTP 500
``ForeignKeyViolationError: model_usage_events_agent_id_fkey``. The cleanup
logic maintained two handwritten table lists; tables that were added later by
migration were missing from them — silently, until someone wanted to delete.

Instead of extending the lists (the error repeats the next time)
the references are now derived from the schema. These tests cover the
three cases that blocked the live test or left orphans behind.
"""
import uuid
from unittest.mock import patch

import pytest
from sqlalchemy import text

from app.utils import utcnow


async def _refs(session, table: str, col: str, agent_id: uuid.UUID) -> int:
    """Hits on one agent — both UUID spellings (SQLite/Postgres)."""
    rows = await session.execute(
        text(f"SELECT COUNT(*) FROM {table} WHERE {col} IN (:dashed, :hex)"),
        {"dashed": str(agent_id), "hex": agent_id.hex},
    )
    return rows.scalar()


@pytest.mark.asyncio
async def test_delete_clears_model_usage_events(auth_client, make_agent, session):
    """The blocker from the live test: model_usage_events was in no list."""
    from app.models.model_usage import ModelUsageEvent

    agent = await make_agent(name="UsageOwner", agent_runtime="cli-bridge", archived_at=utcnow())
    session.add(
        ModelUsageEvent(
            agent_id=agent.id,
            harness="claude",
            model="sonnet",
            session_id="s1",
            message_uuid=str(uuid.uuid4()),
            ts=utcnow(),
            source_file="/tmp/transcript.jsonl",
        )
    )
    await session.commit()

    assert await _refs(session, "model_usage_events", "agent_id", agent.id) == 1

    with patch("app.services.docker_agent_sync.remove_docker_agent_container", return_value={"ok": "true"}):
        resp = await auth_client.delete(f"/api/v1/agents/{agent.id}")
    assert resp.status_code == 204, resp.text

    assert await _refs(session, "model_usage_events", "agent_id", agent.id) == 0


@pytest.mark.asyncio
async def test_no_table_still_references_the_deleted_agent(auth_client, make_agent, session):
    """After deleting, no foreign-key column points at the agent any more.

    Checks the schema itself: every column that references agents.id
    is queried for remaining hits after the delete. A table added
    in the future is thereby checked automatically.
    """
    from sqlalchemy import inspect as sa_inspect

    from app.models.model_usage import ModelUsageEvent
    from app.models.thread import AgentThreadCursor, Thread

    agent = await make_agent(name="SweepOwner", agent_runtime="cli-bridge", archived_at=utcnow())
    agent_id = agent.id

    thread = Thread(kind="task")
    session.add(thread)
    await session.commit()
    await session.refresh(thread)
    session.add(AgentThreadCursor(agent_id=agent_id, thread_id=thread.id))
    session.add(
        ModelUsageEvent(
            agent_id=agent_id,
            harness="claude",
            model="sonnet",
            session_id="s2",
            message_uuid=str(uuid.uuid4()),
            ts=utcnow(),
            source_file="/tmp/transcript.jsonl",
        )
    )
    await session.commit()

    assert await _refs(session, "agent_thread_cursor", "agent_id", agent_id) == 1

    with patch("app.services.docker_agent_sync.remove_docker_agent_container", return_value={"ok": "true"}):
        resp = await auth_client.delete(f"/api/v1/agents/{agent_id}")
    assert resp.status_code == 204, resp.text

    def _fk_columns(sync_session):
        insp = sa_inspect(sync_session.get_bind())
        found = []
        for table in insp.get_table_names():
            for fk in insp.get_foreign_keys(table):
                if fk.get("referred_table") != "agents":
                    continue
                found.extend((table, col) for col in fk.get("constrained_columns", []))
        return found

    for table, col in await session.run_sync(_fk_columns):
        assert await _refs(session, table, col, agent_id) == 0, (
            f"{table}.{col} still points at the deleted agent"
        )
