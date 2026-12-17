"""ADR-110 §5 — the route probe for sealed tokens (a merge gate).

Static (decisive): walk every HTTP and WebSocket route of the app with its
dependency tree; the set a sealed token reaches must EQUAL the checked-in
allowlist (``app/sealed_routes.py``). A reachable route that is not listed,
a listed route that is not reachable, a write route without a reason, a
route without a known credential check that nobody reviewed — red.

Dynamic: call every route with a real sealed token (header, then the
``?token=`` query parameter) against seeded rows. A closed route must answer
401/403 — a 404 is not taken as "closed". An allowlisted route must not
answer 401/403. And once without any credential through the guard profile's
MC routes: only ``/health`` answers.

Sabotage: each case below turns the probe's own check red.
"""
from __future__ import annotations

import inspect
import uuid
from types import SimpleNamespace

import pytest
from fastapi import Depends, FastAPI
from sqlmodel.ext.asyncio.session import AsyncSession

from app import sealed_routes as sr
from app.auth import generate_agent_token, require_agent
from app.scopes import (
    SEALED_ALLOWED,
    Scope,
    require_any_scope,
    require_scope,
    require_unsealed,
)
from tests.conftest import test_engine

# The write routes ADR-110 §5 opens to a sealed token in PR 1 (1–3). PR 3
# adds the approvals route, ADR-113 K1s the cards route — each in its own PR.
PR1_WRITE_ROUTES = {
    ("POST", "/api/v1/agent/me/heartbeat"),
    ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session"),
    ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result"),
}
# ADR-110 §8 (PR 3b): write route 4, registered request kinds only.
ROUTE_4 = ("POST", "/api/v1/agent/boards/{board_id}/approvals")
WRITE_ROUTES = PR1_WRITE_ROUTES | {ROUTE_4}


def _app():
    from app.main import app

    return app


def probe_problems(app, allowlist: dict[tuple[str, str], str]) -> list[str]:
    """Everything that keeps ``app`` and ``allowlist`` from agreeing."""
    problems: list[str] = []
    walked = sr.walk(app)
    reached = {
        (r.method, r.path)
        for r in walked
        if r.verdict == sr.OPEN or (r.verdict == sr.NO_TOKEN and (r.method, r.path) in allowlist)
    }
    for key in sorted(reached - set(allowlist)):
        problems.append(f"reachable but not listed: {key[0]} {key[1]}")
    for key in sorted(set(allowlist) - reached):
        problems.append(f"listed but not reachable: {key[0]} {key[1]}")
    for r in walked:
        if r.verdict == sr.NO_TOKEN and r.path not in sr.NO_TOKEN_ROUTES and (r.method, r.path) not in allowlist:
            problems.append(f"unreviewed (no known credential check): {r.method} {r.path}")
    for key, reason in allowlist.items():
        if not (reason or "").strip():
            problems.append(f"listed without a reason: {key[0]} {key[1]}")
        if key[0] != "GET" and not (reason or "").startswith("write "):
            problems.append(f"write route without a numbered write reason: {key[0]} {key[1]}")
    return problems


# ── static ────────────────────────────────────────────────────────────


def test_reachable_set_equals_the_allowlist():
    problems = probe_problems(_app(), sr.SEALED_ROUTE_ALLOWLIST)
    assert not problems, "\n".join(problems)


def test_the_walker_sees_every_route():
    """The walk covers every route object of the app (no silent skip)."""
    app = _app()
    walked_paths = {r.path for r in sr.walk(app)}
    assert walked_paths == {route.path for route in app.routes}
    assert len(walked_paths) > 400


def test_write_routes_are_exactly_the_four():
    assert set(sr.write_routes()) == WRITE_ROUTES
    for key in WRITE_ROUTES:
        assert sr.SEALED_ROUTE_ALLOWLIST[key].startswith("write ")


def test_cards_resolve_is_not_reachable_and_route_4_is_the_only_approval_route():
    reached = sr.reachable(_app())
    # Route 4 opens for requests:create (PR 3b); no other approval route does.
    assert ROUTE_4 in reached
    assert {k for k in reached if k[1].endswith("/approvals")} == {ROUTE_4}
    assert not any(path.startswith("/api/v1/cards") for _m, path in reached)


def test_every_reviewed_no_token_route_exists_and_still_has_no_token_check():
    walked: dict[str, set[str]] = {}
    for r in sr.walk(_app()):
        walked.setdefault(r.path, set()).add(r.verdict)
    for path in sr.NO_TOKEN_ROUTES:
        assert path in walked, f"reviewed route is gone, drop its line: {path}"
        # (a path can hold a reviewed method next to a checked one, e.g. the
        # gone POST /checkpoint beside the closed GET)
        assert sr.NO_TOKEN in walked[path], f"reviewed route now has a credential dependency: {path}"


def test_own_auth_handlers_call_their_check():
    """Dropping the in-handler check of a reviewed route turns this red."""
    seen = set()
    for r in sr.walk(_app()):
        review = sr.NO_TOKEN_ROUTES.get(r.path)
        if r.verdict != sr.NO_TOKEN or review is None:
            continue
        assert review.kind in ("public", "own_auth"), r.path
        if review.kind == "own_auth":
            assert review.check, f"own_auth route without a named check: {r.path}"
        if review.check:
            src = inspect.getsource(r.endpoint)
            assert review.check in src, f"{r.method} {r.path}: handler no longer calls {review.check}"
            seen.add(r.path)
    assert {p for p, v in sr.NO_TOKEN_ROUTES.items() if v.check} <= seen
    # The two proxy terminals check inside the shared proxy.
    from app.routers.cli_terminal import _proxy_terminal_websocket

    assert "authorize_websocket" in inspect.getsource(_proxy_terminal_websocket)


def test_profile_mc_routes_are_inside_the_allowlist():
    """ADR-114 §5: the guard profile is a subset of the allowlist (also held
    by test_egress_proxy_profile.py, which imports the list)."""
    from app.egress_proxy.profile import load_profile

    def norm(p):
        return "/".join("{}" if s.startswith("{") else s for s in p.split("/"))

    allowed = {(m, norm(p)) for m, p in sr.SEALED_ROUTE_ALLOWLIST}
    for rule in load_profile("sealed.reader").upstreams["mc"].rules:
        assert (rule.method, norm(rule.path)) in allowed, rule.rule_id


# ── sabotage: every case must turn the probe red ───────────────────────


def _mini_app(*routes) -> FastAPI:
    app = FastAPI()
    for path, endpoint, methods, deps in routes:
        app.add_api_route(path, endpoint, methods=methods, dependencies=deps)
    return app


def test_sabotage_poll_without_require_unsealed_is_caught():
    from app.routers.agents import agent_poll as agent_poll_task

    allow = {}
    closed = _mini_app(("/api/v1/agent/me/poll", agent_poll_task, ["GET"], [Depends(require_unsealed)]))
    opened = _mini_app(("/api/v1/agent/me/poll", agent_poll_task, ["GET"], []))
    assert probe_problems(closed, allow) == []
    assert probe_problems(opened, allow) == ["reachable but not listed: GET /api/v1/agent/me/poll"]


def test_sabotage_new_tasks_read_get_unlisted_is_caught():
    async def new_route(agent=Depends(require_scope(Scope.TASKS_READ))):
        return {}

    app = _mini_app(("/api/v1/agent/new-thing", new_route, ["GET"], []))
    assert probe_problems(app, {}) == ["reachable but not listed: GET /api/v1/agent/new-thing"]


def test_sabotage_own_chat_put_back_to_chat_write_only_is_caught():
    path = "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session"

    async def narrow(chat_id: uuid.UUID, agent=Depends(require_scope(Scope.CHAT_WRITE))):
        return {}

    async def wide(chat_id: uuid.UUID, agent=Depends(require_any_scope(Scope.CHAT_WRITE, Scope.CHAT_SESSION))):
        return {}

    allow = {("PUT", path): "write 2: own chat only"}
    assert probe_problems(_mini_app((path, wide, ["PUT"], [])), allow) == []
    assert probe_problems(_mini_app((path, narrow, ["PUT"], [])), allow) == [f"listed but not reachable: PUT {path}"]


def test_sabotage_write_route_reason_removed_is_caught():
    allow = dict(sr.SEALED_ROUTE_ALLOWLIST)
    allow[("POST", "/api/v1/agent/me/heartbeat")] = ""
    problems = probe_problems(_app(), allow)
    assert "listed without a reason: POST /api/v1/agent/me/heartbeat" in problems


def test_sabotage_unknown_credential_check_is_caught():
    async def own_check():
        return {}

    app = _mini_app(("/api/v1/agent/sneaky", own_check, ["GET"], []))
    assert probe_problems(app, {}) == ["unreviewed (no known credential check): GET /api/v1/agent/sneaky"]


def test_sabotage_comms_principal_without_its_scope_marker_is_caught(monkeypatch):
    from app import comms_auth

    monkeypatch.delattr(comms_auth.require_comms_principal, "scope_options")
    reached = {k for k in sr.reachable(_app()) if "/comms/" in k[1]}
    assert reached, "a comms route would open without the marker"


def test_scope_gate_reads_sealed_allowed():
    assert sr.verdict_for([require_agent, require_scope(Scope.TASKS_READ)]) == sr.OPEN
    assert sr.verdict_for([require_agent, require_scope(Scope.TASKS_WRITE)]) == sr.CLOSED
    assert sr.verdict_for([require_agent, require_scope(Scope.TASKS_READ, Scope.TASKS_WRITE)]) == sr.CLOSED
    assert sr.verdict_for([require_agent, require_any_scope(Scope.TASKS_WRITE, Scope.HEARTBEAT)]) == sr.OPEN
    assert Scope.HEARTBEAT.value in SEALED_ALLOWED


# ── dynamic ───────────────────────────────────────────────────────────


async def _seed(make_board, make_agent, make_task):
    from app.models.approval import Approval
    from app.models.board import Project
    from app.models.chat_record import Chat
    from app.models.deliverable import TaskDeliverable

    board = await make_board(slug=f"probe-{uuid.uuid4().hex[:8]}")
    raw, token_hash = generate_agent_token()
    agent = await make_agent(
        name=f"Probe-{uuid.uuid4().hex[:6]}", board_id=board.id, sealed=True,
        scopes=sorted(SEALED_ALLOWED), agent_token_hash=token_hash, agent_runtime="manual",
    )
    task = await make_task(board_id=board.id, title="probe task")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        project = Project(board_id=board.id, name="probe project")
        chat = Chat(title="probe chat", legacy_agent_id=agent.id)
        approval = Approval(
            board_id=board.id, agent_id=agent.id, action_type="install_skill",
            description="probe", payload={"requester_agent_id": str(agent.id)}, status="pending",
        )
        deliverable = TaskDeliverable(task_id=task.id, agent_id=agent.id, deliverable_type="document",
                                      title="probe document", content="probe text")
        s.add_all([project, chat, approval, deliverable])
        await s.commit()
    return SimpleNamespace(
        raw=raw, agent=agent,
        fill={
            "board_id": str(board.id), "task_id": str(task.id), "agent_id": str(agent.id),
            "project_id": str(project.id), "chat_id": str(chat.id), "approval_id": str(approval.id),
            "target_agent_id": str(agent.id), "request_id": str(approval.id),
            "deliverable_id": str(deliverable.id),
        },
    )


def _path_for(route_path: str, fill: dict) -> str:
    out = []
    for seg in route_path.split("/"):
        if seg.startswith("{") and seg.endswith("}"):
            name = seg[1:-1].split(":", 1)[0]
            out.append("x" if ":path" in seg else fill.get(name, str(uuid.uuid4())))
        else:
            out.append(seg)
    return "/".join(out)


@pytest.mark.asyncio
async def test_dynamic_every_route_with_a_sealed_token(client, make_board, make_agent, make_task, monkeypatch):
    from app.config import settings

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    monkeypatch.setattr(settings, "allow_query_token_auth", True)
    monkeypatch.setattr(settings, "internal_bootstrap_secret", "probe-bootstrap-secret-not-an-agent-token")
    seed = await _seed(make_board, make_agent, make_task)

    wrong, inconclusive, called = [], [], 0
    for r in sr.walk(_app()):
        if r.method in ("WS", "HEAD", "OPTIONS", "ANY"):
            continue
        listed = (r.method, r.path) in sr.SEALED_ROUTE_ALLOWLIST
        review = sr.NO_TOKEN_ROUTES.get(r.path)
        path = _path_for(r.path, seed.fill)
        for how in ("header", "query"):
            kw = {"headers": {"Authorization": f"Bearer {seed.raw}"}} if how == "header" else {"params": {"token": seed.raw}}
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
                    wrong.append(f"allowlisted {r.method} {r.path}: {code}")
                elif code == 404:
                    inconclusive.append(f"{r.method} {r.path}")
            elif r.verdict in (sr.USER, sr.CLOSED):
                # A 404 is not "closed": the dependency must refuse first.
                # 410 = a frozen write route answered "gone" before any
                # handler ran (it serves nobody).
                if code not in (401, 403, 410):
                    wrong.append(f"{r.verdict} {r.method} {r.path} via {how}: {code}")
            elif review is not None and review.kind == "own_auth":
                if ok2xx:
                    wrong.append(f"own_auth {r.method} {r.path} answered {code} via {how}")
            elif review is None and not listed:
                wrong.append(f"unclassified {r.method} {r.path}")
            if how == "query" and not listed and r.verdict != sr.NO_TOKEN and ok2xx:
                wrong.append(f"query token opened {r.method} {r.path}")

    assert called > 600
    assert not wrong, "\n".join(wrong)
    # Real ids from seeded rows: every allowlisted route answered for real
    # except the switch result, whose event id cannot be seeded here.
    assert set(inconclusive) <= {
        "PUT /api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result",
        "GET /api/v1/agent/install-requests/{approval_id}",
    }, inconclusive


@pytest.mark.asyncio
async def test_dynamic_websockets_refuse_a_sealed_token(make_board, make_agent, make_task, monkeypatch):
    from app import auth
    from app.config import settings

    monkeypatch.setattr(settings, "allow_query_token_auth", True)
    monkeypatch.setattr(auth, "_ws_session", lambda: AsyncSession(test_engine, expire_on_commit=False))
    seed = await _seed(make_board, make_agent, make_task)
    ws_paths = [r.path for r in sr.walk(_app()) if r.method == "WS"]
    assert len(ws_paths) >= 8
    for path in ws_paths:
        fake = SimpleNamespace(url=SimpleNamespace(path=_path_for(path, seed.fill)))
        assert await auth.websocket_user(fake, token=seed.raw, ticket=None) is None, path
        assert await auth.websocket_user(fake, token=None, ticket=seed.raw) is None, path


@pytest.mark.asyncio
async def test_dynamic_without_credential_only_health_answers(client, make_board, make_agent, make_task, monkeypatch):
    """The path a sealed place has is the guard profile; without the token
    the guard attaches, only /health may answer."""
    from app.config import settings
    from app.egress_proxy.profile import load_profile

    monkeypatch.setattr(settings, "chat_record_enabled", True)
    seed = await _seed(make_board, make_agent, make_task)
    answered = []
    for rule in load_profile("sealed.reader").upstreams["mc"].rules:
        resp = await client.request(rule.method, _path_for(rule.path, seed.fill))
        if resp.status_code < 400:
            answered.append(rule.path)
    assert answered == ["/health"]
