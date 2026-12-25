"""The chat list row says what runs the chat: the program's name, the model
and the box — read from rows MC already stores (no probe), batched for the
whole list (no query per chat)."""
from __future__ import annotations

import uuid

from sqlalchemy import event
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.host import Host
from app.models.runtime import Runtime
from app.models.runtime_host import RuntimeHost
from app.services import chat_record
from tests.conftest import test_engine
from tests.test_chat_record import flag_on, host_home  # noqa: F401 — fixtures used by name
from tests.test_chat_switch import _User


async def _host(name: str) -> Host:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        h = Host(id=uuid.uuid4(), slug=f"h-{uuid.uuid4().hex[:6]}", display_name=name, kind="ssh")
        s.add(h)
        await s.commit()
        return h


async def _runtime(model: str, host: Host | None = None) -> Runtime:
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        slug = f"rt-{uuid.uuid4().hex[:6]}"
        rt = Runtime(id=uuid.uuid4(), slug=slug, display_name=slug, runtime_type="vllm_docker",
                     endpoint=f"http://{slug}.invalid/v1", model_identifier=model,
                     host_id=host.id if host else None)
        s.add(rt)
        await s.commit()
        return rt


async def _chat(make_agent, rt: Runtime | None, harness: str = "omp"):
    agent = await make_agent(name="A", slug=f"a-{uuid.uuid4().hex[:6]}", harness=harness,
                             runtime_id=rt.id if rt else None, model="m")
    async with AsyncSession(test_engine, expire_on_commit=False) as s:
        chat = await chat_record.create_chat(s, _User(), agent, title="T")
        await s.commit()
    return chat


async def _rows() -> dict[str, dict]:
    async with AsyncSession(test_engine) as s:
        return {r["id"]: r for r in await chat_record.list_chats(s, _User())}


async def test_a_row_names_the_program_and_the_box(make_agent):
    box = await _host("Box A")
    chat = await _chat(make_agent, await _runtime("org/DeepSeek-V4.1-Flash", box))
    row = (await _rows())[str(chat.id)]
    assert row["harnessLabel"] == "omp"
    assert row["model"] == "org/DeepSeek-V4.1-Flash"
    assert row["boxName"] == "Box A"


async def test_a_two_box_runtime_names_both_boxes(make_agent):
    head, worker = await _host("Box A"), await _host("Box B")
    rt = await _runtime("M", head)
    async with AsyncSession(test_engine) as s:
        s.add(RuntimeHost(runtime_id=rt.id, host_id=worker.id, role="worker", node_rank=1))
        await s.commit()
    chat = await _chat(make_agent, rt)
    assert (await _rows())[str(chat.id)]["boxName"] == "Box A + Box B"


async def test_no_box_and_an_unknown_program_stay_honest(make_agent):
    chat = await _chat(make_agent, await _runtime("M"), harness="claude")
    row = (await _rows())[str(chat.id)]
    assert row["harnessLabel"] == "Claude Code"
    assert row["boxName"] is None


async def test_the_list_asks_the_same_number_of_queries_for_one_chat_or_many(make_agent):
    box = await _host("Box A")

    async def count() -> int:
        n = 0

        def seen(*_a, **_k):
            nonlocal n
            n += 1

        event.listen(test_engine.sync_engine, "before_cursor_execute", seen)
        try:
            await _rows()
        finally:
            event.remove(test_engine.sync_engine, "before_cursor_execute", seen)
        return n

    await _chat(make_agent, await _runtime("M1", box))
    one = await count()
    for i in range(3):
        await _chat(make_agent, await _runtime(f"M{i + 2}", await _host(f"Box {i}")))
    assert await count() == one


# ── The model's display name: only from the catalogue (manifest or its cache),
#    never made up, never a probe. ──────────────────────────────────────────


async def test_a_model_the_catalogue_manifest_names_shows_that_name(make_agent):
    chat = await _chat(make_agent, await _runtime("claude-opus-5"))
    assert (await _rows())[str(chat.id)]["modelLabel"] == "Claude Opus 5"


async def test_a_name_the_cached_catalogue_holds_is_used_without_asking_the_provider(make_agent, monkeypatch):
    import json

    from app.redis_client import RedisKeys, get_redis
    from app.services import model_catalog

    async def no_probe(*_a, **_k):  # a probe here would be a bug
        raise AssertionError("the list must not probe a provider")

    monkeypatch.setattr(model_catalog, "discover_provider", no_probe)
    redis = await get_redis()
    await redis.set(RedisKeys.model_catalog_provider("spark-1"), json.dumps({"models": [{"id": "org/Own-Model", "display_name": "Own Model 2"}]}))
    chat = await _chat(make_agent, await _runtime("org/Own-Model"))
    assert (await _rows())[str(chat.id)]["modelLabel"] == "Own Model 2"


async def test_a_model_the_catalogue_does_not_name_has_no_label(make_agent):
    chat = await _chat(make_agent, await _runtime("org/DeepSeek-V4.1-Flash"))
    assert (await _rows())[str(chat.id)]["modelLabel"] is None
