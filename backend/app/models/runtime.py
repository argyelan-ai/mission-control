"""Runtime model — DB-backed runtime registry.

Replaces the static backend/config/runtimes.json. JSON stays as a seed source
for first deployment (see runtime_seeder.py). Authoritative state lives in this
table so the UI can CRUD runtimes without a code deploy.
"""
import uuid
from datetime import datetime
from app.utils import utcnow
from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Text, text
from sqlmodel import Column, Field, SQLModel


class Runtime(SQLModel, table=True):
    __tablename__ = "runtimes"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    slug: str = Field(index=True, unique=True, max_length=64)
    display_name: str = Field(max_length=128)
    # lmstudio | vllm_docker | llamacpp_docker | ssh_process | unsloth |
    # openai_compatible | cloud
    runtime_type: str = Field(max_length=32)
    endpoint: str = Field(max_length=512)
    healthcheck_path: str | None = Field(default=None, max_length=128)

    # Model identifier sent as OPENAI_MODEL to agents
    model_identifier: str | None = Field(default=None, max_length=256)

    # Type-specific management hooks
    container_name: str | None = Field(default=None, max_length=128)  # vllm_docker, llamacpp_docker
    lms_identifier: str | None = Field(default=None, max_length=256)  # lmstudio
    lms_cli_path: str | None = Field(default=None, max_length=256)  # lmstudio

    # Recipe-aware re-launch (vllm_docker, llamacpp_docker). When
    # `docker start <container_name>`
    # finds no container (e.g. sparkrun `--rm` auto-removed it after stop),
    # start_runtime() executes this command via SSH instead. The command is
    # responsible for labelling the resulting container so stop/restart can
    # find it again. Nullable — agents without a recipe keep the
    # docker-start-only path.
    launch_command: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # ── Host binding (ADR-048, Host Registry) ─────────────────────────────────
    # FK into the generic hosts table — the authoritative source for WHERE this
    # runtime runs (SSH box, flask_wol sleeper, local). Resolution order lives in
    # host_resolver.resolve_host_for_runtime(): host_id → legacy `host` string →
    # settings.dgx_ssh_host → None. Nullable: cloud/HTTP-only runtimes need no host.
    host_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            "host_id",
            ForeignKey("hosts.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    # DEPRECATED (ADR-048): SSH host override — superseded by host_id → hosts.ssh_host.
    # Kept as legacy fallback in the resolver chain, do not use for new runtimes.
    host: str | None = Field(default=None, max_length=128)

    # ── Power-managed runtime (flask_wol) ──────────────────────────────
    # For a runtime on a host that is NOT always on (a power-managed Windows box with
    # a local unsloth OpenAI server). Unlike the DGX (SSH/tmux, always up), this
    # host sleeps and is controlled via its Flask `:5555` server + Wake-on-LAN.
    # All three are nullable / default-off so every existing runtime is unaffected.
    # DEPRECATED (ADR-048): all three superseded by host_id → hosts (kind flask_wol).
    # Kept as legacy fallback (no breaking change), do not use for new runtimes.
    control_url: str | None = Field(default=None, max_length=512)  # Flask control plane, e.g. http://192.0.2.20:5555
    wol_mac_address: str | None = Field(default=None, max_length=32)  # target MAC for the WoL magic packet
    power_managed: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # ── Engine Control v0: Autostart-Flag via SSH (ADR-057) ──────────────────
    # First building block of Cockpit v2 ("MC follows the engine" → "MC steers
    # the engine"). autostart_supported opts a runtime into the toggle on the
    # /runtimes card; autostart_flag_path is the file whose presence a systemd
    # unit on the bound host (host_id → hosts table, ADR-048) checks on boot.
    # Real values are set by the operator at runtime (PATCH /runtimes/db/{slug}
    # or the UI toggle) — never seeded, so the public repo carries no real
    # paths/hosts.
    autostart_supported: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )
    autostart_flag_path: str | None = Field(default=None, max_length=512)

    role_tags: list[str] = Field(default_factory=list, sa_column=Column(JSON))

    supports_tools: bool = Field(default=False, sa_column=Column(Boolean, server_default=text("false"), nullable=False))
    supports_reasoning: bool = Field(default=False, sa_column=Column(Boolean, server_default=text("false"), nullable=False))
    supports_streaming: bool = Field(default=True, sa_column=Column(Boolean, server_default=text("true"), nullable=False))
    # Vision capability (W3, 06.09.2026): can the served engine read images?
    # Carried to omp via OMP_MODEL_INPUT (build_runtime_env → render-omp-
    # config.sh → models.yml ``input:``/``modelRoles.vision``/
    # ``images.blockImages``, checked live against the omp binary — see
    # migration 0196). Default false: an unknown/new runtime blocks images
    # explicitly instead of sending them unasked to an external provider.
    supports_vision: bool = Field(default=False, sa_column=Column(Boolean, server_default=text("false"), nullable=False))

    preferred_context_len: int | None = None
    max_context_len: int | None = None

    gpu_profile: str | None = Field(default=None, max_length=64)
    memory_notes: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    startup_notes: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    ui_order: int = Field(default=999)
    enabled: bool = Field(default=True, sa_column=Column(Boolean, server_default=text("true"), nullable=False))

    # Phase 24 (HERM-04, D-08): Generic single-instance flag for host-side workers.
    # When true, only one Worker container/process is permitted at a time on this
    # runtime. Hermes is the first user; future host-side workers (e.g. local fine-
    # tuned models) inherit the pattern automatically without hardcoded slug checks.
    single_instance: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # PR 6 (ssh_process): a host process instead of a container.
    #
    # process_name is to ssh_process what container_name is to the docker
    # engines — the handle every lifecycle op needs (`pgrep -x`, `pkill -x`).
    # stop_command is optional: engines that ship their own stop script (ds4's
    # stop.sh waits for the port to be freed) get to use it, everything else
    # falls back to pkill.
    stop_command: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    process_name: str | None = Field(default=None, max_length=64)

    # "Starting this runtime requires the whole box." Enforced in
    # runtime_manager.ensure_exclusive_host: every OTHER exclusive runtime on
    # the same host is stopped first, and a failed stop aborts the start.
    #
    # Deliberately separate from single_instance above: that one restricts how
    # many AGENTS may bind a runtime (Phase 24 / HERM-04) and blocks the switch
    # UI entirely. Memory exclusivity is a property of the box, not of the
    # agent binding, and a 110 GiB model must stay switchable.
    exclusive_memory: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # ── Slot runtime (ADR-078, 05.09.2026) ───────────────────────────────────
    # "This row is not a model but the SLOT the box is currently serving."
    # On a head box all recipes listen on the same URL; an agent bound to the
    # row of one specific recipe asks, after the next recipe switch, for a
    # model name nobody serves any more. So agents are bound to the box's slot
    # row, and the drift watcher writes here what the box actually serves
    # (model + window).
    #
    # The marker is DELIBERATELY explicit and not derived from "no anchor + no
    # launch_command": recipe_matches_runtime also recognises an instance by
    # the same model_identifier — and the slot row carries exactly that by
    # definition. A convention would have made the running recipe unstartable.
    #
    # By contract a slot row is: runtime_type "openai_compatible", NO
    # container_name/process_name/launch_command, exclusive_memory=false — and
    # it KEEPS its host_id (the head box). The host_id is no accident: it is
    # what makes routers/internal.py render the long omp timers (idle 30 min,
    # deadline 2 h).
    #
    # Where this field excludes (every place hangs off is_slot, never the type):
    #   recipe_switcher.recipe_matches_runtime  → never an instance of a recipe
    #   recipe_switcher._load_fleet             → never an occupancy of a box
    #   runtime_manager._ensure_exclusive_host  → never an eviction victim
    #   runtime_watcher._autostart_target /
    #     _maybe_auto_recover                   → never started automatically
    #   runtime_watcher._served_answer_is_own   → ALWAYS follows the engine
    is_slot: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # Pre-start memory prep (PR 8), exclusive_memory runtimes on a GB10 only.
    #
    # vLLM sizes its KV cache against MemFree as CUDA sees it, and on this box
    # `vm.min_free_kbytes` (a 5 GiB crash-protection watermark configured in
    # July) is subtracted from exactly that number — together with a page cache
    # that a 100 GB weight download has just filled. Both were freed by hand in
    # the live session that got DeepSeek V4 Flash running; this column is the
    # declarative half of automating it: the value the watermark is lowered TO
    # for the duration of the start.
    #
    # NULL — the default and what every pre-PR8 row keeps — means "drop the page
    # cache, but leave the watermark alone". The ORIGINAL watermark is always
    # read before lowering and restored afterwards, so this is never a record of
    # what the box was configured with (services/host_memory_prep.py).
    prestart_watermark_kb: int | None = None

    # PR 10 — the MemAvailable floor (kB) a start waits for after the prep
    # above, up to `settings.memory_prep_wait_timeout_seconds`. NULL means
    # "use the conservative default" (services/host_memory_prep.py,
    # DEFAULT_MIN_AVAILABLE_KB) — every existing exclusive_memory runtime
    # still gets a wait, just an untuned one, until an operator sets this to
    # that runtime's actual footprint. A start that never clears the
    # threshold is aborted rather than attempted blind (the reboot-test
    # failure this closes: a crash-looped engine's allocations had not
    # actually drained three minutes after the prep reported success).
    prestart_min_available_kb: int | None = None

    # Copied from the recipe at creation (local_recipes.drop_page_cache): false
    # = the memory prep above leaves page cache, cache dropper and watermark
    # alone for this runtime and only waits for MemAvailable. For engines that
    # count reclaimable cache as available (TensorFold). Default true.
    drop_page_cache: bool = Field(
        default=True,
        sa_column=Column(Boolean, server_default=text("true"), nullable=False),
    )

    api_key_secret_id: uuid.UUID | None = Field(
        default=None,
        sa_column=Column(
            "api_key_secret_id",
            ForeignKey("secrets.id", ondelete="SET NULL"),
            nullable=True,
        ),
    )

    # Uptime display on the stage (W3, 06.09.2026): since when the watcher
    # has seen THIS row reachable without interruption. Set on the first
    # successful probe after an outage/start (only when empty —
    # runtime_watcher._probe_one), set to NULL at the same threshold that
    # also fires ``runtime.unreachable`` (UNREACHABLE_EVENT_THRESHOLD), and
    # explicitly set to now on a confirmed recipe start of the slot row
    # (services.slot_runtimes.write_slot_state) — during a switch that row
    # keeps running inside the switch grace period (``runtime_grace``) and
    # would otherwise show the uptime of the PREVIOUS model. A model already
    # running when MC restarts: the first probe only sets the value when it
    # is empty — so the value means "since MC sees it", not necessarily
    # "since the engine really started".
    #
    # Slot row: set on the confirmed recipe start, i.e. on cold starts up to
    # minutes too early — on purpose, so that a stale value never remains.
    #
    # Restart (review finding #443): ``POST /{id}/restart`` sets the same
    # switch grace period as a start — it suppresses the failure count that
    # would otherwise clear the value. ``routers/runtimes.restart_runtime``
    # therefore sets it to NULL by hand, on the row itself AND its slot row
    # (``slot_runtimes.reset_serving_since_for_restart``), as soon as the
    # restart is triggered; the watcher sets it again on the first successful
    # probe after that.
    serving_since: datetime | None = Field(
        default=None,
        sa_column=Column(DateTime(timezone=True), nullable=True),
    )

    # Cluster UI phase 1b (30.08.2026): declarative TARGET topology for a
    # multi-node runtime — e.g. {"nodes": 2, "tp_total": 2, "roles":
    # ["head", "worker"]}. NULL for every solo runtime (the overwhelming
    # majority) and for every runtime today, since nothing writes this yet —
    # this phase only adds the field + API pass-through, no logic reads or
    # enforces it. Member hosts themselves live in RuntimeHost
    # (models/runtime_host.py), not here — this is the intent, that table is
    # the fact.
    topology: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))

    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=True), server_default=text("NOW()"), nullable=False),
    )
    updated_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(
            DateTime(timezone=True),
            server_default=text("NOW()"),
            onupdate=utcnow,
            nullable=False,
        ),
    )

    def to_registry_dict(self) -> dict[str, Any]:
        """Shape compatible with the legacy runtimes.json format — consumed by
        runtime_manager helpers that still expect dicts."""
        return {
            "id": self.slug,
            "display_name": self.display_name,
            "runtime_type": self.runtime_type,
            "provider": "local",
            "endpoint": self.endpoint,
            "healthcheck_path": self.healthcheck_path,
            "model_identifier": self.model_identifier,
            "container_name": self.container_name,
            "lms_identifier": self.lms_identifier,
            "lms_cli_path": self.lms_cli_path,
            "launch_command": self.launch_command,
            "host": self.host,
            "control_url": self.control_url,
            "wol_mac_address": self.wol_mac_address,
            "power_managed": self.power_managed,
            "role_tags": self.role_tags or [],
            "supports_tools": self.supports_tools,
            "supports_reasoning": self.supports_reasoning,
            "supports_streaming": self.supports_streaming,
            "preferred_context_len": self.preferred_context_len,
            "max_context_len": self.max_context_len,
            "gpu_profile": self.gpu_profile,
            "memory_notes": self.memory_notes or "",
            "startup_notes": self.startup_notes or "",
            "ui_order": self.ui_order,
            "enabled": self.enabled,
            "single_instance": self.single_instance,
            "stop_command": self.stop_command,
            "process_name": self.process_name,
            "exclusive_memory": self.exclusive_memory,
            "is_slot": self.is_slot,
            "serving_since": self.serving_since,
            "prestart_watermark_kb": self.prestart_watermark_kb,
            "prestart_min_available_kb": self.prestart_min_available_kb,
        }
