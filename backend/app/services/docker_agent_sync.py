"""
Docker Agent File Sync — renders MC config files from the Jinja2 templates,
syncs them into the DB AND writes them into the claude-config bind mount.

See ADR-006 (single source of truth: templates -> DB -> files).

For Docker V2 agents, this is the transport mechanism between MC and the
openclaude subprocess in the container. The files are written to
$HOME_HOST/.mc/agents/{slug}/claude-config/ and are visible in the
container under /home/agent/.claude/ (via docker-compose volume mount).

The container's entrypoint.sh reads SOUL.md and passes it as
--append-system-prompt to openclaude. TOOLS.md/HEARTBEAT.md/USER.md/
MEMORY.md are available in the same dir and can be referenced by the LLM.

IMPORTANT regarding DB consistency:
So that the UI (GET /agents/{id}/config reads agent.soul_md/...) and
the agent (reads the *.md files in the container) ALWAYS see the same thing,
this function writes on every run:
  Template -> DB field -> File

This guarantees UI and agent stay in sync after every sync-config call.
Consequence: direct UI edits to agent.soul_md get overwritten on the next
sync. Changes must be made in the TEMPLATE (see mc-agent-soul-edit).

Exceptions:
- TOOLS.md comes from agent.tools_md (filled by tools_md_builder with raw_token).
  Not overwritten here — only mirrored into the file.
- MEMORY.md is maintained by the agent itself (knowledge updates). Initially
  from the template, afterwards respects agent updates (not overwritten when DB is populated).
"""
import logging
import os
import subprocess
from pathlib import Path

from app.config import settings

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.agent import Agent
from app.models.runtime import Runtime
from app.services import docker_gateway
from app.services.disk_preflight import build_preflight_error as disk_build_preflight_error
from app.services.template_renderer import build_agent_context, render_agent_file

logger = logging.getLogger("mc.docker_agent_sync")

# Host path from the backend container context (bind-mounted via docker-compose).
# HOME_HOST is set explicitly in the backend container (=host $HOME, e.g.
# /Users/<login>); HOME only gives the container's own home (/home/mcuser)
# and would be wrong.
_HOME_HOST = os.environ.get("HOME_HOST", os.path.expanduser("~"))
AGENTS_DIR = Path(_HOME_HOST) / ".mc" / "agents"

# The compose project name EVERY `docker compose` call in this stack must
# pass explicitly (`-p mission-control`). Without it compose derives the
# project from the compose files' directory (settings.mc_repo_path — "the
# checkout may have any folder name") and does not recognise the running
# mc-agent-* containers as its own; `up -d --force-recreate` then tries to
# CREATE the service and dies with "Conflict. The container name
# "/mc-agent-<slug>" is already in use" while the old container keeps
# running the old image (incident 2026-09-17: harness switch to omp
# reported success, chat showed a black terminal, failure only a WARNING).
# The name is not free choice: docker-compose.yml pins the default network
# to `name: mission-control_default` and the deploy path plus docs
# (ADR-083, scripts/stt-server/README.md) invoke with the same literal.
# This constant is the code-side carrier of that convention. It is NOT the
# only compose build site — backend/tests/test_compose_project_flag.py walks
# every `docker compose` argv in backend/ and fails when a site skips `-p`,
# so a second call site cannot silently repeat the incident.
COMPOSE_PROJECT_NAME = "mission-control"


def write_reference_docs(config_dir: Path, context: dict) -> dict[str, str]:
    """Writes docs/INDEX.md + docs/<topic>.md into an agent's claude-config.

    Shared by both sync_docker_agent_files and sync_host_agent_files (context
    economy Stage 1 — L2 reference docs, additive only). Always overwrites
    (template-owned, like SOUL.md) — filters topics by the agent's role
    against agent_doc_constants.DOC_TOPICS[topic].audience.

    Args:
        config_dir: the agent's claude-config directory (docs/ is created
            under it).
        context: the Jinja2 context from build_agent_context — only "role"
            and "is_board_lead" are used for the audience filter, the rest
            is passed through to generate_reference_docs.

    Returns: per-file status dict, same shape/convention as the other sync
        steps ("written" / "error: msg" / "_error: msg").
    """
    from app.agent_doc_constants import DOC_TOPICS
    from app.services.reference_docs_builder import (
        generate_docs_index,
        generate_reference_docs,
    )

    role = context.get("role") or "developer"
    is_board_lead = bool(context.get("is_board_lead"))

    all_docs = generate_reference_docs(context)
    selected: dict[str, str] = {}
    for topic, spec in DOC_TOPICS.items():
        if topic not in all_docs:
            continue
        audience = spec.audience
        if audience == "all":
            include = True
        else:
            roles = audience if isinstance(audience, (tuple, list, set)) else (audience,)
            include = role in roles or (is_board_lead and "lead" in roles)
        if include:
            selected[topic] = all_docs[topic]

    docs_dir = config_dir / "docs"
    results: dict[str, str] = {}
    try:
        docs_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        return {"_error": f"cannot create docs dir {docs_dir}: {e}"}

    try:
        (docs_dir / "INDEX.md").write_text(generate_docs_index(selected), encoding="utf-8")
        results["docs/INDEX.md"] = "written"
    except Exception as e:
        logger.error("write_reference_docs: INDEX.md: %s", e)
        results["docs/INDEX.md"] = f"error: {e}"

    for topic, content in selected.items():
        try:
            (docs_dir / f"{topic}.md").write_text(content, encoding="utf-8")
            results[f"docs/{topic}.md"] = "written"
        except Exception as e:
            logger.error("write_reference_docs: %s.md: %s", topic, e)
            results[f"docs/{topic}.md"] = f"error: {e}"

    return results


def write_operating_card(config_dir: Path, agent: Agent, context: dict) -> dict[str, str]:
    """Writes or removes claude-config/CARD.md based on agent.use_operating_card.

    Context-economy Stage 2 (Migration 0151, pilot: Sparky). CARD.md is
    template-owned like SOUL.md: overwritten unconditionally when the flag
    is on. When the flag is off, any existing CARD.md is deleted so the
    rollback is clean (consumers fall back to SOUL.md purely by the file's
    absence — no separate config flag to keep in sync on their side).

    Shared by both sync_docker_agent_files and sync_host_agent_files.
    """
    card_path = config_dir / "CARD.md"
    if not getattr(agent, "use_operating_card", False):
        try:
            card_path.unlink(missing_ok=True)
            return {"CARD.md": "removed (use_operating_card=false)"}
        except OSError as e:
            logger.error("write_operating_card(%s): remove failed: %s", agent.name, e)
            return {"CARD.md": f"error removing: {e}"}
    try:
        content = render_agent_file("CARD.md.j2", context)
        card_path.write_text(content, encoding="utf-8")
        return {"CARD.md": f"written ({len(content.encode('utf-8'))} bytes)"}
    except Exception as e:
        logger.error("write_operating_card(%s): render/write failed: %s", agent.name, e)
        return {"CARD.md": f"error: {e}"}


HOST_LAUNCHER_TEMPLATE = "start-agent.sh.j2"


def render_host_launcher_script(agent: Agent) -> dict[str, str]:
    """Generates ``start-claude.sh`` for native-claude host agents (Boss
    today) from ``agent.workspace_path`` — the exact same DB field
    :func:`sync_host_agent_files` uses to write SOUL.md/CARD.md.

    Fixes a 3-month drift (found 2026-07-28): docker/boss-host/start-claude.sh
    hardcoded ``CONFIG_DIR=~/.mc/agents/boss-host/claude-config``, while sync
    wrote to ``agent.workspace_path/claude-config``
    (``~/.mc/workspaces/boss``). Boss kept reading a stale (29 Apr)
    System-Prompt while every sync-config "succeeded" writing a file nobody
    read. Deriving CONFIG_DIR from ``agent.workspace_path`` at render time
    makes the two locations structurally unable to diverge again.

    Only applies to ``harness == "claude"`` — the only launcher pattern that
    needs this native-binary wrapper (``--append-system-prompt`` +
    ``--strict-mcp-config``) today. Hermes runs a Python MCP bridge started
    directly by launchd (``ai.hermes.gateway`` / ``com.mc.hermes-bridge``,
    verified live 2026-07-28 — no ``start-claude.sh``-style script anywhere
    under ``~/.mc``), so any other harness value is a clean no-op.

    The rendered script is written to the conventional legacy launcher
    directory ``AGENTS_DIR/{slug}-host/`` (documented in cli_terminal.py /
    this module's docstrings as the on-disk convention for native-claude
    host agents) — independent of ``agent.workspace_path``, which only holds
    the claude-config bind. An existing script at that path is backed up to
    ``start-claude.sh.bak`` before being overwritten (mirrors
    compose_renderer.write_compose_agents' backup-before-write pattern).

    Returns a per-file status dict in the same shape as
    :func:`sync_host_agent_files` (``{"start-claude.sh": "..."}`` /
    ``{"_error": "..."}`` / ``{"_skipped": "..."}``).
    """
    if getattr(agent, "agent_runtime", None) != "host":
        return {"_skipped": "non-host runtime"}
    if getattr(agent, "harness", None) != "claude":
        return {"_skipped": f"harness={agent.harness!r} does not use the native-claude launcher"}
    if not agent.workspace_path:
        msg = f"host agent {agent.name} has no workspace_path set — cannot generate launcher"
        logger.error("render_host_launcher_script(%s): %s", agent.name, msg)
        return {"_error": msg}

    slug = _agent_slug(agent)
    launcher_dir = AGENTS_DIR / f"{slug}-host"
    try:
        launcher_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        msg = f"cannot create launcher dir {launcher_dir}: {e}"
        logger.error("render_host_launcher_script(%s): %s", agent.name, msg)
        return {"_error": msg}

    config_dir = str(Path(agent.workspace_path) / "claude-config")
    env_file = str(launcher_dir / "agent.env")

    try:
        rendered = render_agent_file(
            HOST_LAUNCHER_TEMPLATE,
            {
                "slug": slug,
                "config_dir": config_dir,
                "env_file": env_file,
            },
        )
    except Exception as e:
        logger.error("render_host_launcher_script(%s) render error: %s", agent.name, e)
        return {"_error": f"template render failed: {e}"}

    target = launcher_dir / "start-claude.sh"
    bak = target.with_suffix(target.suffix + ".bak")
    tmp = target.with_suffix(target.suffix + ".tmp")
    try:
        if target.exists():
            bak.write_text(target.read_text(encoding="utf-8"), encoding="utf-8")
        tmp.write_text(rendered, encoding="utf-8")
        os.replace(tmp, target)
        os.chmod(target, 0o755)
    except OSError as e:
        msg = f"cannot write launcher {target}: {e}"
        logger.error("render_host_launcher_script(%s): %s", agent.name, msg)
        return {"_error": msg}

    logger.info("render_host_launcher_script(%s) -> wrote %s (%d bytes)", agent.name, target, len(rendered))
    return {"start-claude.sh": f"written ({len(rendered)} bytes)"}


def _agent_slug(agent: Agent) -> str:
    """Slug used to look up the agent directory.

    Convention (from cli-bridge.py): lowercase, spaces replaced by '-',
    no special characters. We use the name as the base.
    """
    return agent.name.lower().replace(" ", "-")


def _sanitize_env_val(value: str) -> str:
    """Strip CR and LF characters from a value before writing it to an .env file.

    Defense-in-depth against newline injection: a runtime.endpoint or
    model_identifier containing \\n / \\r would split into multiple env-file
    lines, potentially overriding subsequent keys (e.g. OPENAI_API_KEY).
    Only admins create runtimes today, so exploitability is low — but the
    pattern is dangerous if multi-tenancy or automated runtime creation is
    added later.

    Raises ValueError if the sanitized value differs from the input, so callers
    learn that an unsafe value was attempted (logged, not silently swallowed).
    """
    cleaned = value.replace("\r", "").replace("\n", "")
    if cleaned != value:
        raise ValueError(
            f"env value contains newline characters — injection rejected: {value!r}"
        )
    return cleaned


async def sync_docker_agent_files(
    session: AsyncSession,
    agent: Agent,
) -> dict[str, str]:
    """Renders templates, writes to the DB, and to the claude-config bind mount.

    Flow per file (Template -> DB -> File):
      1. Render the template from backend/templates/ with the agent context
      2. Update agent.<field> in the DB
      3. Write the file in the claude-config directory
      4. session.commit() at the end

    Args:
        session: DB session (used for the team query and commit).
        agent: The agent whose files should be synced.

    Returns:
        dict of filename -> status. status is one of:
        - "written"          (file + DB succeeded)
        - "respected (agent-managed)" (memory: present, not overwritten)
        - "skipped (empty)"  (source empty)
        - "error: msg"       (exception while rendering or writing)
        - "_error: msg"      (global error, e.g. directory not found)
        - "_skipped: host runtime" (agent is host runtime, no Docker sync needed)
    """
    # Host agents (e.g. Boss) manage their own claude-config under
    # ~/.mc/agents/{slug}-host/, not the container path. Skip Docker sync
    # so the host Boss doesn't get its own config overwritten.
    if getattr(agent, "agent_runtime", None) == "host":
        logger.debug(
            "Skipping host agent %s (runtime=%s)", agent.name, agent.agent_runtime
        )
        return {"_skipped": "host runtime"}

    slug = _agent_slug(agent)
    claude_config_dir = AGENTS_DIR / slug / "claude-config"

    if not claude_config_dir.exists():
        msg = f"claude-config dir not found: {claude_config_dir}"
        logger.warning("sync_docker_agent_files(%s): %s", agent.name, msg)
        return {"_error": msg}

    # Team context: other agents on the same board (for Jinja2 team list)
    agents_on_board: list[Agent] = []
    if agent.board_id:
        result = await session.exec(
            select(Agent).where(Agent.board_id == agent.board_id)
        )
        agents_on_board = list(result.all())

    context = build_agent_context(
        agent,
        board_id=str(agent.board_id) if agent.board_id else None,
        agents_on_board=agents_on_board,
    )

    results: dict[str, str] = {}

    # 1. SOUL.md: Template -> DB -> File (always overwrite)
    #    Orchestrated by MC, the operator edits via the template.
    #    HEARTBEAT.md removed in migration 0125 — was rendered but never read
    #    by agents (only SOUL.md is injected via --append-system-prompt).
    for filename, template_name, db_field in [
        ("SOUL.md", "SOUL.md.j2", "soul_md"),
    ]:
        try:
            content = render_agent_file(template_name, context)
            setattr(agent, db_field, content)  # DB-Update
            (claude_config_dir / filename).write_text(content, encoding="utf-8")
            results[filename] = "written"
        except Exception as e:
            logger.error("sync_docker_agent_files(%s) %s: %s", agent.name, filename, e)
            results[filename] = f"error: {e}"

    # 2. USER.md: no DB field, always from template (operator persona)
    try:
        user_md = render_agent_file("USER.md.j2", context)
        (claude_config_dir / "USER.md").write_text(user_md, encoding="utf-8")
        results["USER.md"] = "written (template-only, no DB field)"
    except Exception as e:
        logger.error("sync_docker_agent_files(%s) USER.md: %s", agent.name, e)
        results["USER.md"] = f"error: {e}"

    # 3. MEMORY.md: agent-managed. Initially from template when DB is empty,
    #    otherwise respect agent updates (knowledge grows over time).
    if not agent.memory_md:
        try:
            content = render_agent_file("MEMORY.md.j2", context)
            agent.memory_md = content
        except Exception as e:
            logger.error("sync_docker_agent_files(%s) MEMORY.md render: %s", agent.name, e)
            results["MEMORY.md"] = f"error rendering: {e}"
    if agent.memory_md:
        try:
            (claude_config_dir / "MEMORY.md").write_text(agent.memory_md, encoding="utf-8")
            results.setdefault("MEMORY.md", "written (initial from template)" if not results.get("MEMORY.md") else results["MEMORY.md"])
            if "MEMORY.md" not in results:
                results["MEMORY.md"] = "respected (agent-managed)"
        except Exception as e:
            results["MEMORY.md"] = f"error writing: {e}"

    # 4. TOOLS.md: from agent.tools_md (filled by tools_md_builder with raw_token).
    #    Not overwritten here — only mirrored into the file.
    if agent.tools_md:
        try:
            (claude_config_dir / "TOOLS.md").write_text(agent.tools_md, encoding="utf-8")
            results["TOOLS.md"] = "written (from DB)"
        except Exception as e:
            logger.error("sync_docker_agent_files(%s) TOOLS.md: %s", agent.name, e)
            results["TOOLS.md"] = f"error: {e}"
    else:
        results["TOOLS.md"] = "skipped (empty in DB — run reset-token)"

    # 4b. docs/ — L2 reference docs (context economy Stage 1, additive).
    try:
        results.update(write_reference_docs(claude_config_dir, context))
    except Exception as e:
        logger.error("sync_docker_agent_files(%s) docs/: %s", agent.name, e)
        results["docs/_error"] = f"error: {e}"

    # 4c. CARD.md — L1 Operating Card (context economy Stage 2, opt-in).
    try:
        results.update(write_operating_card(claude_config_dir, agent, context))
    except Exception as e:
        logger.error("sync_docker_agent_files(%s) CARD.md: %s", agent.name, e)
        results["CARD.md"] = f"error: {e}"

    # 5. Runtime config (settings.json + .env) — rendered depending on runtime.
    #
    # Two paths:
    #   - anthropic-claude-* runtime: writes `model` into settings.json;
    #     no .env file (claude-code uses CLAUDE_CODE_OAUTH_TOKEN from the
    #     bootstrap response, no shim).
    #   - all other cli-bridge runtimes (ollama-cloud, qwen-coder-lms,
    #     vllm): OPENAI_BASE_URL / OPENAI_MODEL / OPENAI_API_KEY in .env
    #     (openclaude reads them via start-claude.sh).
    #
    # settings.json is always updated (if already present — full re-render
    # via plugin_manager.sync_agent_plugins_to_disk, see below).
    runtime: Runtime | None = None
    if agent.runtime_id:
        runtime = await session.get(Runtime, agent.runtime_id)

    from app.services.harness_compat import runtime_protocol, settings_extras_for
    # ADR-084: the hooks/statusLine pair is a capability-matrix decision —
    # claude always, openclaude per bound runtime's protocol, others never.
    # `runtime.enabled` stays a separate gate (a disabled runtime renders no
    # extras regardless of harness). Legacy rows without a harness keep the
    # old protocol signal. The .env OPENAI-shim gate below stays
    # protocol-based (`is_anthropic`): it decides auth material, not
    # settings.json extras, and must not flip with the matrix.
    is_anthropic = bool(
        runtime and runtime.enabled and runtime_protocol(runtime) == "anthropic"
    )
    render_extras = (
        settings_extras_for(getattr(agent, "harness", None), runtime)
        if getattr(agent, "harness", None)
        else is_anthropic
    )

    # Sync settings.json — Bug 5 permanent fix (2026-05-13).
    #
    # Before: only the `model` field was merged into an existing settings.json.
    # Result: `systemPrompt` drifted away from `agent.soul_md` as soon as the DB
    # was populated, after the file had initially been created empty. Sparky +
    # FreeCode ran for weeks with systemPrompt="" -> no identity, no
    # MC tool awareness, scope creep.
    #
    # Now: when settings.json exists + runtime is active + soul_md is plausible,
    # we delegate the complete render to
    # plugin_manager.sync_agent_plugins_to_disk(). That's the single-source-
    # of-truth path (ADR-006): template `cli_agent_settings.json.j2` + DB state
    # -> file. Writes parent settings.json + claude-config mirror +
    # installed_plugins.json + known_marketplaces.json + statusline-mc.sh
    # (claude harness only) — all consistent.
    #
    # Self-check: if soul_md < 1000 characters, the DB row is probably
    # incomplete (freshly seeded, template fail). In that case do NOT
    # render -- otherwise a possibly already correctly filled settings.json
    # would get overwritten with an empty systemPrompt (exactly the bug mode).
    settings_path = claude_config_dir / "settings.json"
    soul_len = len(agent.soul_md or "")
    if not settings_path.exists():
        results["settings.json"] = "skipped (file does not exist — provision first)"
    elif not (runtime and runtime.enabled and runtime.model_identifier):
        results["settings.json"] = "unchanged (no runtime or no model_identifier)"
    elif soul_len < 1000:
        logger.warning(
            "sync_docker_agent_files(%s): soul_md too short (%d chars) — "
            "skipping settings.json render to avoid overwriting with empty "
            "systemPrompt. Check that the SOUL.md template rendered correctly.",
            agent.name,
            soul_len,
        )
        results["settings.json"] = (
            f"skipped (soul_md too short: {soul_len} chars)"
        )
    else:
        try:
            from app.services.plugin_manager import sync_agent_plugins_to_disk

            written = sync_agent_plugins_to_disk(
                slug,
                agent.soul_md,
                runtime.model_identifier,
                agent.cli_plugins,
                # W2.1 turn-signal hooks + the statusLine hook follow the
                # ADR-084 capability matrix — claude always, openclaude per
                # bound runtime's protocol, others never (legacy rows: the
                # old protocol signal, see render_extras above).
                turn_signal_hooks=render_extras,
                status_line=render_extras,
            )
            if written.get("settings.json"):
                results["settings.json"] = (
                    f"written (full render from template, model={runtime.model_identifier})"
                )
                if getattr(written, "library_missing", False):
                    from app.services.plugin_manager import PLUGIN_LIBRARY_MISSING_NOTE
                    results["settings.json"] += f"; {PLUGIN_LIBRARY_MISSING_NOTE}"
            else:
                results["settings.json"] = (
                    "error: sync_agent_plugins_to_disk reported failure"
                )
            if getattr(written, "refused", None):
                results["plugins"] = f"error: plugin folders not synced: {written.refused}"
        except Exception as e:
            logger.error(
                "sync_docker_agent_files(%s) settings.json: %s", agent.name, e
            )
            results["settings.json"] = f"error: {e}"

    # Phase 3 — Claude-Process Recycler kill-switch (MEM-01).
    # Two-tier resolution: per-agent agent.recycler_enabled wins, else global
    # settings.agent_recycler_enabled. ALWAYS rendered into agent.env — the
    # recycler runs in BOTH mc-agent-base and mc-claude-agent containers
    # (runtime-agnostic). Caveat 1 (Plan 03-04): the previous unlink-for-
    # anthropic flow is replaced by an unconditional minimum write, so the
    # recycler-line lands for ALL agents including the 9 claude-binary ones.
    # Lazy local import — keeps the dependency surface small (mirror of the
    # plugin_manager import below at L276) and matches the runtime_context
    # convention from Phase 1 (lazy imports inside service-call sites).
    from app.services.recycler_config import get_effective_recycler_enabled
    recycler_effective = get_effective_recycler_enabled(agent)

    env_path = claude_config_dir / ".env"
    env_lines: list[str] = []
    env_notes: list[str] = []

    # Recycler line goes first — independent of runtime. See ADR-024.
    env_lines.append(
        f"AGENT_RECYCLER_ENABLED={'true' if recycler_effective else 'false'}"
    )
    env_notes.append(f"recycler={'on' if recycler_effective else 'off'}")

    if is_anthropic:
        # Claude agent: no OPENAI shim, OAuth comes via bootstrap. Phase 3
        # (Plan 03-04): we write ONLY the recycler line instead of previously
        # unlinking .env — the recycler in Window 2 needs to know whether it
        # should run. Fallthrough — env_lines already has the recycler entry,
        # the write block below persists it.
        pass
    else:
        try:
            if runtime and runtime.enabled:
                if runtime.endpoint:
                    env_lines.append(f"OPENAI_BASE_URL={_sanitize_env_val(runtime.endpoint)}")
                    env_notes.append(f"runtime={runtime.slug}")
                if runtime.model_identifier:
                    env_lines.append(f"OPENAI_MODEL={_sanitize_env_val(runtime.model_identifier)}")
            elif runtime and not runtime.enabled:
                env_notes.append(f"runtime_disabled={runtime.slug}")
            elif agent.runtime_id:
                env_notes.append("runtime_missing")

            # Provider auth (ADR-056, amended 2026-07-05): agent secret >
            # runtime secret. No global fallback. Resolved centrally so
            # bootstrap + .env can never drift.
            from app.services.harness_compat import resolve_provider_credentials
            creds = await resolve_provider_credentials(
                session, agent, runtime if (runtime and runtime.enabled) else None
            )
            if "OPENAI_API_KEY" in creds:
                env_lines.append(f"OPENAI_API_KEY={_sanitize_env_val(creds['OPENAI_API_KEY'])}")
                env_notes.append("secret=set")
            elif agent.secret_id and runtime_protocol(runtime) != "anthropic":
                # agent has a secret bound but decryption/lookup failed — keep
                # the loud error marker so operators see it in the sync result.
                # We still write the recycler line + any runtime keys (the write
                # block below persists env_lines); previously env_lines was set
                # to None and the whole write was skipped (Phase-3 regression).
                #
                # ADR-056: only openai-protocol agents need an OPENAI_API_KEY.
                # An agent bound to an anthropic-protocol runtime uses OAuth and
                # legitimately has no OPENAI key — flagging .env_secret_error
                # there is a false alarm. `is_anthropic` already gates the
                # enabled case (this whole else-branch is non-anthropic); the
                # explicit protocol check additionally covers a *disabled*
                # anthropic runtime, where is_anthropic is False but the agent
                # still shouldn't be treated as an openai provider.
                results[".env_secret_error"] = "secret not found or decryption failed"
        except ValueError as e:
            # Newline injection detected in a runtime field — log and surface,
            # but continue: the recycler line is still written so Window 2 works.
            logger.error(
                "sync_docker_agent_files(%s) env sanitization error: %s", agent.name, e
            )
            results[".env"] = f"error sanitizing: {e}"
            # Skip the write entirely — do not persist potentially unsafe content.
            return results

    # Unconditional write — env_lines contains at least the recycler line.
    try:
        env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
        os.chmod(env_path, 0o600)
        results[".env"] = f"written ({', '.join(env_notes) or 'runtime/secret'})"
    except Exception as e:
        logger.error("sync_docker_agent_files(%s) .env: %s", agent.name, e)
        results[".env"] = f"error writing: {e}"

    # 6. Copy custom skills from ~/.mc/skills/ into claude-config/skills/
    # (Before: skill files never landed in the container despite cli_skills in DB.
    #  Boss reflection 2026-04-24: Shakespeare had to reconstruct a skill via
    #  WebFetch instead of reading it from /home/agent/.claude/skills/.)
    try:
        from app.services.plugin_manager import sync_agent_skills_to_disk
        skill_sync = sync_agent_skills_to_disk(slug, agent.cli_skills)
        if getattr(skill_sync, "library_missing", False):
            results["skills"] = SKILLS_LIBRARY_MISSING_STATUS
        else:
            results["skills"] = f"synced ({sum(1 for v in skill_sync.values() if v is True)} ok)"
        kept = getattr(skill_sync, "collisions", [])
        if kept:
            results["skills"] += f"; agent's own version kept: {', '.join(kept)}"
    except Exception as e:
        logger.error("Skills sync for %s failed: %s", agent.name, e)
        results["skills"] = f"error: {e}"

    # 7. Persist DB updates (SOUL.md/HEARTBEAT.md/MEMORY.md may have been updated in DB)
    session.add(agent)
    await session.commit()

    logger.info("sync_docker_agent_files(%s) -> %s", agent.name, results)
    return results


#: Status when the skills library is missing/empty: the sync changed nothing.
SKILLS_LIBRARY_MISSING_STATUS = "skipped: skills library missing or empty, nothing changed"


def host_skills_dir(agent: Agent) -> Path:
    """The folder a native-claude host agent loads its MC skills from:
    ``<workspace_path>/claude-config/.claude/skills`` (read via
    ``--add-dir <claude-config>``, see :func:`sync_host_agent_files`)."""
    return Path(agent.workspace_path) / "claude-config" / ".claude" / "skills"


def sync_host_agent_skills(agent: Agent) -> str:
    """The ONE writer of host-agent skills. Called by ``sync_host_agent_files``
    (sync-config + install path) and by ``PATCH /agents/{id}/skills`` (the
    Skills matrix), so all three write and clean the same folder.

    Mirrors ``agent.cli_skills`` into :func:`host_skills_dir` for harnesses
    with the native host launcher (capability matrix:
    ``host_native_launcher``). Never raises. Returns a status string:

    * ``synced (N ok)`` — every assigned skill is on disk (suffix
      ``; agent's own version kept: x`` when the agent has its own folder
      of an assigned name, which MC leaves in place);
    * ``partial: ...`` — assigned names that are not in the skills library
      (``sync_agent_skills_to_disk`` skips those silently);
    * ``error: ...`` — the copy failed;
    * ``skipped (...)`` — harness without an MC skills folder, nothing written;
    * ``skipped: skills library missing or empty, nothing changed``.
    """
    from app.services.harness_compat import capabilities_for
    from app.services.plugin_manager import sync_agent_skills_to_disk

    harness = getattr(agent, "harness", None)
    if not capabilities_for(harness).host_native_launcher:
        return f"skipped (harness={harness!r} has no MC skills folder)"
    if not agent.workspace_path:
        return f"error: host agent {agent.name} has no workspace_path set"
    target = host_skills_dir(agent)
    try:
        skill_sync = sync_agent_skills_to_disk(
            _agent_slug(agent), agent.cli_skills, target_dir=target,
        )
    except Exception as e:
        logger.error("sync_host_agent_skills(%s): %s", agent.name, e)
        return f"error: {e}"
    if getattr(skill_sync, "library_missing", False):
        return SKILLS_LIBRARY_MISSING_STATUS
    failed = sorted(k for k, v in skill_sync.items() if v is not True)
    if failed:
        return f"error: copy failed for {', '.join(failed)}"
    missing = sorted(
        n for n in (agent.cli_skills or [])
        if not (target / n / "SKILL.md").is_file()
    )
    if missing:
        return f"partial: not in the skills library: {', '.join(missing)}"
    status = f"synced ({len(skill_sync)} ok)"
    kept = getattr(skill_sync, "collisions", [])
    if kept:
        status += f"; agent's own version kept: {', '.join(kept)}"
    return status


def host_launcher_skills_gap(agent: Agent) -> str | None:
    """``None`` when the launcher that really starts this host agent passes
    ``--add-dir`` (so it reads :func:`host_skills_dir`); otherwise the reason.

    Wizard-created host agents start from ``<workspace_path>/run.sh``
    (host_provisioning, only re-rendered by re-provisioning). All others use
    the generated ``AGENTS_DIR/<slug>-host/start-claude.sh`` (re-rendered by
    sync-config, step 4d)."""
    wizard_run = Path(agent.workspace_path) / "run.sh"
    if wizard_run.is_file():
        launcher, fix = wizard_run, "re-provision the agent"
    else:
        launcher = AGENTS_DIR / f"{_agent_slug(agent)}-host" / "start-claude.sh"
        fix = "run sync-config for the agent"
    try:
        text = launcher.read_text(encoding="utf-8")
    except OSError:
        return f"launcher {launcher.name} not found; {fix}"
    if "--add-dir" not in text:
        return f"launcher {launcher.name} does not load the skills folder (no --add-dir); {fix}"
    return None


async def sync_host_agent_files(
    session: AsyncSession,
    agent: Agent,
) -> dict[str, str]:
    """Host-runtime variant of :func:`sync_docker_agent_files`.

    Boss + Hermes run as ``agent_runtime: host`` — they aren't started via
    ``docker-compose.agents.yml`` and don't use the openclaude tmux launcher.
    Their MC-config files live at ``agent.workspace_path / claude-config/``
    on the host filesystem (Boss: ``~/.mc/workspaces/boss/claude-config/``;
    Hermes: ``~/.mc/agents/hermes/claude-config/``).

    Mirrors steps 1–4 of the docker variant (Template → DB → File for
    SOUL/HEARTBEAT/USER/MEMORY/TOOLS). Skips step 5 (settings.json + .env)
    because that wires up the openclaude shim — host agents run their own
    native CLI (claude binary, or the Hermes MCP bridge) and manage their
    runtime config independently.

    Skills (step 4e) are written only for a harness with the native launcher
    (claude today), into
    ``claude-config/.claude/skills``: the generated launcher (start-agent.sh.j2)
    starts claude with ``--add-dir <claude-config>``, and Claude Code loads
    ``.claude/skills`` of every added directory. The plain
    ``claude-config/skills`` folder the docker agents use would NOT be read
    here — the launcher unsets CLAUDE_CONFIG_DIR (OAuth keychain) and runs
    in a different cwd.

    Returns a per-file status dict in the same shape as the docker variant
    so callers can render identically.
    """
    if getattr(agent, "agent_runtime", None) != "host":
        msg = f"sync_host_agent_files called on non-host agent {agent.name} (runtime={agent.agent_runtime!r})"
        logger.warning(msg)
        return {"_error": msg}

    if not agent.workspace_path:
        msg = f"host agent {agent.name} has no workspace_path set"
        logger.error("sync_host_agent_files(%s): %s", agent.name, msg)
        return {"_error": msg}

    claude_config_dir = Path(agent.workspace_path) / "claude-config"
    try:
        claude_config_dir.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        msg = f"cannot create claude-config dir {claude_config_dir}: {e}"
        logger.error("sync_host_agent_files(%s): %s", agent.name, msg)
        return {"_error": msg}

    # Team-Context: same as docker variant (board roster for Jinja2 team list)
    agents_on_board: list[Agent] = []
    if agent.board_id:
        result = await session.exec(
            select(Agent).where(Agent.board_id == agent.board_id)
        )
        agents_on_board = list(result.all())

    context = build_agent_context(
        agent,
        board_id=str(agent.board_id) if agent.board_id else None,
        agents_on_board=agents_on_board,
    )

    results: dict[str, str] = {}

    # 1. SOUL.md: Template → DB → File (always overwrite)
    #    HEARTBEAT.md removed in migration 0125 — never read by agents.
    for filename, template_name, db_field in [
        ("SOUL.md", "SOUL.md.j2", "soul_md"),
    ]:
        try:
            content = render_agent_file(template_name, context)
            setattr(agent, db_field, content)
            (claude_config_dir / filename).write_text(content, encoding="utf-8")
            results[filename] = "written"
        except Exception as e:
            logger.error("sync_host_agent_files(%s) %s: %s", agent.name, filename, e)
            results[filename] = f"error: {e}"

    # 2. USER.md: no DB field, always from template
    try:
        user_md = render_agent_file("USER.md.j2", context)
        (claude_config_dir / "USER.md").write_text(user_md, encoding="utf-8")
        results["USER.md"] = "written (template-only, no DB field)"
    except Exception as e:
        logger.error("sync_host_agent_files(%s) USER.md: %s", agent.name, e)
        results["USER.md"] = f"error: {e}"

    # 3. MEMORY.md: agent-managed. Initial from template if DB empty.
    if not agent.memory_md:
        try:
            content = render_agent_file("MEMORY.md.j2", context)
            agent.memory_md = content
        except Exception as e:
            logger.error("sync_host_agent_files(%s) MEMORY.md render: %s", agent.name, e)
            results["MEMORY.md"] = f"error rendering: {e}"
    if agent.memory_md:
        try:
            (claude_config_dir / "MEMORY.md").write_text(agent.memory_md, encoding="utf-8")
            if "MEMORY.md" not in results:
                results["MEMORY.md"] = "written (initial from template)" if not agent.memory_md else "respected (agent-managed)"
        except Exception as e:
            results["MEMORY.md"] = f"error writing: {e}"

    # 4. TOOLS.md: from agent.tools_md (filled by tools_md_builder with raw_token)
    if agent.tools_md:
        try:
            (claude_config_dir / "TOOLS.md").write_text(agent.tools_md, encoding="utf-8")
            results["TOOLS.md"] = "written (from DB)"
        except Exception as e:
            logger.error("sync_host_agent_files(%s) TOOLS.md: %s", agent.name, e)
            results["TOOLS.md"] = f"error: {e}"
    else:
        results["TOOLS.md"] = "skipped (empty in DB — run reset-token)"

    # 4b. docs/ — L2 reference docs (context economy Stage 1, additive).
    try:
        results.update(write_reference_docs(claude_config_dir, context))
    except Exception as e:
        logger.error("sync_host_agent_files(%s) docs/: %s", agent.name, e)
        results["docs/_error"] = f"error: {e}"

    # 4c. CARD.md — L1 Operating Card (context economy Stage 2, opt-in).
    try:
        results.update(write_operating_card(claude_config_dir, agent, context))
    except Exception as e:
        logger.error("sync_host_agent_files(%s) CARD.md: %s", agent.name, e)
        results["CARD.md"] = f"error: {e}"

    # 4d. start-claude.sh — generated native-claude launcher (harness=="claude"
    # only; no-op for other harnesses, e.g. Hermes). See
    # render_host_launcher_script() docstring for the bug this closes.
    try:
        results.update(render_host_launcher_script(agent))
    except Exception as e:
        logger.error("sync_host_agent_files(%s) start-claude.sh: %s", agent.name, e)
        results["start-claude.sh"] = f"error: {e}"

    # 4e. Skills — the one host skills writer (also used by the install path
    # and the Skills matrix), see sync_host_agent_skills.
    results["skills"] = sync_host_agent_skills(agent)

    # 5. DB-Updates persist (SOUL.md/HEARTBEAT.md/MEMORY.md may have been updated)
    session.add(agent)
    await session.commit()

    logger.info("sync_host_agent_files(%s) -> %s", agent.name, results)
    return results


async def sync_agent_files(
    session: AsyncSession,
    agent: Agent,
) -> dict[str, str]:
    """Dispatcher that picks docker vs host sync based on agent.agent_runtime.

    Single entry point so callers don't sprinkle ``if agent_runtime == 'host'``
    branches across the codebase. Anything that ends up at
    :func:`sync_docker_agent_files` directly for a host agent currently
    returns ``{"_skipped": "host runtime"}`` — this dispatcher prevents that
    silent-skip path and routes to the right writer.
    """
    if getattr(agent, "agent_runtime", None) == "host":
        return await sync_host_agent_files(session, agent)
    return await sync_docker_agent_files(session, agent)


def _respawn_agent_window(agent: Agent) -> dict[str, str]:
    """Respawns tmux Window 0 in the running container without restarting the container.

    D-11: Same-image runtime switches should NOT reboot the whole container
    — that would kill poll.sh (Window 1) and the recycler (Window 2) along
    with it and cost 15-30s. Instead: respawn only Window 0.

    IMPORTANT: session_name = slug. entrypoint.sh sets
    `SESSION="${AGENT_NAME:-agent}"`. AGENT_NAME is set in
    docker-compose.agents.yml to the lowercase slug
    (e.g. `AGENT_NAME=sparky`), not to the original DB name.
    Live-verified 2026-04-29 (Phase 16 D-13): Pitfall 3 from RESEARCH.md
    was wrong — slug is correct.
    """
    import subprocess

    slug = _agent_slug(agent)
    container_name = f"mc-agent-{slug}"
    session_name = slug
    cmd = [
        "docker", "exec", container_name,
        "tmux", "respawn-window", "-k", "-t", f"{session_name}:0",
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=10)
    except subprocess.TimeoutExpired:
        return {
            "status": "error: tmux respawn-window timed out",
            "container": container_name,
            "mode": "respawn",
        }
    except FileNotFoundError:
        return {
            "status": "error: docker CLI not found in backend",
            "container": container_name,
            "mode": "respawn",
        }
    except Exception as e:
        logger.error("_respawn_agent_window(%s) failed: %s", container_name, e)
        return {"status": f"error: {e}", "container": container_name, "mode": "respawn"}

    if proc.returncode == 0:
        return {"status": "respawned", "container": container_name, "mode": "respawn"}
    err = proc.stderr.strip() or proc.stdout.strip()
    return {"status": f"error: {err}", "container": container_name, "mode": "respawn"}


async def _wait_for_window_ready(
    agent: Agent,
    *,
    timeout: int = 30,
    poll_interval: float = 3.0,
    ready_signals: tuple[str, ...] | None = None,
) -> dict[str, str | bool]:
    """Waits until tmux Window 0 shows a ready signal (D-12).

    Polls `tmux capture-pane -p -t {session_name}:0` and looks for
    ready signals: openclaude `╭─` header, claude `> ` prompt, or
    bash fallback `$ `.

    ADR-045: `ready_signals` REPLACES the default glyph tuple when provided
    (it is not additive). The omp headless runtime emits no interactive glyph;
    its readiness anchor is the `OMP_BRIDGE_READY` sentinel that
    `bridge.py --serve` prints once its poll loop is up. The default glyphs
    (`$ `, `> `) can appear in bridge.py log output and would false-positive,
    so omp must match the sentinel ONLY.

    Callers pass `agent_runtime_switch.OMP_READY_SIGNALS` for omp agents —
    the TUI prompt glyphs plus `OMP_ACP_READY`, the sentinel entrypoint.sh
    prints into Window 0 under `OMP_DRIVER=acp` (fix omp-acp-no-tui-window,
    13.09.2026) now that Window 0 no longer runs the native TUI for ACP
    agents. Additive and safe: the native TUI never prints that string.
    """
    import asyncio
    import subprocess
    import time

    if getattr(agent, "agent_runtime", None) == "host":
        return {"healthy": True, "reason": "host runtime — assumed healthy"}

    slug = _agent_slug(agent)
    container_name = f"mc-agent-{slug}"
    session_name = slug  # entrypoint.sh: SESSION=$AGENT_NAME = slug
    deadline = time.time() + timeout
    sigs = ready_signals or ("╭─", "❯", "> ", "$ ")

    picker_dismissed = False
    while time.time() < deadline:
        try:
            proc = subprocess.run(
                [
                    "docker", "exec", container_name,
                    "tmux", "capture-pane", "-p", "-t", f"{session_name}:0",
                ],
                capture_output=True,
                text=True,
                timeout=5,
            )
            pane = proc.stdout or ""
            # Note: openclaude prints `❯ ` (non-breaking space), so match
            # the bare `❯` glyph rather than `❯ ` (regular space).
            if any(sig in pane for sig in sigs):
                return {
                    "healthy": True,
                    "reason": f"tmux window ready ({container_name})",
                }
            # openclaude shows a model-picker on launch when the endpoint
            # exposes more than one model. Auto-confirm the default (Enter)
            # once, then keep polling for the real ready signal.
            if not picker_dismissed and "Enter to confirm" in pane:
                subprocess.run(
                    [
                        "docker", "exec", container_name,
                        "tmux", "send-keys", "-t", f"{session_name}:0", "Enter",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                picker_dismissed = True
        except FileNotFoundError:
            return {"healthy": False, "reason": "docker CLI not found"}
        except Exception as e:
            logger.debug("_wait_for_window_ready poll failed: %s", e)
        await asyncio.sleep(poll_interval)

    return {
        "healthy": False,
        "reason": f"timeout after {timeout}s — window not ready",
    }


def compose_preflight_error(compose_main: Path, compose_agents: Path) -> str | None:
    """Check both compose files BEFORE invoking `docker compose`.

    Returns a message to show the operator, or None when everything is fine.

    Why this exists at all: Docker Desktop single-file bind mounts (each
    compose file is mounted individually, not as part of a directory mount) go
    stale — become ENOENT or read as empty — when the HOST file underneath is
    replaced atomically (git checkout, editor atomic save). `docker compose`
    then fails with an opaque "no such file or directory" that gives no hint
    the fix is a backend restart rather than a repo problem. That exact
    incident happened 2026-07 and cost a full diagnosis session.

    The agents file needs the same guard for a second reason: since it left
    version control it can legitimately be ABSENT on a fresh install, and the
    fix there is `./setup.sh`, not a restart. Without the check both cases
    produce the same unreadable compose error.
    """
    def unusable(path: Path) -> bool:
        try:
            return not (path.is_file() and path.stat().st_size > 0)
        except OSError:
            return True

    if unusable(compose_main):
        return (
            "docker-compose.yml is not readable inside the backend container — "
            "Docker Desktop single-file bind mounts go stale when the host file "
            "is replaced (git checkout/editor atomic save). "
            "Fix: docker compose restart backend, then retry."
        )
    if unusable(compose_agents):
        return (
            f"{compose_agents.name} is missing or unreadable — it is not in "
            "version control (it describes your own fleet). "
            "Fix: run ./setup.sh in the project directory to create it from "
            "docker/docker-compose.agents.example.yml, then retry. If it does "
            "exist on the host, docker compose restart backend refreshes the "
            "stale bind mount."
        )
    return None


def agent_is_archived(agent: "Agent | str") -> bool:
    """True when ``agent`` is an archived ``Agent`` row.

    Generic guard (live incident 02.10.2026, PR #739 fallout): an archived
    agent's container was stopped by ``agent_lifecycle.archive_agent`` on
    purpose and must never come back on its own — not via a restart, not via
    a force-recreate, not via a bare ``docker start``. Every start/restart/
    recreate entry point below calls this first.

    Raw slug strings (the delete/stop teardown path passes one after the ORM
    row has already expired) carry no ``archived_at`` to check — they are
    never used to START anything, so this returns False for them rather than
    guessing.
    """
    if isinstance(agent, str):
        return False
    return getattr(agent, "archived_at", None) is not None


def is_host_agent(agent: Agent) -> bool:
    """True for agents that run on the machine itself, not in a container."""
    return getattr(agent, "agent_runtime", None) == "host"


def agent_container_name(agent: Agent) -> str:
    """The agent's Docker container (``mc-agent-<slug>``)."""
    return f"mc-agent-{_agent_slug(agent)}"


def restart_docker_agent_container(
    agent: Agent,
    *,
    force_recreate: bool = False,
    respawn_window_only: bool = False,
) -> dict[str, str]:
    """Restarts the agent's Docker container.

    respawn_window_only=True (Phase 16, D-11):
        Calls `_respawn_agent_window(agent)` — restarts only tmux Window 0.
        poll.sh (Window 1) and the recycler (Window 2) are left untouched.
        Wins over force_recreate if both are set.

    force_recreate=False (default):
        `docker restart -t 5 mc-agent-<slug>` — picks up env/config but keeps
        the existing image. Used after a same-image runtime change.

    force_recreate=True (Phase 15):
        `docker compose -p mission-control -f docker-compose.yml -f docker/docker-compose.agents.yml up -d --force-recreate <service>`
        Caller is responsible for running compose_renderer.write_compose_agents()
        BEFORE calling this so the new image override is on disk. 90s timeout.

    Returns:
        dict: {"status": "restarted" | "recreated" | "respawned" | "skipped" | "error: ...",
               "container": name, "mode": "restart"|"recreate"|"respawn"}
    """
    import subprocess

    # Host agents (e.g. Boss) have no Docker container — skip restart.
    if is_host_agent(agent):
        logger.debug(
            "Skipping host agent restart %s (runtime=%s)",
            agent.name,
            agent.agent_runtime,
        )
        return {"status": "skipped (host runtime)", "container": "", "mode": "skip"}

    if agent_is_archived(agent):
        logger.info(
            "Skipping restart of archived agent %s (archived_at=%s) — an "
            "archived agent's container was stopped on purpose and must "
            "never come back on its own",
            agent.name,
            agent.archived_at,
        )
        return {"status": "skipped (archived)", "container": "", "mode": "skip"}

    if respawn_window_only:
        return _respawn_agent_window(agent)

    container_name = agent_container_name(agent)
    # ADR-059 guard: this function must NEVER be able to target a sparkrun
    # model container (`sparkrun_<hash>_solo`) or the manual `vllm_node`
    # container — those run on the Spark host via SSH/docker (runtime_manager
    # territory), not the local Docker daemon the agent fleet runs on. The
    # container name here is derived exclusively from the agent's own slug,
    # never from a runtime/model identifier, so this can't happen by
    # construction — this assertion is a tripwire against a future refactor
    # that accidentally threads a runtime-derived name through this path.
    assert container_name.startswith("mc-agent-"), (
        f"refusing to restart non-agent container {container_name!r} — "
        f"restart_docker_agent_container must only ever target mc-agent-* "
        f"containers (cli-bridge agents), never a runtime/model container"
    )

    if force_recreate:
        # Resolve repo root on the host (mounted into backend container at the
        # same absolute path via docker-compose). settings.mc_repo_path comes
        # from MC_REPO_PATH — the checkout may have any folder name.
        repo_root = Path(settings.mc_repo_path)
        compose_main = repo_root / "docker-compose.yml"
        compose_agents = repo_root / "docker" / "docker-compose.agents.yml"
        env_main = repo_root / ".env"
        env_agents = repo_root / "docker" / ".env.agents"
        env_shared = repo_root / "docker" / ".env.shared"

        # Preflight (B2.1) — see compose_preflight_error().
        preflight = compose_preflight_error(compose_main, compose_agents)
        if preflight:
            logger.error(
                "force_recreate(%s) aborted preflight — %s", container_name, preflight
            )
            return {
                "status": f"error: {preflight}",
                "container": container_name,
                "mode": "recreate",
            }

        # Disk space preflight. The recreate builds nothing (`--force-recreate`,
        # no `--build`), but it claims a new writable layer per
        # container - on a full disk it fails with exactly the raw
        # "no space left on device" that made the incident of 2026-09-16
        # undiagnosable. The check costs one `df`.
        disk_error = disk_build_preflight_error()
        if disk_error:
            logger.error(
                "force_recreate(%s) aborted — %s", container_name, disk_error
            )
            return {
                "status": f"error: {disk_error}",
                "container": container_name,
                "mode": "recreate",
            }

        # Compose v2 supports multiple `--env-file` flags. The agents compose
        # file references ${MC_TOKEN_*}, ${OPENAI_API_KEY_*} etc. that live in
        # docker/.env.agents — without it those expand to empty and agents come
        # up with no auth token (mc CLI then dies with 'MC_AGENT_TOKEN missing').
        cmd = ["compose", "-p", COMPOSE_PROJECT_NAME]
        for env_file in (env_main, env_agents, env_shared):
            if env_file.is_file():
                cmd.extend(["--env-file", str(env_file)])
        cmd.extend([
            "-f",
            str(compose_main),
            "-f",
            str(compose_agents),
            "up",
            "-d",
            "--force-recreate",
            container_name,
        ])
        # docker compose substitutes ${HOME} from the caller's env. In the
        # backend container, $HOME=/home/mcuser → the docker daemon gets
        # the wrong path. HOME_HOST mounts the host home at the same
        # path — we have to force HOME to it explicitly.
        run_env = dict(os.environ)
        host_home = os.environ.get("HOME_HOST")
        if host_home:
            run_env["HOME"] = host_home
        try:
            proc = docker_gateway.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=90,
                env=run_env,
            )
        except subprocess.TimeoutExpired:
            return {
                "status": "error: docker compose up timed out (90s)",
                "container": container_name,
                "mode": "recreate",
            }
        except FileNotFoundError:
            return {
                "status": "error: docker CLI not found in backend",
                "container": container_name,
                "mode": "recreate",
            }
        except docker_gateway.DockerDeferred as e:
            # Update drain (ADR-094 §7): nothing ran. An error status keeps
            # every caller on its failure path (switch rollback, 500 to UI).
            return {"status": f"error: {e}", "container": container_name, "mode": "recreate"}
        except Exception as e:
            logger.error("force_recreate(%s) failed: %s", container_name, e)
            return {
                "status": f"error: {e}",
                "container": container_name,
                "mode": "recreate",
            }
        if proc.returncode == 0:
            return {"status": "recreated", "container": container_name, "mode": "recreate"}
        err = proc.stderr.strip() or proc.stdout.strip()
        return {
            "status": f"error: {err}",
            "container": container_name,
            "mode": "recreate",
        }

    try:
        # docker restart -t 5 container_name
        proc = docker_gateway.run(
            ["restart", "-t", "5", container_name],
            capture_output=True,
            text=True,
            # 60s: a cold omp container (puppeteer natives, model bootstrap)
            # can exceed the old 20s budget right after a recreate — the
            # restart then SUCCEEDED while the switch reported failure and
            # rolled back. The switch flow has its own health wait after
            # this call; this timeout only guards a wedged docker daemon.
            timeout=60,
        )
    except subprocess.TimeoutExpired:
        return {
            "status": "error: docker restart timed out",
            "container": container_name,
            "mode": "restart",
        }
    except FileNotFoundError:
        return {
            "status": "error: docker CLI not found in backend",
            "container": container_name,
            "mode": "restart",
        }
    except docker_gateway.DockerDeferred as e:
        return {"status": f"error: {e}", "container": container_name, "mode": "restart"}
    except Exception as e:
        logger.error("restart_docker_agent_container(%s) failed: %s", container_name, e)
        return {"status": f"error: {e}", "container": container_name, "mode": "restart"}

    if proc.returncode == 0:
        return {"status": "restarted", "container": container_name, "mode": "restart"}
    err = proc.stderr.strip() or proc.stdout.strip()
    if "No such container" in err:
        return {"status": "skipped (no container)", "container": container_name, "mode": "restart"}
    return {"status": f"error: {err}", "container": container_name, "mode": "restart"}


def _agent_container_running(container_name: str) -> bool | None:
    """True/False = container run state, None = container doesn't exist / inspect error."""
    import subprocess

    try:
        result = subprocess.run(
            ["docker", "container", "inspect", "-f", "{{.State.Running}}", container_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as e:
        logger.warning("_agent_container_running(%s): inspect failed: %s", container_name, e)
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip() == "true"


def inspect_container_image(container_name: str) -> str | None:
    """Return the image the container actually runs, None if unreadable.

    Structural post-switch verification (incident 2026-09-17): a recreate can
    succeed in the database while the CONTAINER still runs the old image —
    the switch verdict must be provable against the running container, not
    against what compose was expected to do. Mirrors
    :func:`_agent_container_running`'s inspect conventions.
    """
    import subprocess

    try:
        result = subprocess.run(
            ["docker", "container", "inspect", "-f", "{{.Config.Image}}", container_name],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except Exception as e:
        logger.warning(
            "inspect_container_image(%s): inspect failed: %s", container_name, e
        )
        return None
    if result.returncode != 0:
        return None
    image = result.stdout.strip()
    return image or None


def ensure_agent_container_started(agent: Agent) -> dict[str, str]:
    """Provision autostart: starts the agent container if it isn't running.

    If the container is already running, it is deliberately NOT recreated — a
    re-provision must not kill an agent mid-task. If the container is missing or
    stopped, force_recreate=True brings it up from the freshly rendered
    compose (caller must have run write_compose_agents() beforehand,
    same precondition as restart_docker_agent_container).
    """
    if getattr(agent, "agent_runtime", None) == "host":
        return {"status": "skipped (host runtime)", "container": "", "mode": "skip"}
    if agent_is_archived(agent):
        logger.info(
            "Skipping autostart-provision of archived agent %s", agent.name
        )
        return {"status": "skipped (archived)", "container": "", "mode": "skip"}

    container_name = f"mc-agent-{_agent_slug(agent)}"
    if _agent_container_running(container_name):
        return {"status": "already-running", "container": container_name, "mode": "none"}
    return restart_docker_agent_container(agent, force_recreate=True)


def _agent_container_cmd(agent: "Agent | str", docker_args: list[str], action: str) -> dict[str, str]:
    """Run ``docker <args> mc-agent-<slug>`` with the mc-agent-* guard.

    Shared body for stop/start/remove. Accepts either an Agent or a raw slug
    string (the delete path passes a string captured before the ORM row expires).
    Best-effort: returns a status dict, never raises on a non-zero docker exit
    (caller is archive/delete teardown).

    NOTE: the codebase's actual slug helper is the module-local ``_agent_slug``
    (derived from ``agent.name``, see ``restart_docker_agent_container``) — there
    is no ``fs_service.agent_slug`` in this module, so we use ``_agent_slug``
    here to match every other call site in this file.
    """
    slug = agent if isinstance(agent, str) else _agent_slug(agent)
    container_name = f"mc-agent-{slug}"
    assert container_name.startswith("mc-agent-"), (
        f"{action} must only ever target mc-agent-* containers, got {container_name}"
    )
    try:
        proc = docker_gateway.run(  # fixed argv, no shell
            [*docker_args, container_name],
            capture_output=True, text=True, check=False, timeout=60,
        )
        if proc.returncode == 0:
            logger.info("%s %s: ok", action, container_name)
            return {"ok": "true", "container": container_name}
        logger.warning("%s %s: rc=%s %s", action, container_name, proc.returncode, (proc.stderr or "").strip())
        return {"ok": "false", "container": container_name, "error": (proc.stderr or "").strip()}
    except Exception as e:  # noqa: BLE001
        logger.warning("%s %s failed: %s", action, container_name, e)
        return {"ok": "false", "container": container_name, "error": str(e)}


def stop_docker_agent_container(agent: "Agent | str") -> dict[str, str]:
    """Stop (not remove) the agent's cli-bridge container. Reversible via start."""
    return _agent_container_cmd(agent, ["stop", "-t", "5"], "stop_docker_agent_container")


def start_docker_agent_container(agent: "Agent | str") -> dict[str, str]:
    """Start a previously-stopped agent container (restore path).

    Guarded the same way as restart/recreate: an archived ``Agent`` row is
    never started here. Only applies when ``agent`` is an actual Agent object
    (see ``agent_is_archived``) — ``restore_agent`` clears ``archived_at``
    *before* calling this, so a legitimate restore is unaffected.
    """
    if agent_is_archived(agent):
        logger.info("Skipping start of archived agent container (slug derived below)")
        slug = agent if isinstance(agent, str) else _agent_slug(agent)
        return {"ok": "false", "container": f"mc-agent-{slug}", "error": "archived"}
    return _agent_container_cmd(agent, ["start"], "start_docker_agent_container")


def remove_docker_agent_container(agent: "Agent | str") -> dict[str, str]:
    """Force-remove the agent container (delete path). Container should already
    be stopped by archive, but ``rm -f`` handles a still-running one too."""
    return _agent_container_cmd(agent, ["rm", "-f"], "remove_docker_agent_container")


async def wait_for_agent_healthy(
    agent: Agent,
    *,
    timeout: int = 30,
    poll_interval: float = 6.0,
    respawn_mode: bool = False,
    ready_signals: tuple[str, ...] | None = None,
) -> dict[str, str | bool]:
    """Wait until the agent reports a heartbeat after restart/recreate.

    Polls Redis-cached `last_seen_at` via the agent row in DB OR a simple
    docker-ps liveness check. We can't make the agent push a fresh heartbeat
    on demand, so the heuristic is:

      - Container state == "running" (via `docker inspect`)
      - At least one log line written within the last `timeout` seconds OR
        agent.last_seen_at advanced.

    For the implementation here we keep it minimal: poll docker container
    state and report `running` once the container is up. Higher-level code
    can layer additional readiness checks (e.g. agent_poll endpoint).
    """
    import asyncio
    import subprocess
    import time

    if getattr(agent, "agent_runtime", None) == "host":
        return {"healthy": True, "reason": "host runtime — assumed healthy"}

    # ADR-045: route to the pane-scrape readiness check when respawn_mode is set
    # OR when an explicit `ready_signals` anchor is provided. The omp cross-image
    # switch runs with respawn_mode=False (image_change=True), but MUST still
    # scrape the pane for the OMP_BRIDGE_READY sentinel — a bare
    # `docker inspect ...==running` reports healthy before bridge.py bootstraps
    # (and a crash-looping Window 0 keeps the container "running" under the tmux
    # PID-1 watchdog), which would falsely pass a dead runtime with no rollback.
    if respawn_mode or ready_signals is not None:
        return await _wait_for_window_ready(
            agent,
            timeout=timeout,
            poll_interval=poll_interval,
            ready_signals=ready_signals,
        )

    slug = _agent_slug(agent)
    container_name = f"mc-agent-{slug}"
    deadline = time.time() + timeout

    while time.time() < deadline:
        try:
            proc = subprocess.run(
                ["docker", "container", "inspect", "--format", "{{.State.Status}}", container_name],
                capture_output=True,
                text=True,
                timeout=5,
            )
            status = (proc.stdout or "").strip().strip("'\"")
            if status == "running":
                return {"healthy": True, "reason": f"container running ({container_name})"}
        except FileNotFoundError:
            return {"healthy": False, "reason": "docker CLI not found"}
        except Exception as e:
            logger.debug("wait_for_agent_healthy poll failed: %s", e)
        await asyncio.sleep(poll_interval)

    return {"healthy": False, "reason": f"timeout after {timeout}s — container not running"}
