/**
 * `toFilesRef` — where the tile fetches the bytes of the attachment.
 *
 * Two sources, deliberately different: what the composer has just
 * uploaded KNOWS its location (the endpoint returns root/subpath).
 * What was recovered from the transcript knows only the absolute path —
 * a CLI transcript holds nothing more.
 */
import { describe, it, expect } from "vitest";
import { toFilesRef } from "./ChatAttachmentTile";

const ABS = "/Users/x/.mc/references/agent/4711/ab12-foto.png";

describe("toFilesRef", () => {
  it("takes root/subpath from the endpoint instead of computing them", () => {
    expect(
      toFilesRef({ path: "/ganz/woanders/foto.png", root: "references", subpath: "agent/4711/ab12-foto.png" }),
    ).toEqual({ root: "references", subpath: "agent/4711/ab12-foto.png" });
  });

  it("computes the path back when only it is known (transcript)", () => {
    expect(toFilesRef({ path: ABS })).toEqual({
      root: "references",
      subpath: "agent/4711/ab12-foto.png",
    });
  });

  it("returns null for a path outside the references root", () => {
    // Better to load nothing than to guess an address: an invented URL would bring
    // only a 404 with a wrong explanation.
    expect(toFilesRef({ path: "/etc/passwd" })).toBeNull();
    expect(toFilesRef({ path: "/Users/x/.mc/references/" })).toBeNull();
  });

  it("ignores partial details and falls back to the path", () => {
    expect(toFilesRef({ path: ABS, root: "references" })).toEqual({
      root: "references",
      subpath: "agent/4711/ab12-foto.png",
    });
  });
});

/**
 * Document reader (operator request 2026-09-08): agents should write briefly in the room
 * and attach the details as a file. A `.md`/`.txt` attachment must
 * then not end up as raw text in a new tab — it opens in place,
 * cleanly rendered as markdown. Images and PDF stay as they are.
 */
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { vi, beforeEach, afterEach } from "vitest";
import { ChatAttachmentTile, isReadableDocument } from "./ChatAttachmentTile";

const DOC = "/Users/x/.mc/references/agent/4711/ab12-bericht.md";

describe("isReadableDocument", () => {
  it("recognises markdown and text, but not images or PDF", () => {
    expect(isReadableDocument("bericht.md")).toBe(true);
    expect(isReadableDocument("notizen.markdown")).toBe(true);
    expect(isReadableDocument("log.txt")).toBe(true);
    expect(isReadableDocument("mockup.png")).toBe(false);
    expect(isReadableDocument("studie.pdf")).toBe(false);
    expect(isReadableDocument("ohne-endung")).toBe(false);
  });
});

describe("ChatAttachmentTile — Dokument-Leser", () => {
  const fetchMock = vi.fn();
  beforeEach(() => {
    fetchMock.mockReset();
    fetchMock.mockResolvedValue({
      ok: true,
      text: () => Promise.resolve("# Ergebnis\n\nDFlash2 ist **schneller**.\n\n| Motor | t/s |\n|---|---|\n| DFlash2 | 423 |"),
    });
    vi.stubGlobal("fetch", fetchMock);
    // jsdom under this Node version provides no usable localStorage —
    // but `getToken()` needs one (same pattern as the settings tests).
    vi.stubGlobal("localStorage", {
      getItem: (k: string) => (k === "mc_auth_token" ? "tok" : null),
      setItem: () => undefined,
      removeItem: () => undefined,
      clear: () => undefined,
    });
  });
  afterEach(() => vi.unstubAllGlobals());

  it("opens a .md on click in the chat as rendered markdown and closes it again", async () => {
    const user = userEvent.setup({ delay: null });
    render(<ChatAttachmentTile att={{ path: DOC, name: "bericht.md", isImage: false }} />);
    const card = screen.getByTestId("attachment-doc");
    expect(card).toHaveAttribute("aria-expanded", "false");
    expect(screen.queryByTestId("attachment-doc-body")).not.toBeInTheDocument();

    await user.click(card);
    await waitFor(() => expect(screen.getByTestId("attachment-doc-body")).toBeInTheDocument());
    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(String(fetchMock.mock.calls[0][0])).toContain("subpath=agent%2F4711%2Fab12-bericht.md");
    expect(screen.getByRole("heading", { name: "Ergebnis" })).toBeInTheDocument();
    expect(screen.getByText("schneller").tagName).toBe("STRONG");
    expect(screen.getByRole("cell", { name: "423" })).toBeInTheDocument();
    expect(screen.queryByText("# Ergebnis")).not.toBeInTheDocument();

    await user.click(card);
    expect(screen.queryByTestId("attachment-doc-body")).not.toBeInTheDocument();
  });

  it("says honestly when the document is gone", async () => {
    fetchMock.mockResolvedValue({ ok: false, status: 404, text: () => Promise.resolve("") });
    const user = userEvent.setup({ delay: null });
    render(<ChatAttachmentTile att={{ path: DOC, name: "bericht.md", isImage: false }} />);
    await user.click(screen.getByTestId("attachment-doc"));
    await waitFor(() => expect(screen.getByTestId("attachment-doc-body")).toHaveTextContent("no longer available"));
  });

  it("leaves PDF and other files as a link in a new tab", () => {
    render(<ChatAttachmentTile att={{ path: DOC.replace(".md", ".pdf"), name: "studie.pdf", isImage: false }} />);
    expect(screen.getByTestId("attachment-card")).toHaveAttribute("target", "_blank");
    expect(screen.queryByTestId("attachment-doc")).not.toBeInTheDocument();
  });
});
