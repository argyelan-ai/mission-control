"""Recipe switcher — backend logic behind ``GET/POST /api/v1/hosts/{id}/recipes``
(contract P0+P1, 2026-09-02: docs/plans/2026-09-02-rezept-umschalter-vertrag.md).

Why this module exists
----------------------
Until now there were TWO ways to get a recipe onto a box: the box wizard
(catalog → ``POST /runtimes`` → ``POST /runtimes/{id}/start``) and the
sparkrun special path (recipe list via SSH from the wrapper → its own switch endpoint). The
second path hung on a single tool and a single device family —
worthless for other MC users. The contract turns this into ONE model:
a recipe = engine · start command · port · topology (number of boxes). A
sparkrun recipe is thus just an ordinary start command.

What happens here
-----------------
* :func:`list_host_recipes` — the one source for both switchers in the
  UI. The backend computes ``fit`` / ``startable`` / ``reason`` ready-made;
  the frontend recomputes NOTHING (that was the root of the old
  disagreement between frontend and backend on runtime switching).
* :func:`start_recipe_on_host` — composes ONLY existing logic: create the instance from
  the catalog (same fields as the box wizard), then
  ``runtime_manager.start_runtime`` (SSH, ``nohup bash -lc``, verification
  via the label ``mc.runtime.slug``, ``exclusive_memory`` eviction).
  No second lifecycle.

Two-box start (P3, 2026-09-04)
------------------------------
``start_recipe_on_host`` now also starts ``nodes>=2``. MC keeps talking
ONLY to the head (ADR-077, rule 5): the recipe pulls in its worker
itself. MC does exactly three additional things — choose the worker box (from
``candidate_workers``, or the one named by the operator), write the addresses into the
`.env` of the recipe (``services/recipe_env``) and record the membership
in ``runtime_hosts``. No new start path, no second
lifecycle: starting still goes through ``runtime_manager.start_runtime``
on the head.

Reasons (``reason``) are SENTENCES in plain language, not codes — the
UI shows them unchanged. The backend has no i18n layer for
API responses (the router detail texts are German today as well), so
the sentences live here as constants in one place.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.models.local_recipe import LocalRecipe
from app.models.runtime import Runtime
from app.models.runtime_host import RuntimeHost
from app.services import launch_template
from app.services.host_resolver import ResolvedHost, resolved_host_from_row, ssh_capable

logger = logging.getLogger("mc.recipe_switcher")

# ── Grey-out reasons as sentences (contract: "sentences, not codes") ────────
REASON_NO_COMMAND = "Start command missing"
REASON_NO_SECOND_BOX = "needs 2 boxes — no free second box"
REASON_RUNNING = "already running on this box"
REASON_NO_SSH = "Box has no SSH access — MC cannot start anything here"
REASON_RECIPE_HIDDEN = "Recipe is hidden"
#: P3 — MC cannot start a two-box recipe without an .env mapping: it
#: would not know where to write the address of the second box. This
#: is known from the start, so grey in the list and 422 on start.
REASON_NO_ENV_MAP = (
    "Recipe has no environment mapping (env_file/env_map) — complete the catalog entry."
)
#: P3 — no box left that could be a worker.
REASON_NO_FREE_WORKER = (
    "No free worker box with SSH access — all other boxes are busy "
    "or MC cannot reach them"
)


def reason_box_is_worker(runtime_name: str) -> str:
    """P3 — solo start on a box that is currently the worker of a cluster."""
    return (
        f"This box is currently working as the second box for '{runtime_name}' — "
        f"stop the cluster first"
    )


def reason_worker_not_free(slug: str) -> str:
    return (
        f"Box '{slug}' is not available as a second box "
        f"(busy, off, sleeps on demand or has no SSH access)"
    )


#: Machine code of the 409 for a paused instance — the dialog turns it into
#: its own (i18n) sentence and an explicit "resume and start" button.
CODE_RUNTIME_PAUSED = "runtime_paused"


def paused_instance_detail(runtime: Runtime) -> dict[str, str]:
    """409 detail: this box already has an instance of the recipe, but it is
    paused (``runtimes.enabled = false``, e.g. for a hand test).

    A start must neither create a second row next to it (field finding
    2026-10-18: ``…-2``) nor switch the pause off behind the operator's back
    — the pause is a decision. So the start stops here and says which row it
    is; ``resume_paused`` is the explicit "yes, turn it back on".
    """
    return {
        "code": CODE_RUNTIME_PAUSED,
        "runtime_id": str(runtime.id),
        "runtime_slug": runtime.slug,
        "message": (
            f"Runtime '{runtime.slug}' for this recipe already exists on this box but is "
            f"paused (disabled). Resume it to start — MC does not create a second one."
        ),
    }


async def _end_transaction(session: AsyncSession) -> None:
    """End the session's open (autobegun) transaction before a long box step.

    The request session of ``POST /hosts/{id}/recipes/{slug}/start`` used to
    sit in an open transaction while MC talked SSH to the boxes — measured
    2026-10-18: "DB connection held 32.4s … OPEN transaction" (the pool
    exhaustion signature of the 2026-09-14 incident, see
    ``database.release_session``). A commit, not a close: it keeps anything
    a caller (the watcher's autostart) still has pending, returns the pooled
    connection, and with ``expire_on_commit=False`` loaded rows stay
    readable. The next query simply checks out a connection again — briefly.
    """
    if session.in_transaction():
        await session.commit()


async def _find_paused_instance(
    session: AsyncSession, recipe: LocalRecipe, host: Host
) -> Runtime | None:
    """A disabled instance of this recipe headed on this box, newest first.

    ``load_fleet_state`` only carries enabled rows (a paused runtime must not
    occupy a box), which is exactly why the start used to miss it.
    """
    rows = (
        await session.exec(
            select(Runtime)
            .where(
                Runtime.host_id == host.id,
                Runtime.enabled == False,  # noqa: E712
                Runtime.is_slot == False,  # noqa: E712 — ADR-078
            )
            .order_by(Runtime.created_at.desc())
        )
    ).all()
    # A pause is a decision about a row KNOWN to be this recipe's instance:
    # only an explicit link (back-link or recipe_ref) counts here. A paused
    # row that merely carries the same model id may be another recipe's row
    # (drift on a shared port/handle wrote it) — taking it for this recipe's
    # instance turned a start into a 409 ``runtime_paused`` for a row the
    # operator never paused for this recipe.
    return best_instance(recipe, rows, min_strength=MATCH_RECIPE_REF)


async def _resume_paused_instance(session: AsyncSession, instance: Runtime) -> None:
    """The explicit resume: ``enabled = true`` plus an activity event, so the
    feed shows who turned the pause off and why."""
    from app.services.activity import emit_event

    instance.enabled = True
    session.add(instance)
    await session.commit()
    await session.refresh(instance)
    try:
        await emit_event(
            session,
            "runtime.resumed_by_recipe_start",
            f"{instance.slug}: resumed by a recipe start",
            detail={"runtime_id": str(instance.id), "slug": instance.slug},
        )
    except Exception:  # noqa: BLE001 — a note never blocks a start
        await session.rollback()


def reason_host_unreachable(slug: str) -> str:
    return f"Box '{slug}' is not reachable via SSH — start aborted before anything is touched"


#: MC starts a host engine (``ssh_process``) over SSH and afterwards finds it again
#: only by a name: process name (``pgrep -x``) or container name
#: (``docker inspect``) — many recipe start scripts actually start a
#: container. Without one of the two the start would be a one-way street: started,
#: but never visible or stoppable again. So grey in the list and 422
#: on start, BEFORE an instance is created or a box is cleared
#: (incident 2026-09-03: the eviction ran before the check).
REASON_NO_HANDLE = (
    "No process/container name stored — MC could start it, "
    "but not see or stop it"
)


def reason_port_busy(port: int, blocker_name: str) -> str:
    return f"Port {port} on this box is taken by {blocker_name}"


# ── P4 "preflight": capacity sentences ───────────────────────────────────────


def reason_box_too_small(slug: str, have_gb: float, need_gb: float) -> str:
    """Hard bolt: the box is simply smaller than the recipe."""
    return f"Box '{slug}' has {_gb(have_gb)} GB, recipe needs {_gb(need_gb)} GB."


def warn_capacity_unknown(slug: str) -> str:
    """No heartbeat = no verdict. We say so instead of blocking."""
    return f"Box '{slug}': capacity unknown (no telemetry)."


def warn_memory_tight(slug: str, free_gb: float) -> str:
    return f"Box '{slug}': only {_gb(free_gb)} GB free, start may fail on memory."


def warn_disk_tight(slug: str, free_gb: float, need_gb: float) -> str:
    return (
        f"Box '{slug}': only {_gb(free_gb)} GB disk free, "
        f"the weights need about {_gb(need_gb)} GB."
    )


def _gb(value: float) -> str:
    """Numbers for humans: 120 instead of 120.0, but 0.5 stays 0.5."""
    rounded = round(float(value), 1)
    return str(int(rounded)) if rounded == int(rounded) else str(rounded)


#: Default port when neither catalog nor instance names one. 8000 is the
#: port that vLLM and the usual recipe wrappers open by default — a
#: recipe with another port carries it in the catalog (``local_recipes.port``).
DEFAULT_PORT = 8000

#: The start-command requirement applies only to runtimes that MC itself starts via
#: a command. LM Studio starts via ``lms load``, cloud runtimes not
#: at all — a required field would be a lie for those.
COMMAND_DRIVEN_RUNTIME_TYPES: frozenset[str] = frozenset(
    {"vllm_docker", "llamacpp_docker", "ssh_process"}
)

#: The engine with no Docker daemon behind it — its lifecycle
#: hangs on a name on the box (see REASON_NO_HANDLE).
SSH_PROCESS_ENGINE = "ssh_process"


class RecipeStartError(Exception):
    """A start that is honestly rejected. ``status`` is the HTTP code,
    ``detail`` the sentence for the UI (for the switch lock the 409 detail
    ``engine_busy`` as a dict)."""

    def __init__(self, status: int, detail: str | dict) -> None:
        super().__init__(detail)
        self.status = status
        self.detail = detail


# ── Small, pure helpers (individually testable) ──────────────────────────────


def recipe_nodes(topology: dict[str, Any] | None) -> int:
    """Number of boxes from ``topology``. NULL/broken = 1 (solo), as today."""
    try:
        nodes = int((topology or {}).get("nodes", 1))
    except (TypeError, ValueError):
        return 1
    return nodes if nodes >= 1 else 1


def endpoint_port(endpoint: str | None) -> int | None:
    """Port from an endpoint URL, or None if there is none."""
    if not endpoint:
        return None
    try:
        return urlsplit(endpoint).port
    except ValueError:
        return None


#: Strength of the link between a recipe and a runtime row
#: (:func:`match_strength`). Higher wins wherever several rows match.
MATCH_NONE = 0
MATCH_MODEL_ID = 1
MATCH_RECIPE_REF = 2
MATCH_BACKLINK = 3


def match_strength(recipe: LocalRecipe, runtime: Runtime) -> int:
    """How strongly is this runtime linked to this recipe? ``MATCH_NONE`` = not
    an instance. The signals of :func:`recipe_matches_runtime`, ranked:

      3. ``runtimes.topology.recipe_slug`` — the explicit link that
         :func:`build_runtime_from_recipe` sets on creation.
      2. ``recipe_ref`` appears in the ``launch_command`` — this is what the existing
         sparkrun runtimes look like (contract: stay unchanged).
      1. same ``model_identifier`` — the same signal the catalog
         page has always used for its "running" badge. The weakest: a model
         id is a coincidence two rows can share (two recipe generations of
         one model family, or a row whose id the watcher's drift wrote).

    A SLOT row is NEVER the instance of a recipe (ADR-078). By definition it carries the
    ``model_identifier`` of the recipe currently running — signal 1
    would match exactly this recipe, and since the slot row has no
    start command, the running recipe could never be started again
    (422 "Start command missing"). The same exclusion also makes the "running" badge
    of the catalog page honest again (``local_registry._running_matcher`` uses
    the same rule).
    """
    if runtime.is_slot:
        return MATCH_NONE
    topology = runtime.topology if isinstance(runtime.topology, dict) else {}
    backlink = topology.get("recipe_slug")
    if backlink:
        # An explicit back-link decides — in BOTH directions. An
        # instance that points to another recipe is never ours, even if
        # its ``model_identifier`` happens to match (live finding 2026-09-04: two
        # recipes on the same port, the watcher wrote the running one's model
        # to the stopped instance — and the switcher considered the
        # running recipe stopped).
        return MATCH_BACKLINK if backlink == recipe.slug else MATCH_NONE
    ref = (recipe.recipe_ref or "").strip()
    if ref and runtime.launch_command and ref in runtime.launch_command:
        return MATCH_RECIPE_REF
    model = (recipe.model_identifier or "").strip().lower()
    if model and (runtime.model_identifier or "").strip().lower() == model:
        return MATCH_MODEL_ID
    return MATCH_NONE


def recipe_matches_runtime(recipe: LocalRecipe, runtime: Runtime) -> bool:
    """Is this runtime an instance of this recipe? Any signal of
    :func:`match_strength` counts; where several rows match, pick with
    :func:`best_instance` instead of taking the first."""
    return match_strength(recipe, runtime) > MATCH_NONE


def best_instance(
    recipe: LocalRecipe, rows: Iterable[Runtime], *, min_strength: int = MATCH_MODEL_ID
) -> Runtime | None:
    """The row that is most clearly this recipe's instance, or None.

    The strongest link wins (explicit back-link over ``recipe_ref`` over a
    bare model-id coincidence); within one strength, an enabled row beats a
    paused one; otherwise the input order decides (callers pass rows in their
    preferred order, e.g. newest first). A row matched only by model id must
    never shadow a row that is explicitly linked — that is how a drift-poisoned
    row of an older recipe generation got taken for the new recipe's instance.
    """
    best: Runtime | None = None
    best_key: tuple[int, int] | None = None
    for rt in rows:
        strength = match_strength(recipe, rt)
        if strength < max(min_strength, MATCH_MODEL_ID):
            continue
        key = (strength, 1 if rt.enabled else 0)
        if best_key is None or key > best_key:
            best, best_key = rt, key
    return best


def has_launch_command(recipe: LocalRecipe) -> bool:
    """Can a start command result from this catalog entry?

    Either it brings its own ``launch_template``, or its engine
    has a default (``launch_template.DEFAULT_TEMPLATES``). ssh_process
    has no default: only a host engine itself knows how it starts.
    """
    if (recipe.launch_template or "").strip():
        return True
    return recipe.engine in launch_template.DEFAULT_TEMPLATES


def recipe_needs_handle(recipe: LocalRecipe) -> bool:
    """Does the handle requirement apply to this recipe?

    Only for host engines. Docker engines get their container name from
    the template or are found again via the label ``mc.runtime.slug``
    — a required field would be a lie for those.
    """
    return recipe.engine == SSH_PROCESS_ENGINE


def recipe_handle(recipe: LocalRecipe, instance: Runtime | None) -> str:
    """The stored process or container name, instance beats catalog."""
    if instance is not None:
        return (instance.process_name or instance.container_name or "").strip()
    return (recipe.process_name or "").strip()


def host_can_ssh(host: Host) -> bool:
    """MC starts over SSH — without SSH access it cannot start anything here.

    P2: a ``kind=agent`` box with ``ssh_host`` counts (host_resolver.ssh_capable
    is the one rule for that).
    """
    return ssh_capable(host)


def recipe_is_exclusive(recipe: LocalRecipe) -> bool:
    """Does this recipe occupy the box exclusively?

    P2: the catalog field ``exclusive`` is the truth as soon as it is set.
    The heuristic "min_vram_gb set → exclusive" stays ONLY the fallback
    for recipes that say nothing about it (all rows from before P2).
    """
    if recipe.exclusive is not None:
        return bool(recipe.exclusive)
    return recipe.min_vram_gb is not None


def recipe_claims_box(recipe: LocalRecipe, instance: Runtime | None) -> bool:
    """Does this recipe need the box exclusively? With an existing instance
    its flag decides; otherwise the same rule as on creation."""
    if instance is not None:
        return bool(instance.exclusive_memory)
    return recipe_is_exclusive(recipe)


def worker_candidates(hosts: list[Host], head: Host, exclusive_busy: set[uuid.UUID]) -> list[dict[str, Any]]:
    """Free boxes as possible workers — with role from ``hosts.role``.

    Order (contract P2): boxes with ``role=worker`` first, then the
    rest; within each stable by ``ui_order``/``slug``. The role is only
    a preset — a head box is still in the list, it just
    comes later.
    """
    # Same rule as ``runtime_membership.member_capable``: a switched-off
    # or sleep-on-demand box is never offered as a worker. Otherwise a start would create the
    # instance and only afterwards fail on the membership 422 — a half-done row (critique 19.10.).
    from app.services.runtime_membership import member_capable

    free = [
        h
        for h in hosts
        if h.id != head.id and h.id not in exclusive_busy and member_capable(h)
    ]
    free.sort(key=lambda h: (0 if h.role == "worker" else 1, h.ui_order, h.slug))
    return [{"host_id": str(h.id), "slug": h.slug, "role": h.role} for h in free]


# ── P4 "preflight": does the recipe fit on the boxes? ───────────────────────
#
# The numbers come from the last node-agent telemetry (``hosts.agent_telemetry``,
# contract ``routers/nodes.NodeTelemetry``): ``mem_total_mb`` / ``mem_available_mb``
# are MiB from /proc/meminfo, ``disk_total_gb`` / ``disk_used_gb`` GiB from
# statvfs. We compute in GiB and label them "GB" — just like the catalog
# (``min_vram_gb``, ``est_weights_gb``) and the rest of the UI do.
#
# On a GB10 box main memory = GPU memory (unified memory), so
# ``mem_total`` is the right size for ``min_vram_gb`` here. The
# ``vram_*`` fields are null on these boxes (see NodeTelemetry).


def box_capacity(host: Host) -> dict[str, Any] | None:
    """The three numbers of a box — or None if there is no telemetry.

    "No telemetry" means: no heartbeat, or a heartbeat entirely without
    these fields (a box in the middle of booting, an old agent). Half-filled
    on the other hand is a valid result with ``None`` in the missing places —
    a missing disk number must not drag down the memory check.
    """
    telemetry = host.agent_telemetry if isinstance(host.agent_telemetry, dict) else None
    if not telemetry:
        return None

    def _num(key: str) -> float | None:
        value = telemetry.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        return float(value)

    mem_total_mb = _num("mem_total_mb")
    mem_available_mb = _num("mem_available_mb")
    disk_total_gb = _num("disk_total_gb")
    disk_used_gb = _num("disk_used_gb")
    disk_free_gb = (
        round(disk_total_gb - disk_used_gb, 1)
        if disk_total_gb is not None and disk_used_gb is not None
        else None
    )
    if mem_total_mb is None and mem_available_mb is None and disk_free_gb is None:
        return None
    return {
        "slug": host.slug,
        "mem_total_gb": round(mem_total_mb / 1024, 1) if mem_total_mb is not None else None,
        "mem_available_gb": (
            round(mem_available_mb / 1024, 1) if mem_available_mb is not None else None
        ),
        "disk_free_gb": disk_free_gb,
    }


def _unknown_capacity(host: Host) -> dict[str, Any]:
    return {"slug": host.slug, "mem_total_gb": None, "mem_available_gb": None, "disk_free_gb": None}


def evaluate_capacity(
    recipe: LocalRecipe,
    boxes: list[Host],
    *,
    frees_memory: set[uuid.UUID] | None = None,
) -> dict[str, Any]:
    """The preflight for ONE start: does every target box carry this recipe?

    ``boxes`` is the head first, then the second box (for a
    two-box recipe). ``frees_memory`` are the boxes on which this start
    evicts an exclusive model — there it frees the memory itself,
    so a "little free" warning would be wrong.

    Result (the same ``capacity`` field in list and start):
      * ``ok`` — False only on a HARD violation (box smaller than
        ``min_vram_gb``). The caller turns that into grey + 409.
      * ``blocker`` — the sentence for it (None if ok).
      * ``warnings`` — sentences that block nothing: unknown capacity,
        little free memory, little free disk.
      * ``boxes`` — the numbers read, so the UI does not have to guess.

    The preflight deliberately does NOT enforce two things hard:
    without telemetry nothing is blocked (a blind bolt would be worse
    than a late error), and the disk never blocks — MC cannot today
    tell whether the weights are already on the box (no "installed"
    field; ``agent_inventory`` is a directory scan without recipe reference).
    """
    frees_memory = frees_memory or set()
    need = recipe.min_vram_gb
    weights = recipe.est_weights_gb
    rows: list[dict[str, Any]] = []
    warnings: list[str] = []
    blocker: str | None = None

    for index, host in enumerate(boxes):
        cap = box_capacity(host)
        if cap is None:
            rows.append(_unknown_capacity(host))
            if need is not None:
                warnings.append(warn_capacity_unknown(host.slug))
            continue
        rows.append(cap)

        total = cap["mem_total_gb"]
        if need is not None and total is not None and total < need and blocker is None:
            blocker = reason_box_too_small(host.slug, total, need)

        free = cap["mem_available_gb"]
        if (
            need is not None
            and free is not None
            and free < need
            and host.id not in frees_memory
        ):
            warnings.append(warn_memory_tight(host.slug, free))

        # Disk only at the head: that is where the operator loads the weights, the
        # worker fetches its own (or already has them).
        disk_free = cap["disk_free_gb"]
        if index == 0 and weights is not None and disk_free is not None and disk_free < weights:
            warnings.append(warn_disk_tight(host.slug, disk_free, weights))

    return {
        "ok": blocker is None,
        "blocker": blocker,
        "warnings": warnings,
        "boxes": rows,
    }


async def probe_running(
    runtime: Runtime, *, host: ResolvedHost | None = None
) -> bool:
    """Is THIS instance healthy? Never guessed — and for host engines never
    decided by the port alone.

    WHY THE PORT ALONE IS NOT ENOUGH (live findings 2026-09-03)
    -----------------------------------------------------------
    Several recipes on one box use the same port. If a FOREIGN engine answers there,
    the list considered an instance running that was never
    started — first seen with a host engine without a handle, two
    hours later with an evicted Docker recipe whose container had
    long ended while its successor answered on the same port.

    Both times the same cause and therefore the same rule as in
    ``runtime_manager.get_runtime_state``: the ANCHOR must run on the box
    AND the port must answer. Anchor means container name for Docker engines,
    handle for host engines (``runtime_manager.runtime_anchor_names``).

    Two deliberate exceptions:

    * A host engine WITHOUT a stored handle is never "running" — there is
      no evidence, and an unproven "running" is exactly the lie that blocked
      the switcher.
    * A runtime without an anchor or without an SSH box (cloud, LM Studio, locally
      running containers) keeps the plain port probe: there is nothing
      better to ask, and a stricter rule would make it invisible
      without ever having prevented a lie.

    Separate function so tests can replace it without touching the network.
    """
    from app.services import runtime_manager

    registry = runtime.to_registry_dict()
    names = runtime_manager.runtime_anchor_names(registry)
    if not names and runtime.runtime_type == SSH_PROCESS_ENGINE:
        return False
    if names and host is not None:
        try:
            alive = await runtime_manager.anchor_running(registry, host=host)
        except Exception as exc:  # noqa: BLE001
            # Box not reachable = no evidence. We only claim "running"
            # if we have seen it.
            logger.debug("probe: anchor check failed for %s: %s", runtime.slug, exc)
            return False
        if not alive:
            return False
    elif names and runtime.runtime_type == SSH_PROCESS_ENGINE:
        # Without a resolved box the SSH check would fall back to the default host
        # of the settings and ask the wrong machine. Better
        # no evidence than evidence from elsewhere.
        return False

    return await runtime_manager._probe_http(  # noqa: SLF001 — same probe as get_runtime_state
        runtime.endpoint, runtime.healthcheck_path or "/v1/models"
    )


# ── The list ─────────────────────────────────────────────────────────────────


async def _load_fleet(
    session: AsyncSession,
) -> tuple[list[LocalRecipe], list[Host], list[Runtime], dict[uuid.UUID, list[RuntimeHost]]]:
    recipes = list(
        (await session.exec(select(LocalRecipe).where(LocalRecipe.enabled == True))).all()  # noqa: E712
    )
    hosts = list((await session.exec(select(Host).where(Host.enabled == True))).all())  # noqa: E712
    runtimes = list(
        (
            await session.exec(
                select(Runtime).where(
                    Runtime.enabled == True,  # noqa: E712
                    Runtime.host_id.is_not(None),
                    # ADR-078: a slot row is not an engine but the
                    # placeholder for the one currently running. It must NEVER
                    # occupy a box — otherwise every box would consider itself occupied.
                    Runtime.is_slot == False,  # noqa: E712
                )
            )
        ).all()
    )
    members: dict[uuid.UUID, list[RuntimeHost]] = {}
    if runtimes:
        rows = (
            await session.exec(
                select(RuntimeHost).where(RuntimeHost.runtime_id.in_([rt.id for rt in runtimes]))
            )
        ).all()
        for row in rows:
            members.setdefault(row.runtime_id, []).append(row)
    return recipes, hosts, runtimes, members


def runtime_host_ids(runtime: Runtime, members: dict[uuid.UUID, list[RuntimeHost]]) -> list[uuid.UUID]:
    """All boxes this instance occupies: head plus members.

    A cluster occupies BOTH boxes, even if only the head is in
    ``runtimes.host_id`` — otherwise the worker box would count as free and the
    next start would pull it away from under the running cluster.
    """
    ids = [runtime.host_id] if runtime.host_id else []
    ids.extend(m.host_id for m in members.get(runtime.id, []))
    return ids


class FleetState:
    """A view of the fleet: who is currently running where (one probe per instance).

    A small class of its own, because both the list and the start ask the same
    question — "which box is occupied?" — and two answers to it would be exactly
    the disagreement ADR-077 abolished.
    """

    def __init__(
        self,
        recipes: list[LocalRecipe],
        hosts: list[Host],
        runtimes: list[Runtime],
        members: dict[uuid.UUID, list[RuntimeHost]],
        running_by_id: dict[uuid.UUID, bool],
    ) -> None:
        self.recipes = recipes
        self.hosts = hosts
        self.runtimes = runtimes
        self.members = members
        self.running_by_id = running_by_id
        self.host_by_id = {h.id: h for h in hosts}
        self.occupied: dict[uuid.UUID, list[Runtime]] = {}
        for rt in runtimes:
            if not running_by_id.get(rt.id):
                continue
            for hid in runtime_host_ids(rt, members):
                self.occupied.setdefault(hid, []).append(rt)
        self.exclusive_busy = {
            hid for hid, rts in self.occupied.items() if any(rt.exclusive_memory for rt in rts)
        }

    def hosts_of(self, runtime: Runtime) -> list[uuid.UUID]:
        return runtime_host_ids(runtime, self.members)

    def worker_member_runtimes(self, host_id: uuid.UUID) -> list[Runtime]:
        """Running instances that occupy this box as a MEMBER (their head is
        another box) — the occupation that ``runtimes.host_id`` does not show."""
        return [
            rt
            for rt in self.occupied.get(host_id, [])
            if rt.host_id != host_id
        ]


async def load_fleet_state(session: AsyncSession) -> FleetState:
    """Load the fleet and probe EVERY instance once (in parallel).

    All probes run at the same time; a box with 20 runtimes waits 5 s,
    not 100.
    """
    recipes, hosts, runtimes, members = await _load_fleet(session)
    resolved_by_host_id = {h.id: resolved_host_from_row(h) for h in hosts if host_can_ssh(h)}
    probes = await asyncio.gather(
        *(probe_running(rt, host=resolved_by_host_id.get(rt.host_id)) for rt in runtimes),
        return_exceptions=True,
    )
    running_by_id = {rt.id: (result is True) for rt, result in zip(runtimes, probes)}
    return FleetState(recipes, hosts, runtimes, members, running_by_id)


def recipe_env_ready(recipe: LocalRecipe) -> bool:
    """Can MC store the box addresses for this recipe?

    Only a real question for two-box recipes — a solo recipe needs no
    second address and is therefore always "ready".
    """
    if recipe_nodes(recipe.topology) < 2:
        return True
    return bool((recipe.env_file or "").strip()) and bool(recipe.env_map)


def boxes_freed_by_start(
    state: FleetState, recipe: LocalRecipe, instance: Runtime | None
) -> set[uuid.UUID]:
    """Boxes on which THIS start itself frees memory.

    An exclusive start evicts the exclusive instance on every box it
    occupies (``ensure_exclusive_host``, for a cluster worker first, then head).
    Warning about "only little free" on such a box would be wrong — the
    eviction is clearing it right now.
    """
    if not recipe_claims_box(recipe, instance):
        return set()
    return {
        hid
        for hid, rts in state.occupied.items()
        if any(rt.exclusive_memory for rt in rts)
    }


def _capacity_targets(
    state: FleetState,
    head: Host,
    nodes: int,
    candidate_workers: list[dict[str, Any]],
    own_other_boxes: set[uuid.UUID],
) -> list[Host]:
    """The boxes this start would occupy — head first.

    For a solo recipe that is exactly the head. For a two-box recipe the box
    the start would take WITHOUT further input is added: the first candidate
    (worker role first), otherwise the second box of the own running
    cluster. If the operator picks another one in the dialog, the start checks it
    once more — with the same function.
    """
    targets = [head]
    if nodes < 2:
        return targets
    worker_id = None
    if candidate_workers:
        worker_id = _as_uuid(candidate_workers[0]["host_id"])
    elif own_other_boxes:
        worker_id = sorted(own_other_boxes, key=str)[0]
    worker = state.host_by_id.get(worker_id) if worker_id else None
    if worker is not None:
        targets.append(worker)
    return targets


async def list_host_recipes(session: AsyncSession, host: Host) -> list[dict[str, Any]]:
    """All released recipes from the point of view of ONE box — exactly the contract schema.

    Occupation comes from ``runtimes.host_id`` (head) + ``runtime_hosts``
    (members) + a live health probe per instance.
    """
    state = await load_fleet_state(session)
    recipes, hosts, runtimes = state.recipes, state.hosts, state.runtimes
    running_by_id = state.running_by_id
    host_slug_by_id = {h.id: h.slug for h in hosts}
    occupied = state.occupied

    def _hosts_of(rt: Runtime) -> list[uuid.UUID]:
        return state.hosts_of(rt)

    # Really free boxes (worker role first, P2) — for a NEW start.
    # P3: only boxes with SSH access, because the duo start first checks whether BOTH
    # boxes answer. A box that is selectable in the dialog and rejected
    # on click would be exactly the dishonesty ADR-077 abolished.
    free_workers = worker_candidates(
        [h for h in hosts if host_can_ssh(h)], host, foreign_exclusive_busy(state, host)
    )
    ssh_ok = host_can_ssh(host)

    entries: list[dict[str, Any]] = []
    for recipe in recipes:
        matching = [rt for rt in runtimes if recipe_matches_runtime(recipe, rt)]
        instance = best_instance(recipe, (rt for rt in matching if rt.host_id == host.id))
        running = bool(instance is not None and running_by_id[instance.id])

        busy_hosts = sorted(
            {
                host_slug_by_id[hid]
                for rt in matching
                if running_by_id[rt.id]
                for hid in _hosts_of(rt)
                if hid in host_slug_by_id
            }
        )

        nodes = recipe_nodes(recipe.topology)
        reason: str | None = None
        own_busy = {hid for rt in matching if running_by_id[rt.id] for hid in _hosts_of(rt)}
        # Candidates = really free boxes (for a NEW start, P3). For the
        # question "does the recipe fit this pair?" the box the OWN running
        # duo occupies counts too — otherwise a running
        # cluster would show up as "no free second box" (live finding 02.09.).
        candidate_workers = free_workers if nodes >= 2 else []
        own_other_boxes = own_busy - {host.id}
        if nodes >= 2:
            fit = "duo" if (candidate_workers or own_other_boxes) else "none"
            if fit == "none":
                reason = REASON_NO_SECOND_BOX
        else:
            fit = "solo"

        command_ok = bool((instance.launch_command or "").strip()) if instance else has_launch_command(recipe)
        if not command_ok:
            reason = REASON_NO_COMMAND
        handle_ok = not recipe_needs_handle(recipe) or bool(recipe_handle(recipe, instance))
        if command_ok and not handle_ok:
            reason = REASON_NO_HANDLE
        # P3: a two-box recipe without an .env mapping cannot be started by MC —
        # that is known without network access, so grey instead of "click and fail".
        env_ready = recipe_env_ready(recipe)
        if command_ok and handle_ok and not env_ready:
            reason = REASON_NO_ENV_MAP

        # P4 "preflight": does the box carry the recipe at all? Checked are the
        # head and — for a two-box recipe — the box the start would take without
        # further input (first candidate, otherwise the one of the own
        # running cluster).
        capacity = evaluate_capacity(
            recipe,
            _capacity_targets(state, host, nodes, candidate_workers, own_other_boxes),
            frees_memory=boxes_freed_by_start(state, recipe, instance),
        )
        if command_ok and handle_ok and env_ready and capacity["blocker"]:
            reason = capacity["blocker"]

        startable = command_ok and handle_ok and env_ready and capacity["ok"] and fit != "none"
        if running:
            # A running recipe is set, not startable — the reason says
            # that, instead of claiming "no free box" or "port busy".
            startable = False
            reason = REASON_RUNNING

        # Port collision on THIS box: only a blocker that the start does not
        # clear itself counts. An exclusive runtime is evicted by an
        # exclusive start (ensure_exclusive_host) — that is the
        # normal recipe SWITCH, not a collision.
        # normale Rezept-WECHSEL, keine Kollision.
        port = recipe.port
        if startable and not running and port is not None:
            claims = recipe_claims_box(recipe, instance)
            for other in occupied.get(host.id, []):
                if instance is not None and other.id == instance.id:
                    continue
                if endpoint_port(other.endpoint) != port:
                    continue
                if claims and other.exclusive_memory:
                    continue
                startable = False
                reason = reason_port_busy(port, other.display_name)
                break

        if startable and not ssh_ok:
            startable = False
            reason = REASON_NO_SSH

        entries.append(
            {
                "slug": recipe.slug,
                "display_name": recipe.display_name,
                "engine": recipe.engine,
                "topology": {"nodes": nodes},
                "port": port,
                "instance_runtime_id": str(instance.id) if instance else None,
                "running": running,
                "startable": startable,
                "fit": fit,
                "reason": reason,
                "busy_hosts": busy_hosts,
                "candidate_workers": candidate_workers if nodes >= 2 else [],
                # P3: tells the UI whether the duo dialog has anything
                # to choose at all. Solo recipes are always ready.
                "env_ready": env_ready,
                # P4: the numbers read plus the soft hints. Hard
                # violations are in ``reason`` like everything else.
                "capacity": {
                    "ok": capacity["ok"],
                    "warnings": capacity["warnings"],
                    "boxes": capacity["boxes"],
                },
            }
        )

    # Contract: running first, then startable, then grey — by name within each.
    entries.sort(
        key=lambda e: (0 if e["running"] else 1 if e["startable"] else 2, e["display_name"].lower())
    )
    return entries


# ── The start ────────────────────────────────────────────────────────────────


async def _unique_runtime_slug(session: AsyncSession, base: str) -> str:
    """``<recipe>-<box>``, capped at 64 characters, with a suffix on collision."""
    base = "".join(c if c.isalnum() or c in "-_" else "-" for c in base).strip("-") or "recipe"
    taken = set((await session.exec(select(Runtime.slug))).all())
    candidate = base[:64]
    counter = 2
    while candidate in taken:
        suffix = f"-{counter}"
        candidate = base[: 64 - len(suffix)] + suffix
        counter += 1
    return candidate


def _endpoint_for(host: ResolvedHost, port: int) -> str:
    from app.services import runtime_manager

    return f"http://{runtime_manager._host_ip(host)}:{port}/v1"  # noqa: SLF001 — same address choice as vllm/discover


async def build_runtime_from_recipe(
    session: AsyncSession, recipe: LocalRecipe, host: Host, resolved: ResolvedHost
) -> Runtime:
    """The instance of a recipe on a box — the same fields the box wizard
    creates today via ``POST /runtimes``, plus ``topology`` copied from the
    catalog (contract) and ``recipe_slug`` as the explicit back-link.

    Raises ValueError if no start command can result (no template,
    no engine default, broken placeholder) — the caller turns that into
    a 422 "Start command missing".
    """
    runtime_slug = await _unique_runtime_slug(session, f"{recipe.slug}-{host.slug}")
    port = int(recipe.port or DEFAULT_PORT)
    template = recipe.launch_template or launch_template.DEFAULT_TEMPLATES.get(recipe.engine)
    # A container name only where the command also assigns it. Wrappers
    # that name their containers themselves (``uvx sparkrun run``) get
    # none — otherwise ``docker start <name>`` would hit nothing and the
    # label search is the way start_runtime takes for them anyway.
    container_name = (
        f"mc-{runtime_slug}" if template and "{container_name}" in template else None
    )
    command = launch_template.build_launch_command(
        engine=recipe.engine,
        model_identifier=recipe.model_identifier,
        slug=runtime_slug,
        port=port,
        launch_template=recipe.launch_template,
        container_name=container_name,
        ctx=recipe.context_len,
        env=recipe.env,
    )
    stop_command = (
        launch_template.render_launch_template(
            recipe.stop_template,
            {
                "port": port,
                "model": recipe.model_identifier,
                "slug": runtime_slug,
                "container_name": container_name or f"mc-{runtime_slug}",
                "image": "-",
                "src_dir": launch_template.DEFAULT_SRC_DIR,
                "gguf_dir": launch_template.DEFAULT_GGUF_DIR,
                "ctx": recipe.context_len or 0,
                "env_yaml": launch_template.render_compose_env(recipe.env),
            },
        )
        if recipe.stop_template
        else None
    )
    return Runtime(
        slug=runtime_slug,
        display_name=recipe.display_name,
        runtime_type=recipe.engine,
        endpoint=_endpoint_for(resolved, port),
        # None lets runtime_manager choose the engine default (/health for
        # llama.cpp, /v1/models otherwise) — as in the box wizard.
        healthcheck_path=None,
        model_identifier=recipe.model_identifier,
        container_name=container_name,
        launch_command=command,
        stop_command=stop_command,
        process_name=recipe.process_name,
        # Catalog field ``exclusive`` = truth, heuristic (min_vram_gb
        # set) = fallback — see recipe_is_exclusive. Only that way the
        # eviction (ensure_exclusive_host) also applies to instances that were not
        # created by hand.
        exclusive_memory=recipe_is_exclusive(recipe),
        host_id=host.id,
        max_context_len=recipe.context_len,
        topology={"nodes": recipe_nodes(recipe.topology), "recipe_slug": recipe.slug},
        # Vision capability (W3, 2026-09-06) from the catalog into the instance —
        # without this copy every freshly created recipe instance would stay at the
        # safe default false, whatever the catalog says.
        supports_vision=recipe.supports_vision,
        # Page-cache care on start (host_memory_prep) — the recipe
        # says whether its engine tolerates it; the instance carries it on.
        drop_page_cache=recipe.drop_page_cache,
        enabled=True,
    )


def foreign_exclusive_busy(state: FleetState, head: Host) -> set[uuid.UUID]:
    """Boxes occupied by FOREIGN exclusive instances.

    Foreign = the head of the occupying instance is another box. Instances
    with this head are evicted by a start from here anyway (worker first, then
    head) — their worker box is therefore a valid candidate. Without this
    distinction a running cluster could never be replaced by another:
    "no free second box", although the box is only occupied by its own
    predecessor (live finding 2026-09-04).
    """
    return {
        hid
        for hid, rts in state.occupied.items()
        if any(
            rt.exclusive_memory
            and rt.host_id != head.id
            and not _plain_solo_on(state, rt, hid)
            for rt in rts
        )
    }


def _plain_solo_on(state: FleetState, rt: Runtime, box_id: uuid.UUID) -> bool:
    """Is ``rt`` a one-box runtime whose own box is ``box_id``?

    Such a solo is evictable for a duo start exactly like the old duo in
    Duo->Duo: the start frees the worker box first (``ensure_exclusive_host``
    with ``host_id``), then the head. The operator 19.10.: Solo<->Duo on the same
    boxes must work with engines running. A duo of ANOTHER head (as head or as
    worker) stays busy — stopping it would take a box away from a third one.
    """
    from app.services.runtime_membership import topology_nodes

    return (
        rt.host_id == box_id
        and not state.members.get(rt.id)
        and topology_nodes(rt.topology) < 2
    )


def duo_worker_candidates(
    state: FleetState, head: Host, instance: Runtime | None
) -> list[dict[str, Any]]:
    """The boxes that could become workers NOW — from the point of view of this start.

    Difference from the list: the own running instance does NOT count here as
    occupation. Otherwise a running cluster could never be restarted — its
    worker box would be blocked by itself.
    """
    ssh_hosts = [h for h in state.hosts if host_can_ssh(h)]
    return worker_candidates(ssh_hosts, head, foreign_exclusive_busy(state, head))


#: Installing a two-box recipe: the named second box does not exist
#: (or it is the head itself, or MC cannot reach it via SSH).
def reason_install_worker_invalid(name: str) -> str:
    return (
        f"'{name}' cannot be the second box of this installation — "
        f"it must be another box with SSH access."
    )


#: Installing a two-box recipe into another folder: the `.env`
#: is in the catalog as a fixed path, it would then lie next to the clone.
REASON_INSTALL_SRC_DIR = (
    "Two-box recipes install into their default folder — that is where the "
    "catalog expects their .env (env_file). Another folder (src_dir) is not possible here."
)


@dataclass
class DuoInstallPlan:
    """What a two-box installation fixes before the first SSH command."""

    worker: Host
    #: The lines for the recipe's `.env` — the same as on start.
    env_values: dict[str, str]
    #: The values of the placeholders ``{worker_ssh}`` & co. for the install_template.
    placeholders: dict[str, str]


async def plan_duo_install(
    session: AsyncSession,
    head: Host,
    recipe: LocalRecipe,
    *,
    worker_host_id: str | None = None,
    port: int | None = None,
    src_dir: str | None = None,
) -> DuoInstallPlan:
    """Choose the worker and render the `.env` lines — no network, no writing.

    The same rules as on start (P3), with one difference: occupation
    does not count. An installation evicts nothing — it puts image and
    weights on the second box, even if another model is currently running
    there. So all other boxes with SSH access are candidates, in the
    order of :func:`worker_candidates` (``role=worker`` first).

    Raises :class:`RecipeStartError` (422/409) with a sentence.
    """
    from app.services import recipe_env

    if not recipe_env_ready(recipe):
        raise RecipeStartError(422, REASON_NO_ENV_MAP)
    if src_dir and src_dir.rstrip("/") != launch_template.DEFAULT_SRC_DIR:
        raise RecipeStartError(422, REASON_INSTALL_SRC_DIR)

    hosts = (await session.exec(select(Host))).all()
    candidates = worker_candidates([h for h in hosts if host_can_ssh(h)], head, set())
    if worker_host_id:
        match = next((c for c in candidates if c["host_id"] == str(worker_host_id)), None)
        if match is None:
            # Not in the list means: unknown, the head itself, or without SSH.
            named = next((h for h in hosts if str(h.id) == str(worker_host_id)), None)
            raise RecipeStartError(
                409, reason_install_worker_invalid(named.slug if named else str(worker_host_id))
            )
    elif candidates:
        match = candidates[0]
    else:
        raise RecipeStartError(409, REASON_NO_FREE_WORKER)
    worker = next(h for h in hosts if str(h.id) == match["host_id"])

    install_port = int(port or recipe.port or DEFAULT_PORT)
    try:
        env_values = recipe_env.render_env_map(recipe.env_map, head, worker, port=install_port)
    except ValueError as exc:
        raise RecipeStartError(422, str(exc)) from exc
    if not env_values:
        raise RecipeStartError(422, REASON_NO_ENV_MAP)
    values = recipe_env.placeholder_values(head, worker, install_port)
    placeholders = {
        name: value
        for name, value in values.items()
        if name in recipe_env.ADDRESS_PLACEHOLDERS and value is not None
    }
    return DuoInstallPlan(worker=worker, env_values=env_values, placeholders=placeholders)


async def _require_ssh_alive(host: Host) -> None:
    """Does the box answer at all? A ``true`` over SSH, otherwise 502 with a sentence.

    Runs BEFORE any eviction: clearing a box and only then noticing
    that the second one is not reachable at all would be exactly the incident of
    2026-09-03 on a large scale (model dead, cluster never started).
    """
    from app.services import runtime_manager

    try:
        _, _, code = await runtime_manager._ssh_run(  # noqa: SLF001 — the one SSH primitive
            "true", host=resolved_host_from_row(host), timeout=15
        )
    except Exception as exc:  # noqa: BLE001
        raise RecipeStartError(502, reason_host_unreachable(host.slug)) from exc
    if code != 0:
        raise RecipeStartError(502, reason_host_unreachable(host.slug))


async def set_runtime_members(
    session: AsyncSession,
    runtime: Runtime,
    head: Host,
    worker: Host,
    *,
    running: bool | None = None,
    commit: bool = True,
) -> None:
    """Record a duo's two boxes — kept for one release; the writer moved.

    ``runtime_hosts`` is written only by :mod:`app.services.runtime_membership`
    (ADR-096 §1). This wrapper keeps the old call shape (head + worker) and
    turns a refused write into :class:`RecipeStartError` with the same status
    and sentence.
    """
    from app.services import runtime_membership

    try:
        await runtime_membership.set_members(
            session,
            runtime,
            runtime_membership.duo(head.id, worker.id),
            running=running,
            commit=commit,
        )
    except runtime_membership.MembershipError as exc:
        raise RecipeStartError(exc.status, exc.detail) from exc


async def clear_runtime_members(
    session: AsyncSession, runtime: Runtime, *, running: bool | None = None, commit: bool = True
) -> None:
    """Demote a duo to solo — kept for one release; see :func:`set_runtime_members`."""
    from app.services import runtime_membership

    try:
        await runtime_membership.clear_members(session, runtime, running=running, commit=commit)
    except runtime_membership.MembershipError as exc:
        raise RecipeStartError(exc.status, exc.detail) from exc


async def recorded_worker_id(session: AsyncSession, runtime_id: uuid.UUID) -> uuid.UUID | None:
    """The worker box ``runtime_hosts`` holds for this runtime, if any."""
    from app.services import runtime_membership

    return await runtime_membership.recorded_worker_id(session, runtime_id)


def reason_duo_role_conflict(box_slug: str, other_runtime: str) -> str:
    return (
        f"Box '{box_slug}' would be head in one duo and worker in another "
        f"('{other_runtime}') — two duos in opposite directions evict each "
        f"other on every start. Use the same head/worker direction."
    )


async def check_duo_pair(
    session: AsyncSession, runtime: Runtime, head: Host, worker: Host
) -> None:
    """May ``worker`` be this duo's second box? Same rule as the recipe start.

    For the DB-CRUD path (POST/PATCH /runtimes/db). Two checks, no new rule:

    1. **The recipe-start candidate rule** — :func:`duo_worker_candidates`
       (SSH-capable, not the head, not held by a foreign RUNNING exclusive
       instance). Only the instances that could actually block the worker box
       are probed — a CRUD write should not probe the whole fleet.
    2. **One direction per pair** — a box that is the head of one duo must
       not be the worker of another (and vice versa). Two duos on the same
       pair in the same direction stay allowed (live: two recipes on one
       head→worker pair). Opposite directions make every start of one evict
       the other on both boxes — the watcher's autostart then flaps them.

    Raises :class:`RecipeStartError` (409) with one sentence.
    """
    recipes, hosts, runtimes, members = await _load_fleet(session)
    others = [rt for rt in runtimes if rt.id != runtime.id]

    for rt in others:
        worker_ids = {m.host_id for m in members.get(rt.id, []) if m.role == "worker"}
        if not worker_ids:
            continue
        if rt.host_id == worker.id:
            raise RecipeStartError(409, reason_duo_role_conflict(worker.slug, rt.slug))
        if head.id in worker_ids:
            raise RecipeStartError(409, reason_duo_role_conflict(head.slug, rt.slug))

    resolved_by_host_id = {h.id: resolved_host_from_row(h) for h in hosts if host_can_ssh(h)}
    could_block = [
        rt
        for rt in others
        if rt.exclusive_memory
        and rt.host_id != head.id
        and worker.id in runtime_host_ids(rt, members)
    ]
    probes = await asyncio.gather(
        *(probe_running(rt, host=resolved_by_host_id.get(rt.host_id)) for rt in could_block),
        return_exceptions=True,
    )
    running_by_id = {rt.id: (result is True) for rt, result in zip(could_block, probes)}
    state = FleetState(recipes, hosts, runtimes, members, running_by_id)
    if not any(c["host_id"] == str(worker.id) for c in duo_worker_candidates(state, head, runtime)):
        raise RecipeStartError(409, reason_worker_not_free(worker.slug))


async def start_recipe_on_host(
    session: AsyncSession,
    host: Host,
    recipe: LocalRecipe,
    worker_host_id: str | None = None,
    resume_paused: bool = False,
) -> dict[str, Any]:
    """Start a recipe on a box — solo or cluster (P3).

    An instance that exists but is paused (``enabled = false``) is reused,
    never duplicated: without ``resume_paused`` the start is a 409
    (:func:`paused_instance_detail`); with it the row is switched back on —
    only after every offline check passed — and started.

    No DB transaction stays open across a box step (SSH, engine probe,
    eviction, the start itself): :func:`_end_transaction` before each.

    ``host`` is always the HEAD: the box MC talks to. For a
    two-box recipe three steps are added, no more (ADR-077, rule 5 —
    no new multi-host start code):

    1. choose the worker box (``worker_host_id`` or the first free candidate),
    2. write the addresses into the recipe's `.env` on the head —
       the start script fetches its worker from there itself,
    3. record the membership in ``runtime_hosts``, so the next
       question "is this box free?" sees both boxes.

    Order on purpose: EVERYTHING that is known without network access (recipe
    released, start command, handle, .env mapping, free worker box) is
    checked BEFORE anything on a box is touched. Only then
    reachability, eviction (worker first, then head), `.env`, start.

    Raises :class:`RecipeStartError` with HTTP status + sentence.
    """
    from app.services import (
        recipe_env,
        runtime_grace,
        runtime_manager,
        runtime_propagation,
        runtime_readiness,
        slot_runtimes,
    )

    if not recipe.enabled:
        raise RecipeStartError(409, REASON_RECIPE_HIDDEN)
    if not host_can_ssh(host):
        raise RecipeStartError(409, REASON_NO_SSH)

    nodes = recipe_nodes(recipe.topology)
    resolved = resolved_host_from_row(host)
    state = await load_fleet_state(session)
    instance = best_instance(recipe, (rt for rt in state.runtimes if rt.host_id == host.id))
    paused = False
    if instance is None:
        instance = await _find_paused_instance(session, recipe, host)
        if instance is not None:
            if not resume_paused:
                raise RecipeStartError(409, paused_instance_detail(instance))
            paused = True

    # BEFORE creating the instance: a host engine without a handle must not
    # even enter the start path. Otherwise MC creates a row, clears the box
    # (eviction) — and then fails on a condition that was known from the
    # start (incident 2026-09-03).
    command_ok = (
        bool((instance.launch_command or "").strip())
        if instance is not None
        else has_launch_command(recipe)
    )
    if command_ok and recipe_needs_handle(recipe) and not recipe_handle(recipe, instance):
        raise RecipeStartError(422, REASON_NO_HANDLE)

    # Is exactly this recipe already running? Then there is nothing to switch — and above
    # all nothing to touch: no `.env`, no worker eviction, no
    # transition marker, no memory prep (live 2026-10-01, 19:49: a
    # second TensorFold start waited 180 s for memory that TensorFold
    # itself held, and ended with 400). Read only; an instance without a
    # start command falls through below to its own sentence as before.
    if instance is not None and command_ok:
        await _end_transaction(session)
        already = await runtime_manager.already_running(instance.model_dump(), host=resolved)
        if already is not None:
            # Nothing to switch — but the membership must be true (ADR-096
            # §1.3): a running duo without rows is filled from known data
            # (an explicit worker or the legacy topology field); a running duo
            # asked to move to another worker box is a 409, never a silent
            # rewrite while the engine still uses the old box.
            worker_id = await _fill_running_members(
                session, instance, host, nodes, worker_host_id, state
            )
            if paused:
                await _resume_paused_instance(session, instance)
            worker_row = state.host_by_id.get(worker_id) if worker_id else None
            return {
                "ok": True,
                "already_running": True,
                "message": already.get("message"),
                "runtime_id": str(instance.id),
                "runtime_slug": instance.slug,
                "created": False,
                "worker_host_id": str(worker_id) if worker_id else None,
                "worker_slug": worker_row.slug if worker_row is not None else None,
                "env_written": [],
                "switch_lock": {"state": "no_switch", "unknown": []},
                "resumed": paused,
            }

    worker: Host | None = None
    env_values: dict[str, str] = {}
    if nodes >= 2:
        if not recipe_env_ready(recipe):
            raise RecipeStartError(422, REASON_NO_ENV_MAP)
        candidates = duo_worker_candidates(state, host, instance)
        if not worker_host_id and instance is not None:
            # A known duo restarts with ITS worker (runtime_hosts), not with
            # whichever free box happens to come first in the list.
            recorded = await recorded_worker_id(session, instance.id)
            if recorded is not None:
                worker_host_id = str(recorded)
        if worker_host_id:
            match = next((c for c in candidates if c["host_id"] == str(worker_host_id)), None)
            if match is None:
                named = state.host_by_id.get(_as_uuid(worker_host_id))
                raise RecipeStartError(
                    409, reason_worker_not_free(named.slug if named else str(worker_host_id))
                )
            worker = state.host_by_id[_as_uuid(match["host_id"])]
        elif candidates:
            worker = state.host_by_id[_as_uuid(candidates[0]["host_id"])]
        else:
            raise RecipeStartError(409, REASON_NO_FREE_WORKER)
        # ``{port}``: the port the instance's endpoint points at — an existing
        # instance keeps its own, a new one gets the recipe's (same rule as
        # build_runtime_from_recipe).
        port = (endpoint_port(instance.endpoint) if instance is not None else None) or int(
            recipe.port or DEFAULT_PORT
        )
        try:
            env_values = recipe_env.render_env_map(recipe.env_map, host, worker, port=port)
        except ValueError as exc:
            raise RecipeStartError(422, str(exc)) from exc
        if not env_values:
            raise RecipeStartError(422, REASON_NO_ENV_MAP)
    else:
        # Solo on a box that currently works as the second box of a running
        # cluster: the cluster is not in this box's ``runtimes.host_id``,
        # but occupies it anyway (membership, see
        # runtime_host_ids). Without this check a solo start would pull the box
        # out from under the running cluster.
        #
        # The operator 19.10. (Solo<->Duo on the same boxes): a solo that claims the
        # box exclusively EVICTS the duo — ``start_runtime`` →
        # ``ensure_exclusive_host`` also stops runtimes that use this box as a
        # member, through the duo's own stop command (both boxes). Only a
        # solo that does not claim the box would load next to the duo's
        # worker; that one stays refused.
        blocker = next(iter(state.worker_member_runtimes(host.id)), None)
        if blocker is not None and not recipe_claims_box(recipe, instance):
            raise RecipeStartError(409, reason_box_is_worker(blocker.display_name))

    # Head launcher (docs/specs/head-launcher.md §6.7): never pull an engine
    # from under a working head. Only a DISPLACEMENT is refused — another
    # recipe on a box whose engine answers. Recovering a dead engine (nothing
    # running on the boxes, e.g. the watcher's duo autostart) passes.
    # The head rule is inert while settings.heads_enabled is off; the switch
    # lock (no switch while the old engine reports running requests, E1) is
    # always on — here, before anything on a box is touched.
    from app.services.heads import box_guard

    affected_boxes = [host.id] + ([worker.id] if worker is not None else [])
    occupants = [rt for hid in affected_boxes for rt in state.occupied.get(hid, [])]
    displaces = any(instance is None or rt.id != instance.id for rt in occupants)
    box_guard.check_displacement(affected_boxes, "switch", displaces_engine=displaces)
    await _end_transaction(session)
    lock_unknown = await box_guard.check_engine_idle(occupants) if displaces else []

    # P4 "preflight": do the numbers fit? Known without network access, so it runs
    # HERE — before the instance, before the `.env`, before any eviction.
    # The same sentence as in the list, so nobody gets two explanations for
    # the same thing. Soft hints stop nothing: the numbers
    # are estimates, and the operator may know more than we do.
    capacity = evaluate_capacity(
        recipe,
        [host] + ([worker] if worker is not None else []),
        frees_memory=boxes_freed_by_start(state, recipe, instance),
    )
    if capacity["blocker"]:
        raise RecipeStartError(409, capacity["blocker"])

    created = False
    if instance is None:
        try:
            instance = await build_runtime_from_recipe(session, recipe, host, resolved)
        except ValueError as exc:
            # No template and no default → the contract sentence; any other
            # template error (placeholder, label) stays readable behind it.
            raise RecipeStartError(422, f"{REASON_NO_COMMAND} — {exc}") from exc
        session.add(instance)
        await session.commit()
        await session.refresh(instance)
        created = True
    elif not (instance.launch_command or "").strip():
        raise RecipeStartError(422, REASON_NO_COMMAND)
    elif paused:
        # Every offline check passed — only now does the pause come off.
        await _resume_paused_instance(session, instance)

    env_written: list[str] = []
    if worker is not None:
        # WHICH second box is meant is, from now on, only in runtime_hosts
        # (ADR-096 §1.5) — the watcher later restarts the cluster with exactly
        # that one. ``topology`` only carries count + recipe now; an
        # old ``worker_host_id`` entry is dropped in the process.
        from app.services import runtime_membership

        topology = runtime_membership.without_legacy_worker(dict(instance.topology or {})) or {}
        topology.update({"nodes": nodes, "recipe_slug": recipe.slug})
        instance.topology = topology
        session.add(instance)
        await session.commit()
        await session.refresh(instance)
        # Not running: ``already_running`` said so above (or the instance is
        # new). Occupancy is NOT checked here — the worker box is evicted
        # right below, that is how Duo→Duo on the same boxes works.
        await set_runtime_members(session, instance, host, worker, running=False)
        await _end_transaction(session)

        await _require_ssh_alive(host)
        await _require_ssh_alive(worker)

        # Eviction across all members: first the worker box, then the head
        # (``start_runtime`` clears that one itself via ``ensure_exclusive_host``).
        # The other way round the head would briefly stand empty while the worker box still
        # holds the old model — and the start would run into a half-occupied box.
        if instance.exclusive_memory:
            # The eviction ends this session's transaction after its reads,
            # before it stops anything (SSH, minutes).
            freed = await runtime_manager.ensure_exclusive_host(
                instance.model_dump(),
                host=resolved_host_from_row(worker),
                session=session,
                host_id=worker.id,
            )
            await runtime_manager._emit_exclusive_event(instance.slug, freed, box="worker")
            if not freed.get("ok"):
                raise RecipeStartError(409, str(freed.get("message")))

        env_written = await recipe_env.upsert_env_file(
            resolved_host_from_row(host), recipe.env_file or "", env_values
        )

    # The box's autostart recipe is NOT set here, but only
    # when the watcher sees the new instance answer
    # (``runtime_watcher._confirm_autostart_recipe``). A recipe that never
    # comes up must not displace its predecessor from autostart
    # (live 2026-09-05: DeepSeek failed, GLM never came back).
    # ── Slot row of the head box: transition marker BEFORE the start (ADR-078) ──
    # The grace marker hangs on the slug (``runtime_grace``). The switcher sets
    # it on the RECIPE row — the slot row has a different slug and
    # counted failed attempts during the 8–30 min load time, fired
    # ``runtime.unreachable`` after three probes and called auto-recovery. On EVERY
    # switch (architecture review 2026-09-05, B4). So we mark it
    # here too — the watcher clears the marker itself as soon as it answers.
    slot = await slot_runtimes.find_slot_runtime(session, host.id)
    if slot is not None:
        await runtime_grace.mark_switching(
            slot.slug, runtime_grace.PHASE_LOADING, runtime_grace.SOURCE_SWITCH
        )
    # The long one: memory prep (up to minutes) and the launch over SSH.
    await _end_transaction(session)

    try:
        result = await runtime_manager.start_runtime(instance.model_dump(), host=resolved)
    except Exception:
        if slot is not None:
            await runtime_grace.clear_switching(slot.slug)
        raise
    if not result.get("ok"):
        # No start = no switch: the marker must go, otherwise the
        # UI shows a "switching" for 20 minutes that never ends.
        if slot is not None:
            await runtime_grace.clear_switching(slot.slug)
        if result.get("switch_lock"):
            # The old engine got a request between our check and the eviction.
            raise RecipeStartError(409, result["switch_lock"])
        raise RecipeStartError(400, str(result.get("message") or "Start failed"))

    # Target model IMMEDIATELY into the slot row, not only after two watcher probes
    # (up to three minutes in which every agent asks for the old name and
    # gets 404). The watcher corrects later if the engine serves something
    # different from what the catalog says — the engine leads, MC follows.
    if slot is not None:
        try:
            previous_model = slot.model_identifier
            previous_ctx = (slot.max_context_len, slot.preferred_context_len)
            previous_vision = slot.supports_vision
            updated = await slot_runtimes.write_slot_state(
                session,
                host.id,
                model=recipe.model_identifier,
                # The instance row is the truth (built from the recipe,
                # possibly edited since — live 23.10.2026: a 262144 edit on
                # the instance lost to the recipe's 1M); the recipe is the
                # fallback for an instance without a window.
                context_len=instance.max_context_len or recipe.context_len,
                supports_vision=recipe.supports_vision,
            )
            # …and the agents on this row must learn about it too.
            # Why HERE and not in the watcher (live finding 2026-09-06): until
            # today the only sync trigger was the drift path
            # (``runtime_watcher._handle_drift``) — and after this
            # immediate write it no longer sees any drift, because the row already
            # carries the served name. Result: the ``omp.env`` in the container
            # kept the old ``OPENAI_MODEL``, and every request ran into a
            # 404 on a model the box no longer knows.
            # Flagged only on a REAL model change: a restart of
            # the same recipe should not send the whole fleet through the
            # reload path. Catching up ``agents.model`` and the
            # reload itself happen in the watcher's sync run
            # (``runtime_propagation._sync_one``) — here we only flag,
            # so a slow reload never blocks a start.
            #
            # Window and vision count the same (live 2026-10-01): GLM vLLM →
            # GLM TensorFold keeps the model name but changes the window
            # 250000 → 1048576. Without the flag the new window was only in the
            # row — the rendered ``OMP_CONTEXT_WINDOW`` of the agents stayed
            # old, and the watcher no longer saw any drift afterwards either.
            if updated is not None and (
                (updated.model_identifier or "") != (previous_model or "")
                or (updated.max_context_len, updated.preferred_context_len) != previous_ctx
                or updated.supports_vision != previous_vision
            ):
                flagged = await runtime_propagation.mark_agents_for_sync(session, updated)
                logger.info(
                    "slot: flagged %s agent(s) on %s (model %r → %r, window %r → %r)",
                    flagged, updated.slug, previous_model, updated.model_identifier,
                    previous_ctx[0], updated.max_context_len,
                )
        except Exception:  # noqa: BLE001 — a successful start stays successful
            logger.exception("slot: immediate write for box %s failed", host.slug)

    await runtime_readiness.invalidate_readiness(instance.slug)
    return {
        "ok": True,
        "message": result.get("message"),
        "runtime_id": str(instance.id),
        "runtime_slug": instance.slug,
        "created": created,
        "resumed": paused,
        "worker_host_id": str(worker.id) if worker is not None else None,
        "worker_slug": worker.slug if worker is not None else None,
        "env_written": env_written,
        "switch_lock": {
            "state": ("unknown" if lock_unknown else "idle") if displaces else "no_switch",
            "unknown": lock_unknown,
        },
    }


async def _fill_running_members(
    session: AsyncSession,
    instance: Runtime,
    host: Host,
    nodes: int,
    worker_host_id: str | None,
    state: "FleetState",
) -> uuid.UUID | None:
    """The already-running branch: verify or fill the members of a running duo.

    * solo recipe → nothing to do (solo runtimes have no rows);
    * rows exist → keep them; a different named worker is a 409;
    * no rows → fill from known data: the named worker, else the legacy
      ``topology.worker_host_id``. No known worker → leave it (the watcher
      reports ``members_incomplete``); never guess a box.
    """
    from app.services import runtime_membership

    if nodes < 2:
        return None
    recorded = await recorded_worker_id(session, instance.id)
    named = _as_uuid(worker_host_id)
    if recorded is not None:
        if named is not None and named != recorded:
            current = state.host_by_id.get(recorded)
            raise RecipeStartError(
                409,
                f"'{instance.slug}' is running with worker box "
                f"'{current.slug if current else recorded}' — stop it first, then "
                "change the boxes",
            )
        return recorded
    topology = instance.topology if isinstance(instance.topology, dict) else {}
    known = named or _as_uuid(topology.get(runtime_membership.LEGACY_WORKER_KEY))
    if known is None or known not in state.host_by_id:
        return None
    worker = state.host_by_id[known]
    if runtime_membership.topology_nodes(instance.topology) != nodes:
        topology = dict(topology)
        topology["nodes"] = nodes
        instance.topology = topology
        session.add(instance)
    await set_runtime_members(session, instance, host, worker, running=True)
    await _end_transaction(session)
    return known


def _as_uuid(value: Any) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (TypeError, ValueError):
        return None
