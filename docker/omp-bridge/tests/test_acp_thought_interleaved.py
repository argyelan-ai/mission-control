#!/usr/bin/env python3
"""One thought stays ONE thinking block while background work interleaves
(operator finding 28.11.2026).

Live: an omp agent (ACP chat) had started three background subagents with
the ``task`` tool. In the next turn the model's short thought ("Just a light
acknowledgment. No tool calls needed.") reached the chat as TEN separate
thinking blocks, one per word. The bridge's transcript copy showed ten
assistant ``thinking`` lines, and between every two of them the mapper had
spent one or two more entry ids on volatile lines (the thought preview plus
a throttled ``acp-tool-output`` snapshot): the still-running ``task`` call
sent ``tool_call_update`` progress between the thought chunks, and the
mapper treated every ``tool_call_update`` as the end of the thought.

Contract:

* consecutive thought chunks are one thought until the model ANSWERS
  (``agent_message_chunk`` with text), CALLS a tool (``tool_call``) or
  PLANS — a ``tool_call_update`` (progress or result of an already running
  call), a bookkeeping update or a changed ``messageId`` does not end it;
* thought -> tool call -> thought stays two blocks (unchanged);
* the backend reader serves the merged thought as one ``thinking`` event.

FIXTURE below: the per-word update sequence of the live turn, rebuilt from
the bridge transcript (words, order, id gaps). The raw ACP wire of that turn
was not recorded; the interleaved update shapes are the real omp shapes of
rpc/acp-tool-live-diff-cost-18.10.1.ndjson.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))
import acp_chat_events  # noqa: E402
from test_acp_chat_events import as_history  # noqa: E402

WORDS = ["Just", " a", " light", " acknowledgment", ".", " No", " tool", " calls",
         " needed", "."]


def _thought(text: str, mid: str = "m-1") -> dict:
    return {"update": {"sessionUpdate": "agent_thought_chunk",
                       "content": {"type": "text", "text": text}, "messageId": mid}}


def _answer(text: str, mid: str = "m-2") -> dict:
    return {"update": {"sessionUpdate": "agent_message_chunk",
                       "content": {"type": "text", "text": text}, "messageId": mid}}


def _task_call(tid: str = "call_task_1") -> dict:
    return {"update": {"sessionUpdate": "tool_call", "toolCallId": tid,
                       "title": "task: three scouts", "kind": "other",
                       "status": "in_progress", "rawInput": {"agent": "scout"}}}


def _task_progress(n: int, tid: str = "call_task_1") -> dict:
    out = "".join(f"scout {i} working\n" for i in range(n + 1))
    return {"update": {"sessionUpdate": "tool_call_update", "toolCallId": tid,
                       "status": "in_progress",
                       "rawOutput": {"content": [{"type": "text", "text": out}], "details": {}},
                       "content": [{"type": "content", "content": {"type": "text", "text": out}}]}}


def _usage() -> dict:
    return {"update": {"sessionUpdate": "usage_update", "size": 200_000, "used": 9_400}}


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def per_word_fixture(*, new_message_id_per_chunk: bool = False) -> list[dict]:
    """The live turn: one thought word, then a progress note of the running
    background ``task`` call (and now and then a usage note), ten times;
    then the answer."""
    seq: list[dict] = []
    for i, word in enumerate(WORDS):
        seq.append(_thought(word, mid=f"m-{i}" if new_message_id_per_chunk else "m-1"))
        seq.append(_task_progress(i))
        if i % 3 == 0:
            seq.append(_usage())
    seq.append(_answer("Danke — die Ergebnisse kommen von selbst."))
    return seq


def _run(updates: list[dict], *, seed_task: bool = True) -> tuple[list[dict], list[str]]:
    final_text = next((u["update"]["content"]["text"] for u in reversed(updates)
                       if u["update"].get("sessionUpdate") == "agent_message_chunk"), "")
    clock = Clock()
    mapper = acp_chat_events.ACPEventMapper(clock=clock)
    entries: list[dict] = []
    if seed_task:
        # The task call was started in the PREVIOUS turn and still runs.
        mapper.map_update(_task_call(), stream=True)
        mapper.map_final_assistant_message("3 scouts are running.")
    for params in updates:
        clock.now += 0.15
        entries += mapper.map_update(params, stream=True)
    entries += mapper.map_final_assistant_message(final_text)
    permanent = [e for e in entries if not acp_chat_events.is_volatile(e)]
    return permanent, mapper.dump(permanent)


def _thinking_blocks(permanent: list[dict]) -> list[str]:
    return [
        e["message"]["content"][0]["thinking"]
        for e in permanent
        if e.get("type") == "message" and e["message"].get("content")
        and e["message"]["content"][0].get("type") == "thinking"
    ]


def test_per_word_thought_with_running_background_task_is_one_block():
    permanent, _ = _run(per_word_fixture())
    assert _thinking_blocks(permanent) == ["Just a light acknowledgment. No tool calls needed."]


def test_per_word_thought_with_a_new_message_id_per_chunk_is_one_block():
    permanent, _ = _run(per_word_fixture(new_message_id_per_chunk=True))
    assert _thinking_blocks(permanent) == ["Just a light acknowledgment. No tool calls needed."]


def test_a_background_result_mid_thought_does_not_split_it():
    done = {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "call_task_1",
                       "status": "completed",
                       "rawOutput": {"content": [{"type": "text", "text": "scout report"}]}}}
    permanent, _ = _run([_thought("Waiting for "), done, _thought("the scouts."),
                         _answer("Ok.")])
    assert _thinking_blocks(permanent) == ["Waiting for the scouts."]
    # The result still lands as its own line.
    assert any(e["message"].get("role") == "toolResult" for e in permanent
               if e.get("type") == "message")


def test_thought_tool_call_thought_stays_two_blocks():
    bash = {"update": {"sessionUpdate": "tool_call", "toolCallId": "t-2", "title": "$ ls",
                       "kind": "execute", "status": "pending", "rawInput": {"command": "ls"}}}
    permanent, _ = _run([_thought("First look."), bash, _thought("Now answer."),
                         _answer("Done.")], seed_task=False)
    assert _thinking_blocks(permanent) == ["First look.", "Now answer."]


def test_thought_answer_thought_stays_two_blocks():
    permanent, _ = _run([_thought("One."), _answer("Text."), _thought("Two.", mid="m-3"),
                         _answer("More.", mid="m-4")], seed_task=False)
    assert _thinking_blocks(permanent) == ["One.", "Two."]


def test_normal_turn_is_unchanged():
    permanent, _ = _run([_thought("User says thanks. "), _thought("Brief reply."),
                         _answer("Gern.")], seed_task=False)
    assert _thinking_blocks(permanent) == ["User says thanks. Brief reply."]
    texts = [c.get("text") for e in permanent if e.get("type") == "message"
             for c in e["message"]["content"] if c.get("type") == "text"]
    assert texts == ["Gern."]


def test_backend_history_serves_one_thinking_event(tmp_path):
    _, lines = _run(per_word_fixture())
    history = as_history(lines, tmp_path)
    kinds = [e["kind"] for e in history["events"]]
    assert kinds.count("thinking") == 1, kinds
    thinking = next(e for e in history["events"] if e["kind"] == "thinking")
    assert thinking["text"] == "Just a light acknowledgment. No tool calls needed."
    # The thought started at the first word: its duration spans the turn.
    assert thinking["durationMs"] > 1000, json.dumps(thinking)
