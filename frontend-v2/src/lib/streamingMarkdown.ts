/**
 * Markdown helpers for an answer that is still being written (StreamingAnswer).
 *
 * The running answer is rendered with the same MarkdownContent as the
 * finished one, so it has to look right at every cut: an open `**` would show
 * two asterisks and then flip to bold one tick later, an open code fence would
 * turn everything after it into a paragraph. These helpers fix that for
 * RENDERING only — the text itself is never changed.
 */

const FENCE_OPEN = /^ {0,3}(`{3,}|~{3,})/;
const FENCE_CLOSE = /^ {0,3}(`{3,}|~{3,})\s*$/;
const LIST_ITEM = /^ {0,3}([-*+]|\d{1,9}[.)])(\s|$)/;
const WORD = /[\p{L}\p{N}]/u;
const SPACE = /\s/;

function isClosingFence(line: string, open: string): boolean {
  const m = FENCE_CLOSE.exec(line);
  return !!m && m[1][0] === open[0] && m[1].length >= open.length;
}

/** Closes (or drops) inline markers left open at the end of one block. */
function closeInline(block: string): string {
  const stack: { ch: string; len: number; pos: number }[] = [];
  let code: { len: number; pos: number } | null = null;
  let i = 0;
  while (i < block.length) {
    const c = block[i];
    if (c === "\\") {
      i += 2;
      continue;
    }
    let n = 1;
    while (block[i + n] === c && (c === "`" || c === "*" || c === "_" || c === "~")) n++;
    if (c === "`") {
      if (!code) code = { len: n, pos: i };
      else if (code.len === n) code = null;
      i += n;
      continue;
    }
    if (code || (c !== "*" && c !== "_" && c !== "~")) {
      i += c === "*" || c === "_" || c === "~" ? n : 1;
      continue;
    }
    const before = i > 0 ? block[i - 1] : " ";
    // The end of the text is not a space: `**` there is an opener whose
    // content has not arrived yet (dropped below).
    const after = i + n < block.length ? block[i + n] : "";
    const lineStart = block.lastIndexOf("\n", i - 1) + 1;
    const atLineStart = block.slice(lineStart, i).trim() === "";
    const skip =
      (c === "~" && n !== 2) ||
      // A bullet (`* item`) or a rule (`***`) is not emphasis.
      (c === "*" && atLineStart && SPACE.test(after)) ||
      // snake_case: intraword underscores never open emphasis.
      (c === "_" && WORD.test(before) && WORD.test(after));
    if (!skip) {
      const top = stack[stack.length - 1];
      if (!SPACE.test(before) && top && top.ch === c && top.len === n) stack.pop();
      else if (after === "" || !SPACE.test(after)) stack.push({ ch: c, len: n, pos: i });
    }
    i += n;
  }

  let out = block;
  let closers = "";
  // The code span opened last of all: everything after it is code.
  const openers = [...stack.map((o) => ({ marker: o.ch.repeat(o.len), pos: o.pos })),
    ...(code ? [{ marker: "`".repeat(code.len), pos: code.pos }] : [])];
  for (let k = openers.length - 1; k >= 0; k--) {
    const o = openers[k];
    if (out.slice(o.pos + o.marker.length).trim() === "" && closers === "") {
      // Nothing written after the opener yet — show nothing rather than it.
      out = out.slice(0, o.pos);
    } else {
      closers += o.marker;
    }
  }
  if (!closers) return out;
  return out.replace(/\s+$/, "") + closers;
}

/**
 * Makes a half-written markdown text safe to render: an open code fence is
 * closed, open inline markers (`**`, `*`, `_`, `~~`, `` ` ``) in the last block
 * are closed — or dropped when nothing follows them yet.
 */
export function closeDanglingMarkdown(text: string): string {
  if (!text) return text;
  const lines = text.split("\n");
  let fence: string | null = null;
  let blockStart = 0;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (fence) {
      if (isClosingFence(line, fence)) {
        fence = null;
        blockStart = i + 1;
      }
      continue;
    }
    const m = FENCE_OPEN.exec(line);
    if (m) fence = m[1];
    else if (line.trim() === "") blockStart = i + 1;
  }
  if (fence) return `${text}${text.endsWith("\n") ? "" : "\n"}${fence[0].repeat(fence.length)}`;
  const head = lines.slice(0, blockStart).join("\n");
  const tail = lines.slice(blockStart).join("\n");
  return blockStart > 0 ? `${head}\n${closeInline(tail)}` : closeInline(tail);
}

/**
 * Splits a running answer into the finished blocks (`stable`, which no longer
 * change and need not be parsed again on every frame) and the block being
 * written (`tail`). Splits only at a blank line outside a code fence whose
 * next line starts a block of its own — never inside a list or before an
 * indented continuation, where two halves would render differently from the
 * whole. `stable + tail === text`.
 */
export function splitStableMarkdown(text: string): { stable: string; tail: string } {
  const lines = text.split("\n");
  let fence: string | null = null;
  let cut = 0; // line index where the tail starts
  let inList = false;
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    if (fence) {
      if (isClosingFence(line, fence)) fence = null;
      continue;
    }
    const item = LIST_ITEM.test(line);
    if (
      i > 0 &&
      lines[i - 1].trim() === "" &&
      line.trim() !== "" &&
      !SPACE.test(line[0]) &&
      // The first item of a list starts a block; a later one is the same list.
      !(item && inList)
    ) {
      cut = i;
    }
    if (item) inList = true;
    else if (line.trim() !== "" && !SPACE.test(line[0]) && lines[i - 1]?.trim() === "") inList = false;
    const m = FENCE_OPEN.exec(line);
    if (m) fence = m[1];
  }
  if (cut === 0) return { stable: "", tail: text };
  const stable = `${lines.slice(0, cut).join("\n")}\n`;
  return { stable, tail: text.slice(stable.length) };
}
