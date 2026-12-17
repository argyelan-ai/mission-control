/**
 * The fixed line above a run of tool/thought rows (operator decision
 * 17.12.2026): "1 failed · 3 tools · 2× thought · 9 min", never a button.
 */
import { describe, expect, it } from "vitest";
import { render, screen } from "@testing-library/react";
import en from "../../../messages/en.json";
import de from "../../../messages/de.json";
import { STATUS_TEXT, STEP_FAILED_TONE } from "@/lib/colors";
import type { ThinkingEvent, ToolEvent } from "@/lib/chatTypes";
import { ToolListSummary, runDuration, summarizeRun } from "./ToolListSummary";

const tool = (n: number, over: Partial<ToolEvent> = {}): ToolEvent => ({
  kind: "tool",
  uuid: `t${n}`,
  ts: `2026-12-17T10:0${n}:00Z`,
  name: "Bash",
  title: `$ step ${n}`,
  detail: {},
  toolUseId: `tu${n}`,
  result: "ok",
  status: "done",
  stats: null,
  sidechain: false,
  ...over,
});
const thought = (n: number): ThinkingEvent =>
  ({ kind: "thinking", uuid: `th${n}`, ts: `2026-12-17T10:0${n}:30Z`, text: "hm", sidechain: false }) as ThinkingEvent;

describe("summarizeRun", () => {
  it("counts every tool call (commands included), every thought and every failure", () => {
    expect(summarizeRun([tool(0), thought(1), tool(2, { status: "error" }), thought(3), tool(4)])).toEqual({
      tools: 3,
      thoughts: 2,
      failed: 1,
    });
  });

  it("a thought never counts as a failure, a run without errors has 0", () => {
    expect(summarizeRun([thought(0), tool(1), thought(2)]).failed).toBe(0);
  });
});

describe("runDuration", () => {
  it("from the first step to the agent's next step, from 1 min (K17)", () => {
    expect(runDuration([tool(0), tool(1)], "2026-12-17T10:09:00Z", "en")).toBe("9 min");
    expect(runDuration([tool(0), tool(1)], "2026-12-17T10:00:40Z", "en")).toBeNull();
  });
  it("an open run (no end yet) says nothing", () => {
    expect(runDuration([tool(0), tool(1)], null, "en")).toBeNull();
  });
});

describe("ToolListSummary", () => {
  it("shows counts and duration on one plain line — not a button, nothing to fold", () => {
    render(<ToolListSummary events={[tool(0), thought(1), tool(2)]} endTs="2026-12-17T10:09:00Z" />);
    const line = screen.getByTestId("tool-list-summary");
    expect(line).toHaveTextContent("2 tools · 1× thought · 9 min");
    expect(line.tagName).toBe("P");
    expect(screen.queryByRole("button")).toBeNull();
    expect(line).not.toHaveAttribute("aria-expanded");
  });

  it("names a failure first, in words, in the step-failed tone", () => {
    render(<ToolListSummary events={[tool(0), tool(1, { status: "error" })]} endTs={null} />);
    expect(screen.getByTestId("tool-list-summary")).toHaveTextContent(/^1 failed · 2 tools$/);
    const failed = screen.getByTestId("tool-list-failed");
    expect(failed.getAttribute("style")).toContain(STATUS_TEXT[STEP_FAILED_TONE]);
  });

  it("has no failure part when nothing failed", () => {
    render(<ToolListSummary events={[tool(0), tool(1)]} endTs={null} />);
    expect(screen.queryByTestId("tool-list-failed")).toBeNull();
    expect(screen.getByTestId("tool-list-summary").textContent).not.toMatch(/failed/);
  });

  it("singular tool", () => {
    render(<ToolListSummary events={[tool(0), thought(1)]} endTs={null} />);
    expect(screen.getByTestId("tool-list-summary")).toHaveTextContent("1 tool · 1× thought");
  });
});

describe("toolList strings — EN and DE, never mixed", () => {
  const enL = en.sessions.toolList;
  const deL = de.sessions.toolList;
  it("both catalogs carry the same keys", () => {
    expect(Object.keys(deL).sort()).toEqual(Object.keys(enL).sort());
  });
  it("the German line is German", () => {
    expect(deL.failed).toBe("{count} fehlgeschlagen");
    expect(deL.tools).toContain("Werkzeug");
    expect(deL.thoughts).toContain("nachgedacht");
    for (const v of Object.values(deL)) expect(v).not.toMatch(/\b(tools?|thought|failed)\b/);
  });
});
