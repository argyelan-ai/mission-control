#!/usr/bin/env python3
"""fake_omp_memory.py never shows a half-written session file.

The end-to-end tests read the fake's store while the fake runs. It used to
write in place: the file is empty for a moment, and a test polling right then
died with `JSONDecodeError: line 1 column 1` (CI, 22.12.2026,
test_queue_handed_back_and_replayed_after_the_handoff_turn). Only the test
double did this; the chat daemon writes its own files by rename.
"""
from __future__ import annotations

import importlib
import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))


def test_a_reader_never_sees_a_half_written_store(tmp_path, monkeypatch):
    monkeypatch.setenv("FAKE_OMP_STORE", str(tmp_path))
    sys.modules.pop("fake_omp_memory", None)
    fake = importlib.import_module("fake_omp_memory")
    said = ["x" * 2000] * 20
    fake._store("s", said)
    done = threading.Event()

    def write():
        for _ in range(3000):
            fake._store("s", said)
        done.set()

    writer = threading.Thread(target=write)
    writer.start()
    torn = 0
    while not done.is_set():
        try:
            assert json.loads((tmp_path / "s.json").read_text()) == said
        except ValueError:
            torn += 1
    writer.join()
    sys.modules.pop("fake_omp_memory", None)
    assert torn == 0
