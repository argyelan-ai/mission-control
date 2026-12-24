"use client";

import { useState } from "react";
import { useTranslations } from "next-intl";
import { Unfold } from "@/components/ui/Unfold";
import { STEP_ICON } from "@/components/conversation/stepIcons";
import { C } from "@/lib/colors";
import { FILE_KINDS, iconKindOf, targetText, type LiveLine } from "@/lib/liveStep";

const STROKE = 1.75;

/** The words of the line: the step in the present tense, "Works" when none is known. */
function useWords(line: LiveLine): { text: string; icon: ReturnType<typeof iconKindOf> } {
  const t = useTranslations("conversation.doing");
  const step = line.step;
  if (!step) return { text: t("works"), icon: "tool" };
  const name = step.target ? targetText(step.target) : null;
  const named = FILE_KINDS.includes(step.kind) && name;
  return { text: named ? t(`${step.kind}Named`, { name }) : t(step.kind), icon: iconKindOf(step.kind) };
}

function Step({ line }: { line: LiveLine }) {
  const { text, icon } = useWords(line);
  const Icon = STEP_ICON[icon];
  // A new step arrives under its own key: it fades in, nothing is drawn twice.
  return (
    <span key={text} className="live-step flex items-center gap-2 min-w-0 text-xs leading-4">
      <span className="live-sign" data-kind={icon}>
        <Icon aria-hidden size={14} stroke={STROKE} />
      </span>
      <span className="truncate" data-testid="chat-live-text">{text}</span>
    </span>
  );
}

/**
 * Under the title of a row whose agent works: a small sign and the step. It
 * folds open and shut inside the row (the row keeps its height), is hidden
 * from screen readers (the row's name and its state label stay as they are)
 * and stands still with reduced motion.
 */
export function ChatLiveLine({ line }: { line: LiveLine | undefined }) {
  // While it folds shut it keeps showing the step it had.
  const [kept, setKept] = useState<LiveLine | undefined>(line);
  if (line && line !== kept) setKept(line);
  return (
    <div aria-hidden="true" data-testid="chat-live" data-live={line ? "on" : "off"} style={{ color: C.textMuted }}>
      <Unfold open={!!line}>{kept ? <Step line={kept} /> : null}</Unfold>
    </div>
  );
}
