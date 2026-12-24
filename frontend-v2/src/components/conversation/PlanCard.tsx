"use client";

/** A plan the agent wants to carry out: all of it above the buttons, and
 *  approved only by somebody who had its beginning and its end in sight. */
import { useContext, useId, useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { useSteadyTap } from "@/hooks/useSteadyTap";
import { exact } from "@/lib/chatCore/steps";
import { planHeading, planRead, planWord, type Plan } from "@/lib/plan";
import { cn } from "@/lib/utils";
import { MayWrite } from "./PermissionCard";
import type { AnswerFn } from "./QuestionCard";

export function PlanCard({ id, plan, fingerprint, onAnswer }: { id: string; plan: Plan; fingerprint: string | null; onAnswer: AnswerFn }) {
  const t = useTranslations("chat.plan");
  const q = useTranslations("chat.question");
  const may = useContext(MayWrite);
  const [busy, setBusy] = useState(false);
  const tap = useSteadyTap(fingerprint, may);
  const why = useId();
  const answer = async (action: "accept" | "cancel", content?: Record<string, unknown>) => {
    if (busy) return;
    setBusy(true);
    if (!(await onAnswer(id, action, content, fingerprint))) setBusy(false);
  };
  /** Whatever is not known to change nothing has to be read first. */
  const button = (key: string, words: React.ReactNode, reads: boolean, then: () => void, light = false) => {
    const waits = reads && !tap.read;
    return (
      <Button key={key} variant="outline" disabled={busy} aria-disabled={(light ? tap.shutLight : tap.shut) || waits || undefined} aria-describedby={waits && tap.long ? why : undefined} onClick={tap.press(reads, then, light)} className="h-auto min-h-9 max-w-full min-w-0 justify-start px-3 py-2 text-left whitespace-normal wrap-anywhere transition-opacity duration-150 aria-disabled:cursor-not-allowed aria-disabled:opacity-40 aria-disabled:active:scale-100">
        {words}
      </Button>
    );
  };
  return (
    <section ref={tap.card} data-permission-open={may || undefined} data-waits={may || undefined} aria-label={t(planHeading(plan))} className="flex min-w-0 flex-col gap-3 rounded-xl hairline border-ui-warn/50 bg-ui-card p-4 text-sm wrap-anywhere">
      <p>{t(planHeading(plan))}</p>
      <div ref={tap.wanted} className="flex min-w-0 flex-col gap-3">
        {plan.title ? <p className="text-base font-semibold whitespace-pre-wrap">{exact(plan.title)}</p> : null}
        {plan.body ? <p data-plan className="text-sm leading-relaxed whitespace-pre-wrap wrap-anywhere">{plan.body}</p> : null}
      </div>
      {plan.closed ? <p className="text-ui-warn">{t(plan.closed)}</p> : null}
      {may ? (
        <div data-buttons ref={tap.buttons} {...tap.watch} className="flex flex-col gap-3">
          <div className="flex flex-col gap-2 md:flex-row md:flex-wrap md:items-start">
            {plan.choices.map((c) => {
              const word = planWord(c);
              return button(c.const, word ? t(word) : <q>{exact(c.title)}</q>, word !== "refine", () => void answer("accept", { [plan.field!.key]: c.const }), word === "refine");
            })}
            {button("cancel", q("cancelStops"), false, () => void answer("cancel"))}
          </div>
        </div>
      ) : null}
      {/* Under the buttons, so that it moves none of them; its place stays when it has been read. */}
      {may && tap.long && !plan.closed ? <p id={why} className={cn("text-xs text-ui-warn", tap.read && "invisible")}>{t(planRead(plan))}</p> : null}
      {may && busy ? <Spinner /> : null}
    </section>
  );
}
