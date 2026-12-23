import { describe, expect, it } from "vitest";
import { splitToolTitle } from "@/lib/toolTitle";

describe("splitToolTitle", () => {
  it("splits the backend's titles into verb and object", () => {
    expect(splitToolTitle("Read", "Read foo.py")).toEqual({ verb: "read", lead: "", object: "foo.py" });
    expect(splitToolTitle("Bash", "$ npm run test")).toEqual({ verb: "command", lead: "", object: "npm run test" });
    expect(splitToolTitle("Grep", 'Search "chat_mode"')).toEqual({ verb: "search", lead: "", object: '"chat_mode"' });
    expect(splitToolTitle("WebSearch", 'Web "RFC 9110"')).toEqual({ verb: "web", lead: "", object: '"RFC 9110"' });
    expect(splitToolTitle("WebFetch", "Fetch example.org")).toEqual({ verb: "fetch", lead: "", object: "example.org" });
    expect(splitToolTitle("Task", "Agent: explore the repo")).toEqual({ verb: "agent", lead: "", object: "explore the repo" });
    expect(splitToolTitle("read", "read: look at config")).toEqual({ verb: "read", lead: "", object: "look at config" });
  });

  it("keeps an unknown tool's own name as the lead word — nothing is swallowed", () => {
    expect(splitToolTitle("mcp__web__search", "mcp__web__search")).toEqual({ verb: null, lead: "mcp__web__search", object: "" });
    expect(splitToolTitle("browser", "Browser open x.org")).toEqual({ verb: null, lead: "Browser open x.org", object: "" });
    expect(splitToolTitle("todo", "todo: plan")).toEqual({ verb: null, lead: "todo", object: "plan" });
    expect(splitToolTitle("Bash", "npm test")).toEqual({ verb: null, lead: "npm test", object: "" });
  });
});
