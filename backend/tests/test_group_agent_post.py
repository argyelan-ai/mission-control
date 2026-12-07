"""Agent replies in the group thread (group chat V1, PR A).

POST /api/v1/agent/threads/{id}/messages is the way back (`mc msg --thread`).
On group threads the following also applies:
- @-mentions in the body are resolved against the MEMBERS and stored on the
  message — only that way does one agent reach another (delivery
  is mention-filtered).
- NO mention default to the lead: an unsolicited agent post structurally
  wakes nobody (storm protection) — it lies in the log, the engine
  (PR B) collects it into the next brief delta.
- Every group post is published as an SSE event on the group channel,
  so that the operator's UI reads along live.
"""
import pytest
from httpx import AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import generate_agent_token
from app.models.agent import Agent
from app.models.group import AgentGroup, GroupMember
from app.models.thread import Message, Thread


async def _make_member(session: AsyncSession, name: str, slug: str):
    raw_token, token_hash = generate_agent_token()
    agent = Agent(
        name=name,
        slug=slug,
        agent_runtime="cli-bridge",
        agent_token_hash=token_hash,
        comm_v2=True,
    )
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent, raw_token


async def _make_group(session: AsyncSession, members: list[Agent]):
    thread = Thread(kind="group", title="G")
    session.add(thread)
    await session.commit()
    await session.refresh(thread)
    group = AgentGroup(
        thread_id=thread.id, name="G", goal="Ziel", lead_agent_id=members[0].id
    )
    session.add(group)
    await session.commit()
    await session.refresh(group)
    for i, agent in enumerate(members):
        session.add(GroupMember(
            group_id=group.id, agent_id=agent.id, role="lead" if i == 0 else "member",
        ))
    await session.commit()
    return group, thread


@pytest.fixture
def sse_calls(monkeypatch):
    calls: list[tuple[str, str, dict]] = []

    async def _fake_broadcast(channel: str, event_type: str, data: dict) -> None:
        calls.append((channel, event_type, data))

    monkeypatch.setattr("app.services.sse.broadcast", _fake_broadcast)
    return calls


@pytest.mark.asyncio
async def test_agent_post_resolves_mentions_and_broadcasts(
    client: AsyncClient, async_session: AsyncSession, sse_calls
):
    alpha, _ = await _make_member(async_session, "Alpha", "alpha")
    beta, beta_token = await _make_member(async_session, "Beta", "beta")
    group, thread = await _make_group(async_session, [alpha, beta])

    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/messages",
        headers={"Authorization": f"Bearer {beta_token}"},
        json={"body": "@alpha erledigt, Quelle: https://example.org"},
    )
    assert resp.status_code == 201, resp.text

    msg = (
        await async_session.exec(
            select(Message).where(Message.thread_id == thread.id)
        )
    ).one()
    assert msg.mentions == ["alpha"]

    group_events = [c for c in sse_calls if c[0] == f"mc:events:group:{group.id}"]
    assert len(group_events) == 1
    assert group_events[0][1] == "group.message_posted"
    assert group_events[0][2]["message"]["body"].startswith("@alpha erledigt")


@pytest.mark.asyncio
async def test_agent_post_without_mentions_wakes_nobody(
    client: AsyncClient, async_session: AsyncSession, sse_calls
):
    """No lead default for agent posts — mentions stays empty (the
    delivery filter hands it to nobody; the engine collects it later)."""
    alpha, _ = await _make_member(async_session, "Alpha", "alpha")
    beta, beta_token = await _make_member(async_session, "Beta", "beta")
    _group, thread = await _make_group(async_session, [alpha, beta])

    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/messages",
        headers={"Authorization": f"Bearer {beta_token}"},
        json={"body": "unaufgeforderter Zwischenstand"},
    )
    assert resp.status_code == 201

    msg = (
        await async_session.exec(
            select(Message).where(Message.thread_id == thread.id)
        )
    ).one()
    assert msg.mentions == []


@pytest.mark.asyncio
async def test_group_post_never_mirrors_to_chat_channels(
    client: AsyncClient, async_session: AsyncSession, sse_calls, monkeypatch
):
    """Plan §4.5: groups do NOT mirror to Slack/Telegram in V1 — an
    autonomous round would flood the channels. Applies to agent posts (the
    operator path already sets mirror_to_telegram=False in the service)."""
    mirror_calls = []

    async def _fake_mirror(session, message, attachment=None):
        mirror_calls.append(message)

    monkeypatch.setattr(
        "app.services.messaging._maybe_mirror_to_chat", _fake_mirror
    )

    alpha, _ = await _make_member(async_session, "Alpha", "alpha")
    beta, beta_token = await _make_member(async_session, "Beta", "beta")
    _group, thread = await _make_group(async_session, [alpha, beta])

    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/messages",
        headers={"Authorization": f"Bearer {beta_token}"},
        json={"body": "@alpha Zwischenstand"},
    )
    assert resp.status_code == 201
    assert mirror_calls == []


@pytest.mark.asyncio
async def test_agent_mention_chain_is_capped(
    client: AsyncClient, async_session: AsyncSession, sse_calls
):
    """Anti ping-pong (plan §4.3 live behaviour): agent-to-agent chains are
    capped at live_max_turns_per_impulse (default 2) — counted since the
    last user/system message. From the cap on, the mentions of the
    post are struck (it lands in the log but wakes nobody any more).
    A new user/system message resets the chain."""
    from app.services.messaging import post_message

    alpha, alpha_token = await _make_member(async_session, "Alpha", "alpha")
    beta, beta_token = await _make_member(async_session, "Beta", "beta")
    _group, thread = await _make_group(async_session, [alpha, beta])

    # The operator's impulse starts the chain
    await post_message(
        async_session, thread_id=thread.id, sender_type="user",
        message_type="message", body="@beta was meinst du?", mentions=["beta"],
        mirror_to_telegram=False,
    )

    async def _post(token: str, body: str):
        return await client.post(
            f"/api/v1/agent/threads/{thread.id}/messages",
            headers={"Authorization": f"Bearer {token}"},
            json={"body": body},
        )

    r1 = await _post(beta_token, "@alpha deine Meinung?")   # Kette 1 → erlaubt
    r2 = await _post(alpha_token, "@beta agreed?")   # chain 2 → allowed
    r3 = await _post(beta_token, "@alpha and now?")       # chain 3 → capped
    assert r1.status_code == r2.status_code == r3.status_code == 201

    msgs = (
        await async_session.exec(
            select(Message)
            .where(Message.thread_id == thread.id, Message.sender_type == "agent")
            .order_by(Message.seq.asc())  # type: ignore[union-attr]
        )
    ).all()
    assert msgs[0].mentions == ["alpha"]
    assert msgs[1].mentions == ["beta"]
    assert msgs[2].mentions == []  # gekappt — weckt niemanden

    # Neue User-Nachricht → Kette beginnt von vorn
    await post_message(
        async_session, thread_id=thread.id, sender_type="user",
        message_type="message", body="@beta weiter bitte", mentions=["beta"],
        mirror_to_telegram=False,
    )
    r4 = await _post(beta_token, "@alpha frisch gestartet")
    assert r4.status_code == 201
    fresh = (
        await async_session.exec(
            select(Message)
            .where(Message.thread_id == thread.id, Message.sender_type == "agent")
            .order_by(Message.seq.desc())  # type: ignore[union-attr]
        )
    ).first()
    assert fresh.mentions == ["alpha"]


@pytest.mark.asyncio
async def test_task_thread_post_does_not_hit_group_channel(
    client: AsyncClient, async_session: AsyncSession, sse_calls
):
    """Regression: posts on task threads do NOT publish to group channels
    and get no mention resolution forced on them."""
    import datetime as dt

    from app.models.board import Board
    from app.models.task import Task
    from app.services.messaging import ensure_task_thread

    agent, token = await _make_member(async_session, "Solo", "solo")
    board = Board(name="B", slug="b-sse")
    async_session.add(board)
    await async_session.commit()
    await async_session.refresh(board)
    now = dt.datetime.now(tz=dt.timezone.utc)
    task = Task(
        board_id=board.id, assigned_agent_id=agent.id, title="T",
        status="in_progress", dispatched_at=now, ack_at=now,
    )
    async_session.add(task)
    await async_session.commit()
    await async_session.refresh(task)
    thread = await ensure_task_thread(async_session, task)

    resp = await client.post(
        f"/api/v1/agent/threads/{thread.id}/messages",
        headers={"Authorization": f"Bearer {token}"},
        json={"body": "@alpha status"},
    )
    assert resp.status_code == 201
    assert [c for c in sse_calls if c[0].startswith("mc:events:group:")] == []


@pytest.mark.asyncio
async def test_lead_writes_the_result_document_via_api(
    client: AsyncClient, async_session: AsyncSession, tmp_path, monkeypatch
):
    """The lead maintains the result document via the API — NOT via the
    file. Live finding 2026-08-21: the references mount is read-only in the
    agent containers; the path intended as 'lead edits with its
    file tools' was simply impossible."""
    monkeypatch.setattr(
        "app.services.reference_ingest.references_root", lambda: str(tmp_path)
    )
    from app.services import group_service

    lead, lead_token = await _make_member(async_session, "Alpha", "alpha")
    other, other_token = await _make_member(async_session, "Beta", "beta")
    group = await group_service.create_group(
        async_session, name="G", goal="Ziel",
        member_ids=[lead.id, other.id], lead_agent_id=lead.id,
    )

    resp = await client.put(
        f"/api/v1/agent/groups/{group.id}/document",
        headers={"Authorization": f"Bearer {lead_token}"},
        json={"content": "# Ergebnis\n\nDFlash2 gewinnt. Quelle: https://x.org\n"},
    )
    assert resp.status_code == 200, resp.text

    doc = (tmp_path / group.result_doc_rel_path).read_text()
    assert "DFlash2 gewinnt" in doc

    # Only the lead — another member must not overwrite the document.
    resp = await client.put(
        f"/api/v1/agent/groups/{group.id}/document",
        headers={"Authorization": f"Bearer {other_token}"},
        json={"content": "gekapert"},
    )
    assert resp.status_code == 403
    assert "gekapert" not in (tmp_path / group.result_doc_rel_path).read_text()
