/**
 * useNavLayout — the user's navigation layout, user setting `nav.layout`.
 * Sabotage probes: treat every error as "default" (→ "a 500 keeps the cached
 * copy" red); drop the rollback in onError (→ "failed save" red); key the
 * browser copy without the user id (→ "second user" red).
 */
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

const api = vi.hoisted(() => ({
  get: vi.fn(),
  set: vi.fn(),
}));
vi.mock("@/lib/api", () => ({ api: { settings: { get: api.get, set: api.set } } }));
const notify = vi.hoisted(() => ({ error: vi.fn() }));
vi.mock("@/lib/notify", () => ({ notify }));

import { navLayoutCacheKey, useNavLayout, NAV_LAYOUT_SETTING_KEY } from "../useNavLayout";
import { useAppStore } from "@/lib/store";
import type { StoredNavLayout } from "@/lib/navLayout";

const user = (id: string) => ({ id, email: `${id}@example.test`, name: id, role: "member" });
const NOT_FOUND = () => Promise.reject(new Error("API 404: Setting not found"));
const mine: StoredNavLayout = { v: 1, main: ["knowledge", "chat"], more: [], off: ["insights"] };

function setup() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  const wrapper = ({ children }: { children: React.ReactNode }) => (
    <QueryClientProvider client={qc}>{children}</QueryClientProvider>
  );
  return renderHook(() => useNavLayout(), { wrapper });
}
const mainIds = (r: { current: ReturnType<typeof useNavLayout> }) => r.current.layout.main.map((p) => p.id);

beforeEach(() => {
  localStorage.clear();
  api.get.mockReset();
  api.set.mockReset();
  notify.error.mockReset();
  useAppStore.setState({ currentUser: user("u1") });
});
afterEach(() => useAppStore.setState({ currentUser: null }));

describe("useNavLayout", () => {
  it("nothing stored (404, an older backend) → the default Chat · Models · Knowledge", async () => {
    api.get.mockImplementation(NOT_FOUND);
    const { result } = setup();
    await waitFor(() => expect(api.get).toHaveBeenCalledWith(NAV_LAYOUT_SETTING_KEY));
    await waitFor(() => expect(result.current.stored).toBeNull());
    expect(mainIds(result)).toEqual(["chat", "models", "knowledge"]);
  });

  it("nothing stored (200 with value null, the current backend) → the default, stale copy dropped", async () => {
    localStorage.setItem(navLayoutCacheKey("u1"), JSON.stringify(mine));
    api.get.mockResolvedValue({ key: NAV_LAYOUT_SETTING_KEY, value: null });
    const { result } = setup();
    await waitFor(() => expect(result.current.stored).toBeNull());
    expect(mainIds(result)).toEqual(["chat", "models", "knowledge"]);
    await waitFor(() => expect(localStorage.getItem(navLayoutCacheKey("u1"))).toBeNull());
  });

  it("a stored layout is read and repaired; the browser copy follows the server", async () => {
    api.get.mockResolvedValue({ key: NAV_LAYOUT_SETTING_KEY, value: mine });
    const { result } = setup();
    await waitFor(() => expect(mainIds(result)).toEqual(["knowledge", "chat", "models"]));
    // Benchmark is missing from the stored value: it takes its default, off.
    expect(result.current.layout.off.map((p) => p.id)).toEqual(["insights", "bench"]);
    await waitFor(() => expect(JSON.parse(localStorage.getItem(navLayoutCacheKey("u1"))!)).toEqual(mine));
  });

  it("the browser copy is the first render (no flash of the default)", () => {
    localStorage.setItem(navLayoutCacheKey("u1"), JSON.stringify(mine));
    api.get.mockReturnValue(new Promise(() => {}));
    const { result } = setup();
    expect(mainIds(result)).toEqual(["knowledge", "chat", "models"]);
  });

  it("a second user on the same browser never sees the first one's copy", () => {
    localStorage.setItem(navLayoutCacheKey("u1"), JSON.stringify(mine));
    useAppStore.setState({ currentUser: user("u2") });
    api.get.mockReturnValue(new Promise(() => {}));
    const { result } = setup();
    expect(mainIds(result)).toEqual(["chat", "models", "knowledge"]);
  });

  it("a 500 keeps the cached copy (only a 404 means default)", async () => {
    localStorage.setItem(navLayoutCacheKey("u1"), JSON.stringify(mine));
    api.get.mockRejectedValue(new Error("API 500: boom"));
    const { result } = setup();
    await waitFor(() => expect(api.get).toHaveBeenCalled());
    await new Promise((r) => setTimeout(r, 20));
    expect(mainIds(result)).toEqual(["knowledge", "chat", "models"]);
  });

  it("save() is optimistic and PUTs the whole value", async () => {
    api.get.mockImplementation(NOT_FOUND);
    // The server never answers: what the menu shows is the optimistic value.
    api.set.mockReturnValue(new Promise(() => {}));
    const { result } = setup();
    await waitFor(() => expect(result.current.stored).toBeNull());
    act(() => result.current.save(mine));
    await waitFor(() => expect(mainIds(result)).toEqual(["knowledge", "chat", "models"]));
    expect(api.set).toHaveBeenCalledWith(NAV_LAYOUT_SETTING_KEY, mine);
    expect(JSON.parse(localStorage.getItem(navLayoutCacheKey("u1"))!)).toEqual(mine);
  });

  it("a failed save rolls back and says so", async () => {
    api.get.mockImplementation(NOT_FOUND);
    api.set.mockRejectedValue(new Error("API 500: boom"));
    const { result } = setup();
    await waitFor(() => expect(result.current.stored).toBeNull());
    act(() => result.current.save(mine));
    await waitFor(() => expect(notify.error).toHaveBeenCalledWith("The navigation could not be saved."));
    expect(mainIds(result)).toEqual(["chat", "models", "knowledge"]);
    expect(localStorage.getItem(navLayoutCacheKey("u1"))).toBeNull();
  });
});
