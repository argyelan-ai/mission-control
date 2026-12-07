"""Vision capability per runtime, passed on to omp agents (W3, 06.09.2026).

Verified finding (live, 06.09.2026): the engine (GLM-5.3-Flash EXL3, vLLM)
answers images correctly via the API. omp in the agent container so far got from MC
a ``models.yml`` WITHOUT an ``input:`` list — the MC model counted as text-only for omp,
and its resolution path (``s.find(u => u.input.includes
("image"))``, read up with ``grep`` in the omp binary ``/usr/local/bin/omp`` v18.1.10,
unchanged in v18.10.1) fell back to a built-in, never configured default vision
model — result: ``401 Incorrect API key provided: sk-noauth`` against
api.openai.com instead of against our own box.

What is secured here — every check WITH a sabotage probe (a counter case that
would pass without the new rule):

  * Migration 0196 (source level): two additive NOT NULL columns with
    server default false, the downgrade takes both back, the seed is a
    name/slug pattern (NO device data, ADR-077 rule 7).
  * ``runtimes.supports_vision`` / ``local_recipes.supports_vision`` exist on
    the models and default to false (the safe start state:
    an unknown runtime blocks images instead of sending them
    externally unasked).
  * ``build_runtime_env`` (omp branch) sets ``OMP_MODEL_INPUT`` from
    ``runtime.supports_vision`` — counter case: without the field the old,
    broken state would remain (no ``input:`` in models.yml).
  * ``render-omp-config.sh`` renders ``input: [text, image]`` or ``[text]``
    in models.yml from ``OMP_MODEL_INPUT`` — counter case: "text" without "image"
    yields ``[text]``.
  * ``recipe_switcher.build_runtime_from_recipe`` copies the catalog field into
    the instance; ``slot_runtimes.write_slot_state`` carries it into the slot row
    as well — counter case: a call without the argument (``None``) leaves the
    existing value untouched, does NOT overwrite it with false.
  * ``GET /runtimes`` / ``PATCH /runtimes/db/{slug}`` carry the field — both
    hang on ``model_dump()``, no special handling needed, but a
    regression test pins that down.

Test data are called box-a / recipe-x / rt-a. No network, no Docker: the
render script check runs directly against ``docker/omp-bridge/render-omp-
config.sh`` with a temp ``HOME`` and without bootstrap.
"""
from __future__ import annotations

import importlib.util
import os
import pathlib
import subprocess
import sys
import types
from pathlib import Path

import pytest
from sqlalchemy import inspect as sa_inspect

from app.models.host import Host
from app.models.local_recipe import LocalRecipe
from app.models.runtime import Runtime
from app.services import slot_runtimes
from app.services.host_resolver import resolved_host_from_row
from app.services.recipe_switcher import build_runtime_from_recipe
from tests.conftest import test_engine

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_PATH = (
    pathlib.Path(__file__).parents[1]
    / "alembic"
    / "versions"
    / "0196_runtime_supports_vision.py"
)
RENDER_SCRIPT = REPO_ROOT / "docker" / "omp-bridge" / "render-omp-config.sh"


# ── 1. Migration 0196 (Quelltext-Ebene) ──────────────────────────────────────


def _load_migration():
    if not MIGRATION_PATH.is_file():
        pytest.fail(f"Migration 0196 not present at {MIGRATION_PATH}")

    calls: dict[str, list] = {"add_column": [], "drop_column": [], "execute": []}
    op_shim = types.SimpleNamespace(
        add_column=lambda *a, **k: calls["add_column"].append((a, k)),
        drop_column=lambda *a, **k: calls["drop_column"].append((a, k)),
        execute=lambda *a, **k: calls["execute"].append((a, k)),
    )
    import alembic as _alembic

    _alembic.op = op_shim
    sys.modules["alembic.op"] = op_shim

    spec = importlib.util.spec_from_file_location("mig0196", str(MIGRATION_PATH))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module, calls


def test_migration_metadata():
    module, _ = _load_migration()
    assert module.revision == "0196_runtime_supports_vision"
    assert module.down_revision == "0195_runtime_serving_since"
    assert module.branch_labels is None
    assert module.depends_on is None


def test_migration_upgrade_adds_both_columns_not_null_default_false():
    module, calls = _load_migration()
    module.upgrade()

    added = {(table, col.name): col for (table, col), _kw in calls["add_column"]}
    assert set(added) == {
        ("runtimes", "supports_vision"),
        ("local_recipes", "supports_vision"),
    }
    for col in added.values():
        assert col.nullable is False
        # server_default carries the "false" text clause — additive/safe for
        # every existing row.
        assert col.server_default is not None

    # The seed is a name/slug pattern — no device data (ADR-077 rule 7).
    seed_sql = "\n".join(a[0] for a, _k in calls["execute"])
    assert "runtimes" in seed_sql and "local_recipes" in seed_sql
    assert "glm53-exl3" in seed_sql
    assert "glm-5.3-flash-exl3" in seed_sql.lower()
    assert "vision" in seed_sql.lower()
    # Sabotage probe (review finding 06.09.2026): no bare "glm53%" any more — that
    # would also have swept along glm53-dflash-sparks (not proven live).
    assert "'glm53%'" not in seed_sql
    # Sabotage probe: no hostname/no IP in the seed pattern.
    assert "192." not in seed_sql
    assert "ssh" not in seed_sql.lower()
    # The slot row follows the vision capability of its box (review finding).
    assert "is_slot" in seed_sql


def test_migration_downgrade_drops_both_columns():
    module, calls = _load_migration()
    module.upgrade()
    module.downgrade()

    dropped = {a for a, _k in calls["drop_column"]}
    assert dropped == {("runtimes", "supports_vision"), ("local_recipes", "supports_vision")}


# ── 1b. Seed logic, functional (review finding 06.09.2026) ──────────────────────
#
# Does the REAL WHERE clause from the migration file run against a real
# SQLite table — not just a string check. Only translation:
# ``ILIKE`` → ``LIKE`` (SQLite is case-insensitive for ASCII by default
# with LIKE — identical behaviour for our pure ASCII patterns). The
# boolean logic of the clause itself stays unchanged from the migration.


def _sqlite_where(pg_where: str) -> str:
    return pg_where.replace("ILIKE", "LIKE")


def _seed_test_db(rows: list[dict]) -> "sqlite3.Connection":
    import sqlite3

    conn = sqlite3.connect(":memory:")
    conn.execute(
        """
        CREATE TABLE runtimes (
            id TEXT PRIMARY KEY, host_id TEXT, slug TEXT, display_name TEXT,
            model_identifier TEXT, is_slot INTEGER, supports_vision INTEGER
        )
        """
    )
    for row in rows:
        conn.execute(
            "INSERT INTO runtimes VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                row["id"], row.get("host_id"), row["slug"], row["display_name"],
                row["model_identifier"], int(row.get("is_slot", False)),
                int(row.get("supports_vision", False)),
            ),
        )
    conn.commit()
    return conn


def _run_seed(conn, module) -> None:
    conn.execute(f"UPDATE runtimes SET supports_vision = 1 WHERE {_sqlite_where(module._SEED_WHERE)}")
    conn.execute(f"UPDATE runtimes SET supports_vision = 1 WHERE {_sqlite_where(module._SLOT_SYNC_WHERE)}")
    conn.commit()


def _vision(conn, slug: str) -> bool:
    row = conn.execute(
        "SELECT supports_vision FROM runtimes WHERE slug = ?", (slug,)
    ).fetchone()
    return bool(row[0])


def test_seed_matches_the_reported_slot_row_directly():
    """The reported case: the slot row itself already carries the model name
    in its own model_identifier (hyphen spelling) — the extended
    name rule must hit it WITHOUT the join step."""
    module, _ = _load_migration()
    conn = _seed_test_db([
        dict(id="1", host_id="h1", slug="dgx-spark-slot", is_slot=True,
             display_name="DGX Spark :8000", model_identifier="org/GLM-5.3-Flash-EXL3"),
    ])
    _run_seed(conn, module)
    assert _vision(conn, "dgx-spark-slot") is True


def test_seed_leaves_dflash_variant_false():
    """Sabotage probe: glm53-dflash-sparks is NOT proven live and must
    not be swept along by an over-broad 'glm53%' pattern."""
    module, _ = _load_migration()
    conn = _seed_test_db([
        dict(id="1", slug="glm53-dflash-sparks", display_name="GLM-5.3-Flash DFlash Sparks",
             model_identifier="org/GLM-5.3-Flash-DFlash-Sparks"),
    ])
    _run_seed(conn, module)
    assert _vision(conn, "glm53-dflash-sparks") is False


def test_seed_slot_sync_inherits_vision_from_sibling_on_same_host():
    """A slot row whose OWN name/slug matches no pattern must
    still become vision-capable if another row of the SAME box already carries exactly
    the same model_identifier as vision-capable — the slot
    row serves exactly what that row describes.

    Sabotage probe: a row of the same name on ANOTHER box must NOT
    infect (host_id condition)."""
    module, _ = _load_migration()
    conn = _seed_test_db([
        # Already vision-capable (through an earlier rule not reproduced here)
        # — name/slug deliberately match NO name pattern.
        dict(id="1", host_id="box-a", slug="recipe-x-box-a",
             display_name="Recipe X (Box A)", model_identifier="org/custom-engine-9000",
             supports_vision=True),
        # Slot row of the same box, same model_identifier, own name
        # matches no pattern — must become true via the join.
        dict(id="2", host_id="box-a", slug="box-a-slot", is_slot=True,
             display_name="BOX-A :8000", model_identifier="org/custom-engine-9000"),
        # Counter case: same model_identifier, but a DIFFERENT box — stays false.
        dict(id="3", host_id="box-b", slug="box-b-slot", is_slot=True,
             display_name="BOX-B :8000", model_identifier="org/custom-engine-9000"),
    ])
    _run_seed(conn, module)
    assert _vision(conn, "box-a-slot") is True
    assert _vision(conn, "box-b-slot") is False


async def test_runtime_and_local_recipe_expose_supports_vision_column():
    """SQLModel exposes the field; the live schema (SQLite test DB) too."""
    async with test_engine.connect() as conn:
        rt_cols = {
            c["name"]: c
            for c in await conn.run_sync(lambda sc: sa_inspect(sc).get_columns("runtimes"))
        }
        recipe_cols = {
            c["name"]: c
            for c in await conn.run_sync(
                lambda sc: sa_inspect(sc).get_columns("local_recipes")
            )
        }
    assert rt_cols["supports_vision"]["nullable"] is False
    assert recipe_cols["supports_vision"]["nullable"] is False

    rt = Runtime(slug="fresh-rt", display_name="Fresh", runtime_type="cloud", endpoint="x")
    assert rt.supports_vision is False
    recipe = LocalRecipe(
        slug="fresh-recipe", display_name="Fresh", engine="vllm_docker",
        model_identifier="org/fresh",
    )
    assert recipe.supports_vision is False


# ── 2. build_runtime_env (omp) → OMP_MODEL_INPUT ─────────────────────────────


def _omp_runtime(**over) -> Runtime:
    defaults = dict(
        slug="omp-vision-rt",
        display_name="omp headless (vision test)",
        runtime_type="omp",
        endpoint="http://192.0.2.20:8000/v1",
        model_identifier="org/glm53-exl3",
        enabled=True,
        supports_tools=True,
    )
    defaults.update(over)
    return Runtime(**defaults)


@pytest.mark.asyncio
async def test_build_runtime_env_sets_text_image_when_vision_true(async_session):
    from app.routers.internal import build_runtime_env

    env = await build_runtime_env(_omp_runtime(supports_vision=True), async_session)
    assert env["OMP_MODEL_INPUT"] == "text,image"


@pytest.mark.asyncio
async def test_build_runtime_env_sets_text_only_when_vision_false(async_session):
    """Sabotage probe: the safe default — without the vision flag no 'image'."""
    from app.routers.internal import build_runtime_env

    env = await build_runtime_env(_omp_runtime(supports_vision=False), async_session)
    assert env["OMP_MODEL_INPUT"] == "text"
    assert "image" not in env["OMP_MODEL_INPUT"]


# ── 3. Rezept → Instanz → Slot-Zeile ─────────────────────────────────────────


async def _host(session, slug: str = "box-a", **kw) -> Host:
    fields = dict(display_name=slug.upper(), kind="ssh", ssh_host="192.0.2.10")
    fields.update(kw)
    host = Host(slug=slug, **fields)
    session.add(host)
    await session.commit()
    await session.refresh(host)
    return host


TEMPLATE = (
    "docker run -d --name {container_name} --label mc.runtime.slug={slug} "
    "-p {port}:8000 img"
)


@pytest.mark.asyncio
async def test_build_runtime_from_recipe_copies_supports_vision(async_session):
    host = await _host(async_session)
    recipe = LocalRecipe(
        slug="glm53-exl3", display_name="GLM-5.3-Flash EXL3", engine="vllm_docker",
        model_identifier="org/glm53-exl3", launch_template=TEMPLATE, port=8000,
        context_len=131072, supports_vision=True,
    )
    async_session.add(recipe)
    await async_session.commit()
    await async_session.refresh(recipe)

    instance = await build_runtime_from_recipe(
        async_session, recipe, host, resolved_host_from_row(host)
    )
    assert instance.supports_vision is True


@pytest.mark.asyncio
async def test_build_runtime_from_recipe_defaults_false_for_non_vision_recipe(async_session):
    """Counter case: Qwen3.8 Flash Next — no vision flag in the catalog."""
    host = await _host(async_session, slug="box-b")
    recipe = LocalRecipe(
        slug="qwen38-flash-next", display_name="Qwen3.8 Flash Next", engine="vllm_docker",
        model_identifier="org/qwen38-flash-next", launch_template=TEMPLATE, port=8000,
        context_len=131072,
    )
    async_session.add(recipe)
    await async_session.commit()
    await async_session.refresh(recipe)

    instance = await build_runtime_from_recipe(
        async_session, recipe, host, resolved_host_from_row(host)
    )
    assert instance.supports_vision is False


@pytest.mark.asyncio
async def test_write_slot_state_applies_supports_vision(async_session):
    host = await _host(async_session, slug="box-slot")
    slot = Runtime(
        slug="box-slot-slot", host_id=host.id, display_name="BOX-SLOT :8000",
        runtime_type="openai_compatible", endpoint="http://192.0.2.10:8000/v1",
        model_identifier="org/old-recipe", is_slot=True, exclusive_memory=False,
        enabled=True, supports_vision=False,
    )
    async_session.add(slot)
    await async_session.commit()
    await async_session.refresh(slot)

    updated = await slot_runtimes.write_slot_state(
        async_session, host.id, model="org/glm53-exl3", supports_vision=True,
    )
    assert updated is not None
    assert updated.supports_vision is True


@pytest.mark.asyncio
async def test_write_slot_state_leaves_supports_vision_when_not_given(async_session):
    """Sabotage probe: a call without the argument must NOT silently reset a set value
    to false."""
    host = await _host(async_session, slug="box-slot-2")
    slot = Runtime(
        slug="box-slot-2-slot", host_id=host.id, display_name="BOX-SLOT-2 :8000",
        runtime_type="openai_compatible", endpoint="http://192.0.2.10:8000/v1",
        model_identifier="org/glm53-exl3", is_slot=True, exclusive_memory=False,
        enabled=True, supports_vision=True,
    )
    async_session.add(slot)
    await async_session.commit()
    await async_session.refresh(slot)

    updated = await slot_runtimes.write_slot_state(
        async_session, host.id, model="org/glm53-exl3-v2",
    )
    assert updated is not None
    assert updated.supports_vision is True


# ── 4. API: GET /runtimes, live-status, PATCH ────────────────────────────────


@pytest.mark.asyncio
async def test_list_runtimes_serializes_supports_vision(async_session, auth_client):
    rt = _omp_runtime(slug="list-vision-rt", supports_vision=True)
    async_session.add(rt)
    await async_session.commit()

    body = (await auth_client.get("/api/v1/runtimes")).json()
    row = next(r for r in body["runtimes"] if r["slug"] == "list-vision-rt")
    assert row["supports_vision"] is True


@pytest.mark.asyncio
async def test_patch_runtime_sets_supports_vision(async_session, auth_client):
    rt = _omp_runtime(slug="patch-vision-rt", supports_vision=False)
    async_session.add(rt)
    await async_session.commit()

    resp = await auth_client.patch(
        "/api/v1/runtimes/db/patch-vision-rt", json={"supports_vision": True}
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["supports_vision"] is True

    await async_session.refresh(rt)
    assert rt.supports_vision is True


# ── 5. render-omp-config.sh — models.yml `input:` ────────────────────────────


def _run_render_script(tmp_path: Path, *, model_input: str | None, extra_env: dict | None = None) -> Path:
    if not RENDER_SCRIPT.is_file():
        pytest.fail(f"render-omp-config.sh nicht gefunden unter {RENDER_SCRIPT}")

    home = tmp_path / "home"
    home.mkdir()
    # Never inherit runtime-shaped variables: inside an omp agent container
    # OMP_ENV_FILE points at the agent's REAL omp.env and the script honours it
    # over OMP_HOME (2026-09-07 incident — an omp agent rewrote its own config while
    # running this suite). Start from a scrubbed env and pin every path.
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(("OMP_", "OPENAI_", "PI_CODING_AGENT_DIR"))
    }
    env.update(
        HOME=str(home),
        OMP_PROFILE="mc-agent",
        OMP_HOME=str(home / ".omp"),
        OMP_ENV_FILE=str(home / ".omp" / "omp.env"),
        OPENAI_BASE_URL="http://192.0.2.20:8000/v1",
        OPENAI_MODEL="org/glm53-exl3",
    )
    if model_input is not None:
        env["OMP_MODEL_INPUT"] = model_input
    else:
        env.pop("OMP_MODEL_INPUT", None)
    env.update(extra_env or {})

    result = subprocess.run(
        [str(RENDER_SCRIPT), "--no-bootstrap"],
        env=env, capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    return home / ".omp" / "profiles" / "mc-agent" / "agent" / "models.yml"


def test_render_script_writes_input_text_image_when_vision_flag_set(tmp_path):
    models_yml = _run_render_script(tmp_path, model_input="text,image")
    content = models_yml.read_text()
    assert "input: [text, image]" in content


def test_render_script_writes_input_text_only_by_default(tmp_path):
    """Sabotage probe: without OMP_MODEL_INPUT (old/unknown runtime) the
    safe default [text] stays — no silent 'image'."""
    models_yml = _run_render_script(tmp_path, model_input=None)
    content = models_yml.read_text()
    assert "input: [text]" in content
    assert "image" not in content


def test_render_script_writes_input_text_only_when_flag_explicitly_text(tmp_path):
    models_yml = _run_render_script(tmp_path, model_input="text")
    content = models_yml.read_text()
    assert "input: [text]" in content


def _model_entry(models_yml: Path) -> dict:
    import yaml

    data = yaml.safe_load(models_yml.read_text())
    (model,) = data["providers"]["mc-openai"]["models"]
    return model


def test_render_script_lifts_the_image_count_budget_for_a_vision_runtime(tmp_path):
    """omp (18.11.3+) caps a request at 5 images for a provider its catalog
    does not know — mc-openai. From the 6th screenshot on it dropped the
    oldest image every turn, the history changed and the engine's prefix
    cache missed: every later screenshot turn prefilled everything again."""
    model = _model_entry(_run_render_script(tmp_path, model_input="text,image"))
    assert model["input"] == ["text", "image"]
    assert model["imageCountBudget"] == 200


def test_render_script_sets_no_image_count_budget_for_a_text_runtime(tmp_path):
    """Sabotage-Probe: a text runtime sends no images — no budget line."""
    model = _model_entry(_run_render_script(tmp_path, model_input="text"))
    assert model["input"] == ["text"]
    assert "imageCountBudget" not in model


def test_render_script_takes_an_engines_own_image_limit(tmp_path):
    """An engine started with fewer images per prompt (vLLM
    --limit-mm-per-prompt) sets its own budget."""
    model = _model_entry(_run_render_script(
        tmp_path, model_input="text,image", extra_env={"OMP_IMAGE_COUNT_BUDGET": "4"}))
    assert model["imageCountBudget"] == 4


@pytest.mark.parametrize("bad", ["0", "-3", "abc", "07", "4.5"])
def test_render_script_falls_back_to_200_for_a_budget_omp_would_reject(tmp_path, bad):
    """Sabotage-Probe: omp answers a non-positive budget by turning off every
    custom provider — mc-openai included. The script must never write one."""
    model = _model_entry(_run_render_script(
        tmp_path, model_input="text,image", extra_env={"OMP_IMAGE_COUNT_BUDGET": bad}))
    assert model["imageCountBudget"] == 200


def test_render_script_never_touches_inherited_omp_env_file(tmp_path, monkeypatch):
    """Sabotage probe (incident 07.09.2026): if the suite runs inside an omp agent
    container, OMP_ENV_FILE points at its REAL omp.env. The helper must
    never inherit this value — the file must stay untouched."""
    live_env = tmp_path / "live-agent" / ".omp" / "omp.env"
    live_env.parent.mkdir(parents=True)
    live_env.write_text("OPENAI_MODEL=GLM-5.3-Flash-EXL3\nHOME=/home/agent\n")
    monkeypatch.setenv("OMP_ENV_FILE", str(live_env))
    monkeypatch.setenv("OMP_TURN_SIGNAL_FILE", str(tmp_path / "live-agent" / "turn-signal.ndjson"))

    models_yml = _run_render_script(tmp_path, model_input="text")

    assert models_yml.is_file()
    assert live_env.read_text() == "OPENAI_MODEL=GLM-5.3-Flash-EXL3\nHOME=/home/agent\n"
    assert (tmp_path / "home" / ".omp" / "omp.env").is_file()
