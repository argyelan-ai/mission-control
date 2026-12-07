"""Chat over ACP (PR B) — the send path of a headless agent.

Everything the composer offers runs here over the control channel instead of
over tmux: prompt, stop, thinking level, model. And everything it SHOWS
(effort chip, slash palette, model selection) comes from the state file of the
chat daemon — not from a pane probe, which does not exist for a headless agent
at all.

The transport is a double throughout (``_FakeTransport``): no
``docker exec``, no HTTP. The slug ``acp-one`` is made up.
"""
from __future__ import annotations



import pytest


class _StubAgent:
    def __init__(self, slug="acp-one", agent_runtime="cli-bridge", harness="omp"):
        self.slug = slug
        self.agent_runtime = agent_runtime
        self.harness = harness
        self.id = slug


class _FakeTransport:
    """Records every operation and answers with canned responses."""

    def __init__(self, answers: dict | None = None):
        self.calls: list[tuple] = []
        self.request_ids: list = []
        self._answers = answers or {}

    def _answer(self, op: str) -> dict:
        return self._answers.get(op, {"ok": True})

    async def prompt(self, text: str, mode: str | None = None, origin: str | None = None) -> dict:
        self.calls.append(("prompt", text, mode))
        return self._answer("prompt")

    async def new_session(self, mode: str | None = None, request_id: str | None = None) -> dict:
        self.calls.append(("new_session", mode))
        self.request_ids.append(request_id)
        return self._answer("new_session")

    async def queue_clear(self) -> dict:
        self.calls.append(("queue_clear",))
        return self._answer("queue_clear")

    async def cancel(self) -> dict:
        self.calls.append(("cancel",))
        return self._answer("cancel")

    async def config(self, id: str, value: str) -> dict:
        self.calls.append(("config", id, value))
        return self._answer("config")

    async def state(self) -> dict:
        self.calls.append(("state",))
        return self._answer("state")


@pytest.fixture
def acp_agent():
    """ACP is a harness property (ADR-084) — the stub is omp + cli-bridge,
    nothing more is needed. There is no name-list switch any more."""
    return _StubAgent()


@pytest.fixture
def fake_transport(monkeypatch):
    from app.services import agent_chat_input

    transport = _FakeTransport()

    def _for(agent):
        return transport

    monkeypatch.setattr(agent_chat_input, "transport_for", _for)
    return transport


def _install(monkeypatch, transport):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "transport_for", lambda agent: transport)
    return transport


# ══════════════════════════════════════════════════════════════════════════
# Kanalwahl
# ══════════════════════════════════════════════════════════════════════════


def test_target_kind_is_acp_docker_for_listed_agent(acp_agent):
    from app.services.agent_chat_input import _target_kind

    assert _target_kind(acp_agent) == "acp-docker"


def test_target_kind_is_acp_http_for_hermes(monkeypatch):
    from app import config
    from app.services.agent_chat_input import _target_kind

    monkeypatch.setattr(config.settings, "hermes_driver", "acp")
    agent = _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")
    assert _target_kind(agent) == "acp-http"


def test_target_kind_is_docker_under_global_native_rollback(monkeypatch):
    """The one global emergency exit (OMP_DRIVER_DEFAULT=native, ADR-084)
    puts the whole omp squad back to ``docker`` (tmux) — one for
    all, no name list."""
    from app import config
    from app.services.agent_chat_input import _target_kind

    monkeypatch.setattr(config.settings, "omp_driver_default", "native")
    assert _target_kind(_StubAgent(slug="tui-one")) == "docker"


# ══════════════════════════════════════════════════════════════════════════
# send_text / send_keys
# ══════════════════════════════════════════════════════════════════════════


async def test_send_text_goes_through_the_transport(acp_agent, fake_transport, monkeypatch):
    """Not a single ``docker exec``: if the TUI path were still active, the
    text would run into a window that this agent no longer serves."""
    from app.services import agent_chat_input

    async def _boom(argv):  # pragma: no cover - must never run
        raise AssertionError(f"TUI-Pfad benutzt: {argv}")

    monkeypatch.setattr(agent_chat_input, "_run_docker_exec", _boom)

    await agent_chat_input.send_text(acp_agent, "hallo Agent")

    assert fake_transport.calls == [("prompt", "hallo Agent", "queue")]


async def test_send_text_records_last_sent_for_the_preview(acp_agent, fake_transport):
    """The live preview hangs on what was typed last — the ACP path must not
    lose the anchor, otherwise it shows old history until the end of the turn."""
    from app.services import agent_chat_input

    await agent_chat_input.send_text(acp_agent, "anker")
    assert agent_chat_input.pop_last_sent(str(acp_agent.id)) == "anker"


async def test_send_text_busy_raises_agent_busy(acp_agent, monkeypatch):
    from app.services import agent_chat_input

    transport = _install(
        monkeypatch, _FakeTransport({"prompt": {"ok": False, "error": "busy"}})
    )

    with pytest.raises(agent_chat_input.AgentBusyError):
        await agent_chat_input.send_text(acp_agent, "zweiter Zug")
    assert transport.calls == [("prompt", "zweiter Zug", "queue")]


async def test_send_text_queues_a_mid_turn_message_instead_of_refusing(acp_agent, monkeypatch):
    """Operator finding 09.10.2026: a message sent while the agent works was
    refused by the daemon ("a turn is already running") while the composer
    showed it as queued. The chat asks for ``mode=queue``: the daemon holds
    the message and delivers it when the running turn ends — an answer
    ``queued: true`` is a success, not an error."""
    from app.services import agent_chat_input

    transport = _install(monkeypatch, _FakeTransport(
        {"prompt": {"ok": True, "queued": True, "queueId": "q1", "position": 1}}
    ))
    await agent_chat_input.send_text(acp_agent, "and then this too")
    assert transport.calls == [("prompt", "and then this too", "queue")]


@pytest.mark.parametrize("typed", ["/new", "/clear", "  /CLEAR \n"])
async def test_send_text_new_and_clear_open_a_real_new_session(
    acp_agent, fake_transport, acp_state, typed
):
    """omp does not advertise ``new``/``clear`` over ACP, so typed as text
    they reached the MODEL, which answered "session cleared" while nothing
    changed. MC handles them: a daemon ``new_session`` (queued behind a
    running turn), never a prompt."""
    from app.services import agent_chat_input

    reset = await agent_chat_input.send_text(acp_agent, typed)
    assert fake_transport.calls == [("new_session", "queue")]
    # The request names itself, so the daemon's card and its record point at
    # the activity event of who asked (incident 21.10.2026).
    (request_id,) = fake_transport.request_ids
    assert reset is not None and reset.request_id == request_id
    assert reset.command == typed.strip().lower()


async def test_send_text_new_goes_to_the_agent_when_it_advertises_new(
    acp_agent, fake_transport, acp_state
):
    """A harness that DOES offer ``/new`` over ACP keeps its own command —
    MC only fills the gap."""
    from app.services import agent_chat_input

    acp_state["commands"].append({"name": "new", "description": "New session"})
    await agent_chat_input.send_text(acp_agent, "/new")
    assert fake_transport.calls == [("prompt", "/new", "queue")]


async def test_send_text_clear_with_more_words_is_an_ordinary_message(
    acp_agent, fake_transport, acp_state
):
    from app.services import agent_chat_input

    await agent_chat_input.send_text(acp_agent, "/clear the build cache first")
    assert fake_transport.calls == [("prompt", "/clear the build cache first", "queue")]


async def test_send_text_new_on_a_daemon_without_new_session_is_not_supported(
    acp_agent, acp_state, monkeypatch
):
    """An agent image older than this change answers ``unknown_op``. That
    must be an honest refusal — falling back to a prompt would bring back the
    model pretending to have cleared the session."""
    from app.services import agent_chat_input

    transport = _install(monkeypatch, _FakeTransport(
        {"new_session": {"ok": False, "error": "unknown_op", "detail": "new_session"}}
    ))
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.send_text(acp_agent, "/clear")
    assert transport.calls == [("new_session", "queue")]


@pytest.mark.parametrize("op,typed", [("prompt", "hallo"), ("new_session", "/new")])
async def test_send_text_daemon_not_started_is_agent_starting(acp_agent, acp_state, monkeypatch, op, typed):
    """``not_started`` writes no card — swallowing it as 204 left the operator
    with a message that went nowhere. It is the same wait as a booting TUI."""
    from app.services import agent_chat_input

    _install(monkeypatch, _FakeTransport({op: {"ok": False, "error": "not_started"}}))
    with pytest.raises(agent_chat_input.AgentStartingError):
        await agent_chat_input.send_text(acp_agent, typed)


@pytest.mark.parametrize("op,typed", [("prompt", "hallo"), ("new_session", "/clear")])
async def test_send_text_other_refusals_are_errors_not_204(acp_agent, acp_state, monkeypatch, op, typed):
    from app.services import agent_chat_input

    _install(monkeypatch, _FakeTransport({op: {"ok": False, "error": "bad_mode", "detail": "x"}}))
    with pytest.raises(agent_chat_input.AcpChatRefusedError) as exc:
        await agent_chat_input.send_text(acp_agent, typed)
    assert exc.value.code == "bad_mode"


async def test_send_text_queue_full_is_already_a_card(acp_agent, monkeypatch):
    """``queue_full`` is the one refusal the daemon itself puts in the chat
    as a card — no second error on top."""
    from app.services import agent_chat_input

    _install(monkeypatch, _FakeTransport({"prompt": {"ok": False, "error": "queue_full"}}))
    await agent_chat_input.send_text(acp_agent, "one too many")


async def test_router_maps_acp_refusal_to_409(auth_client, make_agent, monkeypatch):
    import app.routers.agent_chat as agent_chat_mod
    from app.services.agent_chat_input import AcpChatRefusedError

    agent = await make_agent(name="Acp One", agent_runtime="cli-bridge")

    async def _refused(a, text, **_kw):
        raise AcpChatRefusedError("bad_mode")

    monkeypatch.setattr(agent_chat_mod, "send_text", _refused)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/input", json={"text": "x"})
    assert resp.status_code == 409, resp.text
    assert resp.json() == {"reason": "acp_refused", "error": "bad_mode"}


async def test_clear_queue_hands_back_the_texts_oldest_first(acp_agent, monkeypatch):
    from app.services import agent_chat_input

    transport = _install(monkeypatch, _FakeTransport({"queue_clear": {"ok": True, "dropped": [
        {"id": "a", "kind": "prompt", "text": "erste", "at": "t"},
        {"id": "b", "kind": "new_session", "text": "", "at": "t"},
        {"id": "c", "kind": "prompt", "text": "dritte", "at": "t"},
    ]}}))
    assert await agent_chat_input.clear_queue(acp_agent) == ["erste", "/new", "dritte"]
    assert transport.calls == [("queue_clear",)]


async def test_clear_queue_is_not_supported_on_a_tui_agent(monkeypatch):
    from app import config
    from app.services import agent_chat_input

    monkeypatch.setattr(config.settings, "omp_driver_default", "native")
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.clear_queue(_StubAgent(slug="tui-one"))


async def test_send_keys_escape_cancels(acp_agent, fake_transport):
    from app.services import agent_chat_input

    await agent_chat_input.send_keys(acp_agent, ["Escape"])
    assert fake_transport.calls == [("cancel",)]


async def test_send_keys_other_key_not_supported(acp_agent, fake_transport):
    """There is no TUI into which an ``Enter`` or a ``2`` could go —
    an honest 409 instead of a keystroke into the void."""
    from app.services import agent_chat_input

    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.send_keys(acp_agent, ["Enter"])
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.send_keys(acp_agent, ["Escape", "Escape"])
    assert fake_transport.calls == []


# ══════════════════════════════════════════════════════════════════════════
# set_effort / set_model
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture
def acp_state(monkeypatch):
    """State file of the daemon, as the chat daemon writes it."""
    from app.services import agent_chat_input

    state = {
        "version": 1,
        "driver": "omp",
        "busy": False,
        "configOptions": [
            {
                "id": "thinking",
                "category": "thought_level",
                "currentValue": "medium",
                "options": [
                    {"value": "off", "name": "Off"},
                    {"value": "medium", "name": "Medium"},
                    {"value": "high", "name": "High"},
                ],
            },
            {
                "id": "model",
                "category": "model",
                "currentValue": "model-a",
                "options": [
                    {"value": "model-a", "name": "Model A"},
                    {"value": "model-b", "name": "Model B"},
                ],
            },
        ],
        "commands": [
            {"name": "usage", "description": "Show usage", "input": None},
            {"name": "model", "description": None, "input": None},
        ],
    }
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: state)
    return state


async def test_set_effort_sends_config_thinking(acp_agent, fake_transport, acp_state):
    from app.services import agent_chat_input

    await agent_chat_input.set_effort(acp_agent, "high")
    assert fake_transport.calls == [("config", "thinking", "high")]


async def test_set_effort_rejected_by_the_daemon(acp_agent, acp_state, monkeypatch):
    from app.services import agent_chat_input

    _install(
        monkeypatch,
        _FakeTransport({"config": {"ok": False, "error": "rpc_error", "detail": "nope"}}),
    )

    with pytest.raises(agent_chat_input.EffortSwitchRejectedError):
        await agent_chat_input.set_effort(acp_agent, "high")


async def test_set_effort_unknown_level_is_a_bad_request(acp_agent, fake_transport, acp_state):
    """The ladder comes from the agent's state, not from a table."""
    from app.services import agent_chat_input

    with pytest.raises(ValueError):
        await agent_chat_input.set_effort(acp_agent, "ultracode")
    assert fake_transport.calls == []


async def test_set_effort_without_state_is_not_supported(acp_agent, fake_transport, monkeypatch):
    """Without a state file the chip shows nothing — then a
    direct POST must not switch anything either."""
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: None)
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_effort(acp_agent, "high")
    assert fake_transport.calls == []


async def test_set_model_sends_config_model(acp_agent, fake_transport, acp_state):
    from app.services import agent_chat_input

    await agent_chat_input.set_model(acp_agent, "model-b")
    assert fake_transport.calls == [("config", "model", "model-b")]


async def test_set_model_not_supported_on_tui_agent(monkeypatch):
    """The global native rollback (ADR-084) turns the omp agent into a TUI —
    and a TUI has no model picker over the control channel."""
    from app import config
    from app.services import agent_chat_input

    monkeypatch.setattr(config.settings, "omp_driver_default", "native")
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_model(_StubAgent(slug="tui-one"), "model-b")


# ══════════════════════════════════════════════════════════════════════════
# Capabilities from the state file
# ══════════════════════════════════════════════════════════════════════════


async def test_effort_capabilities_from_state(acp_agent, acp_state):
    from app.services import agent_chat_input

    caps = await agent_chat_input.effort_capabilities(acp_agent)
    assert caps["effortLevels"] == ["off", "medium", "high"]
    assert caps["canSwitchEffort"] is True
    assert caps["effort"] == "medium"
    assert caps["effortReason"] is None


async def test_effort_capabilities_without_state(acp_agent, monkeypatch):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: None)
    caps = await agent_chat_input.effort_capabilities(acp_agent)
    assert caps["effortLevels"] == []
    assert caps["canSwitchEffort"] is False
    assert caps["effortReason"] == "acp_state_missing"


# ── Thinking level harness-neutral: id "thinking" OR category "thought_level" ──
#
# Hermes (upstream PR "reasoning effort as an ACP session config option")
# reports its level as ``reasoning_effort`` with the ACP standard category
# ``thought_level`` — omp as ``thinking``. Until 2026-10-22 MC read only the id
# ``thinking``: for Hermes no chip, and as reason ``acp_state_missing``,
# although the state file was freshly there.

#: Exactly the line that Hermes' ACP server reports after the upstream PR
#: (gateway_session_meta.config_options): profile default, off, then the
#: ``--reasoning`` levels of the CLI.
_HERMES_REASONING_OPTION = {
    "type": "select",
    "id": "reasoning_effort",
    "name": "Reasoning effort",
    "category": "thought_level",
    "currentValue": "high",
    "options": [
        {"value": "default", "name": "Default", "description": "The profile's agent.reasoning_effort"},
        {"value": "none", "name": "None", "description": "Thinking off"},
        {"value": "minimal", "name": "minimal"},
        {"value": "low", "name": "low"},
        {"value": "medium", "name": "medium"},
        {"value": "high", "name": "high"},
        {"value": "xhigh", "name": "xhigh"},
        {"value": "max", "name": "max"},
    ],
}

_HERMES_MODE_OPTION = {
    "type": "select",
    "id": "edit_approval_policy",
    "name": "Mode",
    "category": "mode",
    "currentValue": "session",
    "options": [{"value": "session", "name": "Session"}],
}


@pytest.fixture
def hermes_agent(monkeypatch):
    from app import config

    monkeypatch.setattr(config.settings, "hermes_driver", "acp")
    return _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")


def _state(monkeypatch, options):
    from app.services import agent_chat_input

    state = {"version": 1, "driver": "hermes", "busy": False, "configOptions": options}
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: state)
    return state


async def test_effort_capabilities_hermes_reasoning_effort_is_switchable(hermes_agent, monkeypatch):
    from app.services import agent_chat_input

    _state(monkeypatch, [_HERMES_MODE_OPTION, _HERMES_REASONING_OPTION])
    caps = await agent_chat_input.effort_capabilities(hermes_agent)
    assert caps["canSwitchEffort"] is True
    assert caps["effortLevels"] == [
        "default", "none", "minimal", "low", "medium", "high", "xhigh", "max",
    ]
    assert caps["effort"] == "high"
    assert caps["effortReason"] is None


async def test_effort_capabilities_acp_level_is_session_scoped(hermes_agent, monkeypatch):
    """An ACP config option belongs to the session: nothing is written into
    the agent's own settings (``_set_effort_acp`` only sets the option; the
    chat daemon carries it over a /new). The composer must not promise
    "becomes the default" — harness-neutral, omp-over-ACP included."""
    from app.services import agent_chat_input

    _state(monkeypatch, [_HERMES_MODE_OPTION, _HERMES_REASONING_OPTION])
    caps = await agent_chat_input.effort_capabilities(hermes_agent)
    assert caps["effortScope"] == "session"


async def test_set_effort_hermes_sends_the_matched_option_id(hermes_agent, fake_transport, monkeypatch):
    """The REAL id of the found line goes back — a hard-coded
    ``thinking`` is not even rejected by Hermes, it means nothing there."""
    from app.services import agent_chat_input

    _state(monkeypatch, [_HERMES_MODE_OPTION, _HERMES_REASONING_OPTION])
    await agent_chat_input.set_effort(hermes_agent, "xhigh")
    assert fake_transport.calls == [("config", "reasoning_effort", "xhigh")]


async def test_effort_capabilities_state_without_thinking_level_is_harness_no_effort(
    hermes_agent, monkeypatch,
):
    """Hermes before the upstream PR: state file freshly there, but no
    thinking level on offer. That is NOT ``acp_state_missing`` — the reason
    names the harness, so that the UI can say "Hermes offers no thinking level"
    instead of "terminal missing"."""
    from app.services import agent_chat_input

    _state(monkeypatch, [])
    caps = await agent_chat_input.effort_capabilities(hermes_agent)
    assert caps["canSwitchEffort"] is False
    assert caps["effortLevels"] == []
    assert caps["effortReason"] == "harness_no_effort"
    assert caps["effortHarness"] == "hermes"

    _state(monkeypatch, [_HERMES_MODE_OPTION])
    caps = await agent_chat_input.effort_capabilities(hermes_agent)
    assert caps["effortReason"] == "harness_no_effort"


async def test_effort_capabilities_hermes_without_state_file_is_acp_state_missing(
    hermes_agent, monkeypatch,
):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: None)
    caps = await agent_chat_input.effort_capabilities(hermes_agent)
    assert caps["effortReason"] == "acp_state_missing"


async def test_set_effort_state_without_thinking_level_is_not_supported(
    hermes_agent, fake_transport, monkeypatch,
):
    from app.services import agent_chat_input

    _state(monkeypatch, [_HERMES_MODE_OPTION])
    with pytest.raises(agent_chat_input.InputNotSupportedError):
        await agent_chat_input.set_effort(hermes_agent, "high")
    assert fake_transport.calls == []


async def test_omp_thinking_without_category_still_matches(acp_agent, fake_transport, monkeypatch):
    """omp stays as today: the id ``thinking`` alone is enough (older
    state files carry no category)."""
    from app.services import agent_chat_input

    _state(monkeypatch, [{"id": "thinking", "currentValue": "low",
                          "options": [{"value": "low"}, {"value": "high"}]}])
    caps = await agent_chat_input.effort_capabilities(acp_agent)
    assert caps["effortLevels"] == ["low", "high"]
    assert caps["effort"] == "low"
    await agent_chat_input.set_effort(acp_agent, "high")
    assert fake_transport.calls == [("config", "thinking", "high")]


async def test_slash_commands_from_state(acp_agent, acp_state):
    from app.services import agent_chat_input

    caps = await agent_chat_input.slash_command_capabilities(acp_agent)
    assert caps["slashCommands"] == [
        {"name": "usage", "description": "Show usage"},
        {"name": "model", "description": None},
        {"name": "new", "description": "Start a new session"},
        {"name": "clear", "description": "Clear the conversation (starts a new session)"},
    ]


async def test_slash_commands_do_not_shadow_an_advertised_new(acp_agent, acp_state):
    from app.services import agent_chat_input

    acp_state["commands"].append({"name": "new", "description": "agent's own"})
    caps = await agent_chat_input.slash_command_capabilities(acp_agent)
    names = [c["name"] for c in caps["slashCommands"]]
    assert names.count("new") == 1 and names.count("clear") == 1
    assert {"name": "new", "description": "agent's own"} in caps["slashCommands"]


async def test_slash_commands_without_state(acp_agent, monkeypatch):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: None)
    caps = await agent_chat_input.slash_command_capabilities(acp_agent)
    assert [c["name"] for c in caps["slashCommands"]] == ["new", "clear"]


async def test_model_options_from_state(acp_agent, acp_state):
    """``command`` is the bare value: the composer sends it as
    ``/model <command>`` — a prepended "/model " would give
    ``/model /model model-b``."""
    from app.services import agent_chat_input

    caps = await agent_chat_input.model_options_capabilities(acp_agent)
    assert [(o["command"], o["label"]) for o in caps["modelOptions"]] == [
        ("model-a", "Model A"),
        ("model-b", "Model B"),
    ]
    assert caps["model"] == "model-a"


async def test_model_options_without_state(acp_agent, monkeypatch):
    from app.services import agent_chat_input

    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda agent: None)
    caps = await agent_chat_input.model_options_capabilities(acp_agent)
    assert caps["modelOptions"] == []
    assert caps["model"] is None


# ══════════════════════════════════════════════════════════════════════════
# Router
# ══════════════════════════════════════════════════════════════════════════


async def test_router_maps_busy_to_409(auth_client, make_agent, monkeypatch):
    """A second prompt during a running turn is not a server error,
    but a refusal that the composer can display."""
    import app.routers.agent_chat as agent_chat_mod
    from app.services.agent_chat_input import AgentBusyError

    agent = await make_agent(name="Acp One", agent_runtime="cli-bridge")

    async def _busy(a, text, **_kw):
        raise AgentBusyError()

    monkeypatch.setattr(agent_chat_mod, "send_text", _busy)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "zweiter Zug"}
    )
    assert resp.status_code == 409, resp.text
    assert resp.json()["reason"] == "agent_busy"


async def test_router_maps_unreachable_to_502(auth_client, make_agent, monkeypatch):
    """Daemon dead = "nobody there right now" — 502 with its own reason,
    not the same 409 as a refusal on the merits."""
    import app.routers.agent_chat as agent_chat_mod
    from app.services.acp_chat_transport import AcpChatUnreachableError

    agent = await make_agent(name="Acp One", agent_runtime="cli-bridge")

    async def _dead(a, text, **_kw):
        raise AcpChatUnreachableError("socket weg")

    monkeypatch.setattr(agent_chat_mod, "send_text", _dead)

    resp = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/input", json={"text": "hallo"}
    )
    assert resp.status_code == 502, resp.text
    assert resp.json()["reason"] == "acp_unreachable"


async def test_router_queue_clear_returns_the_dropped_texts(auth_client, make_agent, monkeypatch):
    import app.routers.agent_chat as agent_chat_mod

    agent = await make_agent(name="Acp One", agent_runtime="cli-bridge")

    async def _clear(a):
        return ["erste", "zweite"]

    monkeypatch.setattr(agent_chat_mod, "clear_queue", _clear)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/queue/clear")
    assert resp.status_code == 200, resp.text
    assert resp.json() == {"dropped": ["erste", "zweite"]}


async def test_router_queue_clear_maps_refusals(auth_client, make_agent, monkeypatch):
    import app.routers.agent_chat as agent_chat_mod
    from app.services.acp_chat_transport import AcpChatUnreachableError
    from app.services.agent_chat_input import InputNotSupportedError

    agent = await make_agent(name="Acp One", agent_runtime="cli-bridge")

    async def _tui(a):
        raise InputNotSupportedError()

    monkeypatch.setattr(agent_chat_mod, "clear_queue", _tui)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/queue/clear")
    assert resp.status_code == 409 and resp.json()["reason"] == "input_not_supported"

    async def _dead(a):
        raise AcpChatUnreachableError("socket weg")

    monkeypatch.setattr(agent_chat_mod, "clear_queue", _dead)
    resp = await auth_client.post(f"/api/v1/agents/{agent.id}/chat/queue/clear")
    assert resp.status_code == 502 and resp.json()["reason"] == "acp_unreachable"


# ══════════════════════════════════════════════════════════════════════════
# Adapter registration (Hermes reads the omp transcript format)
# ══════════════════════════════════════════════════════════════════════════


def test_hermes_uses_the_omp_transcript_adapter(tmp_path, monkeypatch):
    """Without this registration the Hermes branch in
    ``omp_chat.resolve_transcript_dir`` would be dead code: the history endpoint
    ALWAYS asks via ``adapter_for``, and an unknown harness ends up
    with the Claude adapter, which finds nothing for a host agent."""
    from app.services import omp_chat
    from app.services.transcript_adapters import adapter_for

    monkeypatch.setattr(omp_chat, "_host_home", lambda: tmp_path)
    agent = _StubAgent(slug="hermes", agent_runtime="host", harness="hermes")

    adapter = adapter_for(agent)
    assert adapter.resolve_transcript_dir(agent) == (
        tmp_path / ".mc/agents/hermes/omp-sessions"
    )


async def test_agents_endpoints_expose_headless_chat(auth_client, make_agent):
    """The frontend hides the chat/terminal switch based on this
    field — it must be in BOTH responses, list as well as detail. ACP is
    a harness property (ADR-084): omp + cli-bridge is enough, no list switch."""
    agent = await make_agent(name="Acp One", agent_runtime="cli-bridge", harness="omp")

    detail = await auth_client.get(f"/api/v1/agents/{agent.id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["headless_chat"] is True

    listing = await auth_client.get("/api/v1/agents")
    rows = {row["id"]: row for row in listing.json()}
    assert rows[str(agent.id)]["headless_chat"] is True
