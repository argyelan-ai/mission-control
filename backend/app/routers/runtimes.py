"""
Runtimes API — start/stop/restart/status for local model runtimes.
"""

import asyncio
import json as _json
import logging
import re as _re
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, field_validator
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import require_user, require_role, Role
from app.config import settings
from app.database import get_session
from app.models.agent import Agent
from app.models.host import Host
from app.models.local_recipe import LocalRecipe
from app.models.runtime import Runtime
from app.models.runtime_host import RuntimeHost, RUNTIME_HOST_ROLES
from app.redis_client import RedisKeys, get_redis
from app.services import (
    box_wake, recipe_switcher, runtime_manager, runtime_multinode, runtime_readiness,
    runtime_naming, runtime_stop, slot_runtimes,
)
from app.services.agent_runtime_switch import (
    _PROBEABLE_RUNTIME_TYPES,
)
from app.services.endpoint_probe import probe_endpoint_url
from app.services.heads import box_guard as head_box_guard
from app.services.host_resolver import (
    ResolvedHost,
    resolve_host_by_slug,
    resolve_host_for_runtime,
)
from app.services.runtime_manager import add_lmstudio_runtime
from app.services.runtime_model_resolver import invalidate_cached_model
from app.services.runtime_propagation import mark_agents_for_sync, sync_pending_agents
from app.services.runtime_window import runtime_context_window
from app.services import activity
from app.services import runtime_membership
from app.services.runtime_autostart import (
    AutostartHostUnreachable,
    get_autostart_status,
    set_autostart,
)

_AUTOSTART_FLAG_PATH_PATTERN = _re.compile(r"^/[\w./\-]{1,511}$")


def _validate_autostart_flag_path(v: str | None) -> str | None:
    """Must be an absolute path with only safe characters (ADR-057) — this
    string is shell-quoted before use, but rejecting anything exotic up front
    keeps the operator honest and avoids surprising remote-path bugs."""
    if v is not None and not _AUTOSTART_FLAG_PATH_PATTERN.match(v):
        raise ValueError(
            "autostart_flag_path muss ein absoluter Pfad sein "
            "(nur Buchstaben, Ziffern, '.', '_', '-', '/')"
        )
    return v

logger = logging.getLogger("mc.runtimes")

router = APIRouter(prefix="/api/v1/runtimes", tags=["runtimes"])


async def _resolve_runtime_dict(
    session: AsyncSession, runtime_id: str
) -> dict | None:
    """Slug-or-UUID DB lookup → model_dump() dict for runtime_manager.* calls.

    Phase 16 (ADR-028) makes the registry DB-only. start/stop/restart/health
    still used the old `runtime_manager.get_runtime()` (JSON lookup), which
    404'd on a UUID from the DB (e.g. nemotron-super had a slug in the JSON
    but a UUID in the DB). This helper mirrors the same pattern as the
    GET /{runtime_id} endpoint.
    """
    rt = (await session.exec(select(Runtime).where(Runtime.slug == runtime_id))).first()
    if not rt:
        try:
            rt_uuid = uuid.UUID(runtime_id)
        except ValueError:
            rt_uuid = None
        if rt_uuid is not None:
            rt = await session.get(Runtime, rt_uuid)
    return rt.model_dump() if rt else None


async def _resolve_runtime_and_host(
    session: AsyncSession, runtime_id: str
) -> tuple[dict | None, ResolvedHost | None]:
    """Like _resolve_runtime_dict, but includes the resolved host (ADR-048).

    Lifecycle endpoints pass the host through to runtime_manager so
    SSH/control ops run on the box of the respective runtime — no longer
    implicitly on settings.dgx_ssh_host.
    """
    rt = (await session.exec(select(Runtime).where(Runtime.slug == runtime_id))).first()
    if not rt:
        try:
            rt_uuid = uuid.UUID(runtime_id)
        except ValueError:
            rt_uuid = None
        if rt_uuid is not None:
            rt = await session.get(Runtime, rt_uuid)
    if not rt:
        return None, None
    host = await resolve_host_for_runtime(session, rt)
    return rt.model_dump(), host


def _host_ref(host: ResolvedHost | None) -> dict | None:
    """Compact host reference {id, slug, display_name} for runtime payloads
    (ADR-048). Only real registry bindings (runtime.host_id) count — legacy
    string and settings fallback return None (UI shows no host chip)."""
    if host is None or host.source != "registry":
        return None
    return {
        "id": str(host.host_id),
        "slug": host.slug,
        "display_name": host.display_name,
    }


# Runtime types that are ALWAYS a remote API call, regardless of host binding
# (Verbund-UI Phase 0, 30.08.2026). Deliberately narrow: "hermes" and "omp"
# look cloud-ish by name but are curated LOCAL runtime_types (see
# runtime_naming.CURATED_RUNTIME_TYPES — a self-hosted bridge process on a
# specific box), and "openai_compatible" is genuinely ambiguous (compose_
# renderer.py notes it can be a local container OR a cloud-hosted endpoint
# like a remote Ollama) — for that one, host resolution below is the only
# signal. "anthropic*" runtime_types (e.g. "anthropic_oauth") are matched by
# prefix, same rule harness_compat.runtime_protocol() already uses.
CLOUD_RUNTIME_TYPES: frozenset[str] = frozenset({"cloud", "grok", "kimi"})


def _agent_key_fit(runtime: Runtime, provider) -> dict:
    """Which per-agent API key fits this runtime — for the agent config page.

    Mirrors harness_compat.resolve_provider_credentials: every protocol
    except anthropic gets the agent's bound secret as OPENAI_API_KEY
    (openai, and unknown/None as the legacy default). Deliberately narrower
    for grok/kimi/voice: the key is technically set there, but those
    harnesses sign in through their own CLI login / OAuth files and never
    read it, so the page says "signs in on its own" instead of offering keys.
    """
    from app.services.harness_compat import runtime_protocol

    used = runtime_protocol(runtime) not in _OWN_SIGN_IN_PROTOCOLS
    return {
        "agent_key_used": used,
        "agent_key_provider": (provider.secret_provider if (used and provider) else None),
    }


#: Protocols whose harness authenticates on its own (never reads an agent key).
_OWN_SIGN_IN_PROTOCOLS: frozenset[str] = frozenset({"anthropic", "grok", "kimi", "voice"})


def _runtime_locality(runtime: Runtime, host: ResolvedHost | None) -> str:
    """"local" | "cloud" — can a host-inplace agent (which can only ever run
    something physically ON its own box) even reach this runtime?

    A real registry host binding (_host_ref returns non-None) always means
    local, whatever the runtime_type. Otherwise, a handful of types are
    inherently remote (CLOUD_RUNTIME_TYPES / an "anthropic*" type). Anything
    else defaults to local: under-filtering (a stray cloud row slipping
    through) is far less harmful for a picker than over-filtering (hiding a
    legitimate local candidate) while host_id coverage across the fleet is
    still incomplete (many local runtimes still resolve via the legacy
    string/settings fallback, not a registry row).
    """
    if _host_ref(host) is not None:
        return "local"
    rt = (runtime.runtime_type or "").strip()
    if rt in CLOUD_RUNTIME_TYPES or rt.startswith("anthropic"):
        return "cloud"
    return "local"


# ── DB-backed runtime CRUD ───────────────────────────────────────────────────


#: Address-like fields that are stored trimmed. Round-3 user test (t4 S3): a
#: row was saved as " http://<box>:5559/v1" — the wizard's probe trims its URL
#: (``ProbeEndpointBody``) and succeeded, the save did not, and every later
#: request to the row failed with "UnsupportedProtocol". Migration 0222
#: trims the rows saved before this.
_TRIMMED_FIELDS = ("endpoint", "healthcheck_path", "control_url", "model_identifier")


def _trim(v):
    return v.strip() if isinstance(v, str) else v


class RuntimeCreate(BaseModel):
    """Generic runtime creation — supersedes LMS-specific AddLMStudioRuntimeBody."""
    slug: str
    display_name: str
    # lmstudio | vllm_docker | llamacpp_docker | unsloth | openai_compatible | cloud
    runtime_type: str
    endpoint: str
    healthcheck_path: str | None = "/v1/models"
    model_identifier: str | None = None
    container_name: str | None = None
    lms_identifier: str | None = None
    lms_cli_path: str | None = None
    launch_command: str | None = None
    # ssh_process (PR 6): the process handle and its own stop script.
    stop_command: str | None = None
    process_name: str | None = None
    # "needs the whole box" — see models/runtime.exclusive_memory. NOT the same
    # flag as single_instance (that one limits agent bindings).
    exclusive_memory: bool = False
    host: str | None = None  # DEPRECATED legacy string — registry binding via host_id
    host_id: uuid.UUID | None = None  # Host registry binding (ADR-048)
    api_key_secret_id: uuid.UUID | None = None  # ADR-056: openai-protocol runtime API key
    control_url: str | None = None  # power_managed: Flask :5555 control plane
    wol_mac_address: str | None = None  # power_managed: Wake-on-LAN target MAC
    power_managed: bool = False
    role_tags: list[str] = []
    supports_tools: bool = False
    supports_reasoning: bool = False
    supports_streaming: bool = True
    # Vision capability (W3, 06.09.2026) — see models/runtime.py.
    supports_vision: bool = False
    preferred_context_len: int | None = None
    max_context_len: int | None = None
    gpu_profile: str | None = None
    memory_notes: str | None = None
    startup_notes: str | None = None
    ui_order: int = 999
    enabled: bool = True
    autostart_supported: bool = False  # ADR-057: Engine Control v0
    autostart_flag_path: str | None = None
    # Recipe switcher (02.09.2026): {"nodes": 1|2, …} — copied from the
    # catalog when the instance is created via /hosts/{id}/recipes/{slug}/start.
    topology: dict | None = None

    @field_validator(*_TRIMMED_FIELDS, mode="before")
    @classmethod
    def _trim_create(cls, v):
        return _trim(v)

    @field_validator("control_url")
    @classmethod
    def _validate_control_url_create(cls, v: str | None) -> str | None:
        if v is not None and not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("control_url muss mit http:// oder https:// beginnen")
        return v

    @field_validator("autostart_flag_path")
    @classmethod
    def _validate_autostart_flag_path_create(cls, v: str | None) -> str | None:
        return _validate_autostart_flag_path(v)


class RuntimeUpdate(BaseModel):
    display_name: str | None = None
    runtime_type: str | None = None
    endpoint: str | None = None
    healthcheck_path: str | None = None
    model_identifier: str | None = None
    container_name: str | None = None
    lms_identifier: str | None = None
    lms_cli_path: str | None = None
    launch_command: str | None = None
    stop_command: str | None = None
    process_name: str | None = None
    exclusive_memory: bool | None = None
    host: str | None = None  # DEPRECATED legacy string — registry binding via host_id
    # Host registry binding (ADR-048). PATCH uses exclude_none, so host_id
    # is handled separately in the endpoint via model_fields_set: only this
    # way is explicit host_id=null (unbind — prerequisite for the host
    # delete guard in routers/hosts.py) distinguishable from omission.
    host_id: uuid.UUID | None = None
    # api_key_secret_id (ADR-056) mirrors the host_id special-case: PATCH must be
    # able to both set and clear (unbind) it, so it's handled via model_fields_set
    # in update_runtime_db rather than exclude_none.
    api_key_secret_id: uuid.UUID | None = None
    control_url: str | None = None
    wol_mac_address: str | None = None
    power_managed: bool | None = None
    role_tags: list[str] | None = None
    supports_tools: bool | None = None
    supports_reasoning: bool | None = None
    supports_streaming: bool | None = None
    # Vision capability (W3, 06.09.2026) — see models/runtime.py.
    supports_vision: bool | None = None
    preferred_context_len: int | None = None
    max_context_len: int | None = None
    gpu_profile: str | None = None
    memory_notes: str | None = None
    startup_notes: str | None = None
    ui_order: int | None = None
    enabled: bool | None = None
    autostart_supported: bool | None = None  # ADR-057: Engine Control v0
    autostart_flag_path: str | None = None
    topology: dict | None = None

    @field_validator(*_TRIMMED_FIELDS, mode="before")
    @classmethod
    def _trim_update(cls, v):
        return _trim(v)

    @field_validator("control_url")
    @classmethod
    def _validate_control_url_update(cls, v: str | None) -> str | None:
        if v is not None and not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("control_url muss mit http:// oder https:// beginnen")
        return v

    @field_validator("autostart_flag_path")
    @classmethod
    def _validate_autostart_flag_path_update(cls, v: str | None) -> str | None:
        return _validate_autostart_flag_path(v)


_MODEL_ID_PATTERN = _re.compile(r'^[\w.\-/]{1,200}$')


class LMStudioModelAction(BaseModel):
    model_id: str
    quantization: str | None = None
    context_length: int | None = None

    @field_validator("model_id")
    @classmethod
    def validate_model_id(cls, v: str) -> str:
        if not _MODEL_ID_PATTERN.match(v):
            raise ValueError(
                "model_id darf nur alphanumerische Zeichen, '.', '-', '_', '/' enthalten (max. 200 Zeichen)"
            )
        return v


@router.get("/lmstudio/models")
async def list_lmstudio_models(current_user=Depends(require_user)):
    """Returns all LLM models installed in LM Studio."""
    models = await runtime_manager.list_lms_models()
    return {"models": models, "reachable": True}


@router.post("/lmstudio/load")
async def load_lmstudio_model(body: LMStudioModelAction, current_user=Depends(require_role(Role.OPERATOR))):
    """Loads a model in LM Studio (lms load)."""
    rt = {
        "id": body.model_id,
        "display_name": body.model_id,
        "runtime_type": "lmstudio",
        "lms_identifier": body.model_id,
        "lms_cli_path": "~/.lmstudio/bin/lms",
        "context_length": body.context_length,
    }
    result = await runtime_manager.start_runtime(rt)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/lmstudio/unload")
async def unload_lmstudio_model(body: LMStudioModelAction, current_user=Depends(require_role(Role.OPERATOR))):
    """Unloads a model from LM Studio (lms unload)."""
    rt = {
        "id": body.model_id,
        "display_name": body.model_id,
        "runtime_type": "lmstudio",
        "lms_identifier": body.model_id,
        "lms_cli_path": "~/.lmstudio/bin/lms",
    }
    result = await runtime_manager.stop_runtime(rt)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/lmstudio/kv-reset")
async def trigger_kv_reset(current_user=Depends(require_role(Role.OPERATOR))):
    """Performs a manual KV reset: remember active models → unload all → reload."""
    import asyncio
    loaded = await runtime_manager.lms_get_loaded_models()
    if not loaded:
        return {"ok": True, "message": "Keine Modelle geladen — nichts zu tun.", "reloaded": []}
    unload = await runtime_manager.lms_unload_all()
    if not unload["ok"]:
        raise HTTPException(status_code=400, detail=f"Unload fehlgeschlagen: {unload['message']}")
    await asyncio.sleep(3)
    errors = []
    for model_id in loaded:
        result = await runtime_manager.lms_load_by_id(model_id)
        if not result["ok"]:
            errors.append(model_id)
    if errors:
        raise HTTPException(status_code=500, detail=f"Reload failed for: {', '.join(errors)}")
    return {"ok": True, "message": f"{len(loaded)} Modell(e) neu geladen.", "reloaded": loaded}


@router.post("/lmstudio/download")
async def download_lmstudio_model(body: LMStudioModelAction, current_user=Depends(require_role(Role.OPERATOR))):
    """Starts a model download via lms get (background)."""
    result = await runtime_manager.lms_download_model(body.model_id, body.quantization)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.post("/lmstudio/delete")
async def delete_lmstudio_model(body: LMStudioModelAction, current_user=Depends(require_role(Role.OPERATOR))):
    """Deletes a model from LM Studio (lms rm)."""
    result = await runtime_manager.lms_delete_model(body.model_id)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


class HFDownloadAction(BaseModel):
    repo_id: str
    filename: str

    @field_validator("repo_id", "filename")
    @classmethod
    def validate_ids(cls, v: str) -> str:
        if not _MODEL_ID_PATTERN.match(v):
            raise ValueError(
                "Ungültige ID — nur alphanumerische Zeichen, '.', '-', '_', '/' erlaubt (max. 200 Zeichen)"
            )
        return v


@router.get("/lmstudio/downloads")
async def list_active_downloads(current_user=Depends(require_user)):
    """Returns active downloads (lms get + HF curl)."""
    downloads = await runtime_manager.get_active_downloads()
    return {"downloads": downloads}


class CancelDownloadBody(BaseModel):
    model_name: str


@router.post("/lmstudio/downloads/cancel")
async def cancel_download(body: CancelDownloadBody, current_user=Depends(require_role(Role.OPERATOR))):
    """Cancels a running download."""
    result = await runtime_manager.cancel_download(body.model_name)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.get("/lmstudio/catalog/search")
async def search_lmstudio_catalog(q: str = "", current_user=Depends(require_user)):
    """Searches for models in the LM Studio catalog (lmstudio-community on HuggingFace)."""
    models = await runtime_manager.search_lmstudio_catalog(q)
    return {"models": models}


@router.get("/lmstudio/hf/files")
async def get_hf_repo_files(repo: str, current_user=Depends(require_user)):
    """Returns all GGUF files of a HuggingFace repo."""
    if not _MODEL_ID_PATTERN.match(repo):
        raise HTTPException(status_code=400, detail="Invalid repo ID")
    return await runtime_manager.get_hf_repo_files(repo)


@router.post("/lmstudio/download-hf")
async def download_hf_file(body: HFDownloadAction, current_user=Depends(require_role(Role.OPERATOR))):
    """Starts a download of a GGUF file from HuggingFace onto the DGX Spark."""
    result = await runtime_manager.download_hf_file(body.repo_id, body.filename)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@router.get("/spark/metrics")
async def spark_metrics(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Live hardware metrics of the DGX Spark (GPU, VRAM, RAM, temp).

    Back-compat alias (ADR-048): delegates to the registry host with slug
    `dgx-spark` (created by the host_seeder from settings.dgx_ssh_*).
    Static path — must stay defined BEFORE the /{runtime_id} routes.
    """
    host = await resolve_host_by_slug(session, "dgx-spark")
    if host is None:
        raise HTTPException(
            status_code=404,
            detail=(
                "Kein Host mit slug 'dgx-spark' registriert — Spark-Metrics "
                "laufen jetzt über die Host-Registry. Host unter /api/v1/hosts "
                "anlegen (oder DGX_SSH_HOST setzen, der Seeder legt ihn an) und "
                "GET /api/v1/hosts/{id}/metrics nutzen."
            ),
        )
    return await runtime_manager.get_host_metrics(host)


@router.get("/vllm/discover")
async def discover_vllm_containers(current_user=Depends(require_user)):
    """Lists running vLLM containers on the DGX (with is_registered flag)."""
    containers = await runtime_manager.list_vllm_containers()
    return {"containers": containers}


class AddVllmRuntimeBody(BaseModel):
    container_name: str
    display_name: str
    endpoint: str
    role_tags: list[str] = []

    @field_validator("container_name")
    @classmethod
    def validate_container_name(cls, v: str) -> str:
        if not _MODEL_ID_PATTERN.match(v):
            raise ValueError(
                "container_name darf nur alphanumerische Zeichen, '.', '-', '_', '/' enthalten (max. 200 Zeichen)"
            )
        return v


@router.post("/vllm")
async def create_vllm_runtime(body: AddVllmRuntimeBody, current_user=Depends(require_role(Role.OPERATOR))):
    """Adds a new vLLM Docker runtime to runtimes.json."""
    new_rt = runtime_manager.add_vllm_runtime(
        container_name=body.container_name,
        display_name=body.display_name,
        endpoint=body.endpoint,
        role_tags=body.role_tags,
    )
    state_info = await runtime_manager.get_runtime_state(new_rt)
    return {**new_rt, **state_info}


class AddLMStudioRuntimeBody(BaseModel):
    lms_identifier: str
    display_name: str
    endpoint: str = "http://192.0.2.10:1234/v1"


@router.post("")
async def create_lmstudio_runtime(body: AddLMStudioRuntimeBody, current_user=Depends(require_role(Role.OPERATOR))):
    """Adds a new LM Studio runtime to runtimes.json."""
    new_rt = add_lmstudio_runtime(
        lms_identifier=body.lms_identifier,
        display_name=body.display_name,
        endpoint=body.endpoint,
    )
    state_info = await runtime_manager.get_runtime_state(new_rt)
    return {**new_rt, **state_info}


def _grouped_sort_key(rt: dict) -> tuple:
    """Group runtimes by provider, then order within the group.

    Sorting by ``ui_order`` alone scattered the list: catalogue-bound rows are
    created with the default 999 and landed in a heap at the end, so the two
    Anthropic models sat apart and the Ollama ones did too (operator report,
    2026-07-31). Provider membership is derived from the endpoint — the same
    rule runtime_naming/model_catalog use — so a newly bound model files itself
    next to its siblings without anyone maintaining ui_order.

    Unknown providers (local vLLM, LM Studio, unsloth) keep their curated
    ui_order and sort after the known cloud providers, which is where they sat
    before. display_name breaks ties so bound siblings have a stable order
    instead of depending on insertion time.
    """
    provider = runtime_naming.resolve_provider(rt.get("endpoint"))
    if provider is not None:
        return (0, provider.label, rt.get("ui_order") or 999, rt.get("display_name") or "")
    return (1, "", rt.get("ui_order") or 999, rt.get("display_name") or "")


# Upper bound for ONE live state probe in the list view. Some probes take
# two steps that each end in an honest answer: SSH + a 5 s HTTP probe
# (docker/ssh_process/unsloth/lmstudio), or on a power-managed box a 3 s
# control-port check + the 5 s model probe (8 s for "booted, no model", the
# state that shows the Start button). The limit clears those, so a slow but
# answering box still reports its real state ("stopped"/"warming"); it stays
# below the 10 s SSH connect timeout and far below the 60 s SSH command
# timeout, which are what a hung box would otherwise cost the whole page.
# The page normally waits far less: only a hung probe runs into this limit.
_STATE_PROBE_TIMEOUT_S = 9.0
PROBE_TIMED_OUT_MESSAGE = "probe timed out"


async def _probe_state_with_limit(rt_dict: dict, host) -> dict:
    """Live state of one runtime, cut off after _STATE_PROBE_TIMEOUT_S.

    A probe that does not answer in time says nothing about the runtime —
    "unknown" is the honest state, not "stopped" (which would invite a start)
    or "failed" (which would claim an error nobody observed).
    """
    try:
        return await asyncio.wait_for(
            runtime_manager.get_runtime_state(rt_dict, host=host),
            timeout=_STATE_PROBE_TIMEOUT_S,
        )
    except asyncio.TimeoutError:
        logger.warning(
            "Runtime '%s': state probe timed out after %.1fs",
            rt_dict.get("slug"), _STATE_PROBE_TIMEOUT_S,
        )
        return {
            "state": "unknown",
            "http_reachable": False,
            "container_status": "probe_timeout",
            # Same key the ssh_process "unconfigured" answer uses — a
            # generic "message" would collide inside the {**rt, **state} merge.
            "state_message": PROBE_TIMED_OUT_MESSAGE,
        }


#: ``container_status`` of a row that was deliberately not probed
#: (``GET /runtimes?probe=false``) — same slot ``probe_timeout`` uses, so the
#: frontend can tell "not asked yet" from "asked, no answer".
NOT_PROBED_CONTAINER_STATUS = "not_probed"
_NOT_PROBED_STATE = {
    "state": "unknown",
    "http_reachable": False,
    "container_status": NOT_PROBED_CONTAINER_STATUS,
}


@router.get("")
async def list_runtimes(
    probe: bool = Query(
        True,
        description=(
            "false = the rows straight from the DB, no live probe "
            "(state 'unknown', container_status 'not_probed')."
        ),
    ),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Returns all enabled runtimes with their current state.

    Phase 16 (D-01/D-03): Reads exclusively from the DB table `runtimes`.
    The JSON file `backend/config/runtimes.json` is now only a bootstrap seed.

    ``probe=false`` (round-2 user test, 23.10.2026): the same rows without the
    live probes — milliseconds instead of the slowest box. For readers that
    only need the row (the agent page's runtime pill: model, box, window) and
    for the runtimes page's first paint while the probed list is on its way.
    Nothing that DECIDES on a state (recipe switcher, start/stop) may read
    this variant: its state is "unknown" on purpose.
    """
    runtimes = await runtime_manager.list_db_runtimes(session)

    # Verbund-UI Phase 1b (30.08.2026): member hosts of a multi-node runtime
    # (runtime_hosts), batched in one query rather than per-row — the
    # overwhelming majority of runtimes have zero rows here (solo), so this
    # is empty/cheap in the common case and avoids an N+1 for the rest.
    member_hosts_by_runtime: dict[uuid.UUID, list[dict]] = {}
    runtime_ids = [rt.id for rt in runtimes]
    if runtime_ids:
        membership_rows = (
            await session.execute(
                select(RuntimeHost, Host)
                .join(Host, RuntimeHost.host_id == Host.id)
                .where(RuntimeHost.runtime_id.in_(runtime_ids))
                .order_by(RuntimeHost.node_rank)
            )
        ).all()
        runtime_head_ids = {rt.id: rt.host_id for rt in runtimes}
        for rh, member_host in membership_rows:
            # Defensive: the head lives in runtimes.host_id and must NEVER also
            # appear as a member_host (promise in docs + model). Skip unknown
            # roles too — the frontend types hard-declare head|worker.
            if runtime_head_ids.get(rh.runtime_id) == rh.host_id:
                continue
            if rh.role not in RUNTIME_HOST_ROLES:
                continue
            member_hosts_by_runtime.setdefault(rh.runtime_id, []).append({
                "host_id": str(member_host.id),
                "slug": member_host.slug,
                "display_name": member_host.display_name,
                "role": rh.role,
                "node_rank": rh.node_rank,
            })

    # Host lookups share the request's DB session, and one AsyncSession must
    # never run two queries at once — so they stay sequential (cheap, local
    # DB). Only the live probes below go out in parallel.
    probe_targets = []
    for rt in runtimes:
        if not rt.enabled:
            continue
        # Pitfall 1 (RESEARCH.md): get_runtime_state expects a dict.
        probe_targets.append((rt, rt.model_dump(), await resolve_host_for_runtime(session, rt)))

    # Each probe is an independent SSH/HTTP round trip to a different box, so
    # the page waits for the SLOWEST probe instead of their sum (measured
    # 23.09.2026: 29 runtimes, 14.2 s sequential, two unreachable boxes alone
    # cost 5 s each). No cache on purpose: the recipe switcher reads this
    # list and must never act on a stale state.
    if probe:
        states = await asyncio.gather(
            *(_probe_state_with_limit(rt_dict, host) for _, rt_dict, host in probe_targets)
        )
    else:
        states = [dict(_NOT_PROBED_STATE) for _ in probe_targets]

    result = []
    for (rt, rt_dict, host), state_info in zip(probe_targets, states):
        # ADR-048: `host` in the payload = {id, slug, display_name} | null.
        # Deliberately overwrites the DEPRECATED legacy string field of the
        # same name from model_dump() — frontend type is `host?: HostRef | null`.
        provider = runtime_naming.resolve_provider(rt.endpoint)
        worker_ref = next(
            (m for m in member_hosts_by_runtime.get(rt.id, []) if m["role"] == "worker"),
            None,
        )
        result.append({
            **rt_dict,
            **state_info,
            # ADR-096 §1.5: worker_host_id derived from runtime_hosts, never stored.
            "topology": runtime_membership.with_derived_worker(
                rt_dict.get("topology"),
                uuid.UUID(worker_ref["host_id"]) if worker_ref else None,
            ),
            "host": _host_ref(host),
            # Group label for the UI, derived from the SAME rule the sort and
            # the catalog use. Sent from here so the picker does not re-derive
            # provider membership client-side — that split is what let the
            # frontend and backend disagree about switchability before.
            # None = no recognised vendor (local vLLM, LM Studio, unsloth).
            "provider_label": provider.label if provider else None,
            # Which agent API key fits this runtime (agent config page). The
            # agent's key is sent as OPENAI_API_KEY for every protocol but
            # anthropic (harness_compat.resolve_provider_credentials);
            # anthropic/grok/kimi/voice rows sign in on their own.
            # agent_key_provider = the secrets.provider whose keys fit, None
            # when no provider key applies (e.g. a local box).
            **_agent_key_fit(rt, provider),
            # Version numbers in the display name that the served model does
            # NOT back — empty list means the name is honest. See
            # _display_name_drift below for why this ships on every row.
            "display_name_drift": runtime_naming.display_name_drift(
                rt.display_name, rt.model_identifier
            ),
            # Verbund-UI Phase 0 (30.08.2026): "local" | "cloud" — lets the
            # agent detail page's runtime picker filter cloud candidates out
            # for host-inplace agents, which can only ever run something
            # physically on their own box.
            "locality": _runtime_locality(rt, host),
            # Cluster UI phase 1b (30.08.2026): additional hosts this runtime
            # spans (a multi-node cluster's workers) — [] for every solo
            # runtime, which today is all of them. The runtime's OWN host_id
            # (the head) is NOT duplicated in here, it stays in "host" above.
            "member_hosts": member_hosts_by_runtime.get(rt.id, []),
            # Slot runtime (ADR-078): a row without a start command and without
            # an anchor cannot boot on a box via the flag. The value is HARD
            # overwritten here instead of only being set at creation, so that a
            # flag set by mistake in the DB never shows the UI a button that
            # reaches into the void. `is_slot` itself comes from rt_dict
            # (model_dump) — the picker's grouping hangs off it.
            "autostart_supported": False if rt.is_slot else rt.autostart_supported,
        })
    result.sort(key=_grouped_sort_key)
    return {"runtimes": result}


@router.get("/live-status")
async def runtimes_live_status(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Watcher-fed live view: what each probeable runtime ACTUALLY serves."""
    result = await session.exec(
        select(Runtime).where(Runtime.enabled.is_(True))
    )
    redis = await get_redis()
    live: dict = {}
    for rt in result.all():
        raw = await redis.get(RedisKeys.runtime_live(rt.slug))
        if raw is None:
            continue
        data = _json.loads(raw)
        served = data.get("served_model")
        data["drift"] = bool(served) and served != (rt.model_identifier or "")
        # Same statement for the context window: what the engine serves vs what
        # the row (and therefore the rendered agent env) still says. Both flags
        # describe the window BEFORE the watcher's two-probe confirmation, so
        # the cockpit can show a pending change the DB does not know about yet.
        served_ctx = data.get("served_context_len")
        data["context_drift"] = bool(served_ctx) and served_ctx != rt.max_context_len
        # Uptime display on the stage (W3, 06.09.2026): serving_since lives in
        # the DB row (runtime_watcher/slot_runtimes set it), not in the Redis
        # snapshot — attached fresh here instead of duplicated in the watcher.
        data["serving_since"] = rt.serving_since.isoformat() if rt.serving_since else None
        live[rt.slug] = data
    return {
        "live": live,
        "watcher_enabled": settings.runtime_watcher_enabled,
        "interval": settings.runtime_watcher_interval,
    }


@router.get("/compat-matrix")
async def get_compat_matrix(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Harness x Provider matrix for the switch UI (ADR-056).

    `harnesses` is the cli-bridge-scoped list (HARNESSES). `host_harnesses` is
    the HostHarnessAdapter registry, added so the agent wizard stops keeping
    its own copy of it: that copy omitted `claude` entirely and assumed every
    host harness is a singleton bridge, which would have blocked creating a
    second claude host agent even though the backend allows it.
    """
    from app.services.harness_compat import (
        HARNESSES, HARNESS_LABELS, incompat_reason, is_compatible, runtime_protocol,
    )
    from app.services.host_harness_adapter import host_harness_catalog
    rows = (await session.execute(select(Runtime).where(Runtime.enabled == True))).scalars().all()  # noqa: E712
    runtimes = []
    for rt in rows:
        compatible = [h for h in HARNESSES if is_compatible(h, rt)]
        reasons = {h: incompat_reason(h, rt) for h in HARNESSES if h not in compatible}
        # Verbund-UI Phase 0 (30.08.2026) — same host resolution/locality
        # rule as GET /runtimes, so any future host-inplace consumer of this
        # matrix (RuntimeSwitchModal, the agent wizard's RuntimeStep) can
        # apply the same filter without re-deriving it.
        host = await resolve_host_for_runtime(session, rt)
        runtimes.append({
            "slug": rt.slug,
            "display_name": rt.display_name,
            "protocol": runtime_protocol(rt),
            "compatible_harnesses": compatible,
            "reasons": reasons,
            "locality": _runtime_locality(rt, host),
        })
    return {
        "harnesses": [{"key": h, "label": HARNESS_LABELS[h]} for h in HARNESSES],
        "host_harnesses": host_harness_catalog(),
        "runtimes": runtimes,
    }


class ProbeEndpointBody(BaseModel):
    url: str

    @field_validator("url")
    @classmethod
    def validate_url(cls, v: str) -> str:
        v = v.strip().rstrip("/")
        if not v.startswith(("http://", "https://")):
            raise ValueError("url must start with http:// or https://")
        return v


@router.post("/probe-endpoint")
async def probe_endpoint(
    body: ProbeEndpointBody, current_user=Depends(require_role(Role.OPERATOR))
):
    """Probe an arbitrary base URL (no runtime row required) — the
    add-runtime wizard's engine/model auto-detection."""
    return await probe_endpoint_url(body.url)


@router.get("/{runtime_id}")
async def get_runtime(
    runtime_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Returns a single runtime from the DB (slug or UUID)."""
    rt = (await session.exec(select(Runtime).where(Runtime.slug == runtime_id))).first()
    if not rt:
        try:
            rt_uuid = uuid.UUID(runtime_id)
        except ValueError:
            rt_uuid = None
        if rt_uuid is not None:
            rt = await session.get(Runtime, rt_uuid)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{runtime_id}' nicht gefunden")
    rt_dict = rt.model_dump()
    host = await resolve_host_for_runtime(session, rt)
    state_info = await runtime_manager.get_runtime_state(rt_dict, host=host)
    # Same host reference as GET /runtimes (list) — one frontend type.
    return {
        **rt_dict,
        **state_info,
        "topology": runtime_membership.with_derived_worker(
            rt_dict.get("topology"),
            await runtime_membership.recorded_worker_id(session, rt.id),
        ),
        "host": _host_ref(host),
    }


@router.get("/{runtime_id}/health")
async def runtime_health(
    runtime_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Live health probe for a runtime."""
    rt, host = await _resolve_runtime_and_host(session, runtime_id)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{runtime_id}' nicht gefunden")
    state_info = await runtime_manager.get_runtime_state(rt, host=host)
    return {"runtime_id": runtime_id, **state_info}


class StartRuntimeBody(BaseModel):
    context_length: int | None = None


@router.post("/{runtime_id}/start")
async def start_runtime(
    runtime_id: str,
    body: StartRuntimeBody = StartRuntimeBody(),
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.OPERATOR)),
):
    """Starts a runtime."""
    rt, host = await _resolve_runtime_and_host(session, runtime_id)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{runtime_id}' nicht gefunden")
    if body.context_length:
        rt = {**rt, "context_length": body.context_length}
    result = await runtime_manager.start_runtime(rt, host=host)
    if not result["ok"]:
        if result.get("switch_lock"):
            # E1 switch lock: the engine this start would end is still working.
            raise HTTPException(status_code=409, detail=result["switch_lock"])
        raise HTTPException(status_code=400, detail=result["message"])
    await runtime_readiness.invalidate_readiness(rt.get("slug") or runtime_id)
    return result


@router.post("/{runtime_id}/stop")
async def stop_runtime(
    runtime_id: str,
    force: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.OPERATOR)),
):
    """Stops a runtime (docker engines: vllm_docker / llamacpp_docker).

    Stage v2 §5/§7 PR 2:
    - Dispatch gate: an agent currently dispatching on this runtime (or its
      slot row on the same box, duo) blocks the stop with 409 — unless
      ``force=true``.
    - Autostart coupling: after a successful stop ``hosts.autostart_enabled``
      goes off if it was on (otherwise the watcher brings the model back).
      The response carries ``autostart_disabled`` + ``host_slug``.
    """
    rt, host = await _resolve_runtime_and_host(session, runtime_id)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{runtime_id}' nicht gefunden")
    if rt.get("is_slot"):
        # ADR-078: the slot row is only an address (no start command, no
        # anchor) — "stopping" it would mean nothing. Stopping goes through
        # the recipe row running on the same box.
        raise HTTPException(
            status_code=400,
            detail={"code": "slot_not_stoppable"},
        )

    runtime_uuid = rt["id"] if isinstance(rt["id"], uuid.UUID) else uuid.UUID(str(rt["id"]))
    host_id = rt.get("host_id")
    if host_id is not None and not isinstance(host_id, uuid.UUID):
        host_id = uuid.UUID(str(host_id))

    # Head launcher (spec §6.7): a working head is never cut off — not even
    # with force (stop the head first). Inert while heads_enabled is off.
    await head_box_guard.guard_runtime_action(session, runtime_uuid, "stop")

    busy_agents = await runtime_stop.find_busy_agents(session, runtime_uuid, host_id)
    if busy_agents and not force:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "agent_busy",
                "agents": runtime_stop.busy_agents_detail(busy_agents),
            },
        )

    result = await runtime_manager.stop_runtime(rt, host=host)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])

    if busy_agents and force:
        runtime_row = await session.get(Runtime, runtime_uuid)
        if runtime_row is not None:
            await runtime_stop.emit_stop_forced(session, runtime_row, busy_agents)

    coupling = await runtime_stop.apply_stop_autostart_coupling(session, host_id)
    result = {**result, **coupling}

    await runtime_readiness.invalidate_readiness(rt.get("slug") or runtime_id)
    return result


@router.post("/{runtime_id}/restart")
async def restart_runtime(
    runtime_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.OPERATOR)),
):
    """Restarts a runtime (docker engines: vllm_docker / llamacpp_docker)."""
    rt, host = await _resolve_runtime_and_host(session, runtime_id)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{runtime_id}' nicht gefunden")
    # Cluster: the restart runs in runtime_manager via stop + launch instead
    # of `docker restart` on the head. The decision falls on topology.nodes,
    # with runtime_hosts as the safety net — and is recorded here as an
    # event, together with the boxes that go along.
    runtime_uuid = rt["id"] if isinstance(rt["id"], uuid.UUID) else uuid.UUID(str(rt["id"]))
    # Head launcher (spec §6.7): no restart under a working head while the
    # engine answers; restarting a dead engine (recovery) stays allowed.
    await head_box_guard.guard_runtime_action(session, runtime_uuid, "restart")
    rt, is_multi_node = await runtime_multinode.resolve_multi_node(session, rt, runtime_uuid)
    result = await runtime_manager.restart_runtime(rt, host=host)
    if not result["ok"]:
        raise HTTPException(status_code=400, detail=result["message"])
    # Uptime display (W3, review finding #443): a triggered restart is not an
    # outage in the watcher's sense (the switch grace period suppresses the
    # failure count) — so we reset serving_since by hand here, on the row
    # itself AND its slot row (if there is one).
    runtime_row = await session.get(Runtime, runtime_uuid)
    if runtime_row is not None and is_multi_node:
        try:
            nodes = await runtime_multinode.describe_nodes(session, runtime_row)
            await runtime_multinode.emit_restart_multinode(session, runtime_row, nodes)
        except Exception:  # noqa: BLE001 — a successful restart stays successful
            logger.exception(
                "runtime.restart_multinode event failed for %s", runtime_row.slug
            )
    if runtime_row is not None:
        try:
            await slot_runtimes.reset_serving_since_for_restart(session, runtime_row)
        except Exception:  # noqa: BLE001 — a successful restart stays successful
            logger.exception(
                "serving_since reset after restart failed for %s", runtime_row.slug
            )
        # A restart after a window edit: the slot serving this instance must
        # carry the instance's window (the instance row is the truth while
        # the engine reports none).
        row_slug = runtime_row.slug
        try:
            await slot_runtimes.mirror_instance_window_to_slot(session, runtime_row)
        except Exception:  # noqa: BLE001 — ein erfolgreicher Restart bleibt erfolgreich
            await session.rollback()
            logger.exception("slot window mirror failed for %s", row_slug)
    await runtime_readiness.invalidate_readiness(rt.get("slug") or runtime_id)
    return result


@router.post("/{runtime_id}/wake")
async def wake_runtime(
    runtime_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.OPERATOR)),
):
    """Wake a power_managed runtime's host via Wake-on-LAN.

    Drops a trigger file for the host-side launchd watcher (the Docker backend
    cannot send an L2 broadcast). Only valid for runtimes with power_managed=true.
    Same rules as ``POST /hosts/{id}/wake`` (round-7 re-check, L5): waking a
    box is an operator action, 503 when the wake helper on the Mac is down, and
    a sent wake drops the box's remembered "asleep" and the readiness of every
    runtime on it.
    """
    rt, host = await _resolve_runtime_and_host(session, runtime_id)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{runtime_id}' nicht gefunden")
    result = await runtime_manager.wake_runtime(rt, host=host)
    box_wake.raise_unless_sent(result)
    await box_wake.forget_box_after_wake(
        session,
        host.host_id if host is not None else None,
        slugs=[rt.get("slug") or runtime_id],
    )
    return result


@router.post("/{runtime_id}/probe-model")
async def probe_model_endpoint(
    runtime_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.OPERATOR)),
):
    """Probes the `/v1/models` endpoint of an OpenAI-compatible runtime and
    persists the result in `runtimes.model_identifier`.

    Phase 16 (D-18/D-19/D-21): Re-uses Phase-15 `probe_runtime_model` helper.
    Idempotent — a second call with an identical probe result returns
    `changed=false` and does not write.
    """
    # Slug-or-UUID lookup (pattern from GET /{runtime_id})
    rt = (await session.exec(select(Runtime).where(Runtime.slug == runtime_id))).first()
    if not rt:
        try:
            rt_uuid = uuid.UUID(runtime_id)
        except ValueError:
            rt_uuid = None
        if rt_uuid is not None:
            rt = await session.get(Runtime, rt_uuid)
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{runtime_id}' nicht gefunden")

    if rt.runtime_type not in _PROBEABLE_RUNTIME_TYPES:
        raise HTTPException(
            status_code=422,
            detail=(
                f"Runtime-Typ '{rt.runtime_type}' unterstuetzt kein Model-Probe. "
                f"Probeable: {sorted(_PROBEABLE_RUNTIME_TYPES)}."
            ),
        )

    old_model = rt.model_identifier
    # Procedure + stored result: check registry, kind ``runtime``.
    from app.services import config_checks

    try:
        run = await config_checks.run_check(session, "runtime", str(rt.id))
        probed = run.outcome.detail.get("model_id")
    except config_checks.CheckNotRunnable:
        probed = None  # no endpoint set — nothing to probe
    new_model = probed if probed else old_model
    changed = bool(probed) and probed != old_model

    if changed:
        rt.model_identifier = probed
        rt.updated_at = datetime.now(timezone.utc)
        session.add(rt)
        await session.commit()
        await session.refresh(rt)

    return {
        "slug": rt.slug,
        "old_model_identifier": old_model,
        "new_model_identifier": new_model,
        "changed": changed,
    }


# ── DB-backed CRUD endpoints (for UI management) ─────────────────────────────
# These work against the `runtimes` table (Phase 1) and will become the
# source of truth once runtime_manager is fully refactored off the JSON seed.


async def _validate_host_id(session: AsyncSession, host_id: uuid.UUID) -> None:
    """422 if the host UUID doesn't point to a registry row (ADR-048).

    Without this check, SQLite (tests, no FK enforcement) would accept a
    dead binding that the resolver would then just log away."""
    from app.models.host import Host

    if await session.get(Host, host_id) is None:
        raise HTTPException(
            status_code=422,
            detail=f"host_id {host_id} zeigt auf keinen Host (GET /api/v1/hosts)",
        )


#: Fields whose change must re-evaluate the start-command requirement. A
#: PATCH to ui_order or similar leaves an old row without a command alone —
#: it stays readable (contract), only enabling/binding/retyping is refused.
_LAUNCH_COMMAND_RULE_FIELDS = frozenset({"launch_command", "enabled", "host_id", "runtime_type"})

LAUNCH_COMMAND_REQUIRED = (
    "Launch command missing — an enabled runtime with a box needs a "
    "launch command (launch_command), otherwise MC can never start it."
)


def _require_launch_command(rt: Runtime) -> None:
    """Recipe switcher (contract 02.09.2026): launch_command is required for
    enabled + host-bound — in the router, not as a DB NOT NULL, so cloud
    runtimes without a box stay untouched. Only engines that MC starts via a
    command (recipe_switcher.COMMAND_DRIVEN_RUNTIME_TYPES): LM Studio loads
    via ``lms load``, a required field would be a lie there."""
    if (
        rt.enabled
        and rt.host_id is not None
        and rt.runtime_type in recipe_switcher.COMMAND_DRIVEN_RUNTIME_TYPES
        and not (rt.launch_command or "").strip()
    ):
        raise HTTPException(status_code=422, detail=LAUNCH_COMMAND_REQUIRED)


async def _member_hosts_payload(session: AsyncSession, rt: Runtime) -> list[dict]:
    """Same shape + head-exclusion rule as GET /runtimes' ``member_hosts``
    (see ``list_runtimes`` above) — duplicated rather than extracted into
    one shared helper because GET /runtimes batches this for N runtimes in
    one query, while the CRUD endpoints only ever need it for the single row
    they just touched."""
    rows = (
        await session.execute(
            select(RuntimeHost, Host)
            .join(Host, RuntimeHost.host_id == Host.id)
            .where(RuntimeHost.runtime_id == rt.id)
            .order_by(RuntimeHost.node_rank)
        )
    ).all()
    out: list[dict] = []
    for rh, member_host in rows:
        if rt.host_id == rh.host_id:
            continue
        if rh.role not in RUNTIME_HOST_ROLES:
            continue
        out.append({
            "host_id": str(member_host.id),
            "slug": member_host.slug,
            "display_name": member_host.display_name,
            "role": rh.role,
            "node_rank": rh.node_rank,
        })
    return out


#: 422 detail for a duo PATCH/POST with no worker box anywhere — names both
#: ways out (critic finding 19.10.2026: the bare "requires worker_host_id"
#: left recipe-built rows without a hint).
DUO_NEEDS_WORKER = (
    "topology.nodes 2 needs a worker box: set topology.worker_host_id, or start "
    "the duo via POST /api/v1/hosts/{head_id}/recipes/{recipe_slug}/start "
    "(it picks a free worker and records it). See ADR-077."
)


def _duo_nodes(topology: dict) -> int:
    """``topology.nodes`` as a strict int in {1, 2} — 422 for anything else.

    Strict on purpose: "zwei", null, -5, true or 2.9 used to fall back to solo
    silently and drop a given worker_host_id; nodes=3 was stored with a single
    worker. There is one worker field, so a duo is the largest topology this
    endpoint can record.
    """
    if "nodes" not in topology:
        return 1
    nodes = topology["nodes"]
    if isinstance(nodes, bool) or not isinstance(nodes, int) or nodes < 1:
        raise HTTPException(
            status_code=422,
            detail=f"topology.nodes must be 1 (solo) or 2 (duo), got {nodes!r}",
        )
    if nodes > 2:
        raise HTTPException(
            status_code=422,
            detail=(
                f"topology.nodes={nodes} is not supported here — one worker box "
                "(topology.worker_host_id) means at most 2 nodes"
            ),
        )
    return nodes


async def _plan_duo_membership(
    session: AsyncSession, rt: Runtime
) -> tuple[str, Host | None, Host | None]:
    """Decide what ``runtime_hosts`` must hold for ``rt`` after this write (PR G).

    Called BEFORE the commit, so a 4xx here never leaves a half-written
    runtime behind. Returns one of:

    * ``("set", head, worker)`` — a duo (``topology.nodes == 2``): head is
      ``rt.host_id``, worker is ``topology.worker_host_id`` or, for a
      recipe-built row without that key, the worker ``runtime_hosts``
      already records.
    * ``("clear", None, None)`` — solo: any member rows of this runtime go
      (demoting a duo must free its worker box).

    The worker must pass the same rule as the recipe start
    (``recipe_switcher.check_duo_pair`` → ``duo_worker_candidates``) — no
    second, looser validator on a table that drives eviction on the worker
    box. This makes the DB and the "in use" display true; it does not write
    the recipe's .env on the head — POST /hosts/{id}/recipes/{slug}/start
    stays the canonical way to start a duo.
    """
    topology = rt.topology if isinstance(rt.topology, dict) else {}
    nodes = _duo_nodes(topology)
    worker_host_id = topology.get("worker_host_id")
    if nodes < 2:
        if worker_host_id:
            raise HTTPException(
                status_code=422,
                detail=(
                    "topology.worker_host_id is set but topology.nodes is 1 — "
                    "set nodes to 2 for a duo, or drop worker_host_id"
                ),
            )
        return ("clear", None, None)

    if rt.host_id is None:
        raise HTTPException(
            status_code=422,
            detail=(
                "topology.nodes 2 requires the runtime's own host_id (the head) — "
                "to unbind a duo, set topology.nodes to 1 first"
            ),
        )
    if worker_host_id:
        try:
            worker_uuid = uuid.UUID(str(worker_host_id))
        except ValueError:
            raise HTTPException(
                status_code=422,
                detail=f"topology.worker_host_id '{worker_host_id}' is not a valid host id",
            )
    else:
        worker_uuid = await runtime_membership.recorded_worker_id(session, rt.id)
        if worker_uuid is None:
            raise HTTPException(status_code=422, detail=DUO_NEEDS_WORKER)
    worker = await session.get(Host, worker_uuid)
    if worker is None:
        raise HTTPException(
            status_code=422,
            detail=(
                f"topology.worker_host_id {worker_uuid} does not point to a "
                "registered host (GET /api/v1/hosts)"
            ),
        )
    if rt.host_id == worker.id:
        raise HTTPException(
            status_code=422,
            detail="the worker box must differ from the runtime's own host_id (head)",
        )
    head = await session.get(Host, rt.host_id)
    if head is None:
        raise HTTPException(
            status_code=422,
            detail=f"runtime head host_id {rt.host_id} does not point to a registered host",
        )
    try:
        await recipe_switcher.check_duo_pair(session, rt, head, worker)
    except recipe_switcher.RecipeStartError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
    return ("set", head, worker)


async def _apply_duo_membership(
    session: AsyncSession,
    rt: Runtime,
    plan: tuple[str, Host | None, Host | None],
    *,
    running: bool | None = None,
) -> None:
    """Stage the planned membership in the caller's transaction (no commit).

    Goes through the one writer (``runtime_membership``, ADR-096 §1): a
    structural problem is a 422, moving a RUNNING runtime to other boxes a
    409. With ``topology.recipe_slug`` the recipe's box count must match.
    """
    action, head, worker = plan
    try:
        if action == "set":
            topology = rt.topology if isinstance(rt.topology, dict) else {}
            recipe = None
            if topology.get("recipe_slug"):
                recipe = (
                    await session.exec(
                        select(LocalRecipe).where(LocalRecipe.slug == topology["recipe_slug"])
                    )
                ).first()
            await runtime_membership.set_members(
                session, rt, runtime_membership.duo(head.id, worker.id),
                recipe=recipe, running=running, commit=False,
            )
        else:
            await runtime_membership.clear_members(
                session, rt, running=running, commit=False
            )
    except runtime_membership.MembershipError as exc:
        await session.rollback()
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc


async def _runtime_row_response(session: AsyncSession, rt: Runtime) -> dict:
    """CRUD response with the same host shape as GET /runtimes (HostRef|null).

    Without this, POST/PATCH would return the DEPRECATED legacy string field
    `host`, while GET returns an object — one field name, two shapes.

    Also carries ``display_name_drift`` so a write that leaves a lying name
    behind says so in its own response — see the note on that field below.

    ``member_hosts`` (PR G) gives GET /runtimes parity: a caller that just
    created/patched a duo runtime via this endpoint can see the worker row
    ``_plan_duo_membership`` + ``recipe_switcher.set_runtime_members``
    wrote, in the same response, without a second GET /runtimes round trip.
    """
    host = await resolve_host_for_runtime(session, rt)
    return {
        **rt.model_dump(),
        # ADR-096 §1.5: worker_host_id is derived from runtime_hosts, never stored.
        "topology": runtime_membership.with_derived_worker(
            rt.topology, await runtime_membership.recorded_worker_id(session, rt.id)
        ),
        "host": _host_ref(host),
        "display_name_drift": runtime_naming.display_name_drift(
            rt.display_name, rt.model_identifier
        ),
        "member_hosts": await _member_hosts_payload(session, rt),
    }


@router.post("/db")
async def create_runtime_db(
    body: RuntimeCreate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Create a new runtime in the DB. Returns the saved row."""
    existing = (await session.exec(select(Runtime).where(Runtime.slug == body.slug))).first()
    if existing:
        raise HTTPException(status_code=409, detail=f"Runtime slug '{body.slug}' already exists")
    if body.host_id is not None:
        await _validate_host_id(session, body.host_id)
    rt = Runtime(**body.model_dump())
    _require_launch_command(rt)
    duo_plan = await _plan_duo_membership(session, rt)
    # The worker lives in runtime_hosts only (ADR-096 §1.5) — the request's
    # topology.worker_host_id was translated above and is not stored.
    rt.topology = runtime_membership.without_legacy_worker(rt.topology)
    session.add(rt)
    if duo_plan[0] == "set":
        # One transaction: the runtime row and its members commit together.
        await session.flush()
        await _apply_duo_membership(session, rt, duo_plan)
    await session.commit()
    await session.refresh(rt)
    return await _runtime_row_response(session, rt)


@router.patch("/db/{slug}")
async def update_runtime_db(
    slug: str,
    body: RuntimeUpdate,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Update fields on a DB-backed runtime.

    host_id (ADR-048) and api_key_secret_id (ADR-056) go through
    model_fields_set instead of exclude_none: an explicit null unbinds the
    runtime from the host/secret (prerequisite for DELETE /api/v1/hosts/{id},
    whose 409 guard only clears after unbind).
    """
    rt = (await session.exec(select(Runtime).where(Runtime.slug == slug))).first()
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{slug}' not found")
    # "Does it run?" for a duo whose boxes this PATCH may change — asked NOW,
    # about the boxes it runs on now, and with no transaction open (the probe
    # is network). Asked after the mutation below it would probe the NEW head
    # and let a running duo move. Solo runtimes (no rows) never probe.
    running_before: bool | None = None
    if {"topology", "host_id"} & body.model_fields_set and await runtime_membership.members_of(
        session, rt.id
    ):
        await session.commit()  # ends the read transaction; nothing is pending
        running_before = await runtime_membership.is_running(session, rt)
    changes = body.model_dump(exclude_none=True)
    changes.pop("host_id", None)
    changes.pop("api_key_secret_id", None)
    # A manual model_identifier edit must propagate exactly like the watcher's
    # drift detection (ADR-054): flag bound cli-bridge agents for a re-sync and
    # emit runtime.model_changed. Non-probeable cloud runtimes (Anthropic) have
    # no watcher, so this PATCH is their only path to a fresh model.
    old_model = rt.model_identifier
    old_vision = rt.supports_vision
    old_reasoning = rt.supports_reasoning
    old_window = runtime_context_window(rt)
    for k, v in changes.items():
        setattr(rt, k, v)
    if "host_id" in body.model_fields_set:
        if body.host_id is not None:
            await _validate_host_id(session, body.host_id)
        rt.host_id = body.host_id
    if "api_key_secret_id" in body.model_fields_set:
        rt.api_key_secret_id = body.api_key_secret_id
    if body.model_fields_set & _LAUNCH_COMMAND_RULE_FIELDS:
        _require_launch_command(rt)
    # Validate BEFORE commit (same reasoning as create_runtime_db): a 4xx here
    # must not leave an otherwise-valid PATCH half-committed. host_id counts
    # too: moving a duo's head must move its head row (and must not land on
    # the worker box), or runtime_hosts keeps pointing at the old box.
    duo_plan = (
        await _plan_duo_membership(session, rt)
        if {"topology", "host_id"} & body.model_fields_set
        else None
    )
    if duo_plan is not None:
        rt.topology = runtime_membership.without_legacy_worker(rt.topology)
    rt.updated_at = datetime.now(timezone.utc)
    session.add(rt)
    if duo_plan is not None:
        await session.flush()
        await _apply_duo_membership(session, rt, duo_plan, running=running_before)
    await session.commit()
    await session.refresh(rt)

    # Name-vs-model honesty (the display_name_drift helper from #183, until now
    # only exercised by the migration that introduced it). `qwen-general` was
    # called "Spark vLLM (Laguna/Qwen — switchable)" while it served
    # deepseek-v4-flash-0731-spark; the row was correct and the label was a
    # lie, which is worse than an obviously empty field because nobody
    # double-checks a name that looks specific.
    #
    # Deliberately a WARNING and not a 4xx: the operator may be renaming and
    # repointing in two steps, and a hard block would make the intermediate
    # state unreachable. The response carries the finding (see
    # _runtime_row_response) so the UI can say it out loud; this log line is
    # for the case where the write came from somewhere without a UI.
    if {"display_name", "model_identifier"} & set(changes):
        drift = runtime_naming.display_name_drift(rt.display_name, rt.model_identifier)
        if drift:
            logger.warning(
                "runtime %s: display_name %r claims version(s) %s that "
                "model_identifier %r does not back",
                rt.slug, rt.display_name, ", ".join(drift), rt.model_identifier,
            )

    model_changed = "model_identifier" in changes and rt.model_identifier != old_model
    if model_changed:
        await invalidate_cached_model(rt.slug)
        await activity.emit_event(
            session,
            "runtime.model_changed",
            f"{rt.slug}: {old_model or 'n/a'} → {rt.model_identifier}",
            severity="info",
            detail={
                "slug": rt.slug,
                "old_model": old_model,
                "new_model": rt.model_identifier,
                "source": "manual_edit",
            },
        )

    # A manual supports_vision edit (operator incident 09.10.2026) is the only
    # way to fix an already-running instance's vision flag without a restart —
    # recipe_switcher.build_runtime_from_recipe flags agents on exactly this
    # change during a switch (previous_vision != updated.supports_vision), and
    # this endpoint must do the same, or the edit lands in the DB and never
    # reaches the bound omp agent's rendered models.yml until something else
    # happens to restart it.
    vision_changed = "supports_vision" in changes and rt.supports_vision != old_vision
    if vision_changed:
        await activity.emit_event(
            session,
            "runtime.vision_changed",
            f"{rt.slug}: supports_vision {old_vision} → {rt.supports_vision}",
            severity="info",
            detail={
                "slug": rt.slug,
                "supports_vision": rt.supports_vision,
                "source": "manual_edit",
            },
        )

    # A window edit reaches the rendered env too (OMP_CONTEXT_WINDOW /
    # MC_CONTEXT_WINDOW) — the agents on this row need the same re-sync. Only
    # the TOLD window counts (runtime_window.runtime_context_window: the max,
    # preferred only as its fallback): a preferred edit below a set max
    # renders nothing new, so it flags nobody and mirrors nothing.
    window_changed = runtime_context_window(rt) != old_window
    # The reasoning flag decides omp's thinking cap (routers/internal.py,
    # omp_thinking_budget -> models.yml compat.extraBody), so an edit must
    # reach the bound agents like a vision edit does.
    reasoning_changed = (
        "supports_reasoning" in changes and rt.supports_reasoning != old_reasoning
    )
    if model_changed or vision_changed or window_changed or reasoning_changed:
        await mark_agents_for_sync(session, rt)

    # …and the slot row serving this instance takes the new window (live
    # 23.10.2026: only the instance was patched, the slot stayed at 1M).
    if window_changed:
        rt_slug = rt.slug  # read before: a broken session cannot lazy-load it
        try:
            await slot_runtimes.mirror_instance_window_to_slot(session, rt)
        except Exception:  # noqa: BLE001 — the PATCH itself succeeded
            # A failed DB operation leaves the session unusable — without the
            # rollback the refresh below raises and the PATCH answers 500
            # although the edit is already committed.
            await session.rollback()
            logger.exception("slot window mirror failed for %s", rt_slug)
        await session.refresh(rt)

    return await _runtime_row_response(session, rt)


@router.delete("/db/{slug}", status_code=204)
async def delete_runtime_db(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Delete a DB-backed runtime. Agents referencing it get runtime_id=NULL
    (ON DELETE SET NULL) and fall back to docker-compose env."""
    rt = (await session.exec(select(Runtime).where(Runtime.slug == slug))).first()
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{slug}' not found")
    await session.delete(rt)
    await session.commit()
    return None


@router.get("/db/{slug}/agents")
async def runtime_db_agents(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Return the agents currently assigned to this runtime.

    Powers the 'N Agents assigned' badge on the /runtimes page.
    """
    rt = (await session.exec(select(Runtime).where(Runtime.slug == slug))).first()
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{slug}' not found")
    agents = (await session.exec(select(Agent).where(Agent.runtime_id == rt.id))).all()
    return {
        "runtime_slug": rt.slug,
        "count": len(agents),
        "agents": [
            {
                "id": str(a.id),
                "name": a.name,
                "agent_runtime": a.agent_runtime,
                "pending_runtime_sync": a.pending_runtime_sync,
            }
            for a in agents
        ],
    }


@router.post("/db/{slug}/sync-agents")
async def force_sync_runtime_agents(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.OPERATOR)),
):
    """Force the pending-model sync for this runtime's flagged agents NOW —
    including busy ones (their in-flight task will be interrupted).

    Scoped to this runtime's agents only (runtime_id filter) — without it a
    force-sync on one runtime would restart every pending agent fleet-wide,
    including busy agents bound to unrelated runtimes.
    """
    rt = (await session.exec(select(Runtime).where(Runtime.slug == slug))).first()
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{slug}' not found")
    await sync_pending_agents(session, force=True, runtime_id=rt.id)
    return {"synced": True}


# ── Engine Control v0: Autostart Toggle (ADR-057) ────────────────────────────


async def _load_autostart_runtime(session: AsyncSession, slug: str) -> Runtime:
    rt = (await session.exec(select(Runtime).where(Runtime.slug == slug))).first()
    if not rt:
        raise HTTPException(status_code=404, detail=f"Runtime '{slug}' not found")
    if not rt.autostart_supported:
        raise HTTPException(
            status_code=422,
            detail=f"Runtime '{slug}' does not support an autostart flag "
            f"(autostart_supported=false — PATCH /runtimes/db/{slug} to enable it)",
        )
    if not rt.autostart_flag_path:
        raise HTTPException(
            status_code=422,
            detail=f"Runtime '{slug}' hat keinen autostart_flag_path konfiguriert "
            f"(PATCH /runtimes/db/{slug})",
        )
    return rt


@router.get("/db/{slug}/autostart")
async def get_runtime_autostart(
    slug: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Live status of the autostart flag file on the runtime's bound host.

    On-demand, not part of the watcher tick (ADR-054) — this touches SSH
    and should only run when someone looks at the /runtimes page or hits the
    button, not on a fleet-wide timer.
    """
    rt = await _load_autostart_runtime(session, slug)
    host = await resolve_host_for_runtime(session, rt)
    status = await get_autostart_status(rt.autostart_flag_path, host=host)
    return {
        "slug": rt.slug,
        "flag_path": rt.autostart_flag_path,
        "enabled": status.enabled,
        "reachable": status.reachable,
    }


class SetAutostartBody(BaseModel):
    enabled: bool


@router.post("/db/{slug}/autostart")
async def post_runtime_autostart(
    slug: str,
    body: SetAutostartBody,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.OPERATOR)),
):
    """Touches/removes the autostart flag file over SSH, then reads it back
    to confirm — never trusts the write blindly, never leaks a stack trace
    into the UI when the host is unreachable."""
    rt = await _load_autostart_runtime(session, slug)
    host = await resolve_host_for_runtime(session, rt)
    try:
        status = await set_autostart(rt.autostart_flag_path, body.enabled, host=host)
    except AutostartHostUnreachable:
        raise HTTPException(
            status_code=502,
            detail="Host nicht erreichbar — Autostart-Status unbekannt",
        )
    await activity.emit_event(
        session,
        "runtime.autostart_changed",
        f"{rt.slug}: Autostart {'aktiviert' if body.enabled else 'deaktiviert'}"
        + ("" if status.enabled == body.enabled else " (Verifikation fehlgeschlagen)"),
        severity="info" if status.enabled == body.enabled else "warning",
        detail={
            "slug": rt.slug,
            "requested_enabled": body.enabled,
            "confirmed_enabled": status.enabled,
            "flag_path": rt.autostart_flag_path,
        },
    )
    return {
        "slug": rt.slug,
        "flag_path": rt.autostart_flag_path,
        "enabled": status.enabled,
        "reachable": status.reachable,
    }
