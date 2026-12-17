"use client";

import { memo, useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Brain } from "lucide-react";
import { C } from "@/lib/colors";
import type { ThinkingEvent } from "@/lib/chatTypes";
import { formatElapsed } from "./thinkingFormat";
import type { DetailLevel } from "./chatOptions";

/**
 * Collapsed-by-default row for extended-thinking blocks — quieter than a
 * message or tool row since it's the agent's internal reasoning, not
 * output. Click reveals the full text, same expand interaction as ToolRow.
 *
 * A FINISHED thought (the live one is `LiveThinkingRow`): "Thought", plus
 * how long it took when the harness recorded it ("Thought · 1:45").
 */
export const ThinkingRow = memo(function ThinkingRow({
  ev,
  detailLevel = "normal",
}: {
  ev: ThinkingEvent;
  detailLevel?: DetailLevel;
}) {
  const t = useTranslations("sessions");
  const [expanded, setExpanded] = useState(detailLevel === "verbose");
  // See ToolRow.tsx: useState's initial value is read once, so a mounted
  // row never reacted to detailLevel changing under it. Re-sync on every
  // detailLevel change; manual clicks in between are untouched (I-3).
  useEffect(() => {
    setExpanded(detailLevel === "verbose");
  }, [detailLevel]);

  return (
    <div className="w-full px-4">
      <button
        type="button"
        onClick={() => setExpanded((v) => !v)}
        aria-expanded={expanded}
        className="w-full min-h-11 flex items-center gap-2 text-left bg-transparent border-0 p-0 cursor-pointer"
      >
        {/* textDim (#666) is a decoration tone — 3.5:1 on this background. The
            quiet register here comes from italics and the collapsed row, not
            from dropping the label under AA. */}
        {/* 16 px icon slot like ToolRow: one text edge for every row (K9). */}
        <span className="w-4 shrink-0 flex justify-center" aria-hidden="true">
          <Brain size={13} style={{ color: C.textDim }} />
        </span>
        <span className="text-[13px] italic" style={{ color: C.textMuted }}>
          {t("thinkingDone")}
          {/* Under one second a clock reads "0:00" — no duration at all
              says it better (user test 21.11.2026, K3). */}
          {typeof ev.durationMs === "number" && ev.durationMs >= 1000 && (
            <span className="not-italic tabular-nums"> · {formatElapsed(ev.durationMs)}</span>
          )}
        </span>
      </button>

      {expanded && (
        <pre
          className="mb-2 ml-6 max-h-[320px] overflow-auto whitespace-pre-wrap break-words text-[13px] italic leading-relaxed font-sans p-2 rounded-sm scroll-quiet"
          style={{ background: "var(--color-bg-elevated)", color: C.textMuted, border: `1px solid ${C.border}` }}
        >
          {ev.text}
        </pre>
      )}
    </div>
  );
});
