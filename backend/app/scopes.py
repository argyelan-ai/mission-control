"""
Scope-based permission system for agent skills.

Each agent has a list of scopes that determine which API
endpoints it may use and which sections are generated in
its TOOLS.md.
"""
from enum import StrEnum

from fastapi import Depends, HTTPException, Security, status
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import _authenticate_agent, bearer_scheme, require_agent, require_user_or_agent
from app.database import get_session


class Scope(StrEnum):
    TASKS_READ = "tasks:read"
    TASKS_WRITE = "tasks:write"
    TASKS_CREATE = "tasks:create"
    TASKS_MANAGE = "tasks:manage"
    KNOWLEDGE_READ = "knowledge:read"
    KNOWLEDGE_WRITE = "knowledge:write"
    MEMORY_READ = "memory:read"
    MEMORY_WRITE = "memory:write"
    APPROVALS_CREATE = "approvals:create"
    CHAT_WRITE = "chat:write"
    AGENTS_MANAGE = "agents:manage"
    CONTENT_SUBMIT = "content:submit"
    HEARTBEAT = "heartbeat"
    DEPLOY_EXECUTE = "deploy:execute"
    PROJECT_READ = "project:read"
    PROJECT_WRITE = "project:write"
    TASKS_HELP = "tasks:help"
    CREDENTIALS_READ = "credentials:read"
    VAULT_READ = "vault:read"
    VAULT_WRITE = "vault:write"
    # Phase C vault-as-brain: lets the Voice-Agent push a vault file (PDF,
    # screenshot, document wrapper) to the operator's Telegram via the existing
    # telegram_reports.send_document() pipeline. Granted to LEAD + a future
    # voice template; kept narrow because it can shovel any file from the
    # vault onto the operator's phone.
    TELEGRAM_SEND = "telegram:send"
    # ADR-100: talk across harnesses — see who is reachable, send to a named
    # session. Nothing else: a message carries no rights (§6). Opt-in per
    # agent: it counts only when listed explicitly in agents.scopes (the
    # empty-list "all scopes" fallback does not grant it) and no migration
    # grants it — a message is a new way in for prompt injection, so the
    # operator decides per agent. Terminal sessions get it through a guest
    # card, never as a row in `agents`.
    COMMS_TALK = "comms:talk"
    # ADR-110 §4 (right hand): read the chat list, chat text and chat search
    # through the agent read routes (PR 2). Opt-in, see OPT_IN_SCOPES.
    CHATS_READ = "chats:read"
    # ADR-110 §4/§8: file a request of a registered kind (PR 3); never a
    # legacy approval type. Opt-in, see OPT_IN_SCOPES.
    REQUESTS_CREATE = "requests:create"
    # ADR-110 §4: lead your own chats — the own-chat plumbing a harness daemon
    # needs (pin the native session, report a switch result). The narrow half
    # of chat:write, which also opens outward routes (chat channels).
    CHAT_SESSION = "chat:session"
    # ADR-110 §4 / E4: the agent web search (GET /api/v1/search). Every
    # explicit scope list got it by migration 0232; a sealed place never holds it.
    WEB_SEARCH = "web:search"


class AgentRole(StrEnum):
    LEAD = "lead"
    DEVELOPER = "developer"
    REVIEWER = "reviewer"
    TESTER = "tester"
    PLANNER = "planner"
    RESEARCHER = "researcher"
    DEPLOYER = "deployer"
    WRITER = "writer"
    ORCHESTRATOR = "orchestrator"
    RELAY = "relay"        # legacy relay agent — OpenClaw Gateway / Telegram (retired, ADR-039)


_AGENT_ROLE_BY_VALUE: dict[str, AgentRole] = {r.value: r for r in AgentRole}


def normalize_agent_role(role: str | None) -> AgentRole | None:
    """Resolve a possibly-freetext `Agent.role` column value to its canonical enum member.

    `Agent.role` is only validated at construction time (the model's
    `validate_role` field_validator); rows written via `setattr` (e.g. the
    generic PATCH /agents/{id} field-merge loop) or via endpoints that never
    added the validator (e.g. `AgentCreate` in routers/agents.py) bypass it,
    so the column can hold arbitrary text (Vorfall 94fda9f9, W1 follow-up
    from PR #514). Consumers that need a strict role comparison (e.g.
    frontend review routing) must go through this instead of the raw
    column — case/whitespace variants resolve to the canonical value,
    anything else resolves to None so callers fail safe (treat as
    "not this role") rather than silently matching the wrong thing.
    """
    if role is None:
        return None
    return _AGENT_ROLE_BY_VALUE.get(role.strip().lower())


# Role groups for dispatch logic
# RELAY intentionally absent: gateway/relay runtime never receives dispatched tasks
# and has no session to watch — watchdog skips it on both sides.
WORKER_ROLES: frozenset[AgentRole] = frozenset({AgentRole.DEVELOPER, AgentRole.DEPLOYER})
NON_WORKER_ROLES: frozenset[AgentRole] = frozenset({
    AgentRole.PLANNER, AgentRole.RESEARCHER, AgentRole.WRITER, AgentRole.ORCHESTRATOR,
})


ALL_SCOPES: list[str] = [s.value for s in Scope]

# ADR-110 §4: the single place that says which scopes count only when listed
# explicitly in an agent's scope list. The empty-list fallback ("all scopes",
# backward compat) and the role defaults never contain them, and no migration
# grants them. comms:talk (ADR-100) reads the same set.
OPT_IN_SCOPES: frozenset[str] = frozenset({
    Scope.COMMS_TALK.value,
    Scope.CHATS_READ.value,
    Scope.REQUESTS_CREATE.value,
})

# What "all scopes" means wherever no explicit list is given: the empty-list
# fallback, the lead/orchestrator role defaults, the unknown-template default.
DEFAULT_ALL_SCOPES: list[str] = [s for s in ALL_SCOPES if s not in OPT_IN_SCOPES]

# ADR-110 §4: the only scopes a sealed place may hold. Its stored list must be
# non-empty (empty would mean "all") and a subset of this set.
SEALED_ALLOWED: frozenset[str] = frozenset({
    Scope.TASKS_READ.value,
    Scope.PROJECT_READ.value,
    Scope.CHATS_READ.value,
    Scope.CHAT_SESSION.value,
    Scope.REQUESTS_CREATE.value,
    Scope.HEARTBEAT.value,
})

# Default scopes per role (AgentRole key)
DEFAULT_SCOPES: dict[AgentRole, list[str]] = {
    AgentRole.LEAD: DEFAULT_ALL_SCOPES,  # includes CREDENTIALS_READ; never an opt-in scope
    AgentRole.DEVELOPER: [
        Scope.TASKS_READ,
        Scope.TASKS_WRITE,
        Scope.KNOWLEDGE_READ,
        Scope.KNOWLEDGE_WRITE,
        Scope.MEMORY_READ,
        Scope.MEMORY_WRITE,
        Scope.APPROVALS_CREATE,
        Scope.CHAT_WRITE,
        Scope.HEARTBEAT,
        Scope.WEB_SEARCH,  # was scope-free before ADR-110
        Scope.PROJECT_READ,
        Scope.PROJECT_WRITE,
        Scope.TASKS_HELP,
        Scope.CREDENTIALS_READ,
        Scope.VAULT_READ,
        Scope.VAULT_WRITE,
    ],
    AgentRole.REVIEWER: [
        Scope.TASKS_READ,
        Scope.TASKS_WRITE,
        Scope.KNOWLEDGE_READ,
        Scope.KNOWLEDGE_WRITE,
        Scope.MEMORY_READ,
        Scope.APPROVALS_CREATE,
        Scope.CHAT_WRITE,
        Scope.HEARTBEAT,
        Scope.WEB_SEARCH,  # was scope-free before ADR-110
        Scope.TASKS_HELP,
        Scope.VAULT_READ,
    ],
    AgentRole.PLANNER: [
        Scope.TASKS_READ,
        Scope.KNOWLEDGE_READ,
        Scope.KNOWLEDGE_WRITE,
        Scope.MEMORY_WRITE,
        Scope.APPROVALS_CREATE,
        Scope.CHAT_WRITE,
        Scope.HEARTBEAT,
        Scope.WEB_SEARCH,  # was scope-free before ADR-110
        Scope.PROJECT_READ,
        Scope.PROJECT_WRITE,
        Scope.TASKS_HELP,
        Scope.VAULT_READ,
        Scope.VAULT_WRITE,
    ],
    AgentRole.RESEARCHER: [
        Scope.TASKS_READ,
        Scope.TASKS_WRITE,
        Scope.KNOWLEDGE_READ,
        Scope.KNOWLEDGE_WRITE,
        # MEMORY_READ + MEMORY_WRITE: the researcher writes lessons (reflection
        # flow) AND must be able to retrieve its own earlier lessons again
        # (`mc memory search`). Before 2026-04-23 the researcher only had WRITE —
        # `mc memory search` failed with 403, the lesson loop was broken.
        Scope.MEMORY_READ,
        Scope.MEMORY_WRITE,
        Scope.CHAT_WRITE,
        Scope.CONTENT_SUBMIT,
        Scope.HEARTBEAT,
        Scope.WEB_SEARCH,  # was scope-free before ADR-110
        Scope.PROJECT_READ,
        Scope.PROJECT_WRITE,
        Scope.TASKS_HELP,
        Scope.VAULT_READ,
        Scope.VAULT_WRITE,
    ],
    AgentRole.WRITER: [
        Scope.TASKS_READ,
        Scope.TASKS_WRITE,
        Scope.KNOWLEDGE_READ,
        Scope.MEMORY_READ,
        Scope.CHAT_WRITE,
        Scope.CONTENT_SUBMIT,
        Scope.HEARTBEAT,
        Scope.WEB_SEARCH,  # was scope-free before ADR-110
        Scope.TASKS_HELP,
        Scope.VAULT_READ,
        Scope.VAULT_WRITE,
    ],
    AgentRole.TESTER: [
        Scope.TASKS_READ,
        Scope.TASKS_WRITE,
        Scope.KNOWLEDGE_READ,
        Scope.KNOWLEDGE_WRITE,
        Scope.MEMORY_WRITE,
        Scope.CHAT_WRITE,
        Scope.HEARTBEAT,
        Scope.WEB_SEARCH,  # was scope-free before ADR-110
        Scope.TASKS_HELP,
        Scope.CREDENTIALS_READ,
    ],
    AgentRole.DEPLOYER: [
        Scope.TASKS_READ,
        Scope.TASKS_WRITE,
        Scope.KNOWLEDGE_READ,
        Scope.KNOWLEDGE_WRITE,
        Scope.MEMORY_WRITE,
        Scope.CHAT_WRITE,
        Scope.HEARTBEAT,
        Scope.WEB_SEARCH,  # was scope-free before ADR-110
        Scope.DEPLOY_EXECUTE,
        Scope.TASKS_HELP,
        Scope.CREDENTIALS_READ,
        Scope.VAULT_READ,
        Scope.VAULT_WRITE,
    ],
    AgentRole.ORCHESTRATOR: DEFAULT_ALL_SCOPES,
    AgentRole.RELAY: DEFAULT_ALL_SCOPES,  # Gateway/relay runtime — full access like lead
}


def get_default_scopes(template_name: str | AgentRole) -> list[str]:
    """Look up default scopes for a role or template name. Fallback:
    DEFAULT_ALL_SCOPES (never an opt-in scope)."""
    if isinstance(template_name, AgentRole):
        return list(DEFAULT_SCOPES.get(template_name, DEFAULT_ALL_SCOPES))
    # Legacy: string-based lookup
    try:
        role = AgentRole(template_name.lower())
        return list(DEFAULT_SCOPES.get(role, DEFAULT_ALL_SCOPES))
    except ValueError:
        return list(DEFAULT_ALL_SCOPES)


def get_agent_effective_scopes(agent) -> list[str]:
    """Effective scopes of an agent.

    - An explicit list counts as written.
    - An empty list means "all scopes" (backward compat) — minus the opt-in
      scopes (ADR-110 §4), which count only when listed explicitly.
    - A sealed place (ADR-110 §4) holds at most ``SEALED_ALLOWED``; an empty
      list on a sealed row (the validators refuse it) grants nothing.
    """
    stored = list(agent.scopes or [])
    if getattr(agent, "sealed", False) is True:
        return [s for s in stored if s in SEALED_ALLOWED]
    if stored:
        return stored
    return list(DEFAULT_ALL_SCOPES)


def require_scope(*scopes: Scope):
    """
    FastAPI dependency factory — checks whether the agent has the required scopes.
    Returns 403 if a scope is missing.

    Usage:
        @router.post("/tasks")
        async def create_task(agent=Depends(require_scope(Scope.TASKS_CREATE))):
            ...
    """
    async def _check(agent=Depends(require_agent)):
        effective = get_agent_effective_scopes(agent)
        missing = [s.value for s in scopes if s.value not in effective]
        if missing:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing scopes: {', '.join(missing)}",
            )
        return agent
    # Read by the sealed route probe (app/sealed_routes.py): the route opens
    # for a caller that holds every scope of at least one option.
    _check.scope_options = (frozenset(s.value for s in scopes),)
    return _check


def require_any_scope(*scopes: Scope):
    """Like :func:`require_scope`, but one of the scopes is enough.

    ADR-110 §4: the two own-chat routes accept ``chat:write`` or the narrow
    ``chat:session``."""
    async def _check(agent=Depends(require_agent)):
        _check_any_scope(agent, scopes)
        return agent
    _check.scope_options = tuple(frozenset({s.value}) for s in scopes)
    return _check


def _check_any_scope(agent, scopes: tuple[Scope, ...]) -> None:
    effective = get_agent_effective_scopes(agent)
    if not any(s.value in effective for s in scopes):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Missing scopes: one of {', '.join(s.value for s in scopes)}",
        )


def require_agent_or_place(*scopes: Scope):
    """ADR-121 §5: the harness routes of a chat take an agent token (with
    one of ``scopes``, if any are named — the same check as
    :func:`require_any_scope`) or a place token, answered with its
    ``ChatPlace`` row. The route's place check (``chat_record._own_chat``)
    keeps a place to its own chat.

    The only dependency that accepts a place token. Every other agent
    dependency resolves through ``auth._resolve_agent_from_token``, which
    refuses one; the routes carrying this one are exactly
    ``sealed_routes.PLACE_TOKEN_ROUTES``."""
    from app.services import place_tokens

    async def _check(
        credentials=Security(bearer_scheme),
        session: AsyncSession = Depends(get_session),
    ):
        raw = credentials.credentials if credentials else None
        if place_tokens.is_place_token(raw):
            place = await place_tokens.resolve(session, raw)
            if place is None:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid place token")
            return place
        agent = await _authenticate_agent(session, credentials)
        if scopes:
            _check_any_scope(agent, scopes)
        return agent
    _check.accepts_agent_tokens = True
    _check.accepts_place_tokens = True
    if scopes:
        _check.scope_options = tuple(frozenset({s.value}) for s in scopes)
    return _check


def require_place():
    """ADR-121 §8: a place token only, answered with its ``ChatPlace`` row;
    every agent token gets 403 (``mc install`` is a place's own: there is
    nothing an agent could install through it). Counted with
    :func:`require_agent_or_place` in ``sealed_routes.PLACE_TOKEN_ROUTES``."""
    from app.services import place_tokens

    async def _check(
        credentials=Security(bearer_scheme),
        session: AsyncSession = Depends(get_session),
    ):
        raw = credentials.credentials if credentials else None
        if not place_tokens.is_place_token(raw):
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only a chat's place may call this")
        place = await place_tokens.resolve(session, raw)
        if place is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid place token")
        return place
    _check.accepts_place_tokens = True
    _check.refuses_agent_tokens = True
    return _check


def require_scope_if_agent(scope: Scope):
    """Login users pass; an agent token needs ``scope``.

    For routes a user and an agent share (``require_user_or_agent``) — the
    web search (ADR-110 §4, ``web:search``)."""
    async def _check(actor=Depends(require_user_or_agent)):
        if actor.get("type") == "agent" and scope.value not in get_agent_effective_scopes(actor["agent"]):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Missing scopes: {scope.value}",
            )
        return actor
    _check.scope_options = (frozenset({scope.value}),)
    return _check


SEALED_REFUSED_DETAIL = "A sealed place cannot use this route (ADR-110)"


async def require_unsealed(agent=Depends(require_agent)):
    """ADR-110 §4: an agent that is not sealed — a sealed token gets 403.

    Closes the task loop (poll, recovery, next task, inbox and its ack, the
    second heartbeat route) and every other agent route outside the sealed
    route allowlist (app/sealed_routes.py)."""
    if getattr(agent, "sealed", False) is not False:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SEALED_REFUSED_DETAIL)
    return agent


async def require_user_or_unsealed_agent(actor=Depends(require_user_or_agent)):
    """``require_unsealed`` for routes a login user and an agent share."""
    if actor.get("type") == "agent" and getattr(actor["agent"], "sealed", False) is not False:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=SEALED_REFUSED_DETAIL)
    return actor


def require_agent_on_board(agent, board_id) -> None:
    """403 unless the calling agent belongs to the board named in the URL.

    Every agent-scoped route with ``{board_id}`` in its path calls this
    before touching board data; checking only that a task belongs to the
    URL's board is not enough, because the caller chooses the URL. An agent
    without a board (``board_id`` NULL) belongs to no board and is refused.
    """
    if agent.board_id is None or agent.board_id != board_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Agent not assigned to this board",
        )


# Markers for the sealed route probe (ADR-110 §5, app/sealed_routes.py).
require_unsealed.closes_sealed = True  # type: ignore[attr-defined]
require_user_or_unsealed_agent.closes_sealed = True  # type: ignore[attr-defined]
