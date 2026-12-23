"use client";

/** A small preview of an attached picture; the plain tile where there is none. */
import { createContext, useContext, useEffect, useState } from "react";
import { IconFile } from "@tabler/icons-react";
import { useAuthBlob } from "@/hooks/useAuthBlob";
import { attachmentUrl } from "@/lib/chatCore/transport";
import type { SentAttachment } from "@/lib/chatCore/types";

/** Kinds a browser draws as a picture and nothing else (an SVG can carry code). */
const DRAWN = new Set(["image/png", "image/jpeg", "image/webp", "image/gif"]);
export const isPicture = (mime: string | null | undefined): boolean => DRAWN.has(mime ?? "");

/** Files that were attached on this page: shown without asking the server, which
 *  gives a file only once a message of the chat names it. */
const own = new Map<string, File>();
export const remember = (id: string, file: File) => void own.set(id, file);

/** The chat whose files are shown. */
export const ChatId = createContext("");

const TILE = "size-16 shrink-0 rounded-md bg-ui-muted object-cover";

const NameTile = ({ name }: { name: string }) => (
  <span className="flex max-w-full items-center gap-1.5 rounded-md bg-ui-card px-2 py-1 text-xs">
    <IconFile aria-hidden className="size-3.5 shrink-0" stroke={1.75} />
    <span className="truncate">{name}</span>
  </span>
);

/** A file still on this device. */
export function LocalPicture({ file, name, className = "size-8 shrink-0 rounded-sm object-cover" }: { file: File; name?: string; className?: string }) {
  const [url, setUrl] = useState<string | null>(null);
  useEffect(() => {
    const next = URL.createObjectURL(file);
    setUrl(next);
    return () => URL.revokeObjectURL(next);
  }, [file]);
  // eslint-disable-next-line @next/next/no-img-element
  return url ? <img src={url} alt={name ?? ""} title={name} className={className} /> : <span className={className} />;
}

export function SentFile({ file }: { file: SentAttachment }) {
  const chatId = useContext(ChatId);
  const picture = isPicture(file.mime);
  const mine = own.get(file.id);
  const { blobUrl, error } = useAuthBlob(picture && chatId && !mine ? attachmentUrl(chatId, file.id) : null, file.mime ?? undefined);
  if (picture && mine) return <LocalPicture file={mine} name={file.name} className={TILE} />;
  if (!picture || error) return <NameTile name={file.name} />;
  // The place is kept while it loads: nothing below it moves.
  // eslint-disable-next-line @next/next/no-img-element
  return blobUrl ? <img src={blobUrl} alt={file.name} title={file.name} className={TILE} /> : <span className={TILE} role="img" aria-label={file.name} />;
}
