/**
 * SlideOverPanel — body scroll lock (review #440 finding 4, 06.09.2026): none
 * of the five users (BoxCockpit, RuntimeDetailPanel, LoopDetailPanel,
 * RepoDetailPanel, FilePreviewPanel) called the existing hook
 * `useBodyScrollLock` — the background could keep scrolling on iOS under an
 * open bottom sheet. The hook now sits centrally in
 * `SlideOverPanel` itself and fixes it for all five in one go.
 */
import { describe, it, expect, afterEach } from "vitest";
import { render, cleanup } from "@testing-library/react";
import { SlideOverPanel } from "../SlideOverPanel";

afterEach(() => {
  cleanup();
  // If a test fails before unlock() ran — do not let it leak into the next
  // test.
  document.body.style.position = "";
  document.body.style.overflow = "";
});

describe("SlideOverPanel — body scroll lock", () => {
  it("locks the body (position: fixed) while open", () => {
    render(
      <SlideOverPanel open onClose={() => {}} title="Panel">
        <div>content</div>
      </SlideOverPanel>
    );
    expect(document.body.style.position).toBe("fixed");
    expect(document.body.style.overflow).toBe("hidden");
  });

  it("unlocks the body when closed", () => {
    const { rerender } = render(
      <SlideOverPanel open onClose={() => {}} title="Panel">
        <div>content</div>
      </SlideOverPanel>
    );
    expect(document.body.style.position).toBe("fixed");

    rerender(
      <SlideOverPanel open={false} onClose={() => {}} title="Panel">
        <div>content</div>
      </SlideOverPanel>
    );
    expect(document.body.style.position).toBe("");
    expect(document.body.style.overflow).toBe("");
  });

  it("does not lock the body when never opened", () => {
    render(
      <SlideOverPanel open={false} onClose={() => {}} title="Panel">
        <div>content</div>
      </SlideOverPanel>
    );
    expect(document.body.style.position).toBe("");
  });
});
