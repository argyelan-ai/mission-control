/** Every button that signs out must also take the unsent chat messages along
 *  (`signOut`); `clearToken` alone is for a session that ran out. */
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { expect, it } from "vitest";

it("no screen signs out with clearToken alone", () => {
  const src = join(__dirname, "../..");
  const files = ["components", "app"].flatMap((d) => (readdirSync(join(src, d), { recursive: true }) as string[]).map((f) => join(src, d, f))).filter((f) => /\.tsx?$/.test(f) && !/\.test\./.test(f));
  expect(files.length).toBeGreaterThan(300);
  expect(files.filter((f) => /\bclearToken\b/.test(readFileSync(f, "utf8")))).toEqual([]);
});
