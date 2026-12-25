import { describe, expect, it } from "vitest";
import { modelDisplayName } from "../modelDisplayName";

describe("modelDisplayName — only what the id proves", () => {
  it.each([
    ["claude-sonnet-5-5", "Sonnet 5.5"],
    ["claude-opus-5", "Opus 5"],
    ["claude-haiku-4-5-20251001", "Haiku 4.5 20251001"],
    ["anthropic/claude-fable-5-2", "Fable 5.2"],
    ["DeepSeek-V4.1-Flash", "DeepSeek V4.1 Flash"],
    ["org/DeepSeek-V4.1-Flash-1214", "DeepSeek V4.1 Flash 1214"],
    ["Qwen3.8-27B-NVFP4", "Qwen3.8 27B NVFP4"],
    ["GLM-5.3", "GLM 5.3"],
    ["gpt-5.5", "gpt 5.5"],
    ["custom:my_model", "my model"],
  ])("%s -> %s", (id, name) => expect(modelDisplayName(id)).toBe(name));

  it("never adds a word the id does not hold", () => {
    for (const id of ["claude-sonnet-5-5", "DeepSeek-V4.1-Flash", "Qwen3.8-27B-NVFP4"]) {
      // "5.5" stands in the id as "5-5": compare without separators.
      const bare = (t: string) => t.toLowerCase().replace(/[-_.]/g, "");
      for (const w of modelDisplayName(id)!.split(" ")) expect(bare(id)).toContain(bare(w));
    }
  });

  it("the catalogue's name wins; nothing known is null", () => {
    expect(modelDisplayName("claude-opus-5", "Claude Opus 5")).toBe("Claude Opus 5");
    expect(modelDisplayName("")).toBeNull();
    expect(modelDisplayName(null)).toBeNull();
  });
});
