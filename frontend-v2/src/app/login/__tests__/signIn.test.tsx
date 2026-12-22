/** Sign-in still works with the scene behind it: fields, order, refusal, busy state. */
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { api } from "@/lib/api";

const replace = vi.fn();
vi.mock("next/navigation", () => ({ useRouter: () => ({ replace, push: vi.fn() }) }));

import LoginPage from "../page";

const type = (label: RegExp, value: string) => fireEvent.change(screen.getByLabelText(label), { target: { value } });

describe("sign in", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    vi.spyOn(api.auth, "setupRequired").mockResolvedValue({ setup_required: false } as never);
  });

  it("the button waits for both fields", async () => {
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    expect(button).toBeDisabled();
    type(/email/i, "you@example.com");
    expect(button).toBeDisabled();
    type(/^password$/i, "secret");
    expect(button).toBeEnabled();
  });

  // The agents' browser tool signs in by these attributes
  // (docker/mc-playwright LoginSpec): do not rename them on one side only.
  it("keeps the field ids and types the agents' browser login relies on", async () => {
    const { container } = render(<LoginPage />);
    await screen.findByRole("button", { name: /^sign in$/i });
    const inputs = [...container.querySelectorAll("form input")].map((i) => [i.id, i.getAttribute("type")]);
    expect(inputs).toEqual([["email", "email"], ["password", "password"]]);
    expect(container.querySelectorAll('button[type="submit"]')).toHaveLength(1);
  });

  it("a refused sign-in says so and keeps what was typed", async () => {
    vi.spyOn(api.auth, "login").mockRejectedValue(new Error('API 401: {"detail":"server text"}'));
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    type(/email/i, "you@example.com");
    type(/^password$/i, "secret");
    fireEvent.click(button);
    expect(await screen.findByRole("alert")).toHaveTextContent(/^Wrong email or password\.$/); // never the raw answer
    expect(screen.getByLabelText(/email/i)).toHaveValue("you@example.com");
    expect(screen.getByLabelText(/^password$/i)).toHaveValue("secret");
    await waitFor(() => expect(screen.getByRole("button", { name: /^sign in$/i })).toBeEnabled());
  });

  it("first run asks for name and the password twice", async () => {
    vi.spyOn(api.auth, "setupRequired").mockResolvedValue({ setup_required: true } as never);
    render(<LoginPage />);
    expect(await screen.findByLabelText(/^name$/i)).toBeInTheDocument();
    expect(screen.getByLabelText(/repeat password/i)).toBeInTheDocument();
  });

  it.each([
    ["a page of this app", "/conversation?chat=a%26b", "/conversation?chat=a%26b"],
    ["another host", "//evil.example/x", "/"],
    ["another host, disguised", "/\\evil.example", "/"],
    ["a script", "javascript:alert(1)", "/"],
    ["the login page itself", "/login?next=/x", "/"],
  ])("leads back to where it was asked from: %s", async (_, next, goes) => {
    window.history.replaceState(null, "", `/login?next=${encodeURIComponent(next)}`);
    vi.spyOn(api.auth, "login").mockResolvedValue({ access_token: "t", user: { id: "1", email: "e", name: "n", role: "admin" } } as never);
    vi.spyOn(api.auth, "firstRun").mockResolvedValue({ wizard_pending: false } as never);
    render(<LoginPage />);
    const button = await screen.findByRole("button", { name: /^sign in$/i });
    type(/email/i, "you@example.com");
    type(/^password$/i, "secret");
    replace.mockClear();
    fireEvent.click(button);
    await waitFor(() => expect(replace).toHaveBeenCalledWith(goes));
    window.history.replaceState(null, "", "/");
  });
});
