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
TargetName = Callable[..., Awaitable[str]]

#: ADR-110 §8: at most this many open requests per place.
MAX_PENDING_PER_PLACE = 3


class RequestFailed(Exception):
    """An execution failed for a named reason. ``code`` is a fixed word the
    card shows; it never carries free text."""

    def __init__(self, code: str, *, proof: dict | None = None) -> None:
        super().__init__(code)
        self.code = code
        # Ids only (what was made before the failure), never free text.
        self.proof = proof or {}


class UnknownTarget(ValueError):
    """The payload names an id the server cannot read a target name from."""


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
    # Kinds filed on the agent route: the card's description is
    # ``f"{label} {target name}"``, the name read by the server from the
    # payload's id (``target_name(session, payload)``).
    label: str = ""
    target_name: TargetName | None = None
    # The card's catalog code (``serverText.<code>``, params place + target).
    i18n_code: str = ""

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
        if self.create_route == CREATE_ROUTE_AGENT_APPROVALS:
            # ADR-110 §8: a request filed on the agent route runs in the
            # background after the tap, is never repeated after a restart and
            # names its target from the server's own rows.
            if not self.create_scopes:
                raise ValueError(f"{self.action_type}: an agent-route kind names its create scopes")
            if self.restart != RESTART_INTERRUPT:
                raise ValueError(f"{self.action_type}: an agent-route kind is interrupted on restart")
            if not self.label or self.target_name is None or not self.i18n_code:
                raise ValueError(f"{self.action_type}: an agent-route kind has a label, a target reader "
                                 "and a catalog code")
            if self.payload_model.model_config.get("extra") != "forbid":
                raise ValueError(f"{self.action_type}: an agent-route payload is a closed schema")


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
    from app.services.request_kinds import install, right_hand  # noqa: F401
    _LOADED = True


# ── the agent-route requests (ADR-110 §8, PR 3b) ─────────────────────────
#
# Create → one gate → atomic pending → approved → one tracked background
# run → result and error into the row. Events carry only server text: the
# kind's label, a server-read target name and the requesting place's name —
# never payload text, never a failure reason.

STATE_DONE = "done"
STATE_FAILED = "failed"
STATE_INTERRUPTED = "interrupted"
FAILED_INTERNAL = "internal_error"


class RequestRefused(Exception):
    """A request the route refuses: ``status`` is the HTTP code."""

    def __init__(self, status: int, detail) -> None:
        super().__init__(str(detail))
        self.status = status
        self.detail = detail


def _agent_route_kind(action_type: str | None) -> RequestKind | None:
    kind = get(action_type)
    return kind if kind is not None and kind.create_route == CREATE_ROUTE_AGENT_APPROVALS else None


def stored_payload(approval) -> dict:
    """The agent's payload fields of a stored request, without the server's
    own ``i18n`` key."""
    return {k: v for k, v in (approval.payload or {}).items() if k != "i18n"}


def is_agent_request(action_type: str | None) -> bool:
    return _agent_route_kind(action_type) is not None


async def file_request(session, agent, kind: RequestKind, raw_payload: Any):
    """Store one request of ``kind`` for ``agent`` (the place). The server
    sets every field but the payload; autonomy is skipped (never
    auto-approved, no cache entry lowers it)."""
    from pydantic import ValidationError
    from sqlalchemy import func
    from sqlmodel import select

    from app.models.approval import Approval
    from app.services.activity import emit_event, i18n_payload
    from app.utils import utcnow

    try:
        payload = kind.payload_model.model_validate(raw_payload if raw_payload is not None else {})
    except ValidationError as exc:
        # Field names and messages only — never the input that failed.
        raise RequestRefused(422, [
            {"loc": list(e.get("loc", ())), "msg": e.get("msg", "invalid")} for e in exc.errors()
        ]) from None
    try:
        target = await kind.target_name(session, payload)
    except UnknownTarget as exc:
        raise RequestRefused(422, str(exc)) from None
    # Serialise filings of one place (Postgres row lock; SQLite has one
    # writer anyway) so parallel POSTs cannot all pass the count.
    from app.models.agent import Agent

    await session.exec(select(Agent.id).where(Agent.id == agent.id).with_for_update())
    open_count = (await session.exec(
        select(func.count()).select_from(Approval).where(
            Approval.agent_id == agent.id,
            Approval.status == "pending",
            Approval.action_type.in_(sorted(kinds_created_on(CREATE_ROUTE_AGENT_APPROVALS))),  # type: ignore[attr-defined]
        )
    )).one()
    if open_count >= MAX_PENDING_PER_PLACE:
        raise RequestRefused(
            409, f"At most {MAX_PENDING_PER_PLACE} open requests per place; wait for a decision.",
        )
    stored = payload.model_dump(mode="json")
    # The server's own key next to the agent's fields (never from the body:
    # the closed model refused any "i18n" there).
    stored["i18n"] = i18n_payload(kind.i18n_code, {"place": agent.name, "target": target})
    approval = Approval(
        action_type=kind.action_type,
        agent_id=agent.id,
        board_id=agent.board_id,
        task_id=None,
        confidence=None,
        description=f"{kind.label} {target}",
        payload=stored,
        status="pending",
        autonomy_level="L3",
        expires_at=utcnow() + kind.ttl,
    )
    session.add(approval)
    await session.commit()
    await session.refresh(approval)
    await emit_event(
        session, "approval.created",
        f"{agent.name} requests: {approval.description}",
        severity="warning", board_id=approval.board_id, agent_id=agent.id,
        detail={"approval_id": str(approval.id), "action_type": kind.action_type},
    )
    return approval


async def decide(session, approval, status: str, user, note: str | None = None):
    """The MC route's decision on an agent-route request. The role gate ran
    before (``routers.approvals.resolve_refusal``). Atomic: only a pending
    row moves; a second tap finds nothing to move."""
    from sqlalchemy import update

    from app.models.approval import Approval
    from app.services.activity import emit_event
    from app.utils import create_tracked_task, utcnow

    from sqlalchemy import or_

    now = utcnow()
    result = await session.execute(
        update(Approval)
        .where(
            Approval.id == approval.id,
            Approval.status == "pending",
            # Expired = not carried out, even before the watchdog passes.
            or_(Approval.expires_at.is_(None), Approval.expires_at > now),  # type: ignore[union-attr,operator]
        )
        .values(status=status, resolved_at=now, resolver_note=note)
        # SQL only: no Python evaluation against the identity map.
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        await session.rollback()
        raise RequestRefused(400, "Approval already resolved or expired")
    await session.commit()
    await session.refresh(approval)
    await emit_event(
        session, "approval.resolved",
        f"Request {status}: {approval.description}",
        board_id=approval.board_id, agent_id=approval.agent_id,
        detail={"approval_id": str(approval.id), "action_type": approval.action_type, "status": status},
    )
    if status == "approved":
        create_tracked_task(run(approval.id, getattr(user, "id", None)),
                            name=f"request-{approval.action_type}-{approval.id}")
    return approval


async def _load_actor(session, actor_id):
    if actor_id is None:
        return None
    from app.models.user import User

    return await session.get(User, actor_id)


async def run(approval_id, actor_id, session_factory=None) -> None:
    """The one background run of an approved request. Writes the result (or
    the failure code) into the row; never runs a row that already has one."""
    from app.database import async_session_maker
    from app.models.approval import Approval
    from app.services.activity import emit_event

    factory = session_factory or async_session_maker
    async with factory() as session:
        approval = await session.get(Approval, approval_id)
        if approval is None or approval.status != "approved" or approval.result is not None:
            return
        kind = _agent_route_kind(approval.action_type)
        if kind is None:
            return
        actor = await _load_actor(session, actor_id)
        try:
            proof = await kind.execute(session, approval, actor)
            outcome = {"state": STATE_DONE, "proof": proof or {}}
            code = None
        except RequestFailed as exc:
            await session.rollback()
            code = exc.code
            outcome = {"state": STATE_FAILED, "code": code}
            if exc.proof:
                outcome["proof"] = exc.proof
        except Exception:  # noqa: BLE001 — the row must say it failed
            import logging
            logging.getLogger("mc.approvals").exception("request %s failed", approval_id)
            await session.rollback()
            code = FAILED_INTERNAL
            outcome = {"state": STATE_FAILED, "code": code}
        approval = await session.get(Approval, approval_id)
        if approval is None:
            return
        await session.refresh(approval)  # not the identity map's copy
        if approval.status != "approved" or approval.result is not None:
            return
        approval.result = outcome
        approval.failure_reason = code
        session.add(approval)
        await session.commit()
        done = outcome["state"] == STATE_DONE
        await emit_event(
            session, "request.executed" if done else "request.failed",
            f"{'Request carried out' if done else 'Request failed'}: {approval.description}",
            severity="info" if done else "warning",
            board_id=approval.board_id, agent_id=approval.agent_id,
            detail={"approval_id": str(approval.id), "action_type": approval.action_type,
                    "state": outcome["state"]},
        )


async def interrupt_unfinished(session) -> int:
    """At backend start: every approved row of a kind with the restart rule
    "interrupt" that has no result becomes "interrupted — please check". It
    is never run again."""
    from sqlmodel import select

    from app.models.approval import Approval
    from app.services.activity import emit_event

    names = sorted(k for k, v in registered().items() if v.restart == RESTART_INTERRUPT)
    if not names:
        return 0
    rows = (await session.exec(
        select(Approval).where(
            Approval.status == "approved",
            Approval.action_type.in_(names),  # type: ignore[attr-defined]
        )
    )).all()
    n = 0
    for approval in rows:
        if approval.result is not None:
            continue
        approval.result = {"state": STATE_INTERRUPTED}
        session.add(approval)
        n += 1
    if not n:
        return 0
    await session.commit()
    for approval in rows:
        if (approval.result or {}).get("state") == STATE_INTERRUPTED:
            await emit_event(
                session, "request.interrupted",
                f"Request interrupted — please check: {approval.description}",
                severity="warning", board_id=approval.board_id, agent_id=approval.agent_id,
                detail={"approval_id": str(approval.id), "action_type": approval.action_type,
                        "state": STATE_INTERRUPTED},
            )
    return n


async def supersede_orphaned(session) -> int:
    """Watchdog: an open request whose place is archived or gone is
    superseded — nobody is left to have asked."""
    from sqlalchemy import update
    from sqlmodel import select

    from app.models.agent import Agent
    from app.models.approval import Approval
    from app.services.activity import emit_event
    from app.utils import utcnow

    names = sorted(kinds_created_on(CREATE_ROUTE_AGENT_APPROVALS))
    rows = (await session.exec(
        select(Approval).where(
            Approval.status == "pending",
            Approval.action_type.in_(names),  # type: ignore[attr-defined]
        )
    )).all()
    gone = []
    for approval in rows:
        agent = await session.get(Agent, approval.agent_id) if approval.agent_id else None
        if agent is None or agent.archived_at is not None:
            # Conditional: a tap between the read and this write wins.
            moved = await session.execute(
                update(Approval)
                .where(Approval.id == approval.id, Approval.status == "pending")
                .values(status="superseded", resolved_at=utcnow(),
                        resolver_note="Superseded: the place that asked is gone")
                .execution_options(synchronize_session=False)
            )
            if moved.rowcount == 1:
                gone.append(approval)
    if not gone:
        return 0
    await session.commit()
    for approval in gone:
        await emit_event(
            session, "approval.superseded",
            f"Request superseded: {approval.description}",
            board_id=approval.board_id, agent_id=approval.agent_id,
            detail={"approval_id": str(approval.id), "action_type": approval.action_type},
        )
    return len(gone)
