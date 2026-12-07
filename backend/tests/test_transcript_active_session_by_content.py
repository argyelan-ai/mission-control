"""The active session is recognised by CONTENT, not by file mtime.

Background (operator finding 31.08.2026): MC showed an 11-day-old
chat. Cause: an old session file had been touched (fresh mtime) without a
new conversation entry and thereby hid the session that was actually running.
The mtime is unsuitable as an activity signal — the timestamp of the last
entry is the only source that says when someone last spoke.

Fixtures are trimmed, neutralised copies of the Claude Code schema.
"""
from __future__ import annotations

import json
import os
import time

from app.services import transcript_chat as tc


def _write_session(tdir, name: str, last_iso: str, *, mtime: float | None = None):
    """Writes a session file with a defined last entry + optional mtime."""
    path = tdir / f"{name}.jsonl"
    lines = [
        {"type": "user", "uuid": f"{name}-1", "timestamp": last_iso,
         "message": {"role": "user", "content": "hallo"}},
        {"type": "assistant", "uuid": f"{name}-2", "timestamp": last_iso,
         "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
    if mtime is not None:
        os.utime(path, (mtime, mtime))
    return path


def test_beruehrte_alte_datei_verdeckt_die_laufende_sitzung_nicht(tmp_path):
    """Core of the bug: the old file has the FRESHER mtime, but old content."""
    jetzt = time.time()
    alt = _write_session(tmp_path, "alt", "2026-08-20T20:43:59.000Z", mtime=jetzt)      # touched!
    aktuell = _write_session(tmp_path, "aktuell", "2026-08-31T08:51:00.000Z", mtime=jetzt - 600)

    result = tc.find_active_session(tmp_path)

    assert result is not None
    path, meta = result
    assert path == aktuell, "the session with the most recent CONTENT must win"
    assert meta["sessionId"] == "aktuell"
    assert path != alt


def test_ohne_beruehrung_gewinnt_weiterhin_die_juengste_sitzung(tmp_path):
    """Regressionsschutz: der Normalfall bleibt unveraendert."""
    jetzt = time.time()
    _write_session(tmp_path, "aelter", "2026-08-30T10:00:00.000Z", mtime=jetzt - 3600)
    neuer = _write_session(tmp_path, "neuer", "2026-08-31T10:00:00.000Z", mtime=jetzt)

    result = tc.find_active_session(tmp_path)

    assert result is not None
    assert result[0] == neuer


def test_datei_ohne_lesbaren_zeitstempel_faellt_auf_mtime_zurueck(tmp_path):
    """Foreign/broken formats must not become invisible."""
    jetzt = time.time()
    kaputt = tmp_path / "kaputt.jsonl"
    kaputt.write_text("this is not json\n{neither is this}\n", encoding="utf-8")
    os.utime(kaputt, (jetzt, jetzt))
    _write_session(tmp_path, "mit_inhalt", "2026-08-20T10:00:00.000Z", mtime=jetzt - 7200)

    result = tc.find_active_session(tmp_path)

    assert result is not None
    # kaputt has the fresher mtime and no content timestamp -> mtime counts
    assert result[0] == kaputt


def test_last_entry_timestamp_liest_nur_das_dateiende(tmp_path):
    """Large files: only the tail is read, the value is still correct."""
    path = tmp_path / "gross.jsonl"
    fuell = {"type": "system", "uuid": "x", "timestamp": "2026-01-01T00:00:00.000Z",
             "content": "x" * 500}
    letzte = {"type": "assistant", "uuid": "letzte", "timestamp": "2026-08-31T12:00:00.000Z",
              "message": {"role": "assistant", "content": [{"type": "text", "text": "ok"}]}}
    with path.open("w", encoding="utf-8") as fh:
        for _ in range(400):  # clearly larger than the tail that is read
            fh.write(json.dumps(fuell) + "\n")
        fh.write(json.dumps(letzte) + "\n")

    ts = tc.last_entry_timestamp(path)

    assert ts is not None
    assert time.strftime("%Y-%m-%d", time.gmtime(ts)) == "2026-08-31"


def test_last_entry_timestamp_ohne_zeitstempel_ist_none(tmp_path):
    leer = tmp_path / "leer.jsonl"
    leer.write_text("", encoding="utf-8")
    assert tc.last_entry_timestamp(leer) is None


def test_last_entry_timestamp_ueberspringt_eintraege_ohne_zeitstempel(tmp_path):
    """The last line may be an entry without a timestamp — then the one before counts."""
    path = tmp_path / "gemischt.jsonl"
    lines = [
        {"type": "assistant", "uuid": "a", "timestamp": "2026-08-31T09:00:00.000Z",
         "message": {"role": "assistant", "content": [{"type": "text", "text": "hi"}]}},
        {"type": "summary", "uuid": "b", "summary": "no timestamp here"},
    ]
    path.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")

    ts = tc.last_entry_timestamp(path)

    assert ts is not None
    assert time.strftime("%H", time.gmtime(ts)) == "09"


def test_sehr_grosse_zeile_am_ende_wird_trotzdem_gefunden(tmp_path):
    """Critical review finding: a single line can be ~1 MB
    (a tool_result with file content is ONE entry). A read window that is too small
    lands in the middle of it, finds nothing and silently falls back to the
    mtime — which would bring the original bug back."""
    path = tmp_path / "grosse_zeile.jsonl"
    riesig = {
        "type": "assistant", "uuid": "gross", "timestamp": "2026-08-31T12:00:00.000Z",
        "message": {"role": "assistant",
                    "content": [{"type": "text", "text": "x" * 900_000}]},
    }
    path.write_text(json.dumps(riesig) + "\n", encoding="utf-8")

    ts = tc.last_entry_timestamp(path)

    assert ts is not None, "grosse letzte Zeile darf nicht durchrutschen"
    assert time.strftime("%Y-%m-%d", time.gmtime(ts)) == "2026-08-31"


def test_grosse_datei_verdeckt_die_laufende_sitzung_nicht(tmp_path):
    """The same case in combination: an old file with a giant line + fresh
    mtime must not hide the running session."""
    jetzt = time.time()
    alt = tmp_path / "alt_gross.jsonl"
    alt.write_text(json.dumps({
        "type": "assistant", "uuid": "a", "timestamp": "2026-08-20T20:43:59.000Z",
        "message": {"role": "assistant", "content": [{"type": "text", "text": "y" * 900_000}]},
    }) + "\n", encoding="utf-8")
    os.utime(alt, (jetzt, jetzt))
    aktuell = _write_session(tmp_path, "aktuell", "2026-08-31T08:51:00.000Z", mtime=jetzt - 600)

    result = tc.find_active_session(tmp_path)

    assert result is not None
    assert result[0] == aktuell
