"use client";

/**
 * NodePairingDialog — "device reports itself" (fleet & recipes v2, phase 1/2).
 *
 * Alternative to SSH auto-onboarding (HostOnboardDialog) for boxes that MC
 * cannot reach via SSH: a pairing code + ready-made install one-liner
 * (POST /api/v1/nodes/pairing-codes) that the operator runs on the device —
 * afterwards it reports itself via push telemetry
 * (routers/nodes.py, kind='agent').
 *
 * Recipe switcher P2 (2026-09-02):
 *  - Role (head/worker): suggestion from the inventory as in the wizard (first box
 *    head, further workers), a manual click wins; goes along as `role`.
 *  - Optional field "SSH address": passed along with the pairing so the
 *    kind=agent host is ADDITIONALLY startable via SSH. Without it the
 *    box only reports — MC cannot start it then (the sentence sits at the field).
 *  - Several install commands: the backend builds one one-liner per reachable address of the
 *    MC host (`install_commands`, e.g. Tailscale + LAN).
 *    The UI shows all of them one below the other with a label and its own copy
 *    button. If the list is missing (old backend), `install_command` remains as the
 *    only row — no break on a mixed deploy.
 *
 * Modal chrome is ResponsiveModal (review finding #10, 2026-08-30 — 9
 * other dialogs already use it), not hand-built.
 */

import { useEffect, useState } from "react";
import { useTranslations } from "next-intl";
import { Check, Copy, Loader2, X } from "lucide-react";
import { api } from "@/lib/api";
import type { HostRole, NodeInstallCommand, NodePairingCodeResponse } from "@/lib/types";
import { RoleField, suggestRole } from "./RoleField";
import { ResponsiveModal } from "@/components/shared/ResponsiveModal";
import { C, STATUS_TEXT, alpha } from "@/lib/colors";
import { extractApiError } from "@/components/shared/SshProcessDeployDialog";

/**
 * List of install rows — new from `install_commands`, old from
 * `install_command`. Pure function, separately testable (fallback probe).
 */
export function installCommandRows(res: NodePairingCodeResponse): NodeInstallCommand[] {
  if (res.install_commands && res.install_commands.length > 0) return res.install_commands;
  return [{ label: "", url: "", cmd: res.install_command }];
}

/**
 * Backend label → sentence in the UI; unknown stays as it comes.
 * The backend delivers (as of 02.09.): "Tailscale", "LAN", "Adresse" (DNS name), lang-de-ok
 * "Öffentlich"; duplicates as "LAN 2" — hence prefix match plus suffix. lang-de-ok
 */
const INSTALL_LABEL_KEY: Record<string, string> = {
  tailscale: "pairingInstallLabelTailscale",
  tailnet: "pairingInstallLabelTailscale",
  lan: "pairingInstallLabelLan",
  adresse: "pairingInstallLabelAddress",
  address: "pairingInstallLabelAddress",
  "öffentlich": "pairingInstallLabelPublic", // lang-de-ok
  public: "pairingInstallLabelPublic",
};

/** Translates "LAN 2" to e.g. "on LAN 2": translate the word, append the counter. */
export function installLabelParts(raw: string): { key: string | null; suffix: string } {
  const m = raw.trim().toLowerCase().match(/^(.*?)(?:\s+(\d+))?$/);
  const word = m?.[1] ?? "";
  return { key: INSTALL_LABEL_KEY[word] ?? null, suffix: m?.[2] ? ` ${m[2]}` : "" };
}

export function NodePairingDialog({ open, onClose }: { open: boolean; onClose: () => void }) {
  const t = useTranslations("runtimes.hosts");

  const [displayNameHint, setDisplayNameHint] = useState("");
  const [sshHost, setSshHost] = useState("");
  const [role, setRole] = useState<HostRole | null>(null);
  /** true as long as nobody has clicked — then the inventory may prefill. */
  const [roleSuggested, setRoleSuggested] = useState(true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [result, setResult] = useState<NodePairingCodeResponse | null>(null);
  /** Index of the most recently copied row — each row has its own "Copied!". */
  const [copiedIdx, setCopiedIdx] = useState<number | null>(null);

  // ResponsiveModal keeps this mounted across opens — reset explicitly
  // instead of relying on the parent remounting it (review finding #10).
  useEffect(() => {
    if (!open) return;
    setDisplayNameHint(""); setSshHost(""); setBusy(false); setError(null); setResult(null); setCopiedIdx(null);
    setRole(null); setRoleSuggested(true);
    // Role suggestion from the inventory (P2). No useQuery: the dialog also runs
    // without a QueryClientProvider (tests, standalone use). If the
    // list fails or is not there yet, the role stays null — a
    // silent "head" suggestion without knowledge would be a false statement.
    let cancelled = false;
    api.hosts.list()
      .then((hosts) => { if (!cancelled) setRole((r) => r ?? suggestRole(hosts.length)); })
      .catch(() => { /* inventory unknown → no suggestion, role stays null */ });
    return () => { cancelled = true; };
  }, [open]);

  async function generate() {
    setBusy(true);
    setError(null);
    try {
      const res = await api.nodes.createPairingCode({
        display_name_hint: displayNameHint.trim() || null,
        ssh_host: sshHost.trim() || null,
        // null = inventory unknown or deliberately nothing chosen — never a silent "head".
        role,
      });
      setResult(res);
    } catch (err) {
      setError(extractApiError(err));
    } finally {
      setBusy(false);
    }
  }

  async function copyRow(idx: number, cmd: string) {
    try {
      await navigator.clipboard.writeText(cmd);
      setCopiedIdx(idx);
      setTimeout(() => setCopiedIdx((cur) => (cur === idx ? null : cur)), 2000);
    } catch {
      /* clipboard unavailable — the command is still selectable in the box below */
    }
  }

  const labelFor = (row: NodeInstallCommand): string => {
    const { key, suffix } = installLabelParts(row.label);
    return key ? `${t(key)}${suffix}` : row.label;
  };

  const rows = result ? installCommandRows(result) : [];

  return (
    <ResponsiveModal dismissOnOutside={false} open={open} onClose={onClose} aria-labelledby="node-pairing-title">
      <div
        className="flex items-center justify-between p-5 border-b shrink-0"
        style={{ borderColor: "var(--color-border)" }}
      >
        <h2 id="node-pairing-title" className="text-sm font-semibold" style={{ color: C.textPrimary }}>
          {t("pairingDialogTitle")}
        </h2>
        <button
          onClick={onClose}
          aria-label={t("pairingClose")}
          className="p-1 rounded-md hover:bg-[var(--color-bg-hover)] cursor-pointer"
        >
          <X size={14} style={{ color: C.textMuted }} />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-5 flex flex-col gap-3">
        <p className="text-[11px]" style={{ color: C.textMuted }}>{t("pairingIntro")}</p>

        {!result && (
          <>
            <label className="flex flex-col gap-1">
              <span className="text-xs" style={{ color: C.textMuted }}>{t("pairingFieldDisplayName")}</span>
              <input
                type="text"
                value={displayNameHint}
                onChange={(e) => setDisplayNameHint(e.target.value)}
                disabled={busy}
                data-testid="pairing-display-name"
                className="text-sm px-3 py-2 rounded-lg outline-none disabled:opacity-50"
                style={{ background: C.border, border: `1px solid ${C.borderSubtle}`, color: C.textPrimary }}
              />
            </label>

            <RoleField
              idPrefix="pairing-role"
              value={role}
              onChange={(r) => { setRole(r); setRoleSuggested(false); }}
              labelClassName="text-xs text-[var(--color-text-muted)]"
              suggested={roleSuggested}
            />

            {/* P2: SSH address — optional, but the difference between
                "MC sees the box" and "MC can start it". */}
            <label className="flex flex-col gap-1">
              <span className="text-xs" style={{ color: C.textMuted }}>{t("pairingFieldSshHost")}</span>
              <input
                type="text"
                value={sshHost}
                onChange={(e) => setSshHost(e.target.value)}
                disabled={busy}
                placeholder={t("sshHostPlaceholder")}
                aria-describedby="pairing-ssh-hint"
                data-testid="pairing-ssh-host"
                className="text-sm px-3 py-2 rounded-lg outline-none font-mono disabled:opacity-50"
                style={{ background: C.border, border: `1px solid ${C.borderSubtle}`, color: C.textPrimary }}
              />
              <span id="pairing-ssh-hint" className="text-[11px] leading-relaxed" style={{ color: C.textMuted }}>
                {t("pairingSshHint")}
              </span>
            </label>
          </>
        )}

        {error && (
          <div
            className="text-xs px-3 py-2 rounded-lg"
            style={{ background: alpha(C.error, 0.08), border: `1px solid ${alpha(C.error, 0.2)}`, color: STATUS_TEXT.error }}
          >
            {error}
          </div>
        )}

        {result && (
          <div className="flex flex-col gap-3">
            <div className="flex flex-col gap-1">
              <span className="text-xs" style={{ color: C.textMuted }}>{t("pairingCodeLabel")}</span>
              <div
                data-testid="pairing-code"
                className="text-lg font-mono font-semibold tracking-widest px-3 py-2 rounded-lg text-center"
                style={{ background: C.accentSubtle, border: `1px solid ${C.borderAccent}`, color: C.accent }}
              >
                {result.code}
              </div>
              <span className="text-[10px]" style={{ color: C.textMuted }}>
                {t("pairingExpiresLabel")}: {new Date(result.expires_at).toLocaleString()}
              </span>
            </div>

            <div className="flex flex-col gap-1.5">
              <span className="text-xs" style={{ color: C.textMuted }}>
                {rows.length > 1 ? t("pairingInstallCommandsLabel") : t("pairingInstallCommandLabel")}
              </span>
              <ul className="flex flex-col gap-2 list-none m-0 p-0" data-testid="pairing-install-commands">
                {rows.map((row, idx) => {
                  const label = labelFor(row);
                  const copied = copiedIdx === idx;
                  return (
                    <li key={`${row.label}-${idx}`} className="flex flex-col gap-1">
                      {label && (
                        <span
                          data-testid={`pairing-install-label-${idx}`}
                          className="text-[10px] font-mono uppercase tracking-wider"
                          style={{ color: C.textSecondary }}
                        >
                          {label}
                        </span>
                      )}
                      <div className="flex items-start gap-2">
                        <code
                          data-testid={idx === 0 ? "pairing-install-command" : `pairing-install-command-${idx}`}
                          className="flex-1 text-[10px] px-2.5 py-2 rounded-lg font-mono break-all"
                          style={{ background: C.border, border: `1px solid ${C.borderSubtle}`, color: C.textPrimary }}
                        >
                          {row.cmd}
                        </code>
                        <button
                          onClick={() => copyRow(idx, row.cmd)}
                          data-testid={idx === 0 ? "pairing-copy" : `pairing-copy-${idx}`}
                          aria-label={label ? t("pairingCopyAria", { label }) : t("pairingCopy")}
                          className="flex items-center gap-1 text-xs px-2.5 py-2 min-h-11 sm:min-h-0 rounded-lg cursor-pointer shrink-0 transition-colors"
                          style={{
                            background: copied ? C.accentSubtle : C.borderSubtle,
                            border: `1px solid ${copied ? C.borderAccent : C.border}`,
                            color: copied ? C.accent : C.textMuted,
                          }}
                        >
                          {copied ? <Check size={12} /> : <Copy size={12} />}
                          {copied ? t("pairingCopied") : t("pairingCopy")}
                        </button>
                      </div>
                    </li>
                  );
                })}
              </ul>
            </div>
          </div>
        )}
      </div>

      <div
        className="flex items-center justify-end gap-2 px-5 py-3 border-t shrink-0"
        style={{ borderColor: "var(--color-border)", paddingBottom: "calc(env(safe-area-inset-bottom) + 0.75rem)" }}
      >
        <button
          onClick={onClose}
          className="text-xs px-3 py-1.5 rounded-lg cursor-pointer"
          style={{ color: C.textMuted, border: `1px solid ${C.borderSubtle}`, background: C.borderSubtle }}
        >
          {t("pairingClose")}
        </button>
        {!result && (
          <button
            onClick={generate}
            disabled={busy}
            data-testid="pairing-generate"
            className="flex items-center gap-1.5 text-xs px-3 py-1.5 rounded-lg cursor-pointer disabled:opacity-40 disabled:cursor-not-allowed"
            style={{ background: C.accentSubtle, border: `1px solid ${C.borderAccent}`, color: C.accent }}
          >
            {busy && <Loader2 size={11} className="animate-spin" />}
            {t("pairingGenerate")}
          </button>
        )}
      </div>
    </ResponsiveModal>
  );
}
