/**
 * Static scan of the UI catalogs and of the translation keys the code uses.
 * Shared by src/__tests__/i18nCatalog.test.ts. Plain fs + regex on purpose:
 * every translator in src is declared as `const X = useTranslations("ns")`
 * (or `getTranslations`), so a per-file scan finds the namespace of each call.
 *
 * Limits (documented, not hidden): a translator passed into a helper as a
 * parameter is not followed, and a key picked by a ternary is not resolved.
 * A template-literal key (`t(\`state.${s}\`)`) is checked by its static prefix
 * (`state` must be a group in both catalogs).
 */
import fs from "node:fs";
import path from "node:path";

export type Tree = { [k: string]: string | Tree };

export function flatten(tree: Tree, prefix = "", out: Record<string, string> = {}): Record<string, string> {
  for (const [k, v] of Object.entries(tree)) {
    const p = prefix ? `${prefix}.${k}` : k;
    if (v !== null && typeof v === "object") flatten(v, p, out);
    else out[p] = String(v);
  }
  return out;
}

export function lookup(tree: Tree, dotted: string): string | Tree | undefined {
  let cur: string | Tree | undefined = tree;
  for (const part of dotted.split(".")) {
    if (cur === undefined || typeof cur !== "object" || !(part in cur)) return undefined;
    cur = cur[part];
  }
  return cur;
}

export type KeyUse = { file: string; line: number; key: string; kind: "key" | "prefix" };

const DECL_RE =
  /(?:const|let)\s+(\w+)\s*=\s*(?:await\s+)?(?:useTranslations|getTranslations)\(\s*(?:"([^"]*)"|'([^']*)'|\{[^}]*namespace:\s*"([^"]*)"[^}]*\})?\s*\)/g;

/** Every translation key one source file uses, resolved to its full path. */
export function scanSource(src: string, file = "<src>"): KeyUse[] {
  const decls: { v: string; ns: string; pos: number }[] = [];
  let m: RegExpExecArray | null;
  DECL_RE.lastIndex = 0;
  while ((m = DECL_RE.exec(src))) decls.push({ v: m[1], ns: m[2] ?? m[3] ?? m[4] ?? "", pos: m.index });

  const uses: KeyUse[] = [];
  const lineOf = (i: number) => src.slice(0, i).split("\n").length;
  for (const d of decls) {
    // `t("key")`, `t.rich("key")`, `t.raw(...)`, `t.markup(...)` — NOT
    // `t.has(...)`: asking whether a key exists is the legal way to probe.
    const call = new RegExp(
      `(?<![\\w.])${d.v}(?:\\.rich|\\.raw|\\.markup)?\\(\\s*(?:"([^"]+)"|'([^']+)'|\`([^\`]*)\`)`,
      "g",
    );
    let c: RegExpExecArray | null;
    while ((c = call.exec(src))) {
      // The nearest declaration of the same name above the call owns it.
      const owner = decls.filter((x) => x.v === d.v && x.pos <= c!.index).pop();
      if (owner !== d) continue;
      const ns = d.ns ? `${d.ns}.` : "";
      const literal = c[1] ?? c[2];
      if (literal !== undefined) {
        uses.push({ file, line: lineOf(c.index), key: ns + literal, kind: "key" });
        continue;
      }
      const tpl = c[3] ?? "";
      if (!tpl.includes("${")) {
        uses.push({ file, line: lineOf(c.index), key: ns + tpl, kind: "key" });
        continue;
      }
      // Dynamic key: its static prefix up to the last dot must be a group.
      const head = tpl.slice(0, tpl.indexOf("${"));
      const cut = head.lastIndexOf(".");
      const prefix = cut > 0 ? head.slice(0, cut) : "";
      if (ns || prefix) {
        uses.push({
          file,
          line: lineOf(c.index),
          key: (ns + prefix).replace(/\.$/, ""),
          kind: "prefix",
        });
      }
    }
  }
  return uses;
}

export function sourceFiles(root: string): string[] {
  const out: string[] = [];
  const walk = (dir: string) => {
    for (const name of fs.readdirSync(dir)) {
      const p = path.join(dir, name);
      if (fs.statSync(p).isDirectory()) {
        if (name === "__tests__" || name === "__fixtures__" || name === "node_modules") continue;
        walk(p);
      } else if (/\.(ts|tsx)$/.test(name) && !/\.(test|spec)\.tsx?$/.test(name) && !name.endsWith(".d.ts")) {
        out.push(p);
      }
    }
  };
  walk(root);
  return out;
}

/** A key use that does not resolve in `tree` (a string for a key, a group for a prefix). */
export function unresolved(uses: KeyUse[], tree: Tree): KeyUse[] {
  return uses.filter((u) => {
    const hit = lookup(tree, u.key);
    return u.kind === "key" ? typeof hit !== "string" : hit === undefined || typeof hit !== "object";
  });
}

/** de value identical to en value, ignoring values with no word in them (pure numbers, symbols, placeholders). */
export function sameAsEnglish(en: Tree, de: Tree): string[] {
  const E = flatten(en);
  const D = flatten(de);
  return Object.keys(E).filter((k) => D[k] === E[k] && /[A-Za-z]{2}/.test(E[k].replace(/\{[^}]*\}/g, "")));
}
