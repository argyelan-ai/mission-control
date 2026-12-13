import { describe, it, expect } from "vitest";
import { isForbiddenError, wordApiError } from "../apiErrorText";

const RAW = 'API 403: {"detail":"Requires admin role or higher"}';

describe("wordApiError", () => {
  it("replaces a raw 403 line with the sentence", () => {
    expect(wordApiError(RAW, "No rights.")).toBe("No rights.");
  });
  it("keeps a prefix in front of the raw 403 part", () => {
    expect(wordApiError(`Update failed: ${RAW}`, "No rights.")).toBe("Update failed: No rights.");
  });
  it("leaves other statuses and plain text alone", () => {
    expect(wordApiError('API 404: {"detail":"x"}', "No rights.")).toBe('API 404: {"detail":"x"}');
    expect(wordApiError("Saved key missing", "No rights.")).toBe("Saved key missing");
  });
});

describe("isForbiddenError", () => {
  it("is true only for a 403", () => {
    expect(isForbiddenError(new Error(RAW))).toBe(true);
    expect(isForbiddenError(new Error("API 500: boom"))).toBe(false);
    expect(isForbiddenError(null)).toBe(false);
  });
});
