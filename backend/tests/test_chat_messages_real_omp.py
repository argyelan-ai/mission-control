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
from app.services import agent_chat_input, chat_messages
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

    def begin(self) -> None:
        self.run("setup")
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
def box():
    made = Box()
    try:
        made.begin()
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
