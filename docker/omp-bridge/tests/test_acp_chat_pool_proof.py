"""What the pool's "certain, since" about an id it does not know is worth for
a further chat that is not open: the word of the agent's own chat says nothing
about the further one, so a message that ran there must not be called lost."""

from __future__ import annotations

import time
import types

import pytest

import acp_chat  # noqa: E402
import acp_chat_delivery  # noqa: E402
from test_acp_chat_many_chats import A  # noqa: E402
from test_acp_chat_withdraw import one, pool, prompts, send  # noqa: E402,F401
from test_acp_chat_interrupted import wait_for  # noqa: E402

EARLY, LATE = "2026-12-23T10:00:00Z", "2026-12-23T12:00:00Z"


def unknown(certain: bool, since):
    return {"ok": False, "error": "message_unknown", "messageId": "m-9", "certain": certain, "since": since}


@pytest.mark.parametrize("further, own, expected", [
    ((True, None), (True, None), (True, None)),
    ((True, EARLY), (True, LATE), (True, LATE)),
    ((True, LATE), (True, EARLY), (True, LATE)),
    ((True, None), (True, LATE), (True, LATE)),
    ((True, LATE), (True, None), (True, LATE)),
    ((False, None), (True, None), (False, None)),
    ((True, None), (False, None), (False, None)),
    ((False, LATE), (False, EARLY), (False, LATE)),
], ids=["both ever", "later is the own's", "later is the further's", "null further", "null own",
        "further unsure", "own unsure", "both unsure"])
def test_both_chats_not_knowing_the_id_certain_only_if_both_are_since_the_later(pool, monkeypatch, further, own, expected):
    h = pool()
    monkeypatch.setattr(h.pool, "_factory", lambda chat_id: types.SimpleNamespace(
        closed_message_op=lambda op, message_id: unknown(*further)))
    monkeypatch.setattr(h.default, "message_op", lambda op, message_id: unknown(*own))
    said = one(h, "delivery", "m-9")
    assert (said["error"], said["certain"], said["since"]) == ("message_unknown", *expected)


def test_a_chat_the_pool_never_opened_is_as_certain_as_the_later_of_the_two(pool):
    h = pool()
    h.default._ids_since = LATE  # the agent's own chat keeps ids only since then
    said = one(h, "delivery", "m-9")
    assert said["error"] == "message_unknown" and said["certain"] is True
    assert said["since"] is not None and said["since"] >= LATE


def test_a_further_chats_unreadable_book_is_not_certain_for_ever(pool):
    first = pool()
    assert send(first, "ran", "m-0")["ok"]
    chat = first.chat(A)
    assert wait_for(lambda: prompts(first.clients[0]) == ["ran"]) and chat.wait_idle(5)
    book = chat._deliveries._path
    first.close()
    book.write_text("{")  # its own word: not certain
    h = pool(ids=["sid-b"])
    said = one(h, "delivery", "m-0")
    assert said["error"] == "message_unknown" and said["certain"] is False, said
