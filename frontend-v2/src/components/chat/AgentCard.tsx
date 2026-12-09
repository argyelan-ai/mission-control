"use client";

/**
 * A delegated job in the history - with its own log inside.
 *
 * Since the helper row (N1) a quiet ROW in its expanded list,
 * no longer a card of its own: state dot, name, job, duration. The state
 * comes from `helpers.ts` (observed, never from "has a result").
 *
 * Previously a subagent job in the chat was only a tool row without
 * content, because its conversation is not in the main stream at all: Claude Code
 * writes it to a file of its own (measured live 2026-08-22 - 0 lines with
 * `isSidechain: true` in the main stream, but 679 subagent files on
 * disk). This card fetches it from there, but only on expanding.
 *
 * The card works COMPLETELY without a profile: in just under half
 * the cases the run cannot be reliably matched to a call (see
 * `agentRuns.ts`). Then it shows what is in the call itself, and omits
 * the expand button - instead of offering someone else's history.
 */

import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { ChevronRight } from "lucide-react";
import { useLocale, useTranslations } from "next-intl";
import { C, STATUS_TEXT } from "@/lib/colors";
import { formatDuration } from "@/lib/taskDetail/format";
import { helperElapsedSeconds, type HelperState, type HelperView } from "./helpers";
import { api } from "@/lib/api";
import type { ChatEvent, SubagentRun, ToolEvent } from "@/lib/chatTypes";
import { ChatMessage } from "./ChatMessage";
import { ToolRow } from "./ToolRow";
import { ThinkingRow } from "./ThinkingRow";
import { CommandRow } from "./CommandRow";

const DESC_MAX = 90;

function str(value: unknown): string | null {
  return typeof value === "string" && value.trim() ? value : null;
}

function short(text: string): string {
  const line = text.split("\n")[0]?.trim() ?? "";
  return line.length > DESC_MAX ? `${line.slice(0, DESC_MAX)}…` : line;
}

/** A child event with the same rows as the main history. */
function renderChild(ev: ChatEvent) {
  switch (ev.kind) {
    case "message":
      return <ChatMessage key={ev.uuid} ev={ev} />;
    case "tool":
      return <ToolRow key={ev.toolUseId ?? ev.uuid} ev={ev} detailLevel="normal" />;
    case "thinking":
      return <ThinkingRow key={ev.uuid} ev={ev} detailLevel="normal" />;
    case "command":
      return <CommandRow key={ev.uuid} ev={ev} detailLevel="normal" />;
    default:
      return null;
  }
}

/** The state dot: "working" is info (active work), "failed" is
 *  a warning (a helper, not the turn), "done" is not news
 *  and stays neutral - so at most one status colour appears per list,
 *  unless one is working AND one failed. */
export const HELPER_DOT: Record<HelperState, string> = {
  working: STATUS_TEXT.info,
  done: C.textMuted,
  failed: STATUS_TEXT.warning,
  unknown: C.textMuted,
};

const STATE_KEY: Record<HelperState, string> = {
  working: "helperLine.stateWorking",
  done: "helperLine.stateDone",
  failed: "helperLine.stateFailed",
  unknown: "helperLine.stateUnknown",
};

export function AgentCard({
  ev,
  run,
  agentId,
  helper,
  now,
}: {
  ev: ToolEvent;
  run?: SubagentRun;
  agentId: string;
  /** State and duration of this helper (from `collectHelpers`). */
  helper: HelperView;
  /** Clock of the row above - so that all rows show the same time. */
  now?: Date;
}) {
  const t = useTranslations("sessions");
  const locale = useLocale();
  const [expanded, setExpanded] = useState(false);

  const detail = (ev.detail ?? {}) as Record<string, unknown>;
  /* From the profile, otherwise from the call. `ev.title` is left out -
     it already carries "Agent: " in its text, which would double it. */
  // omp: one call, several helpers - its job text belongs to none of them
  // alone, hence the role there instead of a borrowed text.
  const job = ev.name === "task" ? helper.agent : run?.description ?? str(detail.description);
  /* What comes first is what distinguishes the helper: its own name, otherwise its
     job. The type ("general-purpose") is the same for almost all of them
     and says nothing - it appears only if nothing else is there. */
  const ownName = helper.name ?? run?.name ?? str(detail.name);
  const name =
    ownName ?? job ?? run?.agentType ?? str(detail.subagent_type) ?? helper.agent
    ?? t("agentCardFallbackName");
  const description = ownName ? job : null;
  const seconds = helperElapsedSeconds(helper, now);
  // K17: durations only from 1 min, always in the duration form.
  const duration = seconds != null && seconds >= 60 ? formatDuration(seconds, locale) : null;

  const history = useQuery({
    queryKey: ["subagent-history", agentId, run?.runId],
    queryFn: () => api.chat.subagentHistory(agentId, run!.runId),
    enabled: expanded && !!run,
  });
  const events = history.data?.events ?? [];

  const head = (
    <>
      <span
        aria-hidden="true"
        className="shrink-0 w-1.5 h-1.5 rounded-full"
        style={{ background: HELPER_DOT[helper.state] }}
      />
      <span
        className={description ? "text-sm shrink-0 truncate max-w-1/2" : "text-sm truncate min-w-0"}
        style={{ color: C.textSecondary }}
      >
        {description ? name : short(name)}
      </span>
      {description && (
        <span className="text-xs truncate min-w-0" style={{ color: C.textMuted }}>
          {short(description)}
        </span>
      )}
      <span className="ml-auto flex items-center gap-2 shrink-0 text-xs tabular-nums" style={{ color: C.textMuted }}>
        {duration && <span data-testid="helper-duration">{duration}</span>}
        <span data-testid="helper-state">{t(STATE_KEY[helper.state])}</span>
      </span>
    </>
  );

  return (
    <div className="w-full" data-testid="helper-row">
      {run ? (
        <button
          type="button"
          data-testid="agent-card-toggle"
          onClick={() => setExpanded((v) => !v)}
          aria-expanded={expanded}
          aria-label={expanded ? t("agentCardCollapse") : t("agentCardExpand")}
          className="w-full flex items-center gap-2 px-2 min-h-[44px] md:min-h-[34px] text-left bg-transparent border-0 cursor-pointer"
        >
          {head}
          <ChevronRight
            size={13}
            className="shrink-0 transition-transform duration-150"
            style={{ color: C.textMuted, transform: expanded ? "rotate(90deg)" : undefined }}
            aria-hidden="true"
          />
        </button>
      ) : (
        /* No reliably matched run -> no expanding. Better sparse than
           offering the log of someone else's job. */
        <div
          data-testid="agent-card-static"
          className="w-full flex items-center gap-2 px-2 min-h-[44px] md:min-h-[34px]"
        >
          {head}
        </div>
      )}

      {expanded && run && (
        <div className="ml-3.5 pl-1" style={{ borderLeft: `1px solid ${C.border}` }}>
          {history.isLoading && (
            <p className="px-3 py-2 text-xs" style={{ color: C.textMuted }}>
              {t("agentCardLoading")}
            </p>
          )}
          {history.isError && (
            <p className="px-3 py-2 text-xs" style={{ color: C.textMuted }}>
              {t("agentCardNoTranscript")}
            </p>
          )}
          {events.map(renderChild)}
        </div>
      )}
    </div>
  );
}
