"use client";

/**
 * Something the agent asks for that this view cannot answer yet: a permission
 * (its card comes with a later stage), or a question without a form. It says
 * what is asked, and where it can be answered.
 */
import Link from "next/link";
import { createContext, useContext } from "react";
import { useTranslations } from "next-intl";
import { ALL_CHATS_HREF } from "@/lib/chatLinks";
import { plain } from "@/lib/chatCore/steps";
import type { RequestEvent } from "@/lib/chatCore/types";

/** `false`: this person may only read the chat, so nothing offers to act. */
export const MayWrite = createContext(true);

/** Where this chat stands in today's view. */
export const OtherView = createContext(ALL_CHATS_HREF);

export function OtherViewLink() {
  const t = useTranslations("conversation.request");
  return <Link href={useContext(OtherView)} className="flex w-fit items-center rounded-md text-sm font-medium underline underline-offset-2 touch:min-h-11">{t("openOther")}</Link>;
}

/** Can it be answered in this view? */
export const isAnswerable = (request: RequestEvent): boolean => request.type === "question" && !!request.schema;

export function PermissionCard({ request }: { request: RequestEvent }) {
  const t = useTranslations("conversation.request");
  const permission = request.type === "permission";
  const title = request.title || request.message;
  const command = typeof request.input?.command === "string" ? request.input.command : null;
  return (
    <section aria-label={t(permission ? "permission" : "question")} className="flex flex-col gap-2 rounded-xl hairline border-ui-warn/50 bg-ui-card p-4 text-sm">
      <p>{t(permission ? "permission" : "question")}</p>
      {title ? <p className="font-mono text-xs leading-relaxed whitespace-pre-wrap wrap-anywhere">{plain(title)}</p> : <p className="text-ui-muted-foreground">{t("unnamed")}</p>}
      {command && !title?.includes(command) ? <pre className="max-h-40 overflow-auto rounded-md bg-ui-muted px-3 py-2 font-mono text-xs whitespace-pre-wrap wrap-anywhere">{plain(command)}</pre> : null}
      <p className="text-ui-muted-foreground">{t("answeredThere")}</p>
      <OtherViewLink />
    </section>
  );
}
