"""The terminal stream: switching on and off, and where it lands (live layer P1b).

``tmux pipe-pane`` writes the output of a pane continuously into a file —
push instead of poll. The file lives in ``/home/agent/.claude``, and this
directory is mounted to the host in EVERY agent container (verified live
for claude, omp and kimi). So the backend reads the stream with the
same mechanics as a transcript — no new transport path.
"""
import subprocess
from pathlib import Path

import pytest

from app.services import pane_stream


class _StubAgent:
    def __init__(self, agent_runtime="cli-bridge", slug="rex", name="Rex"):
        self.agent_runtime = agent_runtime
        self.slug = slug
        self.name = name


def test_stream_path_lives_in_the_shared_config_mount(monkeypatch, tmp_path):
    monkeypatch.setattr(pane_stream, "AGENTS_ROOT", tmp_path)
    path = pane_stream.stream_path_for(_StubAgent(slug="rex"))
    assert path == tmp_path / "rex" / "claude-config" / pane_stream.STREAM_FILENAME


def test_host_agents_have_no_stream():
    assert pane_stream.stream_path_for(_StubAgent(agent_runtime="host", slug="boss")) is None


@pytest.mark.asyncio
async def test_start_truncates_and_pipes_into_the_shared_file(monkeypatch, tmp_path):
    """On switch-on the file is emptied.

    Otherwise the first poll reads the rest of the last session as fresh text —
    exactly the bug that once already passed history off as
    'live' in the transcript tailer."""
    monkeypatch.setattr(pane_stream, "AGENTS_ROOT", tmp_path)
    stale = tmp_path / "rex" / "claude-config" / pane_stream.STREAM_FILENAME
    stale.parent.mkdir(parents=True)
    stale.write_text("Reste der letzten Sitzung")

    calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    path = await pane_stream.start(_StubAgent(slug="rex"))

    assert path == stale
    assert stale.read_text() == "", "the leftovers of the last session are still there"
    assert calls[-1][:7] == ["docker", "exec", "-e", "LANG=C.UTF-8", "-u", "agent", "mc-agent-rex"]
    assert calls[-1][7:11] == ["tmux", "pipe-pane", "-t", "rex:0"]
    assert "-O" in calls[-1]
    assert any(pane_stream.STREAM_FILENAME in part for part in calls[-1])


@pytest.mark.asyncio
async def test_stop_switches_the_pipe_off_without_a_target_command(monkeypatch, tmp_path):
    """``pipe-pane`` without a command switches off — with a command a second
    writer would keep running and the file would grow without a viewer."""
    monkeypatch.setattr(pane_stream, "AGENTS_ROOT", tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        subprocess, "run",
        lambda argv, **kw: (calls.append(list(argv)),
                            subprocess.CompletedProcess(argv, 0, "", ""))[1],
    )

    await pane_stream.stop(_StubAgent(slug="rex"))

    assert calls[-1][7:] == ["tmux", "pipe-pane", "-t", "rex:0"]


@pytest.mark.asyncio
async def test_start_never_raises_when_docker_is_unreachable(monkeypatch, tmp_path):
    """A missing stream must never damage the chat — it is the free choice,
    the transcript is the duty."""
    monkeypatch.setattr(pane_stream, "AGENTS_ROOT", tmp_path)

    def _boom(argv, **kwargs):
        raise FileNotFoundError("docker not found")

    monkeypatch.setattr(subprocess, "run", _boom)

    assert await pane_stream.start(_StubAgent(slug="rex")) is None


# ── Pane-Groesse ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pane_size_reads_width_and_height_from_tmux(monkeypatch):
    calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=0, stdout="168x45\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert await pane_stream.pane_size(_StubAgent(slug="rex")) == (168, 45)
    assert calls[-1][7:9] == ["tmux", "display"]
    assert "rex:0" in calls[-1]


@pytest.mark.asyncio
async def test_pane_size_falls_back_to_80x24_when_tmux_is_unreachable(monkeypatch):
    def _fake_run(argv, **kwargs):
        raise OSError("docker weg")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert await pane_stream.pane_size(_StubAgent(slug="rex")) == (80, 24)


# ── Torn-off stream (container restart) ───────────────────────────────
#
# A runtime switch restarts the container; the new tmux server does not know
# the old one's ``pipe-pane`` any more. The chat tailer switched the stream on
# only once at start — afterwards the emulator stood on the last frame
# before the restart, and every new question showed the old history until the
# transcript replaced it (06.09.2026, omp agent).


@pytest.mark.asyncio
async def test_is_piping_reads_the_pane_pipe_flag_from_tmux(monkeypatch):
    seen: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        seen.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=0, stdout="1\n", stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert await pane_stream.is_piping(_StubAgent(slug="rex")) is True
    assert seen[-1][7:] == ["tmux", "display", "-p", "-t", "rex:0", "#{pane_pipe}"]

    monkeypatch.setattr(
        subprocess, "run",
        lambda argv, **kw: subprocess.CompletedProcess(argv, returncode=0, stdout="0\n", stderr=""),
    )
    assert await pane_stream.is_piping(_StubAgent(slug="rex")) is False


@pytest.mark.asyncio
async def test_is_piping_is_unknown_when_tmux_does_not_answer(monkeypatch):
    """No verdict without an answer: a timeout must NOT count as 'torn off',
    otherwise the tailer would empty the emulator at every Docker hiccup."""
    def _boom(argv, **kwargs):
        raise subprocess.TimeoutExpired(argv, 1)

    monkeypatch.setattr(subprocess, "run", _boom)
    assert await pane_stream.is_piping(_StubAgent(slug="rex")) is None
    assert await pane_stream.is_piping(_StubAgent(agent_runtime="host", slug="boss")) is None


@pytest.mark.asyncio
async def test_ensure_restarts_the_pipe_only_when_it_is_gone(monkeypatch, tmp_path):
    monkeypatch.setattr(pane_stream, "AGENTS_ROOT", tmp_path)
    calls: list[list[str]] = []
    pipe_state = {"out": "0\n"}

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=0, stdout=pipe_state["out"], stderr="")

    monkeypatch.setattr(subprocess, "run", _fake_run)

    # Abgerissen -> neu eingeschaltet, Pfad kommt zurueck.
    path = await pane_stream.ensure(_StubAgent(slug="rex"))
    assert path == tmp_path / "rex" / "claude-config" / pane_stream.STREAM_FILENAME
    assert any("pipe-pane" in c for c in calls), "the stream was not switched on again"

    # Running -> touch nothing (no second writer, no emptying).
    calls.clear()
    pipe_state["out"] = "1\n"
    assert await pane_stream.ensure(_StubAgent(slug="rex")) is None
    assert not any("pipe-pane" in c for c in calls)

    # Unbekannt (tmux stumm) -> ebenfalls nichts anfassen.
    calls.clear()
    monkeypatch.setattr(subprocess, "run", lambda argv, **kw: (_ for _ in ()).throw(OSError("docker weg")))
    assert await pane_stream.ensure(_StubAgent(slug="rex")) is None


# ── Host-Agenten: kein Container, kein docker exec ───────────────────────────
#
# Live (verification test 21.11.2026): when closing a boss chat
# ``docker exec mc-agent-boss tmux pipe-pane`` und loggte "No such container"
# — the boss is a host agent and has no stream. Every function here must stop before the Docker call
# at ``stream_path_for(agent) is None``.


@pytest.mark.asyncio
async def test_host_agent_never_reaches_docker(monkeypatch, caplog):
    calls: list[list[str]] = []

    def _fake_run(argv, **kwargs):
        calls.append(list(argv))
        return subprocess.CompletedProcess(argv, returncode=1, stdout="", stderr="No such container")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    boss = _StubAgent(agent_runtime="host", slug="boss", name="Boss")

    await pane_stream.stop(boss)
    assert await pane_stream.pane_size(boss) == (80, 24)
    assert await pane_stream.is_piping(boss) is None
    assert await pane_stream.ensure(boss) is None

    assert calls == []
    assert not [r for r in caplog.records if r.name == "mc.pane_stream"]
