/**
 * `chat.panel` (ADR-107): every surface reads the one registry. A dummy
 * `header` entry for agent chats shows up as a desktop header button AND as
 * a row in the phone ⋯ sheet — and in neither for a group or head chat; a
 * `host` entry shows up in neither (its chat view draws its own trigger).
 *
 * Sabotage probes: give `HeaderPanelButtons` or `ChatOptionsSheet` its own
 * list again, or drop the `chatKinds` / `trigger` filter in `panelsFor` →
 * these cases go red.
 */
import { afterEach, describe, it, expect, vi } from "vitest";
import { render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { FlaskConical } from "lucide-react";
import { chatPanels, panelFits, panelsFor, type ChatPanelChatKind, type ChatPanelEntry } from "../chatPanels";
import { HeaderPanelButtons } from "@/components/chat/PanelButtons";
import { ChatOptionsSheet } from "@/components/chat/ChatOptionsSheet";

const cleanups: (() => void)[] = [];
afterEach(() => {
  while (cleanups.length) cleanups.pop()!();
});

function dummy(id: string, extra: Partial<ChatPanelEntry> = {}) {
  cleanups.push(
    chatPanels.register({
      id,
      buildingBlock: "core",
      label: { key: `test.missing.${id}`, fallback: `Dummy ${id}` },
      icon: FlaskConical,
      chatKinds: ["agent"],
      trigger: "header",
      render: () => null,
      ...extra,
    }),
  );
}

function renderSheet(chatKind: ChatPanelChatKind, onOpenPanel = vi.fn()) {
  return render(
    <ChatOptionsSheet
      open
      onClose={vi.fn()}
      centerView="chat"
      onCenterViewChange={vi.fn()}
      canChat
      headlessChat={false}
      detailLevel="normal"
      onDetailLevelChange={vi.fn()}
      onOpenPanel={onOpenPanel}
      chatKind={chatKind}
    />,
  );
}

describe("chat.panel built-ins", () => {
  it("agent chats offer Changes then Browser in the header; groups host their result", () => {
    expect(panelsFor("agent", "header").map((p) => p.id)).toEqual(["diff", "browser"]);
    expect(panelsFor("group", "header")).toEqual([]);
    expect(panelsFor("group", "host").map((p) => p.id)).toEqual(["doc"]);
    expect(panelsFor("head")).toEqual([]);
  });

  it("panelFits: a panel fits only the chat kinds it names", () => {
    expect(panelFits("diff", "agent")).toBe(true);
    expect(panelFits("diff", "group")).toBe(false);
    expect(panelFits("doc", "group")).toBe(true);
    expect(panelFits("doc", "agent")).toBe(false);
    expect(panelFits("browser", "head")).toBe(false);
    expect(panelFits("nope", "agent")).toBe(false);
    expect(panelFits(null, "agent")).toBe(false);
  });
});

describe("a dummy header panel reaches every surface", () => {
  it("appears in the desktop header and in the phone sheet of an agent chat", async () => {
    dummy("dummy-notes");
    const onToggle = vi.fn();
    render(<HeaderPanelButtons active={null} onToggle={onToggle} chatKind="agent" />);
    const button = screen.getByRole("button", { name: "Dummy dummy-notes" });
    await userEvent.setup().click(button);
    expect(onToggle).toHaveBeenCalledWith("dummy-notes");

    const onOpenPanel = vi.fn();
    renderSheet("agent", onOpenPanel);
    const sheet = screen.getByTestId("chat-options-sheet");
    const row = Array.from(sheet.querySelectorAll("button")).find((b) => b.textContent === "Dummy dummy-notes");
    expect(row).toBeDefined();
    await userEvent.setup().click(row!);
    expect(onOpenPanel).toHaveBeenCalledWith("dummy-notes");
  });

  it.each(["group", "head"] as const)("does not appear for a %s chat", (kind) => {
    dummy("dummy-notes");
    render(<HeaderPanelButtons active={null} onToggle={vi.fn()} chatKind={kind} />);
    renderSheet(kind);
    expect(screen.queryByText("Dummy dummy-notes")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dummy dummy-notes" })).not.toBeInTheDocument();
  });

  it("a host panel appears on neither surface", () => {
    dummy("dummy-hosted", { trigger: "host" });
    render(<HeaderPanelButtons active={null} onToggle={vi.fn()} chatKind="agent" />);
    renderSheet("agent");
    expect(screen.queryByText("Dummy dummy-hosted")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Dummy dummy-hosted" })).not.toBeInTheDocument();
  });

  it("a chat kind without header panels draws no empty button group and no empty sheet section", () => {
    render(<HeaderPanelButtons active={null} onToggle={vi.fn()} chatKind="head" />);
    expect(screen.queryByTestId("header-panel-buttons")).not.toBeInTheDocument();
    renderSheet("head");
    expect(screen.queryByText("Panels")).not.toBeInTheDocument();
  });
});
