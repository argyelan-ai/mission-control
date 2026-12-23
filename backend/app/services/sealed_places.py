"""Sealed places — the right-hand build's owner of sealed rows (ADR-110 PR 5).

ADR-114 renders sealed workloads from declarations; this module turns a
sealed ``agents`` row into that declaration and runs its life cycle:

- ``provision`` — checks the row (``place_problems``), rotates the place's MC
  token, stores it ONLY on the guard side (vault provider ``mc-sealed``,
  never the ``mc-agent`` provider that ``/internal/bootstrap`` serves; one
  ``MC_TOKEN_<SLUG>`` line in ``docker/.env.agents`` that only the guard's
  environment interpolates), then renders the fleet file with every
  provisioned sealed place (``write_compose_agents(sealed_workloads=…)``):
  the sealed service, the guard service and the bindings file;
- ``start`` / ``stop`` — compose up of the guard and the place, then the
  outside check (``enforce_sealed_container``; a violation stops it);
- ``remove`` — the way back: stop and remove the container, render without
  it (the guard goes with the last place), drop the token line and the vault
  secret, remove the place's volumes, set the row back to ``local``;
- ``watch_once`` — the health cycle (main.py lifespan): for every
  provisioned place the outside check, and a seal-check exit code read from
  outside becomes ONE ``seal_failed`` error event in the place's main chat
  (ADR-110 §3: no free text leaves the container — only the code, mapped to
  a fixed case word the error card has EN/DE sentences for). A place that
  failed its seal is stopped so it does not restart in a loop.

Nothing here runs while no sealed row exists. ``python -m
app.services.sealed_places`` is the operator's command line (runbook:
docs/setup/sealed-place.md).
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import logging
import os
import re
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Sequence
from urllib.parse import urlsplit

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent, sealed_row_problems
from app.services import sealed_workloads as sw
from app.services.compose_renderer import write_compose_agents
from app.services.harness_compat import supports_tool_allowlist

logger = logging.getLogger(__name__)

#: The sealed omp image (scripts/build-agent-images.sh sealed-omp).
#: ``MC_SEALED_OMP_IMAGE`` overrides it (a registry tag, a test image).
SEALED_OMP_IMAGE_DEFAULT = "mc-sealed-omp:latest"
#: The image's agent user (docker/mc-sealed/omp/Dockerfile): never root,
#: never the fleet image's uid.
SEALED_OMP_USER = "10001:10001"
#: omp's own state (profile, sessions) — the only writable volume.
SEALED_OMP_VOLUMES: tuple[tuple[str, str], ...] = (("omp", "/home/agent/.omp"),)
#: The catalog mc-mcp reads inside the image (Dockerfile COPY target).
SEALED_OMP_CATALOG = "/opt/mc-seal/omp/tool_catalogs/sealed.reader.json"

#: Vault provider + key of a sealed place's MC token. Not ``mc-agent``:
#: ``/internal/bootstrap`` serves that provider to containers.
TOKEN_PROVIDER = "mc-sealed"
TOKEN_KEY_PREFIX = "mc_sealed_token_"

#: Seal-check exit codes (docker/mc-sealed/seal_check.py, seal-entrypoint.sh)
#: → the case word of the error event (``chat.error.seal_failed_<case>Body``).
SEAL_EXIT_CASES: dict[int, str] = {
    10: "interfaces", 11: "sockets", 12: "socket_files", 13: "mounts",
    14: "canaries", 15: "matrix", 16: "guard_health", 17: "harness",
    18: "connect", 19: "config", 20: "forwarder",
}
SEAL_ERROR_CODE = "seal_failed"
OUTSIDE_CASE = "outside"

#: The model settings a sealed omp place takes from ``build_runtime_env`` —
#: an allow-list: a credential never reaches the sealed side this way.
_RUNTIME_ENV_KEYS = ("OPENAI_MODEL", "OMP_CONTEXT_WINDOW", "OMP_MAX_TOKENS", "OMP_THINKING_BUDGET")

#: A sealed place's thinking (ADR-110 §10). Per place, in the row's
#: ``dispatch_config`` under this key (a sealed place has no dispatch, so the
#: per-agent override map carries no other meaning for it). Values:
#:
#: - ``"off"`` (the default) — ``OMP_THINKING_OFF=1``: every model request
#:   carries ``chat_template_kwargs.enable_thinking=false`` (render-omp-
#:   config.sh); the runtime's thinking cap is dropped;
#: - ``"runtime"`` — the bound runtime decides, like the fleet
#:   (``OMP_THINKING_BUDGET`` from build_runtime_env, often none);
#: - a positive integer — that many thinking tokens (``thinking_budget``).
#:
#: Why off by default: S2 (2026-12-15) measured a median of 29 s with
#: unbounded thinking — 1000–2800 output tokens per question at about
#: 45 tokens/s, over 3–9 model rounds — against a target of a 6 s median.
#: The seven read sentences need tool calls, not long reasoning.
SEALED_THINKING_KEY = "sealed_thinking"
SEALED_THINKING_OFF = "off"
SEALED_THINKING_RUNTIME = "runtime"
SEALED_THINKING_DEFAULT = SEALED_THINKING_OFF
_ENV_LINE_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=")

Runner = Callable[[list[str]], Any]

#: Provisioned places the last render left out, with why (slug → problems):
#: the health flag the watch reports every round until the row holds again.
LEFT_OUT: dict[str, list[str]] = {}


class SealedPlaceError(Exception):
    """A sealed place cannot be provisioned/started. ``problems`` are fixed
    sentences (no secret, no host)."""

    def __init__(self, problems: Sequence[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = list(problems)


def sealed_omp_image() -> str:
    return os.environ.get("MC_SEALED_OMP_IMAGE", "").strip() or SEALED_OMP_IMAGE_DEFAULT


def token_key(slug: str) -> str:
    return f"{TOKEN_KEY_PREFIX}{slug}"


def _settings_repo() -> Path:
    from app.config import settings

    return Path(settings.mc_repo_path)


def default_env_agents_path() -> Path:
    return _settings_repo() / "docker" / ".env.agents"


# ── the row → the declaration ────────────────────────────────────────────────


def model_origin(endpoint: str | None) -> str:
    """The runtime endpoint as the guard's model target: an http origin; a
    path may only be empty or ``/v1`` (the profile's rules carry ``/v1``)."""
    if not endpoint:
        raise SealedPlaceError(["the runtime has no endpoint"])
    parts = urlsplit(endpoint.strip())
    if parts.scheme != "http" or not parts.netloc or parts.query or parts.fragment or "@" in parts.netloc:
        raise SealedPlaceError(["the runtime endpoint must be a plain http origin (no user, no query)"])
    if parts.path.rstrip("/") not in ("", "/v1"):
        raise SealedPlaceError(["the runtime endpoint path must be empty or /v1"])
    origin = f"http://{parts.netloc}"
    try:
        sw.validate_model_target(origin)
    except sw.SealedRenderError as exc:
        raise SealedPlaceError([f"the model runtime is not on the LAN or tailnet ({exc.code})"]) from None
    return origin


def sealed_thinking(agent: Agent) -> str | int:
    """The place's thinking setting (``SEALED_THINKING_KEY``), validated:
    ``"off"``, ``"runtime"`` or a thinking budget. An unset key is the
    default; anything else raises SealedPlaceError (never a silent default)."""
    return parse_thinking((agent.dispatch_config or {}).get(SEALED_THINKING_KEY, SEALED_THINKING_DEFAULT))


def parse_thinking(raw: Any) -> str | int:
    """A thinking value — stored or typed by the operator — validated."""
    from app.egress_proxy.body_filters import MAX_THINKING_BUDGET

    if isinstance(raw, str):
        raw = raw.strip()
    if raw in (SEALED_THINKING_OFF, SEALED_THINKING_RUNTIME):
        return raw
    if isinstance(raw, str) and raw.isascii() and raw.isdigit():
        raw = int(raw)
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 < raw <= MAX_THINKING_BUDGET:
        return raw
    raise SealedPlaceError([
        f"thinking setting must be '{SEALED_THINKING_OFF}', '{SEALED_THINKING_RUNTIME}' "
        f"or a token count from 1 to {MAX_THINKING_BUDGET}",
    ])


def thinking_environment(setting: str | int, runtime_budget: str | None) -> dict[str, str]:
    """The thinking variables of a sealed place's environment."""
    if setting == SEALED_THINKING_OFF:
        return {"OMP_THINKING_OFF": "1"}
    if setting == SEALED_THINKING_RUNTIME:
        return {"OMP_THINKING_BUDGET": runtime_budget} if runtime_budget else {}
    return {"OMP_THINKING_BUDGET": str(setting)}


async def _runtime(session: AsyncSession, agent: Agent):
    from app.models.runtime import Runtime

    if agent.runtime_id is None:
        return None
    return await session.get(Runtime, agent.runtime_id)


async def place_problems(session: AsyncSession, agent: Agent) -> list[str]:
    """Why ``agent`` cannot run as a sealed place (empty = it can)."""
    if not agent.sealed:
        return ["not a sealed place"]
    problems = list(sealed_row_problems(agent))
    if not supports_tool_allowlist(agent.harness):
        # ADR-110 §1: only a harness with a tool gate may carry a sealed place.
        problems.append("the harness has no tool allow-list (tool_allowlist)")
    if agent.agent_runtime != "cli-bridge":
        problems.append("a sealed place runs as a container (agent_runtime cli-bridge)")
    if agent.archived_at is not None:
        problems.append("the sealed place is archived")
    try:
        sealed_thinking(agent)
    except SealedPlaceError as exc:
        problems.extend(exc.problems)
    if agent.slug:
        clash = await token_env_clash(session, agent)
        if clash:
            problems.append(f"another agent's slug maps to the same token variable ({sw.mc_token_env(agent.slug)})")
    runtime = await _runtime(session, agent)
    if runtime is None:
        problems.append("a sealed place needs a model runtime")
    else:
        if not getattr(runtime, "enabled", True):
            problems.append("the model runtime is disabled")
        if not (getattr(runtime, "model_identifier", None) or "").strip():
            problems.append("the model runtime has no model id")
        try:
            model_origin(getattr(runtime, "endpoint", None))
        except SealedPlaceError as exc:
            problems.extend(exc.problems)
    return problems


async def token_env_clash(session: AsyncSession, agent: Agent) -> bool:
    """Whether another agent's slug gives the same ``MC_TOKEN_<SUFFIX>`` —
    ``a-b`` and ``a_b`` share one line in ``docker/.env.agents``."""
    suffix = sw.env_suffix(agent.slug)
    rows = await session.exec(select(Agent.slug).where(Agent.id != agent.id, Agent.slug.is_not(None)))
    return any(sw.env_suffix(slug) == suffix for slug in rows.all())


def journal_environment() -> dict[str, str]:
    """The chat journal's switch (ADR-117 §6), and how many chats stay open.
    The values themselves: a sealed service takes no ``${...}``. Nothing for
    what is not set."""
    from app.config import settings

    count = settings.omp_acp_chat_max_open.strip()
    return {
        **({"OMP_ACP_CHAT_JOURNAL": "1"} if settings.omp_acp_chat_journal else {}),
        **({"OMP_ACP_CHAT_MAX_OPEN": count} if count.isdigit() and int(count) > 0 else {}),
    }


async def workload_for(session: AsyncSession, agent: Agent) -> sw.SealedWorkload:
    """The ADR-114 declaration of ``agent``'s sealed place."""
    problems = await place_problems(session, agent)
    if problems:
        raise SealedPlaceError(problems)
    from app.routers.internal import build_runtime_env

    runtime = await _runtime(session, agent)
    origin = model_origin(runtime.endpoint)
    runtime_env = await build_runtime_env(runtime, session, agent)
    env = {k: str(runtime_env[k]) for k in _RUNTIME_ENV_KEYS
           if runtime_env.get(k) is not None and k != "OMP_THINKING_BUDGET"}
    budget = runtime_env.get("OMP_THINKING_BUDGET")
    env.update(thinking_environment(sealed_thinking(agent), str(budget) if budget not in (None, "") else None))
    model_id = runtime.model_identifier.strip()
    env["OPENAI_MODEL"] = model_id  # the one the binding enforces, whatever the env says
    env.update({
        "OMP_MODEL_INPUT": "text",  # the guard's body rule refuses images (openai.text_only)
        "OMP_PROFILE": "mc-agent",
        "AGENT_NAME": agent.slug,
        "MC_MCP_TOOL_CATALOG": SEALED_OMP_CATALOG,
        **journal_environment(),
    })
    return sw.SealedWorkload(
        slug=agent.slug,
        image=sealed_omp_image(),
        user=SEALED_OMP_USER,
        model_target=origin,
        model_id=model_id,
        model_needs_key=False,
        volumes=SEALED_OMP_VOLUMES,
        environment=env,
    )


async def provisioned_places(session: AsyncSession) -> list[Agent]:
    rows = await session.exec(
        select(Agent).where(Agent.sealed == True, Agent.provision_status == "provisioned")  # noqa: E712
        .order_by(Agent.slug)
    )
    return list(rows.all())


async def collect_workloads(session: AsyncSession, *, include: Agent | None = None,
                            exclude: uuid.UUID | None = None) -> list[sw.SealedWorkload]:
    """Every provisioned sealed place's declaration (the authoritative list
    the fleet file is rendered with), plus ``include``, minus ``exclude``.
    A place whose row no longer holds is left out (logged): it is not
    rendered, so it cannot start."""
    agents = {a.id: a for a in await provisioned_places(session)}
    seen = {a.slug for a in agents.values()}
    for slug in [s for s in LEFT_OUT if s not in seen]:
        LEFT_OUT.pop(slug, None)
    if include is not None:
        agents[include.id] = include
    if exclude is not None:
        agents.pop(exclude, None)
    out: list[sw.SealedWorkload] = []
    for a in sorted(agents.values(), key=lambda x: x.slug):
        try:
            out.append(await workload_for(session, a))
            LEFT_OUT.pop(a.slug, None)
        except SealedPlaceError as exc:
            if include is not None and a.id == include.id:
                raise
            # Loud: a provisioned place that is not rendered cannot start
            # (and a running one loses its binding at the guard's next
            # start). The health cycle reports it every round (``left_out``).
            LEFT_OUT[a.slug] = list(exc.problems)
            logger.error("SEALED PLACE LEFT OUT of the render: %s — %s", a.slug, "; ".join(exc.problems))
    return out


# ── the guard-side token ─────────────────────────────────────────────────────


def _resolve(path: Path) -> Path:
    """``docker/.env.agents`` may be a symlink into the secrets folder:
    replace the file it points to, keep the link."""
    return path.resolve() if path.is_symlink() else path


def set_env_line(path: Path, name: str, value: str | None) -> bool:
    """Set (or with ``value=None`` remove) ``NAME=value`` in an env file,
    atomically, mode 0600. Returns whether the file changed."""
    if not re.fullmatch(r"[A-Z][A-Z0-9_]*", name) or (value is not None and ("\n" in value or not value)):
        raise ValueError("invalid env line")
    target = _resolve(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    # One writer at a time (two provisions, start-all.sh's regeneration):
    # read-modify-replace under an exclusive lock next to the file.
    lock_fd = os.open(str(target.parent / f".{target.name}.lock"), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
        kept = [ln for ln in lines if (m := _ENV_LINE_RE.match(ln)) is None or m.group(1) != name]
        if value is not None:
            kept.append(f"{name}={value}")
        if kept == lines:
            return False
        fd, tmp = tempfile.mkstemp(prefix=".env.agents.", dir=str(target.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write("\n".join(kept) + ("\n" if kept else ""))
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        return True
    finally:
        fcntl.flock(lock_fd, fcntl.LOCK_UN)
        os.close(lock_fd)


def env_line_value(path: Path, name: str) -> str | None:
    """The value of ``NAME=…`` in an env file, or ``None``."""
    target = _resolve(path)
    try:
        lines = target.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return None
    for ln in lines:
        m = _ENV_LINE_RE.match(ln)
        if m and m.group(1) == name:
            return ln[len(name) + 1:]
    return None


async def _store_token(session: AsyncSession, agent: Agent, raw_token: str) -> None:
    from app.services.secrets_helper import upsert_secret_by_key

    await upsert_secret_by_key(
        session, token_key(agent.slug), raw_token, provider=TOKEN_PROVIDER,
        label=f"Sealed place token: {agent.name}",
        description="MC token of a sealed place; held by the egress guard only (ADR-110 PR 5)",
    )


async def _drop_token(session: AsyncSession, agent: Agent) -> None:
    from app.models.secret import Secret

    rows = await session.exec(select(Secret).where(Secret.key == token_key(agent.slug)))
    for row in rows.all():
        await session.delete(row)


# ── docker ───────────────────────────────────────────────────────────────────


@dataclass
class DockerResult:
    returncode: int
    stdout: str = ""
    stderr: str = ""


def _docker(args: list[str]) -> DockerResult:
    import subprocess

    from app.services import docker_gateway

    env = dict(os.environ)
    if os.environ.get("HOME_HOST"):
        env["HOME"] = os.environ["HOME_HOST"]  # compose files use ${HOME} (host path)
    try:
        proc = docker_gateway.run(args, capture_output=True, text=True, timeout=180, env=env)
    except (OSError, subprocess.TimeoutExpired, docker_gateway.DockerDeferred) as exc:
        return DockerResult(125, "", type(exc).__name__)
    return DockerResult(proc.returncode, proc.stdout or "", proc.stderr or "")


def compose_args(*sub: str) -> list[str]:
    """``docker compose`` over both fleet files with both env files — the
    guard interpolates ``MC_TOKEN_<SLUG>`` from ``docker/.env.agents``."""
    from app.services.docker_agent_sync import COMPOSE_PROJECT_NAME

    repo = _settings_repo()
    project = os.environ.get("MC_COMPOSE_PROJECT", "").strip() or COMPOSE_PROJECT_NAME
    args = ["compose", "-p", project]
    for env_file in (repo / ".env", repo / "docker" / ".env.agents"):
        if env_file.exists():
            args += ["--env-file", str(env_file)]
    args += ["-f", str(repo / "docker-compose.yml"), "-f", str(repo / "docker" / "docker-compose.agents.yml")]
    return args + list(sub)


# ── life cycle ───────────────────────────────────────────────────────────────

#: A container counts as gone only when the daemon says so — a deferred,
#: timed-out or unreachable docker call proves nothing.
#: Every inspect here is typed (``container inspect``): an untyped ``inspect``
#: of a missing name walks every object type and ends on the swarm endpoints,
#: which the socket proxy refuses (SWARM=0, 403 "Request forbidden by
#: administrative rules") — the "No such" answer never arrives, and a place
#: that does not exist could never be provisioned in a proxied stack.
_NO_SUCH = ("No such object", "No such container")
NOT_REMOVED = ("the sealed place's container was not removed (docker busy, unreachable or in an "
               "update drain); nothing else was changed — run remove again")
RUNNING_PROBLEM = "stop the sealed place before provisioning it again"
UNKNOWN_PROBLEM = "docker could not say whether the sealed place runs; nothing was changed"
GUARD_EXEC_TRIES = 5


def _run(run: Runner | None) -> Runner:
    # Looked up at call time, so tests (and the routes under test) can swap
    # the module's docker runner.
    return run or _docker


def bindings_file_path() -> Path:
    """The bindings file next to the fleet file MC renders."""
    from app.services import compose_renderer

    return Path(compose_renderer.DEFAULT_COMPOSE_PATH).parent / sw.BINDINGS_DIRNAME / sw.BINDINGS_FILENAME


def is_gone(name: str, *, run: Runner | None = None) -> bool:
    proc = _run(run)(["container", "inspect", "-f", "{{.Id}}", name])
    if proc.returncode == 0:
        return False
    return any(marker in (proc.stderr or "") for marker in _NO_SUCH)


def take_down(name: str, *, run: Runner | None = None) -> bool:
    """Stop, remove, then confirm with the daemon that ``name`` is gone.
    The stop comes first: it is allowed in an update drain (``rm`` is not),
    so a place that cannot be removed now at least no longer runs."""
    run = _run(run)
    if is_gone(name, run=run):
        return True
    run(["stop", "-t", "20", name])
    run(["rm", "-f", "-v", name])
    return is_gone(name, run=run)


def running_state(slug: str, *, run: Runner | None = None) -> bool | None:
    """``True`` running, ``False`` not running or absent, ``None`` unknown."""
    run = _run(run)
    proc = run(["container", "inspect", "-f", "{{json .State}}", sw.sealed_service_name(slug)])
    if proc.returncode != 0:
        return False if any(m in (proc.stderr or "") for m in _NO_SUCH) else None
    try:
        state = json.loads(proc.stdout)
    except ValueError:
        return None
    if not isinstance(state, dict):
        return None
    return bool(state.get("Running")) or bool(state.get("Restarting"))


async def provision(session: AsyncSession, agent: Agent, *, compose_path: Path | None = None,
                    env_agents_path: Path | None = None, run: Runner | None = None) -> dict[str, Any]:
    """Render ``agent``'s sealed place (no container is started).

    Order: check the row, refuse while the place runs (or while docker
    cannot say), render without writing, then rotate the token and write.
    A failed write takes the rotation back (env line, vault secret, token
    hash) — the place keeps the token it had."""
    from app.auth import generate_agent_token
    from app.services import compose_renderer
    from app.services.secrets_helper import get_secret_plaintext_by_key

    workloads = await collect_workloads(session, include=agent)  # raises SealedPlaceError
    running = await asyncio.to_thread(running_state, agent.slug, run=run)
    if running is None:
        raise SealedPlaceError([UNKNOWN_PROBLEM])
    if running:
        raise SealedPlaceError([RUNNING_PROBLEM])
    path = compose_path or compose_renderer.DEFAULT_COMPOSE_PATH
    # Render first, write nothing: a render that fails rotates nothing.
    await compose_renderer.render_compose_agents(session, compose_path=path, sealed_workloads=workloads)
    sw.render_bindings(workloads)

    env_path = env_agents_path or default_env_agents_path()
    env_name = sw.mc_token_env(agent.slug)
    old_line = env_line_value(env_path, env_name)
    old_secret = await get_secret_plaintext_by_key(session, token_key(agent.slug))
    old_hash = agent.agent_token_hash
    ident = (agent.id, agent.slug, agent.name)
    raw_token, token_hash = generate_agent_token()
    try:
        agent.agent_token_hash = token_hash
        agent.tools_md = None  # a sealed row keeps no token text (TOOLS.md is a fleet file)
        agent.provision_status = "provisioning"
        session.add(agent)
        await session.commit()
        await _store_token(session, agent, raw_token)  # commits
        set_env_line(env_path, env_name, raw_token)
        written = await write_compose_agents(session, compose_path, sealed_workloads=workloads)
    except BaseException:
        await _undo_rotation(session, ident, env_path, env_name, old_line, old_secret, old_hash)
        raise
    agent.provision_status = "provisioned"
    agent.provisioned_at = datetime.now(timezone.utc)
    session.add(agent)
    await session.commit()
    return {
        "slug": agent.slug,
        "service": sw.sealed_service_name(agent.slug),
        "guard": sw.GUARD_SERVICE,
        "token_env": env_name,
        "compose": written.get("path"),
        "places": [w.slug for w in workloads],
    }


async def _undo_rotation(session: AsyncSession, ident: tuple[uuid.UUID, str, str], env_path: Path,
                         env_name: str, old_line: str | None, old_secret: str | None,
                         old_hash: str | None) -> None:
    agent_id, slug, name = ident
    try:
        set_env_line(env_path, env_name, old_line)
    except Exception:  # noqa: BLE001 — the rest of the undo still runs
        logger.exception("sealed place %s: env line not restored", slug)
    try:
        await session.rollback()
        agent = await session.get(Agent, agent_id)
        if old_secret is not None:
            await _store_token(session, agent, old_secret)
        else:
            await _drop_token(session, agent)
            await session.commit()
        agent.agent_token_hash = old_hash
        agent.provision_status = "error"
        session.add(agent)
        await session.commit()
    except Exception:  # noqa: BLE001
        logger.exception("sealed place %s (%s): token rotation not taken back", slug, name)


def check_config(slug: str, *, run: Runner | None = None) -> list[str]:
    """``docker compose config`` (merged, interpolated) through the ADR-114
    checks, before anything starts. Empty = sealed as rendered."""
    proc = _run(run)(compose_args("config", "--format", "json"))
    if proc.returncode != 0:
        return ["compose_config_failed"]
    try:
        doc = json.loads(proc.stdout)
    except ValueError:
        return ["compose_config_unreadable"]
    if not isinstance(doc, dict):
        return ["compose_config_unreadable"]
    violations = sw.check_compose_config(doc)
    name = sw.sealed_service_name(slug)
    if name not in (doc.get("services") or {}):
        violations.append(f"{name}: service_missing")
    return violations


def guard_sees_bindings(*, run: Runner | None = None, bindings_path: Path | None = None,
                        sleep: Callable[[float], None] = time.sleep) -> bool:
    """The guard reads the very bindings file MC wrote — not a file of
    another checkout. The guard mounts ``./docker/egress`` of the compose
    project, or ``<MC_REPO_HOST_PATH>/docker/egress`` when that is set
    (``sealed_workloads.bindings_host_dir``): it must name the host folder
    behind ``MC_REPO_PATH/docker``."""
    run = _run(run)
    try:
        mine = (bindings_path or bindings_file_path()).read_text(encoding="utf-8")
    except OSError:
        return False
    for attempt in range(GUARD_EXEC_TRIES):
        proc = run(["exec", sw.GUARD_CONTAINER, "cat", sw.GUARD_BINDINGS_FILE])
        if proc.returncode == 0:
            return proc.stdout == mine
        if attempt + 1 < GUARD_EXEC_TRIES:
            sleep(1.0)  # the guard may still be (re)starting
    return False


def start(agent: Agent, *, run: Runner | None = None, bindings_path: Path | None = None,
          sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
    """Check the merged compose config, compose up of the guard and the
    place, check the guard reads MC's bindings file, then the outside
    check. Any failure after ``up`` stops the place again."""
    run = _run(run)
    name = sw.sealed_service_name(agent.slug)
    violations = check_config(agent.slug, run=run)
    if violations:
        return {"ok": False, "step": "compose_config", "violations": violations}
    # ``up`` recreates the guard whenever its service changed — and every
    # binding change changes it (``MC_EGRESS_BINDINGS_SHA256``).
    up = run(compose_args("up", "-d", "--no-deps", sw.GUARD_SERVICE, name))
    if up.returncode != 0:
        return {"ok": False, "step": "compose_up", "violations": []}
    if not guard_sees_bindings(run=run, bindings_path=bindings_path, sleep=sleep):
        run(["stop", "-t", "5", name])
        return {"ok": False, "step": "guard_bindings", "violations": ["guard_bindings_differ"]}
    violations = sw.enforce_sealed_container(agent.slug, run=run)
    return {"ok": not violations, "step": "outside_check", "violations": violations}


def stop(agent: Agent, *, run: Runner | None = None) -> dict[str, Any]:
    proc = _run(run)(["stop", "-t", "20", sw.sealed_service_name(agent.slug)])
    return {"ok": proc.returncode == 0}


async def remove(session: AsyncSession, agent: Agent, *, compose_path: Path | None = None,
                 env_agents_path: Path | None = None, run: Runner | None = None,
                 drop_volumes: bool = True) -> dict[str, Any]:
    """The way back: no container, no service, no token, no volume; the
    guard goes with the last place, otherwise it is recreated without the
    binding. Idempotent.

    Nothing is touched before the daemon confirms the container is gone
    (``SealedPlaceError`` otherwise, the place stopped if it could be). The
    steps after that report each result; ``ok`` is ``False`` when one did
    not hold (the health cycle recreates a guard with old bindings)."""
    run = _run(run)
    name = sw.sealed_service_name(agent.slug)
    if not await asyncio.to_thread(take_down, name, run=run):
        raise SealedPlaceError([NOT_REMOVED])
    steps: dict[str, Any] = {"container_removed": True}
    remaining = await collect_workloads(session, exclude=agent.id)
    await write_compose_agents(session, compose_path, sealed_workloads=remaining)
    steps["rendered_without"] = True
    if not remaining:
        steps["guard_removed"] = await asyncio.to_thread(take_down, sw.GUARD_CONTAINER, run=run)
    else:
        # The guard reads its bindings only at start: recreate it so it
        # forgets the removed workload (and its token variable).
        steps["guard_recreated"] = run(compose_args(
            "up", "-d", "--no-deps", "--force-recreate", sw.GUARD_SERVICE)).returncode == 0
    steps["token_line_removed"] = True
    set_env_line(env_agents_path or default_env_agents_path(), sw.mc_token_env(agent.slug), None)
    await _drop_token(session, agent)
    if drop_volumes:
        vols = [sw.egress_volume(agent.slug)] + [sw.session_volume(agent.slug, n) for n, _ in SEALED_OMP_VOLUMES]
        steps["volumes_removed"] = run(["volume", "rm", "-f", *vols]).returncode == 0
    # MC's copy of the place's chat sessions (ADR-110 7a): the chat record
    # keeps what it imported, the copy goes with the place.
    from app.services import sealed_chat_mirror

    steps["chat_copy_removed"] = await asyncio.to_thread(sealed_chat_mirror.drop, agent.slug)
    agent.agent_token_hash = None  # the place's token is dead with it
    agent.provision_status = "local"
    agent.provisioned_at = None
    session.add(agent)
    await session.commit()
    steps["ok"] = all(v for v in steps.values() if isinstance(v, bool))
    return steps


# ── the health cycle (outside check + exit code → error card) ────────────────


def container_state(slug: str, *, run: Runner | None = None) -> dict[str, Any] | None:
    proc = _run(run)(["container", "inspect", "-f", "{{json .State}}", sw.sealed_service_name(slug)])
    if proc.returncode != 0:
        return None
    try:
        state = json.loads(proc.stdout)
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def seal_case(exit_code: Any) -> str | None:
    return SEAL_EXIT_CASES.get(exit_code) if isinstance(exit_code, int) else None


def seal_error_event(case: str, key: str) -> dict[str, Any]:
    """The one error event of a failed seal (ADR-110 §3) — the shape of the
    chat daemon's ``chat_error`` line, fixed words only."""
    return {
        "kind": "message",
        "uuid": key,
        "ts": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "role": "teammate",
        "teammate": "chat_error",
        "source": {"kind": "error", "title": "chat_error"},
        "error": {"code": SEAL_ERROR_CODE, "detail": case},
        "text": f"{SEAL_ERROR_CODE}: {case}",
        "model": None,
        "sidechain": False,
    }


async def report_seal_failure(session: AsyncSession, agent: Agent, case: str, marker: str) -> bool:
    """Write the error event into the place's main chat once per failure
    (``marker`` = the container's FinishedAt). Returns whether it was new."""
    from app.models.chat_record import ChatSession
    from app.services import chat_record

    chat = await chat_record.ensure_agent_chat(session, agent)
    row = (await session.exec(
        select(ChatSession).where(ChatSession.chat_id == chat.id)
        .order_by(ChatSession.created_at.desc()).limit(1)
    )).first()
    if row is None:
        row = await chat_record.ensure_session(
            session, chat, native_session_id=f"seal-{agent.slug}", harness=agent.harness,
            runtime_id=agent.runtime_id, model=None, place="container", transcript_path=None,
        )
    key = f"{chat_record.MC_KEY_SEAL}{agent.slug}:{marker}"
    written = await chat_record.upsert_events(session, chat.id, row.id, [(key, seal_error_event(case, key))])
    await session.commit()
    return written > 0


ORPHAN_CASE = "orphan"


def sealed_container_slugs(*, run: Runner | None = None) -> set[str]:
    """Slugs of every ``mc-sealed-*`` container the daemon knows, any state."""
    proc = _run(run)(["ps", "-a", "--filter", f"name={sw.SEALED_PREFIX}", "--format", "{{.Names}}"])
    if proc.returncode != 0:
        return set()
    return {n[len(sw.SEALED_PREFIX):] for n in proc.stdout.split()
            if n.startswith(sw.SEALED_PREFIX) and len(n) > len(sw.SEALED_PREFIX)}


def keep_guard_current(*, run: Runner | None = None, bindings_path: Path | None = None) -> str:
    """Recreate a running guard whose bindings hash is not the file's (a
    remove whose recreate was deferred, a hand edit); take a guard down
    when no bindings file is left."""
    run = _run(run)
    proc = run(["container", "inspect", "-f", "{{json .Config.Env}}", sw.GUARD_CONTAINER])
    if proc.returncode != 0:
        return "absent"
    try:
        env = dict(e.split("=", 1) for e in json.loads(proc.stdout) if "=" in e)
    except (ValueError, TypeError):
        env = {}
    path = bindings_path or bindings_file_path()
    try:
        want = hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "removed" if take_down(sw.GUARD_CONTAINER, run=run) else "remove_failed"
    if env.get("MC_EGRESS_BINDINGS_SHA256") == want:
        return "current"
    ok = run(compose_args("up", "-d", "--no-deps", "--force-recreate", sw.GUARD_SERVICE)).returncode == 0
    logger.warning("egress guard held other bindings than the file: recreate %s", "done" if ok else "failed")
    return "recreated" if ok else "recreate_failed"


async def watch_once(session: AsyncSession, *, run: Runner | None = None) -> list[dict[str, Any]]:
    """One health cycle over every sealed row and every ``mc-sealed-*``
    container, whatever the row's status:

    - a running place gets the outside check; a running container whose row
      is not a provisioned, unarchived sealed place (or that has no row) is
      stopped — nothing but a provisioned place may run sealed;
    - a seal-check exit code becomes one error event (rows) and a stop;
    - a provisioned row the render left out is reported (``left_out``);
    - the guard is recreated when it holds other bindings than the file.
    """
    run = _run(run)
    rows = {a.slug: a for a in (await session.exec(
        select(Agent).where(Agent.sealed == True).order_by(Agent.slug)  # noqa: E712
    )).all() if a.slug}
    slugs = set(rows) | await asyncio.to_thread(sealed_container_slugs, run=run)
    results: list[dict[str, Any]] = []
    if not slugs:
        return results
    for slug in sorted(slugs):
        agent = rows.get(slug)
        expected = (agent is not None and agent.provision_status == "provisioned"
                    and agent.archived_at is None)
        if expected:
            problems = await place_problems(session, agent)
            if problems:
                LEFT_OUT[slug] = problems
                logger.error("SEALED PLACE LEFT OUT of the render: %s — %s", slug, "; ".join(problems))
                results.append({"slug": slug, "state": "left_out", "problems": problems})
        state = container_state(slug, run=run)
        if state is None:
            if expected:
                results.append({"slug": slug, "state": "absent"})
            continue
        name = sw.sealed_service_name(slug)
        if bool(state.get("Running")) and not state.get("Restarting"):
            violations = sw.enforce_sealed_container(slug, run=run)
            if violations:
                if agent is not None:
                    await report_seal_failure(session, agent, OUTSIDE_CASE, f"outside-{state.get('StartedAt', '')}")
                results.append({"slug": slug, "state": "stopped", "case": OUTSIDE_CASE})
            elif not expected:
                run(["stop", "-t", "5", name])
                logger.warning("sealed container %s runs without a provisioned row: stopped", name)
                results.append({"slug": slug, "state": "stopped", "case": ORPHAN_CASE})
            else:
                results.append({"slug": slug, "state": "running"})
            continue
        case = seal_case(state.get("ExitCode"))
        if case is None:
            if expected:
                results.append({"slug": slug, "state": "exited", "exit": state.get("ExitCode")})
            continue
        # A failed seal does not loop: stop the restart policy's next round.
        run(["stop", "-t", "5", name])
        if agent is not None:
            await report_seal_failure(session, agent, case, str(state.get("FinishedAt", "")))
        else:
            logger.warning("sealed container %s without a row failed its seal (%s): stopped", name, case)
        results.append({"slug": slug, "state": "seal_failed", "case": case})
    guard = await asyncio.to_thread(keep_guard_current, run=run)
    if guard not in ("current", "absent"):
        results.append({"slug": sw.GUARD_SERVICE, "state": guard})
    return results


# ── what the chat shows: the seal, and the way out (ADR-110 7a) ───────────────

#: Each catalog tool as one thing the place may read, in the operator's words
#: (the UI has EN/DE for each key). A new catalog tool without a line here
#: turns ``test_sealed_chat_ui_backend`` red: the sheet never shows a raw name.
CAPABILITY_OF_TOOL: dict[str, str] = {
    "mc_tasks": "tasks",
    "mc_checklist": "tasks",
    "mc_projects": "projects",
    "mc_get_project": "projects",
    "mc_get_deliverables": "deliverables",
    "mc_agents": "agents",
    "mc_box_status": "boxes",
    "ext_status": "extensions",
}
CAPABILITY_ORDER = ("tasks", "projects", "deliverables", "agents", "boxes", "extensions")


def capabilities(agent: Agent, catalog_tools: Sequence[str] | None = None) -> dict[str, list[str]]:
    """``{"read": [...], "may": [...]}``: what the place may read (from its
    tool catalog — the list its gate and ``mc-mcp`` enforce) and what else it
    may do (``own_chats`` with ``chat:session``). Keys, never words."""
    from app.egress_proxy.tool_catalog import load_tool_catalog
    from app.scopes import get_agent_effective_scopes

    tools = catalog_tools if catalog_tools is not None else load_tool_catalog(sw.PROFILE_ID).tool_names()
    read = {CAPABILITY_OF_TOOL[t] for t in tools if t in CAPABILITY_OF_TOOL}
    scopes = set(get_agent_effective_scopes(agent))
    may = ["own_chats"] if "chat:session" in scopes else []
    return {"read": [k for k in CAPABILITY_ORDER if k in read], "may": may}


async def seal_info(session: AsyncSession, agent: Agent, *, run: Runner | None = None) -> dict[str, Any]:
    """What the chat's options sheet shows for a sealed place: the seal, what
    it may read, its one model, its thinking setting and whether it runs
    sealed right now (``running`` / ``stopped`` / ``absent``, with the seal
    case of a failed start)."""
    from app.models.runtime import Runtime

    runtime = await session.get(Runtime, agent.runtime_id) if agent.runtime_id else None
    state = await asyncio.to_thread(container_state, agent.slug, run=run) if agent.slug else None
    if state is None:
        place, case = "absent", None
    elif state.get("Running") and not state.get("Restarting"):
        place, case = "running", None
    else:
        place, case = "stopped", seal_case(state.get("ExitCode"))
    return {
        "sealed": True,
        **capabilities(agent),
        "model": getattr(runtime, "model_identifier", None) or agent.model,
        "thinking": sealed_thinking(agent),
        "state": place,
        "case": case,
        "provisioned": agent.provision_status == "provisioned",
    }


async def unseal(session: AsyncSession, agent: Agent, *, run: Runner | None = None,
                 compose_path: Path | None = None, env_agents_path: Path | None = None) -> dict[str, Any]:
    """Takes the seal off a place (admin, confirmed — ADR-110 §4, §12).

    First the sealed place goes exactly as ``remove`` takes it: container,
    service, guard binding, token line and secret, volumes, MC's chat copy;
    the row is back to ``local`` without a token. Only then the flag goes:
    from here the row is an ordinary place that the admin can provision
    like any agent (network, tools, a fleet token). The chat record keeps
    every row as it was stored — neutralised while the place was sealed.
    A place is never sealed again (``agents.sealed`` is set at creation
    only). Raises ``SealedPlaceError`` when the container could not be
    removed: then nothing changed."""
    if not agent.sealed:
        raise SealedPlaceError(["this place is not sealed"])
    steps = await remove(session, agent, run=run, compose_path=compose_path, env_agents_path=env_agents_path)
    agent.sealed = False
    session.add(agent)
    await session.commit()
    return {**steps, "sealed": False}


WATCH_INTERVAL_S = 60


async def watch_loop(interval: float = WATCH_INTERVAL_S) -> None:  # pragma: no cover - lifespan
    """Lifespan task: ``watch_once`` every ``interval`` seconds (one query
    and one ``docker ps`` while no sealed place exists)."""
    from app.database import engine

    while True:
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                await watch_once(session)
        except asyncio.CancelledError:
            raise
        except Exception:  # never take the backend down
            logger.exception("sealed place watch failed")
        await asyncio.sleep(interval)


# ── command line (runbook) ───────────────────────────────────────────────────

OPS = ("check", "provision", "start", "stop", "remove", "watch", "guard", "thinking")


async def set_thinking(session: AsyncSession, agent: Agent, value: str) -> dict[str, Any]:
    """Store a place's thinking setting. Takes effect with the next
    ``provision`` (the environment is rendered there; a changed service is
    recreated)."""
    setting = parse_thinking(value)
    config = dict(agent.dispatch_config or {})
    config[SEALED_THINKING_KEY] = setting
    agent.dispatch_config = config  # a new dict: the JSON column sees the change
    session.add(agent)
    await session.commit()
    return {"ok": True, "thinking": setting, "next": "provision"}


async def run_op(session: AsyncSession, op: str, agent: Agent | None,
                 value: str | None = None) -> dict[str, Any]:
    """One operator command; ``ok`` is ``False`` whenever a step did not hold."""
    try:
        if op == "watch":
            return {"ok": True, "places": await watch_once(session)}
        if op == "guard":
            seen = await asyncio.to_thread(guard_sees_bindings)
            return {"ok": seen, "guard_reads_mc_bindings": seen}
        if agent is None or not agent.sealed:
            return {"ok": False, "error": "no sealed place with this slug"}
        if op == "check":
            problems = await place_problems(session, agent)
            return {"ok": not problems, "problems": problems}
        if op == "provision":
            return {"ok": True, **await provision(session, agent)}
        if op == "start":
            problems = await place_problems(session, agent)
            if problems:
                return {"ok": False, "problems": problems}
            return await asyncio.to_thread(start, agent)
        if op == "stop":
            return await asyncio.to_thread(stop, agent)
        if op == "remove":
            return await remove(session, agent)
        if op == "thinking":
            if value is None:
                return {"ok": True, "thinking": sealed_thinking(agent)}
            return await set_thinking(session, agent, value)
    except SealedPlaceError as exc:
        return {"ok": False, "problems": exc.problems}
    return {"ok": False, "error": "unknown command"}


async def _cli(argv: Sequence[str]) -> int:  # pragma: no cover - operator tool
    from app.database import engine

    usable = bool(argv) and argv[0] in OPS and (
        argv[0] in ("watch", "guard") or len(argv) == 2 or (argv[0] == "thinking" and len(argv) == 3))
    if not usable:
        print("usage: python -m app.services.sealed_places "
              "{check|provision|start|stop|remove} <slug> | thinking <slug> [off|runtime|<tokens>] "
              "| watch | guard")
        return 2
    async with AsyncSession(engine, expire_on_commit=False) as session:
        agent = None
        if len(argv) >= 2:
            agent = (await session.exec(select(Agent).where(Agent.slug == argv[1]))).first()
        out = await run_op(session, argv[0], agent, argv[2] if len(argv) == 3 else None)
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    import sys

    raise SystemExit(asyncio.run(_cli(sys.argv[1:])))
