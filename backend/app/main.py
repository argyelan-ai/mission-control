import asyncio
import os
import logging
from contextlib import asynccontextmanager

from app.utils import create_tracked_task as _create_background_task

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.database import engine
from app.log_redaction import install_log_redaction
from app.redis_client import close_redis

# Structured logging (structlog) — JSON in production, human-readable in dev
import structlog

shared_processors = [
    structlog.contextvars.merge_contextvars,
    structlog.stdlib.add_logger_name,
    structlog.stdlib.add_log_level,
    structlog.processors.TimeStamper(fmt="iso"),
    structlog.processors.StackInfoRenderer(),
]

if settings.environment == "production":
    # JSON for docker compose logs | jq
    structlog.configure(
        processors=[
            *shared_processors,
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
    )
else:
    # Human-readable for local development
    structlog.configure(
        processors=[
            *shared_processors,
            structlog.dev.ConsoleRenderer(),
        ],
        wrapper_class=structlog.stdlib.BoundLogger,
        logger_factory=structlog.stdlib.LoggerFactory(),
    )

logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s: %(message)s")

# Remove secrets from log lines BEFORE a handler writes them (httpx logs
# outgoing URLs incl. the Telegram bot token, uvicorn.access the
# `?token=<JWT>` query of SSE/WebSocket connections). Right after
# basicConfig, so the root handlers exist.
install_log_redaction()
from app.routers import (
    activity,
    agent_chat,
    agent_chats,
    chat_dictation,
    chat_speech,
    chat_files,
    agent_comments,
    agent_comms,
    comms,
    agent_scoped,
    agent_task_status,
    agent_thread_attachments,
    agent_templates,
    agents,
    ai_providers,
    config_checks,
    claude_account,
    approvals,
    auth,
    files,
    boards,
    channels,
    clawhub,
    capabilities as capabilities_router,
    cli_plugins,
    cli_tools,
    browser_live,
    browser_sessions,
    cli_terminal,
    consensus,
    credentials,
    deliverable_view,
    groups,
    deploy,
    hosts,
    host_recipes,
    install_requests,
    internal,
    memory,
    mcp_servers,
    model_prices,
    models,
    local_registry,
    loops,
    nodes,
    references,
    project_git,
    projects,
    prompt_templates,
    repos,
    run_record,
    heads,
    night_shift,
    runtimes,
    runtime_schedules,
    schedule,
    secrets,
    settings as settings_router,
    slack,
    skills,
    skill_lab,
    system,
    system_update,
    tags,
    tasks,
    usage,
    voice,
    voice_live,
    x_posts,
)
from app.background import (
    prepare_process,
    start_background_services,
    stop_background_services,
    start_vault_services,
    stop_vault_services,
    _vault_lint_loop,
    _vault_decay_loop,
    _telegram_topic_purge_loop,
    TELEGRAM_TOPIC_PURGE_INTERVAL_SECONDS,
    TELEGRAM_TOPIC_RETENTION_DAYS,
)
from app.routers import vault as vault_router_module
from app.routers import chat_commands as chat_commands_router_module
from app.routers import chat_computer as chat_computer_router_module
from app.routers import chat_new as chat_new_router_module
from app.routers import chat_record as chat_record_router_module
from app.routers import knowledge_root as knowledge_root_router_module
from app.routers import extensions as extensions_router_module
from app.routers import search as search_router_module
# Architecture E part 2 (Rex review PR #500, B1): the seed helpers live
# in app.seeds (shared with app.background.prepare_process) — app.main
# imports them from there so the worker no longer has to pull in app.main.
from app.seeds import (
    _seed_templates,
    _seed_scheduled_jobs,
    _seed_runtimes,
    _seed_local_recipes,
    _seed_hosts,
    _ensure_slot_runtimes,
    _seed_github_token,
)

logger = logging.getLogger("mc.startup")


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Startup — check templates + seed builtin templates + start background services.
    # Phase 29 (ADR-039): OpenClaw RPC connect removed. Backend no longer dials a Gateway.
    # Second pass: uvicorn creates `uvicorn.access` & co. only at server
    # start (own handler, propagate=False) — at the import above they did
    # not exist yet. Without this call access lines keep leaking the
    # `?token=<JWT>` (live finding 26.07.2026). Idempotent.
    install_log_redaction()
    _verify_jinja_templates()
    # validate_boot_secrets() + DB-Seeds + Channel-/AI-Provider-Overrides +
    # Qdrant-Index-Setup: siehe prepare_process() — geteilter Boot-Vorbe-
    # reitungspfad mit backend/app/worker.py (Rex-Review PR #479, Blocker B2).
    await prepare_process()
    # ADR-110 §8 restart rule: a registered request that was approved but has
    # no result was running in THIS process (its one run is a task of the
    # API process, never of the worker) — set it to "interrupted, please
    # check"; it is never repeated. Here, not in prepare_process(): a worker
    # restart must not touch a run the API process still holds. Holds only
    # with ONE API process (backend/Dockerfile: `--workers 1`; a test pins it).
    try:
        from app.database import async_session_maker
        from app.services import request_kinds

        async with async_session_maker() as _s:
            await request_kinds.interrupt_unfinished(_s)
    except Exception as e:  # noqa: BLE001 — never block the boot
        logger.warning("request restart rule failed: %s", e)
    # Portability fail-loud for the MC home mount (absent, not writable, wrong
    # owner): prepare_process() above runs app.services.mc_home_preflight —
    # one clear log line + a /health detail, never a crash.
    # ENABLE_BACKGROUND_SERVICES (architecture E, part 1): default True, so
    # today's behaviour does not change as long as no worker container exists
    # (part 2). See backend/app/worker.py + the inventory table in the PR.
    if settings.enable_background_services:
        await start_background_services(app)
    else:
        logger.info(
            "ENABLE_BACKGROUND_SERVICES=false — background services stay off in this process"
        )
    # ── Vault Memory (M.1/M.2/M.3) ────────────────────────────────────────
    # Fully delegated to app.background.start_vault_services() — the same
    # wiring as in the worker process, NO second copy of the inventory.
    # Return contract: dict of the runtime objects (vault_index/activity/git/
    # embeddings/watcher/compactor/lint_task) — attached to app.state here,
    # the vault read routes read them from there.
    _vault_runtime = await start_vault_services(app)
    # Self-update history (ADR-094): compare with the journal on the machine
    # once at start — records how an update ended across the restart it
    # caused. Off with the feature switch / on a managed install.
    try:
        from app.services.mc_update_runner import reconcile_on_boot

        _create_background_task(reconcile_on_boot(), name="mc_update_reconcile")
    except Exception as e:
        logger.warning("update history reconcile failed to schedule: %s", e)
    for _key, _obj in _vault_runtime.items():
        setattr(app.state, _key, _obj)
    # ── Vault Decay Cron (Phase 3 Intelligence) ───────────────────────
    # Weekly asyncio loop: soft-decay unread notes (90d->confidence drop,
    # 180d+low->archive). Grace period: no decay fires for 90 days after
    # migration 0126 (earliest Aug 2026). Configurable via settings.
    # NOT part of the ENABLE_BACKGROUND_SERVICES inventory (see vault_lint
    # above) — keeps running unconditionally.
    _vault_decay_task = None
    try:
        _vault_decay_task = _create_background_task(
            _vault_decay_loop(),
            name="vault_decay_loop",
        )
        logger.info("Vault decay cron scheduled (weekly)")
    except Exception as e:
        logger.error("Vault decay loop failed to schedule: %s", e, exc_info=True)

    # ── Jarvis Morning Briefing (ADR-062) ─────────────────────────────
    # Daily LLM-generated briefing as a vault note. Feature-gated: the loop
    # returns immediately unless JARVIS_BRIEFING_ENABLED is set; the OpenAI key
    # (vault first, env fallback) is checked per run in run_briefing_once.
    # NOT part of the ENABLE_BACKGROUND_SERVICES inventory — runs unconditionally.
    app.state.jarvis_briefing_task = None
    try:
        from app.services.jarvis_briefing import jarvis_briefing_loop
        app.state.jarvis_briefing_task = _create_background_task(
            jarvis_briefing_loop(),
            name="jarvis_briefing_loop",
        )
    except Exception as e:
        logger.error("Jarvis briefing loop failed to schedule: %s", e, exc_info=True)

    # ── Telegram topic purge (P3.1) ───────────────────────────────────
    # Daily asyncio loop: deletes Telegram topics that have been done for 30
    # days (task threads with closed_at, finished projects).
    # Feature-gated via TELEGRAM_TEAM_CHAT_ENABLED — otherwise the tick
    # returns right away. The general topic is never touched.
    # NOT part of the ENABLE_BACKGROUND_SERVICES inventory — runs unconditionally.
    app.state.telegram_topic_purge_task = None
    try:
        app.state.telegram_topic_purge_task = _create_background_task(
            _telegram_topic_purge_loop(),
            name="telegram_topic_purge_loop",
        )
    except Exception as e:
        logger.error("Telegram topic purge loop failed to schedule: %s", e, exc_info=True)

    # ── The operator's words (ADR-117 §5.1) ───────────────────────────
    # Since when MC keeps what is sent. This process is the one that sends.
    try:
        from app.services.chat_core import words as _words
        await _words.mark_start()
    except Exception as e:
        logger.error("chat core: not marked since when the words are kept: %s", e, exc_info=True)
        app.state.chat_words_task = _create_background_task(_words.mark_start_surely(), name="chat_words_start")
    try:
        from app.services.chat_core import home as _chat_home
        await _chat_home.say_paused()
    except Exception as e:
        logger.error("chat core: not known whether chats are paused: %s", e, exc_info=True)

    # ── Vertical background loops (ADR-044) ───────────────────────────
    # Loops a vertical registered in hooks.background_loops (e.g. the bench
    # orphan sweep). API process only, unconditional: the worker does not
    # load verticals, and the verticals' own state machines run here.
    from app.verticals import hooks as _vertical_hooks
    app.state.vertical_loop_tasks = _vertical_hooks.start_background_loops()
    # ── Claude chat idle sweep (chats slice S3) ───────────────────────
    # Closes further-chat windows without a turn for 15 min — from the
    # start, not only after the first chat send. API process only (the
    # runner's turn registry lives here). Off with CHAT_RECORD_ENABLED.
    app.state.claude_chat_sweep_task = None
    try:
        from app.services import claude_chat_runner as _claude_chat_runner
        app.state.claude_chat_sweep_task = _claude_chat_runner.ensure_idle_sweeper()
    except Exception as e:
        logger.error("Claude chat idle sweep failed to schedule: %s", e, exc_info=True)
    # ── Sealed places: outside check + seal exit code → error card ─────
    # (ADR-110 PR 5). One query and one `docker ps` per minute.
    # MC_SEALED_WATCH=0 turns the loop off (tests) — logged as a warning.
    app.state.sealed_watch_task = None
    if os.environ.get("MC_SEALED_WATCH", "1") != "0":
        from app.services import sealed_places as _sealed_places
        app.state.sealed_watch_task = asyncio.create_task(_sealed_places.watch_loop())
        # The place's chat into MC's chat record (ADR-110 7a): a checked
        # copy of its session files, through docker exec like its chat.
        from app.services import sealed_chat_mirror as _sealed_chat_mirror
        app.state.sealed_chat_mirror_task = asyncio.create_task(_sealed_chat_mirror.mirror_loop())
    else:
        logger.warning(
            "MC_SEALED_WATCH=0: the sealed-place health cycle is OFF — no outside check, "
            "no seal-failure card, no stop of an unexpected sealed container"
        )
    yield
    for _sealed_task in (getattr(app.state, "sealed_watch_task", None),
                         getattr(app.state, "sealed_chat_mirror_task", None)):
        if _sealed_task is not None and not _sealed_task.done():
            _sealed_task.cancel()
            try:
                await _sealed_task
            except (asyncio.CancelledError, Exception):
                pass
    # Further-chat live follows (chat_record_follow): API process only, fed
    # by the send route and the chat's history poll. End them before the
    # loop closes instead of leaving pending tasks behind.
    try:
        from app.services import chat_record_follow as _chat_record_follow
        await _chat_record_follow.FOLLOWER.stop()
    except Exception as e:
        logger.warning("chat record follows stop failed (non-fatal): %s", e)
    _claude_chat_sweep = getattr(app.state, "claude_chat_sweep_task", None)
    if _claude_chat_sweep is not None and not _claude_chat_sweep.done():
        _claude_chat_sweep.cancel()
        try:
            await _claude_chat_sweep
        except (asyncio.CancelledError, Exception):
            pass
    await _vertical_hooks.stop_background_loops(
        getattr(app.state, "vertical_loop_tasks", None) or []
    )
    # Shutdown — stop Telegram + Intelligence + Task Runner + Watchdog.
    # Phase 29 (ADR-039): Gateway RPC lifecycle removed (no socket to drain).
    # B6 (Rex-Review PR #500): jarvis_briefing_task cancel restored — it was
    # the FIRST shutdown step on main and got lost in the lifespan split.
    # Same guard shape as the vault-decay/topic-purge cancels below.
    _jarvis_briefing_task = getattr(app.state, "jarvis_briefing_task", None)
    if _jarvis_briefing_task is not None and not _jarvis_briefing_task.done():
        _jarvis_briefing_task.cancel()
        try:
            await _jarvis_briefing_task
        except asyncio.CancelledError:
            pass
        except Exception:
            pass
    # Vault memory shutdown — delegated to app.background.stop_vault_services
    # (same order as in the worker: lint cron -> compactor -> watcher
    # -> index close). `_vault_runtime` is cached above so the shutdown
    # does not depend on app.state hygiene.
    try:
        await stop_vault_services(_vault_runtime)
    except Exception as e:
        logger.warning("Vault services stop failed (non-fatal): %s", e)
    if _vault_decay_task and not _vault_decay_task.done():
        _vault_decay_task.cancel()
        try:
            await _vault_decay_task
        except (asyncio.CancelledError, Exception):
            pass
    _topic_purge_task = getattr(app.state, "telegram_topic_purge_task", None)
    if _topic_purge_task is not None and not _topic_purge_task.done():
        _topic_purge_task.cancel()
        try:
            await _topic_purge_task
        except (asyncio.CancelledError, Exception):
            pass
    if settings.enable_background_services:
        await stop_background_services(app)
    # Memory subsystem cleanup (Phase 3)
    try:
        from app.services.embedding_service import embedding_service
        await embedding_service.close()
    except Exception:
        pass
    try:
        from app.services.qdrant_service import qdrant_service
        await qdrant_service.close()
    except Exception:
        pass
    await close_redis()
    await engine.dispose()


def _verify_jinja_templates() -> None:
    """Parse check of all Jinja2 templates at backend startup.

    Catches syntax errors EARLY (startup instead of on the first render
    call). Rendering doesn't test all paths — only whether the templates
    can be parsed at all. We catch semantic issues (missing variables
    etc.) at render time.

    Non-fatal: only warns, doesn't block startup. A broken template is
    better than no backend.
    """
    try:
        from jinja2 import TemplateSyntaxError
        from app.services.template_renderer import TEMPLATES_DIR, _get_env

        if not TEMPLATES_DIR.exists():
            logger.warning("Template-Verify: %s not found — skip", TEMPLATES_DIR)
            return

        env = _get_env()
        j2_files = sorted(TEMPLATES_DIR.glob("*.j2"))
        broken: list[tuple[str, str]] = []

        for path in j2_files:
            try:
                env.parse(path.read_text(encoding="utf-8"))
            except TemplateSyntaxError as e:
                broken.append((path.name, f"line {e.lineno}: {e.message}"))
            except Exception as e:
                broken.append((path.name, f"{type(e).__name__}: {e}"))

        if broken:
            logger.warning(
                "Template-Verify: %d/%d templates have syntax errors:",
                len(broken),
                len(j2_files),
            )
            for name, msg in broken:
                logger.warning("  ❌ %s — %s", name, msg)
        else:
            logger.info("Template-Verify: %d Templates OK", len(j2_files))
    except Exception as e:
        logger.warning("Template-Verify failed (non-critical): %s", e)



# Phase 29 (ADR-039): _openclaw_startup, _deferred_gateway_sync, and
# _startup_recovery_sweep removed. Stale-task recovery is now owned solely by
# task_runner._check_dispatch_ack (Phase 26 hardening), which runs every 60s
# against the local DB — no Gateway dependency needed.



app = FastAPI(
    title="Mission Control v2",
    version=settings.app_version,
    description="AI Agent Command Center API",
    lifespan=lifespan,
)

# CORS origins — localhost defaults + configured external host (ADR-035).
# Tailscale/LAN IPs are NO LONGER hardcoded: set PUBLIC_HOST=<ip-or-host> and/or
# EXTRA_CORS_ORIGINS=<comma,list> in .env so other deployers aren't bound to
# the operator's machine. (Operator: set PUBLIC_HOST to your Tailscale IP to keep phone access.)
_cors_origins = [
    "http://localhost", "http://localhost:80", "http://localhost:3000",
    "http://localhost:3001", "http://localhost:3002",  # preview ports
    "http://frontend:3000", "https://mc.local",
]
if settings.public_host:
    _h = settings.public_host
    _cors_origins += [f"http://{_h}", f"http://{_h}:80", f"https://{_h}"]
_cors_origins += [o.strip() for o in settings.extra_cors_origins.split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_cors_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Rate Limiting (slowapi) ─────────────────────────────────────────────────
# PR #404 Rex review (MEDIUM): Limiter + default_limits + the exception
# handler were wired up, but without SlowAPIMiddleware (or a single
# @limiter.limit decorator — repo-wide grep found zero) default_limits was
# never enforced. It read as "there is global rate limiting" while there was
# none. SlowAPIMiddleware makes default_limits apply to every HTTP route.
# PathExemptSlowAPIMiddleware is that middleware minus the routes that must
# never be counted (Agent-Container, /api/v1/internal, /health, SSE) —
# Begruendung in app/rate_limit.py (PR #404 Review, MITTEL-1).
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address

from app.rate_limit import PathExemptSlowAPIMiddleware

limiter = Limiter(
    key_func=get_remote_address,
    # 600/minute, not 120: the key is the client IP, and the operator's browser
    # is ONE IP for the entire UI (TanStack polling over many endpoints + SSE
    # reconnects). At 120 a 429 in the UI looks like a backend outage.
    # Machine traffic, /health and SSE no longer count at all — see
    # app/rate_limit.py (PR #404 Review, MITTEL-1).
    default_limits=["600/minute"],
    # Every test-client request shares one fake client address (slowapi's
    # get_remote_address falls back to "127.0.0.1" when request.client is
    # unset, which is how httpx's ASGITransport calls look) — a live
    # 120/minute budget shared across the ENTIRE test session would make
    # unrelated tests fail with spurious 429s once ~120 requests had run.
    # test_rate_limiting_middleware.py exercises the real enforcement path
    # by swapping in its own low-limit Limiter, independent of this flag.
    enabled=settings.environment != "test",
)
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

# 422 without the client's input: FastAPI's default echoes the rejected value
# (a too-short password, a whole credentials body) — app/validation_errors.py.
from app.validation_errors import install_validation_error_handlers

install_validation_error_handlers(app)


# ADR-110 §4: a write that breaks a sealed-place rule (model listeners in
# models/agent.py and models/sealed_guards.py) is the caller's error, not a 500.
from app.models.agent import SealedPlaceError as _SealedPlaceError


@app.exception_handler(_SealedPlaceError)
async def _sealed_place_error_handler(request: Request, exc: _SealedPlaceError):
    return JSONResponse(status_code=422, content={"detail": str(exc)})

app.add_middleware(PathExemptSlowAPIMiddleware)

# Register all routers
app.include_router(auth.router)
app.include_router(system.router)
app.include_router(system_update.router)  # /api/v1/system/update/* — self-update (ADR-094), behind MC_SELF_UPDATE_ENABLED
app.include_router(boards.router)
app.include_router(tasks.router)
app.include_router(run_record.router)  # /api/v1/tasks/{id}/run-record — run record (run 5, no board in the path)
app.include_router(heads.router)  # /api/v1/heads — Head launcher (docs/specs/head-launcher.md), behind heads_enabled
app.include_router(night_shift.router)  # /api/v1/night-shift — run marked tasks as heads tonight (ROADMAP E2), behind heads_enabled
app.include_router(files.router)  # /api/v1/files — global Files browser (portable, sandboxed)
app.include_router(deliverable_view.router)  # /api/v1/deliverable-view — multi-file HTML deliverables in a sandboxed frame
app.include_router(agents.router)
app.include_router(agent_templates.router)
app.include_router(agent_chats.router)  # ADR-110 §5 PR 2 — agent read routes for chats (chats:read)
app.include_router(agent_scoped.router)
app.include_router(agent_comms.router)  # ADR-100 — talking across harnesses
app.include_router(comms.router)  # ADR-100 — guest cards (admin)
app.include_router(agent_comments.router)  # REF-02 step 3 — extracted from agent_scoped (Plan 04-08 finalizes)
app.include_router(agent_task_status.router)  # REF-02 step 4 — extracted from agent_scoped (Plan 04-08 finalizes)
app.include_router(agent_thread_attachments.router)  # /api/v1/agent/threads/{id}/attachment — agent attachments (group chat, 07.09.2026)
app.include_router(install_requests.router)
app.include_router(x_posts.router)
app.include_router(approvals.router)
app.include_router(mcp_servers.router)
app.include_router(projects.router)
app.include_router(project_git.router)
app.include_router(memory.router)
app.include_router(activity.router)
app.include_router(internal.router)  # /api/v1/internal/bootstrap — agent containers fetch tokens from Vault
app.include_router(model_prices.router)
app.include_router(models.router)
app.include_router(runtimes.router)
app.include_router(local_registry.router)  # /api/v1/local-registry — curated local model/recipe registry
app.include_router(hosts.router)  # /api/v1/hosts — host registry CRUD + metrics (ADR-048)
app.include_router(host_recipes.router)  # /api/v1/hosts/{id}/recipes — Rezept-Umschalter (Vertrag 02.09.2026)
app.include_router(nodes.router)  # /api/v1/nodes — mc-node-agent pairing + push telemetry (Fleet & Rezepte v2, Phase 1)
app.include_router(repos.router)  # /api/v1/repos — repo registry + per-repo rules (ADR-050)
app.include_router(loops.router)  # /api/v1/loops — ergebnisgesteuerte Task-Schleifen (ADR-051)
app.include_router(groups.router)  # /api/v1/groups — Multi-Agent-Gruppenchat (V1)
app.include_router(references.router)  # /api/v1/references — reference uploads for tasks/projects (ADR-054)
app.include_router(prompt_templates.router)  # /api/v1/prompt-templates — Prompt Library (Benchmark Studio core, PR 2)
app.include_router(runtime_schedules.router)
app.include_router(tags.router)
app.include_router(secrets.router)
app.include_router(slack.router)  # /api/v1/slack — Slack channel setup + connection test
app.include_router(channels.router)  # /api/v1/channels — channel settings page + Telegram connection test
app.include_router(ai_providers.router)  # /api/v1/ai-providers — provider routing for MC's own AI functions
app.include_router(config_checks.router)  # /api/v1/config-checks — check registry: status + run now (Welle 2)
app.include_router(claude_account.router)  # /api/v1/claude-account — Claude account card: status, reconnect, stale agents
app.include_router(credentials.router)
app.include_router(skills.router)
app.include_router(clawhub.router)
# planner.router removed 2026-04-11 (Phase 6) — Boss now plans itself via
# openclaude subagents, delegation guards are gone, the router file was deleted.
app.include_router(skill_lab.router)
app.include_router(settings_router.router)
app.include_router(deploy.router)
app.include_router(cli_plugins.router)
app.include_router(capabilities_router.router)  # /api/v1/capabilities — skills, CLI plugins, MCP servers in one shape
app.include_router(cli_tools.router)  # /api/v1/cli-tools — CLI update cockpit (Task 7)
app.include_router(browser_live.router)
app.include_router(browser_sessions.router)  # /api/v1/browser-sessions — one browser area per agent session / head run (ADR-088)
app.include_router(cli_terminal.router)
app.include_router(agent_chat.router)  # /api/v1/agents/{id}/chat/history|stream — Sessions Chat View (Task A4)
app.include_router(chat_dictation.router)  # /api/v1/chat/dictation — composer microphone (ADR-120)
app.include_router(chat_speech.router)  # /api/v1/chat/speech — read an answer aloud (ADR-120)
app.include_router(chat_files.router)  # /api/v1/agents/{id}/chat/files — composer @ file mention
app.include_router(consensus.router)
app.include_router(schedule.router)
app.include_router(voice.router)
app.include_router(voice_live.router)
app.include_router(usage.router)  # /api/v1/usage/page|pages — E0 page-usage beacon
app.include_router(chat_new_router_module.router)  # /api/v1/chat-record/new-chat/{agent}/… — what a chat that is not made yet can ask
app.include_router(chat_commands_router_module.router)  # /api/v1/chat-record/chats/{id}/… — commands by chat (ADR-117 §8)
app.include_router(chat_computer_router_module.router)  # …/computer/{off,github,files} — Files and Computer menu (ADR-121)
app.include_router(chat_record_router_module.router)  # /api/v1/chat-record — MC's own chat record (ADR-103), flag CHAT_RECORD_ENABLED
app.include_router(knowledge_root_router_module.router)  # /api/v1/knowledge-root — knowledge in one place (ADR-104), flag KNOWLEDGE_ROOT_ENABLED
app.include_router(extensions_router_module.router)  # /api/v1/extensions — share skills/personas as .mcext (import = pending approvals only)
app.include_router(search_router_module.router)  # /api/v1/search — web search proxy to SEARCH_URL (SearXNG)

# ── Verticals (optional, strippable feature bundles — ADR-044) ──────────────
# Discovery loads every subpackage of app/verticals/ with register(app).
# A missing vertical directory: app boots unchanged without those routes.
from app.verticals import register_all as _register_verticals
_loaded_verticals = _register_verticals(app)

# Vault Memory (M.1 Read Foundation) — both routers already bake their
# /api/v1/... prefix into APIRouter(prefix=...). Do NOT add another prefix
# or routes will register as /api/v1/api/v1/vault/...
app.include_router(vault_router_module.router)
app.include_router(vault_router_module.agent_router)
