"use client";

/**
 * Something the agent may only do with a permission. What it wants stands in
 * full above the buttons, no choice is preferred, and one that counts for more
 * than this time says so. What this view cannot answer (a question without a
 * form, a permission without choices) says where it can be answered.
 */
import Link from "next/link";
import { createContext, useContext, useId, useState } from "react";
import { useSteadyTap } from "@/hooks/useSteadyTap";
import { useTranslations } from "next-intl";
import { Button } from "@/components/foundation/Button";
import { Spinner } from "@/components/foundation/Indicators";
import { ALL_CHATS_HREF } from "@/lib/chatLinks";
import { exact } from "@/lib/chatCore/steps";
import { cn } from "@/lib/utils";
import type { RequestEvent } from "@/lib/chatCore/types";
import { askedFor, fieldWord, isLasting, isWhole, needsName, offeredOf, reachOf, verbOf, type PermissionChoice } from "@/lib/permission";
import type { AnswerFn } from "./QuestionCard";

/** `false`: this person may only read the chat, so nothing offers to act. */
export const MayWrite = createContext(true);

/** The chat stands still, and the server takes no message: nothing offers to send. */
export const Paused = createContext(false);

/** Where this chat stands in today's view. */
export const OtherView = createContext(ALL_CHATS_HREF);

export function OtherViewLink() {
  const t = useTranslations("conversation.request");
  return <Link href={useContext(OtherView)} className="flex w-fit items-center rounded-md text-sm font-medium underline underline-offset-2 touch:min-h-11">{t("openOther")}</Link>;
}

/** Can it be answered in this view, as a question? */
export const isAnswerable = (request: RequestEvent): boolean => request.type === "question" && !!request.schema;

/** Can it be answered here? A no always can, also when nothing may be allowed. */
export const isDecidable = (request: RequestEvent): boolean => request.type === "permission";

const FRAME = "flex flex-col gap-3 rounded-xl hairline border-ui-warn/50 bg-ui-card p-4 text-sm";

/** All of it: nothing is folded, cut or scrolled away in a box of its own. */
function Wanted({ request, box }: { request: RequestEvent; box?: React.Ref<HTMLDivElement> }) {
  const t = useTranslations("conversation.request");
  const p = useTranslations("chat.permission");
  const { title, message, command, rest } = askedFor(request.title || request.message, request.input, request.message);
  if (!title && !message && !command && !rest.length) return <div ref={box} className="text-ui-muted-foreground">{t("unnamed")}</div>;
  return (
    <div ref={box} data-wanted className="flex min-w-0 flex-col gap-2 font-mono text-xs leading-relaxed">
      {title ? <p className="whitespace-pre-wrap wrap-anywhere">{title}</p> : null}
      {message ? <p className="whitespace-pre-wrap wrap-anywhere">{message}</p> : null}
      {command ? <pre className="rounded-md bg-ui-muted px-3 py-2 whitespace-pre-wrap wrap-anywhere">{command}</pre> : null}
      {rest.length ? (
        <dl className="flex flex-col gap-1">
          {rest.map(([name, value]) => <div key={name} className="whitespace-pre-wrap wrap-anywhere"><dt className="inline text-ui-muted-foreground">{fieldWord(name) ? p(`field.${fieldWord(name)!}`) : name}: </dt><dd className="inline">{value}</dd></div>)}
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
  const [changed, setChanged] = useState(false);
  if (seen !== print) {
    setSeen(print);
    setChanged(true);
  }
  const [busy, setBusy] = useState(false);
  const tap = useSteadyTap(print, may && isDecidable(request));
  const why = useId();

  if (!isDecidable(request)) return <Elsewhere request={request} />;

  const answer = async (action: "accept" | "decline", choice?: string) => {
    if (busy) return;
    setBusy(true);
    // It stays closed after a yes: the card goes when the answer is stored.
    if (!(await onAnswer(id, action, choice === undefined ? undefined : { choice }, print))) setBusy(false);
  };
  // Without its fingerprint the server takes no yes.
  const whole = isWhole(request) && !!print;
  const all = offeredOf(request.choices ?? [], whole);
  const once = all.filter((c) => !isLasting(c));
  const lasting = all.filter(isLasting);
  /** Shut without `disabled`: a key's place in the card is not lost by it. */
  const shutFor = (yes: boolean, light = false) => {
    const waits = yes && !tap.read;
    return { "aria-disabled": (light ? tap.shutLight : tap.shut) || waits || undefined, "aria-describedby": waits && tap.long ? why : undefined, disabled: busy, className: "transition-opacity duration-150 aria-disabled:cursor-not-allowed aria-disabled:opacity-40 aria-disabled:active:scale-100" };
  };
  const button = (c: PermissionChoice) => {
    const verb = verbOf(c)!;
    const yes = !verb.startsWith("reject");
    // A no for this time only: the next message can make it good. One that lasts cannot.
    const light = verb === "reject";
    const shut = shutFor(yes, light);
    const lasts = isLasting(c);
    const reach = reachOf(c);
    return (
      <Button key={c.id} variant="outline" {...shut} onClick={tap.press(yes, () => void answer("accept", c.id), light)} className={cn("h-auto min-h-9 max-w-full min-w-0 justify-start px-3 py-2 text-left whitespace-normal", shut.className)}>
        <span className="min-w-0 flex-1">
          <span className="block wrap-anywhere">{t(verb)}</span>
          {lasts ? <span className="block text-xs font-normal text-ui-muted-foreground">{t(reach.words, { tool: reach.tool })}</span> : null}
          {needsName(c, all) ? <span data-foreign className="block text-xs font-normal text-ui-muted-foreground wrap-anywhere"><q>{exact(c.name)}</q></span> : null}
        </span>
      </Button>
    );
  };
  return (
    <section ref={tap.card} data-permission-open={may || undefined} data-waits={may || undefined} aria-label={t("heading")} className={FRAME}>
      <p>{t("heading")}</p>
      <Wanted request={request} box={tap.wanted} />
      {whole ? null : <p className="text-ui-warn">{t("unseen")}</p>}
      {changed ? <p role="status" className="text-ui-warn">{t("again")}</p> : null}
      {may ? (
        <div data-buttons ref={tap.buttons} {...tap.watch} className="flex flex-col gap-3">
          <div className="flex flex-col gap-2 md:flex-row md:flex-wrap md:items-start">
            {once.map(button)}
            {/* A no is always there, also when the agent offers none for this time only. */}
            {once.some((c) => verbOf(c) === "reject") ? null : <Button variant="outline" {...shutFor(false, true)} onClick={tap.press(false, () => void answer("decline"), true)} className={cn("h-auto min-h-9 max-w-full min-w-0 justify-start px-3 py-1.5 text-left whitespace-normal", shutFor(false, true).className)}>{t("reject")}</Button>}
          </div>
          {lasting.length ? <div data-lasting className="flex flex-col gap-1 border-t border-ui-border pt-3 md:flex-row md:flex-wrap md:items-start">{lasting.map(button)}</div> : null}
        </div>
      ) : null}
      {/* Under the buttons, so that it moves none of them; its place stays when it has been read. */}
      {may && tap.long && whole ? <p id={why} className={cn("text-xs text-ui-warn", tap.read && "invisible")}>{t("readFirst")}</p> : null}
      {may && busy ? <Spinner /> : null}
    </section>
  );
}

function Elsewhere({ request }: { request: RequestEvent }) {
  const t = useTranslations("conversation.request");
  const heading = t("question");
  return (
    <section aria-label={heading} className={FRAME}>
      <p>{heading}</p>
      <Wanted request={request} />
      <p className="text-ui-muted-foreground">{t("answeredThere")}</p>
      <OtherViewLink />
    </section>
  );
}
