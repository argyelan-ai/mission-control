"""Replay bench: recorded ACP conversations through a chat side, then compare
what a reader would see.

A TEST TOOL — no product code. Gate (etappe 1, "when switching over is
allowed"): every recording through the old and the new side, 0 unexplained
differences; seeded interruptions on the same recordings, end picture equal.

Layout:
  model.py             the small interface both sides implement + the shared types
  recording.py         ACP recordings (two formats) -> a neutral list of ops
  chaos.py             seeded interruptions (cut + restart, repeat, late running, ...)
  compare.py           reader views -> differences -> explained / unexplained
  expected.py          the rule "the last state of a step counts", as a check
  sink_side.py         TODAY's side: ACPEventMapper + ChatEventSink + the real reader
  journal_side.py      the chat journal: JournalMapper + ChatJournal, read by the rules of
                       docs/specs/chat-journal.md
  clean_recording.py   makes a recording of the daemon fit for the repo
  wrong_sides.py       deliberately wrong sides that prove the comparison bites
  known_differences.py the list of differences that were explained (reviewed)
  runner.py            run a plan through a side; the whole bench over many cases

Run from docker/omp-bridge:  python3 -m pytest tests/test_replay_bench.py -q
Report:                      python3 tests/replay_bench/run_bench.py
"""
