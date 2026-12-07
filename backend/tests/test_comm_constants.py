from app.comm_constants import (
    MESSAGE_TYPES, QUESTION_PRIORITIES, QUESTION_TARGETS,
    WAITING_TIMEOUT_SECONDS, SIDE_THREAD_ROUND_LIMIT, THREAD_KINDS,
)

def test_message_types_are_the_five_canonical():
    assert MESSAGE_TYPES == ("message", "question", "status", "decision", "system")

def test_question_priorities_match_task_priorities():
    assert QUESTION_PRIORITIES == ("low", "medium", "high", "critical")

def test_thread_kinds():
    # "chat": one anchored conversation per operator channel-root message
    # (thread-anchor fix 2026-08-05).
    # "group": multi-agent group chat — participation via group_members instead of
    # Thread.agent_id, delivery mention-filtered (ADR-075, 2026-08-20).
    # "session": a conversation between two principals across harnesses,
    # written only through POST /agent/comms/send (ADR-100, 2026-11-01).
    assert THREAD_KINDS == ("task", "side", "dm", "chat", "group", "session")

def test_waiting_timeout_two_hours():
    assert WAITING_TIMEOUT_SECONDS == 7200

def test_round_limit():
    assert SIDE_THREAD_ROUND_LIMIT == 10

def test_question_targets():
    assert QUESTION_TARGETS == ("mark", "boss", "agent")
