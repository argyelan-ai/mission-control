"""Cut 1 of "everything is a chat" (ADR-106): the backend says what a fresh
conversation means per agent, and the lead's earlier sessions get a read
path — no migration, no new rows.

- ``chat_mode`` per agent: ``many`` (a further chat next to the main chat),
  ``fresh`` (one running session that starts over, earlier ones readable),
  ``one`` (only the main chat). Derived from the harness registry
  (``_FURTHER_CHAT_SUPPORT`` / ``_FRESH_CHAT_SUPPORT``), never a client-side
  harness name; a registry entry flips an agent kind, the API stays.
- ``furtherChatHarnesses`` in ``GET /chat-record/chats``: the harnesses whose
  further chats the list shows (registry ∩ ``RESUME_STYLE``).
- ``GET /chat-record/chats/{id}/sessions``: one row per session of a chat.
- ``sessionId`` filter on the history and ``sessionId`` in search hits.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.config import settings
from app.services import acp_chat_chats, chat_record
from tests.conftest import test_engine

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=timezone.utc)


@pytest.fixture
def flag_on(monkeypatch):
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)


def _agent(**kw):
    base = {"id": uuid.uuid4(), "slug": "a", "agent_runtime": "cli-bridge", "harness": "claude"}
    base.update(kw)
    return SimpleNamespace(**base)


# ── chat_mode ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("kw", "expected"),
    [
        ({"harness": "omp", "agent_runtime": "cli-bridge"}, "many"),
        ({"harness": "claude", "agent_runtime": "cli-bridge"}, "many"),
        # the host lead: one running session, /clear starts over
        ({"harness": "claude", "agent_runtime": "host", "slug": "boss"}, "fresh"),
        ({"harness": None, "agent_runtime": "host", "slug": "boss-host"}, "fresh"),
        # a host agent MC has no key channel to cannot start over from MC
        ({"harness": "claude", "agent_runtime": "host", "slug": "other"}, "one"),
        ({"harness": "hermes", "agent_runtime": "host", "slug": "hermes"}, "one"),
        ({"harness": "kimi", "agent_runtime": "cli-bridge"}, "one"),
    ],
)
def test_chat_mode_per_agent_kind(flag_on, monkeypatch, kw, expected):
    monkeypatch.setattr(settings, "hermes_driver", "acp")
    assert acp_chat_chats.chat_mode(_agent(**kw)) == expected


@pytest.mark.parametrize(
    "kw",
    [
        {"harness": "omp"},
        {"harness": "claude"},
        {"harness": "claude", "agent_runtime": "host", "slug": "boss"},
    ],
)
def test_chat_mode_is_one_while_the_record_is_off(monkeypatch, kw):
    monkeypatch.setattr(settings, "chat_record_enabled", False, raising=False)
    assert acp_chat_chats.chat_mode(_agent(**kw)) == "one"


def test_a_registry_entry_turns_the_host_lead_into_many(flag_on, monkeypatch):
    """Parallel lead chats (ADR-106 §4a) flip the mode by a registry entry:
    ``many`` wins over ``fresh``, the API and the client stay as they are."""
    lead = _agent(harness="claude", agent_runtime="host", slug="boss")
    assert acp_chat_chats.chat_mode(lead) == "fresh"
    original = acp_chat_chats._FURTHER_CHAT_SUPPORT["claude"]
    monkeypatch.setitem(
        acp_chat_chats._FURTHER_CHAT_SUPPORT,
        "claude",
        lambda a: original(a) or getattr(a, "agent_runtime", None) == "host",
    )
    assert acp_chat_chats.chat_mode(lead) == "many"
    assert acp_chat_chats.can_start_chat(lead) is True


async def test_agent_rows_carry_chat_mode(flag_on, auth_client, make_agent):
    lead = await make_agent(name="Lead", slug="boss", harness="claude", agent_runtime="host")
    omp = await make_agent(name="Omp", slug="omp-a", harness="omp", agent_runtime="cli-bridge")
    for agent, mode in ((lead, "fresh"), (omp, "many")):
        detail = (await auth_client.get(f"/api/v1/agents/{agent.id}")).json()
        assert detail["chat_mode"] == mode
    host_rows = (await auth_client.get("/api/v1/host-sessions/agents")).json()
    assert next(r for r in host_rows if r["id"] == str(lead.id))["chat_mode"] == "fresh"


# ── furtherChatHarnesses ──────────────────────────────────────────────────


async def test_chat_list_names_the_further_chat_harnesses(flag_on, auth_client):
    body = (await auth_client.get("/api/v1/chat-record/chats")).json()
    assert body["furtherChatHarnesses"] == ["claude", "omp"]


async def test_further_chat_harnesses_follow_resume_style(flag_on, auth_client, monkeypatch):
    """A harness without a resume style cannot hold a pinned session, so the
    list never shows further chats of it — even if a support rule exists."""
    monkeypatch.setattr(chat_record, "RESUME_STYLE", {"omp": "acp"})
    body = (await auth_client.get("/api/v1/chat-record/chats")).json()
    assert body["furtherChatHarnesses"] == ["omp"]


async def test_further_chat_harnesses_empty_while_flag_off(auth_client):
    body = (await auth_client.get("/api/v1/chat-record/chats")).json()
    assert body == {"chats": [], "enabled": False, "furtherChatHarnesses": [], "coreOn": False}


# ── sessions of a chat ────────────────────────────────────────────────────


def _msg(i: int, ts: datetime, role: str, text: str, **extra) -> tuple[str, dict]:
    return (f"m:{i}", {"kind": "message", "uuid": f"u{i}", "ts": ts.isoformat(), "role": role,
                       "text": text, **extra})


async def _seed_lead(make_agent):
    """The lead's main chat with three sessions (one per /clear)."""
    agent = await make_agent(name="Lead", slug="boss", harness="claude", agent_runtime="host")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await chat_record.ensure_agent_chat(s, agent)
        rows = []
        for n in range(3):
            rows.append(await chat_record.ensure_session(
                s, chat, native_session_id=f"n-{n}", harness="claude", runtime_id=None, model="m",
                place="host", transcript_path=None, started_at=T0 + timedelta(hours=n),
            ))
        long_line = "Check   the NAS backup\tand " + "tell me what failed overnight " * 8
        await chat_record.upsert_events(s, chat.id, rows[0].id, [
            _msg(0, T0 + timedelta(minutes=1), "user", "a subagent prompt", sidechain=True),
            _msg(1, T0 + timedelta(minutes=2), "user", "\n\n" + long_line + "\nsecond line"),
            _msg(2, T0 + timedelta(minutes=3), "assistant", "on it"),
        ])
        await chat_record.upsert_events(s, chat.id, rows[1].id, [
            _msg(3, T0 + timedelta(hours=1, minutes=5), "user", "Deploy notes"),
            _msg(4, T0 + timedelta(hours=1, minutes=9), "assistant", "done"),
        ])
        await chat_record.upsert_events(s, chat.id, rows[2].id, [
            _msg(5, T0 + timedelta(hours=2, minutes=1), "assistant", "hello"),
        ])
        await s.commit()
        return agent, chat, rows


async def test_sessions_of_a_chat_newest_first(flag_on, make_agent, auth_client):
    _, chat, rows = await _seed_lead(make_agent)
    r = await auth_client.get(f"/api/v1/chat-record/chats/{chat.id}/sessions")
    assert r.status_code == 200, r.text
    body = r.json()
    assert [x["id"] for x in body["sessions"]] == [str(rows[2].id), str(rows[1].id), str(rows[0].id)]
    newest, middle, oldest = body["sessions"]
    assert oldest["events"] == 3
    assert oldest["startedAt"].startswith("2026-11-20T09:00")
    assert oldest["lastActivityAt"].startswith("2026-11-20T09:03")
    # first real user line, whitespace joined, cut at a word boundary
    first = oldest["firstUserLine"]
    assert first.startswith("Check the NAS backup and tell me")
    assert first.endswith("…") and len(first) <= 120 and "second line" not in first
    assert middle["firstUserLine"] == "Deploy notes"
    assert newest["firstUserLine"] is None  # no user line yet
    assert newest["current"] is True and middle["current"] is False
    assert body["chat"]["id"] == str(chat.id)


async def test_sessions_hide_what_a_clear_hid(flag_on, make_agent, auth_client):
    _, chat, rows = await _seed_lead(make_agent)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(type(chat), chat.id)
        row.cleared_at = T0 + timedelta(hours=1, minutes=6)  # inside session 2
        s.add(row)
        await s.commit()
    body = (await auth_client.get(f"/api/v1/chat-record/chats/{chat.id}/sessions")).json()
    ids = [x["id"] for x in body["sessions"]]
    assert ids == [str(rows[2].id), str(rows[1].id)]
    assert body["sessions"][1]["events"] == 1  # only the answer after the clear
    assert body["sessions"][1]["firstUserLine"] is None


async def test_sessions_route_guards(make_agent, auth_client, monkeypatch):
    r = await auth_client.get(f"/api/v1/chat-record/chats/{uuid.uuid4()}/sessions")
    assert r.status_code == 404
    assert r.json()["detail"] == {"reason": "chat_record_disabled"}
    monkeypatch.setattr(settings, "chat_record_enabled", True, raising=False)
    r = await auth_client.get(f"/api/v1/chat-record/chats/{uuid.uuid4()}/sessions")
    assert r.status_code == 404


# ── sessionId filter on the history ───────────────────────────────────────


async def test_history_filters_one_session(flag_on, make_agent, auth_client):
    _, chat, rows = await _seed_lead(make_agent)
    url = f"/api/v1/chat-record/chats/{chat.id}/history"
    body = (await auth_client.get(url, params={"sessionId": str(rows[1].id)})).json()
    assert [e["event"]["text"] for e in body["events"]] == ["Deploy notes", "done"]
    assert {e["sessionId"] for e in body["events"]} == {str(rows[1].id)}
    assert body["hasMore"] is False
    # without the filter every session is in the page
    plain = (await auth_client.get(url)).json()
    assert len({e["sessionId"] for e in plain["events"]}) == 3


async def test_history_session_filter_pages_backwards(flag_on, make_agent, auth_client):
    _, chat, rows = await _seed_lead(make_agent)
    url = f"/api/v1/chat-record/chats/{chat.id}/history"
    first = (await auth_client.get(url, params={"sessionId": str(rows[0].id), "limit": 2})).json()
    assert [e["event"]["text"] for e in first["events"]][-1] == "on it"
    assert first["hasMore"] is True
    older = (await auth_client.get(
        url, params={"sessionId": str(rows[0].id), "limit": 2, "before": first["events"][0]["id"]}
    )).json()
    assert len(older["events"]) == 1 and older["hasMore"] is False


async def test_history_refuses_a_session_of_another_chat(flag_on, make_agent, auth_client):
    _, chat, _ = await _seed_lead(make_agent)
    r = await auth_client.get(
        f"/api/v1/chat-record/chats/{chat.id}/history", params={"sessionId": str(uuid.uuid4())}
    )
    assert r.status_code == 404
    assert r.json()["detail"] == {"reason": "session_not_found"}


# ── sessionId in search hits ──────────────────────────────────────────────


async def test_search_hit_names_its_session(flag_on, make_agent, auth_client):
    _, chat, rows = await _seed_lead(make_agent)
    body = (await auth_client.get("/api/v1/chat-record/search", params={"q": "deploy"})).json()
    hit = next(h for h in body["hits"] if h["chatId"] == str(chat.id))
    assert hit["sessionId"] == str(rows[1].id)
