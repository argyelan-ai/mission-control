/**
 * Question cards (chat package P3). The schemas are the four shapes omp
 * 18.10.1 sends over ACP `elicitation/create`, as the chat daemon passes them
 * on (docker/omp-bridge/acp_chat.clean_schema).
 */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

import { api } from "@/lib/api";
import { notify } from "@/lib/notify";
import type { ElicitationEvent, ElicitationResultEvent, ElicitationSchema } from "@/lib/chatTypes";
import { fieldsOf, summarize } from "@/lib/questionFields";
import { ElicitationCard } from "./ElicitationCard";

vi.mock("@/lib/api", () => ({
  api: { chat: { answerElicitation: vi.fn() } },
}));
vi.mock("@/lib/notify", () => ({
  notify: { error: vi.fn(), success: vi.fn(), info: vi.fn(), warning: vi.fn() },
}));

const mockAnswer = vi.mocked(api.chat.answerElicitation);

function card(schema: ElicitationSchema, message = "Which database?"): ElicitationEvent {
  return {
    kind: "elicitation",
    uuid: "acp00010",
    ts: "2026-10-13T10:00:00Z",
    elicitationId: "el-0123456789ab",
    message,
    schema,
  };
}

const SELECT: ElicitationSchema = {
  type: "object",
  properties: { value: { type: "string", enum: ["Postgres", "SQLite"] } },
  required: ["value"],
};
const CONFIRM: ElicitationSchema = {
  type: "object",
  properties: { value: { type: "boolean" } },
  required: ["value"],
};
const INPUT: ElicitationSchema = {
  type: "object",
  properties: { value: { type: "string", description: "branch name" } },
  required: ["value"],
};
const ASK: ElicitationSchema = {
  type: "object",
  properties: {
    q0: {
      type: "string", title: "Which framework?",
      oneOf: [{ const: "React", title: "React" }, { const: "Vue", title: "Vue" }],
      default: "React",
    },
    q0__other: { type: "string", title: "Other (type your own)" },
    q1: {
      type: "array", title: "Which checks?",
      items: { anyOf: [{ const: "lint", title: "lint" }, { const: "test", title: "test" }] },
    },
    q1__other: { type: "string", title: "Other (type your own)" },
  },
};

/** The ask tool's question without choices: only the free-text twin comes. */
const WORDS: ElicitationSchema = { type: "object", properties: { q0__other: { type: "string", title: "Other (type your own)" } } };

/** One tap answers, so it is shut for a second first: a tap meant for the card
 *  before it must not hit this one. */
const opened = (el: HTMLElement) => waitFor(() => expect(el).not.toHaveAttribute("aria-disabled"), { timeout: 3000 });

describe("fieldsOf", () => {
  it("a question without choices is its free-text twin; alone it needs no title", () => {
    expect(fieldsOf(card(WORDS))).toEqual([{ key: "q0__other", otherKey: null, choices: [], prop: { type: "string", title: undefined } }]);
  });

  it("beside another question it is a field of its own and keeps its title", () => {
    const { q0, q0__other } = ASK.properties;
    const fields = fieldsOf(card({ type: "object", properties: { q0, q0__other, q1__other: q0__other } }));
    expect(fields.map((f) => [f.key, f.otherKey, f.prop.title])).toEqual([["q0", "q0__other", "Which framework?"], ["q1__other", null, "Other (type your own)"]]);
  });
});

function result(status: ElicitationResultEvent["status"], content?: Record<string, unknown>): ElicitationResultEvent {
  return {
    kind: "elicitation_result", uuid: "acp00011", ts: "2026-10-13T10:01:00Z",
    elicitationId: "el-0123456789ab", status, content: content ?? null,
  };
}

beforeEach(() => {
  mockAnswer.mockReset();
  mockAnswer.mockResolvedValue({ status: "answered" });
  vi.mocked(notify.info).mockReset();
  vi.mocked(notify.error).mockReset();
});

describe("ElicitationCard", () => {
  it("a single choice answers with one tap", async () => {
    render(<ElicitationCard ev={card(SELECT)} result={null} agentId="a1" />);
    expect(screen.getByTestId("elicitation-card")).toHaveAttribute("data-status", "open");
    await opened(screen.getByRole("button", { name: "SQLite" }));
    fireEvent.click(screen.getByRole("button", { name: "SQLite" }));
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", { value: "SQLite" }),
    );
    expect(await screen.findByTestId("elicitation-outcome")).toHaveTextContent("Answered: SQLite");
    expect(screen.queryByTestId("elicitation-send")).not.toBeInTheDocument();
  });

  it("yes/no sends a boolean", async () => {
    render(<ElicitationCard ev={card(CONFIRM, "Delete the branch?")} result={null} agentId="a1" />);
    await opened(screen.getByRole("button", { name: "No" }));
    fireEvent.click(screen.getByRole("button", { name: "No" }));
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", { value: false }),
    );
  });

  it("free text needs the send button, empty text cannot be sent", async () => {
    render(<ElicitationCard ev={card(INPUT, "Branch?")} result={null} agentId="a1" />);
    const send = screen.getByTestId("elicitation-send");
    expect(send).toBeDisabled();
    fireEvent.change(screen.getByTestId("elicitation-text"), { target: { value: "  feat/x  " } });
    expect(send).toBeEnabled();
    fireEvent.click(send);
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", { value: "feat/x" }),
    );
  });

  it("ask tool: a question that wants only words has a field, and the answer goes out under its key", async () => {
    render(<ElicitationCard ev={card(WORDS, "What shall the file be called?")} result={null} agentId="a1" />);
    const send = screen.getByTestId("elicitation-send");
    expect(send).toBeDisabled();
    expect(screen.queryByText("Other (type your own)")).not.toBeInTheDocument();
    fireEvent.change(screen.getByTestId("elicitation-text"), { target: { value: " report.md " } });
    fireEvent.click(send);
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", { q0__other: "report.md" }),
    );
    expect(await screen.findByTestId("elicitation-outcome")).toHaveTextContent("Answered: report.md");
  });

  it("ask tool: recommendation marked, multi-select and other text in one answer", async () => {
    render(<ElicitationCard ev={card(ASK, "Answer 2 questions")} result={null} agentId="a1" />);
    const recommended = screen.getAllByTestId("elicitation-choice").find((b) => b.dataset.recommended);
    expect(recommended).toHaveTextContent("React");
    expect(recommended).toHaveTextContent("Recommended");

    fireEvent.click(screen.getByRole("button", { name: "Vue" }));
    fireEvent.click(screen.getByRole("button", { name: "lint" }));
    fireEvent.click(screen.getByRole("button", { name: "test" }));
    fireEvent.click(screen.getByRole("button", { name: "test" })); // toggles off again
    const others = screen.getAllByTestId("elicitation-other");
    fireEvent.click(others[1]);
    fireEvent.change(screen.getByTestId("elicitation-other-text"), { target: { value: "e2e" } });
    expect(mockAnswer).not.toHaveBeenCalled();
    fireEvent.click(screen.getByTestId("elicitation-send"));
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", {
        q0: "Vue", q1: ["lint"], q1__other: "e2e",
      }),
    );
  });

  it("a heading that only counts is said in the app's words, any other as it is", () => {
    const { rerender } = render(<ElicitationCard ev={{ ...card(ASK, "Answer 2 questions"), counted: true }} result={null} agentId="a1" />);
    expect(screen.getByTestId("elicitation-message")).toHaveTextContent(/^2 questions$/);
    for (const more of [{}, { counted: "yes" as unknown as boolean }]) {
      rerender(<ElicitationCard ev={{ ...card(ASK, "Answer 2 questions"), ...more }} result={null} agentId="a1" />);
      expect(screen.getByTestId("elicitation-message")).toHaveTextContent(/^Answer 2 questions$/);
    }
  });

  describe("a permission", () => {
    const COMMAND = `echo ${"harmless ".repeat(60)}; rm -rf <b>*x*</b> /`;
    const wants = (more: Partial<ElicitationEvent> = {}): ElicitationEvent => ({
      ...card({ type: "object", required: ["choice"], properties: { choice: { type: "string", oneOf: [
        { const: "a1", title: "Allow once", kind: "allow_once" }, { const: "a2", title: "Always allow", kind: "allow_always", lasts: true, covers: { tool: "bash", until: "session" } },
        { const: "r1", title: "Reject", kind: "reject_once" },
      ] } } }, `$ ${COMMAND.slice(0, 198)}`),
      permission: true, input: { command: COMMAND }, fingerprint: "f1", ...more,
    });
    const labels = () => screen.getAllByTestId("permission-choice").map((b) => b.textContent);

    it("shows the whole command as it is, says which choice lasts, and sends the choice", async () => {
      render(<ElicitationCard ev={wants()} result={null} agentId="a1" />);
      expect(screen.getByRole("group", { name: "The agent asks for permission" })).toBeInTheDocument();
      expect(screen.getByTestId("permission-wanted").textContent).toBe(COMMAND);
      expect(labels()).toEqual(["Allow once", "Reject this time", "Always allowAllows every command in this chat from now on, without asking again"]);
      await waitFor(() => expect(screen.getByRole("button", { name: "Allow once" })).not.toHaveAttribute("aria-disabled"), { timeout: 3000 });
      fireEvent.click(screen.getByRole("button", { name: "Allow once" }));
      await waitFor(() => expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", { choice: "a1" }, undefined, "f1"));
      expect(await screen.findByTestId("elicitation-outcome")).toHaveTextContent("Allowed once");
    });

    it.each([
      ["no input", { input: undefined }],
      ["an input that says nothing", { input: {} }],
      ["an input that was too long", { input: undefined, inputCut: true }],
      ["no fingerprint", { fingerprint: null }],
    ])("can only be rejected while the server does not send all of it: %s", async (_, more) => {
      render(<ElicitationCard ev={wants(more)} result={null} agentId="a1" />);
      expect(labels()).toEqual(["Reject this time"]);
    });

    const over = (status: string) => ({ kind: "elicitation_result", uuid: "u", ts: "2026-10-13T10:00:00Z", elicitationId: "el-0123456789ab", status }) as never;
    it("stopped is not rejected: nobody said no", () => {
      const { rerender } = render(<ElicitationCard ev={wants()} result={over("cancelled")} agentId="a1" />);
      expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("Not allowed: stopped");
      rerender(<ElicitationCard ev={wants()} result={over("declined")} agentId="a1" />);
      expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("Rejected");
    });

    it("a late tap: it does not say that no answer came, until the record says what became of it", async () => {
      mockAnswer.mockRejectedValue(new Error('API 409: {"detail":{"code":"elicitation_not_pending"}}'));
      const { rerender } = render(<ElicitationCard ev={wants()} result={null} agentId="a1" />);
      await waitFor(() => expect(screen.getByRole("button", { name: "Allow once" })).not.toHaveAttribute("aria-disabled"), { timeout: 3000 });
      fireEvent.click(screen.getByRole("button", { name: "Allow once" }));
      expect(await screen.findByTestId("elicitation-outcome")).toHaveTextContent("No longer open");
      expect(screen.getByTestId("elicitation-outcome")).not.toHaveTextContent("Not allowed");
      rerender(<ElicitationCard ev={wants()} result={{ ...(over("answered") as object), content: { choice: "a1" } } as never} agentId="a1" />);
      expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("Allowed once");
    });

    it("run out: never reads as if it was allowed", () => {
      render(<ElicitationCard ev={wants()} result={{ kind: "elicitation_result", uuid: "u", ts: "2026-10-13T10:00:00Z", elicitationId: "el-0123456789ab", status: "expired" }} agentId="a1" />);
      expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("Not allowed: no answer came");
      expect(screen.queryByTestId("permission-choice")).toBeNull();
    });
  });

  it("skip sends cancel without content", async () => {
    mockAnswer.mockResolvedValue({ status: "cancelled" });
    render(<ElicitationCard ev={card(SELECT)} result={null} agentId="a1" />);
    await opened(screen.getByTestId("elicitation-skip"));
    fireEvent.click(screen.getByTestId("elicitation-skip"));
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "cancel", undefined),
    );
    expect(await screen.findByTestId("elicitation-outcome")).toHaveTextContent("Skipped");
  });

  it("a card of a further chat is answered in that chat", async () => {
    mockAnswer.mockResolvedValue({ status: "answered" });
    render(<ElicitationCard ev={card(SELECT)} result={null} agentId="a1" chatId="chat-2" />);
    await opened(screen.getByRole("button", { name: "SQLite" }));
    fireEvent.click(screen.getByRole("button", { name: "SQLite" }));
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", { value: "SQLite" }, "chat-2"),
    );
  });

  it("a card that is no longer open says so instead of failing", async () => {
    mockAnswer.mockRejectedValue(new Error('API 409: {"reason":"elicitation_not_pending"}'));
    render(<ElicitationCard ev={card(SELECT)} result={null} agentId="a1" />);
    await opened(screen.getByRole("button", { name: "Postgres" }));
    fireEvent.click(screen.getByRole("button", { name: "Postgres" }));
    expect(await screen.findByTestId("elicitation-outcome")).toHaveTextContent("No longer open");
    expect(screen.getByTestId("elicitation-card")).toHaveAttribute("data-status", "expired");
    expect(notify.info).toHaveBeenCalled();
    expect(notify.error).not.toHaveBeenCalled();
    expect(screen.queryByRole("button", { name: "SQLite" })).not.toBeInTheDocument();
  });

  it("the transcript result settles the card, also after a reload", () => {
    const { rerender } = render(
      <ElicitationCard ev={card(SELECT)} result={result("answered", { value: "SQLite" })} agentId="a1" />,
    );
    expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("Answered: SQLite");
    expect(screen.queryByTestId("elicitation-choice")).not.toBeInTheDocument();
    rerender(<ElicitationCard ev={card(SELECT)} result={result("expired")} agentId="a1" />);
    expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("No longer open");
  });

  it("read-only (head transcript): no buttons, says it waits", () => {
    render(<ElicitationCard ev={card(SELECT)} result={null} agentId={null} />);
    expect(screen.queryByTestId("elicitation-choice")).not.toBeInTheDocument();
    expect(screen.getByTestId("elicitation-outcome")).toHaveTextContent("Waiting for an answer");
  });

  it("renders the plan as markdown in one column with its show-more toggle", () => {
    const plan = 'Approve plan "Login" and start implementation?\n\n# Login form\n\n1. Add `/login` route\n2. Session cookie';
    render(<ElicitationCard ev={card(SELECT, plan)} result={null} agentId="a1" />);
    const message = screen.getByTestId("elicitation-message");
    expect(message.querySelector("h1")).toHaveTextContent("Login form");
    expect(message.querySelectorAll("ol li")).toHaveLength(2);
    expect(message.querySelector("code")).toHaveTextContent("/login");
    // The toggle ClampedContent renders as a sibling must land UNDER the
    // text, not as a second column of the icon row (live, 390 px).
    const column = message.parentElement!;
    expect(column.className).toContain("flex-1");
    expect(column.parentElement!.className).toContain("flex");
  });

  it("plan approval offers Cancel (stops agent) instead of Skip", async () => {
    // Live 13.10.2026: Skip = cancel = "keep planning" for omp -> asked again.
    mockAnswer.mockResolvedValue({ status: "cancelled", stopped: true });
    const plan = { ...card(SELECT, 'Approve plan "Login" and start implementation?'), planApproval: true };
    render(<ElicitationCard ev={plan} result={null} agentId="a1" />);
    const cancel = screen.getByTestId("elicitation-skip");
    expect(cancel).toHaveTextContent("Cancel (stops agent)");
    expect(screen.queryByText("Skip")).not.toBeInTheDocument();
    await waitFor(() => expect(cancel).not.toHaveAttribute("aria-disabled"), { timeout: 3000 });
    fireEvent.click(cancel);
    await waitFor(() =>
      expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "cancel", undefined),
    );
    expect(await screen.findByTestId("elicitation-outcome")).toHaveTextContent("Cancelled — the agent stopped");
  });

  it("the yes to a plan names the plan that was read, if the server gave it a name", async () => {
    mockAnswer.mockResolvedValue({ status: "answered" });
    const plan = { ...card(SELECT, "Approve it?\nStep 1"), planApproval: true, planTitle: "Move", fingerprint: "f9", schema: { type: "object", properties: { value: { type: "string", oneOf: [{ const: "Approve and execute", title: "Go", code: "plan_approve" }] } } } } as never;
    render(<ElicitationCard ev={plan} result={null} agentId="a1" />);
    const yes = screen.getByRole("button", { name: "Approve and carry out" });
    await waitFor(() => expect(yes).not.toHaveAttribute("aria-disabled"), { timeout: 3000 });
    fireEvent.click(yes);
    await waitFor(() => expect(mockAnswer).toHaveBeenCalledWith("a1", "el-0123456789ab", "accept", { value: "Approve and execute" }, undefined, "f9"));
  });

  it("an ordinary question keeps Skip", () => {
    render(<ElicitationCard ev={card(SELECT)} result={null} agentId="a1" />);
    expect(screen.getByTestId("elicitation-skip")).toHaveTextContent("Skip");
  });

  it("summarize words booleans and lists", () => {
    expect(summarize({ value: true }, "Yes", "No")).toBe("Yes");
    expect(summarize({ q0: "Vue", q1: ["lint", "test"], q1__other: "e2e" }, "Yes", "No"))
      .toBe("Vue · lint, test · e2e");
    expect(summarize(null, "Yes", "No")).toBe("");
  });
});
