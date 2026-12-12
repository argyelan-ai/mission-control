"use client";

import { useState, type ReactNode } from "react";
import { motion } from "framer-motion";
import { useLocale, useTranslations } from "next-intl";
import { useQuery } from "@tanstack/react-query";
import { Check, X, Package, Puzzle, Server, CircleCheck, CircleAlert, CircleX, Clock, Lock } from "lucide-react";
import { timeAgo } from "@/lib/utils";
import { GlassCard } from "@/components/shared/GlassCard";
import { api } from "@/lib/api";
import { useAppStore } from "@/lib/store";
import { C, alpha } from "@/lib/colors";
import type { Agent, Approval, InstallApprovalPayload as BasePayload } from "@/lib/types";

// ── Types ────────────────────────────────────────────────────────────────────

interface Props {
  approval: Approval;
  /** The one resolve path (the parent's mutation). The card never calls the
   *  API itself — doing both resolved every install card twice, and the
   *  second call failed with "already resolved". */
  onResolve: (status: "approved" | "rejected", note?: string) => void;
  loading?: boolean;
}

/** Per-runtime outcome of an approved install (install_executor `apply`):
 *  applied = live now · needs_restart = from the next new chat ·
 *  not_applied = files may exist, but this agent does not read them. */
interface InstallApplyResult {
  runtime?: string | null;
  harness?: string | null;
  status: "applied" | "needs_restart" | "not_applied" | string;
  note?: string | null;
}

/** What the request payload carries beyond the shared type: the names the
 *  backend writes at request time, and the result once the executor ran. */
interface InstallApprovalPayload extends BasePayload {
  target_agent_name?: string;
  requester_agent_name?: string;
  apply?: InstallApplyResult | InstallApplyResult[] | null;
}

type Operation = "install" | "uninstall";
type ResourceType = "skill" | "plugin" | "mcp";

// ── Helpers ───────────────────────────────────────────────────────────────────

const TYPE_ICON = {
  skill: Puzzle,
  plugin: Package,
  mcp: Server,
} as const;

function parseActionType(actionType: string): { operation: Operation; resourceType: ResourceType } {
  const [op, kind] = actionType.split("_");
  const operation: Operation = op === "uninstall" ? "uninstall" : "install";
  const resourceType: ResourceType = kind === "plugin" || kind === "mcp" ? kind : "skill";
  return { operation, resourceType };
}

/** Name for an agent id: the name the request carries, then the agents list
 *  the app already loads, then a short id — never a full UUID. `unknown` is
 *  the UI-language word for a request without an id. */
function agentLabel(
  id: string | undefined,
  name: string | undefined,
  slug: string | undefined,
  agents: Agent[] | undefined,
  unknown: string,
): string {
  if (name) return name;
  if (slug) return slug;
  const found = id ? agents?.find((a) => a.id === id) : undefined;
  if (found?.name) return found.name;
  return id ? id.slice(0, 8) : unknown;
}


/** Why a runtime reported not_applied (install_executor `_apply_docker` /
 *  `_apply_host`): only the harness-capability note means "files written,
 *  harness does not read them". A settings.json or MCP sync failure, an
 *  unknown runtime or a missing note means the files were not written. */
type NotAppliedCause = "host" | "harness" | "not_written";

function notAppliedCause(r: InstallApplyResult): NotAppliedCause {
  if (r.runtime === "host") return "host";
  if (r.runtime === "cli-bridge" && r.note && /^harness \S+ does not read /.test(r.note)) return "harness";
  return "not_written";
}

/** The executor reports one result per target runtime; accept a list too. */
function applyResults(payload: InstallApprovalPayload): InstallApplyResult[] {
  const raw = payload.apply;
  if (!raw) return [];
  return (Array.isArray(raw) ? raw : [raw]).filter(
    (r): r is InstallApplyResult => !!r && typeof r === "object" && typeof r.status === "string",
  );
}

// ── Result (after the decision) ───────────────────────────────────────────────

function ResultLine({ icon, color, children }: { icon: ReactNode; color: string; children: ReactNode }) {
  return (
    <div className="flex items-start gap-2">
      <span className="mt-1 shrink-0" style={{ color }} aria-hidden>
        {icon}
      </span>
      <div className="min-w-0 text-sm leading-relaxed text-[var(--color-text-primary)]">{children}</div>
    </div>
  );
}

function InstallResult({ approval, payload }: { approval: Approval; payload: InstallApprovalPayload }) {
  const t = useTranslations("inbox");
  const note = (text: string | null | undefined) =>
    text ? <p className="mt-1 text-xs break-words text-[var(--color-text-muted)]">{text}</p> : null;

  let body: ReactNode;
  if (approval.status === "rejected") {
    body = (
      <ResultLine icon={<CircleX size={14} />} color={C.textMuted}>
        {t("installResultRejected")}
        {note(approval.resolver_note)}
      </ResultLine>
    );
  } else if (approval.failure_reason) {
    body = (
      <ResultLine icon={<CircleX size={14} />} color={C.error}>
        {t("installResultFailed")}
        {note(approval.failure_reason)}
      </ResultLine>
    );
  } else if (approval.status !== "approved") {
    // expired (or a status this card does not know): nothing was decided.
    body = (
      <ResultLine icon={<Clock size={14} />} color={C.textMuted}>
        {approval.status === "expired" ? t("installResultExpired") : t("installResultClosed")}
      </ResultLine>
    );
  } else {
    const results = applyResults(payload);
    body = results.length === 0 ? (
      <ResultLine icon={<Clock size={14} />} color={C.textMuted}>
        {t("installResultPending")}
      </ResultLine>
    ) : (
      <div className="flex flex-col gap-2">
        {results.map((r, i) => {
          // " (host agent)" / " (container agent)"; nothing for a null or
          // unknown runtime (no empty "()", no raw runtime string).
          const runtime =
            r.runtime === "host"
              ? ` (${t("installRuntimeHost")})`
              : r.runtime === "cli-bridge"
                ? ` (${t("installRuntimeDocker")})`
                : "";
          if (r.status === "applied") {
            return (
              <ResultLine key={i} icon={<CircleCheck size={14} />} color={C.online}>
                {t("installApplied", { runtime })}
              </ResultLine>
            );
          }
          if (r.status === "needs_restart") {
            return (
              <ResultLine key={i} icon={<CircleCheck size={14} />} color={C.online}>
                {t("installNeedsRestart", { runtime })}
              </ResultLine>
            );
          }
          const cause = notAppliedCause(r);
          const [headline, hint] =
            cause === "host"
              ? [t("installNotAppliedHost"), t("installNotAppliedHostHint")]
              : cause === "harness"
                ? [t("installNotApplied", { runtime }), t("installNotAppliedHarnessHint")]
                : [t("installNotWritten", { runtime }), t("installNotWrittenHint")];
          return (
            <ResultLine key={i} icon={<CircleAlert size={14} />} color={C.warning}>
              {headline}
              {/* The executor's note is English machine text; the card says
                  the next step in the UI language and keeps the raw note as
                  a tooltip (K10: one language per screen). */}
              <p className="mt-1 text-xs break-words text-[var(--color-text-muted)]" title={r.note ?? undefined}>
                {hint}
              </p>
            </ResultLine>
          );
        })}
      </div>
    );
  }

  return (
    <div
      data-testid="install-result"
      className="mt-3 pt-3 border-t"
      style={{ borderColor: "var(--color-border)" }}
    >
      {body}
    </div>
  );
}

/** Roles that may resolve an install request (backend: PATCH /approvals/{id}
 *  requires operator or higher). An unknown or missing role keeps the
 *  buttons — the backend stays the gate and answers 403 if it disagrees. */
const RESOLVER_ROLES = new Set(["operator", "admin"]);
const KNOWN_ROLES = new Set(["viewer", "operator", "admin"]);

function canResolve(role: string | undefined): boolean {
  if (!role || !KNOWN_ROLES.has(role)) return true;
  return RESOLVER_ROLES.has(role);
}

// ── Component ─────────────────────────────────────────────────────────────────

export function InstallRequestCard({ approval, onResolve, loading }: Props) {
  const t = useTranslations("inbox");
  const locale = useLocale();
  const payload = approval.payload as InstallApprovalPayload | null;
  const [rejectReason, setRejectReason] = useState("");
  const role = useAppStore((st) => st.currentUser?.role);
  const mayResolve = canResolve(role);
  // Same key as the other full agent lists (command palette, skills page):
  // usually a cache hit, one small fetch otherwise.
  const { data: agents } = useQuery({
    queryKey: ["agents"],
    queryFn: () => api.agents.list(),
    staleTime: 60_000,
  });

  if (!payload || !payload.name) return null;

  const { operation, resourceType } = parseActionType(approval.action_type);
  const Icon = TYPE_ICON[resourceType] ?? Package;
  // One sentence per language ("Install skill" / "Skill installieren") —
  // verb + raw type word read "Installieren skill" on the German screen.
  const typeLabel = t(`installType.${resourceType in TYPE_ICON ? resourceType : "skill"}`);
  const verb = operation === "install"
    ? t("installAction", { type: typeLabel })
    : t("uninstallAction", { type: typeLabel });
  const accentColor = operation === "install" ? C.online : C.warning;
  const pending = approval.status === "pending";

  const requesterId = payload.requester_agent_id || approval.agent_id;
  const unknown = t("installUnknownAgent");
  const requester = agentLabel(requesterId, payload.requester_agent_name, payload.requester_agent_slug, agents, unknown);
  const target = agentLabel(payload.target_agent_id, payload.target_agent_name, payload.target_agent_slug, agents, unknown);
  const forItself = !!requesterId && requesterId === payload.target_agent_id;

  const who = (chunks: ReactNode) => (
    <span data-testid="install-requester" className="font-semibold text-[var(--color-text-primary)]">
      {chunks}
    </span>
  );
  const whom = (chunks: ReactNode) => (
    <span data-testid="install-target" className="font-semibold text-[var(--color-text-primary)]">
      {chunks}
    </span>
  );

  return (
    <motion.div
      layout
      initial={{ opacity: 0, x: -8 }}
      animate={{ opacity: 1, x: 0 }}
      exit={{ opacity: 0, x: 8, height: 0 }}
    >
      <GlassCard className="p-4" glow={alpha(accentColor, 0.07)} data-testid="install-request-card">
        {/* Header: what (badge) + who asks for whom */}
        <div className="flex items-center gap-2 flex-wrap">
          <span
            data-testid="install-badge"
            className="text-[11px] px-2 py-0.5 rounded-lg font-medium flex items-center gap-1.5"
            style={{
              backgroundColor: alpha(accentColor, 0.09),
              color: accentColor,
              border: `1px solid ${alpha(accentColor, 0.19)}`,
            }}
          >
            <Icon size={12} aria-hidden />
            {verb}
          </span>
          <span className="text-[10px] ml-auto text-[var(--color-text-muted)]">
            {timeAgo(approval.created_at, locale)}
          </span>
        </div>

        <p className="text-sm mt-2.5 leading-relaxed text-[var(--color-text-secondary)] break-words">
          {forItself
            ? t.rich("installRequestedForItself", { requester, who })
            : t.rich("installRequestedFor", { requester, target, who, whom })}
        </p>

        {/* Name + Source */}
        <div
          className="mt-3 rounded-xl px-3 py-2.5"
          style={{
            backgroundColor: "var(--color-bg-elevated)",
            border: "1px solid var(--color-border)",
          }}
        >
          <p className="text-[10px] text-[var(--color-text-muted)] mb-0.5">{t("packageLabel")}</p>
          <code className="text-[12px] text-[var(--color-text-primary)] font-mono font-semibold break-all">
            {payload.source ? `${payload.name}  ·  ${payload.source}` : payload.name}
          </code>
        </div>

        {/* Reason */}
        <div
          className="mt-3 rounded-xl px-3 py-2.5"
          style={{
            backgroundColor: "var(--color-bg-elevated)",
            border: "1px solid var(--color-border)",
          }}
        >
          <p className="text-[10px] text-[var(--color-text-muted)] mb-0.5">{t("reasonLabel")}</p>
          <p className="text-[12px] text-[var(--color-text-primary)] whitespace-pre-wrap leading-relaxed">
            {payload.reason}
          </p>
        </div>

        {/* Proposed config (optional) */}
        {payload.proposed_config && (
          <div
            className="mt-3 rounded-xl px-3 py-2.5"
            style={{
              backgroundColor: "var(--color-bg-surface)",
              border: "1px solid var(--color-border)",
            }}
          >
            <p className="text-[10px] text-[var(--color-text-muted)] mb-1">{t("proposedConfig")}</p>
            <pre className="text-[11px] text-[var(--color-text-secondary)] overflow-x-auto">
              {JSON.stringify(payload.proposed_config, null, 2)}
            </pre>
          </div>
        )}

        {pending && !mayResolve ? (
          <div
            data-testid="install-operator-only"
            className="flex items-center gap-2 mt-3 pt-3 border-t text-[12px] text-[var(--color-text-muted)]"
            style={{ borderColor: "var(--color-border)" }}
          >
            <Lock size={13} aria-hidden className="shrink-0" />
            <span>{t("installOperatorOnly")}</span>
          </div>
        ) : pending ? (
          /* Actions */
          <div
            className="flex items-center gap-2 mt-3 pt-3 border-t flex-wrap"
            style={{ borderColor: "var(--color-border)" }}
          >
            <button
              onClick={() => onResolve("approved", undefined)}
              disabled={loading}
              className="flex items-center gap-1.5 text-[12px] px-3.5 py-2 min-h-[44px] sm:min-h-0 rounded-xl cursor-pointer transition-all disabled:opacity-50"
              style={{
                backgroundColor: alpha(C.online, 0.12),
                color: C.online,
                border: `1px solid ${alpha(C.online, 0.25)}`,
              }}
            >
              <Check size={13} />
              {operation === "install" ? t("approveInstall") : t("approveUninstall")}
            </button>

            <button
              onClick={() => onResolve("rejected", rejectReason.trim() || undefined)}
              disabled={loading}
              className="flex items-center gap-1.5 text-[12px] px-3.5 py-2 min-h-[44px] sm:min-h-0 rounded-xl cursor-pointer transition-all disabled:opacity-50"
              style={{
                backgroundColor: alpha(C.error, 0.12),
                color: C.error,
                border: `1px solid ${alpha(C.error, 0.25)}`,
              }}
            >
              <X size={13} />
              {t("reject")}
            </button>

            <input
              type="text"
              placeholder={t("rejectReasonPlaceholder")}
              value={rejectReason}
              onChange={(e) => setRejectReason(e.target.value)}
              className="flex-1 min-w-[180px] rounded-xl px-3 py-2 text-[11px] outline-none"
              style={{
                backgroundColor: "var(--color-bg-surface)",
                color: "var(--color-text-primary)",
                border: "1px solid var(--color-border)",
              }}
            />
          </div>
        ) : (
          <InstallResult approval={approval} payload={payload} />
        )}
      </GlassCard>
    </motion.div>
  );
}
