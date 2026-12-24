/**
 * The agent has a plan and asks whether it may carry it out: what both chat
 * views show of it. The words of the known choices are the app's, by their
 * `code`; one without a code keeps the agent's own words, marked as such.
 */
import { exact, isVisible } from "@/lib/chatCore/steps";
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
  const sure = !!name || !!field?.choices.some((c) => planWord(c));
  // One that is not complete can only be sent back.
  // One without a name (and not known by its code and value) would be an empty button.
  const choices = (field?.choices ?? []).filter((c) => (!missing || planWord(c) === "refine") && (planWord(c) || isVisible(c.title?.replace(/[\u200c\u200d]/g, ""))));
  return { title: name, body: exact(body), sure, closed: field && !missing ? null : !sure ? "unsure" : missing ? "cut" : "odd", field, choices };
}

/** What a code is believed for: its word, and the value that goes with it. A code alone
 *  is not enough: with the codes swapped, a tap on "Keep planning" would send the yes. */
const KNOWN = { plan_approve: ["approve", "Approve and execute"], plan_refine: ["refine", "Refine plan"] } as const;
/** The app's word for a choice, when its code and its value both say so. Null: its
 *  own title is all there is, and it counts as one that has to be read. */
export const planWord = (c: Pick<ElicitationChoice, "code" | "const"> | undefined): "approve" | "refine" | null => {
  const known = c?.code && Object.hasOwn(KNOWN, c.code) ? KNOWN[c.code as keyof typeof KNOWN] : null;
  return known && c?.const === known[1] ? known[0] : null;
};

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
