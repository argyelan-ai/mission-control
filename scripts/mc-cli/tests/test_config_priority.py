"""Test: file context overrides stale env vars in the mc CLI config.

Scenario that caught an agent on 2026-05-10 (cf319ff1):
- the tmux window has TASK_ID/BOARD_ID from the last dispatch in its env
- poll.sh writes /tmp/mc-context.env with the NEW task_id on the new
  dispatch, but the old env var stays set in the window scope
- previous code: env wins → mc CLI uses the stale TASK_ID → 404/400
- fix: file wins → the CLI always uses the fresh per-dispatch ID
"""
import os
import sys
import tempfile
import textwrap

import pytest

# add the script path to sys.path
HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))

from mc_cli.config import Config  # noqa: E402


def _write_ctx_file(path: str, mapping: dict) -> None:
    with open(path, "w") as f:
        for k, v in mapping.items():
            f.write(f"{k}={v}\n")


# Redirected to a per-test tmp_path by tests/conftest.py's autouse
# _isolate_mc_context_file fixture — never the real, host-shared file.
CTX_PATH = "/tmp/mc-context.env"


def _cleanup():
    if os.path.exists(CTX_PATH):
        os.remove(CTX_PATH)


def test_file_context_overrides_stale_env(monkeypatch):
    """A stale env TASK_ID must not win over a fresh /tmp/mc-context.env."""
    _write_ctx_file(
        CTX_PATH,
        {
            "TASK_ID": "fresh-task-from-file",
            "BOARD_ID": "fresh-board-from-file",
            "X_DISPATCH_ATTEMPT_ID": "fresh-attempt",
        },
    )
    try:
        monkeypatch.setenv("TASK_ID", "stale-task-from-env")
        monkeypatch.setenv("BOARD_ID", "stale-board-from-env")
        monkeypatch.setenv("MC_AGENT_TOKEN", "tok")

        cfg = Config.from_env()
        assert cfg.task_id == "fresh-task-from-file"
        assert cfg.board_id == "fresh-board-from-file"
        assert cfg.dispatch_attempt_id == "fresh-attempt"
    finally:
        _cleanup()


def test_env_used_when_no_file(monkeypatch):
    """If /tmp/mc-context.env does not exist: env is the fallback."""
    _cleanup()
    monkeypatch.setenv("TASK_ID", "env-only-task")
    monkeypatch.setenv("BOARD_ID", "env-only-board")
    monkeypatch.setenv("MC_AGENT_TOKEN", "tok")

    cfg = Config.from_env()
    assert cfg.task_id == "env-only-task"
    assert cfg.board_id == "env-only-board"
