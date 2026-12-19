"""MC's rules (CARD.md, else SOUL.md) reach the grok and hermes host CLIs.

Found 2026-12 (harness matrix, rows instructions-task / instructions-chat):
sync-config renders SOUL.md / CARD.md into ``<workspace_path>/claude-config/``,
a folder only claude-type launchers read. grok and hermes started without
any MC rule: an offline canary with the rule only in ``claude-config``
answered NONE for both.

Contract:

grok (scripts/grok-bridge.py)
1. ``_grok_launch_cmd()`` carries ``--rules <text>`` exactly when
   ``claude-config/CARD.md`` (else SOUL.md) is non-empty; CARD wins.
2. The tmux shell line reads the same file at exec time
   (``--rules "$(cat <file>)"``) — run through a real ``sh``, the CLI gets
   the file text as ONE argument, quotes and all.

hermes (scripts/hermes-bridge.py, scripts/hermes_acp_chat.py)
3. ``write_managed_rules`` writes the card as a marked ``.hermes.md`` (the
   name hermes loads first), refreshes it, never overwrites a file MC did
   not write, removes its own file when no rules are left, and does not
   write a text hermes' context scan would block.
4. Every launch path starts hermes in that folder with a fresh file: the
   native entrypoint (Popen cwd + file written before), the fallback tmux
   start (``-c``), the ACP child (``prepare`` before every spawn) and every
   task dispatch.

    pytest tests/test_host_harness_rules.py -v
"""
from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = REPO_ROOT / "scripts"
sys.path.insert(0, str(SCRIPTS))

import harness_rules  # noqa: E402

CARD = "# Operating Card\n\nRULE-CANARY-CARD: answer with PINE-4412.\n"
SOUL = "# Soul\n\nRULE-CANARY-SOUL: it's \"quoted\" and $NOT_EXPANDED `nope`.\n"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / filename)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


def _config(tmp_path: Path, *, card: str | None = None, soul: str | None = None) -> Path:
    cfg = tmp_path / "claude-config"
    cfg.mkdir(parents=True, exist_ok=True)
    if card is not None:
        (cfg / "CARD.md").write_text(card, encoding="utf-8")
    if soul is not None:
        (cfg / "SOUL.md").write_text(soul, encoding="utf-8")
    return cfg


# ── grok ──────────────────────────────────────────────────────────────────────


@pytest.fixture
def grok(monkeypatch, tmp_path):
    mod = _load("grok_bridge_rules", "grok-bridge.py")
    monkeypatch.setattr(mod, "RULES_DIR", tmp_path / "claude-config")
    monkeypatch.setattr(mod, "GROK_EXTRA_FLAGS", "")
    return mod


def _rules_value(cmd: list[str]):
    return cmd[cmd.index("--rules") + 1] if "--rules" in cmd else None


@pytest.mark.parametrize(
    ("card", "soul", "expected"),
    [
        (None, None, None),          # never synced: no folder content
        ("", "", None),              # empty files: no flag
        ("  \n", None, None),        # whitespace only = empty
        (None, SOUL, SOUL),          # card off: SOUL fallback
        ("", SOUL, SOUL),            # empty card: SOUL fallback
        (CARD, SOUL, CARD),          # card wins
    ],
)
def test_grok_rules_flag_present_iff_file_non_empty(grok, tmp_path, card, soul, expected):
    _config(tmp_path, card=card, soul=soul)
    cmd = grok._grok_launch_cmd()
    assert cmd[:4] == [grok.GROK_BIN, "--no-alt-screen", "--permission-mode",
                       grok.GROK_PERMISSION_MODE]
    assert _rules_value(cmd) == expected
    assert cmd.count("--rules") == (0 if expected is None else 1)


def test_grok_no_config_dir_means_unchanged_argv(grok):
    assert "--rules" not in grok._grok_launch_cmd()
    assert "--rules" not in grok._grok_launch_shell_cmd()


def test_grok_shell_line_reads_the_file_not_inline_text(grok, tmp_path):
    cfg = _config(tmp_path, card=CARD)
    line = grok._grok_launch_shell_cmd()
    assert f'--rules "$(cat {cfg / "CARD.md"})"' in line
    assert "RULE-CANARY-CARD" not in line, "text must not pass through tmux"


def test_grok_shell_line_has_no_flag_for_empty_files(grok, tmp_path):
    _config(tmp_path, card="", soul="")
    assert "--rules" not in grok._grok_launch_shell_cmd()


def test_grok_shell_line_delivers_file_text_as_one_argument(grok, tmp_path, monkeypatch):
    """Run the real shell line: the fake grok must see the SOUL text,
    byte-identical, as the single value after --rules."""
    _config(tmp_path, soul=SOUL)
    out = tmp_path / "argv.json"
    fake = tmp_path / "fake-grok"
    fake.write_text(
        "#!/usr/bin/env python3\nimport json, sys\n"
        f"json.dump(sys.argv[1:], open({str(out)!r}, 'w'))\n"
    )
    fake.chmod(0o755)
    env_file = tmp_path / "agent.env"
    env_file.write_text("MC_BASE_URL=http://localhost\n")
    monkeypatch.setattr(grok, "GROK_BIN", str(fake))
    monkeypatch.setattr(grok, "ENV_FILE", env_file)

    subprocess.run(["sh", "-c", grok._grok_launch_shell_cmd()], check=True, timeout=20)

    argv = json.loads(out.read_text())
    # $(cat) strips trailing newlines, nothing else
    assert _rules_value(argv) == SOUL.rstrip("\n")
    assert argv.count("--rules") == 1


def test_grok_start_session_launches_with_rules(grok, tmp_path, monkeypatch):
    cfg = _config(tmp_path, card=CARD)
    env_file = tmp_path / "agent.env"
    env_file.write_text("X=1\n")
    monkeypatch.setattr(grok, "ENV_FILE", env_file)
    monkeypatch.setattr(grok, "WORKSPACE", tmp_path / "ws")
    monkeypatch.setattr(grok, "LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(grok, "is_session_running", lambda: False)
    monkeypatch.setattr(grok, "wait_for_agent_healthy", lambda *a, **k: True)
    calls = []
    monkeypatch.setattr(
        grok, "_tmux",
        lambda args, env=None: calls.append(args) or subprocess.CompletedProcess(args, 0, "", ""),
    )
    grok.start_grok_session()
    new = next(a for a in calls if a[0] == "new-session")
    assert f'--rules "$(cat {cfg / "CARD.md"})"' in new[-1]


# ── hermes: the managed file ─────────────────────────────────────────────────


def test_hermes_rules_written_with_marker_card_first(tmp_path):
    cfg = _config(tmp_path, card=CARD, soul=SOUL)
    target = tmp_path / "ws"
    assert harness_rules.write_managed_rules(target, cfg) == "written"
    body = (target / ".hermes.md").read_text()
    assert body.startswith(harness_rules.MANAGED_MARKER)
    assert body.endswith(CARD)
    assert "RULE-CANARY-SOUL" not in body


def test_hermes_rules_soul_fallback_refresh_and_unchanged(tmp_path):
    cfg = _config(tmp_path, soul=SOUL)
    target = tmp_path / "ws"
    assert harness_rules.write_managed_rules(target, cfg) == "written"
    assert (target / ".hermes.md").read_text().endswith(SOUL)
    assert harness_rules.write_managed_rules(target, cfg) == "unchanged"
    (cfg / "CARD.md").write_text(CARD)
    assert harness_rules.write_managed_rules(target, cfg) == "written"
    assert (target / ".hermes.md").read_text().endswith(CARD)


def test_hermes_rules_never_overwrite_a_foreign_file(tmp_path):
    cfg = _config(tmp_path, card=CARD)
    target = tmp_path / "ws"
    target.mkdir()
    own = "# my own hermes notes\n"
    (target / ".hermes.md").write_text(own)
    assert harness_rules.write_managed_rules(target, cfg) == "skipped-foreign"
    assert (target / ".hermes.md").read_text() == own


def test_hermes_rules_removed_when_no_rules_left(tmp_path):
    cfg = _config(tmp_path, card=CARD)
    target = tmp_path / "ws"
    harness_rules.write_managed_rules(target, cfg)
    (cfg / "CARD.md").unlink()
    assert harness_rules.write_managed_rules(target, cfg) == "removed"
    assert not (target / ".hermes.md").exists()
    assert harness_rules.write_managed_rules(target, cfg) == "none"


def test_hermes_rules_no_config_dir_touches_nothing(tmp_path):
    target = tmp_path / "ws"
    target.mkdir()
    stale = target / ".hermes.md"
    stale.write_text(harness_rules.managed_body(Path("CARD.md"), CARD))
    assert harness_rules.write_managed_rules(target, tmp_path / "missing") == "no-config"
    assert stale.exists()


def test_hermes_rules_not_written_when_the_scan_would_block(tmp_path):
    cfg = _config(tmp_path, soul=SOUL)
    target = tmp_path / "ws"
    harness_rules.write_managed_rules(target, cfg)  # an older, accepted file
    status = harness_rules.write_managed_rules(target, cfg, scan=lambda t: ["exfil_curl"])
    assert status == "skipped-blocked"
    assert not (target / ".hermes.md").exists()
    # a clean scan writes as usual
    assert harness_rules.write_managed_rules(target, cfg, scan=lambda t: []) == "written"


def test_hermes_scanner_uses_the_installed_hermes_patterns(tmp_path, monkeypatch):
    install = tmp_path / "hermes-agent"
    (install / "tools").mkdir(parents=True)
    (install / "tools" / "threat_patterns.py").write_text(
        "def scan_for_threats(content, scope='context'):\n"
        "    return ['exfil_curl'] if '$MC_API_URL' in content else []\n"
    )
    monkeypatch.setenv("HERMES_AGENT_DIR", str(install))
    scan = harness_rules.hermes_context_scanner("/unused")
    assert scan('curl "$MC_API_URL/x"') == ["exfil_curl"]
    assert scan("mc ack") == []
    monkeypatch.setenv("HERMES_AGENT_DIR", str(tmp_path / "nowhere"))
    assert harness_rules.hermes_context_scanner("/unused") is None


# ── hermes: every launch path ────────────────────────────────────────────────


@pytest.fixture
def hermes(monkeypatch, tmp_path):
    mod = _load("hermes_bridge_rules", "hermes-bridge.py")
    monkeypatch.delenv("HERMES_DRIVER", raising=False)
    monkeypatch.setenv("HERMES_ACP_CWD", str(tmp_path / "ws"))
    monkeypatch.setattr(mod, "RULES_DIR", tmp_path / "claude-config")
    monkeypatch.setattr(mod, "WORKSPACE", tmp_path / "agents" / "hermes")
    monkeypatch.setattr(mod, "LAST_TASK_FILE", tmp_path / "last-task-id")
    monkeypatch.setattr(mod, "ENTRYPOINT_LOG", tmp_path / "launchd.err")
    monkeypatch.setattr(mod, "_rules_scanner", lambda: None)
    env_file = tmp_path / "agent.env"
    env_file.write_text("MC_BASE_URL=http://localhost\nMC_AGENT_TOKEN=x\n")
    monkeypatch.setattr(mod, "ENV_FILE", env_file)
    return mod


def test_hermes_native_start_writes_rules_then_starts_in_the_workspace(hermes, tmp_path, monkeypatch):
    _config(tmp_path, card=CARD)
    entry = tmp_path / "entrypoint.sh"
    entry.write_text("#!/bin/sh\n")
    monkeypatch.setattr(hermes, "ENTRYPOINT", entry)
    states = iter([False, True])
    monkeypatch.setattr(hermes, "is_session_running", lambda: next(states, True))
    seen = {}

    def fake_popen(cmd, **kwargs):
        seen["cwd"] = kwargs.get("cwd")
        target = tmp_path / "ws" / ".hermes.md"
        seen["file_at_spawn"] = target.read_text() if target.exists() else ""
        return MagicMock()

    monkeypatch.setattr(hermes._sp, "Popen", fake_popen)
    hermes.start_hermes_session()
    assert seen["cwd"] == str(tmp_path / "ws")
    assert seen["file_at_spawn"].endswith(CARD)


def test_hermes_fallback_tmux_start_gets_the_workspace_cwd(hermes, tmp_path, monkeypatch):
    _config(tmp_path, soul=SOUL)
    monkeypatch.setattr(hermes, "ENTRYPOINT", tmp_path / "missing.sh")
    monkeypatch.setattr(hermes, "is_session_running", lambda: False)
    runs = []
    monkeypatch.setattr(hermes._sp, "run", lambda cmd, **k: runs.append(cmd))
    hermes.start_hermes_session()
    new = runs[0]
    assert new[new.index("-c") + 1] == str(tmp_path / "ws")
    assert (tmp_path / "ws" / ".hermes.md").read_text().endswith(SOUL)


def test_hermes_entrypoint_starts_tmux_in_the_workspace():
    text = (REPO_ROOT / "docker" / "hermes" / "entrypoint.sh").read_text()
    assert 'new-session -d -s "$SESSION" -x 220 -y 50 -c "$WORKSPACE_DIR"' in text
    assert 'WORKSPACE_DIR="${HERMES_ACP_CWD:-${HOME}/.mc/workspaces/hermes}"' in text


def test_hermes_acp_child_spawns_after_prepare_in_the_workspace(hermes, tmp_path):
    order = []

    class _FakeClient:
        def __init__(self, command=None, cwd=None, env=None):
            order.append(("spawn", cwd))

    cwd = str(tmp_path / "ws")
    session = hermes.hermes_acp_chat.build_session(
        workspace=tmp_path / "agents" / "hermes",
        hermes_bin="/opt/hermes",
        env={},
        cwd=cwd,
        client_cls=_FakeClient,
        prepare=lambda: order.append(("prepare", None)),
    )
    session._client_factory()
    session._client_factory()  # a restart prepares again
    assert order == [("prepare", None), ("spawn", cwd)] * 2


def test_hermes_chat_session_factory_wires_rules_and_cwd(hermes, tmp_path, monkeypatch):
    _config(tmp_path, card=CARD)
    seen = {}

    def fake_build_session(**kwargs):
        seen.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(hermes, "sync_hermes_config", lambda env: True)
    monkeypatch.setattr(hermes.hermes_acp_chat, "build_session", fake_build_session)
    hermes._build_chat_session()
    assert seen["cwd"] == str(tmp_path / "ws")
    seen["prepare"]()
    assert (tmp_path / "ws" / ".hermes.md").read_text().endswith(CARD)


def test_hermes_task_dispatch_refreshes_rules_before_delivery(hermes, tmp_path, monkeypatch):
    cfg = _config(tmp_path, soul=SOUL)
    hermes.refresh_rules_file()
    (cfg / "CARD.md").write_text(CARD)  # card switched on while running

    payload = json.dumps({
        "state": "new_task",
        "task": {"id": "t-1", "board_id": "b", "title": "T", "prompt": "p",
                 "dispatch_attempt_id": "a-1"},
    }).encode()

    def fake_urlopen(req, timeout=10):
        m = MagicMock()
        m.read.return_value = payload
        m.__enter__ = lambda self: m
        m.__exit__ = lambda self, *a: None
        return m

    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(hermes, "is_session_running", lambda: True)
    monkeypatch.setattr(hermes, "DISPATCH_POLL_INTERVAL", 0)
    delivered = {}

    def fake_deliver(text, *, wait=False):
        # Stop the loop first: the loop swallows exceptions, so a failing
        # read below must not turn into an endless poll.
        hermes._shutdown_event.set()
        target = tmp_path / "ws" / ".hermes.md"
        delivered["file"] = target.read_text() if target.exists() else ""
        return True

    monkeypatch.setattr(hermes, "deliver_prompt", fake_deliver)
    hermes._shutdown_event.clear()
    try:
        hermes.dispatch_poll_loop()
    finally:
        hermes._shutdown_event.clear()
    assert delivered["file"].endswith(CARD)
