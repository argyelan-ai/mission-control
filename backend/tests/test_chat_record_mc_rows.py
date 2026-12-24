"""Rows MC writes into a chat itself (switch, install request, card) survive
code that replaces a session's imported transcript rows.

The omp bridge move (``chat_record_import._omp_moves_to_bridge``) drops the
rows read from omp's own file once the bridge's copy of the same session
exists. Those rows can be re-read; the rows MC wrote into the session cannot.
"""
from __future__ import annotations

import ast
import uuid
from pathlib import Path
from types import SimpleNamespace

from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.chat_record import Chat, ChatEvent, ChatSession
from app.services import chat_record
from tests.conftest import test_engine
from tests.test_chat_record import _import_all, _omp_files, _write, flag_on, host_home  # noqa: F401

APP = Path(__file__).resolve().parents[1] / "app"

#: Files that write transcript rows (importer, live tailer) — their keys
#: come from ``KeyCounter``.
TRANSCRIPT_WRITERS = {"services/chat_record.py", "services/chat_record_import.py"}
#: Stores what the writers hand over (``test_chat_events_writers_ratchet.py``);
#: builds no key of its own.
STORE = {"services/chat_core/write.py"}
#: Every other writer of chat events, with the prefix constant it uses.
MC_WRITERS = {
    "services/chat_switch.py": "MC_KEY_SWITCH",
    "routers/install_requests.py": "MC_KEY_INSTALL_REQUEST",
    "services/sealed_places.py": "MC_KEY_SEAL",
}


def _event_writers() -> set[str]:
    """Files under app/ that write chat events: a call of ``upsert_events``,
    a ``ChatEvent(...)`` built in code (``session.add``), or any ``insert``
    in a file that mentions ``ChatEvent`` at all — also the
    ``table = ChatEvent.__table__; insert(table)`` style, where the call
    itself does not name the model."""
    found: set[str] = set()
    for path in APP.rglob("*.py"):
        text = path.read_text()
        tree = ast.parse(text)
        rel = path.relative_to(APP).as_posix()
        if rel == "models/chat_record.py":
            continue  # defines the model, writes nothing
        names_model = "ChatEvent" in text
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if (
                name in {"upsert_events", "put_prepared", "ChatEvent"}
                or (name in {"insert", "pg_insert", "sqlite_insert"} and names_model)
            ):
                found.add(rel)
    return found


def test_every_chat_event_writer_is_known():
    """A new writer of chat events must take a prefix from
    ``chat_record.MC_KEY_PREFIXES`` and be listed here — otherwise the bridge
    move (and any later re-import cleanup) would wipe its rows."""
    assert _event_writers() == TRANSCRIPT_WRITERS | STORE | set(MC_WRITERS)


def test_every_mc_writer_builds_its_key_from_the_one_prefix_list():
    for rel, const in MC_WRITERS.items():
        assert const in {n for n in dir(chat_record) if n.startswith("MC_KEY_")}, const
        assert getattr(chat_record, const) in chat_record.MC_KEY_PREFIXES
        source = (APP / rel).read_text()
        assert f"chat_record.{const}" in source, f"{rel} must build its key from chat_record.{const}"
        # No second copy of the prefix as a literal next to the constant.
        literal = getattr(chat_record, const)
        assert f'f"{literal}' not in source and f"'{literal}" not in source and f'"{literal}' not in source


def test_card_prefix_is_reserved_and_transcript_keys_never_look_like_mc_keys():
    assert chat_record.MC_KEY_CARD in chat_record.MC_KEY_PREFIXES
    counter = chat_record.KeyCounter()
    for ev in (
        {"kind": "tool", "toolUseId": "toolu_1"},
        {"kind": "message", "uuid": "b1"},
        {"kind": "command", "uuid": "c1"},
        {"kind": "thinking", "uuid": "acp0000a5"},
    ):
        assert not chat_record.is_mc_key(counter.key(ev))
    assert chat_record.is_mc_key(f"{chat_record.MC_KEY_SWITCH}x")
    assert chat_record.is_mc_key(f"{chat_record.MC_KEY_CARD}x")
    assert not chat_record.is_mc_key(None)


async def test_omp_bridge_move_keeps_switch_and_install_request_rows(host_home, flag_on, make_agent, monkeypatch):
    from app.routers import install_requests
    from app.services import chat_switch

    agent = await make_agent(name="Omp", slug="omp-a", harness="omp")
    native, bridge, head, _msg = _omp_files(host_home, "omp-a")
    await _import_all()

    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = (await s.exec(select(Chat).where(Chat.legacy_agent_id == agent.id))).one()
        current = (await s.exec(select(ChatSession).where(ChatSession.chat_id == chat.id))).one()
        assert current.transcript_path == str(native)
        # The real writers, with their real keys.
        await chat_switch._open_row(
            s, chat, current,
            {"kind": "switch", "status": "done", "ts": "2026-11-01T10:00:02.000Z", "path": "model_only"},
        )
        monkeypatch.setattr(install_requests, "CHAT_LINE_ENABLED", True)
        approval = SimpleNamespace(
            id=uuid.uuid4(), action_type="install_skill",
            payload={"requester_chat_id": str(chat.id), "name": "demo"},
        )
        assert await install_requests.notify_requester_chat(s, approval, "rejected")

    rows = await _rows(chat.id)
    assert sorted(k.split(":")[0] for k in rows) == ["install-request", "n1", "switch"]

    # The bridge's copy of the same session appears: the next sweep moves to it.
    _write(bridge, [dict(head, bridge="acp"), _msg("b1", "hello acp")])
    await _import_all()

    rows = await _rows(chat.id)
    keys = sorted(rows)
    assert not any(k.startswith("n1:") for k in keys), "omp's own rows must be replaced"
    assert any(k.startswith("b1:") for k in keys), "the bridge's rows must be imported"
    assert sum(chat_record.is_mc_key(k) for k in keys) == 2, f"MC rows lost: {keys}"
    assert any(k.startswith(chat_record.MC_KEY_SWITCH) for k in keys)
    assert any(k.startswith(chat_record.MC_KEY_INSTALL_REQUEST) for k in keys)


async def _rows(chat_id) -> dict[str, ChatEvent]:
    async with AsyncSession(test_engine) as s:
        return {e.source_key: e for e in (await s.exec(select(ChatEvent).where(ChatEvent.chat_id == chat_id))).all()}


async def test_merge_strays_keeps_mc_rows_of_a_stray_from_another_file(host_home, flag_on, make_agent):
    """Pin race on omp: the default chat recorded the session from omp's own
    file (with a switch row MC wrote there), the pinned chat holds the
    bridge's copy. merge_strays drops the copy's transcript rows — they are
    re-read from the chat's own file — but MC's own rows move over."""
    from app.services import chat_switch

    agent = await make_agent(name="Omp", slug="omp-m", harness="omp")
    native = "sess-race"
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        default = await chat_record.ensure_agent_chat(s, agent)
        second = await chat_record.create_chat(s, SimpleNamespace(id=None), agent, title="Second")
        second.native_session_id = native
        s.add(second)
        common = dict(native_session_id=native, harness="omp", runtime_id=None, model=None, place="host")
        own = await chat_record.ensure_session(s, second, transcript_path="/x/bridge.jsonl", **common)
        stray = await chat_record.ensure_session(s, default, transcript_path="/x/native.jsonl", **common)
        await chat_record.upsert_events(
            s, default.id, stray.id,
            [("n1:message:0", {"kind": "message", "role": "user", "text": "hi", "ts": "2026-11-01T10:00:00.000Z"})],
        )
        await s.commit()
        await chat_switch._open_row(
            s, default, stray,
            {"kind": "switch", "status": "done", "ts": "2026-11-01T10:00:02.000Z", "path": "model_only"},
        )
        await chat_record.merge_strays(s, second)
        await s.commit()
        assert own.id

    keys = sorted(await _rows(second.id))
    assert not any(k.startswith("n1:") for k in keys), "the other file's transcript rows must go"
    assert [chat_record.is_mc_key(k) for k in keys] == [True], f"MC row lost: {keys}"
    assert not await _rows(default.id)


async def test_transcript_rows_filter_matches_is_mc_key_exactly(host_home, flag_on, make_agent):
    """The SQL filter and ``is_mc_key`` agree on every backend: case and
    LIKE wildcards included (SQLite's LIKE ignores case)."""
    from sqlalchemy import select as sa_select

    agent = await make_agent(name="Omp", slug="omp-k", harness="omp")
    keys = ["Switch:x", "SWITCH:y", "switch%x", "switch_x", "switchx:1", "switch:a", "install-request:1:ok", "card:z"]
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await chat_record.ensure_agent_chat(s, agent)
        row = await chat_record.ensure_session(
            s, chat, native_session_id="k", harness="omp", runtime_id=None, model=None, place="host",
            transcript_path=None,
        )
        await chat_record.upsert_events(s, chat.id, row.id, [(k, {"kind": "message", "text": k}) for k in keys])
        await s.commit()
        table = ChatEvent.__table__
        kept = {
            k for (k,) in (
                await s.execute(
                    sa_select(table.c.source_key).where(
                        table.c.chat_id == chat.id, chat_record.transcript_rows(table.c.source_key)
                    )
                )
            ).all()
        }
    assert kept == {k for k in keys if not chat_record.is_mc_key(k)}
