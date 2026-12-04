"""Recipes from a box's point of view — the recipe switcher's interface
(contract P0+P1, 02.09.2026).

- ``GET  /api/v1/hosts/{host_id}/recipes``               — all released
  recipes with ``fit`` / ``startable`` / ``reason`` / ``running`` / occupancy,
  fully computed; the frontend computes nothing itself.
- ``POST /api/v1/hosts/{host_id}/recipes/{slug}/start``  — solo start through
  the existing lifecycle (create an instance if needed, then
  ``runtime_manager.start_runtime``). Duo: 409 with a sentence.

Own router instead of an add-on to ``routers/hosts.py``: the hosts router is
CRUD plus the box wizard; this is the recipe side and lives together with
``services/recipe_switcher``. Same prefix, FastAPI handles that.

Write access is admin-only — the same reasoning as for the host write
paths: the start decides which box gets a command over SSH.
"""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.auth import Role, require_role, require_user
from app.database import get_session
from app.models.host import Host
from app.models.local_recipe import LocalRecipe
from app.routers.hosts import _get_host
from app.services import recipe_switcher
from app.services.activity import emit_event

router = APIRouter(prefix="/api/v1/hosts", tags=["hosts"])


async def _host_or_404(session: AsyncSession, host_id: str) -> Host:
    host = await _get_host(session, host_id)
    if host is None:
        raise HTTPException(status_code=404, detail=f"Host '{host_id}' nicht gefunden")
    return host


@router.get("/{host_id}/recipes")
async def list_recipes_for_host(
    host_id: str,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_user),
):
    """Order: running first, then startable, then greyed out (with a sentence)."""
    host = await _host_or_404(session, host_id)
    return await recipe_switcher.list_host_recipes(session, host)


class StartRecipeBody(BaseModel):
    """P3: the requested second box. Optional and only for two-box recipes —
    without it the backend takes the first free candidate (worker role
    first), so that a click without a dialog keeps working."""

    worker_host_id: str | None = None
    #: The explicit "yes, turn the pause off": an instance of this recipe on
    #: this box that is paused (``enabled = false``) is reused and enabled
    #: again. Without it such a start is a 409 ``runtime_paused``.
    resume_paused: bool = False


@router.post("/{host_id}/recipes/{slug}/start")
async def start_recipe_for_host(
    host_id: str,
    slug: str,
    request: Request,
    body: StartRecipeBody | None = None,
    session: AsyncSession = Depends(get_session),
    current_user=Depends(require_role(Role.ADMIN)),
):
    """Create the instance if it is missing, then start — solo and cluster alike (P3).

    The body is optional: a start without a body behaves as before.
    """
    host = await _host_or_404(session, host_id)
    recipe = (await session.exec(select(LocalRecipe).where(LocalRecipe.slug == slug))).first()
    if recipe is None:
        raise HTTPException(status_code=404, detail=f"Recipe '{slug}' not found")
    # Who switched? On 01.10.2026 a recipe switch could not be attributed
    # (backend logs gone after a deploy, one token = one account for browser
    # AND scripts). The client header separates the browser from curl/agents.
    try:
        await emit_event(
            session,
            "host.recipe_start_requested",
            f"{host.slug}: Start von {recipe.slug} angefordert",
            detail={
                "host_id": str(host.id),
                "recipe_slug": recipe.slug,
                "worker_host_id": body.worker_host_id if body else None,
                "resume_paused": bool(body and body.resume_paused),
                "user_id": str(getattr(current_user, "id", "") or ""),
                "client": (request.headers.get("user-agent") or "")[:160],
            },
        )
    except Exception:  # noqa: BLE001 — a note never prevents a start
        await session.rollback()
    try:
        return await recipe_switcher.start_recipe_on_host(
            session,
            host,
            recipe,
            worker_host_id=(body.worker_host_id if body else None),
            resume_paused=bool(body and body.resume_paused),
        )
    except recipe_switcher.RecipeStartError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.detail) from exc
