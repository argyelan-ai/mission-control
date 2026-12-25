/**
 * Width of the desktop chat column (the shell's left sidebar): limits and
 * memory. The column is resizable by its right edge; the width lives per
 * browser and must never break the shell, whatever is stored.
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import {
  SIDEBAR_DEFAULT,
  SIDEBAR_MAX,
  SIDEBAR_MIN,
  SIDEBAR_WIDTH_STORAGE_KEY,
  clampSidebarWidth,
  loadSidebarWidth,
  saveSidebarWidth,
  sidebarMaxWidth,
} from "@/lib/sidebarWidth";

const mem: Record<string, string> = {};
beforeEach(() => {
  for (const k of Object.keys(mem)) delete mem[k];
  Object.defineProperty(globalThis, "localStorage", {
    value: {
      getItem: (k: string) => mem[k] ?? null,
      setItem: (k: string, v: string) => {
        mem[k] = v;
      },
      removeItem: (k: string) => {
        delete mem[k];
      },
    },
    configurable: true,
    writable: true,
  });
});

describe("sidebar width limits", () => {
  it("starts at the template's 300 px column and allows 224–400 px", () => {
    expect(SIDEBAR_DEFAULT).toBe(300);
    expect(SIDEBAR_MIN).toBe(224);
    expect(SIDEBAR_MAX).toBe(400);
  });

  it("clamps to the limits on a wide screen", () => {
    expect(clampSidebarWidth(100, 1440)).toBe(224);
    expect(clampSidebarWidth(9999, 1440)).toBe(400);
    expect(clampSidebarWidth(300.4, 1440)).toBe(300);
  });

  it("keeps room for the page on a narrow desktop: the cap shrinks, never below the floor", () => {
    // 800 − 480 = 320
    expect(sidebarMaxWidth(800)).toBe(320);
    expect(clampSidebarWidth(400, 800)).toBe(320);
    // 768 − 480 = 288
    expect(sidebarMaxWidth(768)).toBe(288);
    // tiny viewport: the floor wins
    expect(sidebarMaxWidth(500)).toBe(224);
    // not measured yet (0): only the fixed cap applies
    expect(sidebarMaxWidth(0)).toBe(400);
  });
});

describe("sidebar width memory", () => {
  it("stores the width rounded and reads it back", () => {
    saveSidebarWidth(312.6);
    expect(mem[SIDEBAR_WIDTH_STORAGE_KEY]).toBe("313");
    expect(loadSidebarWidth()).toBe(313);
  });

  it("null forgets the width (double-click reset)", () => {
    saveSidebarWidth(320);
    saveSidebarWidth(null);
    expect(mem[SIDEBAR_WIDTH_STORAGE_KEY]).toBeUndefined();
    expect(loadSidebarWidth()).toBeNull();
  });

  it.each(["abc", "", "-5", "0", "NaN", "Infinity", "{\"w\":300}"])("ignores a corrupted value %j", (raw) => {
    mem[SIDEBAR_WIDTH_STORAGE_KEY] = raw;
    expect(loadSidebarWidth()).toBeNull();
  });

  it("survives blocked storage (private mode)", () => {
    Object.defineProperty(globalThis, "localStorage", {
      value: {
        getItem: vi.fn(() => {
          throw new Error("SecurityError");
        }),
        setItem: vi.fn(() => {
          throw new Error("QuotaExceededError");
        }),
        removeItem: vi.fn(() => {
          throw new Error("SecurityError");
        }),
      },
      configurable: true,
      writable: true,
    });
    expect(loadSidebarWidth()).toBeNull();
    expect(() => saveSidebarWidth(300)).not.toThrow();
    expect(() => saveSidebarWidth(null)).not.toThrow();
  });
});
