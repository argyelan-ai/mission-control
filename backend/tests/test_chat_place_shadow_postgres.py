"""ADR-121, P6 step 1, the shadow (Postgres only): a session of the same name
in an agent's chat and in a chat with a place of its own, begun on that agent,
are two sessions. A place chooses its journals' names."""
from __future__ import annotations

from app.models.chat_place import ChatPlace
from tests.chat_journal_kit import Journal, entries, source, to_end
from tests.test_chat_core_shadow import clean_shadow, shadow, shadow_chat, shadow_mode  # noqa: F401 — fixtures used by name
from tests.test_chat_core_write import _db
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


async def test_a_place_chat_and_its_agents_chat_keep_their_sessions_apart(tmp_path, shadow_mode, make_agent):  # noqa: F811
    agent = await make_agent(name="A", slug="a", harness="omp")
    async with _db() as s:
        place = ChatPlace()
        s.add(place)
        await s.commit()
    mine = await shadow_chat(legacy_agent_id=agent.id, agent_default=True)
    placed = await shadow_chat(legacy_agent_id=agent.id, place_id=place.id, harness="omp")
    j = Journal(tmp_path / "agent", native="same").open()
    j.write(j.say("msg:m1", "the agent's"))
    await to_end(source(j, mine))
    k = Journal(tmp_path / "place", native="same").open()
    k.write(k.say("msg:x", "the place's"))
    await to_end(source(k, placed))
    assert [e["event"]["text"] for e in await entries(mine, shadow.shadow_session)] == ["the agent's"]
    assert [e["event"]["text"] for e in await entries(placed, shadow.shadow_session)] == ["the place's"]
