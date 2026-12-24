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
  /** Something says that it is a plan: its name, or a known choice. Else it can be any
   *  question of a tool, and nothing more is claimed. */
  sure: boolean;
  /** Why nobody can approve it: something of it is missing, or it is asked for in a
   *  form this app does not know. `unsure`: the same, and it may be no plan at all. In
   *  plan mode the program's side takes every question for one, to be safe. */
  closed: "cut" | "odd" | "unsure" | null;
  field: Field | null;
  choices: ElicitationChoice[];
}

interface Asks {
  message?: string | null;
  schema?: ElicitationSchema | null;
  title?: string | null;
  cut?: boolean;
}

/** Every way to end a line. */
const LINE_ENDS = /\r\n?|[\u0085\u2028\u2029]/g;

/** A plan is always shown as one, also when it is asked for in a form nobody
 *  expects: then nothing approves it. */
export function planOf({ message, schema, title, cut = false }: Asks): Plan {
  const fields = schema ? fieldsOf({ schema }) : [];
  const field = fields.length === 1 && fields[0].prop.type === "string" && (fields[0].choices.length || cut) ? fields[0] : null;
  // All of it as plain text, never as markdown: that swallows lines (a comment, a
  // reference) and hides where a link leads, and what is approved has to be seen.
  const text = (message ?? "").replace(LINE_ENDS, "\n");
  const name = title?.trim() ? title : null;
  const at = text.indexOf("\n");
  // The program's own sentence is the first line and says no more than the name. It
  // goes only when the name came by itself; its words are not looked at.
  const body = name && at >= 0 ? text.slice(at + 1) : name ? "" : text;
  // Without the plan itself there is nothing anybody could have read.
  const missing = cut || at < 0 || !body.trim();
  // Its name and the known choices come from the program's own question about a plan.
  // Without them it can be one, or any question of a tool: neither may be claimed.
  const sure = !!name || !!field?.choices.some((c) => c.code);
  // One that is not complete can only be sent back.
  const choices = (field?.choices ?? []).filter((c) => !missing || c.code === "plan_refine");
  return { title: name, body: exact(body), sure, closed: field && !missing ? null : !sure ? "unsure" : missing ? "cut" : "odd", field, choices };
}

const WORDS = { plan_approve: "approve", plan_refine: "refine" } as const;
/** The app's word for a choice. Null: its own title is all there is. */
export const planWord = (c: Pick<ElicitationChoice, "code"> | undefined): "approve" | "refine" | null => (c?.code && Object.hasOwn(WORDS, c.code) ? WORDS[c.code as keyof typeof WORDS] : null);

/** What stands above it. */
export const planHeading = (plan: Plan): "heading" | "asks" => (plan.sure ? "heading" : "asks");
/** Why its choices are still shut. */
export const planRead = (plan: Plan): "readFirst" | "readAll" => (plan.sure ? "readFirst" : "readAll");

/** The choice that was answered with. */
export const planChoice = (plan: Plan, answer: unknown): ElicitationChoice | undefined => {
  const { field } = plan;
  const value = field && (answer as Record<string, unknown> | null | undefined)?.[field.key];
  return field?.choices.find((c) => c.const === value);
};
