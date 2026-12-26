import { describe, expect, it } from "vitest";
import type { ChatPlace } from "@/lib/chatCore/types";
import { placeLine, type PlaceLineResult } from "../placeState";

const place = (more: Partial<ChatPlace> = {}): ChatPlace => ({
  state: "on",
  waiting: 0,
  full: null,
  working: null,
  disk: null,
  github: false,
  renewedAt: null,
  installing: null,
  ...more,
});

describe("placeLine", () => {
  const cases: Array<[string, ChatPlace | null | undefined, PlaceLineResult | null]> = [
    ["no place", undefined, null],
    ["null place", null, null],
    ["new", place({ state: "new" }), null],
    ["on", place({ state: "on" }), null],
    ["paused", place({ state: "paused" }), null],
    ["off", place({ state: "off" }), null],
    ["disabled", place({ state: "disabled" }), { key: "disabled", tone: "warn" }],
    ["gone", place({ state: "gone" }), { key: "gone", tone: "warn" }],
    ["failed", place({ state: "failed" }), { key: "failed", tone: "warn" }],
    ["failed while a message waits", place({ state: "failed", waiting: 1 }), { key: "failedKept", tone: "warn" }],
    ["starting", place({ state: "starting" }), { key: "starting", tone: "quiet" }],
    ["installing", place({ state: "on", installing: { since: "2026-01-05T09:00:00+00:00" } }), { key: "installing", tone: "quiet" }],
    ["full true", place({ state: "new", waiting: 2, full: true, working: 3 }), { key: "full", values: { count: 3 }, tone: "quiet" }],
    ["full true while starting", place({ state: "starting", waiting: 1, full: true, working: 2 }), { key: "full", values: { count: 2 }, tone: "quiet" }],
    ["disk low wins over full", place({ state: "off", waiting: 1, full: true, working: 6, disk: "low" }), { key: "disk", tone: "warn" }],
    ["disk cannot be read", place({ state: "off", waiting: 1, full: false, working: 1, disk: "unknown" }), { key: "diskUnknown", tone: "warn" }],
    ["full false", place({ state: "new", waiting: 2, full: false, working: 3 }), null],
    ["full null", place({ state: "new", waiting: 2, full: null, working: null }), null],
    ["full true with nothing waiting", place({ state: "new", waiting: 0, full: true, working: 3 }), null],
    ["waiting, not full, starting", place({ state: "starting", waiting: 2, full: false, working: 1 }), { key: "starting", tone: "quiet" }],
    ["disabled wins over full", place({ state: "disabled", waiting: 2, full: true, working: 3 }), { key: "disabled", tone: "warn" }],
    ["gone wins over installing", place({ state: "gone", installing: { since: "2026-01-05T09:00:00+00:00" } }), { key: "gone", tone: "warn" }],
    ["starting wins over installing", place({ state: "starting", installing: { since: "2026-01-05T09:00:00+00:00" } }), { key: "starting", tone: "quiet" }],
    ["full wins over installing", place({ state: "on", waiting: 1, full: true, working: 4, installing: { since: "2026-01-05T09:00:00+00:00" } }), { key: "full", values: { count: 4 }, tone: "quiet" }],
    ["unknown state", { ...place(), state: "mystery" as ChatPlace["state"] }, null],
    ["unknown state with full", { ...place(), state: "mystery" as ChatPlace["state"], waiting: 1, full: true, working: 2 }, null],
  ];

  it.each(cases)("%s", (_, input, expected) => {
    expect(placeLine(input)).toEqual(expected);
  });
});
