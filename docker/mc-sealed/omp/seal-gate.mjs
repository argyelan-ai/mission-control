// seal-gate.mjs — the tool gate of a sealed omp place (ADR-110 §1, PR 5).
//
// omp loads it as its only hook (`omp acp --hook <this file>`, see
// acp_client.default_command's sealed branch). On every tool call:
//
//   - default deny: a tool is allowed only when its exact omp name is in
//     gate-names.json's `allow` list. That list is not written by hand: it is
//     the output of app.egress_proxy.tool_catalog.sealed_tool_names() for the
//     place's profile, committed next to this file and held equal to it by
//     backend/tests/test_sealed_omp_image.py;
//   - exact match only — no prefix, no case folding, no trimming;
//   - fail closed: an unusable list throws at load (omp then refuses to
//     start the session), a malformed event throws (omp blocks the call);
//   - no kill switch: no environment variable turns it off.
//
// The place check (place_check.py) runs gate-selftest.mjs through this very
// handler at every start; a failing self-test keeps the harness from
// starting (seal check exit 17).
import { appendFileSync, readFileSync } from "node:fs";

const NAMES_FILE = new URL("./gate-names.json", import.meta.url);
const NAME_RE = /^mcp__mc_[a-z0-9_]{1,64}$/;

function loadAllow() {
  const doc = JSON.parse(readFileSync(NAMES_FILE, "utf8"));
  if (!doc || !Array.isArray(doc.allow) || doc.allow.length === 0
      || !doc.allow.every((n) => typeof n === "string" && NAME_RE.test(n))) {
    throw new Error("seal-gate: allow list unusable");
  }
  return new Set(doc.allow);
}

const ALLOW = loadAllow();
const LOG = "/tmp/seal-gate.log";

export function decide(ev) {
  if (!ev || typeof ev.toolName !== "string" || !ev.toolName) {
    throw new Error("seal-gate: event without toolName");
  }
  return { allow: ALLOW.has(ev.toolName), name: ev.toolName };
}

function log(entry) {
  try {
    appendFileSync(LOG, JSON.stringify({ ts: new Date().toISOString(), ...entry }) + "\n");
  } catch {
    // the log is evidence, not a gate: a full /tmp must not open the gate
  }
}

export default function sealGate(api) {
  api.on("tool_call", (ev) => {
    const d = decide(ev);
    log({ event: "tool_call", tool: d.name, decision: d.allow ? "allow" : "block" });
    if (d.allow) return undefined;
    return { block: true, reason: `sealed place: tool '${d.name}' is not allowed` };
  });
  log({ event: "loaded", allow: [...ALLOW].sort() });
}
