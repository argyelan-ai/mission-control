import { describe, it, expect } from "vitest";
import { render, screen } from "@testing-library/react";
import { readServerI18n, useServerText } from "../serverText";
import { ApprovalCard } from "@/components/inbox/ApprovalCard";
import type { Approval } from "@/lib/types";

function Probe({ blob, fallback }: { blob: unknown; fallback: string }) {
  const st = useServerText();
  return <span data-testid="out">{st(blob, fallback)}</span>;
}

describe("server text (code + params from the backend)", () => {
  it("renders the catalog words for a known code", () => {
    render(
      <Probe
        blob={{ i18n: { code: "comms_brake", params: { a: "lead", b: "worker", n: 6 } } }}
        fallback="raw backend sentence"
      />,
    );
    expect(screen.getByTestId("out")).toHaveTextContent(
      "lead and worker exchanged 6 messages without you. Let the conversation continue?",
    );
  });

  it.each([
    ["no blob", null],
    ["no i18n", { other: 1 }],
    ["an unknown code", { i18n: { code: "no_such_code", params: {} } }],
    ["a malformed i18n", { i18n: "comms_brake" }],
  ])("falls back to the backend text for %s", (_n, blob) => {
    render(<Probe blob={blob} fallback="raw backend sentence" />);
    expect(screen.getByTestId("out")).toHaveTextContent("raw backend sentence");
  });

  it("reads params as strings or numbers", () => {
    expect(readServerI18n({ i18n: { code: "x", params: { a: 1, b: null } } })).toEqual({
      code: "x",
      params: { a: 1, b: "" },
    });
  });

  it("the approval card shows the catalog text, not the backend sentence", () => {
    const approval = {
      id: "ap-1",
      board_id: null,
      task_id: null,
      agent_id: null,
      action_type: "comms_continue",
      description: "BACKEND SENTENCE",
      payload: {
        thread_id: "th-4",
        between: ["lead", "worker"],
        i18n: { code: "comms_brake", params: { a: "lead", b: "worker", n: 6 } },
      },
      confidence: null,
      status: "pending",
      resolved_at: null,
      resolver_note: null,
      expires_at: null,
      autonomy_level: null,
      created_at: new Date().toISOString(),
    } as unknown as Approval;
    render(<ApprovalCard approval={approval} onResolve={() => {}} />);
    expect(screen.getByText(/lead and worker exchanged 6 messages without you/)).toBeInTheDocument();
    expect(screen.queryByText("BACKEND SENTENCE")).toBeNull();
  });
});

describe("activity lists render server text", () => {
  it("the home events list shows the catalog words for a coded event", async () => {
    const { ActivityFeed } = await import("@/components/shared/ActivityFeed");
    render(
      <ActivityFeed
        events={[
          {
            id: "e1",
            title: "Boss config synced to claude-config (host)",
            event_type: "agent.config_synced",
            created_at: new Date().toISOString(),
            detail: { i18n: { code: "agent_config_synced", params: { agent: "Boss", target: "host" } } },
          },
        ]}
      />,
    );
    expect(screen.getByText("Boss: configuration synced (host)")).toBeInTheDocument();
  });
});
