import { describe, it, expect } from "vitest";
import {
  groupRuntimesByProvider,
  isRuntimeBlockedByLocality,
  splitSlotRuntimes,
  allowsRuntimeFallback,
} from "@/lib/groupRuntimes";
import type { Runtime } from "@/lib/types";

const rt = (
  slug: string,
  provider_label: string | null,
  extra: Partial<Runtime> = {},
): Runtime => ({ id: slug, slug, display_name: slug, provider_label, ...extra } as unknown as Runtime);

describe("groupRuntimesByProvider", () => {
  it("bundles consecutive rows of the same vendor", () => {
    const groups = groupRuntimesByProvider([
      rt("opus", "Anthropic Pro/Max"),
      rt("opus-5", "Anthropic Pro/Max"),
      rt("glm-51", "Ollama Cloud"),
      rt("glm-52", "Ollama Cloud"),
    ]);
    expect(groups.map((g) => g.label)).toEqual(["Anthropic Pro/Max", "Ollama Cloud"]);
    expect(groups[0].runtimes.map((r) => r.slug)).toEqual(["opus", "opus-5"]);
  });

  it("keeps unlabelled rows in their own trailing group", () => {
    const groups = groupRuntimesByProvider([
      rt("opus", "Anthropic Pro/Max"),
      rt("qwen-general", null),
      rt("lmstudio", null),
    ]);
    expect(groups.map((g) => g.label)).toEqual(["Anthropic Pro/Max", null]);
    expect(groups[1].runtimes).toHaveLength(2);
  });

  it("does not reorder — the server decides the order", () => {
    // Same vendor split by another one: the split is preserved rather than
    // silently merged, so the server stays the single source of ordering.
    const groups = groupRuntimesByProvider([
      rt("opus", "Anthropic Pro/Max"),
      rt("glm", "Ollama Cloud"),
      rt("sonnet", "Anthropic Pro/Max"),
    ]);
    expect(groups.map((g) => g.label)).toEqual([
      "Anthropic Pro/Max",
      "Ollama Cloud",
      "Anthropic Pro/Max",
    ]);
  });

  it("returns nothing for an empty list", () => {
    expect(groupRuntimesByProvider([])).toEqual([]);
  });
});

describe("isRuntimeBlockedByLocality", () => {
  it("NEVER blocks a cloud runtime for host-inplace agents (boss/grok/kimi run cloud in production)", () => {
    // Regression guard: a locality filter here would block the running operation
    // (the boss could no longer be switched from Opus to Sonnet).
    const cloudRt = rt("opus", "Anthropic Pro/Max", { locality: "cloud" });
    expect(isRuntimeBlockedByLocality(cloudRt, true)).toBe(false);
  });

  it("never blocks a local runtime, host-inplace or not", () => {
    const localRt = rt("vllm-box", null, { locality: "local" });
    expect(isRuntimeBlockedByLocality(localRt, true)).toBe(false);
    expect(isRuntimeBlockedByLocality(localRt, false)).toBe(false);
  });

  it("never blocks a cloud runtime for a NON-host-inplace agent (cli-bridge reaches the network fine)", () => {
    const cloudRt = rt("opus", "Anthropic Pro/Max", { locality: "cloud" });
    expect(isRuntimeBlockedByLocality(cloudRt, false)).toBe(false);
  });

  it("treats a missing locality field as local (older cached response must not grey out everything)", () => {
    const noLocalityRt = rt("legacy-row", null, { locality: undefined });
    expect(isRuntimeBlockedByLocality(noLocalityRt, true)).toBe(false);
  });
});

// ── Slot-Runtime im Runtime-Picker (ADR-078) ────────────────────────────────
describe("splitSlotRuntimes", () => {
  it("moves the slot rows up and leaves the rest in server order", () => {
    const list = [
      rt("opus", "Anthropic Pro/Max"),
      rt("box-a-slot", null, { is_slot: true }),
      rt("recipe-x", null),
      rt("box-b-slot", null, { is_slot: true }),
    ];
    const { slots, rest } = splitSlotRuntimes(list);
    expect(slots.map((r) => r.slug)).toEqual(["box-a-slot", "box-b-slot"]);
    expect(rest.map((r) => r.slug)).toEqual(["opus", "recipe-x"]);
  });

  it("stays unchanged for lists without a slot row", () => {
    const list = [rt("opus", "Anthropic Pro/Max"), rt("recipe-x", null)];
    const { slots, rest } = splitSlotRuntimes(list);
    expect(slots).toEqual([]);
    expect(rest.map((r) => r.slug)).toEqual(["opus", "recipe-x"]);
  });
});

describe("allowsRuntimeFallback", () => {
  it("hides the fallback for omp — there the binding is mandatory (the backend otherwise answers 422)", () => {
    expect(allowsRuntimeFallback("omp")).toBe(false);
  });

  it("keeps the fallback for claude and the other harnesses", () => {
    expect(allowsRuntimeFallback("claude")).toBe(true);
    expect(allowsRuntimeFallback("openclaude")).toBe(true);
    expect(allowsRuntimeFallback("kimi")).toBe(true);
    expect(allowsRuntimeFallback(null)).toBe(true);
    expect(allowsRuntimeFallback(undefined)).toBe(true);
  });
});
