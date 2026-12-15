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
import json
import logging
import os
import re
import tempfile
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
_ENV_LINE_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=")

Runner = Callable[[list[str]], Any]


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
    if parts.scheme != "http" or not parts.netloc or parts.query or parts.fragment:
        raise SealedPlaceError(["the runtime endpoint must be a plain http origin"])
    if parts.path.rstrip("/") not in ("", "/v1"):
        raise SealedPlaceError(["the runtime endpoint path must be empty or /v1"])
    origin = f"http://{parts.netloc}"
    try:
        sw.validate_model_target(origin)
    except sw.SealedRenderError as exc:
        raise SealedPlaceError([f"the model runtime is not on the LAN or tailnet ({exc.code})"]) from None
    return origin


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


async def workload_for(session: AsyncSession, agent: Agent) -> sw.SealedWorkload:
    """The ADR-114 declaration of ``agent``'s sealed place."""
    problems = await place_problems(session, agent)
    if problems:
        raise SealedPlaceError(problems)
    from app.routers.internal import build_runtime_env

    runtime = await _runtime(session, agent)
    origin = model_origin(runtime.endpoint)
    runtime_env = await build_runtime_env(runtime, session, agent)
    env = {k: str(runtime_env[k]) for k in _RUNTIME_ENV_KEYS if runtime_env.get(k) is not None}
    model_id = runtime.model_identifier.strip()
    env["OPENAI_MODEL"] = model_id  # the one the binding enforces, whatever the env says
    env.update({
        "OMP_MODEL_INPUT": "text",  # the guard's body rule refuses images (openai.text_only)
        "OMP_PROFILE": "mc-agent",
        "AGENT_NAME": agent.slug,
        "MC_MCP_TOOL_CATALOG": SEALED_OMP_CATALOG,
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
    if include is not None:
        agents[include.id] = include
    if exclude is not None:
        agents.pop(exclude, None)
    out: list[sw.SealedWorkload] = []
    for a in sorted(agents.values(), key=lambda x: x.slug):
        try:
            out.append(await workload_for(session, a))
        except SealedPlaceError as exc:
            if include is not None and a.id == include.id:
                raise
            logger.error("sealed place %s left out of the render: %s", a.slug, exc)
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
    lines = target.read_text(encoding="utf-8").splitlines() if target.exists() else []
    kept = [ln for ln in lines if (m := _ENV_LINE_RE.match(ln)) is None or m.group(1) != name]
    if value is not None:
        kept.append(f"{name}={value}")
    if kept == lines:
        return False
    target.parent.mkdir(parents=True, exist_ok=True)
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


async def provision(session: AsyncSession, agent: Agent, *, compose_path: Path | None = None,
                    env_agents_path: Path | None = None) -> dict[str, Any]:
    """Render ``agent``'s sealed place (no container is started)."""
    from app.auth import generate_agent_token
    from app.services.compose_renderer import write_compose_agents

    workloads = await collect_workloads(session, include=agent)  # raises SealedPlaceError
    raw_token, token_hash = generate_agent_token()
    agent.agent_token_hash = token_hash
    agent.tools_md = None  # a sealed row keeps no token text (TOOLS.md is a fleet file)
    agent.provision_status = "provisioning"
    session.add(agent)
    await session.commit()
    await _store_token(session, agent, raw_token)  # commits
    env_path = env_agents_path or default_env_agents_path()
    set_env_line(env_path, sw.mc_token_env(agent.slug), raw_token)
    try:
        written = await write_compose_agents(session, compose_path, sealed_workloads=workloads)
    except Exception:
        agent.provision_status = "error"
        session.add(agent)
        await session.commit()
        raise
    agent.provision_status = "provisioned"
    agent.provisioned_at = datetime.now(timezone.utc)
    session.add(agent)
    await session.commit()
    return {
        "slug": agent.slug,
        "service": sw.sealed_service_name(agent.slug),
        "guard": sw.GUARD_SERVICE,
        "token_env": sw.mc_token_env(agent.slug),
        "compose": written.get("path"),
        "places": [w.slug for w in workloads],
    }


def start(agent: Agent, *, run: Runner = _docker) -> dict[str, Any]:
    """Compose up of the guard and the place, then the outside check."""
    name = sw.sealed_service_name(agent.slug)
    up = run(compose_args("up", "-d", "--no-deps", sw.GUARD_SERVICE, name))
    if up.returncode != 0:
        return {"ok": False, "step": "compose_up", "violations": []}
    violations = sw.enforce_sealed_container(agent.slug, run=run)
    return {"ok": not violations, "step": "outside_check", "violations": violations}


def stop(agent: Agent, *, run: Runner = _docker) -> dict[str, Any]:
    proc = run(["stop", "-t", "20", sw.sealed_service_name(agent.slug)])
    return {"ok": proc.returncode == 0}


async def remove(session: AsyncSession, agent: Agent, *, compose_path: Path | None = None,
                 env_agents_path: Path | None = None, run: Runner = _docker,
                 drop_volumes: bool = True) -> dict[str, Any]:
    """The way back: no container, no service, no token, no volume; the
    guard goes with the last place. Idempotent."""
    from app.services.compose_renderer import write_compose_agents

    name = sw.sealed_service_name(agent.slug)
    steps: dict[str, Any] = {}
    steps["container_removed"] = run(["rm", "-f", "-v", name]).returncode == 0
    remaining = await collect_workloads(session, exclude=agent.id)
    await write_compose_agents(session, compose_path, sealed_workloads=remaining)
    steps["rendered_without"] = True
    if not remaining:
        steps["guard_removed"] = run(["rm", "-f", sw.GUARD_CONTAINER]).returncode == 0
    elif steps["container_removed"]:
        # The guard reloads its bindings only on start: recreate it so it
        # forgets the removed workload.
        steps["guard_recreated"] = run(compose_args(
            "up", "-d", "--no-deps", "--force-recreate", sw.GUARD_SERVICE)).returncode == 0
    steps["token_line_removed"] = set_env_line(
        env_agents_path or default_env_agents_path(), sw.mc_token_env(agent.slug), None)
    await _drop_token(session, agent)
    if drop_volumes:
        vols = [sw.egress_volume(agent.slug)] + [sw.session_volume(agent.slug, n) for n, _ in SEALED_OMP_VOLUMES]
        steps["volumes_removed"] = run(["volume", "rm", "-f", *vols]).returncode == 0
    agent.agent_token_hash = None  # the place's token is dead with it
    agent.provision_status = "local"
    agent.provisioned_at = None
    session.add(agent)
    await session.commit()
    return steps


# ── the health cycle (outside check + exit code → error card) ────────────────


def container_state(slug: str, *, run: Runner = _docker) -> dict[str, Any] | None:
    proc = run(["inspect", "-f", "{{json .State}}", sw.sealed_service_name(slug)])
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


async def watch_once(session: AsyncSession, *, run: Runner = _docker) -> list[dict[str, Any]]:
    """One health cycle over every provisioned sealed place."""
    results = []
    for agent in await provisioned_places(session):
        state = container_state(agent.slug, run=run)
        if state is None:
            results.append({"slug": agent.slug, "state": "absent"})
            continue
        running = bool(state.get("Running")) and not state.get("Restarting")
        if running:
            violations = sw.enforce_sealed_container(agent.slug, run=run)
            if violations:
                marker = f"outside-{state.get('StartedAt', '')}"
                await report_seal_failure(session, agent, OUTSIDE_CASE, marker)
                results.append({"slug": agent.slug, "state": "stopped", "case": OUTSIDE_CASE})
            else:
                results.append({"slug": agent.slug, "state": "running"})
            continue
        case = seal_case(state.get("ExitCode"))
        if case is None:
            results.append({"slug": agent.slug, "state": "exited", "exit": state.get("ExitCode")})
            continue
        # A failed seal does not loop: stop the restart policy's next round.
        run(["stop", "-t", "5", sw.sealed_service_name(agent.slug)])
        await report_seal_failure(session, agent, case, str(state.get("FinishedAt", "")))
        results.append({"slug": agent.slug, "state": "seal_failed", "case": case})
    return results


WATCH_INTERVAL_S = 60


async def watch_loop(interval: float = WATCH_INTERVAL_S) -> None:  # pragma: no cover - lifespan
    """Lifespan task: ``watch_once`` every ``interval`` seconds. Cheap while
    no sealed place is provisioned (one query, no docker call)."""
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


async def _cli(argv: Sequence[str]) -> int:  # pragma: no cover - operator tool
    from app.database import engine

    if len(argv) != 2 or argv[0] not in ("check", "provision", "start", "stop", "remove", "watch"):
        print("usage: python -m app.services.sealed_places {check|provision|start|stop|remove|watch} <slug>")
        return 2
    op, slug = argv
    async with AsyncSession(engine, expire_on_commit=False) as session:
        agent = (await session.exec(select(Agent).where(Agent.slug == slug))).first()
        if agent is None or not agent.sealed:
            print(json.dumps({"ok": False, "error": "no sealed place with this slug"}))
            return 1
        try:
            if op == "check":
                problems = await place_problems(session, agent)
                out: Any = {"ok": not problems, "problems": problems}
            elif op == "provision":
                out = {"ok": True, **await provision(session, agent)}
            elif op == "start":
                out = start(agent)
            elif op == "stop":
                out = stop(agent)
            elif op == "remove":
                out = {"ok": True, **await remove(session, agent)}
            else:
                out = {"ok": True, "places": await watch_once(session)}
        except SealedPlaceError as exc:
            out = {"ok": False, "problems": exc.problems}
    print(json.dumps(out))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":  # pragma: no cover
    import sys

    raise SystemExit(asyncio.run(_cli(sys.argv[1:])))
