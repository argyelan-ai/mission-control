import { describe, it, expect } from "vitest";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";
import { timelineTitle } from "../timelineTitle";
import type { TaskTimelineEntry } from "@/lib/types";

function translator(messages: Record<string, unknown>) {
  const lookup = (key: string): unknown =>
    key.split(".").reduce<unknown>((node, part) => (node as Record<string, unknown> | undefined)?.[part], messages);
  const t = (key: string) => String(lookup(key));
  return Object.assign(t, { has: (key: string) => typeof lookup(key) === "string" });
}

const tDe = translator(de.tasks as Record<string, unknown>);
const tEn = translator(en.tasks as Record<string, unknown>);

function entry(overrides: Partial<TaskTimelineEntry>): TaskTimelineEntry {
  return { ts: "2026-12-04T10:00:00Z", source: "milestone", kind: "created", title: "Task created", meta: null, ...overrides };
}

describe("timelineTitle (German UI never shows the backend's English title)", () => {
  it("milestones come from the catalog", () => {
    expect(timelineTitle(tDe, entry({ kind: "created" }))).toBe("Aufgabe erstellt");
    expect(timelineTitle(tDe, entry({ kind: "dispatched", title: "Dispatched to agent" }))).toBe("An Agent übergeben"); // lang-de-ok
    expect(timelineTitle(tEn, entry({ kind: "acked", title: "Acknowledged by agent" }))).toBe("Acknowledged by agent");
  });

  it("a status step uses the translated status labels", () => {
    const step = entry({
      source: "task_event",
      kind: "status_change",
      title: "in progress → done",
      meta: { from_status: "in_progress", to_status: "done" },
    });
    expect(timelineTitle(tDe, step)).toBe("In Arbeit → Erledigt");
  });

  it("the activity mirror of a status change reads its statuses from meta.detail", () => {
    const step = entry({
      source: "activity_event",
      kind: "status_change",
      title: "review → done",
      meta: { event_type: "task.status_changed", detail: { old_status: "review", new_status: "done" } },
    });
    expect(timelineTitle(tDe, step)).toBe("Zur Prüfung → Erledigt"); // lang-de-ok
  });

  it("an activity event with a catalog label uses it, otherwise keeps the backend title", () => {
    const known = entry({ source: "activity_event", kind: "dispatch", title: "Dispatch failed: x", meta: { event_type: "task.dispatch_failed" } });
    expect(timelineTitle(tDe, known)).toBe(de.tasks.detail.event.dispatch_failed);
    const unknown = entry({ source: "activity_event", kind: "system", title: "Something new", meta: { event_type: "task.brand_new" } });
    expect(timelineTitle(tDe, unknown)).toBe("Something new");
  });

  it("a comment type uses the catalog label", () => {
    expect(timelineTitle(tDe, entry({ source: "comment", kind: "progress", title: "Progress" }))).toBe("Fortschritt");
  });

  it("an unknown status or milestone falls back to the backend title", () => {
    expect(timelineTitle(tDe, entry({ source: "task_event", kind: "status_change", title: "x → y", meta: { from_status: "x", to_status: "y" } }))).toBe("x → y");
    expect(timelineTitle(tDe, entry({ kind: "brand_new", title: "Brand new" }))).toBe("Brand new");
  });
});
