/**
 * Settings › Chat view — "New chat view (preview)": off by default, one
 * person's switch stored as `chat.view {"preview": true}`, admins only.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { api } from "@/lib/api";
import { useAppStore, useNotificationStore } from "@/lib/store";
import { SECTIONS } from "../sections";
import { SECTION_BODIES } from "../sectionBodies";
import { ChatViewSection } from "../ChatViewSection";
import { previewOf } from "@/hooks/useChatViewPreview";

function renderSection() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return render(
    <QueryClientProvider client={qc}>
      <ChatViewSection isAdmin />
    </QueryClientProvider>,
  );
}

describe("Settings › Chat view", () => {
  beforeEach(() => {
    useAppStore.setState({ currentUser: { id: "u1", email: "op@example.test", role: "admin" } as never });
    useNotificationStore.setState({ notifications: [] });
  });
  afterEach(() => {
    useAppStore.setState({ currentUser: null });
    vi.restoreAllMocks();
  });

  it("the setting cannot be read: says so, the switch shows no state it does not know, and it offers to try again", async () => {
    const get = vi.spyOn(api.settings, "get").mockRejectedValue(new Error("API 500: down"));
    const user = userEvent.setup();
    renderSection();
    expect(await screen.findByTestId("chat-view-preview-failed")).toHaveTextContent("Your setting couldn't be read.");
    expect(screen.getByTestId("chat-view-preview")).toBeDisabled();
    get.mockResolvedValue({ key: "chat.view", value: { preview: true } } as never);
    await user.click(screen.getByRole("button", { name: "Try again" }));
    await waitFor(() => expect(screen.getByTestId("chat-view-preview")).toHaveAttribute("aria-checked", "true"));
    expect(screen.getByTestId("chat-view-preview")).not.toBeDisabled();
    expect(screen.queryByTestId("chat-view-preview-failed")).toBeNull();
  });

  it("is a section for admins only, with its body in the registry", () => {
    expect(SECTIONS.find((s) => s.id === "chat-view")).toMatchObject({ adminOnly: true, labelKey: "sections.chatView" });
    expect(SECTION_BODIES["chat-view"]).toBe(ChatViewSection);
  });

  it("only `{preview: true}` is on — nothing stored, anything else, is off", () => {
    expect(previewOf({ preview: true })).toBe(true);
    for (const v of [null, undefined, {}, { preview: "yes" }, { preview: 1 }, true]) expect(previewOf(v)).toBe(false);
  });

  it("off by default; says what it does, and promises no way back that no button offers; a tap stores it for this person", async () => {
    vi.spyOn(api.settings, "get").mockResolvedValue({ key: "chat.view", value: null });
    const set = vi.spyOn(api.settings, "set").mockResolvedValue({ key: "chat.view", value: { preview: true } });
    const user = userEvent.setup();
    renderSection();
    const sw = await screen.findByRole("switch", { name: "New chat view (preview)" });
    await waitFor(() => expect(sw).not.toBeDisabled());
    expect(sw).toHaveAttribute("aria-checked", "false");
    expect(screen.getByText("New chats begin in the new view.")).toBeInTheDocument();
    expect(screen.queryByText(/brought back/)).toBeNull();
    await user.click(sw);
    expect(set).toHaveBeenCalledWith("chat.view", { preview: true });
    expect(sw).toHaveAttribute("aria-checked", "true");
  });

  it("a save that fails puts the switch back and says so", async () => {
    vi.spyOn(api.settings, "get").mockResolvedValue({ key: "chat.view", value: { preview: true } });
    vi.spyOn(api.settings, "set").mockRejectedValue(new Error("API 500: down"));
    const user = userEvent.setup();
    renderSection();
    const sw = await screen.findByRole("switch", { name: "New chat view (preview)" });
    await waitFor(() => expect(sw).toHaveAttribute("aria-checked", "true"));
    await user.click(sw);
    await waitFor(() => expect(sw).toHaveAttribute("aria-checked", "true"));
    const all = useNotificationStore.getState().notifications;
    expect(all[all.length - 1]?.message).toBe("Couldn't save the chat view setting.");
  });

  it("not an admin: off, and nothing is asked", async () => {
    useAppStore.setState({ currentUser: { id: "u2", email: "v@example.test", role: "operator" } as never });
    const get = vi.spyOn(api.settings, "get");
    renderSection();
    expect(await screen.findByRole("switch")).toHaveAttribute("aria-checked", "false");
    expect(get).not.toHaveBeenCalled();
  });
});
