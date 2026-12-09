"use client";

/**
 * ActivityHistoryPanel
 * Slide-in side panel for full activity history.
 */

import { motion } from "framer-motion";
import { X } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { useLocale, useTranslations } from "next-intl";
import { useServerText } from "@/lib/serverText";
import { api } from "@/lib/api";
import { TECHNICAL_EVENT_TYPES, isOperatorEvent } from "@/lib/operatorEvents";
import { useAppStore } from "@/lib/store";
import { useBodyScrollLock } from "@/hooks/useBodyScrollLock";
import type { ActivityEvent } from "@/lib/types";
import { timeAgo } from "@/lib/utils";
import { C, alpha } from "./colors";
import { useEscapeKey } from "@/hooks/useEscapeKey";

export function ActivityHistoryPanel({ onClose }: { onClose: () => void }) {
  const t = useTranslations("home");
  const serverText = useServerText();
  const locale = useLocale();
  const { activeBoardId } = useAppStore();
  const { data: allEvents = [] } = useQuery({
    queryKey: ["activity", "full-history"],
    queryFn: () =>
      api.activity.list({ board_id: activeBoardId ?? undefined, limit: 100, exclude_event_type: [...TECHNICAL_EVENT_TYPES] }),
    refetchInterval: 15_000,
  });
  // Home's history leaves plumbing events out, like the compact stream.
  const events = allEvents.filter(isOperatorEvent);

  // M-wave overlay rules: scroll lock + Esc closes.
  useBodyScrollLock(true);
  useEscapeKey(onClose);

  return (
    <motion.div
      initial={{ opacity: 0 }}
      animate={{ opacity: 1 }}
      exit={{ opacity: 0 }}
      transition={{ duration: 0.15 }}
      className="fixed inset-0 z-50 flex items-start justify-end p-4 pt-16"
      onClick={(e) => { if (e.target === e.currentTarget) onClose(); }}
    >
      <div
        className="absolute inset-0"
        style={{ backgroundColor: alpha(C.scrim, 0.5) }}
        onClick={onClose}
      />

      <motion.div
        initial={{ opacity: 0, x: 40 }}
        animate={{ opacity: 1, x: 0 }}
        exit={{ opacity: 0, x: 40 }}
        transition={{ duration: 0.25, ease: [0.16, 1, 0.3, 1] }}
        className="relative w-full max-w-md h-[80vh] rounded-2xl overflow-hidden flex flex-col"
        style={{
          background: C.bgElevated,
          border: `1px solid var(--color-border)`,
          boxShadow: `0 25px 80px ${alpha(C.shadow, 0.6)}`,
        }}
      >
        <div className="absolute top-0 left-0 right-0 h-px" style={{ background: "linear-gradient(90deg, transparent, var(--color-bg-hover), transparent)" }} />

        <div className="flex items-center justify-between px-5 py-3.5 shrink-0" style={{ borderBottom: `1px solid ${C.border}` }}>
          <span className="text-sm font-semibold" style={{ color: C.textPrimary }}>{t("activityHistoryTitle")}</span>
          <button onClick={onClose} aria-label={t("close")} className="cursor-pointer hover:opacity-80 transition-opacity" style={{ color: C.textMuted }}>
            <X size={16} />
          </button>
        </div>

        <div className="flex-1 overflow-y-auto p-4">
          {events.length === 0 ? (
            <div className="flex items-center justify-center h-full">
              <span className="text-sm" style={{ color: C.textMuted }}>{t("noActivity")}</span>
            </div>
          ) : (
            <div className="flex flex-col gap-2">
              {events.map((event: ActivityEvent) => {
                const isError = event.event_type?.includes("fail") || event.event_type?.includes("error");
                const isSuccess = event.event_type?.includes("done") || event.event_type?.includes("complete") || event.event_type?.includes("approved");
                const dotColor = isError ? C.error : isSuccess ? C.online : C.textMuted;

                return (
                  <div
                    key={event.id}
                    className="flex items-start gap-3 px-3 py-2.5 rounded-lg transition-colors"
                    style={{ backgroundColor: "var(--color-bg-surface)" }}
                    onMouseEnter={(e) => (e.currentTarget.style.backgroundColor = "var(--color-bg-elevated)")}
                    onMouseLeave={(e) => (e.currentTarget.style.backgroundColor = "var(--color-bg-surface)")}
                  >
                    <span
                      className="w-2 h-2 rounded-full shrink-0 mt-1.5"
                      style={{ backgroundColor: dotColor, boxShadow: isSuccess || isError ? `0 0 6px ${alpha(dotColor, 0.27)}` : "none" }}
                    />
                    <div className="flex-1 min-w-0">
                      <div className="text-[12px] leading-relaxed" style={{ color: C.textPrimary }}>{serverText(event.detail, event.title)}</div>
                      <div className="flex items-center gap-2 mt-0.5">
                        <span className="text-[10px]" style={{ color: C.textMuted }}>{timeAgo(event.created_at, locale)}</span>
                        {event.severity && event.severity !== "info" && (
                          <span
                            className="text-[10px] font-mono font-medium px-1.5 py-0.5 rounded-sm uppercase"
                            style={{
                              color: event.severity === "error" ? C.error : event.severity === "warning" ? C.warning : C.textMuted,
                              backgroundColor: event.severity === "error" ? alpha(C.error, 0.08) : event.severity === "warning" ? alpha(C.warning, 0.08) : "transparent",
                            }}
                          >
                            {event.severity}
                          </span>
                        )}
                      </div>
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </motion.div>
    </motion.div>
  );
}
