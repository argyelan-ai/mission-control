"""ADR-110 §5 — the sealed route allowlist and the route walker.

**The allowlist is the truth** for what a sealed place's token can reach:
every entry is a GET without an outward side effect, or a named write route
with its reason. The egress guard profile (ADR-114, ``sealed.reader``) is
what a sealed *container* can reach; it must be a subset of this list
(``tests/test_egress_proxy_profile.py`` imports it).

**The walker** (``walk``) computes the reachable set from the app itself:
it walks every HTTP and WebSocket route with its dependency tree and decides
from markers on the dependencies (``refuses_agent_tokens``,
``accepts_agent_tokens``, ``closes_sealed``, ``scope_options`` — set in
``auth.py``, ``scopes.py``, ``comms_auth.py``) whether a sealed token gets
through. ``tests/test_sealed_route_probe.py`` holds the result equal to
this list — a merge gate: a new agent route is closed (``require_unsealed``)
or gets a line here, with a reason, in the PR that adds it.

The rule for every later agent write route (ADR-110 §5): it states its
scope, how it treats a sealed token (``require_unsealed``, or a line here
with a reason) and which emit points its text passes.

Routes without any credential dependency authenticate inside the handler
or are public; each is reviewed in ``NO_TOKEN_ROUTES`` with the check its
handler must call (the probe reads the handler source for it). A route the
walker cannot place is "unreviewed" and turns the probe red.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable

from app.scopes import SEALED_ALLOWED

# ── the allowlist ────────────────────────────────────────────────────────

# (method, path) → why a sealed token may reach it. Write routes (anything
# but GET) need a reason that says why they are safe; ADR-110 §5 numbers
# them 1–5 and adds each in the PR that opens it to a sealed token.
SEALED_ROUTE_ALLOWLIST: dict[tuple[str, str], str] = {
    ("GET", "/health"): (
        "public liveness; the seal check's call through the guard (ADR-114 §8 a)"
    ),
    ("GET", "/api/v1/agent/me"): (
        "self-lookup: the place's own row, its effective scopes and sealed: true "
        "(the seal check requires it)"
    ),
    ("GET", "/api/v1/agent/boards/{board_id}/tasks"): (
        "task list of the place's own board (tasks:read, own board only), with each "
        "task's project and dates, filterable by status, project and changed-since, and "
        "by an id prefix over the whole board (S2r) and by assignee (an agent id or "
        "name of the own board, S2r2); "
        "catalog tools mc_tasks, mc_checklist, mc_get_deliverables"
    ),
    ("GET", "/api/v1/agent/boards/{board_id}/task-counts"): (
        "task counts of the place's own board, total and per status, no text "
        "(tasks:read, own board only), narrowed by the same project, since and assignee "
        "filters as the list; catalog tool mc_tasks states \"N of M\" from it"
    ),
    ("GET", "/api/v1/agent/boards/{board_id}/projects"): (
        "project list of the place's own board (project:read or tasks:read, own board "
        "only): a fixed "
        "field list without project_config, plus task counts per project; catalog tool "
        "mc_projects, and the name lookup of mc_get_project and mc_tasks (S2: models "
        "guessed project ids)"
    ),
    ("GET", "/api/v1/agent/boards/{board_id}/agents"): (
        "agents of the place's own board (tasks:read, own board only); catalog tool mc_agents"
    ),
    ("GET", "/api/v1/agent/boards/{board_id}/tasks/{task_id}/checklist"): (
        "checklist of a task on the own board (tasks:read); catalog tool mc_checklist"
    ),
    ("GET", "/api/v1/agent/boards/{board_id}/tasks/{task_id}/deliverables"): (
        "deliverable list of a task on the own board (tasks:read); catalog tool mc_get_deliverables. "
        "include_content (raw text) answers 403 for a sealed token: it reads the text route"
    ),
    ("GET", "/api/v1/agent/boards/{board_id}/tasks/{task_id}/deliverables/{deliverable_id}/text"): (
        "one deliverable's text, own board and own task only (tasks:read): masked "
        "(heads.redact.mask_text), neutralised (neutralise.seal_text), <= 4000 chars, framed "
        "{source, trust, text}; catalog tool mc_get_deliverables (S2r: a document was unreadable)"
    ),
    ("GET", "/api/v1/agent/projects/{project_id}"): (
        "one project (project:read); catalog tool mc_get_project"
    ),
    ("GET", "/api/v1/agent/boxes/status"): (
        "machine status, read only (tasks:read); catalog tool mc_box_status"
    ),
    ("GET", "/api/v1/agent/install-requests"): (
        "the place's own install requests, read only; catalog tool ext_status"
    ),
    ("GET", "/api/v1/agent/install-requests/{approval_id}"): (
        "one install request the place filed or that targets it, read only; catalog tool ext_status"
    ),
    ("GET", "/api/v1/chat-record/agent/me/chats/{chat_id}/resume"): (
        "own chat only: how the harness resumes the chat's session; data only, starts nothing"
    ),
    # The chat read routes (ADR-110 §5, PR 2): chats:read (opt-in), text
    # only, framed {source, trust, text}, masked and neutralised; the admin
    # view. The guard profile gains them with the mc-mcp tools (PR 4).
    ("GET", "/api/v1/agent/chats"): (
        "chat list (chats:read, opt-in): id, masked title, place, last activity; "
        "no text; tool mc_chats (PR 4)"
    ),
    ("GET", "/api/v1/agent/chats/search"): (
        "chat search over message text (chats:read): framed, masked, neutralised, "
        "<= 4000 chars per item, no hit inside a masked secret; tool mc_chat_search (PR 4)"
    ),
    ("GET", "/api/v1/agent/chats/{chat_id}/messages"): (
        "one chat's user/assistant message text only (chats:read): framed, masked, "
        "neutralised, <= 4000 chars per item; tool mc_chat_read (PR 4)"
    ),
    # Write route 1 (ADR-110 §5).
    ("POST", "/api/v1/agent/me/heartbeat"): (
        "write 1: status from a two-value enum (idle, working), nothing else "
        "stored from a sealed place (routers/agents.py SEALED_HEARTBEAT_STATUSES)"
    ),
    # Write route 2.
    ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session"): (
        "write 2: own chat only, chat:write or chat:session; pins the native "
        "session the harness opened; no outward side effect"
    ),
    # Write route 3.
    ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result"): (
        "write 3: own chat only, chat:write or chat:session; reports how a "
        "restart ended; no outward side effect"
    ),
    # Write route 4 (ADR-110 §8, PR 3b). The guard profile gains its line
    # with the caller in the container, mc_request (PR 7b); the body rule
    # mc.request is ready (egress_proxy/body_filters.py).
    ("POST", "/api/v1/agent/boards/{board_id}/approvals"): (
        "write 4: requests:create files a registered request kind only "
        "(services/request_kinds: chat_send, chat_new, host_wake), never a legacy "
        "type; the server sets every field except the closed payload (agent, own "
        "board, no task, no confidence, expiry, description = label + server-read "
        "target name); at most three open per place; nothing happens before the "
        "operator's tap in MC"
    ),
}


# ── what a place token reaches (ADR-121 §5) ──────────────────────────────

# The harness routes of a chat, the place's own chat only (the place check in
# routers/chat_record.py, _own_chat). A place token is refused on every other
# route: only require_agent_or_place (scopes.py) accepts it, and these are the
# routes that carry it. P5 adds `mc install` for the own place.
# tests/test_place_token_routes.py holds the app equal to this set.
PLACE_TOKEN_ROUTES: frozenset[tuple[str, str]] = frozenset({
    ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/native-session"),
    ("GET", "/api/v1/chat-record/agent/me/chats/{chat_id}/resume"),
    ("PUT", "/api/v1/chat-record/agent/me/chats/{chat_id}/switch/{event_id}/result"),
    ("POST", "/api/v1/chat-record/agent/me/place/install"),
    ("GET", "/api/v1/chat-record/agent/me/place/install"),
    # P6 step 4: what the place runs with, asked by its entrypoint at every start.
    ("GET", "/api/v1/chat-record/agent/me/place/settings"),
})


def place_reachable(app) -> set[tuple[str, str]]:
    """Every route whose dependency tree accepts a place token."""
    from fastapi.routing import APIRoute, APIWebSocketRoute

    out: set[tuple[str, str]] = set()
    for route in app.routes:
        if not isinstance(route, (APIRoute, APIWebSocketRoute)):
            continue
        if any(getattr(c, "accepts_place_tokens", False) for c in _calls(route.dependant)):
            methods = sorted(route.methods) if isinstance(route, APIRoute) else ["WS"]
            out.update((m, route.path) for m in methods)
    return out


# ── routes without an agent-token dependency, reviewed ───────────────────


@dataclass(frozen=True)
class NoTokenRoute:
    """A route whose dependency tree holds no credential check the walker
    knows. ``kind`` is ``public`` (anyone reaches it, a token adds nothing)
    or ``own_auth`` (the handler checks a credential that is never an agent
    token). ``check`` is a name the handler source must contain — the probe
    asserts it, so dropping the check turns it red."""

    kind: str
    reason: str
    check: str | None = None


# path → review (every method of the route).
NO_TOKEN_ROUTES: dict[str, NoTokenRoute] = {
    # FastAPI's own documentation routes.
    "/openapi.json": NoTokenRoute("public", "API schema"),
    "/docs": NoTokenRoute("public", "API documentation page"),
    "/docs/oauth2-redirect": NoTokenRoute("public", "API documentation helper"),
    "/redoc": NoTokenRoute("public", "API documentation page"),
    # Login.
    "/api/v1/auth/setup-required": NoTokenRoute("public", "whether a first user must be set up"),
    "/api/v1/auth/register": NoTokenRoute("public", "first-user setup; refused once a user exists"),
    "/api/v1/auth/login": NoTokenRoute("public", "email + password login; an agent token is no password"),
    # Gone routes.
    "/api/v1/agent/boards/{board_id}/tasks/{task_id}/checkpoint": NoTokenRoute(
        "public", "POST is gone: always answers 410, touches nothing", "status_code=410",
    ),
    # Own credential, never an agent token.
    "/api/v1/deliverable-view/{token}/{file_path:path}": NoTokenRoute(
        "own_auth", "signed view link minted for a logged-in user", "read_view_token",
    ),
    "/api/v1/deliverable-view": NoTokenRoute("public", "always 404 (path without a token)", "_view_not_found"),
    "/api/v1/deliverable-view/{rest:path}": NoTokenRoute(
        "public", "always 404 (path without a file part)", "_view_not_found",
    ),
    "/api/v1/approvals/{approval_id}/quick-resolve": NoTokenRoute(
        "own_auth", "single-use signed action link (ADR-110 §8: refused for registered kinds)",
        "peek_action_token",
    ),
    "/api/v1/approvals/{approval_id}/quick-resolve/confirm": NoTokenRoute(
        "own_auth", "single-use signed action link, consumed on confirm", "action_token",
    ),
    "/api/v1/internal/bootstrap": NoTokenRoute(
        "own_auth", "INTERNAL_BOOTSTRAP_SECRET (required in production), never an agent token",
        "_check_bootstrap_secret",
    ),
    "/api/v1/nodes/agent-script": NoTokenRoute("public", "the node agent's install script, no data"),
    "/api/v1/nodes/pair": NoTokenRoute("public", "trades a one-time pairing code an admin minted"),
    "/api/v1/nodes/heartbeat": NoTokenRoute(
        "own_auth", "node token (hash compared in constant time), never an agent token",
        "_authenticate_node",
    ),
    "/api/v1/bench/tests/{test_id}/kit/files/{name}": NoTokenRoute(
        "own_auth", "resource-scoped download token", "verify_download_token",
    ),
    # Browser WebSockets: a stream ticket or the login JWT, never an agent token.
    "/api/v1/plugins/shell/ws": NoTokenRoute("own_auth", "admin login via stream ticket", "authorize_websocket"),
    "/api/v1/browser-live/ws": NoTokenRoute("own_auth", "login via stream ticket", "authenticate_websocket"),
    "/api/v1/agents/{agent_id}/terminal/ws": NoTokenRoute(
        "own_auth", "admin login via stream ticket (authorize_websocket in the proxy)",
        "_proxy_terminal_websocket",
    ),
    "/api/v1/agents/{agent_id}/terminal/{task_id}/ws": NoTokenRoute(
        "own_auth", "admin login via stream ticket (authorize_websocket in the proxy)",
        "_proxy_terminal_websocket",
    ),
    "/api/v1/agents/{agent_id}/terminal": NoTokenRoute(
        "own_auth", "admin login via stream ticket", "authorize_websocket",
    ),
    "/api/v1/host-agents/{agent_id}/terminal": NoTokenRoute(
        "own_auth", "admin login via stream ticket", "authorize_websocket",
    ),
    "/api/v1/vault/stream": NoTokenRoute("own_auth", "login via stream ticket", "authenticate_websocket"),
    "/api/v1/vault/voice-highlight": NoTokenRoute("own_auth", "login via stream ticket", "authenticate_websocket"),
    "/api/v1/vault/voice-display": NoTokenRoute("own_auth", "login via stream ticket", "authenticate_websocket"),
}


# ── the walker ───────────────────────────────────────────────────────────

USER = "user"  # a dependency refuses every agent token
CLOSED = "closed"  # require_unsealed, or a scope a sealed place cannot hold
OPEN = "open"  # a sealed token gets through
NO_TOKEN = "no_token"  # no credential dependency the walker knows


@dataclass(frozen=True)
class WalkedRoute:
    method: str  # HTTP method, or "WS"
    path: str
    verdict: str
    endpoint: object | None


def _calls(dependant) -> Iterable[object]:
    for sub in dependant.dependencies:
        yield sub.call
        yield from _calls(sub)


def _scope_gate_open(options) -> bool:
    """A scope dependency lets a sealed token through when one of its
    options lies inside SEALED_ALLOWED (a sealed row may hold all of them)."""
    return any(frozenset(option) <= SEALED_ALLOWED for option in options)


def verdict_for(calls: Iterable[object]) -> str:
    calls = list(calls)
    if any(getattr(c, "refuses_agent_tokens", False) for c in calls):
        return USER
    if any(getattr(c, "closes_sealed", False) for c in calls):
        return CLOSED
    for c in calls:
        options = getattr(c, "scope_options", None)
        if options is not None and not _scope_gate_open(options):
            return CLOSED
    if any(getattr(c, "accepts_agent_tokens", False) for c in calls):
        return OPEN
    return NO_TOKEN


def walk(app) -> list[WalkedRoute]:
    """Every route of ``app`` with its verdict for a sealed agent token."""
    from fastapi.routing import APIRoute, APIWebSocketRoute

    out: list[WalkedRoute] = []
    for route in app.routes:
        if isinstance(route, (APIRoute, APIWebSocketRoute)):
            verdict = verdict_for(_calls(route.dependant))
            methods = sorted(route.methods) if isinstance(route, APIRoute) else ["WS"]
            endpoint = route.endpoint
        else:
            verdict = NO_TOKEN
            methods = sorted(getattr(route, "methods", None) or ["ANY"])
            endpoint = getattr(route, "endpoint", None)
        for method in methods:
            out.append(WalkedRoute(method, route.path, verdict, endpoint))
    return out


def reachable(app) -> set[tuple[str, str]]:
    """What a sealed token reaches: every OPEN route, plus the allowlisted
    routes that need no credential at all (``/health``)."""
    routes = walk(app)
    return {
        (r.method, r.path)
        for r in routes
        if r.verdict == OPEN or (r.verdict == NO_TOKEN and (r.method, r.path) in SEALED_ROUTE_ALLOWLIST)
    }


def unreviewed(app) -> set[tuple[str, str]]:
    """Routes without a known credential dependency that nobody reviewed."""
    return {
        (r.method, r.path)
        for r in walk(app)
        if r.verdict == NO_TOKEN
        and r.path not in NO_TOKEN_ROUTES
        and (r.method, r.path) not in SEALED_ROUTE_ALLOWLIST
    }


def write_routes() -> dict[tuple[str, str], str]:
    return {k: v for k, v in SEALED_ROUTE_ALLOWLIST.items() if k[0] != "GET"}
