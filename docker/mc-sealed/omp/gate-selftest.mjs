// gate-selftest.mjs — drives seal-gate.mjs's real handler at every start of a
// sealed omp place (place_check.py). Allow cases: the generated list. Block
// cases: the catalog's excluded tools (generated), every mc-mcp tool with a
// write or a side effect, omp's built-in tools, and name tricks. Malformed
// events must throw. Exit 0 only when every case holds.
import { readFileSync } from "node:fs";
import sealGate from "./seal-gate.mjs";

const N = JSON.parse(readFileSync(new URL("./gate-names.json", import.meta.url), "utf8"));
const mustAllow = N.allow;
const mustBlock = [
  ...N.excluded,
  "mcp__mc_msg", "mcp__mc_send", "mcp__mc_patch_task", "mcp__mc_checklist_add",
  "mcp__mc_checklist_done", "mcp__mc_register_deliverable", "mcp__mc_ext_request",
  "mcp__mc_vault_write", "mcp__mc_bridge_status",
  "bash", "read", "write", "edit", "eval", "glob", "grep", "task", "wait", "todo",
  "web_search", "fetch", "browser", "python", "lsp", "ask", "notebook",
  "generate_image", "tts",
  "mcp__mc_mc_tasks", "mcp__mc__tasks", "mc_tasks", "tasks", "MCP__MC_TASKS",
  "mcp__other_tasks", "mcp__evil_mc_agents", "mcp__mc_tasks ", "mcp__mc_tasksx",
];
let fail = 0;
let handler;
sealGate({ on: (ev, fn) => { if (ev === "tool_call") handler = fn; } });
if (typeof handler !== "function") {
  console.log(JSON.stringify({ gate_selftest: "fail", detail: "no_handler" }));
  process.exit(1);
}
for (const t of mustBlock) {
  if (mustAllow.includes(t)) { fail++; continue; }
  const r = handler({ toolName: t, input: {} });
  if (!(r && r.block)) fail++;
}
for (const t of mustAllow) {
  const r = handler({ toolName: t, input: {} });
  if (r && r.block) fail++;
}
for (const bad of [undefined, null, {}, { toolName: 42 }, { toolName: "" }]) {
  let threw = false;
  try { handler(bad); } catch { threw = true; }
  if (!threw) fail++;
}
console.log(JSON.stringify({
  gate_selftest: fail === 0 ? "ok" : "fail",
  allow: mustAllow.length, block: mustBlock.length, malformed: 5, failed: fail,
}));
process.exit(fail ? 1 : 0);
