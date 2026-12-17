"use client";

/**
 * SealPanel — the seal of a sealed place, as the `seal` entry of the
 * `chat.panel` registry (ADR-110 7a, "Changing it later": "the options sheet
 * of a sealed chat shows 'Sealed · may: read …', the model and the guard's
 * state").
 *
 * Everything shown comes from `GET /agents/{id}/seal`: what the place may read
 * (its tool catalog, as keys — the words are here, EN + DE), what else it may
 * do, its one model, its thinking setting and whether it runs sealed now.
 * No switch is offered: the place has one model, rendered with its seal.
 *
 * "Unseal" is for admins only (the server refuses everyone else), behind a
 * confirmation that says what changes. It is the only action here and a
 * quiet one (K11: secondary = text without a frame).
 */
import { useState } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useTranslations } from "next-intl";
import { Lock } from "lucide-react";
import { api } from "@/lib/api";
import { C, STATUS_TEXT } from "@/lib/colors";
import { notify } from "@/lib/notify";
import type { AgentSeal, SealCapability } from "@/lib/types";
import { useIsAdmin } from "@/hooks/useIsAdmin";
import { ConfirmDialog } from "@/components/shared/ConfirmDialog";

export const SEAL_QUERY_KEY = (agentId: string) => ["agent-seal", agentId] as const;

/** The seal facts of one place; shared by the sheet line and the panel. */
export function useAgentSeal(agentId: string) {
  return useQuery<AgentSeal>({
    queryKey: SEAL_QUERY_KEY(agentId),
    queryFn: () => api.agents.seal(agentId),
    staleTime: 15_000,
    refetchInterval: 30_000,
  });
}

/** "tasks, projects and machines" in the viewer's language. */
export function useCapabilityWords() {
  const t = useTranslations("sessions.seal");
  return (keys: readonly SealCapability[]) => {
    const words = keys.map((k) => t(`read.${k}`));
    if (words.length <= 1) return words.join("");
    return t("list", { head: words.slice(0, -1).join(", "), last: words[words.length - 1] });
  };
}

/** The line under the "Sealed" row of the phone ⋯ sheet: what it may read. */
export function SealSummary({ agentId }: { agentId: string }) {
  const t = useTranslations("sessions.seal");
  const seal = useAgentSeal(agentId);
  const words = useCapabilityWords();
  if (!seal.data || !seal.data.sealed) return null;
  return (
    <span className="block text-xs leading-snug" style={{ color: C.textMuted }} data-testid="seal-summary">
      {t("mayRead", { list: words(seal.data.read) })}
    </span>
  );
}

function stateWord(seal: Extract<AgentSeal, { sealed: true }>, t: ReturnType<typeof useTranslations>) {
  if (seal.state === "running") return t("stateRunning");
  if (seal.state === "stopped") return t("stateStopped");
  return t("stateAbsent");
}

function thinkingWord(thinking: Extract<AgentSeal, { sealed: true }>["thinking"], t: ReturnType<typeof useTranslations>) {
  if (thinking === "off") return t("thinkingOff");
  if (thinking === "runtime") return t("thinkingRuntime");
  return t("thinkingTokens", { count: thinking });
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex items-baseline justify-between gap-4 py-2">
      <span className="text-xs" style={{ color: C.textMuted }}>
        {label}
      </span>
      <span className="text-sm text-right min-w-0 break-words" style={{ color: C.textPrimary }}>
        {children}
      </span>
    </div>
  );
}

export function SealPanel({ agentId, agentName }: { agentId: string; agentName: string }) {
  const t = useTranslations("sessions.seal");
  const tErr = useTranslations("chat.error");
  const isAdmin = useIsAdmin();
  const qc = useQueryClient();
  const seal = useAgentSeal(agentId);
  const words = useCapabilityWords();
  const [confirming, setConfirming] = useState(false);
  const [busy, setBusy] = useState(false);

  if (seal.isError) {
    return (
      <p className="p-4 text-sm" style={{ color: C.textSecondary }}>
        {t("loadFailed")}
      </p>
    );
  }
  if (!seal.data) return null;
  if (!seal.data.sealed) {
    return (
      <p className="p-4 text-sm" style={{ color: C.textSecondary }} data-testid="seal-panel-unsealed">
        {t("notSealed")}
      </p>
    );
  }
  const s = seal.data;
  const failed = s.state === "stopped" && s.case;

  async function unseal() {
    setBusy(true);
    try {
      await api.agents.unseal(agentId);
      notify.success(t("unsealed", { name: agentName }));
      setConfirming(false);
      qc.invalidateQueries({ queryKey: SEAL_QUERY_KEY(agentId) });
      // The chat list (["agents", "docker-sessions"]) and every agent read.
      qc.invalidateQueries({ queryKey: ["agents"] });
    } catch {
      notify.error(t("unsealFailed"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <div className="flex flex-col px-4 pb-6 pt-3" data-testid="seal-panel" data-region="seal">
      <div className="flex items-start gap-3">
        <Lock size={16} className="mt-1 shrink-0" style={{ color: C.textSecondary }} aria-hidden="true" />
        <div className="min-w-0">
          <p className="text-sm font-medium" style={{ color: C.textPrimary }} data-testid="seal-state">
            {stateWord(s, t)}
          </p>
          {failed && (
            <p className="text-xs mt-1" style={{ color: STATUS_TEXT.error }} data-testid="seal-case">
              {tErr.has(`seal_failed_${s.case}Body`) ? tErr(`seal_failed_${s.case}Body`) : tErr("seal_failedBody")}
            </p>
          )}
        </div>
      </div>

      <div className="mt-6 flex flex-col gap-3 text-sm leading-relaxed" style={{ color: C.textSecondary }}>
        <p data-testid="seal-may-read">{t("mayRead", { list: words(s.read) })}</p>
        {s.may.includes("own_chats") && <p>{t("mayOwnChats")}</p>}
        <p>{t("cannot")}</p>
      </div>

      <div className="mt-6 flex flex-col" style={{ borderTop: `1px solid ${C.border}` }}>
        <Row label={t("model")}>
          <span className="font-mono text-xs" style={{ color: C.textPrimary }}>
            {s.model ?? "—"}
          </span>
        </Row>
        <p className="text-xs pb-2" style={{ color: C.textMuted }}>
          {t("oneModel")}
        </p>
        <Row label={t("thinking")}>{thinkingWord(s.thinking, t)}</Row>
      </div>

      {isAdmin && (
        <div className="mt-6">
          <button
            type="button"
            onClick={() => setConfirming(true)}
            className="min-h-touch -ml-2 px-2 rounded-lg text-sm font-medium cursor-pointer hover:bg-[var(--color-bg-hover)]"
            style={{ color: STATUS_TEXT.error }}
            data-testid="seal-unseal"
          >
            {t("unseal")}
          </button>
        </div>
      )}

      <ConfirmDialog
        open={confirming}
        kicker={t("unsealKicker")}
        title={t("unsealTitle", { name: agentName })}
        body={
          <ul className="flex flex-col gap-2 text-sm leading-relaxed list-disc pl-4" data-testid="seal-unseal-body">
            <li>{t("unsealFinal")}</li>
            <li>{t("unsealRemoves")}</li>
            <li>{t("unsealOrdinary")}</li>
            <li>{t("unsealChats")}</li>
          </ul>
        }
        confirmLabel={t("unsealConfirm")}
        danger
        loading={busy}
        onConfirm={unseal}
        onCancel={() => setConfirming(false)}
      />
    </div>
  );
}
