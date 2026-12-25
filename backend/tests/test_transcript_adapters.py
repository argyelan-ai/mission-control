"""Tests for the adapter registry of the sessions chat view.

The registry answers the question "which CLI am I actually reading here".
Before, it was hard-wired to "Claude Code" — with three consequences that were
all silently wrong (see the module docstring of ``transcript_adapters``).
These tests pin the routing.
"""
import pytest

import dataclasses
from pathlib import Path
from app.services import omp_chat, pane_state, transcript_chat
from app.services.transcript_adapters import TranscriptAdapter, adapter_for, adapter_for_harness


class _Agent:
    def __init__(self, slug="omp-agent", agent_runtime="cli-bridge", harness="omp"):
        self.slug = slug
        self.agent_runtime = agent_runtime
        self.harness = harness
        self.sealed = False


def test_omp_agent_gets_the_omp_adapter():
    a = adapter_for(_Agent(harness="omp"))
    assert a.name == "omp"
    assert a.process_name == "omp"
    assert a.resolve_transcript_dir is omp_chat.resolve_transcript_dir
    assert a.find_active_session is omp_chat.find_active_session
    assert a.transcript_allowed is omp_chat.transcript_allowed
    assert a.parse_pane_state is omp_chat.parse_pane_state
    assert a.peek_entry_id is omp_chat.peek_entry_id
    assert a.transcript_suggests_turn_ended is omp_chat.transcript_suggests_turn_ended


def test_claude_agent_gets_the_claude_adapter():
    a = adapter_for(_Agent(slug="alpha", harness="claude"))
    assert a.name == "claude"
    assert a.process_name == "claude"
    assert a.resolve_transcript_dir is transcript_chat.resolve_transcript_dir
    assert a.find_active_session is transcript_chat.find_active_session
    assert a.transcript_allowed is transcript_chat.transcript_allowed
    assert a.parse_pane_state is pane_state.parse_pane_state


@pytest.mark.parametrize(
    "agent",
    [None, _Agent(harness=None), _Agent(harness="kimi"), object()],
)
def test_unknown_harness_falls_back_to_claude(agent):
    """No privacy hole: the Claude adapter then decides itself whether
    this agent has a transcript at all. A foreign harness without its
    own adapter ends up in the same state as before the registry.

    ``hermes`` was in this list until 13.09.2026 — since "chat over
    ACP" it has its own entry (the omp adapter, same format,
    see ``test_hermes_shares_the_omp_adapter``)."""
    assert adapter_for(agent).name == "claude"


def test_hermes_shares_the_omp_adapter():
    """The hermes chat daemon writes the same omp transcript format
    (docs/specs/chat-over-acp.md). Without this entry the host+hermes
    branch in ``omp_chat.resolve_transcript_dir`` would be dead code: the
    history endpoint always asks via ``adapter_for``."""
    assert adapter_for(_Agent(slug="hermes", harness="hermes")).name == "omp"


def test_claude_parser_factory_is_stateless():
    a = adapter_for(_Agent(harness="claude"))
    # ADR-110 §7: every parser is wrapped by the seal gate; the wrapped one
    # is still the stateless function itself.
    assert a.new_parser()._parser is transcript_chat.parse_transcript_line


def test_omp_parser_factory_returns_a_fresh_instance_each_time():
    """The omp parser keeps state (the effort level) — two reads
    must not share it."""
    a = adapter_for(_Agent(harness="omp"))
    p1, p2 = a.new_parser(), a.new_parser()
    assert p1 is not p2
    assert isinstance(p1._parser, omp_chat.OmpLineParser)
    assert p1._parser is not p2._parser


def test_every_adapter_offers_the_full_contract():
    """A new harness must not leave out a field — otherwise the core only falls
    on its face in operation.

    The field list is READ from the dataclass, not maintained here. The
    previous version listed eight names by hand and thereby already overlooked
    ``name`` and ``session_scan_root``; a newly added field would have stayed
    silently unchecked — blind at exactly the moment the
    guard is meant for.
    """
    for harness in ("claude", "openclaude", "omp", "kimi", None):
        a = adapter_for(_Agent(harness=harness))
        for field in dataclasses.fields(TranscriptAdapter):
            value = getattr(a, field.name)
            if field.name in ("name", "process_name"):
                assert isinstance(value, str) and value, (harness, field.name)
            elif field.name == "fresh_session_pane_marker":
                # Optional terminal marker: not every CLI needs it
                # (Claude Code writes the switch into the transcript itself).
                assert value is None or (isinstance(value, str) and value), (harness, field.name)
            elif field.name == "preview_channel":
                # Optional preview channel (PR #473): only ACP-capable harnesses
                # write a previews/ file; ``None`` means for the tailer
                # "no second tailer, no thread hop" — a lambda dummy
                # would undermine the gate.
                assert value is None or callable(value), (harness, field.name)
            elif field.name in ("find_task_session", "find_task_sessions"):
                # Optional (20.10.2026): only a harness that runs tasks in
                # sessions of their OWN has one; ``None`` = the task runs in
                # the chat itself and the chat's task block stays away.
                assert value is None or callable(value), (harness, field.name)
                # Both or neither: the task block and the task steps ask the
                # same question of the harness.
                assert (a.find_task_session is None) == (a.find_task_sessions is None), harness
            elif field.name in ("journal_files", "journal_file"):
                # Optional (ADR-117 §6): only a harness whose adapter writes
                # chat journals; ``None`` = the chat core leaves it alone.
                assert value is None or callable(value), (harness, field.name)
            elif field.name in ("own_record", "todays_state"):
                # Optional (ADR-117, the comparison before the switch): both
                # or neither, and only where there are journals to compare.
                assert value is None or callable(value), (harness, field.name)
                assert (a.own_record is None) == (a.todays_state is None) == (a.journal_files is None), harness
            elif field.name == "head_transcript_glob":
                # Optional: a harness adapter may have no head reader yet
                # (docs/decisions/085 Nachtrag 2026-10-04) — ``None`` means
                # ``adapter_for_harness`` reports "no_reader" for it, never
                # a silent wrong glob.
                assert value is None or (isinstance(value, str) and value), (harness, field.name)
            elif field.name == "sealed":
                # ADR-110 §7: copied verbatim from the agent; the parser
                # wrapper is strict about it.
                assert value is None or isinstance(value, bool), (harness, field.name)
            else:
                assert callable(value), (harness, field.name)


def test_adapter_for_harness_is_strict_never_a_silent_claude_fallback():
    """``adapter_for`` is right for an agent (duck-typed, Claude default for
    anything unknown). A head is identified by a plain harness STRING
    (``spec["harness"]``), which has no ``.harness`` attribute for
    ``adapter_for`` to read — so this strict sibling exists instead
    (docs/decisions/085 Nachtrag 2026-10-04; anhang.md section B)."""
    assert adapter_for_harness("claude").name == "claude"
    assert adapter_for_harness("openclaude").name == "openclaude"
    assert adapter_for_harness("omp").name == "omp"
    # hermes shares the omp reader (same transcript format) — same contract
    # as adapter_for's own hermes-shares-omp wiring, tested above.
    assert adapter_for_harness("hermes").name == "omp"
    for bad in ("kimi", "grok", None, "", 123, object()):
        assert adapter_for_harness(bad) is None, bad


def test_only_omp_needs_a_pane_marker_for_a_fresh_session():
    """omp creates no file on ``/new`` — only its terminal shows the
    switch, so only its adapter carries the marker. Claude Code opens
    a new file on ``/clear``; a marker there would be a second,
    contradictory trigger."""
    assert adapter_for(_Agent(harness="omp")).fresh_session_pane_marker == "New session started"
    for harness in ("claude", "openclaude", "kimi", None):
        assert adapter_for(_Agent(harness=harness)).fresh_session_pane_marker is None, harness


def test_only_claude_shaped_adapters_look_for_subagent_runs():
    """Only Claude Code (and its fork openclaude) writes subagent files.
    omp demonstrably has no sidechains — it gets the empty default,
    without an ``if harness ==`` being needed anywhere."""
    for harness in ("claude", "openclaude"):
        a = adapter_for(_Agent(harness=harness))
        assert a.subagent_runs is transcript_chat.subagent_runs, harness

    for harness in ("omp",):
        a = adapter_for(_Agent(harness=harness))
        assert a.subagent_runs(Path("/does/not/exist.jsonl")) == [], harness


def test_claude_stamp_usage_still_reaches_the_statusline_reader(tmp_path, monkeypatch):
    """The adapter must not lose the Claude refinement — it derives
    root + session ID from the path, as ``read_history`` did itself
    before."""
    seen = {}

    def fake(ev, root, session_id):
        seen["root"] = root
        seen["session_id"] = session_id

    monkeypatch.setattr(transcript_chat, "_stamp_usage_source", fake)
    path = tmp_path / "claude-config" / "projects" / "-home-agent" / "sess-1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("")
    adapter_for(_Agent(harness="claude")).stamp_usage({"kind": "usage"}, path)
    assert seen == {"root": tmp_path / "claude-config", "session_id": "sess-1"}


def test_omp_and_claude_disagree_about_the_same_pane():
    """The core reason for the registry: the same pane capture means
    something different for the two CLIs. The Claude parser sees nothing it
    knows in the omp TUI."""
    from tests.test_omp_chat import PANE_WORKING_GENERIC

    assert omp_chat.parse_pane_state(PANE_WORKING_GENERIC, False)["status"] == "working"
    assert pane_state.parse_pane_state(PANE_WORKING_GENERIC, False)["status"] == "unknown"


def test_only_omp_offers_a_preview_channel():
    """The preview channel (PR #473) belongs to the omp adapter; all other
    harnesses report ``None``, so the tailer does not even start the second tailer and the
    ``to_thread`` hop."""
    assert callable(adapter_for(_Agent(harness="omp")).preview_channel)
    for harness in ("claude", "openclaude", "kimi", None):
        assert adapter_for(_Agent(harness=harness)).preview_channel is None, harness
