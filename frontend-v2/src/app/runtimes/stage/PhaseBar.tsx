"use client";

/**
 * PhaseBar — the switch state replaces the actions (spec §2 zone 4,
 * "During switch"). Reuses PhaseIndicator instead of a second
 * evicting→launching→loading bar.
 */

import { C } from "@/lib/colors";
import { PhaseIndicator } from "./PhaseIndicator";

export function PhaseBar({
  phase,
  targetLabel,
  onCancel,
  cancelLabel,
}: {
  phase?: string | null;
  targetLabel?: string | null;
  onCancel?: () => void;
  cancelLabel: string;
}) {
  return (
    <div className="flex items-center gap-3 px-4 py-3 flex-wrap" style={{ borderTop: `1px solid ${C.borderSubtle}` }}>
      <PhaseIndicator phase={phase} message={targetLabel ?? null} />
      {onCancel && (
        <button
          type="button"
          onClick={onCancel}
          className="text-xs px-3 py-2 rounded-md cursor-pointer shrink-0"
          style={{ border: `1px solid ${C.borderActive}`, color: C.textSecondary }}
        >
          {cancelLabel}
        </button>
      )}
    </div>
  );
}
