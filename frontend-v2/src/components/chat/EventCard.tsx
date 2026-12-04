"use client";

/**
 * EventCard — a line "from outside" as a collapsed card.
 *
 * Task, hint, delivered message, reply from a teammate,
 * message from the harness: until 04.09.2026 these all looked the same (person
 * icon, file name, ten lines of raw text) and could not be told
 * apart in the history. Collapsed, the card says at a glance WHAT
 * it is (motif + word) and WHAT it is about (title, otherwise sender); the text
 * only comes on click — as with the tool group.
 *
 * Signal doctrine: blue here is origin ("from Mission Control"), not
 * emphasis. The frame stays neutral; only motif and word carry the colour.
 */
import { useState } from "react";
import { useTranslations } from "next-intl";
import { ChevronRight } from "lucide-react";

import { C, STATUS_TEXT } from "@/lib/colors";
import type { MessageEvent, MessageSource } from "@/lib/chatTypes";
import { ClampedContent } from "./ClampedContent";
import { Motif, motifForSource } from "./Motif";

const MOTIF_SIZE = 22;

interface EventCardProps {
  ev: MessageEvent;
  /** Passed separately so that the caller demonstrably has the origin
   *  (`ev.source` is optional; without it the plain row remains). */
  source: MessageSource;
  live: boolean;
}

export function EventCard({ ev, source, live }: EventCardProps) {
  const t = useTranslations("chat.event");
  const [expanded, setExpanded] = useState(false);
  const { kind, title } = source;

  // A teammate speaks for themselves; everything else comes via MC.
  const origin = kind === "teammate" ? ev.teammate ?? null : t("fromMc");
  // Second column: the task title, otherwise the sender (file name). For a
  // teammate the name is already shown as the origin — don't show it twice.
  const detail = title ?? (kind === "teammate" ? null : ev.teammate ?? null);

  return (
    <div className="w-full px-4 md:px-5 py-1" data-testid="event-card" data-kind={kind} data-live={live}>
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
        className="group flex w-full items-center gap-2.5 rounded-lg px-2.5 text-left min-h-[44px] md:min-h-[34px] cursor-pointer transition-colors"
        style={{
          background: expanded ? C.bgElevated : "transparent",
          border: `1px solid ${C.border}`,
        }}
      >
        <Motif kind={motifForSource(kind)} live={live} size={MOTIF_SIZE} className="shrink-0" />
        <span className="flex min-w-0 flex-1 items-baseline gap-1.5 text-[13px]">
          <span className="shrink-0 font-medium" style={{ color: STATUS_TEXT.info }}>
            {t(kind === "task" && source.redispatch ? "correction" : kind)}
          </span>
          {origin && (
            <span className="shrink-0" style={{ color: C.textMuted }}>
              · {origin}
            </span>
          )}
          {detail && (
            <span className="min-w-0 truncate" style={{ color: C.textSecondary }}>
              · {detail}
            </span>
          )}
          <span className="sr-only">{expanded ? t("collapse") : t("expand")}</span>
        </span>
        <ChevronRight
          size={13}
          className="shrink-0 transition-transform duration-150"
          style={{ color: C.textMuted, transform: expanded ? "rotate(90deg)" : undefined }}
          aria-hidden="true"
        />
      </button>

      {expanded && (
        <div className="mt-1 ml-3.5 pl-3 py-1" style={{ borderLeft: `1px solid ${C.border}` }}>
          <ClampedContent
            text={ev.text}
            testId="teammate-text"
            className="break-words whitespace-pre-wrap text-[13px] leading-[1.5]"
            style={{ color: C.textSecondary }}
          >
            {ev.text}
          </ClampedContent>
        </div>
      )}
    </div>
  );
}
