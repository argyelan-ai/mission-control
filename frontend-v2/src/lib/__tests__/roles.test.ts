import { describe, expect, it } from "vitest";
import { ROLE_LEVEL, isKnownRole, mayShowAction } from "../roles";

describe("roles", () => {
  it("mirrors the backend ROLE_HIERARCHY (viewer < operator < admin)", () => {
    expect(ROLE_LEVEL).toEqual({ viewer: 1, operator: 2, admin: 3 });
  });

  it("knows only the three backend roles", () => {
    expect(isKnownRole("operator")).toBe(true);
    expect(isKnownRole("Operator")).toBe(false);
    expect(isKnownRole(undefined)).toBe(false);
    expect(isKnownRole("owner")).toBe(false);
  });

  it("hides an action from a known role below the minimum", () => {
    expect(mayShowAction("viewer", "operator")).toBe(false);
    expect(mayShowAction("operator", "admin")).toBe(false);
  });

  it("shows an action at or above the minimum", () => {
    expect(mayShowAction("operator", "operator")).toBe(true);
    expect(mayShowAction("admin", "operator")).toBe(true);
    expect(mayShowAction("admin", "admin")).toBe(true);
  });

  it("fails open on display for an unknown or missing role (the backend stays the gate)", () => {
    expect(mayShowAction(undefined, "operator")).toBe(true);
    expect(mayShowAction(null, "admin")).toBe(true);
    expect(mayShowAction("owner", "operator")).toBe(true);
  });
});
