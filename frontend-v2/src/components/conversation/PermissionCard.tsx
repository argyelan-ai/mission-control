"use client";

/**
 * Something the agent may only do with a permission. What it wants stands in
 * full above the buttons, no choice is preferred, and one that counts for more
 * than this time says so. What this view cannot answer (a question without a
 * form, a permission without choices) says where it can be answered.
 */
import Link from "next/link";
import { createContext, useContext, useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { ALL_CHATS_HREF } from "@/lib/chatLinks";
import { exact } from "@/lib/chatCore/steps";
import type { RequestEvent } from "@/lib/chatCore/types";
import { askedFor, isLasting, isWhole, needsName, reachOf, verbOf, type PermissionChoice } from "@/lib/permission";
import type { AnswerFn } from "./QuestionCard";

/** `false`: this person may only read the chat, so nothing offers to act. */
export const MayWrite = createContext(true);

/** Where this chat stands in today's view. */
export const OtherView = createContext(ALL_CHATS_HREF);

/** What is asked for has just changed: a tap meant for the old one does nothing. */
const LOOK_FIRST_MS = 1000;

export function OtherViewLink() {
  const t = useTranslations("conversation.request");
  return <Link href={useContext(OtherView)} className="flex w-fit items-center rounded-md text-sm font-medium underline underline-offset-2 touch:min-h-11">{t("openOther")}</Link>;
}

/** Can it be answered in this view, as a question? */
export const isAnswerable = (request: RequestEvent): boolean => request.type === "question" && !!request.schema;

/** Can it be allowed or refused here? Without a fingerprint the server takes no answer. */
export const isDecidable = (request: RequestEvent): boolean => request.type === "permission" && !!request.fingerprint && !!request.choices?.length;

const FRAME = "flex flex-col gap-3 rounded-xl hairline border-ui-warn/50 bg-ui-card p-4 text-sm";

/** All of it: nothing is folded, cut or scrolled away in a box of its own. */
function Wanted({ request }: { request: RequestEvent }) {
  const t = useTranslations("conversation.request");
  const { title, command, rest } = askedFor(request.title || request.message, request.input);
  if (!title && !command && !rest.length) return <p className="text-ui-muted-foreground">{t("unnamed")}</p>;
  return (
    <div data-wanted className="flex min-w-0 flex-col gap-2 font-mono text-xs leading-relaxed">
      {title ? <p className="whitespace-pre-wrap wrap-anywhere">{title}</p> : null}
      {command ? <pre className="rounded-md bg-ui-muted px-3 py-2 whitespace-pre-wrap wrap-anywhere">{command}</pre> : null}
      {rest.length ? (
        <dl className="flex flex-col gap-1">
          {rest.map(([name, value]) => <div key={name} className="whitespace-pre-wrap wrap-anywhere"><dt className="inline text-ui-muted-foreground">{name}: </dt><dd className="inline">{value}</dd></div>)}
        </dl>
      ) : null}
    </div>
  );
}

/** `id`: the key of the request's entry; it is answered by it. */
export function PermissionCard({ id, request, onAnswer }: { id: string; request: RequestEvent; onAnswer: AnswerFn }) {
  const t = useTranslations("chat.permission");
  const may = useContext(MayWrite);
  const print = request.fingerprint ?? null;
  const [seen, setSeen] = useState(print);
  const [changed, setChanged] = useState(0);
  const [look, setLook] = useState(false);
  if (seen !== print) {
    setSeen(print);
    setChanged(changed + 1);
    setLook(true);
  }
  useEffect(() => {
    if (!changed) return;
    const timer = setTimeout(() => setLook(false), LOOK_FIRST_MS);
    return () => clearTimeout(timer);
  }, [changed]);
  const [busy, setBusy] = useState(false);

  if (!isDecidable(request)) return <Elsewhere request={request} />;

  const answer = async (action: "accept" | "decline", choice?: string) => {
    if (busy || look) return;
    setBusy(true);
    // It stays closed after a yes: the card goes when the answer is stored.
    if (!(await onAnswer(id, action, choice === undefined ? undefined : { choice }, print))) setBusy(false);
  };
  const whole = isWhole(request);
  const all = (request.choices ?? []).filter((c) => whole || verbOf(c)?.startsWith("reject"));
  const once = all.filter((c) => !isLasting(c));
  const lasting = all.filter(isLasting);
  const button = (c: PermissionChoice) => {
    const verb = verbOf(c);
    const lasts = isLasting(c);
    const reach = reachOf(c, request.input);
    return (
      <Button key={c.id} variant={lasts ? "ghost" : "outline"} disabled={busy || look} onClick={() => void answer("accept", c.id)} className="h-auto min-h-9 max-w-full min-w-0 justify-start px-3 py-2 text-left whitespace-normal">
        <span className="min-w-0 flex-1">
          <span className="block wrap-anywhere">{verb ? t(verb) : <q>{exact(c.name)}</q>}</span>
          {lasts ? <span className="block text-xs font-normal text-ui-warn">{t(reach.words, { tool: reach.tool })}</span> : null}
          {verb && needsName(c, all) ? <span data-foreign className="block text-xs font-normal text-ui-muted-foreground wrap-anywhere"><q>{exact(c.name)}</q></span> : null}
        </span>
      </Button>
    );
  };
  return (
    <section aria-label={t("heading")} className={FRAME}>
      <p>{t("heading")}</p>
      <Wanted request={request} />
      {whole ? null : <p className="text-ui-warn">{t("unseen")}</p>}
      {changed ? <p role="status" className="text-ui-warn">{t("again")}</p> : null}
      {may ? (
        <>
          <div className="flex flex-col gap-2 md:flex-row md:flex-wrap md:items-start">
            {once.map(button)}
            {/* A no is always there, also when the agent offers none for this time only. */}
            {once.some((c) => verbOf(c) === "reject") ? null : <Button variant="outline" disabled={busy || look} onClick={() => void answer("decline")} className="justify-start px-3">{t("reject")}</Button>}
          </div>
          {lasting.length ? <div data-lasting className="flex flex-col gap-1 border-t border-ui-border pt-3 md:flex-row md:flex-wrap md:items-start">{lasting.map(button)}</div> : null}
          {busy ? <Spinner /> : null}
        </>
      ) : null}
    </section>
  );
}

function Elsewhere({ request }: { request: RequestEvent }) {
  const t = useTranslations("conversation.request");
  const permission = useTranslations("chat.permission");
  const heading = request.type === "permission" ? permission("heading") : t("question");
  return (
    <section aria-label={heading} className={FRAME}>
      <p>{heading}</p>
      <Wanted request={request} />
      <p className="text-ui-muted-foreground">{t("answeredThere")}</p>
      <OtherViewLink />
    </section>
  );
}
