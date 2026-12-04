import redis.asyncio as aioredis

from app.config import settings

_redis: aioredis.Redis | None = None


async def get_redis() -> aioredis.Redis:
    global _redis
    if _redis is None:
        _redis = aioredis.from_url(
            settings.redis_url,
            encoding="utf-8",
            decode_responses=True,
        )
    return _redis


async def close_redis() -> None:
    global _redis
    if _redis is not None:
        await _redis.aclose()
        _redis = None


RECOVERY_COMMENT_COOLDOWN_TTL = 600  # seconds — see RedisKeys.recovery_comment_cooldown


async def try_claim_recovery_comment_cooldown(redis: aioredis.Redis, task_id: str) -> bool:
    """Atomically claim the shared per-task "continue"-comment cooldown (G6).

    Returns True if the caller won the race and should post its system
    TaskComment (and has now set the cooldown for everyone else). Returns
    False if another recovery mechanism already posted within the last
    RECOVERY_COMMENT_COOLDOWN_TTL seconds — the caller must skip posting.

    Uses SET NX EX (atomic check-and-set) rather than GET-then-SET so two
    mechanisms racing on the same watchdog tick can't both observe "not set"
    and both post.

    Takes an already-resolved ``redis`` client (rather than calling
    get_redis() itself) so callers keep using whichever get_redis reference
    their own module/tests already patch — task_runner.py and internal.py
    both hold a local ``redis`` from an earlier ``await get_redis()`` in the
    same function.
    """
    claimed = await redis.set(
        RedisKeys.recovery_comment_cooldown(task_id),
        "1",
        nx=True,
        ex=RECOVERY_COMMENT_COOLDOWN_TTL,
    )
    return bool(claimed)


# Derivation (W1): the TTL must cover the SLOWEST round budget among the
# participating healers, not the fastest tick:
# - WatchdogService: tick 30s, self-accepted round budget = lock TTL
#   `ex=interval * 3` = 90s (watchdog/core.py:99)
# - TaskRunnerService: tick 60s, lock TTL `ex=interval` = 60s
#   (task_runner.py:390); 7 of 12 gate sites live on this loop
# - Poll-orphan redispatch: HTTP poll path, no tick at all
# A claim of 30s (one watchdog tick) would expire mid-round whenever a
# watchdog round runs longer than 30s (which both lock budgets explicitly
# allow), and would never bridge a TaskRunner round (60s tick -> 30s open
# window between rounds). 90s = the longest round budget the system itself
# budgets, so exactly one healer acts per card per round on every loop.
HEAL_DEDUP_TTL = 90  # seconds — see derivation above


async def try_claim_heal(redis: aioredis.Redis, task_id: str) -> bool:
    """Atomically claim this round's healing action for a task (W0.1).

    Returns True if the caller may perform its healing action (requeue,
    restart, redispatch, ...) on the task. Returns False if another
    watchdog mechanism already healed this task within the last
    HEAL_DEDUP_TTL seconds — the caller must skip the action this round
    (log + continue the loop, never abort it).

    Rationale: several independent watchdogs (orphan recovery, stale
    recovery, dispatch-ACK, poll-orphan redispatch, ...) can pick the
    SAME task in the SAME tick and each apply its own healing action —
    one requeues the task to inbox while another restarts the container.
    The race produced zombie trains. One claim per task per tick makes
    exactly one healer act.

    Uses SET NX EX (atomic check-and-set) rather than GET-then-SET so two
    mechanisms racing on the same watchdog tick can't both observe "not set"
    and both heal.

    Takes an already-resolved ``redis`` client (rather than calling
    get_redis() itself) so callers keep using whichever get_redis reference
    their own module/tests already patch — task_runner.py and
    task_monitor.py both hold a local ``redis`` from an earlier
    ``await get_redis()`` in the same function.

    Failure semantics: if Redis is unreachable, the claim fails and the
    healing action is skipped (fail-closed). A missed heal in one round is
    recoverable — the card stays sick and the next round retries; a
    duplicated heal (zombie train) is not.
    """
    claimed = await redis.set(
        RedisKeys.task_heal_claim(task_id),
        "1",
        nx=True,
        ex=HEAL_DEDUP_TTL,
    )
    return bool(claimed)


# Redis key helpers
class RedisKeys:
    @staticmethod
    def board_events(board_id: str) -> str:
        return f"mc:events:board:{board_id}"

    @staticmethod
    def host_metrics_history(host_id: str) -> str:
        """1h-Ring der GPU/RAM-Telemetrie je Host (Bühne v2, PR 3, §6/§7).
        Liste, JSON-Punkte {t,gpu,ram_used,ram_total,temp,fan}, LTRIM auf
        HISTORY_MAX_POINTS (services/host_metrics_history.py) — gefüllt vom
        bestehenden 5s-Poll auf GET /hosts/{id}/metrics (kein zweiter
        SSH-Weg), gedeckelt auf höchstens 1 Punkt je HISTORY_DEDUPE_SECONDS."""
        return f"mc:host:{host_id}:metrics:history"

    @staticmethod
    def host_metrics_history_dedupe_marker(host_id: str) -> str:
        """Atomarer Dedupe-Marker fürs Ring-Schreiben (Review-Fund rev-437):
        ``SET ... NX EX HISTORY_DEDUPE_SECONDS`` — nur wer den Marker setzen
        kann, schreibt den Punkt. Ersetzt das racende "letzten Zeitstempel
        lesen, dann schreiben" (zwei gleichzeitige Requests konnten beide
        den Read vor dem jeweils anderen Write sehen und dedupe umgehen)."""
        return f"mc:host:{host_id}:metrics:history:last"

    @staticmethod
    def agents_events() -> str:
        return "mc:events:agents"

    @staticmethod
    def approvals_events() -> str:
        return "mc:events:approvals"

    @staticmethod
    def activity_events() -> str:
        return "mc:events:activity"

    @staticmethod
    def board_stats_cache(board_id: str) -> str:
        return f"mc:cache:board:{board_id}:stats"

    @staticmethod
    def agent_metrics_cache(agent_id: str) -> str:
        return f"mc:cache:agent:{agent_id}:metrics"

    @staticmethod
    def dashboard_cache() -> str:
        return "mc:cache:dashboard:overview"

    @staticmethod
    def agent_rate_limit(agent_id: str) -> str:
        return f"mc:ratelimit:agent:{agent_id}:api"

    @staticmethod
    def agent_chat_channel(agent_id: str) -> str:
        """Per-agent Redis pub/sub channel for the live transcript-tail chat
        view (Sessions Chat View, Task A4). Every SSE frame published here
        carries the wire event type ``chat_event`` — mirrors the naming
        convention of ``agent_runtime_switch.terminal_remount_channel``."""
        return f"mc:agent:{agent_id}:chat"

    @staticmethod
    def chat_live_channel(chat_id: str) -> str:
        """Per further chat (ADR-106) Redis pub/sub channel for its VOLATILE
        live events (``preview`` / ``tool_output``, ``chat_live``). Same wire
        event type ``chat_event`` as ``agent_chat_channel``."""
        return f"mc:chat:{chat_id}:live"

    @staticmethod
    def group_events(group_id: str) -> str:
        """Per-Gruppe Pub/Sub-Kanal (Gruppenchat V1) — SSE-Events wie
        group.message_posted / group.member_changed; die Runden-Engine (PR B)
        publiziert hier round_started/round_completed/doc_updated."""
        return f"mc:events:group:{group_id}"

    @staticmethod
    def bench_entry_rerender_cooldown(entry_id: str) -> str:
        """Per-entry rerender rate limit (SET NX EX) — bench_studio's
        per-video rerender button. Prevents double-click/spam fan-out of
        overlapping render+compose runs for the same entry."""
        return f"mc:bench:entry:{entry_id}:rerender-cooldown"

    @staticmethod
    def model_window_observations() -> str:
        """Hash: model id -> context_window_size, one field per model ever
        seen in a FRESH statusline-state read across the whole fleet
        (harness_catalog.observe_model_window) — newest write always wins
        (plain HSET, no versioning). Read by
        harness_catalog.get_observed_model_windows() as the middle tier of
        resolve_context_window's precedence chain (current-session
        statusline > this observed map > the static config seed > None).
        No TTL — an observation stays valid until overwritten; the whole
        hash is small (one field per distinct model id, not per agent)."""
        return "mc:catalog:model-windows"

    @staticmethod
    def model_catalog(
        harness: str, cli_version: str, slug: str, model: str | None = None
    ) -> str:
        """Der eine Erkennungslauf des /model-Pickers, JSON-kodiert:
        ``{"models": [{"command","label"}, ...], "effort": {...}}``
        (harness_catalog.discover_harness_capabilities) — keyed by
        (harness, cli_version, slug, model). cli_version im Schluessel:
        ein CLI-Upgrade invalidiert automatisch. slug im Schluessel
        (19.08.2026): der Picker ist PRO AGENT verschieden — Claude Code
        listet lokal erkannte OpenAI-kompatible Modelle des jeweiligen
        Containers ("Detected from Local OpenAI-compatible"). Der alte
        flottenweite Schluessel liess FreeCodes echtes Qwen bei JEDEM
        Claude-Agenten im Dropdown auftauchen (Operator-Befund).

        model im Schluessel (20.08.2026): die Effort-Aussage im Eintrag
        haengt am MODELL, nicht am Harness — ein Modellwechsel invalidierte
        vorher NICHTS und der Chip log bis zu 24h lang (Regler weg, obwohl
        das neue Modell Stufen kennt, oder Regler da, obwohl das neue Modell
        sie ignoriert). Der Modellname statt eines Loeschbefehls beim
        Wechsel, weil das Modell auch AM Chat VORBEI umgestellt werden kann
        (Operator tippt /model im Terminal) — ein Schluessel deckt beide
        Wege, ein Invalidierungs-Aufruf nur einen.

        ``model=`` als eigenes Segment-Praefix, damit kein Modellname je den
        Sperr-Schluessel (…:discovery-lock) treffen kann.
        TTL is set by the writer (24h — see harness_catalog)."""
        return f"mc:catalog:models:{harness}:{cli_version}:{slug}:model={model or '-'}"

    @staticmethod
    def model_catalog_discovery_lock(
        harness: str, cli_version: str, slug: str, model: str | None = None
    ) -> str:
        """SET NX EX lock so concurrent cache-miss requests for the same
        (harness, cli_version, slug, model) don't each spin up their own
        throwaway discovery window at once. Wird NICHT freigegeben — die TTL
        ist zugleich die Abkuehlzeit nach einer gescheiterten Erkennung, damit
        ein dauerhaft kaputter Container nicht bei jedem Poll ein neues
        Fenster bekommt.

        Das Modell gehoert genau deswegen mit hinein: sonst bliebe nach einem
        Modellwechsel bis zu einer Minute lang die Abkuehlzeit des ALTEN
        Modells stehen, die Effort-Frage waere so lange "unermittelt" — und
        unermittelt heisst schaltbar. Genau in diesem Fenster koennte der
        Regler wieder eine Stufe schreiben, die das neue Modell ignoriert.
        Der Preis ist theoretisch: zwei Anfragen, die einen Modellwechsel
        ueberlappen, koennten zwei Wegwerf-Fenster oeffnen — zwei Fenster
        sind Verschwendung, eine luegende Anzeige ist ein Fehler."""
        return (
            f"mc:catalog:models:{harness}:{cli_version}:{slug}:"
            f"model={model or '-'}:discovery-lock"
        )

    @staticmethod
    def effort_levels_drift_logged(cli_version: str) -> str:
        """SET NX EX dedup so the ALLOWED_EFFORT_LEVELS version-drift
        warning (agent_chat_input._check_effort_levels_version_drift) logs
        ONCE per CLI version across the whole fleet/all workers, not once
        per request. Never auto-triggers re-discovery — /effort argument
        commands persist to the agent's settings.json, so an unattended
        reprobe would silently change a real agent's default effort level;
        this is purely an observability signal for a manual re-verification
        pass."""
        return f"mc:catalog:effort-levels:{cli_version}:drift-logged"

    @staticmethod
    def bench_challenge_run_claim(challenge_id: str) -> str:
        """Per-challenge run claim (SET NX EX) — bench_studio's rerender/
        recompose endpoints (challenge-wide AND per-entry) all touch the
        same challenge.composed_video_path/status, so two overlapping runs
        on the same challenge (e.g. two different entries' rerender buttons
        clicked in quick succession — the per-entry rate limit alone
        doesn't prevent this) must never race. The router claims it before
        scheduling the background task; the background task releases it in
        a finally. TTL is a self-heal net if the task dies without
        releasing."""
        return f"mc:bench:challenge:{challenge_id}:run-claim"

    @staticmethod
    def system_metrics_history() -> str:
        return "mc:metrics:system:history"

    @staticmethod
    def system_metrics_current() -> str:
        return "mc:metrics:system:current"

    @staticmethod
    def intelligence_lock() -> str:
        return "mc:intelligence:lock"

    @staticmethod
    def intelligence_insights() -> str:
        return "mc:intelligence:insights"

    @staticmethod
    def intelligence_daily_dedup() -> str:
        return "mc:intelligence:daily_destillation"

    @staticmethod
    def intelligence_config() -> str:
        return "mc:intelligence:config"

    @staticmethod
    def schedule_events() -> str:
        return "mc:events:schedule"

    @staticmethod
    def jarvis_daily_briefing(date_iso: str) -> str:
        """Per-day generated morning briefing (ADR-062).

        Holds the LLM-generated German briefing text for one day. Doubles as the
        idempotency guard (SET NX) so the job never generates twice per day, and
        as the fast read-path the /agent/vault/briefing endpoint uses to surface
        today's generated briefing without vault-compaction lag.
        """
        return f"mc:jarvis:briefing:{date_iso}"

    # ── Watchdog ─────────────────────────────────────────────────────────
    @staticmethod
    def watchdog_lock() -> str:
        return "mc:watchdog:lock"

    @staticmethod
    def session_health(task_id: str) -> str:
        return f"mc:session_health:{task_id}"

    @staticmethod
    def session_health_escalated(task_id: str) -> str:
        return f"mc:session_health_escalated:{task_id}"

    @staticmethod
    def disk_watchdog_notified(percent: int) -> str:
        """Dedup-Marke fuer die Plattenplatz-Warnung des Watchdogs.

        Ein Schluessel PRO Schwellenwert-Stufe (nicht pro Prozentpunkt): sonst
        wandert der Schluessel bei jeder 0,1-%-Schwankung und die Warnung
        wiederholt sich im Minutentakt. Die TTL setzt der Aufrufer.
        """
        return f"mc:watchdog:disk_notified:{percent}"

    @staticmethod
    def poll_orphan_redispatch_count(task_id: str) -> str:
        """Counter: how often this task was already redispatched as an
        orphaned run by /agent/me/poll (Fix 2, 07.09.2026). No TTL — the
        endlos-redispatch guard: a fresh dispatch attempt that ACKs again
        restarts the liveness window, and this counter rides along, reported
        in the task.orphaned_run_redispatched event detail."""
        return f"mc:poll:orphan_redispatch_count:{task_id}"

    @staticmethod
    def poll_delivered(task_id: str) -> str:
        """Delivery mark: ``<agent id>|<attempt id>|<dispatched_at>`` of the
        last time /agent/me/poll handed this card out as ``new_task``. A card
        is in flight while its current dispatch carries this agent's mark and
        no ACK yet; the system-mode gate lets such a card keep its answer
        instead of holding it (the bridges read ``idle`` as "card gone").
        ``dispatched_at`` cannot tell this: push dispatch and the
        undispatched-card watcher stamp it without delivering. The poll
        sets the TTL."""
        return f"mc:task:{task_id}:poll_delivered"

    # ── Scheduler ────────────────────────────────────────────────────────
    @staticmethod
    def scheduler_lock() -> str:
        return "mc:scheduler:lock"

    @staticmethod
    def scheduler_lock_heartbeat() -> str:
        """Short-TTL companion key to scheduler_lock() (W4, 11.09.2026).

        Refreshed far more often than the lock's own 120s TTL so a worker
        that died without running stop() (SIGKILL, OOM) is detectable as
        gone within LOCK_HEARTBEAT_TTL_SECONDS instead of forcing a new
        worker to wait out the full lock TTL."""
        return "mc:scheduler:lock:heartbeat"

    # ── Background-loop liveness (cross-process) ─────────────────────────
    @staticmethod
    def service_heartbeat(service: str) -> str:
        """Heartbeat a background loop writes every tick, so the API process
        can tell whether the loop in the worker container is alive — see
        app/services/service_heartbeat.py."""
        return f"mc:service:heartbeat:{service}"

    # ── Task Runner ──────────────────────────────────────────────────────
    @staticmethod
    def task_runner_lock() -> str:
        return "mc:task_runner:lock"

    @staticmethod
    def dispatch_ack_check(task_id: str) -> str:
        return f"mc:dispatch:ack_check:{task_id}"

    @staticmethod
    def dispatch_pending_warn(task_id: str) -> str:
        return f"mc:dispatch:pending_warn:{task_id}"

    @staticmethod
    def dispatch_resume_suppress(task_id: str) -> str:
        """G4 (W2-A): set right after a Tier-3 recovery resume re-dispatches
        a task (dispatched_at/ack_at reset + redispatch). _check_dispatch_ack
        checks this before escalating an ACK-timeout approval — a resume is
        semantically a RESUME, not a fresh dispatch, so it must not re-arm
        the ACK escalation ladder and fire its own Approval concurrently
        with the recovery that caused it. TTL = the agent's ack timeout +
        margin, so a genuinely-never-acked resume still escalates once the
        suppression window elapses."""
        return f"mc:dispatch:resume_suppress:{task_id}"

    @staticmethod
    def dispatch_system_hold(task_id: str) -> str:
        """Set by _check_dispatch_ack on every pass while the system mode
        (HALTED / DRAINING) or the MC update drain holds this card: no path
        may hand it out, so "not ACKed" / "never delivered" is the system's
        doing and both ladders wait. TTL = the agent's ack timeout + margin,
        so the ladders keep waiting that long after the hold ends — the
        first poll after it delivers the card before a ladder reads its old
        dispatched_at."""
        return f"mc:dispatch:system_hold:{task_id}"

    @staticmethod
    def dispatch_turn_wait(task_id: str) -> str:
        """Bauplan Lauf 2 Teil 4 (21.09.2026): dedup key for the
        `task.dispatch_queued_behind_active` event that _check_dispatch_ack
        emits (once) when it pauses the ACK/pending ladder because the
        assigned agent is genuinely mid-turn (status=="working" + fresh
        heartbeat). TTL 900s: long enough that a normal turn (Hermes median
        9 min) produces exactly one notice, short enough that an hours-long
        hang surfaces again every 15 min."""
        return f"mc:dispatch:turn_wait:{task_id}"

    @staticmethod
    def task_runner_stale(task_id: str) -> str:
        return f"mc:task_runner:stale:{task_id}"

    @staticmethod
    def task_runner_stale_count(task_id: str) -> str:
        return f"mc:task_runner:stale_count:{task_id}"

    @staticmethod
    def task_runner_stale_escalated(task_id: str) -> str:
        return f"mc:task_runner:stale_escalated:{task_id}"

    # ── Lifecycle Safety Watchdog (ADR-046) ──────────────────────────────
    # Silent-Abort auto-block: agent acked a task then went silent without a
    # terminal PATCH. Separate namespace from stale* so the block has its own
    # 24h dedup + its own ≥2-tick persistence counter.
    @staticmethod
    def task_runner_stuck_block(task_id: str) -> str:
        return f"mc:task_runner:stuck_block:{task_id}"

    @staticmethod
    def task_runner_stuck_block_count(task_id: str) -> str:
        return f"mc:task_runner:stuck_block_count:{task_id}"

    # ── Embedding Retry (Phase 5 MSY-04) ─────────────────────────────────
    @staticmethod
    def embedding_retry() -> str:
        return "mc:embeddings:retry"  # Redis LIST

    @staticmethod
    def embedding_retry_lock() -> str:
        return "mc:embeddings:retry:lock"

    # ── Auto Memory ──────────────────────────────────────────────────────
    @staticmethod
    def auto_memory_task_done(task_id: str) -> str:
        return f"mc:auto_memory:task_done:{task_id}"

    @staticmethod
    def auto_memory_task_failed(task_id: str) -> str:
        return f"mc:auto_memory:task_failed:{task_id}"

    @staticmethod
    def auto_memory_phase_done(parent_task_id: str) -> str:
        return f"mc:auto_memory:phase_done:{parent_task_id}"

    @staticmethod
    def auto_memory_weekly_digest() -> str:
        return "mc:auto_memory:weekly_digest"

    @staticmethod
    def auto_memory_feedback(task_id: str, feedback_type: str) -> str:
        return f"mc:auto_memory:feedback:{task_id}:{feedback_type}"

    # auto_memory_reflection_fold (Phase 5 MSY-01) removed — Reflexions-Triage
    # (2026-09-11) deleted the unconditional reflection→journal fold it keyed.
    # See app/services/auto_memory.py:record_task_completion docstring.

    # ── Intelligence ─────────────────────────────────────────────────────
    @staticmethod
    def intelligence_metrics_dedup(agent_id: str, hour_key: str) -> str:
        return f"mc:intelligence:metrics:{agent_id}:{hour_key}"

    @staticmethod
    def intelligence_anomaly_dedup(anomaly_type: str, target: str) -> str:
        """Cooldown key so a persistent anomaly pushes to Discord at most once
        per cooldown window instead of every analysis cycle. `target` is the
        agent_id for agent-scoped anomalies, else 'global'."""
        return f"mc:intelligence:anomaly:{anomaly_type}:{target}"

    # ── Task Queue / Dispatch ────────────────────────────────────────────
    @staticmethod
    def agent_task_queue(agent_id: str) -> str:
        return f"mc:agent:{agent_id}:task_queue"

    @staticmethod
    def agent_pending_dispatch(agent_id: str) -> str:
        return f"mc:agent:{agent_id}:pending_dispatch"

    @staticmethod
    def agent_dispatch_lock(agent_id: str) -> str:
        return f"mc:agent:{agent_id}:dispatch_lock"

    @staticmethod
    def task_rejection_count(task_id: str) -> str:
        return f"mc:task:{task_id}:rejection_count"

    # ── Notice-only escalations (Lauf 4) ────────────────────────────────
    @staticmethod
    def notice_marker(task_id: str, action_type: str) -> str:
        """Per action_type marker (SET NX, TTL 6h) — caps send_report() to
        once per action_type per card per TTL window (anti-spam)."""
        return f"mc:notice:{task_id}:{action_type}"

    @staticmethod
    def notice_marker_any(task_id: str) -> str:
        """Collective marker (same TTL as notice_marker) — any active notice
        for this card at all. Read by the silent-card watchdog (treats
        'Approval pending OR notice_active' the same) and the retraction
        check, without a SCAN over per-type keys."""
        return f"mc:notice:{task_id}"

    # ── Recovery Dedup ─────────────────────────────────────────────────
    @staticmethod
    def recovery_attempt(task_id: str, recovery_type: str) -> str:
        """Central dedup key for all recovery attempts.

        recovery_type: aborted | session_loss | spawn_timeout | dependency_zombie
        """
        return f"mc:recovery:{task_id}:{recovery_type}"

    @staticmethod
    def recovery_inprogress(agent_id: str, task_id: str) -> str:
        """Dedup key for REC-01 tiered recovery — active during Tiers 1-3.
        TTL 600s covers Tier 1 (10s probe) + Tier 2 (30s restart wait) +
        Tier 3 (5min ACK-wait). See 06-CONTEXT.md D-18."""
        return f"mc:recovery:inprogress:{agent_id}:{task_id}"

    @staticmethod
    def bootstrap_recovery_sent(agent_id: str, task_id: str) -> str:
        """Dedup key for the bootstrap-triggered recovery recap (restart
        signal). Prevents crash-loop / repeated container starts from
        spamming the task timeline with duplicate recovery_recap comments.
        TTL 10min — a fresh bootstrap after that window is treated as a
        new restart worth re-recapping."""
        return f"mc:bootstrap:recovery_sent:{agent_id}:{task_id}"

    @staticmethod
    def recovery_comment_cooldown(task_id: str) -> str:
        """Shared per-task cooldown for "continue"-style system TaskComments (G6).

        Four independent mechanisms can each decide to post a "please
        continue" system comment on the same task within minutes of each
        other: Tier-3 recovery_recap (task_runner._run_tiered_recovery),
        unblock_notify (agent_task_status.py), the ADR-046 lifecycle-watchdog
        nudge (task_runner._check_stuck_in_progress), and the bootstrap
        recovery recap (routers/internal.py). Each checks this key before
        posting and sets it after — first mechanism to fire wins, the others
        skip silently. TTL 600s: comfortably longer than any single
        mechanism's own internal wait/retry window, short enough that a
        genuinely NEW stall a few minutes later still gets its own nudge.

        Does NOT gate operator-facing Approvals or Telegram notifications —
        only the TaskComment spam."""
        return f"mc:recovery:comment_cooldown:{task_id}"

    @staticmethod
    def task_heal_claim(task_id: str) -> str:
        """One-heal-per-round claim marker for a task (W0.1).

        ``SET ... NX EX HEAL_DEDUP_TTL`` via try_claim_heal — only the
        watchdog mechanism that wins the claim may apply its healing
        action (requeue / restart / redispatch / ...) for this task in
        the current round. All other healers that tick see the key and
        skip. TTL covers the slowest participating round budget (90s,
        derivation at HEAL_DEDUP_TTL), so the next round can heal again
        if the card is still sick. Separate namespace from the
        recovery_comment_cooldown (that one dedupes comments, this one
        dedupes actions)."""
        return f"mc:heal:{task_id}"


    # ── Compaction Lock (Phase 6 CTX-02) ──────────────────────────────
    @staticmethod
    def compaction_lock(agent_id: str) -> str:
        """Dedup key for CTX-02 compaction — 90s TTL prevents double-trigger
        during the 60s checkpoint wait (D-09 in 06-CONTEXT.md)."""
        return f"mc:compaction:{agent_id}"

    # ── System Mode (Operational Controls) ────────────────────────────
    @staticmethod
    def system_mode() -> str:
        return "mc:system:mode"

    @staticmethod
    def system_mode_meta() -> str:
        return "mc:system:mode:meta"

    # ── Obsidian Export (Phase 7 OBS-02) ─────────────────────────────────
    @staticmethod
    def obsidian_export_lock() -> str:
        return "mc:obsidian_export:lock"

    # ── Runtime Watcher (ADR-054) ───────────────────────────────────────
    @staticmethod
    def runtime_watcher_lock() -> str:
        return "mc:runtime-watcher:lock"

    @staticmethod
    def runtime_live(slug: str) -> str:
        return f"mc:runtime-live:{slug}"

    @staticmethod
    def runtime_drift_candidate(slug: str) -> str:
        return f"mc:runtime-drift:{slug}"

    # ── Runtime Pulse (Runtimes-Buehne v2, PR 1) ──────────────────────────
    @staticmethod
    def runtime_pulse_lock() -> str:
        return "mc:runtime-pulse:lock"

    @staticmethod
    def host_awake(host_id: str) -> str:
        """"1"/"0" — the box's own host check (control server /health), kept a
        few seconds (services/host_liveness.AWAKE_TTL_S). Written by the 5 s
        metrics poll, read by the model catalog so "model port dark" is never
        mistaken for "box asleep" (round-4 t3 S1)."""
        return f"mc:host:{host_id}:awake"

    @staticmethod
    def host_pulse(host_id: str) -> str:
        """Redis LIST of JSON {t, tps} points, LTRIM'd to 180 (15 min @ 5s)."""
        return f"mc:host:{host_id}:pulse"

    @staticmethod
    def host_pulse_meta(host_id: str) -> str:
        """JSON {available, last_ok, engine} — last poll outcome for this host."""
        return f"mc:host:{host_id}:pulse:meta"

    @staticmethod
    def host_pulse_sample(host_id: str) -> str:
        """Internal: last {t, counter, engine} sample used for the tok/s delta.
        Not exposed via the API — GET /hosts/{id}/pulse only returns points/meta."""
        return f"mc:host:{host_id}:pulse:sample"

    @staticmethod
    def runtime_context_drift_candidate(slug: str) -> str:
        """Two-probe confirmation for a changed served context window.

        Separate from runtime_drift_candidate: an engine restarted with a new
        --max-model-len keeps its model id, so the two candidates must be able
        to be pending independently.
        """
        return f"mc:runtime-ctx-drift:{slug}"

    # Drosselung für das Sicherheitsnetz „gebundener Agent trägt noch den
    # alten Modellnamen" (ADR-078, Nachlese 06.09.2026). Ohne sie flaggte der
    # Wächter die ganze Flotte in JEDER Runde neu, solange ein Sync nicht
    # durchkommt. Die TTL ist bewusst kurz genug, dass ein einmal verlorener
    # Sync von allein wiederkommt.
    @staticmethod
    def runtime_agent_model_guard(slug: str) -> str:
        return f"mc:runtime-agent-model:{slug}"

    @staticmethod
    def runtime_members_issue(slug: str) -> str:
        """ADR-096 §2: the watcher's read-only mark for a runtime whose
        members do not fit its topology (JSON ``{code, sentence}``, short TTL)."""
        return f"mc:runtime-members-issue:{slug}"

    @staticmethod
    def runtime_members_notice(slug: str) -> str:
        """ADR-096 §2: dedupe key — one ``runtime.members_incomplete`` event per day."""
        return f"mc:runtime-members-notice:{slug}"

    @staticmethod
    def runtime_worker_blocked_notice(slug: str) -> str:
        """ADR-096: dedupe key — one ``runtime.exclusive_blocked`` (box=worker)
        event per blocking episode while the watcher holds a duo back because
        its worker box is busy. Value: the blocking runtime's slug."""
        return f"mc:runtime-worker-blocked-notice:{slug}"

    # ── Switch Grace + Auto-Recovery (PR5, services/runtime_grace.py) ────
    # runtime_switching: "this runtime is expected to be unreachable right
    # now" — set by start_runtime (Rezept-Start), cleared by the watcher once a
    # probe succeeds. TTL is the safety net against a backend crash mid-switch.
    @staticmethod
    def runtime_switching(slug: str) -> str:
        return f"mc:runtime-switching:{slug}"

    # runtime_evicted: "a start stopped this runtime ON PURPOSE to free its
    # box" — the watcher's auto-recovery must not bring it back on its own
    # (ping-pong after a recipe switch, live 01.10.2026). Lifted by the next
    # start of that runtime; the TTL ends it otherwise.
    @staticmethod
    def runtime_evicted(slug: str) -> str:
        return f"mc:runtime-evicted:{slug}"

    # runtime_stop_intent (ADR-096 §11.1): "MC stopped this on purpose" —
    # operator stop, switched away, schedule, idle unload, crash-loop stop.
    # NO TTL: only the runtime's own next start lifts it (runtime_grace).
    @staticmethod
    def runtime_stop_intent(slug: str) -> str:
        return f"mc:runtime-stop-intent:{slug}"

    # runtime_start_pending (ADR-096 §11.2): MC launched this row and it has
    # not answered since — it is the port's wanted holder. Outlives the
    # 20-min switch grace on purpose: a start that never comes up must end
    # in the plain alarm, not in silence. Cleared by the row's next answer
    # (own or a neighbour's) and by a stop intent.
    @staticmethod
    def runtime_start_pending(slug: str) -> str:
        return f"mc:runtime-start-pending:{slug}"

    # runtime_last_answer (ADR-096 §11.2): what the port said at this row's
    # last healthy probe, and whether it was the row's OWN engine. Durable
    # (days, not the live snapshot's minutes — 3 ticks, at least 270 s): a
    # backend that was down longer than the snapshot lives must still know
    # who held the port.
    @staticmethod
    def runtime_last_answer(slug: str) -> str:
        return f"mc:runtime-last-answer:{slug}"

    # runtime_death (ADR-096 §11.3): the explained death of one runtime row
    # (reason, reason_code, box, at). The watcher mirrors it into the live
    # snapshot's existing status/reason fields on every silent probe; the
    # first answering probe or a start/stop of the row removes it.
    @staticmethod
    def runtime_death(slug: str) -> str:
        return f"mc:runtime-death:{slug}"

    # One death / one unreachable alarm per ENDPOINT outage (§11.2, §11.4):
    # rows sharing a port (Spark :8000) add none. Cleared by the first probe
    # on that endpoint that gets an answer, and by a start of any row on it
    # (a new window gets its own one alarm — runtime_grace.mark_start_pending).
    @staticmethod
    def runtime_endpoint_death(endpoint: str) -> str:
        return f"mc:runtime-endpoint-death:{endpoint.rstrip('/')}"

    @staticmethod
    def runtime_endpoint_alarm(endpoint: str) -> str:
        return f"mc:runtime-endpoint-alarm:{endpoint.rstrip('/')}"

    # One auto-recovery attempt per 15 min per runtime; the SET-nx claim on
    # this key is what keeps two workers from starting the engine twice.
    @staticmethod
    def runtime_recovery_cooldown(slug: str) -> str:
        return f"mc:runtime-recovery:cooldown:{slug}"

    # Consecutive FAILED auto-recoveries. At 2 the watcher gives up until an
    # operator intervenes ("after 2 failed attempts, stop and ask").
    @staticmethod
    def runtime_recovery_failures(slug: str) -> str:
        return f"mc:runtime-recovery:failures:{slug}"

    # ── Pre-start memory prep (PR8, services/host_memory_prep.py) ────────
    # host_mem_prep: "this host currently has a lowered vm.min_free_kbytes and
    # a cache-dropper container running, and here is the value to put back".
    # It outlives the request on purpose: a backend restart mid-start must not
    # leave a 2 GiB watermark on the box, so the watcher repairs orphans.
    @staticmethod
    def host_mem_prep(host_key: str) -> str:
        return f"mc:host-memprep:{host_key}"

    # uname -m per host, cached — the arch decides whether the GB10 memory
    # dance applies at all, and it cannot change without a reboot.
    @staticmethod
    def host_arch(host_key: str) -> str:
        return f"mc:host-arch:{host_key}"

    # First RestartCount seen for a container while it was NOT serving. The
    # delta against it is what turns `restart: unless-stopped` from invisible
    # into a detectable crash loop (runtime_watcher).
    @staticmethod
    def runtime_restart_baseline(slug: str) -> str:
        return f"mc:runtime-restarts:{slug}"

    # ── Runtime Ownership Nonce (Task #22, services/runtime_ownership.py) ─
    # "This is the value MC stamped onto the container it most recently
    # created for this slug." No TTL — it must outlive the whole runtime
    # lifetime, not just a switch window. Overwritten on every fresh
    # container creation (a new docker run), read back
    # before any docker stop MC issues against a container it believes is
    # its own, so a container someone hand-recreated under the same name
    # or label is never silently killed (Local Studio's "never stop what
    # we cannot prove is ours").
    @staticmethod
    def runtime_nonce(slug: str) -> str:
        return f"mc:runtime-nonce:{slug}"

    @staticmethod
    def agent_switch_progress(agent_id: str) -> str:
        return f"mc:agent:{agent_id}:runtime-switch-progress"

    @staticmethod
    def agent_model_sync_fails(agent_id: str) -> str:
        return f"mc:agent:{agent_id}:model-sync-fails"

    @staticmethod
    def agent_model_sync_giveup(agent_id: str) -> str:
        """Sperrfrist nach einem aufgegebenen Modell-Sync (Live-Befund 06.09.).

        Der Zaehler oben bricht nach MAX_SYNC_ATTEMPTS ab UND raeumt die Fahne
        weg — der Waechter flaggt den Agenten in der naechsten Runde aber sofort
        wieder, und jede Runde kostete einen weiteren Container-Neustart
        ("failed (8/3)"). Dieser Schluessel haelt den Agenten in Ruhe, bis er
        ablaeuft oder ein erzwungener Sync ihn loescht.
        """
        return f"mc:agent:{agent_id}:model-sync-giveup"

    @staticmethod
    def agent_recreate_fails(agent_id: str) -> str:
        return f"mc:agent:{agent_id}:recreate-fails"

    # ── Provider Model Catalog ───────────────────────────────────────────
    # One key per discovery target (protocol, or "openai:<runtime-slug>") so a
    # single unreachable provider never invalidates everyone else's cache.
    @staticmethod
    def model_catalog_provider(provider_key: str) -> str:
        return f"mc:model-catalog:{provider_key}"

    # Background check (services/model_catalog_check.py). Same shape as the CLI
    # update check: one lock so only one worker probes per tick, plus one
    # long-lived "already told the operator" key per provider+model so a new
    # model is announced ONCE — not on every tick and not again after a
    # backend restart.
    @staticmethod
    def model_catalog_check_lock() -> str:
        return "mc:model-catalog:check-lock"

    @staticmethod
    def model_catalog_notified(provider_key: str, model_id: str) -> str:
        return f"mc:model-catalog:notified:{provider_key}:{model_id}"

    # ── Local Model Registry ─────────────────────────────────────────────
    # Same shape as the provider catalog above: one lock so only one worker
    # refreshes per tick, plus one long-lived "already told the operator" key
    # per recipe slug so a new local model is announced ONCE.
    @staticmethod
    def local_registry_check_lock() -> str:
        return "mc:local-registry:check-lock"

    @staticmethod
    def local_registry_notified(slug: str) -> str:
        return f"mc:local-registry:notified:{slug}"

    # ── CLI Tool Update Check ────────────────────────────────────────────
    @staticmethod
    def cli_update_check_lock() -> str:
        return "mc:cli:check-lock"

    @staticmethod
    def cli_versions_cache() -> str:
        return "mc:cli:versions"

    @staticmethod
    def cli_update_notified(tool: str, version: str) -> str:
        return f"mc:cli:notified:{tool}:{version}"

    # ── CLI Tool Update Orchestration (Task 6) ───────────────────────────
    @staticmethod
    def cli_update_lock() -> str:
        return "mc:cli:update-lock"

    @staticmethod
    def cli_update_progress() -> str:
        return "mc:cli:update-progress"
