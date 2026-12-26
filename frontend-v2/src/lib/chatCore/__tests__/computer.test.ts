import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { Refused, Unreachable } from "../transport";
import {
  computerRefusal,
  downloadPlaceFile,
  listPlaceFiles,
  pictureMime,
  placeFileUrl,
  setGithubAccess,
  turnOffComputer,
} from "../computer";

type Reply = { status?: number; body?: unknown };
type Seen = { url: string; method: string; body?: string; auth?: string };

let seen: Seen[];
let answer: (url: string, init?: RequestInit) => Reply;
const saved = globalThis.fetch;

const toResponse = ({ status = 200, body = "" }: Reply): Response =>
  ({
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers(),
    text: async () => (typeof body === "string" ? body : JSON.stringify(body)),
    blob: async () => new Blob([typeof body === "string" ? body : JSON.stringify(body)]),
  }) as unknown as Response;

const pathOf = (url: string) => new URL(url, "http://local").pathname;

beforeEach(() => {
  seen = [];
  window.localStorage.clear();
  window.localStorage.setItem("mc_auth_token", "tok");
  answer = () => ({ body: {} });
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const headers = init?.headers as Record<string, string> | undefined;
      seen.push({ url, method: init?.method ?? "GET", body: typeof init?.body === "string" ? init.body : undefined, auth: headers?.Authorization });
      return toResponse(answer(url, init));
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  globalThis.fetch = saved;
  vi.restoreAllMocks();
});

describe("computer routes", () => {
  it("encodes every part of a file path and never loses a character", () => {
    expect(placeFileUrl("c 1", "a b/é#?.txt")).toBe(
      "/api/v1/chat-record/chats/c%201/computer/files/a%20b/%C3%A9%23%3F.txt",
    );
  });

  it("lists the files of the chat's own folder as the server sends them, with the token", async () => {
    answer = () => ({
      body: {
        files: [
          { path: "notes.txt", size: 12, modified: "2026-12-26T10:00:00+00:00" },
          { path: "gone", size: "x" },
          null,
        ],
        truncated: true,
      },
    });
    const list = await listPlaceFiles("c1");
    expect(list).toEqual({ files: [{ path: "notes.txt", size: 12, modified: "2026-12-26T10:00:00+00:00" }], truncated: true });
    expect(seen[0]).toMatchObject({ method: "GET", auth: "Bearer tok" });
    expect(pathOf(seen[0].url)).toBe("/api/v1/chat-record/chats/c1/computer/files");
  });

  it("turns the computer off and changes the GitHub switch", async () => {
    answer = (_url, init) => ({ body: init?.body ? { on: true } : {} });
    await turnOffComputer("c1");
    expect(seen[0]).toMatchObject({ method: "POST", body: undefined });
    expect(pathOf(seen[0].url)).toBe("/api/v1/chat-record/chats/c1/computer/off");

    const result = await setGithubAccess("c1", true);
    expect(result).toEqual({ on: true });
    expect(seen[1]).toMatchObject({ method: "POST", body: JSON.stringify({ on: true }) });
    expect(pathOf(seen[1].url)).toBe("/api/v1/chat-record/chats/c1/computer/github");
  });

  it("downloads a file under its own name, with the token in the header", async () => {
    const made: string[] = [];
    const revoked: string[] = [];
    vi.spyOn(URL, "createObjectURL").mockReturnValue("blob:file");
    vi.spyOn(URL, "revokeObjectURL").mockImplementation((url) => void revoked.push(String(url)));
    let download = "";
    let href = "";
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(function (this: HTMLAnchorElement) {
      download = this.download;
      href = this.href;
    });
    answer = () => ({ body: "hello" });
    await downloadPlaceFile("c1", "a b/é#?.txt");
    expect(seen[0].auth).toBe("Bearer tok");
    expect(pathOf(seen[0].url)).toBe("/api/v1/chat-record/chats/c1/computer/files/a%20b/%C3%A9%23%3F.txt");
    expect(download).toBe("é#?.txt");
    expect(href).toBe("blob:file");
    expect(made).toEqual([]);
    expect(revoked).toEqual(["blob:file"]);
  });

  it("names the refusal and the missing connection as codes the view translates", async () => {
    answer = () => ({ status: 404, body: { detail: { reason: "file_unknown" } } });
    await expect(listPlaceFiles("c1")).rejects.toMatchObject({ status: 404, reason: "file_unknown" });
    try {
      await listPlaceFiles("c1");
    } catch (e) {
      expect(e).toBeInstanceOf(Refused);
      expect(computerRefusal(e)).toBe("file_unknown");
    }
    answer = () => ({ status: 503, body: "" });
    try {
      await listPlaceFiles("c1");
    } catch (e) {
      expect(e).toBeInstanceOf(Unreachable);
      expect(computerRefusal(e)).toBe("no_connection");
    }
    vi.stubGlobal("fetch", vi.fn(async () => {
      throw new TypeError("offline");
    }));
    try {
      await listPlaceFiles("c1");
    } catch (e) {
      expect(e).toBeInstanceOf(Unreachable);
      expect(computerRefusal(e)).toBe("no_connection");
    }
  });

  it("shows only png, jpeg, gif and webp as a picture — never svg or html", () => {
    expect(pictureMime("pics/shot.png")).toBe("image/png");
    expect(pictureMime("a.JPG")).toBe("image/jpeg");
    expect(pictureMime("b.jpeg")).toBe("image/jpeg");
    expect(pictureMime("c.gif")).toBe("image/gif");
    expect(pictureMime("d.webp")).toBe("image/webp");
    expect(pictureMime("diagram.svg")).toBeNull();
    expect(pictureMime("page.html")).toBeNull();
    expect(pictureMime("noext")).toBeNull();
  });
});
