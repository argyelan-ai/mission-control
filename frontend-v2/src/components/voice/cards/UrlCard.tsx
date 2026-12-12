"use client";

import { Globe, ArrowUpRight } from "lucide-react";
import type { UrlCardData } from "./types";
import { CardShell } from "./CardShell";

/**
 * Parse a card URL. Only `https:` URLs with a host are linkable. The host is
 * always taken from the URL itself (WHATWG parser, so IDNs come out as
 * punycode), never from the sender's `domain` field, which could claim a
 * different site than the link really opens.
 */
function parseCardUrl(raw: string): { host: string | null; linkable: boolean } {
  try {
    const u = new URL(raw);
    const host = u.hostname || null;
    return { host, linkable: u.protocol === "https:" && host !== null };
  } catch {
    return { host: null, linkable: false };
  }
}

/**
 * UrlCard — external link surfaced by Jarvis.
 *
 * - No third-party image is ever loaded (no favicon service): MC never
 *   fetches foreign images, so the icon is a neutral globe.
 * - Only `https:` opens, in a new tab with `noopener noreferrer`. Anything
 *   else (http, javascript:, data:, garbage) renders as plain text with the
 *   host only — no anchor, no href. The backend rejects such cards already
 *   (POST /voice/display); this is the defensive second layer.
 */
export function UrlCard({
  data,
  title,
  onClose,
}: {
  data: UrlCardData;
  title?: string | null;
  onClose: () => void;
}) {
  const { host, linkable } = parseCardUrl(data.url);
  const displayTitle = title || host || data.url;
  // Without a title the host already is the headline; do not repeat it.
  const hostLine = title ? host : null;

  const body = (
    <div className="min-w-0 flex-1">
      <div
        className="text-[11px] font-medium leading-snug truncate"
        style={{ color: "var(--color-text-primary)" }}
      >
        {displayTitle}
      </div>
      {hostLine && (
        <div
          className="text-[10px] mt-0.5 truncate"
          style={{ color: "var(--color-text-muted)" }}
        >
          {hostLine}
        </div>
      )}
    </div>
  );

  return (
    <CardShell
      onClose={onClose}
      icon={
        <Globe
          size={13}
          aria-hidden="true"
          style={{ color: "var(--color-text-secondary)" }}
        />
      }
      kind="url"
    >
      {linkable ? (
        <a
          href={data.url}
          target="_blank"
          rel="noopener noreferrer"
          className="flex items-start gap-1.5 group min-w-0 flex-1"
        >
          {body}
          <ArrowUpRight
            size={11}
            aria-hidden="true"
            className="mt-0.5 opacity-50 group-hover:opacity-100 shrink-0"
            style={{ color: "var(--color-text-secondary)" }}
          />
        </a>
      ) : (
        <div className="flex items-start gap-1.5 min-w-0 flex-1">{body}</div>
      )}
    </CardShell>
  );
}
