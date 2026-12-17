#!/usr/bin/env python3
"""A chat whose session ran on a model that is gone loads again (live 16./17.12.2026).

THE BUG
-------
A further chat's omp session was created while the runtime served model A.
The runtime moved to model B, MC re-rendered models.yml with B only, the
agent container was recreated. The chat's next message: omp refused
``session/load`` with ``Could not restore model mc-openai/A`` — and the
pinned chat answered every message with the ``chat_load_failed`` card
(detail ``model_missing``); nothing was sent.

#1174 claimed that launching the child with ``--model <selector>`` makes omp
load such a session. Checked on the real omp 18.14.2 against a copy of the
agent's files: it does not — with or without ``--model`` the load fails. The
fake in test_acp_chat_follows_runtime_model.py had modelled the false claim.

What omp does (real binary, scripts/tests/omp_model_restore/restore_real_omp.py):
the restore looks the session's model up in its model registry (models.yml at
the child's start). An entry with that id under the same provider makes the
load work; ``session/set_model`` to the runtime's model afterwards works too.

THE FIX
-------
* render-omp-config.sh writes every former MC model id it finds in the
  agent's omp sessions (``model_change`` lines) as an ALIAS entry of the
  current endpoint (a copy of the current model's block) — deterministic,
  re-derived on every render, so it survives restarts and recreates.
* The chat daemon heals the rest: a load that fails with ``Could not restore
  model mc-openai/<id>`` adds ``<id>`` as an alias (model_alias.add_alias),
  a fresh child loads the session, the daemon pins the runtime's model
  (``_pin_model``) and the turn goes on — no card. A model of another
  provider is not ours to alias: the ``model_missing`` card stays.
* Aliases are never offered: the daemon drops them from the model option it
  shows and pins from (an alias id sent to the engine names a model the
  engine does not serve).

The fake here (``OmpChild``) follows the real omp: its registry is the
models.yml it reads at spawn, ``--model`` does not rescue a load.

  OPENAI_MODEL=ci-test-model pytest docker/omp-bridge/tests/test_acp_chat_restores_gone_model.py -v
"""
from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_client  # noqa: E402
import acp_model  # noqa: E402
import model_alias  # noqa: E402
from test_acp_chat import FakeClient, entries_of_type, read_lines  # noqa: E402
from test_acp_model_freshness import model_pins  # noqa: E402

import acp_chat  # noqa: E402
import acp_chat_pool  # noqa: E402

SCRIPT = ROOT / "render-omp-config.sh"
OLD_ID, NEW_ID = "Old-Model-1", "New-Model-2"
OLD, NEW = f"mc-openai/{OLD_ID}", f"mc-openai/{NEW_ID}"
SID = "sid-old"
CHAT = "aaaaaaaa-0000-4000-8000-000000000001"


# ── the render (the real script, fake omp/tmux) ──────────────────────────────


def _bindir(tmp: Path) -> Path:
    bindir = tmp / "bin"
    if not bindir.exists():
        bindir.mkdir()
        for name in ("omp", "tmux"):
            fake = bindir / name
            fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
            fake.chmod(0o755)
    return bindir


def render(tmp: Path, model: str = NEW_ID) -> Path:
    """render-omp-config.sh --no-bootstrap into tmp/home; the agent dir."""
    home = tmp / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("OMP_", "OPENAI_", "PI_CODING_AGENT_DIR", "AGENT_NAME"))}
    env.update(
        PATH=f"{_bindir(tmp)}:{os.environ.get('PATH', '/usr/bin:/bin')}",
        HOME=str(home), OMP_PROFILE="mc-agent", OMP_HOME=str(home / ".omp"),
        OMP_ENV_FILE=str(home / ".omp" / "omp.env"),
        OPENAI_BASE_URL="http://192.0.2.20:8000/v1", OPENAI_MODEL=model,
        OPENAI_API_KEY="test-key-not-secret", OMP_CONTEXT_WINDOW="524288",
        OMP_MAX_TOKENS="65536", OMP_MODEL_INPUT="text,image", OMP_THINKING_BUDGET="4096",
        OMP_BROWSER_CDP_TARGET="off", OMP_RENDER_MOUNTINFO=str(tmp / "no-mountinfo"),
    )
    result = subprocess.run(["bash", str(SCRIPT), "--no-bootstrap"], env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    return home / ".omp" / "profiles" / "mc-agent" / "agent"


def omp_session(agent_dir: Path, sid: str, *models: str, folder: str = "--workspace--") -> Path:
    """An omp session file as omp 18.14.2 writes it (header + model_change lines)."""
    d = agent_dir / "sessions" / folder
    d.mkdir(parents=True, exist_ok=True)
    path = d / f"2026-12-12T19-05-26-918Z_{sid}.jsonl"
    lines = [{"type": "session", "version": 3, "id": sid, "cwd": "/workspace"}]
    lines += [{"type": "model_change", "id": f"m{i}", "model": m, "resolvedModelIsFallback": False}
              for i, m in enumerate(models)]
    # A message naming a model in its text must never become an alias.
    lines.append({"type": "message", "message": {"role": "user", "content": [
        {"type": "text", "text": 'try "model":"mc-openai/Typed-In-Chat"'}]}})
    # Compact, as omp writes it.
    path.write_text("".join(json.dumps(x, separators=(",", ":")) + "\n" for x in lines),
                    encoding="utf-8")
    return path


def registry(agent_dir: Path) -> list[str]:
    """The mc-openai model ids omp reads from models.yml, in order."""
    text = (agent_dir / "models.yml").read_text(encoding="utf-8")
    return [m.strip('"') for m in re.findall(r"^      - id: (.+)$", text, re.M)]


# ── a child that behaves like omp 18.14.2 ────────────────────────────────────


class OmpChild(FakeClient):
    """Faithful to the real binary: the registry is models.yml AT SPAWN;
    `session/load` restores the session's last model from it or fails with
    omp's sentence — `--model` does not change that (the #1174 claim)."""

    def __init__(self, agent_dir: Path, session_models: dict, **kw):
        super().__init__(**kw)
        self._agent_dir = agent_dir
        self._session_models = session_models
        self._command = ["omp", "acp", "--hook", "/opt/omp-bridge/guard-hook.mjs"]
        self.registry: list[str] = []
        self.model: str | None = None

    def _ensure_process(self):
        self.calls.append(("_ensure_process",))
        self.registry = [f"mc-openai/{i}" for i in registry(self._agent_dir)]

    def _result(self, sid, current):
        options = [{"value": "openai/gpt-5.5", "name": "GPT-5.5"}]
        options += [{"value": v, "name": v.split("/", 1)[1]} for v in self.registry]
        return {"sessionId": sid, "configOptions": [
            {"id": "model", "category": "model", "currentValue": current, "options": options}]}

    def load_session(self, session_id, cwd, mcp_servers=None, timeout=60.0):
        self.calls.append(("load_session", session_id, cwd))
        model = self._session_models[session_id]
        if model not in self.registry:
            raise acp_client.ACPError(
                f"session/load failed: Internal error (Could not restore model {model})")
        self.model = model
        self.last_session_result = self._result(session_id, model)
        return self.last_session_result

    def new_session(self, cwd, mcp_servers=None, timeout=60.0):
        self.calls.append(("new_session", cwd))
        self.model = self.registry[0]
        self.last_session_result = self._result("sid-new", self.model)
        return "sid-new"

    def set_config_option(self, session_id, key, value, timeout=30.0):
        self.calls.append(("set_config_option", session_id, key, value))
        if key == "model":
            if value not in self.registry:
                raise acp_client.ACPError(
                    f"session/set_config_option failed: Internal error (Unknown ACP model: {value})")
            self.model = value
        return {}

    def prompt(self, session_id, text, timeout=600.0):
        self.calls.append(("prompt_model", self.model))
        return super().prompt(session_id, text, timeout)

    def close(self):
        self.calls.append(("close",))
        self.closed = True


class Children:
    def __init__(self, agent_dir, session_models, turns_each=1):
        self.agent_dir, self.session_models = agent_dir, session_models
        self.turns_each = turns_each
        self.made: list[OmpChild] = []

    def __call__(self):
        child = OmpChild(self.agent_dir, self.session_models,
                         turns=[{"chunks": ["ok"]}] * self.turns_each)
        self.made.append(child)
        return child


def pointer(sessions_dir: Path, sid: str) -> None:
    """The chat daemon's pointer to the open conversation (+ its MC copy)."""
    copy = sessions_dir / ".mc" / f"2026-12-12T19-05-27_{sid}.jsonl"
    copy.parent.mkdir(parents=True, exist_ok=True)
    copy.write_text(json.dumps({"type": "session", "id": sid, "bridge": "acp"}) + "\n",
                    encoding="utf-8")
    (sessions_dir / "acp-chat.json").write_text(
        json.dumps({"sessionId": sid, "transcript": str(copy)}), encoding="utf-8")


def daemon(tmp: Path, agent_dir: Path, factory, *, selector=NEW, **kw) -> acp_chat.ChatSession:
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True, exist_ok=True)
    return acp_chat.ChatSession(
        client_factory=factory, cwd=str(tmp / "work"), state_dir=sessions_dir,
        sessions_dir=sessions_dir, driver="omp", model=selector,
        model_resolver=lambda: selector, models_dir=agent_dir, **kw)


def chat_errors(sess) -> list[dict]:
    return [e.get("data") or {} for e in
            entries_of_type(read_lines(sess.transcript_path), "custom_message", "chat_error")]


def offered_in_state(sess) -> list[str]:
    return acp_model.offered_models(sess.state().get("configOptions"))


# ── model_alias: the pieces ──────────────────────────────────────────────────


def test_only_an_mc_model_with_a_plain_id_is_restorable():
    assert model_alias.restorable_id(OLD) == OLD_ID
    assert model_alias.restorable_id("mc-openai/poolside/Laguna-S-2.1-NVFP4") == "poolside/Laguna-S-2.1-NVFP4"
    assert model_alias.restorable_id("openai/gpt-5.5") is None, "a foreign provider is not ours"
    assert model_alias.restorable_id("mc-openai/") is None
    assert model_alias.restorable_id('mc-openai/x"\ny: 1') is None, "nothing that could break YAML"
    assert model_alias.restorable_id(None) is None and model_alias.restorable_id("") is None


def test_an_alias_is_a_copy_of_the_current_model_entry(tmp_path):
    agent_dir = render(tmp_path)
    before = (agent_dir / "models.yml").read_text(encoding="utf-8")
    assert model_alias.add_alias(agent_dir, OLD_ID) is True
    text = (agent_dir / "models.yml").read_text(encoding="utf-8")
    assert registry(agent_dir) == [NEW_ID, OLD_ID], "the runtime's model stays first"
    assert text.startswith(before.rstrip("\n")), "the rendered part is untouched"
    alias = text[len(before.rstrip("\n")):]
    for line in ("contextWindow: 524288", "maxTokens: 65536", "input: [text, image]",
                 "thinking_budget: 4096", f'name: "{OLD_ID}"'):
        assert line in alias, line
    assert stat.S_IMODE((agent_dir / "models.yml").stat().st_mode) == 0o600, "it holds the API key"
    assert model_alias.read_aliases(agent_dir) == [OLD_ID]
    # Twice is once.
    assert model_alias.add_alias(agent_dir, OLD_ID) is True
    assert registry(agent_dir) == [NEW_ID, OLD_ID]
    assert model_alias.read_aliases(agent_dir) == [OLD_ID]


def test_a_file_mc_did_not_render_is_left_alone(tmp_path):
    agent_dir = tmp_path / "agent"
    agent_dir.mkdir()
    odd = "providers:\n  mc-openai:\n    models:\n      - id: X\nother: 1\n"
    (agent_dir / "models.yml").write_text(odd, encoding="utf-8")
    assert model_alias.add_alias(agent_dir, OLD_ID) is False
    assert (agent_dir / "models.yml").read_text(encoding="utf-8") == odd
    assert model_alias.add_alias(tmp_path / "missing", OLD_ID) is False


def test_aliases_are_never_offered():
    options = [{"id": "model", "category": "model", "currentValue": OLD,
                "options": [{"value": NEW}, {"value": OLD}, {"value": "openai/gpt-5.5"}]},
               {"id": "thinking", "options": [{"value": "high"}]}]
    shown = model_alias.hide_aliases(options, [OLD_ID], keep=NEW)
    assert acp_model.offered_models(shown) == [NEW, "openai/gpt-5.5"]
    assert acp_model.offered_models(options) == [NEW, OLD, "openai/gpt-5.5"], "a copy"
    # The model the runtime serves is never hidden, even if a stale list names it.
    assert acp_model.offered_models(model_alias.hide_aliases(options, [NEW_ID], keep=NEW)) \
        == [NEW, OLD, "openai/gpt-5.5"]


# ── the render: former models from the sessions ──────────────────────────────


def test_render_aliases_every_former_model_of_the_agents_sessions(tmp_path):
    agent_dir = render(tmp_path, OLD_ID)
    omp_session(agent_dir, "s1", OLD, OLD)
    omp_session(agent_dir, "s2", "mc-openai/poolside/Laguna-S-2.1-NVFP4", folder="--workspace-_tasks-x--")
    omp_session(agent_dir, "s3", "openai/gpt-5.5", NEW)
    # MC's own chat copies live in `.mc/` — not omp's sessions.
    (agent_dir / "sessions" / "--workspace--" / ".mc").mkdir()
    (agent_dir / "sessions" / "--workspace--" / ".mc" / "copy.jsonl").write_text(
        json.dumps({"type": "model_change", "model": "mc-openai/From-A-Copy"},
                   separators=(",", ":")) + "\n")
    agent_dir = render(tmp_path, NEW_ID)  # the runtime switch
    assert registry(agent_dir)[0] == NEW_ID
    assert sorted(registry(agent_dir)[1:]) == sorted([OLD_ID, "poolside/Laguna-S-2.1-NVFP4"])
    assert sorted(model_alias.read_aliases(agent_dir)) == sorted([OLD_ID, "poolside/Laguna-S-2.1-NVFP4"])
    text = (agent_dir / "models.yml").read_text(encoding="utf-8")
    assert text.count("contextWindow: 524288") == 3, "every alias carries the runtime's limits"
    assert "Typed-In-Chat" not in text and "From-A-Copy" not in text and "gpt-5.5" not in text


def test_render_keeps_an_alias_the_daemon_added_and_drops_the_current_model(tmp_path):
    agent_dir = render(tmp_path, NEW_ID)
    assert model_alias.add_alias(agent_dir, "Healed-0") is True
    assert model_alias.add_alias(agent_dir, OLD_ID) is True
    agent_dir = render(tmp_path, OLD_ID)  # back on the old model
    assert registry(agent_dir)[0] == OLD_ID
    assert sorted(registry(agent_dir)[1:]) == ["Healed-0"]
    assert model_alias.read_aliases(agent_dir) == ["Healed-0"]


def test_render_without_sessions_writes_no_alias(tmp_path):
    agent_dir = render(tmp_path, NEW_ID)
    assert registry(agent_dir) == [NEW_ID]
    assert model_alias.read_aliases(agent_dir) == []


# ── the chat daemon heals the load ───────────────────────────────────────────


def test_the_live_case_loads_the_session_and_the_turn_runs_on_the_runtime_model(tmp_path):
    """models.yml rendered before this fix (B only), session on A: the
    first child refuses, the daemon adds A as an alias, a fresh child loads,
    the session is pinned to B and the message goes out — no card."""
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)
    children = Children(agent_dir, {SID: OLD})
    sess = daemon(tmp_path, agent_dir, children)
    sess.start()
    try:
        first, healed = children.made
        assert any(c[0] == "load_session" for c in first.calls) and first.closed
        assert ("load_session", SID, str(tmp_path / "work")) in healed.calls
        assert not any(c[0] == "new_session" for c in healed.calls), "same conversation"
        assert sess.state()["sessionId"] == SID
        assert model_pins(healed) == [NEW]
        assert chat_errors(sess) == []
        assert offered_in_state(sess) == ["openai/gpt-5.5", NEW], "the alias is not offered"
        assert sess.prompt("danke")["ok"] and sess.wait_idle(5)
        assert ("prompt_model", NEW) in healed.calls, "the turn runs on the runtime's model"
        assert registry(agent_dir) == [NEW_ID, OLD_ID]
    finally:
        sess.close()


def test_after_the_render_the_load_needs_no_healing(tmp_path):
    """The deterministic half: a render after the switch already knows A."""
    agent_dir = render(tmp_path, OLD_ID)
    omp_session(agent_dir, SID, OLD)
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    pointer(sessions_dir, SID)
    children = Children(agent_dir, {SID: OLD})
    sess = daemon(tmp_path, agent_dir, children)
    sess.start()
    try:
        assert len(children.made) == 1
        assert model_pins(children.made[0]) == [NEW] and chat_errors(sess) == []
    finally:
        sess.close()


def test_a_foreign_model_keeps_the_model_missing_card(tmp_path):
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)
    before = (agent_dir / "models.yml").read_text(encoding="utf-8")
    children = Children(agent_dir, {SID: "openai/gpt-4o"})
    sess = daemon(tmp_path, agent_dir, children)
    sess.start()
    try:
        assert len(children.made) == 1, "no second child for a model that is not ours"
        assert [e.get("detail") for e in chat_errors(sess)] == ["model_missing"]
        assert (agent_dir / "models.yml").read_text(encoding="utf-8") == before
    finally:
        sess.close()


def test_a_heal_that_does_not_load_keeps_todays_card(tmp_path):
    """The alias went in, but the fresh child still refuses: the card as
    before, one fresh child only, the old child's way (new session) goes on."""
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)

    class Stubborn(Children):
        def __call__(self):
            child = super().__call__()
            child._ensure_process = lambda: setattr(child, "registry", [NEW])
            return child

    children = Stubborn(agent_dir, {SID: OLD})
    sess = daemon(tmp_path, agent_dir, children)
    sess.start()
    try:
        assert len(children.made) == 2 and children.made[1].closed
        assert not children.made[0].closed and sess.state()["sessionId"] == "sid-new"
        assert [e.get("detail") for e in chat_errors(sess)] == ["model_missing"]
    finally:
        sess.close()


def test_without_a_models_dir_nothing_is_written(tmp_path):
    """Tests, Hermes: no profile to write into — today's behaviour."""
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)
    children = Children(agent_dir, {SID: OLD})
    sess = acp_chat.ChatSession(client_factory=children, cwd=str(tmp_path / "work"),
                                state_dir=sessions_dir, sessions_dir=sessions_dir, driver="omp",
                                model=NEW, model_resolver=lambda: NEW)
    sess.start()
    try:
        assert len(children.made) == 1 and registry(agent_dir) == [NEW_ID]
    finally:
        sess.close()


def test_an_explicit_pick_of_the_gone_model_moves_to_the_runtime_model(tmp_path):
    """A chat MC pinned to A (resolver None): after the heal A is in the
    registry only as an alias — never pinned, the runtime's model runs."""
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)
    children = Children(agent_dir, {SID: OLD})
    sess = acp_chat.ChatSession(client_factory=children, cwd=str(tmp_path / "work"),
                                state_dir=sessions_dir, sessions_dir=sessions_dir, driver="omp",
                                model=OLD, model_resolver=None, models_dir=agent_dir)
    sess.start()
    try:
        assert model_pins(children.made[-1]) == [NEW]
        notices = [n["data"] for n in entries_of_type(read_lines(sess.transcript_path),
                                                       "custom_message", "chat_notice")]
        assert {"code": "model_fallback", "previous": OLD_ID, "current": NEW_ID} in notices
    finally:
        sess.close()


def test_an_open_chat_follows_a_switch_onto_a_fresh_child_with_the_alias(tmp_path):
    """#1174's move: the runtime switches while the chat is open; the fresh
    child (models.yml re-rendered with B only, no render alias because the
    session file is not on this fake disk) refuses A — healed, moved."""
    agent_dir = render(tmp_path, OLD_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)
    selector = {"v": OLD}
    children = Children(agent_dir, {SID: OLD})
    sess = acp_chat.ChatSession(client_factory=children, cwd=str(tmp_path / "work"),
                                state_dir=sessions_dir, sessions_dir=sessions_dir, driver="omp",
                                model=OLD, model_resolver=lambda: selector["v"], models_dir=agent_dir)
    sess.start()
    try:
        assert sess.prompt("one")["ok"] and sess.wait_idle(5)
        render(tmp_path, NEW_ID)
        selector["v"] = NEW
        assert sess.prompt("two")["ok"] and sess.wait_idle(5)
        last = children.made[-1]
        assert len(children.made) == 3, "old child, refused fresh child, healed fresh child"
        assert ("prompt_model", NEW) in last.calls and chat_errors(sess) == []
        assert children.made[0].closed and children.made[1].closed
    finally:
        sess.close()


def test_the_container_daemon_heals_in_omps_profile_folder(tmp_path, monkeypatch):
    """Production wiring: build_session() names the profile folder the
    render writes (models.yml beside sessions/), and every further chat
    gets the same folder."""
    home = tmp_path / "omp-home"
    monkeypatch.setenv("OMP_HOME", str(home))
    monkeypatch.setenv("OMP_PROFILE", "mc-agent")
    monkeypatch.setenv("OMP_ACP_CWD", "/workspace")
    monkeypatch.setenv("OMP_ACP_MODEL", NEW)
    monkeypatch.delenv("OMP_ENV_FILE", raising=False)
    sess = acp_chat.build_session()
    assert sess._models_dir == home / "profiles" / "mc-agent" / "agent"
    pool = acp_chat_pool.build_pool(sess, mc=FakeMc(), client_factory=lambda: None)
    assert pool._factory(CHAT)._models_dir == sess._models_dir


# ── a pinned further chat: the held message is sent once ─────────────────────


class FakeMc:
    def __init__(self):
        self.pins = {CHAT: SID}

    def resume(self, chat_id):
        native = self.pins.get(chat_id)
        return {"chatId": chat_id, "agentDefault": False, "nativeSessionId": native,
                "action": "resume", "acp": {"method": "session/load", "sessionId": native}}

    def pin(self, chat_id, native):
        if self.pins.get(chat_id) not in (None, native):
            raise acp_chat_pool.PinConflict("already_pinned")
        self.pins[chat_id] = native

    def report(self, *a, **k):
        return {}


def test_a_pinned_chat_on_a_gone_model_sends_its_held_message_once(tmp_path):
    """The live chat: MC pins it to the old session; before the fix every
    message got `chat_load_failed` and was not sent."""
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    copy = sessions_dir / ".mc" / f"2026-12-12T19-05-27_{SID}.jsonl"
    copy.parent.mkdir(parents=True)
    copy.write_text(json.dumps({"type": "session", "id": SID, "bridge": "acp"}) + "\n")
    default_client = FakeClient(session_result={"sessionId": "sid-default"})
    default = acp_chat.ChatSession(client_factory=lambda: default_client, cwd=str(tmp_path / "work"),
                                   state_dir=sessions_dir, sessions_dir=sessions_dir, driver="omp",
                                   model=NEW, model_resolver=lambda: NEW, models_dir=agent_dir)
    default.start()
    children = Children(agent_dir, {SID: OLD})
    pool = acp_chat_pool.build_pool(default, mc=FakeMc(), client_factory=children)
    try:
        answer = acp_chat_pool.dispatch(pool, default, {"op": "prompt", "text": "danke", "chatId": CHAT})
        assert answer["ok"]
        chat = pool.wait_open(CHAT)
        assert chat is not None and not chat.load_refused
        assert chat.wait_idle(5)
        healed = children.made[-1]
        sent = [c for c in healed.calls if c[0] == "prompt"]
        assert [c[2] for c in sent] == ["danke"], "the held message goes out exactly once"
        assert ("prompt_model", NEW) in healed.calls
        assert not [line for line in read_lines(copy) if "chat_load_failed" in json.dumps(line)]
    finally:
        pool.close()
        default.close()


# ── review of #1179 ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("push", [False, True])
def test_a_switch_back_never_re_pins_onto_the_old_childs_alias(tmp_path, push):
    """Runtime B, child started with [B, alias A]; the runtime goes back to A.
    The re-render makes A the model and B the alias, so A is no longer
    hidden — but in the RUNNING child A is still the alias entry (a copy of
    B's). The turn must move to a fresh child that has A as its model."""
    agent_dir = render(tmp_path, OLD_ID)
    omp_session(agent_dir, SID, OLD, NEW)  # ran on A, then on B
    agent_dir = render(tmp_path, NEW_ID)  # registry [B, alias A]
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    pointer(sessions_dir, SID)
    selector = {"v": NEW}
    children = Children(agent_dir, {SID: NEW}, turns_each=2)
    sess = acp_chat.ChatSession(client_factory=children, cwd=str(tmp_path / "work"),
                                state_dir=sessions_dir, sessions_dir=sessions_dir, driver="omp",
                                model=NEW, model_resolver=lambda: selector["v"], models_dir=agent_dir)
    sess.start()
    try:
        assert sess.prompt("one")["ok"] and sess.wait_idle(5)
        first = children.made[0]
        render(tmp_path, OLD_ID)  # back on A: models.yml [A, alias B]
        selector["v"] = OLD
        if push:  # a config push / full config reply from the OLD child
            sess._set_config_options(first._result(SID, first.model)["configOptions"])
        assert sess.prompt("two")["ok"] and sess.wait_idle(5)
        assert len(children.made) == 2 and first.closed, "moved to a fresh child"
        assert ("prompt_model", OLD) in children.made[1].calls
        assert ("prompt_model", OLD) not in first.calls, "never on the old child's alias entry"
    finally:
        sess.close()


def test_a_model_change_inside_a_tool_result_is_no_former_model(tmp_path):
    """Only omp's own top-level `model_change` lines count — a tool result
    that shows such JSON (seen live) must not make aliases."""
    agent_dir = render(tmp_path, NEW_ID)
    d = agent_dir / "sessions" / "--workspace--"
    d.mkdir(parents=True, exist_ok=True)
    nested = {"type": "message", "message": {"role": "toolResult", "view": {"kind": "json", "value": {
        "type": "model_change", "model": "mc-openai/From-Tool-Result"}}}}
    # Nested objects before AND after the line's own "model" key.
    starts_nested = {"type": "model_change", "id": "x", "runtime": {"version": "18.14.2"},
                     "pre": {"model": "mc-openai/Nested-Before"}, "model": "mc-openai/Top-Level-1",
                     "data": {"model": "mc-openai/Nested-After"}}
    spaced = '{"type": "model_change", "id": "y", "model": "mc-openai/Spaced-Form"}'
    (d / "s.jsonl").write_text(json.dumps(nested, separators=(",", ":")) + "\n"
                               + json.dumps(starts_nested, separators=(",", ":")) + "\n"
                               + spaced + "\n", encoding="utf-8")
    # A file grep would call binary (a NUL in a tool output) is still read.
    (d / "b.jsonl").write_bytes(b'{"type":"message","x":"\x00\xff"}\n'
                                b'{"type":"model_change","id":"z","model":"mc-openai/After-Binary"}\n')
    agent_dir = render(tmp_path, NEW_ID)
    assert sorted(registry(agent_dir)[1:]) == ["After-Binary", "Spaced-Form", "Top-Level-1"]


def test_the_render_reads_a_crlf_alias_list(tmp_path):
    agent_dir = render(tmp_path, NEW_ID)
    (agent_dir / "model-aliases").write_bytes(b"Healed-1\r\nHealed-2\r\nbad id\r\n")
    assert model_alias.read_aliases(agent_dir) == ["Healed-1", "Healed-2"]
    agent_dir = render(tmp_path, NEW_ID)
    assert registry(agent_dir)[1:] == ["Healed-1", "Healed-2"]


def test_concurrent_heals_lose_no_alias(tmp_path):
    import threading
    agent_dir = render(tmp_path, NEW_ID)
    threads = [threading.Thread(target=model_alias.add_alias, args=(agent_dir, f"C-{i}"))
               for i in range(20)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    want = {f"C-{i}" for i in range(20)}
    assert want <= set(registry(agent_dir)) and want <= set(model_alias.read_aliases(agent_dir))
    assert registry(agent_dir)[0] == NEW_ID


def test_a_heal_waits_for_a_render_and_keeps_what_it_wrote(tmp_path):
    """The render holds the lock while it writes; a heal in that window
    re-reads afterwards and never writes the old models.yml back."""
    import fcntl
    import threading
    agent_dir = render(tmp_path, NEW_ID)
    lock = open(agent_dir / model_alias.LOCK_FILE, "a")
    fcntl.flock(lock, fcntl.LOCK_EX)  # the render is writing
    done = threading.Event()
    th = threading.Thread(target=lambda: (model_alias.add_alias(agent_dir, OLD_ID), done.set()))
    th.start()
    try:
        assert not done.wait(0.5), "the heal must wait for the lock"
        # The render moves the runtime on while the heal waits.
        text = (agent_dir / "models.yml").read_text(encoding="utf-8")
        (agent_dir / "models.yml").write_text(text.replace(NEW_ID, "Third-Model-3"), encoding="utf-8")
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    th.join(5)
    assert registry(agent_dir) == ["Third-Model-3", OLD_ID], "the render's file, plus the alias"


@pytest.mark.skipif(__import__("shutil").which("flock") is None, reason="flock(1) missing (Linux has it)")
def test_the_render_takes_the_same_lock(tmp_path):
    import fcntl
    import threading
    agent_dir = render(tmp_path, NEW_ID)
    lock = open(agent_dir / model_alias.LOCK_FILE, "a")
    fcntl.flock(lock, fcntl.LOCK_EX)
    done = threading.Event()
    th = threading.Thread(target=lambda: (render(tmp_path, OLD_ID), done.set()))
    th.start()
    try:
        assert not done.wait(1.0), "the render must wait for a heal in progress"
    finally:
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
    th.join(30)
    assert done.is_set() and registry(agent_dir)[0] == OLD_ID


def test_an_alias_list_that_cannot_be_written_adds_no_alias(tmp_path):
    """Unlisted, the alias would be offered: no list line, no entry."""
    agent_dir = render(tmp_path, NEW_ID)
    (agent_dir / "model-aliases").unlink()
    (agent_dir / "model-aliases").mkdir()  # a write there fails
    before = (agent_dir / "models.yml").read_text(encoding="utf-8")
    assert model_alias.add_alias(agent_dir, OLD_ID) is False
    assert (agent_dir / "models.yml").read_text(encoding="utf-8") == before


def test_an_alias_cannot_be_picked(tmp_path):
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)
    children = Children(agent_dir, {SID: OLD})
    sess = daemon(tmp_path, agent_dir, children)
    sess.start()
    try:
        answer = acp_chat.dispatch(sess, {"op": "config", "id": "model", "value": OLD})
        assert not answer["ok"] and answer["error"] == "model_alias"
        assert model_pins(children.made[-1]) == [NEW], "nothing sent to omp"
        assert sess._model_resolver is not None, "the chat keeps following"
        assert acp_chat.dispatch(sess, {"op": "config", "id": "model", "value": NEW})["ok"]
    finally:
        sess.close()


def test_a_fresh_child_whose_handshake_fails_is_closed(tmp_path):
    agent_dir = render(tmp_path, NEW_ID)
    sessions_dir = agent_dir / "sessions" / "--workspace--"
    sessions_dir.mkdir(parents=True)
    pointer(sessions_dir, SID)

    class Flaky(Children):
        def __call__(self):
            child = super().__call__()
            if len(self.made) == 2:
                def boom(timeout=30.0):
                    raise acp_client.ACPError("initialize failed")
                child.initialize = boom
            return child

    children = Flaky(agent_dir, {SID: OLD})
    sess = daemon(tmp_path, agent_dir, children)
    sess.start()
    try:
        assert len(children.made) == 2 and children.made[1].closed
        assert [e.get("detail") for e in chat_errors(sess)] == ["model_missing"]
    finally:
        sess.close()


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
