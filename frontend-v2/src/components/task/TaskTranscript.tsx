"use client";

import { useState } from "react";
import { useLocale, useTranslations } from "next-intl";
import { useQuery } from "@tanstack/react-query";
import { Radio, Info } from "lucide-react";
import { api } from "@/lib/api";
import { timeAgo } from "@/lib/utils";
import type { TranscriptMessage as TranscriptMessageType } from "@/lib/types";
import { C, alpha } from "@/lib/colors";

/** Comment types with a catalog label (`tasks.transcript.type.<type>`). */
const COMMENT_TYPES_WITH_LABEL = new Set(["handoff", "blocker", "progress", "resolution", "feedback"]);

// ── Transcript Message ──────────────────────────────────────────────────────

function TranscriptMessage({ message }: { message: TranscriptMessageType }) {
  const locale = useLocale();
  const t = useTranslations("tasks.transcript");
  // "Agent" / "System" / "Live" are loanwords kept in both languages — shared keys.
  const tRoot = useTranslations();
  const [expanded, setExpanded] = useState(false);
  const isAgent = message.role === "agent";
  const content = message.content ?? "";
  // `chat_reply` = a reply from the agent's chat session: shown like a message.
  const typeLabel =
    message.comment_type && message.comment_type !== "message" && message.comment_type !== "chat_reply"
      ? COMMENT_TYPES_WITH_LABEL.has(message.comment_type)
        ? t(`type.${message.comment_type}`)
        : t("type.other")
      : null;

  return (
    <div
      className="rounded-lg p-2.5 text-xs"
      style={{
        backgroundColor: isAgent
          ? C.accentSubtle
          : alpha(C.overlay, 0.02),
        border: `1px solid ${isAgent ? C.borderAccent : C.border}`,
      }}
    >
      <div className="flex items-center gap-1.5 mb-1.5">
        <span
          className="text-[10px] font-semibold uppercase tracking-[0.06em]"
          style={{
            color: isAgent ? C.accent : C.textMuted,
          }}
        >
          {isAgent ? tRoot("tasks.detail.factAgent") : tRoot("chat.event.system")}
        </span>
        {typeLabel && (
          <span
            className="text-[10px] font-semibold px-1.5 py-0.5 rounded-sm"
            style={{ backgroundColor: C.accentSubtle, color: C.accent }}
          >
            {typeLabel}
          </span>
        )}
        {message.ts && (
          <span className="text-[10px]" style={{ color: C.textMuted }}>
            {timeAgo(message.ts, locale)}
          </span>
        )}
      </div>
      <pre
        className="whitespace-pre-wrap text-xs leading-relaxed break-words"
        style={{
          color: C.textPrimary,
          fontFamily: "var(--font-geist-mono, monospace)",
        }}
      >
        {content.length > 600 && !expanded ? (
          <>
            {content.slice(0, 600)}...
            <button
              onClick={() => setExpanded(true)}
              className="ml-1 underline cursor-pointer"
              style={{ color: C.accent }}
            >
              {t("more")}
            </button>
          </>
        ) : (
          content
        )}
      </pre>
    </div>
  );
}

// ── TaskTranscript ──────────────────────────────────────────────────────────

interface TaskTranscriptProps {
  taskId: string;
  isLive: boolean;
}

export function TaskTranscript({ taskId, isLive }: TaskTranscriptProps) {
  const t = useTranslations("tasks.transcript");
  const tRoot = useTranslations();
  const { data, isLoading } = useQuery({
    queryKey: ["task-transcript", taskId],
    queryFn: () => api.tasks.transcript(taskId, 30),
    refetchInterval: isLive ? 10_000 : false,
  });

  if (isLoading) {
    return (
      <div className="text-xs" style={{ color: C.textMuted }}>
        {t("loading")}
      </div>
    );
  }

  if (!data || data.transcript_mode === "unavailable") {
    return (
      <div className="text-xs" style={{ color: C.textMuted }}>
        {t("unavailable")}
      </div>
    );
  }

  const messages = data.messages ?? [];

  return (
    <div className="space-y-2">
      {/* Meta badge */}
      <div
        className="flex items-center gap-2 text-[10px] px-2.5 py-1.5 rounded-lg"
        style={{
          backgroundColor: "var(--color-bg-surface)",
          border: `1px solid ${C.border}`,
          color: C.textMuted,
        }}
      >
        {data.transcript_mode === "taskcomment" && isLive ? (
          <>
            <Radio size={10} style={{ color: C.online }} />
            <span style={{ color: C.online }}>{tRoot("browserLive.live")}</span>
          </>
        ) : data.transcript_mode === "reconstructed" ? (
          <>
            <Info size={10} />
            <span>
              {data.session_role
                ? t("lastSessionRole", { role: data.session_role })
                : t("lastSession")}
            </span>
          </>
        ) : (
          <span>{t("currentSession")}</span>
        )}
      </div>

      {/* Messages */}
      {messages.length === 0 ? (
        <div className="text-xs" style={{ color: C.textMuted }}>
          {t("empty")}
        </div>
      ) : (
        messages.map((msg, i) => (
          <TranscriptMessage key={i} message={msg} />
        ))
      )}
    </div>
  );
}
