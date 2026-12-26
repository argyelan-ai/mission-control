"""ADR-121 §7: the disk limit that keeps a place from starting
(``place_disk.start_problem``)."""
from __future__ import annotations

from pathlib import Path

import pytest

from app.services import place_disk


def test_a_start_needs_room_on_the_host_and_in_docker():
    host, docker = Path("/host/places"), Path("/docker/root")

    def plenty(path):
        return 100 * 10**9

    def host_low(path):
        return place_disk.HOST_FREE_MIN_BYTES - 1 if path == host else 100 * 10**9

    def docker_low(path):
        return place_disk.DOCKER_FREE_MIN_BYTES - 1 if path == docker else 100 * 10**9

    def at_limit(path):
        return place_disk.HOST_FREE_MIN_BYTES if path == host else place_disk.DOCKER_FREE_MIN_BYTES

    assert place_disk.start_problem(host, docker, free=plenty) is None
    assert place_disk.start_problem(host, docker, free=host_low) == place_disk.HOST_LOW
    assert place_disk.start_problem(host, docker, free=docker_low) == place_disk.DOCKER_LOW
    assert place_disk.start_problem(host, docker, free=at_limit) is None


def test_a_value_that_cannot_be_read_is_unknown():
    host, docker = Path("/host/places"), Path("/docker/root")

    def host_broken(path):
        if path == host:
            raise OSError("host disk gone")
        return 100 * 10**9

    def docker_broken(path):
        if path == docker:
            raise OSError("docker disk gone")
        return 100 * 10**9

    assert place_disk.start_problem(host, docker, free=host_broken) == place_disk.UNKNOWN
    assert place_disk.start_problem(host, docker, free=docker_broken) == place_disk.UNKNOWN


def test_the_docker_path_defaults_to_mc_containers_root():
    seen: list[Path] = []

    def free(path: Path) -> int:
        seen.append(path)
        return 100 * 10**9

    assert place_disk.start_problem(Path("/host"), free=free) is None
    assert seen == [Path("/host"), Path("/")]


def test_a_folder_that_is_not_there_yet_is_measured_where_it_will_be_made(tmp_path):
    """The first place of an installation: its folder is made by the start
    this check stands before. Unknown here would mean it never starts."""
    assert place_disk.host_free(tmp_path / "places" / "x") == pytest.approx(place_disk.host_free(tmp_path), rel=0.05)


async def test_the_very_first_place_of_an_installation_starts(tmp_path, monkeypatch):
    from tests.place_fakes import build, make_place, make_runtime

    manager, *_ = build(tmp_path, disk=place_disk.start_problem)
    monkeypatch.setattr(place_disk, "HOST_FREE_MIN_BYTES", 1)
    monkeypatch.setattr(place_disk, "DOCKER_FREE_MIN_BYTES", 1)
    assert not manager._root.exists()
    pid = await make_place(await make_runtime())
    assert (await manager.ensure_on(pid)).status == "ready"


async def test_the_disk_is_asked_off_the_event_loop_and_an_error_is_unknown(tmp_path):
    import threading

    from app.services.places import PlaceManager
    from tests.place_fakes import build

    asked: list[int] = []

    def slow(_path):
        asked.append(threading.get_ident())
        raise OSError("disk gone")

    manager, *_ = build(tmp_path, disk=slow)
    assert await PlaceManager.disk_problem(manager) == place_disk.UNKNOWN
    assert len(asked) == 1 and asked[0] != threading.get_ident()
