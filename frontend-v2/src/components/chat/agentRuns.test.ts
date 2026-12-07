import { describe, it, expect } from "vitest";
import { matchRuns, isAgentSpawn, notificationsByTool } from "./agentRuns";
import type { ChatEvent, SubagentRun, ToolEvent } from "@/lib/chatTypes";

function spawn(
  toolUseId: string,
  opts: { name?: string; agentId?: string; description?: string } = {},
): ToolEvent {
  return {
    kind: "tool",
    uuid: `u-${toolUseId}`,
    ts: "2026-08-22T10:00:00Z",
    name: "Agent",
    title: "Agent: irgendwas",
    detail: {
      ...(opts.name ? { name: opts.name } : {}),
      ...(opts.description ? { description: opts.description } : {}),
    },
    toolUseId,
    result: opts.agentId
      ? `Spawned successfully.\nagent_id: ${opts.agentId}\nname: x`
      : null,
    status: "done",
    stats: null,
    sidechain: false,
  } as ToolEvent;
}

function run(
  runId: string,
  name: string | null,
  team = "session-abc",
  description: string | null = null,
): SubagentRun {
  return {
    runId, name, teamName: team, description,
    agentType: "worker", model: null, color: null,
    startedAt: "2026-08-22T10:00:00Z",
  };
}

describe("matchRuns", () => {
  it("matches via the exact key from the result", () => {
    // The CLI writes `agent_id: <name>@<teamName>` into the result of the
    // call — both together are also in the profile. Measured over 91
    // sessions: where the line is present, it matches 97.1 % of the time.
    const ev = spawn("t1", { agentId: "pruefer@session-abc" });
    const runs = [run("a1", "pruefer")];

    expect(matchRuns([ev], runs).get("t1")).toBe(runs[0]);
  });

  it("falls back to the name from the call when the result yields nothing", () => {
    // In just under half of the spawns the agent_id line is missing.
    const ev = spawn("t1", { name: "pruefer" });
    const runs = [run("a1", "pruefer")];

    expect(matchRuns([ev], runs).get("t1")).toBe(runs[0]);
  });

  it("does NOT assign when the fallback would be ambiguous", () => {
    // Two runs with the same name, one call without an exact key: any choice
    // would be a guess. A card with someone else's profile is worse than one
    // without.
    const ev = spawn("t1", { name: "pruefer" });
    const runs = [run("a1", "pruefer"), run("a2", "pruefer")];

    expect(matchRuns([ev], runs).has("t1")).toBe(false);
  });

  it("resolves the same ambiguity as soon as the exact key is present", () => {
    // Control for the test above: with agent_id it is clear which run is meant
    // even with the same name — the crew tells them apart.
    const ev = spawn("t1", { agentId: "pruefer@session-zwei", name: "pruefer" });
    const runs = [run("a1", "pruefer", "session-eins"), run("a2", "pruefer", "session-zwei")];

    expect(matchRuns([ev], runs).get("t1")?.runId).toBe("a2");
  });

  it("assigns a run at most once", () => {
    // Two calls, both without an exact key, a single run: the
    // first gets it, the second stays empty — instead of both cards
    // showing the same history.
    const evs = [spawn("t1", { name: "pruefer" }), spawn("t2", { name: "pruefer" })];
    const runs = [run("a1", "pruefer")];

    const m = matchRuns(evs, runs);
    expect(m.get("t1")).toBe(runs[0]);
    expect(m.has("t2")).toBe(false);
  });

  it("the exact key takes precedence over the fallback", () => {
    // Otherwise the fallback of the first call would snatch away the run that the
    // second demonstrably owns.
    const evs = [spawn("t1", { name: "pruefer" }), spawn("t2", { agentId: "pruefer@session-abc" })];
    const runs = [run("a1", "pruefer")];

    const m = matchRuns(evs, runs);
    expect(m.get("t2")).toBe(runs[0]);
    expect(m.has("t1")).toBe(false);
  });

  it("more runs than calls is the normal case, not an error", () => {
    // The folder also contains the runs of subagents that themselves started some
    // (spawnDepth >= 1 in 359 of 754 profiles).
    const ev = spawn("t1", { agentId: "pruefer@session-abc" });
    const runs = [run("a1", "pruefer"), run("a2", "enkel"), run("a3", "urenkel")];

    const m = matchRuns([ev], runs);
    expect(m.size).toBe(1);
    expect(m.get("t1")?.runId).toBe("a1");
  });


  it("matches via the task text when name and agent_id are missing", () => {
    // The practically most important fallback: container agents partly still run
    // CLI 2.1.207, where the agent_id line AND the name in the profile are missing.
    // Observed live on 2026-08-22 on a real run of a tester — the
    // task text was the only common field. Measured over 602 spawns,
    // this key raises coverage from 50.2 % to 95.5 %.
    const ev = spawn("t1", { description: "pruef-demo OS check" });
    const runs = [run("a1", null, "session-abc", "pruef-demo OS check")];

    expect(matchRuns([ev], runs).get("t1")).toBe(runs[0]);
  });

  it("does NOT assign when the same task text occurs several times", () => {
    // 16 of the 602 measured spawns are exactly this case.
    const ev = spawn("t1", { description: "gleicher Auftrag" });
    const runs = [
      run("a1", null, "session-abc", "gleicher Auftrag"),
      run("a2", null, "session-abc", "gleicher Auftrag"),
    ];

    expect(matchRuns([ev], runs).has("t1")).toBe(false);
  });

  it("the task text takes precedence over the name", () => {
    // Both fallbacks are possible; the text is more specific.
    const ev = spawn("t1", { name: "pruefer", description: "der genaue Auftrag" });
    const runs = [
      run("a1", "pruefer", "session-abc", "ein anderer Auftrag"),
      run("a2", null, "session-abc", "der genaue Auftrag"),
    ];

    expect(matchRuns([ev], runs).get("t1")?.runId).toBe("a2");
  });

  it("nothing happens with no runs and no calls", () => {
    expect(matchRuns([spawn("t1", { name: "x" })], []).size).toBe(0);
    expect(matchRuns([], [run("a1", "x")]).size).toBe(0);
  });

  it("recognises Agent and Task as a spawn, nothing else", () => {
    // Today's CLI calls it 612x "Agent" and 0x "Task" — "Task" stays
    // in anyway, it is the older name of the same tool.
    expect(isAgentSpawn(spawn("t1"))).toBe(true);
    expect(isAgentSpawn({ ...spawn("t1"), name: "Task" } as ToolEvent)).toBe(true);
    expect(isAgentSpawn({ ...spawn("t1"), name: "Bash" } as ToolEvent)).toBe(false);
  });
});

describe("notificationsByTool", () => {
  function notice(toolUseId: string | null, status: string, uuid = "n1") {
    return {
      kind: "notification", uuid, ts: "2026-08-22T10:00:00Z",
      taskId: "t", toolUseId, status, summary: `etwas ${status}`,
    } as ChatEvent;
  }

  it("ordnet eine Meldung ihrem Werkzeugaufruf zu", () => {
    const m = notificationsByTool([notice("t1", "completed")]);
    expect(m.get("t1")?.status).toBe("completed");
  });

  it("leaves out a report without a tool call", () => {
    // 11 of 77 measured reports have no tool-use id. They then
    // belong to no call and stay a line of their own.
    expect(notificationsByTool([notice(null, "completed")]).size).toBe(0);
  });

  it("takes the later one when there are several reports", () => {
    // The CLI says in its own report that the same operation can report
    // several times. The later state is the true one.
    const m = notificationsByTool([
      notice("t1", "completed", "n1"),
      notice("t1", "failed", "n2"),
    ]);
    expect(m.get("t1")?.status).toBe("failed");
  });

  it("ignores everything that is not a report", () => {
    expect(notificationsByTool([spawn("t1", { name: "x" })]).size).toBe(0);
  });
});
