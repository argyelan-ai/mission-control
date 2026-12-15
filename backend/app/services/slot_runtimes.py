"""Slot runtimes — "an agent is bound to the box, not to the recipe" (ADR-078).

The problem in one sentence
---------------------------
On a head box ALL recipes listen on the same URL (convention: port 8000). The
recipe switcher swaps the model behind it. An agent bound to the runtime row of
one SPECIFIC recipe keeps asking for the old model name afterwards — the engine
no longer knows it and answers 404. Until now the only fix was an agent runtime
switch (container restart), which is expensive and fragile.

The solution
------------
ONE anchorless slot row per head box (``runtimes.is_slot = true``). Agents are
bound to it. The drift watcher writes into this row whatever the box is
currently serving (``runtime_watcher._served_answer_is_own`` deliberately lets
anchorless rows follow the engine: "drift IS the feature"), and the switcher
writes model + window into it right after a successful start, so nobody has to
wait for two watcher probes.

What this module does
---------------------
* :func:`ensure_slot_runtimes` — at backend start (lifespan), idempotent:
  creates missing slot rows and rebinds the box's agents to them.
* :func:`find_slot_runtime` / :func:`slot_display_name` / :func:`write_slot_state`
  — the helpers the switcher and the watcher use.

Generic, no device data
-----------------------
Which boxes an operator has lives in THEIR database. This module reads
``hosts`` and ``runtimes`` and derives everything from them — the repo contains
not a single hostname, no IP, no recipe name (rule 7, ADR-077).
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.host import Host
from app.models.runtime import Runtime
from app.services.runtime_window import apply_window

logger = logging.getLogger("mc.slot_runtimes")

#: The suffix that makes a slot row recognisable in the log as well. The TRUTH
#: is always ``runtimes.is_slot`` — the slug is only a readable name.
SLOT_SLUG_SUFFIX = "-slot"

#: The port a box with no running instance at all gets. 8000 is the port vLLM
#: and the usual recipe wrappers open when none is given (the same assumption
#: as ``recipe_switcher.DEFAULT_PORT``).
DEFAULT_SLOT_PORT = 8000

#: Runtime types MC starts on a box via a COMMAND. A box with at least one such
#: row is a box where recipes switch — so a box that needs a slot row.
COMMAND_DRIVEN_TYPES: frozenset[str] = frozenset(
    {"vllm_docker", "llamacpp_docker", "ssh_process"}
)

#: The agent kind that takes its provider from the runtime row (container with
#: rendered ``OPENAI_BASE_URL``/``OPENAI_MODEL``). Cloud harnesses (claude,
#: kimi, grok) are bound to their own rows and are never touched.
REBINDABLE_AGENT_RUNTIME = "cli-bridge"


def slot_slug(host_slug: str) -> str:
    """``<box>-slot``, auf 64 Zeichen gekappt (Spaltenbreite von ``runtimes.slug``)."""
    base = (host_slug or "box").strip()
    return f"{base[: 64 - len(SLOT_SLUG_SUFFIX)]}{SLOT_SLUG_SUFFIX}"


def slot_display_name(host: Host, endpoint: str, model: str | None) -> str:
    """"<box> :8000 · <model>" — the name the UI shows ("<box> :8000 · —" with
    no model). Language-neutral on purpose: the name is stored once and shown
    on German and English screens alike, so it carries no words (language
    audit 2026-12-04, finding 43: "(aktuell: kein Modell)" on the English UI).

    Deliberately composed SERVER-SIDE and rebuilt at every place where the
    row's model changes (creation, switcher start, watcher drift). A name that
    is written once and never touched again would be a lie after the first
    recipe change — and ADR-078 was meant to abolish exactly such lies.
    """
    port = None
    try:
        port = urlsplit(endpoint).port
    except ValueError:
        port = None
    label = f"{host.display_name or host.slug} :{port or DEFAULT_SLOT_PORT}"
    return f"{label} · {model or '—'}"


def _host_address(host: Host) -> str | None:
    """The address the AGENTS use to reach the box.

    ``tailscale_host`` first, ``ssh_host`` as fallback — and this is
    deliberately the reverse of starting and stopping.

    Reason (learned the expensive way): a LAN address can lead nowhere from
    inside an agent container while the same box answers perfectly over SSH —
    a Tailscale route on the host hijacks exactly that LAN address. The
    watcher even warns explicitly about a LAN endpoint and suggests the
    Tailscale address (``address_classify.suggest_endpoint_fix``). This line
    anticipates the suggestion.

    Both empty = the box has no address for which a slot row would make sense.
    """
    return (host.tailscale_host or "").strip() or (host.ssh_host or "").strip() or None


async def find_slot_runtime(
    session: AsyncSession, host_id: uuid.UUID | None
) -> Runtime | None:
    """The slot row of ONE box, or ``None``.

    Looked up via ``is_slot`` + ``host_id``, never via the slug — the slug is
    cosmetic, the flag is the truth.
    """
    if host_id is None:
        return None
    return (
        await session.exec(
            select(Runtime).where(
                Runtime.is_slot == True,  # noqa: E712
                Runtime.host_id == host_id,
            )
        )
    ).first()


async def serving_instance_for_slot(
    session: AsyncSession, slot: Runtime
) -> Runtime | None:
    """The instance row a slot row is serving right now — or ``None``.

    A slot row carries the model the box's port answers with. The instance
    serving it is the non-slot row on the same box with that model. When the
    box has a confirmed recipe of that model (``hosts.autostart_recipe_slug``),
    the row must belong to it (``recipe_switcher.recipe_matches_runtime``) —
    with one candidate as with two (one model, two recipes, e.g. vLLM and
    TensorFold builds of GLM). Without a confirmed recipe only a single
    candidate counts. Anything still ambiguous returns ``None``: a window
    copied from the wrong instance is exactly the stale-window bug this
    exists to stop.
    """
    if not slot.is_slot or slot.host_id is None:
        return None
    model = (slot.model_identifier or "").strip().lower()
    if not model:
        return None
    rows = (
        await session.exec(
            select(Runtime).where(
                Runtime.host_id == slot.host_id,
                Runtime.is_slot == False,  # noqa: E712
            )
        )
    ).all()
    candidates = [
        rt for rt in rows if (rt.model_identifier or "").strip().lower() == model
    ]
    if not candidates:
        return None
    from app.models.local_recipe import LocalRecipe
    from app.services.recipe_switcher import recipe_matches_runtime

    host = await session.get(Host, slot.host_id)
    recipe_slug = (getattr(host, "autostart_recipe_slug", None) or "").strip()
    recipe = None
    if recipe_slug:
        recipe = (
            await session.exec(select(LocalRecipe).where(LocalRecipe.slug == recipe_slug))
        ).first()
    if recipe is not None and (recipe.model_identifier or "").strip().lower() != model:
        # The confirmed recipe serves another model than the port does right
        # now (a hand start since) — it says nothing about THIS slot.
        recipe = None
    if recipe is None:
        # Nothing confirmed: only a single row of that model is unambiguous.
        return candidates[0] if len(candidates) == 1 else None
    # The box confirmed a recipe of this model: the serving row must belong
    # to it — also when it is the only candidate (live 01.10.2026: vLLM
    # 250000 vs TensorFold 1M, one model; a lone row pointing at the OTHER
    # recipe must never lend the slot its window). The explicit backlink
    # first: with two rows of one model, the weakest signal of
    # recipe_matches_runtime (same model id) matches both.
    explicit = [
        rt
        for rt in candidates
        if isinstance(rt.topology, dict) and rt.topology.get("recipe_slug") == recipe.slug
    ]
    if len(explicit) == 1:
        return explicit[0]
    matched = [rt for rt in candidates if recipe_matches_runtime(recipe, rt)]
    return matched[0] if len(matched) == 1 else None


async def mirror_instance_window_to_slot(
    session: AsyncSession, instance: Runtime
) -> Runtime | None:
    """Mirror an instance row's window onto the slot row that serves it.

    Live 23.10.2026: DeepSeek was switched to a 262144 window, only the
    instance row was patched, the box's slot row stayed at 1048576 — and every
    agent on the slot would have sized its turns against 1M until the memory
    guard killed the engine.

    Rule: as long as the engine reports no window of its own, the instance row
    is the truth. Called from every path that changes an instance window —
    ``PATCH /runtimes/db/{slug}``, ``POST /runtimes/{id}/restart``, the
    watcher's context drift — and the window write itself goes through
    :func:`runtime_window.apply_window`, the same function
    ``write_slot_state``, the watcher's context drift and the catalog follow
    use. Only the MAXIMUM is mirrored: it is the window MC tells the harness
    (``runtime_window.runtime_context_window``); the slot's own preferred
    value follows by the same rule as every other write.

    On a change, the slot's agents are flagged for a re-sync: the watcher's
    sync pass re-renders omp (``models.yml`` + ``omp.env`` via
    ``reload_omp_config``) and rewrites a Hermes host agent's ``agent.env``
    (``MC_CONTEXT_WINDOW``; the token line is kept).

    Returns the slot when it was changed, otherwise ``None`` (no slot, slot
    serves another instance, ambiguous box, nothing to change).
    """
    if instance.is_slot or instance.host_id is None or not instance.max_context_len:
        return None
    slot = await find_slot_runtime(session, instance.host_id)
    if slot is None:
        return None
    serving = await serving_instance_for_slot(session, slot)
    if serving is None or serving.id != instance.id:
        return None
    old_max, old_preferred = slot.max_context_len, slot.preferred_context_len
    if not apply_window(slot, instance.max_context_len):
        return None
    session.add(slot)
    await session.commit()
    await session.refresh(slot)
    logger.info(
        "slot %s mirrors instance %s: window %r → %r (preferred %r → %r)",
        slot.slug, instance.slug, old_max, slot.max_context_len,
        old_preferred, slot.preferred_context_len,
    )
    from app.services.runtime_model_resolver import invalidate_cached_model
    from app.services.runtime_propagation import mark_agents_for_sync

    try:
        await invalidate_cached_model(slot.slug)
    except Exception:  # noqa: BLE001 — a cache must not cost the mirror
        logger.debug("slot: cache invalidation for %s failed", slot.slug)
    await mark_agents_for_sync(session, slot)
    return slot


async def write_slot_state(
    session: AsyncSession,
    host_id: uuid.UUID | None,
    *,
    model: str | None,
    context_len: int | None = None,
    supports_vision: bool | None = None,
) -> Runtime | None:
    """Set the model (+ window) of a box's slot row immediately.

    Why "immediately" and not "the watcher will handle it": the watcher only
    confirms a drift after TWO identical probes
    (``runtime_watcher._handle_drift``) — at the 30 s interval (since
    2026-10-20, previously 90 s) that is up to a minute plus the run time of
    the rounds, during which every agent asks for the old model name and gets
    404. The switcher already knows the target beforehand, so it writes it.

    Returns the changed row (or ``None`` if the box has none).
    """
    slot = await find_slot_runtime(session, host_id)
    if slot is None:
        return None
    host = await session.get(Host, host_id)
    changed = False
    # Vision capability (W3, 2026-09-06): follows the served recipe exactly
    # like model name/window — otherwise after a switch to another recipe the
    # slot row would keep the vision capability of the PREVIOUS model, and omp
    # would get ``input: [text, image]`` for a model that cannot read images
    # at all (or the other way round: it would stay wrongly blocked).
    if supports_vision is not None and slot.supports_vision != supports_vision:
        slot.supports_vision = supports_vision
        changed = True
    if model and slot.model_identifier != model:
        slot.model_identifier = model
        changed = True
        # Runtime display (W3, 2026-09-06): this call is the confirmed recipe
        # start (the only caller is start_recipe_on_host, right after the
        # successful start command). Without this line the slot row — which is
        # the same DB row across every switch — would stay marked unchanged as
        # reachable/unreachable during the switch grace period
        # (``runtime_grace`` suppresses the failure threshold that would
        # otherwise set it to NULL), and the stage would keep showing the
        # uptime of the OLD model although another one is just moving in.
        # Deliberately NOT "only if empty" as in the watcher — every confirmed
        # start is a new point in time for the new occupancy of this row.
        slot.serving_since = datetime.now(timezone.utc)
    if apply_window(slot, context_len):
        changed = True
    if host is not None:
        name = slot_display_name(host, slot.endpoint, slot.model_identifier)
        if slot.display_name != name:
            slot.display_name = name
            changed = True
    if changed:
        session.add(slot)
        await session.commit()
        await session.refresh(slot)
        from app.services.runtime_model_resolver import invalidate_cached_model

        try:
            await invalidate_cached_model(slot.slug)
        except Exception:  # noqa: BLE001 — a cache must not cost us the start
            logger.debug("slot: cache invalidation for %s failed", slot.slug)
    return slot


async def reset_serving_since_for_restart(session: AsyncSession, runtime: Runtime) -> None:
    """Runtime display (W3, 2026-09-06): reset a triggered restart to NULL.

    Review finding #443: ``POST /{id}/restart`` puts the row into the same
    switch grace period (``runtime_grace``) as a recipe start — and exactly
    this grace period suppresses the failure counting that would otherwise
    clear ``serving_since`` after three failed probes
    (``runtime_watcher._probe_one``). Without this call the stage would keep
    showing the uptime of the model that is just reloading — until three
    failed probes happened to get through, or (slot row) until the next REAL
    model change.

    Clears the row itself AND, if present, the slot row of the same box (duo:
    both share the same "since when" display on the card). The watcher sets it
    again on the first successful probe afterwards — best effort, an error
    here must not undo a successful restart.
    """
    changed = False
    if runtime.serving_since is not None:
        runtime.serving_since = None
        session.add(runtime)
        changed = True
    if runtime.host_id is not None and not runtime.is_slot:
        slot = await find_slot_runtime(session, runtime.host_id)
        if slot is not None and slot.serving_since is not None:
            slot.serving_since = None
            session.add(slot)
            changed = True
    if changed:
        await session.commit()


async def refresh_slot_display_name(session: AsyncSession, slot: Runtime) -> None:
    """Refresh the model part of the name after the watcher drifted.

    Best effort: a cosmetic row must never cost a watcher round.
    """
    if not slot.is_slot or slot.host_id is None:
        return
    host = await session.get(Host, slot.host_id)
    if host is None:
        return
    name = slot_display_name(host, slot.endpoint, slot.model_identifier)
    if name != slot.display_name:
        slot.display_name = name
        session.add(slot)
        await session.commit()


# ── The startup run ───────────────────────────────────────────────────────────


def _needs_slot(host: Host, host_runtimes: list[Runtime]) -> bool:
    """Does this box need a slot row?

    Two ways, both set by the operator and none guessed:
      * the box is explicitly a head (``hosts.role == "head"``), or
      * at least one command-driven runtime is bound to it — then recipes
        switch there, even if nobody ever assigned a role.
    """
    if (host.role or "").strip().lower() == "head":
        return True
    return any(rt.runtime_type in COMMAND_DRIVEN_TYPES for rt in host_runtimes)


def _slot_endpoint(host: Host, host_runtimes: list[Runtime]) -> str | None:
    """The URL the box serves under.

    First choice is the endpoint of an enabled command-driven instance of the
    box — that is the address demonstrably already in use there (including
    port and the right address kind; a LAN address instead of a Tailscale
    address has already cost us half a day once). Only if there is none is one
    built from the box address + default port.
    """
    # Sorted deterministically: without a fixed order the database row order
    # would decide which endpoint a box gets — with two recipe rows that is
    # pure chance (review 2026-09-05, M4).
    ordered = sorted(host_runtimes, key=lambda rt: (rt.ui_order or 999, rt.slug))
    for rt in ordered:
        if rt.enabled and rt.runtime_type in COMMAND_DRIVEN_TYPES and rt.endpoint:
            return rt.endpoint
    for rt in ordered:
        if rt.runtime_type in COMMAND_DRIVEN_TYPES and rt.endpoint:
            return rt.endpoint
    address = _host_address(host)
    if not address:
        return None
    return f"http://{address}:{DEFAULT_SLOT_PORT}/v1"


def _current_model(host_runtimes: list[Runtime]) -> tuple[str | None, int | None]:
    """Model + window of the box's enabled instance — as a starting value.

    Only a starting value: from the first probe on, the watcher has the last
    word.
    """
    ordered = sorted(host_runtimes, key=lambda rt: (rt.ui_order or 999, rt.slug))
    for rt in ordered:
        if rt.enabled and rt.runtime_type in COMMAND_DRIVEN_TYPES and rt.model_identifier:
            return rt.model_identifier, rt.max_context_len
    return None, None


async def _unique_slug(session: AsyncSession, base: str) -> str:
    taken = set((await session.exec(select(Runtime.slug))).all())
    candidate = base
    counter = 2
    while candidate in taken:
        suffix = f"-{counter}"
        candidate = base[: 64 - len(suffix)] + suffix
        counter += 1
    return candidate


async def ensure_slot_runtimes(session: AsyncSession) -> dict[str, Any]:
    """Create slot rows and rebind agents — idempotent (lifespan).

    Runs at EVERY backend start, like ``repair_legacy_sparkrun_rows``. On the
    second run nothing happens anymore: an existing slot row is not created
    again, and an agent already bound to it is not touched.

    An agent is rebound ONLY if all four conditions hold:
      1. ``agent_runtime == "cli-bridge"`` (it takes its provider from the
         runtime row — cloud/kimi/claude agents do not),
      2. it is bound to a host-bound, command-driven runtime of THIS box
         (also one with ``enabled = false`` — the decommissioned recipe rows
         are exactly the reason for this rework),
      3. its harness tolerates the slot row's protocol
         (``harness_compat.is_compatible`` — a claude agent never ends up on
         an OpenAI row),
      4. the box has a slot row at all.

    The way back is in ``backend/scripts/slot_rollback.py``: the old binding
    is recorded per agent as an activity event (``agent.slot_rebound`` with
    ``previous_runtime_slug``), so that rebinding back is one command and not
    manual work.

    All best effort in the caller: an error here must not prevent the backend
    start (see ``main._ensure_slot_runtimes``).
    """
    from app.config import settings
    from app.services.activity import emit_event
    from app.services.harness_compat import derive_harness, is_compatible

    if not settings.slot_runtimes_enabled:
        # The permanent way back (review 2026-09-05, H2): without this latch
        # the next backend start would immediately recreate the rows that were
        # just torn down — the "way back" would only have held until the next
        # deploy.
        logger.info(
            "Slot runtimes are disabled via SLOT_RUNTIMES_ENABLED=false — "
            "nothing is created and nothing is rebound"
        )
        return {"created": [], "rebound": [], "skipped_no_endpoint": [], "disabled": True}

    hosts = list((await session.exec(select(Host).where(Host.enabled == True))).all())  # noqa: E712
    runtimes = list((await session.exec(select(Runtime))).all())
    by_host: dict[uuid.UUID, list[Runtime]] = {}
    for rt in runtimes:
        if rt.host_id is not None and not rt.is_slot:
            by_host.setdefault(rt.host_id, []).append(rt)

    created: list[str] = []
    rebound: list[str] = []
    skipped_no_endpoint: list[str] = []

    for host in hosts:
        host_runtimes = by_host.get(host.id, [])
        if not _needs_slot(host, host_runtimes):
            continue
        slot = await find_slot_runtime(session, host.id)
        if slot is None:
            endpoint = _slot_endpoint(host, host_runtimes)
            if not endpoint:
                # Without an address the row would be a pointer into nothing —
                # and the agents bound to it would have no model at all.
                skipped_no_endpoint.append(host.slug)
                continue
            model, ctx = _current_model(host_runtimes)
            slot = Runtime(
                slug=await _unique_slug(session, slot_slug(host.slug)),
                display_name="",  # set right below from box + endpoint + model
                # Contract ADR-078: openai_compatible is the only type for
                # which the drift watcher safely lets an anchorless row follow
                # the engine (_served_answer_is_own else branch) — and the only
                # one for which routers/internal.py renders the long omp
                # timers together with a set host_id.
                runtime_type="openai_compatible",
                endpoint=endpoint,
                model_identifier=model,
                max_context_len=ctx,
                preferred_context_len=ctx,
                # NO anchor, NO start command: this row is never started,
                # stopped or revived — it only shows what is running.
                container_name=None,
                process_name=None,
                launch_command=None,
                stop_command=None,
                exclusive_memory=False,
                autostart_supported=False,
                host_id=host.id,
                is_slot=True,
                enabled=True,
                supports_tools=True,
                supports_streaming=True,
                supports_reasoning=True,
                ui_order=0,
            )
            slot.display_name = slot_display_name(host, endpoint, model)
            session.add(slot)
            await session.commit()
            await session.refresh(slot)
            created.append(slot.slug)
            logger.info("slot: row %s created for box %s (%s)", slot.slug, host.slug, endpoint)
        else:
            # Existing rows pick up a changed name format on the next start,
            # not only on the next model change.
            await refresh_slot_display_name(session, slot)

        recipe_runtime_ids = {
            rt.id for rt in host_runtimes if rt.runtime_type in COMMAND_DRIVEN_TYPES
        }
        if not recipe_runtime_ids:
            continue
        agents = list(
            (
                await session.exec(
                    select(Agent).where(Agent.runtime_id.in_(recipe_runtime_ids))
                )
            ).all()
        )
        runtime_by_id = {rt.id: rt for rt in host_runtimes}
        for agent in agents:
            if agent.agent_runtime != REBINDABLE_AGENT_RUNTIME or agent.sealed is True:
                # a sealed place's runtime is part of its rendered seal
                continue
            harness = agent.harness or derive_harness(runtime_by_id.get(agent.runtime_id))
            if not is_compatible(harness, slot):
                logger.info(
                    "slot: %s stays on its row — harness %r does not fit %s",
                    agent.name, harness, slot.slug,
                )
                continue
            previous = runtime_by_id.get(agent.runtime_id)
            agent.runtime_id = slot.id
            if slot.model_identifier:
                agent.model = slot.model_identifier
            # The container has to refetch its rendered model — the same flag
            # the drift watcher sets.
            agent.pending_runtime_sync = True
            session.add(agent)
            await session.commit()
            rebound.append(agent.name)
            try:
                await emit_event(
                    session,
                    "agent.slot_rebound",
                    f"{agent.name}: now bound to box row {slot.slug} "
                    f"instead of recipe {previous.slug if previous else 'n/a'}",
                    severity="info",
                    agent_id=agent.id,
                    detail={
                        "agent_name": agent.name,
                        "slot_runtime_slug": slot.slug,
                        "previous_runtime_slug": previous.slug if previous else None,
                        "previous_runtime_id": str(previous.id) if previous else None,
                    },
                )
            except Exception:  # noqa: BLE001 — bookkeeping must not cost us the start
                logger.exception("slot: event for %s failed", agent.name)

    return {
        "created": created,
        "rebound": rebound,
        "skipped_no_endpoint": skipped_no_endpoint,
    }
