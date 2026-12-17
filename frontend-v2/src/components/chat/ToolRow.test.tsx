import { describe, it, expect } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { ToolRow } from "./ToolRow";
import type { ToolEvent, ToolOutputEvent } from "@/lib/chatTypes";
import { ToolOutputContext, createToolOutputStore } from "./toolOutputStore";
import { RunningToolContext } from "./runningTool";
import { STATUS_TEXT } from "@/lib/colors";

function mkEvent(overrides: Partial<ToolEvent> = {}): ToolEvent {
  return {
    kind: "tool",
    uuid: "u1",
    ts: "2026-08-15T10:00:00Z",
    name: "Read",
    title: "Read backend/app/main.py",
    detail: { file_path: "backend/app/main.py" },
    toolUseId: "tool-1",
    result: "line 1\nline 2",
    status: "done",
    stats: null,
    sidechain: false,
    ...overrides,
  };
}

describe("ToolRow", () => {
  it("always shows the tool title: the verb in the UI language (bold), the object muted, the full title on hover", () => {
    render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    const title = screen.getByTestId("tool-row-title");
    expect(title).toHaveAttribute("title", "Read backend/app/main.py");
    expect(screen.getByText("Read")).toHaveClass("font-medium");
    // No mono pill for a path (K7: mono only for a command).
    expect(screen.getByText("backend/app/main.py")).not.toHaveClass("font-mono");
  });

  it("does not show the result before expansion", () => {
    render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    expect(screen.queryByText(/line 1/)).not.toBeInTheDocument();
  });

  it("expands to show detail + result on click", async () => {
    const user = userEvent.setup();
    render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    await user.click(screen.getByTitle("Read backend/app/main.py"));
    expect(screen.getByText(/line 1/)).toBeInTheDocument();
    expect(screen.getAllByText(/backend\/app\/main\.py/).length).toBeGreaterThan(1);
  });

  it("renders expanded by default when detailLevel is verbose", () => {
    render(<ToolRow ev={mkEvent()} detailLevel="verbose" />);
    expect(screen.getByText(/line 1/)).toBeInTheDocument();
  });

  it("shows an error indicator when status is error", () => {
    render(<ToolRow ev={mkEvent({ status: "error", result: "boom" })} detailLevel="normal" />);
    expect(screen.getByTestId("tool-row-error-dot")).toBeInTheDocument();
  });

  it("shows a stats chip with additions/deletions", () => {
    render(<ToolRow ev={mkEvent({ stats: { additions: 3, deletions: 1 } })} detailLevel="normal" />);
    expect(screen.getByText("+3")).toBeInTheDocument();
    expect(screen.getByText(/-1|−1/)).toBeInTheDocument();
  });

  it("toggles closed again on a second click", async () => {
    const user = userEvent.setup();
    render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    const title = screen.getByTitle("Read backend/app/main.py");
    await user.click(title);
    expect(screen.getByText(/line 1/)).toBeInTheDocument();
    await user.click(title);
    expect(screen.queryByText(/line 1/)).not.toBeInTheDocument();
  });

  it("expands an already-mounted row when detailLevel changes Normal -> Verbose (I-3)", () => {
    const { rerender } = render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    expect(screen.queryByText(/line 1/)).not.toBeInTheDocument();

    rerender(<ToolRow ev={mkEvent()} detailLevel="verbose" />);
    expect(screen.getByText(/line 1/)).toBeInTheDocument();
  });

  it("collapses an already-mounted row when detailLevel changes Verbose -> Normal (I-3)", () => {
    const { rerender } = render(<ToolRow ev={mkEvent()} detailLevel="verbose" />);
    expect(screen.getByText(/line 1/)).toBeInTheDocument();

    rerender(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    expect(screen.queryByText(/line 1/)).not.toBeInTheDocument();
  });

  it("still supports manual toggle after a detailLevel-driven sync", async () => {
    const user = userEvent.setup();
    const { rerender } = render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    rerender(<ToolRow ev={mkEvent()} detailLevel="verbose" />);
    expect(screen.getByText(/line 1/)).toBeInTheDocument();

    await user.click(screen.getByTitle("Read backend/app/main.py"));
    expect(screen.queryByText(/line 1/)).not.toBeInTheDocument();
  });
});

describe("ToolRow — chat package P1 (live output, diff, locations)", () => {
  async function withStore(ui: React.ReactElement, outputs: Record<string, ToolOutputEvent>) {
    const store = createToolOutputStore();
    store.set(outputs);
    const view = render(<ToolOutputContext.Provider value={store}>{ui}</ToolOutputContext.Provider>);
    return { store, ...view };
  }
  const live = (text: string): ToolOutputEvent => ({
    kind: "tool_output", uuid: null, ts: "2026-10-12T16:18:08Z", toolUseId: "call_bash_1", text,
  });

  it("a RUNNING tool shows its live output without a tap", async () => {
    await withStore(
      <ToolRow ev={mkEvent({ name: "bash", title: "$ make", toolUseId: "call_bash_1", result: null })} detailLevel="normal" />,
      { call_bash_1: live("step 1\nstep 2") },
    );
    expect(screen.getByTestId("tool-live-output")).toHaveTextContent("step 1 step 2");
    // Running = the line shimmers (no blue dot + "running" word any more).
    expect(screen.getByTestId("tool-row-title")).toHaveClass("text-shimmer");
    expect(screen.queryByText("running")).toBeNull();
  });

  it("live output never wraps (terminal layout, sideways scroll inside the box)", async () => {
    await withStore(
      <ToolRow ev={mkEvent({ toolUseId: "call_bash_1", result: null })} detailLevel="normal" />,
      { call_bash_1: live("tests/test_api.py ........................................ [  9%]") },
    );
    const box = screen.getByTestId("tool-live-output");
    expect(box.className).toMatch(/\bwhitespace-pre\b/);
    expect(box.className).not.toMatch(/pre-wrap|break-words/);
    expect(box.className).toMatch(/overflow-auto/);
  });

  it("follows the tail, but stays put once the operator scrolled up", async () => {
    const { store } = await withStore(
      <ToolRow ev={mkEvent({ toolUseId: "call_bash_1", result: null })} detailLevel="normal" />,
      { call_bash_1: live("a") },
    );
    const box = screen.getByTestId("tool-live-output");
    Object.defineProperty(box, "scrollHeight", { value: 500, configurable: true });
    Object.defineProperty(box, "clientHeight", { value: 100, configurable: true });
    act(() => store.set({ call_bash_1: live("a\nb") }));
    expect(box.scrollTop).toBe(500);
    box.scrollTop = 40;
    fireEvent.scroll(box);
    act(() => store.set({ call_bash_1: live("a\nb\nc") }));
    expect(box.scrollTop).toBe(40);
    box.scrollTop = 400;
    fireEvent.scroll(box);
    act(() => store.set({ call_bash_1: live("a\nb\nc\nd") }));
    expect(box.scrollTop).toBe(500);
  });

  it("the result replaces the live output", async () => {
    await withStore(
      <ToolRow ev={mkEvent({ toolUseId: "call_bash_1", result: "done" })} detailLevel="normal" />,
      { call_bash_1: live("step 1") },
    );
    expect(screen.queryByTestId("tool-live-output")).toBeNull();
    expect(screen.getByTestId("tool-row-title")).not.toHaveClass("text-shimmer");
  });

  it("a new snapshot re-renders the running row in place", async () => {
    const { store } = await withStore(
      <ToolRow ev={mkEvent({ toolUseId: "call_bash_1", result: null })} detailLevel="normal" />,
      { call_bash_1: live("step 1") },
    );
    act(() => store.set({ call_bash_1: live("step 1\nstep 2\nstep 3") }));
    expect(screen.getByTestId("tool-live-output")).toHaveTextContent("step 3");
  });

  it("an edit shows its diff and file chip instead of the raw strings", async () => {
    const user = userEvent.setup();
    render(
      <ToolRow
        ev={mkEvent({
          name: "edit",
          title: "edit: /workspace/demo.py",
          detail: { path: "/workspace/demo.py", old_string: "OLD-RAW", new_string: "NEW-RAW" },
          result: "[/workspace/demo.py]\n1:def value():",
          stats: { additions: 2, deletions: 1 },
          locations: ["/workspace/demo.py"],
          diffs: [{
            path: "/workspace/demo.py", kind: "edit", additions: 2, deletions: 1, truncated: false,
            lines: [{ t: "ctx", text: "def value():" }, { t: "del", text: "    return 1" },
                    { t: "add", text: "    return 2" }],
          }],
        })}
        detailLevel="normal"
      />,
    );
    await user.click(screen.getByTitle("edit: /workspace/demo.py"));
    expect(screen.getByTestId("tool-diff")).toBeInTheDocument();
    expect(screen.getByText("return 2")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Copy path /workspace/demo.py" })).toBeInTheDocument();
    expect(screen.queryByText(/OLD-RAW/)).toBeNull();
    expect(screen.queryByText(/1:def value/)).toBeNull();
  });

  it("a tool without diffs keeps the old expanded view (no regression)", async () => {
    const user = userEvent.setup();
    render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    await user.click(screen.getByTitle("Read backend/app/main.py"));
    expect(screen.queryByTestId("tool-diff")).toBeNull();
    expect(screen.getByText(/line 1/)).toBeInTheDocument();
  });
});

describe("ToolRow — chat elements redesign (01.12.2026)", () => {
  it("the chat's running tool shimmers even before any live output, the others do not", () => {
    render(
      <RunningToolContext.Provider value="tool-run">
        <ToolRow ev={mkEvent({ toolUseId: "tool-run", result: null })} detailLevel="normal" />
        <ToolRow ev={mkEvent({ uuid: "u2", toolUseId: "tool-other", result: null })} detailLevel="normal" />
      </RunningToolContext.Provider>,
    );
    const [running, other] = screen.getAllByTestId("tool-row-title");
    expect(running).toHaveClass("text-shimmer");
    expect(running).toHaveAttribute("data-shimmer", "true");
    expect(other).not.toHaveClass("text-shimmer");
  });

  it("success is quiet: no ✓ and no marker on a row that worked (operator decision 17.12.2026)", () => {
    render(
      <>
        <ToolRow ev={mkEvent({ name: "Bash", title: "$ npm run test", result: "ok" })} detailLevel="normal" />
        <ToolRow ev={mkEvent({ uuid: "u2", toolUseId: "t2" })} detailLevel="normal" />
      </>,
    );
    expect(screen.queryByTestId("tool-row-ok")).toBeNull();
    expect(screen.queryByTestId("tool-row-error-dot")).toBeNull();
    expect(document.querySelector('[role="img"]')).toBeNull();
    // the command itself is a machine value: mono (K7)
    expect(screen.getByText("npm run test")).toHaveClass("font-mono");
  });

  it("only a failed row gets the failure marker", () => {
    render(
      <RunningToolContext.Provider value="t-run">
        <ToolRow ev={mkEvent({ name: "Bash", title: "$ false", status: "error", result: "exit 1" })} detailLevel="normal" />
        <ToolRow ev={mkEvent({ uuid: "u2", name: "Bash", title: "$ true", toolUseId: "t2", result: "" })} detailLevel="normal" />
        <ToolRow ev={mkEvent({ uuid: "u3", name: "Bash", title: "$ sleep 9", toolUseId: "t-run", result: null })} detailLevel="normal" />
      </RunningToolContext.Provider>,
    );
    const marks = screen.getAllByTestId("tool-row-error-dot");
    expect(marks).toHaveLength(1);
    expect(marks[0].closest("button")!.querySelector('[data-testid="tool-row-title"]')).toHaveAttribute("title", "$ false");
  });

  it("a command row drops the visible word 'Command' — the icon says it — but keeps it for screen readers", () => {
    render(<ToolRow ev={mkEvent({ name: "Bash", title: "$ ls -la", result: "a" })} detailLevel="normal" />);
    const word = screen.getByText("Command");
    expect(word).toHaveClass("sr-only");
    expect(screen.getByRole("button", { name: /Command ls -la/ })).toBeInTheDocument();
  });

  it("a non-command row keeps its verb visible", () => {
    render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    expect(screen.getByText("Read")).not.toHaveClass("sr-only");
  });
});

describe("ToolRow — secrets are masked (operator decision 17.12.2026)", () => {
  const FAKE = "fakeBearerValue123";

  it("in the collapsed title and its tooltip", () => {
    render(
      <ToolRow
        ev={mkEvent({ name: "Bash", title: `$ curl -H "Authorization: Bearer ${FAKE}" https://x.test` })}
        detailLevel="normal"
      />,
    );
    const title = screen.getByTestId("tool-row-title");
    expect(title.textContent).not.toContain(FAKE);
    expect(title.getAttribute("title")).not.toContain(FAKE);
    expect(title.textContent).toContain("••••");
  });

  it("in a title with no known verb (the whole title is the lead) — found live 17.12.2026", () => {
    render(<ToolRow ev={mkEvent({ name: "Bash", title: `curl -H "Authorization: Bearer ${FAKE}" https://x.test` })} detailLevel="normal" />);
    const title = screen.getByTestId("tool-row-title");
    expect(title.textContent).not.toContain(FAKE);
    expect(title.getAttribute("title")).not.toContain(FAKE);
  });

  it("in the opened command, the opened JSON input and the output — with no way to reveal", async () => {
    const user = userEvent.setup();
    render(
      <>
        <ToolRow
          ev={mkEvent({
            name: "Bash",
            title: "$ mysql -u root -p'fakeDbPw' shop",
            detail: { command: "mysql -u root -p'fakeDbPw' shop" },
            result: "DATABASE_URL=postgres://mc:fakeUrlPw@db/mc\nok",
          })}
          detailLevel="normal"
        />
        <ToolRow
          ev={mkEvent({
            uuid: "u2",
            toolUseId: "t2",
            name: "mcp__x__login",
            title: "mcp__x__login",
            detail: { user: "a", password: "fakeJsonPw", headers: { Authorization: "opaqueFake" } },
            result: '{"token":"fakeResultToken"}',
          })}
          detailLevel="normal"
        />
      </>,
    );
    for (const b of screen.getAllByRole("button", { expanded: false })) await user.click(b);
    const text = document.body.textContent ?? "";
    for (const secret of ["fakeDbPw", "fakeUrlPw", "fakeJsonPw", "opaqueFake", "fakeResultToken"]) {
      expect(text).not.toContain(secret);
    }
    // One-line command: the opened title carries it (no second box).
    expect(screen.getAllByTestId("tool-row-title")[0].textContent).toBe("Command mysql -u root -p•••• shop");
    expect(screen.queryByRole("button", { name: /show|reveal|zeigen/i })).toBeNull();
  });

  it("in the opened command box of a multi-line command", async () => {
    const cmd = "export API_TOKEN=fakeEnvToken99\ncurl -s https://x.test";
    render(<ToolRow ev={mkEvent({ name: "Bash", title: "$ export API_TOKEN=… curl", detail: { command: cmd }, result: "ok" })} detailLevel="normal" />);
    await userEvent.setup().click(screen.getByRole("button", { expanded: false }));
    expect(screen.getByTestId("tool-command").textContent).toBe("export API_TOKEN=••••\ncurl -s https://x.test");
  });

  it("normal output stays as it is", async () => {
    render(<ToolRow ev={mkEvent({ name: "Bash", title: "$ ssh -p 22 host uptime", detail: { command: "ssh -p 22 host uptime" }, result: "up 3 days" })} detailLevel="normal" />);
    await userEvent.setup().click(screen.getByRole("button", { expanded: false }));
    expect(screen.getByTestId("tool-row-title").textContent).toBe("Command ssh -p 22 host uptime");
    expect(screen.getByTestId("tool-result").textContent).toBe("up 3 days");
  });
});

describe("ToolRow — an opened command row (16.12.2026)", () => {
  const LONG = "python3 - <<'PYEOF'\nimport paramiko\nc = paramiko.SSHClient()\nPYEOF";
  const cmd = () =>
    mkEvent({
      name: "bash",
      title: "$ python3 - <<'PYEOF' import paramiko",
      detail: { i: `$ ${LONG}`, command: LONG, timeout: 60 },
      result: "\n\n\nMittwoch 21:27:55\n11009770\n\n",
    });

  it("shows the command once, wrapped — not as JSON repeating it under two keys", async () => {
    render(<ToolRow ev={cmd()} detailLevel="normal" />);
    await userEvent.setup().click(screen.getByRole("button", { expanded: false }));
    const shown = screen.getByTestId("tool-command");
    expect(shown.textContent).toBe(LONG);
    expect(shown).toHaveClass("whitespace-pre-wrap");
    expect(screen.queryByText(/"command"/)).toBeNull();
    expect(screen.queryByText(/"timeout"/)).toBeNull();
  });

  it("a finished output wraps (nothing cut off sideways, K3) and the opened body sits on the title's text edge (K9)", async () => {
    const user = userEvent.setup();
    render(
      <>
        <ToolRow ev={mkEvent({ name: "Bash", title: "$ false", status: "error", result: "ERROR 2002 (HY000): Can't connect to local server" })} detailLevel="normal" />
        <ToolRow ev={mkEvent({ uuid: "u2", toolUseId: "t2", name: "Bash", title: "$ curl x", result: '{"files":[{"name":"a"}]}' })} detailLevel="normal" />
      </>,
    );
    for (const b of screen.getAllByRole("button", { expanded: false })) await user.click(b);
    for (const box of screen.getAllByTestId("tool-result")) {
      expect(box).toHaveClass("whitespace-pre-wrap", "break-words");
      // icon slot w-4 + gap-2 = ml-6: one edge for title and body
      expect(box.parentElement).toHaveClass("ml-6");
    }
    for (const b of screen.getAllByRole("button")) expect(b.querySelector("span[aria-hidden]")).toHaveClass("w-4");
  });

  it("a one-line command is not shown twice: the opened title wraps and carries it, no command box below (K3)", async () => {
    render(<ToolRow ev={mkEvent({ name: "Bash", title: "$ ls -la /tmp", detail: { command: "ls -la /tmp" }, result: "x" })} detailLevel="normal" />);
    const title = screen.getByTestId("tool-row-title");
    expect(title).toHaveClass("truncate");
    await userEvent.setup().click(screen.getByRole("button", { expanded: false }));
    expect(title).not.toHaveClass("truncate");
    expect(title).toHaveClass("break-words");
    expect(screen.queryByTestId("tool-command")).toBeNull();
    expect(screen.getAllByText("ls -la /tmp")).toHaveLength(1);
    expect(screen.getByTestId("tool-result").textContent).toBe("x");
  });

  it("the output starts with its first real line (no blank lines around it)", async () => {
    render(<ToolRow ev={cmd()} detailLevel="normal" />);
    await userEvent.setup().click(screen.getByRole("button", { expanded: false }));
    expect(screen.getByTestId("tool-result").textContent).toBe("Mittwoch 21:27:55\n11009770");
  });

  it("a non-command input still shows as JSON", async () => {
    render(<ToolRow ev={mkEvent()} detailLevel="normal" />);
    await userEvent.setup().click(screen.getByRole("button", { expanded: false }));
    expect(screen.queryByTestId("tool-command")).toBeNull();
    expect(screen.getByText(/"file_path"/)).toBeInTheDocument();
  });
});
