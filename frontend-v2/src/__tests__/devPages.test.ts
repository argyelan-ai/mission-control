import { afterEach, describe, expect, it, vi } from "vitest";

/** `page.dev.tsx` (the component page /ui-kit) exists while developing only. */
describe("development-only pages", () => {
  afterEach(() => vi.unstubAllEnvs());

  it.each([["development", true], ["production", false]] as const)("%s: .dev.tsx is a page → %s", async (env, isPage) => {
    vi.stubEnv("NODE_ENV", env);
    vi.resetModules();
    const { default: config } = await import("../../next.config");
    expect(config.pageExtensions?.includes("dev.tsx")).toBe(isPage);
    expect(config.pageExtensions).toEqual(expect.arrayContaining(["tsx", "ts"]));
  });
});
