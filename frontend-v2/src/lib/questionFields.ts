/**
 * The fields of a question the agent asked, read from its schema (ACP form):
 * what both chat views build their card from.
 */
import type { ElicitationChoice, ElicitationEvent, ElicitationProperty } from "@/lib/chatTypes";

/** The free text beside a choice has the name of the choice and this. */
const OTHER_SUFFIX = "__other";

export interface Field {
  key: string;
  prop: ElicitationProperty;
  choices: ElicitationChoice[];
  /** The ask tool's free-text twin (`<key>__other`), if offered. */
  otherKey: string | null;
}

function choicesOf(prop: ElicitationProperty): ElicitationChoice[] {
  if (prop.type === "array") return prop.items?.anyOf ?? [];
  if (prop.oneOf?.length) return prop.oneOf;
  return (prop.enum ?? []).map((value) => ({ const: value, title: value }));
}

export function fieldsOf(ev: Pick<ElicitationEvent, "schema">): Field[] {
  const props = ev.schema.properties;
  // omp sends a question without choices as the twin alone: then that is the
  // field. Is it the only question, its words are the message, and the title
  // ("Other") says nothing; beside others the title is all there is.
  const alone = (key: string) => key.endsWith(OTHER_SUFFIX) && !(key.slice(0, -OTHER_SUFFIX.length) in props);
  return Object.keys(props)
    .filter((key) => !key.endsWith(OTHER_SUFFIX) || alone(key))
    .map((key) => ({
      key,
      prop: alone(key) && Object.keys(props).length === 1 ? { ...props[key], title: undefined } : props[key],
      choices: choicesOf(props[key]),
      otherKey: `${key}${OTHER_SUFFIX}` in props ? `${key}${OTHER_SUFFIX}` : null,
    }));
}

/**
 * How many questions there are, when the heading says nothing but that
 * (`counted`, a sign of the server): then the app says it in its own words. Null: the
 * heading is shown as it is. It is never guessed from the words themselves.
 */
export function countedOf(ev: { counted?: unknown; schema?: ElicitationEvent["schema"] | null }): number | null {
  return (ev.counted === true && ev.schema && fieldsOf({ schema: ev.schema }).length) || null;
}

/** What the operator answered, in words — for the settled card. */
export function summarize(
  content: Record<string, unknown> | null | undefined,
  yes: string,
  no: string,
): string {
  if (!content) return "";
  return Object.values(content)
    .map((v) => {
      if (typeof v === "boolean") return v ? yes : no;
      if (Array.isArray(v)) return v.filter((x) => typeof x === "string").join(", ");
      return typeof v === "string" || typeof v === "number" ? String(v).trim() : "";
    })
    .filter(Boolean)
    .join(" · ");
}
