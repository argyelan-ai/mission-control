"""``CHAT_CORE_MODE=on`` changes nothing for a chat that is not the core's:
the same life of a chat with ``shadow`` and with ``on``, and all that anybody
can see or store of it is the same."""
from __future__ import annotations

import json
import re
import shutil
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import text
from sqlmodel import select

from app import database
from app.config import settings
from app.models.activity import ActivityEvent
from app.models.agent import Agent
from app.models.chat_record import Chat, ChatEvent, ChatMove, ChatSentAnswer, ChatSentMessage, ChatSession, ChatSetAside, ChatStop
from app.routers import chat_commands
from app.services import acp_chat_transport, agent_chat_input, chat_compare, chat_compare_nights, chat_journals, chat_messages, chat_record
from app.services.chat_core import shadow, words
from app.services.chat_record_import import import_all
from app.services.transcript_adapters import adapter_for
from app.utils import utcnow
from tests.chat_journal_kit import from_before, to_end  # noqa: F401 — fixture used by name
from tests.test_chat_core_compare import lay, load
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_messages import ID, LATER, Daemon
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.postgres, pytest.mark.usefixtures("flag_on", "from_before")]

THIRD = "33333333-3333-4333-8333-333333333333"
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
#: Every time but those of the recorded sessions, which are of 22 December.
_NOW = re.compile(r"20\d\d-(?!12-22)\d\d-\d\d[T ]\d\d:\d\d:\d\d(\.\d+)?(\+00:00|Z)?")


def plain(what, name: str) -> str:
    """Without what differs between any two chats: ids, the clock, the name."""
    out, seen = json.dumps(what, default=str, sort_keys=True, ensure_ascii=False), {}
    out = _UUID.sub(lambda m: seen.setdefault(m.group(), f"<id {len(seen)}>"), out)
    return _NOW.sub("<now>", out).replace(name, "<agent>")


async def rows(model, *where, factory=_db, leave=()) -> list[dict]:
    async with factory() as s:
        found = (await s.exec(select(model).where(*where))).all()
    drop = {"id", "chat_id", "session_id", "created_at", *leave}
    return sorted(({k: v for k, v in r.model_dump().items() if k not in drop} for r in found), key=lambda r: json.dumps(r, default=str, sort_keys=True))


async def life(mode: str, own: bool, case: str, *, client, make_agent, host_home, monkeypatch) -> dict[str, str]:  # noqa: F811
    """One chat from its first message to a night after it; what is seen and stored."""
    name = f"omp-{mode}"
    monkeypatch.setattr(settings, "chat_core_mode", mode)
    shutil.rmtree(host_home / ".mc", ignore_errors=True)  # the life before this one
    async with _db() as s:
        for table in ("chat_shadow.chats", "chats", "chat_stops", "chat_words_kept", "activity_events"):
            await s.execute(text(f"TRUNCATE {table} CASCADE"))
        for old in (await s.exec(select(Agent))).all():
            old.harness = "none"  # the life before this one: its files are gone, and nobody reads it any more
        await s.commit()  # emptying a table locks it, and looking at the journals reads the chats on its own connection
        await words._begin(s)
        await s.commit()
    agent = await make_agent(name=name, slug=name, harness="omp", sealed=False)
    root, daemon = host_home / ".mc" / "agents" / name / "omp-sessions", Daemon()
    for module in (agent_chat_input, chat_messages, chat_commands):
        monkeypatch.setattr(module, "transport_for", lambda _a, **_k: daemon)
    monkeypatch.setattr(agent_chat_input, "read_acp_chat_state", lambda _a: {"commands": []})
    monkeypatch.setattr(acp_chat_transport, "read_acp_chat_state", lambda _a: {"messageIds": True})
    _u, auth = await _user(role="admin")
    seen: dict[str, object] = {}

    async def call(label, method, path, **kw):
        got = await client.request(method, f"/api/v1{path}", headers=auth, **kw)
        seen[label] = (got.status_code, got.json() if got.content else None)
        return seen[label][1]

    async def read_all():
        async with _db() as s:
            stats = await import_all(s)
            assert not stats.errors
        for source in await chat_journals.sources():
            await to_end(source)

    if own:
        async with _db() as s:
            chat = await chat_record.ensure_agent_chat(s, agent)
            await s.commit()
            chat_id = str(chat.id)
    else:
        chat_id = (await call("create", "POST", "/chat-record/chats", json={"agentId": str(agent.id), "title": "t"}))["id"]
    at = f"/chat-record/chats/{chat_id}"
    # Half of a recorded session, then the rest.
    sides = load(case)
    cut = next(i for i, x in enumerate(sides["journal"]) if x["type"] == "turn_ended") + 1
    until = sides["journal"][cut - 1]["at"]
    native, paths = lay(root, {"journal": sides["journal"][:cut], **{
        k: [x for x in sides[k] if x.get("timestamp", "") <= until] for k in ("today", "own")}})
    if not own:
        async with _db() as s:
            await chat_record.pin_native_session(s, await s.get(Chat, chat_id), native)
            await s.commit()
    await read_all()
    await call("entries half", "GET", f"{at}/entries")
    daemon.busy = True
    for label, message_id, words_ in (("send", ID, "one"), ("send more", LATER, "two"), ("send third", THIRD, "three")):
        await call(label, "POST", f"{at}/messages", json={"messageId": message_id, "text": words_})
    await call("sent twice", "POST", f"{at}/messages", json={"messageId": ID, "text": "one"})
    await call("ask", "GET", f"{at}/messages/{ID}")
    await call("ask an unknown one", "GET", f"{at}/messages/44444444-4444-4444-8444-444444444444")
    await call("take one back", "DELETE", f"{at}/messages/{THIRD}")
    await call("stop", "POST", f"{at}/cancel", json={"takeBack": [ID], "others": [LATER], "stopId": THIRD})
    await call("stop twice", "POST", f"{at}/cancel", json={"takeBack": [ID], "others": [LATER], "stopId": THIRD})
    await call("again", "POST", f"{at}/messages/{LATER}/again")
    if own:
        await call("today's field", "POST", f"/agents/{agent.id}/chat/input", json={"text": "typed in today's view"})
    # The rest comes by today's live writer, and by the journal.
    lay(root, sides)
    live = chat_record.LiveRecorder(agent, adapter_for(agent), paths["today"], session_factory=_db)
    await live.backfilled.wait()
    live.record(paths["today"], {"kind": "message", "uuid": "live-1", "role": "assistant", "text": "live", "ts": "2026-12-22T21:00:00Z"})
    await live.wait_idle()
    live.close()
    await read_all()
    for label, path in (("list", "/chat-record/chats"), ("history", f"{at}/history"), ("entries", f"{at}/entries?limit=1000"),
                        ("sessions", f"{at}/sessions"), ("search", "/chat-record/search?q=live"), ("today's history", f"/agents/{agent.id}/chat/history")):
        await call(label, "GET", path)
    seen["list"][1].pop("coreOn")  # the one word that says the mode
    report = chat_compare.as_dict(await chat_compare.compare_all(since=utcnow() - timedelta(days=3650)))
    seen["compared"] = {k: v for k, v in report.items() if k not in ("mode", "delaySeconds")}
    night = await chat_compare_nights.run_if_due()
    seen["night"] = {k: v for k, v in night.items() if k not in ("mode", "seconds")}
    await call("clear", "POST", f"{at}/clear")
    await call("entries after the clear", "GET", f"{at}/entries")
    for label, model, leave in (("events", ChatEvent, ()), ("sessions kept", ChatSession, ("transcript_path", "words_since")),
                                ("messages", ChatSentMessage, ()), ("answers", ChatSentAnswer, ()), ("stops", ChatStop, ()),
                                ("moves", ChatMove, ()), ("aside", ChatSetAside, ())):
        seen[f"stored: {label}"] = await rows(model, leave=leave)
    for label, model, leave in (("events", ChatEvent, ()), ("sessions", ChatSession, ("transcript_path", "words_since")), ("chats", Chat, ("legacy_agent_id",))):
        seen[f"shadow: {label}"] = await rows(model, factory=shadow.shadow_session, leave=leave)
    async with _db() as s:
        seen["core_since"] = [c.core_since for c in (await s.exec(select(Chat))).all()]
        seen["said"] = sorted(e.event_type for e in (await s.exec(select(ActivityEvent))).all())
    return {k: plain(v, name) for k, v in seen.items()}


@pytest.mark.parametrize("case", ["tools", "story", "stop"])
@pytest.mark.parametrize("own", [True, False], ids=["the agent's own chat", "a further chat"])
async def test_a_chat_that_is_not_the_cores_lives_as_with_shadow(own, case, client, make_agent, host_home, monkeypatch):  # noqa: F811
    monkeypatch.setattr(database, "async_session_maker", _db)
    around = SimpleNamespace(client=client, make_agent=make_agent, host_home=host_home, monkeypatch=monkeypatch).__dict__
    before, after = [await life(mode, own, case, **around) for mode in ("shadow", "on")]
    assert before.keys() == after.keys()
    for what in before:
        assert after[what] == before[what], what
    # And it was a life: not two empty chats that look the same.
    assert '"core": false' in before["list"] and '[200, ' in before["entries"] and before["shadow: events"].count("source_key") >= 5
    assert before["stored: events"].count("source_key") >= 5 and before["stored: messages"].count("message_id") >= 3
    assert set(json.loads(before["core_since"])) == {None} and '"compared": 1' in before["night"]
