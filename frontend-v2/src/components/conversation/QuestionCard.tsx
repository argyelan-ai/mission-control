"use client";

/**
 * A question of the agent, answered in the chat (ACP form). Built from the
 * question's own schema, with the field logic of the old chat's card
 * (`ElicitationCard`: `fieldsOf`). One tap where one tap is enough.
 */
import { useContext, useId, useMemo, useState } from "react";
import { useTranslations } from "next-intl";
import { IconCheck } from "@tabler/icons-react";
import { Button } from "@/components/foundation/Button";
import { Input } from "@/components/foundation/Input";
import { Spinner } from "@/components/foundation/Indicators";
import { answeredHere, useJustAnswered, useSteadyTap } from "@/hooks/useSteadyTap";
import { plain } from "@/lib/chatCore/steps";
import type { RequestEvent } from "@/lib/chatCore/types";
import { planOf } from "@/lib/plan";
import { cn } from "@/lib/utils";
import { LineButton } from "./LineButton";
import { Prose } from "./Prose";
import { MayWrite } from "./PermissionCard";
import { PlanCard } from "./PlanCard";
import { countedOf } from "@/lib/questionFields";
import { choiceLabel, isRequired, questionFields } from "./question";

export type AnswerFn = (key: string, action: "accept" | "decline" | "cancel", content?: Record<string, unknown>, question?: string | null) => Promise<boolean>;
type Value = string | boolean | string[];

const filled = (v: Value | undefined) => typeof v === "boolean" || (Array.isArray(v) ? v.length > 0 : !!v?.trim());

/** `id`: the key of the request's entry; it is answered by it. */
export function QuestionCard(props: { id: string; inField?: boolean; request: RequestEvent; onAnswer: AnswerFn }) {
  const { request } = props;
  const plan = useMemo(() => (request.plan_approval ? planOf({ message: request.message, schema: request.schema, title: request.plan_title, cut: request.plan_cut }) : null), [request]);
  return plan ? <PlanCard id={props.id} plan={plan} fingerprint={request.fingerprint ?? null} onAnswer={props.onAnswer} /> : <FormCard {...props} />;
}

function FormCard({ id, request, inField = false, onAnswer }: { id: string; /** It is the one the message field answers. */ inField?: boolean; request: RequestEvent; onAnswer: AnswerFn }) {
  const t = useTranslations("chat.question");
  const more = useTranslations("conversation.question");
  const fields = useMemo(() => questionFields(request), [request]);
  const [chosen, setValues] = useState<Record<string, Value>>({});
  // It can come anew under the same key: what is no choice any more is not
  // chosen, and what still is was chosen for the one before.
  const values = useMemo(() => Object.fromEntries(Object.entries(chosen).flatMap(([key, v]): [string, Value][] => {
    const f = fields.find((x) => x.key === key || x.otherKey === key);
    if (!f) return [];
    if (key === f.otherKey || typeof v === "boolean" || !f.choices.length) return [[key, v]];
    const still = (x: string) => f.choices.some((c) => c.const === x);
    return Array.isArray(v) ? [[key, v.filter(still)]] : still(v) ? [[key, v]] : [];
  })), [chosen, fields]);
  const print = request.fingerprint ?? null;
  const [seen, setSeen] = useState(print);
  const [again, setAgain] = useState(false);
  if (seen !== print) {
    setSeen(print);
    setAgain(Object.values(chosen).some(filled));
  }
  const [sending, setBusy] = useState(false);
  const just = useJustAnswered();
  const may = useContext(MayWrite);
  const below = inField && may;
  const base = useId();
  const [only] = fields;
  const count = countedOf(request);
  const oneTap = fields.length === 1 && (!only.otherKey || below) && (only.prop.type === "boolean" || (only.prop.type === "string" && only.choices.length > 0));
  // One tap answers it: then it has the guard of a permission. Else what is chosen
  // stands there to be looked at, and only sending waits a moment.
  const tap = useSteadyTap(print, may && oneTap);
  const busy = sending || (just && !oneTap);
  const guarded = (then: () => void, light = false) => (oneTap ? tap.press(false, then, light) : then);
  const shut = { "aria-disabled": (oneTap && tap.shut) || undefined };
  const missing = fields.filter((f) => isRequired(request, f, fields.length) && !filled(values[f.key]) && !(f.otherKey !== null && filled(values[f.otherKey]))).length;
  // Nothing has to be answered, but an empty form is no answer.
  const nothing = !Object.values(values).some(filled);
  const numbers = new Set(fields.filter((f) => f.prop.type === ("number" as string) || f.prop.type === ("integer" as string)).map((f) => f.key));
  const said = () => Object.fromEntries(Object.entries(values).filter(([, v]) => filled(v)).map(([k, v]) => [k, numbers.has(k) ? Number(v) : typeof v === "string" ? v.trim() : v]));

  const submit = async (action: "accept" | "cancel", content?: Record<string, unknown>) => {
    if (busy) return;
    answeredHere();
    setBusy(true);
    // It stays closed after a yes: the card goes when the answer is stored.
    if (!(await onAnswer(id, action, content, request.fingerprint))) setBusy(false);
  };
  const pick = (key: string, value: string | boolean, many: boolean) => {
    setAgain(false);
    if (oneTap) return void submit("accept", { [key]: value });
    setValues((v) => {
      if (!many) return { ...v, [key]: value };
      const held = (v[key] as string[] | undefined) ?? [];
      return { ...v, [key]: held.includes(value as string) ? held.filter((x) => x !== value) : [...held, value as string] };
    });
  };

  return (
    <section data-waits={may || undefined} ref={tap.card} aria-label={t("aria")} className="flex min-w-0 flex-col gap-3 rounded-xl hairline border-ui-warn/50 bg-ui-card p-4 wrap-anywhere">
      <Prose text={count ? t("count", { count }) : request.message ?? ""} />
      {again ? <p role="status" className="text-sm text-ui-warn">{more("again")}</p> : null}
      <div data-buttons ref={tap.buttons} {...tap.watch} className="flex min-w-0 flex-col gap-3">
      {fields.map((f) => {
        const many = f.prop.type === "array";
        const options = f.prop.type === "boolean" ? [{ const: true, title: t("yes"), description: undefined }, { const: false, title: t("no"), description: undefined }] : f.choices.map((c) => ({ ...c, title: choiceLabel(f, c.const), description: c.description && plain(c.description) }));
        const value = values[f.key];
        return (
          <fieldset key={f.key} disabled={busy || !may} className="flex min-w-0 flex-col gap-2">
            {(f.prop.title ?? f.prop.description ?? request.message ?? "") !== (request.message ?? "") ? <legend className="pb-2 text-sm text-ui-muted-foreground">{plain(f.prop.title ?? f.prop.description ?? "")}{many ? ` · ${more("several")}` : isRequired(request, f, fields.length) ? "" : ` · ${more("optional")}`}</legend> : null}
            {options.length ? (
              <div className="flex flex-col gap-2 md:flex-row md:flex-wrap">
                {options.map((o) => {
                  const on = many ? ((value as string[] | undefined) ?? []).includes(o.const as string) : value === o.const;
                  return (
                    <Button key={String(o.const)} variant="outline" aria-pressed={oneTap ? undefined : on} {...shut} onClick={guarded(() => pick(f.key, o.const, many))} className={cn("transition-opacity duration-150 aria-disabled:cursor-not-allowed aria-disabled:opacity-40 h-auto min-h-9 max-w-full min-w-0 shrink justify-start px-3 py-2 text-left whitespace-normal wrap-anywhere", on && "bg-ui-muted")}>
                      <span className="min-w-0 flex-1">
                        <span className="block">{o.title}{f.prop.default === o.const ? <span className="font-normal text-ui-muted-foreground"> · {t("recommended")}</span> : null}</span>
                        {o.description ? <span className="block text-xs font-normal text-ui-muted-foreground">{o.description}</span> : null}
                      </span>
                      {on && !oneTap ? <IconCheck aria-hidden stroke={1.75} /> : null}
                    </Button>
                  );
                })}
              </div>
            ) : below ? (
              <p className="text-sm text-ui-muted-foreground">{more("below")}</p>
            ) : (
              <Input id={`${base}-${f.key}`} aria-label={f.prop.title ?? t("placeholder")} type={numbers.has(f.key) ? "number" : undefined} step={f.prop.type === ("integer" as string) ? 1 : "any"} placeholder={t("placeholder")} value={(value as string) ?? ""} onChange={(e) => setValues((v) => ({ ...v, [f.key]: e.target.value }))} />
            )}
            {f.otherKey && below ? <p className="text-sm text-ui-muted-foreground">{more("orBelow")}</p> : f.otherKey ? <Input aria-label={t("other")} placeholder={t("otherPlaceholder")} value={(values[f.otherKey] as string) ?? ""} onChange={(e) => setValues((v) => ({ ...v, [f.otherKey!]: e.target.value }))} /> : null}
          </fieldset>
        );
      })}
      {may ? <div className="flex flex-wrap items-center justify-end gap-2">
        {sending ? <Spinner className="mr-auto" /> : !oneTap && !below && (missing || nothing) ? <span className="w-full text-xs text-ui-muted-foreground">{missing ? more("missing", { count: missing }) : more("none")}</span> : null}
        <LineButton size="md" className="text-ui-muted-foreground transition-opacity duration-150 aria-disabled:cursor-not-allowed aria-disabled:opacity-40" disabled={busy} aria-disabled={(oneTap && (request.plan_approval ? tap.shut : tap.shutLight)) || undefined} onClick={guarded(() => void submit("cancel"), !request.plan_approval)}>{request.plan_approval ? t("cancelStops") : t("skip")}</LineButton>
        {oneTap || below ? null : (
          <Button variant="primary" className="h-auto min-h-9 max-w-full min-w-0 shrink py-1.5 whitespace-normal" disabled={busy || missing > 0 || nothing} onClick={() => void submit("accept", said())}>
            {t("send")}
          </Button>
        )}
      </div> : null}
      </div>
    </section>
  );
}
