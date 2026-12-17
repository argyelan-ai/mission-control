"""The approval registry (ADR-110 §8, PR 3) — extension point ``approval.type``.

A **registered kind** is an approval MC itself carries out after the
operator's tap in MC. Its entry says everything the core needs to know:

- ``action_type`` — the stored ``approvals.action_type``;
- ``create_route`` / ``create_scopes`` — where an agent files it and which
  scope (any one) lets it; ``install_requests`` kinds keep their own route
  with its own guards (ADR-015, ADR-111 §8);
- ``payload_model`` — the closed schema of the stored payload;
- ``required_role`` — the role the MC resolve route checks before any write
  (= the role of the kind's human twin route);
- ``ttl`` — the expiry the server sets;
- ``server_fields`` — the approval columns the server sets itself; anything
  a requester sends for them is ignored;
- ``restart`` — what a backend start does with an approved row whose run has
  no result (``RESTART_NONE``: the kind runs inline inside the resolve
  request, there is nothing to resume);
- ``execute(session, approval, actor)`` — what MC does after the tap;
- ``card(payload)`` — the card's data (kind, target, full text).

Rules that hold for **every** registered kind, enforced by the core:

- the quick link and the chat-channel button always refuse it
  (``routers/approvals.resolve_refusal``); the MC route checks
  ``required_role`` before any write;
- it counts as handled by the core at all three hand-off sites (approve,
  link resolve, expiry): no overlay hook ever sees it (``routers.approvals.is_core_handled``).

Everything that is **not** registered is a legacy type: the set is frozen
(``LEGACY_ACTION_TYPES``) and a ratchet test stops it growing — a new kind is
a registry entry.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Awaitable, Callable

from pydantic import BaseModel

from app.auth import Role

# Where an agent files a kind.
CREATE_ROUTE_AGENT_APPROVALS = "agent_approvals"  # POST /api/v1/agent/boards/{board_id}/approvals
CREATE_ROUTE_INSTALL_REQUESTS = "install_requests"  # POST /api/v1/agent/install-requests
CREATE_ROUTES = frozenset({CREATE_ROUTE_AGENT_APPROVALS, CREATE_ROUTE_INSTALL_REQUESTS})

# What a backend start does with an approved row without a result.
RESTART_NONE = "none"  # runs inline in the resolve request: nothing to resume
RESTART_INTERRUPT = "interrupt"  # marked "interrupted — please check", never repeated
RESTART_RULES = frozenset({RESTART_NONE, RESTART_INTERRUPT})

# The approval columns a server sets for a registered kind. A requester may
# send only the payload.
SERVER_FIELDS: frozenset[str] = frozenset({
    "agent_id", "board_id", "task_id", "confidence", "expires_at", "description",
    "status", "autonomy_level", "resolved_at", "resolver_note", "failure_reason",
})

Executor = Callable[..., Awaitable[Any]]


@dataclass(frozen=True)
class RequestKind:
    action_type: str
    create_route: str
    create_scopes: frozenset[str]
    payload_model: type[BaseModel]
    required_role: Role
    ttl: timedelta
    restart: str
    execute: Executor
    card: Callable[[dict], dict]
    server_fields: frozenset[str] = field(default=SERVER_FIELDS)
    # Optional: what a rejection does besides the status (install kinds tell
    # the requester's chat). Never an outward call.
    on_rejected: Executor | None = None

    def __post_init__(self) -> None:
        if self.create_route not in CREATE_ROUTES:
            raise ValueError(f"{self.action_type}: unknown create route {self.create_route!r}")
        if self.restart not in RESTART_RULES:
            raise ValueError(f"{self.action_type}: unknown restart rule {self.restart!r}")
        if self.required_role not in (Role.OPERATOR, Role.ADMIN):
            raise ValueError(f"{self.action_type}: a registered kind is decided by an operator or an admin")
        if self.ttl <= timedelta(0):
            raise ValueError(f"{self.action_type}: ttl must be positive")
        if not SERVER_FIELDS <= self.server_fields:
            raise ValueError(f"{self.action_type}: the server sets at least {sorted(SERVER_FIELDS)}")


# ── the frozen legacy list ───────────────────────────────────────────────
#
# Approval types that existed before the registry and are not registered.
# They keep their own inline handlers, hooks and resolvers unchanged. This
# set only ever shrinks (a kind moves into the registry); a ratchet test
# (tests/test_request_kinds_registry.py) holds it equal to a pinned copy and
# finds every action_type the code creates.
LEGACY_ACTION_TYPES: frozenset[str] = frozenset({
    # handled inline in routers/approvals.py
    "blocker_decision", "promote_approval", "visual_review", "clarification_question",
    "loop_gate", "group_gate", "spawn_agent", "x_post",
    # raised by the watchdog / task core
    "dispatch_escalation", "lead_escalation", "review_escalation", "review_stuck",
    "dependency_zombie", "spawn_timeout",
    # raised by other core services
    "bench_result", "comms_continue", "credential_read", "import_persona", "adr_gate",
    # free kinds agents name on the agent route (autonomy defaults, TOOLS.md)
    "deploy", "external_post", "config_change", "browser_action", "question",
    "code_change", "mark_done", "recovery_failed", "deployment",
})


_REGISTRY: dict[str, RequestKind] = {}


def register(kind: RequestKind) -> RequestKind:
    if kind.action_type in _REGISTRY:
        raise ValueError(f"approval kind {kind.action_type!r} is registered twice")
    if kind.action_type in LEGACY_ACTION_TYPES:
        raise ValueError(
            f"{kind.action_type!r} is a legacy type: move it out of LEGACY_ACTION_TYPES "
            "in the same change that registers it"
        )
    _REGISTRY[kind.action_type] = kind
    return kind


def get(action_type: str | None) -> RequestKind | None:
    _load()
    return _REGISTRY.get(action_type or "")


def registered() -> dict[str, RequestKind]:
    _load()
    return dict(_REGISTRY)


def kinds_created_on(route: str) -> frozenset[str]:
    return frozenset(k for k, v in registered().items() if v.create_route == route)


_LOADED = False


def _load() -> None:
    """Import the entry modules once (they call ``register``)."""
    global _LOADED
    if _LOADED:
        return
    from app.services.request_kinds import install  # noqa: F401
    _LOADED = True
