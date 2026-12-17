/**
 * Approval cards speak the UI language, never the backend's. Every card the
 * backend creates carries its words as code + params (`payload.i18n`,
 * backend `services/approval_text.py`); the card renders them from the
 * catalog of the viewer's language. The backend sentence is only the fallback
 * for old rows without a code. Renders with the REAL next-intl provider (the
 * global test mock only knows the English catalog).
 */
import { describe, it, expect, vi } from "vitest";
import { render } from "@testing-library/react";
import type { Approval } from "@/lib/types";
import en from "../../../../messages/en.json";
import de from "../../../../messages/de.json";

vi.mock("next-intl", async () => vi.importActual("next-intl"));

const { NextIntlClientProvider } = await vi.importActual<typeof import("next-intl")>("next-intl");
const { ApprovalCard } = await import("../ApprovalCard");
const { TaskApprovalCard } = await import("@/components/task/detail/TaskApprovalCard");
const { CODED_PARAMS, ROLE_PARAMS } = await import("@/lib/serverText");

type Locale = "en" | "de";
const CATALOG = { en, de } as const;
const FALLBACK = "BACKEND FALLBACK SENTENCE";

// One row per code: the approval type that carries it and sample params.
const CASES: [string, string, Record<string, string | number>][] = [
  ["spawn_agent", "approval_spawn_agent", { name: "Scout", role: "researcher", reason: "needs web research" }],
  ["clarification_question", "approval_clarification_question", { agent: "worker", question: "Which branch?" }],
  ["blocker_decision", "approval_blocker_decision", { agent: "worker", task: "Fix login" }],
  ["blocker_decision", "approval_blocker_decision_no_agent", { task: "Fix login" }],
  ["blocker_decision", "approval_silent_abort", { agent: "worker", task: "Fix login", minutes: 42 }],
  ["promote_approval", "approval_promote", { task: "Fix login" }],
  ["promote_approval", "approval_promote_policy", { task: "Fix login", policy: "always" }],
  ["promote_approval", "approval_promote_mixed_parent", { task: "Fix login" }],
  ["promote_approval", "approval_promote_missing_credentials", { task: "Fix login" }],
  ["promote_approval", "approval_promote_risky_tags", { task: "Fix login", tags: "deploy, prod" }],
  ["adr_gate", "approval_adr_gate", { pr: 12, documents: "ADR-101 (docs/decisions/101.md)" }],
  ["dependency_zombie", "approval_dependency_zombie", { task: "Fix login", dep: "Schema", status: "failed" }],
  ["review_stuck", "approval_review_stuck", { task: "Fix login", minutes: 90, reviewer: "reviewer" }],
  ["lead_escalation", "approval_lead_escalation", { lead: "lead", task: "Fix login", minutes: 30 }],
  ["review_escalation", "approval_review_escalation", { task: "Fix login", count: 3 }],
  ["loop_gate", "approval_loop_circuit_breaker", { loop: "Nightly", n: 3 }],
  ["loop_gate", "approval_loop_scheduled_gate", { loop: "Nightly", round: 4 }],
  ["group_gate", "approval_group_no_speakers", { group: "Panel" }],
  ["group_gate", "approval_group_circuit_breaker", { group: "Panel", n: 2 }],
  ["group_gate", "approval_group_budget", { group: "Panel", usd: "1.50", tokens: 900 }],
  ["group_gate", "approval_group_waiting", { group: "Panel", question: "Ship it?" }],
  ["group_gate", "approval_group_scheduled_gate", { group: "Panel", round: 5 }],
  ["credential_read", "approval_credential_read", { agent: "worker", sender: "lead", minutes: 30 }],
  ["credential_read", "approval_credential_read_named", { agent: "worker", name: "GitHub", sender: "lead", minutes: 30 }],
  ["credential_read", "approval_credential_read_list", { agent: "worker", sender: "lead", minutes: 30 }],
  ["credential_read", "approval_credential_read_deploy", { agent: "worker", sender: "lead", minutes: 30 }],
  ["import_persona", "approval_import_persona", { user: "admin", name: "Writer", skills: "notes@0123456789ab" }],
  ["import_persona", "approval_import_persona_no_skills", { user: "admin", name: "Writer" }],
  ["comms_continue", "comms_brake", { a: "lead", b: "worker", n: 6 }],
  ["dispatch_escalation", "dispatch_escalation_body", { task: "Fix login", agent: "worker", minutes: 20, reason: "no_ack" }],
  // ADR-110 §8 request kinds: words from the server (place name, target name).
  ["chat_send", "approval_request_chat_send", { place: "Right Hand", target: "worker" }],
  ["chat_new", "approval_request_chat_new", { place: "Right Hand", target: "worker" }],
  ["host_wake", "approval_request_host_wake", { place: "Right Hand", target: "box-one" }],
];

function mk(actionType: string, payload: Record<string, unknown> | null, taskId: string | null = null): Approval {
  return {
    id: "ap-1", board_id: null, task_id: taskId, agent_id: null, action_type: actionType,
    description: FALLBACK, payload, confidence: null, status: "pending", resolved_at: null,
    resolver_note: null, failure_reason: null, expires_at: null, autonomy_level: null,
    created_at: new Date().toISOString(),
  } as unknown as Approval;
}

function at(locale: Locale, path: string): string {
  return path.split(".").reduce<unknown>((o, k) => (o as Record<string, unknown>)[k], CATALOG[locale]) as string;
}

function words(locale: Locale, code: string, params: Record<string, string | number>): string {
  let s = (CATALOG[locale].serverText as Record<string, string>)[code];
  const coded = CODED_PARAMS[code] ?? {};
  const roles = ROLE_PARAMS[code] ?? [];
  for (const [k, v] of Object.entries(params)) {
    const word = coded[k] ? at(locale, `${coded[k]}.${v}`) : roles.includes(k) ? at(locale, `agentRole.${v}`) : String(v);
    s = s.split(`{${k}}`).join(word);
  }
  return s;
}

function renderIn(locale: Locale, node: React.ReactNode) {
  return render(
    <NextIntlClientProvider locale={locale} messages={CATALOG[locale]} timeZone="UTC">
      {node}
    </NextIntlClientProvider>,
  );
}

describe("approval cards render their words in the UI language", () => {
  it("every approval code has words in both catalogs and every one is covered here", () => {
    const codes = (c: Record<string, string>) => Object.keys(c).filter((k) => k.startsWith("approval_")).sort();
    expect(codes(de.serverText)).toEqual(codes(en.serverText));
    const covered = new Set(CASES.map(([, code]) => code));
    expect(codes(en.serverText).filter((c) => !covered.has(c))).toEqual([]);
  });

  describe.each(["en", "de"] as const)("%s", (locale) => {
    it.each(CASES)("%s card (%s) shows the catalog words, not the backend sentence", (type, code, params) => {
      const { container } = renderIn(
        locale,
        <ApprovalCard approval={mk(type, { i18n: { code, params } })} onResolve={() => {}} />,
      );
      const text = container.textContent ?? "";
      expect(text).toContain(words(locale, code, params));
      expect(text).not.toContain(FALLBACK);
      // The badge names the type in the UI language, never the raw action type.
      expect(text).not.toContain(type);
    });
  });

  it.each([
    ["en", "researcher", "New agent requested: “Scout” (Researcher) — needs web research"],
    ["de", "researcher", "Neuer Agent angefragt: „Scout“ (Recherche) — needs web research"], // lang-de-ok: German UI text from de.json
    ["de", "Developer", "Neuer Agent angefragt: „Scout“ (Entwicklung) — needs web research"], // lang-de-ok: German UI text from de.json
    ["de", "web scout", "Neuer Agent angefragt: „Scout“ (web scout) — needs web research"], // lang-de-ok: free-text role stays as written
  ] as const)("the spawn card in %s with role %j reads as one language", (locale, role, expected) => {
    const params = { name: "Scout", role, reason: "needs web research" };
    const { container } = renderIn(
      locale,
      <ApprovalCard approval={mk("spawn_agent", { ...params, scopes: ["chat:write"], i18n: { code: "approval_spawn_agent", params } })} onResolve={() => {}} />,
    );
    expect(container.textContent).toContain(expected);
  });

  it.each([
    ["en", "worker is blocked on “Fix login”"],
    ["de", "worker ist bei „Fix login“ blockiert"], // lang-de-ok: German UI text from de.json
  ] as const)("the task page's blocker card in %s reads as one language", (locale, expected) => {
    const params = { agent: "worker", task: "Fix login" };
    const { container } = renderIn(
      locale,
      <TaskApprovalCard
        approval={mk("blocker_decision", { blocker_type: "other", i18n: { code: "approval_blocker_decision", params } }, "t-1")}
        onResolve={() => {}}
      />,
    );
    expect(container.textContent).toContain(expected);
    expect(container.textContent).not.toContain(FALLBACK);
  });

  it("an old row without a code falls back to the stored description", () => {
    const { container } = renderIn("de", <ApprovalCard approval={mk("dependency_zombie", null)} onResolve={() => {}} />);
    expect(container.textContent).toContain(FALLBACK);
  });

  // The reason of a dispatch escalation travels as a code; its words come
  // from `serverTextParam.dispatch_reason` in the viewer's language
  // (PR #1140 review: a free-text reason showed German in EN and vice versa).
  const DISPATCH = { task: "Fix login", agent: "Worker", minutes: 20 };
  it.each([
    ["en", "no_ack", "“Fix login” — Worker has not responded for 20 min (no confirmation after delivery). Assign the task by hand or send it again."],
    ["en", "never_delivered", "“Fix login” — Worker has not responded for 20 min (the task was never delivered). Assign the task by hand or send it again."],
    ["de", "no_ack", "„Fix login“ — Worker reagiert seit 20 Min. nicht (keine Bestätigung nach der Zustellung). Weise die Aufgabe von Hand zu oder stelle sie erneut zu."], // lang-de-ok: German UI text from de.json
    ["de", "never_delivered", "„Fix login“ — Worker reagiert seit 20 Min. nicht (die Aufgabe wurde nie zugestellt). Weise die Aufgabe von Hand zu oder stelle sie erneut zu."], // lang-de-ok: German UI text from de.json
  ] as const)("the dispatch escalation in %s renders reason code %s from the catalog", (locale, reason, expected) => {
    const { container } = renderIn(
      locale,
      <ApprovalCard approval={mk("dispatch_escalation", { i18n: { code: "dispatch_escalation_body", params: { ...DISPATCH, reason } } })} onResolve={() => {}} />,
    );
    expect(container.textContent).toContain(expected);
  });

  it("every dispatch reason code has words in both catalogs", () => {
    expect(Object.keys(de.serverTextParam.dispatch_reason).sort()).toEqual(Object.keys(en.serverTextParam.dispatch_reason).sort());
    expect(Object.keys(en.serverTextParam.dispatch_reason).sort()).toEqual(["never_delivered", "no_ack", "unknown"]);
  });

  it.each([
    ["en", "Dispatch nie zugestellt", "(reason unknown)"], // lang-de-ok: legacy German free text stored by old rows
    ["en", "no ACK after dispatch", "(reason unknown)"],
    ["de", "no ACK after dispatch", "(Grund unbekannt)"], // lang-de-ok: German UI text from de.json
    ["de", "Dispatch nie zugestellt", "(Grund unbekannt)"], // lang-de-ok: legacy German free text stored by old rows
    ["de", "some_future_code", "(Grund unbekannt)"], // lang-de-ok: German UI text from de.json
  ] as const)("in %s an old free-text or unknown reason %j renders the neutral %s, never the raw text", (locale, reason, expected) => {
    const { container } = renderIn(
      locale,
      <ApprovalCard approval={mk("dispatch_escalation", { i18n: { code: "dispatch_escalation_body", params: { ...DISPATCH, reason } } })} onResolve={() => {}} />,
    );
    expect(container.textContent).toContain(expected);
    expect(container.textContent).not.toContain(reason);
  });

  it.each([
    ["en", "failed", "in status “failed”"],
    ["de", "failed", "im Status „fehlgeschlagen“"], // lang-de-ok: German UI text from de.json
    ["de", "blocked", "im Status „blockiert“"], // lang-de-ok: German UI text from de.json
  ] as const)("the dependency card in %s renders status %s from the catalog", (locale, status, expected) => {
    const { container } = renderIn(
      locale,
      <ApprovalCard
        approval={mk("dependency_zombie", { i18n: { code: "approval_dependency_zombie", params: { task: "Fix login", dep: "Schema", status } } })}
        onResolve={() => {}}
      />,
    );
    expect(container.textContent).toContain(expected);
  });

  // The promote policy is a code ("on_plan"); its words are the task form's
  // existing approval options (PR #1140 review: DE showed the raw code).
  it.each([
    ["en", "on_plan", "Approval needed to start “Fix login”: its approval policy is “On plan”"],
    ["de", "on_plan", "Freigabe nötig, um „Fix login“ zu starten: Freigaberegel „Beim Plan“"], // lang-de-ok: German UI text from de.json
    ["de", "on_sensitive_action", "Freigaberegel „Bei Risiko“"], // lang-de-ok: German UI text from de.json
    ["de", "some_future_policy", "Freigaberegel „unbekannt“"], // lang-de-ok: German UI text from de.json
  ] as const)("the promote card in %s renders policy %s from the catalog", (locale, policy, expected) => {
    const { container } = renderIn(
      locale,
      <ApprovalCard
        approval={mk("promote_approval", { i18n: { code: "approval_promote_policy", params: { task: "Fix login", policy } } })}
        onResolve={() => {}}
      />,
    );
    expect(container.textContent).toContain(expected);
    expect(container.textContent).not.toContain(policy);
  });
});
