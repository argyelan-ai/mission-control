import { describe, expect, it } from "vitest";
import { newBehind } from "../format";

describe("newBehind", () => {
  const known = new Set(["c", "d"]);
  it("counts what came at the end, never what was loaded above", () => {
    expect(newBehind(["a", "b", "c", "d"], known)).toBe(0);
    expect(newBehind(["a", "b", "c", "d", "e", "f"], known)).toBe(2);
    expect(newBehind(["a"], new Set())).toBe(1);
  });
});
