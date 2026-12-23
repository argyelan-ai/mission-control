/**
 * The agent has a plan and asks whether it may carry it out: what both chat
 * views show of it. The words of the known choices are the app's, by their
 * `code`; one without a code keeps the agent's own words, marked as such.
 */
import { exact } from "@/lib/chatCore/steps";
import { fieldsOf, type Field } from "@/lib/questionFields";
import type { ElicitationChoice, ElicitationSchema } from "@/lib/chatTypes";

export interface Plan {
  /** Its name, if the agent's program said it by itself. */
  title: string | null;
  /** All of it, with signs that cannot be seen written out. */
  body: string;
  /** Something of it is missing, so nobody can approve it. */
  cut: boolean;
  field: Field;
  choices: ElicitationChoice[];
}

interface Asks {
  message?: string | null;
  schema?: ElicitationSchema | null;
  title?: string | null;
  cut?: boolean;
}

/** Null: not a question with one choice; then it is shown as any other. */
export function planOf({ message, schema, title, cut = false }: Asks): Plan | null {
  const fields = schema ? fieldsOf({ schema }) : [];
  if (fields.length !== 1 || fields[0].prop.type !== "string" || (!fields[0].choices.length && !cut)) return null;
  const [field] = fields;
  // All of it as plain text, never as markdown: that swallows lines (a comment, a
  // reference) and hides where a link leads, and what is approved has to be seen.
  const text = (message ?? "").replace(/\r\n/g, "\n");
  const name = title?.trim() || null;
  const at = text.indexOf("\n");
  // The program's own sentence is the first line and says no more than the name. It
  // goes only when the name came by itself; its words are not looked at.
  const body = (name && at >= 0 ? text.slice(at + 1) : name ? "" : text).trim();
  // Without the plan itself there is nothing anybody could have read.
  const whole = !cut && at >= 0 && !!body;
  // A plan that is not complete can only be sent back.
  const choices = field.choices.filter((c) => whole || c.code === "plan_refine");
  return { title: name, body: exact(body), cut: !whole, field, choices };
}

const WORDS = { plan_approve: "approve", plan_refine: "refine" } as const;
/** The app's word for a choice. Null: its own title is all there is. */
export const planWord = (c: Pick<ElicitationChoice, "code"> | undefined): "approve" | "refine" | null => (c?.code && Object.hasOwn(WORDS, c.code) ? WORDS[c.code as keyof typeof WORDS] : null);

/** The choice that was answered with. */
export const planChoice = (plan: Plan, answer: unknown): ElicitationChoice | undefined => {
  const value = (answer as Record<string, unknown> | null | undefined)?.[plan.field.key];
  return plan.field.choices.find((c) => c.const === value);
};
