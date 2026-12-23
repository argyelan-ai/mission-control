#!/usr/bin/env node
/**
 * Two records of `tap.mjs` (development server, real stand) -> what differs.
 *
 *   node scripts/chat-stand/diff.mjs dev.json real.json > differences.md
 *
 * Sorted by what it can do to the view: something the development server says and
 * the real one never does is the worst, the view was built on it.
 */
import { readFileSync } from "node:fs";

const [dev, real] = process.argv.slice(2, 4).map((f) => JSON.parse(readFileSync(f, "utf8")));
const rows = { "Only the development server says it": [], "Only the real server says it": [], "Another type": [], "Other words": [] };
const parent = (p) => p.replace(/(\.[^.[<]+|\[\])$/, "");
const types = (r, p) => Object.keys(r[p]?.types ?? {});
const about = (r, p) => `${types(r, p).join(" or ")}${Object.keys(r[p].words).length ? `: ${Object.keys(r[p].words).slice(0, 8).join(", ")}` : ""}`;

for (const p of [...new Set([...Object.keys(dev), ...Object.keys(real)])].sort()) {
  // Below something that is missing as a whole nothing needs to be said again.
  const up = parent(p);
  if (up !== p && !!dev[up] !== !!real[up]) continue;
  if (!real[p]) rows["Only the development server says it"].push([p, about(dev, p)]);
  else if (!dev[p]) rows["Only the real server says it"].push([p, about(real, p)]);
  else {
    const [a, b] = [types(dev, p), types(real, p)];
    // A list or a text that is sometimes null is the same as one that never was here.
    const odd = [...a.filter((t) => !b.includes(t)).map((t) => `${t} only in development`), ...b.filter((t) => !a.includes(t)).map((t) => `${t} only real`)];
    if (odd.length) rows["Another type"].push([p, odd.join(", ")]);
    const [x, y] = [Object.keys(dev[p].words), Object.keys(real[p].words)];
    const [only, new_] = [x.filter((w) => !y.includes(w)), y.filter((w) => !x.includes(w))];
    if (only.length || new_.length) rows["Other words"].push([p, `development only: ${only.join(", ") || "–"} · real only: ${new_.join(", ") || "–"}`]);
  }
}
for (const [title, list] of Object.entries(rows)) {
  console.log(`## ${title} (${list.length})\n`);
  if (list.length) console.log(`| Where | What |\n|---|---|\n${list.map(([p, w]) => `| \`${p.replaceAll("|", "\\|")}\` | ${w.replaceAll("|", "\\|")} |`).join("\n")}\n`);
}
process.exitCode = Object.values(rows).some((l) => l.length) ? 1 : 0;
