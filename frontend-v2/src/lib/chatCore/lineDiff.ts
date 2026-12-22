/** Two texts -> the changed lines with a little around them (Myers' greedy
 *  algorithm, the one behind `git diff`). */
import type { ToolDiffLine } from "@/lib/chatTypes";
import type { FileDiff } from "./types";

const CONTEXT = 2;
/** More changed lines than this are not compared: it would take too long. */
const MAX_EDITS = 1500;

export interface LineDiff {
  path: string | null;
  lines: ToolDiffLine[];
  additions: number;
  deletions: number;
  truncated: boolean;
}

/** Like `splitlines`: a last line break ends a line, it begins none. */
const linesOf = (text: string): string[] => {
  const lines = text.split(/\r?\n/);
  if (lines.at(-1) === "") lines.pop();
  return lines;
};

type Op = { t: "ctx" | "add" | "del"; text: string };

function compare(a: string[], b: string[]): Op[] | null {
  let head = 0;
  while (head < a.length && head < b.length && a[head] === b[head]) head++;
  let tail = 0;
  while (tail < a.length - head && tail < b.length - head && a[a.length - 1 - tail] === b[b.length - 1 - tail]) tail++;
  const x = a.slice(head, a.length - tail);
  const y = b.slice(head, b.length - tail);
  const limit = Math.min(x.length + y.length, MAX_EDITS);
  const v = new Map<number, number>([[1, 0]]);
  const trace: Map<number, number>[] = [];
  let edits = -1;
  for (let d = 0; d <= limit && edits < 0; d++) {
    trace.push(new Map(v));
    for (let k = -d; k <= d; k += 2) {
      let i = k === -d || (k !== d && v.get(k - 1)! < v.get(k + 1)!) ? v.get(k + 1)! : v.get(k - 1)! + 1;
      while (i < x.length && i - k < y.length && x[i] === y[i - k]) i++;
      v.set(k, i);
      if (i >= x.length && i - k >= y.length) {
        edits = d;
        break;
      }
    }
  }
  if (edits < 0) return null;
  const middle: Op[] = [];
  let i = x.length;
  let j = y.length;
  for (let d = edits; d > 0; d--) {
    const before = trace[d];
    const k = i - j;
    const down = k === -d || (k !== d && before.get(k - 1)! < before.get(k + 1)!);
    const fromK = down ? k + 1 : k - 1;
    const fromI = before.get(fromK)!;
    while (i > fromI + (down ? 0 : 1) && j > fromI - fromK + (down ? 1 : 0)) {
      middle.push({ t: "ctx", text: x[--i] });
      j--;
    }
    if (down) middle.push({ t: "add", text: y[--j] });
    else middle.push({ t: "del", text: x[--i] });
  }
  while (i > 0) middle.push({ t: "ctx", text: x[--i] });
  const same = (t: string): Op => ({ t: "ctx", text: t });
  return [...a.slice(0, head).map(same), ...middle.reverse(), ...a.slice(a.length - tail).map(same)];
}

/** `null`: the texts are the same, or too different to compare here. */
export function lineDiff(change: FileDiff): LineDiff | null {
  const { path } = change;
  const truncated = change.truncated === true;
  if (change.lines) return { path, lines: change.lines, additions: change.lines.filter((l) => l.t === "add").length, deletions: change.lines.filter((l) => l.t === "del").length, truncated };
  const ops = compare(linesOf(change.oldText ?? ""), linesOf(change.newText ?? ""));
  if (!ops || ops.every((o) => o.t === "ctx")) return null;
  const near = new Set<number>();
  ops.forEach((o, n) => {
    if (o.t !== "ctx") for (let k = n - CONTEXT; k <= n + CONTEXT; k++) near.add(k);
  });
  const lines: ToolDiffLine[] = [];
  let oldNo = 1;
  let newNo = 1;
  ops.forEach((o, n) => {
    if (near.has(n)) {
      if (!near.has(n - 1)) lines.push({ t: "hunk", text: `@@ -${oldNo} +${newNo} @@` });
      lines.push(o);
    }
    if (o.t !== "add") oldNo++;
    if (o.t !== "del") newNo++;
  });
  return { path, lines, additions: ops.filter((o) => o.t === "add").length, deletions: ops.filter((o) => o.t === "del").length, truncated };
}

/** Several edits of one file as one change. `null` unless each edit begins
 *  with the text the one before it left: then nobody knows the whole. */
export function joined(edits: FileDiff[]): FileDiff | null {
  if (edits.length === 1) return edits[0];
  if (edits.some((e) => e.lines || e.truncated || e.newText == null)) return null;
  for (let i = 1; i < edits.length; i++) if (edits[i].oldText !== edits[i - 1].newText) return null;
  return { path: edits[0].path, oldText: edits[0].oldText, newText: edits.at(-1)!.newText };
}
