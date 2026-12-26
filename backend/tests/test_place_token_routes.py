"""ADR-121 §5 (P2) — a place token acts only on its own chat.

Static: the routes whose dependency tree accepts a place token equal
``sealed_routes.PLACE_TOKEN_ROUTES``. Dynamic: call EVERY route of the app with
a real place token (header, then ``?token=``): outside that list every route
with a credential check answers 401/403 (410 = gone before any handler), a
route with its own credential never answers 2xx. Then the place check on the
three harness routes: place A never reaches the chat of place B or of an
agent, whatever the path; an agent token works exactly as before.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient
from sqlmodel.ext.asyncio.session import AsyncSession

from app import sealed_routes as sr
from app.auth import _resolve_agent_from_token, require_agent
from app.models.chat_place import ChatPlace
from app.models.chat_record import Chat
from app.scopes import Scope, require_agent_or_place
from app.services import place_tokens
from tests.conftest import test_engine
from tests.test_sealed_route_probe import _path_for, _seed

PREFIX = "/api/v1/chat-record/agent/me/chats"


def _app():
    from app.main import app

    return app


async def _place_with_chat(**chat_fields):
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
        chat = Chat(title="place chat", place_id=place.id, **chat_fields)
        s.add(chat)
        await s.commit()
        raw = await place_tokens.issue(s, place)
    return SimpleNamespace(place=place, chat=chat, raw=raw)


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


# ── static ───────────────────────────────────────────────────────────────


def test_only_the_listed_routes_accept_a_place_token():
    assert sr.place_reachable(_app()) == set(sr.PLACE_TOKEN_ROUTES)


INSTALL = {("POST", "/api/v1/chat-record/agent/me/place/install"),
           ("GET", "/api/v1/chat-record/agent/me/place/install"),
           ("GET", "/api/v1/chat-record/agent/me/place/settings")}


def test_place_routes_stay_open_for_sealed_tokens_as_before():
    """The three harness routes; ``mc install`` (§8) takes a place token only."""
    reachable = sr.reachable(_app())
    assert set(sr.PLACE_TOKEN_ROUTES) - INSTALL <= reachable
    assert INSTALL <= set(sr.PLACE_TOKEN_ROUTES) and not INSTALL & reachable


def test_sabotage_a_new_route_with_the_place_dependency_is_caught():
    app = FastAPI()

    @app.get("/api/v1/agent/new")
    async def new_route(caller=Depends(require_agent_or_place())):
        return {}

    assert sr.place_reachable(app) == {("GET", "/api/v1/agent/new")} != set(sr.PLACE_TOKEN_ROUTES)


async def test_a_new_agent_route_refuses_a_place_token_by_default(client):
    """A route added tomorrow with the ordinary agent dependency."""
    one = await _place_with_chat()
    app = FastAPI()

    @app.get("/new")
    async def new_route(agent=Depends(require_agent)):
        return {"agent": str(agent.id)}

    from app.database import get_session

    async def _session():
        async with AsyncSession(test_engine, expire_on_commit=False) as s:
            yield s

    app.dependency_overrides[get_session] = _session
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        resp = await c.get("/new", headers=_bearer(one.raw))
    assert resp.status_code == 401


async def test_the_agent_resolver_never_returns_an_agent_for_a_place_token():
    one = await _place_with_chat()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert await _resolve_agent_from_token(one.raw, s) is None


# ── dynamic: every route ─────────────────────────────────────────────────


async def test_dynamic_every_route_refuses_a_place_token(client, make_board, make_agent, make_task, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    monkeypatch.setattr(settings, "allow_query_token_auth", True)
    monkeypatch.setattr(settings, "internal_bootstrap_secret", "probe-bootstrap-secret-not-a-place-token")
    seed = await _seed(make_board, make_agent, make_task)
    own = await _place_with_chat()
    fill = {**seed.fill, "chat_id": str(own.chat.id)}

    wrong, answered, called = [], set(), 0
    for r in sr.walk(_app()):
        if r.method in ("WS", "HEAD", "OPTIONS", "ANY"):
            continue
        listed = (r.method, r.path) in sr.PLACE_TOKEN_ROUTES
        review = sr.NO_TOKEN_ROUTES.get(r.path)
        path = _path_for(r.path, fill)
        for how in ("header", "query"):
            kw = {"headers": _bearer(own.raw)} if how == "header" else {"params": {"token": own.raw}}
            if r.method in ("POST", "PUT", "PATCH"):
                kw["json"] = {}
            try:
                resp = await client.request(r.method, path, **kw)
                code = resp.status_code
            except Exception as exc:  # noqa: BLE001 - a handler that needs app state the test lacks
                code = f"raised {type(exc).__name__}"
            called += 1
            ok2xx = isinstance(code, int) and 200 <= code < 300
            if listed and how == "header":
                if code in (401, 403) or not isinstance(code, int):
                    wrong.append(f"listed {r.method} {r.path}: {code}")
                answered.add((r.method, r.path, code))
            elif r.verdict != sr.NO_TOKEN:
                if code not in (401, 403, 410):
                    wrong.append(f"{r.verdict} {r.method} {r.path} via {how}: {code}")
            elif review is not None and review.kind == "own_auth":
                if ok2xx:
                    wrong.append(f"own_auth {r.method} {r.path} answered {code} via {how}")
            elif review is None and (r.method, r.path) not in sr.SEALED_ROUTE_ALLOWLIST:
                wrong.append(f"unclassified {r.method} {r.path}")

    assert called > 600
    assert not wrong, "\n".join(wrong)
    # The resume plan answered for real on the own chat.
    assert ("GET", "/api/v1/chat-record/agent/me/chats/{chat_id}/resume", 200) in answered


async def test_websockets_refuse_a_place_token(monkeypatch):
    from app import auth
    from app.config import settings

    monkeypatch.setattr(settings, "allow_query_token_auth", True)
    monkeypatch.setattr(auth, "_ws_session", lambda: AsyncSession(test_engine, expire_on_commit=False))
    own = await _place_with_chat()
    ws_paths = [r.path for r in sr.walk(_app()) if r.method == "WS"]
    assert len(ws_paths) >= 8
    for path in ws_paths:
        fake = SimpleNamespace(url=SimpleNamespace(path=_path_for(path, {})))
        assert await auth.websocket_user(fake, token=own.raw, ticket=None) is None, path
        assert await auth.websocket_user(fake, token=None, ticket=own.raw) is None, path


# ── the place check ──────────────────────────────────────────────────────


async def test_place_reaches_its_own_chat_and_no_other(client, make_agent, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    # Both places run chats of the same agent: the agent is no way across.
    agent = await make_agent(name=f"Plain-{uuid.uuid4().hex[:6]}", agent_runtime="manual")
    a = await _place_with_chat(legacy_agent_id=agent.id)
    b = await _place_with_chat(legacy_agent_id=agent.id)
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        agents_chat = Chat(title="agent chat", legacy_agent_id=agent.id)
        s.add(agents_chat)
        await s.commit()

    assert (await client.get(f"{PREFIX}/{a.chat.id}/resume", headers=_bearer(a.raw))).status_code == 200
    for other in (b.chat.id, agents_chat.id, uuid.uuid4()):
        assert (await client.get(f"{PREFIX}/{other}/resume", headers=_bearer(a.raw))).status_code == 404
        resp = await client.put(
            f"{PREFIX}/{other}/native-session", headers=_bearer(a.raw),
            json={"nativeSessionId": "11111111-2222-3333-4444-555555555555"},
        )
        assert resp.status_code == 404
        resp = await client.put(
            f"{PREFIX}/{other}/switch/{uuid.uuid4()}/result", headers=_bearer(a.raw),
            json={"status": "failed", "error": {"code": "x"}},
        )
        assert resp.status_code in (404, 422)
        assert resp.status_code != 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(Chat, b.chat.id)).native_session_id is None

    # The own chat takes the pin.
    resp = await client.put(
        f"{PREFIX}/{a.chat.id}/native-session", headers=_bearer(a.raw),
        json={"nativeSessionId": "11111111-2222-3333-4444-555555555555"},
    )
    assert resp.status_code == 200, resp.text


async def test_switch_result_of_another_place_is_404_before_the_body(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    a = await _place_with_chat()
    b = await _place_with_chat()
    resp = await client.put(
        f"{PREFIX}/{b.chat.id}/switch/{uuid.uuid4()}/result", headers=_bearer(a.raw),
        json={"status": "failed", "error": {"code": "restart_failed", "message": "x"}},
    )
    assert resp.status_code == 404, resp.text


async def test_a_place_reports_the_switch_of_its_own_chat_and_no_other(client, monkeypatch):
    from app.config import settings
    from app.models.chat_record import ChatEvent, ChatSession
    from app.services.chat_switch import SWITCH_KIND

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    mine, other = await _place_with_chat(), await _place_with_chat()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        part = ChatSession(chat_id=mine.chat.id, ordinal=1, harness="omp", native_session_id="one")
        s.add(part)
        await s.commit()
        event = ChatEvent(chat_id=mine.chat.id, session_id=part.id, seq=1, rev=1, source_key="switch:1",
                          kind=SWITCH_KIND, payload={"path": "restart", "status": "pending"})
        s.add(event)
        await s.commit()
    url = f"{PREFIX}/{mine.chat.id}/switch/{event.id}/result"
    body = {"status": "failed", "error": {"code": "process_start_failed"}}
    assert (await client.put(url, headers=_bearer(other.raw), json=body)).status_code == 404
    resp = await client.put(url, headers=_bearer(mine.raw), json=body)
    assert resp.status_code == 200, resp.text
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        assert (await s.get(ChatEvent, event.id)).payload["status"] == "failed"


async def test_an_agent_token_reaches_no_chat_with_a_place(client, make_agent, monkeypatch):
    """ADR-121 P6: a chat with a place of its own is the place's, not its
    agent's. The agent row is only where its harness and runtime default
    came from; only the place's own token reaches it."""
    from app.auth import generate_agent_token
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    raw, token_hash = generate_agent_token()
    agent = await make_agent(
        name=f"Harness-{uuid.uuid4().hex[:6]}", agent_runtime="manual",
        agent_token_hash=token_hash, scopes=[Scope.CHAT_SESSION.value],
    )
    mine = await _place_with_chat(legacy_agent_id=agent.id)
    foreign = await _place_with_chat()
    assert (await client.get(f"{PREFIX}/{mine.chat.id}/resume", headers=_bearer(raw))).status_code == 404
    assert (await client.get(f"{PREFIX}/{foreign.chat.id}/resume", headers=_bearer(raw))).status_code == 404
    assert (await client.get(f"{PREFIX}/{mine.chat.id}/resume", headers=_bearer(mine.raw))).status_code == 200


async def test_wrong_forged_withdrawn_and_rotated_tokens_are_refused(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    a = await _place_with_chat()
    b = await _place_with_chat()
    url = f"{PREFIX}/{b.chat.id}/resume"
    # A's secret under B's id; a made-up secret; the bare prefix.
    forged = f"{place_tokens.PREFIX}{b.place.id.hex}_{a.raw[len(place_tokens.PREFIX) + 33:]}"
    made_up = f"{place_tokens.PREFIX}{b.place.id.hex}_{'A' * 43}"
    for raw in (forged, made_up, place_tokens.PREFIX):
        assert (await client.get(url, headers=_bearer(raw))).status_code == 401, raw

    # Rotated: the old token is dead, the new one works.
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        new = await place_tokens.issue(s, await s.get(ChatPlace, b.place.id))
    assert (await client.get(url, headers=_bearer(b.raw))).status_code == 401
    assert (await client.get(url, headers=_bearer(new))).status_code == 200

    # Withdrawn with the place.
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await place_tokens.remove(s, await s.get(ChatPlace, b.place.id))
        assert await place_tokens._secret(s, b.place.id) is None
    assert (await client.get(url, headers=_bearer(new))).status_code == 401


async def test_place_row_gone_refuses_even_with_the_vault_row_left(client, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    a = await _place_with_chat()
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        await s.delete(await s.get(ChatPlace, a.place.id))
        await s.commit()
        assert await place_tokens._secret(s, a.place.id) is not None
    assert (await client.get(f"{PREFIX}/{a.chat.id}/resume", headers=_bearer(a.raw))).status_code == 401


async def test_archived_chat_stays_deleted_chat_is_gone(client, monkeypatch):
    """As for an agent token today (``_own_chat``): archived chats still
    answer, a deleted chat is 404."""
    from app.config import settings
    from app.utils import utcnow

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    a = await _place_with_chat(archived_at=utcnow())
    url = f"{PREFIX}/{a.chat.id}/resume"
    assert (await client.get(url, headers=_bearer(a.raw))).status_code == 200
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await s.get(Chat, a.chat.id)
        chat.deleted_at = utcnow()
        s.add(chat)
        await s.commit()
    assert (await client.get(url, headers=_bearer(a.raw))).status_code == 404
