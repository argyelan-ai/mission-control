"""Slot-Runtimes — „ein Agent hängt an der Box, nicht am Rezept" (ADR-078).

Das Problem in einem Satz
-------------------------
Auf einer Head-Box hören ALLE Rezepte auf derselben URL (Konvention: Port
8000). Der Rezept-Umschalter tauscht das Modell dahinter. Ein Agent, der an der
Runtime-Zeile eines BESTIMMTEN Rezepts hängt, fragt danach weiter den alten
Modellnamen an — die Engine kennt ihn nicht mehr und antwortet 404. Bis heute
half nur ein Agenten-Runtime-Switch (Container-Neustart), teuer und fragil.

Die Lösung
----------
Je Head-Box EINE ankerlose Slot-Zeile (``runtimes.is_slot = true``). Agenten
hängen dort. Der Drift-Wächter schreibt in diese Zeile, was die Box gerade
serviert (``runtime_watcher._served_answer_is_own`` lässt ankerlose Zeilen der
Engine bewusst folgen: „drift IS the feature"), und der Umschalter schreibt
Modell + Fenster sofort nach einem erfolgreichen Start hinein, damit niemand
auf zwei Wächter-Proben warten muss.

Was dieses Modul macht
----------------------
* :func:`ensure_slot_runtimes` — beim Backend-Start (Lifespan), idempotent:
  legt fehlende Slot-Zeilen an und hängt die Agenten der Box darauf um.
* :func:`find_slot_runtime` / :func:`slot_display_name` / :func:`write_slot_state`
  — die Helfer, die Umschalter und Wächter benutzen.

Generisch, keine Gerätedaten
----------------------------
Welche Boxen ein Betreiber hat, steht in SEINER Datenbank. Dieses Modul liest
``hosts`` und ``runtimes`` und leitet alles daraus ab — im Repo steht kein
einziger Hostname, keine IP, kein Rezeptname (Regel 7, ADR-077).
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

#: Der Suffix, an dem eine Slot-Zeile auch im Log erkennbar ist. Die WAHRHEIT
#: ist immer ``runtimes.is_slot`` — der Slug ist nur ein lesbarer Name.
SLOT_SLUG_SUFFIX = "-slot"

#: Der Port, den eine Box ohne jede laufende Instanz bekommt. 8000 ist der
#: Port, den vLLM und die üblichen Rezept-Wrapper ohne Angabe öffnen (dieselbe
#: Annahme wie ``recipe_switcher.DEFAULT_PORT``).
DEFAULT_SLOT_PORT = 8000

#: Runtime-Typen, die MC über einen BEFEHL auf einer Box startet. Eine Box, auf
#: der mindestens eine solche Zeile hängt, ist eine Box, auf der Rezepte
#: wechseln — also eine Box, die eine Slot-Zeile braucht.
COMMAND_DRIVEN_TYPES: frozenset[str] = frozenset(
    {"vllm_docker", "llamacpp_docker", "ssh_process"}
)

#: Die Agenten-Art, die ihren Provider aus der Runtime-Zeile bezieht (Container
#: mit gerendertem ``OPENAI_BASE_URL``/``OPENAI_MODEL``). Cloud-Harnesses
#: (claude, kimi, grok) hängen an eigenen Zeilen und werden nie angefasst.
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

    Bewusst SERVERSEITIG zusammengesetzt und an jeder Stelle neu gebildet, an
    der sich das Modell der Zeile ändert (Anlegen, Umschalter-Start,
    Wächter-Drift). Ein Name, der einmal geschrieben und nie wieder angefasst
    wird, wäre nach dem ersten Rezeptwechsel eine Lüge — und genau solche
    Lügen sollte ADR-078 abschaffen.
    """
    port = None
    try:
        port = urlsplit(endpoint).port
    except ValueError:
        port = None
    label = f"{host.display_name or host.slug} :{port or DEFAULT_SLOT_PORT}"
    return f"{label} · {model or '—'}"


def _host_address(host: Host) -> str | None:
    """Die Adresse, unter der die AGENTEN die Box fragen.

    ``tailscale_host`` zuerst, ``ssh_host`` als Rückfall — und das ist mit
    Absicht andersherum als beim Starten und Stoppen.

    Grund (teuer gelernt): eine LAN-Adresse kann aus einem Agenten-Container
    heraus ins Leere laufen, während dieselbe Box über SSH tadellos antwortet —
    eine Tailscale-Route auf dem Host kapert genau diese LAN-Adresse. Der
    Wächter warnt bei einem LAN-Endpunkt sogar ausdrücklich und schlägt die
    Tailscale-Adresse vor (``address_classify.suggest_endpoint_fix``). Diese
    Zeile nimmt den Vorschlag gleich vorweg.

    Beides leer = die Box hat keine Adresse, für die eine Slot-Zeile Sinn
    ergäbe.
    """
    return (host.tailscale_host or "").strip() or (host.ssh_host or "").strip() or None


async def find_slot_runtime(
    session: AsyncSession, host_id: uuid.UUID | None
) -> Runtime | None:
    """Die Slot-Zeile EINER Box, oder ``None``.

    Gesucht wird über ``is_slot`` + ``host_id``, nie über den Slug — der Slug
    ist Kosmetik, das Kennzeichen ist die Wahrheit.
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
    """Modell (+ Fenster) der Slot-Zeile einer Box sofort setzen.

    Warum „sofort" und nicht „der Wächter macht das schon": der Wächter
    bestätigt eine Drift erst nach ZWEI gleichen Proben
    (``runtime_watcher._handle_drift``) — beim 30-s-Takt (seit 20.10.2026,
    vorher 90 s) bis zu einer Minute plus die Laufzeit der Runden, in der
    jeder Agent den alten Modellnamen anfragt und 404 bekommt. Der Umschalter weiss das Ziel schon vorher; also schreibt er es.

    Gibt die geänderte Zeile zurück (oder ``None``, wenn die Box keine hat).
    """
    slot = await find_slot_runtime(session, host_id)
    if slot is None:
        return None
    host = await session.get(Host, host_id)
    changed = False
    # Vision-Fähigkeit (W3, 06.09.2026): folgt dem servierten Rezept genau wie
    # Modellname/Fenster — sonst trüge die Slot-Zeile nach einem Wechsel auf
    # ein anderes Rezept die Vision-Fähigkeit des VORHERIGEN Modells weiter,
    # und omp bekäme ``input: [text, image]`` für ein Modell, das gar keine
    # Bilder lesen kann (oder umgekehrt: bliebe fälschlich blockiert).
    if supports_vision is not None and slot.supports_vision != supports_vision:
        slot.supports_vision = supports_vision
        changed = True
    if model and slot.model_identifier != model:
        slot.model_identifier = model
        changed = True
        # Laufzeit-Anzeige (W3, 06.09.2026): dieser Aufruf ist der bestätigte
        # Rezept-Start (der einzige Aufrufer ist start_recipe_on_host, direkt
        # nach dem erfolgreichen Startbefehl). Ohne diese Zeile bliebe die
        # Slot-Zeile — die über jeden Wechsel hinweg dieselbe DB-Zeile ist —
        # während der Schalt-Gnadenfrist unverändert erreichbar/unerreichbar
        # markiert (``runtime_grace`` unterdrückt die Fehler-Schwelle, die
        # sonst auf NULL setzt), und die Bühne zeigte die Uptime des ALTEN
        # Modells weiter, obwohl gerade ein anderes einzieht. Bewusst NICHT
        # "nur wenn leer" wie beim Wächter — jeder bestätigte Start ist ein
        # neuer Zeitpunkt für die neue Belegung dieser Zeile.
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
        except Exception:  # noqa: BLE001 — ein Cache darf den Start nicht kosten
            logger.debug("slot: Cache-Invalidierung für %s fehlgeschlagen", slot.slug)
    return slot


async def reset_serving_since_for_restart(session: AsyncSession, runtime: Runtime) -> None:
    """Laufzeit-Anzeige (W3, 06.09.2026): ein ausgeloester Restart auf NULL.

    Review-Fund #443: ``POST /{id}/restart`` haengt die Zeile in dieselbe
    Schalt-Gnadenfrist (``runtime_grace``) wie ein Rezept-Start — und genau
    diese Gnadenfrist unterdrueckt die Fehlerzaehlung, die ``serving_since``
    sonst bei drei Fehlproben loescht (``runtime_watcher._probe_one``). Ohne
    diesen Aufruf zeigte die Buehne nach einem Neustart die Uptime des
    Modells weiter, das gerade neu laedt — bis zufaellig doch drei Fehlproben
    durchkamen, oder (Slot-Zeile) bis zum naechsten ECHTEN Modellwechsel.

    Loescht die Zeile selbst UND, wenn vorhanden, die Slot-Zeile derselben Box
    (Duo: beide teilen dieselbe "seit wann"-Anzeige auf der Karte). Der
    Waechter setzt beim ersten erfolgreichen Probe danach neu — best effort,
    ein Fehler hier darf einen erfolgreichen Restart nicht rueckgaengig machen.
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

    Best effort: eine kosmetische Zeile darf niemals eine Wächter-Runde kosten.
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


# ── Der Start-Lauf ───────────────────────────────────────────────────────────


def _needs_slot(host: Host, host_runtimes: list[Runtime]) -> bool:
    """Braucht diese Box eine Slot-Zeile?

    Zwei Wege, beide vom Betreiber gesetzt und keiner geraten:
      * die Box ist ausdrücklich ein Head (``hosts.role == "head"``), oder
      * es hängt mindestens eine befehlsgetriebene Runtime an ihr — dann
        wechseln dort Rezepte, auch wenn niemand je eine Rolle vergeben hat.
    """
    if (host.role or "").strip().lower() == "head":
        return True
    return any(rt.runtime_type in COMMAND_DRIVEN_TYPES for rt in host_runtimes)


def _slot_endpoint(host: Host, host_runtimes: list[Runtime]) -> str | None:
    """Die URL, unter der die Box serviert.

    Erste Wahl ist der Endpunkt einer eingeschalteten befehlsgetriebenen
    Instanz der Box — das ist die Adresse, die dort NACHWEISLICH schon benutzt
    wird (inklusive Port und richtiger Adressart; eine LAN-Adresse statt einer
    Tailscale-Adresse hat uns schon einmal einen halben Tag gekostet). Erst
    wenn es die nicht gibt, wird aus der Box-Adresse + Standard-Port eine
    gebaut.
    """
    # Deterministisch sortiert: ohne feste Reihenfolge entschiede die
    # Zeilenreihenfolge der Datenbank, welchen Endpunkt eine Box bekommt — bei
    # zwei Rezept-Zeilen also der Zufall (Review 05.09.2026, M4).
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
    """Modell + Fenster der eingeschalteten Instanz der Box — als Startwert.

    Nur ein Startwert: ab der ersten Probe hat der Wächter das letzte Wort.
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
    """Slot-Zeilen anlegen und Agenten umhängen — idempotent (Lifespan).

    Läuft bei JEDEM Backend-Start, wie ``repair_legacy_sparkrun_rows``. Beim
    zweiten Lauf passiert nichts mehr: eine vorhandene Slot-Zeile wird nicht
    neu angelegt, und ein Agent, der schon an ihr hängt, wird nicht angefasst.

    Umgehängt wird ein Agent NUR, wenn alle vier Bedingungen stimmen:
      1. ``agent_runtime == "cli-bridge"`` (er bezieht seinen Provider aus der
         Runtime-Zeile — Cloud-/Kimi-/Claude-Agenten tun das nicht),
      2. er hängt an einer host-gebundenen, befehlsgetriebenen Runtime DIESER
         Box (auch an einer mit ``enabled = false`` — genau die stillgelegten
         Rezept-Zeilen sind der Grund für diesen Umbau),
      3. sein Harness verträgt das Protokoll der Slot-Zeile
         (``harness_compat.is_compatible`` — ein claude-Agent landet nie an
         einer OpenAI-Zeile),
      4. die Box hat überhaupt eine Slot-Zeile.

    Der Rückweg steht in ``backend/scripts/slot_rollback.py``: die alte
    Bindung wird je Agent als Aktivitäts-Ereignis festgehalten
    (``agent.slot_rebound`` mit ``previous_runtime_slug``), damit
    Zurückhängen ein Befehl ist und keine Handarbeit.

    Alles best effort im Aufrufer: ein Fehler hier darf den Backend-Start
    nicht verhindern (siehe ``main._ensure_slot_runtimes``).
    """
    from app.config import settings
    from app.services.activity import emit_event
    from app.services.harness_compat import derive_harness, is_compatible

    if not settings.slot_runtimes_enabled:
        # Der dauerhafte Rückweg (Review 05.09.2026, H2): ohne diesen Riegel
        # legte der nächste Backend-Start die eben zurückgebauten Zeilen sofort
        # wieder an — der „Rückweg" hätte nur bis zum nächsten Deploy gehalten.
        logger.info(
            "Slot-Runtimes sind per SLOT_RUNTIMES_ENABLED=false abgeschaltet — "
            "es wird nichts angelegt und nichts umgehängt"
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
                # Ohne Adresse wäre die Zeile ein Zeiger ins Nichts — und die
                # Agenten daran hätten gar kein Modell mehr.
                skipped_no_endpoint.append(host.slug)
                continue
            model, ctx = _current_model(host_runtimes)
            slot = Runtime(
                slug=await _unique_slug(session, slot_slug(host.slug)),
                display_name="",  # gleich unten aus Box + Endpunkt + Modell
                # Vertrag ADR-078: openai_compatible ist der einzige Typ, für
                # den der Drift-Wächter eine ankerlose Zeile bedenkenlos der
                # Engine folgen lässt (_served_answer_is_own else-Zweig) — und
                # der einzige, für den routers/internal.py zusammen mit einer
                # gesetzten host_id die langen omp-Zeitgeber rendert.
                runtime_type="openai_compatible",
                endpoint=endpoint,
                model_identifier=model,
                max_context_len=ctx,
                preferred_context_len=ctx,
                # KEIN Anker, KEIN Startbefehl: diese Zeile wird nie gestartet,
                # gestoppt oder wiederbelebt — sie zeigt nur, was läuft.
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
            logger.info("slot: Zeile %s für Box %s angelegt (%s)", slot.slug, host.slug, endpoint)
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
            if agent.agent_runtime != REBINDABLE_AGENT_RUNTIME:
                continue
            harness = agent.harness or derive_harness(runtime_by_id.get(agent.runtime_id))
            if not is_compatible(harness, slot):
                logger.info(
                    "slot: %s bleibt an seiner Zeile — Harness %r passt nicht zu %s",
                    agent.name, harness, slot.slug,
                )
                continue
            previous = runtime_by_id.get(agent.runtime_id)
            agent.runtime_id = slot.id
            if slot.model_identifier:
                agent.model = slot.model_identifier
            # Der Container muss sein gerendertes Modell neu holen — dieselbe
            # Fahne, die der Drift-Wächter setzt.
            agent.pending_runtime_sync = True
            session.add(agent)
            await session.commit()
            rebound.append(agent.name)
            try:
                await emit_event(
                    session,
                    "agent.slot_rebound",
                    f"{agent.name}: hängt jetzt an der Box-Zeile {slot.slug} "
                    f"statt am Rezept {previous.slug if previous else 'n/a'}",
                    severity="info",
                    agent_id=agent.id,
                    detail={
                        "agent_name": agent.name,
                        "slot_runtime_slug": slot.slug,
                        "previous_runtime_slug": previous.slug if previous else None,
                        "previous_runtime_id": str(previous.id) if previous else None,
                    },
                )
            except Exception:  # noqa: BLE001 — Buchhaltung darf den Start nicht kosten
                logger.exception("slot: Ereignis für %s fehlgeschlagen", agent.name)

    return {
        "created": created,
        "rebound": rebound,
        "skipped_no_endpoint": skipped_no_endpoint,
    }
