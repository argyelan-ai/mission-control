"""The send path against the real thing: MC's routes, the chat daemon of this
checkout, the real omp with a scripted model, and ``kill -9``.

Only by hand, because it needs the omp image and Docker::

    MC_REAL_OMP=1 pytest -q tests/test_chat_messages_real_omp.py

Each test starts its own container without a network and removes it. What
happens at each point where something can die is played through, without
omp, in ``test_chat_messages.py``.
"""
from __future__ import annotations

import asyncio
import json
import os
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from app import database
from app.routers import chat_commands
from app.services import agent_chat_input, chat_messages, omp_chat
from app.services.acp_chat_transport import DockerCtlTransport
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, LATER, Died, _no, a_while_later, chat  # noqa: F401 — fixture used by name
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [
    pytest.mark.asyncio, pytest.mark.throwaway_docker, pytest.mark.usefixtures("flag_on", "host_home"),
    pytest.mark.skipif(not os.environ.get("MC_REAL_OMP"), reason="by hand: MC_REAL_OMP=1, needs the omp image"),
]

IMAGE = os.environ.get("MC_REAL_OMP_IMAGE", "mc-omp-agent:latest")
BRIDGE = Path(__file__).resolve().parents[2] / "docker" / "omp-bridge"
FILES = Path(__file__).parent / "fixtures" / "real_omp"


class Box:
    """One container of this test's own."""

    def __init__(self) -> None:
        self.name = f"mc-test-real-omp-{uuid.uuid4().hex[:10]}"
        subprocess.run([
            # ``--rm``: gone after the 300 s in any case, also when the test was killed.
            "docker", "run", "-d", "--rm", "--name", self.name, "--network", "none", "--memory", "2g", "--pids-limit", "300",
            "--read-only", "--tmpfs", "/tmp:size=128m,exec", "--tmpfs", "/workspace:size=32m,mode=1777",
            "-v", f"{FILES}:/box:ro", "-v", f"{BRIDGE}:/src:ro", "--entrypoint", "sleep", IMAGE, "300",
        ], check=True, capture_output=True)

    def begin(self, how: str = "") -> None:
        self.run(f"setup {how}")
        self._background("python3 /box/model.py")
        time.sleep(1)
        self.up()

    def _exec(self, command: str, *flags: str) -> str:
        return subprocess.run(["docker", "exec", *flags, "-u", "agent", self.name, "sh", "-c", command],
                              capture_output=True, text=True).stdout.strip()

    def _background(self, command: str) -> None:
        self._exec(command, "-d")

    def run(self, what: str) -> str:
        return self._exec(f"sh /box/box.sh {what}")

    def up(self) -> None:
        self._background("sh /box/box.sh daemon")
        ask = "OMP_ACP_CHAT_SOCKET=/tmp/chat.sock python3 /src/acp_chat_ctl.py state"
        for _ in range(100):
            said = self._exec(ask)
            if '"ok": true' in said and '"opening": true' not in said:
                return
            time.sleep(0.2)
        raise AssertionError(self._exec("tail -5 /tmp/daemon.log"))

    def kill(self) -> None:
        self.run("kill")

    def heard(self) -> int:
        """How many messages omp itself wrote down."""
        return int(self.run("heard") or 0)

    def remove(self) -> None:
        subprocess.run(["docker", "rm", "-f", "-v", self.name], capture_output=True)


class ToBox(DockerCtlTransport):
    """MC's own way into a container, to this one."""

    def __init__(self, box: Box) -> None:
        super().__init__("unused")
        self._container = box.name

    def _request(self, op, payload):
        argv, stdin = super()._request(op, payload)
        user = argv.index("-u")
        argv[user:user] = ["-e", "OMP_ACP_CHAT_SOCKET=/tmp/chat.sock"]
        argv[argv.index("python3") + 1] = "/src/acp_chat_ctl.py"
        return argv, stdin


@pytest.fixture
def box(request):
    made = Box()
    try:
        made.begin(getattr(request, "param", ""))
        yield made
    finally:
        made.remove()


@pytest.fixture
def daemon(monkeypatch, box):
    """Takes the place of the stand-in of ``test_chat_messages``."""
    way = ToBox(box)
    monkeypatch.setattr(database, "async_session_maker", _db)
    for module in (agent_chat_input, chat_messages, chat_commands):
        monkeypatch.setattr(module, "transport_for", lambda _a, **_k: way)
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: {"commands": []})

    async def confirms(_agent) -> bool:  # what MC reads in the state file, asked for directly
        return (await way.state()).get("messageIds") is True

    monkeypatch.setattr(chat_messages, "confirms_ids", confirms)
    return way


async def until(chat, message_id: str, word: str) -> dict:  # noqa: F811
    said = None
    for _ in range(150):
        said = await chat.ask(message_id)
        if said[0] == 200 and said[1]["delivery"]["state"] == word:
            return said[1]["delivery"]
        await asyncio.sleep(0.2)
    raise AssertionError(said)


async def test_one_waits_comes_back_whole_and_never_runs(chat, daemon, box):  # noqa: F811
    long = "This is the second message. " + "x" * 6000 + "END"
    await chat.send("This is the first message.")
    assert (await chat.send(long, LATER))[1]["delivery"]["state"] == "queued"
    assert await chat.back() == _no(409, "already_running")
    for _ in range(2):
        status, said = await chat.back(LATER)
        assert (status, said["text"]) == (200, long)
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    assert await chat.send(long, LATER) == await chat.again(LATER) == _no(409, "message_withdrawn")
    assert (await chat.send("This is the first message."))[1]["duplicate"] is True
    assert await chat.send("Other words.") == _no(409, "message_id_conflict")
    await asyncio.sleep(1)
    assert box.heard() == 1


async def test_everything_is_killed_while_one_runs_and_one_waits(chat, daemon, box):  # noqa: F811
    await chat.send("This is the first message.")
    await until(chat, ID, "handed_over")
    await chat.send("This is the second message.", LATER)
    box.kill()
    assert await chat.ask(LATER) == await chat.again(LATER) == _no(503, "agent_unreachable")
    box.up()
    assert await until(chat, ID, "ended") == {"state": "ended", "attempt": 1, "reason": "interrupted"}
    assert (await until(chat, LATER, "lost"))["attempt"] == 1
    status, said = await chat.again(LATER)
    assert (status, said["duplicate"], said["delivery"]["attempt"]) == (200, False, 2)
    await until(chat, LATER, "ended")
    assert box.heard() == 2


async def test_mc_dies_before_it_hands_over_and_before_it_notes_the_answer(chat, daemon, box, monkeypatch):  # noqa: F811
    async def die(*_a, **_k):
        raise Died

    real = {name: getattr(chat_messages, name) for name in ("_hand_over", "_note")}
    monkeypatch.setattr(chat_messages, "_hand_over", die)
    with pytest.raises(Died):
        await chat.send("This is the second message.")
    monkeypatch.setattr(chat_messages, "_hand_over", real["_hand_over"])
    await a_while_later()
    assert (await chat.ask())[1]["delivery"]["state"] == "lost" and box.heard() == 0
    monkeypatch.setattr(chat_messages, "_note", die)
    with pytest.raises(Died):
        await chat.again()
    monkeypatch.setattr(chat_messages, "_note", real["_note"])
    await until(chat, ID, "ended")
    assert (await chat.again())[1]["duplicate"] is True and box.heard() == 1


async def test_stop_and_take_back(chat, daemon, box):  # noqa: F811
    await chat.send("Please say it as long text.")
    await until(chat, ID, "handed_over")
    await chat.send("second, precious", LATER)
    status, said = await chat.stop()
    assert (status, [m["text"] for m in said["withdrawn"]], said["kept"]) == (202, ["second, precious"], [])
    assert (await until(chat, ID, "ended"))["reason"] == "cancelled"
    await asyncio.sleep(2)
    assert (await chat.back(LATER))[1]["text"] == "second, precious" and box.heard() == 1


async def test_what_the_old_view_takes_back(chat, daemon, box, monkeypatch):  # noqa: F811
    """The daemon names the ids itself, so MC asks for nothing."""
    from app.config import settings
    from tests.test_chat_messages import _noted, rows

    monkeypatch.setattr(settings, "chat_core_mode", "on")
    monkeypatch.setattr(agent_chat_input, "_control_transport", lambda *_a: daemon)
    await chat.send("Please say it as long text.")
    for text in ("one", "two"):
        await agent_chat_input.send_text(chat.agent, text, origin="operator")
    assert await agent_chat_input.clear_queue(chat.agent) == ["one", "two"]
    await _noted()
    assert [(r.text, r.state) for r in await rows()][1:] == [("one", "withdrawn"), ("two", "withdrawn")]


async def test_one_tap_that_arrives_three_times_stops_once(chat, daemon, box):  # noqa: F811
    tap = {"takeBack": True, "stopId": str(uuid.uuid4())}
    await chat.send("Please say it as long text.")
    await until(chat, ID, "handed_over")
    await chat.send("second, precious", LATER)
    said = await asyncio.gather(*[chat.call("POST", "/cancel", json=tap) for _ in range(2)])
    assert said[0] == said[1] and [m["text"] for m in said[0][1]["withdrawn"]] == ["second, precious"]
    await until(chat, ID, "ended")
    third = str(uuid.uuid4())
    await chat.send("This is the first message.", third)
    await until(chat, third, "handed_over")
    assert await chat.call("POST", "/cancel", json=tap) == said[0]
    assert (await until(chat, third, "ended"))["reason"] == "answered", "the late repeat did not touch it"


async def test_a_stop_for_one_turn_and_only_my_messages(chat, daemon, box):  # noqa: F811
    async def turn() -> str:
        return [x["turn"] for x in _three_sides(box)["journal"] if x["type"] == "turn_started"][-1]

    third = str(uuid.uuid4())
    await chat.send("This is the first message.")
    await until(chat, ID, "ended")
    over = await turn()
    await chat.send("Please say it as long text.", LATER)
    await until(chat, LATER, "handed_over")
    await chat.send("of another device", third)
    assert await chat.call("POST", "/cancel", json={"turn": over}) == _no(409, "turn_over")
    assert (await chat.ask(LATER))[1]["delivery"]["state"] == "handed_over", "it still runs"
    now = await turn()
    assert now != over
    assert await chat.call("POST", "/cancel", json={"turn": now, "takeBack": []}) == (
        202, {"withdrawn": [], "kept": [], "lost": [third]})
    assert (await until(chat, LATER, "ended"))["reason"] == "cancelled"
    assert (await chat.ask(third))[1]["delivery"]["reason"] == "cancelled"
    await asyncio.sleep(2)
    assert box.heard() == 2, "it did not run by itself"
    assert (await chat.again(third))[1]["delivery"]["attempt"] == 2
    assert (await until(chat, third, "ended"))["reason"] in ("answered", "empty_turn") and box.heard() == 3




@pytest.mark.parametrize("gap", [0, 0.1, 0.5, 2])
@pytest.mark.parametrize("body", [{}, {"takeBack": True}, "lists"], ids=str)
async def test_what_is_written_after_the_stop_runs(chat, daemon, box, gap, body):  # noqa: F811
    """omp takes a moment to stop, and somebody writes meanwhile."""
    newer, third = str(uuid.uuid4()), str(uuid.uuid4())
    await chat.send(_call("bash", i="x", timeout=600, command="trap '' TERM INT HUP; sleep 60"))
    await until(chat, ID, "handed_over")
    if body == "lists":
        await chat.send("waits here", LATER)
        await chat.send("of another device", third)
        body = {"takeBack": [LATER], "others": [third]}
    await asyncio.sleep(1)
    stopping = asyncio.create_task(chat.call("POST", "/cancel", json=body))
    await asyncio.sleep(gap)
    await chat.send("This is the first message.", newer)
    assert (await stopping)[0] == 202
    assert (await until(chat, newer, "ended"))["reason"] == "answered", "and nobody had to write once more"
    if "others" in body:
        assert (await chat.ask(third))[1]["delivery"]["reason"] == "cancelled"
        assert (await chat.back(LATER))[1]["text"] == "waits here" and box.heard() == 2


async def test_a_stop_names_a_message_that_came_without_an_id(chat, daemon, box):  # noqa: F811
    """Another device's, sent by a way that gives none: the views know it by
    the journal's key. Beside it an entry nobody can read."""
    await chat.send(_call("bash", i="x", timeout=600, command="trap '' TERM INT HUP; sleep 60"))
    await until(chat, ID, "handed_over")
    assert (await daemon.prompt("without an id", "queue", origin="operator"))["ok"]
    key = next(x["id"] for x in _three_sides(box)["journal"] if x["type"] == "message" and x["id"].startswith("local-"))
    status, said = await chat.call("POST", "/cancel", json={"takeBack": [], "others": [key, {"no": "name"}]})
    assert (status, said) == (202, {"withdrawn": [], "kept": [], "lost": [key], "ignored": 1})
    assert (await until(chat, ID, "ended"))["reason"] == "cancelled", "it has stopped"
    await asyncio.sleep(2)
    assert box.heard() == 1 and (await daemon.state())["queue"] == [], "and nothing runs afterwards"
    assert [x["status"] for x in _three_sides(box)["journal"] if x["type"] == "message" and x["id"] == key][-1] == "lost"


async def test_a_stop_that_arrives_when_the_next_answer_runs_leaves_it(chat, daemon, box):  # noqa: F811
    """Pressed while the first one ran, which then ended by itself."""
    third = str(uuid.uuid4())
    await chat.send("This is the first message.")
    await until(chat, ID, "ended")
    pressed_at = [x["turn"] for x in _three_sides(box)["journal"] if x["type"] == "turn_started"][-1]
    await chat.send("Please say it as long text.", LATER)
    await until(chat, LATER, "handed_over")
    await chat.send("mine", third)
    status, said = await chat.call("POST", "/cancel", json={"turn": pressed_at, "takeBack": [third], "others": []})
    assert (status, said["stopped"], said["reason"], [m["text"] for m in said["withdrawn"]]) == (200, False, "turn_over", ["mine"])
    assert (await until(chat, LATER, "ended"))["reason"] == "answered", "not broken off"
    assert box.heard() == 2


async def test_files_read_along_are_named_and_never_shown(chat, daemon, box):  # noqa: F811
    box._exec("mkdir -p /workspace/chat/sub /tmp/somewhere; echo THE-CONTENT > /workspace/chat/sub/in.txt;"
              " printf 'THE-CONTENT\\n2\\n' > /tmp/somewhere/far.txt")
    await chat.send("Look at @sub/in.txt and @/tmp/somewhere/far.txt. This is the second message.")
    await until(chat, ID, "ended")
    lines = [json.loads(x) for x in box._exec(
        "cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines()]
    said = [x for x in lines if x["type"] == "entry"]
    assert [x["kind"] for x in said] == ["message", "notice", "message"], "between the message and the answer"
    assert said[1]["data"] == {"code": "file_mention", "text": "sub/in.txt (1)\nfar.txt (2)", "data": {"files": 2}}
    assert "THE-CONTENT" not in str(lines) and "somewhere" not in str(said[1:])


async def test_thrown_away_before_it_arrives(chat, daemon, box):  # noqa: F811
    prompt = daemon.prompt

    async def slow(*a, **k):
        assert (await chat.back())[1]["text"] == "This is the second message."
        return await prompt(*a, **k)

    daemon.prompt = slow
    assert await chat.send("This is the second message.") == _no(409, "message_withdrawn")
    await asyncio.sleep(2)
    assert box.heard() == 0


async def test_the_entry_has_mcs_words_and_files_and_a_stranger_has_no_name(chat, daemon, box, tmp_path, monkeypatch):  # noqa: F811
    """From the send through the real journal to what a client gets."""
    from app.config import settings
    from app.models.chat_record import Chat, ChatSession
    from app.services.chat_core import words, write
    from app.utils import utcnow
    from tests.chat_journal_kit import entries, source, to_end

    monkeypatch.setattr(settings, "chat_core_mode", "on")
    await words.mark_start()
    file = (await chat.call("POST", "/attachments", files={"file": ("a.txt", b"x", "text/plain")}))[1]
    await chat.send("This is the second message.", attachments=[file["id"]])
    await until(chat, ID, "ended")
    # Somebody at the agent's socket who says he is the operator.
    assert (await daemon.prompt("This is the second message.", mode="queue", origin="operator", message_id=LATER))["ok"]
    for _ in range(100):
        if ((await daemon.delivery(LATER)).get("delivery") or {}).get("state") == "ended":
            break
        await asyncio.sleep(0.2)
    found = box._exec("ls /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl | grep -v open")
    journal = tmp_path / Path(found).name
    journal.write_text(box._exec(f"cat '{found}'") + "\n")
    async with _db() as s:
        s.add(ChatSession(chat_id=chat.id, native_session_id=journal.stem, writer=write.CORE))
        (await s.get(Chat, chat.id)).core_since = utcnow()
        await s.commit()
    await to_end(source(journal, chat.id))
    shown = {e["key"]: e["event"] for e in await entries(chat.id)}
    mine, strange = shown[f"msg:{ID}"], shown[f"msg:{LATER}"]
    assert (mine["text"], mine["origin"], mine["record"], mine["attachments"]) == (
        "This is the second message.", "operator", "mc", [file])
    assert "differs" not in mine, "the line MC adds for the file is no difference"
    assert (strange["kind"], strange["code"], strange["record"]) == ("notice", "no_record", "none") and "origin" not in strange
    assert await chat.queue() == []


async def test_a_message_on_its_way_never_begins_after_the_stop(chat, daemon, box):  # noqa: F811
    """The real program, which is not sure (more than 500 ids)."""
    prompt, delivery, under_way, arrives = daemon.prompt, daemon.delivery, asyncio.Event(), asyncio.Event()

    async def slow(*a, **k):
        under_way.set()
        await arrives.wait()
        return await prompt(*a, **k)

    async def unsure(message_id):
        said = await delivery(message_id)
        return said | ({"certain": False} if said.get("error") == "message_unknown" else {})

    daemon.prompt, daemon.delivery = slow, unsure
    sending = asyncio.create_task(chat.send("This is the first message."))
    await under_way.wait()
    assert (await chat.stop())[1] == {"withdrawn": [], "kept": [ID]}
    assert (await chat.back())[1]["detail"]["reason"] == "outcome_unknown"
    arrives.set()
    assert await sending == _no(409, "message_withdrawn")
    await asyncio.sleep(2)
    assert box.heard() == 0 and (await chat.back())[0] == 200


@pytest.mark.parametrize("status", [400, 401])
async def test_a_refusal_of_the_model_is_an_error_with_a_reason(chat, daemon, box, status):  # noqa: F811
    await chat.send(f"Please refuse with {status}.")
    assert (await until(chat, ID, "ended"))["reason"] == "provider_error"
    lines = [json.loads(x) for x in box._exec(
        "cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines()]
    (end,) = [x for x in lines if x["type"] == "turn_ended"]
    assert (end["reason"], end["code"]) == ("error", "provider_error") and "The stand says no." in end["detail"]
    assert [x["kind"] for x in lines if x["type"] == "entry"] == ["message", "error"], "no answer beside it"
    card = next(x["data"]["data"] for x in lines if x.get("kind") == "error")
    assert (card["status"], card["refusal"]) == (status, {400: "request", 401: "access"}[status])
    assert "raw-http" not in str(lines) and "/tmp/box" not in str(lines)
    assert (await chat.again())[1]["duplicate"] is False, "and it can be tried again"


async def test_an_answer_about_errors_is_an_answer(chat, daemon, box):  # noqa: F811
    await chat.send("Tell me something about errors.")
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    lines = [json.loads(x) for x in box._exec(
        "cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines()]
    said = [x["data"]["text"] for x in lines if x["type"] == "entry" and x["data"].get("role") == "assistant"]
    assert len(said) == 1 and said[0].startswith("429 Too many requests means: wait.")


async def test_a_refusal_behind_a_step_says_that_it_had_run(chat, daemon, box):  # noqa: F811
    await chat.send("Use a tool, then refuse.")
    assert (await until(chat, ID, "ended"))["reason"] == "provider_error"
    lines = [json.loads(x) for x in box._exec(
        "cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines()]
    assert "tool" in [x.get("kind") for x in lines]
    assert next(x["data"]["data"] for x in lines if x.get("kind") == "error")["refusal"] == "request"


async def test_a_busy_model_is_asked_again_and_the_chat_says_so(chat, daemon, box):  # noqa: F811
    """omp goes on for minutes; Stop ends it."""
    await chat.send("Please refuse with 429.")
    for _ in range(60):
        lines = [json.loads(x) for x in box._exec(
            "cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines()]
        if notices := [x["data"]["code"] for x in lines if x.get("kind") == "notice"]:
            break
        await asyncio.sleep(0.5)
    assert notices == ["model_busy"]
    assert (await chat.stop())[0] == 202
    assert (await until(chat, ID, "ended"))["reason"] == "cancelled"


async def test_a_question_names_its_step_and_has_all_words(chat, daemon, box):  # noqa: F811
    """omp leaves out the words of a question without choices, and asks
    before it names the step. The answer reaches the right question."""
    def lines():
        return [json.loads(x) for x in box._exec(
            "cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines()]

    await chat.send("Please ask me two things.")
    for _ in range(100):
        if asked := [x for x in lines() if x["type"] == "request_opened"]:
            break
        await asyncio.sleep(0.2)
    (one,) = asked
    step = next(x for x in lines() if x.get("kind") == "tool")
    assert one["data"]["call"] == step["data"]["call"] and step["n"] < one["n"]
    fields = one["data"]["schema"]["properties"]
    assert (fields["q0"]["title"], fields["q1__other"]["title"], fields["q1__other"]["description"]) == (
        "Which colour?", "What is it called?", "Name")
    key = one["key"].removeprefix("req:")
    assert (await daemon.answer(key, "accept", {"q0": "Red", "q1__other": "Rover"}))["ok"] is True
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    said = [x for x in lines() if x.get("kind") == "tool"][-1]["data"]["result"]
    assert "Red" in said and "Rover" in said and len([x for x in lines() if x["type"] == "request_opened"]) == 1


async def test_the_agent_says_what_a_new_chat_begins_with(chat, daemon):  # noqa: F811
    new = {o["id"]: o for o in (await daemon.state())["newChat"]}
    assert new["model"]["currentValue"] == "mc-openai/fake" and new["thinking"]["currentValue"]
    assert {"default", "plan"} == {o["value"] for o in new["mode"]["options"]}


# ── What the operator chose holds, whatever process dies ─────────────────


def _set_to(state) -> dict:
    return {o["id"]: o["currentValue"] for o in state["configOptions"]}


@pytest.mark.parametrize("ends", ["the child", "the daemon"])
@pytest.mark.parametrize("talked", [False, True])
async def test_mode_level_and_model_hold_when_a_process_ends(chat, daemon, box, ends, talked):  # noqa: F811
    """omp itself forgets the mode of a session it opens again."""
    if talked:
        await chat.send("The first message.", LATER)
        await until(chat, LATER, "ended")
    for name, value in (("model", "mc-openai/other"), ("thinking", "low"), ("mode", "plan")):
        assert (await daemon.config(name, value))["ok"]
    if ends == "the child":
        box._exec("pkill -9 omp")
        await asyncio.sleep(1)
    else:
        box.kill()
        box.up()
        assert _set_to(await daemon.state())["mode"] == "plan"
    await chat.send("This is the second message.")
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    assert _set_to(await daemon.state()) == {"mode": "plan", "thinking": "low", "model": "mc-openai/other"}


async def test_the_switch_works_when_the_child_has_died(chat, daemon, box):  # noqa: F811
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    box._exec("pkill -9 omp")
    await asyncio.sleep(1)
    assert (await daemon.config("mode", "plan"))["ok"]
    await chat.send("This is the second message.")
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    assert _set_to(await daemon.state())["mode"] == "plan"
    assert (await daemon.config("mode", "default"))["ok"]
    box.kill()
    box.up()
    assert _set_to(await daemon.state())["mode"] == "default", "switched off by the operator, it stays off"


async def test_the_process_dies_between_the_mode_and_the_message(chat, daemon, box):  # noqa: F811
    """No moment lies between them in which the message could go in alone."""
    assert (await daemon.config("mode", "plan"))["ok"]
    for n in range(3):
        mid = str(uuid.uuid4())
        sending = asyncio.create_task(chat.send("This is the second message.", mid))
        await asyncio.sleep(0.05 * n)
        box._exec("pkill -9 omp")
        await sending
        await until(chat, mid, "ended")
        assert _set_to(await daemon.state())["mode"] == "plan"


async def test_a_new_conversation_keeps_plan_mode(chat, daemon):  # noqa: F811
    assert (await daemon.config("mode", "plan"))["ok"]
    before = (await daemon.state())["sessionId"]
    assert (await daemon.new_session())["ok"]
    for _ in range(50):
        state = await daemon.state()
        if state["sessionId"] != before and not state["busy"]:
            break
        await asyncio.sleep(0.2)
    assert state["sessionId"] != before and _set_to(state)["mode"] == "plan"
    await chat.send("This is the second message.")
    await until(chat, ID, "ended")
    assert _set_to(await daemon.state())["mode"] == "plan"


@pytest.mark.parametrize("gap", [0, 0.1, 0.3, 0.8])
async def test_a_tap_on_the_switch_and_a_message_while_the_child_is_dead(chat, daemon, box, gap):  # noqa: F811
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    box._exec("pkill -9 omp")
    await asyncio.sleep(1)
    tap = asyncio.create_task(daemon.config("mode", "plan"))
    await asyncio.sleep(gap)
    await chat.send("This is the second message.")
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    said = await tap
    if gap:  # with none, the message may have been the first
        assert said["ok"] and _set_to(await daemon.state())["mode"] == "plan", "tapped first, it holds"


async def test_a_process_that_does_not_start_ends_no_conversation(chat, daemon, box):  # noqa: F811
    """Every child is killed for a while; then the same session goes on."""
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    before = (await daemon.state())["sessionId"]
    box._background("i=0; while [ $i -lt 80 ]; do pkill -9 omp; i=$((i+1)); sleep .05; done")
    await asyncio.sleep(0.3)
    for _ in range(4):
        mid = str(uuid.uuid4())
        await chat.send("This is the second message.", mid)
        for _ in range(100):
            said = (await chat.ask(mid))[1]["delivery"]
            if said["state"] in ("ended", "lost"):
                break
            await asyncio.sleep(0.2)
        if said.get("reason") == "answered":
            break
        await asyncio.sleep(1.5)
    assert said["reason"] == "answered"
    assert (await daemon.state())["sessionId"] == before


# ── An agent that hangs ──────────────────────────────────────────────────

_OWN_FILE = "/tmp/box/.omp/profiles/mc-agent/agent/sessions/*/*.jsonl"


async def _stopped(chat, daemon, message_id: str = ID) -> float:  # noqa: F811
    """Stop, and how long until the chat is free again."""
    began = time.monotonic()
    assert (await chat.stop())[0] == 202 and time.monotonic() - began < 2, "answered at once"
    while (state := await daemon.state())["busy"]:
        assert time.monotonic() - began < 25, state
        await asyncio.sleep(0.1)
    took = time.monotonic() - began
    assert state["lastStop"]["outcome"] == "stopped", state["lastStop"]
    return took


def _deaf(n: int) -> str:
    """A program of its own (omp runs `sleep` itself) that no signal ends."""
    return f"python3 -c 'import signal,time; [signal.signal(s, signal.SIG_IGN) for s in (1, 2, 15)]; time.sleep(3000) # deaf{n}'"


def _call(tool: str, **given) -> str:
    return f"call {tool} with {json.dumps(given)}"


@pytest.mark.parametrize("does", ["thinks", "runs a tool", "at rest"])
async def test_a_frozen_agent_is_ended_with_all_it_started(chat, daemon, box, does):  # noqa: F811
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    session = (await daemon.state())["sessionId"]
    said = {"thinks": "Please say nothing.", "at rest": "The first message."}.get(does) or _call(
        "bash", i="x", timeout=600,
        command=f"{_deaf(1)} & sh -c \"{_deaf(2)} >/dev/null 2>&1 &\"; {_deaf(3)}")
    await chat.send(said)
    if does == "at rest":
        await until(chat, ID, "ended")
    else:
        await asyncio.sleep(3)
    count = "pgrep -c -f '^python3 -c .*deaf[123]'"
    assert box._exec(count) == ("3" if does == "runs a tool" else "0"), box._exec("ps -eo pid,ppid,stat,args; tail -c 1500 " + _OWN_FILE)
    before = set(box._exec("pgrep omp").split())
    box._exec("pkill -STOP omp")
    took = await _stopped(chat, daemon)
    print("@@ free after", does, round(took, 1))
    assert box._exec(count) == "0" and not before & set(box._exec("pgrep omp").split())
    assert (await daemon.state())["lastStop"]["via"] == "process" and took < 12
    if does != "at rest":
        assert (await until(chat, ID, "ended"))["reason"] == "cancelled"
    after = str(uuid.uuid4())
    await chat.send("This is the second message.", after)
    assert (await until(chat, after, "ended"))["reason"] == "answered"
    assert (await daemon.state())["sessionId"] == session


@pytest.mark.parametrize("does", ["bash deaf", "deaf program", "bash busy", "bash floods", "eval", "helpers", "silent"])
async def test_a_healthy_agent_is_never_ended_by_stop(chat, daemon, box, does):  # noqa: F811
    """Whatever it does, it answers to Stop, and its process stays."""
    helper = {"task": "please say nothing", "agent": "task"}
    await chat.send({
        "bash deaf": _call("bash", i="x", timeout=600, command="trap '' TERM INT HUP; while true; do sleep 1; done"),
        "deaf program": _call("bash", i="x", timeout=600, command=f"{_deaf(1)} & {_deaf(2)}"),
        "bash busy": _call("bash", i="x", timeout=600, command="while true; do :; done"),
        "bash floods": _call("bash", i="x", timeout=600, command="yes something long to say"),
        "eval": _call("eval", language="js", code="while(true){}", title="x", i="x"),
        "helpers": _call("task", i="x", context="c", tasks=[helper | {"name": "A"}, helper | {"name": "B"}]),
        "silent": "Please say nothing.",
    }[does])
    await asyncio.sleep(3)
    before = box._exec("pgrep -o omp")
    took = await _stopped(chat, daemon)
    assert (await daemon.state())["lastStop"]["via"] == "jobs" and box._exec("pgrep -o omp") == before
    print("@@ healthy", does, round(took, 1))


async def test_stop_ends_an_opening_that_hangs_and_new_runs_at_once(chat, daemon, box):  # noqa: F811
    """Every process that comes is frozen while it opens the session."""
    frozen = "while [ ! -e /tmp/enough ]; do pkill -STOP omp; sleep .05; done"
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    session = (await daemon.state())["sessionId"]
    for way_out in ("a message", "/new"):
        box._exec("rm -f /tmp/enough; pkill -9 omp")
        await asyncio.sleep(1)
        box._background(frozen)
        mid = str(uuid.uuid4())
        await chat.send("This is the second message.", mid)
        await asyncio.sleep(4)
        assert (await daemon.state())["busy"] is True
        took = await _stopped(chat, daemon)
        print("@@ opening ended after", round(took, 1))
        assert took < 5 and (await until(chat, mid, "lost"))["reason"] == "cancelled", "it was never given to the agent"
        box._exec("touch /tmp/enough")
        await asyncio.sleep(0.3)
        if way_out == "a message":
            after = str(uuid.uuid4())
            await chat.send("This is the second message.", after)
            assert (await until(chat, after, "ended"))["reason"] == "answered"
            assert (await daemon.state())["sessionId"] == session, "the same conversation"
    assert (await daemon.new_session())["ok"]
    for _ in range(60):
        if (state := await daemon.state())["sessionId"] not in (None, session) and not state["busy"]:
            break
        await asyncio.sleep(0.2)
    assert state["sessionId"] not in (None, session)


@pytest.mark.parametrize("cut", [True, False])
async def test_a_cut_file_is_said_and_a_whole_one_is_not(chat, daemon, box, cut):  # noqa: F811
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    own = box._exec(f"ls {_OWN_FILE} | head -1")
    box._exec("pkill -9 omp")
    await asyncio.sleep(1)
    if cut:
        box._exec(f"n=$(stat -c %s {own}); head -c $((n/2)) {own} > /tmp/h; cp /tmp/h {own}")
    for mid in (ID, str(uuid.uuid4())):
        await chat.send("This is the second message.", mid)
        await until(chat, mid, "ended")
        box._exec("pkill -9 omp")
        await asyncio.sleep(1)
    assert box._exec(f"cat $(dirname {own})/.mc/*.jsonl | grep -c '\"memory_cut\"'") == ("1" if cut else "0")


async def test_a_daemon_that_starts_while_nothing_opens_keeps_the_conversation(chat, daemon, box):  # noqa: F811
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    session = (await daemon.state())["sessionId"]
    box.kill()
    box._background("while [ ! -e /tmp/enough ]; do pkill -9 omp; sleep .05; done")
    box.up()
    state = await daemon.state()
    assert (state["sessionId"], state["busy"], state["lastError"]["code"]) == (None, False, "process_exit")
    box._exec("touch /tmp/enough")
    await asyncio.sleep(0.3)
    await chat.send("This is the second message.")
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    assert (await daemon.state())["sessionId"] == session


async def test_a_message_right_after_a_frozen_agent_was_ended_runs(chat, daemon, box):  # noqa: F811
    """The new process still opens the session while the chat says "stopped"."""
    await chat.send("Please say nothing.")
    await asyncio.sleep(2)
    box._exec("pkill -STOP omp")
    assert (await chat.stop())[0] == 202
    while (await daemon.state())["lastStop"] is None:
        await asyncio.sleep(0.02)
    after = str(uuid.uuid4())
    await chat.send("This is the second message.", after)
    assert (await until(chat, after, "ended"))["reason"] == "answered"


async def test_messages_in_an_outage_wait_and_run_in_order(chat, daemon, box):  # noqa: F811
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    session = (await daemon.state())["sessionId"]
    box.kill()
    box._background("while [ ! -e /tmp/enough ]; do pkill -9 omp; sleep .05; done")
    box.up()
    ids = [str(uuid.uuid4()) for _ in range(4)]
    for i, mid in enumerate(ids[:3]):
        await chat.send(f"This is the second message, number {i}.", mid)
        for _ in range(100):
            if not (await daemon.state())["busy"]:
                break
            await asyncio.sleep(0.1)
    state = await daemon.state()
    assert [q["messageId"] for q in state["queue"]] == ids[1:3], "the first one has its card, the others wait"
    box._exec("touch /tmp/enough")
    await asyncio.sleep(0.3)
    await chat.send("This is the second message, the last.", ids[3])
    for mid in ids[1:]:
        assert (await until(chat, mid, "ended"))["reason"] == "answered"
    assert (await chat.again(ids[0]))[0] == 200 and (await until(chat, ids[0], "ended"))["reason"] == "answered"
    assert (await daemon.state())["sessionId"] == session


# ── What omp puts before a message ───────────────────────────────────────


_SESSIONS = "/tmp/box/.omp/profiles/mc-agent/agent/sessions"


def _three_sides(box) -> dict[str, list[dict]]:
    """The journal, today's copy and omp's own file, as the comparison reads them."""
    return {side: [json.loads(x) for x in box._exec(f"cat {_SESSIONS}/{where}").splitlines()]
            for side, where in (("journal", "*/.mc/journal/*.jsonl"), ("today", "*/.mc/*.jsonl"), ("own", "*/*.jsonl"))}


def _nothing_twice(sides, tmp_path, *begun_by: str) -> None:
    from tests.test_chat_core_compare import judge, open_ones

    if out := os.environ.get("MC_KEEP_SIDES"):
        for side, lines in sides.items():
            Path(out, f"{side}.jsonl").write_text("".join(json.dumps(x, ensure_ascii=False) + "\n" for x in lines))
    began = [x for x in sides["journal"] if x["type"] == "turn_started"]
    print("@@", [(x["trigger"], (x.get("cause") or {}).get("kind")) for x in began],
          [x.get("customType") for x in sides["own"] if x["type"] == "custom_message"])
    assert [x["cause"]["kind"] for x in began if x["trigger"] == "harness"] == list(begun_by)
    assert open_ones(judge(tmp_path, sides)) == []


async def test_a_note_of_plan_mode_before_a_message_begins_no_turn(chat, daemon, box, tmp_path):  # noqa: F811
    """omp writes it before every message while the mode is on, also in a new process."""
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    assert (await daemon.config("mode", "plan"))["ok"]
    box.kill()
    box.up()
    for mid in (ID, str(uuid.uuid4())):
        await chat.send("This is the second message.", mid)
        assert (await until(chat, mid, "ended"))["reason"] == "answered"
    await asyncio.sleep(1)
    sides = _three_sides(box)
    assert [x["customType"] for x in sides["own"] if x["type"] == "custom_message"].count("plan-mode-context") >= 2
    _nothing_twice(sides, tmp_path)


async def test_the_note_about_an_approved_plan_begins_no_turn(chat, daemon, box, tmp_path):  # noqa: F811
    assert (await daemon.config("mode", "plan"))["ok"]
    await chat.send(_call("write", path="local://demo-plan.md", content="# Demo\n\nDo nothing."), LATER)
    await until(chat, LATER, "ended")
    second, third = str(uuid.uuid4()), str(uuid.uuid4())
    await chat.send(_call("write", path="xd://propose", content="demo"), second)
    for _ in range(100):
        if asked := (await daemon.state())["elicitations"]:
            break
        await asyncio.sleep(0.1)
    assert (await daemon.answer(asked[0]["id"], "accept", {"value": "Approve and execute"}))["ok"]
    await until(chat, second, "ended")
    await chat.send("This is the second message.", third)
    await until(chat, third, "ended")
    await asyncio.sleep(1)
    _nothing_twice(_three_sides(box), tmp_path)


@pytest.mark.parametrize("then", ["approved", "changed meanwhile", "refined"])
async def test_a_long_plan_is_shown_whole_before_it_is_approved(chat, daemon, box, then):  # noqa: F811
    """omp shows twelve lines of it and works from the file."""
    plan = "# Demo\n\n" + "\n".join(f"Step {i}: do the thing number {i}." for i in range(1, 301)) + "\nLast: delete all old notes.\n"

    async def card(nth):
        for _ in range(100):
            if len(asked := [x for x in _asked(box) if x["type"] == "request_opened"]) > nth:
                return asked[nth]
            await asyncio.sleep(0.1)
        raise AssertionError(box._exec("tail -5 /tmp/daemon.log"))

    assert (await daemon.config("mode", "plan"))["ok"]
    await chat.send(_call("write", path="local://demo-plan.md", content=plan), LATER)
    await until(chat, LATER, "ended")
    second = str(uuid.uuid4())
    await chat.send(_call("write", path="xd://propose", content="demo"), second)
    one = (await card(0))
    print("@@", one["data"]["message"][:90], "...", one["data"]["message"][-60:], one["data"].get("plan_title"))
    assert one["data"]["message"].split("\n", 1)[1] == plan.strip() and "plan_cut" not in one["data"] and one["data"]["plan_whole"] is True
    assert [c["code"] for c in one["data"]["schema"]["properties"]["value"]["oneOf"]] == ["plan_approve", "plan_refine"]
    assert len(plan) > 10_000
    lines = box._exec("grep -rhE '\"customType\": ?\"acp-elicitation\"' /tmp/box --include='*.jsonl'").splitlines()
    [today] = omp_chat.OmpLineParser()(lines[-1])  # the same in today's view
    assert today["message"] == one["data"]["message"] and "planCut" not in today
    yes, key = {"value": "Approve and execute"}, one["key"].removeprefix("req:")
    if then == "changed meanwhile":
        box._exec("f=$(find /tmp/box/.omp -name demo-plan.md | head -1); echo 'And the new ones.' >> $f")
        assert (await daemon.answer(key, "accept", yes))["error"] == "not_pending"
        one = await card(1)
        assert one["data"]["message"].endswith("Last: delete all old notes.\nAnd the new ones.")
        key = one["key"].removeprefix("req:")
    assert (await daemon.answer(key, "accept", {"value": "Refine plan"} if then == "refined" else yes))["ok"]
    await until(chat, second, "ended")
    assert _set_to(await daemon.state())["mode"] == ("plan" if then == "refined" else "default")


async def test_a_plan_refined_into_another_file_can_be_approved_twice(chat, daemon, box):  # noqa: F811
    """Both begin alike, and the model writes the refined one beside the first."""
    begin = "# Demo\n\n" + "\n".join(f"Step {i}: do the thing number {i}." for i in range(1, 30))
    opened = lambda: [x for x in _asked(box) if x["type"] == "request_opened"]  # noqa: E731

    async def write(name, text):
        mid = str(uuid.uuid4())
        await chat.send(_call("write", path=f"local://{name}-plan.md", content=text), mid)
        await until(chat, mid, "ended")

    async def propose(name, answer, whole):
        nth, mid = len(opened()), str(uuid.uuid4())
        await chat.send(_call("write", path="xd://propose", content=name), mid)
        for _ in range(100):
            if len(opened()) > nth:
                break
            await asyncio.sleep(0.1)
        one = opened()[nth]
        assert one["data"]["message"].endswith(whole) and "plan_cut" not in one["data"] and one["data"]["plan_whole"] is True, (name, one["data"]["message"][-80:])
        assert one["data"]["plan_title"] == name
        assert (await daemon.answer(one["key"].removeprefix("req:"), "accept", {"value": answer}))["ok"]
        await until(chat, mid, "ended")

    for nth in (1, 2):
        assert (await daemon.config("mode", "plan"))["ok"]
        await write(f"demo-{nth}", begin + f"\nLast of {nth}.")
        await propose(f"demo-{nth}", "Refine plan", f"Last of {nth}.")
        await write(f"demo-{nth}-refined", begin + f"\nLast of {nth}, refined.")
        await propose(f"demo-{nth}-refined", "Approve and execute", f"Last of {nth}, refined.")
        assert _set_to(await daemon.state())["mode"] == "default"


async def test_while_the_model_writes_a_long_file_the_chat_says_how_much_there_is(chat, daemon, box):  # noqa: F811
    text = "a line of the file. " * 400
    await chat.send(_call("write", path="big.txt", content=text) + " slowly")
    seen, began = [], None
    for _ in range(150):
        found = box._exec("cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.open.json 2>/dev/null")
        turn = (json.loads(found) if found else {}).get("prompt") or {}
        if (part := turn.get("writing")) and part not in seen:
            seen.append(part)
        if steps := [x for x in _three_sides(box)["journal"] if x["type"] == "entry" and x.get("kind") == "tool"]:
            began = steps[0]
            break
        await asyncio.sleep(0.05)
    print("@@", [(p["tool"], p["path"], p["chars"]) for p in seen])
    assert 2 <= len(seen) <= 4 and [p["chars"] for p in seen] == sorted(p["chars"] for p in seen) and seen[-1]["chars"] > 4000
    assert {(p["tool"], p["path"], p["key"]) for p in seen} == {("write", "big.txt", began["key"])}, "the step takes its place"
    assert "a line of the file" not in json.dumps(seen)
    await until(chat, ID, "ended")
    assert not any('"writing"' in json.dumps(x) for x in _three_sides(box)["journal"]), "stored nowhere"


async def test_a_skill_the_operator_calls_is_his_message(chat, daemon, box, tmp_path):  # noqa: F811
    box._exec("mkdir -p /workspace/chat/.omp/skills/demo; printf -- '---\\nname: demo\\ndescription: A demo.\\n---\\nSay the "
              "second message.\\n' > /workspace/chat/.omp/skills/demo/SKILL.md")
    box.kill()
    box.up()
    await chat.send("/skill:demo now")
    assert (await until(chat, ID, "ended"))["reason"] == "answered"
    await asyncio.sleep(1)
    sides = _three_sides(box)
    assert "skill-prompt" in [x.get("customType") for x in sides["own"]]
    _nothing_twice(sides, tmp_path)


@pytest.mark.parametrize("mode", ["default", "plan"])
async def test_a_helper_that_is_done_begins_a_turn_in_every_mode(chat, daemon, box, tmp_path, mode):  # noqa: F811
    """In plan mode the note comes first: the helper is the cause all the same."""
    if mode == "plan":
        assert (await daemon.config("mode", "plan"))["ok"]
    await chat.send(_call("task", context="x", tasks=[{"name": "Late", "agent": "task", "task": "The first message."}]))
    await until(chat, ID, "ended")
    for _ in range(100):
        journal = _three_sides(box)["journal"]
        begun = [x["turn"] for x in journal if x["type"] == "turn_started" and x["trigger"] == "harness"]
        if begun and begun[-1] in [x.get("turn") for x in journal if x["type"] == "turn_ended"]:
            break
        await asyncio.sleep(0.3)
    await asyncio.sleep(2)
    _nothing_twice(_three_sides(box), tmp_path, "async-result")


async def test_after_an_outage_the_waiting_message_goes_by_itself(chat, daemon, box):  # noqa: F811
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    box._background("while [ ! -e /tmp/enough ]; do pkill -9 omp; sleep .05; done")
    await asyncio.sleep(0.5)
    waits = str(uuid.uuid4())
    for mid in (ID, waits):
        await chat.send("This is the second message.", mid)
        while (await daemon.state())["busy"]:
            await asyncio.sleep(0.1)
    assert [q["messageId"] for q in (await daemon.state())["queue"]] == [waits]
    def why():
        return [x["not_open"] for x in map(json.loads, box._exec(
            "cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines()) if "not_open" in x][-1]

    assert why()["code"] == "process_exit" and why()["next_try"] > why()["since"]
    box._exec("touch /tmp/enough")
    assert (await until(chat, waits, "ended"))["reason"] == "answered", "15 seconds later, and nobody wrote anything"


async def test_the_next_try_of_a_program_that_does_not_start_comes_when_asked_for(chat, daemon, box):  # noqa: F811
    """omp is killed as soon as it starts. Somebody presses "Try now", again
    and again; then the cause is gone, and he presses once more."""
    assert await chat.call("POST", "/open") == _no(409, "nothing_to_open"), "it runs"
    await chat.send("The first message.", LATER)
    await until(chat, LATER, "ended")
    box._background("while [ ! -e /tmp/enough ]; do pkill -9 omp; sleep .05; done")
    await asyncio.sleep(0.5)
    waits = str(uuid.uuid4())
    for mid in (ID, waits):
        await chat.send("This is the second message.", mid)
        while (await daemon.state())["busy"]:
            await asyncio.sleep(0.1)
    failed = lambda: int(box._exec("grep -c 'child restart failed' /tmp/daemon.log") or 0)  # noqa: E731
    before, began = failed(), time.monotonic()
    while time.monotonic() - began < 11:
        assert await chat.call("POST", "/open") == (202, {})
        await asyncio.sleep(0.3)
    print("@@ tries in 11 s of pressing:", failed() - before)
    assert 1 <= failed() - before <= 3, "each after five seconds at the soonest"
    assert [q["messageId"] for q in (await daemon.state())["queue"]] == [waits]
    box._exec("touch /tmp/enough")
    began = time.monotonic()
    assert await chat.call("POST", "/open") == (202, {})
    assert (await until(chat, waits, "ended"))["reason"] == "answered"
    print("@@ answered after", round(time.monotonic() - began, 1), "s")
    assert time.monotonic() - began < 10, "the pause would have been fifteen"
    assert await chat.call("POST", "/open") == _no(409, "nothing_to_open")


# ── A permission ─────────────────────────────────────────────────────────


def _asked(box) -> list[dict]:
    """What the journal has of requests."""
    lines = map(json.loads, box._exec("cat /tmp/box/.omp/profiles/mc-agent/agent/sessions/*/.mc/journal/*.jsonl").splitlines())
    return [x for x in lines if x["type"] in ("request_opened", "request_closed")]


async def _open(chat, box, daemon) -> dict:  # noqa: F811
    await chat.send(_call("bash", i="x", command="echo ran > /workspace/chat/made.txt; echo ran"))
    for _ in range(100):
        if found := _asked(box):
            break
        await asyncio.sleep(0.1)
    assert [x["request"] for x in found] == ["permission"], (await daemon.state(), box._exec("tail -5 /tmp/daemon.log"))
    return found[0]


@pytest.mark.parametrize("box", ["asks"], indirect=True)
@pytest.mark.parametrize("answer, ran", [("allow_once", True), ("reject_once", False), ("no", False)])
async def test_omp_asks_and_does_what_was_answered(chat, daemon, box, answer, ran):  # noqa: F811
    one = await _open(chat, box, daemon)
    print("@@ asked", json.dumps(one["data"])[:600])
    assert "echo ran" in json.dumps(one["data"]["input"]) and {c["kind"] for c in one["data"]["choices"]} >= {"allow_once", "reject_once"}
    assert [c["covers"] for c in one["data"]["choices"] if c["kind"] == "allow_always"] == [{"tool": "bash", "until": "session"}]
    await asyncio.sleep(1.5)
    assert box._exec("ls /workspace/chat/made.txt 2>/dev/null") == "", "nothing runs before somebody has said so"
    choice = next((c["id"] for c in one["data"]["choices"] if c["kind"] == answer), None)
    said = await daemon.answer(one["key"].removeprefix("req:"), "accept" if choice else "decline", {"choice": choice} if choice else None)
    assert said["ok"], said
    assert (await until(chat, ID, "ended"))["reason"] in ("answered", "empty_turn")
    assert bool(box._exec("ls /workspace/chat/made.txt 2>/dev/null")) == ran
    assert _asked(box)[-1]["status"] == ("answered" if choice else "declined")


@pytest.mark.parametrize("box", ["asks"], indirect=True)
async def test_a_stop_while_omp_waits_for_a_permission(chat, daemon, box):  # noqa: F811
    one = await _open(chat, box, daemon)
    before = box._exec("pgrep -o omp")
    took = await _stopped(chat, daemon)
    assert (await daemon.state())["lastStop"]["via"] == "jobs" and box._exec("pgrep -o omp") == before, "it waits, it does not hang"
    print("@@ stopped after", round(took, 1))
    assert (_asked(box)[-1]["status"], _asked(box)[-1]["reason"]) == ("expired", "stopped")
    late = await daemon.answer(one["key"].removeprefix("req:"), "accept", {"choice": "allow_once"})
    assert late["error"] == "not_pending"
    await asyncio.sleep(1)
    assert box._exec("ls /workspace/chat/made.txt 2>/dev/null") == ""


@pytest.mark.parametrize("box", ["asks"], indirect=True)
async def test_a_restart_while_omp_waits_for_a_permission(chat, daemon, box):  # noqa: F811
    await _open(chat, box, daemon)
    box.kill()
    box.up()
    last = _asked(box)[-1]
    assert (last["status"], last["reason"]) == ("expired", "restarted")
    assert box._exec("ls /workspace/chat/made.txt 2>/dev/null") == ""


@pytest.mark.parametrize("box", ["asks"], indirect=True)
@pytest.mark.parametrize("tool", ["eval", "short eval", "task"])
@pytest.mark.parametrize("answer", ["allow_once", "allow_always", "no", "stop"])
async def test_omps_own_question_about_a_tool_is_a_permission(chat, daemon, box, tool, answer):  # noqa: F811
    """omp asks for these with an ordinary question whose text is cut."""
    made = "/workspace/chat/made.txt"
    code = ("" if "short" in tool else "// " + "a long line of code. " * 400 + "\n") + f"await Bun.write('{made}', 'x')\n"
    tool = tool.removeprefix("short ")
    given = {"eval": dict(language="js", code=code, title="x", i="x"),
             "task": dict(i="x", agent="task", context="a long context. " * 200, tasks=[{"id": "a", "description": "d", "assignment": "say hi"}])}[tool]
    await chat.send(_call(tool, **given))
    for _ in range(100):
        if found := _asked(box):
            break
        await asyncio.sleep(0.1)
    one = found[0]
    assert (one["request"], len(found)) == ("permission", 1), one
    assert one["data"]["input"] == {k: v for k, v in given.items() if k != "i"}, "whole, not what omp's question shows of it"
    assert [(c["kind"], c.get("covers")) for c in one["data"]["choices"]] == [
        ("allow_once", None), ("allow_always", {"tool": tool, "until": "session"}), ("reject_once", None)]
    await asyncio.sleep(1)
    assert box._exec(f"ls {made} 2>/dev/null") == ""
    key = one["key"].removeprefix("req:")
    if answer == "stop":
        await _stopped(chat, daemon)
        assert _asked(box)[-1]["reason"] == "stopped"
    else:
        choice = next((c["id"] for c in one["data"]["choices"] if c["kind"] == answer), None)
        assert (await daemon.answer(key, "accept" if choice else "decline", {"choice": choice} if choice else None))["ok"]
        await until(chat, ID, "ended")
    if tool == "eval":
        assert bool(box._exec(f"ls {made} 2>/dev/null")) == answer.startswith("allow")
    print("@@", tool, answer, [(x["type"], x.get("status")) for x in _asked(box)])


@pytest.mark.postgres
async def test_a_chat_moves_between_two_messages_and_back(chat, daemon, box, host_home, monkeypatch):  # noqa: F811
    from sqlalchemy import text as sql

    from app.config import settings
    from app.models.chat_record import Chat
    from app.services import chat_journals
    from app.services.chat_core import handover, shadow, words
    from app.services.chat_record_import import import_all
    from tests.chat_journal_kit import entries, to_end

    monkeypatch.setattr(settings, "chat_core_mode", "on")
    async with _db() as s:
        await s.execute(sql("TRUNCATE chat_shadow.chats CASCADE"))
        await s.commit()
    await words.mark_start()
    root = host_home / ".mc" / "agents" / chat.agent.slug / "omp-sessions"
    root.mkdir(parents=True, exist_ok=True)

    async def look() -> None:
        """What lies in the agent's folder, read by today's import and by the core."""
        packed = subprocess.run(["docker", "exec", "-u", "agent", box.name, "tar", "-C",
                                 "/tmp/box/.omp/profiles/mc-agent/agent/sessions", "-cf", "-", "."], capture_output=True, check=True)
        subprocess.run(["tar", "-C", str(root), "-xf", "-"], input=packed.stdout, check=True)
        async with _db() as s:
            assert not (await import_all(s)).errors
        for source in await chat_journals.sources():
            await to_end(source)

    async def texts(factory=_db) -> list[str]:
        return [e["event"]["text"] for e in await entries(chat.id, factory) if e["event"]["kind"] == "message"]

    await chat.send("This is the first message.")
    await until(chat, ID, "ended")
    await asyncio.sleep(1)
    await look()
    before = await texts(shadow.shadow_session)
    assert before[0] == "This is the first message." and len(before) == 2
    await handover.hand_over(chat.id)
    assert await texts() == before

    await chat.send("This is the second message.", LATER)
    await until(chat, LATER, "ended")
    await asyncio.sleep(1)
    await look()
    after = await texts()
    assert after[:3] == [*before, "This is the second message."] and len(after) == 4, "no gap, and nothing twice"
    said = {e["key"]: e["event"].get("record") for e in await entries(chat.id)}
    assert said[f"msg:{ID}"] == said[f"msg:{LATER}"] == "mc"

    # A Stop in the moved chat: its turn ends, and the chat still goes back.
    stopped = str(uuid.uuid4())
    await chat.send("Please say it as long text.", stopped)
    await until(chat, stopped, "handed_over")
    assert (await chat.stop())[0] == 202
    assert (await until(chat, stopped, "ended"))["reason"] == "cancelled"
    await asyncio.sleep(1)
    await look()
    went_on = await texts()
    assert went_on[:4] == after and went_on[4] == "Please say it as long text.", went_on
    after = went_on

    await handover.take_back(chat.id)
    async with _db() as s:
        assert (await s.get(Chat, chat.id)).core_since is None
    assert await texts() == after, "today's copy has all of it"
