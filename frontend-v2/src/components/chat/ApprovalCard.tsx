"use client";

/**
 * ApprovalCard — renders a permission_prompt's ChatPrompt: who waits, the
 * question, one button per option, plus a quiet escape hatch to the raw
 * terminal for anyone who doesn't trust the paraphrase.
 *
 * Look (chat elements redesign 01.12.2026): a 2 px amber rule on the left,
 * no frame, no fill; first option = filled primary, the rest secondary.
 *
 * Single-shot: a click collapses the card at once to one quiet line
 * "✓ <answer> · <question>", so a double-click (or a slow network) can't
 * fire onAnswer twice. The buttons come back only when the parent hands it
 * a fresh `prompt` object — i.e. a new state event actually arrived.
 *
 * `attention` (voice PR 4): during a live voice call the voice says "bitte im
 * Chat antippen" — the card then scrolls into view and pulses once, so the
 * operator finds what to tap. The voice itself never answers the card.
 */
import { useEffect, useRef, useState } from "react";
import { useTranslations } from "next-intl";
import { Check } from "lucide-react";
import { C } from "@/lib/colors";
import type { ChatPrompt } from "@/lib/chatTypes";

interface ApprovalCardProps {
  prompt: ChatPrompt;
  /** Who asks — named in the sentence ("Sparky needs your approval"). */
  agentName?: string | null;
  onAnswer: (key: string) => void;
  onShowTerminal: () => void;
  /** A voice call is open in this chat: draw the eye to the card. */
  attention?: boolean;
}

/** How long the one-time pulse runs. */
const ATTENTION_PULSE_MS = 2_000;

export function ApprovalCard({ prompt, agentName = null, onAnswer, onShowTerminal, attention = false }: ApprovalCardProps) {
  const t = useTranslations("chat.approval");
  // The chosen option's label once tapped (null = still open).
  const [answered, setAnswered] = useState<string | null>(null);
  const [pulsing, setPulsing] = useState(false);
  const ref = useRef<HTMLDivElement>(null);

  // Once per prompt (a new state event), not on every re-render.
  useEffect(() => {
    if (!attention) return;
    const reduce =
      typeof window !== "undefined" && window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    ref.current?.scrollIntoView?.({ block: "nearest", behavior: reduce ? "auto" : "smooth" });
    setPulsing(true);
    const id = setTimeout(() => setPulsing(false), ATTENTION_PULSE_MS);
    return () => clearTimeout(id);
  }, [prompt, attention]);

  // New prompt object === new state event from the tailer → re-arm.
  useEffect(() => {
    setAnswered(null);
  }, [prompt]);

  function handleAnswer(key: string, label: string) {
    if (answered !== null) return;
    setAnswered(label);
    onAnswer(key);
  }

  // Answered: one quiet line until the state moves on — "✓ Yes · <question>"
  // (chat elements redesign 01.12.2026). Single-shot by construction: the
  // buttons are gone, a second tap has nothing to hit.
  if (answered !== null) {
    return (
      <div
        ref={ref}
        data-attention={attention}
        data-testid="approval-answered"
        className="flex min-w-0 items-center gap-2 text-xs"
        style={{ color: C.textMuted }}
      >
        <Check size={13} aria-hidden="true" className="shrink-0" />
        <span className="sr-only">{t("answered")}: </span>
        <span className="shrink-0" style={{ color: C.textSecondary }}>{answered}</span>
        <span aria-hidden="true">·</span>
        <span className="min-w-0 truncate">{prompt.question}</span>
      </div>
    );
  }

  // Open: a 2 px amber rule on the left — the one "needs you" signal — no
  // frame, no fill. The sentence says who waits; the question in primary
  // text; the first option is the one filled primary button, the others
  // quiet secondary ones (K11), none of them amber (K6).
  return (
    <div
      ref={ref}
      data-attention={attention}
      data-testid="approval-card"
      className={`flex flex-col gap-2 py-1 pl-4 ${pulsing ? "motion-safe:animate-pulse" : ""}`}
      style={{ borderLeft: `2px solid ${C.warning}` }}
    >
      <p data-testid="approval-needs" className="m-0 text-xs" style={{ color: C.textMuted }}>
        {agentName ? t("needsYou", { agent: agentName }) : t("needsYouAnon")}
      </p>
      <p className="m-0 text-sm leading-snug break-words" style={{ color: C.textPrimary }}>
        {prompt.question}
      </p>
      <div className="flex flex-wrap items-center gap-2">
        {prompt.options.map((option, i) => {
          const primary = i === 0;
          return (
            <button
              key={option.key}
              type="button"
              data-rank={primary ? "primary" : "secondary"}
              onClick={() => handleAnswer(option.key, option.label)}
              className={`min-h-11 md:min-h-9 rounded-md px-4 text-sm transition-colors cursor-pointer ${
                primary ? "font-medium" : "hover:bg-[var(--color-bg-elevated)]"
              }`}
              style={
                primary
                  ? { background: C.textPrimary, color: C.bgDeep }
                  : { background: C.bgHover, color: C.textPrimary }
              }
            >
              {option.label}
            </button>
          );
        })}
        <button
          type="button"
          onClick={onShowTerminal}
          className="min-h-11 md:min-h-9 px-2 text-xs underline decoration-dotted underline-offset-2 cursor-pointer"
          style={{ color: C.textMuted }}
        >
          {t("checkInTerminal")}
        </button>
      </div>
    </div>
  );
}
