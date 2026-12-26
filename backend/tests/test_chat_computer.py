"""ADR-121, §3 D2: the Files and Computer menu of a chat's own computer.

The four routes live under ``/api/v1/chat-record/chats/{id}/computer``. A
viewer may read the Files; only an admin may turn the computer off or change
its GitHub switch. Every link, pipe and device below the files folder is
refused, and no answer holds a database connection while the disk or the
manager is asked.
"""
from __future__ import annotations

import asyncio
import os
from datetime import datetime, timezone
from pathlib import Path

import pytest

from app.models.chat_record import Chat
from app.services.places import Outcome
from app.utils import utcnow
from tests.test_chat_core_read import _user
from tests.test_chat_core_write import _db
from tests.test_chat_place_send import make_rig


@pytest.fixture
async def rig(tmp_path, monkeypatch, make_agent, client):
    return await make_rig(tmp_path, monkeypatch, make_agent, client)


def _files(rig) -> Path:
    root = rig.manager.folder(rig.place) / "files"
    root.mkdir(parents=True, exist_ok=True)
    return root


def _reason(response) -> str | None:
    try:
        return response.json().get("detail", {}).get("reason")
    except Exception:  # noqa: BLE001
        return None


# ── access and computer checks ──────────────────────────────────────────


async def test_a_viewer_may_read_files_but_may_not_switch(rig):
    root = _files(rig)
    (root / "notes.txt").write_text("hello")
    viewer, auth = await _user("viewer")
    got = await rig.client.get(f"{rig.url}/computer/files", headers=auth)
    assert got.status_code == 200, got.text
    assert [f["path"] for f in got.json()["files"]] == ["notes.txt"]
    for path, body in (("off", None), ("github", {"on": True})):
        refused = await rig.client.post(f"{rig.url}/computer/{path}", json=body, headers=auth)
        assert refused.status_code == 403, refused.text


async def test_another_persons_chat_is_gone_for_a_viewer(rig, tmp_path):
    from app.models.chat_place import ChatPlace

    owner, _ = await _user("viewer")
    async with _db() as s:
        other_place = ChatPlace()
        s.add(other_place)
        await s.flush()
        mine = Chat(title="mine", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                    place_id=other_place.id, owner_user_id=owner.id, next_seq=1, pinned=False, agent_default=False)
        s.add(mine)
        await s.commit()
        chat_id = mine.id
        place_id = other_place.id
    root = tmp_path / "places" / str(place_id) / "files"
    root.mkdir(parents=True)
    (root / "notes.txt").write_text("hello")
    viewer, auth = await _user("viewer")
    for path in ("files", "files/notes.txt"):
        got = await rig.client.get(f"/api/v1/chat-record/chats/{chat_id}/computer/{path}", headers=auth)
        assert got.status_code == 404 and _reason(got) == "chat_gone"
    refused = await rig.client.post(f"/api/v1/chat-record/chats/{chat_id}/computer/off", headers=auth)
    assert refused.status_code == 403


async def test_a_chat_without_a_computer_says_no_computer(rig):
    async with _db() as s:
        chat = Chat(title="agent chat", harness="omp", runtime_id=rig.runtime.id, legacy_agent_id=rig.agent.id,
                    next_seq=1, pinned=False, agent_default=False)
        s.add(chat)
        await s.commit()
        chat_id = chat.id
    for path in ("files", "files/x.txt"):
        got = await rig.client.get(f"/api/v1/chat-record/chats/{chat_id}/computer/{path}", headers=rig.auth)
        assert got.status_code == 409 and _reason(got) == "no_computer", got.text
    got = await rig.client.post(f"/api/v1/chat-record/chats/{chat_id}/computer/off", headers=rig.auth)
    assert got.status_code == 409 and _reason(got) == "no_computer"
    got = await rig.client.post(f"/api/v1/chat-record/chats/{chat_id}/computer/github",
                                json={"on": True}, headers=rig.auth)
    assert got.status_code == 409 and _reason(got) == "no_computer"


async def test_an_archived_chat_shows_its_files_and_takes_no_switch(rig):
    (_files(rig) / "notes.txt").write_text("hello")
    async with _db() as s:
        chat = await s.get(Chat, rig.chat.id)
        chat.archived_at = utcnow()
        s.add(chat)
        await s.commit()
    got = await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)
    assert got.status_code == 200 and [f["path"] for f in got.json()["files"]] == ["notes.txt"]
    assert (await rig.client.get(f"{rig.url}/computer/files/notes.txt", headers=rig.auth)).content == b"hello"
    for path, body in (("off", None), ("github", {"on": True})):
        got = await rig.client.post(f"{rig.url}/computer/{path}", json=body, headers=rig.auth)
        assert got.status_code == 409 and _reason(got) == "chat_archived"


# ── turn off now ────────────────────────────────────────────────────────


async def test_turn_off_now_stops_a_running_computer(rig):
    sent = await rig.send("hello")
    assert sent.status_code == 200, sent.text
    assert (await rig.manager._row(rig.place)).state == "on"
    got = await rig.client.post(f"{rig.url}/computer/off", headers=rig.auth)
    assert got.status_code == 200 and got.json() == {}
    assert (await rig.manager._row(rig.place)).state == "off"
    again = await rig.client.post(f"{rig.url}/computer/off", headers=rig.auth)
    assert again.status_code == 200 and again.json() == {}


async def test_turn_off_now_never_cuts_a_running_turn(rig):
    sent = await rig.send("hello")
    assert sent.status_code == 200, sent.text
    rig.states.states[rig.manager.name(rig.place)] = {"ok": True, "busy": True, "queue": []}
    got = await rig.client.post(f"{rig.url}/computer/off", headers=rig.auth)
    assert got.status_code == 409 and _reason(got) == "turn_running"
    assert (await rig.manager._row(rig.place)).state == "on"


@pytest.fixture(params=[
    (Outcome("refused", "busy"), 409, "turn_running"),
    (Outcome("refused", "locked"), 409, "agent_busy"),
    (Outcome("refused", "docker"), 409, "place_deferred"),
    (Outcome("refused", "installing"), 409, "install_running"),
    (Outcome("deferred"), 409, "place_deferred"),
    (Outcome("gone"), 404, "chat_gone"),
])
def off_refusal(request):
    return request.param


async def test_turn_off_answers_the_refusal_codes(rig, monkeypatch, off_refusal):
    outcome, status, reason = off_refusal
    async def said(*_a, **_k):
        return outcome

    monkeypatch.setattr(rig.manager, "turn_off", said)
    got = await rig.client.post(f"{rig.url}/computer/off", headers=rig.auth)
    assert (got.status_code, _reason(got)) == (status, reason)


async def test_turn_off_asks_under_the_lock_without_waiting(rig, monkeypatch):
    seen = {}

    async def said(place_id, **kw):
        seen.update({"place": place_id} | kw)
        return Outcome("done")

    monkeypatch.setattr(rig.manager, "turn_off", said)
    got = await rig.client.post(f"{rig.url}/computer/off", headers=rig.auth)
    assert got.status_code == 200
    assert seen == {"place": rig.place, "operator": True, "wait": False}


# ── GitHub access switch ────────────────────────────────────────────────


async def test_the_github_switch_is_answered_with_its_value(rig):
    assert (await rig.manager._row(rig.place)).github is False
    got = await rig.client.post(f"{rig.url}/computer/github", json={"on": True}, headers=rig.auth)
    assert got.status_code == 200 and got.json() == {"on": True}
    assert (await rig.manager._row(rig.place)).github is True
    # The same value again changes nothing: no renewal, no container removed.
    removals = len([c for c in rig.docker.calls if c[0] == "rm"])
    same = await rig.client.post(f"{rig.url}/computer/github", json={"on": True}, headers=rig.auth)
    assert same.status_code == 200 and same.json() == {"on": True}
    assert len([c for c in rig.docker.calls if c[0] == "rm"]) == removals
    off = await rig.client.post(f"{rig.url}/computer/github", json={"on": False}, headers=rig.auth)
    assert off.status_code == 200 and off.json() == {"on": False}
    assert (await rig.manager._row(rig.place)).github is False


async def test_a_running_computer_is_renewed_by_the_switch(rig):
    sent = await rig.send("hello")
    assert sent.status_code == 200, sent.text
    removals = len([c for c in rig.docker.calls if c[0] == "rm"])
    got = await rig.client.post(f"{rig.url}/computer/github", json={"on": True}, headers=rig.auth)
    assert got.status_code == 200 and got.json() == {"on": True}
    assert (await rig.manager._row(rig.place)).github is True
    assert len([c for c in rig.docker.calls if c[0] == "rm"]) > removals


@pytest.fixture(params=[
    (Outcome("refused", "busy"), 409, "turn_running"),
    (Outcome("refused", "locked"), 409, "agent_busy"),
    (Outcome("refused", "installing"), 409, "install_running"),
    (Outcome("refused", "host_disk_low"), 409, "place_deferred"),
    (Outcome("refused", "disk_unknown"), 409, "place_deferred"),
    (Outcome("deferred"), 409, "place_deferred"),
    (Outcome("failed", "start_failed"), 409, "place_failed"),
    (Outcome("gone"), 404, "chat_gone"),
])
def switch_refusal(request):
    return request.param


async def test_the_github_switch_answers_the_refusal_codes(rig, monkeypatch, switch_refusal):
    outcome, status, reason = switch_refusal
    async def said(*_a, **_k):
        return outcome

    monkeypatch.setattr(rig.manager, "set_github", said)
    got = await rig.client.post(f"{rig.url}/computer/github", json={"on": True}, headers=rig.auth)
    assert (got.status_code, _reason(got)) == (status, reason)


async def test_the_github_switch_asks_under_the_lock_without_waiting(rig, monkeypatch):
    seen = {}

    async def said(place_id, on, **kw):
        seen.update({"place": place_id, "on": on} | kw)
        return Outcome("done")

    monkeypatch.setattr(rig.manager, "set_github", said)
    got = await rig.client.post(f"{rig.url}/computer/github", json={"on": True}, headers=rig.auth)
    assert got.status_code == 200 and got.json() == {"on": True}
    assert seen == {"place": rig.place, "on": True, "wait": False}


async def test_the_github_switch_needs_a_boolean(rig):
    got = await rig.client.post(f"{rig.url}/computer/github", json={}, headers=rig.auth)
    assert got.status_code == 422 and _reason(got) == "bad_request"
    for body in ({"on": "yes"}, {"on": 1}, {"github": True}, {"on": True, "github": True}):
        got = await rig.client.post(f"{rig.url}/computer/github", json=body, headers=rig.auth)
        assert got.status_code == 422 and _reason(got) == "bad_request", body


# ── Files: listing ──────────────────────────────────────────────────────


async def test_a_missing_files_folder_is_an_empty_list(rig):
    got = await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)
    assert got.status_code == 200 and got.json() == {"files": [], "truncated": False}


async def test_files_are_listed_newest_first_and_links_are_not_followed(rig, tmp_path):
    root = _files(rig)
    (root / "sub").mkdir()
    old = root / "old.txt"
    old.write_text("old")
    new = root / "sub" / "new.txt"
    new.write_text("newer")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (root / "link.txt").symlink_to(outside)
    (root / "linkdir").symlink_to(tmp_path)
    (root / "namedir").mkdir()
    os.mkfifo(root / "namedir" / "pipe")
    (root / "bad\nname.txt").write_text("x")
    base = 1_700_000_000
    os.utime(old, (base, base))
    os.utime(new, (base + 10, base + 10))
    got = await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)
    assert got.status_code == 200, got.text
    said = got.json()
    assert [f["path"] for f in said["files"]] == ["sub/new.txt", "old.txt"]
    assert said["files"][0]["size"] == 5 and said["files"][1]["size"] == 3
    assert said["files"][0]["modified"] == datetime.fromtimestamp(base + 10, timezone.utc).isoformat()
    assert said["truncated"] is False


async def test_the_listing_stops_at_the_file_cap_and_says_so(rig, monkeypatch):
    root = _files(rig)
    for n in range(8):
        (root / f"f{n}.txt").write_text(str(n))
    monkeypatch.setattr("app.routers.chat_computer.MAX_FILES", 3)
    got = await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)
    assert got.status_code == 200
    said = got.json()
    assert len(said["files"]) == 3 and said["truncated"] is True


async def test_the_listing_looks_at_no_more_than_the_scan_cap(rig, monkeypatch):
    root = _files(rig)
    for n in range(8):
        (root / f"f{n}.txt").write_text(str(n))
    monkeypatch.setattr("app.routers.chat_computer.MAX_SCAN", 3)
    got = await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)
    assert got.status_code == 200
    assert got.json()["truncated"] is True


def test_a_non_utf8_name_is_not_usable():
    from app.routers.chat_computer import _usable_name

    assert _usable_name("good.txt")
    assert not _usable_name("bad\udcff.txt")


# ── Files: one file ─────────────────────────────────────────────────────


async def test_a_plain_file_is_a_download_with_safe_headers(rig):
    root = _files(rig)
    (root / "notes.txt").write_bytes(b"hello")
    got = await rig.client.get(f"{rig.url}/computer/files/notes.txt", headers=rig.auth)
    assert got.status_code == 200 and got.content == b"hello"
    assert got.headers["content-type"].startswith("application/octet-stream")
    assert got.headers["content-disposition"].startswith("attachment;")
    assert got.headers["x-content-type-options"] == "nosniff"
    assert got.headers["cache-control"] == "private, no-store"


async def test_a_picture_is_shown_inline_and_html_is_never_shown(rig):
    root = _files(rig)
    (root / "pic.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    (root / "page.html").write_text("<script>alert(1)</script>")
    (root / "shape.svg").write_text("<svg xmlns='http://www.w3.org/2000/svg'/>")
    pic = await rig.client.get(f"{rig.url}/computer/files/pic.png", headers=rig.auth)
    assert pic.status_code == 200 and pic.headers["content-type"].startswith("image/png")
    assert pic.headers["content-disposition"].startswith("inline;")
    for name in ("page.html", "shape.svg"):
        got = await rig.client.get(f"{rig.url}/computer/files/{name}", headers=rig.auth)
        assert got.status_code == 200
        assert got.headers["content-type"].startswith("application/octet-stream")
        assert got.headers["content-disposition"].startswith("attachment;")


async def test_a_quote_or_an_umlaut_in_a_name_cannot_break_the_header(rig):
    (_files(rig) / 'a"\\ü;.txt').write_text("x")
    got = await rig.client.get(f"{rig.url}/computer/files/a%22%5C%C3%BC%3B.txt", headers=rig.auth)
    assert got.status_code == 200, got.text
    assert got.headers["content-disposition"] == "attachment; filename=\"a___;.txt\"; filename*=UTF-8''a%22%5C%C3%BC%3B.txt"


async def test_a_name_with_a_control_character_is_neither_listed_nor_given(rig):
    (_files(rig) / "evil\n.txt").write_text("x")
    (_files(rig) / "bell\x07.txt").write_text("x")
    assert (await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)).json()["files"] == []
    for name in ("evil%0A.txt", "bell%07.txt"):
        assert (await rig.client.get(f"{rig.url}/computer/files/{name}", headers=rig.auth)).status_code == 404


async def test_a_files_folder_that_is_a_link_gives_nothing(rig, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "x.txt").write_text("secret")
    root = _files(rig)
    root.rmdir()
    root.symlink_to(tmp_path / "elsewhere")
    assert (await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)).json()["files"] == []
    got = await rig.client.get(f"{rig.url}/computer/files/x.txt", headers=rig.auth)
    assert got.status_code == 404 and _reason(got) == "file_unknown"


@pytest.fixture(params=[
    "%2E%2E/outside.txt", "sub/%2E%2E/%2E%2E/outside.txt", "/etc/passwd", "%2E", "sub/%2E/new.txt",
    "link.txt", "linkdir/outside.txt", "namedir", "namedir/pipe", "linkdir",
])
def bad_path(request):
    return request.param


async def test_bad_paths_links_folders_and_pipes_are_file_unknown(rig, tmp_path, bad_path):
    path = bad_path
    root = _files(rig)
    (root / "sub").mkdir()
    (root / "sub" / "new.txt").write_text("ok")
    (root / "namedir").mkdir()
    os.mkfifo(root / "namedir" / "pipe")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    (root / "link.txt").symlink_to(outside)
    (root / "linkdir").symlink_to(tmp_path)
    (root / "namedir" / "inside").symlink_to(root / "sub" / "new.txt")
    suffix = "/".join(path.split("/"))
    if path.startswith("/"):
        url = f"{rig.url}/computer/files{path}"
    else:
        url = f"{rig.url}/computer/files/{suffix}"
    got = await asyncio.wait_for(rig.client.get(url, headers=rig.auth), timeout=5)
    assert got.status_code == 404 and _reason(got) == "file_unknown", (path, got.text)


async def test_an_encoded_dot_segment_is_refused(rig):
    root = _files(rig)
    (root / "sub").mkdir()
    outside = root.parent / "outside.txt"
    outside.write_text("secret")
    got = await rig.client.get(f"{rig.url}/computer/files/sub%2F..%2F..%2Foutside.txt", headers=rig.auth)
    assert got.status_code == 404 and _reason(got) == "file_unknown", got.text


async def test_a_link_swapped_in_after_a_lookup_is_not_followed(rig, tmp_path):
    """The list saw a file; by the time it is read, a link stands in its
    place. The answer is ``file_unknown``, never the target's bytes."""
    root = _files(rig)
    target = root / "real.txt"
    target.write_text("safe")
    outside = tmp_path / "outside.txt"
    outside.write_text("secret")
    listed = await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)
    assert listed.status_code == 200 and listed.json()["files"][0]["path"] == "real.txt"
    target.unlink()
    target.symlink_to(outside)

    got = await rig.client.get(f"{rig.url}/computer/files/real.txt", headers=rig.auth)
    assert got.status_code == 404 and _reason(got) == "file_unknown"
    assert b"secret" not in got.content


async def test_a_missing_file_is_file_unknown(rig):
    _files(rig)
    got = await rig.client.get(f"{rig.url}/computer/files/nope.txt", headers=rig.auth)
    assert got.status_code == 404 and _reason(got) == "file_unknown"


async def test_the_connection_is_given_back_before_disk_or_docker_is_asked(rig, monkeypatch):
    from app.routers import chat_computer

    (_files(rig) / "notes.txt").write_text("x")
    order: list[str] = []
    real = chat_computer.release_session

    async def released(session, **kw):
        await real(session, **kw)
        order.append("released")

    def then(name, fn):
        def call(*a, **kw):
            order.append(name)
            return fn(*a, **kw)
        return call

    monkeypatch.setattr(chat_computer, "release_session", released)
    monkeypatch.setattr(chat_computer, "_walk_files", then("disk", chat_computer._walk_files))
    monkeypatch.setattr(chat_computer, "open_below", then("disk", chat_computer.open_below))
    monkeypatch.setattr(rig.manager, "turn_off", then("manager", rig.manager.turn_off))
    monkeypatch.setattr(rig.manager, "set_github", then("manager", rig.manager.set_github))
    for ask, what in ((rig.client.get(f"{rig.url}/computer/files", headers=rig.auth), "disk"),
                      (rig.client.get(f"{rig.url}/computer/files/notes.txt", headers=rig.auth), "disk"),
                      (rig.client.post(f"{rig.url}/computer/off", headers=rig.auth), "manager"),
                      (rig.client.post(f"{rig.url}/computer/github", json={"on": True}, headers=rig.auth), "manager")):
        order.clear()
        assert (await ask).status_code == 200
        assert order == ["released", what]


async def test_a_folder_with_very_many_names_is_not_read_whole(rig, monkeypatch):
    from app.routers import chat_computer

    root = _files(rig)
    for n in range(50):
        (root / f"f{n}.txt").write_text("x")
    monkeypatch.setattr(chat_computer, "MAX_SCAN", 5)
    taken: list[int] = []
    real = chat_computer.islice

    def counted(it, stop):
        names = list(real(it, stop))
        taken.append(len(names))
        return names

    monkeypatch.setattr(chat_computer, "islice", counted)
    got = (await rig.client.get(f"{rig.url}/computer/files", headers=rig.auth)).json()
    assert taken == [6] and len(got["files"]) == 5 and got["truncated"] is True
