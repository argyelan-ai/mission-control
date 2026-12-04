"""LocalRecipe — the curated catalogue of LOCAL models/recipes for GPU boxes.

The counterpart to the provider model catalogue (services/model_catalog.py):
that one answers "which models does Anthropic/Kimi/… offer?", this one answers
"which local models can I run on my own hardware, what fits, what is new?".

CONTRACT — this table is a SHOP WINDOW, never a statement about what runs.
``runtime.model_identifier`` remains the single truth about the live fleet.
A row here says "this recipe exists and roughly needs this much VRAM"; whether
anything is serving it is derived at read time from the runtime rows (see
``routers/local_registry._running_matcher``). No status column lives here on
purpose — a second place that claims to know what runs is a second place that
can be wrong.

Rows arrive from two directions: ``config/local-recipes.json`` (the builtin
seed, ``source_registry == "builtin"``) and remote registries configured via
``settings.local_registry_sources``. Both go through the same upsert, so an
operator's ``enabled = False`` survives every refresh (services/
local_registry.py documents that rule).

All datetimes are timezone-aware (``app.utils.utcnow``). Naive datetimes in
this codebase have repeatedly turned into 500s the moment they met an aware
value in a comparison — the columns are ``DateTime(timezone=True)`` and the
Python defaults must match them.
"""
import uuid
from datetime import datetime

from typing import Any

from sqlalchemy import JSON, Boolean, DateTime, Float, Integer, Text, text
from sqlmodel import Column, Field, SQLModel

from app.utils import utcnow

#: How the model is served. Identical to the runtime_type vocabulary of the
#: engines MC starts over SSH (``vllm_docker``, ``llamacpp_docker``,
#: ``ssh_process``) — a recipe's engine IS the runtime_type of its instance.
#:
#: Recipe switcher (02.09.2026): ``sparkrun`` is no longer an engine value.
#: A sparkrun recipe is an ordinary start command (``uvx sparkrun run …``)
#: and is converted to ``vllm_docker`` on import/startup
#: (services/local_registry.normalise_legacy_engine) — the command stays.
ENGINES = ("vllm_docker", "llamacpp_docker", "ssh_process")

#: The old engine value that seeds/registries may still deliver — it is
#: converted, never rejected and never stored.
LEGACY_ENGINE_SPARKRUN = "sparkrun"

#: CPU architecture of the target box. ``any`` = runs on both; used as the
#: default so a new entry without an explicit claim is never over-promised as
#: GB10-only nor filtered away on an x86 box.
ARCHS = ("arm64", "x86_64", "any")


class LocalRecipe(SQLModel, table=True):
    __tablename__ = "local_recipes"

    id: uuid.UUID = Field(default_factory=uuid.uuid4, primary_key=True)
    slug: str = Field(index=True, unique=True, max_length=64)
    display_name: str = Field(max_length=128)
    description: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    engine: str = Field(max_length=32)  # see ENGINES
    model_identifier: str = Field(max_length=256)  # HF repo or served model name
    quant: str | None = Field(default=None, max_length=32)  # nvfp4 | fp8 | q4_k_m | …

    # Sizing — deliberately estimates, not measurements. est_weights_gb is the
    # weights on disk/in memory; min_vram_gb adds KV cache + activation
    # headroom, i.e. "a box smaller than this will not hold it". Both nullable:
    # an honest NULL beats an invented number in a UI that people plan with.
    est_weights_gb: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    min_vram_gb: float | None = Field(default=None, sa_column=Column(Float, nullable=True))
    context_len: int | None = None

    arch: str = Field(default="any", max_length=16)  # see ARCHS
    # True only where the recipe has actually been run on a GB10 (DGX Spark).
    # An untested entry stays False — this flag is the difference between
    # "should work" and "we watched it work".
    gb10_validated: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # Launch hooks. launch_template is the command blueprint (placeholders:
    # services/launch_template.KNOWN_PLACEHOLDERS) that becomes the instance's
    # launch_command; recipe_ref is the registry handle a wrapper recipe was
    # imported from (e.g. "@registry/name") — kept so an already existing
    # runtime whose launch_command mentions it is still recognised as this
    # recipe's instance (services/recipe_switcher.recipe_matches_runtime).
    # Nothing here executes anything by itself.
    recipe_ref: str | None = Field(default=None, max_length=256)
    launch_template: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # ── Recipe switcher (contract 02.09.2026) ────────────────────────────────
    # topology = {"nodes": 1|2}: how many boxes the recipe needs — ONLY the
    # number, never the devices. NULL = 1 (solo), so every existing row stays
    # valid unchanged. When an instance is created it is copied to
    # runtimes.topology; which boxes it concretely is lives there
    # (host_id = head) and in runtime_hosts (members).
    topology: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    # The recipe's default port. The UI needs it for the sentence
    # "port 8000 on this box is taken by …" without parsing the command.
    port: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    # Recipe switcher P2: does the recipe need the box exclusively? The field
    # is the truth as soon as it is set; NULL means "the recipe says nothing"
    # and then the old heuristic (min_vram_gb set → exclusive) applies as the
    # fallback — see recipe_switcher.recipe_is_exclusive.
    exclusive: bool | None = Field(default=None, sa_column=Column(Boolean, nullable=True))

    # ── Recipe switcher P3: the recipe's .env (draft 04.09.2026) ─────────────
    #
    # A two-box recipe orchestrates its worker ITSELF (ADR-077, rule 5).
    # It is controlled through its own `.env` on the head: the start script
    # loads it BEFORE the defaults, so the `.env` wins over anything MC could
    # pass as an environment variable. That is why MC writes exactly this
    # file on a duo start — idempotent, only the keys named here
    # (services/recipe_env.py).
    #
    # env_file: absolute path OR ~ path on the head. `~` is left for the box's
    # shell; MC does not resolve it locally (the backend container has a
    # different home than the operator on the box).
    env_file: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    # env_map: {"ENV_KEY": "{placeholder}"} — which key gets which address.
    # Allowed placeholders: services/recipe_env.PLACEHOLDERS. A value may have
    # text around it ("tcp://{worker_fabric_ip}:29500").
    # NO device data: the catalog only says WHICH role belongs in which key —
    # which box that is is only decided at start.
    env_map: dict[str, str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))

    # One-click installation (PR 6). The command that puts the engine ON the
    # box — cloning a repo, building it, fetching weights. Runs once, as a
    # background job with a live log (services/recipe_install), never as part
    # of a start. Engines that need no installation leave it NULL.
    install_template: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # ssh_process only: what a runtime built from this recipe gets as
    # stop_command / process_name. Templated like the launch command, because
    # a stop script usually needs the same port.
    stop_template: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    # Process OR container name — MC checks both: first ``pgrep -x``, else
    # ``docker inspect``. Many start scripts of a host engine actually start
    # a container; without this name MC could trigger the start but then
    # neither see nor stop it. That is why the field is a start condition for
    # ssh_process recipes, not an extra.
    process_name: str | None = Field(default=None, max_length=64)

    # Attribution. Community engines and quants are somebody's work; the card
    # shows "by {author}" with a link. Nullable because an honest blank beats
    # a guessed credit.
    author: str | None = Field(default=None, max_length=128)
    author_url: str | None = Field(default=None, max_length=512)

    # Provenance: "builtin" for the seed file, otherwise the registry name a
    # refresh pulled it from. Indexed because "show me everything from source
    # X" is the natural way to audit an imported registry.
    source_registry: str = Field(default="builtin", index=True, max_length=64)
    source_url: str | None = Field(default=None, max_length=512)

    # Engine tuning as data (PR 8). A flat ``{"KEY": "value"}`` map that the
    # compose recipes render into the ``environment:`` block of the
    # ``compose.override.yaml`` they already write for the container name and
    # the mc.runtime.slug label. The four values that made DeepSeek V4 Flash fit
    # on the Spark lived in a hand-written compose.tuning.yaml on the box — one
    # re-clone away from being lost. Declared here they survive re-deploys and
    # are visible in the deploy dialog before anything runs.
    #
    # NULL means "no tuning", which is what every non-compose recipe wants.
    env: dict[str, str] | None = Field(default=None, sa_column=Column(JSON, nullable=True))

    tags: list[str] = Field(default_factory=list, sa_column=Column(JSON))
    notes: str | None = Field(default=None, sa_column=Column(Text, nullable=True))

    # Vision capability (W3, 06.09.2026): can this recipe read images? The
    # recipe switcher copies this value on start into the instance row
    # (services.recipe_switcher.build_runtime_from_recipe) AND into the box's
    # slot row (services.slot_runtimes.write_slot_state) — see
    # runtimes.supports_vision for the full path to omp. Default false: a
    # newly imported recipe blocks images until someone marks it as
    # vision-capable.
    supports_vision: bool = Field(
        default=False,
        sa_column=Column(Boolean, server_default=text("false"), nullable=False),
    )

    # Page-cache care at start (services/host_memory_prep, PR 8): an exclusive
    # runtime on a GB10 normally gets its box's page cache dropped once, a
    # cache dropper for the load window and (when configured) a lowered
    # watermark — because vLLM sizes its KV cache from MemFree. Engines that
    # size their budget from MemAvailable INCLUDING reclaimable page cache
    # (TensorFold) gain nothing from it and pay for it: dropping makes the
    # kernel migrate pages while the weights stream in. Such a recipe says
    # ``false`` here; the instance inherits it (recipe_switcher.
    # build_runtime_from_recipe). The MemAvailable wait still runs — it only
    # reads. Default true = every existing row behaves as before.
    drop_page_cache: bool = Field(
        default=True,
        sa_column=Column(Boolean, server_default=text("true"), nullable=False),
    )

    # Operator decision — a refresh may update every other field but never
    # flips this back on (services/local_registry._apply_update).
    enabled: bool = Field(
        default=True,
        sa_column=Column(Boolean, server_default=text("true"), nullable=False),
    )

    # first_seen_at drives the "new" notification: it is set once on insert and
    # never touched again, so an entry stays "the day MC first learned of it"
    # even after ten refreshes rewrote its description.
    first_seen_at: datetime = Field(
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
