"""Recycler protection for chat turns in poll.sh (fix 2026-08-23).

recycler.sh measures "idle" solely by the mtime of
/home/agent/.claude/last-task.marker. Before this fix poll.sh touched the
marker ONLY in the board-task path (run_task + state=working) — a comm_v2
delivery (nudge, message flush, comments) started a turn without any
activity signal. Consequence: agents were killed in the middle of a chat turn
(live evidence group run 22.08.: two speakers were killed 2s after their
search result, a third got through with a faster tool.)

The fix is deliberately SELF-LIMITING — that distinguishes it from the (wrong)
naive way "touch the marker on every message", which would have permanently
disabled the recycler (memory leak):
  1. Touch only on a SUCCESSFULLY pasted delivery (turn start).
  2. protect_chat_turn_if_working: touch only as long as detect_turn_state
     actually reports "working" AND no board task is running. When the
     turn ends, the touches end — after RECYCLER_IDLE_MIN of real idleness
     it is recycled as before.

Same harness as test_poll_sh_gate.py / test_poll_sh_nudge.py: source poll.sh with
POLL_SH_SOURCE_ONLY=1, stub tmux via a PATH shim, override turn state /
clean prompt / paste verify deterministically. The marker path
is redirected into the tmpdir via RECYCLER_MARKER_FILE (on macOS
/home/agent does not exist).
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
POLL_SH = REPO_ROOT / "docker" / "shared" / "poll.sh"

BASH = shutil.which("bash") or "/bin/bash"

pytestmark = pytest.mark.skipif(
    not POLL_SH.exists(), reason="canonical poll.sh not found"
)

TMUX_SHIM = """#!/usr/bin/env bash
if [ -n "${TMUX_LOG:-}" ]; then
    echo "$*" >> "$TMUX_LOG"
fi
exit 0
"""

PRELUDE = r"""
set -uo pipefail
export POLL_SH_SOURCE_ONLY=1
export POLL_LIB_DIR="$WORK/lib"
export MSG_QUEUE_DIR="$WORK/q"
export MSG_ACK_DIR="$WORK/ack"
export NUDGE_STATE_FILE="$WORK/nudge-state"
export NUDGE_TMP_FILE="$WORK/nudge.txt"
export RECYCLER_MARKER_FILE="$WORK/marker"
export COMMENTS_PROMPT_FILE="$WORK/comments-prompt.txt"
export TASK_PROMPT_FILE="$WORK/task-prompt.txt"
export MC_API_URL=http://example.invalid MC_TOKEN=t SESSION_NAME=test
export READY_TIMEOUT_SEC=0 READY_POLL_INTERVAL_SEC=0
export PASTE_VERIFY_DELAY_SEC=0 PASTE_RETRY_DELAY_SEC=0
export PATH="$WORK/bin:$PATH"
export TMUX_LOG="$WORK/tmux.log"

source "$POLLSH"

detect_turn_state() { echo "${FAKE_TS:-idle}"; }
wait_for_clean_prompt() { [ "${FAKE_CLEAN:-1}" = "1" ]; }
verify_paste_landed() { return 0; }
# paste_and_submit (2026-09-12) classifies via classify_paste_outcome instead
# of calling verify_paste_landed — the stub lib must provide it ("0" = submitted).
classify_paste_outcome() { echo 0; }
"""


def _make_workspace(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    (work / "lib").mkdir(parents=True)
    (work / "q").mkdir()
    (work / "ack").mkdir()
    (work / "bin").mkdir()
    for lib in ("turn-state", "ui-detect", "paste-verify", "context-detect"):
        (work / "lib" / f"{lib}.sh").write_text(": # stub\n")
    shim = work / "bin" / "tmux"
    shim.write_text(TMUX_SHIM)
    shim.chmod(0o755)
    return work


def _run(work: Path, body: str) -> subprocess.CompletedProcess:
    script = (
        f'export WORK="{work}"\n'
        f'export POLLSH="{POLL_SH}"\n'
        + PRELUDE
        + "\n"
        + body
    )
    return subprocess.run(
        [BASH, "-c", script],
        capture_output=True,
        text=True,
        timeout=60,
    )


def _msg(seq: int, thread_id: str = "T1") -> dict:
    return {
        "id": f"m{seq}", "thread_id": thread_id, "seq": seq, "sender": "user",
        "message_type": "chat", "body": "hallo", "question_meta": None,
    }


def _resp(*messages: dict) -> str:
    return json.dumps({"state": "idle", "new_messages": list(messages)})


def _comments_resp() -> str:
    return json.dumps({
        "state": "idle",
        "new_comments": [{
            "source": "user",
            "task_title": "T",
            "task_id": "tid-1",
            "created_at": "2026-08-23T09:00:00Z",
            "content": "bitte weitermachen",
        }],
    })


def _marker(work: Path) -> Path:
    return work / "marker"


# ── Turn start: a successful delivery resets the recycler clock ─────────────

def test_nudge_paste_touches_marker(tmp_path):
    """The core of the live incident: nudge pasted → marker MUST be fresh.

    Without the touch the chat turn starts with the old idle time — if the
    agent was idle for >= RECYCLER_IDLE_MIN before, the recycler kills it
    seconds after the nudge (measured 09:20:44 and 09:20:46 on 22.08.).
    """
    work = _make_workspace(tmp_path)
    resp = _resp(_msg(5)).replace('"', '\\"')
    res = _run(
        work,
        f'export MSG_DELIVERY_MODE=nudge\n'
        f'FAKE_TS=idle\nFAKE_CLEAN=1\n'
        f'deliver_messages "{resp}"\n',
    )
    assert res.returncode == 0, res.stderr
    assert _marker(work).exists(), "nudge paste must touch the recycler marker"


def test_nudge_gate_closed_does_not_touch_marker(tmp_path):
    """Gate closed (agent is working) → no paste → NO touch.

    Mere message arrival must not zero the recycler clock — otherwise
    an agent that is only occasionally messaged could never be recycled again (the
    explicitly forbidden naive way)."""
    work = _make_workspace(tmp_path)
    resp = _resp(_msg(5)).replace('"', '\\"')
    res = _run(
        work,
        f'export MSG_DELIVERY_MODE=nudge\n'
        f'FAKE_TS=working\n'
        f'deliver_messages "{resp}"\n',
    )
    assert res.returncode == 0, res.stderr
    assert not _marker(work).exists(), "no paste happened — marker must stay untouched"


def test_failed_nudge_paste_does_not_touch_marker(tmp_path):
    """Failed paste (verify red) → no turn started → no touch."""
    work = _make_workspace(tmp_path)
    resp = _resp(_msg(5)).replace('"', '\\"')
    res = _run(
        work,
        f'export MSG_DELIVERY_MODE=nudge\n'
        f'FAKE_TS=idle\nFAKE_CLEAN=1\n'
        'paste_and_submit() { return 1; }\n'
        f'deliver_messages "{resp}"\n',
    )
    assert res.returncode == 0, res.stderr
    assert not _marker(work).exists(), "failed paste must not touch the marker"


def test_paste_mode_flush_touches_marker(tmp_path):
    """Default mode (paste): full-text flush at the turn boundary → touch."""
    work = _make_workspace(tmp_path)
    resp = _resp(_msg(5)).replace('"', '\\"')
    res = _run(
        work,
        f'FAKE_TS=idle\nFAKE_CLEAN=1\n'
        f'deliver_messages "{resp}"\n',
    )
    assert res.returncode == 0, res.stderr
    assert _marker(work).exists(), "flushed message must touch the recycler marker"


def test_paste_mode_queued_does_not_touch_marker(tmp_path):
    """Paste mode, agent busy → message only queued → NO touch."""
    work = _make_workspace(tmp_path)
    resp = _resp(_msg(5)).replace('"', '\\"')
    res = _run(
        work,
        f'FAKE_TS=working\n'
        f'deliver_messages "{resp}"\n',
    )
    assert res.returncode == 0, res.stderr
    assert sorted(p.name for p in (work / "q").iterdir()) == ["5__T1.msg"]
    assert not _marker(work).exists(), "queueing alone is not activity"


def test_comments_delivery_touches_marker(tmp_path):
    """new_comments delivery also starts a turn → touch."""
    work = _make_workspace(tmp_path)
    resp = _comments_resp().replace('"', '\\"')
    res = _run(
        work,
        f'FAKE_TS=idle\nFAKE_CLEAN=1\n'
        f'deliver_comments "{resp}"\n',
    )
    assert res.returncode == 0, res.stderr
    assert _marker(work).exists(), "delivered comments must touch the recycler marker"


# ── Turn duration: protection only while the turn is really running ─────────

def test_working_chat_turn_touches_marker(tmp_path):
    """Running chat turn without a board task → marker is touched again.

    Covers turns > RECYCLER_IDLE_MIN and also turns that poll.sh
    did not start (sessions-chat input directly into the container)."""
    work = _make_workspace(tmp_path)
    res = _run(
        work,
        f'CURRENT_TASK_ID=""\n'
        f'FAKE_TS=working\n'
        f'protect_chat_turn_if_working\n',
    )
    assert res.returncode == 0, res.stderr
    assert _marker(work).exists(), "a running chat turn must refresh the marker"


def test_idle_agent_is_not_protected(tmp_path):
    """The recycler keeps its purpose: real idle → NO touch → recyclable."""
    work = _make_workspace(tmp_path)
    res = _run(
        work,
        f'CURRENT_TASK_ID=""\n'
        f'FAKE_TS=idle\n'
        f'protect_chat_turn_if_working\n',
    )
    assert res.returncode == 0, res.stderr
    assert not _marker(work).exists(), "an idle agent must stay recyclable"


def test_crashed_turn_is_not_protected(tmp_path):
    """Crashed turn → no touch: the recycler respawn IS the healing here."""
    work = _make_workspace(tmp_path)
    res = _run(
        work,
        f'CURRENT_TASK_ID=""\n'
        f'FAKE_TS=crashed\n'
        f'protect_chat_turn_if_working\n',
    )
    assert res.returncode == 0, res.stderr
    assert not _marker(work).exists(), "a crashed turn must not block recycling"


def test_active_board_task_leaves_protection_to_task_path(tmp_path):
    """Board task active → early return, no touch from the chat protection.

    The task path signals itself (TASK_LOCK_FILE + working touch in the
    poll loop) and thereby stays byte-identical to the behaviour before the fix."""
    work = _make_workspace(tmp_path)
    res = _run(
        work,
        f'CURRENT_TASK_ID="task-123"\n'
        f'FAKE_TS=working\n'
        f'protect_chat_turn_if_working\n',
    )
    assert res.returncode == 0, res.stderr
    assert not _marker(work).exists(), "task path must keep its own signalling"
