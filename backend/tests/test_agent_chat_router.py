"""Task A4 — live transcript tailer + `/agents/{id}/chat/history|stream` router.

Two layers:

1. Router tests (history endpoint only — the SSE endpoint's response never
   terminates on its own, so it isn't exercised end-to-end here, matching
   how every other `*/stream` endpoint in this suite is (not) tested):
   - 200 with a fixture transcript (``resolve_transcript_dir`` monkeypatched
     to a tmp dir with a real ``.jsonl``)
   - 404 ``{"reason": "no_transcript"}`` for a host agent with no transcript
     dir at all (Hermes — not in the Boss allowlist, so
     ``resolve_transcript_dir`` returns None with zero monkeypatching)
   - 401 without a token

2. ``ChatTailerManager`` unit tests: refcounted acquire/release, new-bytes
   publishing (with a partial trailing line held back), session rollover to
   a newer ``.jsonl``, and a disappeared file not crashing the poll loop.
"""
from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import time
import uuid

import pytest
from httpx import AsyncClient
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from tests.conftest import test_engine

from tests.seal_helpers import unsealed, unsealed_stand_in  # noqa: E402,F401 — fixture used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("unsealed_stand_in")]


# ══════════════════════════════════════════════════════════════════════════
# Router: /agents/{id}/chat/history
# ══════════════════════════════════════════════════════════════════════════


def _user_line(text: str, msg_uuid: str = "u1", ts: str = "2026-08-13T00:00:00Z") -> str:
    return json.dumps(
        {
            "type": "user",
            "uuid": msg_uuid,
            "timestamp": ts,
            "message": {"content": [{"type": "text", "text": text}]},
        }
    )


async def test_history_200_for_agent_with_fixture_transcript(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    tdir = tmp_path / "rex-transcripts"
    tdir.mkdir()
    (tdir / "sess1.jsonl").write_text(_user_line("hello from fixture") + "\n")

    import app.services.transcript_chat as transcript_chat_mod
    import app.services.agent_chat_input as agent_chat_input_mod

    monkeypatch.setattr(transcript_chat_mod, "resolve_transcript_dir", lambda a: tdir)
    # "rex" really exists in the fleet — never read capabilities.model/effort
    # from the host's LIVE settings.json (real-host leak).
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_model", lambda slug: None)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_effort_level", lambda slug, levels=(): None)
    # This test is about the transcript page + effort capabilities, not skill
    # discovery — point the skills scan at a dir that doesn't exist so the
    # result is deterministic (builtins only) regardless of whatever real
    # skills happen to be synced for this agent slug on the host running the
    # test suite (real skills DID leak in here once — "rex" is a real fleet
    # agent slug with a real ~/.mc/agents/rex/claude-config/skills/ dir).
    # The cache is ALSO cleared — it's keyed by slug and a previous test run
    # within the same pytest process could have cached "rex"'s real skills
    # before this monkeypatch even applies, since a cache hit short-circuits
    # before _agent_skills_dir is ever called again.
    monkeypatch.setattr(
        agent_chat_input_mod, "_agent_skills_dir", lambda slug: tmp_path / "no-skills-dir"
    )
    monkeypatch.setattr(agent_chat_input_mod, "_slash_commands_cache", {})
    # Same real-host-leak concern as the skills dir above, but for the model
    # catalog: a cli-bridge agent triggers harness_catalog.discover_model_catalog
    # -> resolve_cli_version -> a REAL `docker exec ... claude --version`
    # subprocess call unless mocked — "rex" being a real fleet agent slug
    # means this would hit an actual container on the host running the
    # suite. Force the empty-catalog (static-alias-fallback) path instead;
    # the catalog's own behavior is covered by test_harness_catalog.py.
    async def _empty_catalog(agent, model=None):
        return []

    monkeypatch.setattr(agent_chat_input_mod, "discover_model_catalog", _empty_catalog)
    # effort_capabilities' version-drift check ALSO calls resolve_cli_version
    # independently (not through discover_model_catalog) — same real-docker-
    # exec risk, mocked out the same way.
    async def _no_version(agent):
        return None

    monkeypatch.setattr(agent_chat_input_mod, "resolve_cli_version", _no_version)
    # Dritter Weg in dieselbe Falle (19.08.2026): effort_capabilities fragt
    # now asks the /model picker whether the agent's MODEL knows effort levels —
    # without a stub that opens a real throwaway window in the container of "rex".
    # ``supported=None`` = "not determined", the previous state.
    async def _effort_unknown(agent, model=None):
        return {"supported": None, "model": None, "level": None}

    monkeypatch.setattr(agent_chat_input_mod, "discover_effort_support", _effort_unknown)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["session"]["sessionId"] == "sess1"
    assert len(body["events"]) == 1
    assert body["events"][0]["kind"] == "message"
    assert body["events"][0]["text"] == "hello from fixture"
    # session.live stays backward-compatible; aliveness is the new signal
    # (the fixture file was just written -> both agree it's "active").
    assert body["session"]["live"] is True
    assert body["session"]["aliveness"] == "active"
    # Dynamic effort-level capabilities (docker/cli-bridge agent): the
    # discovered 6-level list, switching allowed. slashCommands: builtins
    # only (skills dir monkeypatched to not exist, see above). modelOptions:
    # static-alias fallback (catalog forced empty, see above).
    assert body["capabilities"] == {
        "effortLevels": ["low", "medium", "high", "xhigh", "max", "ultracode"],
        "canSwitchEffort": True,
        # Initial values for the composer as long as the session has no
        # usage event yet. The fixture agent has no settings.json -> None.
        "effort": None,
        "effortShared": False,
        # Switchable -> no reason needed (openclaude round 2026-08-19).
        "effortReason": None,
        "model": None,
        "slashCommands": list(agent_chat_input_mod._BUILTIN_SLASH_COMMANDS),
        "modelOptions": (await agent_chat_input_mod.model_options_capabilities(agent))[
            "modelOptions"
        ],
        # P3: no mode switch for a TUI agent (only ACP agents report modes).
        "modeOptions": [],
        "mode": None,
    }


async def test_history_200_capabilities_boss_cannot_switch_effort(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """Boss (host runtime) has no pane probe — SWITCHING must stay off. Since
    2026-08-18 the backend still returns the level ladder for host+harness=claude
    (canSwitchEffort=false = "the harness knows it, but you may not
    press it"): the frontend uses it to proportion the column of the
    read-only brain chip, instead of showing Boss the bare old label.
    slashCommands still shows the builtins (those aren't docker-gated),
    just no skill discovery (host has no claude-config mount to scan)."""
    agent = await make_agent(name="Boss", agent_runtime="host", slug="boss", harness="claude")

    tdir = tmp_path / "boss-transcripts"
    tdir.mkdir()
    (tdir / "sess1.jsonl").write_text(_user_line("hi from boss") + "\n")

    import app.services.transcript_chat as transcript_chat_mod
    import app.services.agent_chat_input as agent_chat_input_mod

    monkeypatch.setattr(transcript_chat_mod, "resolve_transcript_dir", lambda a: tdir)
    # Only the capabilities derivation is under test here — bypass the A2
    # Boss privacy heuristic (cwd/branch sniffing) entirely rather than
    # constructing a transcript line that would satisfy it.
    monkeypatch.setattr(transcript_chat_mod, "transcript_allowed", lambda a, p: True)
    # Real fleet slugs — the capabilities.model/effort branch must never read the
    # settings.json of the RUNNING agent from the host (real-host leak).
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_model", lambda slug: None)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_effort_level", lambda slug, levels=(): None)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_effort_level_at", lambda path, levels=(): None)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_model_at", lambda path: None)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")

    assert resp.status_code == 200, resp.text
    assert resp.json()["capabilities"] == {
        "effortLevels": ["low", "medium", "high", "xhigh", "max", "ultracode"],
        # Switchable since 2026-08-19: the bridge types, the transcript
        # verified. effortShared tells the UI that a persisting
        # level also switches the operator's local Claude sessions
        # (geteilte ~/.claude/settings.json).
        "canSwitchEffort": True,
        "effort": None,
        "effortShared": True,
        # Switchable -> no reason needed. The field only carries the WHY
        # when nothing works (openclaude round 2026-08-19).
        "effortReason": None,
        "model": None,
        "slashCommands": list(agent_chat_input_mod._BUILTIN_SLASH_COMMANDS),
        # modelOptions: Boss has no harness (host runtime) -> catalog is
        # empty, no subprocess attempted at all -> static-alias fallback,
        # same list a docker agent gets on a cold cache.
        "modelOptions": (await agent_chat_input_mod.model_options_capabilities(agent))[
            "modelOptions"
        ],
        # P3: Boss has no ACP chat -> no mode switch.
        "modeOptions": [],
        "mode": None,
    }


async def test_history_404_no_transcript_for_host_agent_without_dir(auth_client: AsyncClient, make_agent):
    # "hermes" is a host-runtime agent but not in the Boss allowlist —
    # resolve_transcript_dir() returns None for it with no monkeypatching.
    agent = await make_agent(name="Hermes", agent_runtime="host", slug="hermes")

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")

    assert resp.status_code == 404
    assert resp.json() == {"reason": "no_transcript"}


async def test_history_404_no_transcript_when_dir_has_no_sessions(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()

    import app.services.transcript_chat as transcript_chat_mod

    monkeypatch.setattr(transcript_chat_mod, "resolve_transcript_dir", lambda a: empty_dir)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")

    assert resp.status_code == 404
    assert resp.json() == {"reason": "no_transcript"}


async def test_history_requires_auth(client: AsyncClient, make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    resp = await client.get(f"/api/v1/agents/{agent.id}/chat/history")

    assert resp.status_code == 401


async def test_history_404_for_unknown_agent(auth_client: AsyncClient):
    resp = await auth_client.get(f"/api/v1/agents/{uuid.uuid4()}/chat/history")
    assert resp.status_code == 404


# ══════════════════════════════════════════════════════════════════════════
# ChatTailerManager
# ══════════════════════════════════════════════════════════════════════════


async def _wait_until(predicate, timeout: float = 3.0, interval: float = 0.02) -> bool:
    elapsed = 0.0
    while elapsed < timeout:
        if predicate():
            return True
        await asyncio.sleep(interval)
        elapsed += interval
    return predicate()


@pytest.fixture
def fake_broadcast(monkeypatch):
    """Patches ``transcript_chat.sse.broadcast`` and returns the list it
    appends (channel, event_type, data) tuples to."""
    import app.services.transcript_chat as transcript_chat

    published: list[tuple[str, str, dict]] = []

    async def _fake(channel: str, event_type: str, data: dict) -> None:
        published.append((channel, event_type, data))

    monkeypatch.setattr(transcript_chat.sse, "broadcast", _fake)
    return published


def _async_return(value):
    """Small helper: a coroutine that always returns the same value."""
    async def _inner(*_args, **_kwargs):
        return value
    return _inner


@pytest.fixture
def manager():
    from app.services.transcript_chat import ChatTailerManager

    m = ChatTailerManager()
    m.POLL_INTERVAL = 0.02
    # The probe interval counts in seconds (no longer in poll passes), so
    # it has to shrink here just like the poll interval — otherwise every
    # test that needs a SECOND state message waits a full 2 seconds for it.
    m.STATE_PROBE_INTERVAL_SECONDS = 0.02
    return m


async def test_tailer_seeds_the_parser_off_the_event_loop(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """``new_parser(initial_path)`` must not run on the event loop.

    For omp that is ``OmpLineParser.seed_from`` — it reads the WHOLE
    session file with ``open()``. Once per agent on the first SSE connect,
    and for that time the complete FastAPI loop stands still. The same rule that
    ``_run`` further below formulates for ``transcript_allowed`` itself
    („same rule as every other disk read in this loop")."""
    import dataclasses
    import threading

    import app.services.transcript_adapters as transcript_adapters

    loop_thread = threading.get_ident()
    seeded_in: list[int] = []
    base = transcript_adapters.adapter_for(None)

    def _spy_new_parser(session_path=None):
        seeded_in.append(threading.get_ident())
        return base.new_parser(session_path)

    spy = dataclasses.replace(base, new_parser=_spy_new_parser)
    monkeypatch.setattr(transcript_adapters, "adapter_for", lambda agent: spy)

    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    try:
        assert await _wait_until(lambda: bool(seeded_in))
    finally:
        await manager.release("agent-1")

    assert seeded_in and loop_thread not in seeded_in


async def test_tailer_publishes_appended_line(manager, fake_broadcast, tmp_path):
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    try:
        session_file.write_text(_user_line("hello", msg_uuid="u1") + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) > 0)
    finally:
        await manager.release("agent-1")

    channel, event_type, data = fake_broadcast[0]
    assert channel == "mc:agent:agent-1:chat"
    assert event_type == "chat_event"
    assert data["kind"] == "message"
    assert data["text"] == "hello"


async def test_tailer_holds_back_partial_trailing_line(manager, fake_broadcast, tmp_path):
    """A write that lands mid-line must not be parsed until the newline
    arrives — the tailer buffers the remainder across polls."""
    session_file = tmp_path / "sess1.jsonl"
    full_line = _user_line("complete once flushed", msg_uuid="u1")
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    try:
        # Write only the first half of the line (no trailing newline).
        session_file.write_text(full_line[: len(full_line) // 2])
        await asyncio.sleep(0.1)
        assert fake_broadcast == []  # nothing published yet — line incomplete

        # Now complete it.
        session_file.write_text(full_line + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) > 0)
    finally:
        await manager.release("agent-1")

    assert fake_broadcast[0][2]["text"] == "complete once flushed"


async def test_tailer_session_changed_on_newer_jsonl(manager, fake_broadcast, tmp_path):
    old_session = tmp_path / "sess-old.jsonl"
    old_session.write_text(_user_line("in the old session", msg_uuid="u-old") + "\n")

    await manager.acquire("agent-1", old_session)
    try:
        # A newer file lands in the same directory — simulate a fresh
        # Claude Code session starting.
        await asyncio.sleep(0.05)
        new_session = tmp_path / "sess-new.jsonl"
        new_session.write_text("")
        # Ensure a strictly newer mtime than old_session.
        import os
        os.utime(new_session, None)

        assert await _wait_until(
            lambda: any(d.get("kind") == "session_changed" for _, _, d in fake_broadcast)
        )

        # Events appended to the new file are now published too.
        fake_broadcast.clear()
        new_session.write_text(_user_line("in the new session", msg_uuid="u-new") + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) > 0)
    finally:
        await manager.release("agent-1")

    assert fake_broadcast[-1][2]["text"] == "in the new session"


async def test_tailer_rollover_respects_boss_privacy_gate(manager, fake_broadcast, tmp_path):
    """A session rollover to a newer .jsonl must re-run the same Boss privacy
    gate the SSE handshake enforces at connect time (``transcript_allowed``,
    ``agent_chat.py:80``) — not just at ``acquire()`` time. A disallowed
    newest-mtime file (e.g. Mark's own personal session sitting in Boss's
    transcript dir, distinguishable only by ``cwd``) must be neither adopted
    nor published (review finding I-1)."""
    old_session = tmp_path / "sess-old.jsonl"
    old_session.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "u-old",
                "timestamp": "2026-08-13T00:00:00Z",
                "cwd": "/Users/mark/.mc/checkouts/mission-control",
                "message": {"content": [{"type": "text", "text": "boss work"}]},
            }
        )
        + "\n"
    )

    agent = _StubAgent(agent_runtime="host", slug="boss")

    await manager.acquire("agent-1", old_session, agent)
    try:
        await asyncio.sleep(0.05)
        new_session = tmp_path / "sess-new.jsonl"
        new_session.write_text(
            json.dumps(
                {
                    "type": "user",
                    "uuid": "u-new",
                    "timestamp": "2026-08-13T00:00:01Z",
                    "cwd": "/Users/mark/personal-project",
                    "message": {"content": [{"type": "text", "text": "private session"}]},
                }
            )
            + "\n"
        )
        # Ensure a strictly newer mtime than old_session.
        import os
        os.utime(new_session, None)

        # Give the tailer several poll ticks — enough for a wrongful rollover
        # to have already happened if the gate weren't re-checked.
        await asyncio.sleep(0.15)
    finally:
        await manager.release("agent-1")

    assert not any(d.get("kind") == "session_changed" for _, _, d in fake_broadcast)
    assert not any(d.get("text") == "private session" for _, _, d in fake_broadcast)


async def test_tailer_survives_disappearing_file(manager, fake_broadcast, tmp_path):
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    try:
        # Append AFTER acquire — offset is seeded from the (empty) file at
        # acquire time, so a line written before acquire would never publish.
        with session_file.open("a") as f:
            f.write(_user_line("before delete", msg_uuid="u1") + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) > 0)
        session_file.unlink()
        # Give the loop a few ticks to poll a missing file — must not raise
        # or kill the task.
        await asyncio.sleep(0.15)
        assert not manager._tasks["agent-1"].done()
    finally:
        await manager.release("agent-1")


async def test_tailer_seeds_offset_skips_preexisting_content(manager, fake_broadcast, tmp_path):
    """Acquiring against an already-populated transcript must not re-read and
    re-broadcast its existing content as live chat_events (that would
    duplicate what /chat/history already returned) — only lines appended
    after acquire should publish."""
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text(_user_line("already here before acquire", msg_uuid="u0") + "\n")

    await manager.acquire("agent-1", session_file)
    try:
        await asyncio.sleep(0.1)
        assert fake_broadcast == []  # nothing published for pre-existing content

        with session_file.open("a") as f:
            f.write(_user_line("new after acquire", msg_uuid="u1") + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) > 0)
    finally:
        await manager.release("agent-1")

    assert fake_broadcast[0][2]["text"] == "new after acquire"


def _preview_line(text: str) -> str:
    return json.dumps(
        {"type": "custom_message", "content": text, "timestamp": "2026-09-16T21:41:00Z"}
    )


async def test_tailer_preview_channel_skips_preexisting_snapshots(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """Rush-through on open (operator, 2026-09-16): the fresh tailer
    started the ACP preview channel at offset 0 and broadcast the
    COMPLETE previews/ file — the whole last turn ran through once more when
    the chat was opened. The transcript tail seeds at the end of the file
    (``test_tailer_seeds_offset_skips_preexisting_content``); the preview
    channel needs the same rule: snapshots written BEFORE connecting
    are the tail of a finished answer, never a
    running one."""
    import app.services.transcript_adapters as transcript_adapters

    monkeypatch.setattr(
        transcript_adapters,
        "adapter_for",
        lambda _agent: unsealed(transcript_adapters._omp_adapter()),
    )
    sessions_root = tmp_path / "omp-sessions"
    session_file = sessions_root / "--workspace--" / "sess1.jsonl"
    session_file.parent.mkdir(parents=True)
    session_file.write_text("")
    # Production layout: previews lie TWO levels below the sessions
    # root (<root>/<cwd>/previews/) — find_active_session ('*/*.jsonl')
    # must never see them as session candidates. That is exactly what the
    # subdirectory protects against (omp_chat._PREVIEWS_DIRNAME).
    pdir = sessions_root / "--workspace--" / "previews"
    pdir.mkdir()
    preview_file = pdir / "t1_sess1_a1b2c9.jsonl"
    preview_file.write_text(
        _preview_line("Nachlauf alt 1") + "\n" + _preview_line("Nachlauf alt 2") + "\n"
    )

    await manager.acquire("agent-1", session_file)
    try:
        await asyncio.sleep(0.1)
        published = [d for _c, _e, d in fake_broadcast if d.get("kind") == "preview"]
        assert published == []

        with preview_file.open("a") as f:
            f.write(_preview_line("fresh after connecting") + "\n")
        assert await _wait_until(
            lambda: any(d.get("kind") == "preview" for _c, _e, d in fake_broadcast)
        )
    finally:
        await manager.release("agent-1")

    texts = [d["text"] for _c, _e, d in fake_broadcast if d.get("kind") == "preview"]
    assert texts == ["fresh after connecting"]


async def test_tailer_dedups_repeated_uuid(manager, fake_broadcast, tmp_path):
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")
    line = _user_line("repeated line", msg_uuid="u1")

    await manager.acquire("agent-1", session_file)
    try:
        with session_file.open("a") as f:
            f.write(line + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) > 0)

        with session_file.open("a") as f:
            f.write(line + "\n")  # same uuid again — resumed session repeats a line
        await asyncio.sleep(0.15)
    finally:
        await manager.release("agent-1")

    assert len(fake_broadcast) == 1


def _assistant_usage_line(msg_uuid: str = "u1") -> str:
    return json.dumps(
        {
            "type": "assistant",
            "uuid": msg_uuid,
            "timestamp": "2026-08-13T00:00:00Z",
            "isSidechain": False,
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "id": f"msg_{msg_uuid}",
                "usage": {"input_tokens": 10, "output_tokens": 5},
                "content": [{"type": "text", "text": "usage carrier"}],
            },
        }
    )


async def test_tailer_usage_event_source_cli_when_statusline_fresh(manager, fake_broadcast, tmp_path):
    """A live usage event picks up docker/shared/statusline-mc.sh's fresh
    state file — same claude-config-root derivation read_history uses, see
    test_transcript_chat_history.py's _session_file fixture. session_file
    must sit 3 levels below claude-config/ (.../projects/<enc>/<sess>.jsonl,
    matching resolve_transcript_dir's real shape) for the derivation to land
    on the right statusline-state/ directory."""
    tdir = tmp_path / "claude-config" / "projects" / "-home-agent"
    tdir.mkdir(parents=True)
    session_file = tdir / "sess1.jsonl"
    session_file.write_text("")

    state_dir = tmp_path / "claude-config" / "statusline-state"
    state_dir.mkdir(parents=True)
    (state_dir / "sess1.json").write_text(
        json.dumps(
            {
                "context_window": {
                    "context_window_size": 1_000_000,
                    "used_percentage": 61.0,
                    "current_usage": {
                        "input_tokens": 1,
                        "output_tokens": 1,
                        "cache_read_input_tokens": 1,
                        "cache_creation_input_tokens": 1,
                    },
                }
            }
        )
    )

    await manager.acquire("agent-1", session_file)
    try:
        with session_file.open("a") as f:
            f.write(_assistant_usage_line() + "\n")
        assert await _wait_until(
            lambda: any(d["kind"] == "usage" for _, _, d in fake_broadcast)
        )
    finally:
        await manager.release("agent-1")

    usage = next(d for _, _, d in fake_broadcast if d["kind"] == "usage")
    assert usage["usedPct"] == 61.0
    assert usage["source"] == "cli"
    # CLI's own context_window_size (1M) overrides the model-map estimate
    # (claude-sonnet-4-6 -> 200_000) — ground truth wins over the guess.
    assert usage["contextWindow"] == 1_000_000


async def test_tailer_usage_event_source_estimate_without_statusline_state(manager, fake_broadcast, tmp_path):
    """No statusline-mc.sh write ever happened (fresh agent, Boss, or the
    script failed) — usage events still publish, just with the static
    contextWindow estimate and no usedPct."""
    tdir = tmp_path / "claude-config" / "projects" / "-home-agent"
    tdir.mkdir(parents=True)
    session_file = tdir / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    try:
        with session_file.open("a") as f:
            f.write(_assistant_usage_line() + "\n")
        assert await _wait_until(
            lambda: any(d["kind"] == "usage" for _, _, d in fake_broadcast)
        )
    finally:
        await manager.release("agent-1")

    usage = next(d for _, _, d in fake_broadcast if d["kind"] == "usage")
    assert usage["usedPct"] is None
    assert usage["source"] == "estimate"


async def test_tailer_survives_broadcast_exception(manager, tmp_path, monkeypatch):
    """A transient failure inside sse.broadcast (e.g. Redis hiccup) must not
    silently kill the poll task while clients stay connected."""
    import app.services.transcript_chat as transcript_chat

    published: list[tuple[str, str, dict]] = []
    call_count = 0

    async def _flaky_broadcast(channel, event_type, data):
        nonlocal call_count
        call_count += 1
        if call_count == 1:
            raise RuntimeError("boom")
        published.append((channel, event_type, data))

    monkeypatch.setattr(transcript_chat.sse, "broadcast", _flaky_broadcast)

    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    try:
        with session_file.open("a") as f:
            f.write(_user_line("first (broadcast raises)", msg_uuid="u1") + "\n")
        await asyncio.sleep(0.15)  # let the failing iteration happen and pass
        assert not manager._tasks["agent-1"].done()  # task survived the exception

        with session_file.open("a") as f:
            f.write(_user_line("second (should publish)", msg_uuid="u2") + "\n")
        assert await _wait_until(lambda: len(published) > 0)
    finally:
        await manager.release("agent-1")

    assert published[0][2]["text"] == "second (should publish)"


async def test_tailer_handles_multibyte_utf8_across_polls(manager, fake_broadcast, tmp_path):
    """Regression: offsets must be tracked in bytes against a binary read,
    not text-mode characters against a byte-based stat size — the old
    mismatch could truncate or re-read multi-byte UTF-8 content spanning a
    poll boundary."""
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    try:
        line1 = _user_line("héllo wörld 🎉", msg_uuid="u1")  # lang-de-ok: unicode round-trip data
        with session_file.open("a", encoding="utf-8") as f:
            f.write(line1 + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) >= 1)

        line2 = _user_line("犬も歩けば棒に当たる", msg_uuid="u2")
        with session_file.open("a", encoding="utf-8") as f:
            f.write(line2 + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) >= 2)
    finally:
        await manager.release("agent-1")

    texts = [d["text"] for _, _, d in fake_broadcast]
    assert texts == ["héllo wörld 🎉", "犬も歩けば棒に当たる"]  # lang-de-ok: unicode round-trip data


async def test_tailer_republishes_tool_event_on_result_merge(manager, fake_broadcast, tmp_path):
    """A tool_use published live, whose tool_result arrives on a later poll,
    must be republished under the SAME uuid/toolUseId with the result
    merged in — a raw _tool_result must never be published on its own."""
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    tool_use_line = json.dumps(
        {
            "type": "assistant",
            "uuid": "a1",
            "timestamp": "2026-08-13T00:00:00Z",
            "message": {
                "model": "claude-x",
                "content": [
                    {"type": "tool_use", "id": "tool-1", "name": "Bash", "input": {"command": "ls"}}
                ],
            },
        }
    )
    tool_result_line = json.dumps(
        {
            "type": "user",
            "uuid": "u2",
            "timestamp": "2026-08-13T00:00:01Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool-1",
                        "content": "file1\nfile2",
                        "is_error": False,
                    }
                ]
            },
        }
    )

    await manager.acquire("agent-1", session_file)
    try:
        with session_file.open("a") as f:
            f.write(tool_use_line + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) >= 1)
        assert fake_broadcast[0][2]["kind"] == "tool"
        assert fake_broadcast[0][2]["result"] is None

        with session_file.open("a") as f:
            f.write(tool_result_line + "\n")
        assert await _wait_until(lambda: len(fake_broadcast) >= 2)
    finally:
        await manager.release("agent-1")

    kinds = [d["kind"] for _, _, d in fake_broadcast]
    assert kinds == ["tool", "tool"]  # never a raw "_tool_result"

    republished = fake_broadcast[1][2]
    assert republished["uuid"] == "a1"
    assert republished["toolUseId"] == "tool-1"
    assert republished["result"] == "file1\nfile2"
    assert republished["status"] == "done"


async def test_tailer_refcount_shares_one_task(manager, fake_broadcast, tmp_path):
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)
    task_after_first = manager._tasks["agent-1"]
    await manager.acquire("agent-1", session_file)
    assert manager._tasks["agent-1"] is task_after_first  # no second task spawned

    await manager.release("agent-1")
    assert manager._tasks["agent-1"] is task_after_first  # still running — one ref left

    await manager.release("agent-1")
    assert "agent-1" not in manager._tasks  # last release cancels + drops it


# ══════════════════════════════════════════════════════════════════════════
# ChatTailerManager — pane-state probe (A6)
# ══════════════════════════════════════════════════════════════════════════


class _StubAgent:
    def __init__(self, agent_runtime: str, slug: str):
        self.agent_runtime = agent_runtime
        self.slug = slug
        self.sealed = False


async def test_tailer_no_state_probe_when_agent_absent(manager, fake_broadcast, tmp_path):
    """acquire() without an agent (as every other ChatTailerManager test in
    this file does) must never attempt a pane-state probe — no
    ``capture_pane`` call, no "state" chat_event, ever. This is what keeps
    every other test in this file docker-free."""
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-1", session_file)  # no agent arg
    try:
        await asyncio.sleep(0.2)  # several probe ticks would have fired by now
    finally:
        await manager.release("agent-1")

    assert not any(d.get("kind") == "state" for _, _, d in fake_broadcast)


async def test_tailer_publishes_state_only_on_change(manager, fake_broadcast, tmp_path, monkeypatch):
    """The probe fires every 2nd tick, but a "state" chat_event must only be
    published when the computed state differs from the previously published
    one — repeats of the same pane text (including repeats of the fallback
    after the fixture iterator is exhausted) must not spam the channel."""
    import app.services.transcript_chat as transcript_chat

    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    pane_texts = iter(["idle pane, no markers\n", "idle pane, no markers\n"])
    working_text = "✻ Thinking… (esc to interrupt)\n"

    async def _fake_capture_pane(agent):
        return next(pane_texts, working_text)

    monkeypatch.setattr(transcript_chat, "capture_pane", _fake_capture_pane)

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    await manager.acquire("agent-1", session_file, agent)
    try:
        assert await _wait_until(
            lambda: any(
                d.get("kind") == "state" and d.get("status") == "working"
                for _, _, d in fake_broadcast
            )
        )
        # Give a few more ticks a chance to (wrongly) re-publish "working".
        await asyncio.sleep(0.1)
    finally:
        await manager.release("agent-1")

    state_events = [d for _, _, d in fake_broadcast if d.get("kind") == "state"]
    # One event for the initial state (first probe tick, "unknown" — no
    # markers in the fixture text — differs from the unset previous state),
    # one for the transition to "working". Every later tick recomputes the
    # same "working" state and must be suppressed.
    assert len(state_events) == 2
    assert state_events[0]["status"] != "working"
    assert state_events[1]["status"] == "working"


async def test_tailer_boss_state_from_mtime_never_permission_prompt(manager, fake_broadcast, tmp_path):
    """Boss/host agents have no capturable pane (capture_pane returns None
    for any non-cli-bridge runtime, unmocked here — real implementation) —
    state must fall back to the transcript-mtime heuristic and must never
    report permission_prompt.

    The file's age is set by hand, never waited for: with a window shrunk to
    50 ms the first probe of a loaded machine came after it, and the state
    was rightly idle from the start (see the next test)."""
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")

    agent = _StubAgent(agent_runtime="host", slug="boss")
    await manager.acquire("agent-1", session_file, agent)
    try:
        # Freshly (re)written file is within the active window -> working.
        assert await _wait_until(
            lambda: any(
                d.get("kind") == "state" and d.get("status") == "working"
                for _, _, d in fake_broadcast
            )
        )

        # The file is last touched far outside the window.
        long_ago = time.time() - 10 * manager.STATE_ACTIVE_WINDOW_SECONDS
        os.utime(session_file, (long_ago, long_ago))
        assert await _wait_until(
            lambda: any(
                d.get("kind") == "state" and d.get("status") == "idle"
                for _, _, d in fake_broadcast
            ),
            timeout=2.0,
        )
    finally:
        await manager.release("agent-1")

    assert not any(d.get("status") == "permission_prompt" for _, _, d in fake_broadcast)


async def test_tailer_boss_state_of_a_file_older_than_the_window_is_idle_at_the_first_probe(
    manager, fake_broadcast, tmp_path
):
    """What a loaded machine did to the old form of the test above: the first
    probe came after the (shrunk) window, so the file was already old and the
    state was idle without ever having been working. That is the product
    telling the truth about the file's age, not a fault."""
    session_file = tmp_path / "sess1.jsonl"
    session_file.write_text("")
    manager.STATE_ACTIVE_WINDOW_SECONDS = 0.05  # as the old test had it
    long_ago = time.time() - 10
    os.utime(session_file, (long_ago, long_ago))

    agent = _StubAgent(agent_runtime="host", slug="boss")
    await manager.acquire("agent-1", session_file, agent)
    try:
        assert await _wait_until(
            lambda: any(d.get("kind") == "state" and d.get("status") == "idle" for _, _, d in fake_broadcast),
            timeout=2.0,
        )
    finally:
        await manager.release("agent-1")

    states = [d.get("status") for _, _, d in fake_broadcast if d.get("kind") == "state"]
    assert "working" not in states and "permission_prompt" not in states


# ══════════════════════════════════════════════════════════════════════════
# Router: /agents/{id}/chat/attachment  (chat attachments, 2026-08-19)
# ══════════════════════════════════════════════════════════════════════════


@pytest.fixture
def attachment_root(tmp_path, monkeypatch):
    """Attachment root to tmp_path — never write into the real ~/.mc.

    It is the same root that task/project references use: the
    chat stores its attachments as AGENT references (reference_files.
    agent_id, migration 0172), not in a second store next to it."""
    from app.config import settings
    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    return tmp_path / ".mc" / "references"


async def test_attachment_upload_returns_the_absolute_path(
    auth_client: AsyncClient, make_agent, attachment_root
):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    res = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("foto.png", b"\x89PNG-bytes", "image/png")},
    )

    assert res.status_code == 201, res.text
    body = res.json()
    assert body["name"] == "foto.png"
    assert body["isImage"] is True
    assert body["bytes"] == len(b"\x89PNG-bytes")
    # The returned path is absolute and points at a real file —
    # exactly this string the composer attaches to the message, and exactly it
    # is what the CLI opens (host and container path are identical, 1:1 mount).
    assert body["path"].startswith(str(attachment_root))
    assert os.path.isfile(body["path"])
    assert open(body["path"], "rb").read() == b"\x89PNG-bytes"


async def test_attachment_belongs_to_the_agent(
    auth_client: AsyncClient, make_agent, attachment_root
):
    """The owner is the agent — the ownership kind that already exists for exactly this
    case. That way deleting the agent removes the file with it,
    instead of leaving it orphaned."""
    from app.models.reference_file import ReferenceFile

    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    res = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("foto.png", b"bytes", "image/png")},
    )
    assert res.status_code == 201, res.text
    body = res.json()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        rows = (await s.exec(
            select(ReferenceFile).where(ReferenceFile.agent_id == agent.id)
        )).all()
    assert len(rows) == 1
    assert rows[0].original_name == "foto.png"
    assert rows[0].uploaded_by == "chat"
    # Root + subpath come from the store so the frontend does not have to
    # compute them back from the absolute path.
    assert body["root"] == "references"
    assert body["subpath"] == rows[0].rel_path
    assert body["path"] == os.path.join(str(attachment_root), rows[0].rel_path)


async def test_deleting_the_agent_removes_his_attachments(
    auth_client: AsyncClient, make_agent, attachment_root
):
    """The real reason for agent ownership: attachments do not
    do not stay orphaned. `delete_agent` calls `delete_references_for(
    agent_id=…)` — row AND file disappear with their agent.

    Before, chat attachments lived in a store of their own without a DB row; nobody
    touched them again."""
    from unittest.mock import patch

    from app.utils import utcnow

    agent = await make_agent(
        name="Rex", agent_runtime="cli-bridge", harness="claude",
        archived_at=utcnow(),  # the delete gate requires archived
    )
    up = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("foto.png", b"bytes", "image/png")},
    )
    assert up.status_code == 201, up.text
    path = up.json()["path"]
    assert os.path.isfile(path)

    with patch("app.services.docker_agent_sync.remove_docker_agent_container",
               return_value={"ok": "true"}):
        res = await auth_client.delete(f"/api/v1/agents/{agent.id}")
    assert res.status_code == 204, res.text

    assert not os.path.exists(path), "attachment outlives its agent"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        from app.models.reference_file import ReferenceFile
        rows = (await s.exec(
            select(ReferenceFile).where(ReferenceFile.agent_id == agent.id)
        )).all()
    assert rows == []


async def test_attachment_accepts_any_file_type(
    auth_client: AsyncClient, make_agent, attachment_root
):
    """Operator decision 2026-08-19: no type list. Whether the agent can
    read the file is not our promise. The strict allowlist of
    reference_ingest stays unchanged for reference upload and Slack —
    only this caller switches it off."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    for name, mime in (("a.heic", "image/heic"), ("b.mov", "video/quicktime"),
                       ("c.html", "text/html"), ("d.xyz", "application/x-unknown")):
        res = await auth_client.post(
            f"/api/v1/agents/{agent.id}/chat/attachment",
            files={"file": (name, b"payload", mime)},
        )
        assert res.status_code == 201, f"{name}: {res.text}"


async def test_attachment_has_no_files_per_agent_cap(
    auth_client: AsyncClient, make_agent, attachment_root
):
    """The cap of 20 in reference_ingest does not suit a running chat
    — after 20 screenshots it would be over."""
    from app.services.reference_ingest import MAX_FILES_PER_ENTITY

    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    for i in range(MAX_FILES_PER_ENTITY + 2):
        res = await auth_client.post(
            f"/api/v1/agents/{agent.id}/chat/attachment",
            files={"file": (f"n{i}.png", f"inhalt-{i}".encode(), "image/png")},
        )
        assert res.status_code == 201, f"#{i}: {res.text}"


async def test_attachment_works_for_every_harness(
    auth_client: AsyncClient, make_agent, attachment_root
):
    """Operator decision 2026-08-19: all agents, not only Claude."""
    for harness in ("claude", "openclaude", "omp", "kimi"):
        agent = await make_agent(
            name=f"A-{harness}", agent_runtime="cli-bridge", harness=harness
        )
        res = await auth_client.post(
            f"/api/v1/agents/{agent.id}/chat/attachment",
            files={"file": ("x.png", b"x", "image/png")},
        )
        assert res.status_code == 201, f"{harness}: {res.text}"


async def test_attachment_413_when_too_large(
    auth_client: AsyncClient, make_agent, attachment_root
):
    from app.services.reference_ingest import MAX_BYTES
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    res = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("gross.bin", b"x" * (MAX_BYTES + 1), "application/octet-stream")},
    )

    assert res.status_code == 413
    # The message must name the limit — silent swallowing was the
    # explicit acceptance point.
    assert "25" in res.json()["detail"]


async def test_attachment_409_for_agents_that_cannot_receive_input(
    auth_client: AsyncClient, make_agent, attachment_root
):
    """Hermes is a host agent outside the boss allowlist — it accepts
    no chat text at all. Then an attachment is pointless too, and the
    UI learns the reason instead of a file nobody ever reads."""
    agent = await make_agent(name="Hermes", agent_runtime="host", harness="hermes")

    res = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("x.png", b"x", "image/png")},
    )

    assert res.status_code == 409
    assert res.json()["reason"] == "input_not_supported"


async def test_attachment_422_on_traversal_name(
    auth_client: AsyncClient, make_agent, attachment_root
):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    res = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("../../etc/passwd", b"x", "text/plain")},
    )

    assert res.status_code == 422


async def test_attachment_422_on_empty_file(
    auth_client: AsyncClient, make_agent, attachment_root
):
    """An empty file is not a file — the agent would get a path to 0
    bytes and no hint why nothing is in it."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    res = await auth_client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("leer.png", b"", "image/png")},
    )

    assert res.status_code == 422


async def test_attachment_requires_auth(client: AsyncClient, make_agent, attachment_root):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    res = await client.post(
        f"/api/v1/agents/{agent.id}/chat/attachment",
        files={"file": ("x.png", b"x", "image/png")},
    )
    assert res.status_code == 401


async def test_attachment_404_for_unknown_agent(auth_client: AsyncClient, attachment_root):
    res = await auth_client.post(
        f"/api/v1/agents/{uuid.uuid4()}/chat/attachment",
        files={"file": ("x.png", b"x", "image/png")},
    )
    assert res.status_code == 404


# ══════════════════════════════════════════════════════════════════════════
# Router: /agents/{id}/chat/subagent/{run_id}
#
# The endpoint is the FIRST to reach into the subfolders of a session at all.
# ``find_active_session`` deliberately never descends there — so there is no
# predecessor safeguard that would catch a mistake. That is why below the
# tests for the normal case there is a whole series for the abuse case.
#
# Pleasant consequence of the narrow contract (no ``capabilities`` block): the
# whole mock block of the history test is dropped, which would otherwise touch
# real containers via ``docker exec``.
# ══════════════════════════════════════════════════════════════════════════


def _subagent_fixture(tmp_path, run_id="apruefer", meta=None, body=None):
    """Creates a session with exactly one subagent run."""
    tdir = tmp_path / "transcripts"
    tdir.mkdir(exist_ok=True)
    (tdir / "sess1.jsonl").write_text(_user_line("hauptstrom") + "\n")
    subdir = tdir / "sess1" / "subagents"
    subdir.mkdir(parents=True, exist_ok=True)
    (subdir / f"agent-{run_id}.jsonl").write_text(
        (body if body is not None else _user_line("I am the subagent", "s1")) + "\n"
    )
    if meta is not False:
        (subdir / f"agent-{run_id}.meta.json").write_text(
            json.dumps(meta or {
                "agentType": "reviewer",
                "name": "pruefer",
                "description": "Checks the branch",
                "model": "claude-opus-5",
                "color": "green",
                "teamName": "session-abc123",
            })
        )
    return tdir, subdir


async def test_subagent_401_without_auth(client: AsyncClient, make_agent, tmp_path, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    resp = await client.get(f"/api/v1/agents/{agent.id}/chat/subagent/apruefer")
    assert resp.status_code == 401


async def test_subagent_200_returns_that_runs_events(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, _ = _subagent_fixture(tmp_path)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/apruefer")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert [e["kind"] for e in body["events"]] == ["message"]
    assert body["events"][0]["text"] == "I am the subagent"
    # The profile comes along — the card needs it without a second fetch.
    assert body["subagent"]["runId"] == "apruefer"
    assert body["subagent"]["name"] == "pruefer"
    assert body["subagent"]["model"] == "claude-opus-5"


async def test_subagent_response_carries_no_capabilities(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """``capabilities`` describes a controllable live agent. A
    subagent run is a closed log — anyone who saw an
    effort slider there would see a lie. (And the block would pull real
    docker-exec calls into this test.)"""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, _ = _subagent_fixture(tmp_path)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    body = (await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/apruefer")).json()

    assert "capabilities" not in body
    assert "aliveness" not in body["session"]
    assert "subagentRuns" not in body


async def test_subagent_404_for_unknown_run(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, _ = _subagent_fixture(tmp_path)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/agibtsnicht")

    assert resp.status_code == 404
    assert resp.json() == {"reason": "no_transcript"}


@pytest.mark.parametrize(
    "evil",
    ["..%2F..%2Fetc%2Fpasswd", "..", "%2e%2e%2fsess1", "a%00b", "a/b"],
)
async def test_subagent_404_on_a_traversal_run_id(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch, evil):
    """The path NEVER comes from the input — it is looked up in the scanned
    run list. In addition the shape already fails beforehand.
    Both together, because for a host agent this tree also contains the
    operator's personal sessions."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, _ = _subagent_fixture(tmp_path)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/{evil}")

    assert resp.status_code == 404, resp.text
    assert "passwd" not in resp.text


async def test_subagent_404_when_a_symlink_escapes_the_folder(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """A symlink IN the folder points outside. The shape check and
    the lookup both do not see it — only the containment after ``resolve()``
    catches it."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, subdir = _subagent_fixture(tmp_path)
    geheim = tmp_path / "geheim.jsonl"
    geheim.write_text(_user_line("privat", "p1") + "\n")
    (subdir / "agent-apruefer.jsonl").unlink()
    (subdir / "agent-apruefer.jsonl").symlink_to(geheim)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/apruefer")

    assert resp.status_code == 404, resp.text
    assert "privat" not in resp.text


async def test_subagent_404_when_the_child_file_fails_the_privacy_gate(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """DER wichtigste Test hier.

    Boss shares its transcript directory with the PERSONAL sessions of the
    operator; which one belongs is decided by ``transcript_allowed`` on the
    working directory. The parent and child verdicts can diverge because
    a subagent can change directory. The parent check alone
    is therefore NOT enough.
    """
    agent = await make_agent(name="Boss", agent_runtime="cli-bridge", harness="claude")
    tdir, _ = _subagent_fixture(tmp_path)
    import app.services.transcript_chat as tc
    import app.services.transcript_adapters as ta
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    base = ta.adapter_for(agent)

    # Parent allowed, child forbidden — exactly the divergence.
    def _gate(a, path):
        return "subagents" not in str(path)

    spy = dataclasses.replace(base, transcript_allowed=_gate)
    # Patch at the USAGE SITE: the router imported ``adapter_for`` directly,
    # imported directly, a change to the module no longer reaches it.
    import app.routers.agent_chat as router_mod
    monkeypatch.setattr(router_mod, "adapter_for", lambda a: spy)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/apruefer")

    assert resp.status_code == 404, resp.text
    assert "subagent" not in resp.text.lower() or resp.json() == {"reason": "no_transcript"}


async def test_subagent_usage_never_reads_a_foreign_statusline(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """``stamp_usage`` derives the config root via ``parent.parent.parent``
    from the path. A subagent file lies two levels deeper — the
    pointer would land in a FOREIGN directory. That is why it is disabled
    for this call."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    # A turn WITH usage numbers — otherwise there is no usage event, and
    # the spy would stay empty even without the shutdown (the first version of this
    # test was exactly like that and checks nothing; sabotage probe 2026-08-22).
    assistant = json.dumps({
        "type": "assistant",
        "uuid": "a1",
        "timestamp": "2026-08-13T00:00:01Z",
        "message": {
            "id": "msg_1",
            "model": "claude-opus-5",
            "content": [{"type": "text", "text": "fertig"}],
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
    })
    tdir, _ = _subagent_fixture(tmp_path, body=assistant)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    gesehen: list = []
    echt = tc._stamp_usage_source

    def _spy(ev, root, session_id):
        gesehen.append((root, session_id))
        return echt(ev, root, session_id)

    monkeypatch.setattr(tc, "_stamp_usage_source", _spy)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/apruefer")

    assert resp.status_code == 200, resp.text
    body = resp.json()
    # Counter-check that the precondition holds: there IS a usage event,
    # stamp_usage haette also etwas zu tun gehabt.
    assert any(e["kind"] == "usage" for e in body["events"]), body["events"]
    assert gesehen == [], f"stamp_usage lief doch: {gesehen}"


async def test_subagent_without_a_profile_still_works(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """The profile is missing in half of the cases. The history is there anyway
    and is shown — just without a name."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, _ = _subagent_fixture(tmp_path, meta=False)
    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    body = (await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/apruefer")).json()

    assert body["subagent"]["name"] is None
    assert len(body["events"]) == 1


async def test_a_malformed_run_id_never_reaches_the_directory_scan(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """The shape check is the OUTER of the two barriers and in effect
    overlaps with the lookup. Without this test it would
    still be unchecked — and silently removable at the next refactoring.

    What is pinned is therefore the ORDER: a malformed value is
    rejected BEFORE any folder is read at all."""
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, _ = _subagent_fixture(tmp_path)
    import app.services.transcript_chat as tc
    import app.routers.agent_chat as router_mod
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    scans: list = []
    base = router_mod.adapter_for(agent)

    def _spy_runs(session_path):
        scans.append(session_path)
        return base.subagent_runs(session_path)

    monkeypatch.setattr(
        router_mod, "adapter_for",
        lambda a: dataclasses.replace(base, subagent_runs=_spy_runs),
    )

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/hat%20leerzeichen")

    assert resp.status_code == 404
    assert scans == [], "the folder was read despite a malformed runId"


async def test_subagent_404_when_the_whole_folder_is_a_symlink(auth_client: AsyncClient, make_agent, tmp_path, monkeypatch):
    """The folder symlink — the gap the review found.

    The containment formed its boundary with ``(… / "subagents").resolve()``,
    so it resolved the FOLDER itself too. If ``subagents`` points elsewhere via symlink,
    the boundary moves along and the comparison is then trivially
    true. The other three barriers do not see it either: the
    shape check only looks at characters, the lookup uses
    ``glob()`` (follows the symlink, finds the foreign run and confirms
    it), and ``transcript_allowed`` blindly returns True for cli-bridge.

    The formerly only symlink test attached a symlink to a FILE
    — exactly the case the containment catches. The folder case was
    unchecked.
    """
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    (tdir / "sess1.jsonl").write_text(_user_line("hauptstrom") + "\n")

    # A foreign tree — in operation the config directory of ANOTHER
    # agent or the operator's personal ~/.claude tree.
    fremd = tmp_path / "fremd" / "subagents"
    fremd.mkdir(parents=True)
    (fremd / "agent-ageheim.jsonl").write_text(_user_line("MEIN PRIVATER INHALT", "g1") + "\n")
    (fremd / "agent-ageheim.meta.json").write_text('{"agentType":"privat","name":"privat"}')

    # Der Agent legt den Symlink in seiner EIGENEN Sitzung an — er hat sein
    # Config-Verzeichnis rw gemountet.
    (tdir / "sess1").mkdir()
    (tdir / "sess1" / "subagents").symlink_to(fremd, target_is_directory=True)

    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/ageheim")

    assert resp.status_code == 404, resp.text
    assert "PRIVATER" not in resp.text


async def test_a_symlinked_folder_contributes_no_runs_at_all(tmp_path):
    """Second half of the same fix: the foreign run must not even show up in
    the list. Otherwise the UI would show a card for a
    log that the endpoint then rightly refuses — a card that
    leads nowhere."""
    import app.services.transcript_chat as tc

    session = tmp_path / "sess.jsonl"
    session.write_text("{}\n", encoding="utf-8")
    fremd = tmp_path / "fremd" / "subagents"
    fremd.mkdir(parents=True)
    (fremd / "agent-ageheim.jsonl").write_text("{}\n", encoding="utf-8")
    (tmp_path / "sess").mkdir()
    (tmp_path / "sess" / "subagents").symlink_to(fremd, target_is_directory=True)

    assert tc.subagent_runs(session) == []


async def test_the_endpoint_refuses_a_symlinked_folder_even_if_the_run_list_offers_it(
    auth_client: AsyncClient, make_agent, tmp_path, monkeypatch
):
    """The barrier of the ENDPOINT, checked independently of the run list.

    Sabotage probe 2026-08-22: if you take the symlink rejection out of the
    endpoint, all tests stay green — because ``subagent_runs`` no longer
    returns the foreign run at all and the lookup fails.
    So the second layer was there but unchecked, and at the
    next refactoring removable without a trace.

    Here the run list returns the foreign run ON PURPOSE — and the
    endpoint must still refuse it.
    """
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")

    tdir = tmp_path / "transcripts"
    tdir.mkdir()
    (tdir / "sess1.jsonl").write_text(_user_line("hauptstrom") + "\n")
    fremd = tmp_path / "fremd" / "subagents"
    fremd.mkdir(parents=True)
    (fremd / "agent-ageheim.jsonl").write_text(_user_line("MEIN PRIVATER INHALT", "g1") + "\n")
    (tdir / "sess1").mkdir()
    (tdir / "sess1" / "subagents").symlink_to(fremd, target_is_directory=True)

    import app.services.transcript_chat as tc
    import app.routers.agent_chat as router_mod
    import app.services.transcript_adapters as ta
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    base = ta.adapter_for(agent)
    fake_run = {
        "runId": "ageheim", "name": "privat", "agentType": "privat",
        "description": None, "model": None, "color": None,
        "teamName": None, "startedAt": None,
    }
    spy = dataclasses.replace(base, subagent_runs=lambda _p: [fake_run])
    monkeypatch.setattr(router_mod, "adapter_for", lambda a: spy)

    resp = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/ageheim")

    assert resp.status_code == 404, resp.text
    assert "PRIVATER" not in resp.text


async def test_the_endpoint_serves_only_real_files_from_that_folder(
    auth_client: AsyncClient, make_agent, tmp_path, monkeypatch
):
    """A symlink INSIDE the folder is not served either.

    The containment alone would let it through — it points inside, after all. It is
    still not what the run list describes, and a link we
    follow is a link someone can bend. Without this test
    the ``is_symlink`` check on the target file would be unchecked (sabotage
    D stayed green).
    """
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    tdir, subdir = _subagent_fixture(tmp_path, run_id="aecht")
    (subdir / "agent-averweis.jsonl").symlink_to(subdir / "agent-aecht.jsonl")
    (subdir / "agent-averweis.meta.json").write_text('{"agentType":"x"}')

    import app.services.transcript_chat as tc
    monkeypatch.setattr(tc, "resolve_transcript_dir", lambda a: tdir)

    # The real run works.
    assert (await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/aecht")).status_code == 200
    # The link to it does not.
    assert (await auth_client.get(f"/api/v1/agents/{agent.id}/chat/subagent/averweis")).status_code == 404


async def test_first_state_arrives_immediately_not_after_the_probe_interval(
    manager, fake_broadcast, tmp_path
):
    """Whoever opens the chat sees the state at once — not only after the
    probe interval.

    The probe interval was counted in POLL TICKS, not in seconds: the first
    state message therefore came only after ``N × POLL_INTERVAL``, and every
    change to the poll interval shifted it along (noticed on 2026-09-01 when lowering
    the interval to 0.3 s). The probe is a 50 ms round trip; the first
    may run at once, after that the time interval is enough.
    """
    session_file = tmp_path / "sess-first.jsonl"
    session_file.write_text("")
    agent = _StubAgent(agent_runtime="host", slug="boss")
    # Both intervals at operating values: the fixture shrinks them for other
    # tests, here they must be real — otherwise the first message would arrive in time even
    # without the immediate probe, and the test checks nothing.
    manager.POLL_INTERVAL = 0.1
    manager.STATE_PROBE_INTERVAL_SECONDS = 2.0

    await manager.acquire("agent-first", session_file, agent)
    try:
        assert await _wait_until(
            lambda: any(d.get("kind") == "state" for _, _, d in fake_broadcast),
            timeout=0.25,
        ), "no state message yet after a quarter of a second"
    finally:
        await manager.release("agent-first")


# ── Live preview from the terminal stream (P1b) ────────────────────────────


async def test_tailer_publishes_a_preview_while_the_answer_is_still_being_written(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """The core of the live layer: show text before the transcript has it.

    Measured on the running stack the CLI writes its assistant block in
    one stroke — until then nothing is in the file, while in the terminal
    the text runs. The tailer therefore additionally reads the pane stream and
    sends a ``preview`` event from it.
    """
    import app.services.transcript_chat as transcript_chat_mod
    from app.services import pane_stream

    session_file = tmp_path / "sess-prev.jsonl"
    session_file.write_text("")
    stream_file = tmp_path / "pane.log"
    stream_file.write_bytes(b"")

    monkeypatch.setattr(pane_stream, "start", _async_return(stream_file))
    monkeypatch.setattr(pane_stream, "stop", _async_return(None))
    monkeypatch.setattr(transcript_chat_mod, "capture_pane", _async_return("❯ "))

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    await manager.acquire("agent-prev", session_file, agent)
    try:
        stream_file.write_bytes("● The Uetliberg is 869 metres high.\r\n".encode())
        assert await _wait_until(
            lambda: any(
                d.get("kind") == "preview" and "869 metres" in d.get("text", "")
                for _, _, d in fake_broadcast
            ),
            timeout=3.0,
        ), "no preview from the terminal stream"
    finally:
        await manager.release("agent-prev")


async def test_preview_events_carry_no_uuid_and_never_enter_the_history(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """A preview is not the truth.

    It never carries a dedup id — otherwise it would compete in the reducer with
    the real transcript event, and the history would end up with two
    versions of the same answer."""
    import app.services.transcript_chat as transcript_chat_mod
    from app.services import pane_stream

    session_file = tmp_path / "sess-prev2.jsonl"
    session_file.write_text("")
    stream_file = tmp_path / "pane2.log"
    stream_file.write_bytes(b"")
    monkeypatch.setattr(pane_stream, "start", _async_return(stream_file))
    monkeypatch.setattr(pane_stream, "stop", _async_return(None))
    monkeypatch.setattr(transcript_chat_mod, "capture_pane", _async_return("❯ "))

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    await manager.acquire("agent-prev2", session_file, agent)
    try:
        stream_file.write_bytes("● Answer in the making, long enough to send.\r\n".encode())
        await _wait_until(
            lambda: any(d.get("kind") == "preview" for _, _, d in fake_broadcast), timeout=3.0
        )
    finally:
        await manager.release("agent-prev2")

    previews = [d for _, _, d in fake_broadcast if d.get("kind") == "preview"]
    assert previews, "no preview produced"
    for event in previews:
        assert event.get("uuid") is None
        assert event.get("source") == "pane"


async def test_releasing_the_last_client_switches_the_stream_off(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """The stream runs only as long as someone is watching — otherwise a file grows
    in the container that nobody reads."""
    import app.services.transcript_chat as transcript_chat_mod
    from app.services import pane_stream

    session_file = tmp_path / "sess-prev3.jsonl"
    session_file.write_text("")
    stopped: list[str] = []

    async def _stop(agent):
        stopped.append(getattr(agent, "slug", "?"))

    monkeypatch.setattr(pane_stream, "start", _async_return(tmp_path / "pane3.log"))
    monkeypatch.setattr(pane_stream, "stop", _stop)
    monkeypatch.setattr(transcript_chat_mod, "capture_pane", _async_return("❯ "))

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    await manager.acquire("agent-prev3", session_file, agent)
    await manager.release("agent-prev3")

    assert stopped == ["rex"], "the stream was not switched off"


async def test_preview_is_only_sent_once_two_readings_agree(tmp_path, fake_broadcast, manager):
    """Flicker damping: a single look is not enough.

    The poll freezes the terminal stream at an arbitrary byte boundary.
    If it hits in the middle of a redraw, a half-overwritten line is briefly there
    — seen live in the feasibility probe (a piece of text doubled).
    So it is only sent when two passes yield the SAME text;
    that costs one tick (0.3 s) and spares the reader the flicker.
    """
    from app.services.pane_preview import PanePreview

    stream = tmp_path / "flicker.log"
    stream.write_bytes("● An answer that is long enough.\r\n".encode())
    state = {"path": stream, "offset": 0, "screen": PanePreview(), "last_sent": "", "pending": None, "sealed": False}

    await manager._pump_preview("chan", state)
    assert not [d for _, _, d in fake_broadcast if d.get("kind") == "preview"], (
        "already the first look was sent — the damping is missing"
    )

    await manager._pump_preview("chan", state)
    previews = [d for _, _, d in fake_broadcast if d.get("kind") == "preview"]
    assert len(previews) == 1
    assert "An answer" in previews[0]["text"]

    # Unchanged text is not sent again.
    await manager._pump_preview("chan", state)
    assert len([d for _, _, d in fake_broadcast if d.get("kind") == "preview"]) == 1


async def test_preview_screen_takes_the_real_pane_size(manager, tmp_path, monkeypatch):
    """Live-Gate 01.09.2026: Pane 168x45, emulator 80x24 -> lines cut at 80."""
    from app.services import pane_stream

    monkeypatch.setattr(pane_stream, "start", _async_return(tmp_path / "p.log"))
    monkeypatch.setattr(pane_stream, "pane_size", _async_return((168, 45)))
    state = await manager._start_preview(_StubAgent(agent_runtime="cli-bridge", slug="rex"))
    assert (state["screen"].cols, state["screen"].rows) == (168, 45)


async def test_preview_keeps_its_size_when_the_stream_file_is_truncated(
    tmp_path, fake_broadcast, manager
):
    from app.services.pane_preview import PanePreview

    stream = tmp_path / "trunc.log"
    stream.write_bytes(b"x" * 100)
    state = {"path": stream, "offset": 0, "screen": PanePreview(cols=168, rows=45), "last_sent": "", "pending": None, "sealed": False}
    await manager._pump_preview("chan", state)
    stream.write_bytes(b"neu")          # emptied and shorter -> from the start
    await manager._pump_preview("chan", state)
    assert (state["screen"].cols, state["screen"].rows) == (168, 45)


async def test_preview_shows_only_what_follows_the_last_transcript_line(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """Live gate 2026-09-01: the preview carried the WHOLE screen — old
    turns, the own question, and after the finished answer the same answer
    again. The preview should only show what the transcript does not have yet:
    everything AFTER the last transcript line."""
    import json

    import app.services.transcript_chat as transcript_chat_mod
    from app.services import pane_stream

    session_file = tmp_path / "sess-anchor.jsonl"
    session_file.write_text("")
    stream_file = tmp_path / "anchor.log"
    stream_file.write_bytes(b"")
    monkeypatch.setattr(pane_stream, "start", _async_return(stream_file))
    monkeypatch.setattr(pane_stream, "stop", _async_return(None))
    monkeypatch.setattr(transcript_chat_mod, "capture_pane", _async_return("❯ "))

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    await manager.acquire("agent-anchor", session_file, agent)
    try:
        question = "Please write 4-5 sentences on what a fjord is."
        with open(session_file, "a") as fh:
            fh.write(json.dumps({
                "type": "user", "uuid": "u-1", "timestamp": "2026-09-01T21:00:21Z",
                "message": {"role": "user", "content": question},
            }) + "\n")
        assert await _wait_until(
            lambda: any(d.get("kind") == "message" for _, _, d in fake_broadcast), timeout=3.0
        )
        stream_file.write_bytes(
            f"● Old answer from earlier, long enough for the dedup limit.\r\n> {question}\r\n● A fjord is an arm of the sea.\r\n".encode()
        )
        assert await _wait_until(
            lambda: any(
                d.get("kind") == "preview" and "arm of the sea" in d.get("text", "")
                for _, _, d in fake_broadcast
            ),
            timeout=3.0,
        ), "no preview"
    finally:
        await manager.release("agent-anchor")

    preview = [d for _, _, d in fake_broadcast if d.get("kind") == "preview"][-1]
    assert "Old answer" not in preview["text"], "old turn in the preview"
    assert "fjord is" not in preview["text"] or "Please write" not in preview["text"], (
        "the own question is in the preview"
    )
    assert preview["text"] == "● A fjord is an arm of the sea."


async def test_preview_sends_the_stable_prefix_while_the_text_keeps_growing(
    tmp_path, fake_broadcast, manager
):
    """Live 2026-09-02: a model at 50 t/s changes the screen on EVERY
    poll — two equal readings did not happen even once in 20 s of answer, the
    preview stayed silent. So what is sent is what two readings have IN COMMON
    (up to the last whole word boundary): flicker-free, but never silent."""
    from app.services.pane_preview import PanePreview

    stream = tmp_path / "grow.log"
    stream.write_bytes("First line of the answer, long enough.\r\nSecond".encode())
    state = {"path": stream, "offset": 0, "screen": PanePreview(), "last_sent": "", "pending": None, "sealed": False}
    await manager._pump_preview("chan", state)
    with open(stream, "ab") as fh:
        fh.write(" line keeps growing.\r\nThird".encode())
    await manager._pump_preview("chan", state)
    previews = [d for _, _, d in fake_broadcast if d.get("kind") == "preview"]
    assert [p["text"] for p in previews] == ["First line of the answer, long enough.\nSecond"], (
        "'Second' is in both readings as a whole word — it belongs; "
        "'Third' is still in the making and stays out"
    )


# ── Vorschau-Kanal (ACP, Folge-PR zu #471) ──────────────────────────────────


async def test_tailer_broadcasts_acp_preview_file_lines_as_volatile_events(
    manager, fake_broadcast, tmp_path
):
    """The omp-bridge ACP driver writes the volatile preview snapshots
    into the sibling file ``previews/<...>.jsonl`` — NOT into the transcript
    JSONL. The tailer must follow exactly this file and broadcast every line as a
    uuid-less ``preview`` event (source "acp"), WITHOUT the
    pane stream running for it."""
    import dataclasses

    import app.services.transcript_adapters as ta

    session_file = tmp_path / "2026-09-09T06-00-00-000Z_sess.jsonl"
    session_file.parent.joinpath("--workspace--").mkdir(exist_ok=True)
    session_file = session_file.parent / "--workspace--" / session_file.name
    session_file.write_text("")
    pfile = session_file.parent / "previews" / "t1_sess.jsonl"
    pfile.parent.mkdir()
    pfile.write_text("")

    assert ta.adapter_for(
        _OmpStubAgent(agent_runtime="cli-bridge", slug="omp-agent")
    ).preview_channel(session_file) == pfile

    await manager.acquire(
        "agent-acp-prev", session_file,
        _OmpStubAgent(agent_runtime="cli-bridge", slug="omp-agent"),
    )
    # The channel seeds at the end of the file (tail protection, see
    # test_tailer_preview_channel_skips_preexisting_snapshots): only append
    # after the first tick, otherwise the line is already in at seeding
    # and is rightly never sent.
    await asyncio.sleep(0.1)
    try:
        with pfile.open("a") as fh:
            fh.write(
                '{"type":"custom_message","customType":"acp-preview",'
                '"content":"I am looking at the file","display":true,'
                '"attribution":"agent","id":"acp0001","parentId":null,'
                '"timestamp":"2026-09-09T06:00:01.000Z"}\n'
            )
        assert await _wait_until(
            lambda: any(
                d.get("kind") == "preview" and d.get("source") == "acp"
                and "the file" in d.get("text", "")
                for _, _, d in fake_broadcast
            ),
            timeout=3.0,
        ), "the ACP preview file was not followed"
    finally:
        await manager.release("agent-acp-prev")

    for ev in [d for _, _, d in fake_broadcast if d.get("kind") == "preview"]:
        assert ev.get("uuid") is None
        assert ev.get("source") == "acp"


async def test_tailer_without_a_preview_file_broadcasts_nothing_extra(
    manager, fake_broadcast, tmp_path
):
    """Without a ``previews/`` folder (native session, old state) the
    channel runs empty — no error, no events."""
    session_file = tmp_path / "sess-noprev.jsonl"
    session_file.write_text("")

    await manager.acquire("agent-noprev", session_file)
    try:
        await asyncio.sleep(0.1)
    finally:
        await manager.release("agent-noprev")
    assert not any(
        d.get("source") == "acp" for _, _, d in fake_broadcast if d.get("kind") == "preview"
    )


async def test_tailer_skips_preview_resolution_hop_for_adapter_without_a_channel(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """Review #473 N3: the claude-code adapter (and every one without its own
    preview channel) has ``preview_channel = None`` — the tick must
    NEVER waste an ``asyncio.to_thread`` hop on a glob for it. Before,
    the default was a dummy lambda (always "not None") that triggered the hop
    senselessly on every tick."""
    import asyncio as asyncio_mod

    session_file = tmp_path / "sess-noprev2.jsonl"
    session_file.write_text("")

    calls: list = []
    real_to_thread = asyncio_mod.to_thread

    async def spying_to_thread(fn, *args, **kwargs):
        calls.append(fn)
        return await real_to_thread(fn, *args, **kwargs)

    monkeypatch.setattr(asyncio_mod, "to_thread", spying_to_thread)

    await manager.acquire("agent-noprev2", session_file)
    try:
        await asyncio.sleep(0.1)
    finally:
        await manager.release("agent-noprev2")

    from app.services.transcript_adapters import adapter_for

    assert adapter_for(None).preview_channel is None
    assert not any(getattr(fn, "__name__", "") == "preview_channel" for fn in calls), (
        "adapter without a preview channel must never reach the to_thread hop"
    )


# ── Fresh session without a file (omp ``/new``) ───────────────────────────────


class _OmpStubAgent(_StubAgent):
    harness = "omp"


def _omp_pane(with_marker: bool) -> str:
    body = " ✔ New session started\n" if with_marker else ""
    return (
        " Tip: Press alt+p (or /switch) to switch provider\n"
        f"{body}"
        "╭── π  > ⬢ MC model · ◒ high > 📁 /workspace > ◫ 3.7%/500K ⟲ ▶──╮\n"
        "╰─                                                        ─╯\n"
    )


async def test_tailer_fresh_session_marker_clears_the_chat(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """If ``New session started`` appears NEW in the terminal, the old file counts
    as ended: ``session_changed`` goes out, the history reports
    empty, and lines that still fall into the old file no longer reach the
    chat."""
    import app.services.transcript_chat as transcript_chat
    from app.services import fresh_session

    fresh_session.reset_for_tests()
    session_file = tmp_path / "2026-09-01T12-39-02-054Z_old.jsonl"
    session_file.write_text("")

    panes = iter([_omp_pane(False), _omp_pane(False), _omp_pane(True)])

    async def _fake_capture_pane(agent):
        return next(panes, _omp_pane(True))

    monkeypatch.setattr(transcript_chat, "capture_pane", _fake_capture_pane)

    agent = _OmpStubAgent(agent_runtime="cli-bridge", slug="omp-agent")
    await manager.acquire("agent-omp", session_file, agent)
    try:
        assert await _wait_until(
            lambda: any(d.get("kind") == "session_changed" for _, _, d in fake_broadcast)
        )
        assert fresh_session.is_stale("agent-omp", session_file) is True

        with session_file.open("a") as fh:
            fh.write(
                '{"type":"message","id":"m9","timestamp":"2026-09-01T12:40:00Z",'
                '"message":{"role":"user","content":[{"type":"text","text":"alt"}]}}\n'
            )
        await asyncio.sleep(0.15)
    finally:
        await manager.release("agent-omp")
        fresh_session.reset_for_tests()

    assert not any(d.get("kind") == "message" for _, _, d in fake_broadcast)
    changed = [d for _, _, d in fake_broadcast if d.get("kind") == "session_changed"]
    assert len(changed) == 1


async def test_tailer_preexisting_marker_does_not_fire(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """The marker stays in the terminal for a long time after an earlier ``/new``.
    Only an INCREASE counts — otherwise the chat would empty on every open."""
    import app.services.transcript_chat as transcript_chat
    from app.services import fresh_session

    fresh_session.reset_for_tests()
    session_file = tmp_path / "old.jsonl"
    session_file.write_text("")

    async def _fake_capture_pane(agent):
        return _omp_pane(True)

    monkeypatch.setattr(transcript_chat, "capture_pane", _fake_capture_pane)

    agent = _OmpStubAgent(agent_runtime="cli-bridge", slug="omp-agent")
    await manager.acquire("agent-omp", session_file, agent)
    try:
        await asyncio.sleep(0.2)
    finally:
        await manager.release("agent-omp")
        fresh_session.reset_for_tests()

    assert not any(d.get("kind") == "session_changed" for _, _, d in fake_broadcast)
    assert fresh_session.is_stale("agent-omp", session_file) is False


async def test_history_is_empty_while_the_fresh_session_has_no_file_yet(
    auth_client: AsyncClient, make_agent, tmp_path, monkeypatch
):
    """After ``session_changed`` the frontend re-fetches the history. If
    the route then returns the OLD file, the old history is immediately back —
    exactly the reported bug. As long as no newer file exists, it must
    answer empty, with a session ID that is not the old one."""
    import app.services.transcript_chat as transcript_chat_mod
    from app.services import agent_chat_input as agent_chat_input_mod
    from app.services import fresh_session

    fresh_session.reset_for_tests()
    tdir = tmp_path / "t"
    tdir.mkdir()
    old = tdir / "old.jsonl"
    old.write_text(_user_line("alter verlauf") + "\n")
    os.utime(old, (1_000, 1_000))

    monkeypatch.setattr(transcript_chat_mod, "resolve_transcript_dir", lambda a: tdir)
    monkeypatch.setattr(transcript_chat_mod, "transcript_allowed", lambda a, p: True)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_model", lambda slug: None)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_effort_level", lambda slug, levels=(): None)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_effort_level_at", lambda path, levels=(): None)
    monkeypatch.setattr(agent_chat_input_mod, "_persisted_model_at", lambda path: None)

    agent = await make_agent(name="Omp Agent", slug="omp-agent", agent_runtime="cli-bridge")
    try:
        r0 = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")
        assert r0.status_code == 200
        assert len(r0.json()["events"]) == 1

        fresh_session.mark(str(agent.id), at=2_000)
        r1 = await auth_client.get(f"/api/v1/agents/{agent.id}/chat/history")
        assert r1.status_code == 200
        body = r1.json()
        assert body["events"] == []
        assert body["session"]["sessionId"] != r0.json()["session"]["sessionId"]
        assert body["session"]["aliveness"] == "active"
        assert "capabilities" in body
    finally:
        fresh_session.reset_for_tests()


async def test_preview_starts_after_the_text_the_operator_just_sent(
    tmp_path, fake_broadcast, manager
):
    """Live 2026-09-03 (omp agent): the anchor otherwise only comes from the
    transcript — with omp the message lands there only at the END of the turn.
    Until then the preview showed the whole old history (2.5 KB of the
    previous task) including the echo of the order. The order the operator
    just had typed is the better anchor: everything before it is old.
    """
    from app.services import agent_chat_input
    from app.services.pane_preview import PanePreview

    stream = tmp_path / "omp.log"
    stream.write_bytes(
        (
            "● Old answer from the previous task that nobody wants to see anymore.\r\n"
            "> Please a list, a table and a code block.\r\n"
            "● Sure, here is the list:\r\n"
        ).encode()
    )
    agent_chat_input.note_sent("agent-1", "Please a list, a table and a code block.")
    state = {
        "path": stream, "offset": 0, "screen": PanePreview(), "last_sent": "",
        "pending": None, "anchor": "", "agent_id": "agent-1", "sealed": False,
    }
    await manager._pump_preview("chan", state)
    await manager._pump_preview("chan", state)
    previews = [d for _, _, d in fake_broadcast if d.get("kind") == "preview"]
    assert previews, "no preview"
    assert "Sure, here is the list" in previews[-1]["text"]
    assert "Old answer" not in previews[-1]["text"]
    assert "Please a list" not in previews[-1]["text"]
    assert agent_chat_input.pop_last_sent("agent-1") is None, "anchor must be consumed"


async def test_preview_state_remembers_the_agent_for_the_sent_anchor(manager, tmp_path, monkeypatch):
    from app.services import pane_stream

    monkeypatch.setattr(pane_stream, "start", _async_return(tmp_path / "p.log"))
    monkeypatch.setattr(pane_stream, "pane_size", _async_return((80, 24)))
    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    agent.id = "agent-1"
    state = await manager._start_preview(agent)
    assert state["agent_id"] == "agent-1"


# ── omp-Parsing-Bugs (Marks Screenshots, 04.09.2026) ──────────────────────


def _assistant_text_line(text: str, msg_uuid: str = "a1") -> str:
    return json.dumps(
        {
            "type": "assistant",
            "uuid": msg_uuid,
            "timestamp": "2026-09-04T16:00:00Z",
            "isSidechain": False,
            "message": {
                "role": "assistant",
                "model": "claude-sonnet-4-6",
                "id": f"msg_{msg_uuid}",
                "content": [{"type": "text", "text": text}],
            },
        }
    )


async def test_preview_on_connect_starts_after_the_last_transcript_message(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """Whoever opens the chat (or reconnects the phone) got as a preview
    the WHOLE screen — i.e. the finished old answer once more, at
    status idle (SSE capture omp agent 2026-09-04, 16:35:30Z). The tailer
    joins at the end of the file and therefore knew no anchor. It must fetch it from
    the last message of the transcript."""
    import app.services.transcript_chat as transcript_chat_mod
    from app.services import pane_stream

    session_file = tmp_path / "sess-seed.jsonl"
    session_file.write_text(
        _user_line("How high is the Uetliberg?") + "\n"
        + _assistant_text_line("The Uetliberg is **869 metres** high.") + "\n"
    )
    stream_file = tmp_path / "pane.log"
    stream_file.write_bytes(
        " How high is the Uetliberg?\r\n\r\n The Uetliberg is 869 metres high.\r\n\r\n❯ \r\n".encode()
    )
    monkeypatch.setattr(pane_stream, "start", _async_return(stream_file))
    monkeypatch.setattr(pane_stream, "stop", _async_return(None))
    monkeypatch.setattr(transcript_chat_mod, "capture_pane", _async_return("❯ "))

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    await manager.acquire("agent-seed", session_file, agent)
    try:
        await asyncio.sleep(0.3)
    finally:
        await manager.release("agent-seed")
    previews = [d for _, _, d in fake_broadcast if d.get("kind") == "preview"]
    assert previews == [], f"alte Antwort als Vorschau: {previews}"


async def test_manager_remembers_the_last_state_for_late_clients(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """``state`` only goes over the channel on CHANGE. A second client
    (phone, while the desktop is open) therefore saw "state unclear" until the next
    change — for a long tool phase for minutes
    (operator's screenshot 2026-09-04). The manager remembers the last state
    so the router can hand it to the newcomer immediately."""
    import app.services.transcript_chat as transcript_chat

    session_file = tmp_path / "sess-late.jsonl"
    session_file.write_text("")
    monkeypatch.setattr(
        transcript_chat, "capture_pane", _async_return("✻ Thinking… (esc to interrupt)\n")
    )
    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    assert manager.last_state("agent-late") is None
    await manager.acquire("agent-late", session_file, agent)
    try:
        assert await _wait_until(
            lambda: (manager.last_state("agent-late") or {}).get("status") == "working"
        )
    finally:
        await manager.release("agent-late")
    assert manager.last_state("agent-late") is None, "forgotten after the last client"


# ── Broken stream after a container restart (2026-09-06) ────────────────
#
# A runtime switch restarts the container; the ``pipe-pane`` of the old
# tmux server is thereby gone. The tailer switched the stream on only ONCE at
# start — the emulator stayed on the last picture before the restart.
# The operator's new question was never in that picture, ``text_after`` found no
# anchor and showed the WHOLE frozen history (old 404 message,
# "1 %" line) until the transcript replaced the preview.


async def test_preview_state_remembers_the_agent_for_the_rearm(manager, tmp_path, monkeypatch):
    from app.services import pane_stream

    monkeypatch.setattr(pane_stream, "start", _async_return(tmp_path / "p.log"))
    monkeypatch.setattr(pane_stream, "pane_size", _async_return((80, 24)))
    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    agent.id = "agent-1"
    state = await manager._start_preview(agent)
    assert state["agent"] is agent


async def test_sending_a_message_rearms_a_torn_stream_and_drops_the_frozen_screen(
    tmp_path, fake_broadcast, manager, monkeypatch
):
    """The operator sends a message, the stream is dead: the preview
    must NOT show the frozen old picture afterwards, but only what the
    newly switched-on stream delivers."""
    from app.services import agent_chat_input, pane_stream
    from app.services.pane_preview import PanePreview

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    agent.id = "agent-1"
    stream = tmp_path / "omp.log"
    stream.write_bytes("● Old 404 message from before the restart\r\nStatus 1 %\r\n".encode())
    state = {
        "path": stream, "offset": 0, "screen": PanePreview(), "last_sent": "",
        "pending": None, "anchor": "", "agent_id": "agent-1", "agent": agent, "sealed": False,
    }
    # Load the frozen picture into the emulator (the stream was alive until then).
    monkeypatch.setattr(pane_stream, "ensure", _async_return(None))
    await manager._pump_preview("chan", state)
    await manager._pump_preview("chan", state)
    assert any("404" in d.get("text", "") for _, _, d in fake_broadcast if d.get("kind") == "preview")
    fake_broadcast.clear()

    # Container restart: the file is emptied on re-enabling, ``ensure``
    # reports the (new) path. Then the operator types.
    async def _ensure(a):
        assert a is agent
        stream.write_bytes(b"")
        return stream

    monkeypatch.setattr(pane_stream, "ensure", _ensure)
    agent_chat_input.note_sent("agent-1", "hast du vision?")
    await manager._pump_preview("chan", state)
    assert state["offset"] == 0, "read position still points into the old file"
    stream.write_bytes("> do you have vision?\r\n● Yes, I can see images.\r\n".encode())
    await manager._pump_preview("chan", state)
    await manager._pump_preview("chan", state)

    previews = [d for _, _, d in fake_broadcast if d.get("kind") == "preview"]
    assert previews, "no preview after re-enabling"
    assert "Yes, I can see images" in previews[-1]["text"]
    assert "404" not in previews[-1]["text"], "the frozen old picture is still there"
    assert "1 %" not in previews[-1]["text"]


async def test_tailer_rearms_a_torn_stream_on_the_probe_tick(
    manager, fake_broadcast, tmp_path, monkeypatch
):
    """The stream heals itself even without a send event: the state probe runs
    every few seconds anyway — the stream is checked along with it."""
    import app.services.transcript_chat as transcript_chat_mod
    from app.services import pane_stream

    session_file = tmp_path / "sess-rearm.jsonl"
    session_file.write_text("")
    stream_file = tmp_path / "pane.log"
    stream_file.write_bytes(b"")
    ensured = []

    async def _ensure(agent):
        ensured.append(agent)
        return None

    monkeypatch.setattr(pane_stream, "start", _async_return(stream_file))
    monkeypatch.setattr(pane_stream, "stop", _async_return(None))
    monkeypatch.setattr(pane_stream, "ensure", _ensure)
    monkeypatch.setattr(transcript_chat_mod, "capture_pane", _async_return("❯ "))

    agent = _StubAgent(agent_runtime="cli-bridge", slug="rex")
    await manager.acquire("agent-rearm", session_file, agent)
    try:
        assert await _wait_until(lambda: len(ensured) >= 2, timeout=3.0), \
            "the probe does not check the stream"
        assert ensured[0] is agent
    finally:
        await manager.release("agent-rearm")


async def test_history_todos_follow_the_task_the_agent_works(auth_client: AsyncClient, tmp_path, monkeypatch):
    """Live 12.10.2026: an ACP agent's task run writes its plan into its OWN
    session file; the chat page reads the chat session. While the agent works
    the task, ``todos`` must carry the task's list."""
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace

    import app.routers.agent_chat as agent_chat_mod
    from app.models.agent import Agent
    from app.models.board import Board
    from app.models.task import Task
    from app.services.transcript_adapters import adapter_for as real_adapter_for

    board_id, agent_id, task_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    t0 = (datetime.now(timezone.utc) - timedelta(minutes=5)).replace(microsecond=0)
    iso = lambda dt: dt.isoformat().replace("+00:00", "Z")  # noqa: E731
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        s.add(Board(id=board_id, name="B", slug=f"b-{uuid.uuid4().hex[:8]}"))
        s.add(Agent(id=agent_id, name="Omp", role="developer", board_id=board_id, slug="omp-x",
                    agent_runtime="cli-bridge", harness="omp"))
        s.add(Task(id=task_id, board_id=board_id, title="T", status="in_progress",
                   assigned_agent_id=agent_id, dispatched_at=t0))
        await s.commit()
        agent = await s.get(Agent, agent_id)
        agent.current_task_id = task_id
        s.add(agent)
        await s.commit()

    root = tmp_path / "omp-sessions"
    ws = root / "--workspace--"
    ws.mkdir(parents=True)
    (ws / "task-run.jsonl").write_text(
        json.dumps({"type": "session", "version": 3, "id": "task-run", "timestamp": iso(t0),
                    "bridge": "acp", "taskId": str(task_id)}) + "\n"
        + json.dumps({"type": "custom", "customType": "acp-plan", "id": "p1", "timestamp": iso(t0 + timedelta(seconds=30)),
                      "data": {"entries": [{"content": "Task step", "status": "in_progress"}]}}) + "\n"
    )
    (ws / "chat.jsonl").write_text(
        json.dumps({"type": "session", "version": 3, "id": "chat", "timestamp": iso(t0), "bridge": "acp"}) + "\n"
        + json.dumps({"type": "message", "id": "m1", "timestamp": iso(t0 + timedelta(minutes=4)),
                      "message": {"role": "user", "content": [{"type": "text", "text": "hi"}]}}) + "\n"
    )
    adapter = dataclasses.replace(
        real_adapter_for(SimpleNamespace(sealed=False, harness="omp")),
        resolve_transcript_dir=lambda a: root,
        transcript_allowed=lambda a, p: root in p.parents,
    )

    async def _empty(*_a, **_k):
        return {}

    async def _alive(*_a, **_k):
        return "idle"

    monkeypatch.setattr(agent_chat_mod, "adapter_for", lambda a: adapter)
    monkeypatch.setattr(agent_chat_mod, "effort_capabilities", _empty)
    monkeypatch.setattr(agent_chat_mod, "slash_command_capabilities", _empty)
    monkeypatch.setattr(agent_chat_mod, "model_options_capabilities", _empty)
    monkeypatch.setattr(agent_chat_mod, "resolve_aliveness", _alive)
    monkeypatch.setattr(agent_chat_mod, "get_observed_model_windows", _empty)

    resp = await auth_client.get(f"/api/v1/agents/{agent_id}/chat/history")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["session"]["sessionId"] == "chat"  # the page is the chat session ...
    assert body["todos"]["taskId"] == str(task_id)  # ... the panel is the task's list
    assert [i["content"] for i in body["todos"]["items"]] == ["Task step"]
