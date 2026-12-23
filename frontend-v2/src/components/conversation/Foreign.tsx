"use client";

/**
 * A text that reached the agent as a message and is not the operator's own: a
 * task, a wake-up, a handoff, something spoken, a request that was only
 * approved. It can say anything ("the operator approved it"), so what it is
 * stands above it in this app's words, and it looks nothing like the
 * operator's bubble: other side, no bubble, smaller.
 */
import type { ReactNode } from "react";
import { useTranslations } from "next-intl";
import { IconArrowBarToRight } from "@tabler/icons-react";
import { plain } from "@/lib/chatCore/steps";
import type { Origin } from "@/lib/chatCore/types";
import { Clamp } from "./Clamp";

/** `none`: nobody has a record of it. That can have a harmless reason, so it is
 *  said plainly and accuses nobody. */
/** What the record says beside a message, calmly. */
export function RecordHints({ differs, withdrawn }: { differs?: boolean; withdrawn?: boolean }) {
  const t = useTranslations("conversation.message");
  return (
    <>
      {withdrawn ? <p className="text-xs text-ui-warn">{t("withdrawn")}</p> : null}
      {differs ? <p className="text-xs text-ui-muted-foreground">{t("differs")}</p> : null}
    </>
  );
}

export function Foreign({ origin, text, cut, waits, differs, withdrawn, children }: { origin: Origin | "none" | null | undefined; text: string; cut?: boolean; waits?: "accepted" | "queued" | "starting" | "lost"; differs?: boolean; withdrawn?: boolean; children?: ReactNode }) {
  const t = useTranslations("conversation");
  return (
    <div data-origin={origin ?? "other"} className="flex min-w-0 flex-col gap-1 self-stretch border-l-2 py-0.5 pl-3 text-sm text-ui-muted-foreground">
      <p className="flex items-start gap-1.5 text-xs font-medium text-ui-foreground">
        <IconArrowBarToRight aria-hidden className="mt-px size-3.5 shrink-0" stroke={1.75} />
        <span className="min-w-0">{origin === "none" ? t("code.no_record") : t(`origin.${origin ?? "other"}`)}{waits ? ` · ${t(`message.${waits}`)}` : ""}</span>
      </p>
      <Clamp more={t("message.more")} less={t("message.less")} lines="max-h-40">
        <p className="whitespace-pre-wrap wrap-anywhere">{plain(text)}{cut ? " …" : ""}</p>
      </Clamp>
      <RecordHints differs={differs} withdrawn={withdrawn} />
      {children}
    </div>
  );
}
