"""An open view of a place chat hears its place change, through the real
stream, on real Postgres (``test_chat_place_view``: why not on SQLite)."""
from __future__ import annotations

from tests import test_chat_place_view as view
from tests.test_chat_place_view import rig, watching  # noqa: F401  fixtures used by name
from tests.test_fs_index_postgres import pytestmark  # noqa: F401  only on the Postgres lane


async def test_an_open_view_hears_starting_on_paused_and_off(rig, watching, monkeypatch):  # noqa: F811
    await view.hears_starting_on_paused_and_off(rig, watching, monkeypatch)


async def test_a_failed_start_and_an_install_are_heard(rig, watching, monkeypatch):  # noqa: F811
    await view.hears_a_failed_start_and_an_install(rig, watching, monkeypatch)


async def test_a_waiting_view_hears_the_count_at_the_next_look_and_its_own_start(rig, watching, monkeypatch):  # noqa: F811
    await view.hears_the_count_at_the_next_look_and_its_own_start(rig, watching, monkeypatch)
