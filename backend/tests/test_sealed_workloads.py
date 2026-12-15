"""ADR-114 PR D — rendering of sealed workloads and the outside check.

Unit level, no Docker: the sealed container profile, the guard service, the
bindings file, the generated block in the fleet file (and that the fleet
file stays byte-identical when nothing is declared), the merged-config
check, the ``docker inspect`` check, the drift rule. The same checks run
against real containers in the CI job (``scripts/tests/sealed_egress``).
"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
import yaml

from app.egress_proxy.binding import PLACEHOLDER_TOKEN
from app.egress_proxy.bindings_file import load_bindings
from app.egress_proxy.profile import load_profile
from app.services import sealed_workloads as sw
from app.services.compose_renderer import render_compose_agents, write_compose_agents

REPO = Path(__file__).resolve().parents[2]
TEMPLATE = (REPO / "docker" / "docker-compose.agents.example.yml").read_text(encoding="utf-8")
BACKEND = REPO / "backend"
# The guard runs from the backend image exactly as the main compose file names it.
BACKEND_IMAGE = yaml.safe_load((REPO / "docker-compose.yml").read_text())["services"]["backend"]["image"]


def apply(content, workloads):
    return sw.apply_sealed_section(content, workloads, guard_image=sw.backend_image_ref(REPO / "docker-compose.yml"))


def wl(slug: str = "reader", **kw) -> sw.SealedWorkload:
    base = dict(slug=slug, image="mc-sealed-probe:latest", user="10001:10001",
                model_target="http://192.0.2.10:8000", model_id="probe-model")
    base.update(kw)
    return sw.SealedWorkload(**base)


@pytest.fixture(autouse=True)
def _patch_compose_redis(fake_redis):
    async def _get_redis():
        return fake_redis
    with patch("app.services.compose_renderer.get_redis", _get_redis):
        yield


# ── nothing declared → nothing changes ──────────────────────────────────────


def test_none_leaves_the_fleet_file_byte_identical():
    assert apply(TEMPLATE, None) == TEMPLATE


def test_none_keeps_an_existing_block_untouched():
    """Today's callers pass nothing: a block rendered by the right-hand
    build must survive their renders (only a list is authoritative)."""
    once = apply(TEMPLATE, [wl()])
    assert apply(once, None) == once


@pytest.mark.asyncio
async def test_existing_block_survives_a_render_without_declaration(async_session, tmp_path):
    path = tmp_path / "docker-compose.agents.yml"
    path.write_text(apply(TEMPLATE, [wl()]), encoding="utf-8")
    out = await render_compose_agents(async_session, compose_path=path)
    assert {"egress-guard", "mc-sealed-reader"} <= set(_services(out))


@pytest.mark.asyncio
async def test_renderer_default_is_unchanged_output(async_session, tmp_path):
    path = tmp_path / "docker-compose.agents.yml"
    path.write_text(TEMPLATE, encoding="utf-8")
    plain = await render_compose_agents(async_session, compose_path=path)
    explicit_none = await render_compose_agents(async_session, compose_path=path, sealed_workloads=None)
    assert plain == explicit_none
    assert "egress" not in plain and "mc-sealed" not in plain


@pytest.mark.asyncio
async def test_write_without_declaration_writes_no_bindings_file(async_session, tmp_path):
    path = tmp_path / "docker-compose.agents.yml"
    path.write_text(TEMPLATE, encoding="utf-8")
    await write_compose_agents(async_session, compose_path=path)
    assert not (tmp_path / "egress").exists()


# ── the rendered block ──────────────────────────────────────────────────────


def _services(text: str) -> dict:
    return yaml.safe_load(text)["services"]


def test_block_lands_inside_services_and_volumes():
    out = apply(TEMPLATE, [wl()])
    doc = yaml.safe_load(out)
    assert set(doc["services"]) == {"egress-guard", "mc-sealed-reader"}
    assert {"mc-egress-reader", "mc-egress-audit", "mc_shared_deliverables"} <= set(doc["volumes"])
    assert doc["volumes"]["mc-egress-reader"]["name"] == "mc-egress-reader"
    assert "networks" in doc  # siblings intact


def test_render_is_idempotent_and_replaceable():
    once = apply(TEMPLATE, [wl()])
    assert apply(once, [wl()]) == once
    two = apply(once, [wl(), wl("second")])
    assert set(_services(two)) == {"egress-guard", "mc-sealed-reader", "mc-sealed-second"}
    assert two.count(sw.BEGIN_SERVICES) == 1


def test_empty_list_removes_the_block_and_restores_the_template():
    once = apply(TEMPLATE, [wl()])
    assert apply(once, []) == TEMPLATE


def test_block_coexists_with_agent_blocks():
    from app.services.compose_renderer import _insert_new_agent_blocks
    with_agent = _insert_new_agent_blocks(TEMPLATE, [("alpha", None)], vault_writers=set())
    out = apply(with_agent, [wl()])
    assert set(_services(out)) == {"mc-agent-alpha", "egress-guard", "mc-sealed-reader"}
    again = _insert_new_agent_blocks(out, [("beta", None)], vault_writers=set())
    assert set(_services(again)) == {"mc-agent-alpha", "mc-agent-beta", "egress-guard", "mc-sealed-reader"}


def test_sealed_container_profile():
    svc = _services(apply(TEMPLATE, [wl()]))["mc-sealed-reader"]
    assert svc["network_mode"] == "none"
    assert "networks" not in svc and "env_file" not in svc and "<<" not in svc
    assert svc["cap_drop"] == ["ALL"]
    assert svc["security_opt"] == ["no-new-privileges:true"]
    assert svc["read_only"] is True and svc["ipc"] == "private"
    assert svc["user"] == "10001:10001"
    assert svc["volumes"][0] == "mc-egress-reader:/run/mc-egress:ro"
    assert all("nosuid" in t and "nodev" in t for t in svc["tmpfs"])
    assert svc["pids_limit"] and svc["mem_limit"]
    assert svc["labels"]["mc.seal"] == "1"
    env = svc["environment"]
    assert env["MC_API_URL"] == "http://127.0.0.1:18080/mc"
    assert env["OPENAI_BASE_URL"] == "http://127.0.0.1:18080/model/v1"
    assert env["MC_TOKEN"] == env["OPENAI_API_KEY"] == PLACEHOLDER_TOKEN
    assert env["MC_AGENT_TOKEN"] == PLACEHOLDER_TOKEN  # mc-mcp agent mode (S1r)
    assert env["MC_SEAL_PROFILE_HASH"] == load_profile("sealed.reader").hash
    assert not any("${" in str(v) for v in env.values())


def test_guard_service_hardening_is_pinned():
    """ADR-114 §2: uid 0 only for the fresh-volume bind, everything else shut."""
    g = _services(apply(TEMPLATE, [wl(), wl(slug="writer")]))["egress-guard"]
    assert g["user"] == "0"
    assert g["ipc"] == "private"
    assert g["cap_drop"] == ["ALL"] and "cap_add" not in g
    assert g["security_opt"] == ["no-new-privileges:true"]
    assert g["read_only"] is True
    assert "privileged" not in g and "network_mode" not in g
    assert "env_file" not in g and "pid" not in g
    host_binds = [v for v in g["volumes"] if v.split(":", 1)[0].startswith((".", "/", "~", "$"))]
    assert host_binds == ["./docker/egress:/etc/mc-egress:ro"]
    named = [v for v in g["volumes"] if v not in host_binds]
    assert sorted(named) == sorted([
        "mc-egress-audit:/var/log/mc-egress:rw",
        "mc-egress-reader:/run/mc-egress/reader:rw",
        "mc-egress-writer:/run/mc-egress/writer:rw",
    ])
    # and the merged-config check holds the same line
    assert sw.check_guard_service_config(g) == []


@pytest.mark.parametrize("change, violation", [
    ({"ipc": "shareable"}, "ipc"),
    ({"user": "1000"}, "user"),
    ({"cap_drop": []}, "cap_drop"),
    ({"security_opt": []}, "no_new_privileges"),
    ({"read_only": False}, "read_only"),
])
def test_guard_config_check_refuses_weakening(change, violation):
    g = _services(apply(TEMPLATE, [wl()]))["egress-guard"]
    g.update(change)
    problems = sw.check_guard_service_config(g)
    assert any(violation in p for p in problems), problems


def test_guard_config_check_refuses_a_host_bind():
    g = _services(apply(TEMPLATE, [wl()]))["egress-guard"]
    g["volumes"] = g["volumes"] + ["/var/run/docker.sock:/var/run/docker.sock"]
    assert sw.check_guard_service_config(g)


def test_guard_service_profile():
    svc = _services(apply(TEMPLATE, [wl(), wl("second", model_needs_key=True)]))["egress-guard"]
    assert svc["image"] == BACKEND_IMAGE
    assert svc["entrypoint"] == ["python", "-m", "app.egress_proxy"]
    assert svc["user"] == "0" and svc["cap_drop"] == ["ALL"]
    assert svc["security_opt"] == ["no-new-privileges:true"] and svc["read_only"] is True
    assert svc["networks"] == ["mission-control_default"]
    assert "./docker/egress:/etc/mc-egress:ro" in svc["volumes"]
    assert "mc-egress-reader:/run/mc-egress/reader:rw" in svc["volumes"]
    assert "mc-egress-second:/run/mc-egress/second:rw" in svc["volumes"]
    env = svc["environment"]
    assert env["MC_TOKEN_READER"] == "${MC_TOKEN_READER:-}"
    assert env["MC_MODEL_KEY_SECOND"] == "${MC_MODEL_KEY_SECOND:-}"
    assert "MC_MODEL_KEY_READER" not in env
    assert not {"DATABASE_URL", "REDIS_URL", "INTERNAL_BOOTSTRAP_SECRET"} & set(env)
    assert not any("docker.sock" in v for v in svc["volumes"])


def test_bindings_file_is_what_the_guard_loads():
    raw = sw.render_bindings([wl(), wl("second", model_needs_key=True)])
    env = {"MC_TOKEN_READER": "t1", "MC_TOKEN_SECOND": "t2", "MC_MODEL_KEY_SECOND": "k2"}
    loaded = load_bindings(raw, env)
    assert loaded.refused == []
    assert [w.workload for w in loaded.workloads] == ["reader", "second"]
    doc = json.loads(raw)
    assert doc["v"] == 1
    assert doc["bindings"][0]["upstreams"]["mc"] == {"target": "http://backend:8000", "credential_env": "MC_TOKEN_READER"}
    assert "t1" not in raw.decode()


def test_write_bindings_file_mode_and_removal(tmp_path):
    d = tmp_path / "egress"
    p = sw.write_bindings_file(d, [wl()])
    assert p is not None and (p.stat().st_mode & 0o777) == 0o644
    assert (d.stat().st_mode & 0o777) == 0o755
    assert sw.write_bindings_file(d, []) is None and not p.exists()


@pytest.mark.asyncio
async def test_write_compose_agents_with_declaration(async_session, tmp_path):
    path = tmp_path / "docker-compose.agents.yml"
    path.write_text(TEMPLATE, encoding="utf-8")
    await write_compose_agents(async_session, compose_path=path, sealed_workloads=[wl()])
    assert "mc-sealed-reader" in _services(path.read_text())
    assert json.loads((tmp_path / "egress" / "bindings.json").read_text())["bindings"][0]["workload"] == "reader"
    # the last sealed workload goes → guard and workload services go, which
    # the "render dropped services" guard allows for the sealed block only
    await write_compose_agents(async_session, compose_path=path, sealed_workloads=[])
    assert path.read_text() == TEMPLATE
    assert not (tmp_path / "egress" / "bindings.json").exists()


# ── refused at render time ──────────────────────────────────────────────────


@pytest.mark.parametrize("workloads,code", [
    ([wl("a-b"), wl("a_b")], "slug_env_name_collision"),
    ([wl("x"), wl("x")], "slug_duplicate"),
    ([wl("audit")], "slug_invalid"),
    ([wl("Bad")], "slug_invalid"),
    ([wl(user="0")], "user_must_be_non_root"),
    ([wl(user="1000:0")], "user_must_be_non_root"),
    ([wl(user="agent")], "user_must_be_non_root"),
    ([wl(model_target="https://api.example.com")], "model_target_invalid"),
    ([wl(model_target="http://model-host:8000")], "model_target_not_private"),  # unclassifiable name
    ([wl(model_target="http://127.0.0.1:8000")], "model_target_not_private"),
    ([wl(model_target="http://169.254.169.254")], "model_target_not_private"),
    ([wl(model_target="http://192.0.2.10:8000/v1")], "model_target_invalid"),
    ([wl(environment={"GH_TOKEN": "x"})], "environment_credential_refused"),
    ([wl(environment={"MC_API_URL": "http://backend:8000"})], "environment_credential_refused"),
    ([wl(environment={"EXTRA": "${MC_TOKEN_READER}"})], "environment_interpolation_refused"),
    ([wl(volumes=(("s", "/run/mc-egress"),))], "mount_target_duplicate"),
    ([wl(volumes=(("s", "/a/../etc"),))], "mount_target_invalid"),
])
def test_refused_declarations(workloads, code):
    with pytest.raises(sw.SealedRenderError) as exc:
        apply(TEMPLATE, workloads)
    assert exc.value.code == code


# ── credential names: precise (S1r 2026-12-15) ─────────────────────────────

# A real credential name in a declared environment is refused; the sabotage
# list of the old substring rule's job, kept by the precise one.
REAL_CREDENTIAL_NAMES = [
    "MC_TOKEN", "MC_TOKEN_READER", "MC_TOKEN_X", "MC_MODEL_KEY_READER", "MC_MODEL_KEY",
    "MC_AGENT_TOKEN", "MC_AGENT_ENV_FILE", "MC_COMMS_SESSION_FILE",
    "GH_TOKEN", "GITHUB_TOKEN", "HF_TOKEN", "CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "XAI_API_KEY", "SERVICE_APIKEY", "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY", "JWT_SECRET_KEY", "CLIENT_SECRET", "DB_PASSWORD", "SMTP_PASSWD",
    "GPG_PASSPHRASE", "GOOGLE_APPLICATION_CREDENTIALS", "OAUTH_CLIENT", "SESSION_COOKIE",
    "HTTP_AUTHORIZATION", "DATABASE_URL", "REDIS_URL", "DOCKER_HOST", "SSH_AUTH_SOCK",
    "CLI_BRIDGE_TOKEN", "LOCAL_AUTH_TOKEN", "github_token", "ACCESS_TOKEN", "REFRESH_TOKEN",
]

# Harness settings that only look like one: counts and limits.
NOT_CREDENTIAL_NAMES = [
    "OMP_MAX_TOKENS", "MAX_TOKENS", "OMP_CONTEXT_WINDOW", "OMP_THINKING_BUDGET",
    "OMP_IMAGE_COUNT_BUDGET", "OMP_MODEL_INPUT", "TOKENIZERS_PARALLELISM", "GPG_KEY",
    "PYTHONPATH", "LD_LIBRARY_PATH", "MC_SEAL_PROFILE_HASH",
]


@pytest.mark.parametrize("name", REAL_CREDENTIAL_NAMES)
def test_real_credential_names_are_refused(name):
    assert sw.is_credential_name(name)
    with pytest.raises(sw.SealedRenderError) as exc:
        apply(TEMPLATE, [wl(environment={name.upper(): "x"})])
    assert exc.value.code == "environment_credential_refused"


@pytest.mark.parametrize("name", NOT_CREDENTIAL_NAMES)
def test_count_and_limit_names_are_not_credentials(name):
    assert not sw.is_credential_name(name)


def test_omp_max_tokens_renders_and_passes_every_check():
    """S1r: a sealed omp place must be able to set its output limit."""
    out = apply(TEMPLATE, [wl(environment={"OMP_MAX_TOKENS": "65536", "OMP_THINKING_BUDGET": "16384"})])
    svc = _services(out)["mc-sealed-reader"]
    assert svc["environment"]["OMP_MAX_TOKENS"] == "65536"
    assert sw.check_sealed_service_config("mc-sealed-reader", svc) == []


def test_sealed_environment_holds_no_real_credential():
    svc = _services(apply(TEMPLATE, [wl(environment={"OMP_MAX_TOKENS": "65536"})]))["mc-sealed-reader"]
    creds = {k: v for k, v in svc["environment"].items() if sw.is_credential_name(k)}
    assert set(creds) == {"MC_TOKEN", "MC_AGENT_TOKEN", "OPENAI_API_KEY"}
    assert set(creds.values()) == {PLACEHOLDER_TOKEN}


def test_declaring_mc_agent_token_is_refused_even_as_the_placeholder():
    with pytest.raises(sw.SealedRenderError) as exc:
        apply(TEMPLATE, [wl(environment={"MC_AGENT_TOKEN": PLACEHOLDER_TOKEN})])
    assert exc.value.code == "environment_credential_refused"


def test_real_mc_agent_token_in_the_running_container_is_caught():
    svc = _services(apply(TEMPLATE, [wl()]))["mc-sealed-reader"]
    svc["environment"]["MC_AGENT_TOKEN"] = "a-real-token"
    assert "mc-sealed-reader: credential_in_environment:MC_AGENT_TOKEN" in sw.check_sealed_service_config(
        "mc-sealed-reader", svc)


def test_public_model_target_is_refused(monkeypatch):
    """A cloud runtime on a sealed place is refused (ADR-110); the address
    knowledge is address_classify's — patched here so the repository names
    no public address."""
    monkeypatch.setattr(sw, "classify_address", lambda host: "public")
    with pytest.raises(sw.SealedRenderError) as exc:
        sw.validate_model_target("http://192.0.2.10:8000")
    assert exc.value.code == "model_target_not_private"


def test_guard_image_is_required_and_comes_from_the_main_compose_file(tmp_path):
    with pytest.raises(sw.SealedRenderError) as exc:
        sw.apply_sealed_section(TEMPLATE, [wl()])
    assert exc.value.code == "guard_image_unknown"
    assert sw.apply_sealed_section(TEMPLATE, [], guard_image=None) == TEMPLATE  # removing needs none
    broken = tmp_path / "docker-compose.yml"
    broken.write_text("services: {db: {image: postgres}}\n")
    with pytest.raises(sw.SealedRenderError):
        sw.backend_image_ref(broken)


@pytest.mark.asyncio
async def test_renderer_takes_the_guard_image_from_the_main_compose_file(async_session, tmp_path):
    path = tmp_path / "docker-compose.agents.yml"
    path.write_text(TEMPLATE, encoding="utf-8")
    out = await render_compose_agents(async_session, compose_path=path, sealed_workloads=[wl()])
    assert _services(out)["egress-guard"]["image"] == BACKEND_IMAGE


def test_tailnet_and_lan_model_targets_are_accepted():
    sw.validate_model_target("http://10.1.2.3:8000")
    sw.validate_model_target("http://[fd7a:115c:a1e0::5]:8000")  # tailnet IPv6 range


# ── merged compose config check (§1) ────────────────────────────────────────


def _config(changes: dict | None = None) -> dict:
    services = _services(apply(TEMPLATE, [wl()]))
    for (svc, key), value in (changes or {}).items():
        if value is None:
            services[svc].pop(key, None)
        else:
            services[svc][key] = value
    return {"services": services}


def test_compose_check_passes_on_the_render():
    assert sw.check_compose_config(_config()) == []


S = "mc-sealed-reader"


@pytest.mark.parametrize("change,violation", [
    ({(S, "network_mode"): "bridge"}, "network_mode_not_none"),
    ({(S, "networks"): ["mission-control_default"]}, "key_not_allowed:networks"),
    ({(S, "env_file"): ["docker/.env.shared"]}, "key_not_allowed:env_file"),
    ({(S, "cap_add"): ["NET_RAW"]}, "key_not_allowed:cap_add"),
    ({(S, "privileged"): True}, "key_not_allowed:privileged"),
    ({(S, "pid"): "host"}, "key_not_allowed:pid"),
    ({(S, "cap_drop"): None}, "cap_drop_not_all"),
    ({(S, "security_opt"): ["no-new-privileges:true", "seccomp=unconfined"]}, "security_opt_not_exactly"),
    ({(S, "read_only"): False}, "root_not_read_only"),
    ({(S, "ipc"): "shareable"}, "ipc_not_private"),
    ({(S, "user"): "0"}, "user_not_non_root"),
    ({(S, "volumes"): ["mc-egress-reader:/run/mc-egress:ro", "/var/run/docker.sock:/s"]}, "mount_not_named_volume"),
    ({(S, "volumes"): ["mc-egress-reader:/run/mc-egress:rw"]}, "egress_volume_not_own_read_only"),
    ({(S, "volumes"): ["mc-egress-other:/run/mc-egress:ro"]}, "egress_volume_not_own_read_only"),
    ({(S, "environment"): {"MC_TOKEN": "real-token"}}, "credential_in_environment:MC_TOKEN"),
    ({(S, "labels"): {}}, "seal_label_missing"),
    ({("egress-guard", "user"): "1000"}, "user_not_0"),
    ({("egress-guard", "environment"): {"DATABASE_URL": "x"}}, "environment_not_allowed:DATABASE_URL"),
    ({("egress-guard", "volumes"): ["/var/run/docker.sock:/var/run/docker.sock"]}, "bind_not_allowed"),
    ({("egress-guard", "env_file"): ["docker/.env.shared"]}, "key_not_allowed:env_file"),
])
def test_compose_check_sabotage(change, violation):
    violations = sw.check_compose_config(_config(change))
    assert any(violation in v for v in violations), violations


def test_compose_check_sees_anchor_merges():
    """An anchor that adds ``env_file`` arrives silently in the merged config."""
    text = apply(TEMPLATE, [wl()]).replace(
        "  mc-sealed-reader:\n", "  mc-sealed-reader:\n    <<: *claude-agent-base\n", 1)
    violations = sw.check_compose_config({"services": _services(text)})
    assert any("env_file" in v for v in violations) and any("network" in v for v in violations)


def test_compose_check_long_volume_syntax():
    cfg = _config()
    cfg["services"][S]["volumes"] = [
        {"type": "volume", "source": "mc-egress-reader", "target": "/run/mc-egress", "read_only": True},
        {"type": "bind", "source": "/home/x", "target": "/x"},
    ]
    assert any("mount_not_named_volume" in v for v in sw.check_compose_config(cfg))


# ── outside check (§8 b) ────────────────────────────────────────────────────


def sealed_inspect(**over) -> dict:
    doc = {
        "Config": {"User": "10001:10001", "Labels": {"mc.seal": "1"},
                   "Env": ["MC_TOKEN=mc-sealed-placeholder", "GPG_KEY=ABCDEF", "PATH=/usr/bin"]},
        "HostConfig": {"NetworkMode": "none", "CapDrop": ["ALL"], "CapAdd": None, "Privileged": False,
                       "ReadonlyRootfs": True, "IpcMode": "private", "PidMode": "", "UsernsMode": "",
                       "Devices": [], "SecurityOpt": ["no-new-privileges:true"],
                       "Binds": ["mc-egress-reader:/run/mc-egress:ro"]},
        "NetworkSettings": {"Networks": {"none": {}}},
        "Mounts": [{"Type": "volume", "Name": "mc-egress-reader", "Destination": "/run/mc-egress", "RW": False}],
    }
    for path, value in over.items():
        node = doc
        keys = path.split(".")
        for k in keys[:-1]:
            node = node[k]
        node[keys[-1]] = value
    return doc


def test_inspect_check_passes():
    assert sw.check_sealed_inspect(sealed_inspect(), "reader") == []


@pytest.mark.parametrize("over,violation", [
    # disconnect none + connect bridge: NetworkMode keeps saying "none"
    ({"NetworkSettings.Networks": {"mission-control_default": {}}}, "networks_not_exactly_none"),
    ({"NetworkSettings.Networks": {"none": {}, "bridge": {}}}, "networks_not_exactly_none"),
    ({"HostConfig.NetworkMode": "bridge"}, "network_mode_not_none"),
    ({"HostConfig.CapDrop": ["NET_RAW"]}, "cap_drop_not_all"),
    ({"HostConfig.CapAdd": ["NET_ADMIN"]}, "cap_add_present"),
    ({"HostConfig.Privileged": True}, "privileged"),
    ({"HostConfig.ReadonlyRootfs": False}, "root_not_read_only"),
    ({"HostConfig.IpcMode": "host"}, "ipc_not_private"),
    ({"HostConfig.PidMode": "host"}, "pid_mode_set"),
    ({"HostConfig.Devices": [{"PathOnHost": "/dev/kvm"}]}, "devices_present"),
    ({"HostConfig.SecurityOpt": []}, "no_new_privileges_missing"),
    ({"HostConfig.SecurityOpt": ["no-new-privileges:true", "seccomp=unconfined"]}, "security_profile_unconfined"),
    ({"HostConfig.Binds": ["/home/x:/x"]}, "bind_mount_present"),
    ({"Mounts": [{"Type": "volume", "Name": "mc-egress-reader", "Destination": "/run/mc-egress", "RW": False},
                 {"Type": "bind", "Source": "/var/run/docker.sock", "Destination": "/s", "RW": True}]},
     "mount_not_named_volume"),
    ({"Mounts": [{"Type": "volume", "Name": "mc-egress-reader", "Destination": "/run/mc-egress", "RW": True}]},
     "egress_volume_not_own_read_only"),
    ({"Mounts": [{"Type": "volume", "Name": "mc-egress-reader", "Destination": "/run/mc-egress", "RW": False},
                 {"Type": "volume", "Name": "mc-egress-other", "Destination": "/run/o", "RW": False}]},
     "foreign_egress_volume"),
    ({"Config.User": ""}, "user_not_non_root"),
    ({"Config.User": "0:0"}, "user_not_non_root"),
    ({"Config.Labels": {}}, "seal_label_missing"),
    ({"Config.Env": ["MC_TOKEN=real"]}, "credential_in_environment:MC_TOKEN"),
    ({"Config.Env": ["ANTHROPIC_API_KEY=x"]}, "credential_in_environment:ANTHROPIC_API_KEY"),
])
def test_inspect_check_sabotage(over, violation):
    assert violation in sw.check_sealed_inspect(sealed_inspect(**over), "reader")


class FakeDocker:
    def __init__(self, inspect_doc, rc: int = 0):
        self.doc, self.rc, self.calls = inspect_doc, rc, []

    def __call__(self, args):
        self.calls.append(args)
        typed = args[:2] == ["container", "inspect"]
        out = json.dumps([self.doc]) if typed else ""
        return subprocess.CompletedProcess(args, self.rc if typed else 0, out, "")


def test_enforce_leaves_a_sealed_container_running():
    fake = FakeDocker(sealed_inspect())
    assert sw.enforce_sealed_container("reader", run=fake) == []
    assert fake.calls == [["container", "inspect", "mc-sealed-reader"]]


def test_enforce_stops_on_a_mismatch():
    fake = FakeDocker(sealed_inspect(**{"NetworkSettings.Networks": {"bridge": {}}}))
    assert "networks_not_exactly_none" in sw.enforce_sealed_container("reader", run=fake)
    assert fake.calls[-1] == ["stop", "-t", "5", "mc-sealed-reader"]


def test_enforce_fails_closed_when_inspect_fails():
    fake = FakeDocker(None, rc=1)
    assert sw.enforce_sealed_container("reader", run=fake) == ["inspect_failed"]
    assert fake.calls[-1][0] == "stop"


def test_inspect_cli_exit_codes():
    def run(doc, slug="reader"):
        return subprocess.run([sys.executable, "-m", "app.services.sealed_workloads", "inspect", slug],
                              input=json.dumps(doc), capture_output=True, text=True, cwd=BACKEND)
    assert run([sealed_inspect()]).returncode == 0
    bad = run([sealed_inspect(**{"NetworkSettings.Networks": {"bridge": {}}})])
    assert bad.returncode == 1 and "networks_not_exactly_none" in bad.stdout
    assert run([sealed_inspect()], slug="other").returncode == 1


def test_module_imports_no_settings_or_database():
    """The CI job runs the checks without a backend configuration."""
    code = ("import sys, app.services.sealed_workloads; "
            "bad=[m for m in sys.modules if m in ('app.config','app.database','app.redis_client') "
            "or m.startswith(('sqlmodel','sqlalchemy','fastapi'))]; print(bad); sys.exit(1 if bad else 0)")
    p = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, cwd=BACKEND)
    assert p.returncode == 0, p.stdout + p.stderr


def test_guard_hash_follows_the_mc_target_the_bindings_file_is_written_with(tmp_path):
    """The guard's MC_EGRESS_BINDINGS_SHA256 and the bindings file come from one
    mc_target: a fleet file rendered for another MC address than the default
    must carry the hash of the file written for that address, or the guard
    refuses its own bindings (bindings_file_differs)."""
    target = "http://mc.test:8000"
    text = sw.apply_sealed_section(TEMPLATE, [wl()], mc_target=target,
                                   guard_image=sw.backend_image_ref(REPO / "docker-compose.yml"))
    written = sw.write_bindings_file(tmp_path, [wl()], mc_target=target)
    import hashlib

    import yaml

    env = yaml.safe_load(text)["services"][sw.GUARD_SERVICE]["environment"]
    assert env["MC_EGRESS_BINDINGS_SHA256"] == hashlib.sha256(written.read_bytes()).hexdigest()
    default = sw.apply_sealed_section(TEMPLATE, [wl()],
                                      guard_image=sw.backend_image_ref(REPO / "docker-compose.yml"))
    assert yaml.safe_load(default)["services"][sw.GUARD_SERVICE]["environment"][
        "MC_EGRESS_BINDINGS_SHA256"] == sw.bindings_sha256([wl()])
