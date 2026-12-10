"""Approved skills reach the agent — omp containers and native-claude host agents.

Before:
* omp was marked ``cli_skills=False``, so every approved skill install to an
  omp agent reported ``not_applied`` although the files landed in the synced
  skills dir (``/home/agent/.claude/skills``) and omp lists exactly those
  skills in a fresh chat (live, 2026-11-28).
* Host agents got nothing: ``_apply_host`` returned ``not_applied`` and the
  host config writer (``sync_host_agent_files``, the one behind
  ``POST /agents/{id}/sync-config``) never wrote skills.

Now the host writer puts the assigned skills into
``<workspace_path>/claude-config/.claude/skills`` for harness ``claude`` and the
generated launcher passes ``--add-dir <claude-config>`` — Claude Code loads
``.claude/skills`` of every ``--add-dir`` directory. The install path calls that
same writer and reports ``needs_restart`` (never restarts anything).
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.agent import Agent


@pytest.fixture(autouse=True)
def _fake_redis_for_install(fake_redis, monkeypatch):
    from tests.conftest import test_engine

    async def _get_fake():
        return fake_redis

    monkeypatch.setattr("app.redis_client.get_redis", _get_fake)
    monkeypatch.setattr("app.database.engine", test_engine)


@pytest.fixture
def skill_library(tmp_path, monkeypatch) -> Path:
    """A central skills library with two skills, isolated in tmp."""
    lib = tmp_path / "library"
    for name in ("alpha-skill", "beta-skill"):
        (lib / name).mkdir(parents=True)
        (lib / name / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: test skill {name}\n---\nbody\n",
            encoding="utf-8",
        )
    monkeypatch.setattr("app.services.plugin_manager._custom_skills_dir", lambda: lib)
    return lib


@pytest.fixture
def launcher_dir(tmp_path, monkeypatch) -> Path:
    d = tmp_path / "agents"
    monkeypatch.setattr("app.services.docker_agent_sync.AGENTS_DIR", d)
    return d


async def _agent(session: AsyncSession, **kw) -> Agent:
    agent = Agent(role="Reviewer", scopes=[], **kw)
    session.add(agent)
    await session.commit()
    await session.refresh(agent)
    return agent


HEALTHY_DOCKER_SYNC = {
    "SOUL.md": "written",
    "settings.json": "written (full render from template, model=m)",
    "skills": "synced (2 ok)",
}


def _docker_patches():
    return (
        patch("app.services.docker_agent_sync.sync_docker_agent_files",
              new_callable=AsyncMock, return_value=HEALTHY_DOCKER_SYNC),
        patch("app.services.docker_agent_sync.restart_docker_agent_container"),
        patch("app.services.mcp_sync.sync_agent_mcp_to_disk"),
    )


# ─────────────────────────── capability matrix ───────────────────────────


def test_omp_reads_skills_but_not_plugins():
    from app.services.harness_compat import capabilities_for

    caps = capabilities_for("omp")
    assert caps.cli_skills is True
    assert caps.cli_plugins is False


def test_kimi_stays_off_unmeasured():
    from app.services.harness_compat import capabilities_for

    caps = capabilities_for("kimi")
    assert caps.cli_skills is False
    assert caps.cli_plugins is False


# ─────────────────────────── omp (docker) ───────────────────────────


@pytest.mark.asyncio
async def test_omp_skill_install_reports_needs_restart(async_session: AsyncSession):
    agent = await _agent(async_session, name="OmpAgent", agent_runtime="cli-bridge",
                         harness="omp")
    from app.services.install_executor import _trigger_sync_config

    p_sync, p_restart, p_mcp = _docker_patches()
    with p_sync as mock_sync, p_restart as mock_restart, p_mcp:
        report = await _trigger_sync_config(agent.id, "skill")

    mock_sync.assert_awaited_once()
    mock_restart.assert_not_called()
    assert report["status"] == "needs_restart"
    assert report["harness"] == "omp"


@pytest.mark.asyncio
async def test_omp_plugin_install_still_not_applied(async_session: AsyncSession):
    agent = await _agent(async_session, name="OmpPlug", agent_runtime="cli-bridge",
                         harness="omp")
    from app.services.install_executor import _trigger_sync_config

    p_sync, p_restart, p_mcp = _docker_patches()
    with p_sync, p_restart, p_mcp:
        report = await _trigger_sync_config(agent.id, "plugin")

    assert report["status"] == "not_applied"
    assert "omp" in report["note"]


# ─────────────────────────── host claude ───────────────────────────


@pytest.mark.asyncio
async def test_host_claude_skill_install_writes_skill_and_needs_restart(
    async_session: AsyncSession, tmp_path: Path, skill_library: Path, launcher_dir: Path,
):
    workspace = tmp_path / "ws-lead"
    workspace.mkdir()
    agent = await _agent(async_session, name="HostLead", agent_runtime="host",
                         harness="claude", workspace_path=str(workspace),
                         cli_skills=["alpha-skill"])
    from app.services.install_executor import _trigger_sync_config

    with patch("app.services.docker_agent_sync.restart_docker_agent_container") as mock_restart:
        report = await _trigger_sync_config(agent.id, "skill")

    skills_dir = workspace / "claude-config" / ".claude" / "skills"
    assert (skills_dir / "alpha-skill" / "SKILL.md").is_file()
    assert not (skills_dir / "beta-skill").exists(), "only the assigned skills"
    mock_restart.assert_not_called()
    assert report == {"runtime": "host", "harness": "claude",
                      "status": "needs_restart",
                      "note": "takes effect at next chat start"}


@pytest.mark.asyncio
async def test_host_claude_sync_error_raises_so_install_rolls_back(
    async_session: AsyncSession, tmp_path: Path,
):
    agent = await _agent(async_session, name="HostBroken", agent_runtime="host",
                         harness="claude", workspace_path=str(tmp_path / "ws"))
    from app.services.install_executor import _trigger_sync_config

    with patch("app.services.docker_agent_sync.sync_host_agent_files",
               new_callable=AsyncMock, return_value={"skills": "error: disk full"}):
        with pytest.raises(RuntimeError, match="skills"):
            await _trigger_sync_config(agent.id, "skill")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["plugin", "mcp"])
async def test_host_claude_plugin_and_mcp_stay_not_applied(
    async_session: AsyncSession, tmp_path: Path, kind: str,
):
    """The host writer has no settings.json / .mcp.json step — say so."""
    agent = await _agent(async_session, name=f"HostKind-{kind}", agent_runtime="host",
                         harness="claude", workspace_path=str(tmp_path / "ws"))
    from app.services.install_executor import _trigger_sync_config

    with patch("app.services.docker_agent_sync.sync_host_agent_files",
               new_callable=AsyncMock) as mock_sync:
        report = await _trigger_sync_config(agent.id, kind)

    mock_sync.assert_not_awaited()
    assert report["status"] == "not_applied"
    assert kind in report["note"]


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["hermes", "grok", "jarvis", None])
async def test_host_non_claude_stays_not_applied_and_writes_nothing(
    async_session: AsyncSession, tmp_path: Path, harness,
):
    agent = await _agent(async_session, name=f"HostOther-{harness}", agent_runtime="host",
                         harness=harness, workspace_path=str(tmp_path / "ws"))
    from app.services.install_executor import _trigger_sync_config

    with patch("app.services.docker_agent_sync.sync_host_agent_files",
               new_callable=AsyncMock) as mock_sync:
        report = await _trigger_sync_config(agent.id, "skill")

    mock_sync.assert_not_awaited()
    assert report["status"] == "not_applied"
    assert report["runtime"] == "host"
    assert not (tmp_path / "ws").exists()


# ─────────────── sync-config parity (the one host writer) ───────────────


@pytest.mark.asyncio
async def test_host_writer_syncs_skills_for_claude_only(
    async_session: AsyncSession, tmp_path: Path, skill_library: Path, launcher_dir: Path,
):
    from app.services.docker_agent_sync import sync_host_agent_files

    claude_ws = tmp_path / "ws-claude"
    hermes_ws = tmp_path / "ws-hermes"
    claude = await _agent(async_session, name="ParityClaude", agent_runtime="host",
                          harness="claude", workspace_path=str(claude_ws), cli_skills=None)
    hermes = await _agent(async_session, name="ParityHermes", agent_runtime="host",
                          harness="hermes", workspace_path=str(hermes_ws), cli_skills=None)

    r_claude = await sync_host_agent_files(async_session, claude)
    r_hermes = await sync_host_agent_files(async_session, hermes)

    claude_skills = claude_ws / "claude-config" / ".claude" / "skills"
    assert sorted(p.name for p in claude_skills.iterdir() if p.is_dir()) == ["alpha-skill", "beta-skill"]
    assert r_claude["skills"].startswith("synced")
    assert not (hermes_ws / "claude-config" / ".claude").exists()
    assert "skills" not in r_hermes or r_hermes["skills"].startswith("skipped")


@pytest.mark.asyncio
async def test_host_writer_drops_unassigned_skill(
    async_session: AsyncSession, tmp_path: Path, skill_library: Path, launcher_dir: Path,
):
    """Uninstall path: the folder mirrors the allowlist, a removed skill goes."""
    from app.services.docker_agent_sync import sync_host_agent_files

    ws = tmp_path / "ws-drop"
    agent = await _agent(async_session, name="DropLead", agent_runtime="host",
                         harness="claude", workspace_path=str(ws),
                         cli_skills=["alpha-skill", "beta-skill"])
    await sync_host_agent_files(async_session, agent)
    agent.cli_skills = ["beta-skill"]
    await sync_host_agent_files(async_session, agent)

    skills = ws / "claude-config" / ".claude" / "skills"
    assert sorted(p.name for p in skills.iterdir() if p.is_dir()) == ["beta-skill"]


def test_host_launcher_loads_the_config_dir_skills():
    """The skills folder only works if claude is started with --add-dir on the
    claude-config dir (Claude Code loads <dir>/.claude/skills of each added dir;
    the launcher unsets CLAUDE_CONFIG_DIR and runs in a different cwd)."""
    from app.services.template_renderer import render_agent_file

    out = render_agent_file("start-agent.sh.j2", {
        "slug": "lead", "config_dir": "/x/claude-config", "env_file": "/x/agent.env",
    })
    exec_lines = [ln for ln in out.splitlines() if ln.strip().startswith("--add-dir")]
    assert len(exec_lines) == 2, "both exec branches (with and without system prompt)"
    assert all('--add-dir "$CONFIG_DIR"' in ln for ln in exec_lines)


# ─────────────── runtime switch warning follows the split matrix ───────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("plugins,skills,expect", [
    (None, ["alpha-skill"], None),              # omp keeps skills: no warning
    (["plug@src"], ["alpha-skill"], "CLI-Plugins"),
])
async def test_switch_to_omp_warns_only_about_plugins(
    async_session, fake_redis, plugins, skills, expect,
):
    from app.services.agent_runtime_switch import switch_agent_runtime
    from tests.test_agent_harness_switch import _mk_agent, _mk_runtime, _side_effect_patches

    rt = await _mk_runtime(async_session, slug=f"omp-split-{expect}", runtime_type="omp")
    agent = await _mk_agent(async_session, runtime_id=rt.id, cli_plugins=plugins)
    agent.cli_skills = skills
    agent.harness = "claude"
    async_session.add(agent)
    await async_session.commit()
    await async_session.refresh(agent)

    async def _get_fake():
        return fake_redis

    p = _side_effect_patches()
    with p[0], p[1], p[2], p[3], \
         patch("app.services.agent_runtime_switch.get_redis", _get_fake), \
         patch("app.services.sse.get_redis", _get_fake):
        result = await switch_agent_runtime(async_session, agent, rt.id, new_harness="omp")

    warnings = [w for w in result.to_dict()["warnings"] if "ADR-084" in w]
    if expect is None:
        assert warnings == []
    else:
        assert len(warnings) == 1 and expect in warnings[0]
        assert "Skills" not in warnings[0]


# ─────────────── one host writer: Skills matrix (PATCH /agents/{id}/skills) ───────────────


@pytest.mark.asyncio
async def test_skills_matrix_removal_clears_host_folder(
    auth_client, async_session: AsyncSession, tmp_path: Path,
    skill_library: Path, launcher_dir: Path,
):
    """Removing a skill in the matrix must remove it from the folder the host
    claude agent loads — otherwise the DB says 'gone' and the agent still has it."""
    from app.services.docker_agent_sync import sync_host_agent_files

    ws = tmp_path / "ws-matrix"
    agent = await _agent(async_session, name="MatrixLead", agent_runtime="host",
                         harness="claude", workspace_path=str(ws),
                         cli_skills=["alpha-skill"])
    await sync_host_agent_files(async_session, agent)
    skills = ws / "claude-config" / ".claude" / "skills"
    assert (skills / "alpha-skill").is_dir()

    resp = await auth_client.patch(
        f"/api/v1/agents/{agent.id}/skills",
        json={"update_cli_skills": True, "cli_skills": []},
    )
    assert resp.status_code == 200, resp.text
    assert not (skills / "alpha-skill").exists()
    assert resp.json()["skills_synced"] is True


@pytest.mark.asyncio
async def test_skills_matrix_add_reaches_host_folder(
    auth_client, async_session: AsyncSession, tmp_path: Path,
    skill_library: Path, launcher_dir: Path,
):
    from app.services.docker_agent_sync import sync_host_agent_files

    ws = tmp_path / "ws-matrix-add"
    agent = await _agent(async_session, name="MatrixAdd", agent_runtime="host",
                         harness="claude", workspace_path=str(ws), cli_skills=[])
    await sync_host_agent_files(async_session, agent)  # renders the launcher

    resp = await auth_client.patch(
        f"/api/v1/agents/{agent.id}/skills",
        json={"update_cli_skills": True, "cli_skills": ["beta-skill"]},
    )
    assert resp.status_code == 200, resp.text
    skills = ws / "claude-config" / ".claude" / "skills"
    assert (skills / "beta-skill" / "SKILL.md").is_file()
    assert not (skills / "alpha-skill").exists()
    assert resp.json()["skills_synced"] is True


@pytest.mark.asyncio
async def test_skills_matrix_host_with_stale_launcher_is_not_synced(
    auth_client, async_session: AsyncSession, tmp_path: Path,
    skill_library: Path, launcher_dir: Path,
):
    """Folder written, but the launcher never passes --add-dir: say so."""
    ws = tmp_path / "ws-matrix-stale"
    agent = await _agent(async_session, name="MatrixStale", agent_runtime="host",
                         harness="claude", workspace_path=str(ws), cli_skills=[])
    resp = await auth_client.patch(
        f"/api/v1/agents/{agent.id}/skills",
        json={"update_cli_skills": True, "cli_skills": ["beta-skill"]},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["skills_synced"] is False
    assert "launcher" in body["skills_note"]


@pytest.mark.asyncio
async def test_skills_matrix_non_claude_host_writes_nothing(
    auth_client, async_session: AsyncSession, tmp_path: Path,
    skill_library: Path, launcher_dir: Path,
):
    ws = tmp_path / "ws-matrix-hermes"
    agent = await _agent(async_session, name="MatrixHermes", agent_runtime="host",
                         harness="hermes", workspace_path=str(ws), cli_skills=[])
    resp = await auth_client.patch(
        f"/api/v1/agents/{agent.id}/skills",
        json={"update_cli_skills": True, "cli_skills": ["beta-skill"]},
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["skills_synced"] is False
    assert not (ws / "claude-config").exists()


@pytest.mark.asyncio
async def test_skills_matrix_cli_bridge_reports_kept_agent_copy(
    auth_client, async_session: AsyncSession, tmp_path: Path,
    skill_library: Path, monkeypatch,
):
    """The agent has its own ``beta-skill`` folder: MC keeps it and the
    response says so instead of silently claiming the library copy."""
    monkeypatch.setattr("app.services.plugin_manager._agents_dir", lambda: tmp_path / "mc-agents")
    monkeypatch.setattr(
        "app.services.docker_agent_sync.restart_docker_agent_container",
        lambda agent: {"status": "skipped"},
    )
    agent = await _agent(async_session, name="BridgeKeep", agent_runtime="cli-bridge",
                         cli_skills=[])
    skills = tmp_path / "mc-agents" / "bridgekeep" / "claude-config" / "skills"
    resp = await auth_client.patch(f"/api/v1/agents/{agent.id}/skills",
                                   json={"update_cli_skills": True, "cli_skills": []})
    assert resp.status_code == 200, resp.text
    (skills / "beta-skill").mkdir(parents=True)
    (skills / "beta-skill" / "SKILL.md").write_text("AGENT", encoding="utf-8")

    resp = await auth_client.patch(f"/api/v1/agents/{agent.id}/skills",
                                   json={"update_cli_skills": True, "cli_skills": ["beta-skill"]})
    assert resp.status_code == 200, resp.text
    assert "agent's own version kept: beta-skill" in resp.json()["skills_note"]
    assert (skills / "beta-skill" / "SKILL.md").read_text(encoding="utf-8") == "AGENT"


@pytest.mark.asyncio
async def test_skills_matrix_cli_bridge_symlinked_folder_is_refused_not_500(
    auth_client, async_session: AsyncSession, tmp_path: Path,
    skill_library: Path, monkeypatch,
):
    import os
    monkeypatch.setattr("app.services.plugin_manager._agents_dir", lambda: tmp_path / "mc-agents")
    agent = await _agent(async_session, name="BridgeLink", agent_runtime="cli-bridge",
                         cli_skills=[])
    cfg = tmp_path / "mc-agents" / "bridgelink" / "claude-config"
    cfg.mkdir(parents=True)
    os.symlink(skill_library, cfg / "skills")

    resp = await auth_client.patch(f"/api/v1/agents/{agent.id}/skills",
                                   json={"update_cli_skills": True, "cli_skills": ["beta-skill"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["skills_synced"] is False
    assert "symlink" in body["skills_note"]
    assert (skill_library / "alpha-skill" / "SKILL.md").is_file()


# ─────────────── install reports needs_restart only when it really lands ───────────────


@pytest.mark.asyncio
async def test_host_install_of_skill_missing_from_library_is_not_applied(
    async_session: AsyncSession, tmp_path: Path, skill_library: Path, launcher_dir: Path,
):
    ws = tmp_path / "ws-ghost"
    agent = await _agent(async_session, name="GhostLead", agent_runtime="host",
                         harness="claude", workspace_path=str(ws),
                         cli_skills=["alpha-skill", "ghost-skill"])
    from app.services.install_executor import _trigger_sync_config

    report = await _trigger_sync_config(agent.id, "skill")

    assert report["status"] == "not_applied"
    assert "ghost-skill" in report["note"]


@pytest.mark.asyncio
async def test_host_install_with_stale_wizard_launcher_is_not_applied(
    async_session: AsyncSession, tmp_path: Path, skill_library: Path, launcher_dir: Path,
):
    """A wizard-created host agent starts from <workspace>/run.sh. If that file
    predates --add-dir, the folder is never read — no needs_restart."""
    ws = tmp_path / "ws-wizard"
    ws.mkdir()
    (ws / "run.sh").write_text('CLAUDE_ARGS="--strict-mcp-config"\n', encoding="utf-8")
    agent = await _agent(async_session, name="WizardOld", agent_runtime="host",
                         harness="claude", workspace_path=str(ws),
                         cli_skills=["alpha-skill"])
    from app.services.install_executor import _trigger_sync_config

    report = await _trigger_sync_config(agent.id, "skill")

    assert report["status"] == "not_applied"
    assert "run.sh" in report["note"]


def test_wizard_launcher_add_dir_survives_a_space_in_the_workspace(tmp_path: Path):
    """tmux runs "$BINARY $CLAUDE_ARGS" through a shell: the --add-dir path must
    arrive as ONE argument even when the workspace path has a space."""
    import subprocess

    from app.services.template_renderer import render_agent_file

    out = render_agent_file("host_agent_run.sh.j2", {
        "slug": "w", "harness": "claude", "binary": "claude",
        "workspace_path": "/x/my ws", "mcp_config_path": "/x/my ws/.mcp.json",
        "poll_script_path": "/x/poll.sh",
    })
    line = next(ln for ln in out.splitlines() if ln.startswith("CLAUDE_ARGS="))
    script = f"WORKSPACE='/x/my ws'\n{line}\nsh -c \"printf '[%s]\\n' $CLAUDE_ARGS\"\n"
    printed = subprocess.run(["bash", "-c", script], capture_output=True, text=True,
                             check=True).stdout
    assert "[/x/my ws/claude-config]" in printed.splitlines()


@pytest.mark.asyncio
async def test_skills_matrix_cli_bridge_empty_library_says_so_and_skips_restart(
    auth_client, async_session: AsyncSession, tmp_path: Path, monkeypatch,
):
    empty = tmp_path / "empty-library"
    empty.mkdir()
    monkeypatch.setattr("app.services.plugin_manager._custom_skills_dir", lambda: empty)
    monkeypatch.setattr("app.services.plugin_manager._agents_dir", lambda: tmp_path / "mc-agents")
    restarts: list = []
    monkeypatch.setattr(
        "app.services.docker_agent_sync.restart_docker_agent_container",
        lambda agent: restarts.append(agent.name) or {"status": "restarted"},
    )
    agent = await _agent(async_session, name="BridgeEmpty", agent_runtime="cli-bridge",
                         cli_skills=[])
    resp = await auth_client.patch(f"/api/v1/agents/{agent.id}/skills",
                                   json={"update_cli_skills": True, "cli_skills": ["beta-skill"]})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["skills_synced"] is False
    assert "library missing or empty" in body["skills_note"]
    assert restarts == [], "no container restart when nothing changed"


async def test_plugin_matrix_refused_sync_reports_not_synced_instead_of_500(
    auth_client, async_session: AsyncSession, tmp_path: Path, monkeypatch,
):
    """A symlinked claude-config/plugins makes the plugin sync refuse; the
    Skills matrix must answer cli_synced=false, not crash with a 500."""
    import os
    from app.models.runtime import Runtime

    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    rt = Runtime(slug="refuse-rt", display_name="refuse-rt", runtime_type="vllm_docker",
                 endpoint="http://127.0.0.1:1", model_identifier="model-a", enabled=True)
    async_session.add(rt)
    await async_session.commit()
    await async_session.refresh(rt)
    agent = await _agent(async_session, name="PluginLink", agent_runtime="cli-bridge",
                         runtime_id=rt.id, cli_plugins=[])
    library = tmp_path / ".mc" / "plugins"
    library.mkdir(parents=True)
    (library / "installed_plugins.json").write_text('{"version": 2, "plugins": {}}')
    cfg = tmp_path / ".mc" / "agents" / "pluginlink" / "claude-config"
    cfg.mkdir(parents=True)
    os.symlink(library, cfg / "plugins")

    resp = await auth_client.patch(
        f"/api/v1/agents/{agent.id}/skills",
        json={"update_cli_plugins": True, "cli_plugins": []},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cli_synced"] is False
    assert "plugin folders not synced" in body["cli_note"] and "symlink" in body["cli_note"]
    assert (library / "installed_plugins.json").read_text() == '{"version": 2, "plugins": {}}'
    # soul/model still rendered for the host-side copy
    assert (tmp_path / ".mc" / "agents" / "pluginlink" / "settings.json").is_file()


@pytest.mark.asyncio
async def test_plugin_matrix_missing_library_says_so_and_skips_restart(
    auth_client, async_session: AsyncSession, tmp_path: Path, monkeypatch,
):
    """Plugin library missing/empty: plugin folders were left as they are,
    so the matrix must not claim a sync and must not restart the worker."""
    from app.models.runtime import Runtime

    monkeypatch.setenv("HOME_HOST", str(tmp_path))
    calls: list = []
    monkeypatch.setattr("app.routers.cli_terminal._bridge_post",
                        lambda path, body: calls.append(path) or {"ok": True})
    monkeypatch.setattr(
        "app.services.docker_agent_sync.restart_docker_agent_container",
        lambda agent: calls.append("container") or {"status": "restarted"},
    )
    rt = Runtime(slug="empty-rt", display_name="empty-rt", runtime_type="vllm_docker",
                 endpoint="http://127.0.0.1:1", model_identifier="model-a", enabled=True)
    async_session.add(rt)
    await async_session.commit()
    await async_session.refresh(rt)
    agent = await _agent(async_session, name="PluginEmpty", agent_runtime="cli-bridge",
                         runtime_id=rt.id, cli_plugins=[])

    resp = await auth_client.patch(
        f"/api/v1/agents/{agent.id}/skills",
        json={"update_cli_plugins": True, "cli_plugins": []},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["cli_synced"] is False
    assert "plugin library missing or empty" in body["cli_note"]
    assert calls == []


# ─────────── install notes stay as they were (capability registry) ───────────
#
# The capability registry (services/capabilities.py) now decides "does this
# harness load the kind" for both the install executor and the read API. The
# notes the installer reports must not drift with that move: these are the
# exact strings the executor reported before the registry existed.


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["skill", "plugin", "mcp"])
@pytest.mark.parametrize("harness", ["hermes", None])
async def test_host_without_native_launcher_keeps_its_exact_note(
    async_session: AsyncSession, tmp_path: Path, kind: str, harness,
):
    agent = await _agent(async_session, name=f"HostNote-{harness}-{kind}",
                         agent_runtime="host", harness=harness,
                         workspace_path=str(tmp_path / "ws"))
    from app.services.install_executor import _trigger_sync_config

    with patch("app.services.docker_agent_sync.sync_host_agent_files",
               new_callable=AsyncMock) as mock_sync:
        report = await _trigger_sync_config(agent.id, kind)

    mock_sync.assert_not_awaited()
    assert report == {
        "runtime": "host", "harness": harness, "status": "not_applied",
        "note": f"host harness {harness!r} has no MC-managed {kind} folder; "
                "install it in that harness's own config",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["plugin", "mcp"])
async def test_host_claude_plugin_and_mcp_keep_their_exact_note(
    async_session: AsyncSession, tmp_path: Path, kind: str,
):
    agent = await _agent(async_session, name=f"HostExact-{kind}", agent_runtime="host",
                         harness="claude", workspace_path=str(tmp_path / "ws"))
    from app.services.install_executor import _trigger_sync_config

    with patch("app.services.docker_agent_sync.sync_host_agent_files",
               new_callable=AsyncMock) as mock_sync:
        report = await _trigger_sync_config(agent.id, kind)

    mock_sync.assert_not_awaited()
    assert report == {
        "runtime": "host", "harness": "claude", "status": "not_applied",
        "note": f"host claude agents get no MC-managed {kind} config; "
                "only skills are written for host agents",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("harness,kind", [("omp", "plugin"), ("omp", "mcp"),
                                          ("kimi", "skill"), ("kimi", "plugin")])
async def test_container_harness_that_does_not_load_keeps_its_exact_note(
    async_session: AsyncSession, harness: str, kind: str,
):
    agent = await _agent(async_session, name=f"DockNote-{harness}-{kind}",
                         agent_runtime="cli-bridge", harness=harness)
    from app.services.install_executor import _trigger_sync_config

    p_sync, p_restart, p_mcp = _docker_patches()
    with p_sync, p_restart as mock_restart, p_mcp:
        report = await _trigger_sync_config(agent.id, kind)

    mock_restart.assert_not_called()
    assert report == {
        "runtime": "cli-bridge", "harness": harness, "status": "not_applied",
        "note": f"harness {harness} does not read MC-managed {kind} files",
    }


@pytest.mark.asyncio
async def test_host_unknown_kind_fails_closed(async_session: AsyncSession, tmp_path: Path):
    """Any reason other than None is not_applied — an unknown kind must not
    slip into the skill sync of a native-launcher host agent."""
    agent = await _agent(async_session, name="HostUnknownKind", agent_runtime="host",
                         harness="claude", workspace_path=str(tmp_path / "ws"))
    from app.services.install_executor import _trigger_sync_config

    with patch("app.services.docker_agent_sync.sync_host_agent_files",
               new_callable=AsyncMock) as mock_sync:
        report = await _trigger_sync_config(agent.id, "no-such-kind")

    mock_sync.assert_not_awaited()
    assert report["status"] == "not_applied"
    assert report["runtime"] == "host"
    assert "unknown capability kind 'no-such-kind'" in report["note"]


@pytest.mark.asyncio
async def test_container_unknown_kind_has_its_own_note(async_session: AsyncSession):
    """Not "harness does not read ... files" — that reads as "files written"."""
    agent = await _agent(async_session, name="DockUnknownKind", agent_runtime="cli-bridge",
                         harness="claude")
    from app.services.install_executor import _trigger_sync_config

    p_sync, p_restart, p_mcp = _docker_patches()
    with p_sync as mock_sync, p_restart as mock_restart, p_mcp:
        report = await _trigger_sync_config(agent.id, "no-such-kind")

    mock_sync.assert_not_awaited()
    mock_restart.assert_not_called()
    assert report["status"] == "not_applied"
    assert "unknown capability kind 'no-such-kind'" in report["note"]
    assert "does not read" not in report["note"]
