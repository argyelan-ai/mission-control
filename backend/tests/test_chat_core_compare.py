"""The comparison before the switch (ADR-117, etappe 1, PR 9).

It decides whether the chat core may take over, so the tests ask one thing
first: does it find what is missing, also when it is missing on both sides?

``fixtures/chat_compare``: real sessions of omp 18.14.2 with a scripted model,
each as the journal, today's copy and omp's own file (long texts and settings
cut out).
"""
from __future__ import annotations

import asyncio
import copy
import json
import random
import time
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlmodel import select

from app import database
from app.config import settings
from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_compare, chat_journals, chat_record, sealed_chat_mirror
from app.services.chat_core import compare as cc
from app.services.chat_core import ingest
from app.services.chat_core.journal import Fold, OldPart
from app.services.chat_record_import import _read_events
from app.services.omp_own_record import own_record
from app.services.transcript_adapters import adapter_for_harness
from app.utils import utcnow
from tests.chat_journal_kit import from_before, source, to_end, words_kept  # noqa: F401 — fixture used by name
from tests.test_chat_core_read import BASE, _act, _user
from tests.test_chat_core_write import _db
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = pytest.mark.asyncio

REAL = Path(__file__).parent / "fixtures" / "chat_compare"
CASES = sorted(p.name for p in REAL.iterdir())
SIDES = ("journal", "today", "own")
AGENT = SimpleNamespace(slug="omp-a", sealed=False, id=None, harness="omp", agent_runtime="cli-bridge")


def load(case: str) -> dict[str, list[dict]]:
    return {s: [json.loads(x) for x in (REAL / case / f"{s}.jsonl").read_text().splitlines()] for s in SIDES}


def lay(root: Path, sides: dict[str, list[dict]]) -> tuple[str, dict[str, Path]]:
    """The three files where the harness and the adapter put them."""
    native = next(x["session"] for x in sides["journal"] if x["type"] == "opened")
    folder = root / "--workspace--"
    paths = {
        "journal": folder / ".mc" / "journal" / f"{native}.jsonl",
        # The journal names the copy it began beside.
        "today": folder / ".mc" / (((next(iter(sides["journal"]), {}).get("copy") or {}).get("file"))
                                   or f"2026-12-22T20-04-13_{native}.jsonl"),
        "own": folder / f"2026-12-22T20-04-12-395Z_{native}.jsonl",
    }
    for side, path in paths.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in sides[side]))
    return native, paths


def judge(tmp_path: Path, sides: dict[str, list[dict]]) -> cc.Result:
    native, paths = lay(tmp_path, sides)
    fold = Fold({}, last_ts=None, now=datetime.now(timezone.utc))
    for line in sides["journal"]:
        fold.apply(line)
    _, last = cc.last_words(sides["journal"])
    return cc.compare(
        cc.core_items(fold.entries, last),
        cc.today_items(_read_events(AGENT, adapter_for_harness("omp"), paths["today"])[0]),
        cc.own_items(own_record(tmp_path, native)), silences=cc.silences_of(sides["journal"]),
    )


def open_ones(result: cc.Result) -> list[tuple[str, str]]:
    return [(d.kind, d.what) for d in result.unexplained]


def _in_journal(sides, begins: str) -> list[dict]:
    return [x for x in sides["journal"] if x["type"] == "entry" and x["data"].get("text", "").startswith(begins)]


# ── Real sessions ────────────────────────────────────────────────────────


@pytest.mark.parametrize("case", CASES)
async def test_a_real_session_has_no_difference_without_an_explanation(case, tmp_path):
    result = judge(tmp_path, load(case))
    assert open_ones(result) == []
    assert result.counts["operator"]["own"] >= 1, "the third side was really read"


async def test_the_reasons_are_the_ones_that_fit(tmp_path):
    reasons = {(d.kind, d.reason) for d in judge(tmp_path / "s", load("story")).differences}
    assert ("agent", cc.GONE_ON) in reasons and ("step", cc.LAST_WORD) in reasons
    reasons = {(d.kind, d.reason) for d in judge(tmp_path / "r", load("restart-1")).differences}
    # A loss on both sides, found by the third count and explained by a fact.
    assert ("step", cc.AFTER_DEATH) in reasons and ("agent", cc.FAILED_TRY) in reasons
    reasons = {(d.kind, d.reason) for d in judge(tmp_path / "t", load("tools")).differences}
    assert ("step", cc.OWN_NAME) in reasons and ("file change", cc.DRAWN) in reasons
    assert {("operator", cc.COMMAND), ("agent", cc.COMMAND)} <= {
        (d.kind, d.reason) for d in judge(tmp_path / "c", load("slash")).differences}


@pytest.mark.parametrize("case", CASES)
async def test_every_single_entry_that_the_journal_loses_is_found(case, tmp_path):
    """Each entry of each real session, one at a time: its lines go."""
    sides = load(case)
    keys = list(dict.fromkeys(x["key"] for x in sides["journal"] if x["type"] in ("entry", "compaction")))
    assert keys
    for n, key in enumerate(keys):
        cut = {**sides, "journal": [x for x in sides["journal"] if x.get("key") != key]}
        assert open_ones(judge(tmp_path / str(n), cut)), f"{key} is gone and nobody says so"


@pytest.mark.parametrize("case", CASES)
async def test_what_the_shared_receiver_loses_is_found_by_the_third_count(case, tmp_path):
    """The point of it all: gone on BOTH sides, so old against new is equal."""
    sides, tried = load(case), 0
    for n, own in enumerate(sides["own"]):
        said = own.get("message") or {}
        blocks = [b for b in said.get("content") or [] if isinstance(b, dict)]
        texts = {b.get("text") or b.get("thinking") for b in blocks if b.get("type") in ("text", "thinking")} - {None}
        calls = {b["id"] for b in blocks if b.get("type") == "toolCall"}
        if said.get("role") not in ("user", "assistant") or not texts | calls:
            continue
        both = {
            **sides,
            "journal": [x for x in sides["journal"] if not (
                x["type"] == "entry" and (x["data"].get("text") in texts or x["data"].get("call") in calls))],
            "today": [x for x in sides["today"] if not (
                calls & {(x.get("message") or {}).get("toolCallId")}
                or any(b.get("id") in calls or (b.get("text") or b.get("thinking")) in texts
                       for b in (x.get("message") or {}).get("content") or []))],
        }
        assert len(both["journal"]) < len(sides["journal"])
        lost = [d for d in judge(tmp_path / str(n), both).unexplained if "in the agent's file, not in" in d.what]
        assert lost, f"own line {n} is gone on both sides and nobody says so"
        tried += 1
    assert tried >= 2


# ── One thing changed ────────────────────────────────────────────────────


def _sent_again(sides, sent: str, wrote: str, m: str = "9", text: str = "And now?") -> None:
    """A further message, and when the agent wrote it down."""
    sent, wrote, n = f"2026-12-22T20:04:{sent}Z", f"2026-12-22T20:04:{wrote}Z", max(x["n"] for x in sides["journal"])
    said = {"role": "user", "origin": "operator", "message": f"m-{m}", "text": text}
    sides["journal"] += [
        {"n": n + 1, "at": sent, "type": "turn_started", "turn": f"t-{m}", "trigger": "message", "message": f"m-{m}", "ts": sent},
        {"n": n + 2, "at": sent, "type": "entry", "turn": f"t-{m}", "key": f"msg:m-{m}", "kind": "message", "ts": sent, "native_ref": f"u{m}", "data": said},
        {"n": n + 3, "at": wrote, "type": "turn_ended", "turn": f"t-{m}", "reason": "completed", "ts": wrote}]
    sides["own"].append({"type": "message", "id": f"u{m}", "timestamp": wrote, "message": {"role": "user", "content": [{"type": "text", "text": text}]}})


@pytest.mark.parametrize("own, alone", [
    ("he says report by-itself", "by-itself"), ("he report says", ""), ("he says note by-itself he says", "by-itself"),
    ("he stopped report by-itself", "by-itself"), ("he failed report says", ""), ("report by-itself", "by-itself"),
    ("he works report says report by-itself", "by-itself"), ("he says files says", ""), ("he says report by-itself skill says", "by-itself"),
    ("he says report by-itself note more", "by-itself more"),
])
async def test_what_the_agent_did_by_itself_by_its_own_file(own, alone):
    kinds = {"he": ("operator", {}), "report": ("report", {"what": "async-result"}), "note": ("left out", {"what": "hidden message"}),
             "files": ("report", {"what": "fileMention"}), "skill": ("report", {"what": "skill-prompt", "by_operator": True}),
             "stopped": ("failed", {"what": "aborted"}), "failed": ("failed", {"what": "error"})}
    items = []
    for n, word in enumerate(own.split()):
        kind, data = kinds.get(word, ("agent", {}))
        items.append(cc.Item(kind, word, None, None, str(n), None, data))
        if word == "works":
            items.append(cc.Item("step", "", None, None, str(n), None, {}))
    found = cc._unasked(items)
    assert " ".join(i.text for i in items if id(i) in found) == alone


@pytest.mark.parametrize("before", ["a helper's report", "a note", "nothing"])
@pytest.mark.parametrize("wrote", ["54.100", "59.900"])
async def test_the_agent_did_something_by_itself_before_it_wrote_the_message_down(tmp_path, before, wrote):
    """Sent at 53.900; from 53.944 the agent answers a helper."""
    sides = load("wake")
    _sent_again(sides, "53.900", wrote)
    for n, line in enumerate(sides["own"]):
        if line["type"] == "custom_message":
            if before == "nothing":
                del sides["own"][n]
                break
            line["display"] = before != "a note"
    found = [d for d in judge(tmp_path, sides).differences if d.kind == "operator" and "agent's file" in d.what]
    assert {d.reason for d in found} == {None if before == "nothing" else cc.WRITTEN_LATER}
    assert len(found) == (1 if wrote == "54.100" else 2), "another place, and later another time too"


async def test_a_message_ends_what_the_agent_did_by_itself(tmp_path):
    """Behind the helper's report there is a message, and its answer is no
    work of the agent's own any more."""
    sides, at = load("wake"), "2026-12-22T20:04:56.500Z"
    _sent_again(sides, "55.000", "55.010", "8", "How far?")
    n = max(x["n"] for x in sides["journal"])
    sides["journal"].append({"n": n + 1, "at": at, "type": "entry", "turn": "t-8", "key": "e:t-8:1", "kind": "message", "ts": at,
                             "native_ref": "a8", "data": {"role": "assistant", "text": "Half way."}})
    sides["own"].append({"type": "message", "id": "a8", "timestamp": at, "message": {
        "role": "assistant", "content": [{"type": "text", "text": "Half way."}]}})
    _sent_again(sides, "55.900", "56.600")
    assert ("operator", "stands at another place than in the agent's file") in open_ones(judge(tmp_path, sides))


@pytest.mark.parametrize("between", ["nothing", "files read along", "a note", "a helper's report", "a skill he called", "a step and a report"])
async def test_an_answer_taken_for_the_agents_own_explains_nothing(tmp_path, between):
    """The fault of 23 December: the journal says that the agent did it by
    itself. The next message, which then stands at the wrong place, was the
    only thing that told. It stands behind the first one, so nothing else
    speaks against it."""
    sides = load("queue")
    first, second = [x["turn"] for x in sides["journal"] if x["type"] == "turn_started"][:2]
    answer = next(x for x in sides["journal"] if x["type"] == "entry" and x["turn"] == first and x["key"].startswith("e:"))
    asked = next(x for x in sides["journal"] if x["type"] == "entry" and x["turn"] == first and x["key"].startswith("msg:"))
    early = (datetime.fromisoformat(answer["ts"].replace("Z", "+00:00")) - timedelta(milliseconds=2)).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    assert asked["ts"] < early < answer["ts"]
    for line in sides["journal"]:
        if line["type"] == "turn_started" and line["turn"] == first:
            line.update(trigger="harness", cause={"kind": "plan-mode-context", "text": "x"})
        if line["type"] == "entry" and line["turn"] == second and line["key"].startswith("msg:"):
            line["ts"] = early
    n, his = next((n, x) for n, x in enumerate(sides["own"]) if (x.get("message") or {}).get("role") == "user")
    note = {"type": "custom_message", "id": "x1", "timestamp": his["timestamp"], "content": "x", "attribution": "agent", "display": True}
    step = {"type": "message", "id": "x0", "timestamp": his["timestamp"], "message": {"role": "assistant", "content": [
        {"type": "text", "text": "I look."}, {"type": "toolCall", "id": "c9", "name": "bash", "arguments": {}}]}}
    sides["own"][n + 1:n + 1] = {
        "nothing": [], "a skill he called": [], "a helper's report": [{**note, "customType": "async-result"}],
        "files read along": [{"type": "message", "id": "x1", "timestamp": his["timestamp"], "message": {
            "role": "fileMention", "files": [{"path": "a.md", "lineCount": 3}]}}],
        "a note": [{**note, "customType": "image-attachment-description", "display": False}],
        "a step and a report": [step, {**note, "customType": "async-result"}]}[between]
    if between == "a skill he called":
        sides["own"][n] = {**note, "customType": "skill-prompt", "attribution": "user"}
    assert ("operator", "stands at another place than in the agent's file") in open_ones(judge(tmp_path, sides))


async def test_other_words_another_time_another_place(tmp_path):
    sides = load("queue")
    first = _in_journal(sides, "First answer")[-1]

    def changed(name: str, **how) -> list[tuple[str, str]]:
        new = copy.deepcopy(sides)
        for line in new["journal"]:
            if line.get("key") == first["key"]:
                line.update({k: v for k, v in how.items() if k != "text"})
                if "text" in how:
                    line["data"]["text"] = how["text"]
        return open_ones(judge(tmp_path / name, new))

    assert ("agent", "has other words than in the agent's file") in changed("words", text="First answer, written fast.")
    late = "2026-12-22T21:04:16.000Z"
    found = changed("time", ts=late, at=late)
    assert ("agent", "has another time than in the agent's file") in found
    assert any("another place" in what for _, what in found)


async def test_an_entry_twice_is_found(tmp_path):
    sides = load("queue")
    line = _in_journal(sides, "First answer")[-1]
    sides["journal"].append({**line, "key": line["key"] + "9", "native_ref": None})
    assert ("agent", "is in the new record, not in the agent's file") in open_ones(judge(tmp_path, sides))


async def test_a_step_with_another_name_result_or_end(tmp_path):
    def found(folder, **how):
        sides = load("tools")
        for line in sides["journal"]:
            if line["type"] == "entry" and line["data"].get("name") == "bash" and line["data"]["status"] != "running":
                line["data"].update(how)
        return {what for kind, what in open_ones(judge(tmp_path / folder, sides)) if kind == "step"}

    assert "has another name than in the agent's file" in found("name", name="shell")
    assert "has another result than in the agent's file" in found("result", result="something else")
    assert "ended otherwise than in the agent's file" in found("end", status="failed")
    assert "ended in the agent's file, not in the new record" in found("open", status="unfinished")


async def test_a_picture_that_is_gone_or_could_not_be_kept(tmp_path):
    for name, images in (("gone", []), ("lost", [{"sha256": "a" * 64, "missing": True}])):
        sides = load("image")
        for line in sides["journal"]:
            if line["type"] == "entry" and line["kind"] == "tool" and line["data"].get("images"):
                line["data"]["images"] = images
        assert "picture" in {kind for kind, _ in open_ones(judge(tmp_path / name, sides))}


async def test_a_gap_is_never_fine_and_an_unknown_line_is_never_passed_over(tmp_path):
    sides = load("queue")
    sides["own"].append({"type": "brand_new", "id": "x", "timestamp": sides["own"][-1]["timestamp"]})
    sides["own"].append({"type": "custom_message", "customType": "launch-completion", "display": True, "id": "y",
                         "timestamp": sides["own"][-1]["timestamp"], "content": "the server is up"})
    found = judge(tmp_path / "a", sides).unexplained
    assert {(d.kind, d.example) for d in found} == {("other", "brand_new"), ("report", "the server is up")}
    entries = {"gap:1": SimpleNamespace(ts=None, payload={"kind": "gap", "reason": "not_written"}, native_ref=None, turn=None)}
    assert open_ones(cc.compare(cc.core_items(entries, {}), [], [])) == [
        ("gap", "is in the new record, not in today's chat")]


async def test_a_glued_bubble_is_only_explained_when_the_agents_file_has_the_parts():
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)

    def say(words, ref=None):
        return cc.Item("agent", words, at, at, ref)

    core, today = [say("one", "a"), say("two", "b")], [say("onetwo")]
    fine = cc.compare(core, today, [say("one", "a"), say("two", "b")])
    assert [(d.what, d.reason) for d in fine.differences] == [
        ("is one bubble today, several messages in the new record", cc.GLUED)]
    assert ("agent", "is one bubble today, several messages in the new record") in open_ones(
        cc.compare(core, today, [say("onetwo", "a")]))


async def test_a_name_is_only_explained_when_the_agents_file_agrees():
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)

    def step(name, **more):
        return cc.Item("step", "", at, at, data={"call": "c", "name": name, "status": "done", "result": "r", **more})

    def reasons(own):
        found = cc.compare([step("write")], [step("edit")], [step(own, failed=False, images=0)]).differences
        return {d.reason for d in found if "than today" in d.what}

    assert reasons("write") == {cc.OWN_NAME} and reasons("other") == {None}


async def test_texts_are_only_taken_for_equal_when_one_says_it_was_cut():
    long = "x " * 1000
    a, b = cc.Item("agent", long + "one"), cc.Item("agent", long + "two")
    assert not cc.same_text(a, b)
    a.data["chars"] = 2003
    assert cc.same_text(a, b)
    a = cc.Item("agent", "y " * 1000, data={"chars": 2003})
    assert not cc.same_text(a, b)


async def test_the_agents_file_is_read_to_the_last_whole_line_and_nothing_is_skipped(tmp_path):
    folder = tmp_path / "--w--"
    folder.mkdir()
    rows = [{"type": "message", "id": "a", "timestamp": "t", "message": {"role": "fileMention", "content": []}},
            {"type": "message", "id": "b", "timestamp": "t", "message": {"role": "toolResult", "toolCallId": "none"}},
            {"type": "custom", "customType": "x"}, {"type": "message", "message": {"role": "developer"}}]
    (folder / "1_s-1.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows) + "{broken\n" + '{"type": "half"}')
    assert [r["what"] for r in own_record(tmp_path, "s-1")] == [
        "fileMention", "result without a step", "custom", "developer message", "damaged line"]
    assert own_record(tmp_path, "s-2") is None and own_record(tmp_path, "../x") is None


async def test_the_lines_that_were_decided_on(tmp_path):
    """Left out and counted, or shown as a notice; never passed over."""
    sides = load("queue")
    at = sides["own"][-1]["timestamp"]

    def own(**line):
        sides["own"].append({"id": f"x{len(sides['own'])}", "timestamp": at, **line})

    own(type="branch_summary", summary="")
    own(type="model_usage", usage={})
    own(type="ttsr_injection")
    own(type="custom", customType="y")
    own(type="custom_message", display=False, content="psst")
    own(type="message", message={"role": "developer", "content": "psst"})
    result = judge(tmp_path / "a", sides)
    assert open_ones(result) == []
    left = [d for d in result.differences if d.kind == "left out"]
    assert {d.reason for d in left} == {cc.FOR_THE_MODEL} and "psst" not in str(left)
    assert {d.example for d in left} >= {"branch_summary", "model_usage", "ttsr_injection", "custom", "hidden message", "developer message"}

    own(type="branch_summary", summary="what happened there")
    own(type="message", message={"role": "fileMention", "files": [
        {"path": "/somewhere/else/notes.txt", "content": "the secret inside", "lineCount": 12}]})
    found = judge(tmp_path / "b", sides).unexplained
    assert [(d.kind, d.example) for d in found] == [("report", "what happened there"), ("report", "notes.txt (12)")]


async def test_files_read_along_are_found_as_a_notice(tmp_path):
    sides = load("queue")
    before = next(x for x in sides["own"] if (x.get("message") or {}).get("role") == "user")
    sides["own"].insert(sides["own"].index(before) + 1, {
        "type": "message", "id": "f1", "timestamp": before["timestamp"],
        "message": {"role": "fileMention", "files": [{"path": "notes.txt", "content": "secret", "lineCount": 2}]}})
    assert [d.kind for d in judge(tmp_path / "a", sides).unexplained] == ["report"]
    line = next(x for x in sides["journal"] if x["type"] == "entry" and x["key"].startswith("msg:"))
    sides["journal"].append({**line, "key": "e:x:1", "kind": "notice", "native_ref": "f1",
                             "data": {"code": "file_mention", "text": "invoice\u202efdp.sh (2)", "data": {"files": 1}}})
    result = judge(tmp_path / "b", sides)
    assert open_ones(result) == [("report", "names other files than the agent's file")]
    fold = Fold({}, last_ts=None, now=datetime.now(timezone.utc))
    for one in sides["journal"]:
        fold.apply(one)
    assert fold.entries["e:x:1"].payload["text"] == "invoice⟨U+202E⟩fdp.sh (2)", "a name cannot pose as another"
    own = next(x for x in sides["own"] if x["id"] == "f1")
    own["message"]["files"].append({"path": "/far/away/pic.png"})
    sides["journal"][-1]["data"]["text"] = "sub/notes.txt (2)\npic.png"
    result = judge(tmp_path / "c", sides)
    assert open_ones(result) == []
    assert [d.reason for d in result.differences if d.kind == "card"] == [cc.OWN_CONFIRMS]


async def test_whose_words_they_are_is_compared_too():
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)

    def said(text, **payload):
        entries = {"msg:1": SimpleNamespace(ts=at, native_ref=None, turn=None, payload={
            "kind": "message", "role": "user", "text": text, **payload})}
        return cc.core_items(entries, {})

    def judged(core, heard):
        other = [cc.Item("operator", heard, at, at)]
        return [(d.what, d.reason) for d in cc.compare(core, other, other).differences]

    files = [{"id": "1"}, {"id": "2"}]
    heard = "look\n[Anhang: /x/a b.png]\n[Anhang: /x/c.png]"
    assert judged(said("look", record="mc", attachments=files), heard) == []
    assert judged(said("", record="mc", attachments=files[:1]), "[Anhang: /x/a.png]") == []
    new = "look\n[Attachment: /workspace/attachments/f1/a b.png | name \"a b.png\" | image/png | 3 bytes | the file lies at this path and is readable]\n[Attachment: /workspace/attachments/f2/a b.png | name \"a b.png\" | image/png | 3 bytes | the file lies at this path and is readable]"
    assert judged(said("look", record="mc", attachments=files), new) == [], "the line of today, beside the old one"
    assert judged(said("look", record="mc", attachments=files[:1]), new), "a file more than MC sent"
    assert judged(said("look", record="mc", attachments=files[:1]), heard), "a file more than MC sent"
    assert judged(said("look", record="mc"), heard), "MC knows of no file"
    assert judged(said("one", record="mc", differs=True), "one") == [("has MC's words, and the agent heard others", None)]
    assert judged(said("one", record="mc", withdrawn=True), "one") == [("was taken back, and the agent ran it", None)]
    assert judged(said("one", record="before"), "one") == [("has no record in MC", cc.BEFORE)]
    assert judged(said("one", kind="notice", code="no_record", record="none"), "one") == [("has no record in MC, and came after MC kept them", None)]
    assert judged(said("one", record="place", origin="nudge"), "one") == []


async def test_what_became_of_an_answer_is_compared_too():
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)

    def found(**payload):
        entries = {"req:1": SimpleNamespace(ts=at, native_ref=None, turn=None, payload={
            "kind": "request", "type": "question", "message": "Red?", "status": "expired", "record": "mc", **payload})}
        return [(d.what, d.reason) for d in cc.compare(cc.core_items(entries, {}), [], []).differences][:1]

    assert found(undelivered=True) == [("was answered, and the answer did not arrive", cc.NOT_ARRIVED)]
    assert found(question_unchecked=True) == [
        ("was answered in a view that does not say which question it showed", cc.UNCHECKED)]
    assert found(question_unproven=True) == [("was answered before MC had its text", None)]


@pytest.mark.parametrize("fleet", [False], indirect=True)
async def test_a_message_without_a_record_turns_the_report_red(fleet):
    await words_kept()
    await fleet.add("queue")
    report = await _report()
    assert report.ready is False and "a message to the agent has no record in MC, and came after" in chat_compare.as_text(report)


async def test_a_question_its_answer_and_its_end():
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)

    def core(status, answer=None):
        return [cc.Item("question", "Red?", at, at, data={"id": "e1", "status": status, "answer": answer})]

    def today(status=None, answer=None):
        events = [{"kind": "elicitation", "ts": at.isoformat(), "elicitationId": "e1", "message": "Red?"}]
        if status:
            events.append({"kind": "elicitation_result", "ts": at.isoformat(), "elicitationId": "e1",
                           "status": status, "content": answer})
        return cc.today_items(events)

    assert cc.compare(core("answered", {"q": 1}), today("answered", {"q": 1}), []).differences == []
    assert open_ones(cc.compare(core("answered", {"q": 1}), today("answered", {"q": 2}), []))
    assert open_ones(cc.compare(core("declined"), today("answered"), []))
    assert [d.reason for d in cc.compare(core("expired"), today(), []).differences] == [cc.EXPIRED]
    assert open_ones(cc.compare([], today("answered"), []))


async def test_plans_and_notices_are_compared_too():
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)
    plan = {"kind": "todo", "ts": at.isoformat(), "items": [{"content": "a", "status": "pending"}]}
    card = {"kind": "message", "role": "teammate", "teammate": "chat_error", "ts": at.isoformat(), "text": "busy now",
            "source": {"kind": "error"}, "error": {"code": "busy"}}
    core = [cc.Item("plan", "[pending] a", at, at), cc.Item("card", "busy now", at, at, data={"code": "busy"})]
    assert cc.compare(core, cc.today_items([plan, card]), []).differences == []
    assert {k for k, _ in open_ones(cc.compare(core[:1], cc.today_items([plan, card]), []))} == {"card"}
    core[0] = cc.Item("plan", "[completed] a", at, at)
    assert {k for k, _ in open_ones(cc.compare(core, cc.today_items([plan, card]), []))} == {"plan"}


async def test_a_silence_begins_with_the_last_word_of_the_service_that_broke_off():
    lines = load("restart-1")["journal"]
    (start, end), = cc.silences_of(lines)
    opened = [x for x in lines if x["type"] == "opened"][1]
    assert end == cc.parse_ts(opened["at"]) and start < end
    assert end - start < timedelta(seconds=5)
    said_goodbye = [{"type": "opened", "at": "2026-12-22T10:00:00Z"}, {"type": "closed", "at": "2026-12-22T10:00:01Z"},
                    {"type": "opened", "at": "2026-12-22T11:00:00Z"}]
    assert cc.silences_of(said_goodbye) == []


# ── The state ────────────────────────────────────────────────────────────


def _doc(**kw) -> dict:
    return {"working": "no", "turn": {"status": "idle"}, "background": {"running": 0}, "queue": [], "requests": [],
            "model": {"confirmed": "m"}, "effort": {"confirmed": "high"}, "mode": {"value": "default"},
            "context": {"used": 5, "size": 10}} | kw


TODAY = {"session": "s", "busy": False, "queue": 0, "questions": 0, "model": "m", "effort": "high", "mode": "default",
         "used": 5, "size": 10, "lastStop": None}


async def test_the_state_against_todays_sources():
    assert cc.compare_state(_doc(), TODAY, "idle") == []
    helper = cc.compare_state(_doc(working="yes", background={"running": 1}), TODAY, "idle")
    assert [d.reason for d in helper] == [cc.HELPER]
    assert [d.reason for d in cc.compare_state(_doc(), TODAY, "stale")] == [cc.LIST_GUESSES]
    for doc, today in (
        (_doc(turn={"status": "running"}, working="yes"), TODAY), (_doc(), TODAY | {"busy": True}),
        (_doc(), TODAY | {"queue": 1}), (_doc(), TODAY | {"questions": 1}), (_doc(), TODAY | {"model": "n"}),
        (_doc(), TODAY | {"effort": "low"}), (_doc(), TODAY | {"mode": "plan"}), (_doc(context=None), TODAY),
    ):
        assert [d for d in cc.compare_state(doc, today, None) if d.reason is None], today


# ── From end to end ──────────────────────────────────────────────────────


@pytest.fixture(params=[True])
async def fleet(host_home, flag_on, make_agent, monkeypatch, request):  # noqa: F811
    """One omp agent whose chat went through both records."""
    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    root = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions"

    async def add(case: str, *, sides=None, read: bool = True, pin: bool = False, **chat):
        sides = sides or load(case)
        native, paths = lay(root, sides)
        async with _db() as s:
            row = Chat(title=case, legacy_agent_id=agent.id, native_session_id=native, core_since=utcnow(), **chat)
            s.add(row)
            await s.flush()
            s.add(ChatSession(chat_id=row.id, native_session_id=native, writer="core"))
            await s.commit()
            out = SimpleNamespace(id=row.id, native=native, paths=paths, sides=sides)
        if read:
            await to_end(source(paths["journal"], out.id))
        return out

    if request.param:
        # The recordings are older than MC's own record of the words.
        async def all_of_it(*_a):
            return [OldPart(2**62, None)]

        monkeypatch.setattr(ingest, "_old_parts", all_of_it)

    return SimpleNamespace(agent=agent, root=root, add=add)


async def _report(hours: float = 48, **kw) -> chat_compare.Report:
    return await chat_compare.compare_all(since=datetime.now(timezone.utc) - timedelta(hours=hours), **kw)


async def test_the_report_of_a_good_fleet(fleet, client):
    for case in ("story", "tools"):
        await fleet.add(case)
    user, auth = await _user(role="admin")
    said = (await client.get(f"{BASE.removesuffix('/chats')}/core/compare", headers=auth)).json()
    assert said["ready"] is True and said["verdicts"] == {"different, explained": 2}
    row = next(d for c in said["chats"] if c["title"] == "tools" for d in c["differences"] if d["reason"] == cc.OWN_NAME)
    assert row["count"] == 3 and row["what"] == "a step has another name than today"
    words = (await client.get(f"{BASE.removesuffix('/chats')}/core/compare", params={"format": "text"}, headers=auth)).text
    assert "RESULT: GOOD. 2 compared" in words and "3 x a step has another name than today" in words
    assert "Why this is fine: Today's chat guesses" in words


async def test_one_chat_asked_for_counts_no_other_as_deleted(fleet):
    one = await fleet.add("story")
    await fleet.add("tools")
    report = await _report(chat_id=one.id)
    assert [c.chat_id for c in report.chats] == [str(one.id)] and report.deleted == 0


async def test_only_an_admin_may_read_it(fleet, client):
    _u, auth = await _user(role="operator")
    assert (await client.get(f"{BASE.removesuffix('/chats')}/core/compare", headers=auth)).status_code == 403
    assert (await client.get(f"{BASE.removesuffix('/chats')}/core/compare")).status_code == 401


async def test_one_removed_journal_line_turns_the_report_red(fleet):
    """Proof 11 of the plan."""
    sides = load("queue")
    gone = _in_journal(sides, "Second answer")[-1]
    sides["journal"].remove(gone)
    await fleet.add("queue", sides=sides)
    report = await _report()
    assert [c.verdict for c in report.chats] == ["different, NOT explained"] and report.ready is False
    words = chat_compare.as_text(report)
    assert "RESULT: DO NOT SWITCH. 1 of 1" in words
    assert "! 1 x an answer is in the agent's file, not in the new record" in words and "Second answer" in words
    assert "! 1 x the journal is damaged or has a hole" in words, "the missing number is said as well"


async def test_what_cannot_be_compared_is_never_good(fleet):
    unread = await fleet.add("queue", read=False)
    report = await _report()
    assert (report.chats[0].verdict, report.ready) == ("not finished yet", False)
    assert "NOT YET" in chat_compare.as_text(report)
    await to_end(source(unread.paths["journal"], unread.id))
    unread.paths["own"].unlink()
    report = await _report()
    assert (report.chats[0].verdict, report.ready) == ("could not be checked", False)
    assert "nobody can tell whether both" in report.chats[0].why


async def test_a_message_sent_again_in_the_next_session_is_one_bubble_but_other_words_are_a_loss(fleet):
    first, again = load("queue"), json.loads(json.dumps(load("image")).replace("Look at the picture shot.png.", "This is the first message."))
    chat = await fleet.add("queue", sides=first)
    native, paths = lay(fleet.root, again)
    async with _db() as s:
        s.add(ChatSession(chat_id=chat.id, native_session_id=native, writer="core"))
        # MC's binding: both sessions belong to this chat, the agent's own.
        row = await s.get(Chat, chat.id)
        row.native_session_id, row.agent_default = None, True
        await s.commit()
    await to_end(source(paths["journal"], chat.id))
    report = await _report()
    by = {c.session: c for c in report.chats}
    assert {d.reason for d in by[native].differences if d.what == "stands in an earlier conversation"} == {cc.SENT_AGAIN}
    assert [c.verdict for c in report.chats] == ["different, explained"] * 2, chat_compare.as_text(report)

    async with _db() as s:
        row = (await s.exec(select(ChatEvent).where(ChatEvent.source_key == "msg:m-1"))).one()
        row.payload = {**row.payload, "text": "other words"}
        await s.commit()
    assert all(c.verdict == "different, NOT explained" for c in (await _report()).chats)


async def test_a_session_without_a_journal_is_a_loss(fleet):
    await fleet.add("queue")
    other = load("image")
    native, paths = lay(fleet.root, other)
    paths["journal"].unlink()
    async with _db() as s:
        s.add(Chat(title="no journal", legacy_agent_id=fleet.agent.id, native_session_id=native))
        await s.commit()
    report = await _report()
    assert {c.title: c.verdict for c in report.chats}["no journal"] == "different, NOT explained"


async def test_an_open_turn_is_not_judged(fleet):
    sides = load("queue")
    end = max(n for n, x in enumerate(sides["journal"]) if x["type"] == "turn_ended")
    sides["journal"] = sides["journal"][:end]
    await fleet.add("queue", sides=sides)
    assert (await _report()).chats[0].verdict == "not finished yet"


async def test_only_what_changed_and_nothing_deleted(fleet):
    import os

    old, gone, kept = await fleet.add("queue"), await fleet.add("image"), await fleet.add("tools")
    for path in old.paths.values():
        os.utime(path, (1_700_000_000, 1_700_000_000))
    await _act(gone.id, chat_record.delete_chat)
    report = await _report()
    assert ([c.title for c in report.chats], report.unchanged, report.deleted) == (["tools"], 1, 1)
    assert (await _report(chat_id=old.id)).chats == [] and len((await _report(chat_id=kept.id)).chats) == 1


async def test_nothing_to_compare_is_no_proof(fleet, monkeypatch):
    report = await _report()
    assert report.ready is False and "NOTHING TO COMPARE. This proves nothing" in chat_compare.as_text(report)


async def test_a_failure_of_the_comparison_itself_is_said(fleet, monkeypatch):
    await fleet.add("queue")

    def broken(*_a, **_k):
        raise RuntimeError("x")

    monkeypatch.setattr(cc, "compare", broken)
    chat = (await _report()).chats[0]
    assert chat.verdict == "could not be checked" and "RuntimeError" in chat.why


async def test_the_state_is_asked_at_the_same_moment(fleet):
    chat = await fleet.add("story", agent_default=True)
    state = {"sessionId": chat.native, "busy": True, "queue": [], "elicitations": [], "configOptions": []}
    (fleet.root / "--workspace--" / "acp-chat-state.json").write_text(json.dumps(state))
    found = [d for d in (await _report()).chats[0].differences if d.kind == "state"]
    assert [d.what for d in found if d.reason is None] == ["says something else about a running turn"]


async def test_it_writes_nothing(fleet):
    chat = await fleet.add("story")

    async def all_of_it():
        async with _db() as s:
            return [(r.id, r.next_rev, r.state_rev) for r in (await s.exec(select(Chat))).all()], [
                (r.id, r.journal_offset, r.last_error) for r in (await s.exec(select(ChatSession))).all()]

    before = await all_of_it(), {p: p.read_bytes() for p in chat.paths.values()}
    await _report()
    assert (await all_of_it(), {p: p.read_bytes() for p in chat.paths.values()}) == before


async def test_one_at_a_time(fleet, client):
    _u, auth = await _user(role="admin")
    async with chat_compare._ONE_AT_A_TIME:
        got = await client.get(f"{BASE.removesuffix('/chats')}/core/compare", headers=auth)
    assert got.status_code == 409


async def test_a_sealed_places_words_are_compared_as_they_are_shown(from_before, host_home, flag_on, make_board, make_agent, monkeypatch):  # noqa: F811
    async def no_copy(_agent, **_kw):
        return None

    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(database, "async_session_maker", _db)
    monkeypatch.setattr(chat_compare.sealed_chat_mirror, "refresh", no_copy)
    agent = await make_agent(name="S", slug="place", harness="omp", sealed=True, scopes=["chat:session"],
                             board_id=(await make_board()).id)
    link = "see ![x](https://evil.example/p.png)"
    raw = json.dumps(load("queue")).replace("Second answer. ", link)
    native, paths = lay(sealed_chat_mirror.mirror_root("place"), json.loads(raw))
    async with _db() as s:
        row = Chat(title="sealed", legacy_agent_id=agent.id, native_session_id=native)
        s.add(row)
        await s.flush()
        s.add(ChatSession(chat_id=row.id, native_session_id=native, writer="core"))
        await s.commit()
        chat_id = row.id
    await to_end(source(paths["journal"], chat_id, prepare=chat_journals._source(agent, paths["journal"]).prepare))
    report = await _report()
    assert [c.verdict for c in report.chats] == ["different, explained"], chat_compare.as_text(report)
    # The state file is the place's too.
    async with _db() as s:
        row = await s.get(Chat, chat_id)
        row.native_session_id, row.agent_default = None, True
        await s.commit()
    options = [{"category": "mode", "currentValue": link}]
    (paths["own"].parent / "acp-chat-state.json").write_text(json.dumps({"sessionId": native, "configOptions": options}))
    words = chat_compare.as_text(await _report())
    assert "the state has another mode" in words and "evil.example/p.png" not in words


async def test_the_delay_is_measured_for_what_came_while_the_ingester_was_there(fleet):
    chat = await fleet.add("queue")
    assert chat_compare._delay(await _report()) is None, "what was caught up on says nothing"
    async with _db() as s:
        row = (await s.exec(select(ChatSession))).one()
        row.created_at = datetime(2026, 12, 22, tzinfo=timezone.utc)
        for n, entry in enumerate((await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat.id))).all()):
            entry.created_at = cc.last_words(chat.sides["journal"])[0][entry.source_key] + timedelta(seconds=n)
        await s.commit()
    delay = chat_compare._delay(await _report())
    assert (delay["entries"], delay["median"], delay["max"]) == (6, 3.0, 5.0)
    assert "the slowest 5.0 s (6 entries)" in chat_compare.as_text(await _report())


async def test_the_report_says_every_kind_in_words():
    kinds = set(re.findall(r'(?:Difference|Item)\("([a-z ]+)"', Path(cc.__file__).read_text()))
    assert kinds <= set(chat_compare._NAMES) and asyncio.iscoroutinefunction(chat_compare.compare_all)


@pytest.mark.postgres
async def test_the_shadow_is_compared_while_the_real_record_stays_as_it_is(from_before, host_home, flag_on, make_agent, monkeypatch):  # noqa: F811
    async with _db() as s:
        await s.execute(text("TRUNCATE chat_shadow.chats CASCADE"))
        await s.commit()
    monkeypatch.setattr(settings, "chat_core_mode", "shadow")
    monkeypatch.setattr(database, "async_session_maker", _db)
    agent = await make_agent(name="Omp", slug="omp-a", harness="omp", sealed=False)
    root = host_home / ".mc" / "agents" / "omp-a" / "omp-sessions"
    native, paths = lay(root, load("tools"))
    async with _db() as s:
        row = Chat(title="tools", legacy_agent_id=agent.id, native_session_id=native)
        s.add(row)
        await s.commit()
        chat_id = row.id
    assert (await _report()).chats[0].verdict == "not finished yet"
    await to_end(source(paths["journal"], chat_id))
    report = await _report()
    assert [c.verdict for c in report.chats] == ["different, explained"], chat_compare.as_text(report)
    async with _db() as s:
        assert (await s.exec(select(ChatEvent))).all() == [], "nothing of the core is in the real record"


@pytest.mark.parametrize("name, told", [("a1:s1", "omp-a, journal s1"), ("a1:*", "omp-a, its folder")])
async def test_what_could_not_be_read_at_the_switching_off_is_said(name, told):
    from app.models.chat_record import ChatWordsKept

    there = {"bytes": 5, "sums": []}
    first = ChatWordsKept(id=1, since=utcnow(), journals={"a1:s1": there}, ended_at=utcnow(), ended={name: None, "a1:s2": None})
    now = ChatWordsKept(id=2, since=utcnow(), journals={"a1:s1": there})
    said = chat_compare._measured([first, now], {"a1": "omp-a"})
    assert (said["unknown"], said["unknownEnd"]) == ([], [told]), "a journal that is gone since is nobody's worry"
    assert chat_compare._measured([now], {})["unknownEnd"] == []
    report = chat_compare.Report(utcnow(), utcnow(), "on", words=said)
    assert f"! {told}: could not be read when the new record was switched off" in chat_compare.as_text(report)


async def test_one_that_never_ended_does_not_keep_all_the_others_in_sight(monkeypatch):
    core, today, looked = [], [], []
    for n in range(3000):
        at = NOON + timedelta(seconds=5 * n)
        core.append(cc.Item("agent", "ok", at, at + timedelta(seconds=1)))
        today.append(cc.Item("agent", "ok", at + timedelta(seconds=1), at + timedelta(seconds=1)))
    core[0].until = NOON + timedelta(days=9)
    real = cc._Line.around

    def counted(*a):
        for item in real(*a):
            looked.append(1)
            yield item

    monkeypatch.setattr(cc._Line, "around", counted)
    # Counted, not timed: a busy machine is slow without looking more often.
    assert cc.compare(core, today, []).counts["agent"]["core"] == 3000 and len(looked) <= 3 * 3000


@pytest.mark.parametrize("kind", ["words", "the same words", "figures"])
async def test_a_long_chat_is_looked_up_and_not_searched(monkeypatch, kind):
    """Twice the messages took four times as long: minutes for a long main
    chat, and a move of it would never have found a pause. Also when all say
    the same, and for what has no words."""
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)
    asked = []
    for name in ("_same_message", "_same_as_today"):
        real = getattr(cc, name)
        monkeypatch.setattr(cc, name, lambda a, b, real=real: asked.append(1) or real(a, b))
    count = 3000

    def side():
        def item(i):
            ts = at + timedelta(seconds=5 * i)
            if kind == "figures":
                return cc.Item("reading", "", ts, ts, data={"input": 7, "output": 3})
            return cc.Item("agent", f"answer {i}" if kind == "words" else "ok", ts, ts)
        return [item(i) for i in range(count)]

    assert cc.compare(side(), side(), side()).differences == [] and len(asked) <= 6 * count


# ── The same words again and again ───────────────────────────────────────

NOON = datetime(2026, 12, 22, 12, tzinfo=timezone.utc)
SAME = ("agent", "thought", "operator", "question", "step")


def _ten_times(kind: str, pause: float, *, refs: bool = True, spans=None) -> tuple[list, list, list]:
    """Ten turns with the same words. The core says when a thing began and
    ended, the others when it was written down, a millisecond later."""
    core, today, own, at = [], [], [], NOON
    for n in range(10):
        lasts, waits = spans[n] if spans else (3.8, pause)
        end = at if kind in ("operator", "question") else at + timedelta(seconds=lasts)
        wrote, ref = end + timedelta(milliseconds=1), f"id-{n}"
        data = {"agent": {}, "thought": {}, "operator": {}, "question": {"id": f"el-{n}", "status": "open"},
                "step": {"call": f"c-{n}", "name": "bash", "status": "done", "title": "$ ls", "result": "a.txt"}}[kind]
        words = "" if kind == "step" else "Done."
        core.append(cc.Item(kind, words, at, end, ref if refs else None, f"t{n}", dict(data)))
        today.append(cc.Item(kind, words, wrote, wrote, data=dict(data)))
        if kind != "question":  # the harness writes none down
            own.append(cc.Item(kind, words, wrote, wrote, ref, data=dict(data) | {"failed": False, "images": 0}))
        at = end + timedelta(seconds=waits)
    return core, today, own


def _told(core, today, own) -> list[tuple[str, str]]:
    return sorted((d.kind, d.what) for d in cc.compare(core, today, own).unexplained)


@pytest.mark.parametrize("refs", [True, False], ids=["with ids", "without"])
@pytest.mark.parametrize("pause", [0.0, 0.3, 2.334, 60])
@pytest.mark.parametrize("kind", SAME)
async def test_ten_times_the_same_words_are_ten_pairs(kind, pause, refs):
    """2.3 seconds: the beginning of an answer was nearer to the end of the
    one before than to its own, and each was held against its neighbour."""
    core, today, own = _ten_times(kind, pause, refs=refs)
    assert cc.compare(core, today, own).differences == []


@pytest.mark.parametrize("n", [0, 4, 9])
@pytest.mark.parametrize("pause", [0.3, 2.334, 60])
@pytest.mark.parametrize("kind", SAME)
@pytest.mark.parametrize("refs", [True, False], ids=["with ids", "without"])
async def test_one_wrong_among_ten_the_same_is_the_only_one_named(kind, pause, n, refs):
    def sides():
        return _ten_times(kind, pause, refs=refs)

    theirs = kind != "question"
    core, today, own = sides()
    del core[n]
    lost = "is in the agent's file, not in the new record"
    assert _told(core, today, own) == sorted([(kind, cc.ONLY_TODAY)] + [(kind, lost)] * theirs), "missing in the core"
    core, today, own = sides()
    del core[n], today[n]
    assert _told(core, today, own) == [(kind, lost)] * theirs, "missing on both sides"
    core, today, own = sides()
    del today[n]
    told = [(d.kind, d.what, d.reason) for d in cc.compare(core, today, own).differences]
    assert told == [(kind, cc.ONLY_NEW, cc.OWN_CONFIRMS if theirs else None)], "missing in today's chat"
    core, today, own = sides()
    core.insert(n, copy.deepcopy(core[n]))
    assert len(_told(core, today, own)) >= 1 and {w for _, w in _told(core, today, own)} <= {
        cc.ONLY_NEW, "is in the new record, not in the agent's file"}, "twice in the core"
    core, today, own = sides()
    today.insert(n, copy.deepcopy(today[n]))
    assert _told(core, today, own) == [(kind, cc.ONLY_TODAY)], "twice today"
    if kind == "question":
        return  # its time is the journal's own, and is not compared
    core, today, own = sides()
    late = core[n]
    late.at, late.until = late.at + timedelta(hours=1), late.until + timedelta(hours=1)
    told = _told(core, today, own)
    assert (kind, "has another time than in today's chat") in told and (kind, "has another time than in the agent's file") in told
    assert sum("another time" in what for _, what in told) == 2, "the others have their own"
    if refs:  # a little too late, into the time of the next one: the words hide it, the id does not
        core, today, own = sides()
        core[n].at, core[n].until = core[n].at + timedelta(seconds=7), core[n].until + timedelta(seconds=7)
        assert (kind, "has another time than in the agent's file") in _told(core, today, own)


async def test_two_that_changed_places_are_known_by_their_ids():
    core, today, own = _ten_times("agent", 60)
    a, b = core[2], core[3]
    a.at, a.until, b.at, b.until = b.at, b.until, a.at, a.until
    assert ("agent", "has another time than in the agent's file") in _told(core, today, own)


@pytest.mark.parametrize("n", [0, 4, 9])
async def test_the_one_that_is_left_is_the_one_todays_chat_does_not_have(n):
    """What the agent says by itself after its reply is no loss. Is that the
    one that is missing, the report has to name it and not its neighbour."""
    core, today, own = _ten_times("agent", 0.3, spans=[(0.5, 0.3)] * 10)
    turns = [cc.Item("turn", "", i.at, i.until, None, i.turn, {"trigger": "harness" if k == n else "message"}) for k, i in enumerate(core)]
    del today[n]
    (left,) = [d for d in cc.compare([*turns, *core], today, own).differences if d.kind == "agent"]
    assert (left.what, left.reason) == (cc.ONLY_NEW, cc.GONE_ON)


@pytest.mark.parametrize("pause", [0, 0.3, 1.2, 2.334, 5])
@pytest.mark.parametrize("took", [0.3, 0.9, 1.9])
async def test_the_writing_down_may_take_a_moment(pause, took):
    core, today, own = _ten_times("agent", pause, refs=False)
    for item in (*today, *own):
        item.at += timedelta(seconds=took)
        item.until = item.at
    assert cc.compare(core, today, own).differences == []


async def test_many_ways_to_say_the_same_ten_times():
    rnd = random.Random(11)
    for _ in range(300):
        spans = [(rnd.choice([0, 0.01, 0.4, 1.9, 2.1, 30]), rnd.choice([0, 0.001, 0.2, 1.5, 2.3, 9])) for _ in range(10)]
        kind = rnd.choice(SAME)
        core, today, own = _ten_times(kind, 0, refs=rnd.random() < 0.5, spans=spans)
        for item in core:  # the journal says something about an older one later on
            if item.kind == "agent" and rnd.random() < 0.3:
                item.until += timedelta(seconds=rnd.choice([1, 5, 40]))
        assert cc.compare(core, today, own).differences == [], spans
        gone = rnd.randrange(10)
        del core[gone]
        assert (kind, cc.ONLY_TODAY) in _told(core, today, own), (spans, gone)


async def test_many_answers_in_one_bubble():
    """Twice as many took four times as long, and 4,000 21 seconds."""
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)
    parts = [cc.Item("agent", f"answer {i} " + "x" * 200, at + timedelta(seconds=i), at + timedelta(seconds=i), str(i)) for i in range(8000)]
    glued = cc.Item("agent", "".join(p.text for p in parts), at)
    began = time.monotonic()
    assert cc._parts_of(glued, parts) == parts
    assert time.monotonic() - began < 8, "hundredths of a second on a quiet machine, over 80 when each part is searched"
    assert cc._parts_of(glued, parts[1:]) == [] and cc._parts_of(parts[0], parts[:1]) == []
    assert cc._parts_of(cc.Item("agent", "ab"), [cc.Item("agent", t) for t in ("a", "a", "b", "c")]) != []


async def test_the_nearest_is_the_one_a_search_would_have_found():
    """Against the plain search, with made-up times: before, after, the same
    moment, none."""
    rnd = random.Random(7)
    at = datetime(2026, 12, 22, tzinfo=timezone.utc)
    for _ in range(300):
        items = [cc.Item("agent", "ok", rnd.choice([None, at + timedelta(seconds=rnd.randrange(9))]), ref=str(i)) for i in range(rnd.randrange(1, 9))]
        want, fits = rnd.choice([None, at + timedelta(seconds=rnd.randrange(9))]), {str(i) for i in range(9) if rnd.random() < 0.6}
        found = next((i for i in cc._Line(items).from_the_nearest(want) if i.ref in fits), None)
        plain = [i for i in items if i.ref in fits]
        nearest = min(plain, key=lambda i: cc._near(i, cc.Item("agent", at=want))) if plain else None
        assert (found is None) == (nearest is None)
        assert found is None or cc._near(found, cc.Item("agent", at=want)) == cc._near(nearest, cc.Item("agent", at=want))
