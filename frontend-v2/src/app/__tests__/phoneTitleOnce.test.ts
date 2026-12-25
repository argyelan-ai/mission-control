/** On the phone a page's title stands once, in the head the shell draws
 *  (PhoneHead, template 24.12.2026) — the page's own big title is desktop only. */
import { readFileSync, readdirSync, statSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const app = join(__dirname, "..");
const pages: string[] = [];
const walk = (dir: string) => {
  for (const name of readdirSync(dir)) {
    const p = join(dir, name);
    if (name === "__tests__" || name === "node_modules") continue;
    if (statSync(p).isDirectory()) walk(p);
    else if (name === "page.tsx") pages.push(p);
  }
};
walk(app);

describe("the page title on the phone", () => {
  // The page's own title (`t("title")`) repeats the head's; an entity's name
  // (an agent, a job) or a greeting does not, and stays.
  it.each(pages.map((p) => [p.slice(app.length + 1), p]))("%s: a title that repeats the head is hidden below md", (name, file) => {
    const src = readFileSync(file, "utf8");
    for (const m of src.matchAll(/<h1\b([^>]*)>([\s\S]*?)<\/h1>/g)) {
      if (!/\{\s*tr?\("title"\)\s*\}/.test(m[2])) continue;
      expect(m[1], `${name}: <h1${m[1]}>`).toMatch(/\bhidden md:(block|flex)\b/);
    }
  });
});
