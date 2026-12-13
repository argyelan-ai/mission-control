"use client";

import { Users } from "lucide-react";
import { C } from "@/lib/colors";
import type { MessageEvent } from "@/lib/chatTypes";
import { ClampedContent } from "./ClampedContent";

/**
 * A line "from outside" without a known origin: plain text with the
 * sender's name. The `text` entry of `chat.card` (ADR-113); moved here
 * unchanged from `ChatMessage`.
 */
export function TeammateTextRow({ ev }: { ev: MessageEvent }) {
  return (
    <div className="w-full px-4 md:px-5 py-1.5">
      <div
        data-testid="teammate-row"
        className="flex items-start gap-2 px-3 py-2 rounded-lg text-[13px] leading-[1.5]"
        style={{ background: C.bgHover, border: `1px solid ${C.borderSubtle}` }}
      >
        <Users size={13} className="mt-0.5 shrink-0" style={{ color: C.textMuted }} aria-hidden="true" />
        <div className="min-w-0">
          {ev.teammate && (
            <span className="font-mono text-[11px] mr-2" style={{ color: C.textMuted }}>
              {ev.teammate}
            </span>
          )}
          {/* The text used to sit in a bare <span>, and globals.css
              has no global wrap rule. Measured in Chromium at 390px:
              a truly unbreakable word (122 characters without
              punctuation) becomes 947.9px wide and gives the PAGE a
              horizontal scrollbar; multi-line payloads collapse to
              one line. The most common JSON does wrap on its
              commas by itself in Chromium - but feedback is
              arbitrary text, and since bundled blocks arrive
              individually, multi-line payloads are the normal case. */}
          <ClampedContent
            text={ev.text}
            testId="teammate-text"
            className="break-words whitespace-pre-wrap"
            style={{ color: C.textSecondary }}
          >
            {ev.text}
          </ClampedContent>
        </div>
      </div>
    </div>
  );
}
