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
#: Every other writer of chat events, with the prefix constant it uses.
MC_WRITERS = {
    "services/chat_switch.py": "MC_KEY_SWITCH",
    "routers/install_requests.py": "MC_KEY_INSTALL_REQUEST",
}


def _event_writers() -> set[str]:
    """Files under app/ that write chat events: a call of ``upsert_events``
    or an ``insert`` into the ``chat_events`` table."""
    found: set[str] = set()
    for path in APP.rglob("*.py"):
        tree = ast.parse(path.read_text())
        rel = path.relative_to(APP).as_posix()
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", None)
            if name == "upsert_events" or (
                name in {"insert", "pg_insert", "sqlite_insert"} and "ChatEvent" in ast.unparse(node)
            ):
                found.add(rel)
    return found


def test_every_chat_event_writer_is_known():
    """A new writer of chat events must take a prefix from
    ``chat_record.MC_KEY_PREFIXES`` and be listed here — otherwise the bridge
    move (and any later re-import cleanup) would wipe its rows."""
    assert _event_writers() == TRANSCRIPT_WRITERS | set(MC_WRITERS)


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
