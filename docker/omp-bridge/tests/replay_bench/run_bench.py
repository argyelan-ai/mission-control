#!/usr/bin/env python3
"""Run the replay bench by hand and print the report.

    cd docker/omp-bridge && python3 tests/replay_bench/run_bench.py [--seeds 20]

Today's side is compared with itself (must be 0), with the chat journal (0
unexplained) and with each deliberately wrong side (must find something).
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from replay_bench import recording, runner  # noqa: E402
from replay_bench.journal_side import JournalSide  # noqa: E402
from replay_bench.known_differences import KNOWN_DIFFERENCES  # noqa: E402
from replay_bench.sink_side import TodaySide  # noqa: E402
from replay_bench.wrong_sides import ALL_WRONG_SIDES  # noqa: E402

RPC = Path(__file__).resolve().parents[2] / "rpc"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--seeds", type=int, default=20)
    args = ap.parse_args()
    scenarios = [recording.load_recording(p) for p in recording.discover(RPC)]
    print(f"{len(scenarios)} recordings, {sum(len(s.ops) for s in scenarios)} ops")
    same = runner.bench(TodaySide, TodaySide, scenarios, [], range(args.seeds))
    print("today vs today:", same.summary())
    rep = runner.bench(TodaySide, JournalSide, scenarios, KNOWN_DIFFERENCES, range(args.seeds))
    print("today vs journal:", rep.summary())
    broken = runner.vanished(rep, KNOWN_DIFFERENCES)
    for s in scenarios:
        broken += runner.self_check(JournalSide, s, range(args.seeds))
    print("\n".join(broken) or "the journal keeps its promises")
    for wrong in ALL_WRONG_SIDES:
        rep_w = runner.bench(TodaySide, wrong, scenarios, [], range(min(args.seeds, 3)))
        print(f"today vs {wrong.flaw}: {len(rep_w.unexplained)} of {len(rep_w.cases)} cases show a difference")
    return 1 if same.unexplained or rep.unexplained or broken else 0


if __name__ == "__main__":
    sys.exit(main())
