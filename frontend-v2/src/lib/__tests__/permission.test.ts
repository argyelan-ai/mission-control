import { describe, expect, it } from "vitest";
import { askedFor, isWhole, needsName, offeredOf, reachOf, type PermissionChoice } from "../permission";
import { cleanEvent } from "../chatCore/clean";
import { requestStep } from "../chatCore/steps";
import type { RequestEvent } from "../chatCore/types";

const lasting = (covers: PermissionChoice["covers"]): PermissionChoice => ({ id: "a", name: "Always", kind: "allow_always", lasts: true, covers });

describe("what a permission says", () => {
  it.each([
    [{ tool: "bash", until: "session" }, "allCommands"],
    [{ tool: "Bash", until: "session" }, "allCommands"],
    [{ tool: "mcp__db__query", until: "session" }, "allUses"],
    [{ tool: "bash", until: null }, "lasts"],
    [{ tool: "bash" }, "lasts"],
    [{ tool: "bash", until: "forever" }, "lasts"],
    [{ tool: null, until: "session" }, "lasts"],
    [null, "lasts"],
  ])("how much a lasting yes covers goes by the tool, and only as far as it is known: %j", (covers, words) => {
    expect(reachOf(lasting(covers)).words).toBe(words);
    // Not known for how much: then the agent's own word stands beside it.
    expect(needsName(lasting(covers), [lasting(covers)])).toBe(words === "lasts");
  });

  it.each([
    [{ command: "ls" }, true],
    [{ cwd: "/repo", command: " " }, false],
    [{ cwd: "/repo", code: "" }, false],
    [{ path: "", more: "x" }, false],
    [{ command: null, path: "/x" }, true],
    [{ url: "https://example.com" }, true],
    [{}, false],
  ])("the part that acts has to say something: %j", (input, whole) => {
    expect(isWhole({ input })).toBe(whole);
  });

  it("an explanation beside the title is shown when it says something else", () => {
    expect(askedFor("$ ls", { command: "ls -la" }, "It also sends the list away‮")).toMatchObject({ title: null, message: "It also sends the list away⟨U+202E⟩" });
    expect(askedFor("Same", {}, " Same ").message).toBeNull();
    expect(askedFor("Lists files", { command: "ls -la" }, "$ ls").message).toBeNull();
  });

  it("a choice without a name, or of an unknown kind, is not offered", () => {
    const of = (name: string, kind: string) => ({ id: name + kind, name, kind });
    expect(offeredOf([of(" ", "allow_once"), of("Yes", "yes"), of("Yes", "allow_once"), of("No", "reject_once")], true).map((c) => c.kind)).toEqual(["allow_once", "reject_once"]);
    expect(offeredOf([of("Yes", "allow_once"), of("No", "reject_once")], false).map((c) => c.kind)).toEqual(["reject_once"]);
  });

  it("a choice that came without a name has none: its id is not one", () => {
    const e = cleanEvent({ kind: "request", type: "permission", status: "open", choices: [{ id: "a", kind: "allow_once" }] }) as RequestEvent;
    expect(offeredOf(e.choices!, true)).toEqual([]);
  });

  it("until when it counts comes through from the server", () => {
    const e = cleanEvent({ kind: "request", type: "permission", status: "open", choices: [{ id: "a", name: "A", kind: "allow_always", lasts: true, covers: { tool: "bash", until: "session" } }] }) as RequestEvent;
    expect(reachOf(e.choices![0]).words).toBe("allCommands");
  });

  it.each(["allow_everywhere", "allow_", "allow", "ALLOW_ONCE", "reject_forever", "allow_once_always"])("only the four kinds that are known are offered: %s", (kind) => {
    expect(offeredOf([{ id: "a", name: "Yes", kind }], true)).toEqual([]);
  });

  it.each(["\u200b", " \u2060\ufeff ", "\u202e"])("a name nobody can see is none: %j", (name) => {
    expect(offeredOf([{ id: "a", name, kind: "allow_once" }], true)).toEqual([]);
  });

  it("the row of a plan has its name, not all of it", () => {
    const text = (more: object) => requestStep("k", { kind: "request", type: "question", status: "answered", plan_approval: true, message: "Approve it?\n# All of it", ...more } as RequestEvent, false).text;
    expect([text({ plan_title: "Move house" }), text({})]).toEqual(["Move house", "Approve it?"]);
    expect(text({ plan_title: "Delete\u0007 all" })).toBe("Delete⟨U+0007⟩ all");
  });

  it("the row afterwards writes out what cannot be seen, as the card did", () => {
    const text = (type: string) => requestStep("k", { kind: "request", type, status: "answered", title: "ls\u001b[2K" } as RequestEvent, false).text;
    expect(text("permission")).toBe("ls⟨U+001B⟩[2K");
  });
});
