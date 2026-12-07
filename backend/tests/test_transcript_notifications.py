"""Background notifications of the CLI are interpreted, not printed.

The CLI pushes a message into the agent's session as soon as a
background operation ends — a subagent OR a background command:

    <task-notification>
    <task-id>ae172f74…</task-id>
    <tool-use-id>toolu_019o…</tool-use-id>
    <output-file>/tmp/claude-999/…/tasks/ae172f74….output</output-file>
    <status>completed</status>
    <summary>Agent "pruef-demo OS check" finished</summary>
    </task-notification>

The line carries the role ``user``. Uninterpreted it therefore appeared as a
MESSAGE OF THE OPERATOR in the chat — a wall of identifiers and host paths
that the operator never typed (finding on the live screen, 2026-08-22).

Measured over 400 transcripts: 77 such lines, always the same form;
``tool-use-id`` in 66 of 77, ``status``/``summary`` throughout.
"""

import json

from app.services.transcript_chat import parse_transcript_line


def _user(text: str, uuid: str = "u1") -> str:
    return json.dumps(
        {
            "type": "user",
            "uuid": uuid,
            "timestamp": "2026-08-22T10:00:00Z",
            "message": {"content": text},
        }
    )


NOTIFICATION = """<task-notification>
<task-id>ae172f74745a2d817</task-id>
<tool-use-id>toolu_019oNcj841wxTseqEuEzZcWm</tool-use-id>
<output-file>/tmp/claude-999/-home-agent/b852af42/tasks/ae172f74745a2d817.output</output-file>
<status>completed</status>
<summary>Agent "pruef-demo OS check" finished</summary>
</task-notification>"""


def test_a_notification_becomes_a_notification_not_a_user_message():
    evs = parse_transcript_line(_user(NOTIFICATION))

    assert [e["kind"] for e in evs] == ["notification"]
    ev = evs[0]
    assert ev["status"] == "completed"
    assert ev["summary"] == 'Agent "pruef-demo OS check" finished'
    assert ev["toolUseId"] == "toolu_019oNcj841wxTseqEuEzZcWm"
    assert ev["taskId"] == "ae172f74745a2d817"


def test_the_host_path_never_leaves_the_backend():
    """``output-file`` is a path on the operator's machine. It helps nobody
    in the UI and does not belong on the wire — the
    repo is public, screenshots end up in issues."""
    ev = parse_transcript_line(_user(NOTIFICATION))[0]

    assert "output-file" not in json.dumps(ev)
    assert "/tmp/" not in json.dumps(ev)
    assert "b852af42" not in json.dumps(ev)


def test_a_failed_background_command_keeps_its_verdict():
    """The same form also arises for background COMMANDS, not only for
    subagents — and a failure must remain recognisable as such."""
    text = (
        "<task-notification>\n<task-id>bj4bkuyb5</task-id>\n"
        "<status>failed</status>\n"
        '<summary>Background command "Check page state" failed with exit code 1</summary>\n'
        "</task-notification>"
    )

    ev = parse_transcript_line(_user(text))[0]

    assert ev["kind"] == "notification"
    assert ev["status"] == "failed"
    assert ev["toolUseId"] is None


def test_normal_user_text_is_untouched():
    """Counter-check — the detection must not fire on real messages,
    not even on those that TALK ABOUT background notifications."""
    evs = parse_transcript_line(_user("what does <task-notification> actually do in the chat?"))

    assert [e["kind"] for e in evs] == ["message"]
    assert evs[0]["role"] == "user"


def test_a_truncated_notification_is_not_swallowed():
    """Whoever has only the beginning is not a valid notification. Interpreting it as one
    would mean making operator text disappear — the more expensive
    of the two errors."""
    evs = parse_transcript_line(_user("<task-notification>\n<task-id>x</task-id>"))

    assert [e["kind"] for e in evs] == ["message"]
