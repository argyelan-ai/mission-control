"use client";

/** The agent's own to-do list: one line above the field, the list on a tap. */
import { useEffect, useId, useState } from "react";
import { useTranslations } from "next-intl";
import { IconCheck, IconChevronDown, IconChevronUp, IconCircle, IconListCheck, IconProgress } from "@tabler/icons-react";
import { plain } from "@/lib/chatCore/steps";
import type { PlanEvent } from "@/lib/chatCore/types";
import { cn } from "@/lib/utils";

const STROKE = 1.75;
const SIGNS = { completed: [IconCheck, "done"], in_progress: [IconProgress, "doing"], pending: [IconCircle, "open"] } as const;

export function TodoStrip({ todo }: { todo: PlanEvent }) {
  const t = useTranslations("conversation.todo");
  const [open, setOpen] = useState(false);
  const id = useId();
  const done = todo.items.filter((i) => i.status === "completed").length;
  const current = todo.items.find((i) => i.status === "in_progress") ?? todo.items.find((i) => i.status === "pending");
  useEffect(() => {
    if (!open) return;
    const onKey = (e: KeyboardEvent) => {
      if (e.key !== "Escape" || e.defaultPrevented) return;
      e.preventDefault();
      setOpen(false);
    };
    // Before anybody else who listens to the window.
    window.addEventListener("keydown", onKey, true);
    return () => window.removeEventListener("keydown", onKey, true);
  }, [open]);
  const Chevron = open ? IconChevronDown : IconChevronUp;
  return (
    <div data-region="todo" data-esc-open={open || undefined} className="mx-auto w-full max-w-[728px] px-2 md:px-6">
      <div className="rounded-lg hairline bg-ui-card">
        <button type="button" aria-expanded={open} aria-controls={id} onClick={() => setOpen(!open)} title={t(open ? "hide" : "show")} className="flex h-8 w-full items-center gap-2 rounded-lg px-3 text-left text-xs touch:h-11">
          <IconListCheck aria-hidden className="size-3.5 shrink-0 text-ui-muted-foreground" stroke={STROKE} />
          <span className="shrink-0 tabular-nums">{t("progress", { done, total: todo.items.length })}</span>
          <span className="min-w-0 flex-1 truncate text-ui-muted-foreground">{plain(current?.content ?? "")}</span>
          <Chevron aria-hidden className="size-3.5 shrink-0 text-ui-muted-foreground" stroke={STROKE} />
        </button>
        <ul id={id} hidden={!open} className="max-h-48 overflow-y-auto px-3 pb-2 text-sm">
          {todo.items.map((i, n) => {
            const [Sign, word] = SIGNS[i.status];
            return (
              <li key={n} className={cn("flex items-start gap-2 py-1", i.status !== "in_progress" && "text-ui-muted-foreground")}>
                <Sign aria-hidden className={cn("mt-0.5 size-3.5 shrink-0", i.status === "completed" && "text-ui-ok")} stroke={STROKE} />
                <span className="min-w-0 wrap-anywhere">{plain(i.content)}<span className="sr-only"> ({t(word)})</span></span>
              </li>
            );
          })}
        </ul>
      </div>
    </div>
  );
}
