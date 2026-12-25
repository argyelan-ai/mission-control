/**
 * Settings carries what the old sidebar foot held (template 24.12.2026: the
 * foot is one "Settings" row): who is signed in, the system's health in
 * words, and log out.
 */
import { render, screen, waitFor, fireEvent } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const nav = vi.hoisted(() => ({ replace: vi.fn() }));
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace: nav.replace, push: vi.fn() }) }));
const api = vi.hoisted(() => ({ status: vi.fn(), signOut: vi.fn() }));
vi.mock("@/lib/api", () => ({ api: { system: { status: api.status } }, signOut: api.signOut }));
vi.mock("@/lib/store", () => ({
  useAppStore: (pick: (s: unknown) => unknown) => pick({ currentUser: { name: "Ada", email: "ada@example.com" } }),
}));

import { AccountStatus } from "../AccountStatus";

const wrap = () =>
  render(
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <AccountStatus />
    </QueryClientProvider>,
  );

beforeEach(() => {
  api.status.mockReset();
  api.signOut.mockReset();
  nav.replace.mockReset();
});

describe("Settings account status", () => {
  it("names the person and says the system is fine in words", async () => {
    api.status.mockResolvedValue({ components: { database: { status: "ok" }, redis: { status: "ok" } } });
    wrap();
    expect(screen.getByText("Ada")).toBeInTheDocument();
    await waitFor(() => expect(screen.getByTestId("account-health")).toHaveTextContent("All systems go"));
    expect(screen.getByTestId("account-health")).toHaveAttribute("data-tone", "ok");
  });

  it("says which part struggles", async () => {
    api.status.mockResolvedValue({ components: { database: { status: "down" }, redis: { status: "ok" } } });
    wrap();
    await waitFor(() => expect(screen.getByTestId("account-health")).toHaveTextContent("Database struggling"));
  });

  it("logs out and goes to the sign-in page", async () => {
    api.status.mockResolvedValue({ components: {} });
    wrap();
    fireEvent.click(screen.getByRole("button", { name: "Log out" }));
    expect(api.signOut).toHaveBeenCalled();
    expect(nav.replace).toHaveBeenCalledWith("/login");
  });
});
