"""The way of the pool's "certain, since" into MC's row: only a message that
the program certainly never got, for a time that began before it was handed
over, is written down as lost."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from tests.test_chat_messages import chat, daemon  # noqa: F401 — fixtures used by name
from tests.test_chat_messages_lost import note, nothing_asked_yet, older, opened, seen, words_of  # noqa: F401
from tests.test_chat_messages import ID
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("flag_on", "host_home")]


@pytest.mark.parametrize("certain, since, lost", [
    (False, None, False),  # the pool could not tell: it proves nothing
    (False, "before", False),
    (True, "after", False),  # keeps ids only since later than the hand-over
    (True, "before", True),
    (True, None, True),
])
async def test_what_the_pool_says_is_written_down_only_when_it_proves_it(chat, daemon, note, certain, since, lost):  # noqa: F811
    daemon.dies = "after"  # the answer to the sending is lost: no word was noted
    await chat.send("one")
    daemon.down, daemon.dies = False, None
    await opened(chat)
    await older(3600)
    when = {"before": (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
            "after": datetime.now(timezone.utc).isoformat(), None: None}[since]

    async def delivery(_message_id):
        return {"ok": False, "error": "message_unknown", "messageId": ID, "certain": certain, "since": when}

    daemon.delivery = delivery
    await seen(chat)
    assert (await words_of(ID))[0] == ("lost" if lost else None)
