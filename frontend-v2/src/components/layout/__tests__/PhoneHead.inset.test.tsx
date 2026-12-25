import { readFileSync, readdirSync } from "node:fs";
import { join } from "node:path";
import { render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { PhoneHead } from "../PhoneHead";

vi.mock("next/navigation", () => ({ useRouter: () => ({ back: vi.fn(), replace: vi.fn() }) }));
vi.mock("../useNavBadges", () => ({ useNavBadges: () => ({ waiting: 0, olderWaiting: 0, inbox: 0 }) }));
vi.mock("@/hooks/useNavLayout", () => ({ useNavLayout: () => ({ layout: { main: [], more: [], off: [] } }) }));

const src = join(__dirname, "../../..");
const classes = (el: Element) => el.className.split(/\s+/);

/** Seen on an iPhone 25.12.2026: inset and height on one border-box, so the
 *  59 px under the status bar ate the 52 px of the row and cut the title off. */
describe("the phone's head under the status bar", () => {
  it("keeps the inset on the header and the height on the row inside it", () => {
    render(<PhoneHead title="Chats" />);
    const head = screen.getByTestId("phone-head");
    const row = screen.getByTestId("phone-head-row");
    expect(classes(head)).toContain("pt-safe");
    expect(classes(head).filter((c) => /^(h|max-h)-/.test(c))).toEqual([]);
    expect(classes(row)).toContain("h-13");
    expect(classes(row).filter((c) => /^p[ty]-/.test(c))).toEqual([]);
    expect(row).toContainElement(screen.getByRole("heading", { name: "Chats" }));
  });

  it("carries the back arrow to the overview first, except on the overview itself", () => {
    const { unmount } = render(<PhoneHead title="Models" />);
    expect(screen.getByTestId("phone-head-row").firstElementChild).toBe(screen.getByTestId("back-to-overview"));
    unmount();
    render(<PhoneHead title="Argyelan" back={false} />);
    expect(screen.queryByTestId("back-to-overview")).toBeNull();
    expect(screen.queryByTestId("drawer-button")).toBeNull();
  });

  it("nothing leans on box-content: the unlayered `*` rule in globals.css beats it", () => {
    const files = readdirSync(src, { recursive: true, encoding: "utf8" }).filter((f) => f.endsWith(".tsx") && !f.includes("__tests__"));
    expect(files.length).toBeGreaterThan(100);
    expect(files.filter((f) => /className=[^>]*\bbox-content\b/.test(readFileSync(join(src, f), "utf8")))).toEqual([]);
  });
});
