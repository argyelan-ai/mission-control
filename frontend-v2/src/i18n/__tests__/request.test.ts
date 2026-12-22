import { describe, expect, it } from "vitest";
import { pickLocale } from "../request";

// English is the default; only the user's own choice (the cookie) changes it.
// The browser language is deliberately not asked (operator decision 2026-12-22).
describe("pickLocale", () => {
  it("uses the chosen language", () => {
    expect(pickLocale("de")).toBe("de");
    expect(pickLocale("en")).toBe("en");
  });

  it("is English on a first visit", () => {
    expect(pickLocale(undefined)).toBe("en");
    expect(pickLocale(null)).toBe("en");
  });

  it("is English when the cookie holds something unknown", () => {
    expect(pickLocale("xx")).toBe("en");
  });
});
