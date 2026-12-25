/** The ground is the template's near-black and nothing else (24.12.2026):
 *  no veil or grain drawn over it — the old ambient layer lifted 19 to 22. */
import { existsSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { describe, expect, it } from "vitest";

const SRC = join(__dirname, "../../..");
describe("flat ground", () => {
  it.each(["components/layout/AppShell.tsx", "app/setup/page.tsx"])("%s draws no ambient layer", (f) => {
    expect(readFileSync(join(SRC, f), "utf8")).not.toMatch(/AmbientBackground/);
  });
  it("the ambient layer is gone", () => {
    expect(existsSync(join(SRC, "components/layout/AmbientBackground.tsx"))).toBe(false);
  });
});
