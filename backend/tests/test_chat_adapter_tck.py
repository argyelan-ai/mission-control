"""ChatAdapter TCK — conformance suite every chat channel must pass (ADR-072).

The team chat's rules were born inside the Telegram modules. This suite is what
makes a SECOND channel cheap: it parametrises over the registered adapters
(``chat_adapter._registry()``) and asserts, for each of them, the laws the
neutral pipeline depends on. A Slack adapter that registers itself + ships a
harness (``tests/chat_harnesses.py``) must pass this file unchanged.

The laws, and why each exists:

  1. **Identity is data, degradation is visible.** Telegram sends everything
     from one bot, so an agent name can only be a text prefix; Slack can set a
     per-message sender. A channel may render identity how it likes, but it may
     never DROP it (the operator must always know who said something).
  2. **The neutral rules are not reimplemented.** Loop protection, night quiet
     hours and the loudness rule are asserted THROUGH ``adapter.mirror_message``
     — an adapter that bypasses ``chat_outbound`` fails here.
  3. **A chat channel never breaks agent work.** Every operation degrades on a
     dead transport (False/None/0 + log) instead of raising.
  4. **Never guess an inbound room.** An unknown room resolves to None so the
     neutral path can ask back.
  5. **The switch is real.** Several channels may run at once; no channel at
     all is a silent, error-free state.
"""
from __future__ import annotations

import logging
import uuid
from datetime import datetime

import pytest

from app.config import settings
from app.models.agent import Agent
from app.models.task import Task
from app.models.thread import Message, Thread
from app.services import chat_adapter as reg
from app.services.chat_adapter import (
    BaseChatAdapter,
    ChatAdapter,
    ChatCapabilities,
    ChatSender,
    OutboundChatMessage,
)
from tests.chat_harnesses import CHAT_HARNESS_FACTORIES, ChatHarness, SentRecord

DAY = datetime(2026, 7, 27, 14, 0, 0)     # 14:00 — Tag
NIGHT = datetime(2026, 7, 27, 2, 0, 0)    # 02:00 — Nachtruhe

_REGISTERED_KEYS = sorted(reg._registry())


@pytest.fixture(params=_REGISTERED_KEYS)
def harness(request, monkeypatch) -> ChatHarness:
    """One harness per registered adapter — the suite runs for every channel."""
    factory = CHAT_HARNESS_FACTORIES.get(request.param)
    if factory is None:
        pytest.fail(
            f"chat adapter '{request.param}' is registered but has no harness in "
            f"tests/chat_harnesses.py — it would silently skip the TCK."
        )
    h = factory()
    h.enable(monkeypatch)
    monkeypatch.setattr(settings, "chat_channels", "", raising=False)
    return h


# ── Helfer ────────────────────────────────────────────────────────────────


async def _thread(session, *, kind="task") -> Thread:
    t = Thread(kind=kind)
    if kind == "dm":
        t.agent_id = uuid.uuid4()
    session.add(t)
    await session.commit()
    await session.refresh(t)
    return t


async def _agent(session, name="Rex") -> Agent:
    a = Agent(name=name)
    session.add(a)
    await session.commit()
    await session.refresh(a)
    return a


def _msg(thread, *, sender_type="agent", sender_id=None, body="fertig",
         message_type="message", mentions=None, question_meta=None) -> Message:
    return Message(
        thread_id=thread.id,
        seq=1,
        sender_type=sender_type,
        sender_id=sender_id,
        message_type=message_type,
        body=body,
        mentions=mentions if mentions is not None else [],
        question_meta=question_meta,
    )


# ── 0. Registry-Form ──────────────────────────────────────────────────────


@pytest.mark.parametrize("key", _REGISTERED_KEYS)
def test_every_registered_adapter_has_a_harness(key):
    """Registering without a harness would mean: the channel runs along unchecked."""
    assert key in CHAT_HARNESS_FACTORIES, (
        f"adapter '{key}' is registered but has no TCK harness"
    )


@pytest.mark.parametrize("key", _REGISTERED_KEYS)
def test_adapter_declares_its_identity_and_capabilities(key):
    adapter = reg.get_chat_adapter(key)
    assert isinstance(adapter, ChatAdapter)
    assert adapter.key == key and adapter.key.strip()
    assert adapter.label.strip(), "a channel needs a display label"
    assert isinstance(adapter.capabilities, ChatCapabilities)


@pytest.mark.parametrize("key", _REGISTERED_KEYS)
def test_switch_flags_answer_without_raising(key):
    """The switches are queried on EVERY message — they must not raise under
    any configuration (otherwise post_message tips over)."""
    adapter = reg.get_chat_adapter(key)
    assert isinstance(adapter.is_enabled(), bool)
    assert isinstance(adapter.is_configured(), bool)


def test_registry_keys_are_unique_and_lowercase():
    keys = list(reg._registry())
    assert len(keys) == len(set(keys))
    assert all(k == k.lower() for k in keys)


# ── 1. Absender-Identitaet ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_sender_identity_is_carried_or_visibly_degraded(async_session, harness):
    """Law 1: Who is speaking is never lost.

    Channel with identity -> its own sender field. Channel without (Telegram: a
    single bot) -> the name MUST be visible in the text.
    """
    thread = await _thread(async_session)
    await harness.bind_room(async_session, thread)
    agent = await _agent(async_session, "Rex")

    ok = await harness.adapter.mirror_message(
        async_session, _msg(thread, sender_id=agent.id, body="fertig"), now=DAY
    )

    assert ok is True
    assert harness.sent, "the message must reach the channel transport"
    rec: SentRecord = harness.sent[-1]
    if harness.adapter.capabilities.sender_identity:
        assert rec.sender_name == "Rex"
    else:
        assert "Rex" in rec.text, (
            "a channel that cannot carry identity must degrade it visibly, not drop it"
        )
    assert "fertig" in rec.text


@pytest.mark.asyncio
async def test_system_messages_are_attributed_too(async_session, harness):
    thread = await _thread(async_session)
    await harness.bind_room(async_session, thread)

    await harness.adapter.mirror_message(
        async_session, _msg(thread, sender_type="system", body="Watchdog"), now=DAY
    )

    rec = harness.sent[-1]
    assert (rec.sender_name == "System") or ("System" in rec.text)


@pytest.mark.asyncio
async def test_bot_notice_carries_no_sender(async_session, harness):
    """``sender=None`` = the channel speaks itself (follow-up question to the operator).
    Then no foreign name may be attached."""
    room = await harness.bind_room(async_session, await _thread(async_session))

    sent = await harness.adapter.send(
        room, OutboundChatMessage(body="Which task does this belong to?")
    )

    assert sent is True
    assert harness.sent[-1].text == "Which task does this belong to?"


# ── 1b. File capability (Slack rework R3) ─────────────────────────────────


@pytest.mark.asyncio
async def test_files_capable_channels_put_the_file_on_the_wire(
    async_session, harness, tmp_path
):
    """Law: ``capabilities.files`` is true exactly when an attachment
    reaches the transport. The neutral pipeline strips attachments for
    channels without the capability — the body carries the 📎 line there (from the
    endpoint), so the degradation stays visible."""
    from app.services.chat_adapter import ChatAttachment

    thread = await _thread(async_session)
    await harness.bind_room(async_session, thread)
    f = tmp_path / "anhang.pdf"
    f.write_bytes(b"%PDF-1.4 tck")

    ok = await harness.adapter.mirror_message(
        async_session,
        _msg(thread, body="Datei kommt\n\n📎 anhang.pdf"),
        now=DAY,
        attachment=ChatAttachment(path=str(f), mime="application/pdf", title="anhang.pdf"),
    )

    assert ok is True
    delivered = [r for r in harness.sent if r.attachment_path]
    if harness.adapter.capabilities.files:
        assert delivered and delivered[-1].attachment_path == str(f), (
            "a files-capable channel must actually transmit the attachment"
        )
    else:
        assert not delivered
        assert "anhang.pdf" in harness.sent[-1].text, (
            "without the capability the body must still name the file"
        )


@pytest.mark.asyncio
async def test_attachment_failure_degrades_instead_of_raising(
    async_session, harness, tmp_path
):
    if not harness.adapter.capabilities.files:
        pytest.skip(f"{harness.key}: channel has no file capability")
    from app.services.chat_adapter import ChatAttachment

    room = await harness.bind_room(async_session, await _thread(async_session))
    f = tmp_path / "anhang.pdf"
    f.write_bytes(b"%PDF-1.4 tck")
    harness.break_transport()

    ok = await harness.adapter.send(
        room,
        OutboundChatMessage(
            body="Datei kommt",
            attachment=ChatAttachment(path=str(f), title="anhang.pdf"),
        ),
    )
    assert ok is False


# ── 2. Neutral rules are used, not rebuilt ───────────────────


@pytest.mark.asyncio
async def test_operator_messages_are_never_mirrored_back(async_session, harness):
    """Loop protection: what came from the chat (sender_type="user") never goes
    back into the chat."""
    thread = await _thread(async_session)
    await harness.bind_room(async_session, thread)

    ok = await harness.adapter.mirror_message(
        async_session, _msg(thread, sender_type="user", body="do it differently"), now=DAY
    )

    assert ok is False
    assert harness.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "now,kind,expect_silent",
    [
        (DAY, "plain", True),        # Alltagsnachricht: stumm
        (DAY, "question", False),    # Frage an Mark: laut
        (DAY, "mention", False),     # @Mark: laut
        (NIGHT, "question", True),   # night rest beats the ping rule
        (NIGHT, "critical", False),  # ausser: kritisch
    ],
)
async def test_ping_rule_and_night_quiet_hours(async_session, harness, now, kind, expect_silent):
    thread = await _thread(async_session)
    await harness.bind_room(async_session, thread)
    kwargs = {
        "plain": {},
        "question": {"message_type": "question", "question_meta": {"awaiting": True}},
        "mention": {"mentions": ["@Mark"]},
        "critical": {
            "message_type": "question",
            "question_meta": {"awaiting": True, "priority": "critical"},
        },
    }[kind]

    await harness.adapter.mirror_message(async_session, _msg(thread, **kwargs), now=now)

    assert harness.sent[-1].silent is expect_silent


# ── 3. A chat outage must never topple agent work ─────────────────────


@pytest.mark.asyncio
async def test_send_degrades_instead_of_raising(async_session, harness):
    room = await harness.bind_room(async_session, await _thread(async_session))
    harness.break_transport()

    assert await harness.adapter.send(room, OutboundChatMessage(body="hi")) is False


@pytest.mark.asyncio
async def test_mirror_degrades_instead_of_raising(async_session, harness):
    thread = await _thread(async_session)
    await harness.bind_room(async_session, thread)
    harness.break_transport()

    assert await harness.adapter.mirror_message(async_session, _msg(thread), now=DAY) is False


@pytest.mark.asyncio
async def test_ensure_room_degrades_when_the_channel_is_not_ready(async_session, harness):
    if not harness.adapter.capabilities.rooms:
        pytest.skip(f"{harness.key}: channel has no per-thread rooms")
    thread = await _thread(async_session)  # still without a room
    harness.break_transport()

    assert await harness.adapter.ensure_room(async_session, thread) is None


@pytest.mark.asyncio
async def test_ensure_room_is_idempotent(async_session, harness):
    if not harness.adapter.capabilities.rooms:
        pytest.skip(f"{harness.key}: channel has no per-thread rooms")
    thread = await _thread(async_session)

    first = await harness.adapter.ensure_room(async_session, thread)
    second = await harness.adapter.ensure_room(async_session, thread)

    assert first is not None and first == second


@pytest.mark.asyncio
async def test_handle_task_done_never_raises(async_session, harness):
    task = Task(title="fertig", status="done", board_id=uuid.uuid4())
    async_session.add(task)
    await async_session.commit()
    await async_session.refresh(task)
    harness.break_transport()

    await harness.adapter.handle_task_done(async_session, task)  # must not raise


@pytest.mark.asyncio
async def test_purge_rooms_returns_a_count_and_never_raises(async_session, harness):
    harness.break_transport()

    purged = await harness.adapter.purge_rooms(30)

    assert isinstance(purged, int) and purged >= 0


# ── 4. Eingehend: niemals raten ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_unknown_room_resolves_to_none(async_session, harness):
    """A room that MC does not know must NOT fall onto just any thread.

    There are deliberately two decoy threads (one of them with a room): an
    implementation that does "just take the next best one" gets caught here —
    without decoys the test would be trivially green in an empty DB (that is exactly what
    the sabotage probe showed).
    """
    await harness.bind_room(async_session, await _thread(async_session))
    await _thread(async_session)

    assert await harness.adapter.resolve_thread_for_room(
        async_session, harness.unknown_room
    ) is None


@pytest.mark.asyncio
async def test_known_room_resolves_to_its_thread(async_session, harness):
    thread = await _thread(async_session)
    room = await harness.bind_room(async_session, thread)

    found = await harness.adapter.resolve_thread_for_room(async_session, room)

    assert found is not None and found.id == thread.id


# ── 5. The channel switch ─────────────────────────────────────────────────


class _DummyAdapter(BaseChatAdapter):
    """A second channel — exactly what the contract exists for.
    Roomless and with its own sender identity, i.e. the opposite of
    Telegram: proves that the neutral pipeline serves both forms."""

    key = "dummy"
    label = "Dummy"
    capabilities = ChatCapabilities(sender_identity=True, rooms=False)

    def __init__(self):
        self.sent: list[SentRecord] = []
        self.enabled = True
        self.configured = True

    def is_enabled(self) -> bool:
        return self.enabled

    def is_configured(self) -> bool:
        return self.configured

    async def send(self, room, message: OutboundChatMessage) -> bool:
        self.sent.append(
            SentRecord(
                room=room,
                text=message.body,
                silent=message.silent,
                sender_name=message.sender.display_name if message.sender else None,
                attachment_path=(
                    message.attachment.path if message.attachment else None
                ),
            )
        )
        return True


@pytest.fixture
def two_channels(monkeypatch):
    """Telegram + a second channel, both registered."""
    dummy = _DummyAdapter()
    monkeypatch.setattr(
        reg, "_ADAPTERS", {**reg._registry(), "dummy": dummy}, raising=False
    )
    return dummy


@pytest.mark.asyncio
async def test_attachment_is_stripped_for_channels_without_the_capability(
    async_session, monkeypatch, two_channels, tmp_path
):
    """The strip lives in the PIPELINE, not in the adapter: a channel without
    ``files`` never gets to see the attachment — the body (with its
    📎 line) still arrives."""
    from app.services.chat_adapter import ChatAttachment
    from app.services.chat_outbound import mirror_message_to_all

    assert two_channels.capabilities.files is False, "Fixture-Annahme"
    monkeypatch.setattr(settings, "chat_channels", "dummy", raising=False)
    thread = await _thread(async_session)
    f = tmp_path / "anhang.pdf"
    f.write_bytes(b"%PDF-1.4 strip")

    count = await mirror_message_to_all(
        async_session,
        _msg(thread, body="Datei kommt\n\n📎 anhang.pdf"),
        now=DAY,
        attachment=ChatAttachment(path=str(f), title="anhang.pdf"),
    )

    assert count == 1
    rec = two_channels.sent[-1]
    assert rec.attachment_path is None, (
        "a files=False channel must never see the attachment object"
    )
    assert "anhang.pdf" in rec.text


def test_empty_switch_means_no_explicit_selection(monkeypatch):
    monkeypatch.setattr(settings, "chat_channels", "", raising=False)
    assert reg.selected_channel_keys() is None


def test_switch_selects_several_channels_at_once(monkeypatch, two_channels):
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", True, raising=False)
    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_chat_id", "1", raising=False)
    monkeypatch.setattr(settings, "chat_channels", "telegram,dummy", raising=False)

    keys = {a.key for a in reg.sendable_chat_adapters()}

    assert keys == {"telegram", "dummy"}


def test_switch_silences_a_channel_without_removing_it(monkeypatch, two_channels):
    """The operator wants to silence Telegram — the code stays, the channel
    stays quiet."""
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", True, raising=False)
    monkeypatch.setattr(settings, "telegram_bot_token", "t", raising=False)
    monkeypatch.setattr(settings, "telegram_chat_id", "1", raising=False)
    monkeypatch.setattr(settings, "chat_channels", "dummy", raising=False)

    keys = {a.key for a in reg.sendable_chat_adapters()}

    assert keys == {"dummy"}
    assert reg.get_chat_adapter("telegram") is not None, "der Kanal bleibt registriert"


def test_unknown_channel_key_is_ignored_not_fatal(monkeypatch):
    monkeypatch.setattr(settings, "chat_channels", "carrier-pigeon", raising=False)

    assert reg.selected_channel_keys() == {"carrier-pigeon"}
    assert reg.sendable_chat_adapters() == []


@pytest.mark.asyncio
async def test_no_active_channel_is_a_silent_no_op(async_session, monkeypatch, caplog):
    """Clean off state: nothing happens, nothing raises, nothing is logged as an
    error."""
    from app.services.chat_outbound import mirror_message_to_all
    from app.services.chat_rooms import handle_task_done, purge_rooms_tick

    monkeypatch.setattr(settings, "chat_channels", "", raising=False)
    monkeypatch.setattr(settings, "telegram_team_chat_enabled", False, raising=False)
    thread = await _thread(async_session)
    task = Task(title="t", status="done", board_id=uuid.uuid4())
    async_session.add(task)
    await async_session.commit()

    with caplog.at_level(logging.WARNING):
        assert reg.enabled_chat_adapters() == []
        assert reg.sendable_chat_adapters() == []
        assert await mirror_message_to_all(async_session, _msg(thread)) == 0
        await handle_task_done(async_session, task)
        assert await purge_rooms_tick(30) == 0

    assert [r.message for r in caplog.records if r.levelno >= logging.WARNING] == []


@pytest.mark.asyncio
async def test_every_active_channel_gets_the_message(async_session, monkeypatch, two_channels):
    """Several channels at once: the message goes to all."""
    from app.services.chat_outbound import mirror_message_to_all

    monkeypatch.setattr(settings, "chat_channels", "dummy", raising=False)
    thread = await _thread(async_session)
    agent = await _agent(async_session, "Sparky")

    count = await mirror_message_to_all(
        async_session, _msg(thread, sender_id=agent.id, body="running"), now=DAY
    )

    assert count == 1
    assert two_channels.sent[-1].sender_name == "Sparky"
    assert two_channels.sent[-1].room is None, (
        "a roomless channel must not be asked to resolve a room"
    )


@pytest.mark.asyncio
async def test_one_failing_channel_does_not_take_down_the_others(
    async_session, monkeypatch, two_channels
):
    from app.services.chat_outbound import mirror_message_to_all

    class _Broken(BaseChatAdapter):
        key, label = "broken", "Broken"
        capabilities = ChatCapabilities(sender_identity=False, rooms=False)

        def is_enabled(self):
            return True

        def is_configured(self):
            return True

        async def mirror_message(self, session, message, *, now=None):
            raise RuntimeError("channel exploded")

    monkeypatch.setattr(
        reg, "_ADAPTERS", {"broken": _Broken(), "dummy": two_channels}, raising=False
    )
    monkeypatch.setattr(settings, "chat_channels", "", raising=False)
    thread = await _thread(async_session)

    count = await mirror_message_to_all(async_session, _msg(thread), now=DAY)

    assert count == 1
    assert two_channels.sent, "the healthy channel still received the message"


def test_catalog_reports_every_channel(monkeypatch, two_channels):
    monkeypatch.setattr(settings, "chat_channels", "dummy", raising=False)

    catalog = {row["key"]: row for row in reg.chat_channel_catalog()}

    # Deliberately a subset check, not an exact set: registering a channel must
    # be the only edit needed (the promise of ADR-072), and an exact set makes
    # THIS file the edit — as it did the moment Slack was registered.
    assert {"telegram", "dummy"} <= set(catalog)
    assert catalog["dummy"]["selected"] is True
    assert catalog["telegram"]["selected"] is False
    assert set(catalog["dummy"]["capabilities"]) == {
        "sender_identity", "rooms", "files",
    }


def test_sender_is_a_value_not_a_string():
    """Sender identity is a concept of its own — not a formatting detail.
    The channel decides who renders it."""
    sender = ChatSender(kind="agent", display_name="Rex", agent_id=uuid.uuid4())
    assert sender.display_name == "Rex"
    assert OutboundChatMessage(body="x").sender is None
