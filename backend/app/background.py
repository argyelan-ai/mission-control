"""Background services — the shared boot/start/shutdown path, extracted from app.main.

Architecture E, part 2 (separate ``mc-worker`` container): this module carries
EVERYTHING the worker process needs WITHOUT importing ``app.main`` —
neither at module level nor in the boot path of ``prepare_process()``. The
complete FastAPI body (``app = FastAPI(...)`` + 61 ``include_router()``
+ CORS/rate-limit middleware + verticals discovery) stays exclusively in
the API process — an import error in any router no longer takes the
worker down. (Rex review PR #500, B1: the previous version imported the
seed helpers from ``app.main`` and so pulled the whole body into the
worker after all; they now live in ``app.seeds``.)

Contents (all symmetric moves from ``app.main``):
- ``prepare_process()``          — boot secret guard + DB seeds + channel/AI provider overrides
- ``start_background_services()``/``stop_background_services()`` — the 17 ENABLE_BACKGROUND_SERVICES-gated
  singleton services (+ gh visibility monitor task)
- ``start_vault_services()``     — vault wiring (index/activity/git/embeddings/watcher/compactor
  + lint cron), previously inline in ``app.main.lifespan``. Returns a dict of the
  runtime objects so the caller can attach them to ``app.state``.
  Watcher/compactor/lint cron run behind ``ENABLE_BACKGROUND_SERVICES``
  (B3: the lint cron used to be unconditional — double start in both
  processes); index/activity/git/embeddings always (read path).

Request-bound things (HTTP routers, terminal/browser WebSockets) are deliberately
NOT here — they always stay in the API process.
"""

import asyncio
import logging
import time
from typing import Any

from app.config import settings
from app.database import engine
from app.utils import create_tracked_task as _create_background_task

# Structured logging (structlog) — JSON in production, human-readable in dev.
# Mirrored from app.main: the worker process imports THIS module (never
# app.main), so it must configure logging itself before the first log line.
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

# Standalone logging for the worker process (Rex review PR #500, blocker B5):
# basicConfig + redaction must not depend on the app.main import. Before
# B1 both came along as a side effect of the app.main import in
# prepare_process(); without these lines the worker would have silently
# fallen into unredacted logging after the B1 fix (no root handler ->
# lastResort only from WARNING; no redaction filter -> httpx leaks Telegram
# tokens, the live finding of 26.07.2026). install_log_redaction() is
# idempotent according to its own docstring — the double call from
# app.main does no harm.
logging.basicConfig(level=logging.INFO, format="%(levelname)s:%(name)s: %(message)s")

from app.log_redaction import install_log_redaction
install_log_redaction()

logger = logging.getLogger("mc.startup")


async def _timed_stop(name: str, coro) -> None:
    """Shared shutdown-step timer for stop_background_services() and
    stop_vault_services() (W4, 11.09.2026 — card 70d6b417, Rex review PR
    #509 DoD: "the guilty shutdown step named in the log"). Before, this
    function only lived locally in stop_background_services() (incident
    deploy #504) — stop_vault_services() had NO timing AT ALL, although
    exactly there (VaultCompactor/watcher/index) sat the 30 s shutdown hang
    measured in the PR text. Without this line "which of the ~21
    sequential .stop() steps eats the time" could only be guessed, never
    proven.
    """
    started = time.monotonic()
    try:
        await coro
    finally:
        elapsed = time.monotonic() - started
        log = logger.warning if elapsed > 1.0 else logger.info
        log("Shutdown: %s stopped in %.2fs", name, elapsed)

# Service singletons — extracted from app.main so start/stop live next to
# their wiring. app.main re-imports the same singletons (module identity is
# shared: both modules import from app.services.*, never from each other).
from app.services.embedding_retry import embedding_retry
from app.services.cli_update_check import cli_update_checker
from app.services.model_catalog_check import model_catalog_checker
from app.services.local_registry import local_registry_checker
from app.services.intelligence import intelligence
from app.services.daily_metrics_digest import daily_metrics_digest
from app.services.file_indexer import file_indexer
from app.services.obsidian_export import obsidian_export
from app.services.scheduler import scheduler
from app.services.runtime_schedule_service import runtime_schedule_service
from app.services import runtime_membership
from app.services.runtime_watcher import runtime_watcher
from app.services.runtime_pulse import runtime_pulse
from app.services.heads.sync import heads_sync
from app.services.checklist_todo_sync import chat_todo_sync
from app.services.chat_reset_audit import chat_reset_audit
from app.services.places import places_loop
from app.services.chat_core.ingest import journal_ingester
from app.services.chat_record_import import chat_record_sync
from app.services.knowledge_import import knowledge_sync
from app.services.browser_sessions import browser_session_lifecycle
from app.services.heads.night_shift import night_shift
from app.services.task_runner import task_runner
from app.services.group_runner import group_runner
from app.services.loop_runner import loop_runner
from app.services.slack_socket import slack_socket
from app.services.telegram_bot import telegram_bot
from app.services.watchdog import watchdog
# Vault Memory (M.1 Read Foundation + M.2 Write Path) — services.
from app.services.vault_activity import VaultActivity
from app.services.vault_compactor import VaultCompactor
from app.services.vault_embeddings import VaultEmbeddings
from app.services.vault_git import VaultGit
from app.services.vault_index import VaultIndex
from app.services.vault_watcher import VaultWatcher
from app.services import vault_lint as vault_lint_module  # M.3 T4: 24h cron
from app.services import vault_decay as vault_decay_module


async def start_background_services(app: Any) -> None:
    """Start the ENABLE_BACKGROUND_SERVICES-gated singleton services.

    Architecture E, part 1 (preparing the worker container — see
    backend/app/worker.py): extracted so the API lifespan and the
    standalone worker entry point share exactly the same start path.
    Request-bound things (HTTP routers, terminal/browser WebSockets)
    are deliberately NOT included — they always stay in the API.

    vault_watcher/vault_compactor are NOT in here — they hang off the
    vault wiring in lifespan() (they need vault_index/_activity/_git/
    _embeddings from the same scope) and are gated separately there.
    See the inventory table in the PR text (disputed case).
    """
    await scheduler.start()
    # Fix "tote Dispatch-Warteschlange": on boot, drop queue entries whose
    # task is done/aborted/failed or deleted (the 11 legacy boss-queue
    # entries were the motivating case). Idempotent, runs before watchdog
    # + task_runner so the first drain tick sees a clean queue.
    try:
        from app.services.task_queue import purge_finished_queue_entries
        _purged = await purge_finished_queue_entries()
        if _purged:
            logging.getLogger("mc.startup").info(
                "Startup queue purge: removed %d stale dispatch-queue entries", _purged,
            )
    except Exception as e:
        logging.getLogger("mc.startup").warning(
            "Startup queue purge failed (non-fatal): %s", e,
        )
    await watchdog.start()
    await task_runner.start()
    await loop_runner.start()  # Loops L1 (ADR-051) — Runden-Meta-Controller
    await group_runner.start()  # Gruppenchat (ADR-075) — Runden-Engine
    await intelligence.start()
    await daily_metrics_digest.start()
    await file_indexer.start()
    # Phase 5 MSY-04: drain mc:embeddings:retry on a 60s tick when the
    # embedding service returns. Singleton mirror of intelligence; tests
    # set embedding_retry_interval=99999 in conftest so the loop never
    # auto-fires (Pitfall 4).
    await embedding_retry.start()
    # Phase 7 OBS-02: vault-export singleton — periodic (default 300s)
    # walk over board_memory + Markdown render into ${HOME_HOST}/.mc/vault/.
    # Tests set obsidian_export_interval=99999 in conftest so the loop
    # never auto-fires (Pitfall 4 mirror).
    # M.2: Disabled by default — Vault is now Source of Truth.
    # Re-enable via OBSIDIAN_EXPORT_ENABLED=true for rollback.
    if settings.obsidian_export_enabled:
        await obsidian_export.start()
        app.state.obsidian_export_started = True
        logger.info("Phase 7 (obsidian_export) enabled — running in parallel with Vault")
    else:
        app.state.obsidian_export_started = False
        logger.info("Phase 7 (obsidian_export) DISABLED — Vault is now Source of Truth (M.2)")
    await runtime_schedule_service.start()
    # ADR-096 §2: repair runtime members from known data BEFORE the watcher
    # starts — its duo autostart reads runtime_hosts, and the first cycle must
    # never see half-repaired rows. Awaited, never raises.
    await runtime_membership.startup_audit()
    await runtime_watcher.start()  # Runtime & Model Management v1 (ADR-054)
    await runtime_pulse.start()  # Runtimes-Buehne v2 PR 1 — tok/s heat strip poller
    # Head launcher: mirror head states onto task cards (idles while
    # heads_enabled is off; only reads files + writes task status).
    await heads_sync.start()
    # Todo -> checklist: the model's todo snapshot (TodoWrite / ACP plan)
    # mirrors into the checklist of the task its agent works on.
    await chat_todo_sync.start()
    # Chat resets -> activity feed: completes the event of every /new and
    # /clear MC sent, and records the resets nobody in MC asked for (a
    # daemon restart that could not resume, new_session from outside MC).
    await chat_reset_audit.start()
    await places_loop.start()  # ADR-121: a place per chat — reconcile + quiet clock
    # MC's own chat record (ADR-103): sweeps every agent's session files into
    # the record — the live sink only writes while a chat is open. Idles
    # while CHAT_RECORD_ENABLED is off.
    await chat_record_sync.start()
    # The chat core's ingester (ADR-117 §6): follows the chat journals. Does
    # not start while CHAT_CORE_MODE is off.
    await journal_ingester.start()
    # Knowledge in one place (ADR-104): project folders + index over the
    # knowledge root, the vault and the skills folder. Idles while
    # KNOWLEDGE_ROOT_ENABLED is off.
    await knowledge_sync.start()
    await browser_session_lifecycle.start()  # ADR-088 — browser-session lifecycle
    # Night shift (ROADMAP E2): starts heads marked "run tonight" inside the
    # operator's time window, one after another, and sends one morning
    # report. Idles while heads_enabled is off or nothing is marked.
    await night_shift.start()
    await cli_update_checker.start()  # CLI Tool Updates — periodic version check
    # Provider Model Catalog — hourly probe + "model.new_available" notification
    # so a newly shipped provider model no longer waits for someone to open the
    # /runtimes page.
    await model_catalog_checker.start()
    # Local Model Registry — refresh the curated local-model catalogue from the
    # configured registries. Inert unless settings.local_registry_sources is set.
    await local_registry_checker.start()
    await telegram_bot.start()
    # Slack inbound (ADR-072). MC has no public URL, so Slack cannot call us —
    # this opens the Socket Mode websocket outbound. Silently inert unless the
    # Slack channel is switched on; one Redis lock keeps multi-worker setups
    # from reading every message twice.
    await slack_socket.start()
    # Defense-in-depth: agents that call `gh repo create` without --private
    # get auto-privatized every 5 min. Fail-safe for SOUL rule violations.
    import asyncio as _asyncio
    from app.services.github_visibility_monitor import run_forever as _gh_monitor
    app.state.gh_monitor_task = _asyncio.create_task(_gh_monitor(), name="github_visibility_monitor")
    # PR merge monitor: review/user_test cards whose PR got merged on GitHub
    # move to done (actor = system) — no more stale merged cards in review.
    # Inert while no GitHub token is configured (ADR-055).
    from app.services.pr_merge_monitor import run_forever as _pr_merge_monitor
    app.state.pr_merge_monitor_task = _asyncio.create_task(
        _pr_merge_monitor(), name="pr_merge_monitor"
    )


async def stop_background_services(app: Any) -> None:
    """Mirror shutdown for start_background_services().

    Safe to call even when the services were never started — every
    .stop() implementation in this codebase no-ops on a None/absent task
    (verified across all 17 services below during the ADR-E audit).

    Every step is timed and logged via the module-level ``_timed_stop()``
    (W4, 11.09.2026 — incident: Deploy #504, the old worker's
    SchedulerService.stop() never ran because the process was SIGKILLed
    before this sequential chain reached it; the scheduler's Redis lock
    then only healed via its 120s TTL). Without per-service timing there
    was no way to tell WHICH of the 17 services ate the shutdown grace
    period — this logs each one so the next incident has that answer
    immediately instead of requiring a repro.
    """
    import asyncio as _asyncio

    _gh_monitor_task = getattr(app.state, "gh_monitor_task", None)
    if _gh_monitor_task is not None:
        async def _cancel_gh_monitor() -> None:
            _gh_monitor_task.cancel()
            try:
                await _gh_monitor_task
            except (_asyncio.CancelledError, Exception):
                pass
        await _timed_stop("github_visibility_monitor", _cancel_gh_monitor())
    _pr_merge_monitor_task = getattr(app.state, "pr_merge_monitor_task", None)
    if _pr_merge_monitor_task is not None:
        async def _cancel_pr_merge_monitor() -> None:
            _pr_merge_monitor_task.cancel()
            try:
                await _pr_merge_monitor_task
            except (_asyncio.CancelledError, Exception):
                pass
        await _timed_stop("pr_merge_monitor", _cancel_pr_merge_monitor())
    await _timed_stop("slack_socket", slack_socket.stop())
    await _timed_stop("telegram_bot", telegram_bot.stop())
    await _timed_stop("intelligence", intelligence.stop())
    await _timed_stop("daily_metrics_digest", daily_metrics_digest.stop())
    await _timed_stop("file_indexer", file_indexer.stop())
    await _timed_stop("embedding_retry", embedding_retry.stop())
    if getattr(app.state, "obsidian_export_started", False):
        await _timed_stop("obsidian_export", obsidian_export.stop())
    await _timed_stop("runtime_watcher", runtime_watcher.stop())
    await _timed_stop("runtime_pulse", runtime_pulse.stop())
    await _timed_stop("night_shift", night_shift.stop())
    await _timed_stop("heads_sync", heads_sync.stop())
    await _timed_stop("chat_todo_sync", chat_todo_sync.stop())
    await _timed_stop("chat_reset_audit", chat_reset_audit.stop())
    await _timed_stop("places_loop", places_loop.stop())
    await _timed_stop("journal_ingester", journal_ingester.stop())
    await _timed_stop("chat_record_sync", chat_record_sync.stop())
    await _timed_stop("knowledge_sync", knowledge_sync.stop())
    await _timed_stop("browser_session_lifecycle", browser_session_lifecycle.stop())
    await _timed_stop("cli_update_checker", cli_update_checker.stop())
    await _timed_stop("model_catalog_checker", model_catalog_checker.stop())
    await _timed_stop("local_registry_checker", local_registry_checker.stop())
    await _timed_stop("runtime_schedule_service", runtime_schedule_service.stop())
    await _timed_stop("group_runner", group_runner.stop())
    await _timed_stop("loop_runner", loop_runner.stop())
    await _timed_stop("task_runner", task_runner.stop())
    await _timed_stop("watchdog", watchdog.stop())
    await _timed_stop("scheduler", scheduler.stop())


async def prepare_process() -> None:
    """Shared boot preparation for the API process and the worker process.

    Architecture E, part 1 (see backend/app/worker.py): must run BEFORE
    ``start_background_services()``, in EVERY process that calls it — not
    just once on the API side (Rex review PR #479, blocker B2).

    - ``validate_boot_secrets()`` is a fail-fast check per process:
      a worker with an empty ``SECRETS_ENCRYPTION_KEY``/placeholder JWT
      should crash at boot, not only at the first secrets access at runtime.
    - ``apply_channel_overrides()``/``apply_ai_provider_overrides()`` patch
      the SETTINGS SINGLETON OF THE CALLING PROCESS from the DB/secrets store.
      API and worker are separate Python processes, each with its own
      ``settings`` instance — ``telegram_bot.start()`` (runs in the worker)
      reads ``settings.telegram_team_chat_enabled`` from EXACTLY this
      instance. Just because the API has patched its own copy, the
      worker's is not patched yet.
    - The seed steps are idempotent and also run here so the worker does
      not depend on the boot order relative to the API container
      (``_seed_scheduled_jobs`` feeds exactly the scheduler that
      ``start_background_services()`` starts right after).

    Order identical to the previous lifespan() order (no additional
    behaviour change from this extraction).
    """
    from app.config import validate_boot_secrets

    # Fail fast on placeholder secrets (default JWT key = forgeable admin
    # tokens) BEFORE anything else touches the DB or starts services.
    validate_boot_secrets()
    # ~/.mc boot step (create the core directories, verify they are writable,
    # say in one log line + /health what to do if not). Never fatal. Runs in
    # BOTH processes: the worker writes into ~/.mc as much as the API does.
    # Directory creation lives here and not in a migration — migrations run
    # before anything could report a permission problem readably.
    try:
        from app.services.mc_home_preflight import ensure_mc_home

        ensure_mc_home()
    except Exception as e:  # pragma: no cover — the check itself must never block boot
        logger.warning("MC home check failed (non-fatal): %s", e)
    # Seed helpers + slot runtime reconciliation live in app.seeds (Rex review
    # PR #500, blocker B1: before, they were imported from app.main, which
    # pulled the complete FastAPI body with all routers into the worker).
    # They seed via app.database.engine and app.models — neither imports
    # app.main. app.seeds is deliberately kept free of main.
    from app.seeds import (
        _seed_templates,
        _seed_scheduled_jobs,
        _seed_runtimes,
        _seed_local_recipes,
        _seed_hosts,
        _ensure_slot_runtimes,
        _seed_github_token,
    )
    await _seed_templates()
    await _seed_scheduled_jobs()
    await _seed_runtimes()
    await _seed_local_recipes()
    await _seed_hosts()
    # AFTER _seed_hosts: the slot rows are derived from the boxes.
    await _ensure_slot_runtimes()
    await _seed_github_token()
    # PR 2-5 (Welle 2, Z3): probe once whether SECRETS_ENCRYPTION_KEY can
    # actually decrypt an existing secret. A wrong key after moving the DB
    # to a new host used to fail silently (safe_decrypt -> None everywhere);
    # now /health turns "degraded" with a readable message instead. Never
    # fatal — a probe failure must not block boot, it only marks /health.
    try:
        from app.database import async_session_maker
        from app.services.secrets_probe import probe_secrets_decryptable

        async with async_session_maker() as _secrets_probe_session:
            await probe_secrets_decryptable(_secrets_probe_session)
    except Exception as e:
        logger.warning("secrets decrypt probe failed to run (non-fatal): %s", e)
    # MEM-04 (Phase 2): ensure Qdrant has agent_id + board_id keyword
    # indexes on all three memory layers. Idempotent — safe across restarts.
    # Existing collections created before this code do NOT have the full
    # index set; this call adds the missing ones in a single startup.
    # Non-fatal if Qdrant is offline — agents and dispatch are unaffected
    # by missing indexes (queries just get slower).
    try:
        from app.services.qdrant_service import qdrant_service
        await qdrant_service.ensure_payload_indexes()
    except Exception as e:
        logger.warning("Qdrant payload index setup failed (non-fatal): %s", e)
    # Channels settings (DB overrides + secrets-stored Telegram tokens) MUST
    # be applied before the chat loops start — telegram_bot.start() decides
    # "configured?" from the settings singleton this call patches. Applied
    # unconditionally: routers send via these singletons regardless of
    # ENABLE_BACKGROUND_SERVICES (only the inbound poll loops are gated).
    try:
        from app.database import async_session_maker
        from app.services.channel_config import apply_channel_overrides

        async with async_session_maker() as _cc_session:
            await apply_channel_overrides(_cc_session)
    except Exception as e:
        logger.warning("channel overrides at startup failed (env defaults stay): %s", e)
    # AI provider routing (embeddings / insights) — same three-layer contract
    # as the channels above; without this the settings page would need a
    # restart to take effect.
    try:
        from app.database import async_session_maker
        from app.services.ai_provider_config import apply_ai_provider_overrides

        async with async_session_maker() as _ai_session:
            await apply_ai_provider_overrides(_ai_session)
    except Exception as e:
        logger.warning("ai provider overrides at startup failed (env defaults stay): %s", e)
    # Update drain (ADR-094 decision 7): wire the Docker gateway to the
    # Postgres drain, read it once before this process hands out any work,
    # then keep it fresh. The process that runs the background services also
    # catches up work the drain held back. Never fatal: without it the
    # manual MC_UPDATE_DRAIN switch still guards Docker calls.
    try:
        from app.config import settings as _settings
        from app.services import update_drain

        await update_drain.start(catch_up_work=_settings.enable_background_services)
    except Exception as e:
        logger.warning("update drain watcher failed to start (non-fatal): %s", e)



# Phase 29 (ADR-039): _openclaw_startup, _deferred_gateway_sync, and
# _startup_recovery_sweep removed. Stale-task recovery is now owned solely by
# task_runner._check_dispatch_ack (Phase 26 hardening), which runs every 60s
# against the local DB — no Gateway dependency needed.


async def _vault_lint_loop(vault_path) -> None:
    """24h vault-lint cron — runs structural lint + writes daily report.

    Sleep-first semantics: on boot, the loop waits the full interval before
    the first run. This prevents restart-storms from re-linting repeatedly.
    Per-iteration failures are logged and the loop continues — only an
    explicit ``CancelledError`` (from shutdown) breaks out.

    Operator ping (reports adapter: Telegram + Slack) on >5 total issues;
    failures swallowed (don't kill the loop if no report backend is
    configured or a backend is down).
    """
    interval_seconds = settings.vault_lint_interval_hours * 3600
    logger.info("vault_lint_loop started (interval=%ds)", interval_seconds)
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            stats = vault_lint_module.lint_vault(vault_path)
            try:
                await vault_lint_module.write_lint_report(vault_path, stats)
            except Exception as e:
                # Lint produced numbers but report write failed — log + keep going,
                # next tick will overwrite the (missing) report.
                logger.error("vault_lint write_lint_report failed: %s", e, exc_info=True)

            total = (
                int(stats.get("orphan_count", 0))
                + int(stats.get("frontmatter_invalid_count", 0))
                + int(stats.get("duplicate_id_count", 0))
            )
            if total > 5:
                try:
                    from app.services.operator_reports import (
                        report_backends,
                        send_report,
                    )

                    if report_backends():
                        msg = (
                            f"<b>Vault Lint</b>: {total} issues "
                            f"(orphans={stats.get('orphan_count', 0)}, "
                            f"invalid_fm={stats.get('frontmatter_invalid_count', 0)}, "
                            f"dup_ids={stats.get('duplicate_id_count', 0)}). "
                            f"See <code>_lint/{stats.get('linted_at', '')[:10]}.md</code>."
                        )
                        await send_report(msg)
                    else:
                        logger.info(
                            "vault_lint: %d issues but no report backend configured; report written only",
                            total,
                        )
                except Exception as te:
                    logger.warning("vault_lint operator ping failed (non-fatal): %s", te)
        except asyncio.CancelledError:
            logger.info("vault_lint_loop cancelled")
            break
        except Exception as e:
            # Don't break — sleep + retry on next interval.
            logger.error("vault_lint_loop iteration error: %s", e, exc_info=True)



async def _vault_decay_loop() -> None:
    """Weekly vault-decay cron — demotes confidence + archives stale notes.

    Runs every 7 days. Sleep-first semantics (like github_visibility_monitor).
    Grace period: skips if migration 0126 was applied less than 90 days ago.
    """
    from datetime import datetime, timezone

    interval_seconds = 7 * 24 * 3600  # 1 week
    logger.info("vault_decay_loop started (interval=%ds)", interval_seconds)
    while True:
        try:
            await asyncio.sleep(interval_seconds)
            from sqlmodel.ext.asyncio.session import AsyncSession

            async with AsyncSession(engine, expire_on_commit=False) as session:
                vault_log_instance = None
                try:
                    from app.services.vault_log import VaultLog
                    vault_log_instance = VaultLog(settings.vault_path)
                except Exception:
                    pass

                result = await vault_decay_module.run_decay(
                    session=session,
                    vault_path=settings.vault_path,
                    vault_log=vault_log_instance,
                    migration_date=datetime(2026, 5, 24, tzinfo=timezone.utc),
                )
                logger.info(
                    "vault_decay: demoted=%d archived=%d",
                    result.demoted, result.archived,
                )
        except asyncio.CancelledError:
            logger.info("vault_decay_loop cancelled")
            break
        except Exception as e:
            logger.error("vault_decay_loop iteration error: %s", e, exc_info=True)


TELEGRAM_TOPIC_PURGE_INTERVAL_SECONDS = 24 * 3600
TELEGRAM_TOPIC_RETENTION_DAYS = 30


async def _telegram_topic_purge_loop() -> None:
    """Daily purge of old chat rooms (the operator's rule: gone after 30 days).

    Sleep-first like the vault loops: after a restart no purge runs right
    away (restart storm). The actual work is in
    ``chat_rooms.purge_rooms_tick`` — it fans out over all active channels
    (ADR-072); each channel carries its feature flag, its own session and
    the error swallowing, so this loop never dies. (Name + constants stay
    telegram-named for compatibility.)
    """
    from app.services.chat_rooms import purge_rooms_tick as purge_topics_tick

    logger.info(
        "telegram_topic_purge_loop started (interval=%ds, retention=%dd)",
        TELEGRAM_TOPIC_PURGE_INTERVAL_SECONDS, TELEGRAM_TOPIC_RETENTION_DAYS,
    )
    while True:
        try:
            await asyncio.sleep(TELEGRAM_TOPIC_PURGE_INTERVAL_SECONDS)
            await purge_topics_tick(older_than_days=TELEGRAM_TOPIC_RETENTION_DAYS)
        except asyncio.CancelledError:
            logger.info("telegram_topic_purge_loop cancelled")
            break
        except Exception as e:  # pragma: no cover — the tick already swallows everything
            logger.error("telegram_topic_purge_loop iteration error: %s", e, exc_info=True)

async def start_vault_services(app) -> dict:
    """Wire the Vault stack (M.1/M.2) — moved verbatim out of app.main.lifespan.

    Attach contract with the caller: the caller attaches the returned
    objects to ``app.state`` (API: for the vault read routes; worker:
    just for tidiness). Starts watcher + compactor + lint cron behind
    ``ENABLE_BACKGROUND_SERVICES``; index/activity/git/embeddings ALWAYS
    run (read path, see the comment in the original).

    Failure semantics unchanged: any failure here is non-fatal — the caller
    logs and the backend boots with vault routes 500ing (API) or without
    the vault pipeline (worker).
    """
    runtime: dict = {
        "vault_index": None,
        "vault_activity": None,
        "vault_git": None,
        "vault_embeddings": None,
        "vault_watcher": None,
        "vault_compactor": None,
        "vault_lint_task": None,
    }
    try:
        vault_path = settings.vault_path
        vault_path.mkdir(parents=True, exist_ok=True)
        # Attachments tree for deliverable files (Phase 0 vault-as-brain).
        # Hardlinks from ~/.mc/deliverables land here, plus voice memos
        # later. Idempotent — exist_ok=True makes restart storms harmless.
        for _kind in ("files", "images", "audio"):
            (vault_path / "attachments" / _kind).mkdir(parents=True, exist_ok=True)
        index_db = vault_path / ".mc_index.db"
        first_boot = not index_db.exists()

        # W4 (11.09.2026 — leftover from #506, card 70d6b417): VaultIndex(...)
        # and rebuild_from_vault() are plain sync (no await, no yield
        # point). Called inline they block the event loop for their whole
        # run time. That alone was NOT the full cause of the measured 30 s
        # shutdown hang (Rex review PR #509, blocker B1): the worker
        # registered its SIGTERM handler only AFTER this call (see
        # backend/app/worker.py, run() — the handler block now deliberately
        # sits BEFORE start_vault_services() there). Without a handler a
        # SIGTERM here hit no callback at all that a blocked loop could
        # have delayed — the real mechanism is that mc-worker runs as PID 1
        # and a signal without a handler is dropped by the kernel there
        # instead of being handled by the default action (details in the
        # worker.py comment). `asyncio.to_thread` is still right and
        # needed: it is the precondition for the handler, now registered
        # EARLY, to fire at all during a running reindex instead of being
        # delayed by the blocked loop itself (see
        # test_vault_reindex_does_not_block_sigterm_handling
        # + test_worker_run_survives_sigterm_during_vault_reindex in
        # backend/tests/test_background_services_flag.py). VaultIndex is
        # already built for this (check_same_thread=False + its own
        # threading.Lock, see vault_index.py) — no rewrite needed.
        vault_index = await asyncio.to_thread(VaultIndex, db_path=index_db, vault_path=vault_path)
        if first_boot or settings.vault_index_rebuild_on_boot:
            _rebuild_started = time.monotonic()
            stats = await asyncio.to_thread(vault_index.rebuild_from_vault)
            _rebuild_elapsed = time.monotonic() - _rebuild_started
            logger.info(
                "Vault index rebuild (%s, %.2fs): scanned=%d indexed=%d skipped=%d errors=%d",
                "first boot" if first_boot else "forced",
                _rebuild_elapsed,
                stats["scanned"], stats["indexed"], stats["skipped"], stats["errors"],
            )

        from app.redis_client import get_redis
        _redis_for_vault = await get_redis()
        vault_activity = VaultActivity(redis=_redis_for_vault)
        vault_git = VaultGit(vault_path=vault_path, stub_mode=False)

        # M.2 (2026-05-14): real Spark DGX → Qdrant wiring (replaces the
        # M.1 no-op stub). VaultEmbeddings.upsert() now embeds vault file
        # content via ``embedding_service`` (Spark LM Studio,
        # text-embedding-nomic-embed-text-v1.5, 768-dim) and upserts into
        # the ``memory_vault`` Qdrant collection (auto-created on first use).
        # Fail-soft semantics preserved: DGX or Qdrant outages return a
        # structured ``{"ok": False, "error": ..., "kind": ...}`` instead
        # of bubbling — the watcher pipeline keeps running.
        from app.services.embedding_service import embedding_service as _embedding_service
        from app.services.qdrant_service import qdrant_service as _qdrant_service
        _qdrant_raw_client = await _qdrant_service._get_client()
        vault_embeddings = VaultEmbeddings(
            dgx_client=_embedding_service,
            qdrant_client=_qdrant_raw_client,
            collection="memory_vault",
        )

        vault_watcher = VaultWatcher(
            vault_path=vault_path,
            index=vault_index,
            activity=vault_activity,
            embeddings=vault_embeddings,
            git=vault_git,
            redis=_redis_for_vault,
        )
        if settings.enable_background_services:
            await vault_watcher.start()

        runtime["vault_index"] = vault_index
        runtime["vault_activity"] = vault_activity
        runtime["vault_git"] = vault_git
        runtime["vault_embeddings"] = vault_embeddings
        runtime["vault_watcher"] = vault_watcher
        logger.info(
            "Vault services wired (path=%s, watcher %s)",
            vault_path,
            "running" if settings.enable_background_services else "NOT started (ENABLE_BACKGROUND_SERVICES=false)",
        )

        # ── VaultCompactor (M.2: inbox-pattern for cross-agent writes) ────
        # Runs after the watcher so compaction events dispatch into a
        # live watcher pipeline. Fault-tolerant: a compactor failure does
        # not block boot or affect the rest of the vault stack.
        if settings.enable_background_services:
            try:
                vault_compactor = VaultCompactor(vault_path=vault_path, redis=_redis_for_vault)
                await vault_compactor.start()
                runtime["vault_compactor"] = vault_compactor
                logger.info("VaultCompactor started")
            except Exception as e:
                logger.error("VaultCompactor failed to start: %s", e, exc_info=True)
                runtime["vault_compactor"] = None

        # ── Vault Lint Cron (M.3 T4) ──────────────────────────────────────
        # 24h asyncio loop that runs structural lint (orphans, invalid
        # frontmatter, duplicate IDs) and writes the report as a vault note
        # under `_lint/YYYY-MM-DD.md`. Sleeps first, then runs — so backend
        # restart-storms do not trigger repeat scans. Non-fatal: a failed
        # iteration logs + waits for the next tick. Configurable interval
        # via VAULT_LINT_INTERVAL_HOURS. Tests set this to 99999 so the
        # loop never fires (conftest Pitfall 4 mirror).
        #
        # Settled in part 2 (architecture E): the cron BELONGS to the
        # ENABLE_BACKGROUND_SERVICES inventory. start_vault_services() now
        # runs in BOTH processes (API lifespan + worker.run()) —
        # unconditional would mean two writers on _lint/YYYY-MM-DD.md and
        # two operator pings (Rex review PR #500, blocker B3). Gated like
        # the vault_compactor right above.
        if settings.enable_background_services:
            try:
                runtime["vault_lint_task"] = _create_background_task(
                    _vault_lint_loop(vault_path),
                    name="vault_lint_loop",
                )
                logger.info(
                    "Vault lint cron scheduled (interval=%dh)",
                    settings.vault_lint_interval_hours,
                )
            except Exception as e:
                logger.error("Vault lint loop failed to schedule: %s", e, exc_info=True)
                runtime["vault_lint_task"] = None
    except Exception as e:
        logger.warning("Vault wiring failed (non-fatal, vault routes will 500): %s", e)
    return runtime


async def stop_vault_services(runtime: dict) -> None:
    """Mirror shutdown for start_vault_services() — moved from lifespan-shutdown.

    Order preserved: lint cron first (lightest, kill before mid-lint write),
    then compactor (drain final compaction into the still-running watcher
    pipeline), then the watcher itself (drains observer thread), then close
    the SQLite index connection.

    Every step timed via the shared ``_timed_stop()`` (W4, 11.09.2026 —
    card 70d6b417, Rex review PR #509 DoD): before, this function had NO
    timing, although exactly here (VaultCompactor/watcher, both with a
    synchronous ``Thread.join()`` underneath) sat the shutdown hang
    measured in the PR text — see
    test_stop_vault_services_names_the_slow_step for the proof log run.
    """
    _lint_task = runtime.get("vault_lint_task")
    if _lint_task is not None:
        async def _cancel_lint() -> None:
            _lint_task.cancel()
            try:
                await _lint_task
            except (asyncio.CancelledError, Exception):
                pass
        await _timed_stop("vault_lint_cron", _cancel_lint())
    try:
        if runtime.get("vault_compactor") is not None:
            await _timed_stop("vault_compactor", runtime["vault_compactor"].stop())
    except Exception as e:
        logger.warning("Vault compactor stop failed (non-fatal): %s", e)
    try:
        if runtime.get("vault_watcher") is not None:
            await _timed_stop("vault_watcher", runtime["vault_watcher"].stop())
    except Exception as e:
        logger.warning("Vault watcher stop failed (non-fatal): %s", e)
    try:
        if runtime.get("vault_index") is not None:
            async def _close_index() -> None:
                runtime["vault_index"].close()
            await _timed_stop("vault_index", _close_index())
    except Exception as e:
        logger.warning("Vault index close failed (non-fatal): %s", e)
