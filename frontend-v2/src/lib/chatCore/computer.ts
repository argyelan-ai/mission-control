/**
 * The Files and Computer menu of a chat with a computer of its own (ADR-121):
 * its files folder (`/workspace/files`), turning it off and the GitHub switch.
 * Every refusal carries a code of `docs/specs/chat-commands.md`.
 */
import { call, callBlob, Refused, Unreachable } from "./transport";

export interface PlaceFile {
  path: string;
  size: number;
  modified: string;
}

export interface PlaceFileList {
  files: PlaceFile[];
  truncated: boolean;
}

const chatPath = (chatId: string) => `/api/v1/chat-record/chats/${encodeURIComponent(chatId)}`;
const DOWNLOAD_TIMEOUT_MS = 120_000;

/** Where one file of the chat's own folder is read; every part of the path is
 *  encoded on its own (`a b/é#?.txt` stays two parts and loses nothing). */
export const placeFileUrl = (chatId: string, path: string): string =>
  `${chatPath(chatId)}/computer/files/${path.split("/").map(encodeURIComponent).join("/")}`;

const cleanList = (raw: unknown): PlaceFileList => {
  const body = (raw ?? {}) as { files?: unknown; truncated?: unknown };
  const files = (Array.isArray(body.files) ? body.files : []).flatMap((entry): PlaceFile[] => {
    const file = entry as { path?: unknown; size?: unknown; modified?: unknown } | null;
    if (!file || typeof file.path !== "string" || typeof file.modified !== "string" || typeof file.size !== "number") return [];
    return [{ path: file.path, size: file.size, modified: file.modified }];
  });
  return { files, truncated: body.truncated === true };
};

export const listPlaceFiles = (chatId: string, signal?: AbortSignal): Promise<PlaceFileList> =>
  call<unknown>(`${chatPath(chatId)}/computer/files`, { signal }).then(cleanList);

/** **Turn off now**: stops this chat's computer at once; files and chat stay. */
export const turnOffComputer = (chatId: string): Promise<void> =>
  call<unknown>(`${chatPath(chatId)}/computer/off`, { method: "POST" }).then(() => undefined);

/** The chat's GitHub access switch; changing it renews the computer at once. */
export const setGithubAccess = (chatId: string, on: boolean): Promise<{ on: boolean }> =>
  call<unknown>(`${chatPath(chatId)}/computer/github`, { method: "POST", body: JSON.stringify({ on }) }).then((raw) => {
    const answer = (raw ?? {}) as { on?: unknown };
    return { on: typeof answer.on === "boolean" ? answer.on : on };
  });

/** Saves one file of the folder under its own name (the last part of the path). */
export async function downloadPlaceFile(chatId: string, path: string): Promise<void> {
  const blob = await callBlob(placeFileUrl(chatId, path), {}, DOWNLOAD_TIMEOUT_MS);
  const url = URL.createObjectURL(blob);
  const name = path.slice(path.lastIndexOf("/") + 1);
  try {
    const a = document.createElement("a");
    a.href = url;
    a.download = name;
    document.body.appendChild(a);
    a.click();
    a.remove();
  } finally {
    URL.revokeObjectURL(url);
  }
}

const PICTURE_MIME: Record<string, string> = {
  png: "image/png",
  jpg: "image/jpeg",
  jpeg: "image/jpeg",
  gif: "image/gif",
  webp: "image/webp",
};

/** Only what a browser draws as a picture and nothing else; SVG and HTML are downloads. */
export function pictureMime(path: string): string | null {
  const name = path.slice(path.lastIndexOf("/") + 1);
  const dot = name.lastIndexOf(".");
  if (dot < 0) return null;
  return PICTURE_MIME[name.slice(dot + 1).toLowerCase()] ?? null;
}

/** Why a command of the computer was refused: the code of the answer, or none because it did not arrive. */
export const computerRefusal = (error: unknown): string =>
  error instanceof Refused ? error.reason : error instanceof Unreachable ? "no_connection" : "failed";
