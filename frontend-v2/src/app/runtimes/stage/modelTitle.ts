/**
 * Short-name rules for stage v2 (live visual check 2026-09-06): the full
 * `runtime.display_name` carries engine/quant/topology
 * ("Qwen3.8 Flash Next NVFP4 MTP3 — vLLM (2× Spark)") — on the card the
 * model name is enough, the rest belongs in the cockpit (PR 5). The full name remains
 * reachable as the `title` attribute, nothing is lost.
 */

// Quant-/Engine-/Topologie-Tokens, die am ENDE des Kurznamens abgeschnitten
// werden, iterativ (mehrere Tokens hintereinander, z.B. "NVFP4 MTP3").
// Reihenfolge egal — jede Runde entfernt genau ein Token vom Ende.
const TRAILING_TOKEN = /\s+(NVFP4|NVFP8|MTP\d*|EXL\d+|\d+bpw|AWQ|FP\d+|BF16|GGUF|INT\d+|Q\d+(_[A-Z0-9]+)?)$/i;

// "(2× Spark)"/"(1× Spark)"/"(Duo)" — box count belongs to the members zone,
// not in the title.
const TRAILING_PAREN = /\s*\([^()]*\)\s*$/;

/**
 * Short name for zone 1 (spec §2 sign of life). Takes everything before the first
 * dash (" — "), removes a trailing parenthetical suffix and
 * iteratively cuts known quant/engine suffixes from the end.
 */
export function shortModelTitle(fullName: string): string {
  let name = fullName.split(" — ")[0].trim();
  name = name.replace(TRAILING_PAREN, "").trim();
  // eslint-disable-next-line no-constant-condition
  while (true) {
    const next = name.replace(TRAILING_TOKEN, "").trim();
    if (next === name || next.length === 0) break;
    name = next;
  }
  return name || fullName;
}

/**
 * Short name for zone 3 "members" (live visual check 2026-09-06): the
 * backend display name may carry the technical hostname as a parenthetical suffix
 * ("GX10 (gx10-dd72)") — the card shows only the name, the rest is
 * cockpit detail (connection/recipe group, PR 5).
 */
export function shortHostName(displayName: string): string {
  const idx = displayName.indexOf(" (");
  return idx === -1 ? displayName : displayName.slice(0, idx).trim();
}
