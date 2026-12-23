/** What a question takes, read from its schema — never from who asked. */
import { fieldsOf } from "@/components/chat/ElicitationCard";
import { plain } from "@/lib/chatCore/steps";
import type { ElicitationEvent } from "@/lib/chatTypes";
import type { RequestEvent } from "@/lib/chatCore/types";

export type Field = ReturnType<typeof fieldsOf>[number];

export const questionFields = (request: RequestEvent): Field[] =>
  request.type === "question" && request.schema ? fieldsOf({ schema: request.schema } as ElicitationEvent) : [];

/**
 * The field that takes free words, if the question has exactly one place for
 * them. A choice takes no others: the chat daemon refuses what was not offered
 * (`validate_content`), unless the question brings its own "other" field.
 * With several questions nobody could tell which one a text answers.
 */
export function freeField(request: RequestEvent): string | null {
  const fields = questionFields(request);
  if (fields.length !== 1) return null;
  const [only] = fields;
  return only.otherKey ?? (only.prop.type === "string" && only.choices.length === 0 ? only.key : null);
}

/** One question, answered in words: the message field is where it is answered,
 *  so its card has no field of its own. */
export function isFieldQuestion(request: RequestEvent): boolean {
  const fields = questionFields(request);
  return fields.length === 1 && fields[0].prop.type === "string" && fields[0].choices.length === 0;
}

/** Has to be answered: what the schema asks for, and the only question there
 *  is. Everything else is an offer. */
export const isRequired = (request: RequestEvent, field: Field, count: number): boolean => count === 1 || (request.schema?.required ?? []).includes(field.key);

const looks = (s: string) => s.normalize("NFKC").replace(/\s+/g, " ").trim().toLowerCase();
/** What stands on the button of a choice. Two that read the same are told apart
 *  by the values behind them. */
export function choiceLabel(field: Field, value: string): string {
  const title = plain(field.choices.find((c) => c.const === value)?.title ?? value);
  const twins = field.choices.filter((c) => looks(plain(c.title)) === looks(title)).length > 1;
  return twins ? `${title.trim()} (${plain(value)})` : title;
}

/** The answer in the words the operator saw, not in the values behind them. */
export function answerWords(request: RequestEvent, yes: string, no: string): string {
  const given = (request.answer ?? {}) as Record<string, unknown>;
  const said = questionFields(request).flatMap((f) => {
    const title = (v: unknown) => choiceLabel(f, String(v));
    const value = given[f.key];
    const other = f.otherKey ? given[f.otherKey] : null;
    const words = typeof value === "boolean" ? [value ? yes : no] : Array.isArray(value) ? [value.map(title).join(", ")] : value == null ? [] : [title(value)];
    return typeof other === "string" ? [...words, plain(other)] : words;
  });
  return said.map((w) => w.trim()).filter(Boolean).join(" · ");
}
