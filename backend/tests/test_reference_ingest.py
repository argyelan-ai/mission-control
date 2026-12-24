"""Tests for the reference store (services/reference_ingest.py).

The store is ONE implementation for three paths: reference upload,
Slack file ingest and chat attachments. The two strict paths get the
defaults (MIME allowlist, 20 files per target); the chat switches off exactly
these two hurdles (operator decision 2026-08-19: "all file types, all
agents"). Everything else — traversal guard on the RAW name,
checksum prefix, realpath cross-check, size limit, atomic write —
applies to all callers equally.

The first half of the file is therefore the most important: it records that a
caller that passes NOTHING behaves exactly as before.
"""
import os
import uuid

import pytest
from sqlmodel import select

from app.models.reference_file import ReferenceFile
from app.services import reference_ingest as ri


@pytest.fixture
def refs_root(tmp_path, monkeypatch):
    """Redirect all mc_home() calls to a temp directory."""
    from app.config import settings
    monkeypatch.setattr(settings, "home_host", str(tmp_path))
    return tmp_path / ".mc" / "references"


async def _store(session, **kwargs):
    kwargs.setdefault("contents", b"inhalt")
    kwargs.setdefault("filename", "datei.png")
    kwargs.setdefault("mime", "image/png")
    return await ri.store_reference(session, **kwargs)


@pytest.fixture
async def agent_id(make_agent):
    agent = await make_agent(name="Rex", agent_runtime="cli-bridge", harness="claude")
    return agent.id


# ── Defaults: existing callers stay unchanged ────────────────────────────


async def test_default_call_keeps_the_mime_allowlist(session, refs_root, agent_id):
    """Reference upload and Slack ingest pass nothing — for them the
    allowlist must keep applying, otherwise the rework would have silently
    removed a safeguard (review finding M1: active content in the app origin)."""
    with pytest.raises(ri.ReferenceIngestError):
        await _store(session, mime="video/quicktime", filename="a.mov", agent_id=agent_id)


async def test_default_call_keeps_the_files_per_target_limit(session, refs_root, agent_id):
    for i in range(ri.MAX_FILES_PER_ENTITY):
        await _store(session, contents=f"nr-{i}".encode(), agent_id=agent_id)

    with pytest.raises(ri.ReferenceIngestError) as exc:
        await _store(session, contents=b"one-too-many", agent_id=agent_id)
    assert "20" in str(exc.value)


async def test_default_call_keeps_the_size_cap(session, refs_root, agent_id):
    with pytest.raises(ri.ReferenceIngestError) as exc:
        await _store(session, contents=b"x" * (ri.MAX_BYTES + 1), agent_id=agent_id)
    assert "25" in str(exc.value)  # die Grenze steht in der Meldung


async def test_too_large_has_its_own_class(session, refs_root, agent_id):
    """The caller separates 413 from 422 by class, not by message.
    Before, the chat router decided that via `"maximal" in str(exc)` — rewording
    the German message would have silently flipped the status."""
    with pytest.raises(ri.ReferenceTooLargeError):
        await _store(session, contents=b"x" * (ri.MAX_BYTES + 1), agent_id=agent_id)

    # And conversely: another rejection must NOT count as "too large".
    with pytest.raises(ri.ReferenceIngestError) as exc:
        await _store(session, mime="video/quicktime", agent_id=agent_id)
    assert not isinstance(exc.value, ri.ReferenceTooLargeError)


# ── Switchable for the chat ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "filename,mime",
    [("a.heic", "image/heic"), ("b.mov", "video/quicktime"),
     ("c.html", "text/html"), ("d.xyz", None), ("ohneendung", None)],
)
async def test_allowed_mimes_none_takes_every_type(
    session, refs_root, agent_id, filename, mime
):
    """`allowed_mimes=None` = no type check. Whether an agent
    understands the file is not our promise — the UI stores it and names the path.
    That is not dangerous: fs_service always delivers active content as a
    download, never inline (test_fs_service_active_content_download)."""
    ref = await _store(
        session, filename=filename, mime=mime, agent_id=agent_id, allowed_mimes=None
    )
    assert os.path.isfile(os.path.join(ri.references_root(), ref.rel_path))


async def test_max_files_none_removes_the_cap(session, refs_root, agent_id):
    for i in range(ri.MAX_FILES_PER_ENTITY + 3):
        ref = await _store(session, contents=f"nr-{i}".encode(),
                           agent_id=agent_id, max_files=None)
    assert os.path.isfile(os.path.join(ri.references_root(), ref.rel_path))


async def test_max_files_can_be_set_lower(session, refs_root, agent_id):
    await _store(session, contents=b"one", agent_id=agent_id, max_files=1)
    with pytest.raises(ri.ReferenceIngestError):
        await _store(session, contents=b"zwei", agent_id=agent_id, max_files=1)


# ── Hardening: applies to all callers equally ─────────────────────────────


@pytest.mark.parametrize(
    "evil", ["../../etc/passwd", "..\\..\\win.ini", "a/b.png", "..", "/abs/pfad.png"]
)
async def test_path_traversal_is_refused_on_the_raw_name(
    session, refs_root, agent_id, evil
):
    with pytest.raises(ri.ReferenceIngestError):
        await _store(session, filename=evil, agent_id=agent_id, allowed_mimes=None)


async def test_nul_byte_in_name_does_not_reach_the_filesystem(
    session, refs_root, agent_id
):
    """A NUL byte in the name kills every open()/subprocess call with a
    ValueError — that would be a 500 instead of a message."""
    ref = await _store(session, filename="fo\x00to.png", agent_id=agent_id)
    assert "\x00" not in ref.original_name
    assert os.path.isfile(os.path.join(ri.references_root(), ref.rel_path))


@pytest.mark.parametrize("name, begins, ends", [
    ("a" * 400 + ".png", "aaa", ".png"),
    ("\u00fc" * 200 + ".tar.gz", "\u00fc\u00fc", ".gz"),
    ("\U0001f600" * 100 + ".pdf", "\U0001f600", ".pdf"),
    ("notes." + "x" * 400, "notes.x", ""),
])
async def test_a_name_no_file_system_takes_is_shortened(session, refs_root, agent_id, name, begins, ends):
    """It was a server error: "File name too long"."""
    ref = await _store(session, filename=name, agent_id=agent_id)
    assert ref.original_name.startswith(begins) and ref.original_name.endswith(ends)
    assert len(ref.original_name.encode()) <= ri.MAX_NAME_BYTES and "\ufffd" not in ref.original_name
    assert (refs_root / ref.rel_path).read_bytes() == b"inhalt"


async def test_two_long_names_that_differ_only_at_the_end_stay_two(session, refs_root, agent_id):
    one, two = [await _store(session, filename="a" * 300 + n + ".png", agent_id=agent_id) for n in "12"]
    assert one.original_name != two.original_name and one.rel_path != two.rel_path
    again = await _store(session, filename="a" * 300 + "1.png", agent_id=agent_id)
    assert again.rel_path == one.rel_path


@pytest.mark.parametrize("name", [" " * 300, " " * 300 + ".png"])
async def test_a_long_name_of_nothing_is_called_file(session, refs_root, agent_id, name):
    assert (await _store(session, filename=name, agent_id=agent_id)).original_name.startswith("file~")


async def test_a_name_that_fits_stays_as_it_is(session, refs_root, agent_id):
    name = "b" * (ri.MAX_NAME_BYTES - 4) + ".png"
    assert (await _store(session, filename=name, agent_id=agent_id)).original_name == name


async def test_same_name_different_content_does_not_overwrite(
    session, refs_root, agent_id
):
    a = await _store(session, filename="image.png", contents=b"one", agent_id=agent_id)
    b = await _store(session, filename="image.png", contents=b"zwei", agent_id=agent_id)

    root = ri.references_root()
    assert a.rel_path != b.rel_path
    assert open(os.path.join(root, a.rel_path), "rb").read() == b"one"
    assert open(os.path.join(root, b.rel_path), "rb").read() == b"zwei"


async def test_identical_upload_lands_on_the_same_path(session, refs_root, agent_id):
    """Same content + same name → the same path, no second copy on
    disk. A screenshot pasted twice by accident duplicates
    nothing (the DB keeps both rows — they cost nothing)."""
    a = await _store(session, filename="image.png", contents=b"gleich", agent_id=agent_id)
    b = await _store(session, filename="image.png", contents=b"gleich", agent_id=agent_id)
    assert a.rel_path == b.rel_path


# ── Atomic writes ────────────────────────────────────────────────────


async def test_write_is_atomic_no_half_file_on_abort(
    session, refs_root, agent_id, monkeypatch
):
    """If writing aborts midway, nothing may lie under the TARGET name
    — a half attachment that the agent then reads is worse than
    none at all. That is why first `.part`, then `os.replace`."""
    real_open = open

    class HalfWriter:
        """Writes half and dies — like a full disk."""

        def __init__(self, fh):
            self._fh = fh

        def write(self, data):
            self._fh.write(data[: len(data) // 2])
            raise OSError("Platte voll")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._fh.close()
            return False

    def half_open(path, mode="r", *args, **kwargs):
        fh = real_open(path, mode, *args, **kwargs)
        return HalfWriter(fh) if "w" in mode else fh

    # IMPORTANT: capture the path first. `monkeypatch.undo()` would also revert the
    # redirected home_host — the check would then run against the
    # real ~/.mc and always be silently green.
    kind_dir = os.path.join(ri.references_root(), "agent", str(agent_id))

    with monkeypatch.context() as m:
        m.setattr("builtins.open", half_open)
        with pytest.raises(OSError):
            await _store(session, filename="halb.png", contents=b"x" * 100,
                         agent_id=agent_id)

    leftovers = os.listdir(kind_dir) if os.path.isdir(kind_dir) else []
    # Neither a half target file nor a leftover .part fragment.
    assert leftovers == [], leftovers


async def test_no_row_without_a_file(session, refs_root, agent_id, monkeypatch):
    """If writing fails, no DB row may be created that points at a
    file that does not exist."""
    real_open = open

    def refuse(path, mode="r", *args, **kwargs):
        if "w" in mode:
            raise OSError("Platte voll")
        return real_open(path, mode, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr("builtins.open", refuse)
        with pytest.raises(OSError):
            await _store(session, filename="x.png", contents=b"x", agent_id=agent_id)

    rows = (await session.exec(
        select(ReferenceFile).where(ReferenceFile.agent_id == agent_id)
    )).all()
    assert rows == []


# ── Image detection for the UI ───────────────────────────────────────────


@pytest.mark.parametrize(
    "filename,expected",
    [("a.png", True), ("a.JPG", True), ("a.webp", True), ("a.heic", True),
     ("a.avif", True), ("a.pdf", False), ("a.txt", False), ("ohneendung", False),
     ("", False)],
)
def test_is_image_reference(filename, expected):
    assert ri.is_image_reference(filename) is expected


# ── Ownership ─────────────────────────────────────────────────────────────


async def test_agent_owned_reference_lands_under_its_agent_id(
    session, refs_root, agent_id
):
    """The owner builds the path — and an agent owner is a UUID from
    the DB, not a string selectable by the operator. So no name can
    invent a directory here any more."""
    ref = await _store(session, agent_id=agent_id, allowed_mimes=None)

    assert ref.agent_id == agent_id
    assert ref.rel_path.split(os.sep)[:2] == ["agent", str(agent_id)]


async def test_exactly_one_owner_is_required(session, refs_root, agent_id):
    with pytest.raises(ri.ReferenceIngestError):
        await _store(session)
    with pytest.raises(ri.ReferenceIngestError):
        await _store(session, agent_id=agent_id, task_id=uuid.uuid4())
