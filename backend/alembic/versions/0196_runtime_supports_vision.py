"""Vision capability per runtime/recipe — pass it on to omp agents (W3, 06.09.2026).

Verified finding (live, 06.09.2026): the engine (GLM-5.3-Flash EXL3 on the
head box, vLLM, ``--limit-mm-per-prompt {"image":4,"video":1}``) answers
images correctly over the API — but omp in the agent container gets a
``models.yml`` from MC without an ``input:`` list (``docker/omp-bridge/render-omp-
config.sh``). Without ``input: [text, image]`` the MC model counts as
text-only for omp; its resolution path (``s.find(u => u.input.includes("image"))``,
looked up with ``grep`` in the omp binary ``/usr/local/bin/omp``) then falls
back to a built-in default vision model that was never configured —
result: ``401 Incorrect API key provided: sk-noauth`` against api.openai.com
instead of against our own box.

This migration only carries the DECLARATIVE truth — WHICH runtime/WHICH
recipe can handle images. Passing it on to omp (``OMP_MODEL_INPUT`` →
``build_runtime_env`` → ``render-omp-config.sh`` → ``models.yml``/
``modelRoles.vision``/``images.blockImages``) is code, not a migration.

TWO columns, additive, ``NOT NULL DEFAULT false`` — every existing row stays
valid without changes (the assumption "cannot handle images" is the safe
start state: omp then blocks images explicitly instead of sending them
unasked to an external provider, see render-omp-config.sh):

- ``runtimes.supports_vision`` — the running instance.
- ``local_recipes.supports_vision`` — the catalog entry that the recipe
  switcher writes into the recipe row AND the slot row on start
  (``services.recipe_switcher.build_runtime_from_recipe`` /
  ``services.slot_runtimes.write_slot_state``).

Seed (pattern update, NO device data — only name/slug patterns, see
ADR-077 rule 7): rows whose ``display_name``/``model_identifier`` contains
"Vision", or whose ``slug``/``model_identifier`` points to the EXL3 variant of
GLM-5.3-Flash, are set to ``true`` — GLM-5.3-Flash EXL3 runs vision, proven
live (06.09.2026, red test image → answered "red"). Everything else
(e.g. Qwen3.8 Flash Next, but also ``glm53-dflash-sparks`` — only the EXL3
variant is proven live, DFlash stays ``false`` until its own proof) stays
``false``. A fresh/public checkout without matching rows runs a no-op
UPDATE — harmless.

Review finding (06.09.2026): the first version missed the slot row of the
running box — its ``model_identifier`` is stored as ``GLM-5.3-Flash-EXL3`` in
the DB (with dot/hyphens), not as the run-together ``glm53``, and does not
contain the word "vision" either. Two follow-up fixes:

1. The name pattern now explicitly covers ``GLM-5.3-Flash-EXL3`` (as a
   substring, ``ILIKE``, case-insensitive) — in addition to the catalog slug
   ``glm53-exl3%``.
2. A second step brings along every slot row (``is_slot = true``) whose
   ``model_identifier`` exactly matches a row of the SAME box (``host_id``)
   already recognised as vision-capable — regardless of whether its own
   name/slug fits a pattern. A slot row always serves exactly what the
   currently running recipe serves; so it MUST take over its vision
   capability, otherwise after every backend restart the box would stay
   without vision until the next recipe switch, although it has long been
   running a vision-capable model.

Revision ID: 0196_runtime_supports_vision
Revises: 0195_runtime_serving_since
"""
import sqlalchemy as sa
from alembic import op

revision = "0196_runtime_supports_vision"
down_revision = "0195_runtime_serving_since"
branch_labels = None
depends_on = None

# Only the EXL3 variant is proven live (06.09.2026) — ``glm53-dflash-
# sparks``/DFlash deliberately stays out until it has its own proof.
_SEED_WHERE = """
    display_name ILIKE '%vision%'
    OR model_identifier ILIKE '%vision%'
    OR slug ILIKE 'glm53-exl3%'
    OR model_identifier ILIKE '%glm-5.3-flash-exl3%'
"""

# A slot row ALWAYS serves exactly what the currently running recipe serves
# on the same box — so its vision capability follows the row with the same
# model_identifier on the same host, regardless of its own name/slug (which
# for a slot row reads "<box> :8000" and never names the recipe).
_SLOT_SYNC_WHERE = """
    is_slot = true
    AND supports_vision = false
    AND EXISTS (
        SELECT 1 FROM runtimes AS src
        WHERE src.host_id = runtimes.host_id
          AND src.model_identifier = runtimes.model_identifier
          AND src.supports_vision = true
          AND src.id != runtimes.id
    )
"""


def upgrade() -> None:
    op.add_column(
        "runtimes",
        sa.Column(
            "supports_vision",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.add_column(
        "local_recipes",
        sa.Column(
            "supports_vision",
            sa.Boolean(),
            nullable=False,
            server_default=sa.text("false"),
        ),
    )
    op.execute(f"UPDATE runtimes SET supports_vision = true WHERE {_SEED_WHERE}")
    op.execute(f"UPDATE local_recipes SET supports_vision = true WHERE {_SEED_WHERE}")
    op.execute(f"UPDATE runtimes SET supports_vision = true WHERE {_SLOT_SYNC_WHERE}")


def downgrade() -> None:
    op.drop_column("local_recipes", "supports_vision")
    op.drop_column("runtimes", "supports_vision")
