"use client";

/**
 * HeatStrip - the heat strip below the sign of life (spec §2 zone 1).
 *
 * 60 cells of 15 s = 15 min. Brightness (opacity .08-1) = tokens/s, ceiling
 * dynamic at max(50, observed maximum). Builds the cells from the
 * pulse ring (GET /hosts/{id}/pulse, §6) - 180 points in 5 s steps are
 * RIGHT-ALIGNED into 60 buckets of 3 points (3x5s=15s): the
 * last cell (index 59) is always "now", missing history stays
 * empty on the left (live finding 2026-09-06, pulse deploy - previously left-aligned, the
 * burst landed on the wrong edge).
 *
 * Without a pulse (available:false, e.g. endpoint not yet deployed) all
 * cells are empty (bg-hover) instead of an error - HONESTY RULE, no banner for
 * a missing metric.
 */

import { C } from "@/lib/colors";
import type { HostPulse } from "@/lib/types";

const CELLS = 60;
const POINTS_PER_CELL = 3; // 180 points / 60 cells
// tok/s at which a cell counts as "fully bright" - rough calibration in line with
// the mockup (mx=50 there); real recipes typically run 15-60 tok/s.
const MAX_TPS = 50;

/**
 * Right-aligned (live finding 2026-09-06, pulse deploy): the time axis runs
 * to the right - the LAST (newest) point always belongs in the last cell
 * (index 59 = "now"), older points move left, missing
 * history stays empty on the left. Previously `bucketPulse` grouped from
 * index 0 - with a freshly filled ring (not yet 180 points)
 * the only real activity thereby landed at the far LEFT instead of the right.
 *
 * Bucket value = MAX instead of the mean of the 3 points (second live finding
 * 2026-09-06, after the right-alignment fix): a short burst thus stays
 * visible instead of being diluted with zeros/calmer neighbours in its
 * 15 s window - example from the live proof (12 raw values)
 * `0,0,0,16,33,31,31,32,32,31,34,32`: a mean bucket would flatten the
 * rise, MAX shows it.
 */
export function bucketPulse(points: HostPulse["points"] | undefined): number[] {
  const pts = points ?? [];
  const buckets: number[] = new Array(CELLS).fill(0);
  const totalBuckets = Math.ceil(pts.length / POINTS_PER_CELL);
  for (let b = 0; b < Math.min(totalBuckets, CELLS); b++) {
    const end = pts.length - b * POINTS_PER_CELL;
    const start = Math.max(0, end - POINTS_PER_CELL);
    const slice = pts.slice(start, end);
    if (slice.length === 0) continue;
    const max = slice.reduce((m, p) => Math.max(m, p.tps ?? 0), 0);
    buckets[CELLS - 1 - b] = max;
  }
  return buckets;
}

/**
 * `ceiling` (live finding 2026-09-06): scales the brightness to
 * `max(50, observed maximum of the current cells)` instead of a fixed
 * 50 tok/s ceiling - a recipe that permanently runs faster than 50 tok/s
 * would otherwise get EVERY cell clamped to full brightness and lose
 * the distinction between a 60 and a 90 burst.
 *
 * Root curve instead of linear (second live finding 2026-09-06): at 32 tok/s on
 * a 50 ceiling the cell looked "medium grey, half dead" - linear
 * (0.08+0.92*v/ceiling) gives only 64 % brightness at 64 % load. `sqrt`
 * raises medium loads visibly (64 % load -> 80 % brightness), zeros
 * stay at the floor opacity .08.
 */
export function cellOpacity(tps: number, dead: boolean, ceiling: number = MAX_TPS): number {
  if (dead) return 0.35;
  return Math.min(1, 0.08 + 0.92 * Math.sqrt(Math.min(1, tps / ceiling)));
}

export function HeatStrip({
  pulse,
  dead = false,
  empty = false,
}: {
  pulse?: HostPulse;
  /** Fault: all cells red instead of the accent colour (spec §2 zone 1 "dead"). */
  dead?: boolean;
  /** Free card: 60 empty cells (bg-hover), no accent - no "pulse" without a model. */
  empty?: boolean;
}) {
  const available = pulse?.available === true;
  const buckets = empty || !available ? new Array(CELLS).fill(0) : bucketPulse(pulse?.points);
  const ceiling = empty || !available ? MAX_TPS : Math.max(MAX_TPS, ...buckets);

  return (
    <div
      className="grid gap-0.5 mt-2"
      style={{ gridTemplateColumns: `repeat(${CELLS}, 1fr)`, height: "14px" }}
      data-testid="heat-strip"
      aria-hidden="true"
    >
      {buckets.map((tps, i) => (
        <div
          key={i}
          className="rounded-[1px]"
          style={{
            background: empty || !available ? C.bgHover : dead ? C.error : C.accent,
            opacity: empty || !available ? 1 : cellOpacity(tps, dead, ceiling),
          }}
        />
      ))}
    </div>
  );
}
