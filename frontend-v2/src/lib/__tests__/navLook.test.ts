/** The template's small facts (24.12.2026): sheet top, page titles, the
 *  wordmark, "2 running", the jobs block. */
import { describe, expect, it } from "vitest";
import { Bot } from "lucide-react";
import type { NavPageEntry } from "@/extensionPoints/navPages";
import { pageTitleFor, sheetSplit } from "@/lib/navSheet";
import { brandName } from "@/lib/brand";
import { runningModels } from "@/lib/runningModels";
import { jobRows } from "@/lib/navJobs";

const p = (id: string, extra: Partial<NavPageEntry> = {}): NavPageEntry => ({
  id, href: `/${id}`, label: { key: `nav.${id}`, fallback: id }, icon: Bot, order: 0, defaultPlacement: "more", buildingBlock: "core", ...extra,
});

describe("sheet top and More", () => {
  it("shows the ranked pages in rank order and puts every other one behind More", () => {
    const rare = [p("bench"), p("files", { sheetRank: 4 }), p("agents", { sheetRank: 1 }), p("inbox"), p("skills", { sheetRank: 3 })];
    const { top, behindMore } = sheetSplit(rare);
    expect(top.map((e) => e.id)).toEqual(["agents", "skills", "files"]);
    expect(behindMore.map((e) => e.id)).toEqual(["bench", "inbox"]);
  });
  it("a ranked page linked on a landing still stands on top", () => {
    const skills = p("skills", { sheetRank: 3, landing: "knowledge" });
    const { top } = sheetSplit([p("bench")], [p("bench"), skills]);
    expect(top.map((e) => e.id)).toEqual(["skills"]);
  });
});

describe("page title", () => {
  const pages = [p("runtimes", { href: "/runtimes" }), p("schedule", { href: "/schedule" }), p("home", { href: "/" })];
  it("is the label of the page the path is on, the longest match", () => {
    expect(pageTitleFor("/schedule/abc", pages, (e) => e.id.toUpperCase())).toBe("SCHEDULE");
    expect(pageTitleFor("/runtimes", pages, (e) => e.id)).toBe("runtimes");
  });
  it("is null for a path no page owns", () => {
    expect(pageTitleFor("/nowhere", pages.slice(0, 2), (e) => e.id)).toBeNull();
  });
});

describe("wordmark", () => {
  it("a domain name reads as a name, with a capital", () => {
    expect(brandName("argyelan.ai")).toBe("Argyelan");
    expect(brandName("Mission.Control")).toBe("Mission.Control");
  });
});

describe("models running", () => {
  const at = new Date().toISOString();
  it("counts the different models the watcher saw served", () => {
    const live = {
      a: { reachable: true, served_model: "M1", last_probe_at: at },
      slot: { reachable: true, served_model: "M1", last_probe_at: at },
      b: { reachable: true, served_model: "M2", last_probe_at: at },
      c: { reachable: false, served_model: null, last_probe_at: at },
    };
    expect(runningModels({ live, watcher_enabled: true })).toBe(2);
  });
  it("says nothing when the watcher is off or nothing is known", () => {
    expect(runningModels({ live: {}, watcher_enabled: false })).toBeNull();
    expect(runningModels(undefined)).toBeNull();
    expect(runningModels({ live: {}, watcher_enabled: true })).toBe(0);
  });
});

describe("jobs block", () => {
  const now = new Date("2026-12-24T12:00:00Z");
  it("running heads first, then enabled jobs by their last run; none when there is nothing", () => {
    const rows = jobRows(
      [
        { id: "j1", name: "Tests on main", enabled: true, last_run_at: "2026-12-24T08:12:00Z", last_run_status: "success", next_run_at: null },
        { id: "j2", name: "Off job", enabled: false, last_run_at: "2026-12-24T09:00:00Z", last_run_status: "success", next_run_at: null },
        { id: "j3", name: "Night clean", enabled: true, last_run_at: null, last_run_status: null, next_run_at: "2026-12-24T22:00:00Z" },
      ],
      [
        { run_id: "r1", title: "Release", state: "running", created_at: "2026-12-24T11:00:00Z", exited_at: null },
        { run_id: "r2", title: "Old", state: "passed", created_at: "2026-12-20T11:00:00Z", exited_at: "2026-12-20T12:00:00Z" },
      ],
      now,
    );
    expect(rows.map((r) => [r.title, r.state])).toEqual([
      ["Release", "running"],
      ["Tests on main", "done"],
      ["Night clean", "planned"],
    ]);
    expect(jobRows([], [], now)).toEqual([]);
  });
});
