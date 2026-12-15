"""Shared process handle across recipe generations: drift ownership and
instance matching.

Field finding (two-box host, a new recipe generation of the same model
family): the new catalog recipe re-uses the process handle of the previous
generation's hand-made runtime row. When the new engine ran, the old row's
anchor check (``pgrep``/``docker inspect`` of that shared handle) said
"running", so the watcher treated the port's answer as the old row's own
and wrote the NEW model id into the OLD row (``model_identifier`` drift).
The recipe matcher's weakest signal (same ``model_identifier``) then took
the old — by now paused — row for the new recipe's instance, and starting
the new recipe failed with 409 ``runtime_paused``.

Two rules close this, both general (no recipe slug is special-cased):

1. Drift ownership: a running anchor only proves "a process with that name
   runs", not "it is THIS row's engine". If the served model is claimed by
   someone else — a catalog recipe this row is not an instance of, or
   another enabled row on the same endpoint — the answer is not this row's,
   and its identity is not rewritten. A drift write also re-checks that the
   row is still enabled (never into a paused row).
2. Instance matching ranks the signals: explicit ``topology.recipe_slug``
   beats ``recipe_ref`` in the launch command beats a bare model-id
   coincidence; an enabled instance beats a paused one, and a paused row
   only counts as the recipe's instance on an explicit link.

Test data: box-a, generic recipe slugs/model ids, TEST-NET addresses.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from sqlmodel import select

from app.models.host import Host
from app.models.local_recipe import LocalRecipe
from app.models.runtime import Runtime
from app.redis_client import RedisKeys
from app.services import recipe_switcher
from app.services import sse as sse_mod
from app.services.agent_runtime_switch import ProbedModel
from app.services.runtime_watcher import RuntimeWatcher

OLD_MODEL = "Vendor-Model-Gen1"
NEW_MODEL = "Vendor-Model-Gen2"
SHARED_HANDLE = "vendor-model-tf"
ENDPOINT = "http://192.0.2.10:8000/v1"


def _fake_get_redis(fake_redis):
    async def _get():
        return fake_redis

    return _get


def _ssh_host():
    return SimpleNamespace(kind="ssh", ssh_host="192.0.2.10", tailscale_host=None)


async def _old_row(session, *, enabled: bool = True, model: str = OLD_MODEL, **kw) -> Runtime:
    """The previous generation's hand-made row: ssh_process, the shared
    handle, NO ``recipe_slug`` back-link."""
    fields = dict(
        slug="vendor-model-gen1-tf-box-a",
        display_name="Vendor Model Gen1",
        runtime_type="ssh_process",
        endpoint=ENDPOINT,
        model_identifier=model,
        process_name=SHARED_HANDLE,
        launch_command="cd ~/gen1-recipe && ./start.sh",
        exclusive_memory=True,
        topology={"nodes": 2, "tp": 2},
        enabled=enabled,
    )
    fields.update(kw)
    rt = Runtime(**fields)
    session.add(rt)
    await session.commit()
    await session.refresh(rt)
    return rt


async def _new_recipe(session, **kw) -> LocalRecipe:
    fields = dict(
        slug="vendor-model-gen2-tf",
        display_name="Vendor Model Gen2",
        engine="ssh_process",
        model_identifier=NEW_MODEL,
        recipe_ref="https://example.invalid/vendor-model-gen2-recipe",
        process_name=SHARED_HANDLE,
        launch_template="cd ~/gen2-recipe && ./start.sh",
        port=8000,
    )
    fields.update(kw)
    recipe = LocalRecipe(**fields)
    session.add(recipe)
    await session.commit()
    await session.refresh(recipe)
    return recipe


async def _two_ticks(session, fake_redis, served: str) -> None:
    watcher = RuntimeWatcher(interval=90)
    with patch(
        "app.services.runtime_watcher.probe_runtime_model_info",
        new=AsyncMock(return_value=ProbedModel(served, None)),
    ), patch(
        "app.services.runtime_watcher.get_redis", _fake_get_redis(fake_redis),
    ), patch.object(
        sse_mod, "get_redis", _fake_get_redis(fake_redis),
    ), patch(
        "app.services.runtime_watcher.resolve_host_for_runtime",
        new=AsyncMock(return_value=_ssh_host()),
    ), patch(
        # The shared handle IS running — that is the whole point.
        "app.services.runtime_manager.anchor_running",
        new=AsyncMock(return_value=True),
    ), patch(
        "app.services.runtime_watcher.mark_agents_for_sync",
        new=AsyncMock(return_value=0),
    ):
        await watcher.tick(session=session)
        await watcher.tick(session=session)  # a second probe would confirm drift


# ── 1. Drift ownership ───────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_drift_not_written_when_served_model_belongs_to_another_catalog_recipe(
    async_session, fake_redis
):
    """The field scenario: shared handle running, the port serves the new
    recipe's model — the old row must keep its own identity."""
    old = await _old_row(async_session)
    await _new_recipe(async_session)

    await _two_ticks(async_session, fake_redis, NEW_MODEL)

    await async_session.refresh(old)
    assert old.model_identifier == OLD_MODEL


@pytest.mark.asyncio
async def test_drift_not_written_when_another_row_on_the_endpoint_carries_the_model(
    async_session, fake_redis
):
    """No catalog entry needed: another enabled row on the same endpoint
    already carries the served model — the answer is that row's."""
    old = await _old_row(async_session)
    other = Runtime(
        slug="gen2-instance", display_name="gen2", runtime_type="ssh_process",
        endpoint=ENDPOINT, model_identifier=NEW_MODEL, process_name="gen2-handle",
        enabled=True,
    )
    async_session.add(other)
    await async_session.commit()

    await _two_ticks(async_session, fake_redis, NEW_MODEL)

    await async_session.refresh(old)
    assert old.model_identifier == OLD_MODEL


@pytest.mark.asyncio
async def test_drift_still_applies_when_nobody_else_claims_the_model(async_session, fake_redis):
    """Control: an anchored row whose engine really moved to an unknown model
    (no recipe, no other row claims it) still follows — drift detection is
    not switched off, only made honest."""
    old = await _old_row(async_session)

    await _two_ticks(async_session, fake_redis, "Vendor-Model-Handbuilt")

    await async_session.refresh(old)
    assert old.model_identifier == "Vendor-Model-Handbuilt"


@pytest.mark.asyncio
async def test_drift_still_applies_to_the_recipes_own_instance(async_session, fake_redis):
    """Control: the row that IS the recipe's instance (explicit back-link)
    may take the recipe's model — e.g. a stale model id after a catalog bump."""
    recipe = await _new_recipe(async_session)
    own = await _old_row(
        async_session, slug="gen2-instance-box-a",
        topology={"nodes": 2, "recipe_slug": recipe.slug},
    )

    await _two_ticks(async_session, fake_redis, NEW_MODEL)

    await async_session.refresh(own)
    assert own.model_identifier == NEW_MODEL


@pytest.mark.asyncio
async def test_drift_write_never_lands_in_a_paused_row(async_session, fake_redis):
    """The row was paused between the probe and the confirming write (a
    hand test started meanwhile): the write must not land."""
    old = await _old_row(async_session)
    await fake_redis.setex(RedisKeys.runtime_drift_candidate(old.slug), 300, "Vendor-Model-X")
    old_id = old.id
    from sqlalchemy import update

    # Pause it behind the loaded object's back, as another request would:
    # the watcher's in-memory copy keeps saying "enabled".
    await async_session.exec(
        update(Runtime)
        .where(Runtime.id == old_id)
        .values(enabled=False)
        .execution_options(synchronize_session=False)
    )
    stale = old
    assert stale.enabled is True
    watcher = RuntimeWatcher(interval=90)

    with patch(
        "app.services.runtime_watcher.get_redis", _fake_get_redis(fake_redis),
    ), patch.object(
        sse_mod, "get_redis", _fake_get_redis(fake_redis),
    ), patch(
        "app.services.runtime_watcher.mark_agents_for_sync", new=AsyncMock(return_value=0),
    ):
        await watcher._handle_drift(async_session, fake_redis, stale, "Vendor-Model-X")

    row = (await async_session.exec(select(Runtime).where(Runtime.id == old_id))).one()
    await async_session.refresh(row)
    assert row.model_identifier == OLD_MODEL
    assert row.enabled is False


# ── 2. Instance matching ─────────────────────────────────────────────────────


def _recipe_obj(**kw) -> LocalRecipe:
    fields = dict(
        slug="vendor-model-gen2-tf", display_name="g2", engine="ssh_process",
        model_identifier=NEW_MODEL, recipe_ref="https://example.invalid/gen2",
    )
    fields.update(kw)
    return LocalRecipe(**fields)


def _row(slug: str, **kw) -> Runtime:
    fields = dict(
        slug=slug, display_name=slug, runtime_type="ssh_process", endpoint=ENDPOINT,
        model_identifier=NEW_MODEL, enabled=True,
    )
    fields.update(kw)
    return Runtime(**fields)


def test_match_strength_ranks_backlink_over_ref_over_model_id():
    recipe = _recipe_obj()
    backlinked = _row("a", topology={"recipe_slug": recipe.slug})
    by_ref = _row("b", launch_command=f"run {recipe.recipe_ref}")
    by_model = _row("c")
    foreign = _row("d", topology={"recipe_slug": "other"})
    s = recipe_switcher.match_strength
    assert s(recipe, backlinked) > s(recipe, by_ref) > s(recipe, by_model) > 0
    assert s(recipe, foreign) == 0


def test_best_instance_prefers_explicit_link_over_model_id_coincidence():
    recipe = _recipe_obj()
    corrupted = _row("old-gen1-row")  # carries the model id only
    real = _row("gen2-instance", topology={"recipe_slug": recipe.slug})
    assert recipe_switcher.best_instance(recipe, [corrupted, real]) is real
    assert recipe_switcher.best_instance(recipe, [real, corrupted]) is real


@pytest.mark.asyncio
async def test_paused_row_matched_only_by_model_id_does_not_block_the_start(session):
    """The field 409: the old row carries the new model id (drift poisoned)
    and is paused; it has no explicit link to the new recipe. It must not be
    taken for the new recipe's instance."""
    box = Host(slug="box-a", display_name="A", kind="ssh", ssh_host="192.0.2.10")
    session.add(box)
    await session.commit()
    await session.refresh(box)
    recipe = await _new_recipe(session)
    await _old_row(session, enabled=False, model=NEW_MODEL, host_id=box.id)

    found = await recipe_switcher._find_paused_instance(session, recipe, box)
    assert found is None


@pytest.mark.asyncio
async def test_paused_lookup_prefers_the_linked_row_over_a_newer_model_id_match(session):
    box = Host(slug="box-a", display_name="A", kind="ssh", ssh_host="192.0.2.10")
    session.add(box)
    await session.commit()
    await session.refresh(box)
    recipe = await _new_recipe(session)
    linked = await _old_row(
        session, slug="gen2-instance-box-a", enabled=False, host_id=box.id,
        model=NEW_MODEL, topology={"nodes": 2, "recipe_slug": recipe.slug},
    )
    # Newer (created later) but only a model-id coincidence.
    await _old_row(session, enabled=False, model=NEW_MODEL, host_id=box.id)

    found = await recipe_switcher._find_paused_instance(session, recipe, box)
    assert found is not None and found.id == linked.id


# ── 3. The whole field chain, end to end ─────────────────────────────────────


@pytest.mark.asyncio
async def test_field_chain_new_engine_runs_old_row_paused_new_recipe_not_blocked(
    async_session, fake_redis
):
    """Old row enabled while the new recipe's engine runs under the shared
    handle → watcher ticks → old row paused (hand test) → the new recipe's
    start must not find the old row as its paused instance."""
    box = Host(slug="box-a", display_name="A", kind="ssh", ssh_host="192.0.2.10")
    async_session.add(box)
    await async_session.commit()
    await async_session.refresh(box)
    recipe = await _new_recipe(async_session)
    old = await _old_row(async_session, host_id=box.id)

    await _two_ticks(async_session, fake_redis, NEW_MODEL)

    old.enabled = False
    async_session.add(old)
    await async_session.commit()
    await async_session.refresh(old)
    assert old.model_identifier == OLD_MODEL
    assert await recipe_switcher._find_paused_instance(async_session, recipe, box) is None
