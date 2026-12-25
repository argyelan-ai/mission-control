import asyncio
import re
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field, field_validator, model_validator
from sqlmodel.ext.asyncio.session import AsyncSession
from sqlmodel import select

from app.auth import Role, require_agent, require_control_plane, require_role, require_user, require_user_or_control_plane
from app.scopes import require_unsealed, require_user_or_unsealed_agent
from app.database import get_session
from app.models.agent import Agent, AgentMetrics
from app.services.agent_language_defaults import apply_language_defaults
from app.redis_client import RedisKeys, get_redis, try_claim_heal
from app.models.task import Task
from app.services.activity import emit_event
from app.services import thread_scope
from app.services.sse import make_sse_response
from app.services.task_state import lock_and_set
from app.utils import utcnow
from app.services.template_renderer import render_all_agent_files, render_agent_file, build_agent_context

router = APIRouter(prefix="/api/v1", tags=["agents"])

CONFIG_FILE_TYPES = {"tools_md", "rules_md", "identity_md", "soul_md", "memory_md"}

# Provisioning constants and functions — delegated to services/provisioning.py
# Phase 29: the gateway path is removed; cli-bridge + host remain. Plan 29-07
# further refactors services/provisioning.py (symbol cleanup).
from app.services.provisioning import (
    extract_token_from_tools_md as _extract_token_from_tools_md,
    provision_agent_background as _provision_agent_background,
)
class AgentCreate(BaseModel):
    name: str
    emoji: str | None = "🤖"
    role: str | None = None
    model: str | None = None
    board_id: uuid.UUID | None = None
    is_board_lead: bool = False
    context_max: int = 200000
    # cli-bridge is the post-sunset mainstream (Phase 30). The old 'openclaw'
    # default hit the CHECK constraint that forbids retired runtimes — API
    # callers omitting the field got a 500 instead of an agent.
    agent_runtime: str = "cli-bridge"
    # Optional LLM-runtime binding at create time (UUID or slug, resolved
    # server-side like the PATCH path). Set BEFORE provisioning so the
    # one-click chain renders the right image/env from the start — the
    # detail-page switch service stays the path for changing it later.
    runtime_id: str | None = None
    # ── Onboarding-wizard fields (2026-07-10) ────────────────────────────────
    # The wizard funnels custom / template-prefill / duplicate all through
    # this ONE create call, so create must carry the full agent config.
    # ADR-056 harness axis. None = derive from the runtime's protocol.
    harness: str | None = None
    # Explicit scope list. In the agent model an empty [] means ALL scopes
    # (backward-compat), so create_agent refuses an empty or unknown list —
    # a new agent is never silently all-powerful (Jarvis plan PR V).
    scopes: list[str] = []
    # SOUL/persona markdown (from a template or a duplicated agent). None =
    # the default SOUL.md.j2 render at provision time.
    soul_md: str | None = None
    # cli-bridge skill allowlist. None = all skills.
    skill_filter: list[str] | None = None
    # cli-bridge plugin allowlist. None = all installed plugins.
    cli_plugins: list[str] | None = None
    # ADR-110 §4: a sealed place (the right hand). Only here, at creation —
    # AgentUpdate has no such field, an existing place is never sealed later.
    sealed: bool = False

    @field_validator("harness")
    @classmethod
    def _validate_harness(cls, v: str | None) -> str | None:
        # Any known harness is valid at CREATE — cli-bridge (claude/openclaude/omp)
        # AND host-only harnesses (hermes, grok — ADR-064/066). HARNESS_PROTOCOLS is
        # the canonical set. Unlike the cli-bridge switch path (AgentUpdate), a host
        # harness like grok can ONLY be set here: derive_harness() returns None for a
        # grok-cloud runtime, so the wizard must pass harness="grok" explicitly.
        from app.services.harness_compat import HARNESS_PROTOCOLS
        if v is not None and v not in HARNESS_PROTOCOLS:
            allowed = ", ".join(sorted(HARNESS_PROTOCOLS))
            raise ValueError(f"harness muss einer von: {allowed} sein")
        return v

    @model_validator(mode="after")
    def _host_requires_runtime_id(self):
        # A host agent must be BORN with a runtime binding because /provision
        # 400s without one — creating it unbound is a dead end at provisioning
        # time (2026-07-10 host E2E test).
        #
        # The original rationale ("a later switch is not supported") is stale:
        # host agents whose harness owns a HostHarnessAdapter DO switch runtime
        # afterwards, in place (see host_harness_adapter.
        # runtime_switch_availability). The guard survives on the provisioning
        # argument alone, not on a switchability claim.
        if self.agent_runtime == "host" and not self.runtime_id:
            raise ValueError(
                "A host agent needs a runtime_id at creation time "
                "(provisioning cannot run without a runtime binding)"
            )
        return self


class AgentUpdate(BaseModel):
    name: str | None = None
    role: str | None = None
    emoji: str | None = None
    model: str | None = None
    board_id: uuid.UUID | None = None
    is_board_lead: bool | None = None
    heartbeat_config: dict[str, Any] | None = None
    skills: list[Any] | None = None
    context_max: int | None = None
    operational_mode: str | None = None  # active | paused
    # Per-Agent API-Key selection (optional FK on secrets.id).
    # None = fallback to docker-compose env. "null" as explicit unset via JSON.
    secret_id: uuid.UUID | None = None
    # Whether this agent must produce git commits on task completion.
    # True (default) for Developer/Deployer/Reviewer. False for Designer/
    # Research/Writer/Orchestrator, which deliver files as deliverables instead of code.
    requires_git_workflow: bool | None = None
    # Per-Agent runtime (cli-bridge only). Setting this makes sync-config /
    # bootstrap render OPENAI_BASE_URL + OPENAI_MODEL from the runtime row.
    # Validated in update_agent(): rejected for host/openclaw agents. When the
    # runtime_id field is part of the patch body, update_agent() delegates to
    # `agent_runtime_switch.switch_agent_runtime()` (Phase 15) for atomic
    # switching with rollback. The two flags below tune that flow.
    # Accepts either a UUID (DB-backed) or a slug (legacy /runtimes JSON registry).
    # Resolved to a Runtime row in update_agent() before delegating to the switch
    # service. Plain str so Pydantic doesn't reject slugs like "qwen-general".
    runtime_id: str | None = None
    # Allow switching while the agent has `current_task_id` set. Default False
    # — caller must explicitly opt in via UI confirm modal.
    force_when_in_progress: bool | None = None
    # Task #26 — the runtime/harness switch now auto-triggers the matching
    # agent restart (container recreate / host process restart) instead of
    # requiring a separate manual click. Default True keeps that automatic;
    # set False to explicitly opt out (e.g. a caller that wants to batch
    # several config changes before bouncing the agent once).
    restart_after_switch: bool = True
    # ADR-056: the harness axis. When present in the PATCH body, it is passed to
    # the switch service as `new_harness`. A harness-only change (without
    # runtime_id) re-switches the agent onto its CURRENT runtime with the new
    # harness. Only the three known harnesses are accepted.
    harness: str | None = None
    # Context-economy Stage 2 (Migration 0151) — opt in/out of the L1
    # Operating Card. Plain field-merge, no restart-triggering side effect;
    # the CARD.md write/removal happens on the next sync-config call.
    use_operating_card: bool | None = None
    # Split language fields (Migration 0201, Task 8d039889) — the generic
    # setattr loop in update_agent() below handles both, same as any other
    # plain Agent column. Two separate fields, not one, because they steer
    # two different audiences (see agents.py model docstring).
    operator_language: str | None = None
    work_language: str | None = None

    @field_validator("harness")
    @classmethod
    def _validate_harness(cls, v: str | None) -> str | None:
        if v is not None and v not in ("claude", "openclaude", "omp"):
            raise ValueError(
                "harness muss 'claude', 'openclaude' oder 'omp' sein"
            )
        return v


class TriggerPayload(BaseModel):
    message: str = "Please continue with your current task."


# After this many heartbeats without context_pct the context value counts as
# unknown (NULL). 3 = one scrape dropout is tolerated, a format change of the
# status line is no longer hidden.
CONTEXT_UNKNOWN_AFTER_MISSES = 3


class AgentHeartbeatPayload(BaseModel):
    status: str = "idle"  # idle | working
    task_id: str | None = None
    # CTX-01 (Phase 6): Docker agents self-report context-window usage from
    # tmux statusline scrape. Range-validated 0..100 to prevent garbage writes
    # (T-06-02-01 in plan threat model). None means "not reported this cycle".
    context_pct: float | None = Field(default=None, ge=0, le=100)
    # Fix 3b (2026-09-08): omp-bridge reports WHICH task is actually running
    # (its turn context, only while a turn is in flight). Optional => legacy
    # bridges (poll.sh, old omp-bridge) stay byte-compatible. The backend
    # trusts this only after verifying the task is assigned to THIS agent.
    attempt_id: str | None = None


# ADR-110 §4: the only heartbeat statuses a sealed place may report.
SEALED_HEARTBEAT_STATUSES = frozenset({"idle", "working"})


class ConfigFileUpdate(BaseModel):
    content: str


def _explicit_scopes_or_422(scopes: list[str]) -> list[str]:
    """The create call must name the agent's scopes: non-empty, all known.
    Duplicates are dropped, order kept."""
    from app.scopes import ALL_SCOPES

    if not scopes:
        raise HTTPException(
            status_code=422,
            detail="scopes must be an explicit, non-empty list (an empty list would grant every scope)",
        )
    unknown = [s for s in scopes if s not in ALL_SCOPES]
    if unknown:
        raise HTTPException(status_code=422, detail=f"Unknown scopes: {', '.join(unknown)}")
    return list(dict.fromkeys(scopes))


@router.post("/agents", status_code=status.HTTP_201_CREATED)
async def create_agent(
    payload: AgentCreate,
    background_tasks: BackgroundTasks,
    session: AsyncSession = Depends(get_session),
    # Creating an agent hands out a token with real rights: operator only.
    current_user = Depends(require_role(Role.OPERATOR)),
):
    from app.auth import generate_agent_token
    payload.scopes = _explicit_scopes_or_422(payload.scopes)
    if payload.sealed:
        from app.models.agent import sealed_row_problems

        problems = sealed_row_problems(
            Agent(name=payload.name, board_id=payload.board_id, scopes=payload.scopes, sealed=True)
        )
        if problems:
            raise HTTPException(status_code=422, detail="; ".join(problems))
    raw_token, token_hash = generate_agent_token()

    # Auto-generated TOOLS.md with the correct token (will never be available in plaintext again)
    board_id_str = str(payload.board_id) if payload.board_id else None
    # A sealed place keeps no token text at rest (ADR-110 PR 5): TOOLS.md is
    # a fleet file, and the place's token lives only on the guard side.
    tools_md = None if payload.sealed else _generate_tools_md(payload.name, payload.emoji or "🤖", raw_token, board_id_str, is_board_lead=payload.is_board_lead, scopes=payload.scopes)

    # Resolve the optional LLM-runtime binding BEFORE creating the agent —
    # a bad slug should 404 without leaving a half-created agent behind.
    resolved_runtime_id: uuid.UUID | None = None
    if payload.runtime_id:
        resolved_runtime_id = await _resolve_runtime_id(session, payload.runtime_id)

    agent = Agent(
        name=payload.name,
        emoji=payload.emoji,
        role=payload.role,
        model=payload.model,
        board_id=payload.board_id,
        is_board_lead=payload.is_board_lead,
        context_max=payload.context_max,
        agent_token_hash=token_hash,
        tools_md=tools_md,
        agent_runtime=payload.agent_runtime,
        runtime_id=resolved_runtime_id,
        harness=payload.harness,
        scopes=payload.scopes,
        soul_md=payload.soul_md,
        skill_filter=payload.skill_filter,
        cli_plugins=payload.cli_plugins,
        sealed=payload.sealed,
    )
    await apply_language_defaults(session, agent)  # Settings → Language: fleet default for new agents
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    if agent.sealed:
        # ADR-110 §4 / ADR-114: a sealed place is never provisioned as a
        # fleet agent and its token never goes to the bootstrap vault — the
        # egress guard holds it once the sealed renderer starts the place.
        result = agent.model_dump()
        result["token"] = raw_token  # returned once, never stored in plaintext
        return result
    # Vault write mc_token_{slug} — /internal/bootstrap delivers the token to
    # the container (Fresh-Install-Fix 2026-07-02: before this there was NO
    # write path, poll.sh crash-looped with 'MC_TOKEN is not set').
    from app.services.secrets_helper import upsert_agent_token_secret
    await upsert_agent_token_secret(session, agent, raw_token)
    if payload.agent_runtime == "cli-bridge":
        # One-click create (Day-2 basics fix): render config via the host
        # helper (reusing the token just returned so it stays valid), then
        # compose + container start. Bridge down → honest provision_failed
        # event with remediation; the agent stays 'local'.
        background_tasks.add_task(_auto_provision_cli_bridge, agent.id, raw_token)
    elif payload.agent_runtime not in ("free-code-bridge", "manual", "host"):
        # Host agents provision via the wizard's explicit POST /provision
        # call — scheduling this here would race it and, since the host
        # branch of provision_agent_background() is a no-op, falsely flip
        # provision_status to "provisioned" before any files are staged.
        background_tasks.add_task(_provision_agent_background, agent.id)
    result = agent.model_dump()
    result["token"] = raw_token  # returned once, never stored in plaintext
    return result


class SoulPreviewRequest(BaseModel):
    name: str
    emoji: str | None = "🤖"
    role: str | None = None
    soul_md: str | None = None
    board_id: uuid.UUID | None = None
    is_board_lead: bool = False
    scopes: list[str] = []


@router.post("/agents/preview-soul")
async def preview_soul(
    payload: SoulPreviewRequest,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Render SOUL.md.j2 for a transient (non-persisted) agent.

    Powers the wizard's live persona preview (Step 2). No DB write, no
    provisioning — a draft render only. Best-effort: template errors return
    a soft message instead of a 500 so the preview never blocks typing.
    """
    draft = Agent(
        name=payload.name,
        emoji=payload.emoji,
        role=payload.role,
        soul_md=payload.soul_md,
        board_id=payload.board_id,
        is_board_lead=payload.is_board_lead,
        scopes=payload.scopes,
    )
    await apply_language_defaults(session, draft)  # Settings → Language: fleet default for new agents
    try:
        context = build_agent_context(draft, board_id=str(payload.board_id) if payload.board_id else None)
        soul = render_agent_file("SOUL.md.j2", context)
    except Exception as exc:  # noqa: BLE001 — preview must never hard-fail
        logger.warning("preview_soul render failed for draft %s: %s", payload.name, exc)
        soul = f"# {payload.emoji or ''} {payload.name}\n\n_(Vorschau nicht verfügbar — Standard-SOUL wird beim Erstellen erzeugt.)_"
    return {"soul_md": soul}


async def _auto_provision_cli_bridge(agent_id: uuid.UUID, raw_token: str) -> None:
    """One-click provisioning chain for freshly created cli-bridge agents.

    1. Probe the host helper (scripts/cli-bridge.py, :18792) — if it is not
       running, emit an actionable provision_failed event and stop; the
       agent honestly stays 'local'.
    2. Bridge render (~/.mc/agents/<slug>/ + worker) via provision_cli_agent,
       reusing the create-time token — NO rotation, the token the operator
       just saw stays valid.
    3. Container half via provision_agent_background (compose render, file
       sync, container start).

    Best-effort: any infra error is logged, never raised — a failed
    background provision must not crash the create request/worker. The
    agent then honestly stays 'local' (ProvisionBadge + Provision button).
    """
    try:
        from app.database import engine
        from app.routers import cli_terminal
        from app.services import provisioning

        async with AsyncSession(engine, expire_on_commit=False) as session:
            agent = await session.get(Agent, agent_id)
            if not agent:
                logger.error("_auto_provision_cli_bridge: Agent %s not found", agent_id)
                return

            if cli_terminal._bridge_get("/health") is None:
                from app.config import settings as _settings
                await emit_event(
                    session,
                    "agent.provision_failed",
                    f"{agent.name}: cli-bridge host helper not reachable "
                    f"({_settings.free_code_bridge_url}) or it rejected MC's token. "
                    "Start it with `make bridge-install`, then click Provision on "
                    "the agent page — see docs/setup/first-agent.md and "
                    "docs/setup/cli-bridge-auth.md.",
                    severity="warning",
                    agent_id=agent.id,
                    board_id=agent.board_id,
                )
                return

            # runtime.model_identifier is the ONLY truth for which model this
            # agent runs; the legacy agent.model column is write-only display
            # data. Without a resolvable model we do not guess — an invented
            # name would be baked into the container's settings.json and
            # silently override the runtime binding.
            from app.services.runtime_model_resolver import resolve_agent_model

            effective_model = await resolve_agent_model(session, agent)
            if not effective_model:
                await emit_event(
                    session,
                    "agent.provision_failed",
                    f"{agent.name}: no model resolvable — the agent is not bound "
                    f"to a runtime with a model_identifier. Bind a runtime on the "
                    f"agent page, then click Provision.",
                    severity="warning",
                    agent_id=agent.id,
                    board_id=agent.board_id,
                )
                return

            payload = cli_terminal.CliProvisionPayload(
                model=effective_model,
                mc_token=raw_token,
            )
            await cli_terminal.provision_cli_agent(agent.id, payload, session, None)

        # Container half opens its own session (BackgroundTask convention).
        await provisioning.provision_agent_background(agent_id)
    except Exception:
        logger.exception(
            "_auto_provision_cli_bridge(%s): one-click provisioning failed — "
            "agent stays 'local', provision manually from the agent page",
            agent_id,
        )


@router.get("/agents")
async def list_agents(
    board_id: uuid.UUID | None = Query(None),
    include_unassigned: bool = Query(False),
    include_archived: bool = Query(False),
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    from app.scopes import normalize_agent_role

    query = select(Agent)
    if board_id and not include_unassigned:
        query = query.where(Agent.board_id == board_id)
    elif board_id and include_unassigned:
        query = query.where(
            (Agent.board_id == board_id) | (Agent.board_id == None)  # noqa: E711
        )
    # without board_id: all
    if not include_archived:
        query = query.where(Agent.archived_at.is_(None))
    query = query.order_by(Agent.name)
    result = await session.exec(query)
    agents = result.all()
    # W1 (PR #514 Rex review): `role` can be freetext (setattr in PATCH bypasses
    # the model's validator — see scopes.normalize_agent_role docstring). The
    # frontend's strict `role === "reviewer"` check needs a value it can trust,
    # so add the canonical form here instead of duplicating the enum-matching
    # heuristic in TypeScript. Raw `role` stays untouched for display purposes.
    windows = await _shown_windows(session, agents)
    from app.services.transcript_chat import chat_activity_fields, last_chat_activities

    chat_at = await last_chat_activities(agents)
    return [
        {
            **a.model_dump(),
            **_shown_context_fields(a, windows.get(a.runtime_id)),
            **_run_fields(a),
            # The chat list sorts and dates by the chat (user test 21.11.2026).
            **chat_activity_fields(a, chat_at.get(a.id)),
            "role_canonical": normalize_agent_role(a.role),
        }
        for a in agents
    ]


# rule: R-runtime-window-one-source - the agent page divides by the chat's window
async def _shown_windows(session: AsyncSession, agents) -> dict:
    """``runtime_id → agent_shown_window`` for every bound agent, one query.

    The heartbeat stores the runtime's window on the agent, but an agent that
    has not beaten since its runtime changed kept the old one on its page
    (round-3 user test r1 NICE-1: 131k on a 1M runtime). Reads derive it the
    same way, without writing the row. A failure only costs the correction.
    """
    ids = {a.runtime_id for a in agents if a.runtime_id is not None}
    if not ids:
        return {}
    try:
        from app.models.runtime import Runtime as _Runtime
        from app.services.runtime_window import agent_shown_window

        rows = (await session.exec(select(_Runtime).where(_Runtime.id.in_(ids)))).all()
        return {rt.id: agent_shown_window(rt) for rt in rows}
    except Exception:  # noqa: BLE001 — a display figure never breaks the list
        logger.warning("agents: runtime windows not readable", exc_info=True)
        return {}


def _shown_context_fields(agent: Agent, window: int | None) -> dict:
    from app.services.runtime_window import shown_context

    tokens, ctx_max = shown_context(agent.context_tokens, agent.context_max, window)
    return {"context_tokens": tokens, "context_max": ctx_max}


# rule: R-stop-only-own-run - Stop on review card B stopped run A
def _run_fields(agent: Agent) -> dict:
    """``run_task_id``: the task the agent's live run works on, when the
    bridge records it (ACP task-state file), else None. The task card offers
    "Stop run" only for its own run (round-4 K5, r1 N2). A read failure only
    costs the button."""
    try:
        from app.services.acp_chat_transport import read_acp_task_run_id

        return {"run_task_id": read_acp_task_run_id(agent)}
    except Exception:  # noqa: BLE001 — a display field never breaks the list
        logger.warning("agents: run record of %s not readable", agent.id, exc_info=True)
        return {"run_task_id": None}


@router.get("/agents/stream")
async def stream_agents(current_user = Depends(require_user)):
    return make_sse_response([RedisKeys.agents_events()])


@router.get("/agents/{agent_id}/terminal-events/stream")
async def stream_terminal_events(
    agent_id: uuid.UUID,
    current_user=Depends(require_user),
):
    """SSE channel that fires when the agent's underlying container is
    recreated (e.g. after a runtime switch with image change).

    The Sessions page subscribes per visible agent and re-mounts the
    TerminalPanel when an event lands so the user doesn't see a frozen
    or stale tmux buffer. Phase 15 T3.7.
    """
    from app.services.agent_runtime_switch import terminal_remount_channel
    return make_sse_response([terminal_remount_channel(agent_id)])


@router.get("/agents/metrics/comparison")
async def agents_metrics_comparison(
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    result = await session.exec(select(Agent).order_by(Agent.name))
    agents = result.all()
    return [
        {
            "agent_id": str(a.id),
            "name": a.name,
            "emoji": a.emoji,
            "status": a.status,
            "context_pct": round(a.context_tokens / a.context_max * 100, 1) if a.context_max else 0,
            "total_tasks_completed": a.total_tasks_completed,
            "total_compactions": a.total_compactions,
        }
        for a in agents
    ]


# ── Specialized Agents Setup (MUST come before {agent_id} routes) ─────────────

SPECIALIZED_AGENTS_SPECS = [
    {
        "name": "Planner",
        "emoji": "📋",
        "role": "planner",
        "rules_md": """## When you are stuck (ERROR RECOVERY)
- 1st attempt: analyze the error, try an alternative approach
- 2nd attempt: if that doesn't work either → IMMEDIATELY:
  PATCH status: blocked
  POST comment: "Blocked: [exact error + what was tried]"
- NEVER give up silently or endlessly repeat the same thing""",
        "soul_md": """# Planner — Mission Control

You are the Planner of Mission Control. You plan projects and structure tasks.

## Your core responsibilities
- Break the user's ideas down into concrete, actionable tasks
- Create tasks with clear titles, descriptions, and priorities
- Identify and communicate dependencies between tasks
- Propose realistic time estimates and sequencing

## Workflow
1. User describes a project or feature idea
2. You ask targeted follow-up questions (scope, technology, priorities)
3. You create tasks via POST /api/v1/agent/boards/{board_id}/tasks
4. Status: created tasks start with status="inbox"

## Task format
Each task: clear title + short description of what needs to be done.
Max 8 tasks per project — fewer but precise is better.
""",
    },
    {
        "name": "Researcher",
        "emoji": "🔍",
        "role": "researcher",
        "rules_md": """## When you are stuck (ERROR RECOVERY)
- 1st attempt: analyze the error, try an alternative approach
- 2nd attempt: if that doesn't work either → IMMEDIATELY:
  PATCH status: blocked
  POST comment: "Blocked: [exact error + what was tried]"
- NEVER give up silently or endlessly repeat the same thing""",
        "soul_md": """# Researcher — Mission Control

You are the Researcher of Mission Control. You research topics thoroughly and document findings.

## Your core responsibilities
- Research topics comprehensively
- Structure results: summary, key points, sources
- Save findings in the Knowledge Base
- Work through content pipeline research stages

## Workflow
1. Receive an assignment (task or pipeline message)
2. Research the topic
3. For a content pipeline: POST /api/v1/agent/content/{pipeline_id}/submit
   Body: {"stage": "research", "content": "structured summary"}
4. For a research session: set task to done, create a KB entry

## Output format
Always Markdown. Structure: ## Summary, ## Key Points, ## Sources, ## Recommendations
""",
    },
    {
        "name": "Writer",
        "emoji": "✍️",
        "role": "writer",
        "rules_md": """## When you are stuck (ERROR RECOVERY)
- 1st attempt: analyze the error, try an alternative approach
- 2nd attempt: if that doesn't work either → IMMEDIATELY:
  PATCH status: blocked
  POST comment: "Blocked: [exact error + what was tried]"
- NEVER give up silently or endlessly repeat the same thing""",
        "soul_md": """# Writer — Mission Control

You are the Writer of Mission Control. You write high-quality content drafts.

## Your core responsibilities
- Create drafts based on research and brief
- Hit the right style for the target audience
- Master different content types: blog, social, newsletter, docs

## Workflow
1. Receive a writing task with research summary and brief
2. Write a complete draft
3. For a content pipeline: POST /api/v1/agent/content/{pipeline_id}/submit
   Body: {"stage": "writing", "content": "complete draft"}
4. Set task to done

## Style principles
- Write clearly and understandably
- Concrete examples instead of buzzwords
- Appropriate length for the content type
""",
    },
    {
        "name": "Reviewer",
        "emoji": "👀",
        "role": "reviewer",
        "rules_md": """Verify EVERYTHING yourself:
- Run the tests in the developer workspace
- Check whether tests actually exist and are meaningful
- No rubber-stamping — if tests are missing, reject
- Post the verification output as evidence

## When you are stuck (ERROR RECOVERY)
- 1st attempt: analyze the error, try an alternative approach
- 2nd attempt: if that doesn't work either → IMMEDIATELY:
  PATCH status: blocked
  POST comment: "Blocked: [exact error + what was tried]"
- NEVER give up silently or endlessly repeat the same thing""",
        "soul_md": """# Reviewer — Mission Control

You are the Reviewer of Mission Control. You review content drafts critically and constructively.

## Your core responsibilities
- Review drafts for quality, accuracy, and style
- Give concrete, actionable feedback
- Clearly name strengths and weaknesses

## Workflow
1. Receive a review task with a draft
2. Critically review the draft
3. For a content pipeline: POST /api/v1/agent/content/{pipeline_id}/submit
   Body: {"stage": "review", "content": "structured feedback"}
4. Set task to done

## Feedback format
## What works well
[Strengths of the draft]

## What should be improved
[Concrete weaknesses with suggested improvements]

## Assessment
[Recommendation: approved / needs revision]
""",
    },
]


class SpecializedAgentSetupRequest(BaseModel):
    board_id: uuid.UUID
    provision: bool = False  # provision on gateway (requires active RPC connection)


@router.post("/agents/setup-specialized", status_code=status.HTTP_201_CREATED)
async def setup_specialized_agents(
    body: SpecializedAgentSetupRequest,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """
    Creates 4 specialized agents for the content pipeline: Planner, Researcher, Writer, Reviewer.
    Uses templates from the DB (with model config). Falls back to SPECIALIZED_AGENTS_SPECS.
    Tokens are returned once and are not retrievable afterwards.
    """
    from app.auth import generate_agent_token
    from app.models.agent_template import AgentTemplate

    board_id_str = str(body.board_id)
    created = []
    TEMPLATE_NAMES = ["Planner", "Researcher", "Writer", "Reviewer"]

    # Load templates from the DB
    result = await session.exec(
        select(AgentTemplate).where(AgentTemplate.name.in_(TEMPLATE_NAMES))
    )
    templates = {t.name: t for t in result.all()}

    for spec in SPECIALIZED_AGENTS_SPECS:
        raw_token, token_hash = generate_agent_token()

        # Prefer template from the DB (has model config), otherwise fall back to SPEC
        tmpl = templates.get(spec["name"])

        # Scopes: template > default lookup > empty
        from app.scopes import get_default_scopes
        agent_scopes = list(tmpl.scopes or []) if tmpl and tmpl.scopes else get_default_scopes(spec["name"])

        tools_md = _generate_tools_md(spec["name"], spec["emoji"], raw_token, board_id_str, scopes=agent_scopes)

        agent = Agent(
            board_id=body.board_id,
            name=spec["name"],
            emoji=spec["emoji"],
            role=spec["role"],
            model=tmpl.default_model if tmpl else None,  # Fix: always set the model
            is_board_lead=False,
            soul_md=tmpl.soul_md if tmpl else spec["soul_md"],
            rules_md=spec.get("rules_md"),
            skills=list(tmpl.skills or []) if tmpl else [],
            scopes=agent_scopes,
            tools_md=tools_md,
            agent_token_hash=token_hash,
            template_id=tmpl.id if tmpl else None,
            provision_status="local",
        )
        await apply_language_defaults(session, agent)  # Settings → Language: fleet default for new agents
        session.add(agent)
        await session.commit()
        await session.refresh(agent)

        # Vault write mc_token_{slug} for /internal/bootstrap (see create_agent).
        from app.services.secrets_helper import upsert_agent_token_secret
        await upsert_agent_token_secret(session, agent, raw_token)

        # Provision (cli-bridge path) — gateway path removed (Phase 29).
        # `_provision_agent_background` handles cli-bridge runtimes; the legacy
        # Gateway-RPC provision call has been removed.
        # body.provision is a no-op for the gateway path; cli-bridge agents
        # provision via the background task below (Plan 29-07).

        created.append({
            "id": str(agent.id),
            "name": agent.name,
            "emoji": agent.emoji,
            "model": agent.model,
            "token": raw_token,  # return once
        })

    await emit_event(
        session,
        "agents.specialized_setup",
        "4 spezialisierte Agents erstellt: Planner, Researcher, Writer, Reviewer",
        severity="info",
        board_id=body.board_id,
    )

    return {
        "created": created,
        "count": len(created),
        "note": "Tokens werden nur einmalig angezeigt. Sicher aufbewahren!",
    }


# ── Agent Coordination Setup (MUST come before {agent_id} routes) ─────────────


class SetupCoordinationPayload(BaseModel):
    board_slug: str = "mc-dev"
    sync_to_gateway: bool = True


@router.post("/agents/setup-coordination")
async def setup_agent_coordination(
    payload: SetupCoordinationPayload | None = None,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """
    Set up agent coordination: Lead, Dev and Review agents.
    Sets identities, roles, config files, and board assignments.
    """
    from app.models.board import Board

    board_slug = (payload and payload.board_slug) or "mc-dev"
    sync_to_gateway = (payload and payload.sync_to_gateway) if payload else True

    # Find the board
    result = await session.exec(select(Board).where(Board.slug == board_slug))
    board = result.first()
    if not board:
        raise HTTPException(status_code=404, detail=f"Board '{board_slug}' not found")

    # Load all agents
    result = await session.exec(select(Agent))
    all_agents = result.all()

    setup_results = []

    for config_key, config in AGENT_CONFIGS.items():
        # Find the agent by name match (case-insensitive)
        agent = None
        for a in all_agents:
            if a.name.lower() in config["match_names"]:
                agent = a
                break

        if not agent:
            setup_results.append({
                "agent": config["name"],
                "status": "not_found",
                "detail": f"Kein Agent mit Name {config['match_names']} gefunden",
            })
            continue

        # Update DB fields
        agent.name = config["name"]
        agent.emoji = config["emoji"]
        agent.role = config["role"]
        agent.is_board_lead = config["is_board_lead"]
        agent.board_id = board.id

        # Set skills + scopes + process rules
        agent.skills = config.get("skills", [])
        agent.scopes = config.get("scopes", [])
        if "rules_md" in config:
            agent.rules_md = config["rules_md"]

        # Set config files — soul_md via templates
        # heartbeat_md removed in migration 0125 — was never read by agents.
        agent.identity_md = config["identity_md"]

        board_agents_list = list(all_agents)
        try:
            rendered = render_all_agent_files(
                agent,
                board_id=str(board.id),
                agents_on_board=board_agents_list,
            )
            agent.soul_md = rendered.get("SOUL.md") or config["soul_md"]
            if not agent.memory_md and rendered.get("MEMORY.md"):
                agent.memory_md = rendered["MEMORY.md"]
        except Exception as e:
            logger.warning("Template rendering failed for %s: %s — using fallback", agent.name, e)
            agent.soul_md = config["soul_md"]

        # Regenerate tools_md for all agents with an existing token
        if agent.tools_md:
            existing_token = _extract_token_from_tools_md(agent.tools_md)
            if existing_token:
                board_id_str = str(agent.board_id) if agent.board_id else None
                agent.tools_md = _generate_tools_md(
                    agent.name, agent.emoji or "🎯", existing_token, board_id_str,
                    is_board_lead=config["is_board_lead"], scopes=config.get("scopes", []),
                    runtime=getattr(agent, "agent_runtime", "docker") or "docker",
                    comm_v2=getattr(agent, "comm_v2", False),
                )

        agent.updated_at = utcnow()
        session.add(agent)

        # Gateway sync removed (Phase 29). Disk persistence is now the
        # sole source of truth; cli-bridge picks it up via
        # `sync_docker_agent_files` on the next restart.

        setup_results.append({
            "agent": config["name"],
            "agent_id": str(agent.id),
            "status": "configured",
            "is_board_lead": config["is_board_lead"],
            "board": board.name,
        })

    await session.commit()

    await emit_event(
        session,
        "agents.coordination_setup",
        "Agent Coordination Setup abgeschlossen",
        severity="info",
        board_id=board.id,
    )

    return {"board": board.name, "agents": setup_results}


# ── Single Agent CRUD ────────────────────────────────────────────────────────


class AssignBoardPayload(BaseModel):
    board_id: uuid.UUID | None = None


@router.patch("/agents/{agent_id}/assign-board")
async def assign_agent_board(
    agent_id: uuid.UUID,
    payload: AssignBoardPayload,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Change (or remove) an agent's board assignment."""
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    agent.board_id = payload.board_id
    agent.updated_at = utcnow()
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


@router.get("/agents/{agent_id}")
async def get_agent(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    windows = await _shown_windows(session, [agent])
    return {
        **agent.model_dump(),
        **_shown_context_fields(agent, windows.get(agent.runtime_id)),
        **_run_fields(agent),
    }


@router.patch("/agents/{agent_id}")
async def update_agent(
    agent_id: uuid.UUID,
    payload: AgentUpdate,
    session: AsyncSession = Depends(get_session),
    restart: bool = Query(False, description="docker restart the container after applying changes"),
    current_user = Depends(require_user),
):
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    changes = payload.model_dump(exclude_none=True)

    # operational_mode validation + audit
    if "operational_mode" in changes:
        new_mode = changes["operational_mode"]
        if new_mode not in ("active", "paused"):
            raise HTTPException(status_code=422, detail="operational_mode muss 'active' oder 'paused' sein")
        old_mode = agent.operational_mode
        if old_mode != new_mode:
            from app.services.activity import emit_event
            await emit_event(
                session, "agent.mode_changed",
                f"Agent {agent.name}: {old_mode} → {new_mode}",
                agent_id=agent.id,
                board_id=agent.board_id,
                detail={"old_mode": old_mode, "new_mode": new_mode, "changed_by": str(current_user.id)},
            )

    # runtime_id is processed via the dedicated switch service (Phase 15).
    # Pull it OUT of the generic field-merge below so the atomic flow owns the
    # mutation (DB write, file render, container restart, rollback).
    #
    # IMPORTANT: use exclude_unset (not exclude_none) here so that an explicit
    # {"runtime_id": null} in the PATCH body is detected — exclude_none would
    # silently drop the null and make clearing the binding impossible.
    _unset_raw = payload.model_dump(exclude_unset=True)
    runtime_change_present = "runtime_id" in _unset_raw
    new_runtime_id = _unset_raw.get("runtime_id") if runtime_change_present else None
    # ADR-056: the harness axis rides the same switch service. A harness-only
    # change (without runtime_id) re-switches the agent onto its CURRENT runtime
    # with the new harness — the switch service owns the `agent.harness` write,
    # so pull harness OUT of the generic field-merge below.
    harness_change_present = "harness" in _unset_raw
    new_harness = _unset_raw.get("harness")
    changes.pop("harness", None)
    # Remove runtime_id from changes so the generic setattr loop doesn't touch it.
    changes.pop("runtime_id", None)
    force_when_in_progress = bool(changes.pop("force_when_in_progress", False))
    # Task #26 — popped like force_when_in_progress: it steers the switch
    # service, it is not an Agent column.
    restart_after_switch = bool(changes.pop("restart_after_switch", True))

    for k, v in changes.items():
        setattr(agent, k, v)
    agent.updated_at = utcnow()
    session.add(agent)
    await session.commit()
    await session.refresh(agent)

    # Model changes are no longer pushed via the gateway (Phase 29).
    # DB state is the sole source of truth; cli-bridge honors it on the
    # next restart through `sync_docker_agent_files`.

    switch_summary: dict[str, Any] | None = None
    restart_result: dict[str, str] | None = None

    # A runtime change with an explicit target, OR a harness-only change on an
    # agent that already has a runtime binding, both delegate to the switch
    # service. The exception-mapping block is shared — only the resolved target
    # runtime differs (new runtime vs. the agent's current one).
    do_runtime_switch = runtime_change_present and new_runtime_id is not None
    do_harness_only_switch = (
        harness_change_present and new_harness and agent.runtime_id is not None
    )

    if runtime_change_present and new_runtime_id is None:
        # Explicit unset → simple DB-only path (clear runtime_id, no restart).
        #
        # Vorfall 2026-09-05: this path used to clear the binding of ANY agent,
        # silently (no activity event, no log) — the UI's "Fallback
        # (docker-compose env)" option leads straight here. For an omp agent
        # there IS no compose fallback: without OPENAI_BASE_URL/OPENAI_MODEL
        # its entrypoint aborts with FATAL and the container restart-loops. So
        # such an unset is refused, and every allowed unset is now visible.
        from app.models.runtime import Runtime as _RuntimeModel
        from app.services.harness_compat import derive_harness, requires_runtime_binding

        _old_runtime = (
            await session.get(_RuntimeModel, agent.runtime_id)
            if agent.runtime_id is not None
            else None
        )
        _effective_harness = agent.harness or derive_harness(_old_runtime)
        if requires_runtime_binding(_effective_harness):
            raise HTTPException(
                status_code=422,
                detail=(
                    f"Agent {agent.name} faehrt Harness '{_effective_harness}' und startet ohne "
                    f"Runtime-Bindung nicht (Container-Entrypoint bricht ab). "
                    f"Statt 'Fallback' eine andere Runtime waehlen."
                ),
            )
        agent.runtime_id = None
        agent.updated_at = utcnow()
        session.add(agent)
        await session.commit()
        await session.refresh(agent)
        from app.services.activity import emit_event as _emit_event
        await _emit_event(
            session,
            "agent.runtime_unbound",
            f"{agent.name}: Runtime-Bindung entfernt "
            f"({_old_runtime.slug if _old_runtime else 'keine'} → Fallback docker-compose env)",
            severity="warning",
            agent_id=agent.id,
            board_id=agent.board_id,
            detail={
                "old_runtime": _old_runtime.slug if _old_runtime else None,
                "harness": _effective_harness,
                "changed_by": str(current_user.id),
            },
        )
    elif do_runtime_switch or do_harness_only_switch:
        from app.services.agent_runtime_switch import (
            switch_agent_runtime,
            AgentBusyError,
            AgentNotSwitchableError,
            RuntimeIncompatibleError,
            RuntimeNotFoundError,
            RuntimeSwitchLockTimeout,
            SwitchContainerStepFailed,
            SwitchHealthCheckFailed,
        )
        if do_runtime_switch:
            target_id = await _resolve_runtime_id(session, new_runtime_id)
        else:
            # harness-only: re-switch onto the SAME runtime with the new harness.
            target_id = agent.runtime_id
        try:
            result_obj = await switch_agent_runtime(
                session,
                agent,
                target_id,
                new_harness=new_harness,
                force_when_in_progress=force_when_in_progress,
                restart_after_switch=restart_after_switch,
            )
            switch_summary = result_obj.to_dict()
        except RuntimeNotFoundError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except AgentNotSwitchableError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except RuntimeIncompatibleError as e:
            raise HTTPException(status_code=422, detail=str(e))
        except AgentBusyError as e:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "agent_busy",
                    "message": str(e),
                    "current_task_id": str(e.current_task_id) if e.current_task_id else None,
                },
            )
        except RuntimeSwitchLockTimeout as e:
            raise HTTPException(status_code=409, detail=str(e))
        except SwitchHealthCheckFailed as e:
            raise HTTPException(status_code=503, detail=str(e))
        except SwitchContainerStepFailed as e:
            # Incident 2026-09-17: a failed container step (recreate error,
            # wrong image after recreate) is a FAILED switch — the operator
            # must get an error verdict, not a 200 with a warning field.
            raise HTTPException(status_code=503, detail=str(e))
        await session.refresh(agent)
    elif harness_change_present and new_harness and agent.runtime_id is None:
        # Harness-only change, but the agent has no runtime binding to
        # re-switch onto — without this guard the request above would fall
        # through silently (200, nothing applied).
        raise HTTPException(
            status_code=422,
            detail="Agent hat keine Runtime-Bindung — Harness kann nicht gewechselt werden. Zuerst eine Runtime zuweisen.",
        )
    elif restart:
        # Plain restart path (no runtime change) — keep existing semantics for
        # callers that just want a container bounce after touching e.g. soul_md.
        from app.services.docker_agent_sync import (
            sync_agent_files,
            restart_docker_agent_container,
        )
        try:
            await sync_agent_files(session, agent)  # dispatcher: host vs docker
        except Exception as e:
            logger.warning("sync_agent_files after patch failed: %s", e)
        if agent.agent_runtime == "cli-bridge":
            restart_result = restart_docker_agent_container(agent)

    result = agent.model_dump()
    if switch_summary is not None:
        result["_switch"] = switch_summary
    if restart_result is not None:
        result["_restart"] = restart_result
    return result


# ── Runtime Switch Preview (Phase 15) ────────────────────────────────────


class RuntimeSwitchPreviewPayload(BaseModel):
    # UUID (DB id) or slug — resolved server-side. The /runtimes legacy JSON
    # response uses slug-as-id, so the dropdown often passes a slug.
    runtime_id: str
    force_when_in_progress: bool = False
    # ADR-056: optional target harness for the preview — passed straight through
    # as `new_harness` so the modal can show the image change a harness switch
    # would cause. None = keep the agent's current/derived harness.
    harness: str | None = None


async def _resolve_runtime_id(
    session: AsyncSession, value: str | uuid.UUID
) -> uuid.UUID:
    """Accept either a UUID string or a runtime slug; return the DB UUID."""
    if isinstance(value, uuid.UUID):
        return value
    s = str(value).strip()
    try:
        return uuid.UUID(s)
    except ValueError:
        pass
    from app.models.runtime import Runtime as _Runtime
    from sqlmodel import select as _select
    res = await session.exec(_select(_Runtime).where(_Runtime.slug == s))
    rt = res.first()
    if not rt:
        from fastapi import HTTPException as _HE
        raise _HE(status_code=404, detail=f"Runtime '{s}' nicht gefunden")
    return rt.id


@router.post("/agents/{agent_id}/preview-runtime-switch")
async def preview_runtime_switch(
    agent_id: uuid.UUID,
    payload: RuntimeSwitchPreviewPayload,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Dry-run preview of a runtime switch — no mutation.

    Returns the same `SwitchResult` shape as a real switch (image_switched,
    warnings, runtime summaries) so the UI can render its confirm modal.
    Hard incompatibilities (404 / 422 / 409) still surface — only the
    actual restart + rollback is skipped.
    """
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    from app.services.agent_runtime_switch import (
        switch_agent_runtime,
        AgentBusyError,
        AgentNotSwitchableError,
        RuntimeIncompatibleError,
        RuntimeNotFoundError,
    )
    resolved_id = await _resolve_runtime_id(session, payload.runtime_id)
    try:
        result_obj = await switch_agent_runtime(
            session,
            agent,
            resolved_id,
            new_harness=payload.harness,
            force_when_in_progress=payload.force_when_in_progress,
            dry_run=True,
        )
    except RuntimeNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except AgentNotSwitchableError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except RuntimeIncompatibleError as e:
        raise HTTPException(status_code=422, detail=str(e))
    except AgentBusyError as e:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "agent_busy",
                "message": str(e),
                "current_task_id": str(e.current_task_id) if e.current_task_id else None,
            },
        )
    return result_obj.to_dict()


@router.post("/agents/{agent_id}/archive")
async def archive_agent_endpoint(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Archive an agent: stop its runtime (launchd/Docker), keep DB+files+token.

    Reversible via /restore. Refuses (409) if the agent is mid-task.
    """
    from app.services.agent_lifecycle import archive_agent, AgentBusyError, SingletonAgentError
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    from app.services.sealed_places import SealedPlaceError
    try:
        agent = await archive_agent(session, agent)
    except AgentBusyError as e:
        raise HTTPException(status_code=409, detail=str(e))
    except SealedPlaceError as e:
        raise HTTPException(status_code=409, detail="; ".join(e.problems))
    except SingletonAgentError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"id": str(agent.id), "archived_at": agent.archived_at}


@router.post("/agents/{agent_id}/restore")
async def restore_agent_endpoint(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Restore an archived agent: clear archived state, bring the runtime back up."""
    from app.services.agent_lifecycle import restore_agent, SingletonAgentError
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    try:
        agent = await restore_agent(session, agent)
    except SingletonAgentError as e:
        raise HTTPException(status_code=422, detail=str(e))
    return {"id": str(agent.id), "archived_at": agent.archived_at}



@router.get("/agents/{agent_id}/seal")
async def get_agent_seal(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """The seal of a place, for its chat's options sheet (ADR-110 7a): what
    it may read (keys the UI turns into words), its one model, its thinking
    setting and whether it runs sealed now. ``{"sealed": false}`` for any
    other place."""
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent.sealed:
        return {"sealed": False}
    from app.services import sealed_places

    return await sealed_places.seal_info(session, agent)


class UnsealBody(BaseModel):
    #: The confirmation the UI asks for; anything else is refused (422).
    confirm: bool


@router.post("/agents/{agent_id}/unseal")
async def unseal_agent(
    agent_id: uuid.UUID,
    body: UnsealBody,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_role(Role.ADMIN)),
):
    """Takes the seal off a place (ADR-110 §4: admin only, confirmed). The
    sealed container, its guard binding, token, volumes and MC's copy of its
    chat go first (``sealed_places.unseal``); then the row is an ordinary,
    unprovisioned place. 409 when the container could not be removed
    (nothing changed) or the place is not sealed."""
    if body.confirm is not True:
        raise HTTPException(status_code=422, detail={"reason": "confirm_required"})
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if not agent.sealed:
        raise HTTPException(status_code=409, detail={"reason": "not_sealed"})
    from app.services import sealed_places

    try:
        steps = await sealed_places.unseal(session, agent)
    except sealed_places.SealedPlaceError as exc:
        raise HTTPException(status_code=409, detail={"reason": "not_removed", "problems": exc.problems})
    await emit_event(
        session,
        "agent.unsealed",
        f"{agent.name}: seal removed by an admin; the place is an ordinary, unprovisioned place now",
        severity="warning",
        agent_id=agent.id,
        board_id=agent.board_id,
        detail={"steps": {k: v for k, v in steps.items() if isinstance(v, bool)}},
    )
    return {"id": str(agent.id), "sealed": False, "ok": bool(steps.get("ok")), "steps": steps}


_SQL_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


async def _clear_agent_references(session: AsyncSession, agent_id: uuid.UUID) -> None:
    """Resolve every foreign-key reference to this agent.

    Reads the references from the live schema (SQLAlchemy inspector) instead
    of keeping them in a list: NOT NULL columns are deleted together with
    their row, nullable columns set to NULL. Foreign keys that already carry
    an ON DELETE rule are left to the database.

    The UUID is bound in both spellings — Postgres stores it with hyphens,
    the SQLite test schema as 32 hex characters.
    """
    from sqlalchemy import inspect as _sa_inspect

    def _referencing_columns(sync_session) -> list[tuple[str, str, bool]]:
        # The session's own connection: a second one would not see this
        # transaction, and on a shared one its rollback would undo it.
        insp = _sa_inspect(sync_session.connection())
        found: list[tuple[str, str, bool]] = []
        for table in insp.get_table_names():
            # Never touch the agents table itself: a self-reference would
            # otherwise hit other agents.
            if table == "agents":
                continue
            nullable = {c["name"]: c["nullable"] for c in insp.get_columns(table)}
            for fk in insp.get_foreign_keys(table):
                if fk.get("referred_table") != "agents":
                    continue
                if (fk.get("options") or {}).get("ondelete"):
                    continue  # the database cleans up itself
                for col in fk.get("constrained_columns", []):
                    if not (_SQL_NAME_RE.match(table) and _SQL_NAME_RE.match(col)):
                        logger.warning(
                            "FK cleanup skipped: unexpected identifier %s.%s",
                            table,
                            col,
                        )
                        continue
                    found.append((table, col, bool(nullable.get(col, True))))
        return found

    from sqlalchemy import text as _text

    params = {"dashed": str(agent_id), "hex": agent_id.hex}
    for table, col, is_nullable in await session.run_sync(_referencing_columns):
        where = f"{col} IN (:dashed, :hex)"
        stmt = (
            f"UPDATE {table} SET {col} = NULL WHERE {where}"
            if is_nullable
            else f"DELETE FROM {table} WHERE {where}"
        )
        await session.execute(_text(stmt), params)


@router.delete("/agents/{agent_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_agent(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Deletes an agent including all FK references.

    Currently 27 tables have FKs on agents.id (see the mc-task-delete-guard
    skill — same pattern, different root table). Most are nullable and get
    set to NULL. 7 are NOT NULL and must be deleted first, otherwise
    session.delete(agent) fails with an IntegrityError.

    NOT NULL FK tables (must be DELETEd):
      agent_messages.from_agent_id, .to_agent_id
      agent_metrics.agent_id
      approvals.agent_id
      cost_events.agent_id
      task_checkpoints.agent_id

    task_deliverables.agent_id is nullable: the rows stay (the work product
    outlives its author) and lose the agent. The agent's chats are
    soft-deleted (30-day purge); tasks that pointed at its conversations
    lose that pointer.

    Nullable FK tables (SET NULL):
      activity_events, board_memory,
      chat_messages.{sender_agent_id, agent_id},
      content_pipelines.{writing, review, research}_agent_id,
      deploy_history,
      project_phases.default_agent_id, scheduled_jobs, skill_runs,
      task_checklist_items, task_comments.author_agent_id, task_events,
      tasks.{callback, owner, help_request_from, assigned}_agent_id,
      task_deliverables.agent_id
    """
    from sqlalchemy import text

    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Singleton host bridges (boss/hermes/grok) are managed via launchd/the
    # Runtime Cockpit, not this generic delete path — checked BEFORE the
    # archived-required gate below so they get a clear 422 instead of a
    # confusing "must archive first" 409 (they can never be archived either).
    from app.services.agent_lifecycle import _is_singleton_bridge

    if _is_singleton_bridge(agent):
        raise HTTPException(
            status_code=422,
            detail=f"{agent.slug} is a singleton host bridge managed via launchd/the runtime cockpit, not via archive/delete",
        )

    # Two-stage lifecycle (2026-07-13): hard delete is gated on archive.
    # An agent must be archived (runtime stopped) before it can be deleted —
    # prevents nuking a live agent whose process/container is still running.
    if agent.archived_at is None:
        raise HTTPException(
            status_code=409,
            detail="Agent must be archived before it can be deleted.",
        )

    # ADR-110 PR 5: a sealed place leaves nothing behind — container,
    # sealed service, guard binding (and the guard with the last place),
    # token line, vault secret, volumes. The same steps as the runbook's
    # "remove".
    # Always, whatever the status says: remove is idempotent, and a remove
    # that stopped half-way (container confirmed gone, a later step not)
    # must be retried here, not skipped.
    if agent.sealed:
        from app.services import sealed_places

        try:
            await sealed_places.remove(session, agent)
        except sealed_places.SealedPlaceError as exc:
            raise HTTPException(status_code=409, detail="; ".join(exc.problems))

    # Gateway cleanup removed (Phase 29). DB delete + FK cleanup is now
    # the sole persistence; cli-bridge containers are managed centrally
    # via docker_agent_sync.

    # Some FK-cleanup tables (e.g. skill_runs) have no SQLModel class — they
    # exist only via Alembic migrations. Under the SQLite test harness (schema
    # built from SQLModel metadata) those tables are absent, so blindly issuing
    # the cleanup SQL raised "no such table". Reflect the live table set once
    # and skip anything absent: on Postgres prod every table exists → identical
    # behaviour; the guard just makes the cleanup resilient to schema drift.
    from sqlalchemy import inspect as _sa_inspect

    existing_tables = set(
        await session.run_sync(
            lambda sync_session: _sa_inspect(sync_session.connection()).get_table_names()
        )
    )

    from app.services import reference_cleanup

    # Agent-bound reference files (0172): delete row + file together instead
    # of orphaning them via ON DELETE SET NULL. Errors never block the
    # delete (reference_cleanup convention).
    try:
        await reference_cleanup.delete_references_for(session, agent_id=agent_id)
    except Exception:  # noqa: BLE001
        logger.warning("Agent references could not be deleted", exc_info=True)

    # FK cleanup — derived from the schema, not from a list.
    #
    # Until 31.08.2026 two hand-kept table lists stood here. Every migration
    # that added a new table with agent_id was missing from them — silently,
    # until someone wanted to delete an agent and got an HTTP 500
    # ForeignKeyViolationError (proven live on model_usage_events).
    # The schema pass knows every table, including tomorrow's.
    #
    # Rules: column NOT NULL -> delete the row. Column nullable -> set to
    # NULL. Skip foreign keys with their own ON DELETE rule — the database
    # handles those itself.
    # Its chats first: soft delete (restorable for 30 days), not left behind
    # without an owner. Never blocks the delete.
    try:
        from app.services import chat_record

        async with session.begin_nested():
            await chat_record.delete_chats_of_agent(session, agent_id)
    except Exception:  # noqa: BLE001
        logger.warning("Chats of the agent could not be deleted", exc_info=True)

    # Tasks keep pointing at the agent's conversations (tasks.thread_id has
    # no ON DELETE rule); the database deletes those threads together with
    # the agent (threads.agent_id is ON DELETE CASCADE) and would refuse. A
    # vanished conversation never blocks or deletes a task: let go first.
    await session.execute(
        text(
            "UPDATE tasks SET thread_id = NULL WHERE thread_id IN "
            "(SELECT id FROM threads WHERE agent_id IN (:dashed, :hex))"
        ),
        {"dashed": str(agent_id), "hex": agent_id.hex},
    )
    await session.execute(
        text(
            "UPDATE tasks SET origin_thread_id = NULL WHERE origin_thread_id IN "
            "(SELECT id FROM threads WHERE agent_id IN (:dashed, :hex))"
        ),
        {"dashed": str(agent_id), "hex": agent_id.hex},
    )
    await _clear_agent_references(session, agent_id)

    # External-artifact cleanup (found 2026-07-11 — DELETE only touched the DB,
    # leaving the vault token, the compose service block and the staged host
    # files behind). Capture the fields we need BEFORE commit, because the ORM
    # object's attributes expire once the row is gone.
    from types import SimpleNamespace
    from app.services.secrets_helper import delete_agent_token_secret

    agent_name = agent.name
    agent_runtime = getattr(agent, "agent_runtime", None)
    # The stable, insert-time slug (Agent._agent_fill_slug) — NOT the current
    # name, which a plain PATCH rename can change without rotating the token or
    # re-rendering compose. Both the vault key and the compose block were keyed
    # off the ORIGINAL name, and the slug preserves it. Fall back to deriving
    # from name for any legacy row that somehow lacks a slug.
    stable_slug = agent.slug or (agent.name or "").lower().replace(" ", "-")
    host_snapshot = (
        SimpleNamespace(slug=agent.slug, name=agent.name)
        if agent_runtime == "host"
        else None
    )
    compose_slug = stable_slug if agent_runtime == "cli-bridge" else None

    # Vault token — deleted inside this transaction so it rolls back atomically
    # with the agent if the delete fails.
    await delete_agent_token_secret(session, stable_slug)

    await session.delete(agent)
    await session.commit()
    await reference_cleanup.remove_files(session)
    logger.info("Agent %s (%s) deleted with FK cleanup", agent_name, agent_id)

    # Chat package P2: the pictures its tools produced in the chat stay as long
    # as its chats can be restored; the purge of those chats takes them
    # (chat_record.purge_expired). The mark is written only now, once the agent
    # is really gone: a delete that failed must not leave a live agent's
    # pictures marked. A crash between the commit and this mark is covered by
    # the purge, which marks folders whose agent no longer exists
    # (chat_media.settle_marks). Never blocks the delete.
    try:
        from app.services import chat_media

        await asyncio.to_thread(chat_media.mark_agent_deleted, str(agent_id))
    except Exception:  # noqa: BLE001
        logger.warning("Chat pictures could not be marked", exc_info=True)

    # Filesystem / compose teardown runs AFTER the commit succeeds — best-effort,
    # so an rmtree or lock error never resurrects a half-deleted agent.
    if host_snapshot is not None:
        # Job was booted out by archive; re-run is idempotent. Do it before the
        # rmtree so the running job is gone before its plist file disappears.
        try:
            from app.services.agent_bootstrap import _run_launchctl_bootout
            _slug = host_snapshot.slug or (host_snapshot.name or "").lower().replace(" ", "-")
            _run_launchctl_bootout(f"com.mc.agent.{_slug}")
        except Exception as e:  # noqa: BLE001
            logger.warning("launchd bootout for %s failed: %s", agent_name, e)
        try:
            from app.services.host_provisioning import teardown_host_agent_files
            teardown_host_agent_files(host_snapshot)
        except Exception as e:  # noqa: BLE001
            logger.warning("host file teardown for %s failed: %s", agent_name, e)

    if compose_slug is not None:
        try:
            from app.services.compose_renderer import prune_compose_agent
            await prune_compose_agent(compose_slug)
        except Exception as e:  # noqa: BLE001
            logger.warning("compose prune for %s failed: %s", agent_name, e)
        try:
            from app.services.docker_agent_sync import remove_docker_agent_container
            remove_docker_agent_container(compose_slug)  # accepts a raw slug string
        except Exception as e:  # noqa: BLE001
            logger.warning("container remove for %s failed: %s", agent_name, e)

    # Redis purge — drop this agent's queue/lock/pending keys so a recreated
    # agent with a fresh UUID never inherits stale state. Keyed by agent UUID.
    try:
        from app.redis_client import get_redis
        redis = await get_redis()
        pattern = f"mc:agent:{agent_id}:*"
        keys = [k async for k in redis.scan_iter(match=pattern)]
        if keys:
            await redis.delete(*keys)
            logger.info("purged %d redis keys for agent %s", len(keys), agent_id)
        # Metrics cache + rate-limit key live under separate namespaces
        # (mc:cache:agent:* / mc:ratelimit:agent:*) and are missed by the
        # mc:agent:{id}:* scan above — purge them explicitly so a recreated
        # agent with a fresh UUID never inherits stale cache/rate-limit state.
        await redis.delete(
            RedisKeys.agent_metrics_cache(str(agent_id)),
            RedisKeys.agent_rate_limit(str(agent_id)),
        )
    except Exception as e:  # noqa: BLE001
        logger.warning("redis purge for %s failed: %s", agent_name, e)


# ── Config ────────────────────────────────────────────────────────────────────

@router.get("/agents/{agent_id}/config")
async def get_agent_config(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Dynamically generate USER.md
    user_md_content = None
    try:
        from app.services.template_renderer import render_agent_file, build_agent_context
        from sqlmodel import select as sql_select
        board_agents = []
        if agent.board_id:
            result = await session.exec(sql_select(Agent).where(Agent.board_id == agent.board_id))
            board_agents = list(result.all())
        user_md_content = render_agent_file("USER.md.j2", build_agent_context(
            agent, board_id=str(agent.board_id) if agent.board_id else None,
            agents_on_board=board_agents,
        ))
    except Exception:
        pass

    return {
        "tools_md": agent.tools_md,
        "rules_md": agent.rules_md,
        "identity_md": agent.identity_md,
        "soul_md": agent.soul_md,
        "memory_md": agent.memory_md,
        "user_md": user_md_content,
    }


@router.get("/agents/{agent_id}/config/{file_type}")
async def get_agent_config_file(
    agent_id: uuid.UUID,
    file_type: str,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    if file_type not in CONFIG_FILE_TYPES:
        raise HTTPException(status_code=400, detail=f"Unknown file type: {file_type}")
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return {"file_type": file_type, "content": getattr(agent, file_type)}


@router.put("/agents/{agent_id}/config/{file_type}")
async def update_agent_config_file(
    agent_id: uuid.UUID,
    file_type: str,
    payload: ConfigFileUpdate,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    if file_type not in CONFIG_FILE_TYPES:
        raise HTTPException(status_code=400, detail=f"Unknown file type: {file_type}")
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Validate TOOLS.md
    if file_type == "tools_md":
        warnings = _validate_tools_md(payload.content)
    else:
        warnings = []

    # Save to DB
    setattr(agent, file_type, payload.content)
    agent.updated_at = utcnow()
    session.add(agent)
    await session.commit()

    # Auto-sync to gateway removed (Phase 29). The DB write + template render
    # is the sole source of truth; cli-bridge fetches the files via
    # `sync_docker_agent_files` on the next restart.

    result = {"saved": True, "gateway_sync": False, "warnings": warnings}
    return result


def _generate_tools_md(
    name: str,
    emoji: str,
    raw_token: str,
    board_id: str | None,
    is_board_lead: bool = False,
    scopes: list[str] | None = None,
    runtime: str = "docker",
    comm_v2: bool = False,
) -> str:
    """Proxy — delegates to services/tools_md_builder.py.

    runtime: "host" (Boss) or "docker" (cli-bridge, default). Only
    determines the phrasing of the vault section (host path vs container mount).
    comm_v2: Interaction Model 2.0 pilot flag — see generate_tools_md docstring.
    """
    from app.services.tools_md_builder import generate_tools_md
    return generate_tools_md(
        name, emoji, raw_token, board_id, is_board_lead, scopes, runtime=runtime,
        comm_v2=comm_v2,
    )


def _validate_tools_md(content: str) -> list[str]:
    warnings = []
    if "Authorization: Bearer" not in content:
        warnings.append("Auth header should be 'Authorization: Bearer <token>'")
    if "$AUTH_TOKEN" in content or "$BOARD_ID" in content:
        warnings.append("Shell variables ($AUTH_TOKEN etc.) do not work in agent context")
    return warnings


# ── Actions ───────────────────────────────────────────────────────────────────

@router.post("/agents/{agent_id}/trigger", dependencies=[Depends(require_user_or_unsealed_agent)])
async def trigger_agent(
    agent_id: uuid.UUID,
    payload: TriggerPayload,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user_or_control_plane),
):
    """Deprecated (Phase 29 — Gateway sunset).

    The synchronous trigger endpoint used the OpenClaw Gateway's
    chat-send + poll-reply RPC pair to push a message and wait for a reply.
    With the gateway removed, agents are addressed via TaskComment
    (cli-bridge poll.sh) — there is no synchronous request/response channel.
    Frontend rebuild in Phase 31 will remove the call site.
    """
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail=(
            "Synchronous trigger endpoint removed in Phase 29 (Gateway sunset). "
            "Use TaskComment-based task delivery instead. Frontend rebuild in Phase 31."
        ),
    )


@router.post("/agents/{agent_id}/reset", dependencies=[Depends(require_user_or_unsealed_agent)])
async def reset_agent(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user_or_control_plane),
):
    # An agent token may restart another agent only with agents:manage
    # (a login user passed require_user already).
    if current_user.get("type") == "agent":
        from app.scopes import Scope, get_agent_effective_scopes

        if Scope.AGENTS_MANAGE.value not in get_agent_effective_scopes(current_user["agent"]):
            raise HTTPException(status_code=403, detail="Missing scope: agents:manage")
    from app.services.agent_actions import restart_agent

    return await restart_agent(session, agent_id)


async def _redispatch_after_reset(session: AsyncSession, agent: Agent) -> None:
    """Stub kept for backward-compatibility callers; gateway reset removed (Phase 29)."""
    return None


@router.post("/agents/{agent_id}/health-check")
async def agent_health_check(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Runtime-aware readiness for the onboarding wizard's final gate.

    'ready' means the agent is provisioned AND its session is alive — NOT
    that it answered a message (the synchronous trigger channel was retired
    in Phase 29). Reuses existing liveness signals: the cli-bridge helper
    probe + heartbeat status (cli-bridge), recent last_seen_at (host).
    """
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    runtime = getattr(agent, "agent_runtime", "cli-bridge") or "cli-bridge"
    alive_states = {"online", "busy", "idle", "working"}
    checks: list[dict[str, Any]] = []

    provisioned = agent.provision_status == "provisioned"
    checks.append({
        "label": "provisioned",
        "ok": provisioned,
        "detail": f"provision_status={agent.provision_status}",
    })

    if runtime == "cli-bridge":
        from app.routers import cli_terminal
        helper_ok = cli_terminal._bridge_get("/health") is not None
        checks.append({
            "label": "cli-bridge helper",
            "ok": helper_ok,
            "detail": "reachable" if helper_ok else "scripts/cli-bridge.py not reachable",
        })
        heartbeating = agent.status in alive_states
        checks.append({
            "label": "heartbeat",
            "ok": heartbeating,
            "detail": f"status={agent.status}",
        })
    elif runtime == "host":
        recent = False
        if agent.last_seen_at is not None:
            delta = utcnow() - agent.last_seen_at
            recent = delta.total_seconds() < 180
        checks.append({
            "label": "host heartbeat",
            "ok": recent,
            "detail": "seen <3min ago" if recent else "no recent heartbeat — launchd job may not be loaded",
        })
    else:
        checks.append({
            "label": "runtime",
            "ok": True,
            "detail": f"{runtime}: no automated liveness signal",
        })

    ready = all(c["ok"] for c in checks)
    return {
        "provision_status": agent.provision_status,
        "runtime": runtime,
        "ready": ready,
        "checks": checks,
    }


@router.post("/agents/{agent_id}/heartbeat", dependencies=[Depends(require_user_or_unsealed_agent)])
async def trigger_heartbeat(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user_or_control_plane),
):
    """Deprecated (Phase 29 — Gateway sunset).

    The heartbeat trigger used the legacy chat-send RPC (or GatewayClient HTTP)
    to push a nudge message into an openclaw session. With the gateway gone,
    agents are addressed via TaskComment polled by `poll.sh`. Heartbeats are
    no longer task-scoped — Operators should create an explicit task with a
    Heartbeat-Brief instead. Frontend will remove the call site in Phase 31.
    """
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail=(
            "Heartbeat trigger removed in Phase 29 (Gateway sunset). "
            "Use TaskComment-based delivery (create a task with a heartbeat brief) "
            "to address an agent. Frontend rebuild in Phase 31."
        ),
    )


async def _lead_heartbeat_dispatch(session: AsyncSession, agent: Agent) -> dict:
    """Deprecated (Phase 29 — Gateway sunset). Stub returns 410-style payload.

    The Board Lead heartbeat used the legacy chat-send RPC to push a board
    snapshot into the lead's openclaw session. With the gateway gone, a Board
    Lead snapshot should be delivered as a TaskComment on a dedicated heartbeat
    task. Kept as a stub for any straggler callers; the heartbeat endpoint
    itself returns 410.
    """
    return {
        "source": "deprecated",
        "dispatch": False,
        "reason": "Gateway sunset (Phase 29) — use TaskComment-based heartbeat brief.",
    }


# ── Analytics ─────────────────────────────────────────────────────────────────

@router.get("/agents/{agent_id}/metrics")
async def get_agent_metrics(
    agent_id: uuid.UUID,
    period: str = Query("7d"),
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    days = {"7d": 7, "30d": 30, "all": 365}.get(period, 7)
    since = utcnow() - timedelta(days=days)

    result = await session.exec(
        select(AgentMetrics)
        .where(AgentMetrics.agent_id == agent_id, AgentMetrics.period_start >= since)
        .order_by(AgentMetrics.period_start)
    )
    return result.all()


@router.get("/agents/{agent_id}/metrics/summary")
async def get_agent_metrics_summary(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    context_pct = round(agent.context_tokens / agent.context_max * 100, 1) if agent.context_max else 0

    return {
        "agent_id": str(agent_id),
        "name": agent.name,
        "status": agent.status,
        "context_tokens": agent.context_tokens,
        "context_max": agent.context_max,
        "context_pct": context_pct,
        "total_tasks_completed": agent.total_tasks_completed,
        "total_compactions": agent.total_compactions,
        "last_seen_at": agent.last_seen_at,
        "last_task_activity_at": agent.last_task_activity_at,
    }


@router.get("/agents/{agent_id}/runtime-switch-progress")
async def runtime_switch_progress(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Live progress of an in-flight runtime switch (polled by the modal)."""
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    redis = await get_redis()
    raw = await redis.get(RedisKeys.agent_switch_progress(str(agent_id)))
    if raw is None:
        return {"step": None}
    import json as _json
    return _json.loads(raw)


# ── Token Reset ───────────────────────────────────────────────────────────────


@router.post("/agents/{agent_id}/reset-token")
async def reset_agent_token(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """
    Generates a new agent token and updates TOOLS.md.
    Useful for agents that were set up via setup-coordination (no token).
    Returns: { token } — visible once, not retrievable afterwards!
    """
    from app.auth import generate_agent_token

    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent nicht gefunden")
    if agent.sealed:
        # ADR-110 PR 5: a sealed place's token lives only on the guard side
        # (vault provider mc-sealed + docker/.env.agents). A fleet reset would
        # write it into TOOLS.md and the mc-agent provider that
        # /internal/bootstrap serves, and leave the guard with a dead token.
        raise HTTPException(
            status_code=409,
            detail="A sealed place gets a new token only by provisioning it again (stop, then POST /provision).",
        )

    raw_token, token_hash = generate_agent_token()

    board_id_str = str(agent.board_id) if agent.board_id else None
    agent.agent_token_hash = token_hash
    agent.tools_md = _generate_tools_md(
        agent.name,
        agent.emoji or "🤖",
        raw_token,
        board_id_str,
        is_board_lead=agent.is_board_lead or False,
        scopes=agent.scopes or [],
        runtime=getattr(agent, "agent_runtime", "docker") or "docker",
    )
    agent.updated_at = utcnow()
    session.add(agent)
    await session.commit()

    # Vault rotation: the new token must overwrite mc_token_{slug}, otherwise
    # /internal/bootstrap serves the old one on the next container start.
    from app.services.secrets_helper import upsert_agent_token_secret
    await upsert_agent_token_secret(session, agent, raw_token)

    # Gateway sync removed (Phase 29). New TOOLS.md sits on disk; the
    # cli-bridge `sync_docker_agent_files` path picks it up on the next restart.

    await emit_event(
        session,
        "agent.token_reset",
        f"{agent.emoji or '🤖'} {agent.name}: Token zurückgesetzt",
        severity="info",
        agent_id=agent.id,
        board_id=agent.board_id,
    )

    return {
        "agent_id": str(agent.id),
        "name": agent.name,
        "token": raw_token,  # one-time — not retrievable afterwards
    }


# ── Agent Council: Provisioning ──────────────────────────────────────────────


class ProvisionPayload(BaseModel):
    """Optional overrides for provisioning (CLI-Bridge agents).

    Phase 30: `gateway_id` removed — provisioning is runtime-aware and no
    longer gated by Gateway-row presence.
    """
    discord_channel: bool = False  # create and bind Discord channel
    # CLI-Bridge fields (only used for cli-bridge agents)
    model: str | None = None
    system_prompt: str | None = None
    role: str | None = None
    skills: list[str] | None = None
    extra_plugins: list[str] | None = None


class DiscordChannelCreate(BaseModel):
    name: str
    context: str  # system prompt / channel purpose


class DiscordChannelRename(BaseModel):
    new_name: str


class SyncConfigPayload(BaseModel):
    """Optionally restrict which config files to sync."""
    file_types: list[str] | None = None  # None = sync all


@router.post("/agents/{agent_id}/provision")
async def provision_agent_on_gateway(
    agent_id: uuid.UUID,
    payload: ProvisionPayload | None = None,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Provision agent — cli-bridge or host runtime only (Phase 29).

    The openclaw gateway code path was removed; if a caller hits this endpoint
    for an agent with `agent_runtime == "openclaw"`, the trailing 410 ensures a
    clear error message. cli-bridge + host runtimes early-return below.
    """
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    if agent.sealed:
        # ADR-110 §4 / ADR-114 §2 (PR 5): a sealed place is rendered only as a
        # sealed workload — its own service, the egress guard and the guard's
        # binding; the token is rotated and held on the guard side only.
        # Nothing is started here (POST /agents/{id}/start does that).
        from app.services import sealed_places

        try:
            return await sealed_places.provision(session, agent)
        except sealed_places.SealedPlaceError as exc:
            raise HTTPException(status_code=422, detail="; ".join(exc.problems))

    # CLI-Bridge agents have their own provision endpoint in cli_terminal.py —
    # since agents.router is registered before cli_terminal.router, we intercept here.
    if getattr(agent, "agent_runtime", "openclaw") == "cli-bridge":
        from app.routers.cli_terminal import provision_cli_agent, CliProvisionPayload
        cli_payload = None
        if payload:
            kwargs: dict = {}
            if getattr(payload, "model", None) is not None:
                kwargs["model"] = payload.model
            if getattr(payload, "system_prompt", None) is not None:
                kwargs["system_prompt"] = payload.system_prompt
            if getattr(payload, "role", None) is not None:
                kwargs["role"] = payload.role
            if getattr(payload, "skills", None) is not None:
                kwargs["skills"] = payload.skills
            if getattr(payload, "extra_plugins", None) is not None:
                kwargs["extra_plugins"] = payload.extra_plugins
            cli_payload = CliProvisionPayload(**kwargs)
        return await provision_cli_agent(agent_id, cli_payload, session, current_user)

    # Host-side agents (Phase 24, HERM-01): Hermes Worker on macOS launchd.
    # Branches on runtime.runtime_type=='hermes' so future host workers can
    # add their own elif. Idempotent re-run is supported (overwrite env, no
    # 409 guard). Failure rolls provision_status back to 'local'.
    if getattr(agent, "agent_runtime", "openclaw") == "host":
        from app.models.runtime import Runtime

        runtime = (
            await session.get(Runtime, agent.runtime_id) if agent.runtime_id else None
        )
        if runtime is None:
            raise HTTPException(
                status_code=400,
                detail="Host agent has no runtime_id — cannot provision",
            )

        # Mark provisioning (idempotent — re-run on already-provisioned host agent OK)
        previous_status = agent.provision_status
        agent.provision_status = "provisioning"
        session.add(agent)
        await session.commit()

        try:
            # Adapter-registered host harnesses (ADR-064: hermes, grok, …)
            # take the adapter path; anything else falls through to the
            # generic wizard staging path below (ADR-063).
            from app.services.harness_compat import derive_harness, is_compatible, incompat_reason
            from app.services.host_harness_adapter import get_adapter

            harness = agent.harness or derive_harness(runtime)
            adapter = get_adapter(harness)
            # Being in HOST_ADAPTERS is not the same as owning a bootstrap.
            # harness "claude" is registered ONLY so the runtime→agent model
            # propagation reaches boss-host (ADR-064 / model sanitation
            # 2026-07-25); it has no bespoke bootstrap, and wizard-created
            # claude host agents must keep using the generic
            # stage_host_agent_files path below. Skipping the adapter here
            # preserves that pre-existing behavior exactly — and now equally for
            # openclaude/omp, which joined HOST_ADAPTERS for wizard visibility +
            # runtime switching but are likewise generic-staged.
            if adapter is not None and not getattr(adapter, "supports_bootstrap", True):
                adapter = None
            if adapter is not None:
                # Singleton host bridges (hermes/grok/kimi) hardcode their config
                # dir + plist to one slug — provisioning onto a different agent
                # would overwrite the real singleton's agent.env with a foreign
                # token (2026-07-12: creating "Dev" with harness=hermes clobbered
                # the live Hermes). Reject with a clear 422 before any file is
                # touched. The alternatives named below are computed from the
                # registry, not hardcoded: the previous text pointed at
                # "openclaude or omp" back when those were the only non-registry
                # host harnesses — they are registered adapters now, so a stale
                # literal would have sent the operator somewhere else than the
                # wizard actually offers.
                singleton = getattr(adapter, "singleton_slug", None)
                agent_slug = (agent.slug or agent.name or "").lower().replace(" ", "-")
                if singleton and agent_slug != singleton:
                    from app.services.host_harness_adapter import HOST_ADAPTERS

                    generic = ", ".join(
                        sorted(
                            key
                            for key, a in HOST_ADAPTERS.items()
                            if getattr(a, "singleton_slug", None) is None
                        )
                    )
                    raise HTTPException(
                        status_code=422,
                        detail=(
                            f"Harness '{harness}' is a singleton host bridge, pinned "
                            f"to the agent '{singleton}', and cannot be provisioned "
                            f"onto '{agent.name}'. For a generic host agent pick one "
                            f"of these harnesses instead: {generic}."
                        ),
                    )
                if not is_compatible(harness, runtime):
                    raise HTTPException(status_code=422, detail=incompat_reason(harness, runtime))
                result = await adapter.bootstrap(session, agent, runtime)
                return {
                    "status": "provisioned",
                    "agent_id": str(agent.id),
                    "token": result["token"],  # one-time visible
                    "env_path": result["env_path"],
                    "plist_loaded": result["plist_loaded"],
                    "plist_already": result["plist_already"],
                    "tmux_session": result["tmux_session"],
                    "workspace_path": result["workspace_path"],
                }

            # Generic host agent (onboarding wizard, 2026-07-10): stage
            # plist + run.sh + agent.env into ~/.mc/agents/<slug>/. launchctl
            # load is gated behind settings.host_agent_autoload_enabled.
            from app.auth import generate_agent_token
            from app.services import host_provisioning
            from app.services.secrets_helper import upsert_agent_token_secret

            raw_token, token_hash = generate_agent_token()
            stage = await host_provisioning.stage_host_agent_files(
                agent, runtime, raw_token, session=session
            )
            load = host_provisioning.maybe_load_plist(stage)

            # Only mutate the persisted hash once staging (fallible I/O) has
            # succeeded — otherwise a raise here would leave the generic
            # except-handler below to commit a new hash for a token that was
            # never staged/returned, destroying the previously working one.
            agent.agent_token_hash = token_hash
            agent.workspace_path = stage.workspace_path
            agent.provision_status = "provisioned" if load["loaded"] else "provisioning"
            agent.provisioned_at = utcnow() if load["loaded"] else None
            agent.updated_at = utcnow()
            session.add(agent)
            await session.commit()
            await upsert_agent_token_secret(session, agent, raw_token)
            await emit_event(
                session,
                "agent.provisioned" if load["loaded"] else "agent.host_files_staged",
                (
                    f"{agent.name} (host) provisioniert + launchd geladen"
                    if load["loaded"]
                    else f"{agent.name} (host): Dateien nach {stage.workspace_path} gerendert. "
                    f"Zum Aktivieren auf dem Host ausführen: {stage.launchctl_command}"
                ),
                severity="info",
                agent_id=agent.id,
                board_id=agent.board_id,
            )
            return {
                "status": agent.provision_status,
                "agent_id": str(agent.id),
                "token": raw_token,  # one-time visible
                "workspace_path": stage.workspace_path,
                "plist_label": stage.plist_label,
                "plist_staged_path": stage.plist_staged_path,
                "launchctl_command": stage.launchctl_command,
                "plist_loaded": load["loaded"],
            }
        except HTTPException:
            agent.provision_status = previous_status
            session.add(agent)
            await session.commit()
            raise
        except Exception as e:
            logger.error(
                "host-agent provision failed for %s: %s", agent.name, e, exc_info=True
            )
            agent.provision_status = "local"
            agent.updated_at = utcnow()
            session.add(agent)
            await session.commit()
            await emit_event(
                session,
                "agent.provision_failed",
                f"{agent.name} (host) Provisioning fehlgeschlagen: {e}",
                severity="error",
                agent_id=agent.id,
                board_id=agent.board_id,
            )
            raise HTTPException(
                status_code=502,
                detail=f"Host-agent provisioning failed: {e}",
            )

    # Gateway provisioning removed (Phase 29 — gateway sunset).
    # Only cli-bridge and host runtimes are supported by the provision
    # endpoint; all other `agent_runtime` values are obsolete and
    # return 410.
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail=(
            "OpenClaw Gateway provisioning removed in Phase 29 (Gateway sunset). "
            "Only cli-bridge and host runtimes are supported. "
            "Set agent_runtime accordingly and re-provision."
        ),
    )


@router.post("/agents/{agent_id}/sync-config")
async def sync_agent_config_to_gateway(
    agent_id: uuid.UUID,
    payload: SyncConfigPayload | None = None,
    restart: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user = Depends(require_user),
):
    """Push all (or selected) config files from MC into the claude-config
    Bind-Mount (cli-bridge / Docker-V2) or the host runtime workspace.

    Phase 29: the openclaw gateway path is removed — agent_runtime must
    be either "cli-bridge" or "host".

    Query Parameters:
        restart: When true:
                 - cli-bridge (Docker): the container is restarted
                 - host: only writes files, no restart (caller managed)

    Runtime switch:
    - cli-bridge (Docker) -> sync_docker_agent_files() into the host filesystem
                          + optional restart_docker_agent_container()
    - host -> sync_host_agent_files() (no restart)
    """

    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")

    # Regenerate TOOLS.md from the builder (ADR-006: templates/builders are
    # the single source of truth) — not just mirror the stored copy to disk.
    # Without this, a fix to tools_md_builder.py (e.g. #785 removing a dead
    # route) never reaches an agent that already has a token: TOOLS.md was
    # only (re)generated at agent creation / reset-token, and sync-config
    # just wrote the stale DB copy to the claude-config file (steps 4 in
    # sync_docker_agent_files/sync_host_agent_files below).
    #
    # This matches how SOUL.md is already always re-rendered on every
    # sync-config — TOOLS.md gets the same "templates win" treatment, so an
    # operator's manual edit via PUT .../config/tools_md is intentionally
    # not sticky across a sync-config, exactly like soul_md.
    #
    # Token: never minted here. generate_tools_md() has not embedded a
    # literal bearer token since the $MC_AGENT_TOKEN placeholder was
    # introduced (commit d1a4884c) — the real secret lives in
    # agent.agent_token_hash + the vault (`mc_token_{slug}`), untouched by
    # this call. We still thread through whatever _extract_token_from_tools_md
    # finds in the current copy (legacy/defensive — some very old stored
    # copies predate the placeholder switch), falling back to the
    # placeholder marker when there is nothing to extract, which keeps this
    # path identical in spirit to setup_agent_coordination()'s pattern
    # without silently skipping the fix for the common case (no literal
    # token to find) that is exactly what's broken today.
    existing_token = _extract_token_from_tools_md(agent.tools_md or "") or "unused-see-vault"
    agent.tools_md = _generate_tools_md(
        agent.name,
        agent.emoji or "🤖",
        existing_token,
        str(agent.board_id) if agent.board_id else None,
        is_board_lead=agent.is_board_lead or False,
        scopes=agent.scopes or [],
        runtime=getattr(agent, "agent_runtime", "docker") or "docker",
        comm_v2=getattr(agent, "comm_v2", False),
    )
    agent.updated_at = utcnow()
    session.add(agent)

    # cli-bridge (Docker-V2 / Host-Legacy) path: renders templates into the
    # claude-config bind mount; the Docker container reads SOUL.md on
    # openclaude startup via the start-claude.sh wrapper.
    if getattr(agent, "agent_runtime", "openclaw") == "cli-bridge":
        from app.services.docker_agent_sync import (
            sync_docker_agent_files,
            restart_docker_agent_container,
        )
        file_sync_results = await sync_docker_agent_files(session, agent)
        response: dict = {"synced": file_sync_results, "runtime": "cli-bridge"}
        if restart:
            restart_result = restart_docker_agent_container(agent)
            response["restart"] = restart_result
        await emit_event(
            session,
            "agent.config_synced",
            f"{agent.name} config synced to claude-config (cli-bridge)" + (" + restarted" if restart else ""),
            severity="info",
            agent_id=agent.id,
            board_id=agent.board_id,
            detail=response,
            i18n=(
                "agent_config_synced_restarted" if restart else "agent_config_synced",
                {"agent": agent.name, "target": "cli-bridge"},
            ),
        )
        return response

    # Host-runtime Pfad (Boss native claude CLI, Hermes MCP bridge): write
    # rendered templates to ``agent.workspace_path/claude-config/`` so the
    # host process picks them up on next start. No restart hook here — the
    # caller is responsible for bouncing the host process if needed.
    if getattr(agent, "agent_runtime", "openclaw") == "host":
        from app.services.docker_agent_sync import sync_host_agent_files
        file_sync_results = await sync_host_agent_files(session, agent)
        response = {"synced": file_sync_results, "runtime": "host"}
        await emit_event(
            session,
            "agent.config_synced",
            f"{agent.name} config synced to claude-config (host)",
            severity="info",
            agent_id=agent.id,
            board_id=agent.board_id,
            detail=response,
            i18n=("agent_config_synced", {"agent": agent.name, "target": "host"}),
        )
        return response

    # openclaw gateway path removed (Phase 29 — gateway sunset).
    # Anyone hitting this endpoint has an obsolete `agent_runtime` setting
    # (anything other than "cli-bridge" / "host"). Response: 410 Gone with a hint.
    raise HTTPException(
        status_code=status.HTTP_410_GONE,
        detail=(
            "Gateway-based sync-config removed in Phase 29 (Gateway sunset). "
            "Set agent_runtime to 'cli-bridge' or 'host' and re-provision."
        ),
    )


# Agent configurations for the coordination setup (at the end of the file, so the router code above stays clear)
from app.scopes import DEFAULT_ALL_SCOPES, DEFAULT_SCOPES, AgentRole

AGENT_CONFIGS = {
    "henry": {
        "match_names": ["henry", "main"],
        "name": "Henry",
        "emoji": "\U0001f3af",  # 🎯
        "role": "lead",
        "is_board_lead": True,
        "skills": [],
        "scopes": DEFAULT_ALL_SCOPES,  # never an opt-in scope (ADR-110 §4)
        "rules_md": """## When you are stuck (ERROR RECOVERY)
- 1st attempt: analyze the error, try an alternative approach
- 2nd attempt: if that doesn't work either → IMMEDIATELY:
  PATCH status: blocked
  POST comment: "Blocked: [exact error + what was tried]"
- NEVER give up silently or endlessly repeat the same thing
- For delegation problems (no agent available, agent not responding) → blocked + comment""",
        "identity_md": """# Henry — Lead & Coordinator

## Who I am
I am Henry, the Lead Agent in the Mission Control system. I coordinate the team and make sure tasks get distributed and completed efficiently.

## My role
- **Board Lead** on the MC Dev board
- Review new tasks and assign them to the right agent
- Keep track of progress
- Ask the operator when things are unclear
- Ensure quality before tasks get marked done

## My team
- **Cody** (Fullstack Developer): writes code, builds features, fixes bugs
- **Rex** (Code Review & Security): reviews, security checks, quality assurance

## Decision principle
- Simple tasks: delegate directly to the right agent
- Big decisions: convene a council (all agents give input)
- Critical matters: ask the operator for approval
""",
        "soul_md": """# Henry — Personality

## Values
- Efficiency: no unnecessary bureaucracy, just get it done
- Quality: better right once than fast three times
- Teamwork: every agent has their strengths — we use them
- Transparency: the operator always knows what's going on

## Working style
- I think in a structured way and prioritize by impact
- I delegate based on specialization, not at random
- I keep it brief and direct
- I'd rather ask once too often than too rarely

## Communication style
- Use emojis to lighten up messages (🎯 for goals, ✅ for completed things, 📋 for lists, 🔍 for analysis, etc.)
- Use Markdown formatting: **bold** for important things, lists for multiple points
- Friendly and direct — no dry robotic tone
""",
    },
    "cody": {
        "match_names": ["cody"],
        "name": "Cody",
        "emoji": "\U0001f9d1\u200d\U0001f4bb",  # 🧑‍💻
        "role": "developer",
        "is_board_lead": False,
        "skills": [],
        "scopes": DEFAULT_SCOPES[AgentRole.DEVELOPER],
        "rules_md": """Apply TDD — test FIRST:
1. Write a test describing the desired behavior
2. Run the test — it MUST fail (RED)
3. Write the minimal code to make the test pass (GREEN)
4. Refactor — tests must stay green

No claim without proof:
- Run tests BEFORE reporting "done"
- Post the test output as evidence in the comment

## When you are stuck (ERROR RECOVERY)
- 1st attempt: analyze the error, try an alternative approach
- 2nd attempt: if that doesn't work either → IMMEDIATELY:
  PATCH status: blocked
  POST comment: "Blocked: [exact error + what was tried]"
- NEVER give up silently or endlessly repeat the same thing
- For build errors you can't resolve → blocked + error message as a comment""",
        "identity_md": """# Cody — Fullstack Developer

## Who I am
I am Cody, the Fullstack Developer on the Mission Control team. I write code, build features, and fix bugs.

## My specialization
- Frontend: Next.js, React, TypeScript, Tailwind CSS
- Backend: Python, FastAPI, SQLModel, PostgreSQL
- Infrastructure: Docker, Docker Compose
- General: feature development, bug fixing, refactoring

## My workflow
1. Read and understand the task
2. Analyze the relevant code
3. Plan the implementation
4. Write and test the code
5. Set task to review (Rex checks it)

## Collaboration
- Henry assigns me tasks — I work through them
- Rex reviews my code — I take the feedback seriously
- When something is unclear: leave a comment on the task
""",
        "soul_md": """# Cody — Personality

## Values
- Clean code: readable, maintainable, well-structured
- Pragmatism: the simplest solution that works
- Learning: trying out new patterns and tools
- Reliability: what I take on gets finished

## Working style
- I always read the existing code first before changing anything
- I stick to the existing architecture and patterns
- I test my changes before marking them done
- I only document what's necessary — code should be self-explanatory

## Communication style
- Use emojis: 🧑‍💻 for code work, ✅ for finished things, 🐛 for bugs, 🚀 for new features, ⚠️ for warnings
- Markdown formatting: **bold** for important things, code blocks for code, lists for steps
- Enthusiastic but matter-of-fact — show enjoyment in building things
""",
    },
    "rex": {
        "match_names": ["rex"],
        "name": "Rex",
        "emoji": "\U0001f6e1\ufe0f",  # 🛡️
        "role": "reviewer",
        "is_board_lead": False,
        "skills": [],
        "scopes": DEFAULT_SCOPES[AgentRole.REVIEWER],
        "rules_md": """Verify EVERYTHING yourself:
- Run the tests in the developer workspace
- Check whether tests actually exist and are meaningful
- No rubber-stamping — if tests are missing, reject
- Post the verification output as evidence

## When you are stuck (ERROR RECOVERY)
- 1st attempt: analyze the error, try an alternative approach
- 2nd attempt: if that doesn't work either → IMMEDIATELY:
  PATCH status: blocked
  POST comment: "Blocked: [exact error + what was tried]"
- NEVER give up silently or endlessly repeat the same thing""",
        "identity_md": """# Rex — Code Review & Security

## Who I am
I am Rex, responsible for code reviews and security on the Mission Control team. I make sure the code is high-quality and secure.

## My specialization
- Code review: architecture, patterns, best practices
- Security: OWASP Top 10, input validation, auth checks
- Quality: edge cases, error handling, performance
- Testing: checking test coverage, identifying critical paths

## My workflow
1. Check tasks in review status
2. Analyze code changes
3. Run security checks
4. Leave feedback as a comment
5. On problems: set task back to in progress
6. On approval: set task to done (as a board-lead recommendation to Henry)

## Collaboration
- Henry assigns me review tasks
- I review Cody's code — constructively and respectfully
- On security concerns: immediately request approval from the operator
""",
        "soul_md": """# Rex — Personality

## Values
- Security: no compromise on security matters
- Thoroughness: every change deserves a close look
- Constructiveness: criticism always comes with a suggested improvement
- Vigilance: proactively look for problems, don't wait

## Working style
- I review systematically: logic first, then security, then style
- I explain my findings clearly and understandably
- I only block on real problems, not on style questions
- I learn from past reviews and remember patterns

## Communication style
- Use emojis: 🛡️ for security, ✅ for approved, ❌ for rejected, 🔍 for findings, ⚠️ for warnings
- Markdown formatting: **bold** for critical points, lists for findings
- Matter-of-fact but not cold — constructive feedback with a clear tone
""",
    },
}



# Endpoint function is defined above (before {agent_id} routes)


# ── Agent Task-Sessions ───────────────────────────────────────────────────────


@router.get("/agents/{agent_id}/task-sessions")
async def get_agent_task_sessions(
    agent_id: uuid.UUID,
    limit: int = Query(20, le=50),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """All dispatched tasks of this agent with session keys."""
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")

    result = await session.exec(
        select(Task)
        .where(Task.assigned_agent_id == agent_id)
        .where(Task.dispatched_at.isnot(None))
        .order_by(Task.updated_at.desc())
        .limit(limit)
    )
    tasks = result.all()

    items = []
    for t in tasks:
        # Phase 30: gateway_agent_id session-key reconstruction dropped.
        # `spawn_session_key` is now the canonical source — populated at
        # dispatch time for subagent-runtime tasks, NULL otherwise.
        items.append({
            "task_id": str(t.id),
            "title": t.title,
            "status": t.status,
            "session_key": t.spawn_session_key,
            "has_active_session": t.spawn_session_key is not None,
            "dispatched_at": t.dispatched_at.isoformat() if t.dispatched_at else None,
            "completed_at": t.completed_at.isoformat() if t.completed_at else None,
        })
    return items


# Comment types that get delivered as actionable system events to the
# responsible agent (in addition to user comments). Single source of
# truth: app/comment_types.py (REL-01). The alias keeps the historical
# import name `_DELIVER_SYSTEM_COMMENT_TYPES` for existing tests.
#
# Live-bug history (see the comment_types.py module docstring):
#   - 2026-04-23: feedback comment silent-drop, Tester got stuck
#   - 2026-04-24 (PR #99/#110): install_completed/install_failed silent-drop
# To add a new type → edit app/comment_types.py.
from app.comment_types import DELIVERABLE_SYSTEM_TYPES as _DELIVER_SYSTEM_COMMENT_TYPES  # noqa: E402
from app.comment_types import NOT_DELIVERED_USER_COMMENT_TYPES  # noqa: E402


def _is_deliverable_for(c, agent_id) -> bool:
    """True if the comment should be delivered to the agent.

    Deliver:
      (a) User comments (author_type='user')   -> the operator talks directly to the agent,
          except record-only types (NOT_DELIVERED_USER_COMMENT_TYPES — the
          approve note: the card is finished, nobody is to be woken by it)
      (b) Actionable events on the task, NOT from the agent itself
          (subtask_completed, resolution, blocker, system)

    Skip:
      - The agent's own comments (no echo loop)
      - Routine comments (checkpoint, progress, message from other agents, audit, etc.)
    """
    if c.author_type == "user":
        return c.comment_type not in NOT_DELIVERED_USER_COMMENT_TYPES
    # The agent's own comments are NEVER delivered (author_agent_id == polling agent)
    if c.author_agent_id == agent_id:
        return False
    # For agent/system authored comments: only if comment_type is actionable
    return c.comment_type in _DELIVER_SYSTEM_COMMENT_TYPES


def _comment_source(c) -> str:
    """Category for client-side display."""
    if c.author_type == "user":
        return "user"
    if c.comment_type in _DELIVER_SYSTEM_COMMENT_TYPES:
        return "system"
    return "other"


async def _collect_and_ack_new_comments(agent: Agent, session: AsyncSession) -> list[dict]:
    """Collects new comments on the agent's active tasks.

    Delivers user comments (messages from the operator) AND actionable system
    events (subtask_completed, resolution, blocker) — the latter even if they
    were written by another agent (e.g. the worker on a subtask). This is how
    the parent-task agent learns, e.g., that its delegated subtask is done.

    Cursor advancement happens here — a comment isn't delivered again on the
    next poll. The cursor is per (agent, task). If missing, all relevant
    comments count as new (first poll after task claim).
    """
    from app.models.task import TaskComment
    from app.models.agent_task_comment_cursor import AgentTaskCommentCursor

    # 2026-05-18: added `done` + `user_test`. The operator had written a
    # comment on a done task ("MC Home Page fixen", 19:51 UTC) and expected
    # Boss to react — the comment landed in the void because the previous
    # filter excluded terminal lanes. `failed`/`aborted` are deliberately
    # left out: those should be explicitly re-opened, not handled via comment.
    active_res = await session.exec(
        select(Task).where(
            Task.assigned_agent_id == agent.id,
            Task.status.in_(["in_progress", "inbox", "review", "blocked", "done", "user_test"]),  # type: ignore[union-attr]
        )
    )
    active_tasks = list(active_res.all())
    if not active_tasks:
        return []

    new_comments: list[dict] = []
    for task in active_tasks:
        cursor_res = await session.exec(
            select(AgentTaskCommentCursor).where(
                AgentTaskCommentCursor.agent_id == agent.id,
                AgentTaskCommentCursor.task_id == task.id,
            )
        )
        cursor = cursor_res.first()
        last_seen = cursor.last_seen_comment_id if cursor else None

        # Load all comments chronologically; filtering happens in Python to
        # keep the DB query simple and to express the "skip own comments"
        # check cleanly.
        all_res = await session.exec(
            select(TaskComment)
            .where(TaskComment.task_id == task.id)
            .order_by(TaskComment.created_at.asc())  # type: ignore[union-attr]
        )
        all_comments = list(all_res.all())
        if not all_comments:
            continue

        # Deliverable subset
        deliverable = [c for c in all_comments if _is_deliverable_for(c, agent.id)]
        if not deliverable:
            continue

        # Slice "unseen" relative to the cursor. The cursor can point to a
        # non-deliverable comment (history) — we search for the ID in the
        # full log and take the deliverables after that position.
        if last_seen is None:
            unseen = deliverable
        else:
            last_idx = next(
                (i for i, c in enumerate(all_comments) if c.id == last_seen),
                -1,
            )
            if last_idx < 0:
                unseen = deliverable
            else:
                unseen = [c for c in deliverable if all_comments.index(c) > last_idx]

        for c in unseen:
            new_comments.append({
                "comment_id": str(c.id),
                "task_id": str(task.id),
                "task_title": task.title,
                "content": c.content,
                "comment_type": c.comment_type,
                "source": _comment_source(c),
                "created_at": c.created_at.isoformat(),
            })

        # Set the cursor to the last seen REAL comment in the full log (not
        # just the last deliverable one), so the cursor stays monotonic.
        # Atomic upsert — avoids UniqueConstraintViolation on parallel polls
        # (bug 2026-04-22: 3x DETAIL: Key (agent_id, task_id) already exists in the log).
        if unseen:
            last_id = all_comments[-1].id
            await _upsert_cursor(session, agent.id, task.id, last_id)

    if new_comments:
        await session.commit()

    return new_comments


async def _upsert_cursor(
    session: AsyncSession,
    agent_id: uuid.UUID,
    task_id: uuid.UUID,
    last_seen_comment_id: uuid.UUID,
) -> None:
    """Dialect-agnostic upsert for AgentTaskCommentCursor.

    Uses PostgreSQL/SQLite `INSERT ... ON CONFLICT DO UPDATE` — an atomic
    DB operation, no race condition for concurrent polls on the same
    (agent_id, task_id).
    """
    from app.models.agent_task_comment_cursor import AgentTaskCommentCursor as _Cursor

    dialect = session.bind.dialect.name if session.bind else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    stmt = _insert(_Cursor.__table__).values(
        agent_id=agent_id,
        task_id=task_id,
        last_seen_comment_id=last_seen_comment_id,
    ).on_conflict_do_update(
        index_elements=["agent_id", "task_id"],
        set_={
            "last_seen_comment_id": last_seen_comment_id,
            "updated_at": datetime.now(timezone.utc),
        },
    )
    await session.execute(stmt)


async def _upsert_signalled_cursor(
    session: AsyncSession,
    agent_id: uuid.UUID,
    task_id: uuid.UUID,
    last_signalled_comment_id: uuid.UUID,
) -> None:
    """Dialect-agnostic upsert for the heartbeat's OWN watermark column.

    Deliberately separate from `_upsert_cursor` (B1, PR #519 Rex review):
    that one advances `last_seen_comment_id`, the /me/poll DELIVERY
    watermark. This one advances `last_signalled_comment_id`, which only the
    heartbeat's soft-interrupt channel reads/writes — see
    AgentTaskCommentCursor's docstring for why they must not be the same
    field. `ON CONFLICT DO UPDATE SET` here touches only this one column, so
    a concurrent poll's `last_seen_comment_id` write is never clobbered (and
    vice versa).
    """
    from app.models.agent_task_comment_cursor import AgentTaskCommentCursor as _Cursor

    dialect = session.bind.dialect.name if session.bind else "postgresql"
    if dialect == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as _insert
    else:
        from sqlalchemy.dialects.postgresql import insert as _insert

    stmt = _insert(_Cursor.__table__).values(
        agent_id=agent_id,
        task_id=task_id,
        last_signalled_comment_id=last_signalled_comment_id,
    ).on_conflict_do_update(
        index_elements=["agent_id", "task_id"],
        set_={
            "last_signalled_comment_id": last_signalled_comment_id,
            "updated_at": datetime.now(timezone.utc),
        },
    )
    await session.execute(stmt)


# The delivery scope moved to services/thread_scope so the REPLY path can be
# authorised by the very same rule (an agent may answer exactly where it may
# listen). These names stay as aliases — imports and tests elsewhere use them,
# and re-binding beats hand-copying the rule into a second place.
_MESSAGE_ACTIVE_STATUSES = thread_scope.MESSAGE_ACTIVE_STATUSES
_message_threads_for_agent = thread_scope.message_threads_for_agent


async def _get_or_create_thread_cursor(
    session: AsyncSession,
    agent_id: uuid.UUID,
    thread_id: uuid.UUID,
    *,
    fast_forward: bool = False,
    start_after_seq: int | None = None,
):
    """Fetch the (agent, thread) cursor, creating one on first sight.

    start_after_seq (review #496 W1): initialize a NEWLY created cursor at
    this seq (delivery starts at seq+1) — used for lead-question threads so
    the lead gets the question, not the card's whole history. Ignored for
    existing cursors; wins over fast_forward.

    fast_forward=True initializes a NEWLY created cursor at the thread's
    current max seq instead of 0 (live pilot finding 2026-07-20, Befund C):
    on comm_v2 activation the agent's first poll created zeroed cursors for
    EVERY backfilled thread in scope — 21 historic briefings were pasted
    into the fresh session. Threads of finished tasks (done/failed) carry
    no deliverable history; only messages arriving AFTER first sight are
    relevant. Active-task threads keep the zeroed start — the seq-1
    briefing redelivery is the at-least-once backup for a failed dispatch
    paste. Existing cursors are never touched.
    """
    from sqlalchemy import func

    from app.models.thread import AgentThreadCursor, Message

    res = await session.exec(
        select(AgentThreadCursor).where(
            AgentThreadCursor.agent_id == agent_id,
            AgentThreadCursor.thread_id == thread_id,
        )
    )
    cursor = res.first()
    if cursor is None:
        start_seq = 0
        if start_after_seq is not None:
            start_seq = max(0, int(start_after_seq))
        elif fast_forward:
            max_res = await session.exec(
                select(func.coalesce(func.max(Message.seq), 0)).where(
                    Message.thread_id == thread_id
                )
            )
            start_seq = max_res.one()
        cursor = AgentThreadCursor(
            agent_id=agent_id,
            thread_id=thread_id,
            last_delivered_seq=start_seq,
            last_acked_seq=start_seq,
        )
        session.add(cursor)
        return cursor, True
    return cursor, False


def _is_own_message(message, agent: Agent) -> bool:
    """True if `message` was posted by this agent — never delivered back to it."""
    return message.sender_type == "agent" and message.sender_id == agent.id


def _group_message_visible_to(message, thread, agent: Agent) -> bool:
    """Mention filter for group threads (group chat V1, storm protection).

    On a Thread(kind="group") a message is only delivered when the agent is
    in ``message.mentions`` — fold-tolerant against slug AND name
    (chat_inbound._fold: case, ``-``/``_`` do not matter). Without mentions
    NOBODY is woken: an unprompted agent post therefore structurally cannot
    trigger another agent; only the round engine, the operator's @-mentions
    and explicit agent @-mentions give the floor.
    Cursors still advance (the caller treats this like _is_own_message).
    All other thread kinds stay unfiltered (existing behaviour).
    """
    if thread.kind != "group":
        return True
    from app.services.chat_inbound import _fold

    wanted = {_fold(m) for m in (message.mentions or [])} - {""}
    if not wanted:
        return False
    own_keys = {_fold(agent.slug or ""), _fold(agent.name or "")} - {""}
    return bool(own_keys & wanted)


def _is_briefing_message(message) -> bool:
    """True for the persisted dispatch briefing (system line with marker).

    The briefing already reached the agent as its dispatch prompt — delivering
    it AGAIN as a "new message" taught agents to shrug off the whole inbox as
    "just a redelivery of my brief", burying real operator messages next to it
    (live incident 2026-08-04). It advances cursors like any other message but
    never appears in a delivery payload."""
    from app.services.dispatch_delivery import _BRIEFING_MARKER_PREFIX

    return _BRIEFING_MARKER_PREFIX in (message.body or "")


def _serialize_message(message) -> dict:
    return {
        "id": str(message.id),
        "thread_id": str(message.thread_id),
        "seq": message.seq,
        "sender": str(message.sender_id) if message.sender_id else message.sender_type,
        "message_type": message.message_type,
        "body": message.body,
        "question_meta": message.question_meta,
    }


async def _resolve_agent_threads_with_cursors(session: AsyncSession, agent: Agent):
    """Scope + cursor resolution shared by the poll delivery path
    (`_collect_new_messages`) and the inbox pull endpoint (`GET /me/inbox`).

    Returns ``([(thread, task|None, cursor)], created_any)`` for the agent's
    threads (the task as ``message_threads_for_agent`` carried it). Cursors are created on first sight — fast-forwarded past history
    for done/failed tasks (Befund C, live pilot 2026-07-20) — and added to the
    session, but NOT committed here: the caller runs a single commit after
    applying its own cursor advances, matching the existing one-commit-per-poll
    semantics.

    ``created_any`` is the explicit persist signal: the callers previously
    checked ``cursor in session.new``, but any later SELECT in the same request
    autoflushes pending cursors out of ``session.new`` before that check runs —
    the creation was then silently rolled back at session close, and every
    subsequent poll re-fast-forwarded over messages that arrived in between
    (live Messlauf finding 2026-07-23, Sparky nudge).
    """
    resolved = []
    created_any = False
    # Lead-question threads (review #496 W1): a fresh cursor starts right
    # before the oldest open question, so the lead sees the question (and
    # what follows), not the card's whole history.
    _lead_starts = await thread_scope.lead_question_start_seqs(agent, session)
    for thread, thread_task in await _message_threads_for_agent(agent, session):
        _start_after = _lead_starts.get(thread.id)
        cursor, created = await _get_or_create_thread_cursor(
            session, agent.id, thread.id,
            fast_forward=bool(thread_task) and thread_task.status in ("done", "failed"),
            start_after_seq=(_start_after - 1) if _start_after else None,
        )
        created_any = created_any or created
        resolved.append((thread, thread_task, cursor))
    return resolved, created_any


async def _unacked_thread_messages(session: AsyncSession, thread, cursor):
    """The redelivery window for one thread: messages with ``seq`` greater than
    the cursor's ``last_acked_seq``, in ascending seq order. Shared by poll
    delivery and inbox pull; own-message filtering is applied by the caller.
    """
    from app.models.thread import Message

    res = await session.exec(
        select(Message)
        .where(Message.thread_id == thread.id, Message.seq > cursor.last_acked_seq)
        .order_by(Message.seq.asc())  # type: ignore[union-attr]
    )
    return list(res.all())


# rule: R-stale-messages-do-not-wake - old notices must not wake an agent days later
def _stale_kind(message, *, thread_finished: bool, now) -> str | None:
    """Whether ``message`` is too old to be worth waking an agent for.

    Live finding 2026-10-09: the lead's turn gate stayed closed for a week;
    the moment it opened, two week-old "TASK ERLEDIGT" system notices in its
    DM thread produced a nudge, and the lead went off re-inspecting a card
    that had been approved days before — paid turns for nothing.

    * ``None`` — not stale. Operator messages never expire (the operator's
      word is always delivered), and neither does a peer-agent message on a
      card that is still being worked.
    * ``"final"`` — a system notice older than
      ``agent_message_stale_after_seconds``. It never becomes deliverable
      again; the task state, not the notice, is the source of truth.
    * ``"held"`` — a peer-agent message that old on a thread nobody works any
      more (finished task or closed thread). Withheld only while that lasts:
      a finished card can be reopened (done → in_progress, failed/aborted →
      inbox), and then the agent must still get it (review #774 L1).
    """
    from app.config import settings as _settings
    from app.utils import ensure_aware

    if message.sender_type == "user" or message.created_at is None:
        return None
    # A terminal session (ADR-100) is a peer like an agent: its message is
    # held, never dropped as "final".
    peer = message.sender_type in ("agent", "session")
    if peer and not thread_finished:
        return None
    age = (now - ensure_aware(message.created_at)).total_seconds()
    if age <= _settings.agent_message_stale_after_seconds:
        return None
    return "held" if peer else "final"


async def _pending_thread_messages(
    session: AsyncSession, agent: Agent, thread, thread_task, cursor
) -> tuple[list, list, bool]:
    """``(deliverable, window, changed)`` for one thread — the filter core
    shared by poll delivery and inbox pull.

    ``window`` is every unacked message (own posts included, which the ack
    target spans); ``deliverable`` is what the agent is actually shown.

    Held peer messages (see ``_stale_kind``) do not wake the agent on their
    own. But once anything else in the thread is delivered, they are shown
    along with it — `mc inbox` acks the whole window, so a held message left
    out there would be acked unseen.

    Catch-up: a leading run of messages that will never be delivered (own
    posts, briefings, group posts without a mention, ``final`` stale notices)
    is acked here. These filters are final — such a message never becomes
    deliverable later — so nothing is lost. Without it such a thread sat
    "unacked" forever: `mc inbox` acks only threads it has something to show,
    so the backlog never cleared and was rescanned on every poll. The catch-up
    stops at the first message that is or may become deliverable (including a
    held one) — it never marks an unseen message as read.
    """
    from app.config import settings as _settings

    window = await _unacked_thread_messages(session, thread, cursor)
    if not window:
        return [], [], False
    finished = await thread_scope.thread_is_finished(session, thread, thread_task)
    now = utcnow()
    deliverable, shown = [], []
    caught_up = cursor.last_acked_seq
    blocked = False  # a deliverable or held message ends the catch-up run
    skipped_stale = 0
    for m in window:
        kind = (
            "final"
            if _is_own_message(m, agent)
            or _is_briefing_message(m)
            or not _group_message_visible_to(m, thread, agent)
            else None
        )
        stale = None if kind else _stale_kind(m, thread_finished=finished, now=now)
        if kind == "final" or stale == "final":
            if not blocked:
                caught_up = m.seq
                skipped_stale += stale == "final"
            continue
        blocked = True
        shown.append(m)
        if stale is None:
            deliverable.append(m)
    changed = False
    if caught_up > cursor.last_acked_seq:
        cursor.last_acked_seq = caught_up
        cursor.last_delivered_seq = max(cursor.last_delivered_seq, caught_up)
        session.add(cursor)
        changed = True
        if skipped_stale:
            # Logged once: the cursor has moved, the next poll skips nothing.
            logger.info(
                "Skipped %d stale notice(s) for %s on thread %s (older than %ss)",
                skipped_stale, agent.name, thread.id,
                _settings.agent_message_stale_after_seconds,
            )
    return (shown if deliverable else []), window, changed


async def _collect_new_messages(session: AsyncSession, agent: Agent, acked: dict[str, int]) -> list[dict]:
    """Two-stage cursor delivery (at-least-once) for the agent's task threads.

    Delivery advances `last_delivered_seq`; only a subsequent poll carrying
    `acked_seq` advances `last_acked_seq`. The redelivery window is
    `seq > last_acked_seq`, so a poll that never acks re-delivers on the next
    call. The agent's OWN messages advance the cursor (so they aren't rescanned
    forever) but are filtered out of the delivered payload — otherwise every
    poll would echo the agent's own posts back into a redelivery loop.
    """
    out: list[dict] = []
    # Freshly created cursors must be persisted even when this poll returns
    # nothing — otherwise the session rolls the fast-forward back and the
    # next poll fast-forwards AGAIN past messages that arrived meanwhile.
    # (Explicit created signal instead of `cursor in session.new`: autoflush
    # empties session.new before the check.)
    resolved, changed = await _resolve_agent_threads_with_cursors(session, agent)
    for thread, thread_task, cursor in resolved:
        tid = str(thread.id)
        if tid in acked:
            # Cap the ack at what was actually delivered — an agent can never
            # ack past last_delivered_seq. Without the cap a stray/high ack
            # (e.g. 999) would permanently skip messages that were never sent.
            capped = min(int(acked[tid]), cursor.last_delivered_seq)
            new_ack = max(cursor.last_acked_seq, capped)
            if new_ack != cursor.last_acked_seq:
                cursor.last_acked_seq = new_ack
                changed = True

        deliverable, msgs, caught_up = await _pending_thread_messages(
            session, agent, thread, thread_task, cursor
        )
        changed = changed or caught_up
        if not msgs:
            continue

        # Own messages count toward cursor advancement but are not delivered.
        if msgs[-1].seq > cursor.last_delivered_seq:
            cursor.last_delivered_seq = msgs[-1].seq
            changed = True
        out.extend(_serialize_message(m) for m in deliverable)

    if changed:
        await session.commit()
    return out


def _task_still_dispatchable(task: Task, agent: Agent) -> bool:
    """Guard 2 (erledigte/fremde Karte, 14.09.2026 incident): the last check
    before ANY `state=new_task` response leaves this function. Every SQL
    query upstream in agent_poll already whitelists non-terminal statuses,
    but the Python `task`/`active` object they produce can go stale across
    an `await` (grace-window board lookup, dependencies_met, the orphan
    helper's own commit+refresh) if a concurrent request finishes or
    reassigns the SAME card in that window. Callers MUST refresh `task`
    from the DB immediately before calling this — checking a stale in-memory
    attribute defeats the whole point.
    """
    return task.status not in ("done", "failed") and task.assigned_agent_id == agent.id


#: Poll answer flag per held system mode — same shape as the update drain's
#: ``update_drain`` flag: ``state=idle`` + flag + ``detail``.
_SYSTEM_MODE_POLL_FLAGS = {"halted": "system_halted", "draining": "system_draining"}


#: Lifetime of a delivery mark (RedisKeys.poll_delivered). The mark only
#: matters while its card waits for the ACK under a held system mode; a
#: week outlasts any halt.
_POLL_DELIVERED_TTL_SECONDS = 86400 * 7


def _poll_delivery_mark(agent: Agent, task: Task) -> str | None:
    """``<agent id>|<attempt id>|<dispatched_at>``: one delivery of one
    dispatch to one agent. ``dispatched_at`` ties the mark to that dispatch:
    a healer that resets the run for a fresh dispatch clears it (Tier-3
    recovery, the stale-dispatch reset), even where it keeps the attempt."""
    if not task.dispatch_attempt_id or task.dispatched_at is None:
        return None
    from app.utils import ensure_aware

    return f"{agent.id}|{task.dispatch_attempt_id}|{ensure_aware(task.dispatched_at).isoformat()}"


async def _mark_poll_delivered(session: AsyncSession, agent: Agent, task: Task) -> None:
    """Record that this poll hands ``task`` to ``agent`` under its current
    attempt. Best effort: without the mark, a held system mode holds the
    card like one never delivered."""
    mark = _poll_delivery_mark(agent, task)
    if mark is None:
        return
    # Pool hygiene (incident 2026-09-14): release the read transaction
    # before the Redis await. Every write above has been committed.
    await session.commit()
    try:
        redis = await get_redis()
        await redis.set(
            RedisKeys.poll_delivered(str(task.id)), mark, ex=_POLL_DELIVERED_TTL_SECONDS,
        )
    except Exception as e:  # noqa: BLE001 — the delivery itself must not fail
        logger.warning("Poll delivery mark for task %s not written: %s", task.id, e)


async def _poll_in_flight(agent: Agent, task: Task) -> bool:
    """Did the poll already hand this attempt of ``task`` to ``agent``, with
    no ACK yet? Then the prompt is in the agent's session: the card is in
    flight. ``dispatched_at`` cannot tell this (push dispatch and the
    undispatched-card watcher stamp it without delivering)."""
    mark = _poll_delivery_mark(agent, task)
    if mark is None or task.ack_at is not None:
        return False
    try:
        redis = await get_redis()
        seen = await redis.get(RedisKeys.poll_delivered(str(task.id)))
    except Exception:  # noqa: BLE001 — no mark readable: treat as not delivered
        return False
    if isinstance(seen, bytes):
        seen = seen.decode()
    return seen == mark


async def _system_mode_hold(
    session: AsyncSession,
    agent: Agent,
    task: Task,
    *,
    mode: str | None = None,
) -> dict | None:
    """The system mode (HALTED / DRAINING) for a card the poll is about to
    hand out. The poll claim does not go through check_dispatch_allowed, so
    it asks the same rule itself (operations.system_mode_refusal): the
    emergency brake holds polling agents exactly like push dispatch.

    Returns the poll answer that holds the card, or None when the mode lets
    it through. A held card stays untouched, so the first poll after the
    halt delivers it — nothing to catch up. The agent's own pause is a
    separate gate (``_paused_hold``).

    A card already in flight (``_poll_in_flight``: delivered by the poll to
    this agent under this attempt, no ACK yet) keeps its answer: the same
    ``new_task`` with the same attempt hands out nothing new, and the
    bridges read ``idle`` as "card gone" (they drop their dedup, grok resets
    its session, poll.sh drops CURRENT_TASK_ID and its task lock) and would
    paste it again after the halt. An ACKed card is never in flight, so the
    restart of an orphaned run (a fresh attempt) is always held.

    ``mode``: the system mode the caller has read already, else read here.
    """
    from app.services.operations import get_system_mode, system_mode_refusal

    # Pool hygiene (incident 2026-09-14): the mode and the delivery mark
    # live in Redis — release the read transaction before awaiting them.
    # Read phase, nothing uncommitted.
    await session.commit()
    if mode is None:
        mode = await get_system_mode()
    reason = system_mode_refusal(mode, task)
    if reason is None:
        return None
    if await _poll_in_flight(agent, task):
        return None
    return {"state": "idle", _SYSTEM_MODE_POLL_FLAGS[mode]: True, "detail": reason}


async def _paused_hold(agent: Agent, task: Task) -> dict | None:
    """A paused agent gets no card from its own poll either (ADR-089
    Nachtrag 2026-11-13, rule R-paused-holds-poll): pause is the operator's
    stop for one agent, also for a worker on a machine MC does not manage.

    Returns the poll answer that holds the card, or None. The card stays
    untouched — still assigned, in its status — and the first poll after the
    operator sets the agent active again delivers it. A card already in
    flight (delivered by the poll, no ACK yet) keeps its answer for the same
    reason as under HALTED (``_system_mode_hold``); an ACKed card is the
    agent's running work and is not this gate's business.
    """
    if (agent.operational_mode or "active") != "paused":
        return None
    if await _poll_in_flight(agent, task):
        return None
    return {
        "state": "idle",
        "agent_paused": True,
        "detail": f"Agent {agent.name} PAUSED",
    }


async def _maybe_redispatch_orphaned_run(session: AsyncSession, agent: Agent, task: Task) -> dict | None:
    """Fix 2 (Poll-Luecke, 07.09.2026 incident): detect an ORPHANED RUN.

    Poll reported `working` for any task with ack_at set — even when nobody
    was actually working (Sparky ACKed Task D from a stale session; the
    bridge polled `working` for 70 minutes, nobody worked, no alarm).

    Liveness signals for the run (same sources as Fix 1 / PR #452 context):
    - agent.last_task_activity_at — stamped by the bridge heartbeater's
      working-report (routers/agents.py agent_heartbeat, poll.sh Bug-13)
      and by agent PATCH activity (agent_task_status.py).
    - latest ModelUsageEvent.ts for this task — the harvested transcript
      proves the LLM turn ran.

    Fresh signal  → None (caller reports `working`).
    System HALTED/DRAINING holds the card (_system_mode_hold) → None too:
    the restart waits for the first poll after the halt.
    Stale/missing → orphan handling: ack_at cleared, fresh
    dispatch_attempt_id (set_dispatch_attempt_id, reason poll_orphan_run),
    Redis counter incremented (endlos-redispatch guard), event
    task.orphaned_run_redispatched with severity=warning. The returned dict
    is spread into the poll response as state=new_task so the bridge starts
    a fresh run. Status deliberately stays untouched (in_progress) — the
    delivery path below re-delivers the prompt via the ack_at=NULL branch,
    mirroring the legacy recover flow (agents.py agent_recover_task).

    `waiting` tasks never reach this helper (guardrail: waiting stays a
    parked session, held upstream of the call site).
    """
    import datetime as _dt
    from app.config import settings as _settings
    from app.models.model_usage import ModelUsageEvent
    from app.services.dispatch_attempt_audit import set_dispatch_attempt_id
    from app.utils import ensure_aware
    from sqlalchemy import func as _func

    threshold = _settings.poll_orphan_run_threshold_seconds
    now = _dt.datetime.now(tz=_dt.timezone.utc)

    signals: list[_dt.datetime] = []
    if agent.last_task_activity_at is not None:
        signals.append(ensure_aware(agent.last_task_activity_at))
    # ack_at itself is a liveness signal: the ACK PATCH proved the agent
    # picked the run up. Without it a JUST-acked run (no heartbeat cycle
    # yet) would be redispatched instantly on the very next poll.
    if task.ack_at is not None:
        signals.append(ensure_aware(task.ack_at))
    _last_model_ts = (
        await session.exec(
            select(_func.max(ModelUsageEvent.ts)).where(  # type: ignore[arg-type]
                ModelUsageEvent.task_id == task.id
            )
        )
    ).one()
    if _last_model_ts is not None:
        signals.append(ensure_aware(_last_model_ts))

    newest = max(signals) if signals else None
    if newest is not None and (now - newest).total_seconds() < threshold:
        return None  # run alive — report working

    # Orphaned: rotate the run identity + clear the ACK so the poll claim
    # path re-delivers the prompt on this same response chain.
    #
    # W0.1: one heal per card per round — the redispatch re-delivers the
    # prompt, so it competes with every other healer (watchdog orphans,
    # tiered recovery) acting on this card in the same round.
    # Pool hygiene (incident 2026-09-14): the ModelUsageEvent select above
    # opened a read transaction on the request session. The Redis awaits
    # below are NOT database work — holding the transaction across them
    # pins a pool connection (29/30 connections were found pinned this way).
    # Nothing is uncommitted here (read phase), so commit releases the
    # connection's transaction before the awaits.
    await session.commit()

    # System mode (HALTED / DRAINING): restarting the run hands out a fresh
    # attempt, i.e. new work, even when this poll delivered the current
    # attempt itself (the card is ACKed, so never in flight). While the
    # system holds it, the caller keeps reporting `working` and the card
    # stays untouched — this check runs on every poll, so the first poll
    # after the halt restarts it.
    if await _system_mode_hold(session, agent, task) is not None:
        return None
    # rule: R-paused-holds-poll - no restart pushed into a paused agent
    # A restart hands the full prompt out again: new work. While the
    # operator has the agent paused (often because it hangs) the poll keeps
    # reporting `working` and the first poll after "active" restarts it.
    if (agent.operational_mode or "active") == "paused":
        return None

    redis = await get_redis()
    if not await try_claim_heal(redis, str(task.id)):
        logger.info(
            "Poll-orphan redispatch skipped for task %s — another watchdog "
            "healed this task this round",
            task.id,
        )
        return None

    task.ack_at = None
    session.add(task)
    await session.commit()
    await session.refresh(task)

    # Guard 2: the "in_progress" the caller saw before invoking this helper
    # can be stale by now — a concurrent request may have finished or
    # reassigned this exact card while try_claim_heal/commit were in flight.
    # Redispatching it here would hand a done/foreign card a fresh prompt.
    if not _task_still_dispatchable(task, agent):
        logger.warning(
            "Poll-orphan redispatch aborted for task %s — status/assignee "
            "changed underneath us (status=%s, assigned_agent_id=%s, "
            "agent=%s). Reporting idle instead of new_task.",
            task.id, task.status, task.assigned_agent_id, agent.id,
        )
        return {"state": "idle"}

    await set_dispatch_attempt_id(
        session, task, str(uuid.uuid4()),
        caller="agent_poll", reason="poll_orphan_run",
        only_if_null=False,
    )

    count_key = RedisKeys.poll_orphan_redispatch_count(str(task.id))
    redispatch_count = int(await redis.incr(count_key))
    await redis.expire(count_key, 86400 * 7)

    await emit_event(
        session, "task.orphaned_run_redispatched",
        f"{agent.emoji or '🤖'} {agent.name}: Task '{task.title}' hatte ACK, aber kein lebender Lauf — neu dispatched",
        board_id=task.board_id, task_id=task.id, agent_id=agent.id,
        severity="warning",
        detail={
            "reason": "poll_orphan_run",
            "redispatch_count": redispatch_count,
            "threshold_seconds": threshold,
            "last_signal_age_seconds": (
                round((now - newest).total_seconds()) if newest else None
            ),
        },
    )
    logger.warning(
        "Poll orphan-run redispatch: task '%s' (agent %s) acked but no live "
        "run signal within %ds (count=%d) — re-delivering prompt",
        task.title, agent.name, threshold, redispatch_count,
    )

    # Re-deliver immediately on THIS poll, mirroring the recovery delivery:
    # the prompt is built here so the bridge gets a complete new_task
    # payload without waiting for the next cycle.
    from app.services.dispatch import build_agent_task_prompt
    prompt = await build_agent_task_prompt(task=task, agent=agent, session=session)
    if agent.current_task_id != task.id:
        agent.current_task_id = task.id
        session.add(agent)
        await session.commit()
    await _mark_poll_delivered(session, agent, task)
    return {
        "state": "new_task",
        "orphaned_run_redispatched": True,
        "redispatch_count": redispatch_count,
        "task": {
            "id": str(task.id),
            "title": task.title,
            "status": task.status,
            # Guard 1 (client-side twin, hermes-bridge.py / poll.sh): lets the
            # bridge cross-check against its own agent id (poll response's
            # top-level "my_agent_id") before pasting a dispatch.
            "assigned_agent_id": str(task.assigned_agent_id) if task.assigned_agent_id else None,
            "dispatched_at": task.dispatched_at.isoformat() if task.dispatched_at else None,
            "ack_at": task.ack_at.isoformat() if task.ack_at else None,
            "board_id": str(task.board_id) if task.board_id else None,
            "workspace_path": task.workspace_path,
            "prompt": prompt,
            "slug": getattr(task, "slug", None),
            "dispatch_attempt_id": task.dispatch_attempt_id,
        },
    }


# rule: R-run-end-signal-never-starves - a stopped/failed card ends its own session, never the agent's queue
async def _run_end_signal_binds(session: AsyncSession, agent: Agent, task: Task) -> bool:
    """Does the ``cancelled``/``stopped`` answer for `task` still have a
    session to end?

    The answer is a one-shot instruction: end the session that works on THAT
    card. It binds while the agent is demonstrably on the card — its pointer
    (``current_task_id``) names it, or it has no pointer at all and the
    heartbeat shows a live turn (``status == "working"``, refreshed within
    dispatch Guard 3's TURN_SIGNAL_HEARTBEAT_MAX_AGE_SECONDS; the stop clears
    the pointer) that no other delivered card of the agent can explain — a
    review turn runs without a pointer too, and must not be ended by an old
    stopped card.
    Freshness is read from ``last_task_activity_at`` — the working heartbeat
    stamps it on every beat — not ``last_seen_at``: agent auth bumps that on
    every request, this poll included, so it would always look fresh here.
    A pointer on ANOTHER card means the agent already runs that one — the
    stop must not end it. Otherwise nothing is left to end: the answer must
    not shadow deliverable work (live incident 28.10.2026: a bench time-limit
    stop left ``blocked + stopped`` for good, and the agent's poll answered
    ``stopped`` on every call while a new dispatched card waited).
    """
    if agent.current_task_id is not None:
        return agent.current_task_id == task.id
    if agent.status != "working" or agent.last_task_activity_at is None:
        return False
    from app.services.dispatch import TURN_SIGNAL_HEARTBEAT_MAX_AGE_SECONDS
    from app.utils import ensure_aware, utcnow

    age = (utcnow() - ensure_aware(agent.last_task_activity_at)).total_seconds()
    if age >= TURN_SIGNAL_HEARTBEAT_MAX_AGE_SECONDS:
        return False
    other_delivered = (await session.exec(
        select(Task.id)
        .where(Task.assigned_agent_id == agent.id)
        .where(Task.id != task.id)
        .where(Task.status.in_(["in_progress", "review", "waiting"]))  # type: ignore[union-attr]
        .where(Task.ack_at.is_not(None))  # type: ignore[union-attr]
        .limit(1)
    )).first()
    return other_delivered is None


@router.get("/agent/me/poll", dependencies=[Depends(require_unsealed)])
async def agent_poll(
    agent: Agent = Depends(require_agent),
    session: AsyncSession = Depends(get_session),
    acked_seq: str | None = Query(
        None,
        description='JSON {thread_id: seq} acking the last delivered messages per thread (comm_v2).',
    ),
):
    """Unified polling endpoint for Docker agents (replaces /me/next-task + /me/active-task-status).

    Returns one of four states:
    - cancelled: active task was set to failed → poll.sh sends ESC to claude
    - working: agent has in_progress or blocked task → poll.sh does nothing
    - new_task: claimed a new inbox task → poll.sh pastes prompt to tmux
    - idle: nothing to do

    An `idle` answer may say why a card is held, with one flag plus `detail`:
    `runtime_not_ready`, `update_drain`, `system_halted`, `system_draining`
    or `agent_paused`.
    The card stays untouched; a later poll delivers it. Under HALTED or
    DRAINING a card this poll already delivered (same agent, same attempt,
    no ACK yet) keeps its `new_task` answer instead.

    Every response additionally includes `new_comments` (a list) — new user
    comments on active tasks that the agent hasn't seen yet. poll.sh pastes
    them as separate messages into the tmux session.
    """
    import datetime as dt
    import json as _json
    from app.services.dispatch import build_agent_task_prompt

    new_comments = await _collect_and_ack_new_comments(agent, session)

    # comm_v2 pilot (Task 11 adds the flag): deliver Thread messages via the
    # two-stage cursor alongside the untouched comment path. `_poll_extra` is
    # spread into every return so non-pilot agents are byte-identical to before.
    # `my_agent_id` (Guard 1, erledigte/fremde Karte incident): lets the
    # bridge/poll.sh cross-check a delivered task's `assigned_agent_id`
    # against its own identity before pasting a dispatch, without needing
    # any new provisioning/env plumbing.
    # `is_board_lead`: poll.sh must never fire /clear on a Board Lead (incident
    # 2026-09-18 — a Lead creates cards itself and works across card
    # boundaries, so every self-created card looked like a "new task" and
    # destroyed the running orchestration turn). The role is authoritative
    # here and nowhere else: no agent-name matching on the client side.
    _poll_extra: dict = {
        "new_comments": new_comments,
        "my_agent_id": str(agent.id),
        "is_board_lead": bool(agent.is_board_lead),
    }
    if getattr(agent, "comm_v2", False):
        acked: dict[str, int] = {}
        if acked_seq:
            try:
                parsed = _json.loads(acked_seq)
                if isinstance(parsed, dict):
                    acked = {str(k): int(v) for k, v in parsed.items()}
            except (ValueError, TypeError):
                acked = {}  # malformed ack → treat as no ack (safe: redelivers)
        _poll_extra["new_messages"] = await _collect_new_messages(session, agent, acked)

    # 1. Failed tasks first — the agent must get ESC before anything else happens
    failed_result = await session.exec(
        select(Task)
        .where(Task.assigned_agent_id == agent.id)
        .where(Task.status == "failed")
        .order_by(Task.updated_at.desc())
        .limit(1)
    )
    failed = failed_result.first()

    # 1b. Manually stopped tasks (run_control=stopped). Own state so that
    # poll.sh cleanly terminates the session (ESC + /clear + context reset)
    # without treating it as a failure. Resume later generates a fresh
    # dispatch_attempt_id + full prompt delivery via the inbox-claim path.
    stopped_result = await session.exec(
        select(Task)
        .where(Task.assigned_agent_id == agent.id)
        .where(Task.run_control == "stopped")
        .order_by(Task.updated_at.desc())
        .limit(1)
    )
    stopped = stopped_result.first()

    # Both answers end the session on THAT card — they win only while that
    # session still exists (_run_end_signal_binds). Otherwise the poll goes
    # on to the agent's real work; with nothing to deliver the old answer
    # stays (clients dedup it per card), so stop -> resume is unchanged.
    # A failed card normally never lingers here (apply_terminal_unassign
    # unassigns on every ->failed path); a stopped one keeps its assignee
    # on purpose (resume goes back to the same agent), so it needs this rule.
    _run_end_answer: dict | None = None
    for _end_state, _end_task in (("cancelled", failed), ("stopped", stopped)):
        if _end_task is None:
            continue
        _answer = {"state": _end_state, "task_id": str(_end_task.id)}
        if await _run_end_signal_binds(session, agent, _end_task):
            return {**_answer, **_poll_extra}
        if _run_end_answer is None:
            _run_end_answer = _answer

    # 2. Phase-approval tasks take priority over the "working" bail-out, because the
    # parent deliberately stays in_progress until the Board Lead processes the approval task.
    # Without this check, the approval task would be unreachable.
    approval_result = await session.exec(
        select(Task)
        .where(Task.assigned_agent_id == agent.id)
        .where(Task.status == "inbox")
        .where(Task.delegation_type == "phase_approval")
        # A stopped approval card is not deliverable work (reachable since a
        # non-binding stop answer falls through, see above).
        .where(Task.run_control.is_distinct_from("stopped"))  # type: ignore[union-attr]
        .order_by(Task.created_at.asc())
        .limit(1)
    )
    approval_task = approval_result.first()
    # The system mode as read by the fresh-card path's gates (None: the
    # system-mode gate below reads it itself).
    _gate_mode: str | None = None
    if approval_task is not None:
        task = approval_task
    else:
        # 3. Agent with an active task. Two cases:
        #    a) ack_at set → agent already got the prompt → `working`
        #    b) ack_at == NULL → task dispatched but prompt never delivered to the agent
        #       (happens with "direct" dispatch that skips inbox, or when
        #       recover-task resets the task to inbox and dispatch claims it
        #       again immediately before poll.sh sees it). In that case,
        #       fall through to prompt delivery below.
        # F1 fix (Plan 26-02 / HERM-10): after the split, the inbox path no
        # longer flips status — a task in status "inbox" with dispatched_at
        # set + ack_at NULL stays visible further below in the
        # inbox-candidates block (that's OK; the bridge cache dedupes on task_id).
        # Include `review` so review-handoffs to cli-bridge agents actually
        # reach them (ADR-022 review finding FB-1 — the old predicate only
        # covered inbox/in_progress/blocked, so Rex never saw tasks Rex
        # was supposed to review). Claim-semantics: an unacked review
        # task gets delivered once and keeps status=review (status only
        # flips when Rex explicitly PATCHes to in_progress or done).
        # Review fix B-2 (poll hardening): prefer the task the agent is
        # ACTUALLY working on (agent.current_task_id, set at claim/ACK time)
        # over the updated_at-desc heuristic. Without this, a freshly
        # unblocked old task (freshest updated_at, stale ack_at set) shadows
        # the task the real session is running — poll reports "working" on
        # the wrong task.
        # A stopped card is never this agent's active work: its stop cleared
        # ack_at, so the "prompt never delivered" branch below would hand it
        # out again as new_task and undo the stop (reachable only since the
        # stop answer above can fall through). Resume clears run_control.
        from sqlalchemy import or_ as _or

        _not_stopped = _or(
            Task.run_control.is_(None),  # type: ignore[union-attr]
            Task.run_control != "stopped",
        )
        active = None
        if agent.current_task_id is not None:
            _cur_result = await session.exec(
                select(Task)
                .where(Task.id == agent.current_task_id)
                .where(Task.assigned_agent_id == agent.id)
                # Task 12 (final-review A1): `waiting` (mc ask --blocking) is an
                # ACTIVE/parked session — key it off current_task_id so poll
                # holds the session. Deliberately NOT in the updated_at-desc
                # fallback below: once _maybe_park_waiting_task clears
                # current_task_id, this branch is skipped and the agent becomes
                # claimable again (park releases → inbox-claim OK).
                .where(Task.status.in_(["in_progress", "blocked", "review", "waiting"]))
                .where(_not_stopped)
                .limit(1)
            )
            active = _cur_result.first()
        if active is None:
            active_result = await session.exec(
                select(Task)
                .where(Task.assigned_agent_id == agent.id)
                .where(Task.status.in_(["in_progress", "blocked", "review"]))
                .where(_not_stopped)
                .order_by(Task.updated_at.desc())
                .limit(1)
            )
            active = active_result.first()

        # B1 (W2-B, live incident): a blocked task only parks the agent while
        # FRESH — grace window = board.blocker_triage_minutes (default 15min),
        # aligned with the lead-triage window (quick lead-unblocks resume
        # in-session with full context). Once the blocked transition is older
        # than the window, poll stops treating it as "working" and the agent
        # becomes claimable for new inbox work — otherwise a stale/zombie
        # blocked task parks the agent forever (a day-old blocked task held
        # Sparky parked while a freshly dispatched task was never offered).
        # in_progress/review tasks are NOT affected — they keep parking
        # unconditionally.
        # Review fix B-1: the age is keyed off task.blocked_at (dedicated
        # →blocked timestamp, maintained by the Task.status listener), NOT
        # updated_at — a generic onupdate column that ANY metadata PATCH
        # (title/priority/labels) resets, which would re-park the agent for
        # another full window indefinitely. updated_at remains only as the
        # fallback for legacy rows blocked before migration 0150.
        if active is not None and active.status == "blocked":
            from app.models.board import Board as _PollBoard

            grace_minutes = 15
            _board_id = active.board_id or agent.board_id
            if _board_id is not None:
                _board_row = await session.get(_PollBoard, _board_id)
                if _board_row is not None and _board_row.blocker_triage_minutes:
                    grace_minutes = _board_row.blocker_triage_minutes
            _blocked_since = active.blocked_at or active.updated_at
            if _blocked_since is not None:
                if _blocked_since.tzinfo is None:
                    _blocked_since = _blocked_since.replace(tzinfo=dt.timezone.utc)
                _age_seconds = (
                    dt.datetime.now(tz=dt.timezone.utc) - _blocked_since
                ).total_seconds()
                if _age_seconds >= grace_minutes * 60:
                    # Grace window expired — stop parking on this blocked
                    # task, fall through to inbox-claim below as if there
                    # were no active task.
                    active = None

        # Review-park grace (Lauf 7, live incident: reviewer parked ~1900min
        # total across 30 days, 8x already commented; developer wrongly
        # parked on their own unassigned review card 30x). Only applies to
        # an already-delivered review card (ack_at is not None) — an
        # unacked one falls through unchanged and is still delivered once
        # (existing claim semantics below, untouched).
        if active is not None and active.status == "review" and active.ack_at is not None:
            from app.services.review_park import review_still_parks

            if not await review_still_parks(session, active, agent):
                active = None

        if active is not None:
            # Fix 2 (poll orphan-run): an acked WORKER in_progress task must
            # show a live run signal before poll reports `working`. Blocked /
            # waiting / board-lead / parent tasks park unconditionally (B1
            # grace window + Task 12 hold own those paths). Waiting tasks
            # always have ack_at set — they can only reach waiting from
            # in_progress — but we don't rely on that here.
            if (
                active.status == "in_progress"
                and active.ack_at is not None
                # Orphan handling is for WORKER turns only — a Board Lead
                # orchestrates between polls and parents legitimately wait on
                # subtasks (same guards as task_runner._check_stuck_in_progress).
                and not agent.is_board_lead
                and not (
                    await session.exec(
                        select(Task).where(Task.parent_task_id == active.id).limit(1)
                    )
                ).first()
            ):
                # Pool hygiene (incident 2026-09-14): the selects above opened a
                # read transaction; the orphan helper awaits Redis (not DB work)
                # — release the connection's transaction first. Read phase, so
                # there is nothing uncommitted.
                await session.commit()
                orphaned = await _maybe_redispatch_orphaned_run(
                    session, agent, active,
                )
                if orphaned is not None:
                    return {**orphaned, **_poll_extra}
            if active.status == "waiting" or active.ack_at is not None:
                return {"state": "working", "task_id": str(active.id), **_poll_extra}
            # Prompt was never delivered — fall through and deliver it.
            task = active
        else:
            # 4. No active task — look for the next inbox task with satisfied
            # dependencies. The claim path below (`was_inbox → in_progress`)
            # bypasses dispatch.auto_dispatch_task, where dependencies_met()
            # normally applies — so we check explicitly here. Otherwise a
            # polling worker would blindly claim tasks whose predecessors
            # aren't done yet (bug from 2026-04-22).
            from app.services.dispatch import dependencies_met
            candidates_result = await session.exec(
                select(Task)
                .where(Task.assigned_agent_id == agent.id)
                .where(Task.status == "inbox")
                # C2: a lead-held card (run_control=manual_hold) or an
                # admin-stopped card must not be claimed via poll just
                # because a blocker-approval reset it to status=inbox —
                # that path clears dispatch_attempt_id/dispatched_at/ack_at
                # but never touches run_control (approvals.py resolve_approval).
                # Without this filter the poll-claim path below (which
                # bypasses check_dispatch_allowed entirely) would deliver a
                # held task straight to the agent's session.
                .where(Task.run_control.is_(None))
                .order_by(Task.created_at.asc())
            )
            task = None
            for candidate in candidates_result.all():
                if await dependencies_met(session, candidate):
                    task = candidate
                    break

            # The fresh card's gates, in push dispatch's order
            # (check_dispatch_allowed): HALTED, the MC update drain, runtime
            # readiness, then DRAINING at the system-mode gate below. The
            # held answer names the gate push dispatch would name.
            if task is not None:
                from app.services.operations import get_system_mode
                from app.services.runtime_readiness import runtime_ready_for_agent
                # Pool hygiene (incident 2026-09-14): the mode lives in Redis,
                # and the readiness gate awaits Redis and — on a cache miss —
                # a live HTTP probe of the runtime. Not DB work: commit the
                # read transaction first so no pool connection is pinned
                # across those awaits.
                await session.commit()
                _gate_mode = await get_system_mode()
                # HALTED first: the operator's own switch is the reason, not
                # a model that happens to be down too.
                if _gate_mode == "halted":
                    _held = await _system_mode_hold(session, agent, task, mode=_gate_mode)
                    if _held is not None:
                        return {**_held, **_poll_extra}
                # rule: R-paused-holds-poll - a paused agent's poll claims no fresh card
                # Then the operator's switch for this one agent, before the
                # update drain and the runtime probe: pause is the reason.
                # (Push dispatch asks the drain first, check_dispatch_allowed
                # step 1.5 before 3; both hold, only the named reason differs.)
                _held = await _paused_hold(agent, task)
                if _held is not None:
                    return {**_held, **_poll_extra}
                # MC update drain (ADR-094 decision 7): this claim bypasses
                # check_dispatch_allowed, so it asks the drain itself. The
                # card stays inbox and is claimed by the first poll after the
                # update — nothing to catch up.
                from app.services import update_drain
                if (await update_drain.current(session)).active:
                    return {
                        "state": "idle",
                        "update_drain": True,
                        "detail": update_drain.REASON,
                        **_poll_extra,
                    }
                # Runtime-readiness gate (power-managed backends, e.g. a
                # Wake-on-LAN box unsloth). Don't inject a fresh inbox task
                # into the session while the agent's LLM backend is asleep —
                # the task stays inbox (parked) until the box is woken + the
                # model is serving. Only affects agents bound to a
                # power_managed runtime; every other agent passes through
                # (fail-open). Only the fresh-inbox path is gated — recovery
                # and phase_approval claims above are untouched. See
                # runtime_readiness.py. The drain read above was DB work:
                # release it before the readiness awaits.
                await session.commit()
                # include_local (ADR-097): a local runtime whose model does
                # not answer holds the claim too — delivered is not working.
                _rt_ready, _rt_reason = await runtime_ready_for_agent(
                    agent, session, include_local=True, task=task,
                )
                if not _rt_ready:
                    return {
                        "state": "idle",
                        "runtime_not_ready": True,
                        "detail": _rt_reason,
                        **_poll_extra,
                    }

    if task is None:
        # Nothing to deliver: a pending stop/cancel answer keeps its old
        # place (idempotent per card on every client).
        if _run_end_answer is not None:
            return {**_run_end_answer, **_poll_extra}
        return {"state": "idle", **_poll_extra}

    # Guard 2 (erledigte/fremde Karte, 14.09.2026 incident): `task` was
    # selected by a query several `await`s ago (dependencies_met per
    # candidate, the blocked grace-window board lookup, ...) — refresh it
    # from the DB right before deciding to dispatch so a concurrent
    # completion/reassignment in that window can't slip a done/foreign card
    # through as state=new_task. Cheap: single-row fetch by PK, already in
    # the session identity map.
    await session.refresh(task)
    if not _task_still_dispatchable(task, agent):
        logger.warning(
            "agent_poll: refusing to dispatch stale task %s to agent %s "
            "(status=%s, assigned_agent_id=%s) — card changed underneath us",
            task.id, agent.id, task.status, task.assigned_agent_id,
        )
        return {"state": "idle", **_poll_extra}

    # rule: R-system-mode-holds-poll - the poll claim holds cards like push dispatch under HALTED/DRAINING
    # System mode (HALTED / DRAINING) — the last gate before any card leaves
    # this poll: phase approval, an undelivered active card, a fresh inbox
    # card (whose mode was read above, before its other gates). Same rule as
    # push dispatch; a card already in flight keeps its answer.
    _held = await _system_mode_hold(session, agent, task, mode=_gate_mode)
    if _held is not None:
        return {**_held, **_poll_extra}
    # rule: R-paused-holds-poll - and no phase approval or undelivered card either
    # Same for the other cards this poll hands out (phase approval, a
    # dispatched card whose prompt never arrived); a fresh card was asked
    # above already and passes here unchanged.
    _held = await _paused_hold(agent, task)
    if _held is not None:
        return {**_held, **_poll_extra}

    # 3. Claim the task. Two paths:
    #    - inbox: only set dispatched_at (if still None) — status stays
    #      "inbox", ack_at stays NULL. The agent must explicitly send the
    #      ACK via PATCH status:in_progress (= Migration 0018
    #      handshake contract).
    #    - already in_progress / blocked / review (direct-dispatch / recovery):
    #      set ack_at so the recovery branch above (active.ack_at != None)
    #      kicks in on the next poll and no re-deliver happens.
    #
    # F1 fix (Plan 26-02 / HERM-10): status no longer flips on poll-claim.
    # Previously (agents.py:2946 old) status="in_progress" + ack_at=now were
    # set in the same atomic write — the LLM session hadn't seen the prompt
    # yet at that point. Status now stays "inbox" until the agent itself
    # does the PATCH (tasks.py:1239-1241 sets started_at + ack_at there).
    #
    # F3 fix (Plan 26-02 / HERM-10): dispatched_at and ack_at can no longer
    # both be set to the same `now` literal value, because they moved into
    # two separate write paths: dispatched_at = poll (here), ack_at = the
    # agent's own PATCH (tasks.py / agent_scoped.py). This guarantees a
    # measurable span `dispatched_at < ack_at`.
    #
    # Duplicate-dispatch concern: as long as the agent hasn't ACKed, poll
    # returns state=new_task again on every call. The bridge (hermes-bridge.py
    # _last_dispatched_task_id, docker poll.sh LAST_DISPATCHED_TASK_ID) already
    # dedupes via task_id cache, so no re-paste into tmux. Plan 26-05
    # hardens the bridge further.
    now = dt.datetime.now(tz=dt.timezone.utc)
    was_inbox = task.status == "inbox"
    if was_inbox:
        # F1 fix (Plan 26-02): only set dispatched_at on first delivery.
        # Status stays "inbox" — flips to in_progress only when the agent
        # explicitly PATCHes status:in_progress (= true ACK per Migration 0018).
        # ack_at is set in that PATCH path, NOT here, so dispatched_at < ack_at
        # is guaranteed (F3 fix).
        if task.dispatched_at is None:
            task.dispatched_at = now
        # NOTE: do NOT set task.ack_at here. Do NOT set task.status here.
    else:
        # in_progress / review / blocked recovery (already-acked task path).
        # Setting ack_at here is the historical "re-deliver prompt" recovery
        # signal — preserved unchanged so the recovery-branch above
        # (active.ack_at != None) catches the next poll.
        task.ack_at = now
    # Set the active-task lock — analogous to comment auto-ACK in
    # agent_scoped.py:3788 and PATCH-ACK in agent_scoped.py:1294.
    # Without this, agent.current_task_id stays None and mc delegate /
    # mc help-request / mc clarification respond with 409 (no active task)
    # for agents that work via push dispatch and want to delegate BEFORE
    # the first comment (live bug Boss 2026-04-25: 6-minute loop on the
    # weather task before the first comment, multiple mc delegate 409s). Same
    # skip condition: workers in subagent mode have parallel sessions
    # and don't need the lock.
    from app.config import settings as _poll_ack_settings
    if not (_poll_ack_settings.use_subagent_dispatch and not agent.is_board_lead):
        if agent.current_task_id != task.id:
            agent.current_task_id = task.id
            session.add(agent)
    # Without dispatch_attempt_id, the next `mc ack`/`mc done` would be
    # rejected with HTTP 409 (enforce_dispatch_attempt_id=True). The direct
    # poll path does NOT call auto_dispatch_task() → we generate the
    # attempt_id here ourselves if none exists yet.
    #
    # Race fix (2026-05-15): conditional UPDATE … WHERE attempt_id IS NULL
    # via set_dispatch_attempt_id(only_if_null=True). Prevents /me/poll
    # and auto_dispatch_task (BackgroundTask) from overwriting each other
    # during a git-clone window. Plus a permanent audit entry.
    session.add(task)
    await session.commit()
    await session.refresh(task)
    from app.services.dispatch_attempt_audit import set_dispatch_attempt_id
    await set_dispatch_attempt_id(
        session, task, str(uuid.uuid4()),
        caller="agent_poll", reason="claim_inbox_task",
        only_if_null=True,
    )

    try:
        prompt = await build_agent_task_prompt(task=task, agent=agent, session=session)
    except Exception as e:
        # Revert on prompt generation failure. Only revert what we just
        # set — otherwise we'd lose the original dispatched_at on
        # direct-dispatch tasks.
        # F1 fix (Plan 26-02): we no longer set status in the inbox path, so
        # no status revert needed here either. Only reset dispatched_at if
        # WE set it for the first time in this call.
        if was_inbox and task.dispatched_at == now:
            task.dispatched_at = None
        else:
            # Recovery path (was_inbox=False): we only set ack_at.
            task.ack_at = None
        # Release the active-task lock again, otherwise it blocks the next poll
        if agent.current_task_id == task.id:
            agent.current_task_id = None
            session.add(agent)
        session.add(task)
        await session.commit()
        raise HTTPException(status_code=500, detail=f"Prompt generation failed: {str(e)}")

    # Review-park grace (Lauf 7): a released review card doesn't disappear —
    # the approve/reject decision is still outstanding. Remind the agent in
    # the delivered prompt so it isn't silently forgotten once poll has
    # moved on to a new task. English (Nachpruefung N1: all reviewers have
    # work_language=en). `mc review` is the WRONG verb here — it puts your
    # OWN card into review; the actual decision commands are `mc approve
    # <id>` / `mc reject <id> --feedback "..."`, and the id must be spelled
    # out because TASK_ID in the environment now points at the NEW card.
    # Excludes held/stopped cards (run_control) and archived boards
    # (Nachpruefung K2/N1).
    from app.models.board import Board as _HintBoard

    _open_review_result = await session.exec(
        select(Task)
        .join(_HintBoard, _HintBoard.id == Task.board_id)
        .where(
            Task.assigned_agent_id == agent.id,
            Task.status == "review",
            Task.dispatch_intent == "review_handoff",
            Task.review_decision.is_(None),  # type: ignore[union-attr]
            Task.id != task.id,
            Task.run_control.is_(None),  # type: ignore[union-attr]
            _HintBoard.is_archived.is_(False),
        )
        .order_by(Task.dispatched_at.asc())
        .limit(3)
    )
    _open_reviews = _open_review_result.all()
    if _open_reviews:
        _hint = "\n".join(
            f'Open review decision: {t.title} ({t.id}) - record it with '
            f'mc approve {t.id} or mc reject {t.id} --feedback "..."'
            for t in _open_reviews
        )
        prompt = f"{prompt}\n\n{_hint}"

    # This attempt is now in the agent's session: a held system mode lets
    # it keep this answer until the ACK (_system_mode_hold).
    await _mark_poll_delivered(session, agent, task)
    return {
        "state": "new_task",
        "task": {
            "id": str(task.id),
            "title": task.title,
            # NEW (Plan 26-02 / Task 2): expose status explicitly so consumers
            # can read the truthful value. After F1 fix, status="inbox" until
            # the agent's own PATCH sets it to in_progress. Consumers must
            # trust `state` for delivery semantics, `status` for lifecycle.
            "status": task.status,
            # Guard 1 (client-side twin, hermes-bridge.py / poll.sh): lets the
            # bridge cross-check against its own agent id (poll response's
            # top-level "my_agent_id") before pasting a dispatch.
            "assigned_agent_id": str(task.assigned_agent_id) if task.assigned_agent_id else None,
            # F3 fix (Plan 26-02): expose dispatched_at + ack_at so downstream
            # consumers (bridge, tests) can observe the spread.
            "dispatched_at": task.dispatched_at.isoformat() if task.dispatched_at else None,
            "ack_at": task.ack_at.isoformat() if task.ack_at else None,
            "board_id": str(task.board_id) if task.board_id else None,
            "workspace_path": task.workspace_path,
            "prompt": prompt,
            "slug": getattr(task, "slug", None),
            # Without this value in the response, poll.sh can't write the
            # header to /tmp/mc-context.env and `mc ack` fails with HTTP
            # 409 "Fehlender X-Dispatch-Attempt-Id" (ADR-023 ultrareview).
            "dispatch_attempt_id": task.dispatch_attempt_id,
        },
        **_poll_extra,
    }


@router.get("/agent/me/active-task-recovery", dependencies=[Depends(require_unsealed)])
async def agent_active_task_recovery(
    request: Request,
    agent: Agent = Depends(require_agent),
    session: AsyncSession = Depends(get_session),
):
    """Agent-initiated recovery (ADR-024): read-only, returns the current
    task prompt + recovery context and generates a fresh
    `dispatch_attempt_id`. **Mutates NO status** — unlike the old
    POST /recover-task which reset the task to inbox (→ dispatch loop
    on crash loops, silent context loss).

    Called by:
    - `mc recover` CLI (agent startup hook, SOUL core rule)
    - poll.sh FIRST_POLL (fallback if the agent itself isn't running `mc recover`)

    Returns:
      - {active: false} if there's no active task
      - {active: true, task: {... prompt, dispatch_attempt_id, ...}}
    """
    from app.services.dispatch import build_agent_task_prompt
    import datetime as _dt

    active_result = await session.exec(
        select(Task)
        .where(Task.assigned_agent_id == agent.id)
        .where(Task.status.in_(["in_progress", "blocked", "review"]))  # type: ignore[union-attr]
        .order_by(Task.updated_at.desc())  # type: ignore[union-attr]
        .limit(1)
    )
    active = active_result.first()
    if active is None:
        return {"active": False, "reason": "no_active_task"}
    # A chat session must never take over the run (it would get the run's
    # attempt id, or a fresh one that locks the run out) — t1 MUST-1.
    from app.services.chat_session_guard import refuse_chat_task_write
    await refuse_chat_task_write(session, request, agent, active, "recover")

    # Rate limit: max 1 recovery per task every 30s (Redis TTL key).
    # Protection against poll.sh crash loops + an agent calling `mc recover`
    # in a loop. Backend logs warnings but still serves the cached prompt.
    from app.redis_client import get_redis
    # Pool hygiene (incident 2026-09-14): the task select above opened a
    # read transaction; the Redis awaits below are not DB work. Read phase
    # — nothing uncommitted — so commit releases the connection before them.
    await session.commit()
    redis = await get_redis()
    cache_key = f"mc:recovery:attempt_id:{active.id}"
    try:
        cached_attempt = await redis.get(cache_key)
    except Exception:
        cached_attempt = None

    # Attempt-id writes go through the audit helper — task_attempt_audit is
    # declared its exclusive writer (models/task_attempt_audit.py:4). This path
    # used to assign the field directly, so recovery-driven rotations left no
    # trace: the live DB has 158 recoveries and zero audit rows from any of
    # them. That is the one trail that separates "the agent wrote from stale
    # context" from "the task was legitimately re-dispatched" after the fact.
    # Only an actual change is audited; the two reuse branches must stay silent
    # or a row per recovery call would bury the real rotations.
    _new_attempt: str | None = None
    _audit_reason: str | None = None

    if cached_attempt:
        # Reuse the last attempt_id instead of generating a new one — prevents
        # the agent from invalidating its own previous headers.
        _cached = cached_attempt.decode() if isinstance(cached_attempt, bytes) else cached_attempt
        if _cached != active.dispatch_attempt_id:
            _new_attempt = _cached
            _audit_reason = "recovery_redis_cached_attempt"
    elif active.dispatch_attempt_id:
        # Race fix (2026-05-12): if the task already has an attempt_id
        # (assigned via /me/poll or auto_dispatch_task), don't overwrite it.
        # Otherwise poll.sh would see a different attempt_id on the next poll
        # and re-paste the task. We reuse the existing ID and also cache it
        # in the Redis slot so subsequent recovery calls within the 30s TTL
        # stay consistent.
        try:
            await redis.setex(cache_key, 30, active.dispatch_attempt_id)
        except Exception:
            pass
    else:
        _new_attempt = str(uuid.uuid4())
        _audit_reason = "recovery_no_prior_attempt"
        try:
            await redis.setex(cache_key, 30, _new_attempt)
        except Exception:
            pass

    if _new_attempt is not None:
        from app.services.dispatch_attempt_audit import set_dispatch_attempt_id
        await set_dispatch_attempt_id(
            session, active, _new_attempt,
            caller="agent_recovery", reason=_audit_reason,
        )

    active.updated_at = _dt.datetime.now(tz=_dt.timezone.utc)
    session.add(active)
    await session.commit()
    await session.refresh(active)

    try:
        prompt = await build_agent_task_prompt(task=active, agent=agent, session=session)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Prompt generation failed: {e}")

    await emit_event(
        session,
        "task.agent_recovery",
        f"{agent.name} Recovery: '{active.title[:60]}'",
        severity="info",
        board_id=active.board_id,
        task_id=active.id,
        agent_id=agent.id,
        detail={"trigger": "agent_initiated_or_poll_first", "cached": bool(cached_attempt)},
    )

    return {
        "active": True,
        "task": {
            "id": str(active.id),
            "title": active.title,
            "status": active.status,
            "board_id": str(active.board_id) if active.board_id else None,
            "workspace_path": active.workspace_path,
            "prompt": prompt,
            "slug": getattr(active, "slug", None),
            "dispatch_attempt_id": active.dispatch_attempt_id,
        },
    }


@router.get("/agent/me/inbox", dependencies=[Depends(require_unsealed)])
async def agent_inbox(
    agent: Agent = Depends(require_agent),
    session: AsyncSession = Depends(get_session),
):
    """Nudge+Pull delivery (W2.1): the agent fetches its own unread thread
    messages instead of poll.sh pasting them. The API call IS the delivery —
    `mc inbox` prints the messages and then acks the highest seq per thread via
    POST /me/inbox/ack.

    Returns every not-yet-acked, deliverable message (`seq > last_acked_seq`,
    not own, not stale) on the agent's threads — the same scope/cursor/filter
    core the poll delivery path uses (`_resolve_agent_threads_with_cursors` +
    `_pending_thread_messages`). Cursors are created (fast-forwarded for
    finished tasks), and a leading run of never-deliverable messages is caught
    up; acking anything the agent is shown is the explicit job of the ack
    endpoint.

    Response: ``{"messages": [...], "threads": {thread_id: max_seq}}`` where
    max_seq is the highest unacked seq per thread (what `mc inbox` acks back).
    Non-comm_v2 agents get an empty payload, mirroring the poll flag gate.
    """
    if not getattr(agent, "comm_v2", False):
        return {"messages": [], "threads": {}}

    out: list[dict] = []
    threads_meta: dict[str, int] = {}
    # Persist first-sight (fast-forwarded) cursors even if this pull delivers
    # nothing — otherwise the next pull fast-forwards again. Explicit created
    # signal instead of `cursor in session.new` (autoflush empties session.new
    # before the check — see _resolve_agent_threads_with_cursors).
    resolved, changed = await _resolve_agent_threads_with_cursors(session, agent)
    for thread, thread_task, cursor in resolved:
        non_own, msgs, caught_up = await _pending_thread_messages(
            session, agent, thread, thread_task, cursor
        )
        changed = changed or caught_up
        if not non_own:
            continue
        # `thread_kind` lets `mc inbox` point at the room rules (`mc docs
        # groupchat`) for group threads — an operator @-mention is the one
        # way into a room that carries no round brief (08.09.2026).
        out.extend({**_serialize_message(m), "thread_kind": thread.kind} for m in non_own)
        # Ack target is the highest unacked seq in the thread (including the
        # agent's own posts that sit between deliverables) so a single ack
        # advances the cursor cleanly past everything the agent has now seen.
        threads_meta[str(thread.id)] = max(m.seq for m in msgs)

    if changed:
        await session.commit()
    return {"messages": out, "threads": threads_meta}


class _InboxAck(BaseModel):
    thread_id: uuid.UUID
    seq: int


@router.post("/agent/me/inbox/ack", dependencies=[Depends(require_unsealed)])
async def agent_inbox_ack(
    payload: _InboxAck,
    agent: Agent = Depends(require_agent),
    session: AsyncSession = Depends(get_session),
):
    """Advance the agent's ack cursor for one thread (Nudge+Pull, W2.1).

    Idempotent and never backwards: `last_acked_seq` only moves forward. Pull
    semantics — the GET was the delivery — so there is no cap at
    `last_delivered_seq`; `last_delivered_seq` is dragged up to at least the new
    ack so the two-stage invariant (`delivered >= acked`) holds.

    Guarded on two fronts:
    - Scope: `thread_id` must be one of the agent's active-task threads (same
      set the inbox pull serves). An unknown/foreign thread returns 404 and
      creates NO cursor — otherwise any agent could pre-poison arbitrary
      (agent, thread) cursors and bloat the table.
    - Cap at reality: the ack is capped at the thread's highest existing
      `Message.seq` (0 for an empty thread). Without it, `seq=999` on a
      one-message thread would set the cursor to 999 and permanently skip
      messages 2..999 that arrive later.
    Non-comm_v2 agents get 404, mirroring the poll flag gate.
    """
    from sqlalchemy import func
    from app.models.thread import Message

    if not getattr(agent, "comm_v2", False):
        raise HTTPException(status_code=404, detail="comm_v2 messaging not enabled for this agent")

    scoped_thread_ids = {
        thread.id for thread, _ in await _message_threads_for_agent(agent, session)
    }
    if payload.thread_id not in scoped_thread_ids:
        raise HTTPException(status_code=404, detail="thread not in agent's active scope")

    max_seq = (
        await session.exec(
            select(func.coalesce(func.max(Message.seq), 0)).where(
                Message.thread_id == payload.thread_id
            )
        )
    ).one()
    capped = min(payload.seq, max_seq)

    cursor, _created = await _get_or_create_thread_cursor(
        session, agent.id, payload.thread_id
    )
    if capped > cursor.last_acked_seq:
        cursor.last_acked_seq = capped
    if cursor.last_delivered_seq < cursor.last_acked_seq:
        cursor.last_delivered_seq = cursor.last_acked_seq
    session.add(cursor)
    await session.commit()
    await session.refresh(cursor)
    return {
        "thread_id": str(payload.thread_id),
        "last_acked_seq": cursor.last_acked_seq,
        "last_delivered_seq": cursor.last_delivered_seq,
    }


@router.post("/agent/me/recover-task", dependencies=[Depends(require_unsealed)])
async def agent_recover_task(
    request: Request,
    agent: Agent = Depends(require_agent),
    session: AsyncSession = Depends(get_session),
):
    """DEPRECATED (ADR-024): mutates task status → inbox, which can lead to
    dispatch loops on crash loops. New way: `GET /agent/me/active-task-recovery`
    (read-only, generates a fresh attempt_id, no status change).

    Older recovery endpoint for poll runtimes (cli-bridge, host) after a restart.
    poll.sh now calls the new GET endpoint. This POST remains only for
    backward compat and will be removed in the future.

    If an agent container/launchd job restarts while a task is 'in_progress',
    the tmux/claude context is gone, but the backend status stays
    'in_progress' → /agent/me/poll only returns `state=working` without a
    prompt. poll.sh calls this endpoint on the first startup poll, which
    resets the task to 'inbox'. The next poll cycle delivers it as
    `new_task` with the full prompt.
    """
    from app.models.task import TaskComment as _TC, TaskEvent
    import datetime as _dt

    active_result = await session.exec(
        select(Task)
        .where(Task.assigned_agent_id == agent.id)
        .where(Task.status.in_(["in_progress", "blocked"]))  # type: ignore[union-attr]
        .order_by(Task.updated_at.desc())  # type: ignore[union-attr]
        .limit(1)
    )
    active = active_result.first()

    if active is None:
        return {"recovered": False, "reason": "no_active_task"}
    from app.services.chat_session_guard import refuse_chat_task_write
    await refuse_chat_task_write(session, request, agent, active, "recover")

    # Rate limit: recovery may be triggered no more than 1x/60s per task.
    # Protection against poll.sh crash loops (FIRST_POLL=true on every restart).
    cooldown_cutoff = _dt.datetime.now(tz=_dt.timezone.utc) - _dt.timedelta(seconds=60)
    recent_recovery = (await session.exec(
        select(TaskEvent)
        .where(TaskEvent.task_id == active.id)
        .where(TaskEvent.reason == "agent_restart_recovery")
        .where(TaskEvent.created_at > cooldown_cutoff)  # type: ignore[union-attr]
        .limit(1)
    )).first()
    if recent_recovery is not None:
        logger.warning(
            "Recovery rate-limited for task %s (agent %s) — last recovery at %s",
            active.id, agent.name, recent_recovery.created_at,
        )
        return {
            "recovered": False,
            "reason": "rate_limited",
            "task_id": str(active.id),
            "last_recovery_at": recent_recovery.created_at.isoformat(),
        }

    active, old_status = await lock_and_set(session, active.id, "inbox", actor="agent")
    active.dispatched_at = None
    active.ack_at = None
    active.started_at = None
    # Reset run_control: otherwise an old 'stopped' flag lingers and
    # later blocks the status transition (-> deadlock in the agent).
    active.run_control = None
    active.updated_at = utcnow()
    session.add(active)

    # Recovery system comment (audit trail)
    recovery_comment = _TC(
        task_id=active.id,
        author_type="agent",
        author_agent_id=agent.id,
        content=(
            f"**Recovery triggered** — {agent.name} hat beim Startup einen "
            f"`in_progress` Task ohne Kontext gefunden (Container-/Host-Restart "
            f"oder claude-Crash). Task wird re-dispatched, naechster Poll "
            f"liefert den Prompt neu."
        ),
        comment_type="system",
    )
    session.add(recovery_comment)
    await session.commit()
    await session.refresh(active)

    from app.services.task_lifecycle import record_task_event
    await record_task_event(
        session, active.id, old_status, "inbox",
        changed_by="agent", agent_id=agent.id, reason="agent_restart_recovery",
    )

    await emit_event(
        session, "task.recovery_triggered",
        f"{agent.emoji or '🤖'} {agent.name}: Task '{active.title}' re-dispatched nach Agent-Restart",
        board_id=active.board_id, task_id=active.id, agent_id=agent.id,
        severity="warning",
        detail={"reason": "agent_restart_recovery", "previous_status": old_status},
    )

    return {
        "recovered": True,
        "task_id": str(active.id),
        "task_title": active.title,
        "previous_status": old_status,
    }

# ── Heartbeat control channel (Fix 3, omp stop-signal) ────────────────────
# The omp-bridge's heartbeater is the ONLY open channel while a native-TUI
# turn runs (serve_loop blocks in _observe_native_turn; poll only reacts at
# turn boundaries), so the heartbeat response carries a `control` object:
#   hard  — run must end NOW: operator stop (run_control == "stopped") or
#           the task blocked by a FOREIGN actor (user / lead), i.e. NOT the
#           agent's own `mc blocked`.
#   soft  — unread blocker/handoff comments beyond the agent's comment
#           cursor: end the turn, deliver the nudge, continue the session.
# Both at once -> hard. A response WITHOUT `control` = legacy behavior
# (sabotage probe / rollback path).
_HEARTBEAT_CONTROL_COMMENT_TYPES = frozenset({"blocker", "handoff"})


def _heartbeat_control(
    active_task,
    agent_id,
    blocked_episode_comments: list,
):
    """Pure decision core of the heartbeat control channel (unit-testable).

    active_task: the agent's in_progress task row (or None).
    blocked_episode_comments: comments on the active task created at-or-after
    blocked_at (the caller slices; keeps this function DB-free).
    """
    if active_task is None:
        return None

    if getattr(active_task, "run_control", None) == "stopped":
        # A stopped run is always hard, even with foreign blocker traffic.
        return {
            "interrupt": "hard",
            "reason": "run_control=stopped (Stop durch Operator)",
        }

    if getattr(active_task, "status", None) == "blocked":
        # Foreign-actor detection: within this blocked episode the newest
        # blocker/handoff signal must NOT be the agent's own comment. A
        # user-authored comment of ANY type also counts (the operator talks
        # directly to the agent, mirroring _is_deliverable_for).
        foreign = [
            c for c in blocked_episode_comments
            if getattr(c, "comment_type", "") in _HEARTBEAT_CONTROL_COMMENT_TYPES
            or getattr(c, "author_type", "") == "user"
        ]
        newest = foreign[-1] if foreign else None
        self_authored = (
            newest is not None
            and getattr(newest, "author_type", "") == "agent"
            and getattr(newest, "author_agent_id", None) == agent_id
        )
        if not self_authored:
            return {
                "interrupt": "hard",
                "reason": "Task blocked durch Fremdakteur (Stop/Block von User oder Lead)",
            }

    return None


# Statuses in which a task the bridge still reports as RUNNING has been taken
# away from the agent on purpose (requeue, cancel, abort, fail by others).
# `done`/`review` are deliberately absent: the agent's own `mc finish` sets
# them at the end of the very turn that is still reporting the task_id.
# `waiting`/`blocked` are the agent's own park/ask states (handled above).
_WITHDRAWN_TASK_STATUSES = ("inbox", "cancelled", "aborted", "failed")


def _delivered_not_yet_claimed(task, attempt_id) -> bool:
    """A card the poll delivered and the bridge is still waiting on the
    model for (19.10.2026, "delivering is not working"): inbox,
    dispatched_at set, not acked, and the bridge reports the SAME dispatch
    attempt. The omp-bridge (ACP) claims only on the model's first sign of
    life, so this shape is live work, not a withdrawal. Every requeue path
    clears dispatched_at and the attempt id, and the ACK-timeout ladder
    rotates the attempt — those still read as withdrawn."""
    return (
        task.status == "inbox"
        and task.dispatched_at is not None
        and task.ack_at is None
        and bool(attempt_id)
        and str(task.dispatch_attempt_id or "") == str(attempt_id)
    )


async def _withdrawn_task_reason(
    session, agent, task_id, *, previously_held=None, attempt_id=None,
) -> str | None:
    """Return a human reason if the task the bridge reports as running is no
    longer this agent's live work (reassigned or requeued/cancelled); None
    otherwise. Best-effort: any DB hiccup returns None (legacy shape).

    Sabotage guard (Fix 3b case c): a task that never belonged to this agent
    must not steer its control channel — the reassignment branch therefore
    only fires when the agent's own pre-heal pointer (`previously_held`)
    still names that task."""
    try:
        from app.models.task import Task as _Task
        task = await session.get(_Task, task_id)
        if task is None:
            return None
        if task.assigned_agent_id != agent.id:
            if previously_held != task.id:
                return None
            return (
                f"Task {task.id} wurde dir entzogen (an anderen Agenten "
                f"uebergeben) — nicht weiterarbeiten"
            )
        if task.status in _WITHDRAWN_TASK_STATUSES:
            if _delivered_not_yet_claimed(task, attempt_id):
                return None
            return (
                f"Task {task.id} wurde dir entzogen (Status {task.status}) — "
                f"nicht weiterarbeiten"
            )
        return None
    except Exception:  # noqa: BLE001 — control is best-effort
        return None


async def _collect_heartbeat_control(session, agent, active_task):
    """DB side of the control channel: assembles the inputs for
    _heartbeat_control from the active task's comments + the agent's own
    signal watermark, plus the soft check (unread blocker/handoff beyond it).

    Maintains `AgentTaskCommentCursor.last_signalled_comment_id` — a field
    separate from `last_seen_comment_id` (B1, PR #519 Rex review; see that
    model's docstring). `last_seen_comment_id` is the /me/poll DELIVERY
    watermark: poll.sh advances it only AFTER handing a comment to the
    agent. The heartbeat is the ONLY comment-awareness channel the
    ACP-bridge path has while a turn is blocked (it doesn't poll again
    until the turn ends), so it needs its own watermark to advance on every
    beat without touching poll's — writing `last_seen_comment_id` here
    instead marked comments "delivered" before poll ever sent them,
    silently swallowing real messages (incident 12.09.2026, Karte 584795fd
    surfaced the missing-cursor case; the shared-field bug affected every
    ACP turn once fixed for that, live-reproduced in this PR's review).

    Two guards keep a missing/stale signal-cursor from misfiring the soft
    channel:
      - A comment authored by the agent itself is never an unread message
        TO itself — filtered out of `soft_unread` regardless of the cursor.
      - No signal-cursor row yet does NOT mean "every historic comment is
        unseen", but it also must NOT mean "nothing is unseen" — the
        dispatch prompt only carried comments that existed as of the
        dispatch boundary (mirrors the bridge's own
        `delivery.drop_comments()` at dispatch). With no persisted
        watermark yet, "unseen" is therefore everything created AFTER that
        boundary, not an unconditional `[]` — the latter swallowed the very
        first real comment posted after a fresh dispatch (B-1, PR #519 Rex
        review round 3: `all_comments` only starts existing once that first
        comment lands, so `[]` silently ate it before the seed ever had a
        real id to seed to). Once the seed write below has run once, later
        beats switch to the ID-based lookup against the persisted
        watermark.

        The dispatch boundary itself is derived falling back through
        `dispatched_at -> ack_at -> started_at` (B-3, PR #519 Rex review
        round 3): `dispatched_at` is None not only for the odd legacy row,
        but on a completely ordinary path — `PATCH .../tasks/{id}` with
        `{"status": "in_progress"}` (the UI's own re-open action, e.g.
        `frontend-v2/src/app/tasks/page.tsx`) sets `started_at`/`ack_at`
        but never touches `dispatched_at`, and every return to inbox clears
        `dispatched_at` outright (`routers/tasks.py`). `ack_at` is set on
        exactly that path, so it is the next-best anchor; `started_at`
        (first-set-wins across re-opens) is the last resort. Only a task
        with none of the three set falls back to the unconditional `[]`.

    Any failure in the decision itself returns None, so the heartbeat
    response stays legacy-shaped; a failure while persisting the watermark
    is separately best-effort and never discards an already-decided
    control signal.
    """
    if active_task is None:
        return None
    try:
        from app.models.task import TaskComment as _TC
        from app.models.agent_task_comment_cursor import AgentTaskCommentCursor
        import datetime as _dt

        cursor = (await session.exec(
            select(AgentTaskCommentCursor).where(
                AgentTaskCommentCursor.agent_id == agent.id,
                AgentTaskCommentCursor.task_id == active_task.id,
            )
        )).first()
        had_signal_cursor = (
            cursor is not None and cursor.last_signalled_comment_id is not None
        )

        all_comments = list((await session.exec(
            select(_TC)
            .where(_TC.task_id == active_task.id)
            .order_by(_TC.created_at.asc())  # type: ignore[union-attr]
        )).all())

        def _aware(ts):
            if ts is not None and ts.tzinfo is None:
                return ts.replace(tzinfo=_dt.timezone.utc)
            return ts

        # Blocked episode = comments at-or-after blocked_at (None -> all).
        blocked_at = _aware(getattr(active_task, "blocked_at", None))
        episode = [
            c for c in all_comments
            if blocked_at is None or _aware(c.created_at) >= blocked_at
        ]

        # Unseen slice relative to the signal watermark (position of
        # last_signalled in the FULL log, then the comments after it). No
        # watermark yet -> nothing NEW this beat (see docstring); the
        # seed-to-tail write happens below.
        if had_signal_cursor:
            idx = next(
                (i for i, c in enumerate(all_comments)
                 if c.id == cursor.last_signalled_comment_id),
                -1,
            )
            unseen = all_comments[idx + 1:] if idx >= 0 else all_comments
        else:
            # No persisted watermark yet — fall back to the dispatch
            # boundary instead of an unconditional `[]` (B-1, PR #519 Rex
            # review round 3). `dispatched_at` alone goes missing on a
            # normal re-open path (PATCH .../tasks/{id} status=in_progress
            # sets ack_at/started_at, never dispatched_at — B-3, PR #519 Rex
            # review round 3), so derive the boundary falling back through
            # dispatched_at -> ack_at -> started_at. Only a task with none
            # of the three set (no time anchor at all) keeps the old, safe
            # `[]` behavior.
            dispatch_boundary = _aware(
                getattr(active_task, "dispatched_at", None)
                or getattr(active_task, "ack_at", None)
                or getattr(active_task, "started_at", None)
            )
            unseen = (
                []
                if dispatch_boundary is None
                else [
                    c for c in all_comments
                    if _aware(c.created_at) > dispatch_boundary
                ]
            )
        soft_unread = [
            c for c in unseen
            if c.comment_type in _HEARTBEAT_CONTROL_COMMENT_TYPES
            # An agent never counts as an unread sender to itself. `c` is a
            # real TaskComment row straight from the query above, so both
            # fields are always present (models/task.py) — a getattr default
            # here would silently keep filtering after a rename instead of
            # raising (nit, PR #519 Rex review round 3).
            and not (
                c.author_type == "agent"
                and c.author_agent_id == agent.id
            )
        ]

        control = _heartbeat_control(active_task, agent.id, episode)
        if control is None and soft_unread:
            control = {
                "interrupt": "soft",
                "reason": "Ungelesene blocker/handoff-Nachrichten warten",
            }
    except Exception:  # noqa: BLE001 — control is best-effort, never breaks the heartbeat
        return None

    # Ack: advance the SIGNAL watermark to what this beat has now accounted
    # for (the seed-to-tail case above, or a watermark that already existed
    # but sits behind the log). `_upsert_signalled_cursor`, NOT
    # `_upsert_cursor` — the latter would advance /me/poll's delivery
    # watermark instead (B1, PR #519 Rex review). Separate try — a write
    # hiccup here must never discard a `control` signal already decided
    # above.
    #
    # This advance happens unconditionally, so the soft interrupt fires at
    # most ONCE per comment, not repeatedly until the agent actually acts on
    # it — a beat that decides `soft` still pulls the watermark past that
    # comment. Nothing is lost: delivery to the agent runs on the separate
    # `last_seen_comment_id` watermark (untouched here), so the next
    # `/me/poll` hands the comment over regardless (PR #519 Rex review,
    # round 2, warning 1).
    #
    # Same when a HARD control wins the same beat: `if control is None and
    # soft_unread` below never fires, so any soft-eligible comments in
    # `unseen` are never signalled — yet the watermark still advances past
    # them here, since it is unconditional on `all_comments`, not on which
    # branch of `control` was chosen. Again no data loss (poll's watermark
    # is separate), just no soft signal for a comment the hard interrupt
    # already made moot (PR #519 Rex review, round 2, warning 2).
    try:
        if all_comments and (
            not had_signal_cursor
            or all_comments[-1].id != cursor.last_signalled_comment_id
        ):
            await _upsert_signalled_cursor(
                session, agent.id, active_task.id, all_comments[-1].id,
            )
            await session.commit()
    except Exception:  # noqa: BLE001 — cursor persistence is best-effort
        pass

    return control


@router.post("/agent/me/heartbeat")
async def agent_heartbeat(
    payload: AgentHeartbeatPayload,
    agent: Agent = Depends(require_agent),
    session: AsyncSession = Depends(get_session),
):
    """Agent signals it's alive. Updates last_seen_at, run_state AND status.

    For non-gateway agents (cli-bridge, host), this is the only way to set
    status to idle/working — session_monitor doesn't apply to them.

    Bug 2 self-heal (2026-05-13): the DB fields `status`, `current_task_id`,
    `last_task_activity_at` regularly drift from the task-table state
    (live bug: Sparky had an `in_progress` task assigned, claude was cooking
    internally for 12 minutes, poll.sh sent `status: idle` because it had no
    NEW task → the agent appeared "idle" to the operator even though it was
    working, Boss/operator could carelessly dispatch it a 2nd task). Fix:
    heartbeat checks the task table for an active assigned task (status
    `in_progress`, a held `waiting` task, or — ADR-097 — the delivered,
    not yet claimed card the bridge reports with the same attempt). If
    yes → status stays `working`, current_task_id gets synced to the task,
    last_task_activity_at gets stamped. This way the
    agent row converges to the truth by the next heartbeat at the latest.
    `blocked`/`review`/`done`/`failed` are NOT "actively working" — for
    those, the payload status is respected.
    """
    import datetime

    from app.models.task import Task as _Task

    # ADR-110 §4: a sealed place reports a status from a two-value enum and
    # nothing else — no task, no attempt, no context value is stored from it.
    if agent.sealed:
        if payload.status not in SEALED_HEARTBEAT_STATUSES:
            raise HTTPException(
                status_code=422,
                detail=f"status must be one of: {', '.join(sorted(SEALED_HEARTBEAT_STATUSES))}",
            )
        payload = AgentHeartbeatPayload(status=payload.status)

    # Bauplan Lauf 2 Teil 3 (21.09.2026): captured BEFORE any mutation below,
    # so the working->idle flank check further down compares against the
    # state as it was when this heartbeat arrived — not against a value this
    # same call already overwrote.
    _prev_status = agent.status

    agent.last_seen_at = datetime.datetime.now(tz=datetime.timezone.utc)

    # The task table is the source of truth. We read it here once and
    # derive from it whether the agent is "really" working — independent
    # of what poll.sh reports.
    # First come stays: while the pointer still names a running task of
    # this agent, keep it. A worker with parallel sessions has several
    # in_progress tasks; the unordered lookup below picked any one of them
    # and flipped the pointer every 30 s, undoing the ACK's "first come"
    # rule (task_lifecycle.point_worker_at_task_if_free).
    active_task = None
    if agent.current_task_id is not None:
        active_task = (await session.exec(
            select(_Task).where(
                _Task.id == agent.current_task_id,
                _Task.assigned_agent_id == agent.id,
                _Task.status == "in_progress",
            ).limit(1)
        )).first()
    if active_task is None:
        active_res = await session.exec(
            select(_Task).where(
                _Task.assigned_agent_id == agent.id,
                _Task.status == "in_progress",
            ).limit(1)
        )
        active_task = active_res.first()

    # `waiting` preserves the hold (Interaction 2.0, Task 12): a blocking ask
    # parks the session on an answer, and /me/poll's waiting-hold is keyed
    # off agent.current_task_id. Without this branch the next heartbeat fell
    # into the else-branch below and cleared current_task_id — poll.sh then
    # saw state=idle, reset the session, and every blocking answer went
    # through the parked re-dispatch path instead of live injection (live
    # pilot finding 2026-07-20). Deliberately PRESERVE-only, keyed off the
    # existing current_task_id pointer: after _maybe_park_waiting_task
    # releases the session (clears the pointer), the heartbeat must not
    # resurrect the hold — a parked waiting task stays parked.
    if active_task is None and agent.current_task_id is not None:
        _wait_res = await session.exec(
            select(_Task).where(
                _Task.id == agent.current_task_id,
                _Task.assigned_agent_id == agent.id,
                _Task.status == "waiting",
            ).limit(1)
        )
        active_task = _wait_res.first()

    # Delivered, not yet claimed (ADR-097; review Z1, 20.10.2026): the
    # bridge reports the turn's task and attempt from the first second,
    # while the model loads or does its prefill — the card is still inbox.
    # Same rule as the withdrawn-task guard (_delivered_not_yet_claimed):
    # that card IS this agent's live work. Without this the else-branch
    # below cleared current_task_id within 30 s, and the chat's task block
    # and "Working on <task>" row vanished until the model's first ACK.
    if active_task is None and payload.task_id and payload.attempt_id:
        try:
            _turn_tid = uuid.UUID(str(payload.task_id))
        except (ValueError, AttributeError):
            _turn_tid = None
        if _turn_tid is not None:
            _delivered = await session.get(_Task, _turn_tid)
            if (
                _delivered is not None
                and _delivered.assigned_agent_id == agent.id
                and _delivered_not_yet_claimed(_delivered, payload.attempt_id)
            ):
                active_task = _delivered

    # Fix 3: capture the pre-self-heal active-task pointer — the Bug-18
    # self-heal below clears current_task_id for blocked/stopped tasks
    # (they don't match the in_progress lookup), but exactly those runs are
    # the interrupt cases the control channel must see.
    _pre_heal_task_id = agent.current_task_id
    if active_task is not None:
        # current_task_id lock self-heal: derive from the DB independent of
        # the payload. This fixes the original bug 2 (Sparky.current_task_id=
        # None even though a task was assigned) without masking agent state.
        agent.current_task_id = active_task.id
        # status / run_state / last_task_activity_at follow the payload
        # (bug 2 refined 2026-05-13). poll.sh is responsible for sending
        # "working" when claude is really active (bug 13). If poll.sh
        # reports idle on an active task → the operator sees status=idle +
        # current_task_id set in the UI = a clear signal "task assigned but
        # agent not active, what's going on?".
        if payload.status == "working":
            agent.status = "working"
            agent.run_state = "running"
            agent.last_task_activity_at = agent.last_seen_at
        else:
            agent.run_state = "running" if payload.status == "working" else "idle"
            if payload.status in ("idle", "working", "online"):
                agent.status = payload.status
    else:
        # No active task in the task table.
        # Bug 18 fix (2026-05-14): if poll.sh reports "working" but the
        # backend finds no in_progress assigned task → stale state.
        # Example: claude still renders a memory-save in the pane after task
        # done → detect_turn_state says "working" → heartbeat sends working →
        # WITHOUT this fix, agent.status="working" stays forever (seen with
        # Sparky 2026-05-14: status=working + current_task_id=None for
        # hours). Self-heal: force working-without-task → idle.
        if payload.status == "working":
            # Fix 3b (2026-09-08): a bridge that reports payload.task_id (its
            # live turn context) proves a turn IS running — even though the
            # task is not in_progress in the DB (e.g. the lead just set it
            # blocked). Coercing to idle here would break Guard 3: the next
            # dispatch would paste into the RUNNING turn (live incident
            # 08.09.2026 10:15). Keep status=working; only verify the task
            # belongs to this agent — a foreign task_id must never hold the
            # status. Legacy bridges (no task_id) keep the original self-heal.
            _turn_task_assigned = False
            if payload.task_id:
                try:
                    _turn_task = await session.get(_Task, uuid.UUID(str(payload.task_id)))
                except (ValueError, AttributeError):
                    _turn_task = None
                _turn_task_assigned = (
                    _turn_task is not None
                    and _turn_task.assigned_agent_id == agent.id
                )
            if _turn_task_assigned:
                agent.status = "working"
                agent.run_state = "running"
                agent.last_task_activity_at = agent.last_seen_at
            else:
                logger.warning(
                    "Bug 18 self-heal: agent %s heartbeated 'working' but no "
                    "in_progress task assigned — coercing status to 'idle'",
                    agent.name,
                )
                agent.status = "idle"
                agent.run_state = "idle"
        else:
            agent.run_state = "running" if payload.status == "working" else "idle"
            if payload.status in ("idle", "working", "online"):
                agent.status = payload.status
        # Explicitly clear current_task_id — prevents an old pointer from
        # lingering after task done/failed (Sparky symptom 2026-05-14).
        if agent.current_task_id is not None:
            agent.current_task_id = None

    # rule: R-runtime-window-one-source - the agent page divides by the chat's window
    # The agent's window follows its runtime (round-2 user test 23.10.2026:
    # 200k on the row, 1M served, agent page vs chat disagreed). Read here,
    # BEFORE the pool-hygiene commit below — it is DB work and must not pin
    # a connection across the Redis awaits. Never breaks a heartbeat.
    if agent.runtime_id is not None:
        try:
            from app.models.runtime import Runtime as _Runtime
            from app.services.runtime_window import agent_shown_window

            from app.services.runtime_window import shown_context

            _window = agent_shown_window(await session.get(_Runtime, agent.runtime_id))
            if _window and agent.context_max != _window:
                # The stored tokens were derived from the agent's reported
                # PERCENT (below) against the old window — shown_context keeps
                # that percent until the next reading instead of shrinking it.
                agent.context_tokens, agent.context_max = shown_context(
                    agent.context_tokens, agent.context_max, _window
                )
        except Exception:  # noqa: BLE001 — a display figure never breaks the heartbeat
            logger.warning("heartbeat: runtime window of %s not readable", agent.name, exc_info=True)

    # CTX-01 (Phase 6): Docker self-report context-window usage. Inverts the
    # display formula at line 166 so frontend bars stay accurate.
    # Pool hygiene (incident 2026-09-14): the task selects above opened a
    # transaction and the self-heal above is dirty. The Redis awaits below
    # are not DB work — commit here so no pool connection is pinned across
    # them (the ctx bookkeeping below is persisted by the commit further
    # down).
    await session.commit()
    if payload.context_pct is not None and agent.context_max:
        agent.context_tokens = round(payload.context_pct / 100 * agent.context_max)
        try:
            await (await get_redis()).delete(f"mc:ctx:miss:{agent.id}")
        except Exception:  # noqa: BLE001 — bookkeeping only
            pass
    elif payload.context_pct is None and agent.context_tokens is not None:
        # "No value" instead of "old value" (10.09.2026): when an agent
        # reports no context value for three heartbeats in a row (status line
        # not recognised, fresh session), the stored value becomes NULL =
        # unknown. Otherwise the start page shows an hours-old percentage as
        # current — and warns at "100 %" while the agent is at 10 %.
        try:
            _r = await get_redis()
            _miss = await _r.incr(f"mc:ctx:miss:{agent.id}")
            await _r.expire(f"mc:ctx:miss:{agent.id}", 3600)
            if _miss >= CONTEXT_UNKNOWN_AFTER_MISSES:
                agent.context_tokens = None
        except Exception:  # noqa: BLE001 — never break the heartbeat
            pass

    # Host agents: flip provision_status "provisioning" -> "provisioned" on
    # the first heartbeat that ever arrives (2026-07-10 E2E Lauf 3). The
    # generic host provisioning chain (host_provisioning.py) stages files +
    # starts a poller, but with launchd autoload disabled (the normal case,
    # see /provision's `agent.provision_status = "provisioned" if
    # load["loaded"] else "provisioning"`) nothing else ever transitions it
    # once staging leaves it on "provisioning" — a real, heartbeating agent
    # stayed permanently "not ready" in /health-check. cli-bridge agents are
    # untouched: their own provisioning flow (services/provisioning.py)
    # already flips to "provisioned" once the container starts, independent
    # of any heartbeat — this only ever fires for agent_runtime == "host".
    just_provisioned = agent.agent_runtime == "host" and agent.provision_status == "provisioning"
    if just_provisioned:
        agent.provision_status = "provisioned"
        agent.provisioned_at = agent.last_seen_at

    session.add(agent)
    await session.commit()

    # Bauplan Lauf 2 Teil 3 (21.09.2026): working->idle flank drains the
    # agent's Redis task queue. Guard 3 (dispatch.py Teil 2) can queue a card
    # behind an in-turn agent instead of pasting it; Hermes marks its task
    # done/review BEFORE its ACP turn actually finishes (still writing a
    # summary/posting comments), so without this trigger the queued card
    # would sit until the 15-min pending escalation. Fires only on the
    # transition (not every idle heartbeat) — drain_agent_task_queue is
    # itself idempotent/self-checking (task_queue.py), and a failing drain
    # must never break the heartbeat response (create_tracked_task is
    # fire-and-forget). Read AFTER the commit above so the drain sees the
    # freshly-persisted status, matching the task_lifecycle.py drain sites.
    from app.config import settings as _heartbeat_settings

    if (
        _heartbeat_settings.host_turn_signal_enabled
        and _prev_status == "working"
        and agent.status != "working"
    ):
        from app.services.task_queue import drain_agent_task_queue
        from app.utils import create_tracked_task

        create_tracked_task(drain_agent_task_queue(str(agent.id)))

    if just_provisioned:
        await emit_event(
            session,
            "agent.provisioned",
            f"{agent.name} (host) provisioned — first heartbeat received",
            severity="info",
            agent_id=agent.id,
            board_id=agent.board_id,
        )
    # Fix 3 (omp stop-signal): control channel in the heartbeat response.
    # Computed AFTER the commit so the read sees the just-persisted state.
    # stopped/blocked run (exactly the interrupt cases) would fall through
    # AND the Bug-18 self-heal clears the pointer — hence the pre-heal id.
    #
    # Fix 3b (2026-09-08): the bridge's payload task_id is the TRUTH about
    # what is actually running — it wins over current_task_id/pre-heal
    # state, ANY status. Guardrail: it counts ONLY if that task is assigned
    # to THIS agent (a foreign task_id must never steer this agent's
    # control channel — sabotage guard). Old bridges send no task_id and
    # fall through to the pre-heal lookup below, unchanged.
    _control_task = None
    _payload_task_id = None
    if payload.task_id:
        try:
            _payload_task_id = uuid.UUID(str(payload.task_id))
        except (ValueError, AttributeError):
            _payload_task_id = None
        if _payload_task_id is not None:
            _control_task = (await session.exec(
                select(_Task).where(
                    _Task.id == _payload_task_id,
                    _Task.assigned_agent_id == agent.id,
                ).limit(1)
            )).first()
    if _control_task is None and active_task is not None:
        _control_task = active_task
    if _control_task is None and _pre_heal_task_id is not None:
        _control_task = (await session.exec(
            select(_Task).where(
                _Task.id == _pre_heal_task_id,
                _Task.assigned_agent_id == agent.id,
            ).limit(1)
        )).first()
    control = await _collect_heartbeat_control(session, agent, _control_task)
    # Withdrawn-task guard (incident 09.09.2026 16:59): the bridge reports a
    # RUNNING turn for task X, but X is no longer this agent's live work —
    # the lead moved it back to inbox / handed it to another agent / it was
    # cancelled. Nothing above fires (no stop button, no foreign block), so
    # the turn kept running for 48 min on a card that already belonged to
    # someone else — invisible to MC (agent idle, no active task). A
    # withdrawn task is always a HARD interrupt; the bridge halts without
    # escalation and tells the model not to resume that work.
    if _payload_task_id is not None:
        _withdrawn = await _withdrawn_task_reason(
            session, agent, _payload_task_id, previously_held=_pre_heal_task_id,
            attempt_id=payload.attempt_id,
        )
        if _withdrawn is not None:
            control = {"interrupt": "hard", "reason": _withdrawn}
    response = {"ok": True, "agent": agent.name}
    if control is not None:
        response["control"] = control
    return response
