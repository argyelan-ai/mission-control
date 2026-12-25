"use client";

/** One step of the chain: icon on the line, what it did, what came of it. */
import { useId, useMemo, useState, type ReactNode } from "react";
import { useLocale, useTranslations } from "next-intl";
import { Spinner } from "@/components/foundation/Indicators";
import type { LineDiff } from "@/lib/chatCore/lineDiff";
import { exact, plain, stepDiffs, testSummary, type Note, type Step, type StepKind } from "@/lib/chatCore/steps";
import type { RequestEvent } from "@/lib/chatCore/types";
import { countedOf } from "@/lib/questionFields";
import { verbOf, whyNot } from "@/lib/permission";
import { planChoice, planOf, planWord } from "@/lib/plan";
import { serverNow } from "@/lib/chatCore/transport";
import { useNow } from "@/hooks/useNow";
import { maskSecrets } from "@/lib/maskSecrets";
import { cn } from "@/lib/utils";
import { Clamp } from "./Clamp";
import { Counts, Diff } from "./Diff";
import { Foreign } from "./Foreign";
import { Prose } from "./Prose";
import { between, clock, duration, wordOf } from "./format";
import { STEP_ICON } from "./stepIcons";
import { answerWords } from "./question";
import { useHold } from "./useHold";

/** The word for the sign of a step (`conversation.verb`). A text and a note say it
 *  themselves. */
export const stepVerb = (step: Step) =>
  step.kind === "say" || step.kind === "note" ? null : step.kind === "ask" ? (step.request?.type === "permission" ? "permission" : "ask") : step.kind === "think" || step.kind === "agent" ? step.kind : step.verb ?? "other";
const STROKE = 1.75;
/** Machine values (path, command, pattern) are set in the mono font. */
const MACHINE = new Set<StepKind>(["read", "search", "edit", "command", "web"]);
/** Longer than a phone row: the row opens to show it in full. */
const LONG = 32;

function RunningFor({ since, frozen }: { since: string | null; frozen: boolean }) {
  const t = useTranslations("conversation.step");
  useNow(1000);
  const from = since ? Date.parse(since) : NaN;
  if (frozen) return <>{t("wasRunning")}</>;
  if (Number.isNaN(from)) return <>{t("runningPlain")}</>;
  return <>{t("running", { clock: clock(serverNow() - from) })}</>;
}

/** What came of the step, in a word or a number. */
function Meta({ step, diffs, frozen }: { step: Step; diffs: LineDiff[]; frozen: boolean }) {
  const t = useTranslations("conversation");
  const locale = useLocale();
  if (step.writing !== undefined) return <>{t("step.written", { count: step.writing.toLocaleString(locale) })}</>;
  if (step.status === "running") return <RunningFor since={step.began} frozen={frozen} />;
  if (step.status === "failed") return <span className="text-ui-destructive">{step.exitCode ? t("step.failedCode", { code: step.exitCode }) : t("step.failed")}</span>;
  // The header and the field say it already.
  if (step.status === "waiting") return null;
  if (step.status !== "done") return <>{t(`step.${step.status}`)}</>;
  if (step.helpers?.length) {
    const count = step.helpers.length;
    const working = step.helpers.filter((h) => h.status === "running").length;
    const done = step.helpers.filter((h) => h.status === "done").length;
    return <>{working ? t("helper.count", { count: working }) : done === count ? t("helper.allDone", { count }) : t("helper.some", { done, count })}</>;
  }
  if (diffs.length) return <Counts stats={{ additions: sum(diffs, "additions"), deletions: sum(diffs, "deletions") }} />;
  if (step.found?.matches != null) return <>{step.found.files ? t("step.matchesFiles", { count: step.found.matches, files: step.found.files }) : t("step.matches", { count: step.found.matches })}</>;
  if (step.kind === "command") {
    const tests = testSummary(step.output);
    if (tests) return <span className="text-ui-ok">{t("step.tests", tests)}</span>;
    const took = between(step.began, step.ended);
    return <span className="text-ui-ok">{t("step.ok")}{took !== null && took >= 1000 ? ` · ${took < 60_000 ? `${Math.round(took / 1000)} s` : duration(t, took)}` : ""}</span>;
  }
  if (step.images) return <>{t("step.images", { count: step.images })}</>;
  if (step.request) return <Answered request={step.request} />;
  return null;
}
const sum = (diffs: LineDiff[], of: "additions" | "deletions") => diffs.reduce((n, d) => n + d[of], 0);

/** What was asked, on the row that stays. */
function Asked({ step }: { step: Step }) {
  const t = useTranslations("chat.question");
  const count = step.request ? countedOf(step.request) : null;
  return <>{count ? t("count", { count }) : step.text}</>;
}

function Answered({ request }: { request: RequestEvent }) {
  const t = useTranslations("chat.question");
  const p = useTranslations("chat.permission");
  const words = useTranslations("chat.plan");
  if (request.type === "permission") {
    if (request.status === "expired" || request.status === "open") return <>{p(`not.${whyNot(request.reason)}`)}</>;
    if (request.status === "declined") return <>{p("done.reject")}</>;
    // Nobody said no: it was stopped, or something else ended it.
    if (request.status !== "answered") return <>{p(`not.${request.reason ? whyNot(request.reason) : "stopped"}`)}</>;
    const id = (request.answer as { choice?: unknown } | null)?.choice;
    const choice = request.choices?.find((c) => c.id === id);
    const verb = choice && verbOf(choice);
    return <>{verb ? p(`done.${verb}`) : choice?.name.trim() ? <q>{exact(choice.name)}</q> : t("answered")}</>;
  }
  const plan = request.plan_approval ? planOf(request) : null;
  if (request.reason === "plan_changed") return <>{words("changed")}</>;
  if (plan && request.status === "answered") {
    const choice = planChoice(plan, request.answer);
    const word = planWord(choice);
    if (choice) return word ? <>{words(`done.${word}`)}</> : <q>{exact(choice.title)}</q>;
  }
  if (request.status !== "answered") return <>{t(request.status === "open" ? "expired" : request.status)}</>;
  return <>{answerWords(request, t("yes"), t("no")) || t("answered")}</>;
}

/** Output of a command: its end first of all, the whole on request. */
function Output({ text }: { text: string }) {
  const t = useTranslations("conversation.step");
  const message = useTranslations("conversation.message");
  return (
    <div className="rounded-md hairline bg-ui-card px-3 py-2">
      <Clamp more={t("showAll")} less={message("less")}>
        <pre className="font-mono text-xs leading-relaxed whitespace-pre-wrap wrap-anywhere">{maskSecrets(text)}</pre>
      </Clamp>
    </div>
  );
}

function Detail({ step, diffs, object }: { step: Step; diffs: LineDiff[]; object: string }) {
  const t = useTranslations("conversation");
  return (
    <div className="flex flex-col gap-2 pt-1 pb-2">
      {step.lost ? <div className="text-xs text-ui-warn">{t("step.replaced")}</div> : null}
      {step.path || object.length > LONG ? <div className="font-mono text-xs leading-relaxed whitespace-pre-wrap text-ui-muted-foreground wrap-anywhere">{step.path ?? object}</div> : null}
      {step.helpers?.map((h, i) => (
        <div key={h.id ?? i} className="flex gap-2 text-sm">
          <span className="min-w-0 flex-1 truncate">{h.id ?? h.agent ?? t("helper.unnamed")}{h.task ? <span className="text-ui-muted-foreground"> · {h.task}</span> : null}</span>
          <span className={cn("shrink-0 text-xs", h.status === "failed" ? "text-ui-destructive" : "text-ui-muted-foreground")}>
            {t(`helper.${h.status}`)}
            {h.duration_ms ? ` · ${duration(t, h.duration_ms)}` : ""}
          </span>
        </div>
      ))}
      {diffs.length ? diffs.map((d, i) => <Diff key={i} diff={d} cut={t("step.cut")} />) : step.output?.trim() ? <Output text={step.output} /> : step.status !== "running" && step.kind === "command" ? <div className="text-xs text-ui-muted-foreground">{t("step.noOutput")}</div> : null}
    </div>
  );
}

function Compacted({ before, after }: { before: number; after: number }) {
  const t = useTranslations("conversation");
  const number = new Intl.NumberFormat(useLocale());
  return <span className="tabular-nums">{t("step.compacted", { before: number.format(before), after: number.format(after) })}</span>;
}

/** One quiet sentence for what is neither a message nor a step. */
export function NoteText({ note }: { note: Note }) {
  const t = useTranslations("conversation");
  switch (note.kind) {
    case "other":
      return <>{t("step.unknown", { name: plain(note.was) })}</>;
    case "gap":
      return (
        <span className="text-ui-warn">
          {t("gap.title")}
          {wordOf(t, "gap", note.reason) ? ` · ${wordOf(t, "gap", note.reason)}` : ""}
          {note.lost ? ` · ${t("gap.lost", { count: note.lost })}` : ""}
        </span>
      );
    case "compaction":
      // Figures only from the record's own fields; the harness's sentence is never read for them.
      return note.tokens_before != null && note.tokens_after != null ? <Compacted before={note.tokens_before} after={note.tokens_after} /> : <>{t("step.summarised")}</>;
    case "message":
      return <Foreign origin={note.origin} text={note.text} differs={note.differs} withdrawn={note.withdrawn} />;
    case "error":
    case "notice": {
      const words = wordOf(t, "code", note.code);
      // Without a code of the list these are somebody else's words: they are
      // marked as such and never look like the app speaking.
      if (!words) return <span data-foreign>{t("step.fromAgent")} <q className="italic">{plain(note.text)}</q></span>;
      // The words say what it is, the text has the names.
      if (note.code === "file_mention") return <>{words}: <span className="font-mono text-xs">{plain(note.text).split("\n").map((l) => l.trim()).filter(Boolean).join(", ")}</span></>;
      if (note.kind !== "error") return <>{words}</>;
      // What the provider wrote can help (a limit, a quota): said as its words.
      return (
        <>
          <span className="inline-block text-ui-destructive first-letter:uppercase">{words}</span>
          {note.code === "provider_error" && note.text.trim() ? <> · <q className="italic">{plain(note.text)}</q></> : null}
        </>
      );
    }
    default:
      return <>{t("step.unknown", { name: (note as { kind: string }).kind })}</>;
  }
}

function Thought({ step }: { step: Step }) {
  const t = useTranslations("conversation.step");
  const message = useTranslations("conversation.message");
  const verb = useTranslations("conversation.verb");
  return (
    <Clamp more={t("showAll")} less={message("less")} lines={step.growing ? "max-h-none" : "max-h-40"}>
      <p className="text-sm leading-relaxed whitespace-pre-line text-ui-muted-foreground italic wrap-anywhere"><span className="sr-only">{verb("think")}: </span>{step.text?.trim()}</p>
    </Clamp>
  );
}

/** `frozen`: the connection is gone, so nothing may look as if it moved. */
export function StepRow({ step, frozen }: { step: Step; frozen: boolean }) {
  const t = useTranslations("conversation");
  const [open, setOpen] = useState(false);
  const id = useId();
  const hold = useHold();
  const StepIcon = STEP_ICON[step.kind];
  const active = step.status === "running" || step.status === "waiting";
  const object = maskSecrets(step.object ?? "");
  const diffs = useMemo(() => stepDiffs(step), [step]);

  let body: ReactNode;
  let opens = false;
  if (step.kind === "think") body = <div className="py-1"><Thought step={step} /></div>;
  else if (step.kind === "say") body = <div className="py-1"><Prose text={step.text ?? ""} /></div>;
  else if (step.kind === "note" && step.note?.kind === "message") body = <div className="py-1"><NoteText note={step.note} /></div>;
  else if (step.kind === "note") body = <p className="py-1 text-sm text-ui-muted-foreground wrap-anywhere"><NoteText note={step.note!} /></p>;
  else {
    // What was read or found is a long text the row already sums up; a failed
    // step always shows why.
    const summed = (step.kind === "read" || step.kind === "search") && step.status !== "failed";
    opens = step.kind !== "ask" && (step.kind === "command" || object.length > LONG || diffs.length > 0 || !!step.helpers?.length || (!summed && !!step.output?.trim()));
    // A tool this app does not know: its name is its own word, not the app's.
    const unknown = step.kind === "tool" && (!step.verb || step.verb === "other");
    const word = step.writing !== undefined ? t(step.verb === "edit" ? "step.writes" : "step.prepares") : t(`verb.${stepVerb(step) ?? "other"}`);
    // What came of a question can be a whole sentence: it stands under it, all of
    // it, and the question keeps its line.
    const below = step.kind === "ask" && step.status === "done";
    const row = (
      <>
        <span className={cn("shrink-0", active ? "text-ui-foreground" : "text-ui-foreground/80")}>{word}</span>
        <span className={cn("min-w-0 truncate text-ui-muted-foreground", below ? "flex-1 @max-[13rem]:line-clamp-3 @max-[13rem]:basis-full @max-[13rem]:whitespace-normal" : "shrink-[999]", MACHINE.has(step.kind) || unknown ? "font-mono text-xs" : "text-sm")}>{step.kind === "ask" ? <Asked step={step} /> : unknown ? [step.name, object].filter(Boolean).join(" · ") : object}</span>
        <span data-meta className={cn("min-w-0 text-xs text-ui-muted-foreground tabular-nums", below ? "basis-full pb-1 wrap-anywhere empty:hidden" : "ml-auto truncate pl-2 @max-[13rem]:ml-0 @max-[13rem]:basis-full @max-[13rem]:whitespace-normal @max-[13rem]:pl-0 @max-[13rem]:empty:hidden")}><Meta step={step} diffs={diffs} frozen={frozen} /></span>
      </>
    );
    body = opens ? (
      <>
        <button type="button" data-opens aria-expanded={open} aria-controls={id} onClick={(e) => hold(e.currentTarget, () => setOpen(!open))} className="flex min-h-7 w-full items-center gap-2 rounded-sm text-left text-sm @max-[13rem]:flex-wrap @max-[13rem]:gap-y-0">
          {row}
        </button>
        <div id={id} data-detail hidden={!open}>{open ? <Detail step={step} diffs={diffs} object={object} /> : null}</div>
      </>
    ) : (
      <div className={cn("flex min-h-7 items-center gap-2 text-sm @max-[13rem]:flex-wrap @max-[13rem]:gap-y-0", below && "flex-wrap gap-y-0")}>{row}</div>
    );
    const doubt = step.request?.undelivered ? null : step.request?.differs ? "differs" : step.request?.unproven ? "unproven" : step.request?.record === "none" && step.request.status !== "open" ? "noRecord" : null;
    if (doubt) body = <>{body}<p className="pb-1 text-xs text-ui-muted-foreground">{t(`step.${doubt}`)}</p></>;
  }
  return (
    <li data-step={step.kind} data-status={step.status} className="relative grid grid-cols-[20px_minmax(0,1fr)] gap-x-2.5">
      <span className="relative z-10 mt-1 flex size-5 items-center justify-center rounded-full bg-ui-background">
        {step.status === "running" && !frozen ? <Spinner /> : <StepIcon aria-hidden className={cn("size-3.5", active ? "text-ui-foreground" : "text-ui-muted-foreground")} stroke={STROKE} />}
      </span>
      <div className="@container min-w-0">{body}</div>
    </li>
  );
}
