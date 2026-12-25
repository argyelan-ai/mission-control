# backend/app/routers/cli_terminal.py
"""CLI Terminal Sessions — REST + WebSocket proxy to the bridge."""
import asyncio
import json
import logging
import os
import re
import subprocess
import time
import uuid
import urllib.request
import urllib.error
from datetime import datetime
from pathlib import Path
from typing import Literal, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, WebSocket, WebSocketDisconnect
from sqlmodel.ext.asyncio.session import AsyncSession

from sqlmodel import select

from pydantic import BaseModel, field_serializer

from app.auth import Role, generate_agent_token, require_role, require_user
from app.config import effective_host_ssh_user, settings
from app.database import get_session, release_session
from app.models.agent import Agent
from app.services import docker_gateway, ssh_host_keys
from app.services.cli_bridge_auth import bridge_headers, bridge_ws_base_url


class CliProvisionPayload(BaseModel):
    # Empty = "resolve it from the agent's runtime binding" (the single source
    # of truth). There is deliberately NO model-name default here: the previous
    # one made every caller ship a stale literal, which then overrode
    # runtime.model_identifier without anyone noticing.
    model: str = ""
    system_prompt: str = ""   # Identity only (name, role, skills) — protocol is auto-appended
    role: str = ""            # Convenience: role for default identity when system_prompt is empty
    skills: list[str] = []    # Convenience: skills for default identity
    extra_plugins: list[str] = []
    # Internal (one-click create): reuse this raw token instead of rotating.
    # The create endpoint returns the token exactly once — rotating it away
    # seconds later in auto-provision would invalidate what the operator saw.
    mc_token: str | None = None


# ── CLI Bridge Protocol — Single Source of Truth ─────────────────────────────
# This protocol is ALWAYS appended to every CLI bridge agent's system prompt.
# Not configurable — applies equally to all CLI bridge agents.
# Customizable: only the identity (name, role, skills) via the system_prompt payload.
#
# mc-first (2026-07): this block predates the `mc` CLI and used to teach raw
# PATCH/POST calls with no X-Dispatch-Attempt-Id header — the backend rejects
# that with 409 by design. Every verb below now goes through `mc`, which
# reads the header automatically from /tmp/mc-context.env. Kept terse:
# weak local models (Qwen on omp) read this literally.
_CLI_BRIDGE_PROTOCOL = """
## Mandatory Behavior (applies to every task) — always via `mc`, never raw PATCH/POST
1. **ACK immediately**: `mc ack` — before doing anything else
2. **Create a checklist**: `mc checklist add "<step>"` right after ACK — one call per step
3. **Regular updates**: `mc comment progress "Update — ... / Evidence — ... / Next — ..."` after every major step
4. **Register artifacts**: every file, URL, or screenshot produced, as a deliverable via `mc deliverable --type ... --title "..." --path ...`
5. **Close atomically**: `mc finish "<reflection>"` (subtasks) or `mc finish --review "<reflection>"` (root tasks) —
   posts the mandatory reflection and sets the status in one call. Bare `mc done`/`mc review` without a
   reflection is rejected with 400.
6. **Blocked**: `mc blocked --blocker-type <type> --question "..."` with exact error details

## No task counts as done without
- `mc finish` called (reflection posted + status set correctly: done for subtasks, review for root tasks)
- All checklist items checked off or explicitly `mc checklist skip <id> --reason "..."`
- Deliverables registered (for every file/URL produced)

## 5-Minute Blocker Rule
After 2-3 attempts (max 5 min) without progress → go blocked IMMEDIATELY. Never give up silently.

## Getting help (Help Request)
If your task needs support outside your competence
(e.g. research, design, other specialties), use the Help Request endpoint.
Your task is paused automatically and you get the result back as a message.

## Asking a clarification question
If the task is unclear: ask the operator a structured question via the Clarification endpoint.
Your task is paused until the operator replies. Better to ask than to guess.

## Structured blockers
`mc blocked --blocker-type <type> --description "..." --question "..."`
blocker_type: missing_info | technical_problem | decision_needed | permission_needed | dependency_blocked | other

## Progress comment format
**Update** — what was concretely done
**Evidence** — file paths, outputs, links
**Next** — next 1-2 steps

## Every task prompt is self-contained
Every task includes concrete `mc` command examples for ACK, checklist, progress, deliverables, and finish.
Follow these instructions exactly."""


def _default_identity(agent_name: str, role: str = "", skills: list | None = None) -> str:
    """Minimal identity for a new CLI bridge agent."""
    role_text = role.strip() or "Developer Agent (Coding, Frontend, Backend, Scripts, Prototypen)"
    if skills:
        skills_text = "\n".join(f"- {s}" for s in skills)
    else:
        skills_text = (
            "- Frontend: React, Next.js, TypeScript, Tailwind\n"
            "- Backend: Python, FastAPI, Node.js\n"
            "- Tools: git, gh CLI, curl, npm, pip"
        )
    return (
        f"Du bist {agent_name}, ein autonomer Agent in Mission Control (MC).\n\n"
        f"## Identitaet\n"
        f"- Name: {agent_name}\n"
        f"- Rolle: {role_text}\n"
        f"- Auth: API-Token in $MC_AGENT_TOKEN (Shell-Umgebungsvariable)\n"
        f"- MC API: $MC_API_URL/api/v1/agent/\n\n"
        f"## Faehigkeiten\n{skills_text}"
    )


def _build_cli_system_prompt(agent_name: str, identity: str) -> str:
    """Combines agent identity with the fixed protocol.

    identity: who the agent is — customizable per agent (name, role, skills)
    protocol: how the agent works — always the same, not configurable
    """
    return identity.strip() + "\n\n" + _CLI_BRIDGE_PROTOCOL.strip()


logger = logging.getLogger("mc.cli_terminal")
router = APIRouter(prefix="/api/v1", tags=["cli-terminal"])


# ── Bridge HTTP Helpers ───────────────────────────────────────────────────────
# Every call carries X-MC-Bridge-Token (app/services/cli_bridge_auth.py).


def _log_bridge_failure(method: str, path: str, exc: Exception) -> None:
    """One log line per failed bridge call; a 401 gets an actionable hint.
    str(exc) of a urllib HTTPError is "HTTP Error 401: ..." — it never
    contains request headers, so the token cannot leak here."""
    if isinstance(exc, urllib.error.HTTPError) and exc.code == 401:
        logger.warning(
            "Bridge %s %s rejected (401): cli-bridge token missing or different "
            "from the helper's token file — see docs/setup/cli-bridge-auth.md",
            method, path,
        )
        return
    logger.warning("Bridge %s %s failed: %s", method, path, exc)


def _bridge_get(path: str):
    """Synchronous GET to the bridge. Returns None on error."""
    url = f"{settings.free_code_bridge_url}{path}"
    req = urllib.request.Request(url, headers=bridge_headers(), method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        _log_bridge_failure("GET", path, e)
        return None


def _bridge_post(path: str, body: dict, timeout: int = 5) -> dict:
    """Synchronous POST to the bridge."""
    url = f"{settings.free_code_bridge_url}{path}"
    payload = json.dumps(body).encode()
    req = urllib.request.Request(url, data=payload,
                                  headers={"Content-Type": "application/json",
                                           **bridge_headers()},
                                  method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        _log_bridge_failure("POST", path, e)
        return {"ok": False, "error": str(e)}


def _bridge_delete(path: str) -> dict:
    """Synchronous DELETE to the bridge."""
    url = f"{settings.free_code_bridge_url}{path}"
    req = urllib.request.Request(url, headers=bridge_headers(), method="DELETE")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:
        _log_bridge_failure("DELETE", path, e)
        return {"ok": False, "error": str(e)}


async def _get_cli_agent(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
) -> Agent:
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    if getattr(agent, "agent_runtime", "openclaw") != "cli-bridge":
        raise HTTPException(400, "Agent ist kein CLI-Bridge-Agent")
    return agent


# ── REST Endpoints ────────────────────────────────────────────────────────────

@router.get("/cli-bridge/health")
async def cli_bridge_health(current_user=Depends(require_user)):
    """Is the cli-bridge host helper (scripts/cli-bridge.py) reachable?

    Powers the UI health pill next to the Provision button — without it a
    dead helper only surfaced as a generic "Provisioning fehlgeschlagen"
    toast. bridge_url tells the operator what exactly to start.
    """
    return {
        "reachable": _bridge_get("/health") is not None,
        "bridge_url": settings.free_code_bridge_url,
    }


@router.get("/agents/{agent_id}/cli-sessions")
async def list_cli_sessions(
    agent: Agent = Depends(_get_cli_agent),
):
    """Fetch all active CLI tmux sessions from the bridge."""
    sessions = _bridge_get("/sessions")
    return sessions or []


@router.post("/agents/{agent_id}/terminal/{task_id}/input", dependencies=[Depends(require_role(Role.ADMIN))])
async def send_terminal_input(
    agent_id: uuid.UUID,
    task_id: str,
    body: dict,
    agent: Agent = Depends(_get_cli_agent),
):
    """Send text into a running CLI session."""
    text = body.get("text", "")
    if not text:
        raise HTTPException(400, "text darf nicht leer sein")
    result = _bridge_post(f"/input/{task_id}", {"text": text})
    return result


@router.delete("/agents/{agent_id}/terminal/{task_id}", dependencies=[Depends(require_role(Role.ADMIN))])
async def kill_terminal_session(
    agent_id: uuid.UUID,
    task_id: str,
    agent: Agent = Depends(_get_cli_agent),
):
    """Terminate a CLI tmux session."""
    result = _bridge_delete(f"/sessions/{task_id}")
    return result


# ── WebSocket Terminal Stream ─────────────────────────────────────────────────

async def _proxy_terminal_websocket(
    websocket: WebSocket,
    agent_id: uuid.UUID,
    session_key: str,
    token: Optional[str],
    session: AsyncSession,
    ticket: Optional[str] = None,
):
    """Shared logic for the terminal WebSocket proxy.

    session_key: either agent_slug (permanent session) or task_id (per-task)
    """
    # Auth: stream ticket (legacy ?token= only with ALLOW_QUERY_TOKEN_AUTH),
    # and the admin role — a terminal is command execution on the box.
    from app.auth import Role, authorize_websocket

    denied = await authorize_websocket(websocket, Role.ADMIN, token=token, ticket=ticket)
    if denied:
        await websocket.close(code=denied)
        return

    # Agent check
    agent = await session.get(Agent, agent_id)
    if not agent or getattr(agent, "agent_runtime", "openclaw") != "cli-bridge":
        await websocket.close(code=4004)
        return

    # DB work done — release before the proxy loop pins the connection for
    # the WebSocket's whole lifetime (FastAPI unwinds Depends(get_session)
    # only after the WS closes; finding 2026-09-16).
    await release_session(session, route=websocket.url.path)

    await websocket.accept()

    # Bridge WebSocket URL (host.docker.internal because backend is in Docker)
    # free_code_bridge_url is http://host.docker.internal:18792 → ws://host.docker.internal:18793
    ws_url = f"{bridge_ws_base_url()}/{session_key}"

    logger.info("WS proxy: agent=%s session=%s → %s", agent_id, session_key, ws_url)

    try:
        import websockets as _ws
        # The browser authenticated above (ticket + admin); the helper only
        # trusts the backend, via the shared token in the handshake header.
        async with _ws.connect(ws_url, additional_headers=bridge_headers()) as bridge_ws:

            async def browser_to_bridge():
                while True:
                    try:
                        msg = await websocket.receive()
                        if msg["type"] == "websocket.disconnect":
                            break
                        if msg.get("bytes"):
                            await bridge_ws.send(msg["bytes"])
                        elif msg.get("text"):
                            await bridge_ws.send(msg["text"])
                    except WebSocketDisconnect:
                        break
                    except Exception:
                        break

            async def bridge_to_browser():
                async for msg in bridge_ws:
                    try:
                        if isinstance(msg, bytes):
                            await websocket.send_bytes(msg)
                        else:
                            await websocket.send_text(msg)
                    except Exception:
                        break

            await asyncio.gather(browser_to_bridge(), bridge_to_browser())

    except Exception as e:
        logger.error("WS proxy error: %s", e)
        try:
            await websocket.send_text(f"\r\n\x1b[31m[Bridge nicht erreichbar: {e}]\x1b[0m\r\n")
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass



@router.post("/agents/{agent_id}/provision")
async def provision_cli_agent(
    agent_id: uuid.UUID,
    payload: CliProvisionPayload | None = None,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Provision a CLI bridge agent — filesystem setup via the bridge."""
    agent = await session.get(Agent, agent_id)
    if not agent:
        raise HTTPException(404, "Agent not found")
    if getattr(agent, "agent_runtime", "openclaw") != "cli-bridge":
        raise HTTPException(400, "Agent ist kein CLI-Bridge-Agent")

    # 0. Resolve the model BEFORE any side effect (token rotation, status
    # write, bridge call). Order matters: a 400 raised further down would
    # leave provision_status stuck on "provisioning".
    #
    # Explicit payload.model wins (the operator/UI picked it); otherwise the
    # agent's runtime binding decides. The old third fallback — a hardcoded
    # "nvidia/nemotron-3-super" — is gone: it meant scripts/cli-bridge.py's
    # empty-model guard could never fire, because this caller always shipped a
    # non-empty (and by then years-stale) name.
    from app.services.runtime_model_resolver import resolve_agent_model

    effective_model = (payload and payload.model) or await resolve_agent_model(
        session, agent
    )
    if not effective_model:
        raise HTTPException(
            400,
            f"Kein Modell aufloesbar fuer '{agent.name}': der Agent ist an keine "
            f"Runtime mit gesetztem model_identifier gebunden. Erst eine Runtime "
            f"binden (oder 'model' im Payload mitgeben), dann provisionieren.",
        )

    # 1. Token: reuse the supplied one (one-click create — hash is already
    # stored, rotation would invalidate the token the operator just saw) or
    # generate a new one (format: salt_hex:dk_hex — verify_agent_token-compatible).
    if payload and payload.mc_token:
        raw_token = payload.mc_token
    else:
        raw_token, token_hash = generate_agent_token()
        agent.agent_token_hash = token_hash
    agent.provision_status = "provisioning"
    session.add(agent)
    await session.commit()

    # Vault rotation mc_token_{slug}: /internal/bootstrap must return the NEW
    # token — otherwise the container starts with the old one (fresh-install fix).
    from app.services.secrets_helper import upsert_agent_token_secret
    await upsert_agent_token_secret(session, agent, raw_token)

    agent_slug = agent.name.lower().replace(" ", "-")

    # 2. Build system prompt: identity (customizable) + protocol (fixed)
    # Priority 1: explicit system_prompt from the API payload
    # Priority 2: soul_md from DB (rendered via setup-coordination / template instantiation)
    # Priority 3: generic fallback
    identity = (
        (payload and payload.system_prompt.strip())
        or (agent.soul_md and agent.soul_md.strip())
        or _default_identity(
            agent_name=agent.name,
            role=(payload and payload.role) or "",
            skills=(payload and payload.skills) or [],
        )
    )
    full_system_prompt = _build_cli_system_prompt(agent.name, identity)

    # 3. Provision the bridge (effective_model resolved in step 0 above)
    is_claude_model = effective_model.startswith("claude-")

    bridge_payload: dict = {
        "mc_agent_token": raw_token,
        "model": effective_model,
        "system_prompt": full_system_prompt,
        "extra_plugins": (payload and payload.extra_plugins) or [],
        "cli_plugins": agent.cli_plugins,  # None = all, [] = none, ["x"] = only these
    }
    if is_claude_model:
        bridge_payload["cli_bin"] = str(Path(settings.home_host) / ".local" / "bin" / "claude")

    result = _bridge_post(f"/provision/{agent_slug}", bridge_payload, timeout=30)

    if result.get("ok"):
        agent.provision_status = "provisioned"
        _LEGACY_WORKSPACES = {
            "/home/mcuser/free-code-projects",
            str(Path(settings.home_host) / "FreeCode" / "projects"),
        }
        if not agent.workspace_path or agent.workspace_path in _LEGACY_WORKSPACES:
            # ADR-022 per-agent workspace: docker-compose.agents.yml mounts
            # ~/.mc/workspaces/<slug> as /workspace. The old default here was
            # the shared ~/FreeCode/projects path, which is NOT mounted into
            # modern agent containers — dispatch's workspace setup then failed
            # with "read-only file system" and posted a blocker comment on the
            # very first task (live 2026-07-25, first kimi agent). Every newly
            # provisioned cli-bridge agent hit this; the older fleet only looks
            # fine because their rows were written before that default existed.
            # slugify_project (git_service) is the canonical slug helper here —
            # same convention as migration 0087 and provision_agent_background,
            # so both provisioning paths land on one path per agent.
            from app.services.git_service import slugify_project

            agent.workspace_path = str(
                Path(settings.home_host) / ".mc" / "workspaces" / slugify_project(agent.name)
            )
    else:
        agent.provision_status = "error"

    session.add(agent)
    await session.commit()

    # 4. Docker agent file sync: write SOUL.md/HEARTBEAT.md/TOOLS.md/USER.md/MEMORY.md
    # into the claude-config bind mount (ADR-006: DB -> templates -> files).
    # The container's entrypoint.sh reads SOUL.md and passes it on to openclaude
    # via --append-system-prompt.
    file_sync_results: dict[str, str] = {}
    if result.get("ok"):
        try:
            from app.services.docker_agent_sync import sync_docker_agent_files
            file_sync_results = await sync_docker_agent_files(session, agent)
        except Exception as e:
            logger.warning("provision_cli_agent: docker-agent file-sync failed for %s: %s", agent.name, e)
            file_sync_results = {"_error": str(e)}

    return {
        "agent_id": str(agent_id),
        "agent_name": agent.name,
        "provision_status": agent.provision_status,
        "bridge_result": result,
        "file_sync": file_sync_results,
        "token": raw_token if result.get("ok") else None,
    }


@router.get("/agents/{agent_id}/provision")
async def get_cli_agent_provision_status(
    agent_id: uuid.UUID,
    agent: Agent = Depends(_get_cli_agent),
):
    """Fetch the provisioning status of a CLI bridge agent from the bridge."""
    agent_slug = agent.name.lower().replace(" ", "-")
    result = _bridge_get(f"/provision/{agent_slug}")
    if result is None:
        return {"error": "Bridge nicht erreichbar", "provision_status": agent.provision_status}
    return {**result, "provision_status": agent.provision_status}


@router.post("/agents/{agent_id}/restart-worker")
async def restart_worker_session(
    agent_id: uuid.UUID,
    agent: Agent = Depends(_get_cli_agent),
):
    """Restart the CLI bridge agent's worker session (kill + start)."""
    agent_slug = agent.name.lower().replace(" ", "-")
    result = _bridge_post(f"/worker/{agent_slug}/restart", {})
    if result is None:
        raise HTTPException(status_code=503, detail="Bridge nicht erreichbar")
    return result


@router.websocket("/agents/{agent_id}/terminal/ws")
async def terminal_websocket_permanent(
    websocket: WebSocket,
    agent_id: uuid.UUID,
    token: Optional[str] = None,
    shell: Optional[bool] = False,
    session: AsyncSession = Depends(get_session),
    ticket: Optional[str] = None,
):
    """WebSocket: connects to the permanent worker session or a shell session.

    Auth via ?ticket=<stream ticket> (legacy ?token= only with ALLOW_QUERY_TOKEN_AUTH).
    Shell session via ?shell=1.
    Proxies bidirectionally: browser ↔ backend ↔ bridge WS (PTY ↔ tmux attach).
    """
    agent = await session.get(Agent, agent_id)
    agent_slug = agent.name.lower().replace(" ", "-") if agent else str(agent_id)
    session_key = f"{agent_slug}-shell" if shell else agent_slug
    await _proxy_terminal_websocket(websocket, agent_id, session_key, token, session, ticket)


@router.websocket("/agents/{agent_id}/terminal/{task_id}/ws")
async def terminal_websocket(
    websocket: WebSocket,
    agent_id: uuid.UUID,
    task_id: str,
    token: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
    ticket: Optional[str] = None,
):
    """WebSocket: proxied PTY terminal via the bridge WebSocket server (per-task, legacy).

    Auth via ?ticket=<stream ticket> (legacy ?token= only with ALLOW_QUERY_TOKEN_AUTH).
    Proxies bidirectionally: browser ↔ backend ↔ bridge WS (PTY ↔ tmux attach).
    """
    await _proxy_terminal_websocket(websocket, agent_id, task_id, token, session, ticket)


# ── Direct PTY Terminal (docker exec → tmux) ─────────────────────────────────

import os
import pty
import struct
import fcntl
import termios


@router.websocket("/agents/{agent_id}/terminal")
async def agent_terminal_ws(
    websocket: WebSocket,
    agent_id: str,
    token: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
    ticket: Optional[str] = None,
):
    """WebSocket PTY bridge: browser xterm.js <-> backend <-> docker exec <-> container tmux.

    Direct connection via PTY (no bridge). Uses 'docker exec -it mc-agent-{name} tmux attach'.
    Auth: ?ticket=<stream ticket> (WebSocket can't send auth headers).
    Resize: JSON {type: "resize", cols: N, rows: N} as a text message.
    Input:  raw bytes, or JSON {type: "input", data: "..."} as a text message.
    """
    # 1. Auth: single-use stream ticket (?ticket=); legacy ?token= only
    #    with ALLOW_QUERY_TOKEN_AUTH. Admin only: a terminal is command
    #    execution on the box (operator decision 24.09.2026).
    from app.auth import Role, WS_CLOSE_FORBIDDEN, authorize_websocket

    denied = await authorize_websocket(websocket, Role.ADMIN, token=token, ticket=ticket)
    if denied:
        await websocket.close(
            code=denied,
            reason="Admin role required" if denied == WS_CLOSE_FORBIDDEN else "Invalid token",
        )
        return

    # 2. Load agent from DB
    try:
        agent_uuid = uuid.UUID(agent_id)
    except ValueError:
        await websocket.close(code=4004, reason="Invalid agent ID")
        return

    agent = await session.get(Agent, agent_uuid)
    if agent is None:
        await websocket.close(code=4004, reason="Agent not found")
        return

    # DB work done — release before the PTY bridge runs for hours (see
    # _proxy_terminal_websocket).
    await release_session(session, route=websocket.url.path)

    container_name = f"mc-agent-{agent.name.lower().replace(' ', '-')}"
    tmux_session = agent.name.lower().replace(" ", "-")

    await websocket.accept()

    # 3. Open PTY
    master_fd, slave_fd = pty.openpty()

    # 4. Start docker exec — tmux attach-session onto the container session
    # -e LANG + `tmux -u`: without a UTF-8 locale tmux treats the attaching
    # client as ASCII-only and substitutes every icon/block glyph with "_"
    # (line chars survive via ACS) — the browser then never receives the real
    # characters at all (omp logo, Nerd-Font status icons).
    proc = await asyncio.create_subprocess_exec(
        "docker", "exec", "-e", "LANG=C.UTF-8", "-itu", "agent", container_name,
        "tmux", "-u", "attach-session", "-dt", tmux_session,
        stdin=slave_fd,
        stdout=slave_fd,
        stderr=slave_fd,
    )
    os.close(slave_fd)

    logger.info(
        "PTY terminal: agent=%s container=%s tmux=%s pid=%s",
        agent_id, container_name, tmux_session, proc.pid,
    )

    # 5. Bidirectional bridge
    async def read_from_pty():
        loop = asyncio.get_running_loop()
        try:
            while True:
                data = await loop.run_in_executor(None, lambda: os.read(master_fd, 4096))
                if not data:
                    break
                await websocket.send_bytes(data)
        except (OSError, WebSocketDisconnect, RuntimeError):
            pass

    async def write_to_pty():
        try:
            while True:
                msg = await websocket.receive()
                if msg.get("type") == "websocket.disconnect":
                    break
                if msg.get("bytes"):
                    os.write(master_fd, msg["bytes"])
                elif msg.get("text"):
                    text = msg["text"]
                    handled = False
                    # JSON message? (resize / input)
                    try:
                        data = json.loads(text)
                        if isinstance(data, dict) and data.get("type") == "resize":
                            cols = data.get("cols", 80)
                            rows = data.get("rows", 24)
                            fcntl.ioctl(
                                master_fd,
                                termios.TIOCSWINSZ,
                                struct.pack("HHHH", rows, cols, 0, 0),
                            )
                            handled = True
                        elif isinstance(data, dict) and data.get("type") == "input":
                            os.write(master_fd, data["data"].encode())
                            handled = True
                    except (json.JSONDecodeError, ValueError):
                        pass
                    # Not a known JSON message → raw keyboard input from xterm.js
                    if not handled:
                        os.write(master_fd, text.encode())
        except (WebSocketDisconnect, OSError, RuntimeError):
            pass

    try:
        await asyncio.gather(read_from_pty(), write_to_pty())
    finally:
        try:
            proc.terminate()
        except Exception:
            pass
        try:
            os.close(master_fd)
        except OSError:
            pass


# ── Chat list rows ────────────────────────────────────────────────────────────
# The two session lists below feed the chat page, the chat list, the quick
# sheet and the chat view, polled every few seconds. They used to return
# `agent.model_dump()`: every prompt document plus the token hash, about
# 130 KB gzip per poll for six agents. A row carries only what those readers
# use (frontend `SessionAgent`, lib/types.ts). Prompt documents and the token
# hash never belong here — the agent detail endpoint serves them.


class SessionAgentRow(BaseModel):
    id: uuid.UUID
    name: str
    slug: Optional[str] = None
    emoji: Optional[str] = None
    status: str
    run_state: str
    harness: Optional[str] = None
    model: Optional[str] = None
    agent_runtime: str
    runtime_id: Optional[uuid.UUID] = None
    board_id: Optional[uuid.UUID] = None
    current_task_id: Optional[uuid.UUID] = None
    last_seen_at: Optional[datetime] = None
    last_task_activity_at: Optional[datetime] = None
    last_chat_activity_at: Optional[datetime] = None  # chat's own time, else last task
    updated_at: datetime
    headless_chat: bool = False
    tasks_in_own_session: bool = False
    can_start_chat: bool = False  # "New chat" gates on it (Agent.can_start_chat)
    can_start_core_chat: bool = False  # a chat of the chat core can begin (Agent.can_start_core_chat)
    chat_mode: Literal["many", "fresh", "one"] = "one"  # many / fresh / one (Agent.chat_mode, ADR-106)
    sealed: bool = False  # a sealed place (ADR-110): the chat shows its seal, offers no switch

    # Same text as the old dict response (`isoformat()`, "+00:00"), not
    # pydantic's "Z" — the wire format stays exactly as it was.
    @field_serializer("last_seen_at", "last_task_activity_at", "last_chat_activity_at", "updated_at")
    def _iso(self, value: Optional[datetime]) -> Optional[str]:
        return value.isoformat() if value is not None else None

    @classmethod
    def of(cls, agent: Agent, chat_at: Optional[datetime] = None) -> "SessionAgentRow":
        from app.services.transcript_chat import chat_activity_at

        return cls(
            id=agent.id,
            name=agent.name,
            slug=agent.slug,
            emoji=agent.emoji,
            status=agent.status,
            run_state=agent.run_state,
            harness=agent.harness,
            model=agent.model,
            agent_runtime=agent.agent_runtime,
            runtime_id=agent.runtime_id,
            board_id=agent.board_id,
            current_task_id=agent.current_task_id,
            last_seen_at=agent.last_seen_at,
            last_task_activity_at=agent.last_task_activity_at,
            last_chat_activity_at=chat_activity_at(agent, chat_at),
            updated_at=agent.updated_at,
            headless_chat=agent.headless_chat,
            tasks_in_own_session=agent.tasks_in_own_session,
            can_start_chat=agent.can_start_chat,
            can_start_core_chat=agent.can_start_core_chat,
            chat_mode=agent.chat_mode,
            sealed=bool(getattr(agent, "sealed", False)),
        )


class DockerSessionAgentRow(SessionAgentRow):
    container_state: str


class HostSessionAgentRow(SessionAgentRow):
    session_name: str
    session_running: bool


# ── Docker Session Agents ─────────────────────────────────────────────────────

def _session_container(agent: Agent) -> str:
    """The container a chat-list row is matched against: a sealed place runs
    as ``mc-sealed-<slug>`` (ADR-110 PR 5), every other container agent as
    ``mc-agent-<name>``. Without this a sealed place never reached the chat
    list — no main chat, no "+ New chat" (S2r2 row c)."""
    if getattr(agent, "sealed", False) is True and agent.slug:
        return f"mc-sealed-{agent.slug}"
    return f"mc-agent-{agent.name.lower().replace(' ', '-')}"


@router.get("/docker-sessions/agents", response_model=list[DockerSessionAgentRow])
async def list_docker_session_agents(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """All agents with an existing Docker container (running OR stopped).

    Filters:
    - cli-bridge runtime (no openclaw/host agents)
    - Only agents for which their container exists (``mc-agent-{slug}``,
      ``mc-sealed-{slug}`` for a sealed place)

    Each returned agent gets container_state (running|exited|...).
    """
    result = await session.exec(
        select(Agent)
        .where(Agent.agent_runtime == "cli-bridge")  # type: ignore[union-attr]
        .where(Agent.archived_at.is_(None))  # type: ignore[union-attr]  # archived = gone from the chat list
        .order_by(Agent.name)
    )
    agents = list(result.all())

    # Query all containers (including stopped) with their state
    container_state: dict[str, str] = {}
    try:
        proc = await asyncio.create_subprocess_exec(
            "docker", "ps", "-a", "--format", "{{.Names}}\t{{.State}}",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
        for line in stdout.decode().strip().split("\n"):
            if "\t" in line:
                name, state = line.split("\t", 1)
                container_state[name] = state
    except Exception as e:
        logger.warning("docker ps failed: %s", e)

    from app.services.transcript_chat import last_chat_activities

    chat_at = await last_chat_activities(
        a for a in agents if _session_container(a) in container_state
    )
    filtered = []
    for agent in agents:
        container_name = _session_container(agent)
        if container_name in container_state:
            filtered.append(
                DockerSessionAgentRow(
                    **SessionAgentRow.of(agent, chat_at.get(agent.id)).model_dump(),
                    container_state=container_state[container_name],
                )
            )

    return filtered


# ── Host Session Agents ───────────────────────────────────────────────────────

@router.get("/host-sessions/agents", response_model=list[HostSessionAgentRow])
async def list_host_session_agents(
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """All agents with agent_runtime='host'.

    Counterpart to /docker-sessions/agents, but for host-side agents (e.g. Boss
    after migration). Liveness via agents.last_seen_at (updated by the heartbeat
    endpoint every 30s) — not via file mtime, because macOS Docker Desktop
    bind mounts cache the mtime and return stale values.
    """
    from datetime import timezone

    result = await session.exec(
        select(Agent)
        .where(Agent.agent_runtime == "host")
        .where(Agent.archived_at.is_(None))  # type: ignore[union-attr]  # archived = gone from the chat list
        .order_by(Agent.name)
    )
    agents = list(result.all())

    from app.services.transcript_chat import last_chat_activities

    chat_at = await last_chat_activities(agents)
    now = datetime.now(timezone.utc)
    out = []
    for agent in agents:
        slug = agent.name.lower().replace(" ", "-")
        running = (
            agent.last_seen_at is not None
            and (now - agent.last_seen_at).total_seconds() < 90
        )
        out.append(
            HostSessionAgentRow(
                **SessionAgentRow.of(agent, chat_at.get(agent.id)).model_dump(),
                session_name=f"{slug}-host",
                session_running=running,
            )
        )
    return out


# ── Host Agent tmux Targets ──────────────────────────────────────────────────
# Per host-runtime slug: which tmux session + socket should the bridge
# attach to? Boss is intentionally absent -> bridge uses its built-in default
# ("boss-host:0" on Boss's custom socket), so Boss streaming works exactly
# as it did before Phase 24 (backwards compat).
#
# Hermes (Phase 24, HERM-01): user-default tmux socket + hermes-worker session.
# The socket is resolved on every request from $TMPDIR / UID, so the
# backend container process hits the host file (volume-mount via
# ${TMPDIR_HOST} or the bridge runs host-side — see Plan 04 + 08).
def _user_default_tmux_socket() -> str:
    """Default tmux socket path for the user (typically /tmp/tmux-<uid>/default)."""
    uid = os.environ.get("HOST_UID") or str(os.getuid())
    tmpdir = os.environ.get("TMUX_TMPDIR") or os.environ.get("TMPDIR") or "/tmp"
    tmpdir = tmpdir.rstrip("/")
    # tmux writes to /tmp/tmux-<uid>/default by default
    if tmpdir == "/tmp":
        return f"/tmp/tmux-{uid}/default"
    return f"{tmpdir}/tmux-{uid}/default"


_HOST_AGENT_TMUX_TARGETS: dict[str, dict[str, str]] = {
    # Hermes: user-default tmux, session 'hermes-worker' (see ADR-029)
    "hermes": {
        "session": "hermes-worker",
        # Socket is rendered as needed — default value here is enough for tests.
        "socket": _user_default_tmux_socket(),
    },
    # Grok: user-default tmux, session 'grok' — the persistent grok TUI the
    # grok-bridge pastes dispatches into (ADR-068, paste model). Before ADR-068
    # grok was headless with no mountable session.
    "grok": {
        "session": "grok",
        "socket": _user_default_tmux_socket(),
    },
    # Kimi: user-default tmux, session 'kimi-host' — persistent Kimi-TUI
    # (boss-host pattern, docker/kimi-host/entrypoint.sh). Window 0 is the
    # TUI the shared poll.sh pastes dispatches into.
    "kimi": {
        "session": "kimi-host",
        "socket": _user_default_tmux_socket(),
    },
}


def _hermes_ws_send_keys(message: str) -> dict:
    """Forward a WS write-message to the hermes-worker tmux session via send-keys.

    HERM-15 (Plan 27-06): direct tmux send-keys path so the operator can type
    in the MC Sessions-UI and keystrokes reach Hermes' tmux window without
    going through the PTY-bridge.

    Args:
        message: text to inject into the tmux session.

    Returns:
        {"ok": True} on success, {"ok": False, "error": "<reason>"} on failure.

    Design decisions:
    - Empty / whitespace-only messages are dropped silently (no subprocess call).
    - `tmux has-session -t hermes-worker` is checked first; if absent the WS
      stays open but returns an error dict so the caller can relay it to the
      client — no crash, no silent drop.
    - `#{pane_mode}` is probed before sending (same probe and refusal shape as
      docker/host-pty-bridge/server.py, PR #629). A pane in copy-mode swallows
      send-keys at rc=0: the keystroke never reaches the TUI, so acking
      {"ok": True} there was a silent loss. Refusals are honest — ok=False plus
      the probed mode, never a fake success.
    - Session name is hardcoded to "hermes-worker" (T-27-10 mitigation: no
      user-controllable part in the tmux target).
    """
    if not message or not message.strip():
        return {"ok": False, "error": "empty message dropped"}

    session_name = "hermes-worker"

    # 1. Verify session exists before sending (T-27-10)
    check = subprocess.run(
        ["tmux", "has-session", "-t", session_name],
        capture_output=True,
    )
    if check.returncode != 0:
        return {"ok": False, "error": f"tmux session '{session_name}' not found"}

    # 2. Probe the pane mode first. Empty output = no mode (the normal case);
    #    anything else (e.g. "copy-mode") means tmux would swallow the keys.
    #    A failed probe (no server on the socket, timeout, ...) is NOT a
    #    refusal: it falls through so send-keys' own return code decides,
    #    exactly like the bridge does.
    try:
        probe = subprocess.run(
            [
                "tmux", "display-message", "-p",
                "-t", session_name, "#{pane_mode}",
            ],
            capture_output=True,
        )
        pane_mode = probe.stdout.decode(errors="replace").strip() if probe.returncode == 0 else ""
    except Exception:  # noqa: BLE001 — probe impossible: send-keys decides itself
        pane_mode = ""
    if pane_mode:
        logger.warning(
            "hermes ws send_keys refused: pane in %r (session=%s) — keys would be swallowed",
            pane_mode, session_name,
        )
        return {
            "ok": False,
            "pane_mode": pane_mode,
            "error": (
                f"pane is in {pane_mode!r}; keys would be swallowed — "
                f"leave copy-mode first"
            ),
        }

    # 3. Send keystrokes — trailing "" means "no Enter" (caller decides)
    result = subprocess.run(
        ["tmux", "send-keys", "-t", session_name, message, ""],
        capture_output=True,
    )
    if result.returncode != 0:
        return {"ok": False, "error": f"tmux send-keys failed: {result.stderr}"}

    return {"ok": True}


def _build_host_upstream_url(slug: str) -> Optional[str]:
    """Computes the upstream WebSocket URL for the host-pty-bridge.

    Returns:
        - Boss (default slug): URL without query params -> bridge uses its default
        - Hermes / other registered slugs: URL with ?session=&socket=
        - Unknown slug that isn't 'boss': None (-> caller closes the WS)
    """
    base = "ws://host.docker.internal:7682/"
    if slug == "boss" or slug == "boss-host":
        # Backwards compat: no query params -> bridge attaches to boss-host:0
        return base
    target = _HOST_AGENT_TMUX_TARGETS.get(slug)
    if target is None:
        return None
    from urllib.parse import urlencode
    params = urlencode(
        {"session": target["session"], "socket": target["socket"]}
    )
    return f"{base}?{params}"


@router.websocket("/host-agents/{agent_id}/terminal")
async def host_agent_terminal_ws(
    websocket: WebSocket,
    agent_id: str,
    token: Optional[str] = None,
    session: AsyncSession = Depends(get_session),
    ticket: Optional[str] = None,
):
    """WebSocket bridge: browser xterm.js <-> backend <-> host-pty-bridge <-> tmux boss-host.

    Counterpart to agent_terminal_ws (docker exec variant), but:
      - No PTY in the backend, no docker exec
      - Proxies to a custom WS-PTY bridge on the host (host.docker.internal:7682)
      - The bridge itself attaches via pty to the tmux session via ${HOME}/.mc/agents/boss-host/.tmux.sock
      - Wire format: raw bytes — no ttyd frame protocol, no subprotocol

    Requirement: the host-pty-bridge launchd job is running (com.openclaw.host-pty-bridge).
    """
    # 1. Auth: single-use stream ticket (?ticket=); legacy ?token= only
    #    with ALLOW_QUERY_TOKEN_AUTH. Admin only: a terminal is command
    #    execution on the box (operator decision 24.09.2026).
    from app.auth import Role, WS_CLOSE_FORBIDDEN, authorize_websocket

    denied = await authorize_websocket(websocket, Role.ADMIN, token=token, ticket=ticket)
    if denied:
        await websocket.close(
            code=denied,
            reason="Admin role required" if denied == WS_CLOSE_FORBIDDEN else "Invalid token",
        )
        return

    # 2. Agent + host-runtime ACL
    try:
        agent_uuid = uuid.UUID(agent_id)
    except ValueError:
        await websocket.close(code=4004, reason="Invalid agent ID")
        return
    agent = await session.get(Agent, agent_uuid)
    if agent is None or agent.agent_runtime != "host":
        await websocket.close(code=4004, reason="Host agent not found")
        return

    # DB work done — release before the upstream WS proxy runs (see
    # _proxy_terminal_websocket).
    await release_session(session, route=websocket.url.path)

    # 3. Upstream: custom host-pty-bridge (see docker/host-pty-bridge/) — raw bytes,
    # no ttyd frame protocol. Identical pattern to docker-exec PTY.
    # We decide per slug whether the bridge uses its default (Boss)
    # or gets a specific tmux session via query params (e.g. Hermes).
    slug = agent.name.lower().replace(" ", "-")
    upstream_url = _build_host_upstream_url(slug)
    if upstream_url is None:
        await websocket.close(
            code=4004,
            reason=f"No host tmux mapping for slug '{slug}'",
        )
        return

    # Accept browser connection — no subprotocol towards the frontend
    # (frontend uses our WS, not ttyd directly)
    await websocket.accept()

    import websockets as ws_client

    try:
        async with ws_client.connect(
            upstream_url,
            open_timeout=5,
            ping_interval=None,
        ) as upstream:
            logger.info(
                "Host-terminal proxy connected: agent=%s upstream=%s",
                agent_id, upstream_url,
            )

            # Phase 26 / HERM-13 (F7): byte-counter diagnostics for the
            # write-channel. Without this we cannot tell from logs whether
            # keystrokes reached the upstream bridge — silent drops were the
            # core symptom of F7. Counter is logged every 32 frames + on
            # close to keep log volume bounded.
            sent_bytes_total = 0
            sent_frames = 0
            recv_bytes_total = 0
            recv_frames = 0

            async def client_to_upstream():
                nonlocal sent_bytes_total, sent_frames
                try:
                    while True:
                        msg = await websocket.receive()
                        if msg.get("type") == "websocket.disconnect":
                            return
                        payload = None
                        if "bytes" in msg and msg["bytes"] is not None:
                            payload = msg["bytes"]
                            await upstream.send(payload)
                        elif "text" in msg and msg["text"] is not None:
                            payload = msg["text"]
                            await upstream.send(payload)
                        if payload is not None:
                            n = len(payload) if isinstance(payload, (bytes, bytearray, str)) else 0
                            sent_bytes_total += n
                            sent_frames += 1
                            # Per-frame info-log so even a single keystroke is
                            # traceable in the backend log; cheap because xterm
                            # write-traffic is low-bandwidth.
                            logger.info(
                                "ws proxy: forwarded %d bytes client->upstream "
                                "(agent=%s slug=%s frame=%d total_bytes=%d)",
                                n, agent_id, slug, sent_frames, sent_bytes_total,
                            )
                except (WebSocketDisconnect, RuntimeError):
                    return
                except Exception as e:
                    logger.warning(
                        "client_to_upstream stopped after %d frames / %d bytes: %s",
                        sent_frames, sent_bytes_total, e,
                    )
                    return

            async def upstream_to_client():
                nonlocal recv_bytes_total, recv_frames
                try:
                    async for frame in upstream:
                        n = len(frame) if isinstance(frame, (bytes, bytearray, str)) else 0
                        recv_bytes_total += n
                        recv_frames += 1
                        if isinstance(frame, bytes):
                            await websocket.send_bytes(frame)
                        else:
                            await websocket.send_text(frame)
                        # Throttled log: every 64 frames to avoid flooding when
                        # tmux output is verbose.
                        if recv_frames % 64 == 0:
                            logger.info(
                                "ws proxy: forwarded %d bytes upstream->client "
                                "(agent=%s slug=%s frames=%d total_bytes=%d)",
                                n, agent_id, slug, recv_frames, recv_bytes_total,
                            )
                except Exception as e:
                    logger.warning(
                        "upstream_to_client stopped after %d frames / %d bytes: %s",
                        recv_frames, recv_bytes_total, e,
                    )
                    return

            done, pending = await asyncio.wait(
                [asyncio.create_task(client_to_upstream()),
                 asyncio.create_task(upstream_to_client())],
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
    except (OSError, ConnectionRefusedError) as e:
        logger.warning("host-pty-bridge unreachable: %s", e)
        try:
            await websocket.close(code=4503, reason=f"host-pty-bridge unreachable: {e}")
        except Exception:
            pass
    except Exception as e:
        logger.exception("Host-terminal proxy error: %s", e)
        try:
            await websocket.close(code=1011, reason=str(e)[:120])
        except Exception:
            pass
    finally:
        try:
            await websocket.close()
        except Exception:
            pass


# ── Host Agent Lifecycle (Restart/Start/Stop via SSH) ────────────────────────

# Plists managed for a host agent. Currently only Boss; later generic via
# agent_runtime + convention. Both are (un)loaded in parallel.
# Paths are derived from the host HOME (HOME_HOST in Docker) — never hardcode.
_HOST_LAUNCH_AGENTS = Path(settings.home_host) / "Library" / "LaunchAgents"
_HOST_AGENT_PLISTS = {
    "boss": [
        str(_HOST_LAUNCH_AGENTS / "com.openclaw.boss.plist"),
        str(_HOST_LAUNCH_AGENTS / "com.openclaw.boss-ttyd.plist"),
    ],
    # Phase 24 / HERM-01: Hermes host-side bridge (see ADR-029, Plan 24-04).
    # plist starts scripts/hermes-bridge.py, which in turn manages the
    # hermes-worker tmux session.
    "hermes": [
        str(_HOST_LAUNCH_AGENTS / "com.mc.hermes-bridge.plist"),
    ],
    # ADR-066: Grok Build CLI host harness. plist starts scripts/grok-bridge.py
    # (headless poll+dispatch). Unlike hermes there is NO persistent tmux session
    # — restart = launchctl kickstart of the bridge (re-sources agent.env for the
    # next one-shot `grok` dispatch), so grok uses this generic plist path, not
    # the hermes bridge-HTTP special case in _host_agent_lifecycle.
    "grok": [
        str(_HOST_LAUNCH_AGENTS / "com.mc.grok-bridge.plist"),
    ],
}


async def _ssh_host(command: str, timeout: int = 30) -> str:
    """Runs a command on the Mac host via SSH.

    Requirement: backend image has openssh-client; ~/.ssh is mounted;
    Mac has sshd enabled (System Settings → Sharing → Remote Login) and
    the id_rsa.pub from the backend is in the Mac's ~/.ssh/authorized_keys.
    """
    proc = await asyncio.create_subprocess_exec(
        "ssh",
        "-o", "BatchMode=yes",
        # Host key: learn on first contact, refuse a changed key (MC-owned
        # known_hosts under ~/.mc/ssh — services/ssh_host_keys.py).
        *ssh_host_keys.system_ssh_host_key_options(),
        "-o", "ConnectTimeout=5",
        "-i", "/home/mcuser/.ssh/id_rsa",
        f"{effective_host_ssh_user()}@host.docker.internal",
        command,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(status_code=504, detail=f"ssh timeout: {command[:60]}")
    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"ssh failed ({proc.returncode}): {stderr.decode()[:200]}",
        )
    return stdout.decode().strip()


async def _host_agent_lifecycle(agent: Agent, action: str) -> dict:
    """Generic restart|start|stop for host agents via launchctl on the Mac.

    Hermes special case (Phase 26 UAT fix): the plist only manages the
    hermes-bridge HTTP server, NOT the hermes-worker tmux session Hermes runs
    in. A plain `launchctl kickstart` of the plist therefore only restarts the
    bridge — the tmux session (and thus the running Hermes process) stays
    unchanged, so the operator sees "nothing happened". For Hermes, use the
    bridge HTTP endpoints instead (`POST /restart` kills tmux + respawns it,
    `/stop` kills tmux only).
    """
    slug = agent.name.lower().replace(" ", "-")

    if slug == "hermes":
        bridge_action = {"restart": "/restart", "start": "/start", "stop": "/stop"}.get(action)
        if not bridge_action:
            raise HTTPException(status_code=400, detail=f"Unknown action: {action}")
        # Bridge only binds to 127.0.0.1 (L-C security decision Phase 24).
        # Backend SSHes to the host and calls the localhost bridge there.
        out = await _ssh_host(
            f"curl -sS -X POST --max-time 20 http://127.0.0.1:18794{bridge_action} "
            f"-H 'Content-Type: application/json' -d '{{}}' || echo BRIDGE_UNREACHABLE"
        )
        if "BRIDGE_UNREACHABLE" in out or not out.strip():
            raise HTTPException(status_code=503, detail="hermes-bridge unreachable on host")
        return {"ok": True, "action": action, "agent": slug, "bridge_result": out.strip()}

    plists = _HOST_AGENT_PLISTS.get(slug)
    if not plists:
        raise HTTPException(status_code=404, detail=f"No host plists configured for {slug}")

    if action == "stop":
        # Unload both (parallel isn't necessary, sequential is more robust)
        for p in plists:
            await _ssh_host(f"launchctl unload {p} 2>&1 || true")
        return {"ok": True, "action": "stop", "agent": slug}

    if action == "start":
        for p in plists:
            await _ssh_host(f"launchctl load -w {p} 2>&1")
        return {"ok": True, "action": "start", "agent": slug}

    if action == "restart":
        # kickstart -k is atomic (kill + relaunch); cleaner than unload+load
        labels = [
            f"gui/$(id -u {effective_host_ssh_user()})/{p.split('/')[-1].replace('.plist','')}"
            for p in plists
        ]
        for label in labels:
            await _ssh_host(f"launchctl kickstart -k {label} 2>&1 || true")
        result: dict = {"ok": True, "action": "restart", "agent": slug}
        # PR #604 review, Befund 3 (Rex, 2026-09-16): this function had the
        # exact same false-"restart done"-during-the-boot-window mechanism
        # as _host_agent_process_restart, on 3 callers including the
        # user-visible POST /host-agents/{id}/restart — no verification of
        # any kind, not even a pgrep. Same readiness wait as the process-
        # restart path, same headless-bridge exclusion (hermes never reaches
        # here — handled above; grok has no interactive tmux CLI to wait on).
        if slug not in _HOST_AGENT_HEADLESS_BRIDGE_SLUGS:
            readiness = await _wait_for_host_window_ready(slug)
            if not readiness["healthy"]:
                raise HTTPException(
                    status_code=502,
                    detail=(
                        f"host-agent restart for {slug}: launchctl kickstart "
                        f"issued but CLI never became ready ({readiness['reason']})"
                    ),
                )
            result["cli_ready"] = True
            result["readiness_reason"] = readiness["reason"]
        return result

    raise HTTPException(status_code=400, detail=f"Unknown action: {action}")


# ── Host Agent Process Restart + Orphan Sweep (Task #19, 2026-08-08) ────────
#
# Different from _host_agent_lifecycle("restart") above (a plain `launchctl
# kickstart`): this is the "Restart process" button for the agent-detail
# UI. It exists because a plain plist reload was found to leave the OLD
# process tree running — 13 orphaned host processes were found live on
# 2026-08-08 (oldest since 20.07), one of which kept serving real dispatches
# with stale ENV for weeks while MC believed the fleet was healthy. So every
# process-restart here (a) sweeps orphans of THIS agent first, (b) restarts,
# then (c) verifies via pgrep instead of trusting launchctl's own exit code
# (`launchctl load`/`kickstart` can report "Input/output error" / exit 5 while
# the service is in fact running fine — also observed live 2026-08-08).

# launchd label → distinctive substring of the ProgramArguments script path
# launchd invokes for that agent (verified against the actual plists/entrypoints
# in this repo, not guessed):
#   docker/boss-host/com.openclaw.boss.plist        -> .../boss-host/entrypoint.sh
#   docker/hermes/com.mc.hermes-bridge.plist         -> scripts/hermes-bridge.py
#   docker/grok/com.mc.grok-bridge.plist             -> scripts/grok-bridge.py
#   docker/kimi-host/com.mc.kimi-host.plist          -> docker/kimi-host/entrypoint.sh
# These are the singleton host bridges (one instance ever) — any other host
# agent (claude/openclaude/omp created via the agent wizard) is generically
# staged by host_provisioning.stage_host_agent_files: label
# f"com.mc.agent.{slug}", launcher f"~/.mc/agents/{slug}/run.sh" — the
# fallback branch in _resolve_host_agent_restart_target below.
_HOST_AGENT_LAUNCHD_LABEL = {
    "boss": "com.openclaw.boss",
    "hermes": "com.mc.hermes-bridge",
    "grok": "com.mc.grok-bridge",
    "kimi": "com.mc.kimi-host",
}
_HOST_AGENT_PROCESS_MATCH = {
    "boss": "agents/boss-host/entrypoint.sh",
    "hermes": "scripts/hermes-bridge.py",
    "grok": "scripts/grok-bridge.py",
    "kimi": "docker/kimi-host/entrypoint.sh",
}

# HARD RULE: ai.hermes.gateway is the RETIRED direct-launchd Hermes gateway
# (ADR-039, replaced by com.mc.hermes-bridge — see
# docker_agent_sync.py:render_host_launcher_script docstring for the historical
# reference). It must never be started, stopped, kickstarted, or swept by MC
# again, under any label-resolution path — hence a static denylist checked
# unconditionally before any launchctl/pgrep/pkill call, independent of how
# `label` was derived above.
_DENYLIST_HOST_LAUNCHD_LABELS = frozenset({"ai.hermes.gateway"})


def _resolve_host_agent_restart_target(agent: Agent) -> tuple[str, str]:
    """Returns (launchd_label, pgrep_pattern) for this agent's process restart."""
    slug = agent.slug or agent.name.lower().replace(" ", "-")
    label = _HOST_AGENT_LAUNCHD_LABEL.get(slug, f"com.mc.agent.{slug}")
    pattern = _HOST_AGENT_PROCESS_MATCH.get(slug, f".mc/agents/{slug}/run.sh")
    return label, pattern


def _host_agent_plist_path(label: str) -> str:
    return str(_HOST_LAUNCH_AGENTS / f"{label}.plist")


def _bracket_self_exclude(pattern: str) -> str:
    """Rewrites `pattern`'s first character into a bracket expression so a
    pgrep/pkill invocation that embeds this exact literal string in its own
    argv does not match itself.

    Classic `ps aux | grep '[f]oo'` trick: the running grep/pgrep/pkill
    process's own cmdline contains the literal text ``[f]oo``, but the
    *regex* ``[f]oo`` requires a bare ``f`` at that position — ``[`` is not
    ``f`` — so the invoking process's own line never matches its own pattern,
    while every real ``foo`` process still does. Required here because every
    pgrep/pkill call below is built as one inline SSH command string that
    necessarily contains the pattern text in its own argv.
    """
    if not pattern:
        return pattern
    return f"[{pattern[0]}]{pattern[1:]}"


def _pgrep_command(pattern: str) -> str:
    safe = _bracket_self_exclude(pattern)
    escaped = safe.replace("'", "'\"'\"'")
    return f"pgrep -f '{escaped}' || true"


def _parse_pids(output: str) -> list[str]:
    return [line.strip() for line in output.strip().splitlines() if line.strip().isdigit()]


async def _sweep_orphan_host_processes(pattern: str) -> list[str]:
    """TERM then KILL every process tree matching `pattern`, returns killed PIDs.

    Runs before every process-restart so a stale orphan from an earlier plist
    reload never coexists with the freshly kickstarted process (2026-08-08:
    13 such orphans found live, oldest since 20.07). Self-excluding (see
    _bracket_self_exclude) — never matches its own ssh/pgrep/pkill cmdline, so
    it can only ever kill this agent's own launcher process tree.
    """
    pids = _parse_pids(await _ssh_host(_pgrep_command(pattern)))
    if not pids:
        return []
    safe = _bracket_self_exclude(pattern)
    escaped = safe.replace("'", "'\"'\"'")
    await _ssh_host(f"pkill -TERM -f '{escaped}' || true")
    await asyncio.sleep(1.0)
    still_alive = _parse_pids(await _ssh_host(_pgrep_command(pattern)))
    if still_alive:
        await _ssh_host(f"pkill -KILL -f '{escaped}' || true")
    return pids


def _launchctl_exit_ok(output: str) -> bool:
    """launchctl's own exit code is not the success signal here — it can report
    exit 5 ("Input/output error") for a target that is in fact running fine,
    seen live 2026-08-08. This only screens out a genuine SSH/shell failure;
    the caller decides real success via a post-restart pgrep check.
    """
    match = re.search(r"EXIT:(\d+)", output)
    if not match:
        return False
    code = int(match.group(1))
    return code == 0 or code == 5


_HERMES_BRIDGE_RESTART_CURL = (
    "curl -sS -X POST --max-time 20 http://127.0.0.1:18794/restart "
    "-H 'Content-Type: application/json' -d '{}' || echo BRIDGE_UNREACHABLE"
)
_HERMES_WORKER_RESTART_ATTEMPTS = 5
_HERMES_WORKER_RESTART_RETRY_DELAY = 1.0


async def _restart_hermes_worker_session() -> str:
    """Ask the (freshly kickstarted) hermes-bridge to kill + respawn its tmux
    'hermes-worker' session, via the bridge's own POST /restart.

    Why this exists: launchd only supervises com.mc.hermes-bridge, the HTTP
    server — the actual Hermes TUI runs in a separate tmux session that a
    bridge-process restart leaves completely untouched (tmux server outlives
    the bridge). hermes-bridge.py's start_hermes_session() is a no-op when
    the tmux session is already running, so a launchd-only kickstart never
    reaches entrypoint.sh — and therefore never reruns
    scripts/hermes-config-patch.py, which is what syncs ~/.hermes/config.yaml
    (model.default/base_url) from the current agent.env (ADR-064). Live bug
    2026-08-08/09 (Task #25): "Restart process" reported success while
    the Hermes TUI kept running the stale model.

    The bridge process was just kickstarted by the caller, so its HTTP
    server may not be listening yet — retry with a short delay instead of
    failing on the first miss.
    """
    out = ""
    for attempt in range(_HERMES_WORKER_RESTART_ATTEMPTS):
        out = await _ssh_host(_HERMES_BRIDGE_RESTART_CURL)
        if "BRIDGE_UNREACHABLE" not in out and out.strip():
            return out.strip()
        if attempt < _HERMES_WORKER_RESTART_ATTEMPTS - 1:
            await asyncio.sleep(_HERMES_WORKER_RESTART_RETRY_DELAY)
    raise HTTPException(
        status_code=502,
        detail=(
            "hermes-bridge process restarted but the worker-session restart "
            f"(POST /restart) never became reachable after "
            f"{_HERMES_WORKER_RESTART_ATTEMPTS} attempts"
        ),
    )


# Same prompt-glyph vocabulary docker_agent_sync._wait_for_window_ready
# already established for docker-agent readiness (╭─ openclaude header, ❯/>
# Claude Code prompt, $ bash fallback) — this module builds a second, SSH-
# based probe rather than reuse that function directly because host agents'
# tmux server lives on the Mac (SSH via _ssh_host above), not in a container
# this backend can `docker exec` into; the algorithm (poll pane text for a
# ready glyph) is the same, only the transport differs.
#
# PR #604 review (Rex, 2026-09-16, geprueft 735fa683) proved two of the four
# original glyphs false-positive with synthetic pane content:
#   - bare "> " matched anywhere in the pane, including mid-line log/boot
#     text that has nothing to do with a prompt (e.g. "progress: 40 > 30
#     items/s"). Fix: "> " now only counts at the trailing edge of the
#     pane's last non-blank line (an actual cursor position), not as a
#     substring anywhere — see _host_pane_looks_ready below.
#   - bare "$ " matched a bash prompt left behind after the CLI itself
#     crashed (pane: "agent exited\n$ ") — exactly the false "restart
#     succeeded" this fix exists to prevent, in a different disguise.
#     Unlike "> ", this has no textual fix: a real bash-fallback prompt and
#     a crashed-back-to-bash prompt are the same string, so no pane-content
#     rule can tell them apart. Every caller of _wait_for_host_window_ready
#     already excludes the headless bridge agents (hermes/grok via
#     _HOST_AGENT_HEADLESS_BRIDGE_SLUGS below) up front, so every remaining
#     host agent is expected to end up in the actual CLI (claude/openclaude)
#     and bash is never a legitimate ready state for it — "$ " is therefore
#     dropped entirely rather than kept as an ambiguous fallback. Residual
#     unscharfe: this still can't distinguish "CLI ready" from "some other
#     program that also draws a lone > /❯ at end of line", which is judged
#     low-probability for the known host-agent CLIs and is the honestly
#     named remaining gap, not a claimed-solved one.
#   - "╭─" and "❯" are not disputed by the review (not reproduced as false
#     positives) and stay substring-anywhere matches.
_HOST_READY_GLYPH_SIGNALS = ("╭─", "❯")
_HOST_READY_TRAILING_SIGNAL = ">"


def _host_pane_looks_ready(pane: str) -> bool:
    """True if `pane` (tmux capture-pane output) shows an unambiguous CLI
    ready-prompt — see the _HOST_READY_GLYPH_SIGNALS comment above for why
    "> " is trailing-edge-only and "$ " was dropped entirely."""
    if any(sig in pane for sig in _HOST_READY_GLYPH_SIGNALS):
        return True
    lines = [ln for ln in pane.splitlines() if ln.strip()]
    return bool(lines) and lines[-1].rstrip().endswith(_HOST_READY_TRAILING_SIGNAL)


# 53s measured live 16.09.2026 (entrypoint 08:05:11, CLI ready 08:06:04) is
# the incident this whole fix responds to. The original PR bounded the wait
# at 45s — under its own motivating measurement, so the exact repeat case
# would still misreport a 502 five seconds before the CLI actually comes up
# (PR #604 review, Befund 2). 75s = 53s + ~40% margin for boot-time jitter,
# not a round-number guess.
_HOST_CLI_READY_TIMEOUT_SECONDS = 75.0

# Host agents whose launchd-managed process is a headless bridge/poll script
# with no interactive tmux pane to become "ready" in the CLI-prompt sense:
# hermes-bridge.py is an HTTP server (readiness = the bridge already has its
# own /restart reachability check, see _restart_hermes_worker_session), and
# grok-bridge.py is a one-shot poll+dispatch process per its own comment in
# _HOST_AGENT_PROCESS_MATCH above ("NO persistent tmux session"). Every other
# host agent (boss, kimi, and every wizard-staged claude/openclaude agent —
# see docker/boss-host/entrypoint.sh, docker/kimi-host/entrypoint.sh,
# backend/templates/host_agent_run.sh.j2) runs the actual CLI inside tmux
# Window 0, so a pgrep hit on the launcher script proves only that the
# *launcher* is alive, not that the CLI inside has finished booting — the
# gap measured live 16.09.2026 (entrypoint at 08:05:11, CLI ready 08:06:04,
# 53s Mission Control had already reported the restart a success).
_HOST_AGENT_HEADLESS_BRIDGE_SLUGS = frozenset({"hermes", "grok"})


def _resolve_host_tmux_target(slug: str) -> tuple[str | None, str]:
    """(-S socket arg or None for the default socket, tmux session name) for
    a host agent's CLI window — same resolution _build_host_upstream_url
    uses for the terminal WS, so the two paths can never disagree about
    where an agent's tmux session lives."""
    if slug in ("boss", "boss-host"):
        return "$HOME/.mc/agents/boss-host/.tmux.sock", "boss-host"
    target = _HOST_AGENT_TMUX_TARGETS.get(slug)
    if target is not None:
        return target["socket"], target["session"]
    return None, slug


async def _wait_for_host_window_ready(
    slug: str,
    *,
    timeout: float = _HOST_CLI_READY_TIMEOUT_SECONDS,
    poll_interval: float = 3.0,
) -> dict[str, str | bool]:
    """Polls a host agent's tmux Window 0 over SSH until a ready glyph shows
    up, bounded by `timeout` — never waits forever (a host agent that never
    boots must still surface as a failed restart, not hang the request).

    A missing tmux server ("no server running on <socket>", exactly the
    error a message delivered into this same window hit live 16.09.2026) is
    treated as "not ready yet", not as a hard error: appending `|| true` to
    the remote command keeps the SSH exit code at 0 so `_ssh_host` returns
    the error text instead of raising, and polling continues. A genuine SSH
    failure (host unreachable, auth broken) still raises immediately from
    `_ssh_host` — that is not this function's problem to retry.
    """
    socket_arg, session = _resolve_host_tmux_target(slug)
    tmux_prefix = f"tmux -S {socket_arg}" if socket_arg else "tmux"
    deadline = time.monotonic() + timeout
    last_reason = "never polled"
    while True:
        pane = await _ssh_host(f"{tmux_prefix} capture-pane -p -t {session}:0 2>&1 || true")
        if _host_pane_looks_ready(pane):
            return {"healthy": True, "reason": f"tmux window ready ({session}:0)"}
        last_reason = pane.strip()[:200] or "empty pane"
        if time.monotonic() >= deadline:
            return {
                "healthy": False,
                "reason": f"timeout after {timeout:.0f}s — window not ready (last: {last_reason!r})",
            }
        await asyncio.sleep(poll_interval)


async def _host_agent_process_restart(agent: Agent) -> dict:
    """Full process-level restart for a host (launchd) agent: orphan sweep +
    atomic kickstart (unload/load fallback) + pgrep-verified success.

    Distinct from _host_agent_lifecycle("restart"), which only kickstarts the
    plist and trusts launchctl's exit code — that path is what let 13 orphaned
    processes accumulate across reloads (2026-08-08 finding) and would report
    "success" on a kickstart that returned I/O error 5 while nothing restarted.

    Hermes special case: the launchd label only covers the hermes-bridge HTTP
    server, not the tmux 'hermes-worker' session the Hermes TUI actually runs
    in (see _restart_hermes_worker_session). Without the extra step below,
    this endpoint would report a clean restart while the TUI silently kept
    running the pre-switch model/runtime.
    """
    slug = agent.slug or agent.name.lower().replace(" ", "-")
    label, pattern = _resolve_host_agent_restart_target(agent)

    if label in _DENYLIST_HOST_LAUNCHD_LABELS:
        raise HTTPException(
            status_code=403,
            detail=(
                f"refusing to restart launchd label {label!r} — retired gateway "
                f"(ADR-039), never managed by Mission Control"
            ),
        )

    orphans_killed = await _sweep_orphan_host_processes(pattern)

    uid_label = f"gui/$(id -u {effective_host_ssh_user()})/{label}"
    kickstart_out = await _ssh_host(f"launchctl kickstart -k {uid_label} 2>&1; echo EXIT:$?")
    kickstart_ok = _launchctl_exit_ok(kickstart_out)

    fallback_out: str | None = None
    if not kickstart_ok:
        plist_path = _host_agent_plist_path(label)
        fallback_out = await _ssh_host(
            f"launchctl unload {plist_path} 2>&1; echo UNLOAD:$?; "
            f"launchctl load -w {plist_path} 2>&1; echo LOAD:$?"
        )

    # Give the fresh process a moment to spawn before verifying.
    await asyncio.sleep(1.0)
    running_pids = _parse_pids(await _ssh_host(_pgrep_command(pattern)))

    if not running_pids:
        detail = f"restart-process for {slug}: no matching process after kickstart ({kickstart_out.strip()[:200]!r})"
        if fallback_out is not None:
            detail += f" and unload/load fallback ({fallback_out.strip()[:200]!r})"
        raise HTTPException(status_code=502, detail=detail)

    # The pgrep hit above only proves the launcher SCRIPT is alive, not that
    # the CLI inside its tmux window can accept keystrokes yet — for a
    # tmux-CLI agent (everything except the headless bridges below) that gap
    # was measured at 53s live (16.09.2026: entrypoint 08:05:11, CLI ready
    # 08:06:04, restart already reported "success" throughout). Wait for the
    # real readiness signal before reporting done, bounded so a launcher that
    # never gets its CLI ready still fails the request instead of hanging.
    readiness: dict[str, str | bool] | None = None
    if slug not in _HOST_AGENT_HEADLESS_BRIDGE_SLUGS:
        readiness = await _wait_for_host_window_ready(slug)
        if not readiness["healthy"]:
            raise HTTPException(
                status_code=502,
                detail=(
                    f"restart-process for {slug}: process running (pids={running_pids}) "
                    f"but CLI never became ready ({readiness['reason']})"
                ),
            )

    worker_restart_output: str | None = None
    if slug == "hermes":
        worker_restart_output = await _restart_hermes_worker_session()

    result = {
        "ok": True,
        "agent": slug,
        "label": label,
        "orphans_killed": orphans_killed,
        "kickstart_output": kickstart_out.strip(),
        "fallback_used": fallback_out is not None,
        "process_running": True,
        "running_pids": running_pids,
    }
    if readiness is not None:
        result["cli_ready"] = True
        result["readiness_reason"] = readiness["reason"]
    if worker_restart_output is not None:
        result["worker_restart_output"] = worker_restart_output
    return result


async def _resolve_host_agent(agent_id: str, session: AsyncSession) -> Agent:
    try:
        agent_uuid = uuid.UUID(agent_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid agent ID")
    agent = await session.get(Agent, agent_uuid)
    if agent is None or agent.agent_runtime != "host":
        raise HTTPException(status_code=404, detail="Host agent not found")
    return agent


@router.post("/host-agents/{agent_id}/restart")
async def restart_host_agent(
    agent_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    agent = await _resolve_host_agent(agent_id, session)
    result = await _host_agent_lifecycle(agent, "restart")
    logger.info("Host-agent restart: %s", agent.name)
    return result


@router.post("/host-agents/{agent_id}/start")
async def start_host_agent(
    agent_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    agent = await _resolve_host_agent(agent_id, session)
    result = await _host_agent_lifecycle(agent, "start")
    logger.info("Host-agent start: %s", agent.name)
    return result


@router.post("/host-agents/{agent_id}/stop")
async def stop_host_agent(
    agent_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    agent = await _resolve_host_agent(agent_id, session)
    result = await _host_agent_lifecycle(agent, "stop")
    logger.info("Host-agent stop: %s", agent.name)
    return result


@router.post("/host-agents/{agent_id}/restart-process")
async def restart_host_agent_process(
    agent_id: str,
    request: Request,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """"Restart process" — orphan sweep + full launchd process restart.

    See _host_agent_process_restart docstring: this is stronger than
    /restart above (plain kickstart). Denies the retired ai.hermes.gateway
    label unconditionally; returns 502 if no process is running afterward.
    """
    agent = await _resolve_host_agent(agent_id, session)
    # The restart below is docker/launchd work measured in tens of seconds —
    # no DB involved. Release the connection instead of holding the
    # resolution transaction across it (guard warning "transaction held
    # across a non-DB await", watchdog #594).
    await release_session(session, route=request.url.path)
    result = await _host_agent_process_restart(agent)
    logger.info("Host-agent process restart: %s (orphans killed: %s)", agent.name, result["orphans_killed"])
    return result


# ── Container Lifecycle (Start/Stop/Restart) ─────────────────────────────────

def _deferred_http(exc: docker_gateway.DockerDeferred) -> HTTPException:
    """An update drain refused a container change — try again after it."""
    return HTTPException(status_code=503, detail=str(exc))


async def _docker_action(action: str, container_name: str, timeout: int = 30):
    """Runs docker start|stop|restart|inspect on a container."""
    try:
        proc = await docker_gateway.create_subprocess(
            [action, container_name],
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except docker_gateway.DockerDeferred as exc:
        raise _deferred_http(exc) from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(status_code=504, detail=f"docker {action} timed out")
    if proc.returncode != 0:
        raise HTTPException(
            status_code=500,
            detail=f"docker {action} fehlgeschlagen: {stderr.decode()}",
        )
    return stdout.decode().strip()


def _container_name_for(agent: Agent) -> str:
    return f"mc-agent-{agent.name.lower().replace(' ', '-')}"


async def _get_container_state(container_name: str) -> str:
    """Returns a container's state: running, exited, not-found."""
    proc = await asyncio.create_subprocess_exec(
        "docker", "container", "inspect", "-f", "{{.State.Status}}", container_name,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=5)
    except asyncio.TimeoutError:
        proc.kill()
        return "unknown"
    if proc.returncode != 0:
        return "not-found"
    return stdout.decode().strip() or "unknown"


@router.post("/agents/{agent_id}/restart")
async def restart_agent_container(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Restart the agent's Docker container."""
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    container_name = _container_name_for(agent)
    await _docker_action("restart", container_name, timeout=30)
    logger.info("Container restarted: %s (agent=%s)", container_name, agent_id)
    return {"ok": True, "container": container_name, "state": "running"}


async def _create_agent_container(agent: Agent) -> dict[str, str]:
    """Create an agent's container from the compose file.

    A freshly created agent has no container yet: ``POST /agents`` writes
    the DB row, ``POST /provision`` the files and the compose service — the
    container itself used to appear only at the next ``start-all.sh``. We
    take the same path as force-recreate (``docker compose up -d``), which
    creates a missing container along the way.
    """
    from app.services.docker_agent_sync import restart_docker_agent_container

    result = await asyncio.to_thread(
        restart_docker_agent_container, agent, force_recreate=True
    )
    status = result.get("status", "")
    if status.startswith("error"):
        raise HTTPException(
            status_code=500,
            detail=f"Container konnte nicht erzeugt werden: {status}",
        )
    return result


async def _start_sealed_place(session: AsyncSession, agent: Agent) -> dict:
    """ADR-110 PR 5: a sealed place starts only provisioned, only on a
    harness with a tool allow-list, and only as its rendered sealed service
    — then the outside check runs (a violation stops it again)."""
    from app.services import sealed_places

    problems = await sealed_places.place_problems(session, agent)
    if problems:
        raise HTTPException(status_code=422, detail="; ".join(problems))
    if agent.provision_status != "provisioned":
        raise HTTPException(status_code=409, detail="Provision the sealed place first")
    result = await asyncio.to_thread(sealed_places.start, agent)
    if not result["ok"]:
        raise HTTPException(
            status_code=502,
            detail=f"sealed place did not start sealed ({result['step']}: {', '.join(result['violations']) or 'failed'})",
        )
    return {"ok": True, "container": f"mc-sealed-{agent.slug}", "state": "running"}


@router.post("/agents/{agent_id}/start")
async def start_agent_container(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Start the agent's Docker container — creating it first if it is missing."""
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if agent.sealed:
        return await _start_sealed_place(session, agent)
    container_name = _container_name_for(agent)
    if await _get_container_state(container_name) == "not-found":
        await _create_agent_container(agent)
        logger.info("Container created + started: %s (agent=%s)", container_name, agent_id)
        return {"ok": True, "container": container_name, "state": "running", "created": True}
    await _docker_action("start", container_name, timeout=30)
    logger.info("Container started: %s (agent=%s)", container_name, agent_id)
    return {"ok": True, "container": container_name, "state": "running"}


@router.post("/agents/{agent_id}/stop")
async def stop_agent_container(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Stop the agent's running Docker container."""
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")
    if agent.sealed:
        from app.services import sealed_places

        result = await asyncio.to_thread(sealed_places.stop, agent)
        return {"ok": result["ok"], "container": f"mc-sealed-{agent.slug}", "state": "exited"}
    container_name = _container_name_for(agent)
    await _docker_action("stop", container_name, timeout=30)
    logger.info("Container stopped: %s (agent=%s)", container_name, agent_id)
    return {"ok": True, "container": container_name, "state": "exited"}


# ── Container Force-Recreate (Image Update Without a Full Stack Restart) ─────
#
# Use case (2026-05-12 Sparky session): the operator ran `scripts/build-agent-images.sh`,
# but running containers keep using the old image version (with the live-copied
# mc CLI). To pull the new image, the container has to be recreated — which
# previously only worked via the shell.
#
# Difference from /agents/{id}/restart:
#   restart  = `docker restart` (~5s)  — same container, old code/image
#   recreate = `docker compose up -d --force-recreate <svc>` (~30-90s)
#              — new container from the CURRENT image, volumes/env remounted
#
# Guard: blocked if the agent is currently working on a task (current_task_id).
# Bypass with ?force=true — e.g. when a task is stuck and recreating the
# container is the fix.

@router.post("/agents/{agent_id}/force-recreate")
async def force_recreate_agent_container(
    agent_id: uuid.UUID,
    force: bool = False,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Completely recreate the agent's Docker container (pulls the new image).

    Args:
        force: True skips the busy check (agent is working on a task).
               Default False → 409 if busy.

    Returns: {"ok", "container", "state", "duration_seconds"}
    Raises: 404 (agent), 409 (busy), 504 (timeout), 500 (compose error)
    """
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    if agent.current_task_id and not force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Agent bearbeitet gerade Task {agent.current_task_id}. "
                "Force-Recreate wuerde den Run abbrechen. Mit ?force=true bypassen "
                "oder warten bis der Task done/failed ist."
            ),
        )

    container_name = _container_name_for(agent)
    service_name = container_name  # docker-compose.agents.yml: service_name == container_name

    # HOME_HOST = host-side $HOME (e.g. /Users/<login>), set in
    # docker-compose.yml backend.environment. docker compose substitutes
    # ${HOME} from the caller's env into the volume paths. In the backend
    # container HOME=/home/mcuser → wrong mount path. We have to force HOME
    # explicitly to the host HOME so volume mounts hit the same path as
    # start-all.sh.
    # Bug 2026-05-12: without this fix Sparky landed on
    # ${HOME_HOST}/Workspace/.mc/... instead of ${HOME_HOST}/.mc/...
    # Pattern taken from docker_agent_sync.py:522-529.
    host_home = os.environ.get("HOME_HOST", os.path.expanduser("~"))
    # Repo root from MC_REPO_PATH (settings) — checkout may have any name.
    repo_root = Path(settings.mc_repo_path)
    compose_main = repo_root / "docker-compose.yml"
    compose_agents = repo_root / "docker" / "docker-compose.agents.yml"
    env_main = repo_root / ".env"
    env_agents = repo_root / "docker" / ".env.agents"
    env_shared = repo_root / "docker" / ".env.shared"

    # Same preflight as the runtime-switch path: an unreadable compose file
    # (stale Docker Desktop bind mount) or a missing agents file produces an
    # opaque compose error that says nothing about the actual fix.
    from app.services.docker_agent_sync import COMPOSE_PROJECT_NAME, compose_preflight_error

    preflight = compose_preflight_error(compose_main, compose_agents)
    if preflight:
        raise HTTPException(status_code=503, detail=preflight)

    # Disk space preflight — the same check as in the runtime switch path
    # (docker_agent_sync.restart_docker_agent_container). A recreate builds
    # nothing but takes a writable layer; on a full disk it fails with the
    # raw "no space left on device" that made the 2026-09-16 incident
    # undiagnosable. 507 (Insufficient Storage) is the exact answer here:
    # 503 would be "temporarily unavailable", but the space will not come
    # back by itself.
    from app.services.disk_preflight import build_preflight_error as disk_build_preflight_error

    disk_error = disk_build_preflight_error()
    if disk_error:
        logger.error("force-recreate aborted — %s", disk_error)
        raise HTTPException(status_code=507, detail=disk_error)

    # Multiple --env-file flags: agents-compose references ${MC_TOKEN_*},
    # ${OPENAI_API_KEY_*} etc. — without .env.agents these are all empty and
    # the agent comes up without a token (mc CLI: 'MC_AGENT_TOKEN missing').
    compose_args: list[str] = ["compose", "-p", COMPOSE_PROJECT_NAME]
    for env_file in (env_main, env_agents, env_shared):
        if env_file.is_file():
            compose_args.extend(["--env-file", str(env_file)])
    compose_args.extend([
        "-f", str(compose_main),
        "-f", str(compose_agents),
        "up", "-d", "--force-recreate", "--no-deps",
        service_name,
    ])

    run_env = dict(os.environ)
    run_env["HOME"] = host_home

    started_at = time.monotonic()
    try:
        proc = await docker_gateway.create_subprocess(
            compose_args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=run_env,
        )
    except docker_gateway.DockerDeferred as exc:
        raise _deferred_http(exc) from exc
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=180)
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(status_code=504, detail="docker compose up timed out after 180s")
    duration = round(time.monotonic() - started_at, 1)

    if proc.returncode != 0:
        err = stderr.decode(errors="replace")[:500]
        logger.error("force-recreate failed: agent=%s container=%s err=%s", agent_id, container_name, err)
        raise HTTPException(status_code=500, detail=f"docker compose up fehlgeschlagen: {err}")

    state = await _get_container_state(container_name)
    logger.info(
        "Container force-recreated: %s (agent=%s, duration=%.1fs, state=%s)",
        container_name, agent_id, duration, state,
    )
    return {
        "ok": True,
        "container": container_name,
        "state": state,
        "duration_seconds": duration,
    }


# ── Local Memory Files (Claude Local Memory Inside Agent Container) ──────────
#
# Use case (2026-05-12): Sparky had toxic memories in
# /home/agent/.claude/projects/-home-agent/memory/team/*.md that pushed it
# towards python-urllib instead of the mc CLI. MC didn't know about them
# (they're in the container, not the DB), so the operator had to delete them
# via `docker exec rm`. This endpoint makes that possible from the UI.

_LOCAL_MEMORY_DIR = "/home/agent/.claude/projects/-home-agent/memory/team"


def _validate_local_memory_filename(filename: str) -> None:
    """Path traversal protection: only .md files, no slash, no dot prefix."""
    if not filename or "/" in filename or "\\" in filename or ".." in filename:
        raise HTTPException(status_code=400, detail="Ungueltiger Dateiname")
    if not filename.endswith(".md"):
        raise HTTPException(status_code=400, detail="Nur .md-Dateien erlaubt")
    if filename.startswith("."):
        raise HTTPException(status_code=400, detail="Hidden Files nicht erlaubt")


async def _container_exec(container_name: str, *cmd: str, timeout: int = 10) -> tuple[int, str, str]:
    """docker exec <container> <cmd...>. Returns (rc, stdout, stderr).

    Note: NO -T flag — that's a docker-compose flag, not docker-cli.
    With -T, docker-cli fails with 'unknown shorthand flag T' (verified
    2026-05-12 in the backend container).
    """
    proc = await asyncio.create_subprocess_exec(
        "docker", "exec", container_name, *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(status_code=504, detail=f"docker exec {' '.join(cmd)} timed out")
    return proc.returncode, stdout.decode(errors="replace"), stderr.decode(errors="replace")


@router.get("/agents/{agent_id}/local-memory")
async def list_local_memory(
    agent_id: uuid.UUID,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Lists the .md memory files in the agent container.

    Returns: {"directory", "files": [{"name", "size", "content"}]}
    Files: only *.md in _LOCAL_MEMORY_DIR. Hidden files + subdirs ignored.
    Content is included up to 50KB per file (larger files are truncated with a note).
    """
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    container_name = _container_name_for(agent)
    state = await _get_container_state(container_name)
    if state != "running":
        return {"directory": _LOCAL_MEMORY_DIR, "files": [], "container_state": state}

    rc, stdout, _ = await _container_exec(
        container_name, "sh", "-c",
        f"ls -1 {_LOCAL_MEMORY_DIR}/*.md 2>/dev/null || true",
    )
    if rc != 0:
        return {"directory": _LOCAL_MEMORY_DIR, "files": [], "container_state": state}

    files = []
    for path in stdout.strip().splitlines():
        if not path.strip():
            continue
        name = path.rsplit("/", 1)[-1]
        if name.startswith(".") or not name.endswith(".md"):
            continue
        # Read content (max 50KB)
        rc2, content, _ = await _container_exec(
            container_name, "sh", "-c",
            f"head -c 51200 {path}",
        )
        truncated = False
        if rc2 == 0:
            rc3, size_str, _ = await _container_exec(
                container_name, "sh", "-c", f"wc -c < {path}",
            )
            size = int(size_str.strip()) if rc3 == 0 and size_str.strip().isdigit() else len(content)
            if size > 51200:
                truncated = True
        else:
            content = ""
            size = 0
        files.append({
            "name": name,
            "size": size,
            "content": content,
            "truncated": truncated,
        })

    return {"directory": _LOCAL_MEMORY_DIR, "files": files, "container_state": state}


@router.delete("/agents/{agent_id}/local-memory/{filename}")
async def delete_local_memory(
    agent_id: uuid.UUID,
    filename: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Deletes a single .md memory file in the agent container.

    MEMORY.md (the index) is also updated: lines referencing the deleted file
    are removed via sed. If MEMORY.md itself is deleted, it's left untouched
    (the agent would then generate a new one).
    """
    _validate_local_memory_filename(filename)
    agent = await session.get(Agent, agent_id)
    if agent is None:
        raise HTTPException(status_code=404, detail="Agent not found")

    container_name = _container_name_for(agent)
    state = await _get_container_state(container_name)
    if state != "running":
        raise HTTPException(
            status_code=409,
            detail=f"Container {container_name} ist nicht running (state: {state})",
        )

    file_path = f"{_LOCAL_MEMORY_DIR}/{filename}"
    rc, _, stderr = await _container_exec(
        container_name, "sh", "-c",
        f"test -f {file_path} && rm -v {file_path}",
    )
    if rc != 0:
        raise HTTPException(
            status_code=404,
            detail=f"Datei {filename} nicht gefunden in {_LOCAL_MEMORY_DIR}",
        )

    # Update the MEMORY.md index — remove lines with the deleted filename.
    # Simple grep -v instead of sed, because filename could contain special chars.
    # We do NOT delete MEMORY.md itself if filename == MEMORY.md.
    if filename != "MEMORY.md":
        # grep -v exit code: 0 = matches found and excluded (output >0 lines)
        #                    1 = ALL lines matched (output 0 lines — also valid!)
        #                    2 = real error
        # We accept 0+1 as success → || [ "$?" = "1" ]. Then mv if tmp exists.
        await _container_exec(
            container_name, "sh", "-c",
            f"if [ -f {_LOCAL_MEMORY_DIR}/MEMORY.md ]; then "
            f"  grep -v '{filename}' {_LOCAL_MEMORY_DIR}/MEMORY.md > {_LOCAL_MEMORY_DIR}/MEMORY.md.tmp; "
            f"  rc=$?; "
            f"  if [ $rc -le 1 ] && [ -f {_LOCAL_MEMORY_DIR}/MEMORY.md.tmp ]; then "
            f"    mv {_LOCAL_MEMORY_DIR}/MEMORY.md.tmp {_LOCAL_MEMORY_DIR}/MEMORY.md; "
            f"  else "
            f"    rm -f {_LOCAL_MEMORY_DIR}/MEMORY.md.tmp; "
            f"  fi; "
            f"fi",
        )

    logger.info("Local memory deleted: %s (agent=%s)", filename, agent_id)
    return {"ok": True, "deleted": filename}
