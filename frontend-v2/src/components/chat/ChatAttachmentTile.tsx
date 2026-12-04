"use client";

/**
 * An attachment in the chat history — image as a real preview, everything else as a card.
 *
 * The file lies as an agent reference under `~/.mc/references/agent/<id>/…`;
 * the files root
 * "references" is browsable, so the frontend can fetch it via the
 * existing content endpoint (with a Bearer header, hence `useAuthBlob`).
 * There is deliberately NO delivery endpoint of its own for attachments — a second
 * route to the same bytes would be a second place where the permissions
 * would have to be right.
 *
 * Non-images deliberately get no preview: loading a video or a
 * 20 MB PDF in the history costs bandwidth for something nobody
 * asked for. The card shows the name and opens the file on click.
 *
 * The exception is text documents (`.md`, `.txt`): these are the reports that
 * agents "upload" in the group chat (short answer in the room, details in the
 * document). The card unfolds these on click directly in the history and renders
 * them as markdown — only then is it loaded, and only with a Bearer header like
 * the images.
 */
import { useState } from "react";
import { useTranslations } from "next-intl";
import { ChevronDown, ChevronRight, FileText, ImageOff } from "lucide-react";
import { api, getToken } from "@/lib/api";
import { useAuthBlob } from "@/hooks/useAuthBlob";
import { C } from "@/lib/colors";
import { MarkdownContent } from "./MarkdownContent";
import type { ParsedAttachmentRef } from "./attachments";

const READABLE_EXT = new Set(["md", "markdown", "txt"]);

/** May the attachment be unfolded and read directly in the chat? */
export function isReadableDocument(name: string): boolean {
  const dot = name.lastIndexOf(".");
  if (dot <= 0) return false;
  return READABLE_EXT.has(name.slice(dot + 1).toLowerCase());
}

/** Where the files endpoint finds the attachment.
 *
 *  The normal case is no calculation: the attachment endpoint returns `root` and
 *  `subpath` itself, and the composer passes them through — that is the
 *  storage's own statement, not a guess about it.
 *
 *  Only what comes from the TRANSCRIPT is back-calculated: there is
 *  only the absolute path the agent saw (there is nothing more
 *  in a CLI transcript, see `attachments.ts`). If the path
 *  is not in the references root, `null` is returned — then the tile loads
 *  nothing and claims nothing, instead of guessing an address. */
export function toFilesRef(
  att: Pick<ParsedAttachmentRef, "path" | "root" | "subpath">,
): { root: string; subpath: string } | null {
  if (att.root && att.subpath) return { root: att.root, subpath: att.subpath };
  const marker = "/.mc/references/";
  const at = att.path.indexOf(marker);
  if (at === -1) return null;
  const subpath = att.path.slice(at + marker.length);
  return subpath ? { root: "references", subpath } : null;
}

export function ChatAttachmentTile({ att }: { att: ParsedAttachmentRef }) {
  const t = useTranslations("sessions");
  const ref = toFilesRef(att);
  const url = ref ? api.files.contentUrl(ref.root, ref.subpath) : null;
  const { blobUrl, error } = useAuthBlob(att.isImage && url ? url : null);
  const [expanded, setExpanded] = useState(false);
  const [docText, setDocText] = useState<string | null>(null);
  const [docError, setDocError] = useState(false);

  const readable = !att.isImage && !!url && isReadableDocument(att.name);

  const toggleDoc = async () => {
    const next = !expanded;
    setExpanded(next);
    if (!next || docText !== null || docError) return;
    try {
      const res = await fetch(url!, { headers: { Authorization: `Bearer ${getToken()}` } });
      if (!res.ok) {
        setDocError(true);
        return;
      }
      setDocText(await res.text());
    } catch {
      setDocError(true);
    }
  };

  if (readable) {
    const Chevron = expanded ? ChevronDown : ChevronRight;
    return (
      <div className="basis-full min-w-0">
        <button
          type="button"
          data-testid="attachment-doc"
          aria-expanded={expanded}
          onClick={toggleDoc}
          className="inline-flex items-center gap-2 px-2.5 py-1.5 rounded-lg max-w-full cursor-pointer"
          style={{ backgroundColor: C.bgHover, border: `1px solid ${C.border}` }}
        >
          <FileText size={14} className="shrink-0" style={{ color: C.textMuted }} />
          <span className="text-[12px] truncate min-w-0" style={{ color: C.textPrimary }}>
            {att.name}
          </span>
          <Chevron size={14} className="shrink-0" style={{ color: C.textMuted }} />
        </button>
        {expanded && (docText !== null || docError) && (
          <div
            data-testid="attachment-doc-body"
            className="mt-2 px-3 py-2 rounded-lg overflow-x-auto"
            style={{ backgroundColor: C.bgHover, border: `1px solid ${C.border}` }}
          >
            {docError ? (
              <span className="text-[12px]" style={{ color: C.textMuted }}>
                {t("attachmentUnavailable")}
              </span>
            ) : (
              <MarkdownContent content={docText ?? ""} />
            )}
          </div>
        )}
      </div>
    );
  }

  if (att.isImage && blobUrl) {
    return (
      <button
        type="button"
        data-testid="attachment-image"
        onClick={() => setExpanded((v) => !v)}
        aria-label={
          expanded
            ? t("attachmentCollapseImage", { name: att.name })
            : t("attachmentExpandImage", { name: att.name })
        }
        className="block rounded-lg overflow-hidden cursor-pointer"
        style={{ border: `1px solid ${C.border}` }}
      >
        {/* eslint-disable-next-line @next/next/no-img-element -- blob: URL, not a
            candidate for Next's image optimisation */}
        <img
          src={blobUrl}
          alt={att.name}
          className="block object-contain"
          style={{ maxHeight: expanded ? 480 : 160, maxWidth: "100%" }}
        />
      </button>
    );
  }

  // An image that could not be loaded: say so honestly instead of showing an empty
  // frame. Usually the agent was deleted together with its references.
  const Icon = att.isImage && error ? ImageOff : FileText;
  const hint = att.isImage && error ? t("attachmentUnavailable") : null;

  return (
    <a
      data-testid="attachment-card"
      href={url ?? undefined}
      target="_blank"
      rel="noreferrer"
      className="inline-flex items-center gap-2 px-2.5 py-1.5 rounded-lg max-w-full"
      style={{ backgroundColor: C.bgHover, border: `1px solid ${C.border}` }}
    >
      <Icon size={14} className="shrink-0" style={{ color: C.textMuted }} />
      <span className="text-[12px] truncate min-w-0" style={{ color: C.textPrimary }}>
        {att.name}
      </span>
      {hint && (
        <span className="text-[11px] shrink-0" style={{ color: C.textMuted }}>
          {hint}
        </span>
      )}
    </a>
  );
}
