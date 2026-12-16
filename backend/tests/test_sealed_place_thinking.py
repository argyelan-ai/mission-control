"""ADR-110 §10 (S2 fix 2): a sealed place's thinking is a per-place setting
with a small default — off.

S2 (2026-12-15) measured a median of 29 s per answer with unbounded thinking
(1000–2800 output tokens per question at about 45 tokens/s). The place now
renders ``OMP_THINKING_OFF=1`` unless its row says otherwise
(``dispatch_config["sealed_thinking"]``: ``off`` | ``runtime`` | a token
count); render-omp-config.sh turns that into
``chat_template_kwargs.enable_thinking=false`` on every model request, which
the guard's body rule lets through (vector ``model_chat_thinking_off``).
"""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from app.egress_proxy.body_filters import MAX_THINKING_BUDGET
from app.models.agent import Agent
from app.services import sealed_places
from tests.conftest import test_engine
from tests.test_sealed_places import _place  # noqa: F401

REPO = Path(__file__).resolve().parents[2]
RENDER = REPO / "docker" / "omp-bridge" / "render-omp-config.sh"


@pytest.fixture
def runtime_env(monkeypatch):
    """build_runtime_env as for a local reasoning runtime: it has a cap."""
    env = {"OPENAI_MODEL": "m", "OMP_MAX_TOKENS": "32768", "OMP_THINKING_BUDGET": "16384",
           "OMP_CONTEXT_WINDOW": "262144"}

    async def fake(runtime, session, agent=None):
        return dict(env)

    import app.routers.internal as internal

    monkeypatch.setattr(internal, "build_runtime_env", fake)
    return env


async def _workload_env(agent_id) -> dict[str, str]:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        return dict((await sealed_places.workload_for(s, await s.get(Agent, agent_id))).environment)


@pytest.mark.asyncio
async def test_default_is_thinking_off(make_board, make_agent, runtime_env):
    agent = await _place(make_board, make_agent)
    env = await _workload_env(agent.id)
    assert env["OMP_THINKING_OFF"] == "1"
    assert "OMP_THINKING_BUDGET" not in env  # the runtime's cap is not passed beside "off"
    assert sealed_places.SEALED_THINKING_DEFAULT == "off"


@pytest.mark.asyncio
@pytest.mark.parametrize("setting,expect", [
    ("off", {"OMP_THINKING_OFF": "1"}),
    ("runtime", {"OMP_THINKING_BUDGET": "16384"}),
    (2048, {"OMP_THINKING_BUDGET": "2048"}),
    ("512", {"OMP_THINKING_BUDGET": "512"}),
])
async def test_the_place_setting_decides(make_board, make_agent, runtime_env, setting, expect):
    agent = await _place(make_board, make_agent, dispatch_config={"sealed_thinking": setting})
    env = await _workload_env(agent.id)
    got = {k: v for k, v in env.items() if k in ("OMP_THINKING_OFF", "OMP_THINKING_BUDGET")}
    assert got == expect


@pytest.mark.asyncio
async def test_runtime_without_a_cap_gives_no_thinking_variable(make_board, make_agent, runtime_env):
    runtime_env.pop("OMP_THINKING_BUDGET")
    agent = await _place(make_board, make_agent, dispatch_config={"sealed_thinking": "runtime"})
    env = await _workload_env(agent.id)
    assert "OMP_THINKING_BUDGET" not in env and "OMP_THINKING_OFF" not in env


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", ["on", "", 0, -1, True, MAX_THINKING_BUDGET + 1, "1e3", "١٢", [1], {"x": 1}])
async def test_an_unusable_setting_is_a_place_problem_never_a_silent_default(make_board, make_agent, runtime_env,
                                                                             bad):
    agent = await _place(make_board, make_agent, dispatch_config={"sealed_thinking": bad})
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Agent, agent.id)
        problems = await sealed_places.place_problems(s, row)
        assert any(p.startswith("thinking setting must be") for p in problems), problems
        with pytest.raises(sealed_places.SealedPlaceError):
            await sealed_places.workload_for(s, row)


@pytest.mark.asyncio
async def test_operator_command_stores_the_setting(make_board, make_agent, runtime_env):
    agent = await _place(make_board, make_agent, dispatch_config={"idle_timeout_minutes": 7})
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Agent, agent.id)
        assert await sealed_places.run_op(s, "thinking", row) == {"ok": True, "thinking": "off"}
        out = await sealed_places.run_op(s, "thinking", row, "4096")
        assert out == {"ok": True, "thinking": 4096, "next": "provision"}
        refused = await sealed_places.run_op(s, "thinking", row, "lots")
        assert refused["ok"] is False and refused["problems"]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        row = await s.get(Agent, agent.id)
        assert row.dispatch_config == {"idle_timeout_minutes": 7, "sealed_thinking": 4096}
    env = await _workload_env(agent.id)
    assert env["OMP_THINKING_BUDGET"] == "4096" and "OMP_THINKING_OFF" not in env


# ── render-omp-config.sh: the variable reaches every model request ───────────


def _render(tmp_path: Path, **extra: str) -> str:
    env = {"PATH": os.environ["PATH"], "HOME": str(tmp_path), "OMP_PROFILE": "mc-agent",
           "OMP_HOME": str(tmp_path / ".omp"), "OPENAI_MODEL": "m",
           "OPENAI_BASE_URL": "http://127.0.0.1:18080/model/v1", **extra}
    # omp is not installed here: render's `omp config set` calls fail quietly.
    subprocess.run(["bash", str(RENDER), "--no-bootstrap"], env=env, capture_output=True, text=True, timeout=60)
    return (tmp_path / ".omp" / "profiles" / "mc-agent" / "agent" / "models.yml").read_text()


def test_render_turns_thinking_off_into_the_template_switch(tmp_path):
    text = _render(tmp_path, OMP_THINKING_OFF="1")
    block = text.split("compat:", 1)[1]
    assert "extraBody:" in block and "chat_template_kwargs:" in block and "enable_thinking: false" in block
    assert "thinking_budget" not in text


def test_render_off_wins_over_a_cap(tmp_path):
    text = _render(tmp_path, OMP_THINKING_OFF="1", OMP_THINKING_BUDGET="4096")
    assert "enable_thinking: false" in text and "thinking_budget" not in text


@pytest.mark.parametrize("value", ["", "0", "true", "yes", " 1"])
def test_render_off_needs_exactly_1(tmp_path, value):
    text = _render(tmp_path, OMP_THINKING_OFF=value, OMP_THINKING_BUDGET="4096")
    assert "enable_thinking" not in text and "thinking_budget: 4096" in text


def test_guard_vector_passes_the_exact_body_omp_sends_with_thinking_off():
    """The body omp 18.14.2 sent with OMP_THINKING_OFF=1 (captured against a
    stand-in model in the sealed image): the guard must pass it unchanged."""
    vectors = json.loads((REPO / "backend" / "app" / "egress_proxy" / "vectors" / "sealed.reader.json").read_text())
    v = {c["name"]: c for c in vectors["cases"]}["model_chat_thinking_off"]
    assert v["request"]["body_json"]["chat_template_kwargs"] == {"enable_thinking": False}
    assert v["expect"]["decision"] == "allow"
    from app.egress_proxy.body_filters import openai_text_only  # noqa: PLC0415

    body = json.dumps(v["request"]["body_json"]).encode()
    out = json.loads(openai_text_only(body, model="bound"))
    assert out["chat_template_kwargs"] == {"enable_thinking": False}
