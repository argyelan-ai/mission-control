#!/usr/bin/env python3
"""Subtask 3/4 — tests for the ACP event -> ChatEvent mapping.

The unit under test is docker/omp-bridge/acp_chat_events.py (pure mapping)
plus its integration point bridge.run_acp_once(transcript_sink=...). The
backend half of the pipeline (omp_chat.OmpLineParser, read_history) is REAL:
every mapped line is fed through the actual parser the /sessions chat view
uses, so the tests assert the observable contract — what a browser consuming
GET /agents/{id}/chat/history and the SSE stream would render — not
implementation details.

Fixtures: rpc/acp-*.ndjson, golden transcripts captured from REAL omp 18.1.10
runs (same fixtures test_acp_replay.py replays against the live client).

Runs two ways:
  * pytest:      pytest test_acp_chat_events.py -v   (in docker/omp-bridge/tests/)
  * standalone:  python3 test_acp_chat_events.py
"""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
BACKEND = ROOT.parent.parent / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))
import acp_chat_events  # noqa: E402
from app.services.omp_chat import OmpLineParser, peek_entry_id  # noqa: E402
from app.services.transcript_chat import read_history  # noqa: E402
from app.services import transcript_adapters  # noqa: E402

RPC = ROOT / "rpc"
PERMISSION_FIXTURE = RPC / "acp-permission-tool.ndjson"
NORMAL_FIXTURE = RPC / "acp-normal-turn.ndjson"


# ── helpers ─────────────────────────────────────────────────────────────────


def load_fixture_updates(path: Path) -> list[dict]:
    """All `session/update` params dicts from a golden fixture."""
    updates = []
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        msg = json.loads(line)
        if msg.get("method") == "session/update":
            updates.append(msg["params"])
    return updates


def map_fixture(path: Path) -> tuple[acp_chat_events.ACPEventMapper, list[str]]:
    mapper = acp_chat_events.ACPEventMapper()
    lines: list[str] = []
    for params in load_fixture_updates(path):
        lines += mapper.dump(mapper.map_update(params))
    return mapper, lines


def parse_all(lines: list[str]) -> list[dict]:
    parser = OmpLineParser()
    events: list[dict] = []
    for line in lines:
        events += parser(line)
    return events


def as_history(lines: list[str], tmp: Path) -> dict:
    """Write mapped lines to a session file and read them back through the
    REAL read_history path (adapter = omp), like the chat history endpoint."""
    tdir = tmp / "omp-sessions" / "--workspace--"
    tdir.mkdir(parents=True)
    session = tdir / "2026-09-08T00-00-00-000Z_acptest0001.jsonl"
    session.write_text("\n".join(lines) + "\n", encoding="utf-8")

    agent = type("Agent", (), {})()
    agent.slug = "alpha"
    agent.agent_runtime = "cli-bridge"
    agent.harness = "omp"
    agent.sealed = False  # ADR-110 §7: every emit point needs a real seal state
    adapter = transcript_adapters.adapter_for(agent)

    import app.services.omp_chat as omp_chat

    original = omp_chat.resolve_transcript_dir
    omp_chat.resolve_transcript_dir = lambda a: tdir.parent
    try:
        history = read_history(session, adapter, limit=200)
    finally:
        omp_chat.resolve_transcript_dir = original
    return history


def chunk(text: str, words: list[str]) -> list[dict]:
    """agent_message_chunk params, one per word, same messageId — the shape
    the golden fixture shows for a real streamed sentence."""
    return [
        {
            "update": {
                "sessionUpdate": "agent_message_chunk",
                "content": {"type": "text", "text": w},
                "messageId": "msg-1",
            }
        }
        for w in words
    ]


# ── tests: word-wise streaming ──────────────────────────────────────────────


def test_message_chunks_stream_word_by_word():
    """Every chunk must grow the visible text — the acceptance criterion
    'wortweises Streaming'. Chunk N's full text must CONTAIN chunk N-1's."""
    mapper = acp_chat_events.ACPEventMapper()
    words = ["Anna", " ", "verkauft", " ", " heute", " ", "Software", "."]
    previous = ""
    for params in chunk("ignored", words):
        lines = mapper.dump(mapper.map_update(params))
        assert len(lines) == 1
        entry = json.loads(lines[0])
        assert entry["type"] == "message"
        assert entry["message"]["role"] == "assistant"
        text = entry["message"]["content"][0]["text"]
        assert text.startswith(previous), f"{text!r} lost prefix {previous!r}"
        previous = text
    assert previous == "Anna verkauft  heute Software."


def test_streamed_message_renders_as_assistant_chat_events():
    mapper, lines = map_fixture(NORMAL_FIXTURE)
    events = parse_all(lines)
    messages = [e for e in events if e["kind"] == "message" and e["role"] == "assistant"]
    assert messages, "streamed text must render as assistant messages"
    # The last event carries the complete streamed sentence.
    assert "hello golden fixture" in messages[-1]["text"]


def test_each_chunk_line_has_fresh_entry_id_for_dedup():
    """The tailer dedups on the top-level id — repeat ids would swallow the
    growing snapshots; the reducer replaces on equal ids. Fresh ids per flush
    keep every growth step visible."""
    mapper = acp_chat_events.ACPEventMapper()
    ids = []
    for params in chunk("", ["a", "b", "c"]):
        (line,) = mapper.dump(mapper.map_update(params))
        ids.append(peek_entry_id(line))
    assert len(set(ids)) == 3
    assert all(i.startswith("acp") for i in ids)


# ── tests: tool call -> tool card + result ─────────────────────────────────


def test_tool_call_seeds_card_and_update_sets_result():
    mapper, lines = map_fixture(PERMISSION_FIXTURE)
    events = parse_all(lines)
    tool_events = [e for e in events if e["kind"] == "tool"]
    assert tool_events, "tool_call must produce a tool card"
    card = tool_events[0]
    assert card["title"].startswith("$ echo")
    assert card["toolUseId"] == "chatcmpl-tool-9d5637e4d16bf556"

    # The toolResult line merges onto the card via toolUseId (what
    # read_history does for the history page and the tailer for live events).
    results = [e for e in events if e["kind"] == "_tool_result"]
    assert results, "completed tool_call_update must produce a result"
    merged = dict(card)
    from app.services.transcript_chat import _merge_tool_result

    _merge_tool_result(merged, results[0])
    assert "fixture-proof" in merged["result"]
    assert merged["status"] == "done"


def test_failed_tool_call_marks_error():
    mapper = acp_chat_events.ACPEventMapper()
    mapper.map_update(
        {"update": {"sessionUpdate": "tool_call", "toolCallId": "t1",
                    "title": "$ boom", "kind": "execute", "rawInput": {"command": "boom"}}}
    )
    lines = mapper.dump(mapper.map_update(
        {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1",
                    "status": "failed",
                    "rawOutput": {"content": [{"type": "text", "text": "exit 1"}]}}}
    ))
    events = parse_all(lines)
    results = [e for e in events if e["kind"] == "_tool_result"]
    assert results and results[0]["is_error"] is True


def test_interim_update_produces_no_result_line():
    """in_progress updates must not spam result lines into the TRANSCRIPT —
    the card exists, a permanent line per snapshot would grow the file and
    settle the card early. Since chat package P1 the running output travels
    as ONE volatile ``acp-tool-output`` line (preview channel only): nothing
    permanent, and the backend parser never turns it into a timeline row."""
    mapper = acp_chat_events.ACPEventMapper()
    mapper.map_update(
        {"update": {"sessionUpdate": "tool_call", "toolCallId": "t1",
                    "title": "$ work", "kind": "execute", "rawInput": {}}}
    )
    entries = mapper.map_update(
        {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1",
                    "status": "in_progress",
                    "rawOutput": {"content": [{"type": "text", "text": "partial"}]}}}
    )
    assert [e.get("customType") for e in entries] == [acp_chat_events.TOOL_OUTPUT_CUSTOM_TYPE]
    assert all(acp_chat_events.is_volatile(e) for e in entries)
    timeline = [ev for ev in parse_all(mapper.dump(entries))
                if ev["kind"] in ("message", "tool", "thinking")]
    assert timeline == []


def test_update_without_seed_is_fail_closed():
    """A settled update for an unknown toolCallId must not invent a card."""
    mapper = acp_chat_events.ACPEventMapper()
    lines = mapper.dump(mapper.map_update(
        {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "ghost",
                    "status": "completed", "rawOutput": {"content": []}}}
    ))
    assert parse_all(lines) == []


# ── tests: permission request visibility ───────────────────────────────────


def test_permission_request_and_decision_visible():
    mapper = acp_chat_events.ACPEventMapper()
    params = {
        "toolCall": {"toolCallId": "t9", "title": "rm -rf /tmp/x", "kind": "execute"},
        "options": [
            {"optionId": "allow_once", "name": "Allow once"},
            {"optionId": "reject_once", "name": "Reject"},
        ],
    }
    lines = mapper.dump(mapper.map_permission_request(params))
    lines += mapper.dump(mapper.map_permission_outcome(params, "allow_once"))
    events = parse_all(lines)
    messages = [e for e in events if e["kind"] == "message"]
    assert len(messages) == 2
    # teammate role — the operator did not type this, and the chat must not
    # attribute it to them (same rule as omp's file mentions).
    assert all(m["role"] == "teammate" for m in messages)
    assert "rm -rf /tmp/x" in messages[0]["text"]
    assert "allow_once" in messages[1]["text"]


def test_auto_approved_permission_is_written_but_not_displayed():
    """`yolo`: nobody is actually being asked, so the request/decision pair
    must not crowd the chat between every tool call (task 663f70fb) — but it
    still has to reach the transcript file (`auto_approved=True` -> `display:
    False`, the same gate `omp_chat._parse_custom_message` already honours
    for `acp-preview`/silent notices, not a dropped entry)."""
    mapper = acp_chat_events.ACPEventMapper()
    params = {
        "toolCall": {"toolCallId": "t9", "title": "rm -rf /tmp/x", "kind": "execute"},
        "options": [{"optionId": "allow_once", "name": "Allow once"}],
    }
    lines = mapper.dump(mapper.map_permission_request(params, auto_approved=True))
    lines += mapper.dump(mapper.map_permission_outcome(params, "allow_always", auto_approved=True))
    joined = "\n".join(lines)
    # written to the transcript file...
    assert "acp-permission" in joined
    assert "rm -rf /tmp/x" in joined
    # ...but the reader the chat view uses renders nothing for it.
    assert parse_all(lines) == []


def test_bridge_run_transcribes_permission_roundtrip(tmp_path):
    """Integration: run_acp_once with a sink must write request + decision
    lines when a permission request crosses the wire, plus the streamed
    chat events (chunks/tool/usage) from the same run."""
    import time as _time

    import bridge
    from test_acp_adapter import InProcessFake

    writes: list[str] = []
    fake = InProcessFake(PERMISSION_FIXTURE, [])
    try:
        outcome = bridge.run_acp_once(
            "mach was",
            cwd=str(HERE),
            model="m",
            max_time=10,
            permission_policy="yolo",
            task_id="T1",
            client_factory=lambda: fake.client,
            ask_fn=lambda task_id, question: "yes",
            transcript_sink=writes.extend,
        )
        assert outcome.final_stop_reason == "end_turn"
        # The reader thread delivers the replayed session/updates
        # asynchronously — give it the same courtesy the other adapter
        # tests' wait_until uses.
        deadline = _time.time() + 5
        while _time.time() < deadline and not any("toolCall" in w for w in writes):
            _time.sleep(0.05)
    finally:
        fake.close()
    joined = "\n".join(writes)
    assert "acp-permission" in joined
    # yolo policy allows execute kind always — decision line says so
    assert "allow_always" in joined
    # the run's own chat events streamed too
    assert '"type": "toolCall"' in joined or '"type":"toolCall"' in joined
    assert "fixture-proof" in joined


def test_usage_update_stamps_context_window():
    """Review #465 mid 3 (Option b): usage rides ONLY on the final assistant
    message (never per chunk — 0/0 garbage fed the token counter #393).
    The window from usage_update lands in that final line's usage dict."""
    mapper = acp_chat_events.ACPEventMapper()
    mapper.map_update({"update": {"sessionUpdate": "usage_update", "size": 500000, "used": 17395}})
    chunk_lines = mapper.dump(mapper.map_update(
        {"update": {"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "x"}, "messageId": "m"}}
    ))
    chunk_events = parse_all(chunk_lines)
    assert not [e for e in chunk_events if e["kind"] == "usage"], \
        "chunks must never carry usage (0/0 garbage)"
    final_lines = mapper.dump(mapper.map_final_assistant_message("done"))
    events = parse_all(final_lines)
    usage = [e for e in events if e["kind"] == "usage"]
    assert usage, "final message must surface a usage event"
    raw = json.loads(final_lines[-1])
    assert raw["message"]["usage"]["contextWindow"] == 500000
    assert raw["message"]["usage"]["usedTokens"] == 17395


# ── tests: usage ────────────────────────────────────────────────────────────


def test_prompt_result_usage_flows_into_usage_event():
    mapper = acp_chat_events.ACPEventMapper()
    mapper.set_prompt_usage({"inputTokens": 34876, "outputTokens": 57})
    lines = mapper.dump(mapper.map_final_assistant_message("done"))
    usage = [e for e in parse_all(lines) if e["kind"] == "usage"]
    assert usage and usage[0]["inputTokens"] == 34876 and usage[0]["outputTokens"] == 57


def test_prompt_result_cache_tokens_reach_the_cache_hit_rate():
    """omp's ACP `session/prompt` result carries `cachedReadTokens`/
    `cachedWriteTokens` (verified: agent_client_protocol 0.9.0's acp/schema.py
    `Usage` model — the ACP spec's own field names, UNSTABLE but real). The
    mapper used to hard-code cacheRead/cacheWrite to 0 (#464 mid), so the
    chat's context panel never showed a cache hit rate for an omp ACP agent
    even though the provider was serving most tokens from cache.

    This also exercises the case that matters: `usage_update` ALSO landed
    (contextWindow/usedTokens known — the normal ACP shape), which is the
    condition under which `components` gets nulled out for the window-
    breakdown view (omp_chat.py `has_fill_truth`). The hit rate is a
    per-TURN ratio, not a window breakdown, and must survive that."""
    mapper = acp_chat_events.ACPEventMapper()
    mapper.map_update({"update": {"sessionUpdate": "usage_update", "size": 500000, "used": 17395}})
    mapper.set_prompt_usage(
        {
            "inputTokens": 1200,
            "outputTokens": 44,
            # omp's real identity (acp-agent.ts #buildTurnUsage over
            # openai-shared.ts calculateOpenAIUsageAccounting, v18.10.1):
            # input EXCLUDES the cache, total = input + output + cacheRead +
            # cacheWrite. This fixture used to say 1244 (= input + output),
            # which is the shape of a harness whose input INCLUDES the cache
            # — see test_hermes_inclusive_input_counts_the_cache_once.
            "totalTokens": 1200 + 44 + 1000 + 50,
            "cachedReadTokens": 1000,
            "cachedWriteTokens": 50,
        }
    )
    lines = mapper.dump(mapper.map_final_assistant_message("done"))
    usage = [e for e in parse_all(lines) if e["kind"] == "usage"][0]
    expected_rate = 1000 / (1000 + 1200)
    assert usage.get("cacheHitRate") is not None, (
        "no fake 0% — but no hit rate at all reached the chat event either"
    )
    assert abs(usage["cacheHitRate"] - expected_rate) < 1e-3


def _usage_after(prompt_usage: dict) -> tuple[dict, dict]:
    """(the transcript's message.usage block, the parsed usage event)."""
    mapper = acp_chat_events.ACPEventMapper()
    mapper.map_update({"update": {"sessionUpdate": "usage_update", "size": 1048576, "used": 17500}})
    mapper.set_prompt_usage(prompt_usage)
    lines = mapper.dump(mapper.map_final_assistant_message("done"))
    block = next(
        json.loads(line)["message"]["usage"]
        for line in lines
        if json.loads(line).get("message", {}).get("usage")
    )
    event = [e for e in parse_all(lines) if e["kind"] == "usage"][0]
    return block, event


def test_hermes_inclusive_input_counts_the_cache_once():
    """Hermes' ACP usage (acp_adapter/server.py, Hermes Agent 0.18.0):
    inputTokens = prompt_tokens = uncached + cacheRead + cacheWrite
    (agent/usage_pricing.py CanonicalUsage.prompt_tokens), totalTokens =
    prompt + output. Live 22.10.2026: 63,710 uncached + 256,000 cached =
    319,710 reported as input; the panel computed 256000/(319710+256000) =
    44 % where the truth is 256000/319710 = 80 %. The mapper normalises such
    input to omp's convention (uncached only) so every reader is right."""
    block, event = _usage_after(
        {
            "inputTokens": 319_710,
            "outputTokens": 1_234,
            "totalTokens": 319_710 + 1_234,
            "cachedReadTokens": 256_000,
        }
    )
    assert block["input"] == 63_710
    assert block["cacheRead"] == 256_000
    assert event["cacheHitRate"] == 0.8007
    assert round(event["cacheHitRate"], 2) == 0.80


def test_omp_exclusive_input_stays_exact():
    """omp's numbers already exclude the cache — untouched, to the token."""
    block, event = _usage_after(
        {
            "inputTokens": 63_710,
            "outputTokens": 1_234,
            "totalTokens": 63_710 + 1_234 + 256_000,
            "cachedReadTokens": 256_000,
        }
    )
    assert block["input"] == 63_710
    assert event["cacheHitRate"] == round(256_000 / (256_000 + 63_710), 4)


def test_inclusive_input_also_subtracts_cache_writes():
    block, _ = _usage_after(
        {
            "inputTokens": 10_000,
            "outputTokens": 10,
            "totalTokens": 10_010,
            "cachedReadTokens": 6_000,
            "cachedWriteTokens": 1_000,
        }
    )
    assert block["input"] == 3_000


@pytest.mark.parametrize(
    "usage",
    [
        # no total at all (older harness): no basis to decide -> as reported
        {"inputTokens": 319_710, "outputTokens": 1, "cachedReadTokens": 256_000},
        # nothing cached: both conventions agree, nothing to correct
        {"inputTokens": 5_000, "outputTokens": 1, "totalTokens": 5_001},
        # input smaller than the cache cannot contain it
        {"inputTokens": 100, "outputTokens": 1, "totalTokens": 101, "cachedReadTokens": 500},
    ],
)
def test_ambiguous_usage_is_left_as_reported(usage):
    block, _ = _usage_after(usage)
    assert block["input"] == usage["inputTokens"]


# ── tests: user prompt + sink file layout ──────────────────────────────────


def test_user_prompt_renders_as_user_message():
    mapper = acp_chat_events.ACPEventMapper()
    lines = mapper.dump(mapper.map_user_prompt("mach was"))
    events = parse_all(lines)
    assert events == [
        {
            "kind": "message",
            "uuid": events[0]["uuid"],
            "ts": events[0]["ts"],
            "role": "user",
            "text": "mach was",
            "model": None,
            "sidechain": False,
        }
    ]


def test_sink_writes_session_file_in_omp_layout(tmp_path):
    agent_dir = tmp_path / "agent"
    directory = acp_chat_events.session_dir(
        agent_dir_env=str(agent_dir), cwd="/workspace/foo"
    )
    assert directory is not None
    assert directory.name == "--workspace-foo--"
    sink = acp_chat_events.ChatEventSink(directory, "sess-1")
    assert sink.path is not None and sink.path.name.endswith("_sess-1.jsonl")
    # MC's copy sits in <folder>/.mc/, never next to omp's file (S1-R3).
    assert sink.path.parent == directory / acp_chat_events.MC_SINK_DIRNAME
    sink.write(['{"type":"message","id":"acp00001"}'])
    content = sink.path.read_text(encoding="utf-8").splitlines()
    assert len(content) == 2  # session header + one event
    assert json.loads(content[0])["type"] == "session"


def test_sink_header_names_the_task_only_for_a_task_run(tmp_path):
    task_run = acp_chat_events.ChatEventSink(tmp_path, "sess-task", task_id="0f0e0d0c-0000-4000-8000-000000000001")
    chat = acp_chat_events.ChatEventSink(tmp_path, "sess-chat")
    task_header = json.loads(task_run.path.read_text(encoding="utf-8").splitlines()[0])
    chat_header = json.loads(chat.path.read_text(encoding="utf-8").splitlines()[0])
    assert task_header["taskId"] == "0f0e0d0c-0000-4000-8000-000000000001"
    assert "taskId" not in chat_header


def test_sink_degrades_to_noop_on_unwritable_dir(tmp_path):
    # A FILE where the agent dir should be -> mkdir fails -> None (fail closed)
    (tmp_path / "nope").touch()
    directory = acp_chat_events.session_dir(agent_dir_env=str(tmp_path / "nope"), cwd="/w")
    assert directory is None
    sink = acp_chat_events.ChatEventSink(None, "s")
    assert sink.path is None
    sink.write(["{}"])  # must not raise


def _texts(path):
    return [json.loads(x)["x"] for x in path.read_text().splitlines()[1:]]


def _line(x):
    return json.dumps({"x": x})


def test_one_failed_write_is_not_the_end_of_the_copy(tmp_path, monkeypatch, capsys):
    """It took one, and the chat stood still until the next restart."""
    sink = acp_chat_events.ChatEventSink(tmp_path, "s")
    sink.write([_line(1)])
    real, full = os.write, [True]

    def write(fd, data):
        if full[0]:
            real(fd, data[:5])  # the disk takes a piece, and then no more
            raise OSError(28, "No space left on device")
        return real(fd, data)

    monkeypatch.setattr(acp_chat_events.os, "write", write)
    for n in (2, 3):
        sink.write([_line(n)])
    assert _texts(sink.path) == [1] and sink.path.read_bytes().endswith(b"\n"), "no half line stays"
    assert (sink.problem["waiting"], sink.problem["lost"]) == (2, 0)
    full[0] = False
    assert sink.retry() and _texts(sink.path) == [1, 2, 3] and sink.problem is None
    sink.write([_line(4)])
    assert _texts(sink.path) == [1, 2, 3, 4]
    assert capsys.readouterr().err.count("takes no writes") == 1, "said once, not with every line"


def test_half_a_line_that_could_not_be_taken_back_breaks_only_itself(tmp_path, monkeypatch):
    sink = acp_chat_events.ChatEventSink(tmp_path, "s")
    real = os.write

    def write(fd, data):
        real(fd, data[:5])
        raise OSError(5, "Input/output error")

    with monkeypatch.context() as m:
        m.setattr(acp_chat_events.os, "write", write)
        m.setattr(acp_chat_events.os, "ftruncate", lambda *_a: (_ for _ in ()).throw(OSError(5, "x")))
        sink.write([_line(1)])
    assert sink.retry()
    rows = sink.path.read_text().splitlines()
    assert len(rows) == 3 and json.loads(rows[2]) == {"x": 1}


def test_what_could_not_be_taken_back_is_not_written_twice(tmp_path, monkeypatch):
    """Whole lines had got through before the disk was full."""
    sink = acp_chat_events.ChatEventSink(tmp_path, "s")
    real, room = os.write, [25]

    def write(fd, data):
        n = min(len(data), room[0])
        if not n:
            raise OSError(28, "No space left on device")
        room[0] -= n
        return real(fd, data[:n])

    with monkeypatch.context() as m:
        m.setattr(acp_chat_events.os, "write", write)
        m.setattr(acp_chat_events.os, "ftruncate", lambda *_a: (_ for _ in ()).throw(OSError(5, "x")))
        sink.write([_line(n) for n in range(6)])
    assert sink.retry()
    good = []
    for raw in sink.path.read_text().splitlines()[1:]:
        try:
            good.append(json.loads(raw)["x"])
        except ValueError:
            pass
    assert good == list(range(6))


def test_a_copy_that_was_taken_away_begins_with_its_header_again(tmp_path):
    sink = acp_chat_events.ChatEventSink(tmp_path, "s")
    sink.path.unlink()
    sink.write([_line(1), json.dumps({"x": "half a pair \ud83d"}, ensure_ascii=False)])
    assert acp_chat_events.is_mc_sink(sink.path) and _texts(sink.path) == [1, "half a pair \ud83d"]


def test_what_waits_has_a_limit_and_the_loss_is_counted(tmp_path, monkeypatch):
    monkeypatch.setattr(acp_chat_events.ChatEventSink, "MAX_WAITING_BYTES", 40)
    sink = acp_chat_events.ChatEventSink(tmp_path, "s")
    path = sink.path
    kept = path.read_bytes()
    path.unlink()
    path.mkdir()  # nobody can write a folder
    for n in range(10):
        sink.write([_line(n)])
    assert sink.lost == 6 and sink.problem["waiting"] == 4
    path.rmdir()
    path.write_bytes(kept)
    sink.write([_line(10)])
    assert _texts(path) == [7, 8, 9, 10] and sink.lost == 7


def test_session_dir_follows_omp_profile_not_pi_dir(tmp_path, monkeypatch):
    # Live finding 14.09.2026: with OMP_PROFILE set, omp itself keeps its agent
    # dir under $OMP_HOME/profiles/<profile>/agent — the path the compose bind
    # mount exposes to the backend. PI_CODING_AGENT_DIR still points at the
    # profile-less $OMP_HOME/agent, and a sessions tree written there is
    # invisible on the host (no acp-chat-state.json ever reached the backend,
    # effort switch answered 409 input_not_supported).
    monkeypatch.setenv("OMP_HOME", str(tmp_path / "omp"))
    monkeypatch.setenv("OMP_PROFILE", "mc-agent")
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "omp" / "agent"))
    directory = acp_chat_events.session_dir(cwd="/workspace")
    assert directory is not None
    assert directory == tmp_path / "omp" / "profiles" / "mc-agent" / "agent" / "sessions" / "--workspace--"
    assert not (tmp_path / "omp" / "agent").exists()


def test_session_dir_without_profile_keeps_pi_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("OMP_HOME", str(tmp_path / "omp"))
    monkeypatch.delenv("OMP_PROFILE", raising=False)
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "pi"))
    directory = acp_chat_events.session_dir(cwd="/workspace")
    assert directory == tmp_path / "pi" / "sessions" / "--workspace--"


def test_session_dir_explicit_agent_dir_beats_profile(tmp_path, monkeypatch):
    # The keyword argument is the caller's explicit choice (tests, replay
    # tooling) and must not be overridden by whatever profile the env names.
    monkeypatch.setenv("OMP_HOME", str(tmp_path / "omp"))
    monkeypatch.setenv("OMP_PROFILE", "mc-agent")
    directory = acp_chat_events.session_dir(agent_dir_env=str(tmp_path / "explicit"), cwd="/w")
    assert directory == tmp_path / "explicit" / "sessions" / "--w--"


def test_history_roundtrip_through_read_history(tmp_path):
    """The full backend path: mapped lines on disk -> read_history -> events
    a browser would render, tool result merged onto its card."""
    mapper = acp_chat_events.ACPEventMapper()
    lines = mapper.dump(mapper.map_user_prompt("task"))
    lines += mapper.dump(mapper.map_update(
        {"update": {"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Starting"}, "messageId": "m1"}}))
    lines += mapper.dump(mapper.map_update(
        {"update": {"sessionUpdate": "tool_call", "toolCallId": "t1",
                    "title": "$ echo proof", "kind": "execute",
                    "rawInput": {"command": "echo proof"}}}))
    lines += mapper.dump(mapper.map_update(
        {"update": {"sessionUpdate": "tool_call_update", "toolCallId": "t1",
                    "status": "completed",
                    "rawOutput": {"content": [{"type": "text", "text": "proof"}]}}}))
    lines += mapper.dump(mapper.map_update(
        {"update": {"sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": "Done"}, "messageId": "m2"}}))

    history = as_history(lines, tmp_path)
    kinds = [(e["kind"], e.get("role") or e.get("name") or "") for e in history["events"]]
    assert ("message", "user") in kinds
    tools = [e for e in history["events"] if e["kind"] == "tool"]
    assert tools and tools[0]["result"] == "proof" and tools[0]["status"] == "done"
    texts = [e["text"] for e in history["events"] if e["kind"] == "message" and e["role"] == "assistant"]
    assert "Starting" in texts and "Done" in texts


# ── tests: ACP plan -> todo snapshot (chat progress panel) ──────────────────

#: An ACP `plan` update as omp 18.1.10 sends it (entries with content /
#: status / priority — the ACP spec shape).
PLAN_UPDATE = {
    "sessionId": "01a0814f-a62d-76a6-8e8e-3e17841eb215",
    "update": {
        "sessionUpdate": "plan",
        "entries": [
            {"content": "Inspect the failing test", "priority": "high", "status": "completed"},
            {"content": "Patch the parser", "priority": "medium", "status": "in_progress"},
            {"content": "Run the suite", "priority": "low", "status": "pending"},
        ],
    },
}


def test_plan_update_is_forwarded_not_dropped():
    """Before: `plan` fell into the "no chat value" branch and vanished. Now
    it becomes ONE transcript line (never a preview line — a plan is state
    the chat must still show after a reload) that the backend parser turns
    into a `todo` snapshot."""
    mapper = acp_chat_events.ACPEventMapper()
    entries = mapper.map_update(PLAN_UPDATE, stream=True)
    assert len(entries) == 1
    line = entries[0]
    assert line["type"] == "custom" and line["customType"] == "acp-plan"
    assert line["customType"] != acp_chat_events.PREVIEW_CUSTOM_TYPE
    assert line["id"].startswith("acp")

    events = parse_all(mapper.dump(entries))
    assert events == [
        {
            "kind": "todo",
            "uuid": line["id"],
            "ts": line["timestamp"],
            "source": "acp_plan",
            "items": [
                {"content": "Inspect the failing test", "status": "completed", "priority": "high"},
                {"content": "Patch the parser", "status": "in_progress", "priority": "medium"},
                {"content": "Run the suite", "status": "pending", "priority": "low"},
            ],
        }
    ]


def test_plan_update_keeps_only_plain_fields_and_survives_garbage():
    """Fail closed: only content/status/priority strings are copied — no
    unknown field (a future `_meta` blob) rides along into the transcript."""
    mapper = acp_chat_events.ACPEventMapper()
    entries = mapper.map_update({"update": {"sessionUpdate": "plan", "entries": [
        {"content": "keep", "status": "pending", "_meta": {"secret": "x"}},
        {"content": 5},
        "nope",
    ]}})
    assert entries[0]["data"] == {"entries": [{"content": "keep", "status": "pending"}]}
    assert mapper.map_update({"update": {"sessionUpdate": "plan"}}) == []
    assert mapper.map_update({"update": {"sessionUpdate": "plan", "entries": "x"}}) == []


def test_plan_history_roundtrip_latest_wins(tmp_path):
    mapper = acp_chat_events.ACPEventMapper()
    lines = mapper.dump(mapper.map_update(PLAN_UPDATE, stream=True))
    second = json.loads(json.dumps(PLAN_UPDATE))
    second["update"]["entries"][1]["status"] = "completed"
    lines += mapper.dump(mapper.map_update(second, stream=True))
    history = as_history(lines, tmp_path)
    assert [e for e in history["events"] if e["kind"] == "todo"] == []
    assert [i["status"] for i in history["todos"]["items"]] == ["completed", "completed", "pending"]


def test_bridge_run_forwards_plan_into_the_transcript(tmp_path):
    """Integration: a real omp turn (golden fixture) with a `plan` update
    inserted crosses run_acp_once — the transcript sink receives the plan
    line (it was dropped before this change)."""
    import time as _time

    import bridge
    from test_acp_adapter import InProcessFake

    rows = [l for l in NORMAL_FIXTURE.read_text().splitlines() if l.strip()]
    chunk_at = next(i for i, l in enumerate(rows) if "agent_message_chunk" in l)
    rows.insert(chunk_at + 1, json.dumps({"jsonrpc": "2.0", "method": "session/update", "params": PLAN_UPDATE}))
    fixture = tmp_path / "acp-plan-turn.ndjson"
    fixture.write_text("\n".join(rows) + "\n")

    writes: list[str] = []
    fake = InProcessFake(fixture, [])
    try:
        outcome = bridge.run_acp_once(
            "mach was",
            cwd=str(HERE),
            model="m",
            max_time=10,
            permission_policy="yolo",
            task_id="T1",
            client_factory=lambda: fake.client,
            ask_fn=lambda task_id, question: "yes",
            transcript_sink=writes.extend,
        )
        assert outcome.final_stop_reason == "end_turn"
        deadline = _time.time() + 5
        while _time.time() < deadline and not any("acp-plan" in w for w in writes):
            _time.sleep(0.05)
    finally:
        fake.close()
    plan_lines = [w for w in writes if "acp-plan" in w]
    assert len(plan_lines) == 1
    todo = parse_all(plan_lines)[0]
    assert todo["kind"] == "todo" and todo["items"][1]["status"] == "in_progress"


def test_mapper_never_raises_on_garbage():
    mapper = acp_chat_events.ACPEventMapper()
    for params in (
        {},
        {"update": None},
        {"update": {"sessionUpdate": "unknown_future_thing"}},
        {"update": {"sessionUpdate": "agent_message_chunk", "content": {"type": "image"}}},
        {"update": {"sessionUpdate": "tool_call"}},
        {"update": {"sessionUpdate": "tool_call", "toolCallId": 42}},
    ):
        assert mapper.map_update(params) == []
    # non-serializable objects in dump are skipped, not raised
    assert mapper.dump([{"bad": object()}]) == []


def test_preview_contract_own_channel_not_transcript(tmp_path):
    """Folge-PR zu #471: stream-mode chunks go to their OWN channel — the
    sibling previews/ file — and NEVER into the transcript JSONL. Contract:
    - mapper.map_update(stream=True) still emits acp-preview lines (the
      established custom_message shape), but the BACKEND tailer reads them
      from the preview file and broadcasts uuid-less `preview` events
      (source "acp"),
    - the transcript (read_history) holds exactly ONE final assistant line
      and ZERO preview-shaped lines,
    - the tailer's channel reader turns the file's lines into the volatile
      events and advances its offset."""
    mapper = acp_chat_events.ACPEventMapper()
    stream_lines: list[str] = []
    for params in chunk("ignored", ["Hallo", " ", "Welt", "."]):
        stream_lines += mapper.dump(mapper.map_update(params, stream=True))
    final_lines = mapper.dump(mapper.map_final_assistant_message("Hallo Welt."))

    # The preview lines keep the established custom_message shape (what the
    # backend's _read_preview_channel filters on and what legacy files carry).
    for line in stream_lines:
        entry = json.loads(line)
        assert entry["type"] == "custom_message"
        assert entry["customType"] == acp_chat_events.PREVIEW_CUSTOM_TYPE

    # The tailer's channel reader turns those lines into the volatile events.
    from app.services.transcript_chat import _read_preview_channel

    pfile = tmp_path / "previews" / "p1.jsonl"
    pfile.parent.mkdir()
    pfile.write_text("\n".join(stream_lines) + "\n", encoding="utf-8")
    state = {"path": pfile, "offset": 0, "buffer": b""}
    events = _read_preview_channel(state)
    assert events, "preview channel lines must become preview events"
    for ev in events:
        assert ev["kind"] == "preview", ev
        assert ev["uuid"] is None
        assert ev["source"] == "acp"
    assert [e["text"] for e in events][-1] == "Hallo Welt."
    assert state["offset"] == pfile.stat().st_size, "reader must advance its offset"

    # History: the transcript NEVER carries the snapshots — ONE final
    # assistant line, no preview lines, no teammate duplicates.
    history = as_history(stream_lines + final_lines, tmp_path)
    messages = [e for e in history["events"] if e["kind"] == "message"]
    assert len(messages) == 1, messages
    assert messages[0]["role"] == "assistant"
    assert messages[0]["text"] == "Hallo Welt."


def test_preview_emit_throttled_own_sink_last_state_always_flushed():
    """Dritt-Review #471 (b) + Folge-PR: run_acp_once must NOT flush one
    preview line per chunk, and the flushes go to the PREVIEW sink (own
    channel), never the transcript sink. Throttle: the shared pace
    (``acp_chat_events.preview_flush_due``); the FINAL state always reaches the
    preview sink. End to end through run_acp_once + a fake ACP server
    replaying 200 chunk updates."""
    import bridge
    from test_acp_adapter import InProcessFake

    writes: list[str] = []
    preview_writes: list[str] = []
    fake = InProcessFake(RPC / "acp-many-chunks.ndjson", [])
    try:
        outcome = bridge.run_acp_once(
            "throttle test",
            cwd=str(HERE),
            model="m",
            max_time=10,
            permission_policy="yolo",
            task_id="T1",
            client_factory=lambda: fake.client,
            transcript_sink=writes.extend,
            preview_sink=preview_writes.extend,
        )
        assert outcome.final_stop_reason == "end_turn"
    finally:
        fake.close()

    # NOTHING preview-shaped may land in the transcript — the volatile
    # snapshots left the transcript JSONL entirely.
    for w in writes:
        assert json.loads(w).get("customType") != acp_chat_events.PREVIEW_CUSTOM_TYPE, w

    previews = [json.loads(w) for w in preview_writes]
    # Throttled: far fewer preview lines than the 200 streamed chunks.
    assert len(previews) < 50, \
        f"throttle failed: {len(previews)} preview lines for 200 chunks"
    assert len(previews) >= 2, "at least first + last snapshot must flush"
    # Snapshots grow monotonically; the LAST one carries the complete text.
    sizes = [len(p["content"]) for p in previews]
    assert sizes == sorted(sizes), sizes
    assert previews[-1]["content"] == outcome.final_text, (
        "the final preview flush must carry the COMPLETE turn text"
    )
    # The turn still ends with the ONE permanent assistant line (the user
    # prompt is also a `message` — filter by role).
    finals = [json.loads(w) for w in writes
              if json.loads(w).get("type") == "message"
              and json.loads(w).get("message", {}).get("role") == "assistant"]
    assert len(finals) == 1, len(finals)


def test_preview_sink_prunes_to_three_newest_files(tmp_path):
    """Review #473 N1: previews/ must not grow without bound — a fresh
    PreviewEventSink prunes the directory down to the 3 newest files
    BEFORE writing its own, so a long-running omp-agent's preview dir (and
    the tailer's per-tick glob over it) stays bounded."""
    session_dir = tmp_path / "sess"
    # The preview channel lives under <folder>/.mc/ with the copy (S1-R3).
    pdir = session_dir / acp_chat_events.MC_SINK_DIRNAME / "previews"
    pdir.mkdir(parents=True)
    # 5 pre-existing files, oldest to newest via mtime.
    paths = [pdir / f"old{i}.jsonl" for i in range(5)]
    now = time.time()
    for i, p in enumerate(paths):
        p.write_text("{}\n", encoding="utf-8")
        os.utime(p, (now + i, now + i))  # paths[4] is the newest pre-existing

    sink = acp_chat_events.PreviewEventSink(session_dir, "s1")
    assert sink.path is not None
    # The sink only computes its own path here; it appears on disk once
    # something is actually written to it.
    sink.write(['{"probe": true}'])

    remaining = set(pdir.glob("*.jsonl"))
    # The 3 newest pre-existing files survive, plus the sink's own new file.
    assert remaining == {paths[2], paths[3], paths[4], sink.path}


def test_preview_sink_prune_swallows_unlink_errors(tmp_path, monkeypatch):
    """A delete failure (permissions, a racing reader) during prune must
    never crash sink construction — fail-closed per Review #473 N1: an
    unpruned file is a nuisance, a dead preview channel is not."""
    session_dir = tmp_path / "sess"
    pdir = session_dir / acp_chat_events.MC_SINK_DIRNAME / "previews"
    pdir.mkdir(parents=True)
    for i in range(4):
        (pdir / f"old{i}.jsonl").write_text("{}\n", encoding="utf-8")

    real_unlink = Path.unlink

    def boom(self, *a, **kw):
        raise OSError("locked")

    monkeypatch.setattr(Path, "unlink", boom)
    sink = acp_chat_events.PreviewEventSink(session_dir, "s1")
    assert sink.path is not None  # construction survives the swallowed error
    monkeypatch.setattr(Path, "unlink", real_unlink)


# ── standalone runner ───────────────────────────────────────────────────────

if __name__ == "__main__":
    failures = 0

    def run(name, fn, *args):
        global failures
        try:
            fn(*args)
            print(f"PASS {name}")
        except Exception as e:  # noqa: BLE001
            failures += 1
            print(f"FAIL {name}: {type(e).__name__}: {e}")

    import tempfile

    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        run("word_streaming", test_message_chunks_stream_word_by_word)
        run("assistant_events", test_streamed_message_renders_as_assistant_chat_events)
        run("fresh_ids", test_each_chunk_line_has_fresh_entry_id_for_dedup)
        run("tool_card_result", test_tool_call_seeds_card_and_update_sets_result)
        run("failed_tool", test_failed_tool_call_marks_error)
        run("interim_quiet", test_interim_update_produces_no_result_line)
        run("fail_closed_update", test_update_without_seed_is_fail_closed)
        run("permission_visible", test_permission_request_and_decision_visible)
        run("bridge_permission", test_bridge_run_transcribes_permission_roundtrip, tmp)
        run("usage_window", test_usage_update_stamps_context_window)
        run("prompt_usage", test_prompt_result_usage_flows_into_usage_event)
        run("user_prompt", test_user_prompt_renders_as_user_message)
        run("sink_layout", test_sink_writes_session_file_in_omp_layout, tmp)
        run("preview_contract", test_preview_contract_own_channel_not_transcript, tmp)
        run("preview_throttle", test_preview_emit_throttled_own_sink_last_state_always_flushed)
    sys.exit(1 if failures else 0)


def test_a_name_from_the_wire_ends_where_it_ends():
    """``$`` lets a line break through behind it."""
    import acp_chat_pool

    for check, name in ((acp_chat_events._TOOL_NAME_RE, "write"), (acp_chat_events._MEDIA_NAME_RE, "a" * 64 + ".png"), (acp_chat_pool._MODEL_RE, "a/b")):
        assert check.match(name) and not check.match(name + "\n")
