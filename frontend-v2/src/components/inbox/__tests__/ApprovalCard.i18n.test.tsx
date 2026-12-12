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
  ["dispatch_escalation", "dispatch_escalation_body", { task: "Fix login", agent: "worker", minutes: 20, reason: "no ACK" }],
];

function mk(actionType: string, payload: Record<string, unknown> | null, taskId: string | null = null): Approval {
  return {
    id: "ap-1", board_id: null, task_id: taskId, agent_id: null, action_type: actionType,
    description: FALLBACK, payload, confidence: null, status: "pending", resolved_at: null,
    resolver_note: null, failure_reason: null, expires_at: null, autonomy_level: null,
    created_at: new Date().toISOString(),
  } as unknown as Approval;
}

function words(locale: Locale, code: string, params: Record<string, string | number>): string {
  let s = (CATALOG[locale].serverText as Record<string, string>)[code];
  for (const [k, v] of Object.entries(params)) s = s.split(`{${k}}`).join(String(v));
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
    });
  });

  it.each([
    ["en", "New agent requested: “Scout” (researcher) — needs web research"],
    ["de", "Neuer Agent angefragt: „Scout“ (researcher) — needs web research"], // lang-de-ok: German UI text from de.json
  ] as const)("the spawn card in %s reads as one language", (locale, expected) => {
    const params = { name: "Scout", role: "researcher", reason: "needs web research" };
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
});
