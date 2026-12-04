"use client";

/**
 * GroupStatusLine - ONE truthful line above the group composer: dot +
 * text (+ optionally the running costs on the right). Counterpart to
 * `chat/StatusLine.tsx`, except it is fed from the group SSE channel instead
 * of the transcript tailer of a single agent.
 *
 * Design decision (not obvious): `connected` beats EVERY functional
 * status. The status arrives over the same stream that has just
 * dropped - so it is stale as soon as the connection is gone.
 * Better to say "status unknown" than to render a pretty lie.
 */
import { C, STATUS_TEXT } from "@/lib/colors";
import { useTranslations } from "next-intl";
import type { GroupStatus, GroupStreamState } from "@/lib/groupTypes";

interface GroupStatusLineProps {
  status: GroupStatus;
  state: GroupStreamState;
  connected: boolean;
  /** Cost cap of the group (USD) - null/undefined = no budget set. */
  budgetUsd?: number | null;
  /** Costs consumed so far (USD) - null/undefined = nothing measured yet. */
  spentUsd?: number | null;
}

/** From here the cost display turns to a warning colour: the budget stop only takes effect
 *  at the round boundary, so it can easily overshoot - the warning must
 *  therefore stand BEFORE the limit, not at it. */
const BUDGET_WARN_RATIO = 0.85;

export function GroupStatusLine({
  status,
  state,
  connected,
  budgetUsd,
  spentUsd,
}: GroupStatusLineProps) {
  const t = useTranslations("sessions.groups");

  let dotColor: string = C.textMuted;
  let textColor: string = C.textMuted;
  let label: string;
  let pulse = false;

  if (!connected) {
    dotColor = C.warning;
    textColor = STATUS_TEXT.warning;
    label = t("statusDisconnected");
  } else if (status === "waiting_gate") {
    dotColor = C.warning;
    textColor = STATUS_TEXT.warning;
    label = t("statusWaitingForYou");
    pulse = true;
  } else if (status === "paused") {
    dotColor = C.textMuted;
    textColor = C.textMuted;
    label = t("statusPaused");
  } else if (status === "done") {
    dotColor = C.textDim;
    textColor = C.textDim;
    label = t("statusDone");
  } else if (status === "failed") {
    // Without this branch a failed group would fall into the else case and
    // report "Ready" - exactly the kind of plausible untruth this
    // line is meant to prevent.
    dotColor = C.error;
    textColor = STATUS_TEXT.error;
    label = t("statusFailed");
  } else if (status === "running" && state.activeSpeaker) {
    dotColor = C.info;
    textColor = STATUS_TEXT.info;
    label = t("statusSynthesis", { name: state.activeSpeaker });
    pulse = true;
  } else if (status === "running" && state.pendingSpeakers.length > 0) {
    dotColor = C.info;
    textColor = STATUS_TEXT.info;
    label = t("statusWaitingFor", {
      round: state.roundNo ?? 0,
      max: state.maxRounds ?? 0,
      names: state.pendingSpeakers.join(", "),
    });
    pulse = true;
  } else if (status === "running") {
    dotColor = C.info;
    textColor = STATUS_TEXT.info;
    label = t("statusBetweenRounds", { round: state.roundNo ?? 0 });
  } else {
    label = t("statusIdle");
  }

  // Show costs only when we KNOW them. Without a measured value the line stays empty
  // instead of claiming "0.00" - that would be a statement, not a missing value.
  const hasCost = spentUsd !== null && spentUsd !== undefined;
  const hasBudget = budgetUsd !== null && budgetUsd !== undefined;
  const costValue = hasCost
    ? hasBudget
      ? `${spentUsd.toFixed(2)} / ${budgetUsd.toFixed(2)}`
      : spentUsd.toFixed(2)
    : null;
  const budgetTight =
    hasCost && hasBudget && budgetUsd > 0 && spentUsd / budgetUsd >= BUDGET_WARN_RATIO;

  return (
    // Left edge on the message column (px-4 md:px-5), so that the line reads as the
    // last line of the conversation and not as composer chrome.
    <div
      className="flex items-center gap-2 px-4 md:px-5 pb-1.5 text-[12px]"
      aria-live="polite"
    >
      <span className="relative inline-flex h-1.5 w-1.5 shrink-0">
        <span className="absolute inset-0 rounded-full" style={{ backgroundColor: dotColor }} />
        {pulse && (
          <span
            className="absolute inset-0 animate-ping rounded-full"
            style={{ backgroundColor: dotColor, opacity: 0.6 }}
          />
        )}
      </span>
      <span className="min-w-0 truncate" style={{ color: textColor }}>
        {label}
      </span>
      {costValue !== null && (
        <span
          className="ml-auto shrink-0 font-mono tabular-nums text-[11px]"
          style={{ color: budgetTight ? STATUS_TEXT.warning : C.textDim }}
        >
          {t("statusCost", { cost: costValue })}
        </span>
      )}
    </div>
  );
}
