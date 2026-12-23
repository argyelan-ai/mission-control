#!/usr/bin/env python3
"""S1-R6 — "the model is not answering" is a card in the chat, not a reply.

Before S1-R6 a chat turn whose model endpoint was gone ended like this:
omp retried, gave up and sent its error line as ordinary TEXT
(``agent_message_chunk``) with the ACP stop reason ``refusal`` (omp's
pattern ``refus(al|ed)`` matches "ECONNREFUSED") or ``end_turn`` (for
"Unable to connect ..." without ECONNREFUSED). The chat daemon only looked
for ``stopReason == "error"``, which omp never sends here, so the operator
saw omp's error line as the agent's answer. A prompt that failed as a whole
("Internal error: Connection error.") became the card ``rpc_error``.

The reliable signal (plan review F2, live 20.10.2026): omp records every
failed turn in ITS OWN session file as an assistant line with
``stopReason: "error"`` and ``errorMessage``. Intermediate attempts carry
``retryRecovery.status`` ``superseded``/``recovered``; the final line has
none. An abort is ``stopReason: "aborted"`` ("Interrupted by user",
"Operation aborted").

Contract (docs/specs/chat-over-acp.md, "The model is not answering"):

1. omp's final line of the turn says ``error`` and its ``errorMessage``
   matches ``MODEL_UNREACHABLE_RE`` (the task path's pattern, #897, ONE
   source: ``model_errors.py``) -> ONE ``chat_error`` card
   ``model_unreachable``; ``detail`` = omp's line (at most 240 characters),
   ``data.retryText`` = the operator's whole text (S1-R5 rules: only the
   operator's own text, at most 8000 characters, never cut).
2. omp's error line is cut off the END of the reply text, the bubble shows
   what is left: nothing (no bubble) when the text was only omp's line, the
   model's own words when it wrote before. Live (omp 18.10.1, 13 of 13 MC
   copies): after retries omp's file says ``Retry budget exhausted after N
   retries: <line>`` while the ACP text carries only ``<line>`` — the
   attempt's own message — and in 3 of 13 it is glued onto the model's
   last sentence without a separator.
3. A prompt that fails with a matching error -> ``model_unreachable``,
   not ``rpc_error``.
4. An abort (omp's line ``aborted``) -> no card. An ``error`` line that
   merely says "aborted" is not an abort.
5. The engine stopped mid-request (omp's OWN error line: "stream timed
   out", "stream stalled", "socket connection was closed") -> the same
   card; never from the text alone and never in the task path.
   Any other ``error`` line (400, 401, 429, ...) -> the card
   ``provider_error``, by omp's field alone.
6. Only when omp's file gives no answer (missing, unreadable, no final
   line in time): the END of the text (300 characters) must match AND the
   ACP stop reason is ``refusal`` OR the reply has no ``usage`` at all
   (omp sends none for a turn without tokens — never "0 tokens"). The
   bubble is hidden only without ``usage`` and only when the card's
   ``detail`` holds the whole text — no word is ever lost.
7. omp's file is read from where it ended when the turn started: a line
   of an earlier turn never counts. omp's flush at the turn's end is not
   proven, so the read waits a moment for the final line.
"""
from __future__ import annotations

import ast
import json
import sys
import threading
import uuid
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import acp_chat  # noqa: E402
import acp_chat_events  # noqa: E402
import acp_client  # noqa: E402
from test_acp_chat import (  # noqa: E402
    SESSION_RESULT,
    FakeClient,
    assistant_texts,
    entries_of_type,
    make_session,
    read_lines,
)

#: omp's own wording, word for word as in #897's tests (test_model_wait.py)
#: and in omp's session files (live 20.10.2026).
ECONN_TEXT = "ECONNREFUSED: Unable to connect. Is the computer able to access the url?"
UNABLE_TEXT = "Unable to connect. Is the computer able to access the url?"
BUDGET_PREFIX = "Retry budget exhausted after 10 retries: "
BUDGET_TEXT = BUDGET_PREFIX + UNABLE_TEXT
BUDGET_ECONN = BUDGET_PREFIX + ECONN_TEXT
AUTH_TEXT = "401 Unauthorized: the API key was not accepted."

CARD_TEXT = ("The model is not answering — check the Runtimes page. "
             "Your message is not lost.")
NEUTRAL_CARD_TEXT = "The model is not answering — check the Runtimes page."

OPERATOR = "operator"
PROMPT = "Run the test suite and tell me what fails."
USAGE = {"inputTokens": 1200, "outputTokens": 85}
OMP_NAME = "2026-10-20T10-00-00-000Z_sid-1.jsonl"


def model_errors():
    """Imported per test: before S1-R6 the module does not exist, and the
    daemon tests must fail on what the chat shows, not on a collection
    error."""
    import model_errors as module  # noqa: PLC0415

    return module


# ── omp's own session file ──────────────────────────────────────────────────


def _line(message: dict) -> dict:
    return {"type": "message", "id": uuid.uuid4().hex[:8], "parentId": None,
            "timestamp": "2026-10-20T10:00:01.000Z", "message": message}


def omp_user(text: str) -> dict:
    return _line({"role": "user", "content": [{"type": "text", "text": text}]})


def omp_assistant(stop: str, *, error: str = "", retry: str = "",
                  content=None) -> dict:
    """An assistant line as omp 18.10.1 writes it (shape live 20.10.2026)."""
    message = {
        "role": "assistant", "content": content or [], "api": "openai-completions",
        "provider": "local", "model": "test-model",
        "usage": {"input": 0, "output": 0, "cacheRead": 0, "cacheWrite": 0,
                  "totalTokens": 0},
        "stopReason": stop, "timestamp": 1789504293692,
    }
    if error:
        message["errorMessage"] = error
    if retry:
        message["retryRecovery"] = {"kind": "auto-retry", "status": retry,
                                    "attempt": 1, "recovery": "plain"}
    return _line(message)


def omp_tool_use() -> dict:
    return omp_assistant("toolUse", content=[
        {"type": "toolCall", "id": "call-1", "name": "bash",
         "arguments": {"command": "make test"}}])


def omp_tool_result() -> dict:
    return _line({"role": "toolResult", "toolCallId": "call-1",
                  "content": [{"type": "text", "text": "3 passed"}]})


def omp_reply(text: str) -> dict:
    return omp_assistant("stop", content=[{"type": "text", "text": text}])


def omp_gave_up(inner: str, *, retries: int = 3, final: str = "") -> list[dict]:
    """omp 18.10.1 after retries, as in its files (live 20.10.2026): one
    ``superseded`` line per attempt with the attempt's own message, then
    the final line ``Retry budget exhausted after N retries: <inner>``. The
    ACP text of such a turn is ``inner`` — never the final line."""
    return ([omp_assistant("error", error=inner, retry="superseded") for _ in range(retries)]
            + [omp_assistant("error", error=final or BUDGET_PREFIX + inner)])


class OmpClient(FakeClient):
    """FakeClient plus omp's OWN session file next to MC's copy.

    Per turn (besides FakeClient's keys):
      "omp":      lines omp appends during the turn (after the user line)
      "omp_late": lines omp appends only AFTER the reply (the flush at the
                  turn's end is not proven), "late_s" seconds later
      "thoughts": agent_thought_chunk texts before the answer
      "silent":   omp writes nothing of this turn (not even its user line)
    """

    def __init__(self, sessions_dir: Path, **kw):
        super().__init__(session_result=SESSION_RESULT, **kw)
        sessions_dir.mkdir(parents=True, exist_ok=True)
        self.omp_file = sessions_dir / OMP_NAME
        self.omp_file.write_text(json.dumps(
            {"type": "session", "version": 3, "id": "sid-1",
             "timestamp": "2026-10-20T10:00:00.000Z", "cwd": "/work"}) + "\n")
        self.late_threads: list[threading.Thread] = []

    def append(self, lines) -> None:
        with open(self.omp_file, "a", encoding="utf-8") as fh:
            for line in lines:
                fh.write(json.dumps(line) + "\n")

    def prompt(self, session_id, text, timeout=600.0):
        turn = self.turns[0] if self.turns else {}
        if not turn.get("silent"):
            self.append([omp_user(text)] + list(turn.get("omp") or []))
        for thought in turn.get("thoughts") or []:
            self.fire({"sessionId": session_id, "update": {
                "sessionUpdate": "agent_thought_chunk", "messageId": "t1",
                "content": {"type": "text", "text": thought}}})
        late = turn.get("omp_late")
        try:
            return super().prompt(session_id, text, timeout=timeout)
        finally:
            if late:
                timer = threading.Timer(turn.get("late_s", 0.15), self.append, args=(late,))
                timer.start()
                self.late_threads.append(timer)


def run_turns(tmp_path: Path, turns: list, *, texts=None, origin=OPERATOR,
              omp_file=True) -> tuple[list[dict], "acp_chat.ChatSession"]:
    """One daemon, the given turns in order; the transcript MC wrote."""
    sessions = tmp_path / "sessions"
    client = OmpClient(sessions, turns=turns) if omp_file else FakeClient(
        session_result=SESSION_RESULT, turns=turns)
    sess = make_session(tmp_path, client)
    sess.start()
    for text in texts or [PROMPT] * len(turns):
        sess.prompt(text, origin=origin)
        assert sess.wait_idle(timeout=5)
    for timer in getattr(client, "late_threads", []):
        timer.join()
    lines = read_lines(sess.transcript_path)
    sess.close()
    return lines, sess


def run_turn(tmp_path: Path, turn: dict, **kw) -> tuple[list[dict], "acp_chat.ChatSession"]:
    return run_turns(tmp_path, [turn], **kw)


def cards(lines, code=None) -> list[dict]:
    out = entries_of_type(lines, "custom_message", acp_chat_events.CHAT_ERROR_CUSTOM_TYPE)
    if code is not None:
        out = [c for c in out if (c.get("data") or {}).get("code") == code]
    return out


def codes(lines) -> list[str]:
    return [(c.get("data") or {}).get("code") for c in cards(lines)]


def replies(lines) -> list[str]:
    """The reply bubbles (assistant text lines; thought lines have none)."""
    return [t for t in assistant_texts(lines) if t]


# ── 1–3. omp's error line is a card, not a reply ────────────────────────────


def test_1_econnrefused_line_is_a_card_not_a_reply(tmp_path):
    """The live shape (10 of 13 MC copies): the ACP text is the attempt's
    line, omp's final line wraps it in "Retry budget exhausted ..."."""
    lines, sess = run_turn(tmp_path, {
        "chunks": [ECONN_TEXT], "stopReason": "refusal",  # no usage: 0 tokens
        "omp": omp_gave_up(ECONN_TEXT),
    })
    assert replies(lines) == [], "omp's error line must not read as the agent's answer"
    assert codes(lines) == ["model_unreachable"]
    card = cards(lines)[0]
    assert card["content"] == CARD_TEXT
    assert card["data"]["detail"] == BUDGET_ECONN
    assert card["data"]["retryText"] == PROMPT
    assert sess.state()["lastError"]["code"] == "model_unreachable"


def test_1b_without_retries_the_text_is_omps_final_line_itself(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "chunks": [ECONN_TEXT], "stopReason": "refusal",
        "omp": [omp_assistant("error", error=ECONN_TEXT)],
    })
    assert replies(lines) == []
    assert codes(lines) == ["model_unreachable"]
    assert cards(lines)[0]["data"]["detail"] == ECONN_TEXT


def test_2_unable_to_connect_after_tools_is_a_card(tmp_path):
    """The case the token rule missed (F2, 64x live): no ECONNREFUSED, so
    omp ends ``end_turn``; the model worked first (tools, tokens)."""
    lines, _ = run_turn(tmp_path, {
        "chunks": [UNABLE_TEXT], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_tool_use(), omp_tool_result(), *omp_gave_up(UNABLE_TEXT)],
    })
    assert replies(lines) == []
    assert codes(lines) == ["model_unreachable"]
    assert cards(lines)[0]["data"]["detail"] == BUDGET_TEXT


def test_2b_an_empty_reply_with_omps_error_line_is_the_card_not_empty_turn(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "chunks": [], "stopReason": "end_turn",
        "omp": [omp_assistant("error", error=ECONN_TEXT)],
    })
    assert codes(lines) == ["model_unreachable"]


@pytest.mark.parametrize("acp_text", [UNABLE_TEXT, BUDGET_TEXT], ids=["inner-line", "whole-line"])
def test_3_retry_budget_line_is_a_card(tmp_path, acp_text):
    """omp's file: "Retry budget exhausted ...: <line>"; the ACP text: the
    inner line (live) — or, should omp ever send it, the whole line."""
    lines, _ = run_turn(tmp_path, {
        "chunks": [acp_text], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_tool_use(), omp_tool_result(), *omp_gave_up(UNABLE_TEXT)],
    })
    assert replies(lines) == []
    assert codes(lines) == ["model_unreachable"]
    assert cards(lines)[0]["data"]["detail"] == BUDGET_TEXT


def test_3c_another_wrapper_wording_the_retried_attempts_line_still_counts(tmp_path):
    """Not tied to omp's current prefix: the text that ends with the line of
    an attempt omp retried in this turn is omp's, whatever the final line
    wraps it in."""
    lines, _ = run_turn(tmp_path, {
        "chunks": [UNABLE_TEXT], "stopReason": "end_turn",
        "omp": omp_gave_up(UNABLE_TEXT, final="Gave up (10 attempts) - " + UNABLE_TEXT),
    })
    assert replies(lines) == []
    assert codes(lines) == ["model_unreachable"]


@pytest.mark.parametrize("retries", ["Retry budget exhausted after 10 retries: ",
                                     "retry budget exhausted after 1 retry:"])
def test_3e_omps_wrapper_alone_is_enough(retries):
    """Without the attempts' lines (not in what was read): omp's wrapper is
    taken off its final line, and what is left is the ACP text."""
    verdict = model_errors().classify_chat_turn(
        stop_reason="refusal", final_text=ECONN_TEXT,
        omp_line=omp_assistant("error", error=retries + ECONN_TEXT)["message"])
    assert verdict.kind == "model_unreachable"
    assert verdict.hide_reply and verdict.reply == ""


def test_3d_omps_line_glued_onto_the_models_words_is_cut_off(tmp_path):
    """Live (3 of 13 MC copies): the model wrote a sentence, then omp's line
    follows without a separator. The bubble keeps the model's words only;
    omp's line is in the card."""
    before = "Empty output - I check the CLI."
    lines, _ = run_turn(tmp_path, {
        "chunks": [before, UNABLE_TEXT], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_reply(before), omp_tool_use(), omp_tool_result(),
                *omp_gave_up(UNABLE_TEXT)],
    })
    assert replies(lines) == [before]
    assert codes(lines) == ["model_unreachable"]


def test_3b_the_detail_is_at_most_240_characters(tmp_path):
    long_error = BUDGET_TEXT + " " + ("x" * 400)
    lines, _ = run_turn(tmp_path, {
        "chunks": [long_error], "stopReason": "end_turn",
        "omp": [omp_assistant("error", error=long_error)],
    })
    detail = cards(lines, "model_unreachable")[0]["data"]["detail"]
    assert 0 < len(detail) <= 240
    assert detail.startswith("Retry budget exhausted"), "omp's line keeps its start"


# ── 4. a prompt that fails as a whole ───────────────────────────────────────


def test_4_prompt_connection_error_is_model_unreachable_not_rpc_error(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "raise": acp_client.ACPError("session/prompt failed: Internal error (Connection error.)"),
    }, omp_file=False)
    assert codes(lines) == ["model_unreachable"]
    card = cards(lines)[0]
    assert "Connection error." in card["data"]["detail"]
    assert card["data"]["retryText"] == PROMPT


def test_4b_any_other_prompt_failure_stays_rpc_error(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "raise": acp_client.ACPError("session/prompt failed: boom"),
    }, omp_file=False)
    assert codes(lines) == ["rpc_error"]


# ── 5–6. a real answer stays an answer ──────────────────────────────────────


LONG_ANSWER = ("The service log shows the cause in the last hour. " * 8
               + "The client got 'connection refused' because the port was "
                 "closed; I opened it again and the check passes.")
SHORT_ANSWER = "Connection refused on port 8080: the service was down, I restarted it."


@pytest.mark.parametrize("answer", [LONG_ANSWER, SHORT_ANSWER], ids=["long", "short"])
def test_5_a_real_answer_about_connection_refused_stays_a_reply(tmp_path, answer):
    lines, _ = run_turn(tmp_path, {
        "chunks": [answer], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_tool_use(), omp_tool_result(), omp_reply(answer)],
    })
    assert replies(lines) == [answer]
    assert codes(lines) == []


def test_6_a_real_reply_then_the_error_keeps_the_reply_and_adds_the_card(tmp_path):
    before = "I started the test run and read the first results."
    lines, _ = run_turn(tmp_path, {
        "chunks": [before, "\n\n" + ECONN_TEXT], "stopReason": "refusal", "usage": USAGE,
        "omp": [omp_reply(before), omp_tool_use(), omp_tool_result(),
                *omp_gave_up(ECONN_TEXT)],
    })
    assert replies(lines) == [before], "the model's own words stay, omp's line is the card"
    assert codes(lines) == ["model_unreachable"]


def test_6b_the_error_wording_inside_the_models_words_is_never_cut(tmp_path):
    """Only omp's line at the very END is cut: the same words earlier in the
    model's answer stay."""
    text = ("Before: " + UNABLE_TEXT + " That was yesterday's log.")
    lines, _ = run_turn(tmp_path, {
        "chunks": [text], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_tool_use(), omp_tool_result(), *omp_gave_up(UNABLE_TEXT)],
    })
    assert replies(lines) == [text]
    assert codes(lines) == ["model_unreachable"]


# ── 7–8. other errors and aborts ────────────────────────────────────────────


RAW = "\nraw-http-request=/tmp/box/.omp/profiles/mc-agent/logs/http-400-requests/17-x.json"


@pytest.mark.parametrize("line, detail", [
    ("400 The model says no. (type=invalid_request_error)" + RAW, "400 The model says no."),
    (AUTH_TEXT, AUTH_TEXT),
    ("429 Too many requests, slow down." + RAW, "429 Too many requests, slow down."),
    ("Retry budget exhausted after 10 retries: 429 Slow down.", "429 Slow down."),
    ("The template refused it, see /srv/engine/logs/today.txt for more", "The template refused it, see … for more"),
    ("raw-http-request=/tmp/x/y.json", "the provider gave no reason"),
])
def test_7_what_omp_calls_an_error_is_a_card_and_no_answer(tmp_path, line, detail):
    """By omp's own field, whatever the words are. No path, no raw request."""
    lines, sess = run_turn(tmp_path, {
        "chunks": [line], "stopReason": "end_turn", "omp": [omp_assistant("error", error=line)]})
    assert replies(lines) == [] and codes(lines) == ["provider_error"]
    assert cards(lines)[0]["data"]["detail"] == detail
    assert "raw-http-request" not in json.dumps(lines) and "/srv/" not in json.dumps(lines)
    assert cards(lines)[0]["data"]["retryText"] == PROMPT, "his own message can be sent again"


@pytest.mark.parametrize("line, code", [
    ("Unable to connect: The operation was aborted", "model_unreachable"),
    ("ECONNREFUSED (request aborted)", "model_unreachable"),
    ("stream timed out, request aborted after 600 s", "model_unreachable"),
    ("400 upstream aborted the request (type=server_error)" + RAW, "provider_error"),
    ("409 Transaction aborted by policy", "provider_error"),
    ("502 Bad reply: request was aborted by rule 7", "provider_error"),
    ("The operation was aborted.", None), ("Request aborted by user", None),
])
def test_7a_the_word_abort_alone_is_no_stop(tmp_path, line, code):
    lines, _ = run_turn(tmp_path, {
        "chunks": [line], "stopReason": "end_turn", "omp": [omp_assistant("error", error=line)]})
    assert codes(lines) == ([code] if code else []) and replies(lines) == ([] if code else [line])


@pytest.mark.parametrize("status, refusal", [
    (400, "request"), (401, "access"), (403, "access"), (429, "limit"), (402, "limit"), (500, None), (None, None), (True, None)])
def test_7a2_the_kind_of_refusal_comes_from_omps_status_field(tmp_path, status, refusal):
    """The words say 401 every time."""
    own = omp_assistant("error", error=AUTH_TEXT)
    own["message"]["errorStatus"] = status
    lines, _ = run_turn(tmp_path, {"chunks": [AUTH_TEXT], "stopReason": "end_turn", "omp": [own]})
    data = cards(lines)[0]["data"]
    assert data.get("refusal") == refusal and data.get("status") == (status if type(status) is int else None)


@pytest.mark.parametrize("text", [
    "key sk-proj-ABCDEF1234567890abcdef is wrong", "Bearer eyJhbGciOiJIUzI1NiJ9.abc.def refused",
    "OPENAI_API_KEY=abc123secret is wrong", '{"api_key": "abc123secret"}', "x-api-key: abc123secret",
    "http://user:abc123secret@10.0.0.5:8000/v1 said no", "see file:///home/agent/x/y.json", "C:\\Users\\agent\\x.json",
    "path=/home/agent/.omp/logs/x.json", "'/home/agent/x.json'", "raw-http-request: /home/agent/b.json", "request:/home/agent/logs/x.json"])
def test_7a3_no_secret_and_no_path(text):
    shown = model_errors().for_people("401 " + text)
    assert shown.startswith("401") and not any(
        w in shown for w in ("sk-proj", "eyJhb", "abc123secret", "home/agent", "Users")), shown


@pytest.mark.parametrize("text", ["see http://10.0.0.5:8000/v1/models", "either/or, 3/4 of it", "use a token or a key", "a/b"])
def test_7a4_what_is_neither_stays(text):
    assert model_errors().for_people(text) == text


def test_7a5_the_tokens_are_the_ones_the_backend_knows():
    """One pattern, two images."""
    import re

    path = ROOT.parents[1] / "backend" / "app" / "services" / "heads" / "redact.py"
    module = next(n for n in ast.parse(path.read_text()).body
                  if isinstance(n, ast.Assign) and ast.unparse(n.targets[0]) == "_BARE_TOKENS")
    assert model_errors()._BARE_TOKENS.pattern == ast.literal_eval(module.value.args[0])
    assert re.compile(model_errors()._BARE_TOKENS.pattern)


@pytest.mark.parametrize("chunks, live", [(["401 no" + RAW], []), (["ECONNREFUSED: Unable to connect"], []), (["All is well."], ["All is well."])])
def test_7a6_the_live_preview_waits_for_what_may_be_an_error_line(tmp_path, monkeypatch, chunks, live):
    seen, real = [], acp_chat_events.PreviewEventSink.write

    def write(self, rows):
        seen.extend(json.loads(x).get("content") for x in rows)
        return real(self, rows)

    monkeypatch.setattr(acp_chat_events.PreviewEventSink, "write", write)
    run_turn(tmp_path, {"chunks": chunks, "stopReason": "end_turn", "usage": USAGE,
                        "omp": [omp_assistant("stop" if live else "error", error="" if live else chunks[0])]})
    assert [x for x in seen if isinstance(x, str) and x] == live


@pytest.mark.parametrize("text, live", [
    ("404 is", None), ("404 is the number of our room. " * 6, "404 is the number of our room. " * 6),
    ("Look for raw-http-request in the log", None),
    ("x" * 200 + " raw-http-request=/tmp/box/1.json", "x" * 200 + "  "), ("All is well.", "All is well.")])
def test_7a8_a_true_answer_is_held_back_only_briefly(text, live):
    assert model_errors().live_text(text) == live


@pytest.mark.parametrize("text", ["a-" * 100_000, "a/" * 100_000, "token" * 50_000, "x.y" * 60_000])
def test_7a9_a_huge_error_text_is_cleaned_in_no_time(text):
    import time

    began = time.monotonic()
    assert len(model_errors().for_people(text)) <= model_errors().DETAIL_CHARS and time.monotonic() - began < 0.5


def test_7a7_an_attempt_that_omp_retried_is_not_the_end(tmp_path):
    """Its line stands there, the one of the answer comes a moment later."""
    lines, _ = run_turn(tmp_path, {
        "chunks": ["All done."], "stopReason": "end_turn", "usage": USAGE, "omp": [omp_assistant("error", error="429 slow down")]})
    assert codes(lines) == [] and replies(lines) == ["All done."]


def test_7b_the_models_own_words_before_the_error_stay(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "chunks": ["Half an answer.", AUTH_TEXT], "stopReason": "end_turn",
        "omp": [omp_assistant("error", error=AUTH_TEXT)]})
    assert replies(lines) == ["Half an answer."] and codes(lines) == ["provider_error"]


@pytest.mark.parametrize("text", [
    AUTH_TEXT, "The log says 429 Too many requests.", "It ends with raw-http-request=/tmp/a/b.json",
    "ECONNREFUSED means that nobody listens there."])
def test_7c_an_answer_about_errors_stays_an_answer(tmp_path, text):
    lines, _ = run_turn(tmp_path, {
        "chunks": [text], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_assistant("stop", content=[{"type": "text", "text": text}])]})
    assert replies(lines) == [text] and codes(lines) == []


def test_7d_an_ordinary_answer_waits_for_no_file(tmp_path, monkeypatch):
    waited = []
    monkeypatch.setattr(acp_chat.time, "sleep", waited.append)
    lines, _ = run_turn(tmp_path, {
        "chunks": ["All done."], "stopReason": "end_turn", "usage": USAGE}, omp_file=False)
    assert replies(lines) == ["All done."] and acp_chat.ChatSession._OMP_LINE_WAIT_S not in waited


@pytest.mark.parametrize("wording", ["Operation aborted", "Interrupted by user"])
def test_8_an_abort_is_no_card(tmp_path, wording):
    """The model failed a few times, then the turn was aborted: omp's FINAL
    line is the abort — no "model is not answering", and no empty-turn card
    either (an abort is a decision, like Stop)."""
    attempts = [omp_assistant("error", error=UNABLE_TEXT, retry="superseded")
                for _ in range(2)]
    lines, _ = run_turn(tmp_path, {
        "chunks": [], "stopReason": "end_turn",
        "omp": [*attempts, omp_assistant("aborted", error=wording)],
    })
    assert codes(lines) == []
    assert replies(lines) == []


def test_8c_an_error_line_that_says_aborted_is_not_an_abort(tmp_path):
    """Only omp's ``aborted`` line is an abort. An ``error`` line with the
    abort wording and no text is what it was before S1-R6: an empty turn
    the operator must see, not a silent end."""
    lines, _ = run_turn(tmp_path, {
        "chunks": [], "stopReason": "end_turn",
        "omp": [omp_assistant("error", error="Request was aborted.")],
    })
    assert codes(lines) == ["empty_turn"]


def test_8b_stop_pressed_is_no_card(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "chunks": ["Half an answer"], "stopReason": "cancelled",
        "omp": [omp_assistant("error", error=UNABLE_TEXT, retry="superseded"),
                omp_assistant("aborted", error="Interrupted by user")],
    })
    assert codes(lines) == []


# ── 9. without omp's file: the text rule, with "usage missing" ──────────────


def test_9_without_omps_file_a_turn_without_usage_is_the_card(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "chunks": [UNABLE_TEXT], "stopReason": "end_turn",  # usage missing
    }, omp_file=False)
    assert replies(lines) == []
    assert codes(lines) == ["model_unreachable"]
    assert cards(lines)[0]["data"]["detail"] == UNABLE_TEXT


def test_9b_without_omps_file_a_turn_with_tokens_stays_a_reply(tmp_path):
    """Tokens = the model spoke; its words are never hidden on a guess."""
    lines, _ = run_turn(tmp_path, {
        "chunks": [UNABLE_TEXT], "stopReason": "end_turn", "usage": USAGE,
    }, omp_file=False)
    assert replies(lines) == [UNABLE_TEXT]
    assert codes(lines) == []


def test_9c_without_omps_file_refusal_after_work_keeps_the_reply_and_adds_the_card(tmp_path):
    text = "I read the logs.\n\n" + ECONN_TEXT
    lines, _ = run_turn(tmp_path, {
        "chunks": [text], "stopReason": "refusal", "usage": USAGE,
    }, omp_file=False)
    assert replies(lines) == [text]
    assert codes(lines) == ["model_unreachable"]


def test_9e_without_omps_file_a_short_text_is_hidden_only_whole_in_the_card(tmp_path):
    """The text rule can misread a short reply without ``usage`` (Hermes'
    slash commands send none). Then the card's ``detail`` holds the whole
    text: hidden, never lost."""
    text = "I checked the proxy: the upstream returned 502 Bad Gateway."
    lines, _ = run_turn(tmp_path, {
        "chunks": [text], "stopReason": "end_turn",
    }, omp_file=False)
    assert replies(lines) == []
    assert cards(lines, "model_unreachable")[0]["data"]["detail"] == text


def test_9f_without_omps_file_a_text_longer_than_the_detail_keeps_its_bubble(tmp_path):
    text = ("Proxy check. " * 30) + "The upstream returned 502 Bad Gateway."
    lines, _ = run_turn(tmp_path, {
        "chunks": [text], "stopReason": "end_turn",
    }, omp_file=False)
    assert replies(lines) == [text], "the card cannot show it all: the words stay"
    assert codes(lines) == ["model_unreachable"]


def test_9g_without_omps_file_a_stopped_engine_is_never_read_from_the_text(tmp_path):
    """"stream timed out" counts only on omp's own error line: in a model's
    text it is far too common."""
    lines, _ = run_turn(tmp_path, {
        "chunks": ["OpenAI completions stream timed out while waiting for the first event"],
        "stopReason": "end_turn",
    }, omp_file=False)
    assert "model_unreachable" not in codes(lines)


def test_9d_without_omps_file_the_word_early_in_a_long_text_is_no_card(tmp_path):
    text = "ECONNREFUSED was in yesterday's log.\n" + ("Analysis. " * 60)
    lines, _ = run_turn(tmp_path, {
        "chunks": [text], "stopReason": "refusal",
    }, omp_file=False)
    assert codes(lines) == []


# ── 10. one source for the pattern ──────────────────────────────────────────


def test_10_one_source_for_the_pattern():
    import bridge  # noqa: PLC0415

    errors = model_errors()
    assert bridge.MODEL_UNREACHABLE_RE is errors.MODEL_UNREACHABLE_RE
    assert errors.UNREACHABLE_TAIL_CHARS == 300
    assert bridge._UNREACHABLE_TAIL_CHARS == errors.UNREACHABLE_TAIL_CHARS
    assert acp_chat.model_errors is errors
    # No second copy anywhere in the bridge code: a word only this pattern
    # has appears in exactly one module.
    holders = sorted(p.name for p in ROOT.glob("*.py")
                     if "ehostunreach" in p.read_text(encoding="utf-8"))
    assert holders == ["model_errors.py"], holders
    # The engine-stopped words are the chat's, on omp's own line only: the
    # task path's pattern stays #897's.
    assert not bridge.MODEL_UNREACHABLE_RE.search(STALL_TEXTS[0])
    assert not hasattr(bridge, "MODEL_STOPPED_RE")


# ── 11. parity with the task path (#897) ────────────────────────────────────


def _task_outcome(text="", stop="refusal", worked=False, error=None):
    import bridge  # noqa: PLC0415

    o = bridge.RunOutcome()
    o.saw_session = o.saw_agent_start = o.saw_agent_end = error is None
    if error is not None:
        o.saw_session = True
    o.final_stop_reason = stop if error is None else None
    o.final_text = text
    o.model_worked = worked
    o.error_message = error
    return o


def _finish_mentioning_the_word() -> str:
    """#897's template (test_model_wait.py), word for word."""
    import test_ack_on_first_activity as base  # noqa: PLC0415

    return "Fertig." + base._REFLECTION.replace(
        "Das Modell antwortete sofort und sauber.",  # lang-de-ok: German wire format / production text / test data
        "Der Fehler 'connection refused' im Log war alt und ist behoben.",  # lang-de-ok: German wire format / production text / test data
    )


_TALKING_END = ("Analysis. " * 40) + "The last request failed with connection refused."

#: #897's templates (tests/test_model_wait.py) with omp's own final line.
#: (name, task text, stop, worked, prompt error, omp line, task verdict, chat verdict)
PARITY = [
    ("econnrefused, refusal", ECONN_TEXT, "refusal", False, None,
     omp_assistant("error", error=ECONN_TEXT), True, True),
    ("retry budget after work, end_turn",
     "Ich pruefe die Dateien.\n\nRetry budget exhausted after 10 retries: " + ECONN_TEXT,
     "end_turn", True, None,
     omp_assistant("error", error="Retry budget exhausted after 10 retries: " + ECONN_TEXT),
     True, True),
    ("model worked, then econnrefused", "Ich lese den Code.\n" + ECONN_TEXT, "refusal",
     True, None, omp_assistant("error", error=ECONN_TEXT), True, True),
    ("unable to connect, end_turn", UNABLE_TEXT, "end_turn", True, None,
     omp_assistant("error", error=UNABLE_TEXT), True, True),
    # The live shape: the text carries the attempt's line, omp's final line
    # wraps it (10 of 13 MC copies).
    ("live: inner line, omp gave up", ECONN_TEXT, "refusal", False, None,
     omp_assistant("error", error=BUDGET_ECONN), True, True),
    ("live: words, then the inner line glued", "Ich lese den Code." + UNABLE_TEXT,
     "end_turn", True, None, omp_assistant("error", error=BUDGET_TEXT), True, True),
    ("prompt fails: connection error", "", "", False, "Internal error: Connection error.",
     None, True, True),
    ("real finish mentioning the word", _finish_mentioning_the_word(), "end_turn", True,
     None, omp_reply(_finish_mentioning_the_word()), False, False),
    ("the word early in a long turn",
     "Im Log stand ECONNREFUSED von gestern.\n" + ("Analyse. " * 120), "end_turn", True,
     None, omp_reply("Im Log stand ECONNREFUSED von gestern."), False, False),
    ("plain missing sentinel", "Ich habe angefangen.", "end_turn", True, None,
     omp_reply("Ich habe angefangen."), False, False),
    ("an auth error", AUTH_TEXT, "end_turn", False, None,
     omp_assistant("error", error=AUTH_TEXT), False, False),
    # Deliberate difference: the model's OWN answer ends talking about a
    # refused connection. The task path has no omp line to ask and reads
    # the text's end; the chat asks omp's line, which says the model
    # answered — a model's answer is never turned into a card.
    ("DIFFERENT: the model's own answer ends on the word", _TALKING_END, "end_turn", True,
     None, omp_reply(_TALKING_END), True, False),
    # Deliberate difference: the engine stopped mid-request. The chat has
    # omp's own error line and says so; the task path keeps its own
    # handling (a transient error, the completion contract, #897).
    ("DIFFERENT: the engine stopped mid-request",
     "OpenAI completions stream timed out while waiting for the first event", "end_turn",
     True, None,
     omp_assistant("error", error="OpenAI completions stream timed out while waiting for the first event"),
     False, True),
]


@pytest.mark.parametrize("row", PARITY, ids=[row[0] for row in PARITY])
def test_11_parity_with_the_task_path(row):
    import bridge  # noqa: PLC0415

    name, text, stop, worked, error, omp_line, task_says, chat_says = row
    task = bridge.classify_acp(_task_outcome(text, stop, worked, error)).reason == "model_unreachable"
    verdict = model_errors().classify_chat_turn(
        stop_reason=stop, final_text=text,
        error_text=error or "", usage=USAGE if worked else None,
        omp_line=omp_line["message"] if omp_line else None,
    )
    chat = verdict.kind == model_errors().MODEL_UNREACHABLE
    assert (task, chat) == (task_says, chat_says), name
    if not name.startswith("DIFFERENT"):
        assert task == chat, f"{name}: the chat and the task path disagree"


# ── 12. the engine stopped mid-request (omp's own line only) ────────────────


#: omp's words when the endpoint took the request but stopped answering
#: (live, final error lines with 0 output tokens, 19 in the files).
STALL_TEXTS = [
    "OpenAI completions stream timed out while waiting for the first event",
    "OpenAI completions stream stalled while waiting for the next event",
    "The socket connection was closed unexpectedly. For more information, "
    "pass `verbose: true` in the second argument to fetch()",
]


@pytest.mark.parametrize("stall", STALL_TEXTS, ids=["first-event", "stalled", "socket"])
def test_12_the_engine_stopped_mid_request_is_the_card(tmp_path, stall):
    lines, _ = run_turn(tmp_path, {
        "chunks": [stall], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_tool_use(), omp_tool_result(), *omp_gave_up(stall)],
    })
    assert replies(lines) == []
    assert codes(lines) == ["model_unreachable"]
    assert stall[:60] in cards(lines)[0]["data"]["detail"]


def test_12b_the_engine_stopped_after_the_models_words_keeps_them(tmp_path):
    before = "Now writing the single-file scene."
    lines, _ = run_turn(tmp_path, {
        "chunks": [before, STALL_TEXTS[1]], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_assistant("error", error=STALL_TEXTS[1])],
    })
    assert replies(lines) == [before]
    assert codes(lines) == ["model_unreachable"]


def test_12c_a_real_answer_about_a_timed_out_stream_stays_an_answer(tmp_path):
    answer = "The test failed: the stream timed out after 30 s, I raised the limit."
    lines, _ = run_turn(tmp_path, {
        "chunks": [answer], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_reply(answer)],
    })
    assert replies(lines) == [answer]
    assert codes(lines) == []


# ── 13–14. reading omp's file at the right place and time ───────────────────


def test_13_omps_line_written_just_after_the_reply_still_counts(tmp_path):
    """The flush at the turn's end is not proven: the read waits briefly."""
    lines, _ = run_turn(tmp_path, {
        "chunks": [UNABLE_TEXT], "stopReason": "end_turn", "usage": USAGE,
        "omp": [omp_tool_use(), omp_tool_result()],
        "omp_late": omp_gave_up(UNABLE_TEXT), "late_s": 0.15,
    })
    assert codes(lines) == ["model_unreachable"]
    assert replies(lines) == []


def test_14_an_earlier_turns_error_line_never_counts(tmp_path):
    """Turn 1 lost the model; turn 2 is a real answer whose final line omp
    has not written (yet). Turn 1's line must not make a second card."""
    lines, _ = run_turns(tmp_path, [
        {"chunks": [ECONN_TEXT], "stopReason": "refusal",
         "omp": [omp_assistant("error", error=ECONN_TEXT)]},
        {"chunks": [SHORT_ANSWER], "stopReason": "end_turn", "usage": USAGE, "omp": []},
    ], texts=["First question.", "Second question."])
    assert codes(lines) == ["model_unreachable"], "one card, for turn 1 only"
    assert replies(lines) == [SHORT_ANSWER]


def test_14b_nothing_of_this_turn_in_omps_file_is_not_the_earlier_turns_end(tmp_path):
    """omp has written nothing of turn 2 yet: what was in the file before
    the turn started is not read at all (the mark), so the earlier error
    line cannot answer for this turn; the text rule decides (tokens: no
    card)."""
    lines, _ = run_turns(tmp_path, [
        {"chunks": [ECONN_TEXT], "stopReason": "refusal",
         "omp": [omp_assistant("error", error=ECONN_TEXT)]},
        {"chunks": [SHORT_ANSWER], "stopReason": "end_turn", "usage": USAGE, "silent": True},
    ], texts=["First question.", "Second question."])
    assert codes(lines) == ["model_unreachable"], "one card, for turn 1 only"
    assert replies(lines) == [SHORT_ANSWER]


# ── 15. who wrote the text (S1-R5 rules for "Send again") ───────────────────


@pytest.mark.parametrize("origin", [None, "task", "nudge", "someone"])
def test_15_a_text_not_from_the_operator_gets_the_card_without_the_text(tmp_path, origin):
    lines, _ = run_turn(tmp_path, {
        "chunks": [ECONN_TEXT], "stopReason": "refusal",
        "omp": [omp_assistant("error", error=ECONN_TEXT)],
    }, origin=origin)
    card = cards(lines, "model_unreachable")[0]
    assert "retryText" not in card["data"]
    assert card["content"] == NEUTRAL_CARD_TEXT


def test_15b_a_text_over_8000_characters_is_never_offered_cut(tmp_path):
    text = "y" * 8001
    lines, _ = run_turns(tmp_path, [{
        "chunks": [ECONN_TEXT], "stopReason": "refusal",
        "omp": [omp_assistant("error", error=ECONN_TEXT)],
    }], texts=[text])
    card = cards(lines, "model_unreachable")[0]
    assert "retryText" not in card["data"]


# ── 16. an open thought is closed before the card (#902) ────────────────────


def test_16_an_open_thought_is_written_before_the_card(tmp_path):
    lines, _ = run_turn(tmp_path, {
        "thoughts": ["Checking whether the server is up."], "chunks": [],
        "stopReason": "end_turn",
        "omp": [omp_assistant("error", error=UNABLE_TEXT)],
    })
    kinds = []
    for line in lines:
        msg = line.get("message") or {}
        blocks = msg.get("content") or []
        if any(b.get("type") == "thinking" for b in blocks if isinstance(b, dict)):
            kinds.append("thinking")
        elif line.get("customType") == acp_chat_events.CHAT_ERROR_CUSTOM_TYPE:
            kinds.append(line["data"]["code"])
    assert kinds == ["thinking", "model_unreachable"]


# ── the parser of omp's lines ───────────────────────────────────────────────


def _raw(*entries) -> list[str]:
    return [json.dumps(e) for e in entries]


def test_17_the_final_line_is_the_last_assistant_line_that_ends_the_turn():
    errors = model_errors()
    final = errors.final_assistant_message(_raw(
        omp_user("q"), omp_assistant("error", error=UNABLE_TEXT, retry="superseded"),
        omp_assistant("error", error=BUDGET_TEXT)))
    assert final is not None and final["errorMessage"] == BUDGET_TEXT


@pytest.mark.parametrize("last", [
    omp_tool_use(),
    omp_assistant("error", error=UNABLE_TEXT, retry="superseded"),
    omp_assistant("error", error=UNABLE_TEXT, retry="recovered"),
    None,
], ids=["tool-use", "superseded", "recovered", "no-assistant-line"])
def test_17b_a_turn_that_has_not_ended_in_the_file_has_no_final_line(last):
    entries = [omp_user("q"), omp_tool_result()] + ([last] if last else [])
    assert model_errors().final_assistant_message(_raw(*entries)) is None


def test_17d_an_earlier_turns_final_line_before_this_turns_user_line_never_counts():
    """The mark is taken when the job is claimed; a final line of the turn
    before that omp wrote late can sit after it — this turn's user line
    follows it, so it is not this turn's end."""
    raw = _raw(omp_assistant("error", error=ECONN_TEXT), omp_user("the next question"))
    assert model_errors().final_assistant_message(raw) is None


def test_17e_the_turn_end_names_the_lines_of_the_attempts_omp_retried():
    errors = model_errors()
    end = errors.omp_turn_end(_raw(
        omp_assistant("error", error="an earlier turn", retry="superseded"),
        omp_user("q"), *omp_gave_up(UNABLE_TEXT, retries=2)))
    assert end is not None and end.message["errorMessage"] == BUDGET_TEXT
    assert end.retried == (UNABLE_TEXT, UNABLE_TEXT), "only this turn's attempts"


def test_17c_broken_and_half_written_lines_are_skipped():
    raw = _raw(omp_user("q"), omp_assistant("error", error=ECONN_TEXT))
    raw.insert(1, "{not json")
    raw.append('{"type": "message", "message": {"role": "assis')
    final = model_errors().final_assistant_message(raw)
    assert final is not None and final["errorMessage"] == ECONN_TEXT


def test_18_model_errors_is_standard_library_only():
    """The host's Python 3.9 loads it with acp_chat.py (Hermes)."""
    tree = ast.parse((ROOT / "model_errors.py").read_text(encoding="utf-8"))
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(a.name.split(".")[0] for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= {"__future__", "json", "re", "typing", "dataclasses"}, imported


# ── The copy that takes no writes ───────────────────────────────────────────


@pytest.mark.parametrize("room", [10 ** 6, 200])
def test_a_copy_that_takes_no_writes_goes_on_by_itself(tmp_path, monkeypatch, room):
    """No new line has to come for it, and a loss is said in the chat."""
    from test_acp_chat_interrupted import wait_for

    monkeypatch.setattr(acp_chat.ChatSession, "COPY_RETRY_S", 0.05)
    monkeypatch.setattr(acp_chat_events.ChatEventSink, "MAX_WAITING_BYTES", room)
    sess = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["The answer."], "usage": USAGE}]))
    sess.start()
    path = sess.transcript_path
    kept = path.read_bytes()
    path.unlink()
    path.mkdir()
    sess.prompt(PROMPT, origin=OPERATOR)
    assert sess.wait_idle(timeout=5)
    assert sess.state()["copy"]["problem"]["waiting"] > 0
    path.rmdir()
    path.write_bytes(kept)
    assert wait_for(lambda: "copy" not in sess.state())
    lines = read_lines(path)
    if room > 200:
        assert replies(lines) == ["The answer."] and codes(lines) == []
    else:
        assert codes(lines) == ["copy_incomplete"]
    sess.close()


# ── What the operator has to know before he sends again ─────────────────────


@pytest.mark.parametrize("ran", [True, False])
def test_the_card_says_that_steps_had_run(tmp_path, ran):
    sess = make_session(tmp_path, OmpClient(tmp_path / "sessions", turns=[{
        "chunks": [AUTH_TEXT], "stopReason": "end_turn", "omp": [omp_assistant("error", error=AUTH_TEXT)]}]))
    sess.start()
    client, real = sess._client, sess._client.prompt

    def prompt(*a, **kw):
        if ran:
            sess._on_event({"update": {"sessionUpdate": "tool_call", "toolCallId": "c1", "title": "x", "rawInput": {}}})
            assert json.loads(sess.state_file.read_text())["current"]["ran"] is True, "also for the card after a crash"
        return real(*a, **kw)

    client.prompt = prompt
    sess.prompt(PROMPT, origin=OPERATOR)
    assert sess.wait_idle(timeout=5)
    data = cards(read_lines(sess.transcript_path))[0]["data"]
    assert data["retryText"] == PROMPT and data.get("ran") is (True if ran else None)
    sess.close()


@pytest.mark.parametrize("report, waited, said", [
    ({"status": 429}, True, ["model_busy"]), ({"status": 500}, True, ["model_retry"]), ({}, True, ["model_retry"]),
    ({"status": 429}, False, []), ({"status": 429, "session": "a helper"}, True, [])])
def test_asking_the_model_again_is_said_once(tmp_path, monkeypatch, report, waited, said):
    """omp does that by itself, for minutes, and nothing of it is on ACP."""
    monkeypatch.setattr(acp_chat.ChatSession, "RETRY_SAID_AFTER_S", 0.0 if waited else 60.0)
    gate = threading.Event()
    sess = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["ok"], "gate": gate}]))
    sess.start()
    told = {"type": "retry", "session": sess._session_id, "attempt": 1, "max": 10} | report
    sess._on_report(told)  # no turn: nobody waits
    sess.prompt(PROMPT, origin=OPERATOR)
    for n in range(3):
        sess._on_report(told | {"attempt": n + 1})
    gate.set()
    assert sess.wait_idle(timeout=5)
    lines = read_lines(sess.transcript_path)
    assert [x["data"]["code"] for x in entries_of_type(lines, "custom_message", acp_chat_events.CHAT_NOTICE_CUSTOM_TYPE)] == said
    sess.close()


def test_what_the_model_was_writing_is_gone_when_it_is_asked_again(tmp_path):
    """And nothing a report says about it makes the journal a broken one."""
    gate = threading.Event()
    sess = make_session(tmp_path, FakeClient(session_result=SESSION_RESULT, turns=[{"chunks": ["ok"], "gate": gate}]), journal=True)
    sess.start()
    sess.prompt(PROMPT, origin=OPERATOR)
    about = {"session": sess._session_id, "run": "r1"}
    sess._on_report({"type": "message", "id": "u1", "role": "user", "text": PROMPT, **about})
    writes = {"type": "writing", "call": "c1", "tool": "write", "chars": 5, **about}
    now = lambda: sess._journal.map.prompt["writing"]  # noqa: E731
    for odd in ({"path": "a\ud83d"}, {"run": []}, {"chars": 10 ** 400}, {"call": "\ud83d"}):
        sess._on_report(json.loads(json.dumps(writes | odd)) if "chars" not in odd else writes | odd)
    assert sess._journal_status()["ok"] is True and now()["key"].endswith(":\ud83d")
    sess._on_report({"type": "retry", "attempt": 1, "session": "a helper's"})
    assert now() is not None, "a helper's model is asked again"
    sess._on_report({"type": "retry", "attempt": 1, "session": sess._session_id})
    assert now() is None
    gate.set()
    assert sess.wait_idle(timeout=5) and sess._journal_status()["ok"] is True
    sess.close()
