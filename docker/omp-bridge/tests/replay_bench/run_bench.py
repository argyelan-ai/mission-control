#!/usr/bin/env python3
"""Run the replay bench by hand and print the report.

    cd docker/omp-bridge && python3 tests/replay_bench/run_bench.py [--seeds 20]

Today the only real side is today's; it is compared with itself (must be 0)
and with each deliberately wrong side (must find something). When the new
journal side exists, pass it as side B in `bench(...)`.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from replay_bench import recording, runner  # noqa: E402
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
    rep = runner.bench(TodaySide, TodaySide, scenarios, KNOWN_DIFFERENCES, range(args.seeds))
    print("today vs today:", rep.summary())
    for wrong in ALL_WRONG_SIDES:
        rep_w = runner.bench(TodaySide, wrong, scenarios, KNOWN_DIFFERENCES, range(min(args.seeds, 3)))
        print(f"today vs {wrong.flaw}: {len(rep_w.unexplained)} of {len(rep_w.cases)} cases show a difference")
    return 1 if rep.unexplained else 0


if __name__ == "__main__":
    sys.exit(main())
