"use client";

/**
 * AddDeviceDialog — "Add device": ONE entry point instead of four buttons.
 *
 * Before, the device management had four paths side by side ("Add
 * box" · "Host" · "Set up device automatically" · "Device reports in
 * by itself"), and you could not tell when to take which one. This dialog
 * does not ask about the procedure but about the operator's SITUATION —
 * and says per choice in one sentence what happens afterwards:
 *
 *   onboard  "I have a username and password"    → HostOnboardDialog
 *   pairing  "I can work on the box myself" → NodePairingDialog
 *   wizard   "MC already reaches the box via key" → BoxWizard (with model)
 *   manual   Side path: form by hand (flask_wol / local have ONLY this)
 *
 * The dialog decides nothing and calls no API: it only delivers the
 * chosen route (`onChoose`) — opening the matching dialog stays in
 * HostsSection. That way the operator can later append the model steps to the
 * password route (onboarding → wizard step 3) without rebuilding anything here:
 * only the handler for `onboard` in HostsSection changes.
 *
 * All four paths stay reachable; nothing was removed.
 */

import { useTranslations } from "next-intl";
import { ChevronRight, KeyRound, Radio, Terminal, X } from "lucide-react";
import type { LucideIcon } from "lucide-react";
import { ResponsiveModal } from "@/components/shared/ResponsiveModal";
import { C } from "@/lib/colors";

export type DeviceRoute = "onboard" | "pairing" | "wizard" | "manual";

/** Order = recommended order. The path with the lowest
 *  prerequisites (credentials only) is at the top. */
const ROUTES: ReadonlyArray<{
  route: Exclude<DeviceRoute, "manual">;
  icon: LucideIcon;
  titleKey: string;
  descKey: string;
  recommended?: boolean;
}> = [
  { route: "onboard", icon: KeyRound, titleKey: "routeOnboardTitle", descKey: "routeOnboardDesc", recommended: true },
  { route: "pairing", icon: Terminal, titleKey: "routePairingTitle", descKey: "routePairingDesc" },
  { route: "wizard", icon: Radio, titleKey: "routeWizardTitle", descKey: "routeWizardDesc" },
];

export function AddDeviceDialog({
  open,
  onClose,
  onChoose,
}: {
  open: boolean;
  onClose: () => void;
  onChoose: (route: DeviceRoute) => void;
}) {
  const t = useTranslations("runtimes.hosts");

  return (
    <ResponsiveModal dismissOnOutside={false} open={open} onClose={onClose} aria-labelledby="add-device-title" className="sm:max-w-md">
      <div
        className="flex items-start justify-between p-5 border-b shrink-0"
        style={{ borderColor: "var(--color-border)" }}
      >
        <div className="flex flex-col gap-1">
          <h2 id="add-device-title" className="text-sm font-semibold" style={{ color: C.textPrimary }}>
            {t("addDeviceTitle")}
          </h2>
          <p className="text-xs" style={{ color: C.textMuted }}>{t("addDeviceQuestion")}</p>
        </div>
        <button
          onClick={onClose}
          aria-label={t("close")}
          className="p-1 rounded-md hover:bg-[var(--color-bg-hover)] cursor-pointer"
        >
          <X size={14} style={{ color: C.textMuted }} />
        </button>
      </div>

      {/* Situations — one list, not three identical cards side by side.
          The rows carry a mono running number as an instrument voice; the
          recommended path stands out via surface + frame, not via colour. */}
      <div className="flex-1 overflow-y-auto p-5 flex flex-col gap-2" role="group" aria-label={t("addDeviceQuestion")}>
        {ROUTES.map(({ route, icon: Icon, titleKey, descKey, recommended }, i) => (
          <button
            key={route}
            type="button"
            data-testid={`add-device-${route}`}
            onClick={() => onChoose(route)}
            className="group flex items-start gap-3 w-full text-left px-4 py-3 rounded-lg cursor-pointer transition-colors hover:bg-[var(--color-bg-hover)]"
            style={{
              background: recommended ? C.accentSubtle : "transparent",
              border: `1px solid ${recommended ? C.borderAccent : C.border}`,
            }}
          >
            <span className="label-sys tabular-nums pt-1 shrink-0" aria-hidden>
              {String(i + 1).padStart(2, "0")}
            </span>
            <Icon size={14} className="shrink-0 mt-1" style={{ color: recommended ? C.accent : C.textMuted }} />
            <span className="flex flex-col gap-0.5 min-w-0 flex-1">
              <span className="flex items-center gap-2">
                <span className="text-sm font-medium" style={{ color: C.textPrimary }}>{t(titleKey)}</span>
                {recommended && <span className="label-sys label-sys--accent">{t("routeRecommended")}</span>}
              </span>
              <span className="text-xs leading-relaxed" style={{ color: C.textSecondary }}>{t(descKey)}</span>
            </span>
            <ChevronRight
              size={14}
              className="shrink-0 mt-1 transition-transform group-hover:translate-x-0.5"
              style={{ color: C.textMuted }}
            />
          </button>
        ))}

        {/* Side path: special cases without SSH (Windows box with Wake-on-LAN, this
            machine itself) have ONLY the form. Deliberately unobtrusive — it
            must not complicate the main case. */}
        <p className="text-xs pt-3 mt-1 border-t leading-relaxed" style={{ color: C.textMuted, borderColor: C.borderSubtle }}>
          {t("routeManualLead")}{" "}
          <button
            type="button"
            data-testid="add-device-manual"
            onClick={() => onChoose("manual")}
            className="underline underline-offset-2 cursor-pointer hover:text-[var(--color-text-primary)]"
            style={{ color: C.textSecondary }}
          >
            {t("routeManualButton")}
          </button>
        </p>
      </div>
    </ResponsiveModal>
  );
}
