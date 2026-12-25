import os
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    # Database
    database_url: str = "postgresql+asyncpg://mc:password@localhost:5432/mission_control"
    # Pool exhaustion guard (incident 2026-09-14: 29/30 connections pinned in
    # open transactions → whole API unresponsive). pool_timeout bounds how
    # long a request WAITS for a free connection before failing fast (503)
    # instead of piling up behind a leak. 5s ≫ any healthy checkout wait
    # (see database.py docstring for the sizing math), ≪ the 8s client
    # timeout observed during the incident.
    db_pool_timeout: float = 5.0
    # Observability: a request whose session holds a pool connection longer
    # than this is logged with endpoint + duration at return time — the
    # "old transactions are a leak" signature, visible without psql.
    db_session_hold_warn_seconds: float = 10.0

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Auth
    auth_mode: str = "local"
    local_auth_token: str = "dev-token"

    # Phase 29 (ADR-039): gateway_url, openclaw_ws_url, openclaw_token removed.
    # MC no longer dials an OpenClaw Gateway. OPENCLAW_WS_URL / OPENCLAW_TOKEN
    # in `.env` are now ignored (BaseSettings `extra="ignore"` keeps them inert).

    # Budget warnings (cost_collector) — thresholds on model_usage_events.
    # cost_usd is a list-price equivalent (subscription plans don't bill per
    # token); the warnings catch runaway consumption, not an invoice.
    # Env: BUDGET_DAILY_WARNING_TOKENS / BUDGET_MONTHLY_WARNING_USD.
    budget_daily_warning_tokens: int = 400_000_000
    budget_monthly_warning_usd: float = 10_000.0

    # JWT Auth
    jwt_secret_key: str = "change-me-in-production"
    # Login lifetime: 7 days (was 8 h). Safe since a password change signs out
    # every other session. Env JWT_ACCESS_TOKEN_EXPIRE_MINUTES overrides it;
    # keep the compose default in docker-compose.yml in step.
    jwt_access_token_expire_minutes: int = 10080

    # Stream auth (services/stream_tickets.py). SSE/WebSocket connections
    # authenticate with a short-lived single-use ticket (?ticket=…), never with
    # the login JWT in the URL — URLs end up in proxy/access/error logs.
    # Env: STREAM_TICKET_TTL_SECONDS.
    stream_ticket_ttl_seconds: int = 60
    # Transition switch: accept the login JWT as ?token=… again (the old,
    # log-leaking way) for clients that predate stream tickets. OFF by
    # default; only turn it on temporarily for an outdated custom client, and
    # plan to drop it in a later release. Env: ALLOW_QUERY_TOKEN_AUTH=true.
    allow_query_token_auth: bool = False

    # Discord
    discord_webhook_ops: str = ""
    # Fallback only — a token saved in the MC vault wins (effective_secret).
    discord_bot_token: str = ""
    # Phase 29 (ADR-039) — Discord guild + category previously lived on the
    # legacy `gateways` DB row. The new routers/discord.py (D-04) reads them
    # from env directly. The operator copies the live values from the gateway
    # row into .env (DISCORD_GUILD_ID=... / DISCORD_CATEGORY_ID=...). Defaults
    # are empty so D-14 (backend boots without OpenClaw env vars) stays
    # true even before the .env is updated.
    discord_guild_id: str = ""
    discord_category_id: str = ""
    # Alarm volume (services/discord_notify.py). Measured on the real 7-day
    # history: 27.7 alarms/day unfiltered, 7.0/day with a 30-minute
    # collection window, 5.7/day with 60 minutes. A longer window helps
    # noticeably, a longer repeat lock hardly at all — the repeats are far
    # apart anyway. Hence these defaults.
    discord_digest_window_seconds: int = 1800
    discord_dedup_ttl_seconds: int = 3600

    # Telegram Bot (direct API for approval buttons — operator command chat)
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Telegram team chat (P2.3): mirrors thread messages into their Telegram topic.
    # Default false → behaviour as today (no outgoing mirror), so the fleet
    # keeps running while the bridge is not fully built.
    telegram_team_chat_enabled: bool = False

    # ── Per-function channel toggles (channels settings page) ────────────
    # Default True: presence of credentials keeps deciding whether a function
    # actually sends (exactly today's behaviour) — the toggles let the
    # operator switch a CONFIGURED function off without deleting tokens.
    # Runtime-overridable from the app_settings store
    # (services/channel_config.py); env is the default, not the master.
    telegram_reports_enabled: bool = True
    telegram_approvals_enabled: bool = True
    slack_reports_enabled: bool = True
    slack_approvals_enabled: bool = True
    # Run 3 (metrics digest): once a day send four metrics (stale cards,
    # reviews routed to the lead, double dispatch/healer repeats, manual
    # status changes) as a report.
    daily_metrics_enabled: bool = True
    # UTC hour, NOT the operator's local time. There is currently no
    # time-zone setting in the system; the containers set no TZ and run on
    # UTC (review report N3). Hour 7 = 09:00 in the operator timezone in summer (UTC+2),
    # 08:00 in winter (UTC+1).
    daily_metrics_hour: int = 7
    # The operator's time zone (IANA name) — THE one setting for "the
    # operator's local time": scheduler cron triggers, chat quiet hours, the
    # waiting-timeout night pause, the briefing day and hour, the live-voice
    # budget day (unless voice_live_budget_tz is set), and the Insights days
    # when the browser sends no zone. Read through app.services.operator_time.
    # Env USAGE_TIMEZONE. docker-compose always passes it (default "UTC"), so
    # under compose only USAGE_TIMEZONE counts. Outside compose, TZ is used
    # only when USAGE_TIMEZONE is unset — set but empty means UTC, not TZ.
    # An unknown or empty name logs a warning at startup and becomes UTC.
    usage_timezone: str = Field(default_factory=lambda: os.environ.get("TZ") or "UTC")
    # Pilot #386 item 1: deliver status changes made from outside to the
    # working agent as a system comment. Default OFF.
    status_change_delivery_enabled: bool = False

    # Slack team chat (ADR-072). Deliberately the same pair as for Telegram:
    # one switch + one target. The two Slack TOKENS however do NOT live
    # here but encrypted in the `secrets` table (system token, ADR-033) —
    # see services/slack_client.py.
    slack_team_chat_enabled: bool = False
    # Default channel the team chat writes to: channel ID (C…) or #name.
    # One channel per project comes later; until then every thread lands as
    # its own Slack thread in this one channel. The bot must be a member
    # (`/invite @Mission Control`), otherwise Slack answers `not_in_channel`.
    slack_default_channel: str = ""
    # Reports channel (#mc-reports): channel ID (C…) or #name. Empty = the
    # Slack reports backend is off and reports keep going only through the
    # Telegram reports bot. Deliberately a SEPARATE channel, not the team
    # chat: reports are closing artifacts, not a conversation (services/
    # operator_reports.py). The bot must be a member.
    slack_reports_channel: str = ""
    # Size cap for files the operator sends to MC VIA SLACK (file ingest ->
    # references, ADR-053). The download buffers in the backend container's
    # RAM (5 GB VM), hence a deliberately small default — identical to the
    # references router's upload cap (25 MB).
    slack_file_ingest_max_bytes: int = 25 * 1024 * 1024
    # Approvals channel (for example #approvals): channel ID (C…) or #name. Empty = no
    # Slack approvals; the Telegram approval buttons keep working
    # independently (fan-out, services/operator_approvals.py). The bot must
    # be a member.
    slack_approvals_channel: str = ""

    # ── Channel switch for the team chat (ADR-072) ──────────────────────
    # Comma list of the active chat channels, e.g. "telegram", "slack" or
    # "telegram,slack" (several at once are explicitly allowed).
    # Empty (default) = no explicit choice → every registered channel may
    # run as long as its own switch is on; today that is exactly the
    # previous behaviour (Telegram still hangs off
    # TELEGRAM_TEAM_CHAT_ENABLED). A channel is silenced by not listing it
    # here — its code stays fully in place.
    chat_channels: str = ""

    # Telegram Reports Bot (separate — agent deliverables, no approval flow)
    # Second bot + chat so info delivery doesn't clutter the command chat.
    telegram_reports_bot_token: str = ""
    telegram_reports_chat_id: str = ""

    # ── Jarvis Telegram-Inbound (ADR-061) ────────────────────────────────
    # Feature gate for mobile Jarvis: text + voice messages from the operator
    # chat are answered by the JarvisBrain (OpenAI function calling).
    # Default false → behaviour exactly as today (approval URL buttons only).
    # Active only when JARVIS_TELEGRAM_ENABLED=true AND openai_api_key is set.
    jarvis_telegram_enabled: bool = False
    # OpenAI key for the text brain + voice message transcription.
    # Only the FALLBACK: services read it via secrets_helper.effective_secret
    # ("openai_api_key"), where a key saved in the MC vault wins (ADR-093).
    openai_api_key: str = ""
    # ── Live voice in the chat (ADR-091, draft) ──────────────────────────
    # The chat's agent gets "ears and a mouth": the browser talks WebRTC
    # straight to OpenAI Realtime with a short-lived client secret the backend
    # mints from openai_api_key above (the key itself never leaves the
    # backend). Off by default — the mic button only appears when this is true
    # AND openai_api_key is set. Needs the compose mapping for backend AND
    # mc-worker (same Settings class in both).
    voice_live_enabled: bool = False
    # ADR-115 PR 2: the Jarvis call type (the navigation mic talks to MC
    # itself and reads it). Off by default; needs voice_live_enabled too.
    voice_jarvis_enabled: bool = False
    # What the Jarvis voice calls itself — a setting, never a name in code.
    voice_jarvis_name: str = "Jarvis"
    voice_live_model: str = "gpt-realtime-2.1"
    voice_live_voice: str = "marin"
    # Cost and brakes (voice PR 6). Prices in USD per 1M tokens of
    # voice_live_model; MC computes each call's cost from the usage OpenAI
    # reports (services/voice_live_usage.py). Audio in/out and cached input:
    # OpenAI price list for gpt-realtime-2.1, checked 14.10.2026 (text out is
    # 24, not gpt-realtime's 16) — override via env when OpenAI changes prices.
    voice_live_price_audio_in_per_m: float = 32.0
    voice_live_price_audio_out_per_m: float = 64.0
    voice_live_price_cached_in_per_m: float = 0.40
    voice_live_price_text_in_per_m: float = 4.0
    voice_live_price_text_out_per_m: float = 24.0
    # Hang up after this long with nobody speaking (operator nor voice); a
    # soft tone + notice voice_live_idle_warn_s before.
    voice_live_idle_hangup_s: int = 120
    voice_live_idle_warn_s: int = 15
    # Max length of one call. The browser hangs up; MC refuses the call's
    # tools afterwards and hangs up at OpenAI itself when it knows the call id.
    voice_live_max_call_s: int = 1200
    # Daily budget in USD across all calls; reached = new calls are refused
    # and a running call hangs up. Resets at local midnight in
    # voice_live_budget_tz. 0 = no budget.
    voice_live_daily_budget_usd: float = 5.0
    # Empty = the operator's zone (usage_timezone). Set only to count the
    # voice budget day in a different zone.
    voice_live_budget_tz: str = ""
    # Chat model for the text brain (conservative default, surely exists).
    jarvis_text_model: str = "gpt-4o-mini"
    # Transcription model for Telegram voice notes (ogg/opus directly).
    jarvis_stt_model: str = "gpt-4o-mini-transcribe"
    # Local/own STT endpoint (OpenAI-compatible, e.g. Parakeet v3 via
    # scripts/stt-server on the host). Set -> voice messages are transcribed
    # HERE instead of in the OpenAI cloud, and NO openai_api_key is needed.
    # Example: http://host.docker.internal:8585/v1
    stt_base_url: str = ""
    # Model name for the stt_base_url endpoint (the server decides what it
    # does with it; empty -> jarvis_stt_model). Only relevant with stt_base_url.
    stt_model: str = ""
    # Which speech-to-text the CHANNEL voice notes (Telegram, Slack) use.
    # "local" -> only stt_base_url, never the cloud; "cloud" -> the OpenAI
    # cloud with the OpenAI key, even when stt_base_url is set. Empty = the
    # old behaviour (stt_base_url set -> local, else cloud when a key exists)
    # kept for installs that never set this; it logs once which one it chose
    # (ADR-120). The chat microphone does not read this: it uses
    # dictation_provider below and never the cloud.
    stt_provider: str = ""
    # Dictation in the chat composer (ADR-120). One entry of the provider
    # register in services/dictation; "local" = stt_base_url above. A name
    # that is not registered is refused, never replaced.
    dictation_provider: str = "local"
    # Hard limits per recording, checked before the provider is asked.
    dictation_max_bytes: int = 12 * 1024 * 1024
    dictation_max_seconds: int = 600
    # ElevenLabs as a dictation provider (chosen per device in Settings, never
    # a fall-back). The key is the secret "elevenlabs_api_key" and stays in
    # the backend: the browser gets a single-use token and streams to the
    # realtime address below. Both addresses are settings so a test or a
    # region (EU/US residency) can point elsewhere.
    elevenlabs_api_base: str = "https://api.elevenlabs.io"
    elevenlabs_realtime_url: str = "wss://api.elevenlabs.io/v1/speech-to-text/realtime"
    # Single-use tokens one person may ask for per minute (one per dictation,
    # one more after a lost connection).
    dictation_live_tokens_per_minute: int = 10
    # Smoothing of the dictated text by the local model (ADR-120). A hard
    # off-switch for the whole install; the user's own switch lives in Settings.
    dictation_cleanup_enabled: bool = True
    # Time the model gets: short texts (up to 50 words), longer texts.
    dictation_cleanup_timeout_s: float = 4.0
    dictation_cleanup_timeout_long_s: float = 6.0
    dictation_cleanup_max_chars: int = 4000
    # Reading an answer aloud in the chat (ADR-120). Local speech service
    # (scripts/tts-server on the host), OpenAI-shaped, e.g.
    # http://host.docker.internal:<TTS_PORT>/v1. Empty = reading aloud is off; it
    # never falls back to another voice or to a cloud service.
    tts_base_url: str = ""
    # One entry of the provider register in services/speech. A name that is not
    # registered is refused, never replaced.
    speech_provider: str = "local"
    # Longest text that is SPOKEN (after code, tables and markup are left out),
    # and the longest Markdown source taken in at all.
    speech_max_chars: int = 6000
    speech_max_input_chars: int = 60000
    # Seconds the service gets to make the audio (about 0.02 s per second of speech).
    speech_timeout_s: int = 60
    # Jarvis agent PBKDF2 token — the brain runs tool calls through the
    # agent-scoped API path (no auth bypass), the same token as the
    # voice_worker. Empty → inbound stays inactive.
    jarvis_agent_token: str = ""
    # Internal backend URL the mc_client uses for self-calls (the brain runs
    # INSIDE the backend container). Default: localhost:8000.
    mc_backend_url: str = "http://localhost:8000"

    # ── Jarvis Intelligence (ADR-062) ────────────────────────────────────
    # Frontier model for ask_frontier + the morning briefing (heavy
    # analysis/planning). Empty → jarvis_core.frontier.DEFAULT_FRONTIER_MODEL.
    jarvis_frontier_model: str = ""
    # Separate gate for the ask_frontier TOOL (default off — every call costs
    # per request). Off → the tool is offered in no channel schema. The
    # morning briefing (jarvis_briefing_enabled) is independent of it.
    jarvis_frontier_enabled: bool = False
    # Daily LLM-generated morning briefing as a vault note. Default off;
    # active only with JARVIS_BRIEFING_ENABLED=true AND OPENAI_API_KEY set.
    jarvis_briefing_enabled: bool = False
    # Time ("HH:MM", operator's local time) the briefing is generated at.
    jarvis_briefing_hour: str = "06:30"

    # MC Base URL (externally reachable, for Telegram URL buttons)
    mc_base_url: str = "http://localhost"

    # ── Web search (SearXNG) ─────────────────────────────────────────────
    # GET /api/v1/search, `mc search` and the MCP tool `web_search` proxy to
    # this SearXNG address (routers/search.py). Default = MC's own optional
    # engine (`docker compose --profile search up -d searxng`). Point it at
    # any other SearXNG with the JSON format enabled; empty = search off.
    search_url: str = "http://searxng:8080"
    # Seconds the backend waits for the engine before answering 504.
    search_timeout_s: float = 10.0
    # Searches per minute: per caller (one agent / one user) and for all
    # callers together. Over the limit -> 429 (the mc CLI does not retry a
    # 4xx). Protects the public engines behind SearXNG — and the operator's
    # IP — from a looping agent. 0 = no limit.
    search_rate_per_min: int = 20
    search_rate_global_per_min: int = 60

    # Base URL for the mc-node-agent install one-liner (POST
    # /api/v1/nodes/pairing-codes) — deliberately separate from
    # phone_test_url(): that helper hardcodes an http:// scheme when
    # PUBLIC_HOST is set, which is wrong for a box that's only reachable via
    # https (e.g. a Tailscale cert, the operator's actual setup). Empty (default)
    # falls back to mc_base_url unchanged — never silently downgrades a
    # configured https URL to http. Set MC_NODE_AGENT_BASE_URL explicitly
    # when it needs to differ from mc_base_url.
    mc_node_agent_base_url: str = ""

    # Operator display name — how agents address the human behind MC.
    # Rendered into SOUL.md/USER.md templates. Set OPERATOR_NAME in .env.
    operator_name: str = "Operator"

    # MC home root — the host's $HOME. The backend container sets HOME_HOST to
    # the host $HOME and bind-mounts ${HOME}/.mc:${HOME}/.mc 1:1, so
    # MC_HOME = home_host/.mc resolves identically in container and on the host.
    # Default = the running user's home → portable / self-hostable (no
    # hardcoded host path). A deployer sets HOME_HOST only when the container
    # HOME differs from the host HOME. pydantic-settings reads the HOME_HOST env var.
    home_host: str = str(Path.home())

    # macOS host login used for SSH-into-host / launchctl GUI-domain calls
    # (Boss-Host bridge, host-agent lifecycle). Empty = derive from the
    # HOME_HOST basename (macOS convention: /Users/<login> is owned by that
    # login). Override via HOST_SSH_USER if the SSH login differs.
    host_ssh_user: str = ""

    # Externally reachable host (Tailscale IP / LAN / DNS) for phone-test deep
    # links + additional CORS origins. Replaces hardcoded IPs in product code.
    # pydantic-settings reads PUBLIC_HOST / EXTRA_CORS_ORIGINS env vars.
    public_host: str = ""
    extra_cors_origins: str = ""  # comma-separated list of additional origins
    # Fleet-wide driver default for the omp harness (ADR-084): "acp" gives
    # EVERY omp agent the ACP protocol path — harness property, never a name
    # list (ADR-081's OMP_ACP_AGENT_SLUGS is gone). "native" is the global
    # escape hatch: one knob, whole fleet, back to the bridge's TUI driver.
    omp_driver_default: str = "acp"  # acp | native
    # Recovery Tier 2 (process restart) opt-out for host agents whose bridge
    # runs a driver the backend cannot observe (deployment config). Docker
    # omp agents are skipped implicitly via their harness (ADR-084) — a
    # restart kills the running ACP turn: measured 2026-09-14, PR #574.
    recovery_tier2_skip_agent_slugs: str = ""

    # Which driver the host-side hermes bridge runs (scripts/hermes-bridge.py).
    # "native" (default) = the bridge drives a hermes TUI in tmux and the
    # Sessions page has no chat for it at all; "acp" = the bridge runs the ACP
    # chat daemon and the Sessions chat becomes Hermes' ONLY interface
    # (docs/specs/chat-over-acp.md). Read by acp_chat_transport.headless_chat_kind
    # — deployment config, the host-side counterpart to OMP_DRIVER_DEFAULT.
    hermes_driver: str = "native"  # native | acp

    # Secrets encryption (Fernet key for MC-managed secrets)
    secrets_encryption_key: str = ""

    # Shared secret for GET /api/v1/internal/bootstrap (PR #404 Rex review,
    # HIGH finding): that endpoint hands agent containers their vault tokens
    # (MC_AGENT_TOKEN, GH_TOKEN, provider keys) in plaintext on every
    # startup — it must not be reachable by anyone who can just guess an
    # agent name. Checked in routers/internal.py via secrets.compare_digest
    # against an `Authorization: Bearer <token>` header. Empty (dev/test
    # default) keeps today's open behavior for local development;
    # validate_boot_secrets() below refuses to boot in production without it.
    internal_bootstrap_secret: str = ""

    # Subagent dispatch (chat_send_isolated instead of chat_send for workers)
    # Kill-switch: USE_SUBAGENT_DISPATCH=false in .env → immediate legacy mode
    use_subagent_dispatch: bool = True

    # Reflection requirement before task completion (Boss autonomy overhaul 2026-04-11)
    # True = last own comment before status=review/done must be comment_type=reflection
    # Enabled in Phase E (2026-04-12) after the worker SOUL audit
    enforce_reflection: bool = True

    # Notice-only escalations (2026-09-21): dispatch_escalation, lead_escalation,
    # review_stuck and dependency_zombie are watchdog STOERUNGSMELDUNGEN, not
    # operator decisions — 77 of 92 approvals in 30 days went unanswered
    # because these auto-supersede the moment the card leaves the
    # triggering state. True = raise a passive operator.notice + report
    # instead of an Approval yes/no question.
    notice_only_escalations_enabled: bool = True

    # Memory-System / Embeddings (Phase 3, 2026-04-11)
    # Any OpenAI-compatible /v1/embeddings endpoint (LM Studio, llama.cpp,
    # vLLM, ...). Empty = "not configured": memory inserts are saved without a
    # vector and NO network call is attempted. The old placeholder default
    # (192.0.2.10, TEST-NET) made every fresh install hammer a blackhole on
    # each memory insert — the exact SYN_SENT pile-up class documented in the
    # 2026-08 socket-congestion incident.
    spark_embedding_url: str = ""
    spark_embedding_model: str = "text-embedding-nomic-embed-text-v1.5"
    spark_embedding_timeout: float = 15.0
    # Spark DGX vLLM — LLM completion endpoint
    spark_llm_url: str = "http://192.0.2.10:8000/v1"
    # NOTE: spark_llm_model is a fallback only. The authoritative model
    # identifier is the ``model_identifier`` column on the matching ``runtimes``
    # row, resolved at call time via ``services.runtime_model_resolver``.
    # Callers (spark_client) auto-detect recipe swaps via
    # the resolver and fall back to this value only if the resolver fails.
    spark_llm_model: str = "Qwen/Qwen3.6-35B-A3B-FP8"
    # ── MC's own AI functions: which provider serves them ────────────────
    # Three layers, in override order: these env defaults -> app_settings rows
    # (Settings -> AI providers) -> secrets for the auth material. See
    # services/ai_provider_config.py; the allowlist there is the security
    # boundary. Empty string = "inherit the function's legacy source", so a
    # plain .env install behaves exactly as before this was configurable.
    ai_embeddings_provider: str = "spark"
    ai_embeddings_url: str = ""      # "" -> spark_embedding_url (self-hosted arm)
    ai_embeddings_model: str = ""    # "" -> spark_embedding_model (self-hosted arm)
    # Cloud arm for embeddings: any OpenAI-compatible hosted /v1/embeddings
    # (Together, DeepInfra, Fireworks, ... — pick one that serves the SAME
    # model family as the stored vectors). No default: a cloud endpoint is
    # always an explicit operator decision. Key: secret "embeddings_cloud_api_key".
    ai_embeddings_cloud_url: str = ""
    ai_embeddings_cloud_model: str = ""
    ai_insights_provider: str = "spark"
    ai_insights_model: str = ""      # "" -> runtime resolver (spark) / provider default
    # Ollama Cloud (ollama.com) — the ONLY Ollama MC talks to by default. Local
    # Ollama on a Mac is deliberately not a provider option here. Insights-only:
    # ollama.com hosts chat models but NO embedding models and no OpenAI-compat
    # /v1/embeddings path (verified 2026-08-19), so it is not an embeddings arm.
    ollama_cloud_url: str = "https://ollama.com"
    ollama_cloud_insights_model: str = "qwen3-coder:480b-cloud"

    # Qdrant: service name on the Docker network
    qdrant_host: str = "qdrant"
    qdrant_port: int = 6333
    # Key the search database asks for (QDRANT_API_KEY in .env, made by setup.sh).
    # A SecretStr, so it never shows in a repr, a dump or a log line. Empty = send
    # none (only right for a database started without a key).
    qdrant_api_key: SecretStr = SecretStr("")

    # Phase 5 MSY-02: cosine similarity threshold for MERGE badge
    # Plan 05-05 consumes this in _find_merge_candidate; tunable post-soak.
    memory_merge_threshold: float = 0.9

    # Phase 5 MSY-04: embedding retry loop tick interval (seconds).
    # EmbeddingRetryLoop._run_loop awakens every N seconds to drain the
    # mc:embeddings:retry Redis LIST. Tests override to 99999 (conftest.py)
    # so the loop never auto-fires; tests call _drain_once() directly.
    embedding_retry_interval: int = 60

    # Operational Controls
    enforce_dispatch_attempt_id: bool = True  # Phase B: active — hard 409 on missing/wrong header

    # Proof gate ("Beweis-Tor", services/proof_gate.py): a card carrying a PR
    # only reaches review/done when the PR exists, the reported SHA is the
    # remote head, CI is green, a commit followed the last change request and
    # a named reviewer commented himself. off | warn | enforce. warn = log +
    # card comment + task.proof_gate event, transition allowed; enforce = 422.
    proof_gate_mode: str = "warn"
    # ISO date (e.g. 2026-10-27). While proof_gate_mode=warn, the gate switches
    # to enforce from this date on by itself, without a second deploy.
    # Empty = stay in warn until the mode is changed.
    proof_gate_enforce_after: str = ""
    # ...but only once the gate has checked at least this many transitions
    # (task.proof_gate events). A date alone is no sample at 1-2 finishes a
    # week. 0 = flip on the date alone.
    proof_gate_enforce_min_checks: int = 15

    # Pre-Dispatch Gating (Phase 1 Systemic Orchestration)
    # False = legacy: dispatch_phase ignored, tasks dispatch immediately
    # True = tasks with dispatch_phase="planning" are NOT auto-dispatched
    enable_dispatch_gating: bool = False

    # ADR-085 §4/§5 (head per job, quiet mode): a task created from the UI/API
    # WITHOUT an agent is no longer auto-assigned to the board lead (which
    # prepared its repo workspace and queued the card for it — the old fleet
    # path). None (default, also an empty env value) = follow the head
    # launcher: held back only while heads_enabled is on, so an installation
    # without heads keeps the lead path (ADR-085 "Open source / existing
    # installations"). False = always leave the card unassigned in the inbox
    # until the operator assigns it or a head picks the job up. True = always
    # legacy lead-first auto-assign. Explicit assignments, agent-created tasks
    # (lead delegation, voice agent), scheduler and loop tasks are not
    # affected. Read it through lead_auto_assign_effective().
    lead_auto_assign_new_tasks: bool | None = None

    @field_validator("usage_timezone", mode="after")
    @classmethod
    def _valid_operator_zone(cls, v: str) -> str:
        """An unknown or empty zone name becomes UTC, with a warning — a typo
        in the env must not stop the backend or shift schedules silently."""
        from zoneinfo import ZoneInfo

        name = (v or "").strip()
        if not name:
            return "UTC"
        try:
            ZoneInfo(name)
        except Exception:  # noqa: BLE001
            import logging

            logging.getLogger("mc.config").warning(
                "USAGE_TIMEZONE %r is not a known IANA zone — using UTC", name
            )
            return "UTC"
        return name

    @field_validator("lead_auto_assign_new_tasks", mode="before")
    @classmethod
    def _empty_means_unset(cls, v):
        if isinstance(v, str) and not v.strip():
            return None
        return v

    def lead_auto_assign_effective(self) -> bool:
        """ADR-085: an explicit value wins; unset follows heads_enabled."""
        if self.lead_auto_assign_new_tasks is not None:
            return self.lead_auto_assign_new_tasks
        return not self.heads_enabled

    # Bauplan Lauf 2 Teil 2-4 (21.09.2026): Guard 3's turn-signal check
    # (agent.status == "working" + fresh heartbeat) applies to ANY
    # poll-based runtime, not just cli-bridge — 60/80 Hand-Starts traced to
    # a host agent's turn being invisible to Guard 3. True = new behaviour
    # (default). False = legacy: only cli-bridge is turn-gated, host/other
    # runtimes dispatch even mid-turn (pre-Lauf-2 behaviour) — rollback path,
    # flag + backend restart, no code change needed.
    host_turn_signal_enabled: bool = True

    # Promote Orchestrator (Phase 4A)
    # False = planned tasks stay put until manually promoted
    # True = system makes auto-promote/approval/wait decisions every 30s
    enable_promote_orchestrator: bool = False

    # Structured Intake (Phase 2)
    # False = only the existing text box, new intake fields are ignored
    # True = Quick Mode + Structured Mode active, planning brief for the board lead
    structured_intake_enabled: bool = False

    # MC's own chat record (ADR-103). False = nothing is written to or read
    # from chats / chat_sessions / chat_events; the chat runs exactly as
    # before. Env CHAT_RECORD_ENABLED. Way back: false + truncate the tables.
    chat_record_enabled: bool = False
    # Chats slice S2: with the record on, ``/new`` / ``/clear`` on a headless
    # omp agent opens a FURTHER chat (201 ``newChat``) instead of a fresh
    # session in the agent's own chat. Off until the chat view follows
    # ``newChat`` (opens ``?chat=`` and sends its ``chatId``) — before that
    # the operator could not reach the new chat. Env CHAT_RECORD_NEW_AS_CHAT.
    chat_record_new_as_chat: bool = False
    # How often the background services sweep every agent's session files
    # into the record (services/chat_record_import.ChatRecordSync). The live
    # sink only writes while somebody has the chat open; this covers the
    # rest. Unchanged files cost one stat each. Idles while the flag is off.
    chat_record_import_interval: int = 600

    # The chat core (ADR-117): who turns the chat journals into entries.
    # "off" = no journal is read. "shadow" = the ingester fills a second
    # database schema (chat_shadow) nobody sees; the record stays as it is.
    # "on" = it writes the record, for the sessions that are handed over to it
    # (chat_sessions.writer = "core"). Needs CHAT_RECORD_ENABLED. Env
    # CHAT_CORE_MODE. Goes 30 days after the switch (ADR-117 §10).
    chat_core_mode: Literal["off", "shadow", "on"] = "off"
    # A place per chat (ADR-121): new chats get a place of their own. Env
    # PLACES_PER_CHAT; the manager (services/places.py) runs only while it is
    # on, except that its first round turns off what is still on.
    places_per_chat: bool = False
    # Seconds between the place manager's rounds (reconcile, quiet clock),
    # in the background-services process. Env PLACES_INTERVAL; 0 = no loop.
    places_interval: int = 60
    # Do the omp agents write a chat journal (docs/specs/chat-journal.md)?
    # Env OMP_ACP_CHAT_JOURNAL. The containers read the same line of .env
    # themselves (compose_renderer); MC needs the value for sealed places,
    # whose environment takes no ${...}. What each combination with
    # chat_core_mode means: docs/setup/chat-core.md.
    omp_acp_chat_journal: bool = False
    # How many chats beside its own an omp agent keeps open at once. Empty =
    # the chat daemon's own number (acp_chat_pool.DEFAULT_MAX_OPEN). Env
    # OMP_ACP_CHAT_MAX_OPEN; MC needs it for sealed places, as above.
    omp_acp_chat_max_open: str = ""

    # Knowledge in one place, slice 1 (ADR-104). False = no folder under
    # ~/.mc/knowledge is made, the index stays empty and /api/v1/knowledge-root
    # answers 404. Env KNOWLEDGE_ROOT_ENABLED. Way back: false + truncate
    # knowledge_entries (the files stay; delete ~/.mc/knowledge by hand).
    knowledge_root_enabled: bool = False

    # Legacy board_memory table (clean-up stage 2, PR B). False = no new rows
    # and no API edits or deletes; the API answers 410 on writes, background
    # writers skip (auto lessons, weekly review, daily report are then not
    # recorded anywhere). Background maintenance flags on existing rows still
    # update. Reading stays, the rows stay. Env BOARD_MEMORY_WRITE_ENABLED. Way back: true + restart
    # backend and worker (services/board_memory_gate.py).
    board_memory_write_enabled: bool = False
    # How often the background services sweep the knowledge root, the vault
    # and the skills folder into the index (services/knowledge_import.py).
    # Unchanged files cost one stat each. Idles while the flag is off.
    knowledge_root_sync_interval: int = 300

    # App
    environment: str = "development"
    # Matches the public release tag (CHANGELOG.md / GitHub Releases).
    # Release process: bump here + pyproject.toml + CHANGELOG, then tag.
    # Set at image build time (release.yml passes the tag as APP_VERSION, the
    # backend Dockerfile turns it into an env var). Local and edge builds are
    # "dev" — not a version number, so the update check never flags them.
    app_version: str = "dev"
    # Fallback working directory for tasks WITHOUT project context.
    # Primarily dispatch.py uses project.workspace_path (via default_project_id on board).
    # mc_repo_path only kicks in when there is no project and no agent workspace.
    # Default derives from the host home (HOME_HOST in Docker) — override via
    # MC_REPO_PATH env var (setup.sh writes the actual checkout path).
    mc_repo_path: str = str(
        Path(os.environ.get("HOME_HOST", str(Path.home())))
        / "Workspace" / "Projects" / "mission-control"
    )
    # Absolute HOST path of the checkout whose docker/ folder the backend
    # writes to (docker-compose.yml mounts <compose project dir>/docker at
    # MC_REPO_PATH/docker). Empty = MC_REPO_PATH is that host path itself (one
    # checkout — the setup.sh default). Set it when the stack runs from a
    # different checkout than MC_REPO_PATH names (a deploy worktree): bind
    # sources the backend renders for the docker daemon — the egress guard's
    # bindings folder (ADR-114) — then name this checkout, absolute, so the
    # backend's compose calls and the host's (start-all.sh) agree.
    mc_repo_host_path: str = ""
    # The stable host-agent checkout (docker/shared/ensure-checkout.sh,
    # MC_CHECKOUT_PATH) — the lead host agent's working directory. Its Claude
    # Code project dir is the ONLY place the token harvester books on the lead
    # agent; every other ~/.claude/projects dir is the operator's own sessions.
    # Empty = the script's default, <HOME_HOST>/.mc/checkouts/mission-control,
    # resolved at call time (token_harvester.lead_checkout_path).
    mc_checkout_path: str = ""

    # ── Disk space ────────────────────────────────────────────────────────
    # Build preflight: a build only starts when at least this many GB are
    # free. On 2026-09-16 the disk ran full (75.8 GB Docker build cache,
    # which Docker never cleans up by itself); `docker compose up --build`
    # died mid layer write with a raw "no space left on device".
    # The shell side reads THE SAME variable (docker/shared/disk-preflight.sh)
    # from the environment or .env — one place, two languages.
    build_min_free_gb: int = 15
    # Upper limit the build cache is trimmed back to AFTER a successful build
    # (`docker builder prune --keep-storage`). Without it the cache is
    # unbounded — that is exactly what the 75.8 GB were.
    build_cache_keep_gb: int = 20
    # Watchdog: from this usage on it reports. REPORTS ONLY — nothing is ever
    # deleted and no status is ever changed. 95 % is the early warning
    # BEFORE the emergency, not the emergency itself.
    disk_watchdog_percent: int = 95

    # ── Update drain (ADR-094 §7) ─────────────────────────────────────────
    # Manual drain switch: while true, the Docker gateway
    # (services/docker_gateway.py) refuses every call that creates, replaces,
    # starts, restarts or removes a container and answers "deferred". Off by
    # default; the self-update API adds the Postgres drain next to it.
    mc_update_drain: bool = False
    # Self-update from Settings (ADR-094). Feature switch: the update API
    # answers 404 (code update_disabled) until the button has passed its
    # acceptance on test machines (ADR-094 decision 13). Env MC_SELF_UPDATE_ENABLED.
    mc_self_update_enabled: bool = False
    # "deploy" = an install updated only through its deploy procedure
    # (ADR-092): no button, every update route answers 409 (code
    # update_managed), and so does the bridge door. Env MC_UPDATE_MANAGED.
    mc_update_managed: str = ""
    # Token of the bridge's update door (header X-MC-Update-Token). Empty =
    # <home_host>/.mc/secrets/mc-update.token, the file the bridge created —
    # the backend reads it through the ~/.mc mount. Deliberately no token
    # value in the environment (ADR-094 decision 6). Env MC_UPDATE_TOKEN_FILE.
    mc_update_token_file: str = ""

    # Free-Code Agent: base directory for task isolation (worktrees or plain workspaces)
    # In the container: /home/mcuser/free-code-projects (mounted from the host,
    # see docker-compose.override.example.yml)
    free_code_projects_path: str = "/home/mcuser/free-code-projects"

    # Free-Code Bridge: HTTP endpoint on the host (outside Docker)
    free_code_bridge_url: str = "http://host.docker.internal:18792"
    # Shared secret for that helper (header X-MC-Bridge-Token, see
    # app/services/cli_bridge_auth.py). Empty = read the helper's token file:
    # cli_bridge_token_file, or <home_host>/.mc/secrets/cli-bridge.token when
    # that is empty too. Env: CLI_BRIDGE_TOKEN / CLI_BRIDGE_TOKEN_FILE.
    cli_bridge_token: str = ""
    cli_bridge_token_file: str = ""

    # Free-Code path mapping: Docker path → host path (for bridge requests)
    # Multiple mappings as a semicolon-separated list: "docker_path:host_path;..."
    # Order: longest paths first for correct replacement.
    # Default derives from the host home — override via FREE_CODE_PATH_MAPPINGS.
    free_code_path_mappings: str = (
        "/home/mcuser/free-code-projects:"
        + str(Path(os.environ.get("HOME_HOST", str(Path.home()))) / "FreeCode" / "projects")
    )

    # SSE keepalive interval (seconds)
    sse_ping_interval: int = 15

    # Agent token settings
    agent_token_iterations: int = 200_000

    # Intelligence Service
    ollama_url: str = "http://host.docker.internal:11434"
    intelligence_interval: int = 600  # 10 minutes — MEM-05 reduces overlap risk

    # Runtime & Model Management v1 (ADR-054) — background /v1/models probing.
    runtime_watcher_enabled: bool = True
    # Seconds between probe ticks. 30 since 2026-10-20 (operator decision; was
    # 90; ADR-054 amendment): an engine that dies is declared at the next
    # probe (ADR-096 §11.2), so the tick (plus the tick's own run time) is the
    # detection time. What was meant in seconds keeps its old wall-clock value
    # (runtime_watcher STATE_TTL_FLOOR / FAIL_COUNT_TTL_FLOOR /
    # DEATH_CHECK_WINDOW_S, runtime_propagation SYNC_RETRY_SPACING); the alarm
    # threshold stays 3 probes (UNREACHABLE_EVENT_THRESHOLD). The containers
    # do not read .env for this (no line in docker-compose.yml): going back
    # means a revert and a deploy.
    runtime_watcher_interval: int = 30

    # Runtimes-Buehne v2, PR 1 (docs/specs/runtimes-buehne-v2.md §6/§7) —
    # Prometheus token-counter poller feeding the card's heat strip.
    # 0 = poller disabled (RuntimePulse.start() no-ops).
    runtime_pulse_interval: int = 5
    # Box token ledger (services/runtime_token_ledger.py): how often the pulse
    # books the boxes' prompt/cached/generated counter deltas into the
    # durable hourly table that Insights reads. 0 = ledger off.
    runtime_token_flush_interval: int = 300

    # PR5 kill-switch: when the watcher sees a confirmed outage on a docker
    # engine whose host answers again (box rebooted, container gone), it makes
    # exactly ONE start attempt, rate-limited by a 15-min cooldown and giving
    # up after 2 consecutive failures. Set RUNTIME_AUTO_RECOVERY_ENABLED=false
    # to keep the engine strictly operator-started. Does NOT affect the
    # switch-grace state — planned switches stay silent either way.
    runtime_auto_recovery_enabled: bool = True

    # Engine death (ADR-096 §11, runtime_watcher._maybe_declare_death): an
    # engine whose row served its own answer and is gone without a stop intent
    # is declared dead — at once on connection refused (and at every later
    # refused probe up to 270 s into the outage), at the threshold of 3
    # otherwise (a timeout) — when its own anchor (node-agent / docker inspect /
    # handle check) confirms it exited. One runtime.unreachable with the cause
    # (severity error), status "failed" + reason on the card, one comment on
    # each task in progress (the work stays where it is). Restart stays the
    # box's autostart switch. Kill switch: back to the plain threshold alarm.
    runtime_engine_death_enabled: bool = True

    # Slot runtimes (ADR-078): at backend start every head box gets an
    # anchorless row ("<Box> :8000") its agents hang off, instead of the row
    # of a single recipe.
    #
    # This is the OFF switch for exactly this automation and so the
    # permanent way back: ``scripts/slot_rollback.py`` moves the agents back
    # and deletes the rows — but the next backend start would create them
    # again right away and move the agents again. With
    # ``SLOT_RUNTIMES_ENABLED=false`` in the ``.env`` the rollback stays
    # (review 05.09.2026, H2).
    #
    # OFF ONLY means: no new slot rows, no moving. Existing slot rows keep
    # working (the drift watcher follows them, the readiness gate applies) —
    # a switch must not take apart a running fleet, only stop creating new
    # things.
    slot_runtimes_enabled: bool = True

    # Pre-start memory prep wait (PR 10): after dropping the page cache and
    # lowering the watermark, prepare_for_runtime additionally waits up to
    # this long for MemAvailable to clear its threshold before handing
    # control back — see app/services/host_memory_prep.py. ~3 min matches the
    # live reboot test that motivated it.
    memory_prep_wait_timeout_seconds: int = 180

    # Pre-start memory prep wait, stability window (PR 10 follow-up): how
    # many CONSECUTIVE polls must clear the (watermark-adjusted) MemAvailable
    # threshold before the wait declares the box ready. A single crossing
    # was the original PR 10 behaviour; requiring a streak protects against
    # a reading that clears the bar once and then drops back (a container
    # mid-teardown, the dropper's own sync still catching up) — the same
    # premature-success shape as the bug this wait exists to prevent.
    memory_prep_stable_readings: int = 2

    # CLI Tool Updates — periodic check of installed vs. pinned vs. latest
    # upstream CLI tool versions (openclaude/claude/omp). 0 = disabled.
    cli_update_check_interval: int = 21600  # 6 hours

    # Provider Model Catalog — periodic background probe of the provider
    # catalogs + "a model you have no runtime for appeared" notification.
    # 0 = loop disabled entirely (the /models/catalog endpoint keeps working
    # lazily). Hourly: providers ship a new model a handful of times per YEAR,
    # so an hour of detection latency is irrelevant, while each tick costs one
    # HTTP round trip per provider. Anything faster buys nothing; anything
    # slower and the operator learns about a new model from the page again.
    model_catalog_check_interval: int = 3600  # 1 hour

    # Local Model Registry — curated catalogue of models/recipes for own GPU
    # boxes (services/local_registry.py). Comma-separated URLs; each must serve
    # a JSON ARRAY of recipe objects in the seed schema (config/local-recipes.json
    # is itself a valid payload). Empty (the default) means builtin seed only —
    # MC makes no outbound request for this feature at all.
    local_registry_sources: str = ""
    # 0 = background loop disabled (POST /local-registry/refresh keeps working).
    # Six hours: a curated registry gains an entry a handful of times per year,
    # and the operator has a button for the impatient case.
    local_registry_check_interval: int = 21600  # 6 hours

    # Lifecycle Safety Watchdog (ADR-046) — global kill-switch for the
    # silent-abort auto-block check (task_runner._check_stuck_in_progress).
    # The idle THRESHOLD stays per-agent in agents.dispatch_config
    # ("stuck_block_minutes", ADR-031 pattern); only the on/off lives here so
    # the whole check can be disabled fleet-wide without a redeploy of config.
    lifecycle_watchdog_enabled: bool = True

    # Poll orphan-run redispatch (Fix 2, 07.09.2026 incident). /agent/me/poll
    # must only report `working` while the acked run shows a LIVE signal:
    # a working-heartbeat (agent.last_task_activity_at) or a harvested model
    # event (ModelUsageEvent.ts) for the task, within this many seconds. An
    # acked in_progress task with NO fresher signal is treated as an orphaned
    # run (bridge died after ACK): ack_at cleared + fresh dispatch_attempt_id
    # so the next poll delivers new_task and the bridge starts a clean run.
    # 600 s default ≫ the 30 s heartbeat cadence + harvest lag.
    poll_orphan_run_threshold_seconds: int = 600

    # Stale thread messages (inbox nudges, live finding 2026-10-09). A system
    # notice older than this is never delivered by /me/poll or /me/inbox, so it
    # cannot wake an agent days later (the task state stays the source of
    # truth). A peer-agent message this old on a thread nobody works any more
    # is withheld until the card is reopened. Operator messages never expire.
    # See routers/agents._stale_kind.
    agent_message_stale_after_seconds: int = 86400

    # File Indexer — periodic walk of browsable ~/.mc roots into file_index.
    # Accelerator only (bytes always stream live). Tests override to 99999 so
    # the loop never auto-fires; they call run_once() directly.
    file_index_interval: int = 600

    # Host-agent provisioning autoload (onboarding wizard, 2026-07-10). When
    # False (default), host provisioning only STAGES plist/env/run.sh into
    # ~/.mc/agents/<slug>/ and returns the launchctl command for the operator
    # to run + verify manually. When True, provisioning also copies the plist
    # into ~/Library/LaunchAgents and runs `launchctl bootstrap`. Kept off by
    # default because loading a launchd job is an irreversible host action.
    host_agent_autoload_enabled: bool = False

    # Phase 3 — Claude-Process Recycler (MEM-01)
    # Global kill-switch. Per-agent override lives in agents.recycler_enabled.
    # See ADR-024 + .planning/phases/03-memory-leak-root-cause-fix/.
    agent_recycler_enabled: bool = True

    # CTX-02 (Phase 6) — Compaction kill-switch. When False, the watchdog
    # falls through without compacting (agents stall at token limit but no
    # forced session reset happens). Default True; flip to False via env var
    # CONTEXT_COMPACTION_ENABLED=false + `docker compose restart backend` for
    # rollback. See ADR-026 / Plan 06-04.
    context_compaction_enabled: bool = True

    # Phase 7 OBS-02: Obsidian view-only export interval (seconds).
    # ObsidianExportService walks board_memory every N seconds and renders
    # Markdown into ${HOME_HOST}/.mc/vault/. Tests override to 99999
    # (conftest.py) so the loop never auto-fires.
    obsidian_export_interval: int = 300

    # Phase 7 OBS-02 — Deprecated in M.2 (Vault is now Source of Truth).
    # Default False — obsidian_export does NOT run alongside the Vault
    # Migration + Watcher + Compactor. Set OBSIDIAN_EXPORT_ENABLED=true +
    # `docker compose restart backend` to re-enable for rollback only.
    obsidian_export_enabled: bool = False

    # Architecture E, part 1 (preparing a separate worker container, no
    # compose service in this PR): controls whether THIS process starts the
    # ~20 background services (scheduler, watchdog, task/loop/group runner,
    # intelligence, file indexer, embedding retry, runtime
    # watcher/pulse/schedule, CLI/model catalog/local registry checkers,
    # Telegram/Slack inbound pollers, gh monitor, vault watcher/compactor —
    # inventory see backend/app/worker.py + PR text).
    # Default True: without the env set nothing changes in today's
    # behaviour, everything keeps running in the API process. Set to false
    # (only relevant from part 2, when a separate worker container exists),
    # request-bound things (HTTP routers, terminal/browser WebSockets,
    # outbound sends via telegram_bot/slack_client) stay untouched — they do
    # NOT fall under this switch.
    enable_background_services: bool = True

    # Lauf 7 (review-park grace, 30-day incident: 15x reviewer parked ~1900min
    # total, 8 of those had already commented; 30x developer wrongly parked
    # on their own unassigned review card). A review card only blocks the
    # reviewer while the review is fresh. Kill switch: False = today's
    # unconditional parking (unchanged).
    review_park_grace_enabled: bool = True
    review_park_grace_minutes: int = 30

    # Remote runtime host SSH (optional — e.g. a DGX box running vLLM/LM Studio).
    # Empty = feature unused. Set DGX_SSH_HOST/DGX_SSH_USER in .env and mount
    # your SSH key (see docker-compose.override.example.yml).
    dgx_ssh_host: str = ""
    dgx_ssh_user: str = ""
    dgx_ssh_key_path: str = "/home/mcuser/.ssh/id_rsa"

    # ── Power-managed box runtime (flask_wol) ─────────────────────────────
    # A power-managed Windows box runs a local OpenAI-compatible server but sleeps when
    # idle. Controlled via its Flask :5555 server (PowerShell) and woken via
    # Wake-on-LAN. These are fallback defaults — the authoritative values live on
    # the runtime row (control_url / wol_mac_address / endpoint / host).
    wol_lan_ip: str = ""
    wol_mac: str = ""
    wol_broadcast: str = "192.0.2.255"
    wol_control_url: str = ""
    # Directory (under the ~/.mc host bind-mount, same absolute path in Docker via
    # HOME_HOST) where the backend drops Wake-on-LAN trigger files for the
    # host-side launchd watcher. Backend can't send L2 broadcast from Docker, so
    # it hands the wake off to a watcher on the Mac host. See docs WoL host-helper.
    wake_request_dir: Path = Path(os.environ.get("HOME_HOST", str(Path.home()))) / ".mc" / "wake-requests"
    # Kill-switch + cache for the runtime-readiness dispatch gate. The gate only
    # ever affects agents bound to a power_managed runtime; every other agent
    # takes the unchanged dispatch path regardless of this flag.
    enable_runtime_readiness_gate: bool = True
    runtime_readiness_cache_ttl: int = 15  # seconds — avoids hammering :5555 on every poll
    # ADR-097: the poll claim also waits for LOCAL runtimes (own box, OpenAI
    # protocol) whose model server does not answer. Kill switch + probe timeout.
    enable_local_runtime_readiness_gate: bool = True
    local_runtime_probe_timeout: float = 3.0  # seconds, one GET on /v1/models

    # Vault Memory (M.1 Read Foundation)
    # Root of the Markdown Vault. Source of Truth for agent memory.
    # In Docker, HOME_HOST is set to the host's $HOME so the watcher sees Phase 7's writes.
    vault_path: Path = Path(os.environ.get("HOME_HOST", str(Path.home()))) / ".mc" / "vault"

    # Head launcher (docs/specs/head-launcher.md). Off until the operator
    # accepts the UI PR: off → /api/v1/heads answers 404, the sync job idles
    # and the box guard does nothing. heads_root is the host folder the
    # mc-head watcher reads — same absolute path in the container via the
    # 1:1 ~/.mc mount, derived like vault_path (never Path.home() in-container).
    heads_enabled: bool = False
    heads_root: Path = Path(os.environ.get("HOME_HOST", str(Path.home()))) / ".mc" / "heads"
    heads_sync_interval: int = 60
    # Todo -> checklist sync (services/checklist_todo_sync.py): how often the
    # working agents' chat transcripts are checked for a new todo snapshot.
    chat_todo_sync_interval: int = 20
    # Chat reset audit (services/chat_reset_audit.py): how often the headless
    # agents' chat state mirrors are read for resets — who asked, or that MC
    # did not (incident 21.10.2026). One small file read per agent.
    chat_reset_audit_interval: int = 30
    # Browser sessions (ADR-088, lifecycle step + operator decisions
    # 2026-10-06). The loop runs in the background-services process.
    # browser_sessions_root holds each session's last image
    # (<root>/<session-id>/last.jpg), derived like heads_root.
    browser_sessions_root: Path = Path(os.environ.get("HOME_HOST", str(Path.home()))) / ".mc" / "browser-sessions"
    # Chat package P2: pictures from agent tools (screenshots, read images)
    # shown on the chat's tool cards — <root>/<agent-id>/<sha256>.*, served
    # by GET /agents/{id}/chat/media/{media_id} (services/chat_media.py).
    chat_media_root: Path = Path(os.environ.get("HOME_HOST", str(Path.home()))) / ".mc" / "chat-media"
    browser_sessions_interval: int = 15
    # An agent's working phase ends after this long without browser activity.
    browser_session_idle_s: int = 30 * 60
    # Hard limit for any session (= the longest head time limit).
    browser_session_max_age_s: int = 8 * 3600
    # A new last image at most this often, and only after new activity.
    browser_frame_interval_s: int = 60
    browser_frame_retention_days: int = 30
    # At the end of an agent's working phase also close its idle tabs (its
    # connections stay). On since a live test showed the omp agent recovers
    # from a tab closed under its open connection; off = only the record ends.
    browser_idle_close_agent_tabs: bool = True
    # Progress watchdog (spec §6.5): mc-head stops a head (reason
    # "no_progress") when neither head.log, step.txt, work.log nor any worktree file
    # changed for this many minutes — long coding jobs may run as long as
    # they move. The hard limit is only an emergency brake (reason
    # "hard_limit"): generous locally, tighter on cloud runtimes (cost).
    # The night-shift "blocked" notice (15 min quiet, night.BLOCKED_SILENT_S)
    # reads the same signal, so with the default it warns before the stop;
    # values below 16 stop a head before that warning (see .env.example).
    heads_no_progress_min: int = Field(default=20, ge=1, le=1440)
    heads_hard_limit_local_s: int = Field(default=8 * 3600, ge=60, le=86400)
    heads_hard_limit_cloud_s: int = Field(default=2 * 3600, ge=60, le=86400)

    # Night shift (ROADMAP E2): tasks marked "run tonight" start one after
    # another as heads inside a time window. These are the env DEFAULTS; the
    # operator's choice lives in app_settings (Settings → Night shift) and is
    # read fresh on every tick, because the job runs in mc-worker, not in the
    # API process that saves it. Off by default: unattended starts are an
    # operator decision (ADR-085 decision 2). Needs heads_enabled too.
    night_shift_enabled: bool = False
    night_shift_start: str = "22:00"
    night_shift_end: str = "06:00"
    # IANA zone the window is read in. No system-wide zone exists (containers
    # run on UTC), so the operator picks it once in Settings.
    night_shift_timezone: str = "UTC"
    # Max share (percent) of tonight's marked tasks that may start on a cloud
    # runtime — only matters when the operator picked a cloud pair.
    night_shift_cloud_share: int = 30
    # MC is the operator's channel: the morning report and the blocked
    # notices always land in MC (Home → "Last night"). Slack / Telegram get a
    # copy only when this is on AND a channel is configured. Off by default.
    night_shift_send_to_channels: bool = False
    night_shift_interval: int = 60
    # Etappe 2 (ADR-102 §3, "clean up"): the night shift is frozen, not
    # deleted. Off → the worker job does not start, a tick does nothing and
    # /api/v1/night-shift answers 404 (night_shift_off), so the task toggle and
    # the Home cards hide instead of queueing work that never runs. The marks,
    # reports and the operator's settings stay on disk / in app_settings.
    # Way back: NIGHT_SHIFT_RUNNER_ENABLED=true (still needs heads_enabled).
    night_shift_runner_enabled: bool = False

    # Vault Index Rebuild on Boot
    # False (default): only rebuild on first boot when .mc_index.db is missing.
    # True: force rebuild on every backend start (useful after schema migrations
    # or manual vault edits). Flip via env var VAULT_INDEX_REBUILD_ON_BOOT=true
    # + `docker compose restart backend`.
    vault_index_rebuild_on_boot: bool = False

    # Vault Lint Cron Interval (hours)
    # M.3 Task 4: how often the vault_lint loop runs (orphans, invalid
    # frontmatter, duplicate IDs → daily report under `_lint/YYYY-MM-DD.md`).
    # Default 24h. Override via env var VAULT_LINT_INTERVAL_HOURS=<int> +
    # `docker compose restart backend`. The loop sleeps first then runs, so
    # restart-storms do not re-lint repeatedly. Tests can set this huge to
    # ensure the loop never fires during the suite.
    vault_lint_interval_hours: int = 24

    # Token Harvester (Phase 31)
    # Base paths for agent JSONL transcripts (all runtime types).
    # Default: ~/.mc/agents (expanduser happens in the harvester).
    # Boss path (~/.claude/projects) is separately hardcoded in the harvester and
    # gets mounted into the container as :ro via docker-compose.yml. Only the
    # lead's own project dir there (see mc_checkout_path) is booked on the lead;
    # the rest is the operator's own usage (harness "operator-session").
    token_harvest_paths: list[str] = ["~/.mc/agents"]

    # Token Harvester — Grok source (Bench #18 PR1). Grok Build CLI (host
    # harness, ADR-066) logs turn-level usage to unified.jsonl (append-only,
    # same offset-resume mechanics as the JSONL sources above) and writes one
    # summary.json + prompt_history.jsonl per cwd under sessions_path (model/
    # cwd/task_id join). Both default relative to the host home like the
    # paths above — expanduser happens in the harvester.
    grok_harvest_path: str = "~/.grok/logs/unified.jsonl"
    grok_sessions_path: str = "~/.grok/sessions"

    # Token Harvester — Hermes source (Bench #18 PR1). Hermes (host harness)
    # keeps its own sqlite session ledger. NEVER opened live — the harvester
    # copies state.db (+ -wal/-shm if present) to a temp dir first. Only the
    # three files are mounted into the backend container (see docker-compose.yml
    # comment) — the rest of ~/.hermes/ holds secrets (.env, auth.json).
    hermes_state_db_path: str = "~/.hermes/state.db"

    # Sessions Chat (A5 follow-up) — model name -> context window (tokens),
    # stamped onto usage events (transcript_chat.resolve_context_window) so
    # the frontend needs no hardcoded model map. Override/extend via
    # CONTEXT_WINDOWS as a JSON object in .env, e.g.
    # CONTEXT_WINDOWS={"claude-opus-5":1000000}. pydantic-settings parses
    # dict-typed env vars as JSON automatically (no custom parsing needed).
    context_windows: dict[str, int] = {
        "claude-opus-5": 1_000_000,
        "claude-sonnet-5": 1_000_000,
        "claude-fable-5": 1_000_000,
        "claude-sonnet-4-6": 200_000,
        "claude-sonnet-4-5": 200_000,
        "claude-haiku-4-5": 200_000,
    }

    # Model-switcher alias -> model id (single config-driven source — the
    # composer's model dropdown builds itself from this + context_windows
    # above via agent_chat_input.model_options_capabilities, no hardcoded
    # map on the frontend). "default" is just another alias here, not a
    # special case — whichever model id the fleet's default effectively
    # resolves to. Override/extend via MODEL_ALIASES as a JSON object in
    # .env, same auto-JSON-decode pattern as CONTEXT_WINDOWS above.
    # NOTE (harness-catalog follow-up round): this static map is the
    # fallback path only — the primary source becomes a per-agent CLI
    # discovery, cached, keyed by cli_version. Demoted, not deleted.
    model_aliases: dict[str, str] = {
        "default": "claude-sonnet-5",
        "opus": "claude-opus-5",
        "sonnet": "claude-sonnet-5",
        "haiku": "claude-haiku-4-5",
        "fable": "claude-fable-5",
    }


settings = Settings()


def phone_test_url() -> str:
    """Externally reachable URL for 'test on your phone' Telegram links.

    Configured via PUBLIC_HOST (ADR-035), not a hardcoded Tailscale IP. Falls
    back to mc_base_url when PUBLIC_HOST is unset.
    """
    return f"http://{settings.public_host}" if settings.public_host else settings.mc_base_url


def node_agent_base_url() -> str:
    """Base URL the mc-node-agent install one-liner uses to reach this MC
    instance (routers/nodes.py). Deliberately NOT phone_test_url() — that
    helper always prepends http://, which would downgrade a box that's only
    reachable via https (Tailscale cert) to a scheme its own heartbeat can't
    connect through. Falls back to mc_base_url unchanged when
    MC_NODE_AGENT_BASE_URL is unset.
    """
    # Check the LIST, not the raw string: "  " or "," are set but yield no
    # address — then mc_base_url applies (review 03.09.2026).
    if urls := node_agent_base_urls():
        return urls[0]
    return settings.mc_base_url


def node_agent_base_urls() -> list[str]:
    """All configured addresses for the install one-liner (P2, 02.09.2026).

    Since P2, MC_NODE_AGENT_BASE_URL may be a comma-separated list
    ("https://mc.tailnet-name.ts.net, http://192.0.2.5"): a box on the LAN
    does not reach MC over Tailscale and vice versa. A single value
    behaves exactly as before. Empty → empty list (the caller then takes
    mc_base_url).
    """
    return [u.strip() for u in settings.mc_node_agent_base_url.split(",") if u.strip()]


def recovery_tier2_skip_agents(s: Settings | None = None) -> set[str]:
    """Agent slugs for which tiered recovery must NOT run Tier 2 (restart).

    EXPLICIT opt-outs only (RECOVERY_TIER2_SKIP_AGENT_SLUGS, e.g. a host
    agent whose bridge runs a driver the backend cannot see). The implicit
    omp/ACP skip is harness-derived now (ADR-084): task_runner consults
    ``omp_driver_for(agent.harness)`` directly instead of this name list.
    """
    s = s or settings
    return {u.strip() for u in s.recovery_tier2_skip_agent_slugs.split(",") if u.strip()}


def effective_host_ssh_user() -> str:
    """macOS login for host SSH / launchctl GUI-domain calls.

    Explicit HOST_SSH_USER wins; otherwise derived from the HOME_HOST
    basename (macOS: /Users/<login> is owned by that login).
    """
    return settings.host_ssh_user or Path(settings.home_host).name


# Placeholder values that must never survive into a production boot: the
# compose default, the .env.example sample, and common "fill me in" variants.
_PLACEHOLDER_JWT_SECRETS = frozenset(
    {
        "",
        "change-me",
        "change-me-in-production",
        "change_me_generate_with_openssl_rand_hex_32",
    }
)


def validate_boot_secrets(s: Settings | None = None) -> None:
    """Fail fast when production boots with placeholder/missing secrets.

    A bare `docker compose up` without ./setup.sh (e.g. a Portainer
    git-stackfile deploy) used to run with the default JWT secret — anyone
    who could reach the API could forge admin tokens. Called at the top of
    the lifespan; development/test environments are exempt.
    """
    s = s or settings
    if s.environment != "production":
        return
    problems: list[str] = []
    if s.jwt_secret_key in _PLACEHOLDER_JWT_SECRETS:
        problems.append(
            "JWT_SECRET_KEY is unset or a placeholder — anyone could forge "
            "admin login tokens. Generate one: openssl rand -hex 32"
        )
    if not s.secrets_encryption_key:
        problems.append(
            "SECRETS_ENCRYPTION_KEY is empty — the encrypted secrets vault "
            "(LLM provider keys) cannot work. Any stable passphrase is "
            "accepted; best: openssl rand -hex 32"
        )
    if not s.internal_bootstrap_secret:
        problems.append(
            "INTERNAL_BOOTSTRAP_SECRET is empty — GET /api/v1/internal/"
            "bootstrap would hand out every agent's vault secrets "
            "(MC_AGENT_TOKEN, GH_TOKEN, provider keys) to anyone who can "
            "reach it and guess an agent name. Generate one: "
            "openssl rand -hex 32"
        )
    if problems:
        raise RuntimeError(
            "Refusing to start with insecure configuration:\n- "
            + "\n- ".join(problems)
            + "\nFix: run ./setup.sh (generates all secrets into .env), "
            "then `docker compose up -d` again."
        )
