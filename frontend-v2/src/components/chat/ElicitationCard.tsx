"use client";

/**
 * ElicitationCard — a question the agent asked the operator (chat package P3).
 *
 * omp asks over ACP (`elicitation/create`, form mode) when the chat daemon
 * advertises it: a choice (`select`), yes/no (`confirm`), free text
 * (`input`), the ask tool's questions (choices with a recommended one, a
 * multi-select, an "Other…" free text), and the plan approval (two choices).
 * The card builds itself from the question's schema — no per-question code.
 *
 * One tap where one tap is enough: a single choice or yes/no question sends
 * on the click. Everything else (several questions, a multi-select, free
 * text) collects first and sends with one button.
 *
 * Its fate comes from the transcript (`elicitation_result`, same id), so
 * "answered: X" survives a reload. A click on a card the daemon no longer
 * holds (its turn ended, the chat restarted) answers 409 — the card then says
 * so instead of failing.
 *
 * Signal: warning frame only while the card waits for the operator ("needs
 * you", K8); once settled it is a quiet row.
 */
import { useId, useMemo, useState } from "react";
import { MessageCircleQuestion } from "lucide-react";
import { useTranslations } from "next-intl";

import { answeredHere, useJustAnswered, useSteadyTap } from "@/hooks/useSteadyTap";
import { api } from "@/lib/api";
import { C } from "@/lib/colors";
import { notify } from "@/lib/notify";
import { exact } from "@/lib/chatCore/steps";
import { askedFor, fieldWord, isLasting, isWhole, needsName, offeredOf, reachOf, verbOf, type PermissionChoice } from "@/lib/permission";
import { planChoice, planHeading, planOf, planRead, planWord, type Plan } from "@/lib/plan";
import { countedOf, fieldsOf, summarize, type Field } from "@/lib/questionFields";
import {
  isElicitationNotPendingError,
  type ElicitationChoice,
  type ElicitationEvent,
  type ElicitationProperty,
  type ElicitationResultEvent,
} from "@/lib/chatTypes";
import { ClampedContent } from "./ClampedContent";
import { MarkdownContent } from "./MarkdownContent";
import { TIMELINE_CARD_GUTTER } from "./timelineCard";

interface ElicitationCardProps {
  ev: ElicitationEvent;
  result: ElicitationResultEvent | null;
  /** `null` = read-only view (a head's transcript): outcome only, no buttons. */
  agentId: string | null;
  /** The further chat the card belongs to; undefined = the agent's own chat. */
  chatId?: string;
}

type Answers = Record<string, string | boolean | string[]>;

/** One tap answers it: exactly one question, and it is a choice or yes/no. */
function isOneTap(fields: Field[]): boolean {
  if (fields.length !== 1) return false;
  const { prop, choices } = fields[0];
  return prop.type === "boolean" || (prop.type === "string" && choices.length > 0);
}

function hasValue(v: unknown): boolean {
  if (typeof v === "boolean") return true;
  if (Array.isArray(v)) return v.length > 0;
  return typeof v === "string" && v.trim().length > 0;
}

export function ElicitationCard(props: ElicitationCardProps) {
  const { ev } = props;
  const plan = useMemo(() => (ev.planApproval ? planOf({ message: ev.message, schema: ev.schema, title: ev.planTitle, cut: ev.planCut }) : null), [ev]);
  if (ev.permission === true) return <PermissionElicitation {...props} />;
  return plan ? <PlanElicitation {...props} plan={plan} /> : <QuestionElicitation {...props} />;
}

/** One question to the server at a time, and what became of it. */
function useAnswer({ ev, result, agentId, chatId }: ElicitationCardProps) {
  const t = useTranslations("chat.question");
  const [sending, setSending] = useState(false);
  /** Set locally when the daemon said "no longer open" before the transcript did. */
  const [gone, setGone] = useState(false);
  /** What this tab just sent — shown until the transcript line arrives. */
  const [sent, setSent] = useState<{ status: string; content?: Answers } | null>(null);

  const status = result?.status ?? (gone ? "expired" : sent?.status ?? null);
  const open = status == null;
  const interactive = open && agentId != null;

  async function submit(action: "accept" | "decline" | "cancel", content?: Answers) {
    if (!agentId || sending) return;
    answeredHere();
    setSending(true);
    try {
      // The chat id only for a further chat: the agent's own chat keeps its call.
      const chatArg: [] | [string] = chatId ? [chatId] : [];
      const res = (ev.permission === true || (ev.planApproval && ev.fingerprint)) && action === "accept"
        ? await api.chat.answerElicitation(agentId, ev.elicitationId, action, content, chatId, ev.fingerprint)
        : await api.chat.answerElicitation(agentId, ev.elicitationId, action, content, ...chatArg);
      setSent({ status: res.status, content });
    } catch (err) {
      if (isElicitationNotPendingError(err)) {
        setGone(true);
        notify.info(t("notOpen"));
      } else {
        notify.error(t("failed"));
      }
    } finally {
      setSending(false);
    }
  }
  /** It was not open any more, and the record has not said yet what became of it. */
  const late = gone && !result;
  return { status, open, interactive, sending, submit, late, content: result?.content ?? sent?.content };
}

/**
 * The agent asks whether it may do something. All of it stands as it is, not
 * as markdown and not folded: only what was read can be allowed.
 */
function PermissionElicitation(props: ElicitationCardProps) {
  const { ev } = props;
  const t = useTranslations("chat.permission");
  const { status, interactive, sending, submit, late, content } = useAnswer(props);
  const { title, command, rest } = askedFor(ev.message, ev.input);
  // Without its fingerprint the server takes no yes.
  const whole = isWhole(ev) && !!ev.fingerprint;
  const all: PermissionChoice[] = fieldsOf(ev).flatMap((f) => (f.key === "choice" ? f.choices : [])).map((c) => ({ id: c.const, name: c.title ?? "", kind: c.kind, lasts: c.lasts, covers: c.covers }));
  const offered = offeredOf(all, whole);
  const tap = useSteadyTap(ev.fingerprint ?? ev.elicitationId, interactive);
  const why = useId();
  const [seen, setSeen] = useState(ev.fingerprint);
  const [changed, setChanged] = useState(false);
  if (seen !== ev.fingerprint) {
    setSeen(ev.fingerprint);
    setChanged(true);
  }
  const verb = verbOf(all.find((c) => c.id === content?.choice) ?? {});
  const outcome = status === "answered" ? (verb ? t(`done.${verb}`) : t("done.other")) : late ? t("done.elsewhere") : status === "expired" ? t("not.other") : status === "cancelled" ? t("not.stopped") : status ? t("done.reject") : null;
  const button = (key: string, label: string, lasts: string | null, name: string | null, yes: boolean, then: () => void, light = false) => (
    <button
      key={key}
      type="button"
      data-testid="permission-choice"
      disabled={sending}
      // Shut without `disabled`: a key's place in the card is not lost by it.
      aria-disabled={(light ? tap.shutLight : tap.shut) || (yes && !tap.read) || undefined}
      aria-describedby={yes && !tap.read && tap.long ? why : undefined}
      onClick={tap.press(yes, then, light)}
      className="min-h-11 md:min-h-9 rounded-md border px-3 py-2 text-left text-sm transition-[color,opacity] duration-150 disabled:cursor-not-allowed disabled:opacity-40 aria-disabled:cursor-not-allowed aria-disabled:opacity-40"
      style={{ borderColor: C.borderActive, color: C.textPrimary }}
    >
      <span className="block break-words">{label}</span>
      {lasts && <span className="block text-xs" style={{ color: C.textMuted }}>{lasts}</span>}
      {name && <span className="block break-words text-xs" style={{ color: C.textMuted }}><q>{exact(name)}</q></span>}
    </button>
  );
  const choice = (c: PermissionChoice) => {
    const does = verbOf(c)!;
    const yes = !does.startsWith("reject");
    const reach = reachOf(c);
    return button(c.id, t(does), isLasting(c) ? t(reach.words, { tool: reach.tool }) : null, needsName(c, offered) ? c.name : null, yes, () => void submit("accept", { choice: c.id }), does === "reject");
  };
  const once = offered.filter((c) => !isLasting(c));
  const lasting = offered.filter(isLasting);
  return (
    <div className={TIMELINE_CARD_GUTTER}>
      <div
        ref={tap.card as React.RefObject<HTMLDivElement | null>}
        data-permission-open={interactive || undefined}
        data-testid="elicitation-card"
        data-status={status ?? "open"}
        role="group"
        aria-label={t("heading")}
        className="flex flex-col gap-3 rounded-lg px-3 py-3"
        style={{ border: `1px solid ${interactive ? C.warning : C.border}`, background: interactive ? C.bgElevated : "transparent" }}
      >
        <p className="text-sm" style={{ color: C.textPrimary }}>{t("heading")}</p>
        <div ref={tap.wanted} data-testid="permission-wanted" className="flex flex-col gap-2 whitespace-pre-wrap break-words font-mono text-xs [overflow-wrap:anywhere]" style={{ color: C.textPrimary }}>
          {title && <p>{title}</p>}
          {command && <p className="rounded-md px-3 py-2" style={{ background: C.bgBase }}>{command}</p>}
          {rest.map(([name, value]) => <p key={name}><span style={{ color: C.textMuted }}>{fieldWord(name) ? t(`field.${fieldWord(name)!}`) : name}: </span>{value}</p>)}
        </div>
        {interactive && !whole && <p className="text-xs" style={{ color: C.warning }}>{t("unseen")}</p>}
        {interactive && changed && <p role="status" className="text-xs" style={{ color: C.warning }}>{t("again")}</p>}
        {interactive && (
          <div data-buttons ref={tap.buttons} {...tap.watch} className="flex flex-col gap-3">
          <div className="flex flex-wrap items-start gap-2">
            {once.map(choice)}
            {!once.some((c) => verbOf(c) === "reject") && button("no", t("reject"), null, null, false, () => void submit("decline"), true)}
          </div>
          {lasting.length > 0 && <div className="flex flex-wrap items-start gap-2 border-t pt-3" style={{ borderColor: C.border }}>{lasting.map(choice)}</div>}
          </div>
        )}
        {/* Under the buttons, so that it moves none of them; its place stays when it has been read. */}
        {interactive && tap.long && whole && <p id={why} className={tap.read ? "invisible text-xs" : "text-xs"} style={{ color: C.warning }}>{t("readFirst")}</p>}
        {outcome && <p data-testid="elicitation-outcome" className="text-xs" style={{ color: C.textMuted }}>{outcome}</p>}
      </div>
    </div>
  );
}

/** The agent's plan, all of it: approved only by somebody who had its beginning
 *  and its end in sight. */
function PlanElicitation({ plan, ...props }: ElicitationCardProps & { plan: Plan }) {
  const { ev } = props;
  const t = useTranslations("chat.plan");
  const q = useTranslations("chat.question");
  const { status, interactive, sending, submit, content } = useAnswer(props);
  const tap = useSteadyTap(ev.fingerprint ?? ev.elicitationId, interactive);
  const why = useId();
  const chosen = planChoice(plan, content);
  const word = planWord(chosen);
  const outcome = props.result?.reason === "plan_changed" ? t("changed") : status === "answered" ? (word ? t(`done.${word}`) : chosen ? <q>{exact(chosen.title)}</q> : q("answered")) : status === "cancelled" ? q("cancelledStopped") : status ? q(status) : props.agentId == null ? q("waiting") : null;
  /** Whatever is not known to change nothing has to be read first. */
  const button = (key: string, words: React.ReactNode, reads: boolean, then: () => void, light = false) => (
    <button
      key={key}
      type="button"
      data-testid={key === "cancel" ? "elicitation-skip" : "plan-choice"}
      data-stops={key === "cancel" || undefined}
      disabled={sending}
      aria-disabled={(light ? tap.shutLight : tap.shut) || (reads && !tap.read) || undefined}
      aria-describedby={reads && !tap.read && tap.long ? why : undefined}
      onClick={tap.press(reads, then, light)}
      className="min-h-11 md:min-h-9 max-w-full min-w-0 [overflow-wrap:anywhere] rounded-md border px-3 py-2 text-left text-sm transition-[color,opacity] duration-150 disabled:cursor-not-allowed disabled:opacity-40 aria-disabled:cursor-not-allowed aria-disabled:opacity-40"
      style={{ borderColor: C.borderActive, color: C.textPrimary }}
    >
      {words}
    </button>
  );
  return (
    <div className={TIMELINE_CARD_GUTTER}>
      <div
        ref={tap.card as React.RefObject<HTMLDivElement | null>}
        data-permission-open={interactive || undefined}
        data-testid="elicitation-card"
        data-status={status ?? "open"}
        role="group"
        aria-label={t(planHeading(plan))}
        className="flex flex-col gap-3 rounded-lg px-3 py-3"
        style={{ border: `1px solid ${interactive ? C.warning : C.border}`, background: interactive ? C.bgElevated : "transparent" }}
      >
        <p className="text-sm" style={{ color: C.textPrimary }}>{t(planHeading(plan))}</p>
        {/* Open it stands there in full; afterwards it folds like any long text. */}
        <div ref={tap.wanted} data-testid="plan-wanted" className="flex min-w-0 flex-col gap-2 break-words text-sm">
          {plan.title && <p className="whitespace-pre-wrap font-semibold">{exact(plan.title)}</p>}
          {plan.body && (interactive ? <p data-plan className="whitespace-pre-wrap [overflow-wrap:anywhere]">{plan.body}</p> : <ClampedContent text={plan.body} testId="elicitation-message" className="text-sm leading-snug" style={{ color: C.textSecondary }}><p className="whitespace-pre-wrap [overflow-wrap:anywhere]">{plan.body}</p></ClampedContent>)}
        </div>
        {interactive && plan.closed && <p className="text-xs" style={{ color: C.warning }}>{t(plan.closed)}</p>}
        {interactive && (
          <div ref={tap.buttons} {...tap.watch} className="flex flex-col gap-3">
            <div className="flex flex-wrap items-start gap-2">
              {plan.choices.map((c) => {
                const known = planWord(c);
                return button(c.const, known ? t(known) : <q>{exact(c.title)}</q>, known !== "refine", () => void submit("accept", { [plan.field!.key]: c.const }), known === "refine");
              })}
              {button("cancel", q("cancelStops"), false, () => void submit("cancel"))}
            </div>
          </div>
        )}
        {/* Under the buttons, so that it moves none of them; its place stays when it has been read. */}
        {interactive && tap.long && !plan.closed && <p id={why} className={tap.read ? "invisible text-xs" : "text-xs"} style={{ color: C.warning }}>{t(planRead(plan))}</p>}
        {outcome && <p data-testid="elicitation-outcome" className="text-xs" style={{ color: C.textMuted }}>{outcome}</p>}
      </div>
    </div>
  );
}

function QuestionElicitation(props: ElicitationCardProps) {
  const { ev, agentId } = props;
  const t = useTranslations("chat.question");
  const { status, open, interactive, sending: under, submit, content: said } = useAnswer(props);
  const just = useJustAnswered();
  const fields = useMemo(() => fieldsOf(ev), [ev]);
  const oneTap = isOneTap(fields);
  // One tap answers it: then it has the guard of a permission. Else only sending
  // waits a moment.
  const tap = useSteadyTap(ev.fingerprint ?? ev.elicitationId, interactive && oneTap);
  const sending = under || (just && !oneTap);
  const guard = (then: () => void, light = false) => (oneTap ? tap.press(false, then, light) : then);
  const shut = oneTap && tap.shut;
  const count = countedOf(ev);
  const heading = count ? t("count", { count }) : ev.message;
  const [answers, setAnswers] = useState<Answers>({});
  const [otherOpen, setOtherOpen] = useState<Record<string, boolean>>({});

  function pick(field: Field, value: string | boolean) {
    if (oneTap) {
      void submit("accept", { [field.key]: value });
      return;
    }
    setAnswers((prev) => {
      if (field.prop.type === "array") {
        const current = Array.isArray(prev[field.key]) ? (prev[field.key] as string[]) : [];
        const next = current.includes(value as string)
          ? current.filter((v) => v !== value)
          : [...current, value as string];
        return { ...prev, [field.key]: next };
      }
      return { ...prev, [field.key]: value };
    });
  }

  const required = ev.schema.required ?? [];
  const canSend =
    !sending &&
    required.every((key) => hasValue(answers[key])) &&
    Object.values(answers).some(hasValue);

  function sendForm() {
    const content: Answers = {};
    for (const [key, value] of Object.entries(answers)) {
      if (hasValue(value)) content[key] = typeof value === "string" ? value.trim() : value;
    }
    void submit("accept", content);
  }

  const settledText = (() => {
    if (status === "answered") {
      const words = summarize(said, t("yes"), t("no"));
      return words ? t("answeredWith", { answer: words }) : t("answered");
    }
    if (status === "declined") return t("declined");
    if (status === "cancelled") return ev.planApproval ? t("cancelledStopped") : t("cancelled");
    if (status === "expired") return t("expired");
    return agentId == null ? t("waiting") : null;
  })();

  return (
    <div className={TIMELINE_CARD_GUTTER}>
      <div
        ref={tap.card as React.RefObject<HTMLDivElement | null>}
        data-testid="elicitation-card"
        data-status={status ?? "open"}
        role="group"
        aria-label={t("aria")}
        className="flex flex-col gap-3 rounded-lg px-3 py-3"
        style={{
          border: `1px solid ${interactive ? C.warning : C.border}`,
          background: interactive ? C.bgElevated : "transparent",
        }}
      >
        <div className="flex items-start gap-2">
          {/* One text line high, so the icon sits on the first line. */}
          <span className="flex h-5 shrink-0 items-center" aria-hidden="true">
            <MessageCircleQuestion size={15} style={{ color: interactive ? C.warning : C.textMuted }} />
          </span>
          {/* One column for text AND its "Show more": ClampedContent renders
              the toggle as a sibling, which in this row became a second
              column squeezing the text (live, 390 px). Plans arrive as
              markdown (# title, lists, code) — rendered, not raw. */}
          <div className="min-w-0 flex-1">
            <ClampedContent
              text={heading}
              testId="elicitation-message"
              className="break-words text-sm leading-snug"
              style={{ color: open ? C.textPrimary : C.textSecondary }}
            >
              <MarkdownContent content={heading} compact />
            </ClampedContent>
          </div>
        </div>

        {interactive && (
        <div ref={tap.buttons} {...tap.watch} className="flex flex-col gap-3">
        {fields.map((field) => (
            <FieldInput
              key={field.key}
              field={field}
              showTitle={fields.length > 1 || (field.prop.title ?? "") !== ev.message}
              value={answers[field.key]}
              otherValue={field.otherKey ? (answers[field.otherKey] as string | undefined) : undefined}
              otherOpen={!!otherOpen[field.key]}
              disabled={sending}
              oneTap={oneTap}
              onPick={(v) => pick(field, v)}
              onText={(v) => setAnswers((prev) => ({ ...prev, [field.key]: v }))}
              onOpenOther={() => setOtherOpen((prev) => ({ ...prev, [field.key]: true }))}
              guard={guard}
              shut={shut}
              onOther={(v) => field.otherKey && setAnswers((prev) => ({ ...prev, [field.otherKey!]: v }))}
            />
          ))}

          <div className="flex flex-wrap items-center gap-2">
            {(!oneTap || Object.values(otherOpen).some(Boolean)) && (
              <button
                type="button"
                data-testid="elicitation-send"
                disabled={!canSend}
                onClick={sendForm}
                className="min-h-11 md:min-h-9 rounded-md px-4 text-sm font-medium transition-colors disabled:cursor-not-allowed disabled:opacity-40"
                style={{ background: C.accent, color: C.onAccent }}
              >
                {t("send")}
              </button>
            )}
            <button
              type="button"
              data-testid="elicitation-skip"
              data-stops={ev.planApproval || undefined}
              disabled={sending}
              aria-disabled={(oneTap && (ev.planApproval ? tap.shut : tap.shutLight)) || undefined}
              onClick={guard(() => void submit("cancel"), !ev.planApproval)}
              className="aria-disabled:cursor-not-allowed aria-disabled:opacity-40 min-h-11 md:min-h-9 rounded-md px-3 text-sm transition-colors hover:bg-[var(--color-bg-hover)] disabled:opacity-40"
              style={{ color: C.textSecondary }}
            >
              {/* Plan approval: omp reads a plain cancel as "keep planning"
                  and asks again at once — the daemon then also stops the
                  turn, and the button says so (live 13.10.2026). */}
              {ev.planApproval ? t("cancelStops") : t("skip")}
            </button>
          </div>
        </div>
        )}

        {settledText && (
          <p data-testid="elicitation-outcome" className="text-xs" style={{ color: C.textMuted }}>
            {settledText}
          </p>
        )}
      </div>
    </div>
  );
}

interface FieldInputProps {
  field: Field;
  showTitle: boolean;
  value: Answers[string] | undefined;
  otherValue: string | undefined;
  otherOpen: boolean;
  disabled: boolean;
  oneTap: boolean;
  onPick: (value: string | boolean) => void;
  /** One tap answers: only a press that was meant does. */
  guard: (then: () => void) => (e: React.MouseEvent) => void;
  shut: boolean;
  onText: (value: string) => void;
  onOpenOther: () => void;
  onOther: (value: string) => void;
}

function FieldInput({
  field, showTitle, value, otherValue, otherOpen, disabled, oneTap,
  onPick, guard, shut, onText, onOpenOther, onOther,
}: FieldInputProps) {
  const t = useTranslations("chat.question");
  const { prop, choices } = field;
  const title = prop.title?.trim();
  const recommended = typeof prop.default === "string" ? prop.default : null;

  const choiceButton = (key: string, label: string, val: string | boolean, hint?: string) => {
    const selected = Array.isArray(value) ? value.includes(val as string) : value === val;
    const isRecommended = recommended != null && val === recommended;
    return (
      <button
        key={key}
        type="button"
        disabled={disabled}
        aria-pressed={oneTap ? undefined : selected}
        data-testid="elicitation-choice"
        data-recommended={isRecommended || undefined}
        title={hint}
        aria-disabled={shut || undefined}
        onClick={guard(() => onPick(val))}
        className="aria-disabled:cursor-not-allowed aria-disabled:opacity-40 min-h-11 md:min-h-9 rounded-md border px-3 text-left text-sm transition-colors disabled:cursor-not-allowed disabled:opacity-40"
        style={{
          borderColor: selected || isRecommended ? C.borderAccent : C.borderActive,
          background: selected ? C.accentSubtle : "transparent",
          color: C.textPrimary,
        }}
      >
        {label}
        {isRecommended && (
          <span className="ml-2 text-xs" style={{ color: C.textMuted }}>
            {t("recommended")}
          </span>
        )}
      </button>
    );
  };

  return (
    <div className="flex flex-col gap-2" data-testid={`elicitation-field-${field.key}`}>
      {showTitle && title && (
        <div className="text-sm" style={{ color: C.textSecondary }}>
          {title}
          {prop.description && (
            <span className="ml-2 text-xs" style={{ color: C.textMuted }}>
              {prop.description}
            </span>
          )}
        </div>
      )}

      {prop.type === "boolean" ? (
        <div className="flex flex-wrap gap-2">
          {choiceButton("yes", t("yes"), true)}
          {choiceButton("no", t("no"), false)}
        </div>
      ) : choices.length > 0 ? (
        <div className="flex flex-wrap gap-2">
          {choices.map((c) => choiceButton(c.const, c.title, c.const, c.description))}
          {field.otherKey && !otherOpen && (
            <button
              type="button"
              disabled={disabled}
              data-testid="elicitation-other"
              onClick={onOpenOther}
              className="min-h-11 md:min-h-9 rounded-md px-3 text-sm transition-colors hover:bg-[var(--color-bg-hover)]"
              style={{ color: C.textSecondary }}
            >
              {t("other")}
            </button>
          )}
        </div>
      ) : (
        <textarea
          data-testid="elicitation-text"
          disabled={disabled}
          rows={2}
          value={typeof value === "string" ? value : ""}
          placeholder={prop.description ?? t("placeholder")}
          aria-label={title ?? t("placeholder")}
          onChange={(e) => onText(e.target.value)}
          className="w-full resize-y rounded-md border px-3 py-2 text-sm outline-none"
          style={{ borderColor: C.borderActive, background: C.bgBase, color: C.textPrimary }}
        />
      )}

      {field.otherKey && otherOpen && (
        <textarea
          data-testid="elicitation-other-text"
          disabled={disabled}
          rows={2}
          autoFocus
          value={otherValue ?? ""}
          placeholder={t("otherPlaceholder")}
          aria-label={t("other")}
          onChange={(e) => onOther(e.target.value)}
          className="w-full resize-y rounded-md border px-3 py-2 text-sm outline-none"
          style={{ borderColor: C.borderActive, background: C.bgBase, color: C.textPrimary }}
        />
      )}
    </div>
  );
}
