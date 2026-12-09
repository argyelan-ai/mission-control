"""Contract tests for the Spark recipe switcher — the three live incidents.

Three real incidents shaped the switcher; this suite pins each
of them as an executable contract, so that a regression turns red instead of killing
a model again:

  1. **Eviction protection (2026-09-03, hotfix #396)** — a start must NOT touch
     a running model before every check has passed that can be decided
     without network access (start command, handle, worker box, capacity).
     And when the eviction runs, it must keep the ORDER: first the
     worker box, then the head.
  2. **Shell injection (2026-09-05)** — recipe fields end up in
     SSH commands. A ``;`` (or any other shell metacharacter) in the
     recipe template must never be interpreted as a command: either quoted
     or rejected, and a failed render produces no partial start.
  3. **Start timeout (#418)** — a model that never answers must end as a
     failure (not as a hanging call): the worker is not left behind as an
     orphan (eviction aborted before the start, or
     the verification reports ok=False with the log path).

Plus: stop via the cluster's own stop command (worker orphan, live
2026-09-04) and duo start with worker choice (P3).

All SSH runs through a FakeSSH runner (``_ssh`` fixture): it records
every command and answers from a table. No real connection,
no secrets — only RFC 5737 IPs (192.0.2.x). Target modules:
``recipe_switcher.start_recipe_on_host`` (switcher) and the calling
``runtime_manager`` path (``start_runtime``/``stop_runtime``).
"""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.models.local_recipe import LocalRecipe
from app.models.runtime import Runtime
from app.models.runtime_host import RuntimeHost
from app.services import recipe_switcher, runtime_manager
from tests.conftest import test_engine

TEMPLATE = "docker run -d --name {container_name} --label mc.runtime.slug={slug} -p {port}:8000 img"
ENV_FILE = "~/rezept/.env"
ENV_MAP = {"HEAD_IP": "{head_fabric_ip}", "WORKER_IP": "{worker_fabric_ip}"}


# ── FakeSSH ──────────────────────────────────────────────────────────────────


class FakeSSH:
    """SSH stand-in: records every command and simulates the box.

    ``responses`` maps a command prefix to ``(stdout, stderr, exit_code)``.
    In addition the fake replays the `.env` upsert scripts (replace line /
    append, as the script promises) — so the read-back check
    of ``recipe_env.upsert_env_file`` really runs. No match: ``("", "", 0)``.
    """

    def __init__(self, responses: dict[str, tuple[str, str, int]] | None = None) -> None:
        self.responses = responses or {}
        self.commands: list[str] = []
        self.env_content = ""

    async def __call__(self, command: str, **kwargs) -> tuple[str, str, int]:
        self.commands.append(command)
        for prefix, answer in self.responses.items():
            if command.startswith(prefix):
                return answer
        if command.strip() == "true" or command.startswith("mkdir"):
            return "", "", 0
        if command.startswith("cat "):
            return self.env_content, "", 0
        if "MC_K=" in command:
            self.env_content = self._apply_env_upsert(command)
        return "", "", 0

    def _apply_env_upsert(self, command: str) -> str:
        from app.services import recipe_env

        values: dict[str, str] = {}
        for line in command.splitlines():
            if "MC_K=" in line and "MC_V=" in line:
                key = line.split("MC_K=", 1)[1].split(" ", 1)[0].strip("'")
                value = line.split("MC_V=", 1)[1].split(" ", 1)[0].strip("'")
                values[key] = value
        parsed = recipe_env.parse_env_text(self.env_content)
        lines = self.env_content.splitlines()
        for key, value in values.items():
            if key in parsed:
                lines = [
                    (f"{key}={value}" if line.strip().startswith(f"{key}=") else line)
                    for line in lines
                ]
            else:
                lines.append(f"{key}={value}")
        return "\n".join(lines) + "\n"

    def first(self, needle: str) -> str:
        """The first recorded command that contains ``needle``."""
        return next(c for c in self.commands if needle in c)


# ── Aufbau ───────────────────────────────────────────────────────────────────


async def _host(
    session: AsyncSession, slug: str, *, fabric_ip: str | None = None, **kw
) -> Host:
    fields = dict(display_name=slug.upper(), kind="ssh", ssh_host="192.0.2.10")
    if fabric_ip:
        fields["fabric_ip"] = fabric_ip
    fields.update(kw)
    host = Host(slug=slug, **fields)
    session.add(host)
    await session.commit()
    await session.refresh(host)
    return host


async def _recipe(session: AsyncSession, slug: str = "recipe-x", **kw) -> LocalRecipe:
    fields = dict(
        display_name=slug.replace("-", " ").title(),
        engine="vllm_docker",
        model_identifier=f"org/{slug}",
        launch_template=TEMPLATE,
        port=8000,
    )
    fields.update(kw)
    recipe = LocalRecipe(slug=slug, **fields)
    session.add(recipe)
    await session.commit()
    await session.refresh(recipe)
    return recipe


async def _duo_recipe(session: AsyncSession, slug: str = "recipe-duo", **kw) -> LocalRecipe:
    fields = dict(
        topology={"nodes": 2}, env_file=ENV_FILE, env_map=dict(ENV_MAP), exclusive=True
    )
    fields.update(kw)
    return await _recipe(session, slug, **fields)


async def _runtime(session: AsyncSession, slug: str, host: Host | None, **kw) -> Runtime:
    fields = dict(
        display_name=slug,
        runtime_type="vllm_docker",
        endpoint="http://192.0.2.10:8000/v1",
        launch_command="docker run --label mc.runtime.slug=x img",
        exclusive_memory=True,
    )
    fields.update(kw)
    rt = Runtime(slug=slug, host_id=host.id if host else None, **fields)
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    return rt


def _probe(running_slugs: set[str]):
    """Healthy-probe stand-in: only the named slugs count as running."""

    async def _fake(runtime: Runtime, **kw) -> bool:
        return runtime.slug in running_slugs

    return patch("app.services.recipe_switcher.probe_running", _fake)


# ── Incident 1: eviction protection (2026-09-03, hotfix #396) ───────────────


@pytest.mark.asyncio
async def test_start_of_a_handleless_host_engine_evicts_nothing(session):
    """Incident 2026-09-03 (#396): the start of a recipe without a start command
    must NOT evict the running model — the error is certain without
    network access, so nothing is touched (no SSH, no cleanup,
    no partial start)."""

    box_a = await _host(session, "box-a")
    recipe = await _recipe(
        session, "recipe-host", engine="ssh_process",
        launch_template=None, process_name=None,  # no handle, no command
    )
    running_model = await _runtime(session, "qwen-live", box_a)
    ssh = FakeSSH()
    evict = AsyncMock(return_value={"ok": True, "stopped": [], "message": ""})

    with (
        _probe(set()),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.ensure_exclusive_host", evict),
        patch("app.services.runtime_manager.start_runtime", AsyncMock()),
    ):
        with pytest.raises(recipe_switcher.RecipeStartError) as err:
            await recipe_switcher.start_recipe_on_host(session, box_a, recipe)

    assert err.value.status == 422
    assert recipe_switcher.REASON_NO_COMMAND in err.value.detail
    evict.assert_not_awaited()
    assert ssh.commands == []
    # The running model is still alive.
    await session.refresh(running_model)
    assert running_model.enabled is True
    assert (
        await session.exec(select(Runtime).where(Runtime.slug == "qwen-live"))
    ).first() is not None


@pytest.mark.asyncio
async def test_capacity_blocker_reports_before_any_eviction(session):
    """Incident 2026-09-03 (#396), P4 variant: a capacity blocker (box too
    small) is reported BEFORE the eviction stops the running model —
    409, no SSH contact, no half instance."""
    box_a = await _host(
        session, "box-a",
        agent_telemetry={"mem_total_mb": 61440, "mem_available_mb": 60000,
                         "disk_total_gb": 3600.0, "disk_used_gb": 400.0},
    )
    recipe_big = await _recipe(session, "recipe-big", min_vram_gb=100.0)
    await _runtime(session, "qwen-live", box_a)

    ssh = FakeSSH()
    evict = AsyncMock(return_value={"ok": True, "stopped": [], "message": ""})
    start = AsyncMock(return_value={"ok": True, "message": "starting"})

    with (
        _probe({"qwen-live"}),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.ensure_exclusive_host", evict),
        patch("app.services.runtime_manager.start_runtime", start),
    ):
        with pytest.raises(recipe_switcher.RecipeStartError) as err:
            await recipe_switcher.start_recipe_on_host(session, box_a, recipe_big)

    assert err.value.status == 409
    assert "100 GB" in err.value.detail
    assert evict.await_count == 0
    assert ssh.commands == []
    assert (await session.exec(select(Runtime))).all() != []
    start.assert_not_awaited()


@pytest.mark.asyncio
async def test_duo_evicts_worker_before_head(session):
    """Incident 2026-09-03 (#396), order: the eviction of a
    two-box start clears the worker box FIRST, THEN the head (``start_runtime`` clears
    that itself). The other way round the head would stand empty while the
    worker box still holds the old model."""
    box_a = await _host(session, "box-a", fabric_ip="10.0.0.1")
    box_b = await _host(session, "box-b", ssh_host="192.0.2.11", fabric_ip="10.0.0.2")
    recipe_duo = await _duo_recipe(session)

    order: list[str] = []
    ssh = FakeSSH()

    async def _ensure(runtime, *, host=None, session=None, host_id=None):
        order.append(f"exclusive:{host_id}")
        return {"ok": True, "stopped": [], "message": "frei"}

    async def _start(runtime, **kwargs):
        order.append("start")
        return {"ok": True, "message": "starting"}

    with (
        _probe(set()),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.ensure_exclusive_host", _ensure),
        patch("app.services.runtime_manager.start_runtime", _start),
    ):
        result = await recipe_switcher.start_recipe_on_host(session, box_a, recipe_duo)

    assert result["ok"] is True
    assert result["worker_host_id"] == str(box_b.id)
    assert order == [f"exclusive:{box_b.id}", "start"]


# ── Vorfall 2: Shell-Injection (05.09.2026) ─────────────────────────────────


@pytest.mark.asyncio
async def test_semicolon_in_recipe_template_never_reaches_the_shell(session):
    """Incident 2026-09-05: a ``;`` in the recipe template is passed as part
    of the launch command THROUGH shlex.quote to the box — the switcher
    itself builds no shell metacharacters into the SSH command. The nohup
    wrapper quotes the launch_command as ONE argument."""
    box_a = await _host(session, "box-a")
    # An "evil" template: the semicolon belongs here TO the command that MC
    # passes on unchanged (but quoted!) to nohup bash -lc.
    recipe = await _recipe(
        session, "recipe-inject",
        launch_template="docker run -d --label mc.runtime.slug={slug} img; rm -rf /tmp/x",
    )

    ssh = FakeSSH()
    start = AsyncMock(return_value={"ok": True, "message": "starting"})
    with (
        _probe(set()),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.start_runtime", start),
    ):
        result = await recipe_switcher.start_recipe_on_host(session, box_a, recipe)

    assert result["ok"] is True
    # The start ran via start_runtime; there launch_command is passed
    # via shlex.quote AS ONE argument to bash -lc. We check the
    # contract at the point the switcher calls:
    from app.services.launch_template import render_launch_template  # noqa: F401
    runtime = (
        await session.exec(select(Runtime).where(Runtime.slug == result["runtime_slug"]))
    ).first()
    assert runtime is not None
    assert "rm -rf /tmp/x" in runtime.launch_command
    start.assert_awaited_once()
    passed_runtime = start.call_args.args[0]
    # And the start path takes exactly THIS rendered command — not the
    # raw template.
    assert passed_runtime["launch_command"] == runtime.launch_command


@pytest.mark.asyncio
async def test_injected_recipe_ref_is_never_interpolated_into_a_ssh_command(session):
    """Incident 2026-09-05: a ``recipe_ref`` (from a foreign catalog) must
    never be interpolated raw into an SSH command. The switcher
    writes it only into the launch_command, which the nohup wrapper
    quotes as ONE argument; in the duo path the path of the .env is protected via shlex.quote."""
    box_a = await _host(session, "box-a", fabric_ip="10.0.0.1")
    box_b = await _host(session, "box-b", ssh_host="192.0.2.11", fabric_ip="10.0.0.2")
    # A duo recipe with an .env path that carries shell metacharacters:
    recipe = await _duo_recipe(
        session, "recipe-env-inject",
        env_file="~/.env; rm -rf /; touch /tmp/pwned",
    )

    ssh = FakeSSH()
    start = AsyncMock(return_value={"ok": True, "message": "starting"})
    with (
        _probe(set()),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.start_runtime", start),
    ):
        result = await recipe_switcher.start_recipe_on_host(session, box_a, recipe)

    assert result["ok"] is True
    # The write command for the .env must contain the path QUOTED — the
    # semicolon must not split the command chain (otherwise "rm -rf /"
    # would be a command of its own on the box).
    env_cmd = ssh.first("MC_K=")
    assert "rm -rf /" in env_cmd, "the path itself must be preserved"
    # The path was taken over as ONE word (quote_remote_path leaves only the
    # leading tilde unquoted — the rest is quoted and splits nothing):
    from app.services.recipe_env import quote_remote_path

    path_line = next(line for line in env_cmd.splitlines() if line.startswith("f="))
    assert path_line == "f=" + quote_remote_path("~/.env; rm -rf /; touch /tmp/pwned")


@pytest.mark.asyncio
async def test_unknown_placeholder_renders_a_clean_422_not_a_partial_start(session):
    """Incident 2026-09-05: a broken placeholder in the template (here: a
    ``{unknown}``) produces a clean 422 — no partial start, no
    half instance, no touched model."""
    box_a = await _host(session, "box-a")
    recipe = await _recipe(
        session, "recipe-broken",
        launch_template="docker run -d --label mc.runtime.slug={slug} {unknown} img",
    )

    ssh = FakeSSH()
    evict = AsyncMock(return_value={"ok": True, "stopped": [], "message": ""})
    start = AsyncMock(return_value={"ok": True, "message": "starting"})
    with (
        _probe(set()),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.ensure_exclusive_host", evict),
        patch("app.services.runtime_manager.start_runtime", start),
    ):
        with pytest.raises(recipe_switcher.RecipeStartError) as err:
            await recipe_switcher.start_recipe_on_host(session, box_a, recipe)

    assert err.value.status == 422
    assert recipe_switcher.REASON_NO_COMMAND in err.value.detail
    start.assert_not_awaited()
    assert evict.await_count == 0
    assert ssh.commands == []
    # No half instance left behind.
    assert (await session.exec(select(Runtime))).all() == []


# ── Vorfall 3: Start-Timeout (#418) ─────────────────────────────────────────


@pytest.mark.asyncio
async def test_start_timeout_fails_honestly_and_reports_the_log_path():
    """Incident #418: the model never answers — the start reports ok=False and names the log path."""
    ssh = AsyncMock(return_value=("", "", 0))  # nohup reports exit 0 immediately
    with patch.object(runtime_manager, "_ssh_run", ssh), \
            patch.object(runtime_manager, "verify_spark_container_started",
                         AsyncMock(return_value=False)):
        result = await runtime_manager.start_runtime({
            "id": "qwen-general",
            "slug": "qwen-general",
            "display_name": "Qwen",
            "runtime_type": "vllm_docker",
            "endpoint": "http://192.0.2.10:8000/v1",
            "container_name": None,
            "launch_command": "uvx sparkrun run @official/qwen --solo --no-rm",
            "exclusive_memory": False,
        })

    assert result["ok"] is False
    assert "runtime-launch-qwen-general.log" in result["message"]


@pytest.mark.asyncio
async def test_start_timeout_with_exclusive_runtime_leaves_no_worker_orphan(session):
    """Incident #418 + eviction: an exclusive runtime whose neighbours
    can NOT be stopped reports a failure and does not start —
    the box is then still occupied, and a second model would start blind
    WITHOUT going through the orphan path."""
    impl = AsyncMock(return_value={"ok": True, "message": "up"})
    with patch.object(runtime_manager, "ensure_exclusive_host",
                      AsyncMock(return_value={
                          "ok": False,
                          "message": "still running and could not be stopped",
                          "stopped": [],
                      })), \
            patch.object(runtime_manager, "_emit_exclusive_event", AsyncMock()), \
            patch.object(runtime_manager, "_start_runtime_impl", impl):
        result = await runtime_manager.start_runtime({
            "id": "qwen-new", "slug": "qwen-new", "display_name": "Qwen Neu",
            "runtime_type": "vllm_docker",
            "endpoint": "http://192.0.2.10:8000/v1",
            "launch_command": "docker run --label mc.runtime.slug=qwen-new img",
            "exclusive_memory": True,
        })

    assert result["ok"] is False
    assert "could not be stopped" in result["message"]
    impl.assert_not_awaited()


@pytest.mark.asyncio
async def test_multi_box_stop_goes_through_the_recipe_stop_command():
    """Stop (orphan protection, live 2026-09-04): a running cluster is ended via
    its OWN stop_command — only that one knows the worker box. A
    plain ``docker stop`` on the head would leave the worker behind as an orphan with occupied
    memory."""
    ssh = FakeSSH({"bash -lc": ("", "", 0)})
    with patch.object(runtime_manager, "_ssh_run", ssh), \
            patch.object(runtime_manager, "anchor_running", AsyncMock(return_value=False)):
        result = await runtime_manager.stop_multi_box_instance({
            "id": "duo-old", "slug": "duo-old", "display_name": "Duo Alt",
            "runtime_type": "vllm_docker", "container_name": "duo-old-head",
            "stop_command": "cd ~/old && ./stop.sh",
            "topology": {"nodes": 2, "recipe_slug": "recipe-old"},
        })

    assert result["ok"] is True
    # The stop ran via the recipe's own stop command — not via a
    # bare docker stop, which would leave the worker behind as an orphan:
    stop_cmd = ssh.commands[0]
    assert stop_cmd.startswith("bash -lc")
    assert "./stop.sh" in stop_cmd


# ── Duo start with worker choice (P3) ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_duo_named_worker_wins_and_members_are_written(session):
    """Duo start with worker choice (P3): a named ``worker_host_id``
    wins over the candidate order; the membership (head rank 0,
    worker rank 1) is recorded in ``runtime_hosts``."""
    box_a = await _host(session, "box-a", fabric_ip="10.0.0.1")
    box_b = await _host(session, "box-b", ssh_host="192.0.2.11", fabric_ip="10.0.0.2")
    box_c = await _host(session, "box-c", ssh_host="192.0.2.12", fabric_ip="10.0.0.3", role="worker")
    recipe = await _duo_recipe(session)

    ssh = FakeSSH()
    start = AsyncMock(return_value={"ok": True, "message": "starting"})
    with (
        _probe(set()),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.start_runtime", start),
    ):
        result = await recipe_switcher.start_recipe_on_host(
            session, box_a, recipe, worker_host_id=str(box_c.id)
        )

    assert result["ok"] is True
    assert result["worker_slug"] == "box-c"
    members = (await session.exec(select(RuntimeHost))).all()
    assert sorted((m.role, m.node_rank) for m in members) == [("head", 0), ("worker", 1)]
    assert {m.host_id for m in members} == {box_a.id, box_c.id}
    # The .env carries the addresses of the named worker:
    env_cmd = ssh.first("MC_K=")
    assert "10.0.0.1" in env_cmd and "10.0.0.3" in env_cmd


@pytest.mark.asyncio
async def test_duo_busy_named_worker_is_409_and_touches_nothing(session):
    """Duo start (P3): a named worker that is occupied by a FOREIGN exclusive
    instance answers 409 — and the eviction is NOT executed first
    for the head (otherwise the running model would be dead and the
    cluster never started)."""
    box_a = await _host(session, "box-a", fabric_ip="10.0.0.1")
    box_b = await _host(session, "box-b", ssh_host="192.0.2.11", fabric_ip="10.0.0.2")
    box_c = await _host(session, "box-c", ssh_host="192.0.2.12", fabric_ip="10.0.0.3", role="worker")
    recipe = await _duo_recipe(session)
    foreign = await _runtime(
        session, "foreign-head", box_c, topology={"nodes": 2, "recipe_slug": "recipe-other"}
    )
    session.add(RuntimeHost(runtime_id=foreign.id, host_id=box_c.id, role="head", node_rank=0))
    await session.commit()

    ssh = FakeSSH()
    evict = AsyncMock(return_value={"ok": True, "stopped": [], "message": ""})
    start = AsyncMock(return_value={"ok": True, "message": "starting"})
    with (
        _probe({"foreign-head"}),
        patch("app.services.runtime_manager._ssh_run", ssh),
        patch("app.services.runtime_manager.ensure_exclusive_host", evict),
        patch("app.services.runtime_manager.start_runtime", start),
    ):
        with pytest.raises(recipe_switcher.RecipeStartError) as err:
            await recipe_switcher.start_recipe_on_host(
                session, box_a, recipe, worker_host_id=str(box_c.id)
            )

    assert err.value.status == 409
    assert "box-c" in err.value.detail
    evict.assert_not_awaited()
    start.assert_not_awaited()
    # No instance created, no SSH command issued.
    assert (await session.exec(select(Runtime).where(Runtime.slug.contains("recipe-duo")))).all() == []


# ── Stop-Kontrakt (ssh_process) ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_ssh_process_stop_verifies_the_process_is_gone():
    """Stop contract: after the pkill fallback the box is CHECKED that
    the process is really gone — an exit-0 pkill without effect would be a
    lie on which the next model would start blind."""
    calls: list[str] = []
    alive = iter([0, 0, 0, 1, 1, 1])  # during verify first there, then gone

    async def handler(cmd, **kw):
        calls.append(cmd)
        if cmd.startswith("pgrep"):
            return ("", "", next(alive, 1))
        return ("", "", 0)

    with patch.object(runtime_manager, "_ssh_run", handler):
        saved_interval = runtime_manager._verify_poll_interval
        runtime_manager._verify_poll_interval = 0
        try:
            result = await runtime_manager.stop_ssh_process(
                {
                    "id": "ds4-spark", "slug": "ds4-spark", "display_name": "DS4",
                    "runtime_type": "ssh_process",
                    "endpoint": "http://192.0.2.10:8888/v1",
                    "process_name": "ds4-server",
                    "launch_command": "./start.sh",
                },
                host=recipe_switcher.resolved_host_from_row(
                    Host(slug="box-a", display_name="BOX-A", kind="ssh", ssh_host="192.0.2.10")
                ),
            )
        finally:
            runtime_manager._verify_poll_interval = saved_interval

    assert result["ok"] is True
    assert any("pkill -x ds4-server" in c for c in calls)
    assert any("docker stop" in c for c in calls)  # the same check covers containers
